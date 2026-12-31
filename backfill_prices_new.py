"""Fill missing daily closes for the sum-of-the-parts symbols (31 Dec 2026).

Why: the nightly price job (price_refresh.py) only adds days after the last
stored close, so a symbol added to the store on 30 Dec 2026 has no history
before that, and the 3-year average discount (rule avg3y) finds no
month-ends (JSW Holdings, TSF Investments: 0 months).

What it does: for every parent and listed stake in holdings.csv (or the
symbols given), counts the stored closes of the last 3 years. Where fewer
than MIN_ROWS are stored, it downloads 5 years of daily closes from Yahoo
(auto_adjust=False: split-adjusted, NOT dividend-adjusted, the closest match
to the NSE closes already stored) and INSERTS ONLY THE DATES NOT ALREADY
STORED (ON CONFLICT DO NOTHING). Existing rows are never changed.

    python backfill_prices_new.py --dry-run       # plan only, writes nothing
    python backfill_prices_new.py                 # fill the gaps
    python backfill_prices_new.py JSWHL TSFINV    # only these symbols

Run the TSF merge (archive_tickers.py merge SUNDARMHLD.NS TSFINV.NS) first,
so TSFINV's old history is moved over before this looks for gaps. Do not
run it while a GitHub workflow that writes to the database is running.
"""
import csv
import datetime as dt
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

BUILD = "2026-12-31a"
MIN_ROWS = 650          # about 3 years of NSE trading days is 740
YEARS_CHECKED = 3


def holdings_symbols(path):
    syms = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            for k in ("parent_symbol", "subsidiary_symbol"):
                s = (r.get(k) or "").strip().upper()
                if s and s not in syms:
                    syms.append(s)
    return syms


def stored_rows(conn, ticker, since):
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM price_history "
                    "WHERE ticker = %s AND date >= %s", (ticker, since))
        return cur.fetchone()


def fetch_yahoo(ticker):
    import yfinance as yf
    h = yf.Ticker(ticker).history(period="5y", interval="1d", auto_adjust=False)
    out = []
    if h is None or h.empty or "Close" not in h:
        return out
    for idx, row in h.iterrows():
        c = row.get("Close")
        if c is None or c != c or c <= 0:
            continue
        v = row.get("Volume")
        out.append((idx.date(), float(c), int(v) if v is not None and v == v else None))
    return out


def insert_missing(conn, ticker, rows):
    """Insert the closes for dates not stored yet; returns how many were added
    (counted before and after: execute_values' rowcount covers only its last
    page)."""
    from psycopg2.extras import execute_values
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM price_history WHERE ticker = %s", (ticker,))
        before = cur.fetchone()[0]
        execute_values(cur,
                       """INSERT INTO price_history (ticker, date, close, volume) VALUES %s
                          ON CONFLICT (ticker, date) DO NOTHING""",
                       [(ticker, d, c, v) for d, c, v in rows], page_size=500)
        cur.execute("SELECT COUNT(*) FROM price_history WHERE ticker = %s", (ticker,))
        after = cur.fetchone()[0]
    conn.commit()
    return after - before


def main(argv):
    dry = "--dry-run" in argv
    given = [a.upper().replace(".NS", "") for a in argv if not a.startswith("--")]
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.environ.get("HOLDINGS_CSV") or os.path.join(here, "holdings.csv")
    syms = given or holdings_symbols(path)
    print(f"backfill_prices_new {BUILD} | {'DRY RUN, nothing written' if dry else 'writing'} | "
          f"{len(syms)} symbols from {'the command line' if given else path}")
    from data_store import _conn
    conn = _conn()
    since = dt.date.today() - dt.timedelta(days=int(365.25 * YEARS_CHECKED))
    need, ok = [], 0
    try:
        for s in syms:
            t = s + ".NS"
            n, first, last = stored_rows(conn, t, since)
            if n >= MIN_ROWS:
                ok += 1
                continue
            need.append(t)
            print(f"  {t:16} {n:4} closes since {since} (first {first}, last {last}): needs filling")
        print(f"{ok} symbols already have {MIN_ROWS}+ closes in the last {YEARS_CHECKED} years; "
              f"{len(need)} to fill")
        if dry or not need:
            return 0
        failed = []
        for t in need:
            try:
                rows = fetch_yahoo(t)
            except Exception as e:
                print(f"  ❌ {t}: Yahoo download failed ({str(e)[:100]})")
                failed.append(t)
                continue
            if not rows:
                print(f"  ❌ {t}: Yahoo returned no closes (renamed or new symbol?)")
                failed.append(t)
                continue
            added = insert_missing(conn, t, rows)
            n, first, last = stored_rows(conn, t, since)
            print(f"  ✅ {t}: {len(rows)} closes from Yahoo ({rows[0][0]} to {rows[-1][0]}), "
                  f"{added} new rows stored; now {n} closes since {since}")
            time.sleep(1.0)
        print(f"Done: {len(need) - len(failed)} filled, {len(failed)} failed"
              + (f": {', '.join(failed)}" if failed else ""))
        return 1 if failed else 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
