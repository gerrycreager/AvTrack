# AvTrack — Architecture

This is the conceptual map for a contributor. `README.md` is "how do I run
it"; `REQUIREMENTS.md` is the detailed spec and build history (large,
written as a running log, not meant to be read front-to-back). This doc is
"how is the system put together, today."

## Stack

FastAPI backend (`backend/app/`), PostgreSQL + PostGIS, a plain-JS/MapLibre
GL JS (loaded via CDN `<script>` tags, not a frontend framework or build
step) single-page map at `frontend/src/main.js`, Alembic for schema
migrations. No build step on the frontend — it's served directly, so a
template change is live on reload with nothing to compile. Backend runs on
host r815 (same host as WxCOP); Postgres is on data2 — the same
cross-host split WxCOP itself uses.

## Data flow

```
ADS-B sources (FlightAware / ADSB.lol / ADSB.fi / OpenSky)
        |  normalized by backend/app/adsb/*.py (shared base.py interface)
        v
backend/app/ingestion/poller.py  -->  Position rows in Postgres
        |                               |  pruned at 30 days by
        |                               |  app/ingestion/position_retention.py
        |                               v
        |                            app/ingestion/heuristics.py
        |                            (auto takeoff / full-stop-landing
        |                             detection, see below)
        +--> backend/app/ingestion/ao_discovery_poller.py
        |      (matches CAP/PARD-shaped callsigns not yet in the roster,
        |       scoped to the live Area of Operations, fast/60s)
        +--> backend/app/ingestion/candidate_refresh_poller.py
        |      (keeps already-discovered-but-not-yet-approved candidates'
        |       last-seen position near-real-time)
        v
FastAPI routers (backend/app/api/*.py)  <-->  frontend/src/main.js (MapLibre)
                                         <-->  WebSocket (app/ingestion/ws_manager.py)
                                               for live position push

FAA SWIM/FDPS + STDDS relay/consumer services (deploy/, ingested via
backend/app/api/swim.py as a distinct SWIM Position source)
        — a further, separate data source beyond the 4 ADS-B providers above
```

Map base layers (VFR sectional, NASR aviation detail) are fetched directly
from WxCOP's self-hosted MapCache WMTS endpoint — AvTrack doesn't store or
re-derive chart data itself, it just points at WxCOP's tile source with a
fully-qualified URL (necessary since the two apps run on different ports/
origins on the same host). `backend/app/integrations/wxcop_client.py` is
the analogous path for pulling live weather context from WxCOP's API rather
than re-implementing it.

## Core data model (`backend/app/models.py`)

- **Aircraft / AircraftCallsign** — a tail can answer to more than one
  callsign (a PARD tasking is typically the same physical aircraft under a
  different transponder callsign, not a different aircraft); `Aircraft`
  holds the primary/display callsign, `AircraftCallsign` is the real
  identity-lookup table (one row per callsign a tail is known to answer to).
- **Position** — raw ADS-B position reports, tagged with their source
  provider.
- **Sortie / SortieWaypoint** — the tasked-flight unit everything else
  hangs off: PIREPs, waypoints, and what the Ops Board actually displays
  (sortie-scoped, not "whatever's currently transmitting"). A waypoint's
  position can be entered 6 ways (`WaypointLocationMethod`): lat/lon, MGRS/
  USNG, a named point, an ICAO/NAVAID identifier, a free-text landmark, or
  a bearing+distance from an ICAO fix — resolved via `app/geo_resolve.py`
  against the self-hosted `NavAid`/`GazetteerPlace` tables below (a
  deliberate choice over a live external geocoding dependency on this
  safety-relevant log).
- **TrackingEvent / EventEdit** — append-only detected events (takeoff,
  landing, engine start/stop, etc.) with `detected_by` (`auto`/`manual`)
  and a `confidence` float; corrections go through the separate `EventEdit`
  overlay, never by mutating or deleting a `TrackingEvent` row directly.
  Manual "Wheels Up"/"Wheels Down" logging still works via the Comms
  quick-select; `app/ingestion/heuristics.py` additionally auto-detects
  both from the ADS-B stream (ground-speed/altitude/airfield-proximity
  thresholds for takeoff, and for landing, a full-stop only — confirmed by
  no subsequent takeoff within 10 minutes, not real-time touch-and-go
  classification, which is explicitly out of scope pending a CAP legal/IP
  review of an adjacent patented technique).
- **PendingLandingCandidate** — a transient table (unique on `sortie_id`)
  holding a detected-but-unconfirmed touchdown across the ~10-minute
  confirmation window; deliberately not a `TrackingEvent` row since most
  candidates here are expected to be discarded (a bounce, a touch-and-go).
- **NavAid / GazetteerPlace** — self-hosted FAA NASR navaid and USGS GNIS
  place-name reference data backing the landmark/ICAO/bearing-distance
  location-entry methods above.
- **DiscoveredCallsign** — candidate unregistered aircraft seen inside the
  Area of Operations, pending approve/dismiss.
- **User / UserSession / RegistrationRequest** — CAP ID + password + TOTP
  auth, session tokens (not JWT — no secret key to manage, logout is a real
  DELETE), admin-approved self-service registration.
- **Mission / MissionMembership / MissionAircraft / OperationsArea** —
  mission-scoped grouping and the persisted AO circle used by the discovery
  pollers.
- **Airfield / SpecialUseAirspace / GisLayer / GisFeature** — map reference
  data.

## Why two discovery pollers, not one

`scripts/discover_cap_callsigns.py` does a slow, wide 22-point CONUS sweep;
`app/ingestion/ao_discovery_poller.py` is a fast (60s), narrow poll scoped
to whatever Area of Operations is currently set. They share the same
matching logic (`app/integrations/adsb_discovery.py`) rather than
duplicating it. The wide sweep exists so an aircraft can be discovered even
before any AO is set for the day; the narrow one is what actually matters
operationally once a mission is live.

## Why FastAPI + a plain Leaflet frontend, not something more "standard"

FastAPI's async support matters here because this app's whole job is
continuously polling multiple external ADS-B sources while serving live
WebSocket updates to connected clients — a sync framework would make that
materially more awkward. A framework-free frontend was a deliberate choice
for a Phase 1 "fastest path to something wings can use" web app: no build
step means no build-tooling maintenance burden, and the whole point of
Phase 1 is that its data model — not its frontend stack — is what carries
forward into Phase 2's native clients.
