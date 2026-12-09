"""Core schema. Shared between Phase 1 (single backend) and, unchanged, the Phase 2
server -- see REQUIREMENTS.md section 2.

Event logging follows the append-only + overlay pattern required in REQUIREMENTS.md
3.3: `TrackingEvent` rows are never mutated once written (auto-detected or via the
"NOW" button). A user correction to a time/field is recorded as an `EventEdit` layered
on top, so the raw detection is always recoverable.
"""

import enum
import uuid
from datetime import datetime

from geoalchemy2 import Geometry
from sqlalchemy import JSON, DateTime, Enum, Float, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


class Aircraft(Base):
    """One row per tail number. Populated/refreshed from the monthly callsign<->tail
    CSV import -- see scripts/import_callsign_tails.py and REQUIREMENTS.md open
    question 1.

    `callsign` here is the *primary/routine* callsign only, kept for quick display
    without a join. It is NOT the sole identity key for a tail: per Gerry
    (2026-09-13), a PARD tasking is a callsign change in the same aircraft's
    transponder, not a different aircraft -- the same tail_number can legitimately be
    associated with more than one callsign over time (its routine CAP callsign, and a
    PARD callsign when tasked that way). See `AircraftCallsign` for the full set of
    callsigns a tail is known to answer to; anything doing identity lookup by callsign
    (see api/aircraft.py resolve_tracked_list) must check that table, not just this
    single field. Live display (datablocks, sortie panel) is unaffected by any of this
    since it already shows whatever callsign the ADS-B feed currently reports, not a
    stored one -- and the "unlisted aircraft" highlighting keys off tail_number, not
    callsign, so it's also already safe."""

    __tablename__ = "aircraft"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tail_number: Mapped[str] = mapped_column(String(10), unique=True, index=True)
    callsign: Mapped[str | None] = mapped_column(String(20), index=True)
    callsign_prefix: Mapped[str | None] = mapped_column(String(10), index=True)
    aircraft_type: Mapped[str | None] = mapped_column(String(20))
    wing: Mapped[str | None] = mapped_column(String(10))
    # Pre-fills the PIC field on the Start Sortie form for this tail (REQUIREMENTS.md
    # 3.3, added 2026-09-13, per Gerry: "build in the ability to read a column header
    # with pilot (or instructor) and populate that with callsigns and tails"). A
    # default, not a record of who actually flew -- the per-sortie pic_name on Sortie
    # is still what's actually logged and is independently editable at Start Sortie
    # time.
    default_pic_name: Mapped[str | None] = mapped_column(String(100))
    # ICAO 24-bit transponder address (hex, e.g. "ac6703") -- added 2026-10-24 for
    # app/adsb/opensky.py, which (unlike adsb.lol/FlightAware) can only filter
    # /states/all by this, not by registration. Never provided by any import source
    # we have; opportunistically backfilled from any provider's raw position data
    # that happens to include it (adsb.lol always does) -- see poller.py's
    # poll_once(). Null until a tail is actually seen at least once by such a
    # provider, so OpenSky coverage lags adsb.lol's for a never-before-seen tail.
    icao24: Mapped[str | None] = mapped_column(String(6), index=True)
    active: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    positions: Mapped[list["Position"]] = relationship(back_populates="aircraft")
    events: Mapped[list["TrackingEvent"]] = relationship(back_populates="aircraft")
    callsigns: Mapped[list["AircraftCallsign"]] = relationship(back_populates="aircraft", lazy="selectin")


class AircraftCallsign(Base):
    """Every callsign a tail is known to answer to -- routine CAP callsign, PARD
    callsign, or any other. See the note on Aircraft.callsign above for why this
    exists as a separate table rather than a single field."""

    __tablename__ = "aircraft_callsigns"

    id: Mapped[uuid.UUID] = _uuid_pk()
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    callsign: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    label: Mapped[str | None] = mapped_column(String(20))  # e.g. "CAP", "PARD" -- informational only

    aircraft: Mapped["Aircraft"] = relationship(back_populates="callsigns")


class Airfield(Base):
    """From FAA NASR (REQUIREMENTS.md open question 2 -- decided: NASR). No
    surface/length filter is applied at import time per CAPR 70-1 9.11.2.5.1.4 (TOLD
    verification governs, not a fixed minimum); `hard_surface`/`runway_length_ft` are
    kept so heuristics (e.g. touch-and-go eligibility, CAPR 9.11.2.5.1.5: hard surface
    >= 3000 ft) can filter per-use rather than at import."""

    __tablename__ = "airfields"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # Wider than the nominal 3-4 char FAA/ICAO identifier length -- source data
    # (OurAirports local_code, in particular) isn't always that strictly formatted.
    icao_id: Mapped[str | None] = mapped_column(String(10), index=True)
    faa_id: Mapped[str | None] = mapped_column(String(10), index=True)
    name: Mapped[str | None] = mapped_column(String(100))
    location: Mapped[str] = mapped_column(Geometry(geometry_type="POINT", srid=4326))
    elevation_ft: Mapped[float | None] = mapped_column(Float)
    longest_runway_ft: Mapped[float | None] = mapped_column(Float)
    hard_surface_available: Mapped[bool | None] = mapped_column()
    # From NASR OWNERSHIP_TYPE_CODE (MA/MN/MR/CG). Drives label tier 1 -- see
    # app/api/airfields.py compute_tier(), matching the tiering convention already
    # established in CAP WxCOP's airport_tiers_endpoint.py.
    is_military: Mapped[bool] = mapped_column(default=False)
    # FAA's own commercial-service hub classification (L/M/S/N -- Large/Medium/
    # Small/Nonhub, by share of total US enplanements), from the annual CY
    # Enplanements report -- see scripts/import_faa_hub_classification.py. Added
    # 2026-09-14 to replace a "paved runway >= 8000ft" proxy for tier 2 ("major
    # air carrier hub") after Gerry caught it live: that threshold actually pulled
    # in 334 airfields nationally, most of them not hubs at all (former military
    # fields, high-altitude GA fields needing longer runways, logistics/test
    # strips) -- runway length alone doesn't mean airline traffic. Nullable: most
    # airfields (GA/non-commercial) have no hub classification at all, which is a
    # real, expected value here, not missing data.
    hub_type: Mapped[str | None] = mapped_column(String(1))


