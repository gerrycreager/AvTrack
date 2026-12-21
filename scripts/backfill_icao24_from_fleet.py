"""Backfill Aircraft.icao24 from the FAA registry's Mode S hex (cap_aircraft_faa_*.csv, built
daily by scripts/build_faa_cap_fleet.py -- see scripts/daily_cap_update.sh).

Added 2026-12-21. icao24 has only ever been set two ways: opportunistically, when a tail already
in AvTrack is seen flying and a provider's response happens to include its hex (app/ingestion/
poller.py, app/poller.py); or up front for a brand-new tail added by scripts/add_fleet_aircraft.py,
which already pulls mode_s_hex from this same FAA CSV. Neither path touches an EXISTING aircraft
row that predates add_fleet_aircraft.py or simply hasn't flown yet -- as of 2026-12-21, 222 of 461
active tails had no icao24 for exactly that reason, which also means OpenSky's icao24-only query
(app/adsb/opensky.py) silently excludes those 222 until they happen to fly once. FAA's Mode S
allocation is deterministic per N-number, so there is no reason to wait for a sighting: every
tail_number in this CSV already has its real hex today.

Only fills a NULL icao24 -- never overwrites one already set (whether from a live sighting or a
prior run of this script). If a live-sighted value and the FAA value were ever to disagree, that
would be worth a human's attention, which clobbering silently forecloses; --apply reports any
disagreement it finds instead of touching those rows.

Matches scripts/sync_callsigns_from_fleet.py's shape and is meant to run right alongside it
(see scripts/daily_cap_update.sh) -- same CSV, same dry-run-by-default convention, same reason
this is a separate script rather than folded into that one: distinct field, distinct concern,
easy to re-run or drop independently.

Usage:
    python scripts/backfill_icao24_from_fleet.py            # dry run: print the changes
    python scripts/backfill_icao24_from_fleet.py --apply    # make them (one transaction)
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
from app.models import Aircraft  # noqa: E402


async def main(apply: bool) -> None:
    fleet_path = sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    with fleet_path.open(newline="") as f:
        hexes = {r["tail_number"]: r["mode_s_hex"].strip().lower() for r in csv.DictReader(f) if r["mode_s_hex"]}
    print(f"fleet CSV: {fleet_path.name} ({len(hexes)} tails with a Mode S hex)")

    async with SessionLocal() as s:
        aircraft = (await s.execute(select(Aircraft))).scalars().all()
        filled, disagreements = 0, []
        for a in sorted(aircraft, key=lambda x: x.tail_number):
            hex_val = hexes.get(a.tail_number)
            if not hex_val:
                continue
            if a.icao24 is None:
                print(f"{a.tail_number}: icao24 -> {hex_val}{'' if a.active else ' (inactive)'}")
                a.icao24 = hex_val
                filled += 1
            elif a.icao24 != hex_val:
                disagreements.append(f"{a.tail_number}: stored {a.icao24} != FAA {hex_val}")
        print(f"{filled} aircraft {'filled' if apply else 'would be filled (dry run)'}")
        if disagreements:
            print(f"{len(disagreements)} disagreement(s) with a stored value, left untouched:")
            for d in disagreements:
                print(f"  {d}")
        if apply:
            await s.commit()
        else:
            await s.rollback()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    asyncio.run(main(ap.parse_args().apply))
