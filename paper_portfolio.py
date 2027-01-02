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

  3. Costs are charged. Books from 2026-12-31b on pay itemised Indian costs
     (Yllod, 31 Dec 2026): zero brokerage on delivery; STT 0.1% each side;
     stamp duty 0.015% on buys; NSE transaction charge 0.00297%, SEBI fee
     Rs 10 per crore and IPFT Rs 10 per crore each side; GST 18% on those
     fees; DP charge Rs 15.34 per stock sold; slippage 0.10% each side.
     The rates are frozen with the book. Older books keep their flat
     0.25% per side.

  3b. Dividends are cash (Yllod, 31 Dec 2026): shares held before the
     ex-date earn the dividend on the ex-date, from the corporate-actions
     calendar, in every book (accounting, like bonuses). Gross, before tax,
     the way the Nifty 50 TRI counts them.

  4. Rules are frozen per book. The rules are stored with the book when it
     starts. Change them and you must start a NEW book under a new name -
     the old one keeps its record. Tweaking rules on a running book until it
     looks good is how every paper trader convinces themselves.

  5. Scored against the market: the Nifty 50 Total Return Index (dividends
     reinvested) over the same dates when it is stored (tri-update), and an
     equal-weight index of the same universe, built from the mean of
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
    python paper_portfolio.py tri-update          # store Nifty 50 TRI closes (niftyindices.com),
                                                  # and the approximate TRI from NSE's daily index file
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

PAPER_BUILD = ("2027-01-03b (approximate Nifty 50 TRI from NSE's daily index file when the official TRI is not stored: closing value x (1 + dividend yield x days / 365), stored as NIFTY 50 TRI_APPROX and labelled approximate in the report (Yllod, 2 Jan 2027); 2027-01-03a: a held stock whose latest DCF is Not Rated fails the DCF test as not rated, as on the shortlist; 2027-01-02b: a stock above the upside limit with a current genuine review in dcf_review.csv passes, as on the digest; 2027-01-02a: new books leave out DCF upside above +100%; 2026-12-31c (Nifty 50 TRI answer read when single-quoted, and quoted in the log when unreadable; 2026-12-31b: new books charge itemised Indian costs: zero "
               "brokerage on delivery, STT, stamp duty, exchange, SEBI and IPFT fees, "
               "GST, DP charge per sale, slippage; dividends credited on the ex-date "
               "in every book; time-weighted return, XIRR of the money in trades and "
               "the Nifty 50 TRI in the report; "
               "2026-12-31a: DCF build, upside and the exact failed test recorded "
               "on every trade; model changes shown in the report; new books fill "
               "at the next daily close and check the stop every run; positions "
               "adjusted for bonuses and splits; invested-part and per-trade "
               "excess reported; --all runs every book; UTF-8 output)")

DEFAULT_BOOK = "shortlist-v1"

# Itemised Indian costs for equity delivery on NSE (31 Dec 2026). Sources:
# NSE / broker charge sheets (STT 0.1% buy and sell; stamp duty 0.015% buy;
# NSE transaction 0.00297%; SEBI Rs 10/crore; IPFT Rs 10/crore; GST 18% on
# brokerage + exchange + SEBI fees); DP charge Rs 15.34 per stock per sale
# day (CDSL + broker, GST included); brokerage 0 on delivery (Yllod's
# choice); slippage 0.10% per side is an assumption. Percentages are of
# trade value; rupee amounts are per order or per sale.
INDIA_DELIVERY_COSTS = {
    "brokerage_pct": 0.0, "brokerage_per_order": 0.0,
    "stt_pct": 0.1, "stamp_buy_pct": 0.015, "exchange_pct": 0.00297,
    "sebi_pct": 0.0001, "ipft_pct": 0.0001, "gst_pct": 18.0,
    "dp_per_sale": 15.34, "slippage_pct": 0.10,
}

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
    "cost_per_side_pct": 0.25,        # flat rate; books with "costs" below use the itemised costs
    "costs":             INDIA_DELIVERY_COSTS,
    "min_quality":       65,
    "min_dcf_upside":    0.0,
    # 2 Jan 2027 (Yllod): DCF upside above +100% is left out until reviewed
    # (journal: that bucket beat the market 22% of the time, 121 signals)
    "max_dcf_upside":    100.0,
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
LEGACY_RULES = {"fill_prices": "weekly", "stop_check": "rebalance", "require_dcf": False,
                "max_dcf_upside": None}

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
                -- 31 Dec 2026: Nifty 50 Total Return Index closes (benchmark)
                CREATE TABLE IF NOT EXISTS index_tri (
                    index_name TEXT NOT NULL,
                    date       DATE NOT NULL,
                    tri        DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (index_name, date)
                );
                -- 2 Jan 2027: NSE daily index file (closing value, dividend
                -- yield), the inputs of the approximate TRI
                CREATE TABLE IF NOT EXISTS index_daily (
                    index_name TEXT NOT NULL,
                    date       DATE NOT NULL,
                    close      DOUBLE PRECISION NOT NULL,
                    div_yield  DOUBLE PRECISION,
                    PRIMARY KEY (index_name, date)
                );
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
def cost_spec(R):
    """The book's cost rule: the itemised dict (books from 2026-12-31b) or
    the flat percentage per side (older books)."""
    c = R.get("costs")
    return c if isinstance(c, dict) else float(R["cost_per_side_pct"])


