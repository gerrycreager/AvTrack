"""Evaluate data/adsb_history/*.csv (from adsblol_cap_scan.py) for a date range.

Produces, in data/adsb_history/eval_<from>_<to>/:
  callsign_pairs.csv   every observed (tail, callsign) pair, with days seen, and how it compares
                       with cap_aircraft_faa_*.csv (match / alternate / differs / new)
  aircraft_bases.csv   per aircraft: days flown, likely home airport and state (from the first and
                       last position of each day that falls within --airport-nm of an airport),
                       callsign wing vs base wing vs Logistics unit wing
  summary.txt          the headline numbers

Airports: FAA NASR 28-day subscription APT_BASE.csv (--airports; authoritative), site types
A (airport) and G (gliderport), public and private use. Default: newest data/nasr_*/APT_BASE.csv.
Maintenance airports (--maintenance, default BAK = Columbus IN, the shop that maintains most
Great Lakes Region aircraft and also takes others for maintenance / FAA Form 337 mods, per Gerry
2026-12-19; virtually all Indiana Wing aircraft are maintained there) are reported in
`maintenance_visits`, not chosen as a home base -- except for a host-wing aircraft that starts or
ends at least half its days there (and at least 3 day-ends) (Indiana Wing usually bases about two at BAK, a C172 and a C182).
Other airports that host aircraft from several wings are listed in summary.txt as candidates.

Absence is not evidence: an aircraft not seen may be reserved (e.g. CAP-USAF or Region use), flying
outside receiver coverage, or simply not flown in the sample window. Even a year may miss a few.

Base inference is a heuristic: an aircraft's first and last positions of the day are usually on or
near its airport, but coverage gaps can put them anywhere along a flight.

Usage:
    python3 scripts/adsb_history_eval.py --from 2026-11-18 --to 2026-11-24 [--airports APT_BASE.csv]
"""

import argparse
import re
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
HIST = REPO / "data" / "adsb_history"
WING_NO = {  # state -> CAP wing number (data/callsign_wing_lookup.csv); DC = National Capital
    "AL": 1, "AZ": 2, "AR": 3, "CA": 4, "CO": 5, "CT": 6, "DE": 7, "FL": 8, "GA": 9, "ID": 10,
    "IL": 11, "IN": 12, "IA": 13, "KS": 14, "KY": 15, "LA": 16, "ME": 17, "MD": 18, "MA": 19,
    "MI": 20, "MN": 21, "MS": 22, "MO": 23, "MT": 24, "DC": 25, "NE": 26, "NV": 27, "NH": 28,
    "NJ": 29, "NM": 30, "NY": 31, "NC": 32, "ND": 33, "OH": 34, "OK": 35, "OR": 36, "PA": 37,
    "RI": 38, "SC": 39, "SD": 40, "TN": 41, "TX": 42, "UT": 43, "VT": 44, "VA": 45, "WA": 46,
    "WV": 47, "WI": 48, "WY": 49, "AK": 50, "HI": 51, "PR": 52}
# National Capital Wing (25) has no GA airport inside DC; its aircraft are based in VA/MD (e.g. DAA)
WING_STATES = {25: {"DC", "VA", "MD"}}


def same_wing(wing_no, state):
    return state in WING_STATES.get(wing_no, set()) or WING_NO.get(state) == wing_no


CS_RE = re.compile(r"^(CAP|PARD|RCANE)\s?(\d+)$")


def unit_wing(uid):
    if not isinstance(uid, str):
        return None
    m = re.match(r"^[A-Z]{3}-([A-Z]{2})-", uid) or re.match(r"^([A-Z]{2})WG$", uid)
    return m.group(1) if m else None


