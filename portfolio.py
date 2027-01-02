"""
MiniTradeIQ - Portfolio Monitor
=================================
Watches YOUR holdings and messages you when something FACTUAL changes.

Design principle, and the reason this is not a "buy/sell signal" bot:
every alert here reports something that HAS HAPPENED - an auditor resigned,
promoter encumbrance rose, a quality grade fell, a price crossed a level you
set yourself. None of them predict anything.

That matters for two reasons. First, the app has no track record yet: the
signal journal has snapshots but nothing old enough to score, so a daily
"SELL X" would carry authority the model has not earned. Second, alerts that
demand action every day are how people trade themselves into losses. An alert
that fires three times a year, for something that genuinely matters, is worth
more than a daily digest you learn to ignore.

The app tells you what happened. You decide what to do.

Usage:
    python portfolio.py init
    python portfolio.py add RELIANCE india 100 1250
    python portfolio.py add AAPL us 20 180
    python portfolio.py list
    python portfolio.py remove RELIANCE
    python portfolio.py target RELIANCE --sell-above 1600 --buy-below 1100
    python portfolio.py check              # evaluate, print, and send
    python portfolio.py check --dry-run    # evaluate and print only
    python portfolio.py digest             # standing position report, always sends
    python portfolio.py digest --dry-run --market all
    python portfolio.py review [--market india|us|all]    # names held back, with status
    python portfolio.py review-add TICKER genuine|model_error "reason"
                               [--expires YYYY-MM-DD] [--upside N]
"""

import os
import sys
import json
from datetime import date, timedelta
from data_store import _conn

PORTFOLIO_BUILD = "2027-01-03a (a DCF the model refused to rate (Not Rated) counts as no usable DCF: off the upside tests, shown as DCF not rated; digest track-record line no longer breaks Telegram formatting; 2027-01-02c: dcf_review.csv: a stock above +100% reviewed as genuine goes back on the shortlist; review and review-add commands; 2027-01-02b: shortlist leaves out DCF upside above +100%; builds on 2026-09-27c)"

# Don't repeat the same alert for the same reason within this many days
ALERT_COOLDOWN_DAYS = 7

# How much to report. Every level reports FACTS - the difference is the
# threshold for what counts as worth your attention, not whether the app
# starts predicting.
#
#   critical : governance red flags and your own price targets only
#   important: the above, plus big price moves, 52-week breaks, quality changes
#   all      : the above, plus every corporate filing and a daily market summary
ALERT_LEVEL = os.environ.get("ALERT_LEVEL", "important").lower()

BIG_MOVE_1D = float(os.environ.get("BIG_MOVE_1D", "5"))    # percent in a day
BIG_MOVE_5D = float(os.environ.get("BIG_MOVE_5D", "10"))   # percent in a week

# Minimum DCF upside for a name to appear on the shortlist. Valuation is a
# gate rather than a scoring input: set this to 15 to demand a real margin,
# or to -100 to disable the gate entirely and screen on quality alone.
MIN_DCF_UPSIDE = float(os.environ.get("MIN_DCF_UPSIDE", "0"))

# Upside above this is left out of the shortlist and listed underneath for
# review (Yllod, 2 Jan 2027). Until then (27 Sep 2026 rule) such names were
# only flagged; the journal then showed DCF signals above +100% beat the
# market 22% of the time, the worst bucket. Frozen paper books keep the rule
# they started with (paper_portfolio LEGACY_RULES).
EXTREME_DCF_UPSIDE = float(os.environ.get("EXTREME_DCF_UPSIDE", "100"))

# The review of those names is recorded in dcf_review.csv (Yllod, 2 Jan 2027).
# One row per review, never edited: the latest row for a ticker is its status.
#   genuine     : back on the shortlist until expires_on, or until the upside
#                 rises more than REVIEW_UPSIDE_BAND points above the upside
#                 the review saw (a new reason for the number needs a new look)
#   model_error : stays out; the cause becomes a DCF fix. Comes back for
#                 review at expires_on, or when the upside moves more than the
#                 band either way (usually a DCF fix landing).
DCF_REVIEW_FILE = "dcf_review.csv"
DCF_REVIEW_COLUMNS = ("ticker", "reviewed_on", "verdict", "reason",
                      "expires_on", "upside_at_review", "dcf_build")
REVIEW_VERDICTS = ("genuine", "model_error")
REVIEW_DEFAULT_DAYS = 180
REVIEW_UPSIDE_BAND = 25.0


# ── Schema ───────────────────────────────────────────────────────────────────
def init_tables():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS holdings (
                    ticker      TEXT PRIMARY KEY,
                    market      TEXT NOT NULL,
                    quantity    DOUBLE PRECISION,
                    avg_cost    DOUBLE PRECISION,
                    sell_above  DOUBLE PRECISION,
                    buy_below   DOUBLE PRECISION,
                    added_at    TIMESTAMP DEFAULT NOW(),
                    notes       TEXT
                );

                CREATE TABLE IF NOT EXISTS alert_log (
                    id         SERIAL PRIMARY KEY,
                    ticker     TEXT NOT NULL,
                    rule       TEXT NOT NULL,
                    detail     TEXT,
                    sent_at    TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_alert_ticker
                    ON alert_log(ticker, rule, sent_at);
            """)
        conn.commit()
    finally:
        conn.close()
    print("holdings and alert_log tables ready.")


# ── Holdings management ──────────────────────────────────────────────────────
def add_holding(ticker, market, qty=None, cost=None):
    t = ticker.upper()
    if market == "india" and not t.endswith(".NS"):
        t += ".NS"
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO holdings (ticker, market, quantity, avg_cost)
                           VALUES (%s,%s,%s,%s)
                           ON CONFLICT (ticker) DO UPDATE SET
                               quantity = EXCLUDED.quantity,
                               avg_cost = EXCLUDED.avg_cost""",
                        (t, market, qty, cost))
        conn.commit()
    finally:
        conn.close()
    print(f"✅ {t} added ({qty or '?'} @ {cost or '?'})")


def remove_holding(ticker):
    t = ticker.upper()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM holdings WHERE ticker IN (%s, %s)",
                        (t, t + ".NS"))
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    print(f"{'✅ removed' if n else 'not found:'} {t}")


def set_targets(ticker, sell_above=None, buy_below=None):
    t = ticker.upper()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE holdings SET
                             sell_above = COALESCE(%s, sell_above),
                             buy_below  = COALESCE(%s, buy_below)
                           WHERE ticker IN (%s, %s)""",
                        (sell_above, buy_below, t, t + ".NS"))
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    print(f"{'✅ targets set for' if n else 'not found:'} {t}")


def list_holdings():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT h.ticker, h.market, h.quantity, h.avg_cost,
                                  h.sell_above, h.buy_below,
                                  (SELECT price FROM stock_signatures s
                                   WHERE s.ticker = h.ticker
                                   ORDER BY date DESC LIMIT 1)
                           FROM holdings h ORDER BY h.ticker""")
            rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        print("No holdings yet. Add one:  python portfolio.py add RELIANCE india 100 1250")
        return
    print(f"\n{'ticker':<16}{'qty':>8}{'cost':>10}{'price':>10}{'P/L %':>9}"
          f"{'sell>':>9}{'buy<':>9}")
    print("-" * 72)
    for t, mkt, q, c, sa, bb, px in rows:
        pl = ((px / c - 1) * 100) if (px and c) else None
        print(f"{t:<16}{(q or 0):>8.0f}{(c or 0):>10.2f}{(px or 0):>10.2f}"
              f"{(pl if pl is not None else 0):>8.1f}%"
              f"{(sa or 0):>9.0f}{(bb or 0):>9.0f}")
    print()