class NavAid(Base):
    """FAA NASR NAVAIDs (VOR/VORTAC/NDB/TACAN/etc.), added 2026-12-09 as the
    reference-point dataset `bearing_distance` waypoints need (the thing
    WaypointLocationMethod's old docstring flagged as the reason that
    method was deferred back on 2026-09-13). Imported from the *same* NASR
    28-day subscription extract already pulled for Airfield -- see
    scripts/import_nasr_navaids.py (parses NAV_BASE.csv, mirrors
    import_nasr_airfields.py's shape/upsert pattern)."""

    __tablename__ = "navaids"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # NASR NAV_ID -- not always a clean 3-4 char ICAO-style code (some TACAN/
    # NDB idents run longer), so sized the same as Airfield.icao_id/faa_id.
    ident: Mapped[str] = mapped_column(String(10), index=True)
    name: Mapped[str | None] = mapped_column(String(100))
    nav_type: Mapped[str | None] = mapped_column(String(20))  # NASR NAV_TYPE, e.g. VOR/VORTAC/TACAN/NDB
    location: Mapped[str] = mapped_column(Geometry(geometry_type="POINT", srid=4326))


class GazetteerPlace(Base):
    """USGS GNIS (Geographic Names Information System) National File, added
    2026-12-09 for the `landmark` WaypointLocationMethod (e.g. "over
    Monument, CO") -- self-hosted per Gerry's decision, rather than a live
    external geocoding API, so comms logging has no network dependency or
    rate limit on this path. See scripts/import_usgs_gnis.py. `state` is the
    2-letter postal abbreviation, used to disambiguate GNIS's many duplicate
    place names (e.g. dozens of "Springfield"s) when the caller supplies one
    (app/geo_resolve.py's resolve_landmark())."""

    __tablename__ = "gazetteer_places"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # GNIS's own permanent FEATURE_ID -- the stable external key the
    # importer upserts on (same pattern as Airfield.faa_id/NavAid.ident),
    # rather than re-matching on name+state every re-run.
    gnis_id: Mapped[str] = mapped_column(String(10), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120), index=True)
    state: Mapped[str | None] = mapped_column(String(2), index=True)
    county: Mapped[str | None] = mapped_column(String(100))
    # GNIS FEATURE_CLASS, e.g. "Populated Place", "Summit", "Lake" -- see
    # import_usgs_gnis.py for the exact set imported. Populated Place is
    # preferred when a name+state match has more than one feature class.
    feature_class: Mapped[str] = mapped_column(String(30))
    location: Mapped[str] = mapped_column(Geometry(geometry_type="POINT", srid=4326))


class PositionSource(str, enum.Enum):
    flightaware = "flightaware"
    swim = "swim"  # FAA SWIM/FDPS, via the r815 relay -- see REQUIREMENTS.md 3.5
    adsb_lol = "adsb_lol"  # api.adsb.lol -- free/open raw ADS-B, see app/adsb/adsb_lol.py
    opensky = "opensky"  # OpenSky Network -- free/open raw ADS-B, see app/adsb/opensky.py
    adsb_fi = "adsb_fi"  # adsb.fi -- free/open raw ADS-B, see app/adsb/adsb_fi.py
    other = "other"


class Position(Base):
    """Raw ADS-B position reports. High volume -- this is the table a real
    time-series/partitioning strategy will eventually apply to, not a design decision
    for the scaffold stage."""

    __tablename__ = "positions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    location: Mapped[str] = mapped_column(Geometry(geometry_type="POINT", srid=4326))
    altitude_ft: Mapped[float | None] = mapped_column(Float)
    ground_speed_kt: Mapped[float | None] = mapped_column(Float)
    heading_deg: Mapped[float | None] = mapped_column(Float)
    source: Mapped[PositionSource] = mapped_column(Enum(PositionSource))
    raw: Mapped[dict | None] = mapped_column(JSON)

    aircraft: Mapped["Aircraft"] = relationship(back_populates="positions")