def cs_wing(cs):
    """State-wing number implied by a CAP callsign: all digits but the last two (CAPR 100-1
    7.13.3.2, using the CAPR 132-1 Att 3 vehicle identity numbers). Only 01-52 are state wings;
    54 = Overseas Squadron and 91-99 = regions/NHQ (data/callsign_identity_numbers_capr132-1.csv)
    have no home state, and anything else is invalid, so those return None."""
    m = CS_RE.match(cs or "")
    if not m or m.group(1) != "CAP" or len(m.group(2)) < 3:
        return None
    n = int(m.group(2)[:-2])
    return n if 1 <= n <= 52 else None


def nearest_airport(lat, lon, ap, max_nm):
    la, lo = np.radians(ap["latitude_deg"].values), np.radians(ap["longitude_deg"].values)
    out = []
    for y, x in zip(np.radians(lat), np.radians(lon)):
        a = np.sin((la - y) / 2) ** 2 + np.cos(y) * np.cos(la) * np.sin((lo - x) / 2) ** 2
        d = 3440.065 * 2 * np.arcsin(np.sqrt(a))
        i = int(d.argmin())
        out.append((ap["ident"].iat[i], ap["state"].iat[i], d[i]) if d[i] <= max_nm else (None, None, d[i]))
    return out


def faa_registrants(tails):
    """Current FAA registrant for each N-number, from the registry copy the daily job keeps in
    data/faa/ (MASTER.txt). Missing tails map to 'not in FAA registry'."""
    import csv
    import io
    import zipfile
    z = REPO / "data" / "faa" / "ReleasableAircraft.zip"
    out = {}
    if z.exists():
        want = {t[1:] for t in tails if t.startswith("N")}
        with zipfile.ZipFile(z) as zf, zf.open("MASTER.txt") as fh:
            r = csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
            name = [h.strip() for h in next(r)].index("NAME")
            for row in r:
                if row[0].strip() in want:
                    out["N" + row[0].strip()] = row[name].strip()
    return {t: out.get(t, "not in FAA registry") for t in tails}