# ── Alert rules - all report facts, none predict ─────────────────────────────
def _recent_alert(cur, ticker, rule):
    cur.execute("""SELECT 1 FROM alert_log
                   WHERE ticker=%s AND rule=%s
                     AND sent_at > NOW() - INTERVAL '%s days'
                   LIMIT 1""", (ticker, rule, ALERT_COOLDOWN_DAYS))
    return cur.fetchone() is not None


def evaluate_alerts():
    """Returns a list of (ticker, rule, message) for things that changed."""
    alerts = []
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT ticker, market, quantity, avg_cost,
                                  sell_above, buy_below FROM holdings""")
            holdings = cur.fetchall()
            if not holdings:
                return []

            for tkr, mkt, qty, cost, sell_above, buy_below in holdings:
                short = tkr.replace(".NS", "")

                # 1. Red-flag corporate filings in the last week
                cur.execute("""SELECT event_date, category, headline
                               FROM news_events
                               WHERE ticker=%s AND severity='red_flag'
                                 AND event_date >= CURRENT_DATE - INTERVAL '7 days'
                               ORDER BY event_date DESC LIMIT 3""", (tkr,))
                for ev_date, cat, headline in cur.fetchall():
                    rule = f"red_flag:{cat}"
                    if _recent_alert(cur, tkr, rule):
                        continue
                    alerts.append((tkr, rule,
                        f"🔴 *{short}* - {cat.replace('_',' ')} "
                        f"({ev_date})\n{headline[:160]}"))

                # 2. Promoter encumbrance increased
                cur.execute("""SELECT quarter_end, pledged_pct FROM shareholding
                               WHERE ticker=%s AND pledged_pct IS NOT NULL
                               ORDER BY quarter_end DESC LIMIT 2""", (tkr,))
                sh = cur.fetchall()
                if len(sh) == 2 and sh[0][1] is not None and sh[1][1] is not None:
                    rise = sh[0][1] - sh[1][1]
                    if rise >= 1.0 and not _recent_alert(cur, tkr, "encumbrance_up"):
                        alerts.append((tkr, "encumbrance_up",
                            f"⚠️ *{short}* - promoter encumbrance rose to "
                            f"{sh[0][1]:.1f}% (was {sh[1][1]:.1f}%) as of {sh[0][0]}"))

                # 3. Quality grade fell
                cur.execute("""SELECT signal_date, signal FROM signal_journal
                               WHERE ticker=%s AND source='quality'
                               ORDER BY signal_date DESC LIMIT 2""", (tkr,))
                qg = cur.fetchall()
                if len(qg) == 2 and qg[0][1] != qg[1][1]:
                    order = {"A": 0, "B": 1, "C": 2, "D": 3, "F": 4}
                    if order.get(qg[0][1], 9) > order.get(qg[1][1], 9):
                        if not _recent_alert(cur, tkr, "quality_drop"):
                            alerts.append((tkr, "quality_drop",
                                f"📉 *{short}* - quality grade fell from "
                                f"{qg[1][1]} to {qg[0][1]}"))

                # 4. Any corporate filing at all (level: all)
                if ALERT_LEVEL == "all":
                    cur.execute("""SELECT event_date, category, severity, headline
                                   FROM news_events
                                   WHERE ticker=%s AND severity <> 'red_flag'
                                     AND event_date >= CURRENT_DATE - INTERVAL '2 days'
                                   ORDER BY event_date DESC LIMIT 4""", (tkr,))
                    for ev_date, cat, sev, headline in cur.fetchall():
                        rule = f"filing:{cat}:{ev_date}"
                        if _recent_alert(cur, tkr, rule):
                            continue
                        icon = {"positive": "🟢", "watch": "🟡"}.get(sev, "📄")
                        alerts.append((tkr, rule,
                            f"{icon} *{short}* - {cat.replace('_',' ')}\n"
                            f"{headline[:150]}"))

                # 5. Large price moves (level: important and above)
                if ALERT_LEVEL in ("important", "all"):
                    cur.execute("""SELECT date, price FROM stock_signatures
                                   WHERE ticker=%s ORDER BY date DESC LIMIT 6""",
                                (tkr,))
                    px_rows = cur.fetchall()
                    if len(px_rows) >= 2 and px_rows[0][1] and px_rows[1][1]:
                        chg1 = (px_rows[0][1] / px_rows[1][1] - 1) * 100
                        if abs(chg1) >= BIG_MOVE_1D:
                            rule = f"move_1d:{px_rows[0][0]}"
                            if not _recent_alert(cur, tkr, rule):
                                arrow = "📈" if chg1 > 0 else "📉"
                                alerts.append((tkr, rule,
                                    f"{arrow} *{short}* moved {chg1:+.1f}% "
                                    f"to {'₹' if mkt=='india' else '$'}"
                                    f"{px_rows[0][1]:,.0f}"))
                    if len(px_rows) >= 6 and px_rows[0][1] and px_rows[5][1]:
                        chg5 = (px_rows[0][1] / px_rows[5][1] - 1) * 100
                        if abs(chg5) >= BIG_MOVE_5D:
                            rule = "move_5d"
                            if not _recent_alert(cur, tkr, rule):
                                arrow = "📈" if chg5 > 0 else "📉"
                                alerts.append((tkr, rule,
                                    f"{arrow} *{short}* is {chg5:+.1f}% over "
                                    f"the last few weeks"))

                    # 52-week breaks - factual, and often what prompts a look
                    cur.execute("""SELECT rank_from_high, rank_from_low
                                   FROM stock_signatures WHERE ticker=%s
                                   ORDER BY date DESC LIMIT 1""", (tkr,))
                    rk = cur.fetchone()
                    if rk:
                        if rk[0] is not None and rk[0] >= 98 and not _recent_alert(cur, tkr, "new_high"):
                            alerts.append((tkr, "new_high",
                                f"🔼 *{short}* is at/near a 52-week high"))
                        if rk[1] is not None and rk[1] <= 2 and not _recent_alert(cur, tkr, "new_low"):
                            alerts.append((tkr, "new_low",
                                f"🔽 *{short}* is at/near a 52-week low"))

                # 6. Price crossed a level YOU set
                cur.execute("""SELECT price FROM stock_signatures WHERE ticker=%s
                               ORDER BY date DESC LIMIT 1""", (tkr,))
                row = cur.fetchone()
                px = row[0] if row else None
                cur_sym = "₹" if mkt == "india" else "$"
                if px and sell_above and px >= sell_above:
                    if not _recent_alert(cur, tkr, "above_target"):
                        pl = f" (cost {cur_sym}{cost:.0f})" if cost else ""
                        alerts.append((tkr, "above_target",
                            f"🎯 *{short}* - {cur_sym}{px:,.0f} is above your "
                            f"{cur_sym}{sell_above:,.0f} level{pl}"))
                if px and buy_below and px <= buy_below:
                    if not _recent_alert(cur, tkr, "below_target"):
                        alerts.append((tkr, "below_target",
                            f"🎯 *{short}* - {cur_sym}{px:,.0f} is below your "
                            f"{cur_sym}{buy_below:,.0f} level"))
    finally:
        conn.close()
    return alerts


def market_summary(force: bool = False):
    """Factual market state - breadth and index move. Not a forecast, and
    deliberately not called 'sentiment': this is what the market DID, which
    is measurable, rather than what it 'feels', which is not.

    `force` bypasses the ALERT_LEVEL gate. The gate keeps event alerts quiet,
    but the digest is something you asked for on purpose, so it always
    carries the market block.
    """
    if not force and ALERT_LEVEL != "all":
        return None
    out = []
    conn = _conn()
    try:
        with conn.cursor() as cur:
            for mkt, label, sym in (("india", "India", "₹"), ("us", "US", "$")):
                # Signatures hold one row per stock per WEEK, on that stock's
                # last trading day of the week (3 Jan 2027): normally Friday,
                # Thursday in a holiday week, an earlier day for a stock
                # suspended mid-week. So compare the two latest weeks stock
                # by stock, not the two latest dates (one suspended stock's
                # Tuesday would otherwise become "the previous date").
                cur.execute("""SELECT date_trunc('week', date)::date AS wk, MAX(date)
                               FROM stock_signatures WHERE market=%s
                                 AND date >= CURRENT_DATE - 60
                               GROUP BY 1 ORDER BY 1 DESC LIMIT 2""", (mkt,))
                weeks = cur.fetchall()
                if len(weeks) < 2:
                    continue
                (wk0, d0), (wk1, d1) = weeks
                # Equal-weight move: mean of per-stock returns, not the change
                # in an average price (that would count entries as returns)
                cur.execute("""
                    SELECT AVG(chg) FROM (
                      SELECT (a.price / b.price - 1) * 100 AS chg
                      FROM stock_signatures a
                      JOIN stock_signatures b
                        ON a.ticker = b.ticker
                       AND date_trunc('week', b.date)::date = %s
                      WHERE date_trunc('week', a.date)::date = %s
                        AND a.market = %s AND b.price > 0
                    ) t""", (wk1, wk0, mkt))
                move = cur.fetchone()[0]
                # Breadth must use pct_vs_200dma (the raw price/dma200 - 1),
                # NOT rank_vs_200dma. The rank is a cross-sectional percentile,
                # so "rank >= 50" is true for half the universe by definition
                # and reports 50% on every day in every market.
                cur.execute("""SELECT
                       AVG(CASE WHEN pct_vs_200dma > 0 THEN 1.0 ELSE 0.0 END) * 100,
                       COUNT(pct_vs_200dma)
                     FROM stock_signatures WHERE market=%s
                       AND date_trunc('week', date)::date = %s""",
                     (mkt, wk0))
                breadth, n_breadth = cur.fetchone()
                if not n_breadth:
                    breadth = None
                if move is not None and breadth is not None:
                    # Signatures are sampled weekly, so name the window rather
                    # than letting it read as a day's move.
                    span = (d0 - d1).days
                    out.append(
                        f"{label}: {move:+.1f}% equal-weight over {span}d "
                        f"(to {d0}), {breadth:.0f}% of {n_breadth} stocks "
                        f"above their 200-day average")
    finally:
        conn.close()
    return "📊 *Market*\n" + "\n".join(out) if out else None


def log_alerts(alerts):
    if not alerts:
        return
    conn = _conn()
    try:
        with conn.cursor() as cur:
            for tkr, rule, msg in alerts:
                cur.execute("""INSERT INTO alert_log (ticker, rule, detail)
                               VALUES (%s,%s,%s)""", (tkr, rule, msg[:400]))
        conn.commit()
    finally:
        conn.close()


# ── WhatsApp delivery (Twilio) ───────────────────────────────────────────────
# ── Notification delivery ────────────────────────────────────────────────────
# Channels are tried in order of preference and the first configured one wins.
#
# WhatsApp is deliberately LAST despite being the obvious choice, because it is
# the least reliable for this job. Twilio's WhatsApp sandbox session expires
# after 24 hours of inactivity - a nightly digest would work for a day and then
# silently stop - and production WhatsApp needs a verified business account plus
# pre-approved message templates, which a scheduled digest is not. Telegram has
# none of those constraints: free, no expiry, no verification, and it accepts
# files, which matters later if these alerts ever carry a chart.

def _send_telegram(body: str) -> bool:
    """TELEGRAM_TOKEN + TELEGRAM_CHAT_ID.

    Setup, about two minutes: message @BotFather on Telegram, send /newbot,
    copy the token. Then message your new bot once and open
    https://api.telegram.org/bot<TOKEN>/getUpdates to read your chat id.
    """
    token = os.environ.get("TELEGRAM_TOKEN", "")
    chat  = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (token and chat):
        return False
    try:
        import httpx
        with httpx.Client(timeout=30.0) as client:
            r = client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                            json={"chat_id": chat,
                                  "text": body[:4000],
                                  "parse_mode": "Markdown",
                                  "disable_web_page_preview": True})
        if r.status_code == 200:
            print("  Telegram sent")
            return True
        # Markdown is strict; a stray underscore in a company name breaks it.
        with httpx.Client(timeout=30.0) as client:
            r = client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                            json={"chat_id": chat, "text": body[:4000]})
        if r.status_code == 200:
            print("  Telegram sent (plain text)")
            return True
        print(f"  Telegram failed: HTTP {r.status_code} {r.text[:140]}")
    except Exception as e:
        print(f"  Telegram error: {str(e)[:140]}")
    return False


def _send_ntfy(body: str) -> bool:
    """NTFY_TOPIC - the simplest option available: no account at all.

    Pick an unguessable topic name, install the ntfy app, subscribe to it.
    Anyone who knows the topic name can post to it, so treat it as a secret.
    """
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        return False
    try:
        import httpx
        with httpx.Client(timeout=30.0) as client:
            r = client.post(f"https://ntfy.sh/{topic}",
                            content=body[:3500].encode("utf-8"),
                            headers={"Title": "MiniTradeIQ",
                                     "Tags": "chart_with_upwards_trend"})
        if r.status_code in (200, 201):
            print("  ntfy sent")
            return True
        print(f"  ntfy failed: HTTP {r.status_code}")
    except Exception as e:
        print(f"  ntfy error: {str(e)[:140]}")
    return False


def _send_email(body: str) -> bool:
    """SMTP_USER + SMTP_PASS + EMAIL_TO. For Gmail, SMTP_PASS must be an App
    Password, not the account password."""
    user = os.environ.get("SMTP_USER", "")
    pw   = os.environ.get("SMTP_PASS", "")
    to   = os.environ.get("EMAIL_TO", "") or user
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "587"))
    if not (user and pw and to):
        return False
    try:
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = "MiniTradeIQ update"
        msg["From"], msg["To"] = user, to
        msg.set_content(body)
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls()
            s.login(user, pw)
            s.send_message(msg)
        print("  email sent")
        return True
    except Exception as e:
        print(f"  email error: {str(e)[:140]}")
    return False


def _send_whatsapp(body: str) -> bool:
    """TWILIO_SID + TWILIO_TOKEN + TWILIO_WHATSAPP_FROM + MY_WHATSAPP_TO.

    Kept for completeness. Note the sandbox session expires after 24 hours of
    inactivity, so a nightly job will stop delivering without warning unless
    you re-join or move to an approved WhatsApp Business template.
    """
    sid   = os.environ.get("TWILIO_SID", "")
    token = os.environ.get("TWILIO_TOKEN", "")
    src   = os.environ.get("TWILIO_WHATSAPP_FROM", "")
    dst   = os.environ.get("MY_WHATSAPP_TO", "")
    if not all([sid, token, src, dst]):
        return False
    try:
        import httpx
        with httpx.Client(timeout=30.0) as client:
            r = client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, token),
                data={"From": src, "To": dst, "Body": body[:1500]})
        if r.status_code in (200, 201):
            print("  WhatsApp sent")
            return True
        print(f"  WhatsApp failed: HTTP {r.status_code} {r.text[:160]}")
    except Exception as e:
        print(f"  WhatsApp error: {str(e)[:140]}")
    return False


_CHANNELS = [("Telegram", _send_telegram),
             ("ntfy",     _send_ntfy),
             ("email",    _send_email),
             ("WhatsApp", _send_whatsapp)]


def send_alert(body: str) -> bool:
    """Deliver through every CONFIGURED channel, not just the first.

    Sending to all of them is deliberate: a channel that silently stops
    working is the failure mode that matters here, and a second channel is
    how you notice. Returns True if at least one delivery succeeded.
    """
    sent_any = False
    for name, fn in _CHANNELS:
        try:
            if fn(body):
                sent_any = True
        except Exception as e:
            print(f"  {name} raised: {str(e)[:100]}")
    if not sent_any:
        print("  No notification channel configured. Set TELEGRAM_TOKEN +"
              " TELEGRAM_CHAT_ID (recommended), NTFY_TOPIC, SMTP_USER +"
              " SMTP_PASS, or the four TWILIO_* variables.")
    return sent_any


# Kept so existing calls keep working
def send_whatsapp(body: str) -> bool:
    return send_alert(body)


def check(dry_run: bool = False):
    alerts = evaluate_alerts()
    summary = market_summary()

    if not alerts and summary:
        body = f"*MiniTradeIQ*\n\n{summary}\n\nNo changes in your holdings."
        print("\n" + body + "\n")
        if not dry_run:
            send_alert(body)
        return

    if not alerts:
        print("No changes in your holdings today.")
        print("(Silence is the normal state - these alerts fire on events, "
              "not on a schedule.)")
        return

    header = f"*MiniTradeIQ - {len(alerts)} update(s)*\n"
    body = header + "\n\n".join(m for _, _, m in alerts)
    if summary:
        body += "\n\n" + summary
    body += ("\n\n_These are factual changes in companies you hold, not "
             "buy/sell advice. Check the app before acting._")

    print("\n" + body + "\n")
    if dry_run:
        print("(dry run - nothing sent, nothing logged)")
        return
    if send_alert(body):
        log_alerts(alerts)


# ── Recommendations ──────────────────────────────────────────────────────────
# Two rules govern everything below.
#
# 1. Every suggestion shows its reason. A bare "BUY RELIANCE" is unfalsifiable;
#    "quality A (82), 12m momentum in the top quartile, DCF says +31%" can be
#    argued with, and arguing with it is how you avoid acting on a bad one.
#
# 2. Every batch carries the track record. The scorecard line is computed from
#    signal_journal, not written by hand, so it gets better as the journal
#    matures and it cannot flatter itself. While the sample is thin it says so.

def _track_record(cur, min_n: int = 20):
    """One honest line about whether this app's signals have worked yet."""
    cur.execute("SELECT COUNT(*) FROM signal_journal")
    total = cur.fetchone()[0] or 0
    cur.execute("""SELECT COUNT(*) FROM signal_journal
                   WHERE signal_date <= CURRENT_DATE - INTERVAL '90 days'""")
    mature = cur.fetchone()[0] or 0
    if total == 0:
        return ("_No signals recorded yet, so these suggestions have no track "
                "record behind them._")
    if mature < min_n:
        return (f"_{total:,} signals recorded, {mature} of them old enough to "
                f"score. That is below the {min_n} needed to say anything about "
                f"whether they work. Treat the list as a shortlist to research, "
                f"not as a verdict._")
    # The command sits outside the italics: an underscore inside italics
    # ("signal_journal") ends them early, and Telegram then refused the
    # whole message, so the digest went out as plain text (2 Jan 2027).
    return (f"_{total:,} signals recorded, {mature:,} scoreable._ Hit rate: "
            f"`python signal_journal.py score` (the honest record, not "
            f"filtered to look good).")


