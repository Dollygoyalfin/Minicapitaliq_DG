"""
MiniTradeIQ - Daily Price Refresh
==================================
Every number the app shows about "now" - P&L, the shortlist, the paper
book's fills, market breadth - is only as fresh as price_history. This job
keeps it fresh, and says so loudly when it cannot.

Why it replaced the old top-up inside ingest.refresh_all():
  - It ran only AFTER up to 200 fundamentals refreshes, so any failure or
    timeout above it meant no prices that night.
  - It returned early, skipping prices, on nights when no company was due.
  - yfinance returns an EMPTY frame rather than raising when it is blocked,
    so the job printed "complete: 0 rows" and looked successful.
  - It fetched a fixed 7 days, so a gap longer than a week never healed.
  Result: prices silently froze on 3 Sep 2026 while everything downstream
  carried on computing from them.

What this does instead:
  India - NSE's daily bhavcopy: ONE file per trading day with the close of
          every listed security, ETFs included. One request per day rather
          than a thousand per-ticker calls, straight from the exchange.
          Falls back to yfinance only if NSE is unreachable.
  US    - yfinance, batched, from the last stored date (not a fixed window),
          so any gap heals on the next successful run.
  Both  - cover the valuation universe AND your holdings, so ETFs and new
          listings you own get priced even though they have no financials.
  Health - reports the latest date and coverage per market, and exits with
           an error when prices are stale so the GitHub Action turns RED
           instead of quietly succeeding.

Usage:
    python price_refresh.py            # refresh both markets, then health check
    python price_refresh.py india
    python price_refresh.py us
    python price_refresh.py check      # health check only
    python price_refresh.py repair TICKER [--dry-run]
                                       # rebuild one ticker's history (see below)
    python price_refresh.py rebuild india [--dry-run]
    python price_refresh.py rebuild us [--dry-run]      # US onto split-only closes (once)
                                       # one-off: every India ticker, split-only

Prices are stored as traded, adjusted for splits and bonuses only (not for
dividends): the same basis as NSE's bhavcopy, and what the paper book needs,
since it credits dividends itself on the ex-date (1 Jan 2027, Yllod).
"""

import io
import sys
import time
import zipfile
import csv
from datetime import date, timedelta

# Results are written line by line even when redirected to a file (Windows
# otherwise holds about 8 KB back, so "> rebuild_dry.txt" looked empty for
# the first hour of a rebuild).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
from data_store import _conn

PRICE_BUILD = ("2027-01-03b (splits and bonuses: found on the ex-date from NSE's adjusted previous close (any size, a market move cannot trigger it), saved to corporate_splits and the stored history rescaled once, Yahoo's split list read to confirm; Yahoo's split list also saved whenever a history is repaired; the Yahoo jump guard checks moves of 30% or more (was 40%, which missed a 1:2 bonus) once per ticker; splits command seeds events since 2025 for a market; 2027-01-03a: price history starts on a set date for a company whose business changed (HEGAM from 7 Sep 2026, the HEG demerger record date): earlier rows are removed by repair and never re-added; 2027-01-01j (rows off Yahoo by one constant ratio taken as a split or bonus missing from Yahoo's list (BOSCHLTD 2021); NSE priced from BSE; 2027-01-01i: Yahoo asked up to 3 times per symbol and refused tickers retried in a second pass; old dividend-adjusted rows recognised beyond 25% (high-dividend stocks); unexplained rows listed with examples; 2027-01-01h: rebuild reads on one shared connection and pauses 0.5 s, about twice as fast; 2027-01-01g: an unknown option stops the run, so a mistyped --dry-run never writes; 2027-01-01f: repair asks Yahoo from a start date, not a period: 6y is not a Yahoo period and came back empty for every ticker; 2027-01-01e: rebuild shows progress and time left on the screen; results written line by line when redirected; 2027-01-01d: from the price_sources.csv date the other exchange's close always wins and stale old-exchange rows are deleted; no Yahoo fallback fetch of a moved ticker's old symbol; 2027-01-01c: tickers listed only on another exchange priced from it (price_sources.csv: HERCULES on BSE); 2027-01-01b: US closes split-only like NSE, not dividend-adjusted; rebuild us moves the stored US history; rebuild covers the whole stored history; 2027-01-01: refresh starts after the last day with full coverage; split repair rebuilds the whole stored history on a split-only basis and never stores today's bar; REIT and InvIT series kept; 2026-10-06: DB reconnect; no mid-session US closes)")

MAX_BACKFILL_DAYS = 90      # never try to heal more than this in one run
STALE_AFTER_DAYS = 5        # calendar days; covers a weekend plus a holiday
MIN_COVERAGE_PCT = 90       # share of the universe that must have the latest
                            # close. A fresh date on 73% of stocks is not
                            # "current" - it is a quarter of the market missing.
KEEP_SERIES = ("EQ", "BE", "BZ", "SM", "ST",   # equity incl. ETFs, T2T, SME
               "RR", "IV")                     # REITs and InvITs (EMBASSY, BIRET had no prices)


# ── Universe ─────────────────────────────────────────────────────────────────
def universe(market: str):
    """Valuation universe plus anything you hold in that market."""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker FROM companies WHERE market=%s", (market,))
            tickers = {r[0] for r in cur.fetchall()}
            try:
                cur.execute("SELECT ticker FROM holdings WHERE market=%s", (market,))
                tickers |= {r[0] for r in cur.fetchall()}
            except Exception:
                conn.rollback()        # holdings table may not exist yet
    finally:
        conn.close()
    return tickers


def last_stored_date(tickers):
    if not tickers:
        return None
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT MAX(date) FROM price_history
                           WHERE ticker = ANY(%s)""", (list(tickers),))
            return cur.fetchone()[0]
    finally:
        conn.close()


def last_complete_date(tickers, min_share: float = MIN_COVERAGE_PCT / 100.0,
                       lookback_days: int = MAX_BACKFILL_DAYS):
    """The latest date on which at least min_share of the tickers have a
    close. The refresh starts the day after it, not after MAX(date): a day
    that only a few tickers have (the split repair once stored 31 Dec 2026
    for 5% of India from Yahoo before NSE published it) must still be
    fetched for everyone else. Re-fetching a day is harmless (upsert)."""
    if not tickers:
        return None
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT date, COUNT(*) FROM price_history
                           WHERE ticker = ANY(%s) AND date >= CURRENT_DATE - %s
                           GROUP BY date ORDER BY date DESC""",
                        (list(tickers), lookback_days))
            need = min_share * len(tickers)
            for d, n in cur.fetchall():
                if n >= need:
                    return d
    finally:
        conn.close()
    return None