def _var_rate(spec, side):
    """Costs that scale with trade value, as a fraction, for 'buy' or 'sell'."""
    if not isinstance(spec, dict):
        return spec / 100
    fees = spec["exchange_pct"] + spec["sebi_pct"] + spec["ipft_pct"]
    gst = spec["gst_pct"] / 100
    pct = (spec["slippage_pct"] + spec["stt_pct"] + spec["brokerage_pct"] * (1 + gst)
           + spec["exchange_pct"] * (1 + gst) + spec["sebi_pct"] * (1 + gst) + spec["ipft_pct"])
    if side == "buy":
        pct += spec["stamp_buy_pct"]
    return pct / 100


def _fixed(spec, side):
    """Rupee costs per order: brokerage per order (+GST); DP charge per sale."""
    if not isinstance(spec, dict):
        return 0.0
    f = spec["brokerage_per_order"] * (1 + spec["gst_pct"] / 100)
    return f + (spec["dp_per_sale"] if side == "sell" else 0.0)


def trade_costs(side, qty, price, spec):
    """Rupees paid on one order (slippage included), for the trade record."""
    v = qty * price
    return v * _var_rate(spec, side) + (_fixed(spec, side) if qty else 0.0)


def fill_buy(reserved, price, cost_pct):
    """Integer shares - Indian cash equities do not trade in fractions.
    cost_pct is the flat % per side (older books) or the itemised dict.
    Returns (qty, cash_returned)."""
    per_share = price * (1 + _var_rate(cost_pct, "buy"))
    fixed = _fixed(cost_pct, "buy")
    qty = int(math.floor((reserved - fixed) / per_share)) if per_share > 0 and reserved > fixed else 0
    spent = qty * per_share + (fixed if qty else 0.0)
    return qty, reserved - spent


def fill_sell(qty, price, cost_pct):
    return qty * price * (1 - _var_rate(cost_pct, "sell")) - (_fixed(cost_pct, "sell") if qty else 0.0)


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


def trade_return(entry, exit_, cost_pct, qty=None, dividends=0.0):
    """Return of one round trip after costs on both sides (and dividends
    received, in rupees, when qty is given)."""
    if not entry or not exit_:
        return None
    if qty:
        paid = qty * entry * (1 + _var_rate(cost_pct, "buy")) + _fixed(cost_pct, "buy")
        got = fill_sell(qty, exit_, cost_pct) + (dividends or 0.0)
        return got / paid - 1 if paid else None
    return (exit_ * (1 - _var_rate(cost_pct, "sell"))) / (entry * (1 + _var_rate(cost_pct, "buy"))) - 1


def dividend_per_share(title):
    """Rupees per share from an NSE dividend subject, all parts added:
      "Dividend - Rs 11 Per Share"                              -> 11.0
      "Final Dividend - Rs 2.50 Per Share"                      -> 2.5
      "Interim Dividend - Re 0.50 Per Share"                    -> 0.5
      "Special Dividend - Rs 20 Per Share And Final Dividend - Rs 10 Per Share" -> 30.0
      "Bonus 1:1 And Dividend - Rs 2 Per Share"                 -> 2.0
    Only the parts that say "dividend" are read, so the face values in
    "Face Value Split - From Rs 10/- Per Share To Rs 2/- Per Share" never count.
    None when no amount per share can be read."""
    t = (title or "").lower().replace(",", "")
    vals = []
    for part in re.split(r"\band\b|;|/(?!-)", t):
        if "dividend" not in part:
            continue
        m = re.search(r"(?:rs\.?|re\.?|₹|inr)\s*(\d+(?:\.\d+)?)\s*(?:/-)?\s*(?:per|/)\s*(?:equity\s*)?share", part)
        if m:
            vals.append(float(m.group(1)))
    return sum(vals) if vals and sum(vals) > 0 else None


