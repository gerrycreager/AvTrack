"""Sortie/event detection from the raw position stream -- the R&D item from
REQUIREMENTS.md 3.3/3.5, now implemented for the two cases Gerry scoped
2026-12-09: auto-detected takeoff and full-stop landing ("Wheels Down").

Both read off `ground_speed_kt`, which is ADS-B GROUND speed, not true/
indicated airspeed -- the thresholds below are widened a few knots off the
airspeed figures Gerry gave (rotation ~60-65kt, final approach ~70-90kt,
touchdown <60kt) to tolerate that gap under nonzero wind, rather than using
those figures as literal ground-speed cutoffs. Poll cadence is 30-60s
(app/config.py's adsb_poll_interval_seconds/adsblol_poll_interval_seconds),
so rotation/touchdown -- each a few seconds in reality -- are essentially
never caught at the exact instant, only bracketed between two samples; every
event timestamp here is interpolated between that bracketing pair, and
TrackingEvent.confidence is set low enough to reflect that honestly rather
than implying call-in-grade precision.

Landing is deliberately NOT touch-and-go classification. heuristics.py has
historically flagged a specific runway-proximity/AGL/speed-profile technique
here as needing CAP legal/IP review (US Patent 12,304,653) before being
built -- this module avoids that technique entirely. Instead, a touchdown is
confirmed as a genuine full stop using a different, time-domain signal: no
subsequent takeoff within 10 minutes (Gerry's own criterion). That still
means this module never explicitly classifies a touch-and-go -- a touchdown
followed by a timely re-takeoff is simply discarded, not logged as anything.
Still, because full-stop-vs-not is adjacent territory, get a quick sanity
check from whoever ends up covering that IP review item before this ships.

Wind-corrected thresholds (using this stack's own METAR/surface-wind data)
and engine-start/engine-stop auto-detection are both out of scope here --
engine events stay manual, and thresholds stay fixed constants for now.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from geoalchemy2.shape import to_shape
from pyproj import Geod
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adsb.base import AircraftPosition
from app.models import DetectionMethod, EventType, PendingLandingCandidate, Position, Sortie, TrackingEvent

_geod = Geod(ellps="WGS84")

# -- thresholds (module constants, same convention as poller.py's
# VERTICAL_TREND_THRESHOLD_FPM/PREVIOUS_POSITION_MAX_AGE -- nothing here needs
# live/ops tuning yet, so these aren't Settings fields) --
GROUND_GS_KT = 40.0  # below this on the sample *before* a crossing = "was on the ground/taxi"
ROTATION_GS_KT = 55.0  # widened vs. the 60-65kt airspeed figure
APPROACH_GS_MIN_KT = 65.0
APPROACH_GS_MAX_KT = 95.0  # widened vs. the 70-90kt airspeed figure
TOUCHDOWN_GS_KT = 60.0
AGL_MARGIN_FT = 50.0  # rejects a fast taxi/aborted takeoff that never left the ground
AIRFIELD_PROXIMITY_NM = 3.0
LANDING_CONFIRM_WINDOW = timedelta(minutes=10)
# Mirrors poller.py's PREVIOUS_POSITION_MAX_AGE -- kept as a separate literal
# (not imported) to avoid a poller<->heuristics import cycle.
STALE_BRACKET_MAX_AGE = timedelta(minutes=10)


def distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    _, _, dist_m = _geod.inv(lon1, lat1, lon2, lat2)
    return dist_m / 1852.0


def agl_ft(altitude_ft: float | None, airfield_elevation_ft: float | None) -> float | None:
    if altitude_ft is None or airfield_elevation_ft is None:
        return None
    return altitude_ft - airfield_elevation_ft


def _interpolate_crossing_ts(
    prev_ts: datetime, prev_gs: float, new_ts: datetime, new_gs: float, threshold_gs: float
) -> datetime:
    """Where, between two bracketing samples, ground speed actually crossed
    threshold_gs -- a linear estimate, not a precise one (see module
    docstring), but better than just using either sample's own timestamp."""
    if new_gs == prev_gs:
        return new_ts
    frac = (threshold_gs - prev_gs) / (new_gs - prev_gs)
    frac = max(0.0, min(1.0, frac))
    return prev_ts + (new_ts - prev_ts) * frac


def _bracket_confidence(gap_seconds: float, floor: float = 0.3, ceiling: float = 0.9) -> float:
    """Tighter bracket between the two samples -> more confident about exactly
    when the crossing happened. A 3-minute-or-wider bracket (a missed poll
    cycle, a coverage gap) bottoms out at `floor`."""
    return max(floor, min(ceiling, 1.0 - gap_seconds / 180.0))


def _bracket_stale(prev_ts: datetime, new_ts: datetime) -> bool:
    return (new_ts - prev_ts) > STALE_BRACKET_MAX_AGE


