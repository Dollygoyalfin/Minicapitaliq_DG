"""Re-ingest Indian banks and NBFCs only (29 Dec 2026).

India pipeline 2026-12-29a puts banks and lending NBFCs on net revenue
(interest paid out of revenue and expenses) and stores bank NPAs, profit
before tax and interest expended. Only financial companies change, so only
they are refreshed: every Indian company in the store whose sector or
industry is financial. The pipeline decides per company which rule applies
(bank, lender NBFC, or as filed for AMCs, brokers, holding companies and
insurers), and prints it on the "revenue:" line.

    python refresh_financials.py --list            # show who would be refreshed
    python refresh_financials.py > fin_refresh.txt # refresh them
    python refresh_financials.py SBICARD IFCI      # refresh only these

Needs india_data_pipeline 2026-12-29b and the matching data_store.
"""
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import data_store as ds
import india_data_pipeline as P

WORDS = ("financ", "bank", "credit", "mortgage", "insurance", "lending", "capital market",
         "asset management", "nbfc")


def targets():
    with ds._conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT ticker, COALESCE(sector, ''), COALESCE(industry, ''),
                       COALESCE(industry_yahoo, '')
                FROM companies WHERE ticker LIKE '%.NS' ORDER BY ticker""")
            rows = cur.fetchall()
    out = []
    for t, sec, ind, yind in rows:
        text = f"{sec} {ind} {yind}".lower()
        if any(w in text for w in WORDS):
            out.append((t, yind or ind or sec))
    return out


def main():
    build = getattr(P, "INDIA_PIPELINE_BUILD", "?")
    print(f"refresh_financials 2026-12-29 | pipeline {build[:12]}")
    if not build.startswith("2026-12-29b"):
        print("  stop: india_data_pipeline.py is not build 2026-12-29b")
        return
    names = [a.upper() for a in sys.argv[1:] if not a.startswith("--")]
    if names:
        tg = [(n if n.endswith(".NS") else n + ".NS", "named") for n in names]
        print(f"  {len(tg)} companies named on the command line")
    else:
        tg = targets()
        print(f"  {len(tg)} Indian financial companies in the store")
    if "--list" in sys.argv:
        for t, lab in tg:
            print(f"    {t:18} {lab}")
        return
    ok, failed = [], []
    for i, (t, lab) in enumerate(tg, 1):
        print(f"\n[{i}/{len(tg)}] {t} ({lab})")
        try:
            if P.ingest_india_own(t):
                ok.append(t)
            else:
                failed.append(t)
        except Exception as e:
            print(f"  ❌ {t}: {e}")
            failed.append(t)
        time.sleep(0.5)
    print(f"\nDone: {len(ok)} refreshed, {len(failed)} failed"
          + (f": {', '.join(failed)}" if failed else ""))


if __name__ == "__main__":
    main()