class EventType(str, enum.Enum):
    engine_start = "engine_start"
    takeoff = "takeoff"
    touch_and_go = "touch_and_go"
    landing = "landing"
    engine_stop = "engine_stop"
    # Sortie waypoint check-ins (REQUIREMENTS.md 3.3, added 2026-09-13) -- these
    # timestamps go through the same TrackingEvent/EventEdit append-only + overlay
    # mechanism as everything else here, per Gerry's explicit preference over a
    # separate/simpler mechanism just for these.
    in_grid = "in_grid"
    out_grid = "out_grid"
    ops_check = "ops_check"
    # Comms quick-select menu additions (REQUIREMENTS.md 3.3, added 2026-10-26,
    # per Gerry's radio-call vocabulary: "Find, PIREP, ... RTB" alongside the
    # existing types above). Same append-only TrackingEvent/EventEdit mechanism,
    # backed by SortieWaypoint the same way in_grid/out_grid/ops_check already
    # are -- see WaypointLocationMethod and SortieWaypoint below.
    find = "find"
    pirep = "pirep"
    rtb = "rtb"


class DetectionMethod(str, enum.Enum):
    auto = "auto"
    manual = "manual"  # includes the "NOW" button


class TrackingEvent(Base):
    """Append-only. Never update event_time_utc or delete a row here once it exists --
    corrections go in EventEdit. This table alone is CAP's flight-time-of-record audit
    trail (REQUIREMENTS.md 3.3/4).

    `sortie_id` (added 2026-09-14 per Gerry: "we need take-off and landing to a full
    stop associated with a sortie") links every event type to whichever sortie was
    open on that aircraft when it was logged -- not just waypoints, which already had
    this via SortieWaypoint. Nullable because not every event happens during an open
    sortie (e.g. engine_start itself, logged before the Sortie row exists yet -- see
    app/api/sorties.py create_sortie for the flush-then-link ordering)."""

    __tablename__ = "tracking_events"

    id: Mapped[uuid.UUID] = _uuid_pk()
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    sortie_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sorties.id"), index=True)
    airfield_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("airfields.id"))
    event_type: Mapped[EventType] = mapped_column(Enum(EventType))
    event_time_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    detected_by: Mapped[DetectionMethod] = mapped_column(Enum(DetectionMethod))
    confidence: Mapped[float | None] = mapped_column(Float)
    raw: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    aircraft: Mapped["Aircraft"] = relationship(back_populates="events")
    # lazy="selectin": default lazy-loading isn't safe under async SQLAlchemy (raises
    # MissingGreenlet if touched outside an explicit await) -- this relationship is
    # read in list_events without an explicit eager-load option, so it must not rely
    # on the caller remembering one.
    edits: Mapped[list["EventEdit"]] = relationship(back_populates="event", lazy="selectin")


class EventEdit(Base):
    """A user correction layered on a TrackingEvent. The event's *effective* time for
    display/reporting is the latest edit's new_value, if any; the original row is
    untouched."""

    __tablename__ = "event_edits"

    id: Mapped[uuid.UUID] = _uuid_pk()
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tracking_events.id"), index=True)
    field_name: Mapped[str] = mapped_column(String(50))
    old_value: Mapped[str | None] = mapped_column(String(200))
    new_value: Mapped[str] = mapped_column(String(200))
    edited_by: Mapped[str] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(String(500))
    edited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    event: Mapped["TrackingEvent"] = relationship(back_populates="edits")


class WaypointLocationMethod(str, enum.Enum):
    """How a SortieWaypoint's location was entered.

    `icao`/`landmark`/`bearing_distance` added 2026-12-09 per Gerry (comms
    logging needs to accept an ICAO site, a landmark name, or a
    distance/bearing from an ICAO airport or NAVAID, in addition to the
    three below). `named_point` is deliberately left unchanged -- it still
    means "free-text label, lat/lon entered manually, no geocoding" exactly
    as it always has, so existing rows keep their real meaning. `landmark`
    is the new, actually-geocoded method (see app/geo_resolve.py), not a
    replacement for `named_point`."""

    latlon = "latlon"
    mgrs = "mgrs"
    named_point = "named_point"  # free-text place name ("over Smithville"), lat/lon entered manually
    icao = "icao"  # raw_input is an ICAO/FAA airport identifier; resolved via Airfield
    landmark = "landmark"  # raw_input is a free-text place name; resolved via GazetteerPlace (USGS GNIS)
    bearing_distance = "bearing_distance"  # resolved via ref_id/distance_nm/bearing_true_deg against Airfield or NavAid