def _bulk_upsert(rows):
    """rows: [(ticker, date, close, volume)] - one round trip per 1,000."""
    if not rows:
        return 0
    from psycopg2.extras import execute_values
    # Supabase's pooler drops idle or long connections now and then ("server
    # closed the connection unexpectedly"). That once aborted the whole India
    # refresh after six good days. A fresh connection and a retry fixes it;
    # the upsert is idempotent, so retrying cannot duplicate anything.
    last = None
    for attempt in range(3):
        conn = None
        try:
            conn = _conn()
            with conn.cursor() as cur:
                execute_values(cur, """
                    INSERT INTO price_history (ticker, date, close, volume)
                    VALUES %s
                    ON CONFLICT (ticker, date) DO UPDATE
                    SET close = EXCLUDED.close, volume = EXCLUDED.volume
                """, rows, page_size=1000)
            conn.commit()
            return len(rows)
        except Exception as e:
            last = e
            time.sleep(5 * (attempt + 1))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise last


def _weekdays(start: date, end: date):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


# ── India: NSE bhavcopy ──────────────────────────────────────────────────────
def _num(x):
    try:
        x = str(x).strip().replace(",", "")
        return float(x) if x not in ("", "-", "nan") else None
    except Exception:
        return None


def parse_bhavcopy(raw: bytes, with_prev: bool = False):
    """Pure function. Accepts either format NSE publishes:
      - UDiFF zip (since Jul 2024): TradDt, TckrSymb, SctySrs, ClsPric, TtlTradgVol
      - sec_bhavdata_full CSV:      SYMBOL, SERIES, DATE1, CLOSE_PRICE, TTL_TRD_QNTY
    Returns {symbol: (close, volume)} and the trade date, preferring the EQ
    series when a symbol trades in more than one. with_prev=True adds a third
    result, {symbol: previous close} (PrvsClsgPric / PREV_CLOSE): NSE sets it
    on the ex-date of a split or bonus to the adjusted close, which is how
    the nightly refresh sees the event (3 Jan 2027)."""
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            raw = z.read(name)
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [f.strip() for f in (reader.fieldnames or [])]
    f = set(reader.fieldnames)
    if {"TckrSymb", "ClsPric"} <= f:
        k_sym, k_ser, k_cls, k_vol, k_dt = ("TckrSymb", "SctySrs", "ClsPric",
                                           "TtlTradgVol", "TradDt")
        k_prev = "PrvsClsgPric"
    elif {"SYMBOL", "CLOSE_PRICE"} <= f:
        k_sym, k_ser, k_cls, k_vol, k_dt = ("SYMBOL", "SERIES", "CLOSE_PRICE",
                                           "TTL_TRD_QNTY", "DATE1")
        k_prev = "PREV_CLOSE"
    else:
        raise ValueError(f"Unrecognised bhavcopy columns: {sorted(f)[:8]}")

    out, trade_date, prevs = {}, None, {}
    for row in reader:
        row = {k.strip() if k else k: (v.strip() if isinstance(v, str) else v)
               for k, v in row.items()}
        ser = (row.get(k_ser) or "").upper()
        if ser not in KEEP_SERIES:
            continue
        sym, cls = row.get(k_sym), _num(row.get(k_cls))
        if not sym or not cls or cls <= 0:
            continue
        if sym in out and ser != "EQ":
            continue                       # EQ wins over BE/BZ duplicates
        vol = _num(row.get(k_vol))
        out[sym.upper()] = (cls, int(vol) if vol is not None else None)
        pv = _num(row.get(k_prev))
        if pv and pv > 0:
            prevs[sym.upper()] = pv
        else:
            prevs.pop(sym.upper(), None)
        if trade_date is None:
            trade_date = row.get(k_dt)
    if with_prev:
        return out, trade_date, prevs
    return out, trade_date


def fetch_bhavcopy(d: date, with_prev: bool = False):
    """{"__error__": reason} on a holiday or when NSE is unreachable; parsed
    dict otherwise. with_prev=True: the previous closes ride along under the
    key "__prev__" (never a symbol)."""
    from india_data_pipeline import _nse_get
    urls = (
        f"https://nsearchives.nseindia.com/content/cm/"
        f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip",
        f"https://nsearchives.nseindia.com/products/content/"
        f"sec_bhavdata_full_{d:%d%m%Y}.csv",
    )
    last_err = None
    for u in urls:
        try:
            resp = _nse_get(u, retries=2)
            closes, _, prevs = parse_bhavcopy(resp.content, with_prev=True)
            if closes:
                if with_prev:
                    closes["__prev__"] = prevs
                return closes
        except Exception as e:
            last_err = str(e)[:100]
    return {"__error__": last_err}


def refresh_india():
    tickers = universe("india")
    if not tickers:
        print("India: no tickers in universe.")
        return 0
    last = last_complete_date(tickers)
    newest = last_stored_date(tickers)
    today = date.today()
    start = (last + timedelta(days=1)) if last else today - timedelta(days=7)
    start = max(start, today - timedelta(days=MAX_BACKFILL_DAYS))
    days = list(_weekdays(start, today))
    print(f"India: last fully covered close {last}"
          + (f" (newest row {newest}, on too few tickers)" if newest and last and newest > last else "")
          + f"; checking {len(days)} weekday(s) from {start} via NSE bhavcopy")

    wanted = {t.replace(".NS", ""): t for t in tickers}
    alt_src = _price_sources()          # BSE-only and other-source tickers: not NSE closes
    total, got_days, errors = 0, 0, 0
    for d in days:
        res = fetch_bhavcopy(d, with_prev=True)
        if "__error__" in res:
            errors += 1
            # 404 on a holiday is normal; only report the reason once
            if errors == 1:
                print(f"  {d}: no file ({res['__error__']})")
            continue
        prevs = res.pop("__prev__", {}) or {}
        try:
            _nse_split_events(d, {wanted[s]: p for s, p in prevs.items()
                                  if s in wanted and wanted[s] not in alt_src})
        except Exception as e:
            print(f"  {d}: split check failed ({str(e)[:80]}); the Yahoo split guard still runs")
        rows = [(wanted[s], d, c, v) for s, (c, v) in res.items() if s in wanted]
        try:
            total += _bulk_upsert(rows)
        except Exception as e:
            # One day failing to save must not abandon the days after it
            print(f"  {d}: fetched but NOT saved ({str(e)[:80]}) - next run retries")
            continue
        got_days += 1
        print(f"  {d}: {len(rows)} closes stored "
              f"({len(rows)/len(wanted)*100:.0f}% of universe)")
        time.sleep(1.0)

    # Every weekday failing is not a run of holidays - NSE is blocking us.
    if days and got_days == 0 and len(days) >= 2:
        print("  NSE bhavcopy unreachable for every day - falling back to yfinance.")
        alt = _price_sources()
        total += refresh_yfinance_with_retry(sorted(t for t in tickers if t not in alt),
                                             start - timedelta(days=3), "India")
    total += refresh_other_exchanges(tickers)
    print(f"India: {total:,} rows written.")
    return total


