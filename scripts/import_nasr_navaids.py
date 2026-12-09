"""Import NAVAIDs from an FAA NASR 28-day subscription extract -- the same
extract already pulled for scripts/import_nasr_airfields.py (NAV_BASE.csv
lives alongside APT_BASE.csv/APT_RWY.csv in that same CSV_Data/ directory,
no separate download). Added 2026-12-09 as the reference-point dataset the
new `bearing_distance` comms-log waypoint method needs (per Gerry: "distance
and bearing from an ICAO or NAVAID") -- WaypointLocationMethod's docstring
had deferred this exact feature back on 2026-09-13 for lack of this data.

UNVALIDATED against a real NASR extract (unlike import_nasr_airfields.py,
which was checked against a real NASR_10_1_TEST_CSV.zip and had one column
assumption corrected as a result -- see that script's docstring). Column
names below (NAV_ID/NAME/NAV_TYPE/LAT_DECIMAL/LONG_DECIMAL) are NASR's
standard documented NAV_BASE.csv field names, following the same
LAT_DECIMAL/LONG_DECIMAL-are-already-decimal-degrees convention confirmed
for APT_BASE.csv -- verify column names against a real NAV_BASE.csv before
trusting this at scale; the first real run's row count and a few spot
checks (e.g. a known VOR's published coordinates) are the actual
confirmation step.

NASR is republished on a 28-day cycle -- re-run this against each new
cycle's extract; it's an upsert keyed on ident, so re-running is safe.
https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/

Usage:
    python scripts/import_nasr_navaids.py path/to/CSV_Data/
"""

import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from geoalchemy2.shape import from_shape  # noqa: E402
from shapely.geometry import Point  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import NavAid  # noqa: E402


async def import_navaids(csv_dir: Path) -> None:
    rows = list(csv.DictReader((csv_dir / "NAV_BASE.csv").open(newline="")))

    async with SessionLocal() as session:
        existing = {n.ident: n for n in (await session.execute(select(NavAid))).scalars()}

        count = 0
        for row in rows:
            ident = (row.get("NAV_ID") or "").strip().upper()
            if not ident:
                continue
            lat_raw, lon_raw = row.get("LAT_DECIMAL"), row.get("LONG_DECIMAL")
            if not lat_raw or not lon_raw:
                continue

            navaid = existing.get(ident) or NavAid(ident=ident)
            navaid.name = (row.get("NAME") or "").strip().title() or None
            navaid.nav_type = (row.get("NAV_TYPE") or "").strip().upper() or None
            navaid.location = from_shape(Point(float(lon_raw), float(lat_raw)), srid=4326)
            session.add(navaid)
            count += 1

        await session.commit()

    print(f"Imported/updated {count} navaids from {csv_dir}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(1)
    asyncio.run(import_navaids(Path(sys.argv[1])))