class Sortie(Base):
    """One sortie: engine start to engine stop (REQUIREMENTS.md 3.3, added
    2026-09-13 per Gerry, modeled on the RPP recorded-times spreadsheet CAP already
    uses). A new takeoff/landing/touch-and-go without an intervening engine stop is
    the *same* sortie, not a new one -- engine_stop_event_id stays null while a
    sortie is still in progress.

    Metadata (PIC, sortie/mission number) lives directly on this row -- not
    safety-critical in the same way a timestamp is, so no audit-trail overlay for
    these. The start/stop *times* are different: they're backed by the existing
    TrackingEvent/EventEdit append-only + correction-overlay mechanism (per Gerry's
    explicit preference) rather than plain fields here, so those specific
    corrections go through the same audit trail as every other tracked event.

    `takeoff_event_id`/`landing_event_id` (added 2026-09-14 per Gerry: "we need
    take-off and landing to a full stop associated with a sortie") follow the exact
    same pattern as engine_start/engine_stop. touch_and_go deliberately does NOT get
    a slot here ("touch and go isn't a normal entry" -- Gerry) -- it's an ordinary
    TrackingEvent attributed to this sortie via sortie_id, not a promoted milestone.
    `landing_event_id` is updated to the *latest* landing logged, not just the
    first -- covers the "stop and go" training case Gerry flagged (a real full stop
    on the runway, immediately followed by another takeoff, same sortie, no engine
    stop in between): each stop-and-go's landing overwrites this field, so it always
    reflects the most recent one, with the understanding (per Gerry, "this is
    something that could be handled in edits") that misattribution here is a manual
    correction, not something the write path needs to solve perfectly."""

    __tablename__ = "sorties"

    id: Mapped[uuid.UUID] = _uuid_pk()
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    # Added 2026-10-16 (per-user/per-mission work) -- nullable only because
    # existing rows predate Mission as a real entity; the backfill script
    # (scripts/backfill_legacy_mission.py) attaches them to a legacy Mission.
    # New sorties should always set this going forward.
    mission_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("missions.id"), index=True)
    sortie_number: Mapped[int | None] = mapped_column()
    # "Global variable for a given session" (Gerry) is a frontend convenience
    # (pre-fills new-sortie forms) -- stored per-sortie here so each record is
    # self-contained even if the convenience default changes mid-day.
    mission_number: Mapped[str | None] = mapped_column(String(50))
    pic_name: Mapped[str | None] = mapped_column(String(100))
    # The pilot's CAP ID (added 2026-10-26, REQUIREMENTS.md 3.3) -- separate from
    # pic_name, which stays free text for the human-readable record. This is the
    # authoritative identity check behind "a pilot should be able to edit the
    # times" (require_time_edit_permission, app/auth.py): matched against the
    # logged-in user's own User.cap_id, not by comparing names (unreliable --
    # nicknames, typos). Optional -- when not on file, the pilot-edit exception
    # just doesn't apply for that sortie.
    pic_cap_id: Mapped[str | None] = mapped_column(String(20))
    engine_start_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tracking_events.id"))
    engine_stop_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tracking_events.id"))
    takeoff_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tracking_events.id"))
    landing_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tracking_events.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Air Ops Status Board support (REQUIREMENTS.md 3.3/AOBD board, added 2026-10-01).
    # Grounded in the CAWG AOBD course's own worked example (ATD 10:20 + ETE 3.2hr ->
    # ETA 13:32): ETA is never typed in directly by an AOBD, it's computed as
    # ATD (engine_start_event) + ETE, so there's no stored "eta" field here, just the
    # ETE an aircrew reports at brief time. Single float hours (not an hours+minutes
    # pair like Ops Check fuel remaining) per Gerry's explicit choice, matching the
    # course's own ".1 = 6 minutes" convention literally rather than this app's usual
    # split-field pattern.
    ete_hours: Mapped[float | None] = mapped_column(Float)
    # AOBD override for the computed ETA (course's overdue-escalation step: "crew
    # called in and extended their ETA") -- takes precedence over
    # engine_start + ete_hours when set.
    eta_override_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Per-sortie override of the >10min-late overdue trigger -- the course's printed
    # board has "OPS NORMAL REQ'D EVERY ___" as a user-fillable blank, not a fixed
    # number. Null means use Settings.default_overdue_threshold_minutes (10).
    overdue_threshold_minutes: Mapped[int | None] = mapped_column()
    # Status-board "Assigned Area" column (course: what grid/route the crew is
    # working, written as a grid # or route name, not a geometry). Free text,
    # mutable like mission_number/pic_name -- not audit-trailed, it's metadata, not
    # a safety-critical timestamp.
    assigned_area: Mapped[str | None] = mapped_column(String(100))

    # WMIRS sortie-planning import (REQUIREMENTS.md 3.3, added 2026-10-19). A sortie
    # created by the importer has engine_start_event_id left null -- "planned" is
    # just that, not a separate enum column (see effective_status() below). A
    # cancelled sortie is ALSO start-less, so it needs its own marker -- same
    # idempotent-timestamp convention as Mission.closed_at/DiscoveredCallsign.
    # dismissed_at, not a new pattern.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Verbatim WMIRS Sortie ID (e.g. "A0201") -- alphanumeric, doesn't fit
    # sortie_number (int). NOT globally unique: WMIRS's own numbering isn't
    # confirmed unique across missions or re-used-day-to-day, so uniqueness is
    # scoped to (mission_id, wmirs_sortie_id) below, and only enforced at all for
    # imported rows (both columns are null for everything else).
    wmirs_sortie_id: Mapped[str | None] = mapped_column(String(20), index=True)
    # WMIRS's SortieDate -- the planned flight date, distinct from created_at
    # (import time) and from the real engine_start_event once the sortie flies.
    planned_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Departure/Destination -- WMIRS gives truncated ICAO idents (missing the K/P/T
    # region prefix). Resolved to a real Airfield at import time (faa_id match first,
    # then K/P/T-prefixed icao_id -- see app/api/wmirs_import.py), but the raw code is
    # kept alongside for traceability even when resolution fails, same reasoning as
    # SortieWaypoint.raw_input.
    departure_airfield_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("airfields.id"))
    destination_airfield_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("airfields.id"))
    departure_raw: Mapped[str | None] = mapped_column(String(10))
    destination_raw: Mapped[str | None] = mapped_column(String(10))
    # The full imported WMIRS row, verbatim (Hobbs/fuel/TrackingNo/MissionSymbol/
    # AircraftType-as-string/etc) -- same "keep the raw alongside the parsed fields"
    # pattern as TrackingEvent.raw, cheaper than a narrow column per WMIRS field and
    # future-proof if WMIRS's export gains columns.
    wmirs_raw: Mapped[dict | None] = mapped_column(JSON)

    aircraft: Mapped["Aircraft"] = relationship()
    departure_airfield: Mapped["Airfield | None"] = relationship(foreign_keys=[departure_airfield_id], lazy="selectin")
    destination_airfield: Mapped["Airfield | None"] = relationship(
        foreign_keys=[destination_airfield_id], lazy="selectin"
    )
    engine_start_event: Mapped["TrackingEvent | None"] = relationship(
        foreign_keys=[engine_start_event_id], lazy="selectin"
    )
    engine_stop_event: Mapped["TrackingEvent | None"] = relationship(
        foreign_keys=[engine_stop_event_id], lazy="selectin"
    )
    takeoff_event: Mapped["TrackingEvent | None"] = relationship(foreign_keys=[takeoff_event_id], lazy="selectin")
    landing_event: Mapped["TrackingEvent | None"] = relationship(foreign_keys=[landing_event_id], lazy="selectin")
    waypoints: Mapped[list["SortieWaypoint"]] = relationship(back_populates="sortie", lazy="selectin")
    events: Mapped[list["TrackingEvent"]] = relationship(
        foreign_keys="TrackingEvent.sortie_id", order_by="TrackingEvent.event_time_utc", lazy="selectin"
    )

    def effective_status(self) -> str:
        """planned / active / complete / cancelled, derived from the existing
        nullable event-FK chain plus cancelled_at -- deliberately not a stored
        enum column (see cancelled_at's comment above). Shared by SortieOut and
        the Ops Board so both agree on the same derivation."""
        if self.cancelled_at is not None:
            return "cancelled"
        if self.engine_stop_event_id is not None:
            return "complete"
        if self.engine_start_event_id is not None:
            return "active"
        return "planned"

    __table_args__ = (UniqueConstraint("mission_id", "wmirs_sortie_id", name="uq_sortie_mission_wmirs_id"),)


