"""Broker forecast check against the year-to-date actuals (3 Jan 2027;
rule as approved by Yllod on 1 Jan: adjusted for last year's share of the
year in the same months, flagged beyond 10%).

Read-only, laptop (needs NSE and DATABASE_URL). For every company with a
Year 1 estimate in forecasts.csv, reads the year-to-date revenue from the
company's latest quarterly NSE filing on the forecast's basis (30 Sep for a
March year end: 6 months, April to September; a December year end's 30 Sep
filing: 9 months), and asks whether the broker's full-year figure fits it, season for season:

  last year's share = last year's revenue for the same months (same basis,
                      from last year's filing for the same date) / last
                      year's full-year revenue as reported
  seasonal run-rate = year to date / last year's share
  gap               = broker full year / seasonal run-rate - 1
  rest-of-year growth = (broker - year to date) / (last full year - last
                      year's same months) - 1, shown beside it

Last full year = the store's revenue for that year, or the pro-forma figure
from acquisitions.csv when there is one (Torrent: JB Pharma for 12 months),
so an acquisition does not read as growth.

A row is marked CHECK when the gap is more than 10% either way. A company
whose filing for the same months last year cannot be read is "not checked"
(a flat run-rate would flag every seasonal business: Data Patterns and
Waaree were flagged that way by the 3 Jan version). Last year's share uses
reported revenue, so an acquisition consolidated late in the year (Torrent)
shifts it slightly; the pro-forma year is shown for growth. Nothing is
written to the database and forecasts.csv is not touched.

    python forecast_check.py > forecast_check.txt
Writes forecast_check.csv next to it.
"""
import csv
import os
import sys
from datetime import date

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

HERE = os.path.dirname(os.path.abspath(__file__))
CR = 1e7
SEASONAL_GAP = 0.10      # Yllod, 1 Jan 2027
MAX_FILINGS = 3          # newest quarterly filings tried per company