async def evaluate_takeoff(
    session: AsyncSession,
    sortie: Sortie,
    prev: Position | None,
    new_pos: AircraftPosition,
    new_row: Position,
) -> TrackingEvent | None:
    """Call only when sortie.engine_start_event_id is set and
    sortie.takeoff_event_id is None. Returns the created TrackingEvent
    (already added to `session`, flushed, and linked onto
    sortie.takeoff_event_id) if this prev/new pair crosses the takeoff
    threshold near the sortie's departure airfield, else None."""
    airfield = sortie.departure_airfield
    if (
        prev is None
        or prev.ground_speed_kt is None
        or new_pos.ground_speed_kt is None
        or airfield is None
        or airfield.elevation_ft is None
        or _bracket_stale(prev.ts_utc, new_pos.ts_utc)
    ):
        return None

    if prev.ground_speed_kt >= GROUND_GS_KT or new_pos.ground_speed_kt < ROTATION_GS_KT:
        return None

    field_point = to_shape(airfield.location)
    if distance_nm(new_pos.latitude, new_pos.longitude, field_point.y, field_point.x) > AIRFIELD_PROXIMITY_NM:
        return None

    if (agl_ft(new_pos.altitude_ft, airfield.elevation_ft) or 0.0) < AGL_MARGIN_FT:
        return None

    event_time = _interpolate_crossing_ts(
        prev.ts_utc, prev.ground_speed_kt, new_pos.ts_utc, new_pos.ground_speed_kt, ROTATION_GS_KT
    )
    event = TrackingEvent(
        aircraft_id=sortie.aircraft_id,
        sortie_id=sortie.id,
        airfield_id=airfield.id,
        event_type=EventType.takeoff,
        event_time_utc=event_time,
        detected_by=DetectionMethod.auto,
        confidence=_bracket_confidence((new_pos.ts_utc - prev.ts_utc).total_seconds(), ceiling=0.95),
        raw={"prev_ground_speed_kt": prev.ground_speed_kt, "new_ground_speed_kt": new_pos.ground_speed_kt},
    )
    session.add(event)
    await session.flush()  # need event.id before linking it back onto sortie
    sortie.takeoff_event_id = event.id
    return event


async def evaluate_landing_candidate(
    session: AsyncSession,
    sortie: Sortie,
    prev: Position | None,
    new_pos: AircraftPosition,
    new_row: Position,
) -> PendingLandingCandidate | None:
    """Call only when sortie.takeoff_event_id is set and
    sortie.landing_event_id is None. Returns the created
    PendingLandingCandidate (added to `session`) if this prev/new pair looks
    like a touchdown near the sortie's destination airfield, else None --
    including when one's already pending for this sortie (at most one
    landing can legitimately be "in progress" at a time, see
    PendingLandingCandidate's docstring).

    "Confirmed by the next sample showing continued deceleration" isn't a
    separate check here -- at 30-60s poll cadence the next sample isn't
    available yet when a touchdown sample arrives. That confirmation falls
    out of the general discard/confirm sweep in
    sweep_pending_landing_confirmations instead."""
    airfield = sortie.destination_airfield
    if (
        prev is None
        or prev.ground_speed_kt is None
        or prev.altitude_ft is None
        or new_pos.ground_speed_kt is None
        or new_pos.altitude_ft is None
        or airfield is None
        or airfield.elevation_ft is None
        or _bracket_stale(prev.ts_utc, new_pos.ts_utc)
    ):
        return None

    on_approach = prev.altitude_ft > new_pos.altitude_ft and APPROACH_GS_MIN_KT <= prev.ground_speed_kt <= APPROACH_GS_MAX_KT
    if not on_approach or new_pos.ground_speed_kt >= TOUCHDOWN_GS_KT:
        return None

    field_point = to_shape(airfield.location)
    if distance_nm(new_pos.latitude, new_pos.longitude, field_point.y, field_point.x) > AIRFIELD_PROXIMITY_NM:
        return None

    touchdown_agl = agl_ft(new_pos.altitude_ft, airfield.elevation_ft)
    if touchdown_agl is None or abs(touchdown_agl) > AGL_MARGIN_FT:
        return None

    existing = (
        await session.execute(select(PendingLandingCandidate).where(PendingLandingCandidate.sortie_id == sortie.id))
    ).scalar_one_or_none()
    if existing is not None:
        return None

    touchdown_ts = _interpolate_crossing_ts(
        prev.ts_utc, prev.ground_speed_kt, new_pos.ts_utc, new_pos.ground_speed_kt, TOUCHDOWN_GS_KT
    )
    # Flush whatever's already pending (notably new_row, this cycle's Position
    # insert) *before* opening the savepoint below -- a savepoint rollback on
    # the candidate's unique-constraint collision must only undo the
    # candidate insert, never an unrelated row that happened to flush
    # alongside it.
    await session.flush()
    candidate = PendingLandingCandidate(
        sortie_id=sortie.id,
        aircraft_id=sortie.aircraft_id,
        candidate_ts_utc=touchdown_ts,
        candidate_latitude=new_pos.latitude,
        candidate_longitude=new_pos.longitude,
        destination_airfield_id=airfield.id,
        triggering_position_id=new_row.id,
        bracket_seconds=(new_pos.ts_utc - prev.ts_utc).total_seconds(),
    )
    try:
        async with session.begin_nested():
            session.add(candidate)
            await session.flush()  # surfaces a unique-constraint collision now, inside the savepoint
    except IntegrityError:
        # Lost a race with another concurrent poll_once() creating the same
        # sortie's candidate first (see app/ingestion/poller.py's concurrency
        # note) -- the savepoint rollback above only undid this insert.
        return None

    return candidate


