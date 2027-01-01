"""Read-only week 3 check: our valuations against the broker reports (30 Dec 2026).

Reads broker_reports.csv (next to this script), and for each company:
  1. basis check: the report's base-year revenue against the store's revenue
     for the same fiscal year (within 2% = same basis), and the store's
     filing basis for that year;
  2. calls the live app: /dcf, /residual-income or /sotp (the row's model);
  3. prints our value next to the broker's target and today's price.
Writes report_comparison.csv, and forecasts_proposed.csv with Years 1-2 rows
for companies marked "yes, after basis check" whose basis check passed and
whose report is at most MAX_AGE_MONTHS old. Nothing is written to the
database and forecasts.csv is not touched: review the proposed rows, then
copy the ones you accept into forecasts.csv.

    python compare_reports.py > reports.txt
"""
import csv
import datetime as dt
import os
import sys
import time

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
HERE = os.path.dirname(os.path.abspath(__file__))
MAX_AGE_MONTHS = 9
BASIS_TOL = 0.02
CR = 1e7
ENDPOINT = {"dcf": "/dcf", "residual_income": "/residual-income", "sotp": "/sotp"}


def _f(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


def months_old(date_text, today):
    try:
        d = dt.date.fromisoformat(str(date_text)[:10])
    except ValueError:
        try:
            d = dt.date.fromisoformat(str(date_text)[:7] + "-15")
        except ValueError:
            return None
    return (today - d).days / 30.44


def store_revenue(cur, symbol, fy):
    cur.execute("SELECT revenue, filing_basis FROM income_statements "
                "WHERE ticker = %s AND fiscal_year = %s", (symbol + ".NS", int(fy)))
    r = cur.fetchone()
    return (r[0], (r[1] or "").lower()) if r else (None, None)


def main():
    from data_store import _conn
    today = dt.date.today()
    rows = list(csv.DictReader(open(os.path.join(HERE, "broker_reports.csv"), encoding="utf-8")))
    conn = _conn()
    cur = conn.cursor()
    out, proposed = [], []
    print(f"API {API}; {len(rows)} reports; {today}\n")
    hdr = (f"{'symbol':11} {'model':15} {'rating':6} {'TP':>8} {'price':>8} {'ours':>9} "
           f"{'ours/TP':>8} {'TP upside':>9}  basis check / our verdict")
    print(hdr)
    print("-" * len(hdr))
    with httpx.Client(timeout=180.0) as c:
        for r in rows:
            sym, model = r["symbol"], r["model"]
            factor = _f(r["per_share_factor"]) or 1.0
            tp = (_f(r["target_price"]) or 0) * factor or None
            res = {"symbol": sym, "model": model, "broker": r["broker"], "report_date": r["report_date"],
                   "rating": r["rating"], "target_price_adj": round(tp, 2) if tp else None,
                   "flags": r["flags"]}
            # basis check (revenue lines only)
            chk = ""
            if r["base_fy"] and _f(r["base_revenue_cr"]):
                rev, basis = store_revenue(cur, sym, r["base_fy"])
                if rev is None:
                    chk = f"no stored FY{r['base_fy']}"
                    res["basis_match"] = None
                else:
                    gap = rev / CR / _f(r["base_revenue_cr"]) - 1
                    res.update(store_revenue_cr=round(rev / CR, 1), revenue_gap_pct=round(gap * 100, 2),
                               store_basis=basis, basis_match=abs(gap) <= BASIS_TOL)
                    rb = (r.get("basis") or "").strip().lower()
                    if abs(gap) <= BASIS_TOL:
                        chk = (f"FY{r['base_fy']} revenue matches ({gap:+.1%}, "
                               f"store {basis or 'basis not recorded'})")
                    elif rb in ("standalone", "consolidated") and basis and rb not in basis:
                        # Expected: the report is on the other basis (a bank on its
                        # own vs the group with insurance arms). Not a data problem;
                        # no forecast rows, the bases differ.
                        chk = (f"not comparable: report {rb}, store {basis} "
                               f"(FY{r['base_fy']} revenue {gap:+.1%}, expected)")
                    else:
                        chk = (f"FY{r['base_fy']} revenue differs ({gap:+.1%}, "
                               f"store {basis or 'basis not recorded'})")
            # our value
            try:
                d = c.get(API + ENDPOINT[model], params={"ticker": sym, "market": "india"}).json()
            except Exception as e:
                d = {"error": str(e)[:80]}
            ours = d.get("value_per_share") if model == "sotp" else d.get("intrinsic_value_per_share")
            price = d.get("current_price")
            verdict = d.get("verdict") or d.get("status") or d.get("error")
            res.update(our_value=ours, current_price=price, our_verdict=verdict)
            if model == "residual_income" and isinstance(d.get("justified_pb"), dict):
                res["justified_pb_value"] = d["justified_pb"].get("value_per_share")
                res["our_book_value_per_share"] = d.get("book_value_per_share")
            ratio = (ours / tp) if (ours and tp) else None
            tp_up = (tp / price - 1) if (tp and price) else None
            res.update(ours_vs_tp_pct=round((ratio - 1) * 100, 1) if ratio else None,
                       tp_upside_today_pct=round(tp_up * 100, 1) if tp_up is not None else None)
            print(f"{sym:11} {model:15} {r['rating'][:6]:6} {tp or 0:>8,.0f} {price or 0:>8,.0f} "
                  f"{(ours or 0):>9,.0f} {(f'{(ratio - 1):+.0%}' if ratio else '-'):>8} "
                  f"{(f'{tp_up:+.0%}' if tp_up is not None else '-'):>9}  {chk + ' / ' if chk else ''}{verdict}")
            out.append(res)
            # proposed forecast rows
            age = months_old(r["report_date"], today)
            if (r["use_for_forecasts"].startswith("yes") and res.get("basis_match")
                    and res.get("store_basis") and age is not None and age <= MAX_AGE_MONTHS):
                for fy, rev_k, eps_k, typ in ((r["base_fy"], "base_revenue_cr", "eps_base", "actual"),
                                              (r["fy1"], "revenue_fy1_cr", "eps_fy1", "estimate"),
                                              (int(r["fy1"]) + 1, "revenue_fy2_cr", "eps_fy2", "estimate")):
                    proposed.append({"symbol": sym, "fiscal_year": fy, "type": typ,
                                     "revenue_cr": r[rev_k], "eps": r[eps_k],
                                     "basis": res["store_basis"], "source": r["broker"],
                                     "report_date": r["report_date"],
                                     "note": f"{r['report']}; basis by revenue check "
                                             f"({res['revenue_gap_pct']:+.2f}% vs store)"})
            time.sleep(0.3)
    conn.close()
    keys = sorted({k for x in out for k in x}, key=lambda k: (k not in ("symbol", "model"), k))
    with open(os.path.join(HERE, "report_comparison.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(out)
    with open(os.path.join(HERE, "forecasts_proposed.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["symbol", "fiscal_year", "type", "revenue_cr", "eps",
                                           "basis", "source", "report_date", "note"])
        w.writeheader()
        w.writerows(proposed)
    print(f"\nreport_comparison.csv written; forecasts_proposed.csv has {len(proposed)} rows "
          f"(review before copying into forecasts.csv)")


if __name__ == "__main__":
    main()
