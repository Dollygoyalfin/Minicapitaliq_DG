"""
MiniTradeIQ - Paper Portfolio
==============================
The app trades its own shortlist with virtual money, so you can find out
whether it makes money before any of yours goes in.

How it stays honest - each of these closes a way paper results usually lie:

  1. Same list you see. It buys from portfolio.candidate_rows(), the exact
     function that builds the shortlist in your digest. It is testing the
     thing you would act on, not a cleaner cousin of it.

  2. No look-ahead. Orders are placed today and FILLED AT THE NEXT PRICE BAR
     dated after the order. Filling at today's stored price would use a
     price recorded before the signal existed - the most common way a
     backtest flatters itself.

  3. Costs are charged. 0.25% per side by default: STT, exchange and SEBI
     charges, stamp duty, GST on brokerage, and some slippage. Small per
     trade, large over a year of weekly rebalancing.

  4. Rules are frozen per book. The rules are stored with the book when it
     starts. Change them and you must start a NEW book under a new name -
     the old one keeps its record. Tweaking rules on a running book until it
     looks good is how every paper trader convinces themselves.

  5. Scored against the market. Every figure is shown next to an equal-weight
     index of the same universe over the same dates, built from the mean of
     per-stock returns.

  6. The valuation model is on the record (31 Dec 2026). Each trade stores
     the DCF build and upside it was bought and sold on, and the report says
     when the model changed during a book's life: a book cannot freeze the
     model under its rules, so it shows when the model moved.

Prices (31 Dec 2026): books created from 2026-12-31a on fill at the next
trading day's close (daily closes) and check the stop on every run. Older
books keep the rules they were frozen with: weekly bars, stop checked at the
weekly rebalance. Every book's open positions are adjusted for bonuses and
splits from the corporate-actions calendar (accounting, not a rule: without
it a 1:1 bonus reads as a 50% loss and trips the stop).

Usage:
    python paper_portfolio.py init
    python paper_portfolio.py run                 # fill, mark, rebalance if due
    python paper_portfolio.py run --all           # every book (the nightly job)
    python paper_portfolio.py run --dry-run       # show what it would do
    python paper_portfolio.py run --force         # rebalance even if not due
    python paper_portfolio.py report [--book NAME]
    python paper_portfolio.py trades [--book NAME]
    python paper_portfolio.py new-book NAME       # start a book under new rules
    python paper_portfolio.py reset NAME          # only if nothing has filled yet
"""

import sys
import json
import math
import re
from collections import Counter
from datetime import date, timedelta

if hasattr(sys.stdout, "reconfigure"):
    # Windows writes redirected output as cp1252, which has no rupee sign
    # (the report crashed on "NAV ₹...", 31 Dec 2026).
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from data_store import _conn

PAPER_BUILD = ("2026-12-31a (DCF build, upside and the exact failed test recorded "
               "on every trade; model changes shown in the report; new books fill "
               "at the next daily close and check the stop every run; positions "
               "adjusted for bonuses and splits; invested-part and per-trade "
               "excess reported; --all runs every book; UTF-8 output)")

DEFAULT_BOOK = "shortlist-v1"

# The rules for a NEW book. An existing book always uses the rules it was
# created with - changing these values does not touch a running book.
DEFAULT_RULES = {
    "market":            "india",
    "start_capital":     1_000_000,   # ₹10 lakh
    "positions":         10,          # equal weight
    "rebalance_days":    7,
    "keep_if_in_top":    20,          # buffer: held names survive until they
                                      # fall out of the top 20, which stops
                                      # the book churning on small rank moves
    "stop_loss_pct":     -20,         # exit a position down 20% from entry
    "cost_per_side_pct": 0.25,
    "min_quality":       65,
    "min_dcf_upside":    0.0,
    "require_dcf":       True,        # buy only names with a current DCF.
                                      # Without it the valuation gate is
                                      # decorative: a stock with no DCF
                                      # passes "upside >= 0" by default.
    # 31 Dec 2026 (Yllod): daily closes are stored, so an order fills at the
    # next trading day's close instead of waiting up to a week for the next
    # Friday bar, and the stop is checked on every (nightly) run.
    "fill_prices":       "daily",
    "stop_check":        "every_run",
}
# Rules a book frozen before a key existed behaves as (shortlist-v1).
LEGACY_RULES = {"fill_prices": "weekly", "stop_check": "rebalance", "require_dcf": False}

MAX_FILL_WAIT_DAYS = 21   # an order with no newer price in 3 weeks is void
DCF_MAX_AGE_DAYS = 45     # same as portfolio.candidate_rows' default
SPLIT_JUMP = 0.55         # a one-day close below 55% of the day before


def _rule(R, key):
    return R.get(key, LEGACY_RULES.get(key, DEFAULT_RULES.get(key)))


