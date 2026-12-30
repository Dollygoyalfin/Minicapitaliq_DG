"""Re-ingest every stored company that is not on the current pipeline build
(28 Dec 2026, decided with Yllod: "Refresh them too").

The GitHub backfill covers Nifty 500 and S&P 500 only. Companies added
another way (holdings.csv subsidiaries, test stocks, companies that have
left an index, single "ingest.py one" runs) are never refreshed by it, so
they keep old builds, miss new fields (dividends paid, bank book value) and
keep old rows. Run this ONCE, after both backfills have finished; companies
the backfill already refreshed are on the current build and are skipped.

Also ingested: every India symbol in holdings.csv (parents and listed
subsidiaries) that is not in the store yet, e.g. BAJAJNIV, SBIFUNDS,
SHANTIGEAR, HERCULES, SMLMAH, which are outside Nifty 500. Old symbols of
renamed companies (ICICIPRULI is now ICICILIFE, and so on) are not
refreshed: the new symbol is, and the old record is listed for you to
delete or keep.

    python refresh_stale.py --dry-run          # list what would be refreshed
    python refresh_stale.py > refresh.txt      # both markets
    python refresh_stale.py india > refresh.txt
    python refresh_stale.py us > refresh.txt
    python refresh_stale.py india --before 2026-12-28e > refresh2.txt

--before BUILD (30 Dec 2026): refresh only companies stored on a build
older than BUILD (or none), plus India companies stored from Yahoo alone
("yfinance (no NSE XBRL yet)": NSE feed failures, BSE-only companies) and
holdings.csv symbols not in the store. Builds compare as text
(YYYY-MM-DDx). Use it when the newer builds only changed a group that was
already refreshed: 28e -> 29b changed lenders only (refresh_financials.py
did them) and two named companies (SIEMENS, ASTERDM, re-ingested).
"""
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
os.environ["MINITRADEIQ_INGEST"] = "1"
# Fresh filings, as in the GitHub backfill: the disk caches are a
# development accelerator, not a data source.
os.environ.setdefault("SEC_CACHE_DAYS", "0")
os.environ.setdefault("NSE_CACHE_DAYS", "0")

from data_store import _conn

# Renamed NSE symbols (old -> new), confirmed 28 Dec 2026.
RENAMED = {"ICICIPRULI": "ICICILIFE", "LTIM": "LTM", "MAHSCOOTER": "BAJAJNIV",
           "SMLISUZU": "SMLMAH"}


def holdings_symbols() -> set:
    """India symbols named in holdings.csv (parents and subsidiaries)."""
    import csv
    path = os.environ.get("HOLDINGS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "holdings.csv")
    out = set()
    try:
        with open(path, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                for k in ("parent_symbol", "subsidiary_symbol"):
                    v = (r.get(k) or "").strip().upper()
                    if v:
                        out.add(v)
    except FileNotFoundError:
        print(f"  holdings.csv not found at {path}; holdings symbols skipped")
    return out


def stale_companies(current: dict, before: str = None) -> dict:
    """{market: [ticker, ...]} for companies whose stored build differs
    from the current build of their market's pipeline (with `before`: is
    older than it, or the company is stored from Yahoo alone)."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker, market, pipeline_build, data_source FROM companies ORDER BY ticker")
            rows = cur.fetchall()
    out = {"india": [], "us": [], "renamed": []}
    stored = set()
    for tkr, mkt, build, src in rows:
        if mkt not in ("india", "us"):
            continue
        sym = tkr.upper().replace(".NS", "")
        if mkt == "india":
            stored.add(sym)
            if sym in RENAMED:
                out["renamed"].append((tkr, RENAMED[sym]))
                continue
        b11 = (build or "")[:11]
        if before:
            if b11 < before:
                out[mkt].append((tkr, "stored build " + (b11 or "none")))
            elif mkt == "india" and (src or "").startswith("yfinance"):
                out[mkt].append((tkr, f"stored from Yahoo alone (build {b11})"))
        elif b11 != current[mkt]:
            out[mkt].append((tkr, "stored build " + (build or "none")[:11]))
    for sym in sorted(holdings_symbols() - stored):
        out["india"].append((sym + ".NS", "not in store (holdings.csv)"))
    return out


def main():
    args = [a.lower() for a in sys.argv[1:]]
    before = None
    if "--before" in args:
        i = args.index("--before")
        before = args[i + 1] if i + 1 < len(args) else ""
        if len(before) != 11 or before[4] != "-" or before[7] != "-":
            raise SystemExit("--before needs a build like 2026-12-28e")
        del args[i:i + 2]
    dry = "--dry-run" in args
    markets = [m for m in ("india", "us") if m in args] or ["india", "us"]

    import india_data_pipeline as P
    import sec_edgar_layer as S
    current = {"india": P.INDIA_PIPELINE_BUILD[:11], "us": S.SEC_LAYER_BUILD[:11]}
    print(f"refresh_stale 2026-12-28 | current builds: india {current['india']}, us {current['us']}")
    if before:
        print(f"--before {before}: only builds older than {before}, Yahoo-only India rows "
              f"and new holdings.csv symbols")
    todo = stale_companies(current, before)

    if todo["renamed"]:
        print("\nOld symbols of renamed companies (not refreshed; the new symbol is):")
        for tkr, new in todo["renamed"]:
            print(f"  {tkr} -> {new}.NS")
    # US tickers the SEC no longer lists (delisted, acquired or renamed:
    # PSKY, AES, AVB, EA, EQR, KVUE, TECH, WBD in the 28 Dec probe) are not
    # ingested: a dead ticker would fall back to stale Yahoo data.
    gone_us = []
    if "us" in markets:
        keep = []
        for tkr, old in todo["us"]:
            try:
                cik = S.ticker_to_cik(tkr)
            except Exception:
                cik = "unknown"
            (keep if cik else gone_us).append((tkr, old))
        todo["us"] = keep
        if gone_us:
            print("\nUS tickers no longer in the SEC ticker list (not refreshed; delisted, "
                  "acquired or renamed):")
            print("  " + ", ".join(t for t, _ in gone_us))

    ok, failed = 0, []
    for mkt in markets:
        lst = todo[mkt]
        print(f"\n{mkt}: {len(lst)} compan{'y' if len(lst) == 1 else 'ies'} "
              + (f"to refresh (--before {before})" if before else f"not on {current[mkt]}"))
        for i, (tkr, old) in enumerate(lst, 1):
            print(f"[{i}/{len(lst)}] {tkr} ({old})")
            if dry:
                continue
            try:
                if mkt == "india":
                    done = P.ingest_india_own(tkr)
                else:
                    from ingest import ingest_one
                    done = ingest_one(tkr, "us")
            except Exception as e:
                print(f"  ❌ {tkr}: {e}")
                done = False
            if done:
                ok += 1
            else:
                failed.append(f"{tkr} ({mkt})")
            time.sleep(4.0 if mkt == "india" else 1.5)

    if dry:
        print("\nDry run: nothing ingested.")
        return
    print(f"\nRefreshed {ok}; failed {len(failed)}" + (f": {', '.join(failed)}" if failed else ""))
    print("Companies that fail here, and the old symbols listed above, keep their old rows; "
          "send this file to Claude to decide on each.")


if __name__ == "__main__":
    main()