def review_holdings(cur, holdings):
    """Things you own that warrant a look, and why."""
    out = []
    for tkr, hmkt, qty, cost in holdings:
        short, reasons = tkr.replace(".NS", ""), []

        cur.execute("""SELECT signal, detail FROM signal_journal
                       WHERE ticker=%s AND source IN ('dcf','convergence')
                       ORDER BY signal_date DESC LIMIT 1""", (tkr,))
        row = cur.fetchone()
        if row and row[0]:
            sig = row[0]
            if "Sell" in sig:
                reasons.append(f"valuation models say {sig}")
            elif "Buy" in sig:
                reasons.append(f"valuation models say {sig}")

        cur.execute("""SELECT signal FROM signal_journal WHERE ticker=%s
                       AND source='quality' ORDER BY signal_date DESC LIMIT 2""",
                    (tkr,))
        qg = [r[0] for r in cur.fetchall()]
        order = {"A": 0, "B": 1, "C": 2, "D": 3, "F": 4}
        if len(qg) == 2 and order.get(qg[0], 9) > order.get(qg[1], 9):
            reasons.append(f"quality fell {qg[1]}→{qg[0]}")

        cur.execute("""SELECT COUNT(*) FROM news_events WHERE ticker=%s
                       AND severity='red_flag'
                       AND event_date >= CURRENT_DATE - INTERVAL '90 days'""",
                    (tkr,))
        nflag = cur.fetchone()[0] or 0
        if nflag:
            reasons.append(f"{nflag} red flag{'s' if nflag > 1 else ''} in 90d")

        if cost:
            cur.execute("""SELECT price FROM stock_signatures WHERE ticker=%s
                           AND price IS NOT NULL ORDER BY date DESC LIMIT 1""",
                        (tkr,))
            p = cur.fetchone()
            if p and p[0] and (p[0] / cost - 1) * 100 <= -20:
                reasons.append(f"{(p[0]/cost-1)*100:.0f}% below your cost")

        if reasons:
            out.append(f"• *{short}* - " + "; ".join(reasons))
    return out