def xirr(flows, guess=0.1):
    """Annualised internal rate of return of dated cash flows [(date, amount)]
    (money put in negative, money taken out positive). None if it cannot be
    solved (no sign change, or under 30 days)."""
    flows = [(d, a) for d, a in flows if a]
    if len(flows) < 2 or not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    d0 = min(d for d, _ in flows)
    if (max(d for d, _ in flows) - d0).days < 30:
        return None
    def npv(r):
        return sum(a / (1 + r) ** ((d - d0).days / 365.0) for d, a in flows)
    lo, hi = -0.99, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-7:
            break
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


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
        done = {a.get("event_date") for a in adj if a.get("kind") in ("bonus", "split")}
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


# ── Dividends (31 Dec 2026, Yllod: on the ex-date, every book) ───────────────
def _qty_on(qty_now, adj, day):
    """Shares entitled to a dividend with ex-date `day`: today's quantity with
    bonuses/splits on or after that day undone (bonus shares are allotted after
    the record date, so a bonus on the same ex-date does not get the dividend)."""
    q = qty_now
    for a in sorted((a for a in adj if a.get("kind") in ("bonus", "split") and a.get("applied")),
                    key=lambda a: a["event_date"], reverse=True):
        if a["event_date"] >= str(day):
            q = a.get("qty_before", q)
    return q


def credit_dividends(cur, book, today, log):
    """Cash for every ex-dividend date a position was held through: bought
    before the ex-date, still held on it (a sale on or after the ex-date
    keeps the dividend). Each (position, ex-date) is credited once and
    recorded in `adjustments`; dividends whose amount cannot be read are
    logged, not guessed. Returns the rupees credited this run."""
    cur.execute("SELECT to_regclass('event_calendar') IS NOT NULL")
    if not cur.fetchone()[0]:
        return 0.0
    cur.execute("""SELECT id, ticker, entry_date, qty, exit_date, adjustments
                   FROM paper_positions
                   WHERE book=%s AND entry_date IS NOT NULL AND qty > 0
                     AND status IN ('open','pending_sell','closed')""", (book,))
    total = 0.0
    for pid, tkr, ed, qty, xd, adj in cur.fetchall():
        adj = adj if isinstance(adj, list) else (json.loads(adj) if adj else [])
        done = {a.get("event_date") for a in adj if a.get("kind") == "dividend"}
        last = min(xd, today) if xd else today
        cur.execute("""SELECT event_date, title FROM event_calendar
                       WHERE ticker=%s
                         AND (kind='ex_dividend' OR (kind IN ('bonus','split','rights','buyback')
                                                     AND title ILIKE '%%dividend%%'))
                         AND event_date > %s AND event_date <= %s
                       ORDER BY event_date""", (tkr, ed, last))
        changed = False
        for evd, title in cur.fetchall():
            if str(evd) in done:
                continue
            short = tkr.replace(".NS", "")
            dps = dividend_per_share(title)
            if not dps:
                adj.append({"event_date": str(evd), "kind": "dividend", "title": title,
                            "applied": False, "why": "amount per share could not be read"})
                log.append(f"⚠ {short}: dividend on {evd} ('{title}'): amount not read, "
                           f"not credited; check it by hand")
                changed = True
                continue
            q = _qty_on(qty, adj, evd)
            amt = round(q * dps, 2)
            adj.append({"event_date": str(evd), "kind": "dividend", "title": title,
                        "dps": dps, "qty": q, "amount": amt, "credited_on": str(today),
                        "applied": True})
            total += amt
            changed = True
            log.append(f"💰 {short}: dividend ₹{dps:g} x {q} = ₹{amt:,.2f} (ex-date {evd})")
        if changed:
            cur.execute("UPDATE paper_positions SET adjustments=%s WHERE id=%s",
                        (json.dumps(adj), pid))
    return total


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
    elif d[1] is None or d[3] == "Not Rated":
        failed.append(f"DCF not rated ({d[3]})")
    elif d[1] < R["min_dcf_upside"]:
        failed.append(f"DCF upside {d[1]:+.0f}% below the {R['min_dcf_upside']:+.0f}% minimum")
    elif _rule(R, "max_dcf_upside") is not None and d[1] > _rule(R, "max_dcf_upside"):
        # same review file and rule as the shortlist (portfolio.candidate_rows)
        from portfolio import dcf_reviews, review_status
        ok, label = review_status(ticker, d[1], dcf_reviews(warn=False))
        detail["dcf_review"] = label
        if not ok:
            failed.append(f"DCF upside {d[1]:+.0f}% above the {_rule(R, 'max_dcf_upside'):+.0f}% "
                          f"limit ({label})")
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
            cost = cost_spec(R)
            src = _rule(R, "fill_prices")
            cash = float(b["cash"])

            # 0. Bonuses and splits (every book: accounting, not a rule)
            suspicious = adjust_corporate_actions(cur, book, today, log)
            # 0b. Dividends on the ex-date (every book: accounting)
            cash += credit_dividends(cur, book, today, log)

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
                          require_dcf=_rule(R, "require_dcf"),
                          max_dcf_upside=_rule(R, "max_dcf_upside"))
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