# ── Schema ───────────────────────────────────────────────────────────────────
def init_tables():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS paper_books (
                    book            TEXT PRIMARY KEY,
                    rules           JSONB NOT NULL,
                    start_date      DATE NOT NULL,
                    cash            DOUBLE PRECISION NOT NULL,
                    last_rebalance  DATE,
                    created_at      TIMESTAMP DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS paper_positions (
                    id              SERIAL PRIMARY KEY,
                    book            TEXT NOT NULL REFERENCES paper_books(book),
                    ticker          TEXT NOT NULL,
                    status          TEXT NOT NULL,
                        -- pending_buy | open | pending_sell | closed | cancelled
                    order_date      DATE NOT NULL,
                    reserved        DOUBLE PRECISION,
                    entry_date      DATE,
                    entry_price     DOUBLE PRECISION,
                    qty             INTEGER,
                    entry_reason    TEXT,
                    exit_order_date DATE,
                    exit_date       DATE,
                    exit_price      DOUBLE PRECISION,
                    exit_reason     TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_paper_book
                    ON paper_positions(book, status);
                CREATE TABLE IF NOT EXISTS paper_nav (
                    book      TEXT NOT NULL,
                    date      DATE NOT NULL,
                    nav       DOUBLE PRECISION,
                    cash      DOUBLE PRECISION,
                    invested  DOUBLE PRECISION,
                    PRIMARY KEY (book, date)
                );
                -- 31 Dec 2026: the numbers behind each trade, and the
                -- bonus / split adjustments made to it
                ALTER TABLE paper_positions ADD COLUMN IF NOT EXISTS entry_detail JSONB;
                ALTER TABLE paper_positions ADD COLUMN IF NOT EXISTS exit_detail JSONB;
                ALTER TABLE paper_positions ADD COLUMN IF NOT EXISTS adjustments JSONB;
                ALTER TABLE paper_books ADD COLUMN IF NOT EXISTS model_at_start TEXT;
            """)
        conn.commit()
    finally:
        conn.close()
    print("paper_books, paper_positions and paper_nav tables ready.")


def _short_build(b):
    return str(b or "")[:11] or None


def _current_model(cur, market, on=None):
    """The DCF build most of the recent DCF signals were made on (first 11
    characters, e.g. 2026-12-31a); None when there are none."""
    on = on or date.today()
    cur.execute("""SELECT detail->>'dcf_build' FROM signal_journal
                   WHERE source='dcf' AND market=%s
                     AND signal_date > %s AND signal_date <= %s""",
                (market, on - timedelta(days=DCF_MAX_AGE_DAYS), on))
    builds = Counter(_short_build(r[0]) for r in cur.fetchall() if r[0])
    return builds.most_common(1)[0][0] if builds else None


def _get_book(cur, book, create=True):
    cur.execute("""SELECT rules, start_date, cash, last_rebalance, model_at_start
                   FROM paper_books WHERE book=%s""", (book,))
    row = cur.fetchone()
    if row:
        rules = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        return {"book": book, "rules": rules, "start_date": row[1],
                "cash": row[2], "last_rebalance": row[3], "model_at_start": row[4]}
    if not create:
        return None
    rules = dict(DEFAULT_RULES)
    model = _current_model(cur, rules["market"])
    cur.execute("""INSERT INTO paper_books (book, rules, start_date, cash, model_at_start)
                   VALUES (%s,%s,%s,%s,%s)""",
                (book, json.dumps(rules), date.today(), rules["start_capital"], model))
    print(f"Started paper book '{book}' with "
          f"₹{rules['start_capital']:,.0f} and these frozen rules:")
    for k, v in rules.items():
        print(f"   {k:<20} {v}")
    print(f"   {'valuation model':<20} DCF build {model or 'unknown (no recent DCF signals)'}")
    return {"book": book, "rules": rules, "start_date": date.today(),
            "cash": float(rules["start_capital"]), "last_rebalance": None,
            "model_at_start": model}


# ── Prices ───────────────────────────────────────────────────────────────────
def _next_bar(cur, ticker, after, source="weekly"):
    """First stored price strictly after `after` - the fill price for an
    order placed on `after`. Daily: the next trading day's close."""
    if source == "daily":
        cur.execute("""SELECT date, close FROM price_history
                       WHERE ticker=%s AND date > %s AND close > 0
                       ORDER BY date ASC LIMIT 1""", (ticker, after))
    else:
        cur.execute("""SELECT date, price FROM stock_signatures
                       WHERE ticker=%s AND date > %s AND price > 0
                       ORDER BY date ASC LIMIT 1""", (ticker, after))
    return cur.fetchone()


def _last_price(cur, ticker, source="weekly"):
    if source == "daily":
        cur.execute("""SELECT date, close FROM price_history
                       WHERE ticker=%s AND close > 0
                       ORDER BY date DESC LIMIT 1""", (ticker,))
        row = cur.fetchone()
        if row:
            return row
    cur.execute("""SELECT date, price FROM stock_signatures
                   WHERE ticker=%s AND price > 0
                   ORDER BY date DESC LIMIT 1""", (ticker,))
    return cur.fetchone()


# ── Pure maths (tested without a database) ───────────────────────────────────
def fill_buy(reserved, price, cost_pct):
    """Integer shares - Indian cash equities do not trade in fractions.
    Returns (qty, cash_returned)."""
    per_share = price * (1 + cost_pct / 100)
    qty = int(math.floor(reserved / per_share)) if per_share > 0 else 0
    return qty, reserved - qty * per_share


def fill_sell(qty, price, cost_pct):
    return qty * price * (1 - cost_pct / 100)


def max_drawdown(navs):
    peak, worst = None, 0.0
    for v in navs:
        if v is None:
            continue
        peak = v if peak is None else max(peak, v)
        if peak:
            worst = min(worst, v / peak - 1)
    return worst


def action_factor(kind, title):
    """Shares after / shares before for an NSE bonus or split subject, or
    None when the ratio cannot be read.
      "Bonus 1:1"                                         -> 2.0
      "Bonus 3:2"  (3 new for every 2 held)               -> 2.5
      "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/-
       Per Share"                                          -> 5.0"""
    t = (title or "").lower().replace(",", "")
    if kind == "bonus":
        m = re.search(r"(\d+)\s*:\s*(\d+)", t)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > 0 and b > 0:
                return (a + b) / b
    if kind == "split":
        m = re.search(r"(?:rs\.?|re\.?|₹|inr)\s*(\d+(?:\.\d+)?)\D{0,40}?\bto\s*"
                      r"(?:rs\.?|re\.?|₹|inr)\s*(\d+(?:\.\d+)?)", t)
        if m:
            old, new = float(m.group(1)), float(m.group(2))
            if new > 0 and old > new:
                return old / new
    return None


def trade_return(entry, exit_, cost_pct):
    """Return of one round trip after costs on both sides."""
    if not entry or not exit_:
        return None
    return (exit_ * (1 - cost_pct / 100)) / (entry * (1 + cost_pct / 100)) - 1


# ── Bonuses and splits ───────────────────────────────────────────────────────
def adjust_corporate_actions(cur, book, today, log):
    """Apply bonuses and splits with an ex-date after entry to open positions
    and to positions waiting to sell: quantity x factor (whole shares),
    entry price adjusted so the cost stays the same. Each event is applied
    once (recorded in `adjustments`). Returns the ids whose price fell more
    than 45% in a day with no event in the calendar: their stop is held
    back, because that is what an unrecorded split looks like."""
    cur.execute("""SELECT id, ticker, entry_date, entry_price, qty, adjustments
                   FROM paper_positions
                   WHERE book=%s AND status IN ('open','pending_sell')
                     AND entry_date IS NOT NULL""", (book,))
    positions = cur.fetchall()
    cur.execute("SELECT to_regclass('event_calendar') IS NOT NULL")
    have_calendar = cur.fetchone()[0]
    if positions and not have_calendar:
        log.append("⚠ no corporate-actions calendar table (run events_calendar.py all): "
                   "bonuses and splits cannot be applied")
    suspicious = set()
    for pid, tkr, ed, ep, qty, adj in positions:
        adj = adj if isinstance(adj, list) else (json.loads(adj) if adj else [])
        done = {a.get("event_date") for a in adj}
        events = []
        if have_calendar:
            cur.execute("""SELECT event_date, kind, title FROM event_calendar
                           WHERE ticker=%s AND kind IN ('bonus','split')
                             AND event_date > %s AND event_date <= %s
                           ORDER BY event_date""", (tkr, ed, today))
            events = cur.fetchall()
        changed = False
        for evd, kind, title in events:
            if str(evd) in done:
                continue
            f = action_factor(kind, title)
            short = tkr.replace(".NS", "")
            if not f:
                adj.append({"event_date": str(evd), "kind": kind, "title": title,
                            "applied": False, "why": "ratio could not be read"})
                log.append(f"⚠ {short}: {kind} on {evd} ('{title}'): ratio not read, "
                           f"position NOT adjusted; check it by hand")
                suspicious.add(pid)
                changed = True
                continue
            new_qty = int(math.floor(qty * f + 1e-9))
            new_ep = ep * qty / new_qty if new_qty else ep
            adj.append({"event_date": str(evd), "kind": kind, "title": title,
                        "factor": round(f, 6), "qty_before": qty, "qty_after": new_qty,
                        "entry_before": ep, "entry_after": round(new_ep, 4), "applied": True})
            log.append(f"✂ {short}: {kind} on {evd} x{f:g}: {qty} -> {new_qty} shares, "
                       f"entry ₹{ep:,.2f} -> ₹{new_ep:,.2f}")
            qty, ep, changed = new_qty, new_ep, True
        if changed:
            cur.execute("""UPDATE paper_positions SET qty=%s, entry_price=%s, adjustments=%s
                           WHERE id=%s""", (qty, ep, json.dumps(adj), pid))
        if not events:
            # an unrecorded split: a one-day fall below 55% of the day before
            cur.execute("""SELECT date, close FROM price_history
                           WHERE ticker=%s AND date >= %s AND close > 0 ORDER BY date""",
                        (tkr, ed))
            closes = cur.fetchall()
            for (d0, c0), (d1, c1) in zip(closes, closes[1:]):
                if c0 and c1 / c0 < SPLIT_JUMP:
                    suspicious.add(pid)
                    log.append(f"⚠ {tkr.replace('.NS', '')}: close fell {(1 - c1 / c0) * 100:.0f}% "
                               f"on {d1} with no bonus or split in the calendar; stop held "
                               f"back until it is checked")
                    break
    return suspicious


# ── Why a stock is or is not on the shortlist ────────────────────────────────
def _latest_dcf(cur, ticker, on=None):
    on = on or date.today()
    cur.execute("""SELECT signal_date, (detail->>'upside_pct')::float, detail->>'dcf_build', signal
                   FROM signal_journal WHERE source='dcf' AND ticker=%s
                     AND signal_date <= %s
                   ORDER BY signal_date DESC LIMIT 1""", (ticker, on))
    return cur.fetchone()


def entry_detail(cur, c, model):
    """What the stock was bought on: the shortlist row plus the DCF build."""
    d = _latest_dcf(cur, c["ticker"])
    return {"composite": round(float(c["composite"]), 1),
            "quality": c.get("quality"), "grade": c.get("grade"),
            "dcf_upside": c.get("dcf_upside"),
            "dcf_date": str(d[0]) if d else None,
            "dcf_build": _short_build(d[2]) if d else None,
            "book_model_at_start": model}


def why_not_kept(cur, ticker, R, rank_of, entry):
    """The tests a held stock now fails, in the order the shortlist applies
    them. Returns (text, detail)."""
    failed, detail = [], {}
    cur.execute("""SELECT (detail->>'score')::float FROM signal_journal
                   WHERE source='quality' AND ticker=%s
                   ORDER BY signal_date DESC LIMIT 1""", (ticker,))
    q = cur.fetchone()
    q = q[0] if q else None
    detail["quality"] = q
    if q is None or q < R["min_quality"]:
        failed.append(f"quality {q if q is None else round(q)} below {R['min_quality']}")
    cur.execute("SAVEPOINT why_flags")
    try:
        cur.execute("""SELECT COUNT(*) FROM news_events
                       WHERE ticker=%s AND severity='red_flag'
                         AND event_date >= CURRENT_DATE - INTERVAL '180 days'""", (ticker,))
        flags = cur.fetchone()[0]
        cur.execute("RELEASE SAVEPOINT why_flags")
    except Exception:
        # no news table yet: a failed statement must not abort the run
        cur.execute("ROLLBACK TO SAVEPOINT why_flags")
        flags = 0
    detail["red_flags_180d"] = flags
    if flags:
        failed.append(f"{flags} red flag(s) in the news in the last 180 days")
    d = _latest_dcf(cur, ticker)
    fresh = d is not None and (date.today() - d[0]).days <= DCF_MAX_AGE_DAYS
    detail.update({"dcf_date": str(d[0]) if d else None,
                   "dcf_upside": d[1] if d else None,
                   "dcf_build": _short_build(d[2]) if d else None,
                   "dcf_signal": d[3] if d else None})
    if not fresh:
        if _rule(R, "require_dcf"):
            failed.append(f"no DCF in the last {DCF_MAX_AGE_DAYS} days")
    elif d[1] is None:
        failed.append(f"DCF not rated ({d[3]})")
    elif d[1] < R["min_dcf_upside"]:
        failed.append(f"DCF upside {d[1]:+.0f}% below the {R['min_dcf_upside']:+.0f}% minimum")
    rank = rank_of.get(ticker)
    detail["rank"] = rank
    if not failed:
        failed.append(f"passed every test but ranked {rank}, outside the top "
                      f"{R['keep_if_in_top']}" if rank else
                      "not ranked (no current price signature)")
    detail["tests_failed"] = failed
    eb = (entry or {}).get("dcf_build")
    if eb and detail["dcf_build"] and eb != detail["dcf_build"]:
        detail["model_changed"] = f"bought on DCF build {eb}, now {detail['dcf_build']}"
    text = (f"left the top {R['keep_if_in_top']} of the shortlist: " + "; ".join(failed)
            + (f" ({detail['model_changed']})" if detail.get("model_changed") else ""))
    return text, detail


# ── The run ──────────────────────────────────────────────────────────────────
def run(book: str = DEFAULT_BOOK, force: bool = False, dry_run: bool = False):
    from portfolio import candidate_rows

    today = date.today()
    conn = _conn()
    log = []
    try:
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '120s'")
            b = _get_book(cur, book)
            R = b["rules"]
            cost = R["cost_per_side_pct"]
            src = _rule(R, "fill_prices")
            cash = float(b["cash"])

            # 0. Bonuses and splits (every book: accounting, not a rule)
            suspicious = adjust_corporate_actions(cur, book, today, log)

            # 1. Fill pending orders at the next bar after the order date
            cur.execute("""SELECT id, ticker, status, order_date, reserved, qty,
                                  exit_order_date, entry_price
                           FROM paper_positions
                           WHERE book=%s AND status IN ('pending_buy','pending_sell')""",
                        (book,))
            for pid, tkr, st, odate, reserved, qty, xdate, eprice in cur.fetchall():
                short = tkr.replace(".NS", "")
                if st == "pending_buy":
                    bar = _next_bar(cur, tkr, odate, src)
                    if not bar:
                        if (today - odate).days > MAX_FILL_WAIT_DAYS:
                            cash += reserved
                            cur.execute("""UPDATE paper_positions SET status='cancelled',
                                           exit_reason='no price after order'
                                           WHERE id=%s""", (pid,))
                            log.append(f"✖ {short}: buy cancelled, no price after order")
                        continue
                    q, back = fill_buy(reserved, bar[1], cost)
                    if q == 0:
                        cash += reserved
                        cur.execute("""UPDATE paper_positions SET status='cancelled',
                                       exit_reason='one share costs more than the slot'
                                       WHERE id=%s""", (pid,))
                        log.append(f"✖ {short}: one share exceeds the slot size")
                        continue
                    cash += back
                    cur.execute("""UPDATE paper_positions SET status='open',
                                   entry_date=%s, entry_price=%s, qty=%s
                                   WHERE id=%s""", (bar[0], bar[1], q, pid))
                    log.append(f"✅ Bought {q} {short} @ ₹{bar[1]:,.2f} ({bar[0]})")
                else:
                    bar = _next_bar(cur, tkr, xdate, src)
                    if not bar:
                        if (today - xdate).days <= MAX_FILL_WAIT_DAYS:
                            continue
                        bar = _last_price(cur, tkr, src)     # stale: exit at last
                        if not bar:
                            continue
                    proceeds = fill_sell(qty, bar[1], cost)
                    cash += proceeds
                    cur.execute("""UPDATE paper_positions SET status='closed',
                                   exit_date=%s, exit_price=%s WHERE id=%s""",
                                (bar[0], bar[1], pid))
                    pnl = (bar[1] / eprice - 1) * 100 if eprice else 0
                    log.append(f"💱 Sold {qty} {short} @ ₹{bar[1]:,.2f} "
                               f"({pnl:+.1f}% vs entry)")

            # 2. Mark to market
            cur.execute("""SELECT id, ticker, status, reserved, qty, entry_price, entry_detail
                           FROM paper_positions
                           WHERE book=%s AND status IN
                             ('pending_buy','open','pending_sell')""", (book,))
            live = cur.fetchall()
            invested = 0.0
            marks = {}
            for pid, tkr, st, reserved, qty, eprice, _ed in live:
                if st == "pending_buy":
                    invested += reserved or 0
                    continue
                lp = _last_price(cur, tkr, src)
                if lp:
                    marks[pid] = lp[1]
                    invested += qty * lp[1]
            nav = cash + invested
            # Dated by run day so the history is monotonic; the prices inside
            # it are the latest stored bars.
            cur.execute("""INSERT INTO paper_nav (book, date, nav, cash, invested)
                           VALUES (%s,%s,%s,%s,%s)
                           ON CONFLICT (book, date) DO UPDATE SET
                             nav=EXCLUDED.nav, cash=EXCLUDED.cash,
                             invested=EXCLUDED.invested""",
                        (book, today, nav, cash, invested))

            held_back = set()

            def _stop_reason(pid, eprice):
                px = marks.get(pid)
                if not (px and eprice) or (px / eprice - 1) * 100 > R["stop_loss_pct"]:
                    return None
                if pid in suspicious:
                    if pid not in held_back:
                        held_back.add(pid)
                        log.append(f"⏸ stop not applied to position {pid}: possible "
                                   f"unrecorded split or bonus")
                    return None
                return (f"down {(px / eprice - 1) * 100:.0f}% from entry - stop rule "
                        f"({R['stop_loss_pct']}%)")

            def _sell(pid, short, reason, detail):
                cur.execute("""UPDATE paper_positions SET status='pending_sell',
                               exit_order_date=%s, exit_reason=%s, exit_detail=%s
                               WHERE id=%s""", (today, reason, json.dumps(detail, default=str), pid))
                log.append(f"🔻 Sell order {short}: {reason}")

            # 3a. Stop check on every run (new books)
            exiting = set()
            if _rule(R, "stop_check") == "every_run":
                for pid, tkr, st, reserved, qty, eprice, _ed in live:
                    if st != "open":
                        continue
                    reason = _stop_reason(pid, eprice)
                    if reason:
                        exiting.add(pid)
                        _sell(pid, tkr.replace(".NS", ""), reason,
                              {"tests_failed": ["stop loss"], "price": marks.get(pid)})

            # 3. Rebalance, if due
            due = (force or b["last_rebalance"] is None or
                   (today - b["last_rebalance"]).days >= R["rebalance_days"])
            if not due:
                nxt = b["last_rebalance"] + timedelta(days=R["rebalance_days"])
                log.append(f"Next rebalance due {nxt}.")
            else:
                kw = dict(exclude=(), min_quality=R["min_quality"],
                          min_dcf_upside=R["min_dcf_upside"],
                          # books created before this rule existed keep the
                          # behaviour they were frozen with
                          require_dcf=_rule(R, "require_dcf"))
                keep = candidate_rows(cur, R["market"], limit=R["keep_if_in_top"], **kw)
                keep_set = {c["ticker"] for c in keep}
                # wider list, only to say where a dropped name now ranks
                ranked = candidate_rows(cur, R["market"], limit=500, **kw)
                rank_of = {c["ticker"]: i + 1 for i, c in enumerate(ranked)}

                # Exits
                for pid, tkr, st, reserved, qty, eprice, edet in live:
                    if st != "open" or pid in exiting:
                        continue
                    short = tkr.replace(".NS", "")
                    edet = edet if isinstance(edet, dict) else (json.loads(edet) if edet else {})
                    reason = _stop_reason(pid, eprice)
                    detail = {"tests_failed": ["stop loss"], "price": marks.get(pid)} if reason else None
                    if not reason and tkr not in keep_set:
                        reason, detail = why_not_kept(cur, tkr, R, rank_of, edet)
                    if reason:
                        exiting.add(pid)
                        _sell(pid, short, reason, detail)

                # Entries
                held = {tkr for pid, tkr, st, *_ in live
                        if pid not in exiting and st in ('open', 'pending_buy')}
                slots = R["positions"] - len(held)
                slot_size = nav / R["positions"]
                model = b.get("model_at_start")
                if slots > 0:
                    for c in keep[:R["positions"] + len(held)]:
                        if slots <= 0 or c["ticker"] in held:
                            continue
                        amount = min(slot_size, cash)
                        if amount < slot_size * 0.5:
                            log.append("Cash below half a slot - waiting for "
                                       "sales to settle before buying more.")
                            break
                        cash -= amount
                        dcf = (f"DCF {c['dcf_upside']:+.0f}%"
                               if c["dcf_upside"] is not None else "no DCF")
                        ed = entry_detail(cur, c, model)
                        reason = (f"score {c['composite']:.0f}; "
                                  f"{', '.join(c['reasons'])}; {dcf}"
                                  + (f" (DCF build {ed['dcf_build']})" if ed["dcf_build"] else ""))
                        cur.execute("""INSERT INTO paper_positions
                                       (book, ticker, status, order_date,
                                        reserved, entry_reason, entry_detail)
                                       VALUES (%s,%s,'pending_buy',%s,%s,%s,%s)""",
                                    (book, c["ticker"], today, amount, reason,
                                     json.dumps(ed, default=str)))
                        held.add(c["ticker"])
                        slots -= 1
                        log.append(f"🔺 Buy order {c['ticker'].replace('.NS','')} "
                                   f"₹{amount:,.0f} - {reason}")
                if not keep:
                    log.append("Shortlist is empty - nothing qualifies, so the "
                               "book holds cash. That is a valid position.")
                cur.execute("UPDATE paper_books SET last_rebalance=%s WHERE book=%s",
                            (today, book))

            cur.execute("UPDATE paper_books SET cash=%s WHERE book=%s",
                        (cash, book))

        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    finally:
        conn.close()

    print(f"\nPaper book '{book}'  ·  NAV ₹{nav:,.0f}  ·  cash ₹{cash:,.0f}")
    for line in log:
        print("  " + line)
    if dry_run:
        print("\n(dry run - nothing written)")
    return log


def all_books():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT book FROM paper_books ORDER BY start_date, book")
            return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


# ── Reporting ────────────────────────────────────────────────────────────────
def _benchmark(cur, market, start, end):
    """Equal-weight index of the universe from `start` to `end`, from the mean
    of per-stock returns - never from the change in an average price."""
    df = _universe_prices(cur, market, start, end)
    return equal_weight_return(df, start) if df is not None else None


def _universe_prices(cur, market, start, end):
    import pandas as pd
    cur.execute("""SELECT ticker, date, price FROM stock_signatures
                   WHERE market=%s AND date >= %s AND date <= %s AND price > 0""",
                (market, start - timedelta(days=14), end))
    rows = cur.fetchall()
    if not rows:
        return None
    return pd.DataFrame(rows, columns=["ticker", "date", "price"])


def equal_weight_return(df, start):
    """Pure function. df has ticker/date/price. The base is the last bar on
    or before `start` - the price the market stood at when the book began."""
    wide = df.pivot_table(index="date", columns="ticker", values="price",
                          aggfunc="last").sort_index()
    if wide.empty:
        return None
    before = [d for d in wide.index if d <= start]
    base = before[-1] if before else wide.index[0]
    wide = wide[wide.index >= base]
    if len(wide) < 2:
        return 0.0
    eq = wide.pct_change().mean(axis=1, skipna=True).fillna(0.0)
    idx = (1 + eq).cumprod()
    return float(idx.iloc[-1] / idx.iloc[0] - 1)


def equal_weight_index(df):
    """Pure function. {date: index level} of the equal-weight index, from the
    mean of per-stock weekly returns."""
    wide = df.pivot_table(index="date", columns="ticker", values="price",
                          aggfunc="last").sort_index()
    if wide.empty:
        return {}
    eq = wide.pct_change().mean(axis=1, skipna=True).fillna(0.0)
    idx = (1 + eq).cumprod()
    return {d: float(v) for d, v in idx.items()}


def _level_on(index, d):
    """Index level on the last bar on or before d (None before the first)."""
    best = None
    for k in sorted(index):
        if k <= d:
            best = index[k]
        else:
            break
    return best


def picks_vs_market(trades, index, cost_pct):
    """Pure function. Each trade's return after costs next to the
    equal-weight market over the same dates; trades are dicts with
    entry_date, exit_date (or the mark date), entry_price, exit_price.
    Returns (rows, summary). This scores the stock picks themselves: cash
    the book held does not dilute it."""
    rows = []
    for t in trades:
        r = trade_return(t["entry_price"], t["exit_price"], cost_pct)
        a, b = _level_on(index, t["entry_date"]), _level_on(index, t["exit_date"])
        m = (b / a - 1) if (a and b) else None
        rows.append(dict(t, return_pct=round(r * 100, 2) if r is not None else None,
                         market_pct=round(m * 100, 2) if m is not None else None,
                         excess_pct=round((r - m) * 100, 2) if (r is not None and m is not None) else None))
    scored = [x for x in rows if x["excess_pct"] is not None]
    if not scored:
        return rows, None
    n = len(scored)
    beat = sum(1 for x in scored if x["excess_pct"] > 0)
    return rows, {"trades": n,
                  "avg_return_pct": round(sum(x["return_pct"] for x in scored) / n, 2),
                  "avg_market_pct": round(sum(x["market_pct"] for x in scored) / n, 2),
                  "avg_excess_pct": round(sum(x["excess_pct"] for x in scored) / n, 2),
                  "beat_market": beat}


def _model_changes(cur, market, start, end):
    """[(first date, DCF build)] of the DCF signals recorded from `start` to
    `end`: more than one entry means the valuation model changed while the
    book was running."""
    cur.execute("""SELECT detail->>'dcf_build', MIN(signal_date) FROM signal_journal
                   WHERE source='dcf' AND market=%s AND signal_date >= %s
                     AND signal_date <= %s AND detail->>'dcf_build' IS NOT NULL
                   GROUP BY 1""", (market, start - timedelta(days=DCF_MAX_AGE_DAYS), end))
    first = {}
    for b, d in cur.fetchall():
        s = _short_build(b)
        if s and (s not in first or d < first[s]):
            first[s] = d
    return sorted(((d, s) for s, d in first.items()), key=lambda x: (x[0], x[1]))


def report_data(book: str = DEFAULT_BOOK):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            b = _get_book(cur, book, create=False)
            if not b:
                return {"error": f"No paper book called '{book}'. "
                                 "Run `python paper_portfolio.py run` to start one."}
            R = b["rules"]
            src = _rule(R, "fill_prices")
            cost = R["cost_per_side_pct"]
            cur.execute("""SELECT date, nav, cash FROM paper_nav WHERE book=%s
                           ORDER BY date""", (book,))
            nav_rows = cur.fetchall()
            navs = [(d, n) for d, n, _c in nav_rows]
            cur.execute("""SELECT ticker, status, entry_date, entry_price, qty,
                                  exit_date, exit_price, entry_reason, exit_reason,
                                  reserved, order_date
                           FROM paper_positions WHERE book=%s
                           ORDER BY COALESCE(entry_date, order_date)""", (book,))
            pos = cur.fetchall()

            open_rows, closed, for_picks = [], [], []
            for (tkr, st, ed, ep, q, xd, xp, er, xr, res, od) in pos:
                if st in ("open", "pending_sell"):
                    lp = _last_price(cur, tkr, src)
                    px = lp[1] if lp else ep
                    open_rows.append({
                        "ticker": tkr, "status": st, "qty": q,
                        "entry_date": str(ed), "entry_price": ep, "price": px,
                        "pnl_pct": round((px / ep - 1) * 100, 1) if ep else None,
                        "value": round(q * px), "why_bought": er,
                        "exit_reason": xr if st == "pending_sell" else None})
                    if ep and lp:
                        for_picks.append({"ticker": tkr, "entry_date": ed, "exit_date": lp[0],
                                          "entry_price": ep, "exit_price": px, "open": True})
                elif st == "pending_buy":
                    open_rows.append({
                        "ticker": tkr, "status": st, "reserved": round(res),
                        "order_date": str(od), "why_bought": er})
                elif st == "closed" and ep and xp:
                    closed.append({
                        "ticker": tkr, "entry_date": str(ed), "exit_date": str(xd),
                        "return_pct": round((xp / ep - 1) * 100, 1),
                        "why_sold": xr})
                    for_picks.append({"ticker": tkr, "entry_date": ed, "exit_date": xd,
                                      "entry_price": ep, "exit_price": xp, "open": False})

            start_cap = float(R["start_capital"])
            nav_now = navs[-1][1] if navs else start_cap
            ret = nav_now / start_cap - 1
            first_nav_date = navs[0][0] if navs else b["start_date"]
            last_nav_date = navs[-1][0] if navs else date.today()
            df = _universe_prices(cur, R["market"], first_nav_date, last_nav_date)
            bench = equal_weight_return(df, first_nav_date) if df is not None else None
            first_trade = min((t["entry_date"] for t in for_picks), default=first_nav_date)
            df_p = _universe_prices(cur, R["market"], first_trade, date.today())
            index = equal_weight_index(df_p) if df_p is not None else {}
            pick_rows, picks = picks_vs_market(for_picks, index, cost)
            models = _model_changes(cur, R["market"], b["start_date"], date.today())
    finally:
        conn.close()

    cash_now = float(b["cash"])
    cash_share = round(cash_now / nav_now * 100, 1) if nav_now else None
    shares = [c / n for _d, n, c in nav_rows if n]
    avg_cash = round(sum(shares) / len(shares) * 100, 1) if shares else None

    days = (date.today() - b["start_date"]).days
    wins = [c for c in closed if c["return_pct"] > 0]
    if days < 90:
        verdict = (f"Running {days} days. Too early to judge - a quarter is the "
                   "minimum, and a year is what it takes to mean something.")
    elif bench is None:
        verdict = "No benchmark available for the period."
    else:
        ex = (ret - bench) * 100
        verdict = (f"After {days} days the book is "
                   f"{'AHEAD of' if ex > 0 else 'BEHIND'} the market by "
                   f"{abs(ex):.1f} points, after costs.")
    model_note = None
    if len(models) > 1:
        model_note = ("Valuation model changed during the run: " +
                      ", ".join(f"{s} from {d}" for d, s in models) +
                      ". Trades bought and sold on different models do not test one "
                      "strategy.")

    return {
        "book": book, "paper_build": PAPER_BUILD, "rules": R,
        "rules_in_force": {k: _rule(R, k) for k in ("fill_prices", "stop_check", "require_dcf")},
        "start_date": str(b["start_date"]), "days_running": days,
        "model_at_start": b.get("model_at_start"),
        "models_during_run": [{"from": str(d), "dcf_build": s} for d, s in models],
        "model_note": model_note,
        "start_capital": start_cap, "nav": round(nav_now),
        "cash": round(cash_now), "cash_share_pct": cash_share,
        "avg_cash_share_pct": avg_cash,
        "return_pct": round(ret * 100, 2),
        "benchmark_return_pct": round(bench * 100, 2) if bench is not None else None,
        "excess_pct": round((ret - bench) * 100, 2) if bench is not None else None,
        "picks_vs_market": picks,
        "picks": [dict(p, entry_date=str(p["entry_date"]), exit_date=str(p["exit_date"]))
                  for p in pick_rows],
        "max_drawdown_pct": round(max_drawdown([n for _, n in navs]) * 100, 2),
        "closed_trades": len(closed),
        "win_rate_pct": round(len(wins) / len(closed) * 100) if closed else None,
        "avg_win_pct": round(sum(c["return_pct"] for c in wins) / len(wins), 1) if wins else None,
        "avg_loss_pct": (round(sum(c["return_pct"] for c in closed if c["return_pct"] <= 0)
                               / max(1, len(closed) - len(wins)), 1)
                         if len(closed) > len(wins) else None),
        "positions": open_rows,
        "recent_closed": closed[-10:],
        "nav_history": [{"date": str(d), "nav": round(v)} for d, v in navs],
        "verdict": verdict,
        "how_it_stays_honest": [
            "Buys exactly the shortlist shown in your digest.",
            ("Orders fill at the next trading day's close after the order"
             if src == "daily" else
             "Orders fill at the next weekly price after the order")
            + " - never at a price recorded before the signal existed.",
            f"{R['cost_per_side_pct']}% charged on every buy and every sell.",
            "Rules are frozen when the book starts; changing them means a new book.",
            "Compared with an equal-weight index of the same universe, same dates; "
            "each trade is also scored against the market over its own dates.",
            "Every trade records the DCF build it was bought and sold on.",
        ],
    }


def digest_line(book: str = DEFAULT_BOOK):
    """One line for the phone digest."""
    try:
        d = report_data(book)
    except Exception:
        return None
    if d.get("error"):
        return None
    bench = (f" vs market {d['benchmark_return_pct']:+.1f}%"
             if d["benchmark_return_pct"] is not None else "")
    n_open = sum(1 for p in d["positions"] if p["status"] == "open")
    return (f"🧪 *Paper book* ₹{d['nav']:,} ({d['return_pct']:+.1f}%{bench}, "
            f"after costs) · {n_open} open · day {d['days_running']}")


def print_report(book: str = DEFAULT_BOOK):
    d = report_data(book)
    if d.get("error"):
        print(d["error"])
        return
    print(f"\n{'='*66}\nPAPER BOOK: {d['book']}   (started {d['start_date']}, "
          f"day {d['days_running']})\n{'='*66}")
    rf = d["rules_in_force"]
    print(f"Rules          fills on {rf['fill_prices']} prices; stop checked "
          f"{'every run' if rf['stop_check'] == 'every_run' else 'at the weekly rebalance'}"
          f"; model at start {d['model_at_start'] or 'not recorded'}")
    print(f"NAV            ₹{d['nav']:,}   (start ₹{d['start_capital']:,.0f})")
    print(f"Return         {d['return_pct']:+.2f}%   after costs")
    if d["benchmark_return_pct"] is not None:
        print(f"Market (EW)    {d['benchmark_return_pct']:+.2f}%")
        print(f"Excess         {d['excess_pct']:+.2f} points")
    print(f"Cash           {d['cash_share_pct']}% of NAV now; {d['avg_cash_share_pct']}% "
          f"on average over the run")
    p = d["picks_vs_market"]
    if p:
        print(f"Stock picks    {p['trades']} trades: average {p['avg_return_pct']:+.2f}% after "
              f"costs vs market {p['avg_market_pct']:+.2f}% over the same dates "
              f"({p['avg_excess_pct']:+.2f} points); beat the market in {p['beat_market']}")
    print(f"Max drawdown   {d['max_drawdown_pct']:.2f}%")
    if d["closed_trades"]:
        def _pct(v):
            return "-" if v is None else f"{v}%"
        print(f"Closed trades  {d['closed_trades']}  ·  win rate "
              f"{_pct(d['win_rate_pct'])}  ·  avg win {_pct(d['avg_win_pct'])}  ·  "
              f"avg loss {_pct(d['avg_loss_pct'])}")
    if d["model_note"]:
        print(f"\n⚠ {d['model_note']}")
    print(f"\n{d['verdict']}\n")
    print("Positions:")
    for p in d["positions"]:
        t = p["ticker"].replace(".NS", "")
        if p["status"] == "pending_buy":
            print(f"  ⏳ {t:<12} buy order ₹{p['reserved']:,} placed "
                  f"{p['order_date']} (fills at next price)")
        else:
            flag = "  → selling" if p["status"] == "pending_sell" else ""
            print(f"  {'🟢' if (p['pnl_pct'] or 0) >= 0 else '🔴'} {t:<12}"
                  f"{p['qty']:>6} @ ₹{p['entry_price']:,.1f} → ₹{p['price']:,.1f}"
                  f"  {p['pnl_pct']:+.1f}%{flag}")


def reset_book(book: str):
    """Delete a book that has NOT STARTED - no order has filled yet.

    Once anything has filled, the book has a record, and a record is not
    deleted because it looks bad; that is the whole point of paper trading.
    To change the rules of a running book, start a new one alongside it."""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if not _get_book(cur, book, create=False):
                print(f"No book called '{book}'.")
                return False
            cur.execute("""SELECT COUNT(*) FROM paper_positions
                           WHERE book=%s AND entry_date IS NOT NULL""", (book,))
            filled = cur.fetchone()[0]
            if filled:
                print(f"Refused: '{book}' already has {filled} filled trade(s). "
                      f"Its record stays. Start a new book with "
                      f"`python paper_portfolio.py new-book NAME` instead.")
                return False
            cur.execute("DELETE FROM paper_positions WHERE book=%s", (book,))
            cur.execute("DELETE FROM paper_nav WHERE book=%s", (book,))
            cur.execute("DELETE FROM paper_books WHERE book=%s", (book,))
        conn.commit()
    finally:
        conn.close()
    print(f"Book '{book}' reset (it had no fills). The next `run` starts it "
          f"fresh with the current default rules.")
    return True


def print_trades(book: str = DEFAULT_BOOK):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT ticker, status, order_date, entry_date,
                                  entry_price, qty, exit_date, exit_price,
                                  entry_reason, exit_reason, entry_detail,
                                  exit_detail, adjustments
                           FROM paper_positions WHERE book=%s ORDER BY id""",
                        (book,))
            rows = cur.fetchall()
    finally:
        conn.close()

    def _j(v):
        return v if isinstance(v, (dict, list)) else (json.loads(v) if v else None)
    for (t, st, od, ed, ep, q, xd, xp, er, xr, edet, xdet, adj) in rows:
        t = t.replace(".NS", "")
        line = f"{od}  {st:<12} {t:<12}"
        if ep:
            line += f" in {ed} @ {ep:,.1f}"
        if xp:
            line += f"  out {xd} @ {xp:,.1f}  ({(xp/ep-1)*100:+.1f}%)"
        print(line)
        if er:
            print(f"      why in : {er}")
        if xr:
            print(f"      why out: {xr}")
        xdet = _j(xdet)
        if xdet and xdet.get("dcf_build"):
            up = xdet.get("dcf_upside")
            print(f"      at exit: DCF {'' if up is None else f'{up:+.0f}% '}"
                  f"(build {xdet['dcf_build']}, {xdet.get('dcf_date')}), quality "
                  f"{xdet.get('quality')}, rank {xdet.get('rank')}")
        for a in _j(adj) or []:
            print(f"      {'adjusted' if a.get('applied') else 'NOT adjusted'}: {a.get('kind')} "
                  f"{a.get('event_date')}"
                  + (f" x{a['factor']:g}, {a['qty_before']} -> {a['qty_after']} shares"
                     if a.get("applied") else f" ({a.get('why')})"))


if __name__ == "__main__":
    a = sys.argv
    cmd = a[1] if len(a) > 1 else "report"
    book = a[a.index("--book") + 1] if "--book" in a else DEFAULT_BOOK
    if cmd == "init":
        init_tables()
    elif cmd == "run":
        init_tables()
        books = all_books() if "--all" in a else [book]
        for bk in books or [book]:
            run(bk, force="--force" in a, dry_run="--dry-run" in a)
    elif cmd == "report":
        print_report(book)
    elif cmd == "trades":
        print_trades(book)
    elif cmd == "reset":
        reset_book(a[2] if len(a) > 2 and not a[2].startswith("--") else book)
    elif cmd == "new-book":
        if len(a) < 3:
            print("Usage: python paper_portfolio.py new-book NAME")
        else:
            init_tables()
            conn = _conn()
            try:
                with conn.cursor() as cur:
                    if _get_book(cur, a[2], create=False):
                        print(f"Book '{a[2]}' already exists - its rules are "
                              "frozen. Pick a new name.")
                    else:
                        _get_book(cur, a[2], create=True)
                conn.commit()
            finally:
                conn.close()
    else:
        print(__doc__)