def _plain(text):
    """Text safe inside Telegram's Markdown: no characters that open an
    entity (a lone _ or * or ` makes Telegram refuse the whole message)."""
    return str(text).replace("_", " ").replace("*", "").replace("`", "'").replace("[", "(")


def _review_path(path=None):
    return path or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                DCF_REVIEW_FILE)


def dcf_reviews(path=None, warn=True):
    """{ticker: latest review row} from dcf_review.csv. A missing file means
    nothing has been reviewed. A row that cannot be read is skipped with a
    warning, which leaves that stock out (awaiting review), the safe side."""
    import csv
    from datetime import date as _d
    path = _review_path(path)
    if not os.path.exists(path):
        return {}
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for n, r in enumerate(csv.DictReader(f), start=2):
            r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
            if not any(r.values()):
                continue
            t, v = r.get("ticker", "").upper(), r.get("verdict", "").lower()
            try:
                rv = _d.fromisoformat(r.get("reviewed_on", ""))
                ex = _d.fromisoformat(r["expires_on"]) if r.get("expires_on") else \
                    rv + timedelta(days=REVIEW_DEFAULT_DAYS)
                up = float(r["upside_at_review"]) if r.get("upside_at_review") else None
            except (ValueError, KeyError) as e:
                if warn:
                    print(f"  {DCF_REVIEW_FILE} line {n} skipped: {e}", file=sys.stderr)
                continue
            if not t or v not in REVIEW_VERDICTS:
                if warn:
                    print(f"  {DCF_REVIEW_FILE} line {n} skipped: ticker '{t}', "
                          f"verdict '{v}' (must be genuine or model_error)",
                          file=sys.stderr)
                continue
            row = {"ticker": t, "reviewed_on": rv, "verdict": v,
                   "reason": r.get("reason", ""), "expires_on": ex,
                   "upside_at_review": up, "dcf_build": r.get("dcf_build", "")}
            if t not in out or rv >= out[t]["reviewed_on"]:
                out[t] = row          # same date: the later line wins
    return out


