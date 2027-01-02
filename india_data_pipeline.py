"""
MiniTradeIQ - Own Indian Financials Pipeline (v2 - XBRL)
=========================================================
NSE publishes every financial-results filing with a structured Ind-AS
XBRL file (confirmed via live response). This pipeline:

  1. Lists annual filings per symbol  (corporates-financial-results API)
  2. Picks the Consolidated filing per fiscal year (Standalone fallback)
  3. Downloads each year's XBRL XML and extracts P&L + Balance Sheet +
     Cash Flow facts directly - no PDF parsing, no unit guessing
     (XBRL values are absolute rupees)
  4. Falls back to results-PDF + Groq extraction ONLY if XBRL lacks
     balance-sheet facts
  5. Writes everything to your Postgres store

This is the India equivalent of the SEC EDGAR pipeline.

Requirements: httpx, pdfplumber (fallback only)
Env: GROQ_API_KEY (fallback only)
"""

INDIA_PIPELINE_BUILD = "2027-01-03d (presentation restatement (COALINDIA, levies presented as revenue and expenses from FY2026): the restated year from restated_years.csv, earlier years' revenue x (restated / as-filed revenue) and expenses + the same rupees, profit unchanged, marked synthetic (Yllod, 2 Jan 2027); 2027-01-03c: the date the share count is as of is stored with it (filing year end, or the day of a Yahoo count), so the DCF can apply splits and bonuses after it; 2027-01-03b: read_ytd_revenue: revenue for the longest period ending at a quarterly filing's date, for the broker forecast check; HEGAM and HEGRAPHITE from FY2027 (HEG demerger effective 1 Sep 2026): a company with no year from its first year of today's business is kept as a price-only row and its older years removed; 2027-01-03a: interim balance sheet from the newest quarterly filing that has one (30 Jun for December year ends), with the filing's year-to-date length stored; share count kept only when within 15% of the annual or Yahoo count; 2027-01-02a: half-year balance sheet at 30 Sep from the September integrated filing, on the stored basis: halfyear and halfyear-all commands; 2026-12-31c: restated prior year from restated_years.csv when the integrated filing carries no prior-year column (NSE integrated XBRL has the current year only; COHANCE), same gates; 2026-12-31b: restated prior year from the latest filing's comparative column for companies reshaped by a merger (COHANCE): used when every core line is there and the year really was restated, otherwise the latest year is the first clean year; empty NSE answer says to check the symbol; investments accounted for using the equity method stored: associates and joint ventures, and subsidiaries at cost in standalone statements; asset managers filing in the NBFC format: revenue = fee income, balance sheet built from the filing (all investments to the bridge, operating lines as working capital, no Yahoo balance sheet or years); NBFC-format filers labelled Credit Services or Mortgage Finance are lenders whatever the finance-cost share (SBI Card, IFCI); NSE feed failure stores nothing instead of Yahoo-only data; net revenue for banks and lender NBFCs, interest paid out of revenue and expenses; bank NPAs stored, standalone filing when the consolidated one reports none; bank profit before tax and interest expended stored; no Yahoo years for lenders; SIEMENS from FY2026 and ASTERDM from FY2024, first years of today's business; owners' profit checked against EPS x shares, swapped tags corrected; whole-filing scale errors rescaled when EPS proves them; Yahoo share count when the filings have none; basis rule: consolidated when it covers the latest year and 3+ years; years on the other basis deleted; negative owners' equity not flagged as a data error; old unsourced years deleted after a successful run; bank and insurer book value, profit and revenue tags; no PDF fallback for banks, NBFCs and insurers; parent profit of 0 replaced by total less minority; insurers' 0 dividends stored as not reported; standalone statements for the sum of the parts, kept apart from the main store; dividends paid stored from the cash flow statement; lease payments stored from the cash flow statement; rejected years deleted from the store; UTF-8 output; known year-end changes: ACC and Ambuja from FY2024; no Yahoo fill for a year left out as a short period; year-end month confirmed from the filing; earlier filing used when the latest is missing or empty; parts check only when every part is reported; NSE quote 403 stops after first; integrated filing FY2025+, exact XBRL tags, line-by-line balance sheet, one reporting basis, detailed industry)"

import os
import io
import re
import json
import time
import httpx
import xml.etree.ElementTree as ET
from datetime import datetime, date
import sys

# Windows consoles and redirected output default to cp1252, which cannot
# print the status symbols used below; write UTF-8 instead (as signal_journal.py).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── NSE session handling (unchanged - proven working) ──────────────────────────

NSE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

_nse_client = None
_nse_client_time = 0
_NSE_SESSION_TTL = 300


def _nse():
    global _nse_client, _nse_client_time
    now = time.time()
    if _nse_client is not None and (now - _nse_client_time) < _NSE_SESSION_TTL:
        return _nse_client
    client = httpx.Client(timeout=30.0, headers=NSE_HEADERS, follow_redirects=True)
    client.get("https://www.nseindia.com")
    time.sleep(0.5)
    _nse_client = client
    _nse_client_time = now
    return client


# ── Disk cache for NSE downloads ─────────────────────────────────────────────
# XBRL filings are immutable once published, so caching them makes re-runs
# nearly instant. The filings-list API is cached with a short TTL since new
# results appear quarterly. NSE_CACHE_DAYS=0 forces fresh fetches.
import hashlib as _hashlib

_NSE_CACHE_DIR  = os.environ.get("NSE_CACHE_DIR", "nse_cache")
_NSE_CACHE_DAYS = float(os.environ.get("NSE_CACHE_DAYS", "7"))


def _nse_cache_path(url: str) -> str:
    key = _hashlib.sha1(url.encode()).hexdigest()[:20]
    return os.path.join(_NSE_CACHE_DIR, f"{key}.bin")


def _nse_cache_read(url: str, immutable: bool = False):
    if _NSE_CACHE_DAYS <= 0 and not immutable:
        return None
    path = _nse_cache_path(url)
    try:
        if not immutable:
            age = (time.time() - os.path.getmtime(path)) / 86400.0
            if age > _NSE_CACHE_DAYS:
                return None
        with open(path, "rb") as fh:
            return fh.read()
    except Exception:
        return None


def _nse_cache_write(url: str, content: bytes):
    try:
        os.makedirs(_NSE_CACHE_DIR, exist_ok=True)
        with open(_nse_cache_path(url), "wb") as fh:
            fh.write(content)
    except Exception:
        pass


class _CachedResponse:
    """Minimal stand-in for httpx.Response when served from disk."""
    def __init__(self, content: bytes):
        self.content = content
        self.status_code = 200

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


def _nse_get(url: str, retries: int = 3):
    # XBRL/PDF documents never change once filed - cache them permanently
    _immutable = url.endswith(".xml") or url.endswith(".pdf") or "/xbrl/" in url
    _cached = _nse_cache_read(url, immutable=_immutable)
    if _cached is not None:
        return _CachedResponse(_cached)

    last_err = None
    for attempt in range(retries):
        try:
            if attempt > 0:
                time.sleep(2 * attempt)
                global _nse_client
                _nse_client = None
            resp = _nse().get(url)
            if resp.status_code == 200:
                _nse_cache_write(url, resp.content)
                return resp
            last_err = f"HTTP {resp.status_code}"
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"NSE request failed after {retries} tries: {last_err} - {url}")


def _nse_get_json(url: str, retries: int = 3):
    return _nse_get(url, retries).json()


# ── 1) List annual filings, pick best per fiscal year ──────────────────────────

def _q(symbol: str) -> str:
    """URL-encode a symbol - NSE names like M&M break query strings raw."""
    from urllib.parse import quote
    return quote(symbol, safe="")


def fetch_annual_filings(symbol: str) -> dict:
    """
    Returns {fiscal_year: {"xbrl": url, "consolidated": bool, "to_date": "31-Mar-2024"}}
    Prefers Consolidated over Standalone for each year.
    """
    url = (f"https://www.nseindia.com/api/corporates-financial-results"
           f"?index=equities&symbol={_q(symbol)}&period=Annual")
    data = _nse_get_json(url)
    rows = data if isinstance(data, list) else data.get("data", [])

    # NSE occasionally returns an empty list on a stale session - one retry
    # with a forced fresh cookie handshake
    if not rows:
        global _nse_client
        _nse_client = None
        time.sleep(2)
        data = _nse_get_json(url)
        rows = data if isinstance(data, list) else data.get("data", [])

    by_fy: dict = {}
    for r in rows:
        xbrl = r.get("xbrl")
        to_date = r.get("toDate", "")
        if not xbrl or not to_date:
            continue
        m = re.search(r"(\d{4})", to_date)
        if not m:
            continue
        fy = int(m.group(1))
        is_cons = str(r.get("consolidated", "")).strip().lower() == "consolidated"
        fmt     = str(r.get("format", "")).strip().lower()
        existing = by_fy.get(fy)
        if existing is None or (is_cons and not existing["consolidated"]):
            by_fy[fy] = {"xbrl": xbrl, "consolidated": is_cons,
                         "to_date": to_date, "format": fmt}
    return by_fy


def _row_ts(s):
    """Filing timestamp from NSE list rows (used to keep the latest revision)."""
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return datetime.strptime((s or "").strip(), fmt)
        except ValueError:
            continue
    return datetime.min


def _is_xbrl_url(u) -> bool:
    return str(u or "").strip().lower().endswith(".xml")


def _basis_of(v) -> str:
    return "consolidated" if str(v or "").strip().lower() == "consolidated" else "standalone"


def _keep_latest(out: dict, fy: int, basis: str, rec: dict):
    """The newest filing of a year and basis is used; the others are kept,
    newest first, in rec["alternatives"]. A latest revision is sometimes a
    dead link (L&T FY2025: HTTP 404) or an empty file (CG Power FY2025: no
    facts); the ingest then tries the earlier filing instead of dropping
    the year."""
    slot = out.setdefault(fy, {"consolidated": None, "standalone": None})
    pool = [rec]
    if slot[basis] is not None:
        pool += [slot[basis]] + list(slot[basis].get("alternatives") or [])
    seen, uniq = set(), []
    for r in sorted(pool, key=lambda r: r["filed"], reverse=True):
        if r["xbrl"] in seen:
            continue
        seen.add(r["xbrl"])
        uniq.append({k: v for k, v in r.items() if k != "alternatives"})
    best = uniq[0]
    best["alternatives"] = uniq[1:]
    slot[basis] = best


def fetch_annual_filings_all(symbol: str) -> dict:
    """Annual results up to FY2024 (NSE's old results feed), BOTH bases:
    {fy: {"consolidated": rec|None, "standalone": rec|None}}. When a year and
    basis are listed more than once, the latest filing (a revision) wins."""
    url = (f"https://www.nseindia.com/api/corporates-financial-results"
           f"?index=equities&symbol={_q(symbol)}&period=Annual")
    data = _nse_get_json(url)
    rows = data if isinstance(data, list) else data.get("data", [])
    if not rows:
        global _nse_client
        _nse_client = None
        time.sleep(2)
        data = _nse_get_json(url)
        rows = data if isinstance(data, list) else data.get("data", [])
    out: dict = {}
    for r in rows:
        if not _is_xbrl_url(r.get("xbrl")):
            continue                      # "Old" format rows have no XBRL ("-")
        d = _parse_date(r.get("toDate", ""))
        if not d:
            continue
        _keep_latest(out, d.year, _basis_of(r.get("consolidated")), {
            "xbrl": r["xbrl"].strip(), "to_date": r.get("toDate", ""),
            "filed": _row_ts(r.get("filingDate") or r.get("broadCastDate")),
            "source": "nse_results"})
    return out


def xbrl_duration_days(xml_bytes: bytes):
    """Length in days of a filing's cumulative (year-to-date) period: the
    context named FourD when it has dates, otherwise the dated duration
    context with the most numeric facts. None when the file carries no
    usable dates (older files give every duration the quarter's dates)."""
    from collections import Counter
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return None
    ctx = {}
    for el in root.iter():
        if _local(el.tag) != "context":
            continue
        st = en = None
        for ch in el.iter():
            lc = _local(ch.tag)
            if lc == "startdate":
                st = _parse_date(ch.text)
            elif lc == "enddate":
                en = _parse_date(ch.text)
        if st and en:
            ctx[el.get("id")] = (st, en)
    if not ctx:
        return None
    if "FourD" in ctx:
        st, en = ctx["FourD"]
    else:
        counts = Counter(el.get("contextRef") for el in root.iter()
                         if el.get("contextRef") in ctx)
        if not counts:
            return None
        st, en = ctx[counts.most_common(1)[0][0]]
    return (en - st).days + 1


_MONTH_NAME = {3: "March", 6: "June", 9: "September", 12: "December"}


def _detect_fy_end_month(rows: list, hint: int):
    """The month whose filing covers a full year. Tried in order: the month
    the older feed suggests, then March, December, June, September. The
    hint alone was wrong for companies that changed their year end (ACC
    and Ambuja: December to March), whose December QUARTER was stored as a
    year. Returns (month, note)."""
    present = {r["qe"].month for r in rows}
    order = []
    for m in (hint, 3, 12, 6, 9):
        if m in present and m not in order:
            order.append(m)
    undetermined = False
    for m in order:
        cands = sorted((r for r in rows if r["qe"].month == m),
                       key=lambda r: (r["qe"], r["filed"]), reverse=True)
        for r in cands[:3]:
            try:
                days = xbrl_duration_days(_nse_get(r["xbrl"]).content)
            except Exception:
                continue
            if days is None:
                undetermined = True
                continue
            if days >= 350:
                note = None if m == hint else (
                    f"year end {_MONTH_NAME.get(m, m)}: the {r['qe']:%d-%b-%Y} filing covers "
                    f"{days} days (the older results feed suggested {_MONTH_NAME.get(hint, hint)})")
                return m, note
            break                         # this month's filing is a quarter
    return hint, ("year end could not be confirmed from the filings; "
                  f"{_MONTH_NAME.get(hint, hint)} assumed" if (undetermined or order) else None)


def fetch_integrated_annual_filings(symbol: str, fy_end_month: int = 3) -> dict:
    """Annual results from FY2025 on. NSE moved results filed for the
    quarter ended March 2025 and later to "Integrated Filing - Financials";
    the old feed stops at FY2024. The fiscal-year-end quarter's filing holds
    the full-year figures (context FourD spans the whole year). The year-end
    month is confirmed from the filings (fy_end_month is only the first
    guess). Same shape as fetch_annual_filings_all."""
    from urllib.parse import urlencode
    params = {"index": "equities", "type": "Integrated Filing- Financials",
              "page": 1, "size": 100, "symbol": symbol}
    url = "https://www.nseindia.com/api/integrated-filing-results?" + urlencode(params)
    data = _nse_get_json(url)
    rows_raw = data if isinstance(data, list) else (data.get("data") or [])
    rows = []
    for r in rows_raw:
        if not _is_xbrl_url(r.get("xbrl")):
            continue
        d = _parse_date(str(r.get("qe_Date", "")))
        if not d:
            continue
        rows.append({"qe": d, "basis": _basis_of(r.get("consolidated")),
                     "xbrl": r["xbrl"].strip(),
                     "filed": _row_ts(r.get("broadcast_Date") or r.get("creation_Date")
                                      or r.get("revised_Date"))})
    if not rows:
        return {}
    month, note = _detect_fy_end_month(rows, fy_end_month)
    if note:
        print(f"  {note}")
    out: dict = {}
    for r in rows:
        if r["qe"].month != month:
            continue                      # only the fiscal-year-end quarter
        _keep_latest(out, r["qe"].year, r["basis"], {
            "xbrl": r["xbrl"], "to_date": r["qe"].strftime("%d-%b-%Y"),
            "filed": r["filed"], "source": "nse_integrated"})
    return out


