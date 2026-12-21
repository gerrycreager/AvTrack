#!/usr/bin/env python3
"""Watch list of mission/tasking callsigns flown by CAP aircraft (set up 2026-12-19).

CAP aircraft sometimes fly callsigns that are neither CAP#### nor PARD/RCANE####. Examples:
  * VUDOO21: N735CP, 19 Dec 2026, a mission supporting MQ-9 Reaper escort to the Gulf.
These are tasking callsigns, never an aircraft's assigned callsign. AvTrack's callsign tools
ignore them, so this script keeps the record instead.

RCANE was this script's first clue something was up (~2 flights/day nationwide, Nov-Dec 2026,
purpose unconfirmed at the time) -- Gerry confirmed 2026-12-21 it's CAP-USAF's replacement for
the now-retired PARD tasking callsign, so it moved into the same "known identity callsign"
bucket as CAP/PARD (see app/integrations/adsb_discovery.py's CALLSIGN_RE) and out of this
script's unidentified-mission-callsign catch-all.

From every data/adsb_history/YYYY-MM-DD.csv it takes segments by aircraft in the current FAA CAP
fleet (or that flew a CAP/PARD/RCANE callsign) whose flight ID is not CAP/PARD/RCANE, not an
N-number (a misconfigured transponder) and not blank. Writes:
  data/adsb_history/mission_callsigns.csv          one row per segment, with nearest airports
  data/adsb_history/mission_callsigns_summary.csv  per callsign prefix: flights, aircraft, numbers, dates
and prints any prefix first seen on the newest day (for the daily log).
Rebuilt in full each run; reads only local files.
"""
import argparse
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
HIST = REPO / "data" / "adsb_history"
CAP_RE = re.compile(r"^(CAP|PARD|RCANE)\d+$")
TAIL_RE = re.compile(r"^N\d[0-9A-Z]{0,4}$")


def main():
    ap_ = argparse.ArgumentParser()
    ap_.add_argument("--fleet", default=None)
    args = ap_.parse_args()
    files = sorted(HIST.glob("20??-??-??.csv"))
    if not files:
        return
    d = pd.concat([pd.read_csv(f, dtype=str, keep_default_na=False) for f in files])
    d["cs"] = d["callsign"].str.replace(" ", "").str.upper()
    fleet_path = Path(args.fleet) if args.fleet else sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    fleet = pd.read_csv(fleet_path, dtype=str, keep_default_na=False)
    cap = set(fleet["tail_number"]) | set(d.loc[d["cs"].str.match(CAP_RE), "registration"])
    m = d[d["registration"].isin(cap) & (d["cs"] != "") & ~d["cs"].str.match(CAP_RE)
          & ~d["cs"].str.match(TAIL_RE)
          # transponder junk: no letters (00000000) or a mistyped CAP callsign (CAP4638X)
          & d["cs"].str.match(r"^[A-Z]{2,}") & ~d["cs"].str.startswith(("CAP", "PARD", "RCANE"))].copy()
    if m.empty:
        print("mission callsigns: none")
        return

    apt_path = sorted(REPO.glob("data/nasr_*/APT_BASE.csv"))[-1]
    ap = pd.read_csv(apt_path, dtype=str, keep_default_na=False)
    ap = ap[ap["SITE_TYPE_CODE"] == "A"]
    st = np.where(ap["COUNTY_ASSOC_STATE"].str.len() == 2, ap["COUNTY_ASSOC_STATE"], ap["STATE_CODE"])
    la = np.radians(ap["LAT_DECIMAL"].astype(float).values)
    lo = np.radians(ap["LONG_DECIMAL"].astype(float).values)
    ids = ap["ARPT_ID"].values

    def near(y, x):
        try:
            y, x = np.radians(float(y)), np.radians(float(x))
        except ValueError:
            return ""
        h = np.sin((la - y) / 2) ** 2 + np.cos(y) * np.cos(la) * np.sin((lo - x) / 2) ** 2
        i = h.argmin()
        return f"{ids[i]} {st[i]} {3440 * 2 * np.arcsin(np.sqrt(h[i])):.0f}nm"

    for k in ("first", "median", "last"):
        m[f"{k}_near"] = [near(a, b) for a, b in zip(m[f"{k}_lat"], m[f"{k}_lon"])]
    m["prefix"] = m["cs"].str.extract(r"^([A-Z]+)")[0].fillna(m["cs"])
    m["unit"] = m["registration"].map(fleet.set_index("tail_number")["assigned_unit"]).fillna("")
    cols = ["date", "registration", "unit", "icao_type", "cs", "prefix", "first_utc", "last_utc", "n_points",
            "first_near", "median_near", "last_near", "max_alt_ft"]
    m = m.sort_values(["date", "first_utc"])
    m[cols].rename(columns={"cs": "callsign"}).to_csv(HIST / "mission_callsigns.csv", index=False)

    s = m.groupby("prefix").agg(flights=("cs", "size"), aircraft=("registration", "nunique"),
                                numbers=("cs", lambda x: " ".join(sorted(set(x)))),
                                days=("date", "nunique"), first_seen=("date", "min"), last_seen=("date", "max"),
                                tails=("registration", lambda x: " ".join(sorted(set(x))))).reset_index()
    s = s.sort_values("flights", ascending=False)
    s.to_csv(HIST / "mission_callsigns_summary.csv", index=False)
    newest = files[-1].stem
    day = m[m["date"] == newest]
    print(f"mission callsigns: {len(m)} segments, {s['prefix'].nunique()} prefixes; on {newest}: "
          + (", ".join(f"{r.registration} {r.cs}" for r in day.itertuples()) or "none"))
    new = s[s["first_seen"] == newest]
    if len(new):
        print("NEW mission callsign prefix(es): " + ", ".join(new["prefix"]))


if __name__ == "__main__":
    sys.exit(main())
