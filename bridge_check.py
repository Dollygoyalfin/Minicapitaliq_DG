"""Read-only check of the DCF equity bridge (31 Dec 2026).

For each company, the live /dcf answer's bridge lines are compared with the
stored balance sheet of the newest fiscal year (the figures the pipeline read
from the filing):

  cash and equivalents     balance_sheets.cash
  other bank balances      balance_sheets.other_bank_balances
  current investments      balance_sheets.current_investments
  current loans given      balance_sheets.loans_current
  non-current investments  balance_sheets.long_term_investments
  equity-method holdings   balance_sheets.equity_method_investments
  borrowings               balance_sheets.total_debt, and companies.total_debt
                           (the bridge takes debt from the company record)
  non-current payables     balance_sheets.trade_payables_noncurrent
  minority interest filed  balance_sheets.minority_interest

A line passes when it is within 5% of the stored figure, or within Rs 1 crore
(small lines). Three sums are checked as well: the lines add up to the equity
value, the cash lines add up to the total cash used, and equity value / shares
is the value per share. Lease liabilities (no stored figure) and minority
interest at market value are shown for information.

Nothing is written to the database.

    python bridge_check.py                      > bridge_check.txt
    python bridge_check.py TCS DIXON CCL        > bridge_check.txt

Needs DATABASE_URL; MINITRADEIQ_API overrides the app address. Writes
bridge_check.csv next to this script.
"""
import csv
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

BRIDGE_BUILD = "2026-12-31a"
API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
HERE = os.path.dirname(os.path.abspath(__file__))
CR = 1e7
TOL_PCT = 0.05
TOL_ABS = 1 * CR
SUM_TOL = 0.001          # sums within 0.1% (rounding to paise in the answer)

# The test stocks of 31 Dec plus the broker-report companies valued by DCF
DEFAULT_SYMBOLS = ["CCL", "COHANCE", "ARVSMART", "SONATSOFTW", "TCS", "TORNTPHARM",
                   "CONCORDBIO", "DATAPATTNS", "DIXON"]

# (label, bridge key, store column, sign in the bridge)
LINES = [
    ("cash and equivalents",     "cash_and_equivalents",      "cash",                      +1),
    ("other bank balances",      "other_bank_balances",       "other_bank_balances",       +1),
    ("current investments",      "current_investments",       "current_investments",       +1),
    ("current loans given",      "current_loans_given",       "loans_current",             +1),
    ("non-current investments",  "non_current_investments",   "long_term_investments",     +1),
    ("equity-method holdings",   "equity_accounted_holdings", "equity_method_investments", +1),
    ("borrowings",               "borrowings",                "total_debt",                -1),
    ("non-current payables",     "non_current_trade_payables", "trade_payables_noncurrent", -1),
    ("minority interest filed",  "minority_interest_filed",   "minority_interest",         -1),
]
SUM_KEYS = ["cash_and_equivalents", "other_bank_balances", "current_investments",
            "inferred_cash_like", "current_loans_given", "non_current_investments",
            "equity_accounted_holdings", "borrowings", "lease_liabilities",
            "non_current_trade_payables", "minority_interest"]


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _cr(x):
    return "-" if x is None else f"{x / CR:,.2f}"


def line_status(bridge_amt, stored, label):
    """Pure function. bridge_amt and stored as positive amounts (rupees).
    Returns (status, gap, note)."""
    b = abs(bridge_amt or 0.0)
    if stored is None:
        if b <= TOL_ABS:
            return "ok", None, "not in the filing"
        return "CHECK", None, "in the bridge but not in the stored filing"
    s = abs(stored)
    gap = b - s
    if abs(gap) <= max(TOL_PCT * s, TOL_ABS):
        return "ok", gap, ""
    if b == 0 and s:
        return "CHECK", gap, "stored figure left out of the bridge"
    return "CHECK", gap, f"{gap / s * 100:+.1f}% vs stored" if s else "stored 0"