# ── Nifty 50 Total Return Index (31 Dec 2026) ────────────────────────────────
TRI_INDEX = "NIFTY 50"
TRI_URL = "https://www.niftyindices.com/Backpage.aspx/getTotalReturnIndexString"
TRI_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Content-Type": "application/json; charset=UTF-8",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Origin": "https://www.niftyindices.com",
    "Referer": "https://www.niftyindices.com/reports/historical-data",
    "X-Requested-With": "XMLHttpRequest",
}


def _tri_decode(raw):
    """niftyindices wraps its rows in a string inside {"d": ...}. The string is
    not always strict JSON (1 Jan 2027: both fetches failed with 'Expecting
    value: line 1 column 2', the mark of single-quoted keys), so a Python-style
    literal is accepted too. Anything else raises with the first characters,
    so the log shows what the site really sent."""
    import ast
    if raw is None:
        return []
    if not isinstance(raw, str):
        return raw
    txt = raw.strip()
    if not txt:
        return []
    try:
        return json.loads(txt)
    except ValueError:
        pass
    try:
        out = ast.literal_eval(txt)
        if isinstance(out, (list, tuple)):
            return list(out)
    except (ValueError, SyntaxError):
        pass
    raise ValueError(f"unreadable TRI answer, starts: {txt[:120]!r}")


def parse_tri_rows(payload):
    """Pure function. niftyindices' answer {"d": "<json list>"} -> [(date, tri)].
    Accepts the date as 'Date' or 'HistoricalDate' ('01 Apr 2026' or
    '01-Apr-2026') and the value as 'TotalReturnsIndex' or 'TRI'."""
    from datetime import datetime
    raw = payload.get("d") if isinstance(payload, dict) else payload
    rows = _tri_decode(raw)
    out = []
    for r in rows:
        ds = (r.get("Date") or r.get("HistoricalDate") or "").strip()
        v = r.get("TotalReturnsIndex") or r.get("TRI") or r.get("TotalReturnIndex")
        d = None
        for fmt in ("%d %b %Y", "%d-%b-%Y", "%d %b %y", "%Y-%m-%d"):
            try:
                d = datetime.strptime(ds, fmt).date()
                break
            except ValueError:
                continue
        try:
            v = float(str(v).replace(",", ""))
        except (TypeError, ValueError):
            v = None
        if d and v and v > 0:
            out.append((d, v))
    return out


def _parse_or_explain(payload):
    rows = parse_tri_rows(payload)
    if not rows:
        raw = payload.get("d") if isinstance(payload, dict) else payload
        try:
            got = _tri_decode(raw)
        except Exception:
            got = []
        if got:
            keys = list(got[0].keys()) if isinstance(got[0], dict) else type(got[0]).__name__
            raise RuntimeError(f"answer had {len(got)} rows but none could be read; "
                               f"first row's fields: {keys}")
    return rows


def _tri_body(text):
    """The HTTP body: JSON ({"d": ...}) normally; reported with its first
    characters when it is not (an HTML page means the site refused us)."""
    try:
        return json.loads(text)
    except ValueError:
        raise ValueError(f"answer is not JSON, starts: {text.strip()[:120]!r}")


