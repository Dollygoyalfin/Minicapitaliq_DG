"""Read-only calibration of DCF defaults on the live app.

  Default run (1 Jan 2027, margin test; horizon settled at 10 years on 31 Dec):
    A: current-year margin (today's default)
    B: flat historical average margin
    C: rolling 5-year margin (each projected year = average of the 5 years
       before it, projected years included; needs DCF build 2027-01-01a)
  --horizon: the 30 Dec test (5 or 10 years x current or average margin).

Results are also split into commodity sectors (Energy, Basic Materials:
refiners, metals, chemicals, miners), where a peak or trough year matters
most, and all other sectors, each scored on its own.

Runs each company every way and scores every variant against today's market
price:
  valuation error = ln(our value / price)
  median absolute error   (the typical gap to the price)
  90th percentile error   (the extreme tail)
  bias                    (median signed error: are we too high or too low?)
The variant with the lowest combined rank on the median and the 90th
percentile is reported as the calibrated default. Only companies valued in
all four variants are scored, so each variant is judged on the same names;
Not Rated counts are shown separately and a variant that rates clearly fewer
companies than today's default is flagged.

What this measures: agreement with today's prices, not accuracy against cash
flows that later came true. A realized-cash-flow backtest needs statements as
of a past date, which the API does not serve yet.

Writes nothing to the database; per-company results go to compare_defaults.csv.

    python compare_defaults.py > compare.txt              (whole snapshot, 30-60 min)
    python compare_defaults.py --horizon > compare.txt    (the 30 Dec horizon test)
    python compare_defaults.py --sample 80 > compare.txt  (stratified sample, a few min)
    python compare_defaults.py --limit 60                 (first 60 names, quick check)
"""
import csv
import hashlib
import math
import os
import statistics as st
import sys
import time

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
MARGIN_VARIANTS = [("A: current margin (today)", 10, "current"),
                   ("B: flat average margin", 10, "average"),
                   ("C: rolling 5-year margin", 10, "rolling5")]
HORIZON_VARIANTS = [("A: 5y, current margin", 5, "current"),
                    ("B: 10y, current margin", 10, "current"),
                    ("C: 5y, average margin", 5, "average"),
                    ("D: 10y, average margin", 10, "average")]
VARIANTS = HORIZON_VARIANTS if "--horizon" in sys.argv else MARGIN_VARIANTS
COMMODITY_SECTORS = {"Energy", "Basic Materials"}
UNRATED = {"Data Error", "Not Meaningful", "Model Not Reliable"}
SAMPLE_SEED = "2026-12-30"
COVERAGE_SLACK = 0.05      # flag a winner that rates 5% of names fewer than A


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


def log_error(upside):
    """ln(value / price) from the upside in percent; None when not usable."""
    if upside is None or upside <= -100:
        return None
    return math.log(1 + upside / 100.0)


def quantile(xs, q):
    """Linear-interpolation quantile of a non-empty list."""
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _rank_key(ticker):
    return hashlib.sha1(f"{SAMPLE_SEED}|{ticker}".encode()).hexdigest()


def stratified_sample(rows, n):
    """Proportional sample by (market, sector), the same names on every run.
    Largest-remainder allocation; within a stratum, names in a fixed
    pseudo-random order (hash of the ticker), so no hand-picking."""
    if n >= len(rows):
        return rows
    strata = {}
    for r in rows:
        strata.setdefault((r[1], r[2] or "Unknown"), []).append(r)
    total = len(rows)
    alloc = {k: n * len(v) / total for k, v in strata.items()}
    take = {k: int(a) for k, a in alloc.items()}
    left = n - sum(take.values())
    for k in sorted(alloc, key=lambda k: (-(alloc[k] - take[k]), k))[:left]:
        take[k] += 1
    out = []
    for k, v in strata.items():
        out += sorted(v, key=lambda r: _rank_key(r[0]))[:take[k]]
    return sorted(out, key=lambda r: (r[1], r[0]))