def check_one(sym, d, store_row, company_row):
    """Pure function: one company's rows for the report.
    d: the /dcf answer; store_row: dict of the newest balance_sheets row
    (fiscal_year included); company_row: dict with total_debt."""
    out = []
    bl = d.get("bridge_lines") or {}
    eq = _f(d.get("equity_value_dcf"))
    fy = store_row.get("fiscal_year") if store_row else None

    def add(item, bridge, stored, status, gap, note):
        out.append({"symbol": sym, "fiscal_year": fy, "item": item,
                    "bridge_cr": None if bridge is None else round(bridge / CR, 2),
                    "stored_cr": None if stored is None else round(stored / CR, 2),
                    "gap_cr": None if gap is None else round(gap / CR, 2),
                    "gap_pct_of_equity_value": (round(gap / eq * 100, 2)
                                                if gap is not None and eq else None),
                    "status": status, "note": note})

    for label, key, col, sign in LINES:
        b = _f(bl.get(key))
        s = _f(store_row.get(col)) if store_row else None
        st, gap, note = line_status(b, s, label)
        if key == "non_current_investments" and st == "CHECK" and not b and s:
            tc = _f(d.get("total_cash")) or 0.0
            if abs(s - tc) < 1e6:
                st, note = "ok", "left out on purpose: same figure as total cash (double-count guard)"
        if key == "other_bank_balances" and st == "CHECK" and not b and s \
                and "exclude_bank_balances=true" in str(d.get("cash_basis") or ""):
            st, note = "ok", "left out on request (exclude_bank_balances)"
        add(label, None if b is None else abs(b), s, st, gap, note)

    # Debt as the bridge actually takes it (company record), against the filing
    cd = _f((company_row or {}).get("total_debt"))
    sd = _f(store_row.get("total_debt")) if store_row else None
    if cd is not None or sd is not None:
        st, gap, note = line_status(cd, sd, "company record debt")
        add("debt: company record vs filing", cd, sd, st, gap,
            note or "the bridge reads the company record")

    # Information only
    mi, mif = _f(bl.get("minority_interest")), _f(bl.get("minority_interest_filed"))
    if mi is not None and mif is not None and abs(mi - mif) > TOL_ABS:
        add("minority interest used (info)", abs(mi), abs(mif), "info", abs(mi) - abs(mif),
            str(d.get("minority_interest_basis") or "")[:120])
    ll = _f(bl.get("lease_liabilities"))
    if ll:
        lb = bl.get("lease_estimate") or {}
        add("lease liabilities (info)", abs(ll), None, "info", None,
            f"basis: {lb.get('basis') if isinstance(lb, dict) else lb}")
    inf = _f(bl.get("inferred_cash_like"))
    if inf:
        add("inferred cash-like (info)", inf, None, "CHECK", None,
            "cash-like amount inferred, not filed: confirm it in the filing")

    # Sums
    ev = _f(d.get("enterprise_value"))
    if ev is not None and eq is not None:
        tot = ev + sum(_f(bl.get(k)) or 0.0 for k in SUM_KEYS)
        ok = abs(tot - eq) <= max(SUM_TOL * abs(eq), 1e5)
        add("sum: EV + bridge lines = equity value", tot, eq, "ok" if ok else "CHECK",
            tot - eq, "" if ok else "the lines do not add up to the equity value")
    tc = _f(d.get("total_cash"))
    if tc is not None:
        parts = sum(_f(bl.get(k)) or 0.0 for k in ("cash_and_equivalents", "other_bank_balances",
                                                  "current_investments", "inferred_cash_like"))
        ok = abs(parts - tc) <= max(SUM_TOL * abs(tc), 1e5)
        add("sum: cash lines = total cash", parts, tc, "ok" if ok else "CHECK", parts - tc, "")
    sh, ps = _f(d.get("shares_outstanding")), _f(d.get("intrinsic_value_per_share"))
    if eq is not None and sh and ps is not None:
        ok = abs(eq / sh - ps) <= max(0.01, 0.0005 * abs(ps))
        out.append({"symbol": sym, "fiscal_year": fy, "item": "sum: equity value / shares = per share",
                    "bridge_cr": None, "stored_cr": None, "gap_cr": None,
                    "gap_pct_of_equity_value": None, "status": "ok" if ok else "CHECK",
                    "note": f"{eq / sh:,.2f} vs {ps:,.2f}"})
    return out