def _f(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


def load_estimates(path=None):
    """{symbol: (fiscal year, revenue in rupees, basis, source, report date)}
    for each company's first estimate year."""
    path = path or os.path.join(HERE, "forecasts.csv")
    best = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if (r.get("type") or "").strip() != "estimate":
                continue
            rev, fy = _f(r.get("revenue_cr")), int(_f(r.get("fiscal_year")) or 0)
            sym = (r.get("symbol") or "").strip().upper()
            if not (sym and fy and rev):
                continue
            if sym not in best or fy < best[sym][0]:
                best[sym] = (fy, rev * CR, (r.get("basis") or "").strip().lower(),
                             (r.get("source") or "").strip(), (r.get("report_date") or "").strip(),
                             (r.get("note") or "").strip())
    return best


def load_pro_forma(path=None):
    """{(symbol, fiscal year): pro-forma revenue in rupees} from acquisitions.csv."""
    path = path or os.path.join(HERE, "acquisitions.csv")
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            pf, fy = _f(r.get("pro_forma_revenue_cr")), int(_f(r.get("fiscal_year")) or 0)
            if pf and fy and (r.get("source") or "").strip():
                out[((r.get("symbol") or "").strip().upper(), fy)] = pf * CR
    return out


def interim_fy(period_end, ytd_days):
    """Fiscal year an interim period belongs to: the year after the year end
    it counts from (30 Sep 2026 after 6 months -> year end Mar 2026 -> FY2027;
    fiscal years are labelled by the calendar year they end in)."""
    months = int(round(ytd_days / 30.44))
    y, m = period_end.year, period_end.month - months
    while m <= 0:
        m += 12
        y -= 1
    return y + 1, months


def judge(ytd, est, prior, ytd_last, prior_reported):
    """Pure function: the numbers and the flag for one company. `ytd` and
    `ytd_last` are revenue for the same months this year and last year,
    `prior_reported` last year's full year as reported, `prior` the base for
    growth (pro forma when there is one)."""
    rest = est - ytd
    share = ytd_last / prior_reported if ytd_last and prior_reported else None
    seasonal = ytd / share if share else None
    gap = est / seasonal - 1 if seasonal else None
    rest_last = prior_reported - ytd_last if share else None
    rest_growth = rest / rest_last - 1 if rest_last and rest_last > 0 else None
    flags = []
    if gap is not None and round(abs(gap), 9) > SEASONAL_GAP:
        flags.append(f"broker is {gap:+.0%} from the seasonal run-rate "
                     f"(this year's months / last year's share {share:.0%}); "
                     f"the rest of the year must grow {rest_growth:+.0%} on last year's"
                     if rest_growth is not None else
                     f"broker is {gap:+.0%} from the seasonal run-rate")
    return {"implied_rest": rest, "last_year_share": share, "seasonal_run_rate": seasonal,
            "gap": gap, "ytd_growth": (ytd / ytd_last - 1) if ytd_last else None,
            "rest_growth": rest_growth,
            "broker_growth": est / prior - 1 if prior else None, "flags": flags}


def store_revenue(cur, symbol, fy):
    cur.execute("SELECT revenue FROM income_statements WHERE ticker = %s AND fiscal_year = %s",
                (symbol + ".NS", int(fy)))
    r = cur.fetchone()
    return r[0] if r and r[0] else None


def read_h1(P, symbol, basis, fy):
    """(period_end, ytd revenue, ytd days, note) from the newest quarterly
    filing on `basis` whose year to date belongs to `fy`."""
    cands = [c for c in P.half_year_filings(symbol) if c[1] == basis]
    if not cands:
        return None, None, None, f"no {basis} quarterly filing on NSE"
    seen = []
    for d, _b, url, _ts in cands[:MAX_FILINGS]:
        got = P.read_ytd_revenue(P._nse_get(url).content, d)
        if not got["ytd_revenue"] or not got["ytd_days"]:
            seen.append(f"{d}: no sure year-to-date revenue")
            continue
        ify, months = interim_fy(d, got["ytd_days"])
        if ify != fy:
            seen.append(f"{d}: {months} months of FY{ify}")
            continue
        return d, got["ytd_revenue"], got["ytd_days"], None
    return None, None, None, "no interim period of FY%d (%s)" % (fy, "; ".join(seen))


def same_months_last_year(P, symbol, basis, period_end, ytd_days):
    """(revenue, note) for the same months a year earlier, from last year's
    filing for the same date on the same basis; the period must be the same
    length (within 5 days)."""
    try:
        target = period_end.replace(year=period_end.year - 1)
    except ValueError:                        # 29 Feb
        target = period_end.replace(year=period_end.year - 1, day=28)
    cands = [c for c in P.half_year_filings(symbol) if c[1] == basis and c[0] == target]
    if not cands:
        return None, f"no {basis} filing for {target}"
    got = P.read_ytd_revenue(P._nse_get(cands[0][2]).content, target)
    if not got["ytd_revenue"] or not got["ytd_days"]:
        return None, f"{target}: no sure year-to-date revenue"
    if abs(got["ytd_days"] - ytd_days) > 5:
        return None, f"{target} covers {got['ytd_days']} days, this year {ytd_days}"
    return got["ytd_revenue"], None


def main():
    import time
    import india_data_pipeline as P
    from data_store import _conn
    est = load_estimates()
    pro = load_pro_forma()
    print(f"Broker forecast check | {len(est)} companies with a Year 1 estimate | "
          f"seasonal run-rate, flagged beyond {SEASONAL_GAP:.0%}\n")
    rows = []
    conn = _conn()
    try:
        cur = conn.cursor()
        for sym in sorted(est):
            fy, rev, basis, src, rdate, fnote = est[sym]
            reviewed = "reviewed" in fnote.lower()
            reported = store_revenue(cur, sym, fy - 1)
            prior = pro.get((sym, fy - 1)) or reported
            prior_note = "pro forma" if (sym, fy - 1) in pro else "store"
            try:
                pe, h1, days, note = read_h1(P, sym, basis, fy)
            except Exception as e:
                pe, h1, days, note = None, None, None, f"failed ({str(e)[:80]})"
            row = {"symbol": sym, "fy": fy, "basis": basis, "broker": src, "report_date": rdate,
                   "broker_revenue_cr": round(rev / CR, 1),
                   "prior_year_cr": round(prior / CR, 1) if prior else None,
                   "prior_basis": prior_note, "period_end": pe, "ytd_days": days,
                   "h1_cr": round(h1 / CR, 1) if h1 else None}
            last, last_note = (None, None)
            if h1:
                try:
                    last, last_note = same_months_last_year(P, sym, basis, pe, days)
                except Exception as e:
                    last, last_note = None, f"last year's filing failed ({str(e)[:60]})"
            if h1 and last and reported:
                months = int(round(days / 30.44))
                j = judge(h1, rev, prior, last, reported)
                r4 = lambda v: round(v, 4) if v is not None else None
                row.update(last_year_same_months_cr=round(last / CR, 1),
                           last_year_share=r4(j["last_year_share"]),
                           seasonal_run_rate_cr=round(j["seasonal_run_rate"] / CR, 1),
                           gap=r4(j["gap"]), ytd_growth=r4(j["ytd_growth"]),
                           implied_rest_cr=round(j["implied_rest"] / CR, 1),
                           rest_growth=r4(j["rest_growth"]), broker_growth=r4(j["broker_growth"]),
                           result=("CHECK, reviewed: kept" if j["flags"] and reviewed
                                   else "CHECK" if j["flags"] else "ok"),
                           why="; ".join(j["flags"]))
                print(f"  {sym:<11} FY{fy} broker {rev / CR:>10,.0f} cr | {months} months to {pe} "
                      f"{h1 / CR:>9,.0f} cr ({j['ytd_growth']:+.1%} on last year's {last / CR:,.0f}) | "
                      f"last year's share {j['last_year_share']:.0%} -> seasonal run-rate "
                      f"{j['seasonal_run_rate'] / CR:,.0f} cr, broker {j['gap']:+.1%} | "
                      + (f"rest of year {j['rest_growth']:+.1%} | " if j["rest_growth"] is not None else "")
                      + (("CHECK, reviewed and kept (forecasts.csv note): " if reviewed else "CHECK: ")
                         + "; ".join(j["flags"]) if j["flags"] else "ok"))
            elif h1:
                why = last_note or "no reported revenue for last year in the store"
                row.update(result="not checked", why=why)
                print(f"  {sym:<11} FY{fy} broker {rev / CR:>10,.0f} cr | not checked: {why}")
            else:
                row.update(result="not checked", why=note)
                print(f"  {sym:<11} FY{fy} broker {rev / CR:>10,.0f} cr | not checked: {note}")
            rows.append(row)
            time.sleep(1.0)
    finally:
        conn.close()
    out = os.path.join(HERE, "forecast_check.csv")
    cols = ["symbol", "fy", "basis", "broker", "report_date", "broker_revenue_cr", "prior_year_cr",
            "prior_basis", "period_end", "ytd_days", "h1_cr", "last_year_same_months_cr",
            "last_year_share", "seasonal_run_rate_cr", "gap", "ytd_growth", "implied_rest_cr",
            "rest_growth", "broker_growth", "result", "why"]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c) for c in cols})
    n_rev = sum(1 for r in rows if r["result"] == "CHECK, reviewed: kept")
    n_chk = sum(1 for r in rows if r["result"] == "CHECK")
    n_ok = sum(1 for r in rows if r["result"] == "ok")
    print(f"\n{n_ok} fit the year to date, {n_chk} to check, {n_rev} flagged but reviewed and kept, "
          f"{len(rows) - n_ok - n_chk - n_rev} not checked. "
          f"Written: {out}. Read-only: nothing changed in the database or forecasts.csv.")


if __name__ == "__main__":
    main()