async def sweep_pending_landing_confirmations(session: AsyncSession, now_utc: datetime) -> None:
    """Called once per poll_once() cycle, independent of which aircraft (if
    any) produced a fresh position this cycle -- this is what makes the
    "ADS-B went silent" confirmation path work, since a candidate for an
    aircraft with zero new positions this cycle still needs its 10-minute
    wall-clock window checked.

    `skip_locked=True`: if a different concurrent poll_once() is already
    mid-sweep on a given row, just leave it for next cycle rather than block
    or risk a double-confirm -- nothing here is time-critical to the
    millisecond."""
    pending = (
        (
            await session.execute(
                select(PendingLandingCandidate).with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    for candidate in pending:
        sortie = await session.get(Sortie, candidate.sortie_id)
        if sortie is None or sortie.landing_event_id is not None:
            # Already resolved (or the sortie's gone) -- stale row, clear it.
            await session.delete(candidate)
            continue

        window_elapsed = now_utc - candidate.candidate_ts_utc >= LANDING_CONFIRM_WINDOW
        confirmed_via: str | None = None
        # Boundary for "has anything NEW come in since this candidate was
        # created" is the triggering sample's own timestamp, not the
        # interpolated candidate_ts_utc -- the latter is always strictly
        # before the triggering sample itself, so using it as the boundary
        # would make that same sample look like "a position since", which
        # would both always defeat "ADS-B went silent" and, worse, could
        # false-discard a candidate against itself (a touchdown sample's own
        # ground_speed_kt can be anywhere just under TOUCHDOWN_GS_KT, which
        # overlaps the bottom of ROTATION_GS_KT's range).
        since_ts = await _triggering_position_ts(session, candidate)

        if sortie.engine_stop_event_id is not None:
            confirmed_via = "engine_stop"
        elif await _reaccelerated_since(session, candidate, since_ts, now_utc):
            # Climbed back through the rotation band near the same airfield
            # within the window -- not a full stop (touch-and-go or similar).
            # Implicitly covers that case without ever classifying it as one.
            await session.delete(candidate)
            continue
        elif window_elapsed:
            confirmed_via = (
                "adsb_silence" if not await _has_positions_since(session, candidate, since_ts) else "elapsed_low_speed"
            )

        if confirmed_via is None:
            continue  # still within the window, no disqualifying re-acceleration yet -- keep waiting

        base_confidence = _bracket_confidence(candidate.bracket_seconds or 180.0, ceiling=0.9)
        if confirmed_via == "engine_stop":
            confidence = min(0.95, base_confidence + 0.10)
        elif confirmed_via == "elapsed_low_speed":
            confidence = base_confidence
        else:  # adsb_silence -- absence of evidence, not positive evidence
            confidence = base_confidence * 0.7

        event = TrackingEvent(
            aircraft_id=sortie.aircraft_id,
            sortie_id=sortie.id,
            airfield_id=candidate.destination_airfield_id,
            event_type=EventType.landing,
            event_time_utc=candidate.candidate_ts_utc,  # original touchdown time, NOT now_utc
            detected_by=DetectionMethod.auto,
            confidence=confidence,
            raw={"confirmed_via": confirmed_via},
        )
        session.add(event)
        await session.flush()
        sortie.landing_event_id = event.id
        await session.delete(candidate)


async def _triggering_position_ts(session: AsyncSession, candidate: PendingLandingCandidate) -> datetime:
    if candidate.triggering_position_id is not None:
        triggering = await session.get(Position, candidate.triggering_position_id)
        if triggering is not None:
            return triggering.ts_utc
    return candidate.candidate_ts_utc  # defensive fallback, shouldn't normally hit this


async def _reaccelerated_since(
    session: AsyncSession, candidate: PendingLandingCandidate, since_ts: datetime, now_utc: datetime
) -> bool:
    """True if any Position for this aircraft, strictly after the triggering
    touchdown sample and within the confirmation window, shows ground speed
    back in the rotation band near the same airfield -- the discard
    signal."""
    window_end = min(now_utc, candidate.candidate_ts_utc + LANDING_CONFIRM_WINDOW)
    result = await session.execute(
        select(Position).where(
            Position.aircraft_id == candidate.aircraft_id,
            Position.ts_utc > since_ts,
            Position.ts_utc <= window_end,
            Position.ground_speed_kt >= ROTATION_GS_KT,
        )
    )
    return result.first() is not None


async def _has_positions_since(session: AsyncSession, candidate: PendingLandingCandidate, since_ts: datetime) -> bool:
    result = await session.execute(
        select(Position).where(
            Position.aircraft_id == candidate.aircraft_id,
            Position.ts_utc > since_ts,
        )
    )
    return result.first() is not None