def review_status(ticker, upside, reviews, today=None):
    """(allowed, label) for a stock whose DCF upside is above the limit."""
    today = today or date.today()
    r = reviews.get((ticker or "").upper())
    if not r:
        return False, "awaiting review"
    when = f"{r['reviewed_on']:%d %b %Y}"
    if r["expires_on"] < today:
        return False, f"review of {when} expired {r['expires_on']:%d %b %Y}"
    seen = r["upside_at_review"]
    if seen is not None and upside is not None:
        moved = upside - seen
        if (r["verdict"] == "genuine" and moved > REVIEW_UPSIDE_BAND) or \
           (r["verdict"] == "model_error" and abs(moved) > REVIEW_UPSIDE_BAND):
            return False, (f"upside {seen:+.0f}% at the {when} review, now "
                           f"{upside:+.0f}%: review again")
    if r["verdict"] == "genuine":
        return True, f"reviewed {when}: genuine"
    why = f", {r['reason'][:60]}" if r["reason"] else ""
    return False, f"reviewed {when}: model error{why}"


def _reviewed_genuine(reviews, today=None):
    """Tickers with an unexpired genuine review (the band is checked later,
    against the current upside)."""
    today = today or date.today()
    return [t for t, r in reviews.items()
            if r["verdict"] == "genuine" and r["expires_on"] >= today]


def candidate_rows(cur, market: str, exclude=(), limit: int = 5,
                   min_quality: int = 65, min_dcf_upside: float = 0.0,
                   dcf_max_age_days: int = 45, require_dcf: bool = False,
                   max_dcf_upside: float = None, reviews=None):
    """The shortlist as data. Both the digest and the paper portfolio call
    this, so the paper book trades exactly the list you are shown - testing
    anything else would prove nothing about the list you act on.

    Highest-scoring names not in `exclude`.

    The composite mirrors /ideas: quality 45%, 12-month momentum 30%, trend
    15%, low volatility 10%. Weights are a judgement, not a discovery - they
    are shown so you can disagree with them.

    Valuation is a FILTER, not a score component, and that distinction is the
    whole point. Folded into a weighted score, a DCF saying "40% overvalued"
    could be cancelled out by strong momentum, and the list would happily
    recommend expensive things that are going up - which is how momentum
    screens hurt people. As a filter it cannot be outvoted.

    A stale DCF is treated as no DCF. A verdict from before the last set of
    model fixes is not evidence about today's price.

    max_dcf_upside (Yllod, 2 Jan 2027): names above it are left out until a
    person has reviewed them. The journal's record at the time: DCF signals
    above +100% beat the market 22% of the time (121 signals), the worst
    bucket. None = no upper limit (books frozen before the rule).
    A stock above the limit with a current "genuine" review in dcf_review.csv
    stays on the list, with the review named in its reasons. `reviews`
    defaults to the file; pass {} to ignore it.
    """
    mkts = ("india", "us") if market == "all" else (market,)
    if max_dcf_upside is not None and reviews is None:
        reviews = dcf_reviews()
    reviews = reviews or {}
    passed = _reviewed_genuine(reviews) if max_dcf_upside is not None else []
    cur.execute("""
        WITH latest AS (
          SELECT DISTINCT ON (ticker) ticker, market, price,
                 rank_vs_200dma, rank_mom_12m, rank_volatility, rank_from_low
          FROM stock_signatures ORDER BY ticker, date DESC
        ), qual AS (
          SELECT DISTINCT ON (ticker) ticker, signal AS grade,
                 (detail->>'score')::float AS score
          FROM signal_journal WHERE source='quality'
          ORDER BY ticker, signal_date DESC
        ), val AS (
          -- A Not Rated verdict keeps the model's upside in the journal for
          -- the record, but it is not a valuation: treat it as no DCF.
          SELECT DISTINCT ON (ticker) ticker,
                 CASE WHEN signal = 'Not Rated' THEN NULL
                      ELSE (detail->>'upside_pct')::float END AS upside,
                 signal AS dcf_signal,
                 signal_date
          FROM signal_journal
          WHERE source='dcf'
            AND signal_date >= CURRENT_DATE - (%s || ' days')::interval
          ORDER BY ticker, signal_date DESC
        ), flags AS (
          SELECT ticker, COUNT(*) AS n FROM news_events
          WHERE severity='red_flag'
            AND event_date >= CURRENT_DATE - INTERVAL '180 days'
          GROUP BY ticker
        )
        SELECT c.ticker, c.name, c.sector, q.grade, q.score, l.price,
               l.rank_mom_12m, l.rank_vs_200dma, l.rank_volatility,
               v.upside,
               (  q.score * 0.45
                + COALESCE(l.rank_mom_12m, 50) * 0.30
                + COALESCE(l.rank_vs_200dma, 50) * 0.15
                + (100 - COALESCE(l.rank_volatility, 50)) * 0.10) AS composite,
               v.dcf_signal
        FROM companies c
        JOIN latest l ON l.ticker = c.ticker
        JOIN qual   q ON q.ticker = c.ticker
        LEFT JOIN val   v ON v.ticker = c.ticker
        LEFT JOIN flags f ON f.ticker = c.ticker
        WHERE l.market = ANY(%s)
          AND q.score >= %s
          AND COALESCE(f.n, 0) = 0
          AND (v.upside IS NULL OR v.upside >= %s)
          AND (%s::float IS NULL OR v.upside IS NULL OR v.upside <= %s::float
               OR c.ticker = ANY(%s))
          AND (%s = FALSE OR v.upside IS NOT NULL)
        ORDER BY (v.upside IS NULL), composite DESC
        LIMIT %s
    """, (dcf_max_age_days, list(mkts), min_quality, min_dcf_upside,
          max_dcf_upside, max_dcf_upside, passed,
          require_dcf, limit + len(exclude or ()) + len(passed) + 5))

    exclude = set(exclude or ())
    out = []
    for (tkr, name, sec, grade, score, price, mom, trend, vol, upside,
         comp, dcf_signal) in cur.fetchall():
        if tkr in exclude or not price:
            continue
        review = None
        if (max_dcf_upside is not None and upside is not None
                and upside > max_dcf_upside):
            ok, review = review_status(tkr, upside, reviews)
            if not ok:
                continue
        why = [f"quality {grade} ({int(score)})"]
        if mom is not None and mom >= 70:
            why.append(f"12m momentum top {100-int(mom)}%")
        if trend is not None and trend >= 60:
            why.append("above trend")
        if vol is not None and vol <= 35:
            why.append("low volatility")
        if review:
            why.append(f"DCF above {max_dcf_upside:+.0f}% {review}")
        out.append({"ticker": tkr, "name": name, "sector": sec,
                    "grade": grade, "quality": score, "price": float(price),
                    "dcf_upside": upside, "composite": float(comp),
                    "reasons": why, "review": review,
                    "dcf_signal": dcf_signal})
        if len(out) >= limit:
            break
    return out