def _tri_post(start, end):
    body = {"cinfo": json.dumps({"name": TRI_INDEX, "startDate": f"{start:%d-%b-%Y}",
                                 "endDate": f"{end:%d-%b-%Y}", "indexName": TRI_INDEX})}
    errors = []
    try:
        import httpx
        with httpx.Client(headers=TRI_HEADERS, timeout=60, follow_redirects=True) as c:
            c.get("https://www.niftyindices.com/reports/historical-data")
            r = c.post(TRI_URL, json=body)
            r.raise_for_status()
            return _parse_or_explain(_tri_body(r.text))
    except Exception as e:
        errors.append(f"httpx: {str(e)[:160]}")
    try:
        import cloudscraper                     # optional: Cloudflare challenge
        sc = cloudscraper.create_scraper()
        sc.get("https://www.niftyindices.com/reports/historical-data", headers=TRI_HEADERS)
        r = sc.post(TRI_URL, json=body, headers=TRI_HEADERS, timeout=60)
        r.raise_for_status()
        return _parse_or_explain(_tri_body(r.text))
    except ImportError:
        errors.append("cloudscraper not installed")
    except Exception as e:
        errors.append(f"cloudscraper: {str(e)[:120]}")
    raise RuntimeError("; ".join(errors))


def update_tri():
    """Store Nifty 50 TRI closes from 14 days before the oldest book to today,
    in chunks of under a year. Failure is reported, never fatal: the report
    then falls back to the equal-weight index alone."""
    init_tables()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MIN(start_date) FROM paper_books")
            first = cur.fetchone()[0] or date.today() - timedelta(days=365)
            cur.execute("SELECT MAX(date) FROM index_tri WHERE index_name=%s", (TRI_INDEX,))
            have = cur.fetchone()[0]
            start = (have + timedelta(days=1)) if have else first - timedelta(days=14)
            end_all = date.today()
            n = 0
            while start <= end_all:
                end = min(start + timedelta(days=360), end_all)
                try:
                    rows = _tri_post(start, end)
                except Exception as e:
                    print(f"  Nifty 50 TRI: fetch failed for {start} to {end} ({e}); "
                          f"the report uses the equal-weight index only")
                    break
                for d, v in rows:
                    cur.execute("""INSERT INTO index_tri (index_name, date, tri) VALUES (%s,%s,%s)
                                   ON CONFLICT (index_name, date) DO UPDATE SET tri=EXCLUDED.tri""",
                                (TRI_INDEX, d, v))
                n += len(rows)
                start = end + timedelta(days=1)
        conn.commit()
    finally:
        conn.close()
    print(f"  Nifty 50 TRI: {n} closes stored")
    return n


# ── Approximate TRI (Yllod, 2 Jan 2027) ─────────────────────────────────────
# niftyindices blocks cloud servers and, from the laptop, still answered with
# a page instead of data. NSE's own daily file of every index
# (ind_close_all_DDMMYYYY.csv on nsearchives, as the bhavcopy) carries the
# closing value and the dividend yield, so:
#   TRI(t) = TRI(t-1) x [ P(t) / P(t-1) + y(t-1) / 100 x days / 365 ]
# y = NSE's dividend yield, a trailing 12-month figure in %, accrued by
# CALENDAR days over 365: one year of accrual then adds exactly one year's
# yield whatever the number of trading days (India has about 246-250, so
# dividing by 252 per trading day would fall about 2% of the yield short a
# year) and weekends and holidays carry their share. The real TRI reinvests
# each dividend on its ex-date; spreading it evenly moves the timing within
# the year, not the total. Stored apart (NIFTY 50 TRI_APPROX) so the official
# series can replace it; the report says which one it used.
TRI_APPROX_INDEX = "NIFTY 50 TRI_APPROX"
IND_FILE_NAME = "Nifty 50"
IND_FILE_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"


def parse_ind_close_all(raw: bytes, index_name: str = IND_FILE_NAME):
    """Pure function. NSE's daily index file -> (date, close, dividend yield %)
    for one index, or None when it is not in the file. Columns found by name
    (Index Name, Index Date, Closing Index Value, Div Yield); a yield of "-"
    or blank reads as None."""
    import csv as _csv, io as _io
    from datetime import datetime as _dtm
    text = raw.decode("utf-8-sig", errors="replace")
    rd = _csv.DictReader(_io.StringIO(text))
    cols = {(c or "").strip().lower(): c for c in (rd.fieldnames or [])}
    def col(*keys):
        for k, c in cols.items():
            if all(x in k for x in keys):
                return c
        return None
    c_name, c_date = col("index", "name"), col("index", "date")
    c_close, c_dy = col("closing"), col("div", "yield")
    if not (c_name and c_date and c_close):
        raise ValueError(f"unrecognised index file columns: {list(cols)[:8]}")
    for r in rd:
        if (r.get(c_name) or "").strip().lower() != index_name.lower():
            continue
        ds = (r.get(c_date) or "").strip()
        d = None
        for fmt in ("%d-%m-%Y", "%d-%b-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%B-%Y"):
            try:
                d = _dtm.strptime(ds, fmt).date()
                break
            except ValueError:
                continue
        try:
            close = float(str(r.get(c_close)).replace(",", ""))
        except (TypeError, ValueError):
            return None
        try:
            dy = float(str(r.get(c_dy)).replace(",", "")) if c_dy else None
        except (TypeError, ValueError):
            dy = None
        return (d, close, dy) if d and close > 0 else None
    return None