class PendingLandingCandidate(Base):
    """A touchdown app/ingestion/heuristics.py has detected but not yet confirmed
    as a genuine full-stop landing -- added 2026-12-09 for auto-detected "Wheels
    Down" (per Gerry: an airfield touchdown counts once there's no subsequent
    takeoff within 10 minutes). Deliberately a separate transient table, not a
    TrackingEvent row: TrackingEvent is append-only/never-deleted (this app's
    flight-time-of-record audit trail), but most candidates here are expected to
    just get discarded (a touch-and-go, a low pass) -- writing those into the
    permanent record and then deleting them would violate that invariant.

    One row survives across the ~10-20 poll cycles (30-60s each) a 10-minute
    confirmation window spans, which is also why this is DB-backed rather than
    in-memory in the poller process -- a restart mid-window must not silently
    drop a legitimate touchdown.

    sortie_id is unique: the creation gate (takeoff_event_id set, landing_event_id
    still null) means at most one landing can legitimately be "in progress" per
    sortie at a time; a second detection for the same sortie while one's already
    pending is re-detection or a bounce, not a different landing, and the
    uniqueness also backstops the concurrent-poller race described in
    app/ingestion/poller.py."""

    __tablename__ = "pending_landing_candidates"

    id: Mapped[uuid.UUID] = _uuid_pk()
    sortie_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sorties.id"), unique=True)
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    # The interpolated touchdown instant -- becomes the eventual TrackingEvent's
    # event_time_utc verbatim on confirm, unchanged by how long confirmation takes.
    candidate_ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Plain floats, not PostGIS -- this table is small/transient and never
    # spatially queried in SQL (proximity checks happen in Python via
    # pyproj.Geod, same as the rest of app/ingestion/heuristics.py), matching
    # the DiscoveredCallsign.last_latitude/last_longitude precedent above.
    candidate_latitude: Mapped[float] = mapped_column(Float)
    candidate_longitude: Mapped[float] = mapped_column(Float)
    destination_airfield_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("airfields.id"))
    # Traceability only (debugging a live detection), not read by the sweep logic.
    triggering_position_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("positions.id"))
    # Cached from the bracketing sample pair at candidate-creation time, so the
    # eventual TrackingEvent.confidence calc at confirm time doesn't need to
    # re-derive it from positions that may have since aged out.
    bracket_seconds: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SortieWaypoint(Base):
    """An in-grid/out-grid/operations-check/find/pirep/RTB entry within a sortie
    (REQUIREMENTS.md 3.3, added 2026-09-13 per Gerry; find/pirep/rtb added
    2026-10-26). Repeatable per sortie -- e.g. multiple grids searched, or
    periodic ops checks, not just one of each. `waypoint_type` (which of
    in_grid/out_grid/ops_check/find/pirep/rtb this is) lives on the linked
    TrackingEvent, not duplicated here. `raw_input`/`location_method` preserve
    exactly what the user entered even after resolving to lat/lon for map display
    (accountability).

    `altitude_ft`/`fuel_remaining_hours`/`fuel_remaining_minutes`/`comments` were
    originally Operations-Check-specific (per Gerry, 2026-09-13); widened 2026-10-26
    to also populate for in_grid/out_grid/find/pirep/rtb per Gerry's exact
    per-type field list for the comms quick-select menu (app/api/sorties.py's
    waypoint route docstring has the authoritative per-type mapping) -- still left
    null for any type that doesn't ask for that particular field. `comments` is
    Text, not a bounded VARCHAR, per Gerry: "nominally ~200 chars but could be
    longer, and might eventually need an even bigger free-text block" -- a bounded
    column already caused a real truncation crash once this session
    (SpecialUseAirspace's times_of_use), not repeating that here.

    `ete_hours`/`ete_minutes` (added 2026-10-26) are RTB-specific: a pilot's
    point-in-time estimated time enroute back to base, given over the radio --
    same hours+minutes convention as fuel_remaining_*, and deliberately distinct
    from Sortie.ete_hours (the planned/filed value set once at sortie start).

    `pirep_report` (added 2026-10-26) is PIREP-specific, deliberately a
    separate column from `comments` rather than reusing it: per Gerry, a
    PIREP's own free text IS meant to have a real, DB-enforced bound --
    "PIREPs are usually short and regardless can be condensed" -- VARCHAR(500),
    not Text. Keeping it a separate column means that bound applies only to
    PIREP, not to every other type's `comments` (which deliberately stays
    unbounded Text, see above -- the prior truncation-crash lesson still
    applies to those)."""

    __tablename__ = "sortie_waypoints"

    id: Mapped[uuid.UUID] = _uuid_pk()
    sortie_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sorties.id"), index=True)
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tracking_events.id"))
    location_method: Mapped[WaypointLocationMethod] = mapped_column(Enum(WaypointLocationMethod))
    raw_input: Mapped[str] = mapped_column(String(200))
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    altitude_ft: Mapped[float | None] = mapped_column(Float)
    fuel_remaining_hours: Mapped[int | None] = mapped_column()
    fuel_remaining_minutes: Mapped[int | None] = mapped_column()
    ete_hours: Mapped[int | None] = mapped_column()
    ete_minutes: Mapped[int | None] = mapped_column()
    comments: Mapped[str | None] = mapped_column(Text)
    pirep_report: Mapped[str | None] = mapped_column(String(500))

    sortie: Mapped["Sortie"] = relationship(back_populates="waypoints")
    event: Mapped["TrackingEvent"] = relationship(lazy="selectin")


