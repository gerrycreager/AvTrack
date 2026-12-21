#!/usr/bin/env bash
# Daily CAP fleet / callsign update for AvTrack (cron, user gerry, 08:20 UTC; set up 2026-12-19).
#
#   1. scan adsb.lol's daily archive for every day not yet scanned, up to yesterday (UTC),
#      at most 7 days per run, so a missed run catches up over the next few nights
#   1b. rebuild the mission-callsign watch list (scripts/mission_callsign_watch.py)
#   2. download the current FAA registry and rebuild cap_aircraft_faa_<today>.csv
#      (registry + callsign CSVs + all ADS-B history)
#   3. correct AvTrack's stored callsigns     (scripts/sync_callsigns_from_fleet.py --apply)
#   3b. backfill icao24 for any tail missing it (scripts/backfill_icao24_from_fleet.py --apply)
#   4. add newly seen CAP aircraft to AvTrack (scripts/add_fleet_aircraft.py --apply)
#
# adsb.lol publishes the previous day around 00:00-03:30 UTC and the FAA updates its registry
# around 05:30 UTC. A day whose archive isn't published yet is retried on the next run.
# Log: data/adsb_history/daily_update.log. flock stops two runs overlapping.
set -uo pipefail

REPO=/home/gerry/CAP/AvTrack
LOG="$REPO/data/adsb_history/daily_update.log"
VENV_PY="$REPO/backend/.venv/bin/python"
SYS_PY=/usr/bin/python3
cd "$REPO" || exit 1
exec >>"$LOG" 2>&1
exec 9>"$REPO/data/.daily_cap_update.lock"
flock -n 9 || { echo "$(date -u +%FT%TZ) another run is active; exiting"; exit 0; }

echo "=== $(date -u +%FT%TZ) daily CAP update start"

# 1. days to scan: from the day after the newest scanned file (or yesterday) through yesterday
last=$(ls data/adsb_history/20??-??-??.csv 2>/dev/null | sort | tail -1 | xargs -r basename | cut -c1-10)
yesterday=$(date -u -d yesterday +%F)
start=$( [ -n "$last" ] && date -u -d "$last +1 day" +%F || echo "$yesterday" )
days=()
d="$start"
while [[ ! "$d" > "$yesterday" ]] && [ ${#days[@]} -lt 7 ]; do days+=("$d"); d=$(date -u -d "$d +1 day" +%F); done
if [ ${#days[@]} -gt 0 ]; then
    echo "scan: ${days[*]}"
    "$SYS_PY" -I scripts/adsblol_cap_scan.py "${days[@]}"
else
    echo "scan: nothing new"
fi

# 1b. mission/tasking callsigns flown by CAP aircraft (RCANE, VUDOO...): watch list, report only
"$SYS_PY" -I scripts/mission_callsign_watch.py

# 2. fleet CSV from the current FAA registry
today=$(date -u +%F)
if "$SYS_PY" -I scripts/build_faa_cap_fleet.py --out "$REPO/cap_aircraft_faa_${today}.csv"; then
    # 3 + 3b + 4. only after a successful rebuild, so a failed download never feeds stale data
    "$VENV_PY" scripts/sync_callsigns_from_fleet.py --apply | tail -15
    "$VENV_PY" scripts/backfill_icao24_from_fleet.py --apply | tail -15
    "$VENV_PY" scripts/add_fleet_aircraft.py --apply | tail -15
else
    echo "fleet rebuild FAILED; AvTrack not updated this run"
fi

# keep the 14 newest dated fleet CSVs
ls -1 cap_aircraft_faa_20??-??-??.csv 2>/dev/null | sort | head -n -14 | xargs -r rm -f

echo "=== $(date -u +%FT%TZ) daily CAP update end"