def store_rows(cur, sym):
    t = sym if sym.endswith(".NS") else sym + ".NS"
    cur.execute("SELECT * FROM balance_sheets WHERE ticker=%s ORDER BY fiscal_year DESC LIMIT 1", (t,))
    r = cur.fetchone()
    bs = dict(zip([c[0] for c in cur.description], r)) if r else None
    cur.execute("SELECT total_debt, total_cash FROM companies WHERE ticker=%s", (t,))
    r = cur.fetchone()
    co = {"total_debt": r[0], "total_cash": r[1]} if r else None
    return bs, co


def symbols_from_args():
    syms = [a.upper() for a in sys.argv[1:] if not a.startswith("-")]
    if syms:
        return syms
    out = list(DEFAULT_SYMBOLS)
    path = os.path.join(HERE, "broker_reports.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                s = (r.get("symbol") or "").strip().upper()
                if s and (r.get("model") or "").strip().lower() == "dcf" and s not in out:
                    out.append(s)
    return out


def fetch_dcf(client, sym):
    r = client.get(API + "/dcf", params={"ticker": sym, "market": "india"})
    r.raise_for_status()
    return r.json()


def run(symbols, get_dcf, cur):
    rows, problems = [], {}
    for sym in symbols:
        try:
            d = get_dcf(sym)
        except Exception as e:
            print(f"\n{sym}: /dcf failed ({str(e)[:150]})")
            problems[sym] = "dcf call failed"
            continue
        if d.get("error"):
            print(f"\n{sym}: /dcf error: {str(d['error'])[:200]}")
            problems[sym] = "dcf error"
            continue
        bs, co = store_rows(cur, sym)
        if not bs:
            print(f"\n{sym}: no stored balance sheet")
            problems[sym] = "no stored balance sheet"
            continue
        res = check_one(sym, d, bs, co)
        rows += res
        n_bad = sum(1 for r in res if r["status"] == "CHECK")
        print(f"\n{sym}  FY{bs.get('fiscal_year')} {bs.get('filing_basis') or ''}  "
              f"source {d.get('data_source') or '-'}  verdict {d.get('verdict')}  "
              f"-> {'all lines agree' if not n_bad else str(n_bad) + ' to check'}")
        print(f"  {'item':40} {'bridge cr':>14} {'stored cr':>14} {'gap cr':>12} {'% of eq':>8}  status")
        for r in res:
            if (r["status"] == "ok" and not r["bridge_cr"] and not r["stored_cr"]
                    and not r["item"].startswith("sum:")):
                continue        # both empty: nothing to show
            print(f"  {r['item'][:40]:40} {_cr(None if r['bridge_cr'] is None else r['bridge_cr'] * CR):>14} "
                  f"{_cr(None if r['stored_cr'] is None else r['stored_cr'] * CR):>14} "
                  f"{_cr(None if r['gap_cr'] is None else r['gap_cr'] * CR):>12} "
                  f"{'' if r['gap_pct_of_equity_value'] is None else format(r['gap_pct_of_equity_value'], '+.2f'):>8}"
                  f"  {r['status']}{('  ' + r['note']) if r['note'] else ''}")
        if n_bad:
            problems[sym] = f"{n_bad} line(s) to check"
    return rows, problems


def main():
    import httpx
    import psycopg2
    symbols = symbols_from_args()
    print(f"bridge_check {BRIDGE_BUILD}  app {API}  {len(symbols)} companies")
    print(f"pass: within {TOL_PCT:.0%} of the stored figure or Rs {TOL_ABS / CR:g} crore; "
          f"sums within {SUM_TOL:.1%}")
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    conn.set_session(readonly=True)          # this check never writes
    try:
        with conn.cursor() as cur, httpx.Client(timeout=180.0) as client:
            rows, problems = run(symbols, lambda s: fetch_dcf(client, s), cur)
    finally:
        conn.rollback()
        conn.close()
    path = os.path.join(HERE, "bridge_check.csv")
    cols = ["symbol", "fiscal_year", "item", "bridge_cr", "stored_cr", "gap_cr",
            "gap_pct_of_equity_value", "status", "note"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    ok = [s for s in symbols if s not in problems]
    print(f"\nSummary: {len(ok)}/{len(symbols)} companies with every line agreeing.")
    for s, why in problems.items():
        print(f"  {s}: {why}")
    print(f"Wrote {path}")


if __name__ == "__main__":
    main()
