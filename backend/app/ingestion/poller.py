import asyncio
import logging
from datetime import datetime, timedelta, timezone

from geoalchemy2.shape import from_shape
from shapely.geometry import Point
from sqlalchemy import select

from app.adsb.base import ADSBProvider
from app.config import settings
from app.db import SessionLocal
from app.ingestion import heuristics
from app.ingestion.ws_manager import manager
from app.models import Aircraft, Position, PositionSource, Sortie

logger = logging.getLogger(__name__)

# Climb/descent trend, REQUIREMENTS.md 3.1 -- deliberately computed from consecutive
# real position deltas here, not read from a provider-native field. adsb.lol does
# expose one (baro_rate) but FlightAware's track response and SWIM/FIXM don't, and
# per this project's established "don't trust a single provider field" principle
# (REQUIREMENTS.md 3.3), deriving it ourselves from altitude-over-time works
# uniformly across every provider instead of being inconsistently available.
VERTICAL_TREND_THRESHOLD_FPM = 150.0  # below this, call it "level" rather than noise
PREVIOUS_POSITION_MAX_AGE = timedelta(minutes=10)  # ignore a stale prior point


async def _tracked_tail_numbers() -> list[str]:
    async with SessionLocal() as session:
        result = await session.execute(select(Aircraft.tail_number).where(Aircraft.active.is_(True)))
        return [row[0] for row in result.all()]


async def _latest_positions_by_aircraft_id(session, aircraft_ids: list) -> dict:
    if not aircraft_ids:
        return {}
    result = await session.execute(
        select(Position)
        .where(Position.aircraft_id.in_(aircraft_ids))
        .distinct(Position.aircraft_id)
        .order_by(Position.aircraft_id, Position.ts_utc.desc())
    )
    return {p.aircraft_id: p for p in result.scalars()}


async def _open_sorties_by_aircraft_id(session, aircraft_ids: list) -> dict:
    """Batched mirror of app/api/sorties.py's current_sortie(): the most
    recent Sortie per aircraft (by created_at desc), kept only if its
    engine_stop_event_id is still null -- feeds app.ingestion.heuristics'
    takeoff/landing detection, which only runs against a sortie that's
    genuinely still open. Two-step (take latest, then check) rather than
    pushing `WHERE engine_stop_event_id IS NULL` into the DISTINCT ON query,
    which would incorrectly skip forward to an older still-open sortie if
    the most recent one for a tail is already closed -- current_sortie()
    does not do that (it reports "no open sortie" in that case), and this
    should match it exactly."""
    if not aircraft_ids:
        return {}
    result = await session.execute(
        select(Sortie)
        .where(Sortie.aircraft_id.in_(aircraft_ids))
        .distinct(Sortie.aircraft_id)
        .order_by(Sortie.aircraft_id, Sortie.created_at.desc())
    )
    return {s.aircraft_id: s for s in result.scalars() if s.engine_stop_event_id is None}


def _vertical_trend(prev: Position | None, new_altitude_ft: float | None, new_ts_utc: datetime) -> str | None:
    if prev is None or prev.altitude_ft is None or new_altitude_ft is None:
        return None
    elapsed = (new_ts_utc - prev.ts_utc).total_seconds()
    if elapsed <= 0 or (new_ts_utc - prev.ts_utc) > PREVIOUS_POSITION_MAX_AGE:
        return None
    rate_fpm = (new_altitude_ft - prev.altitude_ft) / (elapsed / 60.0)
    if rate_fpm > VERTICAL_TREND_THRESHOLD_FPM:
        return "climbing"
    if rate_fpm < -VERTICAL_TREND_THRESHOLD_FPM:
        return "descending"
    return "level"


