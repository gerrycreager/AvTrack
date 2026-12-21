#!/usr/bin/env bash
# Monthly ADS-B evaluation for the previous calendar month (cron, user gerry, 09:30 UTC on the
# 2nd; set up 2026-12-19). Read-only toward the databases: it only writes report files.
#
#   1. make sure the current FAA NASR 28-day cycle's APT_BASE.csv is in data/nasr_<cycle>/
#      (authoritative airport data; a failed fetch keeps using the newest copy on disk)
#   2. run scripts/adsb_history_eval.py over the previous month ->
#      data/adsb_history/eval_<first>_<last>/ (callsign_pairs.csv, aircraft_bases.csv, summary.txt)
#   3. note any days of that month missing from data/adsb_history/ (the daily job scans them)
#
# Runs on the 2nd so the daily 08:20 job on the 1st has scanned the month's last day. It shares
# the daily job's lock, so it waits for a daily run in progress instead of overlapping.
# Log: data/adsb_history/monthly_eval.log
set -uo pipefail

REPO=/home/gerry/CAP/AvTrack
LOG="$REPO/data/adsb_history/monthly_eval.log"
SYS_PY=/usr/bin/python3
cd "$REPO" || exit 1
exec >>"$LOG" 2>&1
exec 9>"$REPO/data/.daily_cap_update.lock"
flock -w 7200 9 || { echo "$(date -u +%FT%TZ) could not get lock in 2 h; exiting"; exit 1; }

first=$(date -u -d "$(date -u +%Y-%m-01) -1 month" +%F)
last=$(date -u -d "$(date -u +%Y-%m-01) -1 day" +%F)
echo "=== $(date -u +%FT%TZ) monthly evaluation $first .. $last"

# 1. current NASR cycle (effective date <= today) from the FAA NASR subscription page
"$SYS_PY" -I - "$REPO" <<'PY'
import io, re, sys, urllib.request, zipfile
from datetime import date, datetime
from pathlib import Path
repo = Path(sys.argv[1])
ua = {"User-Agent": "Mozilla/5.0"}
base = "https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/"
try:
    page = urllib.request.urlopen(urllib.request.Request(base, headers=ua), timeout=60).read().decode("utf-8", "replace")
    cycles = sorted({d for d in re.findall(r"NASR_Subscription/(\d{4}-\d{2}-\d{2})", page)
                     if date.fromisoformat(d) <= date.today()})
    cyc = cycles[-1]
    out = repo / "data" / f"nasr_{cyc}"
    if (out / "APT_BASE.csv").exists():
        print(f"NASR {cyc}: already present")
    else:
        tag = datetime.strptime(cyc, "%Y-%m-%d").strftime("%d_%b_%Y")
        url = f"https://nfdc.faa.gov/webContent/28DaySub/extra/{tag}_APT_CSV.zip"
        data = urllib.request.urlopen(urllib.request.Request(url, headers=ua), timeout=300).read()
        z = zipfile.ZipFile(io.BytesIO(data))
        out.mkdir(parents=True, exist_ok=True)
        (out / "APT_BASE.csv").write_bytes(z.read("APT_BASE.csv"))
        print(f"NASR {cyc}: downloaded {url}")
except Exception as e:
    print(f"NASR refresh failed ({e.__class__.__name__}: {e}); using newest copy on disk")
PY

# 2. evaluation
"$SYS_PY" -I scripts/adsb_history_eval.py --from "$first" --to "$last" || echo "evaluation FAILED"

# 3. coverage check
missing=()
d="$first"
while [[ ! "$d" > "$last" ]]; do
    [ -f "data/adsb_history/$d.csv" ] || missing+=("$d")
    d=$(date -u -d "$d +1 day" +%F)
done
if [ ${#missing[@]} -gt 0 ]; then
    echo "WARNING: ${#missing[@]} day(s) not scanned, evaluation incomplete: ${missing[*]}"
    echo "WARNING: ${#missing[@]} day(s) missing from the scan: ${missing[*]}" \
        >> "data/adsb_history/eval_${first}_${last}/summary.txt" 2>/dev/null
fi
echo "=== $(date -u +%FT%TZ) monthly evaluation end"