NSE_EVENT_MIN_RATIO = 1.08      # below this a previous-close change is a rights
                                # issue or a data gap, not a split or bonus
NSE_EVENTS = []                 # (ticker, ex_date, ratio) found this run


def clean_ratio(r: float, prev_nse: float, max_den: int = 10):
    """n/m (m <= max_den) that explains NSE's adjusted previous close to its
    tick: NSE sets it to our stored close / ratio rounded to 5 paise, so
    |stored / (n/m) - prev_nse| <= 0.05 (+ 0.02% for float noise). A rights
    issue's adjustment is not a clean ratio to the tick. None if none does."""
    if not r or r <= 0:
        return None
    inv = r < 1
    x = 1 / r if inv else r
    best = None
    for m in range(1, max_den + 1):
        n = round(x * m)
        if n <= m:
            continue
        q = n / m
        if best is None or abs(q - x) < abs(best - x):
            best = q
    if best is None:
        return None
    q = 1 / best if inv else best
    stored = r * prev_nse
    return q if abs(stored / q - prev_nse) <= 0.05 + 0.0002 * prev_nse else None


def _nse_split_events(d: date, prevs: dict):
    """Splits and bonuses with ex-date d (3 Jan 2027): NSE's previous close for
    d is the adjusted one, so stored last close / NSE previous close is the
    ratio (a 1:10 bonus as well as a 1:5 split; a market move cannot produce
    it, both figures are the same day's close). Only tickers whose last
    stored close is the last full session before d are compared. A found
    event is saved (corporate_splits) and the stored history before d is
    rescaled (close / ratio, volume x ratio), once: after the rescale the
    ratio reads 1, so a rerun finds nothing."""
    if not prevs:
        return []
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT date FROM price_history WHERE ticker = ANY(%s) AND date < %s
                           GROUP BY date HAVING COUNT(*) >= 0.5 * %s
                           ORDER BY date DESC LIMIT 1""", (list(prevs), d, len(prevs)))
            r0 = cur.fetchone()
            if not r0:
                return []
            last_session = r0[0]
            cur.execute("""SELECT ticker, close FROM price_history
                           WHERE ticker = ANY(%s) AND date = %s AND close > 0""",
                        (list(prevs), last_session))
            stored = dict(cur.fetchall())
    finally:
        conn.close()
    found = []
    for t, p in prevs.items():
        c = stored.get(t)
        if not c:
            continue
        r = c / p
        if 1 / NSE_EVENT_MIN_RATIO < r < NSE_EVENT_MIN_RATIO:
            continue
        q = clean_ratio(r, p)
        if q is None:
            print(f"    {t}: {d} NSE previous close {p:,.2f} vs stored {c:,.2f} (x{r:.4f}), "
                  f"not a clean split or bonus ratio: left alone (rights issue? data gap?)")
            continue
        found.append((t, q))
    for t, q in found:
        new = False
        try:
            from data_store import save_split
            new = save_split(t, d, q, "NSE bhavcopy previous close")
        except ImportError:
            pass
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""UPDATE price_history SET close = close / %s,
                                      volume = CASE WHEN volume IS NULL THEN NULL
                                                    ELSE ROUND(volume * %s) END
                               WHERE ticker = %s AND date < %s""", (q, q, t, d))
                n = cur.rowcount
            conn.commit()
        finally:
            conn.close()
        NSE_EVENTS.append((t, d, q))
        print(f"    {t}: split or bonus x{q:g} ex {d} (NSE previous close); "
              f"{n:,} earlier closes rescaled" + ("" if new else " (event already recorded)"))
    return found


def _price_sources():
    try:
        from data_store import price_sources
        return price_sources()
    except ImportError:                  # data_store older than 2027-01-01
        return {}


def _price_source_since(ticker):
    try:
        from data_store import price_source_since
        return price_source_since(ticker)
    except ImportError:
        return None


def refresh_other_exchanges(tickers):
    """Tickers listed only on another exchange (price_sources.csv; HERCULES
    on BSE since leaving NSE in Jan 2026): their closes from Yahoo, split-only,
    from the day after their own last stored close. A gap longer than
    MAX_BACKFILL_DAYS is left to 'repair TICKER', which rebuilds the history."""
    import yfinance as yf
    alt = {t: s for t, s in _price_sources().items() if t in set(tickers)}
    if not alt:
        return 0
    _quiet_yfinance()
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    # an Indian bar is final after the 15:30 IST close (10:00 UTC), plus margin
    cutoff = now.date() if now.hour >= 11 else now.date() - timedelta(days=1)
    total = 0
    for t, syms in sorted(alt.items()):
        last = last_stored_date([t])
        start = max((last + timedelta(days=1)) if last else date.today() - timedelta(days=7),
                    date.today() - timedelta(days=MAX_BACKFILL_DAYS))
        rows, used = [], None
        for sym in syms:
            try:
                sub = yf.download(sym, start=str(start), interval="1d",
                                  auto_adjust=False, progress=False)
            except Exception:
                continue
            if sub is None or sub.empty:
                continue
            if hasattr(sub.columns, "levels"):
                sub.columns = sub.columns.get_level_values(0)
            for idx, r in sub.dropna(subset=["Close"]).iterrows():
                if idx.date() > cutoff:
                    continue
                v = r.get("Volume")
                rows.append((t, idx.date(), float(r["Close"]),
                             int(v) if v == v and v is not None else None))
            used = sym
            break
        n = _bulk_upsert(rows) if rows else 0
        total += n
        print(f"  {t}: {n} close(s) from {used or ' / '.join(syms)}"
              + ("" if used else " - Yahoo returned nothing for any symbol"))
        if last and (date.today() - last).days > MAX_BACKFILL_DAYS:
            print(f"  {t}: last stored close {last} is older than {MAX_BACKFILL_DAYS} days; "
                  f"run: python price_refresh.py repair {t}")
    return total


# ── yfinance (US, and India fallback) ────────────────────────────────────────
def _quiet_yfinance():
    """yfinance prints 'possibly delisted' for every throttled request - for
    AMZN and MSFT as readily as for a real delisting. It is noise that hides
    the real summary, so it is silenced and replaced with one honest count."""
    import logging
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)


