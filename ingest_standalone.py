"""Fetch parent companies' STANDALONE statements for the sum of the parts
(28 Dec 2026). Writes only to the separate standalone_statements table; the
consolidated record every other page uses is not touched.

    python ingest_standalone.py              # every parent in holdings.csv
    python ingest_standalone.py GRASIM LT    # just these

Run it from the folder that holds main.py, india_data_pipeline.py and
data_store.py, with the same database settings as ingest.py. Re-run after
each annual report season (May to August) or when a parent is added to
holdings.csv.
"""
import csv
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import data_store as ds
import india_data_pipeline as P


def parents_from_holdings(path):
    out = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            p = (r.get("parent_symbol") or "").strip().upper()
            if p and p not in out:
                out.append(p)
    return out


def main():
    ds.init_db()
    path = os.environ.get("HOLDINGS_CSV") or "holdings.csv"
    syms = [a.upper() for a in sys.argv[1:]] or parents_from_holdings(path)
    build = getattr(P, "INDIA_PIPELINE_BUILD", "?")
    print(f"ingest_standalone 2026-12-28 | pipeline {build[:12]} | {len(syms)} parents")

    def save(store_ticker, info, yearly, meta, src):
        ds.save_standalone(store_ticker, info, yearly, meta, src, pipeline_build=build.split(" ")[0])

    ok, failed = [], []
    for i, s in enumerate(syms, 1):
        print(f"\n[{i}/{len(syms)}] {s}")
        try:
            if P.ingest_india_own(s, basis_override="standalone", save=save):
                ok.append(s)
            else:
                failed.append(s)
        except Exception as e:
            print(f"  FAILED: {e}")
            failed.append(s)
        time.sleep(1.0)
    print(f"\nDone: {len(ok)} saved, {len(failed)} failed" + (f" ({', '.join(failed)})" if failed else ""))


if __name__ == "__main__":
    main()
