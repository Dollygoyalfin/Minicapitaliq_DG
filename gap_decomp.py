"""Read-only gap decomposition (1 Jan 2027, agreed with Yllod).

Our DCF values sit at about half the broker targets (26 of 30 below, typical
gap -50%). Before any rule changes, this measures how much of the gap each
assumption explains, one change at a time, on the DCF companies in
broker_reports.csv:

  A  base                  today's default
  B  return on new capital the company's historical median ROIC for ever after
                           Year 10 (today: WACC, or a 10-year fade to WACC)
  C  WACC - 1 point
  D  WACC - 2 points
  E  average margin        historical average instead of the latest year
  F  rolling margin        rolling 5-year average (needs DCF build 2027-01-01a)
  G  15-year forecast      instead of 10
  H  terminal growth +1    long-term growth 1 point higher
  I  B and C together

and solves for the WACC at which our value equals the broker's target (the
discount rate the target implies under our cash flows).

Gap = ln(our value / broker target): 0 means equal, -0.69 means half. The
summary shows the median gap for each version and how much of the base gap
each one closes. It writes nothing to the database; per-company results go
to gap_decomp.csv.

Needs DCF build 2027-01-02a on the app (terminal_ronic option).

    python gap_decomp.py > gap.txt
"""
import csv
import math
import os
import statistics as st
import sys
import time

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
HERE = os.path.dirname(os.path.abspath(__file__))
NEED_BUILD = "2027-01-02a"


def variants(base):
    w, g = base["wacc"], base["g"]
    return [("B", "return on new capital = historical ROIC", {"terminal_ronic": "hist"}),
            ("C", "WACC - 1 point", {"wacc_override": round(w - 0.01, 5)}),
            ("D", "WACC - 2 points", {"wacc_override": round(w - 0.02, 5)}),
            ("E", "average margin", {"margin_basis": "average"}),
            ("F", "rolling 5-year margin", {"margin_basis": "rolling5"}),
            ("G", "15-year forecast", {"projection_years": 15}),
            ("H", "terminal growth + 1 point", {"terminal_growth_rate": round(g + 0.01, 5)}),
            ("I", "B and C together", {"terminal_ronic": "hist", "wacc_override": round(w - 0.01, 5)})]


def dcf(client, symbol, **params):
    p = {"ticker": symbol, "market": "india"}
    p.update(params)
    for attempt in range(3):
        try:
            resp = client.get(f"{API}/dcf", params=p)
            if resp.status_code != 200:
                err = f"HTTP {resp.status_code}: {resp.text.strip()[:80]}"
            else:
                return resp.json()
        except Exception as e:
            err = str(e)[:120]
        time.sleep(5 * (attempt + 1))
    return {"error": err}


def gap(v, tp):
    return math.log(v / tp) if v and v > 0 and tp and tp > 0 else None


def implied_wacc(client, symbol, tp, g, lo=None, hi=0.25, steps=8):
    """WACC at which our value per share equals the target (value falls as
    WACC rises). None when even the lowest WACC tried stays below target."""
    lo = lo if lo is not None else g + 0.015
    v_lo = dcf(client, symbol, wacc_override=lo).get("intrinsic_value_per_share")
    if not v_lo or v_lo < tp:
        return None, v_lo
    for _ in range(steps):
        mid = (lo + hi) / 2
        v = dcf(client, symbol, wacc_override=mid).get("intrinsic_value_per_share")
        if v is not None and v >= tp:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2, None