def _unfinished_session_date():
    """The first date whose bar may still be LIVE rather than a close.

    Run during the US session (e.g. daytime in India), Yahoo returns today's
    bar with the current price in the "Close" column. Stored, that becomes a
    fake close until the next night overwrites it, and anything computed in
    between uses it. US markets close by 21:00 UTC, so before then today's
    UTC date is unfinished; after it, nothing is. (The nightly job runs at
    22:30 UTC, so it always stores finished closes.)"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    today = now.date()
    return today if now.hour < 21 else today + timedelta(days=1)


def refresh_yfinance(tickers, start: date, batch: int = 25,
                     threads: bool = False, pause: float = 2.0):
    """Returns (rows_written, set_of_tickers_that_returned_data).

    Sequential by default. threads=True fires a whole batch at Yahoo at once,
    which is exactly what trips its rate limit - the first run lost 27% of
    the US universe that way."""
    import yfinance as yf
    _quiet_yfinance()
    total, empty_batches, got = 0, 0, set()
    open_session_date = _unfinished_session_date()
    nb = (len(tickers) - 1) // batch + 1 if tickers else 0
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        try:
            # Split-only closes (auto_adjust=False: 'Close' is adjusted for
            # splits, not dividends), the same basis as the NSE bhavcopy.
            # Dividend-adjusted closes (auto_adjust=True, used until 1 Jan
            # 2027) would count dividends twice in any book that credits them
            # on the ex-date, and Yahoo re-adjusts them after every ex-date,
            # so stored rows drifted away from each other.
            data = yf.download(" ".join(chunk), start=str(start), interval="1d",
                               group_by="ticker", auto_adjust=False,
                               threads=threads, progress=False)
        except Exception as e:
            print(f"  batch {i//batch+1}/{nb}: failed ({str(e)[:80]})")
            empty_batches += 1
            time.sleep(pause * 2)
            continue
        rows = []
        for t in chunk:
            try:
                sub = data[t] if len(chunk) > 1 else data
                sub = sub.dropna(subset=["Close"])
                n0 = len(rows)
                for idx, r in sub.iterrows():
                    if idx.date() >= open_session_date:
                        continue        # today's bar while the market is open
                    v = r.get("Volume")
                    rows.append((t, idx.date(), float(r["Close"]),
                                 int(v) if v == v else None))
                if len(rows) > n0:
                    got.add(t)
            except Exception:
                pass
        if not rows:
            empty_batches += 1           # blocked requests land here silently
        total += _bulk_upsert(rows)
        time.sleep(pause)
    if nb and empty_batches == nb and len(tickers) >= 20:
        print("  ⚠ yfinance returned NOTHING for every batch - it is being "
              "blocked or rate-limited, not 'up to date'.")
    return total, got


def refresh_yfinance_with_retry(tickers, start: date, label: str):
    """First pass gently, then up to two slower passes for whatever Yahoo
    throttled. Reports what is still missing by name."""
    total, got = refresh_yfinance(tickers, start)
    missing = [t for t in tickers if t not in got]
    for attempt, (b, p) in enumerate(((10, 4.0), (5, 8.0)), 1):
        if not missing:
            break
        print(f"  {label}: {len(missing)} ticker(s) throttled - retry {attempt} "
              f"(batches of {b}, {p:.0f}s apart)")
        time.sleep(15 * attempt)
        n, g = refresh_yfinance(missing, start, batch=b, pause=p)
        total += n
        missing = [t for t in missing if t not in g]
    if missing:
        shown = ", ".join(t.replace(".NS", "") for t in missing[:25])
        print(f"  {label}: still no data for {len(missing)} after retries: "
              f"{shown}{' …' if len(missing) > 25 else ''}")
    return total


def refresh_us():
    tickers = sorted(universe("us"))
    if not tickers:
        print("US: no tickers in universe.")
        return 0
    last = last_complete_date(tickers)
    today = date.today()
    start = (last - timedelta(days=3)) if last else today - timedelta(days=10)
    start = max(start, today - timedelta(days=MAX_BACKFILL_DAYS))
    print(f"US: last fully covered close {last}; downloading from {start} "
          f"for {len(tickers)} tickers")
    n = refresh_yfinance_with_retry(tickers, start, "US")
    print(f"US: {n:,} rows written.")
    return n


# ── Split / bonus guard ──────────────────────────────────────────────────────
# Bhavcopy closes are the actual traded prices, not adjusted for splits and
# bonuses. Stored history was adjusted when it was downloaded. So when a
# company does a 1:1 bonus after that, the stored series shows a fake -50%
# day - which would trip the paper book's stop rule and poison every
# momentum rank. Such jumps are detected here and the ticker's history is
# re-downloaded fully adjusted.
def detect_splits(days_back: int = 10, threshold: float = 0.30):
    # 30% (3 Jan 2027; was 40%, which missed a 1:2 bonus, -33%). Smaller
    # events (a 1:4 bonus is -20%, the size of a circuit move) are found
    # exactly from NSE's previous close in refresh_india; this Yahoo-based
    # guard is the backstop for the US and for days the bhavcopy missed.
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH x AS (
                  SELECT ticker, date, close,
                         LAG(close) OVER (PARTITION BY ticker ORDER BY date) AS prev
                  FROM price_history
                  WHERE date >= CURRENT_DATE - (%s || ' days')::interval
                )
                SELECT ticker, date, prev, close FROM x
                WHERE prev > 0 AND ABS(close / prev - 1) >= %s
            """, (days_back + 10, threshold))
            return cur.fetchall()
    finally:
        conn.close()


REPAIR_KEEP_TOL = 0.005    # a stored close within 0.5% of Yahoo's is kept (NSE's
                           # official close vs Yahoo's last trade)
REPAIR_KEEP_TOL_YAHOO = 0.0005   # markets whose stored rows are Yahoo's own (US):
                           # any larger gap is the old dividend adjustment
REPAIR_FIT_TOL = 0.25      # a row must sit within 25% of its neighbours once scaled


def _yahoo_sourced(ticker: str) -> bool:
    """US rows come from Yahoo itself; India rows from the NSE bhavcopy."""
    return not ticker.upper().endswith((".NS", ".BO"))


def _keep_tol(ticker: str) -> float:
    """NSE's official close sits a little off Yahoo's last trade, so near
    matches are kept. A US row is Yahoo's own close, so only rounding is kept."""
    return REPAIR_KEEP_TOL_YAHOO if _yahoo_sourced(ticker) else REPAIR_KEEP_TOL


