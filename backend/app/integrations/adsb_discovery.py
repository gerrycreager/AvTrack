"""Shared adsb.lol point-radius query + CAP/PARD callsign matching + upsert logic
(REQUIREMENTS.md 3.1, extracted 2026-10-14). Used by both scripts/discover_cap_callsigns.py
(the slow 22-point CONUS sweep) and app/ingestion/ao_discovery_poller.py (the fast
poller scoped to the live OperationsArea) -- extracted here so both stay in sync on
the CAP/PARD regex and upsert shape instead of carrying two copies that can drift.

See scripts/discover_cap_callsigns.py's original module docstring for the full
history/rationale (adsb.lol's point-radius endpoint, its undocumented rate limit,
the UA-fingerprinting 403, the "candidate list, not auto-promoted" design) -- not
repeated here.

PARD callsigns follow the same numeric-suffix shape as CAP's, just a different
prefix word (confirmed with Gerry 2026-10-14): "PARD123", "PARD 123", etc.

RCANE replaced PARD as CAP-USAF's tasking callsign (Gerry, 2026-12-21) -- PARD is
retired going forward but still matched here so historical PARD sightings already
in the DB keep resolving correctly.
"""

import logging
import math
from datetime import datetime, timedelta, timezone

import httpx
import re
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.adsb import rate_limit
from app.db import SessionLocal
from app.models import Aircraft, DiscoveredCallsign

logger = logging.getLogger(__name__)

ADSB_LOL_BASE_URL = "https://api.adsb.lol"
# httpx's default User-Agent gets a flat 403 from this host's Cloudflare (same
# fingerprinting issue documented in app/adsb/adsb_lol.py) -- any normal-looking UA
# clears it.
ADSB_LOL_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
# adsb.lol's point-radius endpoint caps the radius at 250nm.
ADSB_LOL_MAX_RADIUS_NM = 250

CALLSIGN_RE = re.compile(r"^(CAP|PARD|RCANE)\s?\d+$", re.IGNORECASE)

# Staleness cutoff for the discovered-candidates list (REQUIREMENTS.md 3.1, added
# 2026-10-18). Found live: list_discovered never filtered by recency at all, so a
# sighting nobody got around to dismissing lingered forever -- of 194 undismissed
# rows checked live, the oldest was 33 days stale and only 60 were under 24h old.
# Per Gerry, 12h is reasonable for "is this still a live concern." Shared here (not
# just app/api/discovered.py) so refresh_known_candidates also stops spending
# adsb.lol calls keeping a row fresh that's already aged out of being shown anywhere.
CANDIDATE_STALE_CUTOFF = timedelta(hours=12)


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=ADSB_LOL_BASE_URL,
        timeout=10.0,
        headers={"User-Agent": ADSB_LOL_USER_AGENT},
    )


async def fetch_point(client: httpx.AsyncClient, lat: float, lon: float, radius_nm: float) -> list[dict]:
    if rate_limit.adsb_lol.blocked():
        return []
    radius = min(int(radius_nm), ADSB_LOL_MAX_RADIUS_NM)
    try:
        resp = await client.get(f"/v2/point/{lat}/{lon}/{radius}")
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            rate_limit.adsb_lol.on_429()
        logger.warning("adsb.lol point query failed for (%s, %s, %snm)", lat, lon, radius, exc_info=True)
        return []
    except Exception:
        logger.warning("adsb.lol point query failed for (%s, %s, %snm)", lat, lon, radius, exc_info=True)
        return []
    rate_limit.adsb_lol.on_success()
    return resp.json().get("ac") or []


def extract_matches(aircraft_list: list[dict]) -> list[dict]:
    matches = []
    for ac in aircraft_list:
        flight = (ac.get("flight") or "").strip()
        reg = (ac.get("r") or "").strip().upper()
        if not flight or not reg:
            continue
        m = CALLSIGN_RE.match(flight)
        if m:
            # alt_baro is either a number of feet or the literal string "ground"
            # (same quirk handled in app/adsb/adsb_lol.py) -- normalized here since
            # this feeds a plain Float column, not passed through as Any.
            alt_baro = ac.get("alt_baro")
            matches.append(
                {
                    "tail": reg,
                    "callsign": flight.upper(),
                    "lat": ac.get("lat"),
                    "lon": ac.get("lon"),
                    "source_label": m.group(1).upper(),
                    "altitude_ft": 0.0 if alt_baro == "ground" else alt_baro,
                    "ground_speed_kt": ac.get("gs"),
                    "heading_deg": ac.get("track"),
                }
            )
    return matches