def approx_tri_series(rows):
    """Pure function. [(date, close, dividend yield %)] in any order ->
    [(date, approximate TRI)], starting at the first close. A missing yield
    adds nothing for that stretch (said by the caller)."""
    rows = sorted(r for r in rows if r[1] and r[1] > 0)
    out = []
    for i, (d, p, y) in enumerate(rows):
        if i == 0:
            tri = p
        else:
            d0, p0, y0 = rows[i - 1]
            tri = tri * (p / p0 + ((y0 or 0.0) / 100.0) * (d - d0).days / 365.0)
        out.append((d, tri))
    return out


def update_tri_approx(max_days=400):
    """Fetch NSE's daily index file for every weekday after the last one
    stored (from 14 days before the oldest book on the first run), store the
    Nifty 50 close and yield, then rebuild the approximate TRI from all
    stored days. A holiday has no file (skipped); every weekday failing
    means NSE is unreachable (reported)."""
    import time
    init_tables()
    from india_data_pipeline import _nse_get
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MIN(start_date) FROM paper_books")
            first = cur.fetchone()[0] or date.today() - timedelta(days=365)
            cur.execute("SELECT MAX(date) FROM index_daily WHERE index_name=%s", (IND_FILE_NAME,))
            have = cur.fetchone()[0]
            start = (have + timedelta(days=1)) if have else first - timedelta(days=14)
            days = [start + timedelta(days=i) for i in range(min((date.today() - start).days + 1, max_days))
                    if (start + timedelta(days=i)).weekday() < 5]
            got, missing, errors = 0, 0, []
            for d in days:
                try:
                    row = parse_ind_close_all(_nse_get(IND_FILE_URL.format(d=d), retries=1).content)
                except Exception as e:
                    missing += 1
                    if len(errors) < 2:
                        errors.append(f"{d}: {str(e)[:80]}")
                    continue
                if not row:
                    missing += 1
                    continue
                fd, close, dy = row
                if fd != d:
                    errors.append(f"{d}: file dated {fd}, not stored")
                    continue
                cur.execute("""INSERT INTO index_daily (index_name, date, close, div_yield)
                               VALUES (%s,%s,%s,%s) ON CONFLICT (index_name, date)
                               DO UPDATE SET close=EXCLUDED.close, div_yield=EXCLUDED.div_yield""",
                            (IND_FILE_NAME, d, close, dy))
                got += 1
                time.sleep(0.5)
            if days and got == 0 and len(days) >= 3:
                print(f"  Nifty 50 TRI (approximate): NSE's index file unreachable for all "
                      f"{len(days)} weekdays ({'; '.join(errors)})")
            cur.execute("""SELECT date, close, div_yield FROM index_daily WHERE index_name=%s
                           ORDER BY date""", (IND_FILE_NAME,))
            rows = cur.fetchall()
            series = approx_tri_series(rows)
            no_y = sum(1 for r in rows[:-1] if r[2] is None)
            cur.execute("DELETE FROM index_tri WHERE index_name=%s", (TRI_APPROX_INDEX,))
            for d, v in series:
                cur.execute("INSERT INTO index_tri (index_name, date, tri) VALUES (%s,%s,%s)",
                            (TRI_APPROX_INDEX, d, v))
        conn.commit()
    finally:
        conn.close()
    print(f"  Nifty 50 TRI (approximate): {got} new day(s) from NSE's index file "
          f"({missing} weekday(s) without a file: holidays or not yet published); "
          f"{len(series)} days in the series"
          + (f"; {no_y} day(s) without a dividend yield" if no_y else ""))
    return got


