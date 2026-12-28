"""Read-only comparison of two DCF defaults on the live app (28 Dec 2026):
  projection years: 5 (current default) vs 10 (Damodaran's standard)
  margin basis:     current year (current default) vs historical average
Runs every company in the latest DCF snapshot four ways and prints the signal
mix, Not Rated count and median value change for each. Writes nothing to the
database; per-company results go to compare_defaults.csv.

    python compare_defaults.py > compare.txt
    python compare_defaults.py --limit 60       (a quicker sample)

About 4 calls per company: allow 20-40 minutes for the full snapshot.
"""
import csv
import os
import statistics as st
import sys
import time

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
VARIANTS = [("A: 5y, current margin (today)", 5, "current"),
            ("B: 10y, current margin", 10, "current"),
            ("C: 5y, average margin", 5, "average"),
            ("D: 10y, average margin", 10, "average")]
UNRATED = {"Data Error", "Not Meaningful", "Model Not Reliable"}


def signal(verdict, upside):
    if verdict in UNRATED or upside is None:
        return "Not Rated"
    if upside >= 40:
        return "Strong Buy"
    if upside >= 15:
        return "Buy"
    if upside <= -40:
        return "Strong Sell"
    if upside <= -15:
        return "Sell"
    return "Hold"


def universe(limit):
    from data_store import _conn
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT ticker, market FROM signal_journal
                           WHERE source = 'dcf' AND signal_date =
                             (SELECT MAX(signal_date) FROM signal_journal WHERE source = 'dcf')
                           ORDER BY market, ticker""")
            rows = cur.fetchall()
    finally:
        conn.close()
    return rows[:limit] if limit else rows


def main():
    a = sys.argv[1:]
    limit = int(a[a.index("--limit") + 1]) if "--limit" in a else None
    names = universe(limit)
    print(f"API {API}; {len(names)} companies from the latest DCF snapshot; 4 runs each\n")
    out = []
    with httpx.Client(timeout=120.0) as c:
        for i, (tkr, mkt) in enumerate(names, 1):
            row = {"ticker": tkr, "market": mkt}
            for label, years, basis in VARIANTS:
                k = label[0]
                try:
                    d = c.get(f"{API}/dcf", params={"ticker": tkr, "market": mkt,
                                                    "projection_years": years,
                                                    "margin_basis": basis}).json()
                except Exception as e:
                    d = {"error": str(e)[:60]}
                if d.get("error"):
                    row[f"{k}_value"], row[f"{k}_signal"] = None, "error"
                    continue
                v, up = d.get("intrinsic_value_per_share"), d.get("upside_downside_pct")
                row[f"{k}_value"] = v
                row[f"{k}_upside"] = up
                row[f"{k}_signal"] = signal(d.get("verdict"), up)
                time.sleep(0.3)
            out.append(row)
            if i % 10 == 0:
                print(f"  {i}/{len(names)}")

    with open("compare_defaults.csv", "w", newline="", encoding="utf-8") as fh:
        keys = sorted({k for r in out for k in r}, key=lambda x: (x not in ("ticker", "market"), x))
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(out)

    order = ["Strong Buy", "Buy", "Hold", "Sell", "Strong Sell", "Not Rated", "error"]
    for mkt in sorted({r["market"] for r in out}):
        rs = [r for r in out if r["market"] == mkt]
        print(f"\n=== {mkt.upper()}: {len(rs)} companies")
        for label, _, _ in VARIANTS:
            k = label[0]
            cnt = {s: sum(1 for r in rs if r.get(f"{k}_signal") == s) for s in order}
            rated = sum(cnt[s] for s in order[:5])
            sell = cnt["Sell"] + cnt["Strong Sell"]
            ups = [r[f"{k}_upside"] for r in rs if r.get(f"{k}_signal") not in ("Not Rated", "error")
                   and r.get(f"{k}_upside") is not None]
            chg = [r[f"{k}_value"] / r["A_value"] - 1 for r in rs
                   if r.get(f"{k}_value") is not None and r.get("A_value") and r["A_value"] > 0]
            print(f"  {label:32} " + ", ".join(f"{s} {cnt[s]}" for s in order if cnt[s])
                  + f" | Sell share of rated {sell / rated:.0%}" * bool(rated)
                  + (f" | median upside {st.median(ups):+.0f}%" if ups else "")
                  + (f" | median value change vs A {st.median(chg):+.1%}" if chg and k != "A" else ""))
    print("\nPer-company values: compare_defaults.csv")


if __name__ == "__main__":
    main()
