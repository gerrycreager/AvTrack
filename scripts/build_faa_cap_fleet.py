"""Build a CSV of every aircraft the FAA registry lists as owned by Civil Air Patrol,
with the CAP callsign where one is actually on record.

Sources
  * FAA Releasable Aircraft Database (MASTER.txt + ACFTREF.txt), downloaded fresh from
    https://registry.faa.gov/database/ReleasableAircraft.zip unless --zip/--dir is given.
    Owner match: NAME is exactly "CIVIL AIR PATROL", "CIVIL AIR PATROL INC" or
    "CIVIL AIR PATROL INC NATL HDQTRS". No registrant is named "USAF Auxiliary" or similar
    (checked 2026-12-19). "CIVIL AIR PATROL FLYING ASSOC(IATION) INC" is a separate
    flying club and is excluded.
  * Callsigns, from the AvTrack DB (DATABASE_URL in ../.env) and data/callsign_tails_*.csv.
    Trusted: Gerry's callsign_tails CSVs; discovered_callsigns (seen live on ADS-B);
    aircraft rows with active=true. NOT trusted: the inactive aircraft rows bulk-loaded
    2026-09-12. Only ~5% of those tails are CAP aircraft in the FAA registry, and about
    half use wing numbers >52. They look like the synthetic 600-tail import test.
  * adsb.lol daily history in data/adsb_history/ (scripts/adsblol_cap_scan.py), minus brief
    mistyped entries. Ranks with AvTrack's ADS-B discovery; the most recent sighting wins.
  * Assigned unit, from cap_vehicles.aircraft.unit_id (CAP/Logistics), if reachable.

Callsigns are never guessed. `cap_callsign` holds only a callsign on record.
`inferred_callsign` is filled only when ALL of the following hold:
  - the tail has no callsign on record;
  - its wing is known from the unit table;
  - in that wing, every observed callsign (at least --min-wing-examples of them)
    follows CAP + wing number + last two digits of the tail's number;
  - the candidate isn't already in use by another tail.
The convention fails nationally (only ~49% of observed pairs follow it), so all other
cases are left blank.

Usage:
    python3 scripts/build_faa_cap_fleet.py [--zip PATH | --dir PATH] [--out PATH]
Runs with system python3 (needs psycopg2 only).
"""

import argparse
import csv
import io
import os
import re
import sys
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

import psycopg2

REPO = Path(__file__).resolve().parent.parent
FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
CAP_OWNERS = {"CIVIL AIR PATROL", "CIVIL AIR PATROL INC", "CIVIL AIR PATROL INC NATL HDQTRS"}
ACFT_TYPE = {"1": "Glider", "2": "Balloon", "3": "Blimp/Dirigible", "4": "Fixed wing single engine",
             "5": "Fixed wing multi engine", "6": "Rotorcraft", "7": "Weight-shift-control",
             "8": "Powered parachute", "9": "Gyroplane", "H": "Hybrid lift", "O": "Other"}
STATE_WING = {  # unit_id state code -> CAP wing number (data/callsign_wing_lookup.csv)
    "AL": 1, "AZ": 2, "AR": 3, "CA": 4, "CO": 5, "CT": 6, "DE": 7, "FL": 8, "GA": 9, "ID": 10,
    "IL": 11, "IN": 12, "IA": 13, "KS": 14, "KY": 15, "LA": 16, "ME": 17, "MD": 18, "MA": 19,
    "MI": 20, "MN": 21, "MS": 22, "MO": 23, "MT": 24, "DC": 25, "NE": 26, "NV": 27, "NH": 28,
    "NJ": 29, "NM": 30, "NY": 31, "NC": 32, "ND": 33, "OH": 34, "OK": 35, "OR": 36, "PA": 37,
    "RI": 38, "SC": 39, "SD": 40, "TN": 41, "TX": 42, "UT": 43, "VT": 44, "VA": 45, "WA": 46,
    "WV": 47, "WI": 48, "WY": 49, "AK": 50, "HI": 51, "PR": 52}