class SpecialUseAirspace(Base):
    """Permanent charted Special Use Airspace (Prohibited/Restricted/MOA/Warning/
    Alert/Danger) -- REQUIREMENTS.md 3.2. Reuses the exact public FAA AIS
    hub.arcgis.com GeoJSON source CAP WxCOP already pulls from weekly
    (`/var/www/cap_winds_app/scripts/update_airspace_geo.py` on r815) -- see
    scripts/import_sua_airspace.py, which mirrors that same download, not WxCOP's
    database directly (no runtime cross-database dependency on data2)."""

    __tablename__ = "special_use_airspace"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # FAA GLOBAL_ID -- stable across refreshes, used as the upsert key.
    source_id: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(100))
    # P / R / MOA / W / A / D -- see app/api/airspace.py SUA_TYPE_NAMES.
    type_code: Mapped[str | None] = mapped_column(String(10), index=True)
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(10), index=True)
    # Kept as text, not numeric -- source values include non-numeric altitudes
    # like "SFC" for the lower bound.
    lower_altitude: Mapped[str | None] = mapped_column(String(20))
    upper_altitude: Mapped[str | None] = mapped_column(String(20))
    times_of_use: Mapped[str | None] = mapped_column(Text)
    geometry: Mapped[str] = mapped_column(Geometry(srid=4326))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class GisLayer(Base):
    """One imported SHP/KML/KMZ/GeoJSON file (REQUIREMENTS.md 3.2), already
    called "Mission Layers" in the UI. mission_id (added 2026-10-16, nullable
    for the same pre-Mission-entity reason as Sortie.mission_id above) makes
    that UI label actually true at the data layer, not just in copy."""

    __tablename__ = "gis_layers"

    id: Mapped[uuid.UUID] = _uuid_pk()
    mission_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("missions.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    source_format: Mapped[str] = mapped_column(String(20))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    features: Mapped[list["GisFeature"]] = relationship(back_populates="layer")


class GisFeature(Base):
    __tablename__ = "gis_features"

    id: Mapped[uuid.UUID] = _uuid_pk()
    layer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("gis_layers.id"), index=True)
    geometry: Mapped[str] = mapped_column(Geometry(srid=4326))
    properties: Mapped[dict | None] = mapped_column(JSON)

    layer: Mapped["GisLayer"] = relationship(back_populates="features")


