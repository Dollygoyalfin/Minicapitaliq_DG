"""Read-only probe (laptop, 1 Jan 2027): why CASY has no FY2026 total
expenses, and which US companies store total expenses WITHOUT depreciation.

Part A: every CASY tag for revenue, costs, expenses, depreciation, interest
        and pre-tax income, FY2022-FY2026, straight from SEC company facts.
Part B: the store, all US companies: revenue - total expenses should equal
        operating profit, i.e. pre-tax income + interest (plus small other
        items). When the gap equals depreciation, depreciation is missing
        from total expenses and the DCF adds it back without ever deducting it.

    python probe_us_expenses.py > probe_us_expenses.txt          (CASY)
    python probe_us_expenses.py PCAR NVR > probe_pcar_nvr.txt     (any tickers)
Writes nothing.
"""
import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import sec_edgar_layer as S
from data_store import _conn

keys = ("Revenue", "Cost", "Expense", "Depreciation", "Amortization", "Interest",
        "BeforeIncomeTaxes", "OperatingIncome", "SellingGeneral", "NetIncome", "ProfitLoss")
years = [2026, 2025, 2024, 2023, 2022]
for TK in [a.upper() for a in sys.argv[1:]] or ["CASY"]:
    print("=" * 72 + f"\nPART A: {TK} tags from SEC company facts\n" + "=" * 72)
    cik = S.ticker_to_cik(TK)
    facts = S._fetch_company_facts(cik)
    print("CIK", cik, "| profile:", S._detect_filer_profile(facts))
    try:
        inc = S._build_dataframes(facts)[0]
        te = inc.loc["Total Expenses"] if "Total Expenses" in inc.index else None
        print("layer build", S.SEC_LAYER_BUILD[:11], "| total expenses by year ($m):",
              {c: (round(v / 1e6, 1) if v == v and v is not None else None) for c, v in te.items()} if te is not None else "no row")
    except Exception as e:
        print("layer build failed:", str(e)[:150])
    print(f"{'tag':<92}" + "".join(f"{y:>14}" for y in years))
    for tag in sorted(facts.get("facts", {}).get("us-gaap", {})):
        if not any(k in tag for k in keys):
            continue
        d = S._get_concept_annual(facts, tag)
        if not any(d.get(y) is not None for y in (2024, 2025, 2026)):
            continue
        print(f"{tag[:91]:<92}" + "".join(f"{(d.get(y) or 0)/1e6:>14,.1f}" if d.get(y) is not None else f"{'-':>14}" for y in years))
    ext = [t for t in facts.get("facts", {}) if t not in ("us-gaap", "dei")]
    print("other taxonomies:", ext)
    for t in ext:
        for tag in sorted(facts["facts"][t]):
            if any(k in tag for k in keys):
                print("  ", t, tag)
    print()

print("\n" + "=" * 72 + "\nPART B: store rows where revenue - expenses - (pretax + interest) = D&A\n" + "=" * 72)
conn = _conn()
with conn.cursor() as cur:
    cur.execute("""SELECT i.ticker, c.industry, i.fiscal_year, i.revenue, i.total_expenses,
                          i.pretax_income, i.interest_expense, i.depreciation
                   FROM income_statements i JOIN companies c USING (ticker)
                   WHERE c.market = 'us' ORDER BY i.ticker, i.fiscal_year DESC""")
    rows = cur.fetchall()
conn.close()
by = {}
for t, ind, fy, rev, exp, pt, ie, da in rows:
    by.setdefault((t, ind), []).append((fy, rev, exp, pt, ie, da))
hits, casy = [], None
for (t, ind), yrs in by.items():
    n_ok, n_hit, lines = 0, 0, []
    for fy, rev, exp, pt, ie, da in yrs:
        if None in (rev, exp, pt, da) or not rev or not da or da < 0.01 * rev:
            lines.append((fy, rev, exp, pt, ie, da, None))
            continue
        gap = rev - exp - (pt + abs(ie or 0))
        r = gap / da
        n_ok += 1
        if 0.95 <= r <= 1.05:
            n_hit += 1
        lines.append((fy, rev, exp, pt, ie, da, r))
    if t == "CASY":
        casy = lines
    if n_hit >= 2 or (n_ok and n_hit == n_ok):
        hits.append((t, ind, n_hit, n_ok, lines))
print(f"{len(by)} US companies checked; {len(hits)} with depreciation missing from total expenses in 2+ years\n")
for t, ind, n_hit, n_ok, lines in hits:
    print(f"{t:<7} {str(ind)[:40]:<41} {n_hit}/{n_ok} years   gap / D&A by year: "
          + ", ".join(f"FY{fy} {r:.2f}" for fy, *_, r in lines if r is not None))
print("\nCASY as stored ($m):")
for fy, rev, exp, pt, ie, da, r in (casy or []):
    f = lambda v: f"{v/1e6:,.0f}" if v is not None else "-"
    print(f"  FY{fy}: revenue {f(rev)}, total expenses {f(exp)}, pretax {f(pt)}, interest {f(ie)}, "
          f"D&A {f(da)}, gap/D&A {r:.2f}" if r is not None else
          f"  FY{fy}: revenue {f(rev)}, total expenses {f(exp)}, pretax {f(pt)}, interest {f(ie)}, D&A {f(da)}")