def _yahoo_split_only(ticker: str, start: date):
    """Yahoo's daily closes from `start`, adjusted for splits and bonuses only
    (auto_adjust=False: 'Close' is split-adjusted, 'Adj Close' would add
    dividends), and its split list {ex_date: ratio}. Asked by start date:
    Yahoo accepts only fixed periods (1y, 2y, 5y, 10y, max...), and the
    "6y" this used to build for a 5.3-year history came back empty for
    every ticker (rebuild of 1 Jan 2027)."""
    import yfinance as yf
    _quiet_yfinance()
    sub = None
    # Yahoo refuses some requests at random (about 1 in 5 in the 1 Jan 2027
    # dry run: HDFCBANK, INFY, BHARTIARTL... came back empty), so each
    # symbol gets up to 3 tries, 5 and 15 seconds apart.
    for sym in _price_sources().get(ticker.upper(), [ticker]):   # BSE-only tickers
        for wait in (0, 5, 15):
            if wait:
                time.sleep(wait)
            try:
                sub = yf.download(sym, start=str(start), interval="1d",
                                  auto_adjust=False, actions=True, progress=False)
            except Exception:
                sub = None
            if sub is not None and not sub.empty:
                break
        if sub is not None and not sub.empty:
            break
    if sub is None or sub.empty:
        return {}, {}, {}
    if hasattr(sub.columns, "levels"):          # yfinance multi-index quirk
        sub.columns = sub.columns.get_level_values(0)
    closes, splits, adj = {}, {}, {}
    for idx, r in sub.iterrows():
        d = idx.date()
        c = r.get("Close")
        if c == c and c is not None and float(c) > 0:
            v = r.get("Volume")
            closes[d] = (float(c), int(v) if v == v and v is not None else None)
            a = r.get("Adj Close")
            if a == a and a is not None and float(a) > 0:
                adj[d] = float(a)
        sr = r.get("Stock Splits")
        if sr == sr and sr and float(sr) > 0 and abs(float(sr) - 1.0) > 1e-9:
            splits[d] = float(sr)
    return closes, splits, adj


def _dividend_adjusted(sc, yc, a, f, tol):
    """True when a stored close is an OLD dividend-adjusted copy of Yahoo's
    close: dividend adjustment only ever lowers past prices, so such a row
    lies between today's dividend-adjusted close (a) and the split-only
    close (yc), before or after the splits since (f). A row adjusted when it
    was downloaded sits above today's a, by the dividends paid since, so it
    cannot match a exactly (Coal India, Hindustan Zinc: over 25% after five
    years of dividends, beyond the plain closeness test)."""
    if not a or a >= yc:
        return False
    for v in (sc, sc / f) if f != 1.0 else (sc,):
        if a * (1 - tol) <= v <= yc * (1 + tol):
            return True
    return False


def plan_repair(stored: dict, yahoo: dict, splits: dict, today: date,
                keep_tol: float = REPAIR_KEEP_TOL, trust_yahoo: bool = False,
                only_source_from: date = None, adj: dict = None, examples: list = None):
    """Pure function. stored / yahoo: {date: (close, volume)}; splits:
    {ex_date: ratio}. Returns (upserts [(date, close, volume)], deletes
    [date], notes {reason: count}) that put the series on a split-only basis:
      - a date Yahoo has: Yahoo's close, unless the stored one is within
        keep_tol of it (kept; 0.5% for NSE closes, rounding only for US); a Yahoo close that cannot be explained by a split
        or a dividend against the stored one (over 25% off both) is not used,
        except with trust_yahoo (US: the stored row is Yahoo's own, and five
        years of dividend adjustment on a high yielder passes 25%);
      - a date only stored (Yahoo's NSE history has gaps): divided by the
        splits after it when that brings it in line with its neighbours,
        kept when it already is, deleted when neither fits (a bad print);
      - a date only Yahoo has: added;
      - today and later: never written (bhavcopy stores today's close).
    only_source_from (a ticker that moved to another exchange, whose closes
    Yahoo serves from that exchange): from that date Yahoo's close always
    wins and a stored close Yahoo lacks is deleted (the old exchange no
    longer traded it: HERCULES rows frozen at NSE's last price); before it
    the old exchange's close is kept unless a split explains the gap."""
    ups, dels, notes = [], [], {}
    unexplained = []
    def note(k):
        notes[k] = notes.get(k, 0) + 1
    ex_dates = sorted(splits)
    def factor_after(d):
        f = 1.0
        for x in ex_dates:
            if x > d:
                f *= splits[x]
        return f
    ydates = sorted(d for d in yahoo if d < today)
    def neighbour(d):
        # nearest Yahoo close within 10 days, on either side
        import bisect
        i = bisect.bisect_left(ydates, d)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(ydates) and abs((ydates[j] - d).days) <= 10:
                if best is None or abs((ydates[j] - d).days) < abs((best - d).days):
                    best = ydates[j]
        return yahoo[best][0] if best else None
    for d in sorted(set(stored) | set(ydates)):
        if d >= today:
            continue
        s = stored.get(d)
        y = yahoo.get(d)
        if only_source_from is not None:
            if d >= only_source_from:
                if y and s and abs(s[0] / y[0] - 1) <= keep_tol:
                    note("kept (matches the new exchange)")
                elif y:
                    ups.append((d, y[0], y[1]))
                    note("replaced or added: new exchange's close" if s else "added from Yahoo")
                else:
                    dels.append(d)
                    note("deleted: after leaving the old exchange, no close there")
                continue
            if y and s:
                sc, yc = s[0], y[0]
                f = factor_after(d)
                if abs(sc / yc - 1) <= keep_tol:
                    note("kept (matches Yahoo)")
                elif f != 1.0 and abs(sc / f / yc - 1) <= REPAIR_FIT_TOL:
                    ups.append((d, sc / f, (int(s[1] * f) if s[1] is not None else None)))
                    note("rescaled by splits after it")
                elif abs(sc / yc - 1) <= REPAIR_FIT_TOL:
                    note("kept (old exchange's close)")
                else:
                    note("left: Yahoo close unexplained")
                continue
        if y and s:
            sc, yc = s[0], y[0]
            if abs(sc / yc - 1) <= keep_tol:
                note("kept (matches Yahoo)")
                continue
            f = factor_after(d)
            if (trust_yahoo or abs(sc / f / yc - 1) <= REPAIR_FIT_TOL
                    or abs(sc / yc - 1) <= REPAIR_FIT_TOL):
                ups.append((d, yc, y[1]))
                note("replaced by Yahoo split-only close")
            elif _dividend_adjusted(sc, yc, (adj or {}).get(d), f, REPAIR_KEEP_TOL):
                ups.append((d, yc, y[1]))
                note("replaced: old dividend-adjusted row")
            else:
                unexplained.append((d, sc, yc, y[1]))
        elif y:
            ups.append((d, y[0], y[1]))
            note("added from Yahoo")
        else:
            sc = s[0]
            ref = neighbour(d)
            if ref is None:
                note("left: no Yahoo neighbour")
                continue
            f = factor_after(d)
            if abs(sc / ref - 1) <= REPAIR_FIT_TOL:
                note("kept (in line with neighbours)")
            elif f != 1.0 and abs(sc / f / ref - 1) <= REPAIR_FIT_TOL:
                ups.append((d, sc / f, (int(s[1] * f) if s[1] is not None else None)))
                note("rescaled by splits after it")
            else:
                dels.append(d)
                note("deleted: bad print")
    # Rows far from Yahoo by one and the same ratio are not bad prints but a
    # split or bonus missing from Yahoo's split list: BOSCHLTD Jul-Dec 2021,
    # 104 rows all at 18.76x Yahoo's close (Yahoo lists only a 5:1 split).
    # Five or more rows within 0.5% of one ratio: Yahoo's close is taken.
    if len(unexplained) >= 5:
        ratios = [sc / yc for _d, sc, yc, _v in unexplained]
        if max(ratios) / min(ratios) - 1 <= 0.005:
            for d, _sc, yc, v in unexplained:
                ups.append((d, yc, v))
            notes[f"replaced: constant factor {st_median(ratios):.4g}x (split or bonus "
                  f"missing from Yahoo's list)"] = len(unexplained)
            unexplained = []
    if unexplained:
        notes["left: Yahoo close unexplained"] = len(unexplained)
        if examples is not None:
            examples.extend((d, sc, yc) for d, sc, yc, _v in unexplained)
    return ups, dels, notes