class DiscoveredCallsign(Base):
    """A tail/callsign pair seen live on adsb.lol with a CAP- or PARD-shaped
    callsign, not already in `Aircraft` (REQUIREMENTS.md 3.1, added 2026-09-15,
    PARD + AO-scoping added 2026-10-14) -- see scripts/discover_cap_callsigns.py
    (slow 22-point CONUS sweep) and app/ingestion/ao_discovery_poller.py (fast
    poller scoped to the live OperationsArea, for near-real-time "an unregistered
    aircraft entered the AO" alerting on the Ops Board). Per Gerry: "we can also
    capture CAP callsigns and tail numbers from the live feed to populate the
    background list... won't be exhaustive but it will get us more tails to work
    with." / "If an unregistered aircraft comes into the Area of Operations, we
    need to know."

    This is a *candidate* list, not auto-promoted into Aircraft -- a real tail
    matching the CAP/PARD shape almost always is one, but false positives are
    possible (any operator can squawk anything) and Aircraft is the audited
    source of truth other features key off of (roster upload, sortie tracking),
    so promotion (`app/api/discovered.py`'s approve endpoint) is a deliberate
    separate step, not automatic.

    AO membership is NOT stored here -- it's computed at read time in
    app/api/discovered.py from (last_latitude, last_longitude) against the
    current OperationsArea, since storing it would go stale the moment the AO
    moves. `dismissed_at` survives re-sightings (the pollers' upsert never clears
    it), so a declined candidate stays off the alert list even as it keeps
    accumulating sample_count."""

    __tablename__ = "discovered_callsigns"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tail_number: Mapped[str] = mapped_column(String(10), index=True)
    callsign: Mapped[str] = mapped_column(String(20))
    # Which regex alternative matched -- "CAP" or "PARD" (default "CAP" for rows
    # that predate this column). Drives the approve endpoint's AircraftCallsign.label
    # and the Ops Board badge text.
    source_label: Mapped[str] = mapped_column(String(10), default="CAP")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sample_count: Mapped[int] = mapped_column(default=1)
    last_latitude: Mapped[float | None] = mapped_column(Float)
    last_longitude: Mapped[float | None] = mapped_column(Float)
    # Added 2026-10-15 so the map's candidate datablock can show airspeed/altitude
    # instead of the tail number (per Gerry) -- same "ground" alt_baro quirk as
    # app/adsb/adsb_lol.py, normalized to 0.0 before storage here (not left as a
    # string) since this column is plain Float, not Any.
    last_altitude_ft: Mapped[float | None] = mapped_column(Float)
    last_ground_speed_kt: Mapped[float | None] = mapped_column(Float)
    # Added 2026-10-15 per Gerry: "the aircraft icon doesn't show what direction it's
    # moving" -- true track over ground from adsb.lol's `track` field, same field/caveat
    # as Position.heading_deg (app/adsb/adsb_lol.py: "not magnetic heading -- close
    # enough here"). Drives the discovered-candidate marker's rotation on the frontend.
    last_heading_deg: Mapped[float | None] = mapped_column(Float)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("tail_number", "callsign", name="uq_discovered_tail_callsign"),)


