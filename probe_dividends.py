"""Read-only probe: which XBRL tag carries dividends paid in NSE filings, for
corporates, banks, NBFCs and insurers? (28 Dec 2026)

For each company, downloads the latest annual Integrated Filing (and the
FY2024 old-feed filing) and prints every fact whose tag mentions "dividend",
with its period, and says which tag the pipeline (2026-12-28a) would store.
Writes nothing to the database.

    python probe_dividends.py > dividends.txt
"""
import sys
import xml.etree.ElementTree as ET

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import india_data_pipeline as P

SYMBOLS = ["HINDUNILVR", "TCS", "HDFCBANK", "SBIN", "BAJFINANCE", "HDFCLIFE", "ICICIGI"]
PIPELINE_TAGS = ["DividendsPaidToEquityHoldersOfParentClassifiedAsFinancingActivities",
                 "DividendsPaidClassifiedAsFinancingActivities", "DividendsPaid"]

XBRLI = "{http://www.xbrl.org/2003/instance}"
XBRLDI = "{http://xbrl.org/2006/xbrldi}"


def local(tag):
    return tag.split("}")[-1]


def dump(xml_bytes, label):
    root = ET.fromstring(xml_bytes)
    ctx = {}
    for c in root.iter(XBRLI + "context"):
        dims = [(local(m.get("dimension", "")), (m.text or "").split(":")[-1])
                for m in c.iter(XBRLDI + "explicitMember")]
        p = c.find(XBRLI + "period")
        per = ""
        if p is not None:
            i = p.find(XBRLI + "instant")
            s, e = p.find(XBRLI + "startDate"), p.find(XBRLI + "endDate")
            per = (i.text if i is not None else
                   f"{s.text if s is not None else ''}..{e.text if e is not None else ''}")
        ctx[c.get("id")] = (dims, per)
    facts = [(local(el.tag), el.get("contextRef"), (el.text or "").strip())
             for el in root if el.get("contextRef") is not None]
    print(f"\n  --- {label}: {len(facts)} facts")
    n, found = 0, set()
    for t, cr, v in facts:
        if "dividend" in t.lower():
            dims, per = ctx.get(cr, ([], ""))
            print(f"      {t:72} {v[:20]:>20}  {per} {dims if dims else ''}")
            n += 1
            if not dims:
                found.add(t.lower())
    if not n:
        print("      (no tag mentions dividend)")
    hit = next((t for t in PIPELINE_TAGS if t.lower() in found), None)
    print(f"  pipeline would store: {hit or 'nothing (no matching tag)'}")


def main():
    print(f"probe_dividends 2026-12-28 | pipeline {getattr(P, 'INDIA_PIPELINE_BUILD', '?')[:12]}")
    for sym in (sys.argv[1:] or SYMBOLS):
        print(f"\n################ {sym}")
        try:
            new = P.fetch_integrated_annual_filings(sym)
        except Exception as e:
            print(f"  integrated feed failed: {e}")
            new = {}
        try:
            old = P.fetch_annual_filings_all(sym)
        except Exception as e:
            print(f"  old feed failed: {e}")
            old = {}
        picks = []
        if new:
            fy = max(new)
            for b in ("consolidated", "standalone"):
                if new[fy].get(b):
                    picks.append((f"FY{fy} integrated {b}", new[fy][b]["xbrl"]))
                    break
        if 2024 in old:
            for b in ("consolidated", "standalone"):
                if old[2024].get(b):
                    picks.append((f"FY2024 old feed {b}", old[2024][b]["xbrl"]))
                    break
        if not picks:
            print("  no filings found")
        for label, url in picks:
            try:
                dump(P._nse_get(url).content, f"{label} {url.rsplit('/', 1)[-1]}")
            except Exception as e:
                print(f"  {label}: download/parse failed: {e}")


if __name__ == "__main__":
    main()