def universe(limit, sample):
    from data_store import _conn
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT DISTINCT j.ticker, j.market, c.sector
                           FROM signal_journal j
                           LEFT JOIN companies c ON c.ticker = j.ticker
                           WHERE j.source = 'dcf' AND j.signal_date =
                             (SELECT MAX(signal_date) FROM signal_journal WHERE source = 'dcf')
                           ORDER BY j.market, j.ticker""")
            rows = cur.fetchall()
    finally:
        conn.close()
    if sample:
        rows = stratified_sample(rows, sample)
    return rows[:limit] if limit else rows


def score(rows, label_keys):
    """Per-variant error statistics on the names valued in every variant."""
    common = [r for r in rows if all(r.get(f"{k}_err") is not None for k in label_keys)]
    stats = {}
    for k in label_keys:
        errs = [r[f"{k}_err"] for r in common]
        rated = sum(1 for r in rows if r.get(f"{k}_err") is not None)
        if errs:
            ab = [abs(e) for e in errs]
            stats[k] = {"n": len(errs), "rated": rated,
                        "med_abs": st.median(ab), "p90_abs": quantile(ab, 0.90),
                        "bias": st.median(errs),
                        "beyond_2x": sum(1 for a in ab if a > math.log(2)) / len(ab)}
        else:
            stats[k] = {"n": 0, "rated": rated}
    usable = [k for k in label_keys if stats[k]["n"]]
    if not usable:
        return stats, None, len(common)
    # Competition ranks (ties share a rank); on a full tie today's default
    # (A, listed first) is kept.
    r_med = {k: sum(stats[j]["med_abs"] < stats[k]["med_abs"] for j in usable) for k in usable}
    r_p90 = {k: sum(stats[j]["p90_abs"] < stats[k]["p90_abs"] for j in usable) for k in usable}
    best = min(usable, key=lambda k: (r_med[k] + r_p90[k], stats[k]["med_abs"]))
    for k in usable:
        stats[k]["rank"] = r_med[k] + r_p90[k]
    return stats, best, len(common)


def pct(x):
    """A log error shown as the gap to the price in percent, with its sign."""
    return f"{(math.exp(x) - 1) * 100:+.0f}%"


def gap(x):
    return f"{(math.exp(x) - 1) * 100:.0f}%"


def report(title, rows):
    keys = [v[0][0] for v in VARIANTS]
    stats, best, n_common = score(rows, keys)
    print(f"\n--- Calibration, {title}: {n_common} of {len(rows)} companies valued in all {len(VARIANTS)}")
    if best is None:
        print("  not enough rated companies to score")
        return None
    for label, _, _ in VARIANTS:
        k = label[0]
        s = stats[k]
        if not s["n"]:
            print(f"  {label:32} no scored names")
            continue
        print(f"  {label:32} median gap {gap(s['med_abs']):>5} | 90th pct gap {gap(s['p90_abs']):>6}"
              f" | bias {pct(s['bias']):>5} | over 2x or under half {s['beyond_2x']:.0%}"
              f" | rated {s['rated']} | rank {s['rank']}")
    best_label = {v[0][0]: v[0] for v in VARIANTS}[best]
    print(f"  Lowest combined error: {best_label}")
    if stats[best]["rated"] < stats["A"]["rated"] - COVERAGE_SLACK * len(rows):
        print(f"  Caution: it rates {stats['A']['rated'] - stats[best]['rated']} fewer companies "
              f"than today's default")
    return best_label


def main():
    a = sys.argv[1:]
    limit = int(a[a.index("--limit") + 1]) if "--limit" in a else None
    sample = int(a[a.index("--sample") + 1]) if "--sample" in a else None
    sys.stderr.write("compare_defaults: reading the latest DCF snapshot from the database\n")
    names = universe(limit, sample)
    how = (f"stratified sample of {len(names)} (by market and sector, seed {SAMPLE_SEED})"
           if sample else f"{len(names)} companies")
    print(f"API {API}; latest DCF snapshot, {how}; {len(VARIANTS)} runs each\n")
    out = []
    t0 = time.time()
    with httpx.Client(timeout=120.0) as c:
        for i, (tkr, mkt, sector) in enumerate(names, 1):
            # on the screen for every company (the file gets a line every 10)
            el = time.time() - t0
            left = el / (i - 1) * (len(names) - i + 1) / 60 if i > 1 else None
            sys.stderr.write(f"  {i}/{len(names)} {tkr} ({mkt}), {el/60:.0f} min so far"
                             + (f", about {left:.0f} min left" if left is not None else "") + "\n")
            sys.stderr.flush()
            row = {"ticker": tkr, "market": mkt, "sector": sector or "Unknown"}
            for label, years, basis in VARIANTS:
                k = label[0]
                try:
                    resp = c.get(f"{API}/dcf", params={"ticker": tkr, "market": mkt,
                                                       "projection_years": years,
                                                       "margin_basis": basis})
                    if resp.status_code != 200:
                        d = {"error": f"HTTP {resp.status_code}: {resp.text.strip()[:80]}"}
                    else:
                        d = resp.json()
                except Exception as e:
                    d = {"error": str(e)[:120]}
                if d.get("error"):
                    row[f"{k}_value"], row[f"{k}_signal"], row[f"{k}_err"] = None, "error", None
                    row[f"{k}_error"] = str(d.get("error"))[:160]
                    continue
                if basis == "rolling5" and "2027-01-01" > str(d.get("dcf_build", ""))[:10]:
                    raise SystemExit(f"The app runs DCF build {str(d.get('dcf_build'))[:11]}: the rolling "
                                     "margin needs 2027-01-01a or later. Deploy main.py first.")
                v, up = d.get("intrinsic_value_per_share"), d.get("upside_downside_pct")
                sig = signal(d.get("verdict"), up)
                row[f"{k}_value"] = v
                row[f"{k}_upside"] = up
                row[f"{k}_signal"] = sig
                row[f"{k}_err"] = log_error(up) if sig not in ("Not Rated", "error") else None
                time.sleep(0.3)
            out.append(row)
            # An app that only answers with errors (restarting after a deploy,
            # down) used to run through every company in minutes and then
            # fail on the report (1 Jan 2027): stop early and say why.
            if i == 10 and all(r.get("A_signal") == "error" for r in out):
                msg = (f"STOPPED: the app answered every request for the first 10 companies with an "
                       f"error, e.g. '{out[0].get('A_error', '')}'. It may be restarting after a "
                       f"deploy or down: open {API}/dcf?ticker=TCS&market=india in a browser, and "
                       f"run this again when it returns a valuation.")
                print(msg)
                sys.stderr.write(msg + "\n")
                return
            if i % 10 == 0:
                print(f"  {i}/{len(names)}")

    with open("compare_defaults.csv", "w", newline="", encoding="utf-8") as fh:
        lead = ["ticker", "market", "sector"]
        keys = lead + sorted({k for r in out for k in r} - set(lead))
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
                  + (f" | Sell share of rated {sell / rated:.0%}" if rated else " | nothing rated")
                  + (f" | median upside {st.median(ups):+.0f}%" if ups else "")
                  + (f" | median value change vs A {st.median(chg):+.1%}" if chg and k != "A" else ""))

    winners = {m: report(m.upper(), [r for r in out if r["market"] == m])
               for m in sorted({r["market"] for r in out})}
    overall = report("BOTH MARKETS", out)
    report("COMMODITY SECTORS (Energy, Basic Materials), both markets",
           [r for r in out if r["sector"] in COMMODITY_SECTORS])
    report("ALL OTHER SECTORS, both markets",
           [r for r in out if r["sector"] not in COMMODITY_SECTORS])
    if overall and any(w and w != overall for w in winners.values()):
        print("\nThe markets disagree: "
              + ", ".join(f"{m.upper()} {w}" for m, w in winners.items() if w)
              + f"; both markets together {overall}.")
    print("\nPer-company values: compare_defaults.csv")


if __name__ == "__main__":
    main()