def tri_return(cur, start, end, max_gap_days=7, index_name=None):
    """Nifty 50 TRI return from the close on/before `start` to the close
    on/before `end`; None when either close is missing or more than a week
    away from its date. Both ends from one series."""
    cur.execute("SELECT to_regclass('index_tri') IS NOT NULL")
    if not cur.fetchone()[0]:
        return None
    levels = []
    for d in (start, end):
        cur.execute("""SELECT date, tri FROM index_tri WHERE index_name=%s AND date <= %s
                       ORDER BY date DESC LIMIT 1""", (index_name or TRI_INDEX, d))
        r = cur.fetchone()
        if not r or (d - r[0]).days > max_gap_days:
            return None
        levels.append(r[1])
    return levels[1] / levels[0] - 1


def tri_return_best(cur, start, end):
    """(return, approximate?) from the official TRI when it covers both
    dates, else from the approximate one; (None, False) when neither does."""
    r = tri_return(cur, start, end)
    if r is not None:
        return r, False
    r = tri_return(cur, start, end, index_name=TRI_APPROX_INDEX)
    return (r, True) if r is not None else (None, False)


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


def _week_aligned(df):
    """Signature rows are each stock's last trading day of the week (3 Jan
    2027), so one week can hold several dates (Thursday in a holiday week,
    Tuesday for a stock suspended mid-week). Put every row on its week's
    latest date before lining stocks up, so a stock is never missing from a
    week just because its row sits on another day."""
    import pandas as pd
    df = df.copy()
    d = pd.to_datetime(df["date"])
    wk = d - pd.to_timedelta(d.dt.weekday, unit="D")
    df["date"] = d.groupby(wk).transform("max").dt.date
    return df