def find_candidates(cur, market: str, exclude, limit: int = 5,
                    min_quality: int = 65, min_dcf_upside: float = 0.0,
                    dcf_max_age_days: int = 45):
    """The shortlist, formatted for a message. Names above EXTREME_DCF_UPSIDE
    are left out and listed underneath with their review status, unless
    dcf_review.csv holds a current "genuine" review (2 Jan 2027)."""
    out = []
    reviews = dcf_reviews()
    shown = candidate_rows(cur, market, exclude, limit, min_quality,
                           min_dcf_upside, dcf_max_age_days,
                           max_dcf_upside=EXTREME_DCF_UPSIDE, reviews=reviews)
    for c in shown:
        tkr = c["ticker"]
        short = tkr.replace(".NS", "")
        sym = "₹" if tkr.endswith(".NS") else "$"
        up = c["dcf_upside"]
        if up is None and c.get("dcf_signal") == "Not Rated":
            val = "⚠ DCF not rated"
        elif up is None:
            val = "⚠ no recent DCF"
        elif c.get("review"):
            val = f"DCF {up:+.0f}% ({c['review']})"
        else:
            val = f"DCF {up:+.0f}%"
        name = (c["name"] or "").strip()
        label = f" - {name[:28]}" if name and name.upper() != short.upper() else ""
        reasons = [r for r in c["reasons"] if not r.startswith("DCF above")]
        out.append(f"• *{short}*{label}  {sym}{c['price']:,.0f}\n"
                   f"   {', '.join(reasons)}\n"
                   f"   {val}  ·  score {c['composite']:.0f}/100")
    # held back by the upside limit, from the top of the ranking (the review
    # list shows all of them: python portfolio.py review)
    wide = candidate_rows(cur, market, exclude, limit + 10, min_quality,
                          min_dcf_upside, dcf_max_age_days)
    on_list = {c["ticker"] for c in shown}
    held = [c for c in wide if c["dcf_upside"] is not None
            and c["dcf_upside"] > EXTREME_DCF_UPSIDE
            and c["ticker"] not in on_list
            and not review_status(c["ticker"], c["dcf_upside"], reviews)[0]][:5]
    if held:
        out.append("_Left out (DCF upside above "
                   f"{EXTREME_DCF_UPSIDE:+.0f}%, usually a model error):_ "
                   + "; ".join(f"{c['ticker'].replace('.NS', '')} {c['dcf_upside']:+.0f}% "
                               f"({_plain(review_status(c['ticker'], c['dcf_upside'], reviews)[1])})"
                               for c in held))
    return out


def review_list(market: str = "all"):
    """Every stock the upside limit holds back from the shortlist, with its
    review status, best-ranked first. Read-only."""
    reviews = dcf_reviews()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            wide = candidate_rows(cur, market, (), 500, min_dcf_upside=MIN_DCF_UPSIDE)
            cur.execute("SELECT ticker FROM companies")
            known = {r[0] for r in cur.fetchall()}
            builds = {}
            for c in wide:
                if c["dcf_upside"] is not None and c["dcf_upside"] > EXTREME_DCF_UPSIDE:
                    cur.execute("""SELECT signal_date, detail->>'dcf_build'
                                   FROM signal_journal WHERE source='dcf' AND ticker=%s
                                   ORDER BY signal_date DESC LIMIT 1""", (c["ticker"],))
                    builds[c["ticker"]] = cur.fetchone()
    finally:
        conn.close()
    rows = [(i + 1, c) for i, c in enumerate(wide)
            if c["dcf_upside"] is not None and c["dcf_upside"] > EXTREME_DCF_UPSIDE]
    print(f"\nStocks above the +{EXTREME_DCF_UPSIDE:.0f}% DCF upside limit that pass "
          f"every other shortlist test ({market}): {len(rows)}")
    print(f"Reviews read from {_review_path()} ({len(reviews)} ticker(s)).\n")
    print(f"{'rank':>4}  {'ticker':<16}{'upside':>8}  {'DCF date':<11}{'build':<13}status")
    print("-" * 96)
    for rank, c in rows:
        d = builds.get(c["ticker"]) or (None, None)
        b = (d[1] or "").split(" ")[0]
        ok, label = review_status(c["ticker"], c["dcf_upside"], reviews)
        print(f"{rank:>4}  {c['ticker']:<16}{c['dcf_upside']:>+7.0f}%  "
              f"{str(d[0] or ''):<11}{b:<13}{'ON LIST, ' if ok else ''}{label}")
    stray = sorted(t for t in reviews if t not in known)
    if stray:
        print(f"\nWarning: {DCF_REVIEW_FILE} names ticker(s) not in companies: "
              f"{', '.join(stray)} (Indian tickers need .NS)")
    if rows:
        print("\nRecord a verdict, for example:\n"
              '  python portfolio.py review-add TICKER genuine "why the value holds up"\n'
              '  python portfolio.py review-add TICKER model_error "cause, e.g. peak margin held"')
    print()