class NSEFeedUnavailable(RuntimeError):
    """The NSE feeds failed (network, block page) and gave no filings: not
    the same as a company with no NSE filings."""


def fetch_all_annual_filings(symbol: str) -> dict:
    """Both NSE feeds merged. The integrated feed wins for any year it has.

    Raises NSEFeedUnavailable when no filings came back and a feed failed
    (decided with Yllod, 29 Dec 2026): a DNS failure on both feeds was read
    as "no filings" and Paytm's NSE years were overwritten with Yahoo-only
    data. Companies with genuinely no NSE filings (BSE-only, new listings)
    get answers from both feeds without an error and still go to Yahoo."""
    old, errors = {}, []
    try:
        old = fetch_annual_filings_all(symbol)
    except Exception as e:
        errors.append(f"old results feed: {e}")
        print(f"  old results feed failed ({e})")
    months = [_parse_date(v["to_date"]).month
              for slot in old.values() for v in slot.values()
              if v and _parse_date(v["to_date"])]
    fy_end_month = max(set(months), key=months.count) if months else 3
    new = {}
    try:
        new = fetch_integrated_annual_filings(symbol, fy_end_month)
    except Exception as e:
        errors.append(f"integrated feed: {e}")
        print(f"  integrated filing feed failed ({e})")
    if not old and not new and errors:
        raise NSEFeedUnavailable("; ".join(str(x)[:160] for x in errors))
    merged = {fy: dict(slot) for fy, slot in old.items()}
    for fy, slot in new.items():
        m = merged.setdefault(fy, {"consolidated": None, "standalone": None})
        for b, rec in slot.items():
            if rec is not None:
                m[b] = rec
    return merged


CONSOLIDATED_MIN_YEARS = 3


def choose_basis(all_filings: dict, years: list):
    """One reporting basis for every stored year (decided with Yllod,
    28 Dec 2026):
      1. consolidated when it covers the latest year and at least
         CONSOLIDATED_MIN_YEARS years; years without it are left out.
         Before this rule a single missing consolidated year sent
         RELIANCE (Jio and Retail), SUNPHARMA (Taro) and PFC (REC) to
         standalone for every year.
      2. standalone when the latest year has no consolidated filing (the
         company has no subsidiaries now, e.g. AAVAS after selling its
         subsidiary; UCOBANK FY2026), or when consolidated is too short
         (subsidiaries formed in the last year or two); years without a
         standalone filing are left out.
    Returns (basis, note)."""
    if not years:
        return "consolidated", None
    latest = max(years)
    has_c = sorted(y for y in years if all_filings[y]["consolidated"])
    has_s = sorted(y for y in years if all_filings[y]["standalone"])
    if len(has_c) == len(years):
        return "consolidated", None
    if latest in has_c and len(has_c) >= CONSOLIDATED_MIN_YEARS:
        missing = sorted(set(years) - set(has_c))
        return "consolidated", f"no consolidated filing for FY{missing}, those years left out"
    if latest not in has_s and has_c:
        # neither basis has the latest year (both filings missing): the
        # longer basis is kept
        basis = "consolidated" if len(has_c) >= len(has_s) else "standalone"
    else:
        basis = "standalone"
    have = has_c if basis == "consolidated" else has_s
    missing = sorted(set(years) - set(have))
    if basis == "standalone" and has_c:
        why = (f"no consolidated filing for the latest year FY{latest}" if latest not in has_c
               else f"consolidated covers only {len(has_c)} year(s) "
                    f"(FY{has_c[0]}-FY{has_c[-1]}), fewer than {CONSOLIDATED_MIN_YEARS}")
        note = why + "; standalone used"
    else:
        note = f"{basis} used" if missing else None
    if missing:
        note += f", FY{missing} left out"
    return basis, note


# ── 1b) Sector classification from NSE quote API ───────────────────────────────

# NSE macro-sector → our SECTOR_PE_MEDIANS keys
_NSE_SECTOR_MAP = {
    "financial services":          "Financial Services",
    "information technology":      "Technology",
    "fast moving consumer goods":  "Consumer Defensive",
    "consumer discretionary":      "Consumer Cyclical",
    "consumer services":           "Consumer Cyclical",
    "healthcare":                  "Healthcare",
    "energy":                      "Energy",
    "oil gas & consumable fuels":  "Energy",
    "commodities":                 "Basic Materials",
    "metals & mining":             "Basic Materials",
    "chemicals":                   "Basic Materials",
    "industrials":                 "Industrials",
    "capital goods":               "Industrials",
    "construction":                "Industrials",
    "services":                    "Industrials",
    "diversified":                 "Industrials",
    "telecommunication":           "Communication Services",
    "utilities":                   "Utilities",
    "power":                       "Utilities",
    "realty":                      "Real Estate",
    # ── full NSE Nifty-500 CSV industry labels ──
    "automobile and auto components":      "Consumer Cyclical",
    "consumer durables":                   "Consumer Cyclical",
    "construction materials":              "Basic Materials",
    "forest materials":                    "Basic Materials",
    "media entertainment & publication":   "Communication Services",
    "textiles":                            "Consumer Cyclical",
}


_SECTOR_CSV_CACHE = None


def _load_sector_map() -> dict:
    """symbol -> Industry for all Nifty 500 names, from NSE's index CSV.
    One request covers every company; cached for the process lifetime."""
    global _SECTOR_CSV_CACHE
    if _SECTOR_CSV_CACHE is not None:
        return _SECTOR_CSV_CACHE
    m = {}
    try:
        import csv as _csv, io as _io
        resp = _nse_get(
            "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
        )
        for r in _csv.DictReader(_io.StringIO(resp.text)):
            sym = (r.get("Symbol") or "").strip().upper()
            ind = (r.get("Industry") or "").strip()
            if sym and ind:
                m[sym] = ind
        print(f"  sector map loaded: {len(m)} symbols from Nifty 500 CSV")
    except Exception as e:
        print(f"  sector map load failed ({e})")
    _SECTOR_CSV_CACHE = m
    return m


_LAST_INDUSTRY_ERROR = {}
_NSE_QUOTE_BLOCKED = None      # set after the first 403 from NSE's quote API in a run


def fetch_detailed_industry(symbol: str):
    """A detailed industry label for one NSE symbol, as (label, source).

    1. NSE's quote API (basicIndustry - "Life Insurance", "Private Sector
       Bank", "Depositories, Clearing Houses and Other Intermediaries").
       NSE has been retiring its old /api/ endpoints (equity-stockIndices
       already returns 404), so this may fail; the reason is kept in
       _LAST_INDUSTRY_ERROR rather than swallowed.
    2. Yahoo's industry for SYMBOL.NS ("Capital Markets", "Insurance - Life",
       "Banks - Regional", "Mortgage Finance", "Credit Services") - the same
       vocabulary the DCF gate already reads for US stocks.
    Returns (None, None) if neither answers."""
    global _NSE_QUOTE_BLOCKED
    try:
        if _NSE_QUOTE_BLOCKED:
            raise RuntimeError(f"skipped: NSE refused the quote API earlier ({_NSE_QUOTE_BLOCKED})")
        data = _nse_get_json(
            f"https://www.nseindia.com/api/quote-equity?symbol={_q(symbol)}", retries=1
        )
        info = (data or {}).get("industryInfo", {}) or {}
        label = (info.get("basicIndustry") or info.get("industry") or "").strip()
        if label and label.lower() != "financial services":
            return label, "nse"
        _LAST_INDUSTRY_ERROR["nse"] = ("responded, but with no detailed industry "
                                       f"(keys: {sorted((data or {}).keys())[:8]})")
    except Exception as e:
        _LAST_INDUSTRY_ERROR["nse"] = str(e)[:160]
        if "HTTP 403" in str(e) or "HTTP 401" in str(e):
            _NSE_QUOTE_BLOCKED = "HTTP 403/401"

    try:
        import logging
        import yfinance as yf
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        tk = yf.Ticker(f"{symbol.upper()}.NS")
        info = tk.get_info() if hasattr(tk, "get_info") else tk.info
        label = (info.get("industry") or info.get("industryDisp") or "").strip()
        if label:
            return label, "yahoo"
        _LAST_INDUSTRY_ERROR["yahoo"] = "responded, but with no industry field"
    except Exception as e:
        _LAST_INDUSTRY_ERROR["yahoo"] = str(e)[:160]
    return None, None


def fetch_industry_details(symbol: str) -> dict:
    """Both detailed industry labels, for the industry beta in the DCF:
      nse_basic: NSE's most detailed level (quote API industryInfo.basicIndustry)
      yahoo:     Yahoo's industry for SYMBOL.NS ("Household & Personal
                 Products", "Tobacco", "Packaged Foods"), which matches
                 Damodaran's industry list almost one to one.
    Either can be None; the reason is kept in "errors"."""
    global _NSE_QUOTE_BLOCKED
    out = {"nse_basic": None, "nse_industry": None, "yahoo": None, "errors": {}}
    try:
        if _NSE_QUOTE_BLOCKED:
            raise RuntimeError(f"skipped: NSE refused the quote API earlier in this run ({_NSE_QUOTE_BLOCKED})")
        # One attempt only: NSE answers this endpoint with HTTP 403 from many
        # networks, and three retries with pauses cost about 6 seconds a company.
        data = _nse_get_json(f"https://www.nseindia.com/api/quote-equity?symbol={_q(symbol)}",
                             retries=1)
        ii = (data or {}).get("industryInfo", {}) or {}
        out["nse_basic"] = (ii.get("basicIndustry") or "").strip() or None
        out["nse_industry"] = (ii.get("industry") or "").strip() or None
        if not out["nse_basic"]:
            out["errors"]["nse"] = f"no basicIndustry (keys: {sorted((data or {}).keys())[:8]})"
    except Exception as e:
        out["errors"]["nse"] = str(e)[:160]
        if "HTTP 403" in str(e) or "HTTP 401" in str(e):
            _NSE_QUOTE_BLOCKED = "HTTP 403/401"
    try:
        import logging
        import yfinance as yf
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        tk = yf.Ticker(f"{symbol.upper()}.NS")
        info = tk.get_info() if hasattr(tk, "get_info") else tk.info
        out["yahoo"] = ((info or {}).get("industry") or (info or {}).get("industryDisp") or "").strip() or None
        if not out["yahoo"]:
            out["errors"]["yahoo"] = "no industry field"
    except Exception as e:
        out["errors"]["yahoo"] = str(e)[:160]
    return out


def fetch_nse_basic_industry(symbol: str):
    """Kept for callers that only want the label."""
    return fetch_detailed_industry(symbol)[0]


def fetch_nse_sector(symbol: str) -> tuple:
    """Returns (mapped_sector, raw_industry).
    Primary: Nifty-500 CSV Industry column (one cached request for all).
    Fallback: per-symbol quote API. ("Unknown","Unknown") if both fail."""
    # ── CSV primary ─────────────────────────────────────────────────────────
    ind = _load_sector_map().get(symbol.upper())
    if ind:
        mapped = _NSE_SECTOR_MAP.get(ind.strip().lower(), "Unknown")
        # The CSV's "Industry" column is NSE's TOP-LEVEL sector, so every
        # bank, insurer, exchange and depository comes back as "Financial
        # Services". That single label cannot tell HDFC Bank from CDSL, and
        # the DCF gate needs exactly that distinction. For financials, ask
        # the quote API for NSE's most detailed level (basicIndustry, e.g.
        # "Life Insurance", "Depositories, Clearing Houses and Other
        # Intermediaries", "Private Sector Bank").
        if ind.strip().lower() == "financial services":
            detail = fetch_nse_basic_industry(symbol)
            if detail:
                return mapped, detail
        return mapped, ind

    # ── Quote-API fallback ──────────────────────────────────────────────────
    try:
        data = _nse_get_json(
            f"https://www.nseindia.com/api/quote-equity?symbol={_q(symbol)}"
        )
        info = data.get("industryInfo", {}) or {}
        raw_industry = (info.get("basicIndustry") or info.get("industry")
                        or "Unknown")
        for key in (info.get("macro"), info.get("sector"), info.get("industry")):
            if key and key.strip().lower() in _NSE_SECTOR_MAP:
                return _NSE_SECTOR_MAP[key.strip().lower()], raw_industry
        return "Unknown", raw_industry
    except Exception:
        return "Unknown", "Unknown"


# ── 2) XBRL parsing ─────────────────────────────────────────────────────────────

def _local(tag: str) -> str:
    """Strip XML namespace: '{ns}RevenueFromOperations' → 'revenuefromoperations'."""
    return tag.split("}")[-1].lower()


