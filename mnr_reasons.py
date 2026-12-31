"""Why did 'Model Not Reliable' go from 18 to 41? (31 Dec 2026). Read-only.

Takes every company the latest DCF snapshot recorded as Model Not Reliable,
looks up what the snapshot before it said, and asks the live app for the
DCF twice: at the default 10 years and at 5 years. Groups the companies by
the exact check that failed, so we can see whether the terminal-value check
needs recalibrating for a 10-year horizon.

    python mnr_reasons.py > mnr.txt

Writes nothing to the database. About 4 minutes (two app calls a company).
"""
import os
import sys
import time
from collections import defaultdict

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import httpx
from data_store import _conn

API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")


def failed_checks(d):
    out = []
    for c in d.get("sanity_checks") or []:
        if c.get("passed") is False:
            out.append(c)
    return out


def trigger(d):
    """A short name for the check that failed."""
    fc = failed_checks(d)
    if not fc:
        w = (d.get("reliability_warning") or d.get("verdict") or "").strip()
        return "other: " + w[:90]
    names = []
    for c in fc:
        ch = c.get("check", "")
        if ch.startswith("terminal value share"):
            band = c.get("band") or ""
            if "above 115" in band:
                names.append("terminal value above 115% of EV (explicit years burn cash)")
            elif "100-115" in band or "100–115" in band:
                names.append("terminal value 100-115% of EV")
            elif c.get("capex_heavy"):
                names.append("terminal value share above steady state + 10 (capex-heavy)")
            else:
                names.append("terminal value share above steady state + 10")
        else:
            names.append(ch[:70])
    return " + ".join(sorted(set(names)))


def tv(d):
    for c in d.get("sanity_checks") or []:
        if str(c.get("check", "")).startswith("terminal value share"):
            return c
    return {}


def get(sym, market, years=None):
    p = {"ticker": sym, "market": market}
    if years:
        p["projection_years"] = years
    for attempt in range(3):
        try:
            return httpx.get(f"{API}/dcf", params=p, timeout=300).json()
        except Exception as e:
            err = e
            time.sleep(3)
    return {"error": str(err)}


def main():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(signal_date) FROM signal_journal WHERE source='dcf'")
            last = cur.fetchone()[0]
            cur.execute("""SELECT MAX(signal_date) FROM signal_journal
                           WHERE source='dcf' AND signal_date < %s""", (last,))
            prev = cur.fetchone()[0]
            cur.execute("""SELECT ticker, market, detail FROM signal_journal
                           WHERE source='dcf' AND signal_date=%s
                             AND detail->>'verdict' = 'Model Not Reliable'
                           ORDER BY ticker""", (last,))
            rows = cur.fetchall()
            cur.execute("""SELECT ticker, detail->>'verdict', signal FROM signal_journal
                           WHERE source='dcf' AND signal_date=%s""", (prev,))
            before = {t: (v, s) for t, v, s in cur.fetchall()}
    finally:
        conn.close()
    print(f"mnr_reasons 2026-12-31 | snapshot {last} (previous {prev}) | "
          f"{len(rows)} Model Not Reliable | app {API}\n")
    groups = defaultdict(list)
    lines = []
    for i, (tkr, mkt, det) in enumerate(rows, 1):
        sym = tkr.replace(".NS", "")
        d10 = get(sym, mkt)
        d5 = get(sym, mkt, 5)
        t10, t5 = tv(d10), tv(d5)
        trig = trigger(d10)
        groups[trig].append(sym)
        was = before.get(tkr, ("not in previous snapshot", ""))[0]
        g = (d10.get("derived_growth_rates") or {})
        path = ((d10.get("assumptions_applied") or {}).get("growth_fade") or {}).get("year_by_year") or []
        lines.append(
            f"{sym:<12} {mkt:<5} | 10y: {d10.get('verdict')}, TV share "
            f"{(t10.get('value') or 0) * 100:.0f}% vs limit {(t10.get('threshold') or 0) * 100:.0f}% "
            f"({t10.get('band') or '-'}) | 5y: {d5.get('verdict')}, TV share "
            f"{(t5.get('value') or 0) * 100:.0f}% vs limit {(t5.get('threshold') or 0) * 100:.0f}% | "
            f"previous snapshot: {was} | growth Y1 {path[0] * 100 if path else 0:.0f}% -> Y10 "
            f"{path[-1] * 100 if path else 0:.0f}% (terminal {(g.get('terminal_growth') or 0) * 100:.0f}%), "
            f"WACC {(d10.get('wacc') or 0) * 100:.1f}% | {trig}")
        print(f"  {i}/{len(rows)} {sym}", file=sys.stderr)
    print("GROUPED BY THE CHECK THAT FAILED (10-year default)")
    for k, v in sorted(groups.items(), key=lambda x: -len(x[1])):
        print(f"\n{len(v):>3}  {k}\n     {', '.join(v)}")
    pass5 = sum(1 for l in lines if "| 5y: Model Not Reliable" not in l and "| 5y: None" not in l)
    print(f"\nRated (not Model Not Reliable) at 5 years: {pass5} of {len(rows)}")
    print("\nPER COMPANY")
    for l in lines:
        print(l)


if __name__ == "__main__":
    main()