def review_add(ticker, verdict, reason, expires=None, upside=None):
    """Append one review to dcf_review.csv. The upside and DCF build the
    review saw are read from the journal, so a later change is detectable."""
    import csv
    verdict = (verdict or "").lower()
    if verdict not in REVIEW_VERDICTS:
        print(f"Verdict must be one of {', '.join(REVIEW_VERDICTS)}. Nothing written.")
        return 2
    if not (reason or "").strip():
        print("A reason is required (it is the audit trail). Nothing written.")
        return 2
    t = ticker.upper().strip()
    build = ""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker FROM companies WHERE ticker IN (%s, %s)",
                        (t, t + ".NS"))
            found = [r[0] for r in cur.fetchall()]
            if t not in found:
                if len(found) == 1:
                    t = found[0]
                else:
                    print(f"{ticker} is not in companies. Nothing written.")
                    return 2
            cur.execute("""SELECT (detail->>'upside_pct')::float, detail->>'dcf_build', signal
                           FROM signal_journal WHERE source='dcf' AND ticker=%s
                           ORDER BY signal_date DESC LIMIT 1""", (t,))
            row = cur.fetchone()
    finally:
        conn.close()
    if row and row[2] == "Not Rated":
        print(f"{t}'s latest DCF is Not Rated, so the upside limit does not apply "
              f"and there is nothing to review. Nothing written.")
        return 2
    if row:
        build = (row[1] or "").split(" ")[0]
        if upside is None:
            upside = row[0]
    if upside is None:
        print(f"No DCF upside on file for {t}; pass --upside N. Nothing written.")
        return 2
    today = date.today()
    try:
        ex = date.fromisoformat(expires) if expires else today + timedelta(days=REVIEW_DEFAULT_DAYS)
    except ValueError:
        print(f"--expires must be YYYY-MM-DD, got {expires}. Nothing written.")
        return 2
    if ex <= today:
        print("--expires must be after today. Nothing written.")
        return 2
    path = _review_path()
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    if not new:
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) not in (b"\n", b"\r"):
                with open(path, "a", encoding="utf-8") as g:
                    g.write("\n")
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(DCF_REVIEW_COLUMNS)
        w.writerow([t, today.isoformat(), verdict, reason.strip(), ex.isoformat(),
                    f"{upside:.1f}", build])
    print(f"Recorded: {t} {verdict} (upside {upside:+.0f}%, build {build or '?'}), "
          f"valid to {ex}. Commit {DCF_REVIEW_FILE} so the nightly run sees it.")
    return 0


def upcoming_for_digest(cur, held_tickers, days: int = 14):
    """Scheduled events for what you own, plus market-wide items rare enough
    to always matter (index changes). Everything else in the calendar lives
    in the app, not on your phone."""
    from events_calendar import KIND_LABELS
    lines = []
    if held_tickers:
        cur.execute("""SELECT ticker, event_date, kind, title, certainty
                       FROM event_calendar
                       WHERE ticker = ANY(%s) AND event_date >= CURRENT_DATE
                         AND event_date <= CURRENT_DATE + (%s || ' days')::interval
                       ORDER BY event_date""", (list(held_tickers), days))
        for t, d, kind, title, cert in cur.fetchall():
            est = " _(est.)_" if cert == "estimate" else ""
            lines.append(f"• {d:%d %b} - *{t.replace('.NS','')}* "
                         f"{KIND_LABELS.get(kind, kind)}{est}")

    # Strongest candidates first, weakest members first - and capped per side,
    # so a long list of additions cannot crowd the exclusions out of view.
    cur.execute("""SELECT ticker, event_date, kind FROM event_calendar
                   WHERE kind IN ('index_add_candidate','index_drop_risk')
                     AND event_date >= CURRENT_DATE
                   ORDER BY kind,
                     CASE WHEN kind='index_add_candidate'
                          THEN -(detail->>'ratio_to_smallest')::float
                          ELSE (detail->>'ffmcap_cr')::float END""")
    idx = cur.fetchall()
    if idx:
        adds = [t.replace('.NS', '') for t, _, k in idx
                if k == "index_add_candidate"][:4]
        drops = [t.replace('.NS', '') for t, _, k in idx
                 if k == "index_drop_risk"][:4]
        eff = idx[0][1]
        s = f"• Nifty 50 review (effective ~{eff:%b %Y}, _estimate_): "
        if adds:
            s += "in? " + ", ".join(adds)
        if drops:
            s += ("  ·  " if adds else "") + "out? " + ", ".join(drops)
        lines.append(s)

    return ("*Coming up*\n" + "\n".join(lines)) if lines else None


