"""Scan adsb.lol's daily globe_history archive for CAP aircraft and CAP/PARD callsigns.

adsb.lol publishes a full-day readsb trace archive daily as GitHub release assets
(adsblol/globe_history_<year>, tag v<YYYY.MM.DD>-planes-readsb-prod-0; ~3-4 GB/day, split
into .tar.aa/.tar.ab...). Data is ODbL-licensed: attribute adsb.lol if republished.

This streams each day's tar straight from GitHub (nothing is stored on disk) and keeps an
aircraft's trace if ANY of these hold:
  * its ICAO hex is a CAP-registered Mode S code (from cap_aircraft_faa_*.csv, --fleet);
  * adsb.lol's owner field contains "CIVIL AIR PATROL";
  * any callsign it broadcast matches ^(CAP|PARD|RCANE)\\s?\\d+$ (RCANE replaced PARD as
    CAP-USAF's tasking callsign, Gerry 2026-12-21 -- PARD kept for historical segments).
Output, one CSV per day in data/adsb_history/YYYY-MM-DD.csv: one row per (hex, callsign)
segment, with first/last time, point count, first/last/median position and max altitude.
Points before the first broadcast callsign get callsign "". Days already written are skipped,
so a re-run resumes.

Usage:
    python3 scripts/adsblol_cap_scan.py 2026-11-18 [2026-11-19 ...] [--fleet CSV]
"""

import argparse
import csv
import gzip
import json
import re
import statistics
import sys
import tarfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUTDIR = REPO / "data" / "adsb_history"
CS_RE = re.compile(r"^(CAP|PARD|RCANE)\s?\d+$")
UA = {"User-Agent": "Mozilla/5.0"}
COLS = ["date", "hex", "registration", "icao_type", "owner", "callsign", "match", "first_utc", "last_utc",
        "n_points", "first_lat", "first_lon", "last_lat", "last_lon", "median_lat", "median_lon", "max_alt_ft"]


def assets(day):
    y = day[:4]
    tag = f"v{day.replace('-', '.')}-planes-readsb-prod-0"
    url = f"https://api.github.com/repos/adsblol/globe_history_{y}/releases/tags/{tag}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        rel = json.load(r)
    return sorted((a["name"], a["browser_download_url"]) for a in rel["assets"])


class Concat:
    """Read several HTTP responses back to back as one stream (the split tar parts)."""
    def __init__(self, urls):
        self.urls, self.cur = list(urls), None

    def read(self, n=-1):
        while True:
            if self.cur is None:
                if not self.urls:
                    return b""
                self.cur = urllib.request.urlopen(urllib.request.Request(self.urls.pop(0), headers=UA), timeout=120)
            b = self.cur.read(n)
            if b:
                return b
            self.cur.close()
            self.cur = None


def segments(d, day, cap_hex):
    hexid = d.get("icao", "").lower()
    owner = d.get("ownOp", "") or ""
    base = d.get("timestamp", 0.0)
    cur, segs = "", defaultdict(list)
    for p in d.get("trace", []):
        if len(p) > 8 and isinstance(p[8], dict) and p[8].get("flight"):
            cur = p[8]["flight"].strip().upper()
        segs[cur].append(p)
    cs_hit = any(CS_RE.match(c) for c in segs)
    by_hex, by_owner = hexid in cap_hex, "CIVIL AIR PATROL" in owner.upper()
    if not (cs_hit or by_hex or by_owner):
        return []
    match = "+".join(k for k, v in (("hex", by_hex), ("owner", by_owner), ("callsign", cs_hit)) if v)
    rows = []
    for cs, pts in segs.items():
        ts = lambda p: datetime.fromtimestamp(base + p[0], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        alts = [p[3] for p in pts if isinstance(p[3], (int, float))]
        rows.append({
            "date": day, "hex": hexid, "registration": d.get("r", ""), "icao_type": d.get("t", ""),
            "owner": owner, "callsign": cs, "match": match, "first_utc": ts(pts[0]), "last_utc": ts(pts[-1]),
            "n_points": len(pts), "first_lat": pts[0][1], "first_lon": pts[0][2],
            "last_lat": pts[-1][1], "last_lon": pts[-1][2],
            "median_lat": round(statistics.median(p[1] for p in pts), 5),
            "median_lon": round(statistics.median(p[2] for p in pts), 5),
            "max_alt_ft": max(alts) if alts else ""})
    return rows


def scan_day(day, cap_hex):
    out = OUTDIR / f"{day}.csv"
    if out.exists():
        print(f"{day}: already done", flush=True)
        return
    parts = assets(day)
    t0, n_files, rows = time.time(), 0, []
    with tarfile.open(fileobj=Concat(u for _, u in parts), mode="r|") as tar:
        for m in tar:
            if not (m.isfile() and "trace_full_" in m.name):
                continue
            n_files += 1
            raw = tar.extractfile(m).read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            hexid = m.name.rsplit("trace_full_", 1)[1].split(".")[0].lower()
            # cheap prefilter before JSON parsing
            if (hexid not in cap_hex and b"CAP" not in raw and b"PARD" not in raw
                    and b"RCANE" not in raw and b"CIVIL AIR" not in raw):
                continue
            try:
                rows.extend(segments(json.loads(raw), day, cap_hex))
            except (ValueError, KeyError, TypeError, IndexError) as e:
                print(f"{day}: skip {m.name}: {e}", file=sys.stderr)
    tmp = out.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    tmp.rename(out)
    print(f"{day}: {n_files} aircraft scanned, {len(rows)} CAP/PARD segments, "
          f"{len({r['hex'] for r in rows})} aircraft, {time.time() - t0:.0f}s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="+")
    ap.add_argument("--fleet", default=None, help="cap_aircraft_faa_*.csv (default: newest in repo root)")
    ap.add_argument("--retries", type=int, default=3)
    args = ap.parse_args()
    fleet = Path(args.fleet) if args.fleet else sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    with fleet.open(newline="") as f:
        cap_hex = {r["mode_s_hex"].lower() for r in csv.DictReader(f) if r["mode_s_hex"]}
    OUTDIR.mkdir(parents=True, exist_ok=True)
    for day in args.days:
        for attempt in range(1, args.retries + 1):
            try:
                scan_day(day, cap_hex)
                break
            except Exception as e:  # network drop, truncated tar, missing release
                print(f"{day}: attempt {attempt} failed: {e.__class__.__name__}: {e}", flush=True)
                time.sleep(30 * attempt)


if __name__ == "__main__":
    main()