def st_median(xs):
    s = sorted(xs)
    return s[len(s) // 2]


class _ReadConn:
    """One database connection for a rebuild's reads, reopened when Supabase
    drops it. A fresh connection per read cost 1-2 seconds a ticker from
    India, most of a rebuild's time (1 Jan 2027)."""
    def __init__(self):
        self.conn = None

    def query(self, sql, args):
        for attempt in range(3):
            try:
                if self.conn is None or self.conn.closed:
                    self.conn = _conn()
                    self.conn.autocommit = True
                with self.conn.cursor() as cur:
                    cur.execute(sql, args)
                    return cur.fetchall()
            except Exception:
                self.close()
                if attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None


def repair_history(ticker: str, years: int = 5, dry_run: bool = False, reader=None):
    """Rebuild one ticker's stored history on a split-only basis (see
    plan_repair). Returns the number of rows written or deleted (planned,
    with dry_run), None when Yahoo sent nothing. The Yahoo window covers the
    whole stored history when that is longer than `years` (the store reaches
    back to late 2021). `reader`: a shared _ReadConn (rebuild)."""
    own = reader is None
    reader = reader or _ReadConn()
    try:
        return _repair_history(ticker, years, dry_run, reader)
    finally:
        if own:
            reader.close()


# Price history that belongs to today's business only (3 Jan 2027). HEG
# demerged its graphite business (about 99% of revenue) with record date
# 7 Sep 2026; the renamed company (HEGAM) opened about 64% lower that day.
# Earlier closes price a different business and would read as a crash in
# the momentum, trend and 52-week signatures.
PRICE_HISTORY_START = {
    "HEGAM.NS": date(2026, 9, 7),
}


def _save_splits(ticker, splits, source="Yahoo split list"):
    """Keep the split and bonus events (3 Jan 2027): the DCF multiplies a share
    count by every ratio dated after the count. Returns how many were new."""
    if not splits:
        return 0
    try:
        from data_store import save_split
    except ImportError:                  # data_store older than 2027-01-03
        return 0
    new = 0
    for d, r in sorted(splits.items()):
        try:
            if r and r > 0 and abs(r - 1) > 1e-9:
                new += bool(save_split(ticker, d, r, source))
        except Exception as e:
            print(f"    {ticker}: split {d} x{r:g} not saved ({str(e)[:60]})")
    return new


def calendar_events(since: date, until: date = None, ticker: str = None):
    """{ticker: {ex_date: factor}} from event_calendar (NSE corporate actions,
    filled by events_calendar.py): bonus and split rows, the ratio read from
    NSE's subject by paper_portfolio.action_factor; a split and a bonus on
    the same day multiply (Bosch, 23 Dec 2026: 1:5 split and 3:1 bonus, x20).
    Rows whose ratio cannot be read are listed under None."""
    try:
        from paper_portfolio import action_factor
    except Exception:
        return {}
    until = until or date.today()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('event_calendar') IS NOT NULL")
            if not cur.fetchone()[0]:
                return {}
            cur.execute("""SELECT ticker, event_date, kind, title FROM event_calendar
                           WHERE kind IN ('bonus', 'split') AND event_date >= %s
                             AND event_date <= %s AND (%s::text IS NULL OR ticker = %s)
                           ORDER BY ticker, event_date""", (since, until, ticker, ticker))
            rows = cur.fetchall()
    finally:
        conn.close()
    out = {}
    for t, d, kind, title in rows:
        f = action_factor(kind, title)
        ev = out.setdefault(t, {})
        if f is None:
            ev.setdefault(None, []).append((d, title))
        else:
            ev[d] = ev.get(d, 1.0) * f
    return out


def record_splits(market: str, since: date = date(2025, 1, 1), dry_run: bool = False,
                  pause: float = 0.5):
    """One-off seed (3 Jan 2027): events since `since` for every ticker of a
    market. India: NSE's corporate actions (event_calendar) first, with
    NSE's ex-date; Yahoo's split list fills the rest, and a Yahoo ratio that
    disagrees with NSE's is printed for a check. US: Yahoo's split list.
    Prices are not touched (the split-only rebuild already adjusted them)."""
    tickers = sorted(universe(market))
    cal = calendar_events(since) if market == "india" else {}
    if market == "india":
        n_cal = sum(len([d for d in v if d is not None]) for v in cal.values())
        print(f"NSE corporate actions in event_calendar since {since}: {n_cal} event(s) "
              f"on {len(cal)} ticker(s)" + ("" if cal else " (none: run python events_calendar.py all)"))
        for t, ev in sorted(cal.items()):
            for d, title in ev.get(None, []):
                print(f"    {t:<16} {d}  ratio not readable from '{title}': CHECK by hand")
    if cal and not dry_run:
        # saved first, so a Yahoo rate limit later cannot leave them out
        for t in tickers:
            ev = {d: f for d, f in (cal.get(t) or {}).items() if d is not None}
            if ev:
                _save_splits(t, ev, source="NSE corporate actions")
    print(f"Split events since {since} for {len(tickers)} {market} tickers"
          + (" (dry run, nothing written)" if dry_run else ""))
    found, empty_run, no_data = [], 0, []
    for i, t in enumerate(tickers, 1):
        if i == 1 or i % 25 == 0 or i == len(tickers):
            sys.stderr.write(f"  splits {market}: {i}/{len(tickers)}\n")
            sys.stderr.flush()
        try:
            yahoo, splits, _adj = _yahoo_split_only(t, since)
        except Exception as e:
            yahoo, splits = None, {}
            print(f"    {t}: failed ({str(e)[:60]})")
        if not yahoo:
            no_data.append(t)
            empty_run += 1
            if empty_run >= 15:
                print(f"STOPPED after {i} of {len(tickers)}: 15 tickers in a row got nothing "
                      f"from Yahoo (rate limit). Run the same command again later.")
                break
            continue
        empty_run = 0
        recent = {d: r for d, r in splits.items() if d >= since}
        nse = {d: f for d, f in (cal.get(t) or {}).items() if d is not None}
        for d, f in sorted(nse.items()):
            near = {yd: yr for yd, yr in recent.items() if abs((yd - d).days) <= 3}
            yr_txt = ("" if not near else
                      ("; Yahoo agrees" if any(abs(v / f - 1) <= 0.01 for v in near.values())
                       else f"; Yahoo says x{list(near.values())[0]:g}: CHECK"))
            found.append((t, d, f))
            print(f"    {t:<16} {d}  x{f:g} (NSE){yr_txt}")
            for yd in near:
                recent.pop(yd)               # NSE's date and ratio kept
        for d, r in sorted(recent.items()):
            found.append((t, d, r))
            print(f"    {t:<16} {d}  x{r:g} (Yahoo" + (", not in NSE's list)" if market == "india" and cal else ")"))
        if recent and not dry_run:
            _save_splits(t, recent)
        time.sleep(pause)
    print(f"{len(found)} split or bonus event(s) since {since}"
          + (f"; no Yahoo data: {len(no_data)} ({', '.join(no_data[:15])})" if no_data else ""))
    return found


def _repair_history(ticker, years, dry_run, reader):
    oldest = reader.query("SELECT MIN(date) FROM price_history WHERE ticker=%s", (ticker,))[0][0]
    # `years` back, or from the oldest stored close when the store reaches
    # further; never rows older than the stored history
    start = date.today() - timedelta(days=int(years * 365.25))
    if oldest and oldest < start:
        start = oldest
    hs = PRICE_HISTORY_START.get(ticker)
    if hs and start < hs:
        start = hs
    yahoo, splits, adj = _yahoo_split_only(ticker, start)
    if hs and yahoo:
        yahoo = {d: v for d, v in yahoo.items() if d >= hs}
        splits = {d: r for d, r in splits.items() if d >= hs}
    if not yahoo:
        # said out loud: a rebuild blocked by Yahoo used to run for an hour
        # and write nothing at all (1 Jan 2027)
        print(f"    {ticker}: Yahoo returned nothing (rate limit, or no such symbol); skipped")
        return None
    first = min(yahoo)
    stored = {d: (float(c), v) for d, c, v in reader.query(
        """SELECT date, close, volume FROM price_history
           WHERE ticker=%s AND date >= %s""", (ticker, first)) if c}
    examples = []
    ups, dels, notes = plan_repair(stored, yahoo, splits, date.today(), _keep_tol(ticker),
                                   adj=adj, examples=examples,
                                   trust_yahoo=_yahoo_sourced(ticker),
                                   only_source_from=_price_source_since(ticker))
    if hs:
        before = [r[0] for r in reader.query(
            "SELECT date FROM price_history WHERE ticker=%s AND date < %s", (ticker, hs))]
        if before:
            dels = sorted(set(dels) | set(before))
            notes[f"deleted: before {hs} (price history starts then)"] = len(before)
    summary = ", ".join(f"{k} {v}" for k, v in sorted(notes.items()))
    split_txt = ", ".join(f"{d} x{r:g}" for d, r in sorted(splits.items())) or "none"
    print(f"    {ticker}: splits {split_txt}; {summary}"
          + ("  [dry run, nothing written]" if dry_run else ""))
    if examples:
        ex = sorted(examples)
        pick = ex[:2] + ex[len(ex) // 2: len(ex) // 2 + 1] + ex[-2:] if len(ex) > 5 else ex
        print(f"      unexplained {ex[0][0]} to {ex[-1][0]}: "
              + "; ".join(f"{d} stored {sc:,.2f} vs Yahoo {yc:,.2f}" for d, sc, yc in pick))
    if dry_run:
        return len(ups) + len(dels)
    _save_splits(ticker, splits)
    n = _bulk_upsert([(ticker, d, c, v) for d, c, v in ups])
    if dels:
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM price_history WHERE ticker=%s AND date = ANY(%s)",
                            (ticker, dels))
            conn.commit()
        finally:
            conn.close()
    return n + len(dels)


def rebuild_market(market: str, dry_run: bool = True, pause: float = 0.5):
    """One-off: rebuild every ticker of a market on the split-only basis.
    Run with --dry-run first; the summary lists what would change."""
    tickers = sorted(universe(market))
    print(f"Rebuild {market}: {len(tickers)} tickers"
          + (" (dry run, nothing written)" if dry_run else ""))
    changed, empty, no_data, run_empty = 0, [], [], 0
    t0 = time.time()
    reader = _ReadConn()
    for i, t in enumerate(tickers, 1):
        if i == 1 or i % 10 == 0 or i == len(tickers):
            # progress on the screen (stderr) even when results go to a file
            el = time.time() - t0
            left = el / (i - 1) * (len(tickers) - i + 1) if i > 1 else None
            sys.stderr.write(f"  rebuild {market}: {i}/{len(tickers)} tickers, "
                             f"{el/60:.0f} min so far"
                             + (f", about {left/60:.0f} min left" if left is not None else "")
                             + "\n")
            sys.stderr.flush()
        try:
            n = repair_history(t, dry_run=dry_run, reader=reader)
            if n is None:
                no_data.append(t)
                run_empty += 1
            else:
                run_empty = 0
                if n:
                    changed += 1
        except Exception as e:
            print(f"    {t}: FAILED ({str(e)[:80]})")
            empty.append(t)
            run_empty += 1
        if run_empty >= 15:
            msg = (f"STOPPED after {i} of {len(tickers)}: the last {run_empty} tickers got "
                   f"nothing from Yahoo, which means it is rate-limiting this computer. "
                   f"Wait an hour (or switch network) and run the same command again.")
            print(msg)
            sys.stderr.write(msg + "\n")
            break
        time.sleep(pause)
    if no_data and run_empty < 15:
        # Yahoo's refusals are mostly passing: one slower pass over them
        retry, no_data = list(no_data), []
        sys.stderr.write(f"  rebuild {market}: second pass over {len(retry)} tickers Yahoo refused\n")
        print(f"Second pass over {len(retry)} tickers Yahoo refused the first time:")
        time.sleep(30)
        for t in retry:
            try:
                n = repair_history(t, dry_run=dry_run, reader=reader)
                if n is None:
                    no_data.append(t)
                elif n:
                    changed += 1
            except Exception as e:
                print(f"    {t}: FAILED ({str(e)[:80]})")
                empty.append(t)
            time.sleep(3)
    reader.close()
    print(f"Rebuild {market}: {changed} of {len(tickers)} tickers "
          f"{'would change' if dry_run else 'changed'}"
          + (f"; failed: {', '.join(empty[:20])}" if empty else "")
          + (f"; no Yahoo data: {len(no_data)} ({', '.join(no_data[:20])})" if no_data else ""))


def split_guard():
    # Events the bhavcopy found tonight: history is already rescaled, so the
    # Yahoo repair is skipped (it would undo the rescale while Yahoo has not
    # listed the split yet); Yahoo's split list is only read to confirm.
    for t, d, q in NSE_EVENTS:
        try:
            cal = {cd: f for cd, f in (calendar_events(d - timedelta(days=3), d + timedelta(days=3),
                                                       ticker=t).get(t) or {}).items()
                   if cd is not None}
        except Exception:
            cal = {}
        if cal:
            f = list(cal.values())[0]
            print(f"  {t:<16} x{q:g} ex {d}: "
                  + ("confirmed by NSE corporate actions" if abs(f / q - 1) <= 0.01
                     else f"NSE corporate actions say x{f:g}: CHECK"))
            continue
        try:
            _y, ys, _a = _yahoo_split_only(t, d - timedelta(days=10))
            yr = {k: v for k, v in ys.items() if abs((k - d).days) <= 3}
            if not _y:
                msg = "Yahoo returned nothing; not confirmed"
            elif not yr:
                msg = "Yahoo lists NO split near this date: check the event (rights issue?)"
            elif any(abs(v / q - 1) <= 0.01 for v in yr.values()):
                msg = "confirmed by Yahoo"
            else:
                msg = f"Yahoo lists x{list(yr.values())[0]:g}: CHECK"
        except Exception as e:
            msg = f"Yahoo check failed ({str(e)[:50]})"
        print(f"  {t:<16} x{q:g} ex {d}: {msg}")
    done = {t for t, _d, _q in NSE_EVENTS}
    jumps = [j for j in detect_splits() if j[0] not in done]
    if not jumps:
        return
    by_ticker = {}
    for t, d, prev, cls in jumps:
        by_ticker.setdefault(t, (d, prev, cls))
    print(f"\nPossible split/bonus on {len(by_ticker)} ticker(s) - re-adjusting history:")
    for t, (d, prev, cls) in sorted(by_ticker.items()):
        try:
            n = repair_history(t)
            status = f"repaired ({n:,} rows)" if n else "COULD NOT REPAIR (yfinance empty)"
        except Exception as e:
            status = f"COULD NOT REPAIR ({str(e)[:60]})"
        print(f"  {t:<16} {d}  {prev:,.2f} → {cls:,.2f}  "
              f"({(cls/prev-1)*100:+.0f}%)  {status}")


# ── Health ───────────────────────────────────────────────────────────────────
def health():
    """Returns a list of problems; empty means healthy."""
    problems = []
    today = date.today()
    print("\n" + "=" * 60 + "\nPRICE HEALTH\n" + "=" * 60)
    for market in ("india", "us"):
        tickers = universe(market)
        if not tickers:
            continue
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT MAX(date) FROM price_history
                               WHERE ticker = ANY(%s)""", (list(tickers),))
                latest = cur.fetchone()[0]
                n_latest = 0
                if latest:
                    cur.execute("""SELECT COUNT(*) FROM price_history
                                   WHERE ticker = ANY(%s) AND date = %s""",
                                (list(tickers), latest))
                    n_latest = cur.fetchone()[0]
                missing = []
                try:
                    cur.execute("""SELECT h.ticker FROM holdings h
                                   WHERE h.market=%s AND NOT EXISTS (
                                     SELECT 1 FROM price_history p
                                     WHERE p.ticker=h.ticker
                                       AND p.date >= CURRENT_DATE - INTERVAL '10 days')""",
                                (market,))
                    missing = [r[0] for r in cur.fetchall()]
                except Exception:
                    conn.rollback()
        finally:
            conn.close()
        age = (today - latest).days if latest else None
        cov = n_latest / len(tickers) * 100 if tickers else 0
        fresh = latest is not None and age <= STALE_AFTER_DAYS
        covered = cov >= MIN_COVERAGE_PCT
        status = ("✅" if fresh and covered else
                  "❌ STALE" if not fresh else f"❌ PARTIAL (<{MIN_COVERAGE_PCT}%)")
        print(f"{market.upper():<6} latest close {latest}  "
              f"({age} days old)  coverage {cov:.0f}% of {len(tickers)}  {status}")
        if not fresh:
            problems.append(f"{market}: latest close {latest} is {age} days old")
        elif not covered:
            problems.append(f"{market}: only {cov:.0f}% of {len(tickers)} tickers "
                            f"have the {latest} close")
        if missing:
            print(f"       holdings with no recent price: "
                  f"{', '.join(m.replace('.NS','') for m in missing)}")
    return problems


if __name__ == "__main__":
    print(f"price_refresh {PRICE_BUILD}")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    dry = "--dry-run" in sys.argv
    # A mistyped flag ("--dry-ru", 1 Jan 2027) used to run the command for
    # real. Any other flag now stops before anything is read or written.
    bad = [a for a in sys.argv[1:] if a.startswith("-") and a != "--dry-run"]
    if bad:
        print(f"Unknown option {', '.join(bad)}: nothing was run. The only option is --dry-run.")
        sys.exit(2)
    if cmd == "repair" and len(sys.argv) > 2:
        t = sys.argv[2].upper()
        n = repair_history(t, dry_run=dry)
        if n is None:
            print(f"{t}: nothing changed (no Yahoo data)")
            sys.exit(1)
        print(f"{t}: {n:,} rows {'would change' if dry else 'written or deleted'}")
        sys.exit(0)
    if cmd == "rebuild" and len(sys.argv) > 2:
        rebuild_market(sys.argv[2].lower(), dry_run=dry)
        sys.exit(0)
    if cmd == "splits" and len(sys.argv) > 2:
        # python price_refresh.py splits india|us [--dry-run]
        mk = sys.argv[2].lower()
        if mk not in ("india", "us"):
            print("Usage: python price_refresh.py splits india|us [--dry-run]")
            sys.exit(2)
        record_splits(mk, dry_run=dry)
        sys.exit(0)
    if cmd in ("all", "india"):
        try:
            refresh_india()
        except Exception as e:
            print(f"India refresh failed: {e}")
    if cmd in ("all", "us"):
        try:
            refresh_us()
        except Exception as e:
            print(f"US refresh failed: {e}")
    if cmd in ("all", "india", "us"):
        try:
            split_guard()
        except Exception as e:
            print(f"Split guard failed: {e}")
    problems = health()
    if problems:
        print("\n❌ " + "\n❌ ".join(problems))
        print("Everything downstream - P&L, shortlist, paper book - is using "
              "stale or missing prices. Failing this step on purpose so it "
              "shows red.")
        sys.exit(1)
    print("\n✅ Prices are current.")
