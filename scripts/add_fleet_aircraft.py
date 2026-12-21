"""Add CAP-registered aircraft that have a callsign on record (cap_aircraft_faa_*.csv) but are
not in AvTrack at all, as active tracked aircraft (Gerry, 2026-12-19).

Each new Aircraft gets tail_number, callsign, callsign_prefix "CAP" and icao24 from the FAA
registry's Mode S hex (OpenSky can only filter by icao24, so setting it up front avoids waiting
for the poller's backfill). aircraft_type/wing are left empty, like the existing rows. A matching
AircraftCallsign row (label "CAP") is added. If that callsign string is already held by an
INACTIVE aircraft (synthetic 2026-09-12 rows), the row is moved. If an ACTIVE aircraft holds it,
the tail is skipped and reported. Existing tails, active or not, are never modified.

Usage:
    python scripts/add_fleet_aircraft.py            # dry run
    python scripts/add_fleet_aircraft.py --apply
"""

import argparse
import asyncio
import csv
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "backend"))

from sqlalchemy import select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import Aircraft, AircraftCallsign  # noqa: E402


async def main(apply):
    fleet_path = sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    with fleet_path.open(newline="") as f:
        fleet = [r for r in csv.DictReader(f) if r["cap_callsign"]]
    async with SessionLocal() as s:
        known = {a.tail_number: a for a in (await s.execute(select(Aircraft))).scalars().all()}
        by_id = {a.id: a for a in known.values()}
        rows = {r.callsign: r for r in (await s.execute(select(AircraftCallsign))).scalars().all()}
        added, skipped = [], []
        for r in fleet:
            t, cs = r["tail_number"], r["cap_callsign"]
            if t in known:
                continue
            holder = rows.get(cs)
            if holder is not None and by_id.get(holder.aircraft_id) and by_id[holder.aircraft_id].active:
                skipped.append(f"{t} {cs} (callsign held by active {by_id[holder.aircraft_id].tail_number})")
                continue
            a = Aircraft(tail_number=t, callsign=cs, callsign_prefix="CAP", active=True,
                         icao24=(r["mode_s_hex"] or None))
            s.add(a)
            await s.flush()  # assigns a.id
            if holder is not None:
                prev = by_id.get(holder.aircraft_id)
                note = f"moved CAP row from inactive {prev.tail_number if prev else holder.aircraft_id}"
                holder.aircraft_id, holder.label = a.id, "CAP"
            else:
                s.add(AircraftCallsign(aircraft_id=a.id, callsign=cs, label="CAP"))
                note = "new CAP row"
            added.append(f"{t} {cs} icao24={r['mode_s_hex'] or '-'} ({r['callsign_source']} {r['callsign_last_seen']}; {note})")
        for x in added:
            print("add ", x)
        for x in skipped:
            print("skip", x)
        print(f"{len(added)} aircraft {'added' if apply else 'would be added (dry run)'}, {len(skipped)} skipped")
        if apply:
            await s.commit()
        else:
            await s.rollback()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    asyncio.run(main(ap.parse_args().apply))