def _parse_date(s: str):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_xbrl(xml_bytes: bytes, period_end: date, comparative: bool = False,
               dur_ctx: str = None) -> dict:
    """
    Extract facts from an Ind-AS XBRL instance.

    NSE quirk (confirmed on live RIL FY24 filing): ALL duration contexts carry
    Q4 dates (e.g. 2024-01-01 -> 2024-03-31), even the cumulative full-year
    one. Naming encodes the truth: OneD = single quarter, FourD = four
    quarters cumulative = the ANNUAL figures. Date-span filtering therefore
    fails. Instead we pick, among contexts ending at period_end, the one with
    the MOST numeric facts - the cumulative annual context is always the
    richest (RIL: FourD=144 facts vs OneD=54 vs segment contexts=1).
    Same max-facts rule selects the primary instant (balance sheet) context.
    """
    from collections import Counter
    root = ET.fromstring(xml_bytes)

    # ── Contexts: id -> (start, end, instant) ────────────────────────────────
    contexts: dict = {}
    for el in root.iter():
        if _local(el.tag) != "context":
            continue
        cid = el.get("id")
        start = end = instant = None
        for child in el.iter():
            lc = _local(child.tag)
            if lc == "startdate":
                start = _parse_date(child.text)
            elif lc == "enddate":
                end = _parse_date(child.text)
            elif lc == "instant":
                instant = _parse_date(child.text)
        contexts[cid] = (start, end, instant)

    # ── Numeric fact census per context ──────────────────────────────────────
    counts: Counter = Counter()
    fact_els = []
    for el in root.iter():
        ctx = el.get("contextRef")
        if ctx is None or el.text is None:
            continue
        txt = el.text.strip()
        if txt in ("", "-"):
            continue
        try:
            float(txt)
        except ValueError:
            continue
        counts[ctx] += 1
        fact_els.append(el)

    # ── Primary contexts: most facts among those anchored at period_end ─────
    # comparative=True (31 Dec 2026): the PRIOR year's column of the same
    # filing (contexts ending one year earlier), for companies whose prior
    # year was restated in this filing (a merger). No name fallback there.
    if comparative:
        try:
            period_end = period_end.replace(year=period_end.year - 1)
        except ValueError:                       # 29 February
            period_end = period_end.replace(year=period_end.year - 1, day=28)
    dur_candidates  = [cid for cid, (s, e, i) in contexts.items() if e == period_end]
    inst_candidates = [cid for cid, (s, e, i) in contexts.items() if i == period_end]

    primary_dur  = max(dur_candidates,  key=lambda c: counts.get(c, 0), default=None)
    primary_inst = max(inst_candidates, key=lambda c: counts.get(c, 0), default=None)
    # Legacy files (FY2022 and older): the main contexts are USED by facts
    # but never DEFINED, so they carry no dates and the date rule above only
    # finds one-fact segment contexts. NSE names them consistently (FourD =
    # cumulative year, OneI = balance-sheet date), so fall back to the name
    # when the undefined named context holds more facts.
    if not comparative and "FourD" not in contexts and counts.get("FourD", 0) > counts.get(primary_dur, 0):
        primary_dur = "FourD"
    if not comparative and "OneI" not in contexts and counts.get("OneI", 0) > counts.get(primary_inst, 0):
        primary_inst = "OneI"
    if dur_ctx is not None:
        # a named duration context chosen by the caller (read_ytd_revenue):
        # in a quarterly filing the quarter and the year to date can carry
        # the same number of facts, so "most facts" cannot tell them apart
        primary_dur = dur_ctx
    keep = {c for c in (primary_dur, primary_inst) if c is not None}

    # ── Facts from the primary contexts only ─────────────────────────────────
    facts: dict = {}
    for el in fact_els:
        if el.get("contextRef") not in keep:
            continue
        name = _local(el.tag)
        if name not in facts:
            facts[name] = float(el.text.strip())

    return facts


def _pick(facts: dict, *candidates, contains: str = None):
    """Find a fact by exact candidate names (lowercased), else substring."""
    for c in candidates:
        v = facts.get(c.lower())
        if v is not None:
            return v
    if contains:
        needle = contains.lower()
        for k, v in facts.items():
            if needle in k:
                return v
    return None


def _exact(f: dict, *names):
    """First of the given tag names present (exact, case-insensitive).
    No substring matching: it stored the minority's share of PROFIT as
    minority interest. A missing tag stays None and is reported."""
    for n in names:
        v = f.get(n.lower())
        if v is not None:
            return v
    return None


