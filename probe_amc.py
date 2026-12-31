"""Read-only probe, 31 Dec 2026. Writes nothing to the database.

1. Asset managers (HDFCAMC, NAM-INDIA, UTIAMC, ABSLAMC): they file in the
   NBFC format, where the pipeline takes revenue from the total income line.
   Prints every revenue, income, investment, bank balance and current-asset
   fact, so the fee line, other income and the current-asset total can be
   told apart.
2. ITC: revenue lines (gross, excise, net), for the +24.9% gap with the report.
3. GRASIM standalone: investment lines (which stakes the 14,372 cr of
   non-current investments holds) and every segment fact (revenue, result,
   assets, liabilities by segment), for the segment valuation.

    python probe_amc.py > probe_amc.txt
"""
import sys
import xml.etree.ElementTree as ET

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import india_data_pipeline as P

# (symbol, basis to read first, print segment facts)
COMPANIES = [("HDFCAMC", "consolidated", False), ("NAM-INDIA", "consolidated", False),
             ("UTIAMC", "consolidated", False), ("ABSLAMC", "consolidated", False),
             ("ITC", "consolidated", False), ("GRASIM", "standalone", True)]
WORDS = ("revenue", "income", "fee", "commission", "gain", "fairvalue", "dividend",
         "invest", "bank", "cash", "currentassets", "noncurrentassets", "assets",
         "excise", "sale", "expense", "segment", "capitalemployed", "subsidiar",
         "associate", "jointventure", "otherfinancial")

XBRLI = "{http://www.xbrl.org/2003/instance}"
XBRLDI = "{http://xbrl.org/2006/xbrldi}"


def local(tag):
    return tag.split("}")[-1]


def dump(xml_bytes, label, segments):
    root = ET.fromstring(xml_bytes)
    ctx = {}
    for c in root.iter(XBRLI + "context"):
        members = [local(m.text or "") for m in c.iter(XBRLDI + "explicitMember")]
        for tm in c.iter(XBRLDI + "typedMember"):
            kids = list(tm)
            members.append(((kids[0].text if kids else tm.text) or "").strip())
        p = c.find(XBRLI + "period")
        per = ""
        if p is not None:
            i = p.find(XBRLI + "instant")
            s, e = p.find(XBRLI + "startDate"), p.find(XBRLI + "endDate")
            per = (i.text if i is not None else
                   f"{s.text if s is not None else ''}..{e.text if e is not None else ''}")
        ctx[c.get("id")] = (members, per)
    print(f"\n  --- {label}")
    seen = set()
    for el in root:
        cr = el.get("contextRef")
        if cr is None:
            continue
        t = local(el.tag)
        members, per = ctx.get(cr, ([], ""))
        tl = t.lower()
        if members:
            # dimensional facts: segment lines only, and only when asked
            if not segments or "segment" not in tl:
                continue
        elif not any(w in tl for w in WORDS):
            continue
        key = (t, per, tuple(members))
        if key in seen:
            continue
        seen.add(key)
        mem = f"  [{' | '.join(members)}]" if members else ""
        print(f"      {t:70} {(el.text or '').strip()[:22]:>22}  {per}{mem}")


def main():
    print(f"probe_amc 2026-12-31 | pipeline {getattr(P, 'INDIA_PIPELINE_BUILD', '?')[:12]}")
    for sym, first, segs in COMPANIES:
        print(f"\n################ {sym}")
        try:
            new = P.fetch_integrated_annual_filings(sym)
        except Exception as e:
            print(f"  integrated feed failed: {e}")
            continue
        if not new:
            print("  no integrated filings")
            continue
        fy = max(new)
        for b in (first, "consolidated" if first == "standalone" else "standalone"):
            rec = new[fy].get(b)
            if rec:
                try:
                    dump(P._nse_get(rec["xbrl"]).content,
                         f"FY{fy} {b} {rec['xbrl'].rsplit('/', 1)[-1]}", segs)
                except Exception as e:
                    print(f"  FY{fy} {b}: download/parse failed: {e}")
                break


if __name__ == "__main__":
    main()
