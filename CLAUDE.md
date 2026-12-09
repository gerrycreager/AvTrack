# Working on AvTrack

Read `OVERVIEW.md` (what this is, for a non-developer) and `ARCHITECTURE.md`
(how it's put together) first if you haven't. This file is house rules and
gotchas — things that aren't obvious from the code alone and have already
caused a real problem once.

## Build/deploy

- Build the backend venv from the `avtrack-py312` conda environment, never
  system `/usr/bin/python3`. See `README.md`'s "Why the venv is built from
  a conda Python" section: on 2026-10-25 Ubuntu bumped the system Python to
  3.14 with no prebuilt wheels yet for `shapely`/`mgrs`/`asyncpg`/
  `python-qpid-proton`, which broke the venv outright.
- The backend runs on host **r815** (`192.168.0.200:8000`, see
  `deploy/r815-avtrack.conf`); Postgres is on **data2** — the same
  cross-host split WxCOP (cap_winds_app) itself uses, same physical hosts.
- `backend/app/poller.py` is a **dead duplicate** of
  `backend/app/ingestion/poller.py` — nothing imports it (`app/main.py`
  only imports `app.ingestion.poller`). Don't edit it thinking it's live;
  it's a cleanup candidate, not a second code path to keep in sync.

## Data model invariants

- `TrackingEvent` rows are **append-only** — never update or delete one
  directly. Corrections go through the separate `EventEdit` overlay table.
  This is CAP's flight-time-of-record audit trail; treat it accordingly.
- `PendingLandingCandidate` is the one exception-shaped table that *is*
  meant to be deleted — it's a transient 10-minute confirmation window, not
  part of the permanent record, specifically so a discarded touch-and-go
  candidate never has to violate the TrackingEvent invariant above.
- UUID primary keys (`_uuid_pk()`) only get assigned at SQLAlchemy flush,
  not at object construction. If you need a new row's `id` to link it to
  something else in the same transaction, `await session.flush()` first —
  `create_sortie` in `app/api/sorties.py` is the canonical example.
- `Sortie.landing_event_id` gets overwritten on a later landing (stop-and-go
  support) — it is not append-protected the way `TrackingEvent` itself is.
- `app/auth.py`'s `require_mission_member` checks membership only, **not**
  role. `MissionMembership.role` (IC/Ops/AOBD/COMMS) is purely descriptive
  by Gerry's explicit instruction — don't add role-gating to it without
  checking with him first.
- `Text` vs a bounded `String` column is a deliberate per-field choice, not
  inconsistency: `SortieWaypoint.comments` is unbounded `Text` after a real
  truncation crash on `SpecialUseAirspace.times_of_use`; `pirep_report` is
  intentionally bounded `String(500)` because PIREPs specifically should
  stay short, per Gerry.

## Ingestion / concurrency

- Multiple ADS-B providers' `poll_once()` calls run as independent
  `asyncio.create_task`s (`app/main.py`) and genuinely interleave at
  `await` points — this is real, not theoretical. Any new state shared
  across providers needs the same care `app/ingestion/heuristics.py`/
  `poller.py` already take: `with_for_update()` + re-check-the-gate-after-
  the-lock for the takeoff path, and a unique DB constraint + `
  session.begin_nested()` savepoint for the landing-candidate insert.
- ADS-B gives **ground speed, not airspeed**, and polls every 30-60s
  (`adsb_poll_interval_seconds` / `adsblol_poll_interval_seconds` in
  `app/config.py`) — any new speed/altitude threshold should assume a few
  knots of slop and that an event's real timestamp falls somewhere between
  two samples, not exactly on one.
- Landing auto-detection deliberately avoids a specific runway-proximity/
  AGL/speed-profile touch-and-go-discrimination technique —
  `app/ingestion/heuristics.py`'s own docstring flags it as needing CAP
  legal/IP review (US Patent 12,304,653) before ever being built. The
  "no takeoff within 10 minutes" signal actually in use is a different,
  time-domain approach, but it's adjacent territory — get a sanity check
  from whoever owns that IP review item before leaning on it harder.
- adsb.fi and OpenSky each have hard-won, non-obvious rate limits: adsb.fi
  documents 1 req/sec and counts any 4xx toward an IP restriction; OpenSky
  actually costs 4 credits/call in practice, not the 1 credit its own docs
  imply. Don't retune poll intervals without re-reading the comments in
  `app/config.py` around each provider's settings first.

## Auth / sessions

- Sessions are opaque tokens with a real DELETE on logout, not JWT — no
  secret key to manage or rotate.
- The session cookie's `Secure` flag is decided per-request, not set
  globally — flipping it globally broke LAN login live on 2026-10-22. See
  the comment block around `session_ttl_hours` in `app/config.py`.
- Real CAP-ID + password + TOTP auth is live (shipped `a6a0034`,
  2026-10-16). `deploy/r815-avtrack.conf`'s own comment claiming "No
  app-level auth exists in AvTrack yet" is now stale — check whether the
  Basic-Auth stopgap it describes is still needed before trusting that
  comment.

## Frontend

- `frontend/src/main.js` is plain JS loaded as an ES module against
  MapLibre GL JS (CDN `<script>` tags, not a framework, no build step) —
  not Leaflet. A template/script change is live on reload.