def _sum_parts(*vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def extract_financials_from_xbrl(xml_bytes: bytes, period_end: date, comparative: bool = False,
                                 dur_ctx: str = None) -> dict:
    """Map XBRL facts to store fields (absolute rupees), exact tags only.
    comparative=True reads the filing's prior-year column instead; dur_ctx
    names the duration context to read (read_ytd_revenue)."""
    f = parse_xbrl(xml_bytes, period_end, comparative=comparative, dur_ctx=dur_ctx)

    # Filer structure: banks/NBFCs file a different statement from corporates
    is_bank = any(k in f for k in ("interestearned", "interestexpended",
                                   "incomeinterestearned"))
    # Insurers (28 Dec 2026, from probe_fin_tags): life filings carry premium
    # income lines, general insurers premium earned / written.
    is_insurer = any(k in f for k in ("grosspremiumincome", "netpremiumincome",
                                      "premiumearned", "netpremiumwritten"))
    is_nbfc = (not is_bank) and (not is_insurer) and ("financecosts" in f
                                 and _exact(f, "RevenueFromOperations") is None
                                 and any("interestincome" in k for k in f))

    if is_bank or is_nbfc:
        revenue = _exact(f, "Income", "TotalIncome", "TotalRevenueFromOperations")
        if revenue is None:
            revenue = _sum_parts(_exact(f, "InterestEarned", "IncomeInterestEarned"),
                                 _exact(f, "OtherIncome"))
        expenses = _exact(f, "TotalExpenditure", "Expenses", "TotalExpenses")
        if expenses is None:
            expenses = _sum_parts(_exact(f, "InterestExpended"),
                                  _exact(f, "OperatingExpenses", "EmployeeBenefitExpense"))
    else:
        # Revenue from operations is the top line (total income folds in other income)
        revenue = _exact(f, "RevenueFromOperations")
        if revenue is None:
            revenue = _exact(f, "Income", "TotalIncome")
        if revenue is None and is_insurer:
            # General insurers report no total income line: premium earned
            # plus investment income, the same build as a life insurer's
            # "Income" (net premium + investment income).
            revenue = _sum_parts(_exact(f, "PremiumEarned"), _exact(f, "IncomeFromInvestmentsNet"))
        expenses = _exact(f, "Expenses", "TotalExpenses")

    # Banks file profit before tax as "...FromOrdinaryActivitiesBeforeTax"
    # (HDFC Bank FY2026: 98,947.96 cr = PAT 76,025.97 + tax 22,921.99);
    # before 29 Dec 2026 no bank's profit before tax was stored.
    pbt       = _exact(f, "ProfitBeforeTax", "ProfitLossBeforeTax", "ProfitOrLossBeforeTax",
                       "ProfitLossFromOrdinaryActivitiesBeforeTax")
    tax       = _exact(f, "TaxExpense", "TotalTaxExpenses")
    pat_total = _exact(f, "ProfitLossForPeriod", "ProfitLossForThePeriod",
                       "NetProfitLossForThePeriod",
                       # insurers: life, then general
                       "ProfitLossAfterTaxAndExtraordinaryItems", "ProfitLossAfterTax")
    pat_disc  = _exact(f, "ProfitLossFromDiscontinuedOperationsAfterTax")
    pat_nci   = _exact(f, "ProfitOrLossAttributableToNonControllingInterests")
    pat_parent = _exact(f, "ProfitOrLossAttributableToOwnersOfParent")
    # Some filings put 0 on the "attributable to owners" tag while reporting
    # the total (Bajaj Finance FY2020 and FY2023): a 0 next to a non-zero
    # total is an unfilled tag, not a loss-free year.
    if pat_total is not None and (pat_parent is None or (pat_parent == 0 and pat_total != 0)):
        pat_parent = pat_total - (pat_nci or 0)
    # Profit excluding discontinued operations. Not the
    # "...FromContinuingOperations" tag: that one also excludes the share of
    # associates and joint ventures, which is ongoing business.
    pat_cont = (pat_total - (pat_disc or 0)) if pat_total is not None else None
    eps       = _exact(f, "BasicEarningsLossPerShareFromContinuingOperations",
                       "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations")
    eps_total = _exact(f, "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
                       "BasicEarningsLossPerShareFromContinuingOperations")
    depr      = _exact(f, "DepreciationDepletionAndAmortisationExpense",
                       "DepreciationAndAmortisationExpense")
    fincost   = _exact(f, "FinanceCosts")
    # A bank's interest paid is "interest expended" (banks file no finance
    # costs line). Stored as its interest expense from 29 Dec 2026 and taken
    # out of revenue and expenses at ingest (net revenue, decided with Yllod).
    bank_filing = "interestexpended" in f
    if fincost is None and bank_filing:
        fincost = _exact(f, "InterestExpended")
    # Non-performing assets (banks only; NBFC filings carry no such line).
    # Both 0 means not reported: HDFC Bank, SBI and IDFC First file 0 on
    # every NPA line of the consolidated filing (probe 29 Dec 2026).
    gross_npa = _exact(f, "GrossNonPerformingAssets")
    net_npa   = _exact(f, "NonPerformingAssets")
    if not gross_npa and not net_npa:
        gross_npa = net_npa = None
    if tax is None and pbt is not None and pat_cont is not None:
        tax = pbt - pat_cont

    # Balance sheet
    curr_assets = _exact(f, "CurrentAssets", "TotalCurrentAssets")
    curr_liab   = _exact(f, "CurrentLiabilities", "TotalCurrentLiabilities")
    cash        = _exact(f, "CashAndCashEquivalents")
    ppe         = _exact(f, "PropertyPlantAndEquipment")
    nci         = _exact(f, "NonControllingInterest", "NonControllingInterests")
    eq_total    = _exact(f, "Equity")
    eq_parent   = _exact(f, "EquityAttributableToOwnersOfParent")
    if eq_parent is None and eq_total is not None:
        eq_parent = eq_total - (nci or 0)
    # Banks and insurers file Indian GAAP formats with no "Equity" line:
    # shareholders' funds are Capital (ShareCapital) + Reserves and Surplus
    # (HDFC Bank FY2026: 1,539.34 + 5,79,975.02 cr; the parts plus deposits,
    # borrowings and other liabilities equal total capital and liabilities).
    if eq_total is None and eq_parent is None:
        _cap = _exact(f, "Capital", "ShareCapital")
        _res = _exact(f, "ReservesAndSurplus")
        if _cap is not None and _res is not None:
            eq_parent = _cap + _res
            _mi = _exact(f, "MinorityInterest")
            eq_total = eq_parent + (_mi or 0)
            if nci is None and _mi:
                nci = _mi
    borrow_nc  = _exact(f, "BorrowingsNoncurrent", "LongTermBorrowings")
    borrow_cur = _exact(f, "BorrowingsCurrent", "CurrentBorrowings", "ShortTermBorrowings")
    if borrow_cur is None and borrow_nc is None:
        borrow_nc = _exact(f, "Borrowings")
    total_debt = None
    if borrow_cur is not None or borrow_nc is not None:
        total_debt = (borrow_cur or 0) + (borrow_nc or 0)
    investments = _exact(f, "NoncurrentInvestments")

    # Working-capital components ("Recievables"/"Paybles" are real filing typos)
    receivables = _exact(f, "TradeReceivablesCurrent", "TradeReceivables",
                         "TradeRecievablesCurrent", "TradeRecievables")
    inventories = _exact(f, "Inventories", "InventoriesCurrent")
    payables    = _exact(f, "TradePayablesCurrent", "TradePayables",
                         "TradePayblesCurrent", "TradePaybles")
    cost_of_revenue = _sum_parts(
        _exact(f, "CostOfMaterialsConsumed"),
        _exact(f, "PurchasesOfStockInTrade"),
        _exact(f, "ChangesInInventoriesOfFinishedGoodsWorkInProgressAndStockInTrade"))

    # Cash flow
    ocf   = _exact(f, "CashFlowsFromUsedInOperatingActivities",
                   "NetCashFlowsFromUsedInOperatingActivities",
                   "NetCashFlowFromOperatingActivities")
    capex = _exact(f, "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
                   "PurchaseOfPropertyPlantAndEquipment",
                   "PaymentsToAcquirePropertyPlantAndEquipment")
    # Lease payments (Ind AS 116, financing activities). Older filings split
    # them over two tags, or put the whole amount on the "finance lease" tag
    # (JUBLFOOD FY2024: 4,499m there, 0 on the other), so both are added.
    # Results filings carry no lease-liability balance; the DCF estimates it
    # from finance costs and bounds the lease interest by these payments.
    _lp = [_exact(f, "PaymentsOfLeaseLiabilitiesClassifiedAsFinancingActivities"),
           _exact(f, "PaymentsOfFinanceLeaseLiabilitiesClassifiedAsFinancingActivities")]
    lease_pay = (sum(abs(v) for v in _lp if v is not None)
                 if any(v is not None for v in _lp) else None)
    # Dividends paid (financing activities), for the residual income payout.
    # The tag for the parent's own shareholders first: the general tag can
    # also hold dividends paid by subsidiaries to their minority holders.
    _dv = _exact(f, "DividendsPaidToEquityHoldersOfParentClassifiedAsFinancingActivities",
                 "DividendsPaidClassifiedAsFinancingActivities", "DividendsPaid")
    div_paid = abs(_dv) if _dv is not None else None
    if is_insurer and div_paid == 0:
        div_paid = None      # insurers' filings show 0 here even when paying

    paid_up = _exact(f, "PaidUpValueOfEquityShareCapital", "EquityShareCapital",
                     "PaidUpEquityShareCapital", "PaidUpEquityCapital")
    face    = _exact(f, "FaceValueOfEquityShareCapital")
    pat_parent, pat_nci, profit_note = _reconcile_owners_profit(
        pat_parent, pat_nci, pat_total, eps_total or eps, paid_up, face, nci, eq_total)

    return {
        # P&L
        "revenue":               revenue,
        "total_expenses":        expenses,
        "pretax_income":         pbt,
        "tax_provision":         tax,
        "net_income":            pat_parent,       # attributable to the parent
        "net_income_total":      pat_total,        # including minority holders
        "net_income_continuing": pat_cont,         # excluding discontinued operations
        "eps":                   eps,
        "eps_total":             eps_total,
        "depreciation":          depr,
        "interest_expense":      fincost,
        "cost_of_revenue":       cost_of_revenue,
        # Balance sheet
        "current_assets":        curr_assets,
        "current_liabilities":   curr_liab,
        "cash":                  cash,
        "net_ppe":               ppe,
        "total_equity":          eq_parent,        # parent's equity
        "total_equity_incl_nci": eq_total,
        "minority_interest":     nci,
        "cpltd":                 borrow_cur,       # current borrowings
        "total_debt":            total_debt,       # borrowings; leases are not tagged
        "long_term_investments": investments,
        # Investments accounted for using the equity method (31 Dec 2026):
        # associates and joint ventures in consolidated statements; in
        # standalone statements this is where subsidiaries carried at cost
        # sit (Grasim: UltraTech, Aditya Birla Capital), on a line of their
        # own, apart from "Non-current investments". Never stored before, so
        # the equity bridge left these holdings out.
        "equity_method_investments": _exact(f, "InvestmentsAccountedForUsingEquityMethod"),
        "accounts_receivable":   receivables,
        "inventory":             inventories,
        "accounts_payable":      payables,
        "other_bank_balances":   _exact(f, "BankBalanceOtherThanCashAndCashEquivalents"),
        "current_investments":   _exact(f, "CurrentInvestments"),
        "cwip":                  _exact(f, "CapitalWorkInProgress"),
        "loans_current":         _exact(f, "LoansCurrent"),
        "other_current_financial_assets": _exact(f, "OtherCurrentFinancialAssets"),
        "other_current_assets":  _exact(f, "OtherCurrentAssets"),
        "current_tax_assets":    _exact(f, "CurrentTaxAssets", "CurrentTaxAssetsNet"),
        "other_current_financial_liabilities": _exact(f, "OtherCurrentFinancialLiabilities"),
        "other_current_liabilities": _exact(f, "OtherCurrentLiabilities"),
        "provisions_current":    _exact(f, "ProvisionsCurrent"),
        "current_tax_liabilities": _exact(f, "CurrentTaxLiabilities", "CurrentTaxLiabilitiesNet"),
        "deferred_govt_grants_current": _exact(f, "DeferredGovernmentGrantsCurrent"),
        "deferred_tax_assets":   _exact(f, "DeferredTaxAssetsNet"),
        "deferred_tax_liabilities": _exact(f, "DeferredTaxLiabilitiesNet"),
        "trade_payables_noncurrent": _exact(f, "TradePayablesNoncurrent"),
        # Share count inputs (paid-up capital / face value)
        "paid_up_capital":       paid_up,
        "face_value":            face,
        "net_income_minority":   pat_nci,
        "_profit_note":          profit_note,
        # Cash flow
        "operating_cash_flow":   ocf,
        "capex":                 abs(capex) if capex is not None else None,
        "lease_payments":        lease_pay,
        "dividends_paid":        div_paid,
        # Banks: non-performing assets (for adjusted book value)
        "gross_npa":             gross_npa,
        "net_npa":               net_npa,
        "_bank_filing":          bank_filing,
        # Asset managers filing in the NBFC (Division III) format (31 Dec
        # 2026): the lines needed to put revenue on fee income and to build
        # the balance sheet from the filing. Applied in ingest_india_own only
        # when the company is an asset manager (_fee_business_mode).
        "_rev_ops":              _exact(f, "RevenueFromOperations"),
        "_fee_lines":            _sum_parts(_exact(f, "FeesAndCommissionIncome"),
                                            _exact(f, "RevenueFromSaleOfServices")),
        "_nonfee_ops":           _sum_parts(_exact(f, "InterestIncome"),
                                            _exact(f, "DividendIncome"),
                                            _exact(f, "RentalIncome"),
                                            _exact(f, "NetGainOnFairValueChanges"),
                                            _exact(f, "NetGainOnDerecognitionOfFinancialInstrumentsUnderAmortisedCostCategory")),
        "_fv_loss":              _exact(f, "NetLossOnFairValueChanges"),
        "_investments_all":      _exact(f, "Investments"),
        "_other_fin_assets":     _exact(f, "OtherFinancialAssets"),
        "_other_nonfin_assets":  _exact(f, "OtherNonFinancialAssets"),
        "_other_fin_liab":       _exact(f, "OtherFinancialLiabilities"),
        "_other_nonfin_liab":    _exact(f, "OtherNonFinancialLiabilities"),
        "_provisions":           _exact(f, "Provisions"),
        # Diagnostics
        "_format":               ("bank" if is_bank else "insurer" if is_insurer
                                  else "nbfc" if is_nbfc else "corporate"),
        "_facts_found": len(f),
    }


def _close(a, b, tol):
    return a is not None and b not in (None, 0) and abs(a - b) <= tol * abs(b)


def _reconcile_owners_profit(parent, minority, total, eps, paid_up, face,
                             minority_equity, equity_total):
    """Owners' profit as filed is checked against the filing's own figures
    (decided with Yllod, 28 Dec 2026). Returns (parent, minority, note).

    1. EPS x share count (paid-up capital / face value of the same filing)
       is the owners' profit implied by a unit-free figure. When the filed
       owners' profit is more than 35% away from it and total less
       minority, or the minority tag, is within 15%, that one is used: the
       second case is a filing with the owners' and minority tags swapped
       (ZYDUSLIFE FY2025: owners 147 cr, minority 4,526 cr, EPS 44.97 x
       100.6 cr shares = 4,524 cr).
    2. Without EPS: when owners + minority does not equal the total (more
       than 2% apart), total less minority is used (KAYNES FY2023: owners
       5,81,42,496 cr against a total of 95 cr).
    3. Without EPS, a swap is also recognised when the minority takes over
       half the profit while holding under a quarter of the equity, or
       over 98% of the profit with no equity split filed (GLENMARK FY2026:
       owners 0.1 cr of a 1,362 cr total)."""
    if total is None or parent is None:
        return parent, minority, None
    shares = (paid_up / face) if (paid_up and face and face > 0) else None
    if shares is not None and not (1e5 < shares < 1e12):
        shares = None
    implied = eps * shares if (eps not in (None, 0) and shares) else None
    if implied is not None and not _close(parent, implied, 0.35):
        if minority is not None and _close(total - minority, implied, 0.15):
            return (total - minority, minority,
                    "owners' profit did not match EPS x shares; total less minority used")
        if minority is not None and _close(minority, implied, 0.15):
            return (minority, parent,
                    "owners' and minority profit tags swapped in the filing (EPS x shares)")
        if minority is None and _close(total, implied, 0.15):
            return (total, minority, "owners' profit did not match EPS x shares; total used")
    if implied is not None and _close(parent, implied, 0.35):
        return parent, minority, None
    if minority is not None and abs(parent + minority - total) > 0.02 * max(abs(total), 1.0):
        return (total - minority, minority,
                "owners + minority did not equal the total; total less minority used")
    if minority is not None and total > 0 and minority > 0 and parent >= 0 and minority > parent:
        prof_share = minority / total
        eq_share = (minority_equity / equity_total
                    if (minority_equity is not None and equity_total and equity_total > 0) else None)
        if (eq_share is not None and prof_share > 0.5 and eq_share < 0.25) or \
                (eq_share is None and prof_share > 0.98):
            return (minority, parent,
                    "owners' and minority profit tags swapped in the filing "
                    + (f"(minority {prof_share:.0%} of profit, {eq_share:.0%} of equity)"
                       if eq_share is not None else f"(minority {prof_share:.0%} of profit)"))
    return parent, minority, None


def _yahoo_share_count(store_ticker: str):
    """Shares outstanding from Yahoo, or None. Range-checked like the
    filing-based counts."""
    try:
        import yfinance as yf
        t = yf.Ticker(store_ticker)
        v = None
        try:
            v = (t.fast_info or {}).get("shares")
        except Exception:
            v = None
        if not v:
            v = (t.info or {}).get("sharesOutstanding")
        v = float(v) if v else None
        return v if v and 1e5 < v < 1e12 else None
    except Exception:
        return None


_NOT_MONEY = {"eps", "eps_total", "face_value", "_facts_found"}


def _fix_scale_errors(yearly: dict) -> dict:
    """Filings whose every amount is off by a power of ten (decided with
    Yllod, 28 Dec 2026). IRCON FY2022 filed revenue of 73.8 cr for a 7,380 cr
    year (values in lakhs with "000" added), GRAPHITE FY2022 a 100x larger
    year. EPS is per share, so it is not affected: profit / EPS gives the
    share count the amounts imply, and the company's real share count comes
    from the years where paid-up capital / face value agrees with profit /
    EPS. A year whose implied count is off by an exact power of ten
    (within 25%), and whose revenue then lines up with an adjacent year
    (within 3x after rescaling, more than 20x apart before), is rescaled:
    every amount multiplied by that power of ten. A year 20x or more away
    from BOTH adjacent years in revenue without that proof is left out.
    Changes yearly in place; returns {fiscal year: note}."""
    import math
    notes = {}
    years = sorted(y for y, d in yearly.items() if d.get("_facts_found"))

    def implied_shares(d):
        ni, ep = d.get("net_income"), d.get("eps_total") or d.get("eps")
        if ni and ep and ep != 0:
            v = abs(ni / ep)
            return v if v > 0 else None
        return None

    ref = []
    for y in years:
        d = yearly[y]
        imp = implied_shares(d)
        pu, fv = d.get("paid_up_capital"), d.get("face_value")
        if imp and pu and fv and fv > 0 and _close(imp, pu / fv, 0.25):
            ref.append(pu / fv)
    if not ref:
        imps = sorted(v for v in (implied_shares(yearly[y]) for y in years) if v)
        ref = imps[len(imps) // 2: len(imps) // 2 + 1]
    ref_sh = sorted(ref)[len(ref) // 2] if ref else None

    def neighbours(y):
        return [yearly[n]["revenue"] for n in (y - 1, y + 1)
                if n in yearly and yearly[n].get("revenue") and yearly[n].get("_facts_found")]

    for y in years:
        d = yearly[y]
        rev = d.get("revenue")
        if not rev or rev <= 0:
            continue
        nb = [r for r in neighbours(y) if r > 0]
        far = [r for r in nb if r / rev >= 20 or rev / r >= 20]
        if not far:
            continue
        imp = implied_shares(d)
        factor = None
        if ref_sh and imp:
            lg = math.log10(ref_sh / imp)
            k = round(lg)
            if k != 0 and abs(lg - k) < 0.1:          # 10**0.1 = 1.26
                f = 10.0 ** k
                if any(1 / 3 <= (rev * f) / r <= 3 for r in far):
                    factor = f
        if factor:
            for key, v in list(d.items()):
                if key in _NOT_MONEY or key.startswith("_"):
                    continue
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    d[key] = v * factor
            times = round(factor if factor > 1 else 1 / factor)
            notes[y] = (f"every amount in the filing was {times:,} times too "
                        f"{'small' if factor > 1 else 'large'} (profit / EPS gave {imp:,.0f} shares "
                        f"against {ref_sh:,.0f}); rescaled")
        elif len(nb) == 2 and len(far) == 2 and \
                ((nb[0] / rev >= 20 and nb[1] / rev >= 20) or (rev / nb[0] >= 20 and rev / nb[1] >= 20)):
            del yearly[y]
            notes[y] = ("revenue 20x or more away from both adjacent years and EPS cannot prove "
                        "a scale error; year left out")
    return notes


# ── 3) PDF + Groq fallback (only if XBRL lacked balance sheet) ─────────────────

def fetch_latest_results_pdf_url(symbol: str) -> str | None:
    url = (f"https://www.nseindia.com/api/corporate-announcements"
           f"?index=equities&symbol={_q(symbol)}")
    try:
        data = _nse_get_json(url)
    except Exception:
        return None
    rows = data if isinstance(data, list) else data.get("data", [])
    for r in rows:
        desc = (str(r.get("desc", "")) + " " + str(r.get("attchmntText", ""))).lower()
        attach = r.get("attchmntFile") or r.get("attachmentFile") or r.get("pdfLink")
        if attach and "financial result" in desc and str(attach).lower().endswith(".pdf"):
            return attach
    return None


def _pdf_groq_balance_sheet(symbol: str) -> dict | None:
    """Fallback: extract BS from the latest results PDF via Groq."""
    try:
        import pdfplumber
        pdf_url = fetch_latest_results_pdf_url(symbol)
        if not pdf_url:
            return None
        resp = _nse_get(pdf_url)
        text_parts = []
        with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
            for page in pdf.pages[:12]:
                text_parts.append(page.extract_text() or "")
        full_text = "\n".join(text_parts)

        lower = full_text.lower()
        for marker in ("statement of assets and liabilities", "balance sheet", "assets"):
            idx = lower.find(marker)
            if idx != -1:
                full_text = full_text[max(0, idx - 500):idx + 9000]
                break
        else:
            full_text = full_text[:9000]

        api_key = os.environ.get("GROQ_API_KEY", "")
        if not api_key:
            return None

        prompt = f"""Extract the most recent period's balance sheet from this Indian
financial results document. Values may be in lakhs or crores - detect from the
header and convert ALL monetary values to ABSOLUTE RUPEES (lakh=x1e5, crore=x1e7).
Use null when absent. Respond with ONLY JSON:
{{"fiscal_year": <year>, "current_assets": n, "current_liabilities": n,
"cash": n, "cpltd": n, "net_ppe": n, "long_term_investments": n,
"minority_interest": n, "total_debt": n, "total_equity": n,
"depreciation": n, "capex": n, "operating_cash_flow": n}}

DOCUMENT:
{full_text}"""

        with httpx.Client(timeout=60.0) as client:
            r = client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {api_key}"},
                json={"model": "llama-3.3-70b-versatile",
                      "max_tokens": 600, "temperature": 0.0,
                      "response_format": {"type": "json_object"},
                      "messages": [
                          {"role": "system", "content": "Respond with valid JSON only."},
                          {"role": "user",   "content": prompt}]},
            )
        if r.status_code != 200:
            return None
        parsed = json.loads(r.json()["choices"][0]["message"]["content"])
        ca = parsed.get("current_assets")
        if ca is not None and (ca < 0 or ca > 1e16):
            return None
        return parsed
    except Exception:
        return None


# ── 4) Full ingestion for one symbol ────────────────────────────────────────────

# Fields that make up a balance sheet (used to fill balance-sheet gaps)
_BS_FIELDS = ("current_assets", "current_liabilities", "cash", "net_ppe",
              "total_equity", "total_equity_incl_nci", "minority_interest",
              "cpltd", "total_debt", "long_term_investments",
              "accounts_receivable", "inventory", "accounts_payable",
              "current_investments")

_CA_PARTS = ("inventory", "current_investments", "accounts_receivable", "cash",
             "other_bank_balances", "loans_current", "other_current_financial_assets",
             "current_tax_assets", "other_current_assets")
_CL_PARTS = ("cpltd", "accounts_payable", "other_current_financial_liabilities",
             "other_current_liabilities", "provisions_current",
             "current_tax_liabilities", "deferred_govt_grants_current")


def _yfinance_years(store_ticker: str) -> dict:
    """{fy: fields} from yfinance, exact row names, every statement read by
    fiscal YEAR (not column position). Used only where no NSE filing
    covers a year, or to fill a balance sheet an NSE year lacks."""
    import yfinance as yf

    def cols_by_year(df):
        out = {}
        if df is None or df.empty:
            return out
        for col in df.columns:
            try:
                y = int(col.year)
            except Exception:
                try:
                    y = int(str(col)[:4])
                except Exception:
                    continue
            out.setdefault(y, col)
        return out

    def yv(df, cols, fy, *names):
        if df is None or df.empty or fy not in cols:
            return None
        for nm in names:
            if nm in df.index:
                try:
                    v = df.loc[nm, cols[fy]]
                    if hasattr(v, "iloc"):
                        v = v.iloc[0]
                    if v is None or str(v) == "nan":
                        continue
                    return float(v)
                except Exception:
                    continue
        return None

    inc = bal = cf = None
    for attempt in range(3):
        if attempt > 0:
            time.sleep(6 * attempt)
        t = yf.Ticker(store_ticker)
        inc, bal, cf = t.financials, t.balance_sheet, t.cashflow
        if (inc is not None and not inc.empty) or (bal is not None and not bal.empty):
            break
    icols, bcols, ccols = cols_by_year(inc), cols_by_year(bal), cols_by_year(cf)
    out = {}
    for fy in sorted(set(icols) | set(bcols), reverse=True):
        cur = yv(bal, bcols, fy, "Current Debt")
        lt  = yv(bal, bcols, fy, "Long Term Debt")
        if cur is not None or lt is not None:
            debt = (cur or 0.0) + (lt or 0.0)
        else:
            tot = yv(bal, bcols, fy, "Total Debt")
            debt = None if tot is None else tot - (yv(bal, bcols, fy, "Capital Lease Obligations") or 0.0)
        capex = yv(cf, ccols, fy, "Capital Expenditure")
        equity = yv(bal, bcols, fy, "Stockholders Equity")
        mi = yv(bal, bcols, fy, "Minority Interest")
        out[fy] = {
            "revenue":            yv(inc, icols, fy, "Total Revenue", "Operating Revenue"),
            "total_expenses":     yv(inc, icols, fy, "Total Expenses"),
            "pretax_income":      yv(inc, icols, fy, "Pretax Income"),
            "tax_provision":      yv(inc, icols, fy, "Tax Provision"),
            "net_income":         yv(inc, icols, fy, "Net Income Common Stockholders", "Net Income"),
            "net_income_total":   yv(inc, icols, fy, "Net Income Including Noncontrolling Interests"),
            "net_income_continuing": yv(inc, icols, fy, "Net Income Continuous Operations"),
            "eps":                yv(inc, icols, fy, "Basic EPS", "Diluted EPS"),
            "depreciation":       yv(inc, icols, fy, "Reconciled Depreciation")
                                  or yv(cf, ccols, fy, "Depreciation And Amortization",
                                        "Depreciation Amortization Depletion", "Depreciation"),
            "interest_expense":   yv(inc, icols, fy, "Interest Expense", "Interest Expense Non Operating"),
            "cost_of_revenue":    yv(inc, icols, fy, "Cost Of Revenue"),
            "current_assets":     yv(bal, bcols, fy, "Current Assets"),
            "current_liabilities": yv(bal, bcols, fy, "Current Liabilities"),
            "cash":               yv(bal, bcols, fy, "Cash And Cash Equivalents"),
            "current_investments": yv(bal, bcols, fy, "Other Short Term Investments"),
            "net_ppe":            yv(bal, bcols, fy, "Net PPE"),
            "total_equity":       equity,
            "total_equity_incl_nci": yv(bal, bcols, fy, "Total Equity Gross Minority Interest"),
            "minority_interest":  mi,
            "cpltd":              cur,
            "total_debt":         debt,
            "long_term_investments": yv(bal, bcols, fy, "Long Term Equity Investment",
                                        "Investments And Advances"),
            "accounts_receivable": yv(bal, bcols, fy, "Accounts Receivable", "Receivables"),
            "inventory":          yv(bal, bcols, fy, "Inventory"),
            "accounts_payable":   yv(bal, bcols, fy, "Accounts Payable", "Payables"),
            "operating_cash_flow": yv(cf, ccols, fy, "Operating Cash Flow"),
            "capex":              abs(capex) if capex is not None else None,
            "_facts_found":       0,
        }
    return out


def balance_sheet_checks(y: dict) -> str:
    """Plain-language checks on one year's balance sheet. A total DIFFERS
    from its parts only when that is proven: every part is reported and
    they do not add up, or the reported parts alone already exceed the
    total. With parts missing (every balance sheet filled from Yahoo, which
    does not report these lines) the check is "not checked". Missing parts
    used to count as zero, which called those years data errors."""
    msgs = []
    for total_key, parts, label in (("current_assets", _CA_PARTS, "current assets"),
                                    ("current_liabilities", _CL_PARTS, "current liabilities")):
        total = y.get(total_key)
        if not total:
            msgs.append(f"{label}: not reported")
            continue
        present = [k for k in parts if y.get(k) is not None]
        if len(present) < 3:
            msgs.append(f"{label}: parts not reported, not checked")
            continue
        ssum = sum(y[k] for k in present)
        diff = abs(ssum - total) / abs(total)
        missing = [k for k in parts if y.get(k) is None]
        tail = f" (not reported: {', '.join(missing)})" if missing else ""
        if not missing:
            msgs.append(f"{label} {'match' if diff <= 0.01 else 'DIFFER from'} their parts"
                        f"{'' if diff <= 0.01 else f' by {diff:.1%}'}")
        elif ssum > abs(total) * 1.01:
            msgs.append(f"{label} DIFFER from their parts: the reported parts alone exceed "
                        f"the total by {diff:.1%}{tail}")
        else:
            msgs.append(f"{label}: parts not all reported, not checked{tail}")
    mi, eq = y.get("minority_interest"), y.get("total_equity_incl_nci")
    if mi is not None and eq:
        # Total equity = owners' equity + minority interest, so minority
        # interest at or above the total means owners' equity is at or below
        # zero. That is real for companies with accumulated losses (IDEA,
        # GMRAIRPORT, INDIGO FY2023), so it is a data error only when the
        # filing's owners' equity is positive or missing (BAJAJHFL, where the
        # minority line repeated total equity).
        own = y.get("total_equity")
        if mi < eq:
            msgs.append("minority interest below total equity")
        elif own is not None and own <= 0 and abs((own + mi) - eq) <= 0.01 * max(abs(eq), 1):
            msgs.append("owners' equity negative, minority interest above total equity (real)")
        else:
            msgs.append("MINORITY INTEREST NOT BELOW TOTAL EQUITY (data error)")
    return "; ".join(msgs)


# Companies whose year end changed inside the OLD results feed, where the
# filings carry quarter dates and the changeover period cannot be detected.
# Years before the first full year on the current year end are left out.
# Decided with Yllod, 25 Dec 2026: Ambuja Cements and ACC reported
# Jan 2022 - Mar 2023 as one 15-month "FY2023" after moving from a December
# to a March year end; use FY2024 onward.
KNOWN_YEAR_END_CHANGES = {
    "AMBUJACEM": 2024,
    "ACC":       2024,
    # Decided with Yllod, 28 Dec 2026: start from the first year of the
    # business as it is today (demerger or divestment), like ACC and Ambuja.
    "SIEMENS":   2026,    # energy business demerged to Siemens Energy India in 2025;
                          # FY2025 was a 6-month changeover period
    "ASTERDM":   2024,    # GCC (Gulf) business separated; FY2023 and earlier include it
    # Decided with Yllod, 1-2 Jan 2027: HEG demerged its graphite electrode
    # business (about 99% of FY2026 revenue) into HEG Limited, effective
    # 1 Sep 2026, record date 7 Sep. The old listed company is HEG Advanced
    # Materials (HEGAM, same legal entity renamed); HEG Limited lists as
    # HEGRAPHITE. Until FY2027 results (May 2027) both are price-only rows.
    # FY2027 itself needs a look when it arrives: HEGAM's holds the graphite
    # business for April to August, HEGRAPHITE's is 7 months.
    "HEGAM":      2027,
    "HEGRAPHITE": 2027,
}
# Companies reshaped by a merger whose latest annual filing restates the
# prior year (decided with Yllod, 31 Dec 2026). The prior year is taken from
# that filing's comparative column when every core line is there and the
# year really was restated (revenue differs from the year as first filed);
# history then starts at that prior year. Otherwise the latest year is the
# first clean year, as for ACC, Ambuja and Siemens. Older years are left
# out and deleted from the store either way.
RESTATED_COMPARATIVE = {
    "COHANCE": (2026, "merger of Cohance Lifesciences and Casper Pharma into Suven "
                      "Pharmaceuticals; FY2025 restated in the FY2026 filing"),
}
COMPARATIVE_CORE = ("revenue", "total_expenses", "pretax_income", "net_income", "depreciation",
                    "interest_expense", "current_assets", "current_liabilities", "net_ppe",
                    "total_equity", "accounts_receivable", "inventory", "accounts_payable",
                    "operating_cash_flow", "capex")

# NSE's integrated XBRL filings (FY2025 on) carry the current year only: no
# prior-year column (COHANCE FY2026: 25 contexts, all FY2026 bar one fact).
# The restated year is then taken from restated_years.csv next to this file
# (Yllod, 31 Dec 2026), one row per line: symbol, fiscal_year, basis, field,
# value_cr (crore; per-share fields in rupees), source, page. Every row needs
# a source; the same gates apply (all core lines, revenue really restated).
RESTATED_YEARS_CSV = "restated_years.csv"
_RESTATED_FIELDS = (
    "revenue", "total_expenses", "pretax_income", "tax_provision", "net_income",
    "net_income_total", "net_income_continuing", "eps", "eps_total", "depreciation",
    "interest_expense", "cost_of_revenue", "current_assets", "current_liabilities", "cash",
    "net_ppe", "total_equity", "total_equity_incl_nci", "minority_interest", "cpltd",
    "total_debt", "long_term_investments", "equity_method_investments",
    "accounts_receivable", "inventory", "accounts_payable", "other_bank_balances",
    "current_investments", "cwip", "loans_current", "other_current_financial_assets",
    "other_current_assets", "current_tax_assets", "other_current_financial_liabilities",
    "other_current_liabilities", "provisions_current", "current_tax_liabilities",
    "deferred_tax_assets", "deferred_tax_liabilities", "trade_payables_noncurrent",
    "paid_up_capital", "face_value", "net_income_minority", "operating_cash_flow", "capex",
    "lease_payments", "dividends_paid")
_PER_SHARE_FIELDS = ("eps", "eps_total", "face_value")


def _restated_input(symbol: str, fy: int, basis: str):
    """(figures in rupees or None, note). Reads restated_years.csv; rows with
    an unknown field, no source or a non-numeric value reject the whole year
    (named in the note), so a half-entered year is never used."""
    import csv as _csv
    path = os.environ.get("RESTATED_YEARS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), RESTATED_YEARS_CSV)
    if not os.path.exists(path):
        return None, "no restated_years.csv"
    out, srcs, bad = {}, set(), []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in _csv.DictReader(fh):
            if (r.get("symbol") or "").strip().upper().replace(".NS", "") != symbol.upper():
                continue
            try:
                if int(str(r.get("fiscal_year")).strip()) != fy:
                    continue
            except ValueError:
                continue
            if (r.get("basis") or "").strip().lower() != basis:
                continue
            f = (r.get("field") or "").strip()
            if f not in _RESTATED_FIELDS:
                bad.append(f"unknown field '{f}'")
                continue
            if not (r.get("source") or "").strip():
                bad.append(f"{f}: no source")
                continue
            try:
                v = float(str(r.get("value_cr")).replace(",", "").strip())
            except ValueError:
                bad.append(f"{f}: value not a number")
                continue
            out[f] = v if f in _PER_SHARE_FIELDS else v * 1e7
            pg = (r.get("page") or "").strip()
            srcs.add(r["source"].strip() + (f", p. {pg}" if pg else ""))
    if bad:
        return None, "restated_years.csv rows rejected: " + "; ".join(bad[:5])
    if not out:
        return None, f"no restated_years.csv rows for FY{fy} ({basis})"
    out["_restated_source"] = " | ".join(sorted(srcs))
    return out, None


# Presentation restatements (Yllod, 2 Jan 2027): a company changed how it
# presents revenue and costs, restating only the prior year (Coal India
# FY2026: levies where it acts as principal moved into revenue and other
# expenses, FY2025 restated by retrospective regrouping). Unlike a merger,
# the earlier years are the same business on the old presentation, so they
# are kept and moved to the new one instead of dropped:
#   restated year:  the lines given in restated_years.csv replace the filed
#                   ones (the audited restated comparative);
#   earlier years:  revenue x k, total expenses + (k - 1) x revenue, where
#                   k = restated revenue / as-filed revenue of the restated
#                   year; profit, tax and every other line unchanged. This
#                   assumes the regrouped share of revenue was the same in
#                   those years (synthetic: marked in the year's source).
# The restated year must still be on the old presentation in the store
# (as-filed revenue at least 0.5% from the restated one), else nothing is
# done. {symbol: (restated fiscal year, reason)}
PRESENTATION_RESTATEMENT = {
    "COALINDIA": (2025, "levies presented as revenue and expenses from FY2026 "
                        "(retrospective regrouping, audited results FY2026 note 12)"),
}


def apply_presentation_restatement(symbol: str, basis: str, yearly: dict):
    """Pure apart from reading restated_years.csv: changes `yearly` in place.
    Returns a one-line report, or None when the company has no entry."""
    ent = PRESENTATION_RESTATEMENT.get(symbol.upper())
    if not ent:
        return None
    fy, why = ent
    rec = yearly.get(fy)
    if not rec or not rec.get("revenue"):
        return f"{why}: FY{fy} not in this run, nothing restated"
    csv_rec, note = _restated_input(symbol, fy, basis)
    if csv_rec is None:
        return f"{why}: {note}; years left as filed"
    if not csv_rec.get("revenue"):
        return f"{why}: restated_years.csv has no FY{fy} revenue; years left as filed"
    as_filed = rec["revenue"]
    k = csv_rec["revenue"] / as_filed
    if abs(k - 1) < 0.005:
        return f"{why}: FY{fy} revenue already on the new presentation; nothing to do"
    src = csv_rec.pop("_restated_source", "")
    for f, v in csv_rec.items():
        rec[f] = v
    if "total_expenses" not in csv_rec and rec.get("total_expenses") is not None:
        rec["total_expenses"] += csv_rec["revenue"] - as_filed
    rec["_source"] = f"{rec.get('_source', '')} + restated_years.csv ({', '.join(sorted(csv_rec))}: {src})"[:500]
    done = []
    for y in sorted(yearly):
        if y >= fy:
            continue
        d = yearly[y]
        r = d.get("revenue")
        if not r:
            continue
        d["revenue"] = r * k
        if d.get("total_expenses") is not None:
            d["total_expenses"] += r * (k - 1)
        d["_source"] = (f"{d.get('_source', '')} + revenue x{k:.4f} and expenses + the same "
                        f"(FY{fy} restated presentation, synthetic)")[:500]
        done.append(y)
    return (f"{why}: FY{fy} restated from restated_years.csv (revenue {as_filed / 1e7:,.2f} -> "
            f"{csv_rec['revenue'] / 1e7:,.2f} cr, k = {k:.4f}); "
            + (f"FY{', FY'.join(str(y) for y in done)} revenue x k, expenses + the same, profit unchanged (synthetic)"
               if done else "no earlier years"))


FIRST_YEAR_REASON = {
    "AMBUJACEM": "year end changed",
    "ACC":       "year end changed",
    "SIEMENS":   "energy business demerged",
    "ASTERDM":   "Gulf business separated",
    "HEGAM":     "graphite business demerged to HEG Limited (HEGRAPHITE) on 1 Sep 2026",
    "HEGRAPHITE": "new company from the HEG demerger (effective 1 Sep 2026)",
}


# Share of total income that finance costs must reach for an NBFC-format
# filer to count as a lender: the same 20% the DCF's lender test uses.
LENDER_FINANCE_COST_SHARE = 0.20


LENDER_LABELS = ("credit services", "mortgage finance")


def _lender_net_mode(yearly: dict, industry_label: str = None):
    """("bank" | "lender" | None, note) for a company's NSE years, judged on
    the latest filing and applied to every year, so one company stays on one
    revenue definition. Banks (filings with interest expended) always;
    NBFC-format filers when finance costs are at least 20% of total income
    (Bajaj Finance 35%, PFC 60%, IRFC 73%), not AMCs, brokers or holding
    companies that use the same format (HDFC AMC 0.3%, Angel One 8%, Bajaj
    Holdings 0.1%, Bajaj Finserv 19%). An NBFC-format filer labelled
    'Credit Services' or 'Mortgage Finance' is a lender whatever the share
    (decided with Yllod, 29 Dec 2026, after the refresh: SBI Card 14.8% and
    IFCI 19.5% are lenders with large fee income), the same label the DCF's
    India lender rule uses."""
    nse = [y for y in yearly if yearly[y].get("_facts_found")]
    if not nse:
        return None, None
    L = yearly[max(nse)]
    if L.get("_bank_filing"):
        return "bank", "net of interest expended (bank), every year"
    if "NBFC" in str(L.get("_file", "")).upper():
        fc, inc = L.get("interest_expense"), L.get("revenue")
        share = (fc / inc) if (fc is not None and inc) else None
        lab = str(industry_label or "").lower()
        if fc is not None and any(w in lab for w in LENDER_LABELS):
            return "lender", (f"net of finance costs (lender: '{industry_label}', finance costs "
                              + (f"{share*100:.1f}%" if share is not None else "found")
                              + f" of total income in FY{max(nse)}), every year")
        if share is not None and share >= LENDER_FINANCE_COST_SHARE:
            return "lender", (f"net of finance costs (lender: {share*100:.0f}% of total income "
                              f"in FY{max(nse)}), every year")
        return None, (f"NBFC-format filer, finance costs "
                      + (f"{share*100:.1f}%" if share is not None else "not found")
                      + " of total income: not a lender, revenue kept as filed")
    return None, None


FEE_SHARE_MIN = 0.50       # fee income / revenue from operations, latest year


def _fee_revenue(d: dict):
    """(fee income, how) for one year of an NBFC-format filer: the explicit
    fee lines (fees and commission, sale of services) when reported, else
    revenue from operations less its investment lines (interest, dividends,
    rent, fair value gains). (None, reason) when neither can be built."""
    fee = d.get("_fee_lines")
    if fee:
        return fee, "fees and commission + sale of services"
    ro, nf = d.get("_rev_ops"), d.get("_nonfee_ops")
    if ro:
        return ro - (nf or 0), "revenue from operations less interest, dividends, rent and fair value gains"
    return None, "no fee or revenue-from-operations line"


def _fee_business_mode(yearly: dict, industry_labels) -> tuple:
    """(True, note) for an asset manager filing in the NBFC format (decided
    with Yllod, 31 Dec 2026): revenue is fee income only, because the
    investments that earn the other income are added in the equity bridge;
    and the balance sheet is built from the filing, since this format has
    no current / non-current split (Yahoo's current assets had been mixed in,
    and only Yahoo's short-term slice of the investments reached the bridge:
    HDFC AMC 2,530 of 9,362 cr). Holding companies with the same label fail
    the fee-share test (their income is dividends and gains)."""
    nse = [y for y in yearly if yearly[y].get("_facts_found")]
    if not nse:
        return False, None
    L = yearly[max(nse)]
    if "NBFC" not in str(L.get("_file", "")).upper():
        return False, None
    labels = " ".join(str(x or "") for x in industry_labels).lower()
    if "asset management" not in labels:
        return False, None
    fee, _how = _fee_revenue(L)
    ro = L.get("_rev_ops") or L.get("revenue")
    share = (fee / ro) if (fee and ro) else 0
    if share < FEE_SHARE_MIN:
        return False, (f"NBFC-format asset-management label, fee income {share*100:.0f}% of "
                       f"revenue from operations: a holding company, revenue kept as filed")
    return True, (f"asset manager (NBFC format): revenue = fee income ({share*100:.0f}% of revenue "
                  f"from operations in FY{max(nse)}); balance sheet from the filing, all "
                  f"investments to the equity bridge")


def _apply_fee_business(d: dict) -> str:
    """Put one NSE year of an asset manager on fee revenue and a filing-built
    balance sheet. Working capital is the operating lines only: receivables,
    other financial and non-financial assets, current tax; payables, other
    non-financial liabilities, provisions, current tax. Left out: investments
    (all to the bridge), fixed and intangible assets, right-of-use assets,
    deferred tax, and other financial liabilities, which in this format hold
    the lease liabilities (deducted as debt in the bridge) and unclaimed
    dividends. Returns a note, or "" when the year cannot be converted."""
    fee, how = _fee_revenue(d)
    if fee is None:
        return ""
    d["revenue"] = fee
    if d.get("total_expenses") is not None and d.get("_fv_loss"):
        d["total_expenses"] = d["total_expenses"] - d["_fv_loss"]
    if d.get("_investments_all") is not None:
        d["long_term_investments"] = d["_investments_all"]
        d["current_investments"] = None
        d["other_current_financial_assets"] = d.get("_other_fin_assets")
        d["other_current_assets"] = d.get("_other_nonfin_assets")
        d["other_current_financial_liabilities"] = None
        d["other_current_liabilities"] = d.get("_other_nonfin_liab")
        d["provisions_current"] = d.get("_provisions")
        d["loans_current"] = None
        d["inventory"] = None
        ca = [d.get(k) for k in ("cash", "other_bank_balances", "accounts_receivable",
                                 "other_current_financial_assets", "other_current_assets",
                                 "current_tax_assets")]
        cl = [d.get(k) for k in ("accounts_payable", "other_current_liabilities",
                                 "provisions_current", "current_tax_liabilities")]
        d["current_assets"] = sum(v for v in ca if v is not None) if any(v is not None for v in ca) else None
        d["current_liabilities"] = sum(v for v in cl if v is not None) if any(v is not None for v in cl) else None
        d["cpltd"] = None
    d["_source"] = d.get("_source", "") + f"; revenue = fee income ({how})"
    return how


def ingest_india_own(ticker: str, basis_override: str = None, save=None) -> bool:
    """Ingest one company from NSE filings into the store.

    basis_override="standalone" with save=<function> is the sum-of-the-parts
    path (28 Dec 2026): every year on the parent's standalone filing, no
    Yahoo or PDF figures (those are consolidated), and the result handed to
    save(store_ticker, info, yearly, meta, source) instead of the main
    tables, so the consolidated record the rest of the app uses is untouched."""
    from data_store import upsert_company, upsert_statements, delete_statement_years
    import pandas as pd

    symbol = ticker.upper().replace(".NS", "")
    store_ticker = symbol + ".NS"

    # ── 1) Filings from both NSE feeds, one reporting basis ─────────────────
    try:
        all_filings = fetch_all_annual_filings(symbol)
    except NSEFeedUnavailable as e:
        print(f"  ❌ {symbol}: NSE feeds unreachable, nothing stored (stored rows kept): {e}")
        return False
    first_fy = KNOWN_YEAR_END_CHANGES.get(symbol)
    _dropped = []
    if first_fy:
        _dropped = sorted((y for y in all_filings if y < first_fy), reverse=True)
        all_filings = {y: v for y, v in all_filings.items() if y >= first_fy}
        if _dropped:
            print(f"  {FIRST_YEAR_REASON.get(symbol, 'year end changed')}: FY{first_fy} onward only; "
                  f"left out FY{_dropped}")
    years = sorted(all_filings.keys(), reverse=True)[:6]
    basis, basis_note = choose_basis(all_filings, years)
    if basis_override:
        basis, basis_note = basis_override, f"{basis_override} requested (sum of the parts)"
    if not years and first_fy and _dropped:
        print(f"  {symbol}: no annual filing from FY{first_fy} yet")
    elif not years:
        print(f"  ⚠ {symbol}: NSE answered with no annual filings for this symbol (check the NSE "
              f"symbol is right; otherwise a new listing or BSE-only), trying yfinance only")
    else:
        print(f"  basis: {basis}" + (f" ({basis_note})" if basis_note else ""))

    yearly: dict = {}
    short_years = set()       # years whose filing is not a full year
    for fy in years:
        rec = all_filings[fy][basis]
        if rec is None:
            print(f"  FY{fy}: no {basis} filing, year left out")
            continue
        tried = []
        for k, cand in enumerate([rec] + list(rec.get("alternatives") or [])):
            period_end = _parse_date(cand["to_date"])
            try:
                resp = _nse_get(cand["xbrl"])
                if cand["source"] == "nse_integrated":
                    days = xbrl_duration_days(resp.content)
                    if days is not None and days < 330:
                        tried.append(f"filing covers {days} days, not a full year")
                        continue
                data = extract_financials_from_xbrl(resp.content, period_end)
                # Insurers file their own formats (life "_LI_", general "_GI_"),
                # whose dividends-paid line is 0 even when dividends are paid
                # (HDFC Life, ICICI Lombard FY2026): stored as not reported.
                if any(k in str(cand["xbrl"]).upper() for k in ("_LI_", "_GI_", "INSURANCE")):
                    data["_format"] = "insurer"
                    if data.get("dividends_paid") == 0:
                        data["dividends_paid"] = None
                if data.get("revenue"):
                    data["_source"] = cand["source"]
                    data["_basis"] = basis
                    data["_file"] = str(cand["xbrl"])
                    data["_period_end"] = period_end
                    _f = cand.get("filed")
                    data["_filed"] = _f.date() if isinstance(_f, datetime) and _f.year > 1900 else None
                    if data.get("net_npa") is not None:
                        data["npa_basis"] = f"{basis} filing"
                    yearly[fy] = data
                    if data.get("_format", "corporate") != "corporate":
                        # Banks, NBFCs and insurers do not split current and
                        # non-current, so "current assets" is never there.
                        bs_flag = (f"{data['_format']} format, equity "
                                   + ("found" if data.get("total_equity") else "NOT found"))
                    else:
                        bs_flag = "BS ok" if data.get("current_assets") else "no balance sheet in filing"
                    print(f"  FY{fy}: rev={data['revenue']:.3e} ({data['_facts_found']} facts, "
                          f"{bs_flag}, {basis}, {cand['source']})"
                          + (f" [earlier filing used: {'; '.join(tried)}]" if k else ""))
                    if data.get("_profit_note"):
                        print(f"  ⚠ FY{fy}: {data['_profit_note']}")
                    break
                tried.append(f"no revenue fact ({data['_facts_found']} facts)")
            except Exception as e:
                tried.append(f"XBRL failed ({e})")
            finally:
                if _nse_cache_read(cand["xbrl"], immutable=True) is None:
                    time.sleep(1.0)
        if fy not in yearly:
            if any("not a full year" in t for t in tried):
                short_years.add(fy)
            print(f"  ⚠ FY{fy}: no usable filing ({'; '.join(tried)})")

    # Whole filings at the wrong scale (every amount 100x off): rescaled
    # when the filing's EPS proves the factor, otherwise left out.
    for fy, note in _fix_scale_errors(yearly).items():
        print(f"  ⚠ FY{fy}: {note}")
        if fy not in yearly:
            short_years.add(fy)       # rejected: deleted from the store below

    # Restated prior year from the latest filing (mergers; 31 Dec 2026)
    _rc = RESTATED_COMPARATIVE.get(symbol)
    if _rc and not basis_override and _rc[0] in yearly:
        _src_fy, _why = _rc
        _prev_fy = _src_fy - 1
        _as_filed = (yearly.get(_prev_fy) or {}).get("revenue")
        _decision, _detail = None, ""
        _cmp, _missing, _from, _why_xbrl = {}, list(COMPARATIVE_CORE), "filing", ""
        try:
            _rec = all_filings[_src_fy][basis]
            _cmp = extract_financials_from_xbrl(_nse_get(yearly[_src_fy]["_file"]).content,
                                                _parse_date(_rec["to_date"]), comparative=True)
            _missing = [k for k in COMPARATIVE_CORE if not _cmp.get(k)]
            if len(_missing) == len(COMPARATIVE_CORE):
                _why_xbrl = "the filing has no prior-year column"
            elif _missing:
                _why_xbrl = f"comparative column lacks {', '.join(_missing)}"
        except Exception as e:
            _why_xbrl = f"comparative column could not be read ({str(e)[:80]})"
        if _missing:
            # Documented restated year (results or annual report), 31 Dec 2026
            _csv, _csv_note = _restated_input(symbol, _prev_fy, basis)
            if _csv is not None:
                _csv_missing = [k for k in COMPARATIVE_CORE if _csv.get(k) is None]
                if _csv_missing:
                    _csv_note = f"restated_years.csv lacks {', '.join(_csv_missing)}"
                else:
                    _cmp, _missing, _from = _csv, [], "restated_years.csv"
            if _missing:
                _decision, _detail = "first_clean", "; ".join(x for x in (_why_xbrl, _csv_note) if x)
        if _decision is None:
            if _as_filed and abs(_cmp["revenue"] / _as_filed - 1) < 0.01:
                _decision, _detail = "first_clean", (f"restated revenue ({_from}) equals FY"
                                                     f"{_prev_fy} as first filed: not restated")
            else:
                _decision = "restated"
                _detail = (f"{_from}: revenue {_cmp['revenue']:.4e}"
                           + (f" vs {_as_filed:.4e} as first filed" if _as_filed else ""))
        if _decision == "restated":
            if _from == "filing":
                _cmp.update({"_source": yearly[_src_fy]["_source"] + " (restated comparative)",
                             "_basis": basis, "_file": yearly[_src_fy]["_file"] + "#prior-year"})
            else:
                _rsrc = _cmp.pop("_restated_source", "")
                _cmp.update({"_source": "restated_years.csv (restated)", "_basis": basis,
                             "_file": f"restated_years.csv: {_rsrc}"[:500]})
            yearly[_prev_fy] = _cmp
            first_fy = _prev_fy
            print(f"  {_why}: FY{_prev_fy} restated ({_detail}); FY{_prev_fy} onward only")
        else:
            first_fy = _src_fy
            print(f"  {_why}: FY{_src_fy} is the first clean year ({_detail}); FY{_src_fy} onward only")
        for _y in [y for y in yearly if y < first_fy]:
            yearly.pop(_y)

    # Banks whose consolidated filing reports no NPAs: the same year's
    # standalone filing (bank-level NPAs, as brokers use them; decided with
    # Yllod, 29 Dec 2026).
    if basis == "consolidated" and not basis_override:
        from_sa = []
        for fy in sorted(yearly, reverse=True):
            d = yearly[fy]
            if not d.get("_bank_filing") or d.get("net_npa") is not None:
                continue
            sa = (all_filings.get(fy) or {}).get("standalone")
            if not sa:
                continue
            try:
                sresp = _nse_get(sa["xbrl"])
                sd = extract_financials_from_xbrl(sresp.content, _parse_date(sa["to_date"]))
                if sd.get("net_npa") is not None:
                    d["net_npa"], d["gross_npa"] = sd["net_npa"], sd.get("gross_npa")
                    d["npa_basis"] = "standalone filing"
                    from_sa.append(fy)
            except Exception as e:
                print(f"  FY{fy}: standalone filing for NPAs failed ({str(e)[:80]})")
            finally:
                if _nse_cache_read(sa["xbrl"], immutable=True) is None:
                    time.sleep(1.0)
        if from_sa:
            print(f"  NPAs: consolidated filing reports none; standalone filing used for FY{from_sa}")

    # Net revenue for lenders (decided with Yllod, 28-29 Dec 2026): interest
    # paid comes out of revenue and expenses, so revenue is net interest
    # income + other income, as Indian brokers and the banks themselves
    # report it, and profit is unchanged.
    # Detailed industry for the DCF's industry beta. Industries rarely
    # change, so the stored labels are reused for 90 days instead of calling
    # NSE and Yahoo on every nightly run.
    ind_yahoo = ind_nse_basic = None
    try:
        from data_store import get_industry_details
        cached = get_industry_details(store_ticker)
    except Exception:
        cached = None
    if cached and (cached.get("yahoo") or cached.get("nse_basic")) and cached.get("fresh"):
        ind_yahoo, ind_nse_basic = cached.get("yahoo"), cached.get("nse_basic")
        print(f"  industry (stored): yahoo={ind_yahoo!r} nse={ind_nse_basic!r}")
    else:
        det = fetch_industry_details(symbol)
        ind_yahoo, ind_nse_basic = det["yahoo"], det["nse_basic"]
        print(f"  industry (fetched): yahoo={ind_yahoo!r} nse={ind_nse_basic!r}"
              + (f" | not found: {det['errors']}" if det["errors"] else ""))
    net_mode, net_note = _lender_net_mode(yearly, ind_yahoo)
    if net_note:
        print(f"  revenue: {net_note}")
    if net_mode:
        no_interest = []
        for fy in sorted(yearly, reverse=True):
            d = yearly[fy]
            paid = d.get("interest_expense")
            if paid is None:
                no_interest.append(fy)
                continue
            d["revenue"] = d["revenue"] - paid
            if d.get("total_expenses") is not None:
                d["total_expenses"] = d["total_expenses"] - paid
            d["_source"] = d.get("_source", "") + "; revenue net of interest paid"
        for fy in no_interest:
            # Without the interest paid the year cannot be put on the same
            # definition: left out (and deleted from the store below).
            del yearly[fy]
            short_years.add(fy)
        if no_interest:
            print(f"  ⚠ FY{no_interest}: no interest paid in the filing, so the year cannot be "
                  f"put on net revenue; left out")
    fee_mode, fee_note = (False, None) if net_mode else _fee_business_mode(yearly, (ind_yahoo, ind_nse_basic))
    if fee_note:
        print(f"  revenue: {fee_note}")
    if fee_mode:
        no_fee = []
        for fy in sorted(yearly, reverse=True):
            if not yearly[fy].get("_facts_found"):
                continue
            if not _apply_fee_business(yearly[fy]):
                no_fee.append(fy)
        for fy in no_fee:
            del yearly[fy]
            short_years.add(fy)
        if no_fee:
            print(f"  ⚠ FY{no_fee}: no fee or revenue-from-operations line, so the year cannot be "
                  f"put on fee revenue; left out")

    # ── 2) yfinance: only for years no NSE filing covers, or to fill a
    #    balance sheet an NSE year lacks. yfinance reports consolidated
    #    figures, so it is not used for standalone-basis companies (that
    #    would mix bases), unless NSE has nothing at all. ──────────────────
    needs_years = len(yearly) < 5
    needs_bs = any(not y.get("current_assets") for y in yearly.values())
    yf_allowed = ((basis == "consolidated") or not yearly) and not basis_override
    if yf_allowed and (needs_years or needs_bs):
        try:
            yfy = _yfinance_years(store_ticker)
            added, filled, refused = [], [], []
            for fy in sorted(yfy, reverse=True):
                d = yfy[fy]
                if fy in short_years or (first_fy and fy < first_fy):
                    # The filing showed this year is a changeover period (or
                    # it is before a known year-end change): Yahoo's figure
                    # for it would not be a comparable 12-month year.
                    refused.append(fy)
                    continue
                if fy not in yearly and (net_mode or fee_mode):
                    # Yahoo's revenue definition for a lender cannot be matched
                    # to net revenue (nor an asset manager's to fee income),
                    # so it would mix definitions.
                    refused.append(fy)
                    continue
                if fy not in yearly:
                    if len(yearly) < 6 and d.get("revenue"):
                        d["_source"] = "yfinance"
                        d["_basis"] = "consolidated (yfinance)"
                        yearly[fy] = d
                        added.append(fy)
                elif (not yearly[fy].get("current_assets") and d.get("current_assets")
                      and not fee_mode):
                    # never for an asset manager: Yahoo's current assets and
                    # short-term investments do not fit its filing-built
                    # balance sheet (31 Dec 2026)
                    for k in _BS_FIELDS:
                        if yearly[fy].get(k) is None and d.get(k) is not None:
                            yearly[fy][k] = d[k]
                    yearly[fy]["_source"] += " + yfinance balance sheet"
                    filled.append(fy)
            if added:
                print(f"  yfinance: added FY{sorted(added, reverse=True)}")
            if refused:
                print(f"  yfinance: not used for FY{sorted(refused, reverse=True)} "
                      + ("(lender: Yahoo's revenue is not on the net definition)" if net_mode
                         else "(asset manager: Yahoo's revenue is not fee income)" if fee_mode
                         else "(short or pre-change year)"))
            if filled:
                print(f"  yfinance: balance sheet filled for FY{sorted(filled, reverse=True)}")
        except Exception as e:
            print(f"  yfinance merge skipped ({e})")
    elif not yf_allowed and (needs_years or needs_bs):
        print(f"  yfinance not used: {basis} basis (yfinance is consolidated)")

    if not yearly:
        if first_fy:
            # A company whose business today has no annual year yet (a
            # demerger): keep it as a price-only row, so prices, signatures
            # and news are tracked, and remove years from the earlier
            # business (they describe a different company).
            try:
                import data_store as _ds
                n_del = delete_statement_years(store_ticker, before=first_fy)
                how = _ds.ensure_price_only_company(store_ticker, "india", symbol,
                                                    FIRST_YEAR_REASON.get(symbol))
                print(f"  {symbol}: no annual year from FY{first_fy} yet "
                      f"({FIRST_YEAR_REASON.get(symbol, 'first year of the current business')}); "
                      f"price-only row {how}"
                      + (f", {n_del} earlier year(s) removed" if n_del else ""))
            except Exception as e:
                print(f"  {symbol}: could not set the price-only row ({e})")
            return False
        print(f"  ❌ {symbol}: no usable years from NSE or yfinance")
        return False

    got_years = sorted(yearly.keys(), reverse=True)
    cols = [str(y) for y in got_years]
    latest = got_years[0]

    # If the latest year lacks balance-sheet facts, try the PDF+Groq fallback
    if yearly[latest].get("_format", "corporate") != "corporate":
        pass   # financial formats never report current assets; see bs_flag above
    elif not yearly[latest].get("current_assets") and basis_override:
        print(f"  {symbol}: latest {basis} filing lacks a balance sheet; PDF fallback "
              f"not used (it reads the consolidated results)")
    elif not yearly[latest].get("current_assets"):
        print(f"  {symbol}: latest filing lacks a balance sheet, trying PDF fallback...")
        bs = _pdf_groq_balance_sheet(symbol)
        if bs:
            for k in ("current_assets", "current_liabilities", "cash", "cpltd",
                      "net_ppe", "long_term_investments", "minority_interest",
                      "total_debt", "depreciation", "capex", "operating_cash_flow"):
                if yearly[latest].get(k) is None and bs.get(k) is not None:
                    yearly[latest][k] = bs[k]
            yearly[latest]["_source"] = yearly[latest].get("_source", "") + " + PDF balance sheet"
            print(f"  PDF fallback merged")

    # ── 3) Checks, logged and stored per year ───────────────────────────────
    # Presentation restatement (Coal India; 2 Jan 2027): after every
    # source has added its years (Yahoo years too are moved to the new basis)
    if not basis_override:
        _pr = apply_presentation_restatement(symbol, basis, yearly)
        if _pr:
            print(f"  {_pr}")

    meta = {}
    for y in got_years:
        chk = balance_sheet_checks(yearly[y])
        meta[y] = {"filing_basis": yearly[y].get("_basis"),
                   "source": yearly[y].get("_source"),
                   "data_checks": chk,
                   "npa_basis": yearly[y].get("npa_basis")}
        if "DIFFER" in chk or "data error" in chk:
            print(f"  ⚠ FY{y} checks: {chk}")

    def row(field):
        return [yearly[y].get(field) for y in got_years]

    # New rows go AFTER the existing ones: several endpoints find rows by
    # the first label CONTAINING a phrase ("net income", "current assets").
    income_df = pd.DataFrame({
        "Total Revenue":           row("revenue"),
        "Total Expenses":          row("total_expenses"),
        "Pretax Income":           row("pretax_income"),
        "Tax Provision":           row("tax_provision"),
        "Net Income":              row("net_income"),
        "Interest Expense":        row("interest_expense"),
        "Reconciled Depreciation": row("depreciation"),
        "Cost Of Revenue":         row("cost_of_revenue"),
        "Operating Income":        [None] * len(got_years),
        "EBIT":                    [None] * len(got_years),
        "Net Income Including Noncontrolling Interests": row("net_income_total"),
        "Net Income Continuing Operations":              row("net_income_continuing"),
    }, index=cols).T

    balance_df = pd.DataFrame({
        "Total Current Assets":              row("current_assets"),
        "Total Current Liabilities":         row("current_liabilities"),
        "Cash And Cash Equivalents":         row("cash"),
        "Current Portion Of Long Term Debt": row("cpltd"),
        "Net PPE":                           row("net_ppe"),
        "Long Term Investments":             row("long_term_investments"),
        "Equity Accounted Holdings":         row("equity_method_investments"),
        "Minority Interest":                 row("minority_interest"),
        "Total Debt":                        row("total_debt"),
        "Total Stockholders Equity":         row("total_equity"),
        "Accounts Receivable":               row("accounts_receivable"),
        "Inventory":                         row("inventory"),
        "Accounts Payable":                  row("accounts_payable"),
        "Total Equity Gross Minority Interest": row("total_equity_incl_nci"),
        "Other Bank Balances":               row("other_bank_balances"),
        "Current Investments":               row("current_investments"),
        "Capital Work In Progress":          row("cwip"),
        "Current Loans":                     row("loans_current"),
        "Other Current Financial Assets":    row("other_current_financial_assets"),
        "Other Current Assets":              row("other_current_assets"),
        "Current Tax Assets":                row("current_tax_assets"),
        "Other Current Financial Liabilities": row("other_current_financial_liabilities"),
        "Other Current Liabilities":         row("other_current_liabilities"),
        "Current Provisions":                row("provisions_current"),
        "Current Tax Liabilities":           row("current_tax_liabilities"),
        "Deferred Tax Assets":               row("deferred_tax_assets"),
        "Deferred Tax Liabilities":          row("deferred_tax_liabilities"),
        "Non Current Trade Payables":        row("trade_payables_noncurrent"),
        "Gross NPA":                         row("gross_npa"),
        "Net NPA":                           row("net_npa"),
    }, index=cols).T

    cashflow_df = pd.DataFrame({
        "Depreciation Amortization": row("depreciation"),
        "Capital Expenditure":       row("capex"),
        "Operating Cash Flow":       row("operating_cash_flow"),
        "Lease Payments":            row("lease_payments"),
        "Dividends Paid":            row("dividends_paid"),
    }, index=cols).T

    # ── 4) Company info ─────────────────────────────────────────────────────
    # Balance-sheet figures come from the latest year that HAS a balance sheet
    bs_year = next((y for y in got_years if yearly[y].get("current_assets")), latest)
    L = yearly[bs_year]

    # Share count: paid-up capital / face value is the filed share count.
    # The old method (net income / EPS) divided TOTAL profit (including
    # minority holders, and for yfinance years continuing profit only) by
    # EPS, which misstated the share count.
    shares, shares_basis, shares_as_of = None, None, None
    for y in got_years:
        pu, fv = yearly[y].get("paid_up_capital"), yearly[y].get("face_value")
        if pu and fv and fv > 0 and 1e5 < pu / fv < 1e12:
            shares, shares_basis = pu / fv, f"paid-up capital / face value, FY{y}"
            # as of the balance-sheet date of that filing (3 Jan 2027): splits
            # and bonuses with a later ex-date are applied by the DCF
            shares_as_of = yearly[y].get("_period_end")
            break
    if shares is None:
        for y in got_years:
            ni, ep = yearly[y].get("net_income"), yearly[y].get("eps_total") or yearly[y].get("eps")
            if ni and ep:
                cand = ni / ep
                if 1e5 < abs(cand) < 1e12:
                    shares, shares_basis = abs(cand), f"parent net income / basic EPS, FY{y}"
                    # EPS is restated for a split or bonus between the year
                    # end and the approval of the accounts (Ind AS 33 para
                    # 64), so this count is as of the filing, not the year end
                    shares_as_of = yearly[y].get("_filed") or yearly[y].get("_period_end")
                    break
    # Insurer filings carry neither a face value nor an EPS tag, and
    # BSE-only companies (ABBOTINDIA, MCX) have no NSE filing at all:
    # Yahoo's share count is used then (decided with Yllod, 28 Dec 2026).
    # If Yahoo has none either, the stored count is kept (upsert_company
    # never overwrites a count with empty).
    if shares is None:
        ysh = _yahoo_share_count(store_ticker)
        if ysh:
            shares, shares_basis = ysh, "Yahoo share count (none in the filings)"
            shares_as_of = date.today()          # Yahoo's count is current
    # Cross-check where both are available for the same year
    y0 = got_years[0]
    pu, fv = yearly[y0].get("paid_up_capital"), yearly[y0].get("face_value")
    ni, ep = yearly[y0].get("net_income"), yearly[y0].get("eps_total")
    if pu and fv and ni and ep:
        alt = ni / ep
        if abs(alt - pu / fv) / (pu / fv) > 0.10:
            print(f"  ⚠ share count check: paid-up/face {pu / fv:,.0f} vs net income/EPS {alt:,.0f}")

    eps_best = next((yearly[y]["eps"] for y in got_years if yearly[y].get("eps")), None)

    cash_total = sum(v for v in (L.get("cash"), L.get("other_bank_balances"),
                                 L.get("current_investments")) if v is not None) or L.get("cash")

    sector, industry = fetch_nse_sector(symbol)

    info = {
        "longName":          symbol,
        "sector":            sector,
        "industry":          industry,
        "sharesOutstanding": shares,
        "_shares_as_of":     shares_as_of,
        "beta":              1.0,
        "totalDebt":         L.get("total_debt"),
        "totalCash":         cash_total,
        "bookValue":         None,
        "trailingEps":       eps_best,
        "_cik":              None,
        "_industry_yahoo":     ind_yahoo,
        "_industry_nse_basic": ind_nse_basic,
    }
    if shares:
        eq = next((yearly[y]["total_equity"] for y in got_years if yearly[y].get("total_equity")), None)
        if eq:
            info["bookValue"] = eq / shares
    print(f"  shares: {shares:,.0f} ({shares_basis})" if shares else "  shares: not found")

    xbrl_years = sum(1 for y in got_years if yearly[y].get("_facts_found", 0) > 0)
    if xbrl_years == len(got_years):
        src = "nse_xbrl_pipeline"
    elif xbrl_years > 0:
        src = "nse_xbrl+yfinance"
    else:
        src = "yfinance (no NSE XBRL yet)"
    if save is not None:
        save(store_ticker, info, {y: yearly[y] for y in got_years}, meta, src)
        print(f"  ✅ {symbol}: saved {len(got_years)} yrs ({basis}; {xbrl_years} from NSE XBRL) "
              f"to the standalone table")
        return True
    upsert_company(info, store_ticker, "india", src)
    upsert_statements(store_ticker, income_df, balance_df, cashflow_df, meta=meta)
    # Old rows with no source that this run did not write (decided 28 Dec
    # 2026). Years with a source are kept even when this run missed them.
    try:
        from data_store import delete_unsourced_years
        gone = delete_unsourced_years(store_ticker, got_years)
        if gone:
            print(f"  store: removed old unsourced year(s) FY{gone}")
    except Exception as e:
        print(f"  store: could not check old unsourced years ({e})")
    # Years on the other reporting basis that this run did not write (new
    # basis rule, 28 Dec 2026): one company, one basis.
    try:
        from data_store import delete_other_basis_years
        gone = delete_other_basis_years(store_ticker, basis, got_years)
        if gone:
            print(f"  store: removed FY{gone} stored on the other basis (this run: {basis})")
    except Exception as e:
        print(f"  store: could not check years on the other basis ({e})")
    # Years this run deliberately rejected (short changeover years, years
    # before a known year-end change) are removed from the store: upserts
    # never delete, so they would otherwise stay from earlier runs. A year
    # that is only missing from this run is never deleted.
    _reject = sorted(y for y in short_years if y not in yearly)
    if _reject or first_fy:
        try:
            n_del = delete_statement_years(store_ticker, years=_reject, before=first_fy)
            if n_del:
                print(f"  store: removed {n_del} rejected year(s)"
                      + (f" before FY{first_fy}" if first_fy else "")
                      + (f"; short FY{_reject}" if _reject else ""))
        except Exception as e:
            print(f"  store: could not remove rejected years ({e})")
    print(f"  ✅ {symbol}: stored {len(got_years)} yrs ({basis}; "
          f"{xbrl_years} from NSE XBRL)")
    return True


# ── Standalone test ─────────────────────────────────────────────────────────────
# ── Half-year balance sheet (2 Jan 2027, decided with Yllod on 1 Jan) ──────
# The September integrated filing carries a full balance sheet at 30 Sep for
# non-financial companies (probe of 1 Jan: 52-61 facts in the OneI context,
# every equity-bridge line on the consolidated filing). The DCF takes its
# equity bridge and share count from it when it is newer than the annual
# balance sheet; banks take only the share count. Only balance-sheet lines
# are kept: the duration facts in the filing cover both the quarter and the
# half-year, so a revenue read here could be either.
HALF_YEAR_LINES = (
    "cash", "other_bank_balances", "current_investments", "loans_current",
    "long_term_investments", "equity_method_investments", "total_debt", "cpltd",
    "minority_interest", "total_equity", "total_equity_incl_nci",
    "trade_payables_noncurrent", "paid_up_capital", "current_assets",
    "current_liabilities", "accounts_receivable", "inventory", "accounts_payable",
    "net_ppe", "cwip", "other_current_financial_assets", "other_current_assets",
    "current_tax_assets", "other_current_financial_liabilities",
    "other_current_liabilities", "provisions_current", "current_tax_liabilities")


def half_year_filings(symbol: str) -> list:
    """Quarterly integrated filings (every quarter end, 3 Jan 2027; was 30
    Sep only): [(period_end, basis, xbrl url, filed timestamp)], newest
    first. Which of them carries a balance sheet depends on the company's
    year end (30 Sep for March, 30 Jun for December); ingest_half_year reads
    the newest that does."""
    from urllib.parse import urlencode
    params = {"index": "equities", "type": "Integrated Filing- Financials",
              "page": 1, "size": 100, "symbol": symbol}
    data = _nse_get_json("https://www.nseindia.com/api/integrated-filing-results?"
                         + urlencode(params))
    rows = data if isinstance(data, list) else ((data or {}).get("data") or [])
    out = []
    for r in rows:
        if not _is_xbrl_url(r.get("xbrl")):
            continue
        d = _parse_date(str(r.get("qe_Date", "")))
        if d and (d.month, d.day) in ((3, 31), (6, 30), (9, 30), (12, 31)):
            out.append((d, _basis_of(r.get("consolidated")), r["xbrl"].strip(),
                        _row_ts(r.get("broadcast_Date") or r.get("creation_Date")
                                or r.get("revised_Date"))))
    out.sort(key=lambda x: (x[0], x[3] or 0), reverse=True)
    return out


def read_half_year(xml_bytes: bytes, period_end: date) -> dict:
    """{'lines': {store column: rupees}, 'shares': paid-up / face value,
    'missing': [bridge lines not found]} from one September filing."""
    f = extract_financials_from_xbrl(xml_bytes, period_end)
    lines = {k: f.get(k) for k in HALF_YEAR_LINES if f.get(k) is not None}
    pu, fv = f.get("paid_up_capital"), f.get("face_value")
    shares = (pu / fv) if (pu and fv and fv > 0) else None
    need = ("cash", "total_debt", "total_equity", "minority_interest")
    return {"lines": lines, "shares": shares, "face_value": fv,
            "missing": [k for k in need if k not in lines]}


def read_ytd_revenue(xml_bytes: bytes, period_end: date) -> dict:
    """Revenue for the year to date and for the quarter in one quarterly
    filing (3 Jan 2027, for the broker forecast check). The year to date is
    the LONGEST dated duration context ending at period_end, the quarter the
    shortest; each is read with the same revenue rules as the annual read.
    Returns {'ytd_revenue', 'ytd_days', 'quarter_revenue', 'quarter_days'},
    values None when the filing does not allow a sure read (no dated
    contexts, or a year-to-date figure below the quarter's)."""
    out = {"ytd_revenue": None, "ytd_days": None, "quarter_revenue": None, "quarter_days": None}
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return out
    spans = {}
    for el in root.iter():
        if _local(el.tag) != "context":
            continue
        st = en = None
        for ch in el.iter():
            lc = _local(ch.tag)
            if lc == "startdate":
                st = _parse_date(ch.text)
            elif lc == "enddate":
                en = _parse_date(ch.text)
        if st and en and en == period_end:
            spans[el.get("id")] = (en - st).days + 1
    if not spans:
        return out
    # segment contexts share the dates: keep the context with the most
    # facts for each length
    from collections import Counter
    counts = Counter(el.get("contextRef") for el in root.iter() if el.get("contextRef") in spans)
    by_len = {}
    for cid, d in spans.items():
        if d not in by_len or counts.get(cid, 0) > counts.get(by_len[d], 0):
            by_len[d] = cid
    long_d, short_d = max(by_len), min(by_len)
    ytd = extract_financials_from_xbrl(xml_bytes, period_end, dur_ctx=by_len[long_d]).get("revenue")
    qtr = extract_financials_from_xbrl(xml_bytes, period_end, dur_ctx=by_len[short_d]).get("revenue")
    if ytd is not None and qtr is not None and ytd < qtr * 0.999:
        return out
    out.update(ytd_revenue=ytd, ytd_days=long_d, quarter_revenue=qtr, quarter_days=short_d)
    return out


HALF_YEAR_SHARE_TOL = 0.15      # Yllod, 2 Jan 2027
HALF_YEAR_MAX_TRIES = 3         # newest quarterly filings read per company


def check_half_year_shares(shares, annual, yahoo_fn):
    """(shares or None, note). The interim count is kept when within 15% of
    the annual count or of Yahoo's current count (Yahoo asked only when the
    annual count does not agree). A count off by more from both is a
    misread (paid-up capital or face value in the wrong scale: BAJAJFINSV
    0.01 cr, GODREJPROP 1.00 cr on 2 Jan 2027) and is not stored, so the DCF
    keeps the annual count. A real bonus or split since the year end moves
    Yahoo's count too, so it passes."""
    if not shares or shares <= 0:
        return None, "no share count in the filing"
    if annual and abs(shares / annual - 1) <= HALF_YEAR_SHARE_TOL:
        return shares, None
    yh = None
    try:
        yh = yahoo_fn()
    except Exception:
        yh = None
    if yh and abs(shares / yh - 1) <= HALF_YEAR_SHARE_TOL:
        return shares, None
    ref = "; ".join(x for x in (f"annual {annual / 1e7:,.2f} cr" if annual else "",
                                f"Yahoo {yh / 1e7:,.2f} cr" if yh else "") if x) or "no reference count"
    return None, (f"filing gives {shares / 1e7:,.2f} cr shares, more than "
                  f"{HALF_YEAR_SHARE_TOL:.0%} from {ref}: not stored, annual count kept")


def ingest_half_year(symbol: str, basis: str = None, dry_run: bool = False):
    """Latest interim balance sheet on the company's stored basis: the
    newest quarterly filing (of the last HALF_YEAR_MAX_TRIES) that holds a
    balance sheet and covers part of a year (30 Sep for March year ends,
    30 Jun for December year ends). Stores the year-to-date length and a
    checked share count. Returns a one-line report; saves unless dry_run."""
    sym = symbol.upper().replace(".NS", "")
    annual, annual_as_of = None, None
    try:
        import data_store as _ds
        got = _ds.get_from_store(sym, "india")
        info0 = got[0] if got else {}
        # the FILED count and its date: the store read moves the count to
        # today's basis, but the interim is compared at its own date
        annual = info0.get("_shares_raw", info0.get("sharesOutstanding"))
        annual_as_of = info0.get("_shares_raw_as_of", info0.get("_shares_as_of"))
        if basis is None:
            fb = info0.get("_filing_basis") or {}
            latest = max(fb) if fb else None
            basis = (str(fb.get(latest) or "").lower().split("(")[0].strip() or None) if latest else None
    except Exception:
        pass
    if basis not in ("consolidated", "standalone"):
        return f"{sym}: no stored annual basis, skipped"
    cands = [c for c in half_year_filings(sym) if c[1] == basis]
    if not cands:
        return f"{sym}: no {basis} quarterly filing on NSE"
    tried = []
    for d, _b, url, _ts in cands[:HALF_YEAR_MAX_TRIES]:
        xml = _nse_get(url).content
        ytd = xbrl_duration_days(xml)
        if ytd is not None and ytd >= 350:
            tried.append(f"{d} covers a full year")
            continue
        got = read_half_year(xml, d)
        if not got["lines"].get("total_equity"):
            tried.append(f"{d} has no balance sheet")
            continue
        if ytd is None:
            tried.append(f"{d} gives no year-to-date dates")
            continue
        break
    else:
        return f"{sym}: no interim balance sheet in the latest {basis} filings ({'; '.join(tried)})"
    # Like for like (3 Jan 2027): the annual count moved by splits and
    # bonuses between its date and the interim date, Yahoo's current count
    # moved back by those after the interim date.
    f_before, f_after = 1.0, 1.0
    try:
        import data_store as _ds
        for _d, r in (_ds.splits_after(sym, annual_as_of, "india", upto=d) if annual_as_of else []):
            f_before *= r
        for _d, r in _ds.splits_after(sym, d, "india"):
            f_after *= r
    except Exception:
        pass
    _yh = lambda: (lambda v: v / f_after if v else v)(_yahoo_share_count(sym + ".NS"))
    shares, note = check_half_year_shares(got["shares"], annual * f_before if annual else annual, _yh)
    if not dry_run:
        import data_store as _ds
        _ds.save_half_year(sym, d, basis, got["lines"], shares, url,
                           INDIA_PIPELINE_BUILD[:11], ytd_days=int(ytd), shares_note=note)
    L = got["lines"]
    cr = lambda k: (f"{L[k] / 1e7:,.0f}" if k in L else "-")
    months = round(ytd / 30.44)
    return (f"{sym}: {basis} {d} ({months} months into the year): "
            + (f"shares {shares / 1e7:,.2f} cr, " if shares else "shares -, ")
            + f"cash {cr('cash')}, debt {cr('total_debt')}, minority {cr('minority_interest')}, "
            f"equity {cr('total_equity')} (Rs cr)"
            + (f"; missing {', '.join(got['missing'])}" if got["missing"] else "")
            + (f"; SHARES: {note}" if note and got["shares"] else "")
            + (f"; skipped {'; '.join(tried)}" if tried else "")
            + ("  [dry run, nothing written]" if dry_run else ""))


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] in ("halfyear", "halfyear-all"):
        # python india_data_pipeline.py halfyear TORNTPHARM [TCS ...] [--dry-run]
        # python india_data_pipeline.py halfyear-all [--dry-run]
        dry = "--dry-run" in sys.argv
        if sys.argv[1] == "halfyear":
            syms = [a for a in sys.argv[2:] if not a.startswith("--")]
        else:
            import data_store as _ds
            with _ds._conn() as _c, _c.cursor() as _cur:
                _cur.execute("SELECT ticker FROM companies WHERE market = 'india' ORDER BY ticker")
                syms = [r[0].replace(".NS", "") for r in _cur.fetchall()]
        print(f"half-year balance sheets | pipeline {INDIA_PIPELINE_BUILD[:11]} | {len(syms)} companies"
              + (" | dry run" if dry else ""))
        ok = 0
        for i, sym in enumerate(syms, 1):
            line = None
            for _attempt in (1, 2):           # a dropped database connection
                try:                          # is retried once (LODHA, 2 Jan)
                    line = ingest_half_year(sym, dry_run=dry)
                    break
                except Exception as e:
                    line = f"{sym}: FAILED ({str(e)[:100]})"
                    if _attempt == 1:
                        time.sleep(5)
            ok += (" months into the year)" in line)
            print(f"  {line}")
            sys.stderr.write(f"  half-year {i}/{len(syms)} {sym}\n")
            time.sleep(1.0)
        print(f"Interim balance sheets: {ok} of {len(syms)} read")
        sys.exit(0)
    sym = sys.argv[1] if len(sys.argv) > 1 else "RELIANCE"
    print(f"Fetching annual filings for {sym}...")
    filings = fetch_annual_filings(sym)
    print(f"  Years found: {sorted(filings.keys(), reverse=True)}")
    for fy in sorted(filings.keys(), reverse=True)[:3]:
        fi = filings[fy]
        print(f"\nFY{fy} ({'Consolidated' if fi['consolidated'] else 'Standalone'}) - downloading XBRL...")
        resp = _nse_get(fi["xbrl"])
        d = extract_financials_from_xbrl(resp.content, _parse_date(fi["to_date"]))
        print(f"  facts found:  {d['_facts_found']}")
        print(f"  revenue:      {d['revenue']}")
        print(f"  expenses:     {d['total_expenses']}")
        print(f"  PBT:          {d['pretax_income']}")
        print(f"  PAT:          {d['net_income']}")
        print(f"  EPS:          {d['eps']}")
        print(f"  curr assets:  {d['current_assets']}")
        print(f"  curr liab:    {d['current_liabilities']}")
        print(f"  net PPE:      {d['net_ppe']}")
        print(f"  total debt:   {d['total_debt']}")
        print(f"  capex:        {d['capex']}")
        time.sleep(1.0)
