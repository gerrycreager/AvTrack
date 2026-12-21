"""Correct AvTrack's stored CAP callsigns from the fleet CSV (cap_aircraft_faa_*.csv, built by
scripts/build_faa_cap_fleet.py from the FAA registry, Gerry's callsign CSVs and ADS-B sightings).

For each ACTIVE AvTrack aircraft whose tail has a cap_callsign in the fleet CSV:
  * Aircraft.callsign := that callsign;
  * an AircraftCallsign row (label "CAP") for it exists on this aircraft -- moved from whatever
    aircraft holds the string, since callsign is unique, or inserted;
  * other label-"CAP" rows on this aircraft are deleted unless that callsign was actually seen for
    this tail (ADS-B: discovered_callsigns or data/adsb_history; or Gerry's callsign_tails CSVs).
    Those unseen rows are leftovers of the 2026-09-12 synthetic import (e.g. N447CP CAP4173).
PARD-labeled and other non-"CAP" rows are never touched. Inactive aircraft are not edited, except
that a callsign row they hold may be moved to the active aircraft it belongs to. Nothing is added
for tails AvTrack doesn't have.

Differs from scripts/import_callsign_tails.py on purpose: that one marks every aircraft missing
from its CSV inactive, which this must not do.

Usage:
    python scripts/sync_callsigns_from_fleet.py            # dry run: print the changes
    python scripts/sync_callsigns_from_fleet.py --apply    # make them (one transaction)
"""

import argparse
import asyncio
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "backend"))

from sqlalchemy import select, text  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import Aircraft, AircraftCallsign  # noqa: E402

CS_RE = re.compile(r"^CAP\s?(\d{3,4})$")


def norm(c):
    m = CS_RE.match((c or "").strip().upper())
    return "CAP" + m.group(1) if m else None


def seen_pairs_from_files():
    seen = defaultdict(set)
    for p in sorted((REPO / "data").glob("callsign_tails_*.csv")):
        with p.open(newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if norm(r["callsign"]):
                    seen[r["tail_number"].strip().upper()].add(norm(r["callsign"]))
    for p in sorted((REPO / "data" / "adsb_history").glob("20*.csv")):
        with p.open(newline="") as f:
            for r in csv.DictReader(f):
                if r["registration"] and norm(r["callsign"]):
                    seen[r["registration"].upper()].add(norm(r["callsign"]))
    return seen


async def main(apply):
    fleet_path = sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    with fleet_path.open(newline="") as f:
        want = {r["tail_number"]: r["cap_callsign"] for r in csv.DictReader(f) if r["cap_callsign"]}
    seen = seen_pairs_from_files()
    async with SessionLocal() as s:
        for t, c in (await s.execute(text(
                "SELECT tail_number, callsign FROM discovered_callsigns WHERE tail_number IS NOT NULL"))).all():
            if norm(c):
                seen[t.upper()].add(norm(c))
        aircraft = (await s.execute(select(Aircraft))).scalars().all()
        by_id = {a.id: a for a in aircraft}
        rows = (await s.execute(select(AircraftCallsign))).scalars().all()
        by_cs = {r.callsign: r for r in rows}
        rows_by_ac = defaultdict(list)
        for r in rows:
            rows_by_ac[r.aircraft_id].append(r)

        changes = 0
        for a in sorted(aircraft, key=lambda x: x.tail_number):
            w = want.get(a.tail_number)
            if not a.active or not w:
                continue
            notes = []
            if a.callsign != w:
                notes.append(f"callsign {a.callsign} -> {w}")
                a.callsign = w
                if not a.callsign_prefix:
                    a.callsign_prefix = "CAP"
            r = by_cs.get(w)
            if r is None:
                r = AircraftCallsign(aircraft_id=a.id, callsign=w, label="CAP")
                s.add(r)
                by_cs[w] = r
                rows_by_ac[a.id].append(r)
                notes.append(f"add CAP row {w}")
            elif r.aircraft_id != a.id:
                prev = by_id.get(r.aircraft_id)
                notes.append(f"move CAP row {w} from {prev.tail_number if prev else r.aircraft_id}"
                             f"{'' if prev is None or prev.active else ' (inactive)'}")
                rows_by_ac[r.aircraft_id].remove(r)
                r.aircraft_id, r.label = a.id, "CAP"
                rows_by_ac[a.id].append(r)
            for x in list(rows_by_ac[a.id]):
                if x is r or x.label != "CAP" or x.callsign in seen.get(a.tail_number, set()):
                    continue
                notes.append(f"delete unseen CAP row {x.callsign}")
                await s.delete(x)
                rows_by_ac[a.id].remove(x)
                by_cs.pop(x.callsign, None)
            if notes:
                changes += 1
                print(f"{a.tail_number}: " + "; ".join(notes))
        print(f"{changes} aircraft {'updated' if apply else 'would change (dry run)'}")
        if apply:
            await s.commit()
        else:
            await s.rollback()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    asyncio.run(main(ap.parse_args().apply))
