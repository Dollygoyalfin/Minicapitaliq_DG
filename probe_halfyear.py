"""Read-only probe (31 Dec 2026): what does the latest half-year filing hold?

For each symbol, lists NSE's integrated financial filings, takes the latest
one for the quarter ending September (the half-year, when companies publish
a balance sheet), and prints:
  - every context with its dates and number of numeric facts;
  - the balance-sheet facts at the half-year date (instant contexts), with
    the pipeline's own reading of them (current assets, cash, borrowings,
    minority interest, equity, paid-up capital, face value);
  - which of the bridge lines are present.
This shows whether the half-year statement carries the full balance sheet
we need before anything is built on it. Nothing is written to the database.

    python probe_halfyear.py TORNTPHARM TCS HDFCBANK > probe_halfyear.txt
"""
import sys
from collections import Counter
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import india_data_pipeline as P

BRIDGE = ("cash", "other_bank_balances", "current_investments", "loans_current",
          "long_term_investments", "equity_method_investments", "total_debt", "cpltd",
          "minority_interest", "total_equity", "total_equity_incl_nci",
          "trade_payables_noncurrent", "paid_up_capital", "face_value",
          "current_assets", "current_liabilities", "accounts_receivable", "inventory",
          "accounts_payable", "net_ppe", "cwip")


def latest_half_year(symbol):
    params = {"index": "equities", "type": "Integrated Filing- Financials",
              "page": 1, "size": 100, "symbol": symbol}
    url = "https://www.nseindia.com/api/integrated-filing-results?" + urlencode(params)
    data = P._nse_get_json(url)
    rows = data if isinstance(data, list) else (data.get("data") or [])
    out = []
    for r in rows:
        if not P._is_xbrl_url(r.get("xbrl")):
            continue
        d = P._parse_date(str(r.get("qe_Date", "")))
        if d and d.month == 9:
            out.append((d, P._basis_of(r.get("consolidated")), r["xbrl"].strip(),
                        P._row_ts(r.get("broadcast_Date") or r.get("creation_Date")
                                  or r.get("revised_Date"))))
    out.sort(key=lambda x: (x[0], x[3] or 0), reverse=True)
    return out


def probe(symbol):
    print(f"\n######## {symbol}")
    cands = latest_half_year(symbol)
    if not cands:
        print("  no September-quarter integrated filing found")
        return
    latest = cands[0][0]
    for d, basis, url, _ in [c for c in cands if c[0] == latest][:2]:
        print(f"\n=== {basis} filing for the half-year to {d}\n    {url}")
        content = P._nse_get(url).content
        root = ET.fromstring(content)
        ctx = {}
        for el in root.iter():
            if P._local(el.tag) != "context":
                continue
            s = e = i = None
            dims = 0
            for ch in el.iter():
                lc = P._local(ch.tag)
                if lc == "startdate":
                    s = ch.text
                elif lc == "enddate":
                    e = ch.text
                elif lc == "instant":
                    i = ch.text
                elif lc in ("explicitmember", "typedmember"):
                    dims += 1
            ctx[el.get("id")] = (s, e, i, dims)
        counts = Counter()
        for el in root.iter():
            c = el.get("contextRef")
            if c is None or el.text is None:
                continue
            try:
                float(el.text.strip())
            except ValueError:
                continue
            counts[c] += 1
        print(f"    {len(ctx)} contexts; top ones by facts:")
        for c in sorted(set(ctx) | set(counts), key=lambda c: -counts.get(c, 0))[:12]:
            s, e, i, dm = ctx.get(c, ("(undefined)", "", "", 0))
            print(f"      {str(c)[:26]:26} start {str(s or ''):11} end {str(e or ''):11} "
                  f"instant {str(i or ''):11} dims {dm}  facts {counts.get(c, 0)}")
        f = P.extract_financials_from_xbrl(content, d)
        print("    pipeline reading at the half-year date (crore):")
        for k in BRIDGE:
            v = f.get(k)
            if k == "face_value":
                print(f"      {k:28} {v}")
            else:
                print(f"      {k:28} {'-' if v is None else f'{v / 1e7:,.2f}'}")
        miss = [k for k in BRIDGE if f.get(k) is None]
        print(f"    bridge lines missing: {miss or 'none'}")


def main():
    syms = [a.upper() for a in sys.argv[1:]] or ["TORNTPHARM", "TCS", "HDFCBANK"]
    print(f"probe_halfyear | pipeline {P.INDIA_PIPELINE_BUILD[:11]}")
    for s in syms:
        try:
            probe(s)
        except Exception as e:
            print(f"  {s}: failed ({str(e)[:200]})")


if __name__ == "__main__":
    main()