def digest(dry_run: bool = False, market: str = "india"):
    """A scheduled snapshot of where your holdings stand.

    The difference from `check` is deliberate. `check` is event-driven: it
    stays silent unless something actually happened, which is what makes it
    worth reading when it does fire. `digest` always sends, because you asked
    for a standing report - so it must earn the interruption by being a
    position summary rather than a list of prices you could see anywhere.

    Nothing here is a recommendation. It reports cost versus market, what
    moved, and any red flag already recorded against a company you hold.

    market: "india", "us", or "all".
    """
    mkt = (market or "india").lower()
    sections = []
    stale_banner = None

    conn = _conn()
    try:
        with conn.cursor() as cur:
            if mkt == "all":
                cur.execute("""SELECT ticker, market, quantity, avg_cost
                               FROM holdings ORDER BY market, ticker""")
            else:
                cur.execute("""SELECT ticker, market, quantity, avg_cost
                               FROM holdings WHERE market=%s
                               ORDER BY ticker""", (mkt,))
            holdings = cur.fetchall()

            if not holdings:
                scope = "any market" if mkt == "all" else mkt
                print(f"No holdings recorded for {scope}.")
                print("Add one:  python portfolio.py add RELIANCE india 100 1250")
                return

            lines, movers, flags = [], [], []
            tot_cost = tot_value = 0.0
            priced = 0
            unpriced_with_cost = []
            price_dates = []

            for tkr, hmkt, qty, cost in holdings:
                short = tkr.replace(".NS", "")
                sym = "₹" if hmkt == "india" else "$"

                # Daily closes first: they are the freshest thing we hold and
                # they cover ETFs and new listings that have no signatures.
                # Weekly signatures only as a fallback.
                cur.execute("""SELECT date, close FROM price_history
                               WHERE ticker=%s AND close > 0
                               ORDER BY date DESC LIMIT 2""", (tkr,))
                px_rows = cur.fetchall()
                if not px_rows:
                    cur.execute("""SELECT date, price FROM stock_signatures
                                   WHERE ticker=%s AND price IS NOT NULL
                                   ORDER BY date DESC LIMIT 2""", (tkr,))
                    px_rows = cur.fetchall()
                if not px_rows:
                    lines.append(f"• *{short}* - no price on file")
                    if qty and cost:
                        unpriced_with_cost.append((short, qty * cost))
                    continue

                px = px_rows[0][1]
                price_dates.append(px_rows[0][0])
                priced += 1

                # Change since the previous stored close (a day, normally)
                chg = None
                if len(px_rows) > 1 and px_rows[1][1]:
                    chg = (px / px_rows[1][1] - 1) * 100

                if qty and cost:
                    value = px * qty
                    spent = cost * qty
                    tot_value += value
                    tot_cost += spent
                    pl_pct = (px / cost - 1) * 100
                    mark = "🟢" if pl_pct >= 0 else "🔴"
                    lines.append(
                        f"{mark} *{short}*  {sym}{px:,.0f}  "
                        f"({pl_pct:+.1f}% vs {sym}{cost:,.0f} cost)")
                else:
                    move = f"  {chg:+.1f}%" if chg is not None else ""
                    lines.append(f"• *{short}*  {sym}{px:,.0f}{move}")

                if chg is not None and abs(chg) >= BIG_MOVE_1D:
                    movers.append((abs(chg), f"{short} {chg:+.1f}%"))

                cur.execute("""SELECT event_date, category FROM news_events
                               WHERE ticker=%s AND severity='red_flag'
                                 AND event_date >= CURRENT_DATE - INTERVAL '30 days'
                               ORDER BY event_date DESC LIMIT 2""", (tkr,))
                for ev_date, cat in cur.fetchall():
                    flags.append(f"🔴 {short} - {cat.replace('_',' ')} ({ev_date})")

            # Say how old the prices are. A P&L without a date is a claim
            # about now, and stale prices must never be passed off as current.
            as_of = max(price_dates) if price_dates else None
            if as_of:
                age = (date.today() - as_of).days
                head = f"*Holdings* _(closes as of {as_of:%d %b})_"
                if age > 4:
                    stale_banner = (f"⚠️ *Prices are {age} days old* - last close "
                                    f"{as_of:%d %b}. The nightly price update is "
                                    f"failing, so every figure below is out of "
                                    f"date. Check the 'Refresh daily prices' step.")
            else:
                head = "*Holdings*"
            sections.append(head + "\n" + "\n".join(lines))

            if tot_cost > 0:
                pl = (tot_value / tot_cost - 1) * 100
                csym = "₹" if mkt == "india" else "$"
                pos = (f"*Position*\nCost {csym}{tot_cost:,.0f} → "
                       f"now {csym}{tot_value:,.0f}  (*{pl:+.1f}%*)")
                if unpriced_with_cost:
                    left = sum(v for _, v in unpriced_with_cost)
                    pos += (f"\n_Excludes {len(unpriced_with_cost)} holding(s) "
                            f"with no price ({', '.join(n for n, _ in unpriced_with_cost)}"
                            f"; cost {csym}{left:,.0f})._")
                sections.append(pos)
            elif priced:
                sections.append(
                    "_Quantity and cost are not recorded, so there is no "
                    "profit figure. Add them with:_\n"
                    "`portfolio.py add TICKER MARKET QTY COST`")

            if movers:
                movers.sort(reverse=True)
                sections.append("*Moved most*\n" +
                                "\n".join(m for _, m in movers[:5]))

            if flags:
                sections.append("*Red flags on file (30 days)*\n" +
                                "\n".join(flags[:6]))

            # ── Recommendations ──────────────────────────────────────────
            try:
                held = {h[0] for h in holdings}
                review = review_holdings(cur, holdings)
                if review:
                    sections.append("*Worth a look - what you own*\n" +
                                    "\n".join(review))

                cands = find_candidates(cur, mkt, held, limit=5,
                                        min_dcf_upside=MIN_DCF_UPSIDE)
                if cands:
                    sections.append(
                        "*Shortlist - what you don't own*\n" +
                        "\n".join(cands) +
                        f"\n_Filters: quality 65+, no red flag in 180d, "
                        f"DCF upside {MIN_DCF_UPSIDE:.0f}% to "
                        f"{EXTREME_DCF_UPSIDE:.0f}%._")
                else:
                    sections.append(
                        "*Shortlist*\n_Nothing cleared the filters: quality "
                        f"65+, no red flag in 180d, DCF upside "
                        f"{MIN_DCF_UPSIDE:.0f}% to {EXTREME_DCF_UPSIDE:.0f}%._")

                record = _track_record(cur)
                if record:
                    sections.append(record)
            except Exception as e:
                # A failed query aborts the whole Postgres transaction; without
                # this rollback every section after it would fail silently too.
                conn.rollback()
                sections.append(f"_Shortlist unavailable: {str(e)[:120]}_")

            # ── Coming up: the part of the future that is scheduled ─────
            try:
                cal = upcoming_for_digest(cur, [h[0] for h in holdings])
                if cal:
                    sections.append(cal)
            except Exception:
                conn.rollback()   # calendar tables may not exist yet
    finally:
        conn.close()

    try:
        from paper_portfolio import digest_line
        pl = digest_line()
        if pl:
            sections.append(pl)
    except Exception:
        pass

    mkt_block = market_summary(force=True)
    if mkt_block:
        sections.append(mkt_block)

    # The nightly job runs at 22:30 UTC, which is 4 AM IST the NEXT day, so
    # a UTC date would greet you with yesterday. Stamp it in IST.
    from datetime import datetime, timezone
    ist_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    if stale_banner:
        sections.insert(0, stale_banner)
    body = (f"*MiniTradeIQ - {ist_today:%d %b %Y}*\n\n" +
            "\n\n".join(sections) +
            "\n\n_Shortlist = screening output, not advice. Every name still "
            "needs the DCF and the filings read before you act._")

    print("\n" + body + "\n")
    if dry_run:
        print("(dry run - nothing sent)")
        return
    send_alert(body)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    args = sys.argv[2:]

    if cmd == "init":
        init_tables()
    elif cmd == "add":
        if len(args) < 2:
            print("Usage: python portfolio.py add TICKER MARKET [QTY] [AVG_COST]")
        else:
            add_holding(args[0], args[1],
                        float(args[2]) if len(args) > 2 else None,
                        float(args[3]) if len(args) > 3 else None)
    elif cmd == "remove":
        remove_holding(args[0]) if args else print("Usage: remove TICKER")
    elif cmd == "list":
        list_holdings()
    elif cmd == "target":
        sa = float(args[args.index("--sell-above") + 1]) if "--sell-above" in args else None
        bb = float(args[args.index("--buy-below") + 1]) if "--buy-below" in args else None
        set_targets(args[0], sa, bb)
    elif cmd == "check":
        check(dry_run="--dry-run" in args)
    elif cmd == "review":
        review_list(args[args.index("--market") + 1] if "--market" in args else "all")
    elif cmd == "review-add":
        opts = {}
        pos = []
        i = 0
        while i < len(args):
            if args[i] in ("--expires", "--upside") and i + 1 < len(args):
                opts[args[i]] = args[i + 1]
                i += 2
            elif args[i].startswith("--"):
                print(f"Unknown option {args[i]}. Nothing written.")
                sys.exit(2)
            else:
                pos.append(args[i])
                i += 1
        if len(pos) != 3:
            print('Usage: python portfolio.py review-add TICKER genuine|model_error "reason"'
                  ' [--expires YYYY-MM-DD] [--upside N]')
            sys.exit(2)
        try:
            up = float(opts["--upside"]) if "--upside" in opts else None
        except ValueError:
            print("--upside must be a number. Nothing written.")
            sys.exit(2)
        sys.exit(review_add(pos[0], pos[1], pos[2], opts.get("--expires"), up))
    elif cmd == "digest":
        mkt = args[args.index("--market") + 1] if "--market" in args else "india"
        digest(dry_run="--dry-run" in args, market=mkt)
    else:
        print(__doc__)
