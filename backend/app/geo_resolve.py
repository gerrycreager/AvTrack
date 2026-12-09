"""Shared location-resolution logic for every WaypointLocationMethod, used by
both app/api/sorties.py (the authoritative server-side resolve-on-submit path,
_resolve_location()) and app/api/locate.py (live preview endpoints the
frontend calls before a comms-log submit). Pulled into one module 2026-12-09
while adding icao/landmark/bearing_distance so mgrs's parsing (previously
duplicated between those two files) and the three new methods aren't each
implemented twice.

Every resolver returns (lat, lon, display_name) -- display_name is what the
caller actually matched (e.g. a gazetteer place's official "name, STATE", or
an airfield's full name), shown back to the user as the accountability check
for a geocoded/computed method before it's logged. For icao/mgrs/latlon,
where the match is unambiguous, display_name is still returned for a
consistent preview UI, it's just less interesting.
"""

import re

import mgrs
from geoalchemy2.shape import to_shape
from pyproj import Geod
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Airfield, GazetteerPlace, NavAid

_mgrs = mgrs.MGRS()
_geod = Geod(ellps="WGS84")

# Common radio-call prefixes people actually say before a place name --
# stripped so "over Monument, CO" and "Monument, CO" resolve the same way.
_LANDMARK_PREFIX_RE = re.compile(r"^\s*(over|near|at)\s+", re.IGNORECASE)
# Optional trailing ", ST" two-letter state qualifier.
_STATE_SUFFIX_RE = re.compile(r"^(.*?),\s*([A-Za-z]{2})\s*$")


def resolve_mgrs(raw_input: str) -> tuple[float, float, str]:
    cleaned = raw_input.replace(" ", "").upper()
    try:
        lat, lon = _mgrs.toLatLon(cleaned)
    except Exception as exc:
        raise ValueError(f"Could not parse MGRS/USNG grid '{raw_input}': {exc}") from exc
    return lat, lon, cleaned


async def resolve_icao(session: AsyncSession, ident: str) -> tuple[float, float, str]:
    ident = ident.strip().upper()
    result = await session.execute(
        select(Airfield).where((Airfield.icao_id == ident) | (Airfield.faa_id == ident))
    )
    airfield = result.scalars().first()
    if airfield is None:
        raise LookupError(f"No airfield with identifier '{ident}'")
    point = to_shape(airfield.location)
    return point.y, point.x, airfield.name or ident


async def _find_reference_point(session: AsyncSession, ref_id: str) -> tuple[float, float, str]:
    """Shared by resolve_bearing_distance(): an ICAO airport first, then a
    NAVAID -- matching the user's own phrasing ("from an ICAO or NAVAID")."""
    try:
        return await resolve_icao(session, ref_id)
    except LookupError:
        pass
    ident = ref_id.strip().upper()
    result = await session.execute(select(NavAid).where(NavAid.ident == ident))
    navaid = result.scalars().first()
    if navaid is None:
        raise LookupError(f"'{ref_id}' is not a known ICAO airport or NAVAID identifier")
    point = to_shape(navaid.location)
    return point.y, point.x, navaid.name or ident


async def resolve_bearing_distance(
    session: AsyncSession, ref_id: str, distance_nm: float, bearing_true_deg: float
) -> tuple[float, float, str]:
    ref_lat, ref_lon, ref_name = await _find_reference_point(session, ref_id)
    # Geod.fwd takes lon, lat, forward azimuth (degrees, clockwise from true
    # north), distance in meters -- matches our "true bearing" convention
    # (no magnetic-variation lookup; stated explicitly in the UI label).
    distance_m = distance_nm * 1852.0
    lon, lat, _back_azimuth = _geod.fwd(ref_lon, ref_lat, bearing_true_deg, distance_m)
    display_name = f"{distance_nm:g}NM @{bearing_true_deg:03.0f}T from {ref_name}"
    return lat, lon, display_name


async def resolve_landmark(session: AsyncSession, text: str) -> tuple[float, float, str]:
    """Strips a leading over/near/at, parses an optional trailing ', ST'
    qualifier, then queries the GNIS gazetteer. Raises LookupError if nothing
    matches, or ValueError if the name is ambiguous without a state (the
    caller should surface ValueError as "add a state", not a silent guess)."""
    cleaned = _LANDMARK_PREFIX_RE.sub("", text).strip()
    state = None
    m = _STATE_SUFFIX_RE.match(cleaned)
    if m:
        cleaned, state = m.group(1).strip(), m.group(2).upper()

    query = select(GazetteerPlace).where(func.lower(GazetteerPlace.name) == cleaned.lower())
    if state:
        query = query.where(GazetteerPlace.state == state)
    result = await session.execute(query)
    matches = result.scalars().all()

    if not matches:
        raise LookupError(
            f"No place named '{cleaned}'" + (f" in {state}" if state else "") + " found in the gazetteer"
        )
    if len(matches) > 1:
        # Populated Place wins a tie (matches the common case: "over
        # Monument, CO" means the town, not a nearby summit/lake of the
        # same name) -- otherwise this is a genuine ambiguity.
        populated = [p for p in matches if p.feature_class == "Populated Place"]
        if len(populated) == 1:
            matches = populated
        elif not state:
            states = sorted({p.state for p in matches if p.state})
            raise ValueError(
                f"'{cleaned}' matches {len(matches)} places ({', '.join(states)}) -- add a state, e.g. '{cleaned}, CO'"
            )
        # Still ambiguous even with a state given (rare: same name, same
        # state, different feature classes, none of them Populated Place) --
        # take the first deterministically rather than erroring further.
    place = matches[0]
    point = to_shape(place.location)
    display_name = f"{place.name}, {place.county + ', ' if place.county else ''}{place.state}"
    return point.y, point.x, display_name