def main():
    rows = [r for r in csv.DictReader(open(os.path.join(HERE, "broker_reports.csv"), encoding="utf-8"))
            if r.get("model") == "dcf" and r.get("target_price")]
    print(f"API {API}; {len(rows)} DCF companies with a broker target\n")
    out, t0, failed_in_a_row = [], time.time(), 0
    with httpx.Client(timeout=150.0) as c:
        for i, r in enumerate(rows, 1):
            sym, tp = r["symbol"], float(r["target_price"])
            el = time.time() - t0
            left = el / (i - 1) * (len(rows) - i + 1) / 60 if i > 1 else None
            sys.stderr.write(f"  {i}/{len(rows)} {sym}, {el/60:.0f} min so far"
                             + (f", about {left:.0f} min left" if left is not None else "") + "\n")
            sys.stderr.flush()
            b = dcf(c, sym)
            if b.get("error") or not b.get("intrinsic_value_per_share"):
                print(f"  {sym}: base DCF failed ({str(b.get('error'))[:80]})")
                failed_in_a_row += 1
                if failed_in_a_row >= 3 and not out:
                    raise SystemExit(f"STOPPED: the app failed for the first 3 companies (last: "
                                     f"{str(b.get('error'))[:100]}). It may be restarting after a "
                                     f"deploy or down; run this again when {API}/dcf?ticker=TCS&market=india "
                                     f"returns a valuation.")
                continue
            failed_in_a_row = 0
            build = str(b.get("dcf_build", ""))[:11]
            if build < NEED_BUILD:
                raise SystemExit(f"The app runs DCF build {build}; this needs {NEED_BUILD} or later "
                                 f"(terminal_ronic option). Deploy main.py first.")
            tre = (b.get("assumptions_applied") or {}).get("terminal_reinvestment") or {}
            base = {"wacc": b["wacc"], "g": (b.get("derived_growth_rates") or {}).get("terminal_growth", 0.05)}
            row = {"symbol": sym, "broker_target": tp, "price": round(b["current_price"], 2),
                   "A_value": b["intrinsic_value_per_share"], "A_verdict": b.get("verdict"),
                   "wacc": round(b["wacc"], 4), "ke": round(b.get("cost_of_equity") or 0, 4),
                   "moat": tre.get("moat")}
            med = None
            hr = [x.get("roic") for x in (tre.get("historical_roic") or []) if x.get("roic") is not None]
            if hr:
                s = sorted(hr)
                med = s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2
            row["hist_roic"] = round(med, 4) if med is not None else None
            for k, label, params in variants(base):
                d = dcf(c, sym, **params)
                row[f"{k}_value"] = d.get("intrinsic_value_per_share") if not d.get("error") else None
                time.sleep(0.2)
            iw, v_lo = implied_wacc(c, sym, tp, base["g"])
            row["implied_wacc"] = round(iw, 4) if iw is not None else None
            row["value_at_lowest_wacc"] = v_lo
            out.append(row)

    with open(os.path.join(HERE, "gap_decomp.csv"), "w", newline="", encoding="utf-8") as fh:
        keys = list(out[0].keys()) if out else []
        for r in out:
            for k in r:
                if k not in keys:
                    keys.append(k)
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(out)

    labels = [("A", "base (today's default)")] + [(k, l) for k, l, _ in variants({"wacc": 0.1, "g": 0.05})]
    print(f"{'symbol':<11}{'target':>8}{'price':>8}" + "".join(f"{k:>8}" for k, _ in labels)
          + f"{'WACC':>7}{'needed':>8}{'ROIC':>7}")
    for r in out:
        print(f"{r['symbol']:<11}{r['broker_target']:>8,.0f}{r['price']:>8,.0f}"
              + "".join(f"{(r.get(k + '_value') or 0):>8,.0f}" for k, _ in labels)
              + f"{r['wacc']*100:>6.1f}%"
              + (f"{r['implied_wacc']*100:>7.1f}%" if r.get("implied_wacc") else f"{'-':>8}")
              + (f"{r['hist_roic']*100:>6.0f}%" if r.get("hist_roic") is not None else f"{'-':>7}"))

    print("\nGAP TO THE BROKER TARGET (median of ln(our value / target); -0.69 = half)")
    base_gaps = {r["symbol"]: gap(r["A_value"], r["broker_target"]) for r in out}
    for k, label in labels:
        gs = [(r["symbol"], gap(r.get(f"{k}_value"), r["broker_target"])) for r in out]
        gs = [(s, x) for s, x in gs if x is not None and base_gaps.get(s) is not None]
        if not gs:
            print(f"  {k} {label:<42} no values")
            continue
        m = st.median(x for _, x in gs)
        closed = st.median(x - base_gaps[s] for s, x in gs)
        share = (closed / -st.median(base_gaps[s] for s, _ in gs)
                 if k != "A" and st.median(base_gaps[s] for s, _ in gs) < 0 else None)
        print(f"  {k} {label:<42} median gap {m:+.2f} ({(math.exp(m)-1)*100:+.0f}%)"
              + (f" | closes {closed:+.2f}" + (f" ({share*100:.0f}% of the base gap)" if share is not None else "")
                 if k != "A" else "") + f" | n {len(gs)}")
    iws = [(r["implied_wacc"], r["wacc"]) for r in out if r.get("implied_wacc")]
    if iws:
        print(f"\nWACC the broker targets imply under our cash flows: median {st.median(x for x, _ in iws)*100:.1f}% "
              f"vs our median {st.median(y for _, y in iws)*100:.1f}% ({len(iws)} companies); "
              f"{sum(1 for r in out if not r.get('implied_wacc'))} cannot reach the target at any WACC above g + 1.5 points")
    print("\nPer-company values: gap_decomp.csv. Read-only: nothing was written to the database.")


if __name__ == "__main__":
    main()