def main():
    ap_ = argparse.ArgumentParser()
    ap_.add_argument("--from", dest="d0", required=True)
    ap_.add_argument("--to", dest="d1", required=True)
    ap_.add_argument("--airports", default=None, help="NASR APT_BASE.csv (default: newest data/nasr_*/)")
    ap_.add_argument("--airport-nm", type=float, default=2.0)
    ap_.add_argument("--maintenance", default="BAK",
                     help="comma-separated NASR ARPT_IDs of known maintenance airports")
    ap_.add_argument("--fleet", default=None)
    args = ap_.parse_args()

    files = [f for f in sorted(HIST.glob("20*.csv")) if args.d0 <= f.stem <= args.d1]
    d = pd.concat([pd.read_csv(f, dtype=str, keep_default_na=False) for f in files])
    for c in ("n_points", "first_lat", "first_lon", "last_lat", "last_lon"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["cs"] = d["callsign"].str.replace(" ", "").str.upper()
    fleet_path = Path(args.fleet) if args.fleet else sorted(REPO.glob("cap_aircraft_faa_*.csv"))[-1]
    fleet = pd.read_csv(fleet_path, dtype=str, keep_default_na=False)
    out = HIST / f"eval_{args.d0}_{args.d1}"
    out.mkdir(exist_ok=True)
    S = []

    # adsb.lol's owner field is stale for aircraft CAP has sold: many still read "CIVIL AIR PATROL
    # INC" months or years after the FAA registry moved them to a new owner (they typically
    # broadcast their own N-number as flight ID). Keep an aircraft only if it is in the current FAA
    # CAP fleet or flew a CAP/PARD callsign (new deliveries still registered to Textron, AFAM
    # member aircraft). The scan files keep everything; this only filters the evaluation.
    cap_cs_regs = set(d.loc[d["cs"].str.match(CS_RE), "registration"])
    keep = d["registration"].isin(set(fleet["tail_number"])) | d["registration"].isin(cap_cs_regs)
    gone = d[~keep]
    if len(gone):
        gone.groupby("registration").agg(callsigns=("cs", lambda x: " ".join(sorted(set(x) - {""}))),
                                         days=("date", "nunique"), first=("date", "min"), last=("date", "max")
                                         ).reset_index().assign(
            faa_registrant=lambda x: x["registration"].map(faa_registrants(set(x["registration"])))
        ).to_csv(out / "excluded_not_cap.csv", index=False)
    S.append(f"Excluded {gone['registration'].nunique()} aircraft not in the current FAA CAP fleet and never on a "
             "CAP/PARD callsign (stale 'CIVIL AIR PATROL' owner in adsb.lol: sold aircraft, or the separate "
             "CAP Flying Association); see excluded_not_cap.csv")
    d = d[keep]

    # ---------------- callsign <-> tail pairs
    cs = d[d["cs"].str.match(CS_RE)]
    pairs = cs.groupby(["registration", "cs"]).agg(
        hex=("hex", "first"), days=("date", "nunique"), points=("n_points", "sum"),
        first_seen=("first_utc", "min"), last_seen=("last_utc", "max"),
        ).reset_index()
    f = fleet.set_index("tail_number")
    # ownership comes only from the FAA registry (adsb.lol's owner field is unreliable)
    pairs["faa_registrant"] = pairs["registration"].map(faa_registrants(set(pairs["registration"])))
    def status(r):
        if r.registration not in f.index:
            return "not CAP-registered (FAA)"
        k = f.loc[r.registration]
        if k.cap_callsign == r.cs:
            return "matches CSV"
        if r.cs in k.other_callsigns_on_record.split():
            return "matches CSV alternate"
        if k.cap_callsign:
            return f"differs from CSV ({k.cap_callsign})"
        if k.inferred_callsign == r.cs:
            return "confirms inferred"
        if k.inferred_callsign:
            return f"contradicts inferred ({k.inferred_callsign})"
        return "new (no callsign in CSV)"
    pairs["vs_csv"] = pairs.apply(status, axis=1)
    span = (pd.to_datetime(pairs["last_seen"]) - pd.to_datetime(pairs["first_seen"])).dt.total_seconds() / 60
    # a callsign seen for a few minutes on one day, on a tail that flew another callsign, is
    # usually a mistyped transponder entry (e.g. CAP30510 for CAP3051), not an assignment
    pairs["brief_entry"] = (pairs["days"] == 1) & (span < 10) & (
        pairs.groupby("registration")["cs"].transform("nunique") > 1)
    pairs["tails_using_callsign"] = pairs.groupby("cs")["registration"].transform("nunique")
    pairs["callsigns_on_tail"] = pairs.groupby("registration")["cs"].transform("nunique")
    pairs.sort_values(["registration", "first_seen"]).to_csv(out / "callsign_pairs.csv", index=False)
    S.append(f"Brief callsign entries (<10 min, one day, tail flew another callsign; likely typos): "
             f"{int(pairs['brief_entry'].sum())}")
    vc = pairs[~pairs["brief_entry"]]["vs_csv"].str.replace(r" \(.*\)", "", regex=True).value_counts()
    S.append(f"Days: {len(files)} ({args.d0} .. {args.d1})")
    S.append(f"Distinct aircraft: {d['hex'].nunique()}; in the current FAA CAP fleet: "
             f"{d[d['registration'].isin(fleet['tail_number'])]['registration'].nunique()} of {len(fleet)}")
    S.append(f"Observed (tail, callsign) pairs: {len(pairs)} on {pairs['registration'].nunique()} tails; "
             f"PARD callsigns: {int(pairs['cs'].str.startswith('PARD').sum())}; "
             f"RCANE callsigns: {int(pairs['cs'].str.startswith('RCANE').sum())}")
    S.append("Pairs vs CSV: " + ", ".join(f"{k}: {v}" for k, v in vc.items()))
    S.append(f"Tails using >1 callsign this period: {int((pairs.groupby('registration')['cs'].nunique() > 1).sum())}; "
             f"callsigns used by >1 tail: {int((pairs.groupby('cs')['registration'].nunique() > 1).sum())}")

    # ---------------- bases
    apt_path = Path(args.airports) if args.airports else sorted(REPO.glob("data/nasr_*/APT_BASE.csv"))[-1]
    ap = pd.read_csv(apt_path, dtype=str, keep_default_na=False)
    ap = ap[ap["SITE_TYPE_CODE"].isin(["A", "G"])].copy()
    ap["ident"] = ap["ARPT_ID"]
    ap["latitude_deg"] = ap["LAT_DECIMAL"].astype(float)
    ap["longitude_deg"] = ap["LONG_DECIMAL"].astype(float)
    # STATE_CODE is the state of the airport's associated city (HEF, IAD and DCA are "Washington, DC");
    # COUNTY_ASSOC_STATE is the state the airport physically sits in (HEF -> VA). Prefer the latter.
    phys = ap["COUNTY_ASSOC_STATE"].str.strip()
    ap["state"] = np.where(phys.isin(list(WING_NO)), phys, ap["STATE_CODE"])
    S.append(f"Airports: {apt_path} (NASR cycle {ap['EFF_DATE'].iat[0]}, {len(ap)} airports/gliderports)")
    day_first = d.sort_values("first_utc").groupby(["hex", "date"]).first()[["first_lat", "first_lon"]]
    day_last = d.sort_values("last_utc").groupby(["hex", "date"]).last()[["last_lat", "last_lon"]]
    ends = pd.concat([day_first.rename(columns={"first_lat": "lat", "first_lon": "lon"}),
                      day_last.rename(columns={"last_lat": "lat", "last_lon": "lon"})]).reset_index().dropna()
    res = nearest_airport(ends["lat"].values, ends["lon"].values, ap, args.airport_nm)
    ends["airport"], ends["state"] = [r[0] for r in res], [r[1] for r in res]
    near = ends.dropna(subset=["airport"])

    maint = {a.strip().upper() for a in args.maintenance.split(",") if a.strip()}

    def mode(s):
        c = Counter(s)
        if not c:
            return "", 0, 0
        v, n = c.most_common(1)[0]
        return v, n, sum(c.values())
    rows = []
    reg = d.groupby("hex").agg(registration=("registration", "first"), icao_type=("icao_type", "first"),
                               days=("date", "nunique"), match=("match", "first"))
    for hx, r in reg.iterrows():
        e = near[near["hex"] == hx]
        seen = sorted(set(pairs[pairs["hex"] == hx]["cs"]))
        k = f.loc[r.registration] if r.registration in f.index else None
        primary = (k.cap_callsign or k.inferred_callsign) if k is not None else ""
        cwing = cs_wing(seen[0]) if len(seen) == 1 else (cs_wing(primary) if primary else None)
        uw = unit_wing(k.assigned_unit) if k is not None else None
        home = cwing if cwing is not None else (WING_NO.get(uw) if uw else None)
        # Maintenance airports: an aircraft from another wing is there for maintenance. The host
        # wing's aircraft are nearly all maintained there too (virtually all INWG aircraft at BAK),
        # but a couple are also based there (INWG: ~2, a C172 and a C182). So a host-wing aircraft
        # counts as based there only if at least half its day-ends are there; otherwise it's a visit.
        at_mx = e["airport"].isin(maint).values
        host = np.array([same_wing(home, st) for st in e["state"]], dtype=bool)
        # at least 3 day-ends there and at least half of them: one exit flight after maintenance
        # (e.g. N410CV, Dec 2026: left BAK once, then flew daily from Bloomington) is not a base
        n_host_mx = int((at_mx & host).sum())
        based_at_mx = n_host_mx >= 3 and n_host_mx >= 0.5 * len(e)
        is_mx = at_mx & ~(host & based_at_mx)
        mx = e[is_mx]
        mx_visits = " ".join(f"{a}({n})" for a, n in Counter(mx["airport"]).items())
        e = e[~is_mx]
        apt, n_apt, n_ends = mode(e["airport"])
        st = e[e["airport"] == apt]["state"].iat[0] if apt else ""
        rows.append({
            "hex": hx, "registration": r.registration, "icao_type": r.icao_type, "days_flown": r.days,
            "callsigns_seen": " ".join(seen), "csv_callsign": primary,
            "assigned_unit": k.assigned_unit if k is not None else "",
            "likely_base": apt, "maintenance_visits": mx_visits, "base_state": st, "base_votes": f"{n_apt}/{n_ends}" if apt else "",
            "base_wing_no": WING_NO.get(st), "callsign_wing_no": cwing,
            "unit_wing_no": WING_NO.get(uw) if uw else None})
    b = pd.DataFrame(rows)
    b.to_csv(out / "aircraft_bases.csv", index=False)

    S.append(f"Aircraft seen at maintenance airports ({', '.join(sorted(maint))}): "
             f"{int((b['maintenance_visits'] != '').sum())}"
             + (" -- " + ", ".join(f"{r.registration} ({r.assigned_unit or '?'})"
                                   for r in b[b['maintenance_visits'] != ''].itertuples())
                if (b['maintenance_visits'] != '').any() else ""))
    # candidate shops: airports where aircraft from >=2 other wings ended/started a day
    e2 = near.merge(b[["hex", "callsign_wing_no", "unit_wing_no"]], on="hex", how="left")
    e2["home_no"] = e2["callsign_wing_no"].fillna(e2["unit_wing_no"])
    e2["apt_no"] = e2["state"].map(WING_NO)
    e2["in_wing"] = [same_wing(h, st) for h, st in zip(e2["home_no"], e2["state"])]
    out_of_wing = e2[e2["home_no"].notna() & ~e2["in_wing"] & ~e2["airport"].isin(maint)]
    cand = out_of_wing.groupby("airport").agg(wings=("home_no", "nunique"), aircraft=("hex", "nunique"))
    cand = cand[cand["aircraft"] >= 2].sort_values("aircraft", ascending=False)
    if len(cand):
        S.append("Airports hosting 2+ out-of-wing aircraft (possible maintenance/other; check): "
                 + ", ".join(f"{a} ({int(r.aircraft)} aircraft, {int(r.wings)} wings)" for a, r in cand.iterrows()))
    based = b[b["base_wing_no"].notna()]
    S.append(f"Aircraft with a likely base airport: {len(based)} of {len(b)}")
    for col, label in (("callsign_wing_no", "callsign wing"), ("unit_wing_no", "Logistics unit wing")):
        k = based[based[col].notna()]
        agree = sum(same_wing(w, st) for w, st in zip(k[col], k["base_state"]))
        S.append(f"Base state agrees with {label}: {agree} of {len(k)}")
    k = b[b["callsign_wing_no"].notna() & b["unit_wing_no"].notna()]
    S.append(f"Callsign wing agrees with Logistics unit wing: {int((k['callsign_wing_no'] == k['unit_wing_no']).sum())} of {len(k)}")
    fl = b[b["registration"].isin(fleet["tail_number"])]
    S.append(f"Days flown per CAP-registered aircraft seen: mean {fl['days_flown'].mean():.1f}, "
             f"median {fl['days_flown'].median():.0f}; CAP aircraft not seen at all: "
             f"{len(set(fleet['tail_number']) - set(b['registration']))}")
    S.append("CAUTION: 'not seen' means not observed in this sample, not idle or missing. A short sample "
             "misses aircraft that fly rarely. Receiver coverage is uneven (terrain, remote areas, low "
             "altitude). Some aircraft are reserved for, e.g., CAP-USAF or Region use, and even a "
             "full year may miss a few of them. Don't use absence from ADS-B alone to judge utilization.")
    (out / "summary.txt").write_text("\n".join(S) + "\n")
    print("\n".join(S))
    print(f"Written to {out}")


if __name__ == "__main__":
    main()