async def poll_once(provider: ADSBProvider) -> None:
    tails = await _tracked_tail_numbers()
    if not tails:
        return
    positions = await provider.get_positions(tails)

    async with SessionLocal() as session:
        aircraft_by_tail = {
            a.tail_number: a
            for a in (await session.execute(select(Aircraft).where(Aircraft.tail_number.in_(tails)))).scalars()
        }
        # Fetched before this cycle's inserts, so it's genuinely the *previous*
        # position, not the one being written in this same loop.
        prev_by_aircraft_id = await _latest_positions_by_aircraft_id(
            session, [a.id for a in aircraft_by_tail.values()]
        )
        open_sortie_by_aircraft_id = await _open_sorties_by_aircraft_id(
            session, [a.id for a in aircraft_by_tail.values()]
        )
        for pos in positions:
            aircraft = aircraft_by_tail.get(pos.tail_number)
            if aircraft is None:
                continue
            # Opportunistic icao24 backfill (added 2026-10-24 for app/adsb/opensky.py,
            # which can only filter by icao24, not registration) -- any provider whose
            # raw payload happens to include "hex" fills this in the first time we see
            # it, no separate import/backfill job needed.
            if aircraft.icao24 is None:
                hex_val = (pos.raw or {}).get("hex")
                if hex_val:
                    aircraft.icao24 = hex_val.strip().lower()
            vertical_trend = _vertical_trend(prev_by_aircraft_id.get(aircraft.id), pos.altitude_ft, pos.ts_utc)
            row = Position(
                aircraft_id=aircraft.id,
                ts_utc=pos.ts_utc,
                location=from_shape(Point(pos.longitude, pos.latitude), srid=4326),
                altitude_ft=pos.altitude_ft,
                ground_speed_kt=pos.ground_speed_kt,
                heading_deg=pos.heading_deg,
                source=PositionSource(provider.name) if provider.name in PositionSource._value2member_map_ else PositionSource.other,
                raw=pos.raw,
            )
            session.add(row)
            await manager.broadcast_position(
                {
                    "type": "position",
                    "tail_number": pos.tail_number,
                    "callsign": pos.callsign,
                    "ts_utc": pos.ts_utc.isoformat(),
                    "latitude": pos.latitude,
                    "longitude": pos.longitude,
                    "altitude_ft": pos.altitude_ft,
                    "ground_speed_kt": pos.ground_speed_kt,
                    "heading_deg": pos.heading_deg,
                    "vertical_trend": vertical_trend,
                }
            )
            await _detect_takeoff_or_landing(
                session, open_sortie_by_aircraft_id.get(aircraft.id), prev_by_aircraft_id.get(aircraft.id), pos, row
            )
        await heuristics.sweep_pending_landing_confirmations(session, datetime.now(timezone.utc))
        await session.commit()


async def _detect_takeoff_or_landing(session, sortie, prev, pos, row) -> None:
    """Dispatches one position sample to app.ingestion.heuristics, gated on
    the open sortie's own state -- at most one of the two can ever apply for
    a given sortie at a time (see Sortie.takeoff_event_id/landing_event_id).
    No-ops if there's no open sortie for this aircraft at all."""
    if sortie is None:
        return
    if sortie.engine_start_event_id is not None and sortie.takeoff_event_id is None:
        # Re-fetch+lock the Sortie row immediately before evaluating: two
        # providers' poll_once() calls can genuinely interleave here (see
        # app/main.py's one asyncio.create_task per provider), and this is
        # the only real protection against double-firing a takeoff -- unlike
        # landing candidates, there's no DB-level unique constraint backstop
        # on TrackingEvent itself. Re-check the gate AFTER the lock, since
        # the other transaction may have just set takeoff_event_id while we
        # were waiting for it.
        locked_sortie = (
            await session.execute(select(Sortie).where(Sortie.id == sortie.id).with_for_update())
        ).scalar_one()
        if locked_sortie.takeoff_event_id is None:
            await heuristics.evaluate_takeoff(session, locked_sortie, prev, pos, row)
    elif sortie.takeoff_event_id is not None and sortie.landing_event_id is None:
        await heuristics.evaluate_landing_candidate(session, sortie, prev, pos, row)


async def run_poll_loop(
    provider: ADSBProvider, interval_seconds: int | None = None, initial_delay_seconds: float = 0
) -> None:
    interval = interval_seconds if interval_seconds is not None else settings.adsb_poll_interval_seconds
    # Phase offset (REQUIREMENTS.md 3.5, added 2026-10-24) -- without this, two
    # providers on the same interval both fire their first poll_once() at app
    # startup and stay in lockstep forever (both landing at t=0, 30, 60s...),
    # wasting the second provider's redundancy: a tail covered by both only ever
    # gets updated at the slower effective rate, not the interleaved one. A
    # one-time offset before the loop starts is enough; the periodic sleep below
    # preserves the stagger indefinitely.
    if initial_delay_seconds:
        await asyncio.sleep(initial_delay_seconds)
    while True:
        try:
            await poll_once(provider)
        except Exception:
            logger.exception("ADS-B poll cycle failed (%s)", provider.name)
        await asyncio.sleep(interval)