def equal_weight_return(df, start):
    """Pure function. df has ticker/date/price. The base is the last bar on
    or before `start` - the price the market stood at when the book began."""
    df = _week_aligned(df)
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
    df = _week_aligned(df)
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
        r = trade_return(t["entry_price"], t["exit_price"], cost_pct,
                         qty=t.get("qty"), dividends=t.get("dividends", 0.0))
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
            cost = cost_spec(R)
            cur.execute("""SELECT date, nav, cash FROM paper_nav WHERE book=%s
                           ORDER BY date""", (book,))
            nav_rows = cur.fetchall()
            navs = [(d, n) for d, n, _c in nav_rows]
            cur.execute("""SELECT ticker, status, entry_date, entry_price, qty,
                                  exit_date, exit_price, entry_reason, exit_reason,
                                  reserved, order_date, adjustments
                           FROM paper_positions WHERE book=%s
                           ORDER BY COALESCE(entry_date, order_date)""", (book,))
            pos = cur.fetchall()

            open_rows, closed, for_picks = [], [], []
            flows = []          # money into and out of trades, for XIRR
            div_total = 0.0
            for (tkr, st, ed, ep, q, xd, xp, er, xr, res, od, adj) in pos:
                adj = adj if isinstance(adj, list) else (json.loads(adj) if adj else [])
                divs = [a for a in adj if a.get("kind") == "dividend" and a.get("applied")]
                div_amt = sum(a["amount"] for a in divs)
                div_total += div_amt
                if ed and ep and q and st in ("open", "pending_sell", "closed"):
                    flows.append((ed, -(q * ep * (1 + _var_rate(cost, "buy")) + _fixed(cost, "buy"))))
                    flows += [(date.fromisoformat(a["event_date"]), a["amount"]) for a in divs]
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
                                          "entry_price": ep, "exit_price": px, "open": True,
                                          "qty": q, "dividends": div_amt})
                        flows.append((lp[0], fill_sell(q, px, cost)))
                elif st == "pending_buy":
                    open_rows.append({
                        "ticker": tkr, "status": st, "reserved": round(res),
                        "order_date": str(od), "why_bought": er})
                elif st == "closed" and ep and xp:
                    _r = trade_return(ep, xp, cost, qty=q, dividends=div_amt)
                    closed.append({
                        "ticker": tkr, "entry_date": str(ed), "exit_date": str(xd),
                        "return_pct": round((xp / ep - 1) * 100, 1),
                        "return_after_costs_pct": round(_r * 100, 2) if _r is not None else None,
                        "dividends": round(div_amt, 2),
                        "why_sold": xr})
                    for_picks.append({"ticker": tkr, "entry_date": ed, "exit_date": xd,
                                      "entry_price": ep, "exit_price": xp, "open": False,
                                      "qty": q, "dividends": div_amt})
                    flows.append((xd, fill_sell(q, xp, cost)))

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
            tri, tri_approx = tri_return_best(cur, first_nav_date, last_nav_date)
    finally:
        conn.close()

    cash_now = float(b["cash"])
    cash_share = round(cash_now / nav_now * 100, 1) if nav_now else None
    shares = [c / n for _d, n, c in nav_rows if n]
    avg_cash = round(sum(shares) / len(shares) * 100, 1) if shares else None

    days = (date.today() - b["start_date"]).days
    # Time-weighted return: the NAV series has no money added or taken out,
    # so it is the NAV's own change; annualised only after a full year.
    twr = ret
    twr_ann = ((1 + ret) ** (365.0 / days) - 1) if days >= 365 else None
    trades_xirr = xirr(flows)
    wins = [c for c in closed if c["return_pct"] > 0]
    if days < 90:
        verdict = (f"Running {days} days. Too early to judge - a quarter is the "
                   "minimum, and a year is what it takes to mean something.")
    elif bench is None and tri is None:
        verdict = "No benchmark available for the period."
    else:
        _b, _name = ((tri, "the Nifty 50 TRI" + (" (approximate)" if tri_approx else ""))
                     if tri is not None else (bench, "the equal-weight market"))
        ex = (ret - _b) * 100
        verdict = (f"After {days} days the book is "
                   f"{'AHEAD of' if ex > 0 else 'BEHIND'} {_name} by "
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
        "time_weighted_return_pct": round(twr * 100, 2),
        "time_weighted_return_annualised_pct": round(twr_ann * 100, 2) if twr_ann is not None else None,
        "trades_xirr_pct": round(trades_xirr * 100, 2) if trades_xirr is not None else None,
        "dividends_received": round(div_total, 2),
        "nifty50_tri_return_pct": round(tri * 100, 2) if tri is not None else None,
        "nifty50_tri_basis": (None if tri is None else
                              "approximate: NSE closing value + dividend yield x days / 365"
                              if tri_approx else "official (niftyindices)"),
        "excess_vs_nifty50_tri_pct": round((ret - tri) * 100, 2) if tri is not None else None,
        "costs": (cost if isinstance(cost, dict) else {"flat_pct_per_side": cost}),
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
            ("Itemised Indian costs on every trade: zero brokerage, STT 0.1% each side, "
             "stamp duty 0.015% on buys, exchange, SEBI and IPFT fees with GST, DP charge "
             "on each sale, 0.10% slippage each side."
             if isinstance(cost, dict) else
             f"{R['cost_per_side_pct']}% charged on every buy and every sell."),
            "Dividends credited on the ex-date (gross, before tax).",
            "Rules are frozen when the book starts; changing them means a new book.",
            "Compared with the Nifty 50 TRI (when stored) and an equal-weight index of "
            "the same universe, same dates; each trade is also scored against the "
            "market over its own dates.",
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
    print(f"Return         {d['return_pct']:+.2f}%   after costs, time-weighted"
          + (f" ({d['time_weighted_return_annualised_pct']:+.2f}% a year)"
             if d["time_weighted_return_annualised_pct"] is not None else " (not annualised before a year)"))
    if d["trades_xirr_pct"] is not None:
        print(f"Trades XIRR    {d['trades_xirr_pct']:+.2f}% a year on the money actually in trades")
    print(f"Dividends      ₹{d['dividends_received']:,.2f} received (gross)")
    if d["nifty50_tri_return_pct"] is not None:
        print(f"Nifty 50 TRI   {d['nifty50_tri_return_pct']:+.2f}%   (excess "
              f"{d['excess_vs_nifty50_tri_pct']:+.2f} points)"
              + ("   approximate: price + dividend yield" if (d.get("nifty50_tri_basis") or "").startswith("approx") else ""))
    else:
        print("Nifty 50 TRI   not stored for these dates (run tri-update)")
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
            if a.get("kind") == "dividend":
                print(f"      {'dividend' if a.get('applied') else 'dividend NOT credited'} "
                      f"{a.get('event_date')}"
                      + (f": ₹{a['dps']:g} x {a['qty']} = ₹{a['amount']:,.2f}"
                         if a.get("applied") else f" ({a.get('why')})"))
                continue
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
    elif cmd == "tri-update":
        update_tri()
        try:
            update_tri_approx()
        except Exception as e:
            print(f"  Nifty 50 TRI (approximate): failed ({str(e)[:120]})")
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