async def upsert_matches(matches: list[dict]) -> int:
    """Upserts into discovered_callsigns, skipping any tail already a real,
    *active* Aircraft row. Never clears dismissed_at on a re-sighting -- see
    DiscoveredCallsign's docstring for why a dismissed candidate must stay
    dismissed through further sightings.

    Deliberately scoped to active=True (fixed 2026-10-18): the Aircraft table
    also holds ~549 active=False rows from a bulk-seeded nationwide CAP
    tail/callsign reference list. Treating those as "already known" silently
    hid real, currently-flying CAP aircraft (confirmed live: N817CP / CAP3531
    near Tulsa OK) from the discovery-candidates list, since an inactive tail
    was never offered for approval and never polled by the tracked-map poller
    either. An inactive-but-matched tail is now treated the same as a brand-new
    unknown tail -- it gets a DiscoveredCallsign row so a human can approve it,
    which (see app/api/discovered.py's approve_discovered) flips Aircraft.active
    back to True."""
    if not matches:
        return 0
    async with SessionLocal() as session:
        known_tails = set(
            (await session.execute(select(Aircraft.tail_number).where(Aircraft.active.is_(True)))).scalars()
        )
        new_count = 0
        for m in matches:
            tail = m["tail"]
            if tail in known_tails:
                continue  # already a real Aircraft row -- nothing to discover
            stmt = (
                pg_insert(DiscoveredCallsign)
                .values(
                    tail_number=tail,
                    callsign=m["callsign"],
                    source_label=m["source_label"],
                    last_latitude=m["lat"],
                    last_longitude=m["lon"],
                    last_altitude_ft=m["altitude_ft"],
                    last_ground_speed_kt=m["ground_speed_kt"],
                    last_heading_deg=m["heading_deg"],
                )
                .on_conflict_do_update(
                    constraint="uq_discovered_tail_callsign",
                    set_={
                        "last_seen_at": func.now(),
                        "sample_count": DiscoveredCallsign.sample_count + 1,
                        "last_latitude": m["lat"],
                        "last_longitude": m["lon"],
                        "last_altitude_ft": m["altitude_ft"],
                        "last_ground_speed_kt": m["ground_speed_kt"],
                        "last_heading_deg": m["heading_deg"],
                    },
                )
            )
            await session.execute(stmt)
            new_count += 1
        await session.commit()
    return new_count


async def fetch_registrations(client: httpx.AsyncClient, tails: list[str]) -> list[dict]:
    """Bulk /v2/reg/ lookup -- same one-call-per-cycle batching as
    app/adsb/adsb_lol.py's registered-aircraft poller (that module's docstring has
    the full rationale: per-tail calls hit adsb.lol's undocumented rate limit after
    ~2 requests, batching into one comma-separated call per cycle sidesteps it)."""
    if not tails:
        return []
    if rate_limit.adsb_lol.blocked():
        return []
    try:
        resp = await client.get(f"/v2/reg/{','.join(tails)}")
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            rate_limit.adsb_lol.on_429()
        logger.warning("adsb.lol bulk reg lookup failed for %d tails", len(tails), exc_info=True)
        return []
    except Exception:
        logger.warning("adsb.lol bulk reg lookup failed for %d tails", len(tails), exc_info=True)
        return []
    rate_limit.adsb_lol.on_success()
    return resp.json().get("ac") or []


async def refresh_known_candidates() -> int:
    """Keeps already-discovered, not-yet-dismissed candidates' position/altitude/
    speed/heading near-real-time via the same low-cost bulk /v2/reg/ lookup the
    registered-aircraft poller already uses -- instead of waiting for the slow
    22-point CONUS sweep to happen to revisit that tail's grid point (up to ~33min).

    Found live 2026-10-15: Gerry saw CAP161 updating on ADS-B Exchange within 60sec
    of real time, while AvTrack's own data for the same tail lagged by up to a full
    sweep lap -- confirmed via a direct adsb.lol query that adsb.lol itself already
    had the same sub-second-fresh data (`seen: 0.0`), so the bottleneck was purely
    this app's own poll strategy, not data availability. The slow sweep (and the
    AO-scoped poller) remain the only paths that discover a candidate nobody's seen
    *at all* yet; once a tail is in discovered_callsigns, this keeps it fresh the
    same way a registered tail already is.

    Deliberately does NOT re-run the CAP/PARD regex or promote anything -- only
    updates a row if the aircraft's current flight callsign still matches that row's
    stored callsign exactly, so a tail that's since started squawking a different
    callsign is left alone for the slow sweep to pick up as its own distinct
    candidate row, same as today.

    Skips rows older than CANDIDATE_STALE_CUTOFF (added 2026-10-18) -- no point
    spending an adsb.lol call keeping a candidate "fresh" that list_discovered has
    already aged out of showing anywhere; a re-sighting still revives it via the
    slow sweep/AO poller's own upsert_matches(), same as any other re-appearance."""
    cutoff = datetime.now(timezone.utc) - CANDIDATE_STALE_CUTOFF
    async with SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(DiscoveredCallsign).where(
                        DiscoveredCallsign.dismissed_at.is_(None), DiscoveredCallsign.last_seen_at >= cutoff
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0
        tails = list({r.tail_number for r in rows})
        async with new_client() as client:
            aircraft_list = await fetch_registrations(client, tails)
        by_tail = {}
        for ac in aircraft_list:
            reg = (ac.get("r") or "").strip().upper()
            if reg:
                by_tail[reg] = ac

        updated = 0
        for row in rows:
            ac = by_tail.get(row.tail_number)
            if ac is None:
                continue
            flight = (ac.get("flight") or "").strip().upper()
            if flight != row.callsign.strip().upper():
                continue
            alt_baro = ac.get("alt_baro")
            row.last_seen_at = datetime.now(timezone.utc)
            row.sample_count += 1
            row.last_latitude = ac.get("lat")
            row.last_longitude = ac.get("lon")
            row.last_altitude_ft = 0.0 if alt_baro == "ground" else alt_baro
            row.last_ground_speed_kt = ac.get("gs")
            row.last_heading_deg = ac.get("track")
            updated += 1
        await session.commit()
    return updated


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065  # Earth radius in nautical miles
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r_nm * math.asin(math.sqrt(a))