CS_RE = re.compile(r"^CAP\s?(\d{3,4})$")
# ALT_CS = the callsign used when CAP-USAF personnel (military or civilian) fly a CAP aircraft. It
# alternates with the aircraft's CAP callsign (Gerry, 2026-12-19), so it is kept as an alternate in
# its own column and never becomes cap_callsign. Was PARD; CAP-USAF retired that and moved to
# RCANE (Gerry, 2026-12-21) -- both still matched so historical PARD sightings keep resolving.
ALT_CS_RE = re.compile(r"^(PARD|RCANE)\s?(\d+)$")
ALT_CS = defaultdict(set)


def faa_files(args):
    """Return (master_text_stream, acftref_text_stream)."""
    if args.dir:
        d = Path(args.dir)
        return (open(d / "MASTER.txt", encoding="utf-8-sig", newline=""),
                open(d / "ACFTREF.txt", encoding="utf-8-sig", newline=""))
    zpath = args.zip
    if not zpath:
        # kept (replaced each run) in data/faa/ rather than a temp dir, so repeated runs don't
        # leave 73 MB behind each time; written to .part first so a failed download never
        # replaces the last good copy
        faa_dir = REPO / "data" / "faa"
        faa_dir.mkdir(parents=True, exist_ok=True)
        zpath = str(faa_dir / "ReleasableAircraft.zip")
        part = zpath + ".part"
        print(f"Downloading {FAA_URL} ...", file=sys.stderr)
        req = urllib.request.Request(FAA_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=600) as r, open(part, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        zipfile.ZipFile(part).testzip()
        os.replace(part, zpath)
    z = zipfile.ZipFile(zpath)
    op = lambda n: io.TextIOWrapper(z.open(n), encoding="utf-8-sig", newline="")  # noqa: E731
    return op("MASTER.txt"), op("ACFTREF.txt")


def read_faa(args):
    master, acftref = faa_files(args)
    r = csv.reader(acftref)
    hdr = [h.strip() for h in next(r)]
    ci, mi, mo = hdr.index("CODE"), hdr.index("MFR"), hdr.index("MODEL")
    ref = {row[ci].strip(): (row[mi].strip(), row[mo].strip()) for row in r if len(row) > mo}
    r = csv.reader(master)
    hdr = [h.strip() for h in next(r)]
    ix = {h: i for i, h in enumerate(hdr) if h}
    out = []
    for row in r:
        if len(row) <= ix["NAME"] or row[ix["NAME"]].strip() not in CAP_OWNERS:
            continue
        g = lambda h: row[ix[h]].strip()  # noqa: E731
        mfr, model = ref.get(g("MFR MDL CODE"), ("", ""))
        out.append({
            "tail_number": "N" + g("N-NUMBER"), "registrant": g("NAME"),
            "manufacturer": mfr, "model": model,
            "aircraft_type": ACFT_TYPE.get(g("TYPE AIRCRAFT"), g("TYPE AIRCRAFT")),
            "year_mfr": g("YEAR MFR"), "serial_number": g("SERIAL NUMBER"),
            "mode_s_hex": g("MODE S CODE HEX").lower(), "status_code": g("STATUS CODE"),
            "cert_issue_date": g("CERT ISSUE DATE"), "expiration_date": g("EXPIRATION DATE")})
    return out


def libpq_dsn():
    for line in (REPO / ".env").read_text().splitlines():
        if line.startswith("DATABASE_URL="):
            return re.sub(r"^postgresql\+\w+://", "postgresql://", line.split("=", 1)[1].strip())
    raise SystemExit("DATABASE_URL not found in .env")


# (tail, callsign) -> evidence used to settle a callsign seen on more than one tail
EVIDENCE = defaultdict(lambda: {"csv": False, "days": set(), "samples": 0})


def read_callsigns():
    """Return {tail: [(callsign, source, last_seen), ...]} from trusted sources only."""
    recs = defaultdict(list)
    for p in sorted((REPO / "data").glob("callsign_tails_*.csv")):
        with p.open(newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                recs[row["tail_number"].strip().upper()].append(
                    (row["callsign"], f"csv:{p.name}", p.stem.rsplit("_", 1)[-1]))
                EVIDENCE[(row["tail_number"].strip().upper(),
                          row["callsign"].replace(" ", "").upper())]["csv"] = True
    with psycopg2.connect(libpq_dsn()) as conn, conn.cursor() as cur:
        # updated_at is a refresh time, not a sighting, so no date is carried for these
        cur.execute("SELECT tail_number, callsign FROM aircraft WHERE active AND callsign IS NOT NULL")
        for t, c in cur.fetchall():
            recs[t.upper()].append((c, "avtrack:aircraft(active)", ""))
        cur.execute("""SELECT a.tail_number, c.callsign FROM aircraft_callsigns c
                       JOIN aircraft a ON a.id = c.aircraft_id WHERE a.active""")
        for t, c in cur.fetchall():
            recs[t.upper()].append((c, "avtrack:aircraft_callsigns(active)", ""))
        cur.execute("SELECT tail_number, callsign, last_seen_at::date, first_seen_at::date, sample_count "
                    "FROM discovered_callsigns WHERE tail_number IS NOT NULL")
        for t, c, d, d0, n in cur.fetchall():
            recs[t.upper()].append((c, "avtrack:adsb_discovered", str(d)))
            ev = EVIDENCE[(t.upper(), c.replace(" ", "").upper())]
            ev["samples"] += n or 0
            ev["days"].update({str(d0), str(d)})
    # adsb.lol daily history (scripts/adsblol_cap_scan.py), one record per (tail, callsign).
    # A callsign seen <10 min on a single day, on a tail that also flew another callsign, is a
    # mistyped transponder entry (e.g. CAP30510 for CAP3051) and is dropped.
    hist = defaultdict(lambda: {"days": set(), "mins": 0.0, "last": ""})
    for p in sorted((REPO / "data" / "adsb_history").glob("20*.csv")):
        with p.open(newline="") as f:
            for row in csv.DictReader(f):
                raw_cs = row["callsign"].strip().upper()
                pm = ALT_CS_RE.match(raw_cs)
                if pm and row["registration"]:
                    ALT_CS[row["registration"].upper()].add(pm.group(1) + pm.group(2))
                    continue
                m = CS_RE.match(raw_cs)
                if not m or not row["registration"]:
                    continue
                h = hist[(row["registration"].upper(), "CAP" + m.group(1))]
                h["days"].add(row["date"])
                t0 = datetime.fromisoformat(row["first_utc"].replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(row["last_utc"].replace("Z", "+00:00"))
                h["mins"] += (t1 - t0).total_seconds() / 60
                h["last"] = max(h["last"], row["date"])
    per_tail = Counter(t for t, _ in hist)
    for (t, c), h in hist.items():
        if len(h["days"]) == 1 and h["mins"] < 10 and per_tail[t] > 1:
            continue
        recs[t].append((c, "adsblol:history", h["last"]))
        EVIDENCE[(t, c)]["days"].update(h["days"])
    clean = defaultdict(list)
    for t, lst in recs.items():
        for c, s, d in lst:
            pm = ALT_CS_RE.match(c.strip().upper())
            if pm:
                ALT_CS[t].add(pm.group(1) + pm.group(2))
                continue
            m = CS_RE.match(c.strip().upper())
            if m:
                clean[t].append(("CAP" + m.group(1), s, d))
    return clean


def read_units():
    try:
        conn = psycopg2.connect(dbname=os.environ.get("CAP_LOGISTICS_DB", "cap_vehicles"))
    except psycopg2.Error as e:
        print(f"note: unit table unavailable ({e.__class__.__name__}); no unit/wing column", file=sys.stderr)
        return {}
    with conn, conn.cursor() as cur:
        cur.execute("SELECT tail_number, unit_id FROM aircraft")
        return dict(cur.fetchall())


def wing_no(unit_id):
    if not unit_id:
        return None
    m = re.match(r"^[A-Z]{3}-([A-Z]{2})-", unit_id) or re.match(r"^([A-Z]{2})WG$", unit_id)
    return STATE_WING.get(m.group(1)) if m else None


# An ADS-B sighting is direct evidence; AvTrack's stored primary has been seen to disagree with it
# (e.g. N448CP stored CAP941, seen as CAP2848; CAP941 seen on N9433L), so it ranks below.


def pick_primary(t, lst):
    """Newest wins between Gerry's CSV and any ADS-B callsign seen on at least 2 days (newer CAP
    callsigns update the record, per Gerry 2026-12-19; the 2-day floor keeps a one-off Garmin
    flight-ID error from displacing a good callsign). Then a 1-day ADS-B sighting, then AvTrack's
    stored values."""
    def key(rec):
        c, s, d = rec
        adsb = s.startswith(("avtrack:adsb_discovered", "adsblol:history"))
        if s.startswith("csv:") or (adsb and len(EVIDENCE[(t, c)]["days"]) >= 2):
            rank = 0
        elif adsb:
            rank = 1
        elif s.startswith("avtrack:aircraft(active)"):
            rank = 2
        else:
            rank = 3
        newer_first = "".join(chr(255 - ord(ch)) for ch in d)
        return (rank, newer_first, not s.startswith("csv:"))
    return sorted(lst, key=key)[0]


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--zip", help="existing ReleasableAircraft.zip (skip download)")
    g.add_argument("--dir", help="directory holding extracted MASTER.txt/ACFTREF.txt")
    ap.add_argument("--out", default=str(REPO / f"cap_aircraft_faa_{date.today():%Y-%m-%d}.csv"))
    ap.add_argument("--min-wing-examples", type=int, default=5)
    args = ap.parse_args()

    fleet = read_faa(args)
    cs = read_callsigns()
    units = read_units()
    faa_tails = {a["tail_number"] for a in fleet}

    # A callsign on more than one tail: keep it on the tail with the strongest evidence (Gerry's CSV,
    # then wing consistency, then days seen, then ADS-B samples) and drop it from the others. Per Gerry
    # (2026-12-19) this is usually a Garmin transponder flight-ID error on one tail, which happens
    # periodically (e.g. CAP161: N261CA, Alabama, many days; N662CP, NHQ, one day). It can also be a
    # reassignment, so the dropped pairing is reported in callsign_conflict with its dates.
    suspect = defaultdict(list)          # tail -> notes
    tails_by_cs = defaultdict(set)
    for t, lst in cs.items():
        for c, _, _ in lst:
            tails_by_cs[c].add(t)
    def wing_match(t, c):
        w = wing_no(units.get(t))
        return w is not None and c[3:-2] == str(w)
    for c, ts in tails_by_cs.items():
        if len(ts) < 2:
            continue
        def score(t):
            ev = EVIDENCE[(t, c)]
            return (ev["csv"], wing_match(t, c), len(ev["days"]), ev["samples"])
        keep = max(ts, key=score)
        kev = EVIDENCE[(keep, c)]
        for t in ts - {keep}:
            ev = EVIDENCE[(t, c)]
            last = max((d for x, _, d in cs[t] if x == c), default="")
            kept = f"kept on {keep}: {len(kev['days'])} day(s){', wing match' if wing_match(keep, c) else ''}"
            if ev["days"] or ev["csv"]:
                why = (f"suspected transponder error or reassignment (seen here {len(ev['days'])} day(s), "
                       f"last {last or 'n/a'}; {kept})")
            else:
                why = f"AvTrack stored value only, never seen on ADS-B for this tail ({kept})"
            suspect[t].append(f"{c} dropped: {why}")
            cs[t] = [r for r in cs[t] if r[0] != c]
            if not cs[t]:
                del cs[t]

    # Which wings follow CAP + wing + last-two-digits consistently? (observed pairs, FAA CAP tails only)
    per_wing = defaultdict(lambda: [0, 0])
    for t, lst in cs.items():
        w = wing_no(units.get(t))
        digits = re.match(r"^N(\d+)", t)
        if t not in faa_tails or w is None or not digits:
            continue
        for c in {c for c, _, _ in lst}:
            per_wing[w][0] += 1
            per_wing[w][1] += int(c[3:] == f"{w}{digits.group(1)[-2:]}")
    rule_wings = {w for w, (n, ok) in per_wing.items() if n >= args.min_wing_examples and ok == n}
    used = Counter(c for lst in cs.values() for c in {c for c, _, _ in lst})

    rows, n_known, n_inf = [], 0, 0
    for a in sorted(fleet, key=lambda a: a["tail_number"]):
        t = a["tail_number"]
        unit = units.get(t, "")
        a["assigned_unit"] = unit
        a["cap_callsign"] = a["callsign_source"] = a["callsign_last_seen"] = ""
        a["other_callsigns_on_record"] = a["inferred_callsign"] = a["inferred_basis"] = ""
        a["pard_rcane_callsigns"] = " ".join(sorted(ALT_CS.get(t, ())))
        if cs.get(t):
            c, s, d = pick_primary(t, cs[t])
            a.update(cap_callsign=c, callsign_source=s, callsign_last_seen=d)
            a["other_callsigns_on_record"] = " ".join(sorted({x for x, _, _ in cs[t]} - {c}))
            n_known += 1
        else:
            w, digits = wing_no(unit), re.match(r"^N(\d+)", t)
            if w in rule_wings and digits:
                cand = f"CAP{w}{digits.group(1)[-2:]}"
                if not used[cand]:
                    n, _ = per_wing[w]
                    a["inferred_callsign"] = cand
                    a["inferred_basis"] = (f"UNCONFIRMED: wing {w} ({unit}) follows CAP+wing+last 2 tail digits "
                                           f"in {n}/{n} observed callsigns")
                    n_inf += 1
        rows.append(a)

    cols = ["tail_number", "cap_callsign", "callsign_source", "callsign_last_seen", "other_callsigns_on_record",
            "pard_rcane_callsigns",
            "inferred_callsign", "inferred_basis", "assigned_unit", "registrant", "manufacturer", "model",
            "aircraft_type", "year_mfr", "serial_number", "mode_s_hex", "status_code", "cert_issue_date",
            "expiration_date", "callsign_conflict"]
    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    # flag a primary callsign held by more than one tail (often a reassignment; dates help judge)
    holders = defaultdict(list)
    for a in rows:
        if a["cap_callsign"]:
            holders[a["cap_callsign"]].append(a)
    for c, lst in holders.items():
        for a in lst:
            a["callsign_conflict"] = "" if len(lst) == 1 else "also on " + ", ".join(
                f"{b['tail_number']} (last seen {b['callsign_last_seen'] or 'n/a'})" for b in lst if b is not a)
    for a in rows:
        if suspect.get(a["tail_number"]):
            a["callsign_conflict"] = "; ".join(filter(None, [a.get("callsign_conflict", "")] + suspect[a["tail_number"]]))
    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"{sum(1 for l in holders.values() if len(l) > 1)} callsigns are primary on more than one tail")
    orphans = sorted(set(cs) - faa_tails)
    print(f"Wrote {args.out}: {len(rows)} CAP-registered aircraft; {n_known} with a callsign on record; "
          f"{n_inf} with an unconfirmed inferred callsign (rule wings: {sorted(rule_wings)}).")
    if orphans:
        print(f"{len(orphans)} tails have a CAP callsign on record but are not CAP-registered in this FAA file: "
              + " ".join(orphans))


if __name__ == "__main__":
    main()