class User(Base):
    """A standalone AvTrack account (REQUIREMENTS.md open question 7, added
    2026-10-16 per Gerry's per-user/per-mission request -- IC/Ops/AOBD/COMMS all
    need to log in and share a mission's common operating picture). Login
    identity is CAP ID, not email -- there's no email column here since nothing
    in this app sends mail. No self-service signup: accounts are provisioned by
    scripts/create_user.py, matching this project's existing one-off-admin-script
    pattern (scripts/import_callsign_tails.py etc.) rather than a signup/reset
    flow this app has no mail/SMS infrastructure to build.

    This table and app/auth.py's get_current_user/require_mission_member are
    deliberately the only things that know how a request maps to an identity --
    a future CAP eServices SSO adapter replaces that module, not every route
    that depends on it."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _uuid_pk()
    cap_id: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    # Base32 TOTP secret (RFC 6238), generated once at account creation. Login is
    # CAP ID + password + a 6-digit authenticator-app code -- Gerry's explicit
    # choice over email/SMS one-time codes, since this app has no outbound
    # mail/SMS infrastructure to build either of those on.
    totp_secret: Mapped[str] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(100))
    active: Mapped[bool] = mapped_column(default=True)
    # Gates app/api/registration.py's pending-request review routes (added
    # 2026-11-02, once a real outbound mail relay was confirmed available on
    # r815 -- see RegistrationRequest below). Defaults false; nobody starts as
    # an admin, Gerry's own account is flipped true by a one-off script after
    # the migration runs, same pattern as scripts/backfill_legacy_mission.py.
    is_admin: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    memberships: Mapped[list["MissionMembership"]] = relationship(back_populates="user", lazy="selectin")


class UserSession(Base):
    """A logged-in session. DB-backed (not a stateless JWT) so logout is a real
    DELETE, matching this codebase's generally DB-centric style. Only the
    SHA-256 hash of the cookie's token is stored here -- the raw token lives
    only in the HttpOnly session cookie, so a DB read alone can't produce a
    usable session."""

    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RegistrationStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    denied = "denied"


class RegistrationRequest(Base):
    """A self-submitted request for an AvTrack account (REQUIREMENTS.md 3.7
    follow-up, added 2026-11-02). Per Gerry: request-then-approve, not open
    self-registration -- a prospective user submits this themselves, an
    `is_admin` User approves or denies it, and only on approval do they get a
    one-time emailed link (`setup_token`) to set their own password and enroll
    their own TOTP (app/api/registration.py's setup routes). The real `User`
    row isn't created until that setup link is actually completed -- an
    approved-but-never-completed request is harmless, just inert.

    `email` exists only here, not on `User` -- nothing else in this app sends
    mail to a user directly, this is the one place an address is needed (to
    deliver the setup link), and per User's own docstring, login identity
    stays CAP ID, not email."""

    __tablename__ = "registration_requests"

    id: Mapped[uuid.UUID] = _uuid_pk()
    cap_id: Mapped[str] = mapped_column(String(20), index=True)
    display_name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(255))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[RegistrationStatus] = mapped_column(
        Enum(RegistrationStatus), default=RegistrationStatus.pending
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    setup_token: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    setup_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    setup_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Mission(Base):
    """A real, first-class mission -- the scoping entity for a common operating
    picture shared by IC/Ops/AOBD/COMMS (added 2026-10-16 per Gerry: "those
    groups need to be able to see a particular mission(s)"). Replaces the
    free-text Sortie.mission_number as the actual backend concept a user's data
    (aircraft, AO, sorties) is scoped by; `mission_number` is kept here too
    (same CAP YY-X-NNNN free-text convention Sortie.mission_number already used)
    purely for display/default-fill, now backed by a real row.

    `closed_at` is a timestamp, not a bool, matching DiscoveredCallsign's
    `dismissed_at` convention elsewhere in this codebase."""

    __tablename__ = "missions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(200))
    mission_number: Mapped[str | None] = mapped_column(String(50))
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    memberships: Mapped[list["MissionMembership"]] = relationship(back_populates="mission", lazy="selectin")


class MissionMembership(Base):
    """Who can see/edit a given Mission's data. Per Gerry, role is descriptive
    only -- "IC"/"Ops"/"AOBD"/"COMMS"/free text, shown on the common operating
    picture -- and is NEVER checked for authorization: "each and every one of
    those could be entering data to track aircraft." Authorization is purely
    "does a row exist here for (mission, user)?" -- see app/auth.py's
    require_mission_member, which is the only place this table's membership
    (not role) is enforced."""

    __tablename__ = "mission_memberships"

    id: Mapped[uuid.UUID] = _uuid_pk()
    mission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("missions.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str | None] = mapped_column(String(30))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    mission: Mapped["Mission"] = relationship(back_populates="memberships")
    user: Mapped["User"] = relationship(back_populates="memberships")

    __table_args__ = (UniqueConstraint("mission_id", "user_id", name="uq_mission_membership"),)


class OperationsArea(Base):
    """A mission's active Area of Operations (AO) -- REQUIREMENTS.md 3.1/3.2's
    AO/AOI concept, promoted 2026-10-14 from pure-frontend (frontend/src/main.js's
    setOpsArea(), driven only by the locate+radius control) to a real backend
    concept so app/ingestion/ao_discovery_poller.py can geofence the fast
    discovery poll against it, and app/api/discovered.py can filter candidates by
    it. Per Gerry (2026-10-16): "An AO might be around a possible incident site
    or might be a radius around an airfield for, say, a training exercise" --
    "sites" and "AO" are the same concept, not two.

    One row per mission (mission_id is unique) -- made per-mission 2026-10-16,
    exactly the extension this table's original single-global-row design
    anticipated. The API layer still upserts by mission_id rather than ever
    inserting a second row for the same mission. mission_id is nullable only
    because the already-live AO Gerry set before Mission existed predates it --
    scripts/backfill_legacy_mission.py attaches that one orphan row to the new
    legacy Mission; every AO set through the API from now on always has one.

    Plain lat/lon/radius floats, not a PostGIS Geometry -- the only consumer is a
    point-radius membership check (haversine, see
    app/integrations/adsb_discovery.py), and every other AO-shaped thing in this
    codebase (circleGeoJSON()) already treats it as center+radius, not a stored
    polygon."""

    __tablename__ = "operations_area"

    id: Mapped[uuid.UUID] = _uuid_pk()
    mission_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("missions.id"), unique=True, index=True)
    center_latitude: Mapped[float] = mapped_column(Float)
    center_longitude: Mapped[float] = mapped_column(Float)
    radius_nm: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MissionAircraft(Base):
    """Which aircraft are assigned to a given mission -- added 2026-10-16 per
    Gerry's per-user/per-mission request. `Aircraft` itself stays the global
    tail-number identity table it already was (ADS-B polling keeps working off
    the full global roster, unchanged); this join table is what makes a
    mission's roster/map/Ops Board display only ITS aircraft, not every tail
    AvTrack has ever known about.

    Also the landing spot for "add aircraft not originally on the list if they
    come into the AO" (Gerry): approving a DiscoveredCallsign candidate
    (app/api/discovered.py) creates a row here for the approving mission, in
    addition to the global Aircraft/AircraftCallsign rows it already created."""

    __tablename__ = "mission_aircraft"

    id: Mapped[uuid.UUID] = _uuid_pk()
    mission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("missions.id"), index=True)
    aircraft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("aircraft.id"), index=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("mission_id", "aircraft_id", name="uq_mission_aircraft"),)
