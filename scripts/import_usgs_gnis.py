"""Import the USGS GNIS (Geographic Names Information System) National File
into the local gazetteer_places table -- the self-hosted landmark lookup
for the comms-log `landmark` waypoint method (e.g. "over Monument, CO"),
per Gerry's decision 2026-12-09 to avoid a live external geocoding API on
a safety-relevant logging path.

Download the National File (pipe-delimited text) from:
    https://geonames.usgs.gov/apex/f?p=gnispq:2
("Download the complete GNIS Data" -> National File, NOT a state-by-state
file -- a single national query avoids missing a landmark whose name spans
a filename the importer doesn't expect).

UNVALIDATED against a real GNIS export (no sample file was available in
this environment). Column names below (FEATURE_ID, FEATURE_NAME,
FEATURE_CLASS, STATE_ALPHA, COUNTY_NAME, PRIM_LAT_DEC, PRIM_LONG_DEC) are
GNIS's documented National File field names -- verify against the header
row of a real download before trusting this at scale (print a row count
and spot-check a well-known place, e.g. "Monument" in Colorado, against
its published coordinates).

Only a subset of GNIS's many feature classes is imported -- the ones that
plausibly come up as an aircraft's reported position ("over X"):
Populated Place (towns/cities -- by far the most common case), plus Summit,
Lake, Reservoir, Valley, Stream, and Civil (a GNIS catch-all that includes
some named areas/regions). The full National File has ~2.3 million rows
across every named feature in the US (including things like individual
buildings and road segments) -- importing all of it would make "Monument"
ambiguous against far more than the handful of real near-duplicates it
actually has.

Re-run against each new USGS GNIS refresh (quarterly, per USGS's own
cadence) -- upsert keyed on GNIS's own permanent FEATURE_ID, so re-running
is safe.

Usage:
    python scripts/import_usgs_gnis.py path/to/NationalFile.txt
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
from app.models import GazetteerPlace  # noqa: E402

WANTED_FEATURE_CLASSES = {"Populated Place", "Summit", "Lake", "Reservoir", "Valley", "Stream", "Civil"}

# Batched commits -- the National File is ~2.3M rows total (a few hundred
# thousand after the feature-class filter); one transaction for the whole
# file would hold a very long-lived connection/lock for no real benefit.
BATCH_SIZE = 5000


async def import_gnis(path: Path) -> None:
    async with SessionLocal() as session:
        existing_ids = {
            row[0] for row in (await session.execute(select(GazetteerPlace.gnis_id))).all()
        }

        count = 0
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f, delimiter="|")
            batch = []
            for row in reader:
                feature_class = (row.get("FEATURE_CLASS") or "").strip()
                if feature_class not in WANTED_FEATURE_CLASSES:
                    continue
                gnis_id = (row.get("FEATURE_ID") or "").strip()
                lat_raw, lon_raw = row.get("PRIM_LAT_DEC"), row.get("PRIM_LONG_DEC")
                if not gnis_id or not lat_raw or not lon_raw:
                    continue
                if gnis_id in existing_ids:
                    continue  # already imported in a prior run; GNIS entries don't change identity

                place = GazetteerPlace(
                    gnis_id=gnis_id,
                    name=(row.get("FEATURE_NAME") or "").strip(),
                    state=(row.get("STATE_ALPHA") or "").strip().upper() or None,
                    county=(row.get("COUNTY_NAME") or "").strip() or None,
                    feature_class=feature_class,
                    location=from_shape(Point(float(lon_raw), float(lat_raw)), srid=4326),
                )
                batch.append(place)
                count += 1

                if len(batch) >= BATCH_SIZE:
                    session.add_all(batch)
                    await session.commit()
                    batch = []

            if batch:
                session.add_all(batch)
                await session.commit()

    print(f"Imported {count} new gazetteer places from {path}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(1)
    asyncio.run(import_gnis(Path(sys.argv[1])))
