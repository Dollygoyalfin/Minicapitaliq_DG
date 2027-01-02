import sys
import functools
print = functools.partial(print, flush=True)
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional  # kept for forward compatibility
import yfinance as yf
import os
import httpx
import json
import re
import math
from datetime import date as _date
from fmp_data_layer import get_company_data
from fmp_data_layer import _cache_get, _cache_set, _with_retry   # for convergence

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import pathlib
# Requires (already imported in main.py): get_company_data, math, Query
VALUATION_BUILD = "2026-07-27c (ownership incl. FII/DII)"


# Set yfinance to use a persistent session with headers to reduce rate limiting
try:
    import yfinance as yf
    import requests
    _yf_session = requests.Session()
    _yf_session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
    })
    yf.utils._session = _yf_session
except Exception:
    pass


app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── PWA static files (manifest, sw, icons) ───────────────────────────────────
_STATIC_DIR = pathlib.Path(__file__).parent  # same folder as main.py

@app.get("/manifest.json", include_in_schema=False)
def serve_manifest():
    return FileResponse(_STATIC_DIR / "manifest.json", media_type="application/manifest+json")

@app.get("/sw.js", include_in_schema=False)
def serve_sw():
    return FileResponse(_STATIC_DIR / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/"})

@app.get("/icon-192.png", include_in_schema=False)
def serve_icon192():
    return FileResponse(_STATIC_DIR / "icon-192.png", media_type="image/png")

@app.get("/icon-512.png", include_in_schema=False)
def serve_icon512():
    return FileResponse(_STATIC_DIR / "icon-512.png", media_type="image/png")

# ── API Keys ──────────────────────────────────────────────────────────────────
FMP_API_KEY  = os.getenv("FMP_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

if not FMP_API_KEY:
    print("WARNING: FMP_API_KEY is not set. All FMP endpoints will return empty data.")
if not GROQ_API_KEY:
    print("WARNING: GROQ_API_KEY is not set. AI Verdict will not work.")

# ── FMP Base URL ──────────────────────────────────────────────────────────────
FMP_BASE = "https://financialmodelingprep.com/stable"

# ─────────────────────────────────────────────────────────────────────────────
#  FMP HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def fmp_get(path: str, params: dict = None) -> dict | list:
    try:
        url = f"{FMP_BASE}{path}"
        p = dict(params) if params else {}
        p["apikey"] = FMP_API_KEY
        resp = httpx.get(url, params=p, timeout=15)
        print(f"[FMP DEBUG] {path} | status={resp.status_code} | body={resp.text[:300]!r}", flush=True)
        data = resp.json()
        if isinstance(data, dict) and ("Error Message" in data or "error" in data):
            return []
        return data
    except Exception as e:
        print(f"[FMP DEBUG] {path} | EXCEPTION: {type(e).__name__}: {e}", flush=True)
        return []


def get_fmp_profile(ticker: str) -> dict:
    data = fmp_get("/profile", {"symbol": ticker})
    if not data or not isinstance(data, list) or not data[0]:
        return {}
    d = data[0]

    bal = fmp_get("/balance-sheet-statement", {"symbol": ticker, "limit": 1})
    bal0 = bal[0] if isinstance(bal, list) and bal else {}
    total_debt = float(bal0.get("totalDebt") or bal0.get("longTermDebt") or 0)
    total_cash = float(bal0.get("cashAndShortTermInvestments") or bal0.get("cashAndCashEquivalents") or 0)

    shares = d.get("sharesOutstanding")
    if not shares:
        mktcap = d.get("mktCap") or 0
        price  = d.get("price") or 1
        shares = mktcap / price if price else None

    return {
        "currentPrice":       d.get("price"),
        "marketCap":          d.get("mktCap"),
        "trailingEps":        d.get("eps"),
        "trailingPE":         d.get("pe"),
        "forwardPE":          None,
        "priceToBook":        d.get("priceToBookRatio"),
        "beta":               d.get("beta") or 1.0,
        "returnOnEquity":     d.get("roe"),
        "debtToEquity":       d.get("debtToEquityRatio"),
        "bookValue":          d.get("bookValuePerShare"),
        "longName":           d.get("companyName"),
        "sector":             d.get("sector"),
        "industry":           d.get("industry"),
        "sharesOutstanding":  shares,
        "totalDebt":          total_debt,
        "totalCash":          total_cash,
        "dividendYield":      d.get("lastDiv"),
        "regularMarketPrice": d.get("price"),
        "description":        d.get("description", ""),
        "exchange":           d.get("exchangeShortName", ""),
    }


def get_fmp_income(ticker: str, limit: int = 6) -> list:
    data = fmp_get("/income-statement", {"symbol": ticker, "limit": limit})
    return data if isinstance(data, list) else []


def get_fmp_cashflow(ticker: str, limit: int = 6) -> list:
    data = fmp_get("/cash-flow-statement", {"symbol": ticker, "limit": limit})
    return data if isinstance(data, list) else []


def get_fmp_balance(ticker: str, limit: int = 7) -> list:
    data = fmp_get("/balance-sheet-statement", {"symbol": ticker, "limit": limit})
    return data if isinstance(data, list) else []

def resolve_ticker(ticker: str, market: str, advanced: bool = False) -> tuple[str, bool]:
    """
    Returns (resolved_ticker, use_fmp).
    - India + default  → yfinance (.NS suffix)
    - India + advanced → FMP (KEEP .NS suffix - FMP uses TICKER.NS for NSE listings)
    - US               → FMP always
    """
    t = ticker.upper()
    if market.lower() == "india":
        if not t.endswith(".NS"):
            t += ".NS"
        if advanced:
            return t, True   # FMP: keep .NS
        else:
            return t, False  # yfinance: keep .NS
    else:
        return t, True


# ─────────────────────────────────────────────────────────────────────────────
#  STATIC / ROOT
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/")
def serve_frontend():
    return FileResponse("index.html")


# ─────────────────────────────────────────────────────────────────────────────
#  /valuation  - yfinance for India default, FMP for US / Advanced
# ─────────────────────────────────────────────────────────────────────────────

# ── STORE-FIRST /valuation and /financials (drop-in) ──────────────────────────
# Replace main.py lines for BOTH old blocks (get_valuation + get_financials)
# with this file's contents. Response shapes preserved for the frontend.

 
def _ownership_block(ticker: str, market: str) -> dict:
    """Ownership from the shareholding table, which is populated from NSE's
    quarterly shareholding-pattern filings.
 
    What that source actually publishes: promoter %, public %, employee-trust
    %, and - from the filing's XBRL - promoter encumbrance. It does NOT break
    the public figure into FII and DII. Rather than leave two placeholders
    that can never fill, those are reported as unavailable with the reason,
    so the screen stops implying data that does not exist.
    """
    out = {
        "promoters_holding": None,
        "public_holding":    None,
        "pledged_pct":       None,
        "pledge_as_of":      None,
        "promoter_trend":    None,
        "fii_holding":       None,
        "dii_holding":       None,
        "retail_holding":    None,
        "institutional_trend": None,
        "ownership_note":    None,
    }
    if market.lower() != "india":
        out["ownership_note"] = ("Ownership breakdown is available for NSE "
                                 "listings only.")
        return out
    try:
        from data_store import _conn
        t = ticker.upper()
        if not t.endswith(".NS"):
            t += ".NS"
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT quarter_end, promoter_pct, public_pct,
                                      pledged_pct, encumbrance_declared,
                                      fii_pct, dii_pct
                               FROM shareholding WHERE ticker = %s
                               ORDER BY quarter_end DESC LIMIT 5""", (t,))
                rows = cur.fetchall()
        if not rows:
            out["ownership_note"] = ("Shareholding not fetched for this company "
                                     "yet - run: python news_engine.py shareholding")
            return out
 
        q_end, prom, pub, pledged, declared, fii, dii = rows[0]
        out["promoters_holding"] = round(prom, 2) if prom is not None else None
        out["public_holding"]    = round(pub, 2) if pub is not None else None
        out["pledge_as_of"]      = str(q_end)
 
        if pledged is not None:
            out["pledged_pct"] = round(pledged, 2)
        elif declared:
            # The filing declares encumbrance but reports no usable figure.
            # Saying 0% here would contradict the company's own disclosure.
            out["pledged_pct"] = "declared, not quantified in the filing"
 
        # Direction of promoter holding over the quarters we hold
        proms = [(r[0], r[1]) for r in rows if r[1] is not None]
        if len(proms) >= 2:
            chg = proms[0][1] - proms[-1][1]
            out["promoter_trend"] = {
                "change_pp": round(chg, 2),
                "quarters":  len(proms),
                "from":      round(proms[-1][1], 2),
                "to":        round(proms[0][1], 2),
            }
 
        out["fii_holding"] = round(fii, 2) if fii is not None else None
        out["dii_holding"] = round(dii, 2) if dii is not None else None
 
        # Retail is the residual: whatever is left of the public float once
        # institutions are accounted for. Reported only when every input is
        # present, so it is never a misleading subtraction from partial data.
        if pub is not None and fii is not None and dii is not None:
            retail = pub - fii - dii
            if retail >= 0:
                out["retail_holding"] = round(retail, 2)
 
        # FII/DII trend - institutions accumulating or exiting is worth seeing
        insts = [(r[0], r[5], r[6]) for r in rows
                 if r[5] is not None and r[6] is not None]
        if len(insts) >= 2:
            out["institutional_trend"] = {
                "fii_change_pp": round(insts[0][1] - insts[-1][1], 2),
                "dii_change_pp": round(insts[0][2] - insts[-1][2], 2),
                "quarters": len(insts),
            }
 
        out["ownership_note"] = ("From NSE quarterly shareholding-pattern "
                                 "filings. FII and DII are summed from the "
                                 "filing's own category breakdown; retail is "
                                 "the residual of public holding.")
    except Exception as e:
        out["ownership_note"] = f"Ownership lookup failed: {str(e)[:90]}"
    return out



# ── Market inputs: one place, with sources and dates ─────────────────────────
# Update gov_bond_yield when yields move materially, and erp / default_spread
# once a year when Damodaran publishes his January update.
#
# Risk-free rate = 10-year government bond yield MINUS the country's default
# spread. The equity risk premium below already includes the country risk
# premium, so using the raw bond yield as well would count country risk twice.
MARKET_INPUTS_BUILD = "2026-12-13"
MARKET_INPUTS = {
    "india": {
        "gov_bond_yield":  0.0738,
        "gov_bond_as_of":  "2026-12-04",
        "gov_bond_source": "India 10-year G-sec benchmark yield after the RBI policy decision of 4 Dec 2026",
        "default_spread":  0.0187,
        "erp":             0.0708,
        # Split of the total ERP (decided 27 Dec 2026): beta applies to the
        # mature-market premium only; the country premium is added in full
        # (x lambda). Debt already carries the full country default spread.
        "mature_erp":      0.0446,
        "country_risk_premium": 0.0262,
        "crp_source":      "Damodaran, January 2026: India total ERP 7.08% = mature-market ERP 4.46% + country risk premium 2.62%",
        "erp_as_of":       "2026-01-05",
        "erp_source":      "Damodaran, country equity risk premiums, January 2026 (India, Baa3: default spread 1.87%, total ERP 7.08%)",
        "stable_growth":   0.05,
        "marginal_tax":    0.2517,
        "marginal_tax_source": "Indian corporate tax under section 115BAA: 22% + 10% surcharge + 4% cess",
    },
    "us": {
        "gov_bond_yield":  0.0488,
        "gov_bond_as_of":  "2026-12-11",
        "gov_bond_source": "US 10-year Treasury yield, close of 11 Dec 2026",
        "default_spread":  0.0023,
        "erp":             0.0446,
        "mature_erp":      0.0446,
        "country_risk_premium": 0.0,
        "crp_source":      "United States is the mature market: no country risk premium",
        "erp_as_of":       "2026-01-05",
        "erp_source":      "Damodaran, country equity risk premiums, January 2026 (United States, Aa1: default spread 0.23%, total ERP 4.46%)",
        "stable_growth":   0.03,
        "marginal_tax":    0.25,
        "marginal_tax_source": "US federal 21% plus a typical state rate (about 25% combined)",
    },
}


def _default_terminal_growth(market, given=None):
    """Terminal growth when the caller gives none: the rates table's stable
    growth for the market (India 5%, US 3%). The API used to default to 3%
    for every market while the page sent 5% for India, so the snapshot and
    any direct API call valued Indian companies on different terms from
    the app (found 25 Dec 2026)."""
    if given is not None:
        return float(given)
    return float((MARKET_INPUTS.get(str(market).lower()) or {}).get("stable_growth", 0.03))


# ── Country risk exposure (lambda) overrides ─────────────────────────────────
# Opt-in and audited (decided with Yllod, 27 Dec 2026). lambda_overrides.csv
# next to main.py (or env LAMBDA_OVERRIDES_CSV), kept in the repo so every
# change is versioned. Columns: symbol, domestic_revenue_share, source,
# report_date (YYYY-MM-DD), reviewed_on, note.
# lambda = the documented domestic revenue share (0-1 or a percentage), never
# below LAMBDA_FLOOR; there is deliberately no free "lambda" column, so it
# cannot be used as a valuation lever. A row without a source or report date,
# or whose report is older than LAMBDA_REVIEW_MONTHS, is ignored (lambda = 1)
# and the reason is shown.
LAMBDA_FLOOR = 0.50
LAMBDA_REVIEW_MONTHS = 15
_LAMBDA_CACHE = {"mtime": None, "rows": {}}


def _load_lambda_overrides():
    import csv as _csv
    path = os.environ.get("LAMBDA_OVERRIDES_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "lambda_overrides.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _LAMBDA_CACHE["mtime"] == mt:
        return _LAMBDA_CACHE["rows"]
    rows = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                sym = (r.get("symbol") or "").strip().upper().replace(".NS", "")
                if sym:
                    rows[sym] = {k: (v or "").strip() for k, v in r.items() if k}
    except Exception:
        return {}
    _LAMBDA_CACHE.update(mtime=mt, rows=rows)
    return rows


# ── Cost-plus volume model (decided with Yllod, 31 Dec 2026) ─────────────
# For businesses that pass input prices through at a fixed profit per unit
# (CCL: green coffee, cost plus a per-kg margin), revenue growth mixes
# volume and commodity price. Extrapolating nominal growth made profit and
# plant grow with coffee prices. With a documented row in volume_inputs.csv:
# volume fades from the documented rate to terminal growth (same fade as
# revenue), price is flat except where a broker forecast for Years 1-2
# implies a change, profit grows with volume (profit per unit held at the
# base year's), revenue and working capital grow with volume x price, and
# new plant is needed only once volume exceeds what today's producing
# assets carry at the utilisation cap. Same documentation rules as the
# lambda overrides: source and report date required, 15-month expiry.
_VOLUME_CACHE = {"mtime": None, "rows": {}}
VOLUME_REVIEW_MONTHS = 15


def _load_volume_inputs():
    import csv as _csv
    path = os.environ.get("VOLUME_INPUTS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "volume_inputs.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _VOLUME_CACHE["mtime"] == mt:
        return _VOLUME_CACHE["rows"]
    rows = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                sym = (r.get("symbol") or "").strip().upper().replace(".NS", "")
                if sym:
                    rows[sym] = {k: (v or "").strip() for k, v in r.items() if k}
    except Exception:
        return {}
    _VOLUME_CACHE.update(mtime=mt, rows=rows)
    return rows


def _pct(v):
    v = str(v or "").strip().rstrip("%")
    if not v:
        return None
    x = float(v)
    return x / 100.0 if abs(x) > 1.0 else x


def _volume_inputs(symbol):
    """(row or None, reason when ignored)."""
    from datetime import datetime
    sym = (symbol or "").upper().replace(".NS", "")
    row = _load_volume_inputs().get(sym)
    if not row:
        return None, None
    try:
        vg = _pct(row.get("volume_growth_y1"))
        ut = _pct(row.get("utilisation"))
        cap = _pct(row.get("utilisation_cap")) or 0.90
    except ValueError:
        return None, "volume_growth_y1, utilisation or utilisation_cap is not a number"
    if vg is None or not -0.5 < vg < 1.0:
        return None, "volume_growth_y1 missing or outside -50% to +100%"
    if ut is not None and not 0.05 <= ut <= 1.2:
        return None, "utilisation must be between 5% and 120%"
    if not 0.5 <= cap <= 1.2:
        return None, "utilisation_cap must be between 50% and 120%"
    if not row.get("source"):
        return None, "no source given"
    try:
        rd = datetime.strptime(row.get("report_date") or "", "%Y-%m-%d").date()
    except ValueError:
        return None, "report_date missing or not YYYY-MM-DD"
    age_m = (datetime.utcnow().date() - rd).days / 30.44
    if age_m > VOLUME_REVIEW_MONTHS:
        return None, (f"report is {age_m:.0f} months old; rows must be refreshed within "
                      f"{VOLUME_REVIEW_MONTHS} months")
    return {"volume_growth_y1": vg, "utilisation": ut, "utilisation_cap": cap,
            "source": row.get("source"), "report_date": row.get("report_date"),
            "note": row.get("note") or None}, None


def _country_lambda(symbol):
    """(lambda, detail) for the country risk premium. 1.0 unless a valid,
    documented, in-date override exists."""
    from datetime import datetime
    sym = (symbol or "").upper().replace(".NS", "")
    row = _load_lambda_overrides().get(sym)
    if not row:
        return 1.0, {"lambda": 1.0, "basis": "default: full country risk"}
    detail = {"domestic_revenue_share_given": row.get("domestic_revenue_share"),
              "source": row.get("source"), "report_date": row.get("report_date"),
              "reviewed_on": row.get("reviewed_on"), "note": row.get("note")}
    why = None
    try:
        share = float(str(row.get("domestic_revenue_share") or "").rstrip("%"))
        if share > 1.0:
            share /= 100.0
        if not 0.0 <= share <= 1.0:
            why = "domestic revenue share must be between 0 and 1 (or 0% and 100%)"
    except ValueError:
        share, why = None, "domestic revenue share missing or not a number"
    if why is None and not row.get("source"):
        why = "no source given"
    rd = None
    if why is None:
        try:
            rd = datetime.strptime(row.get("report_date") or "", "%Y-%m-%d").date()
        except ValueError:
            why = "report_date missing or not YYYY-MM-DD"
    if why is None:
        age_m = (datetime.utcnow().date() - rd).days / 30.44
        if age_m > LAMBDA_REVIEW_MONTHS:
            why = (f"report is {age_m:.0f} months old; overrides must be refreshed within "
                   f"{LAMBDA_REVIEW_MONTHS} months")
    if why is not None:
        detail["ignored_reason"] = why
        return 1.0, dict(detail, **{"lambda": 1.0,
                                    "basis": f"override in lambda_overrides.csv ignored: {why}"})
    lam = min(max(share, LAMBDA_FLOOR), 1.0)
    return lam, dict(detail, **{"lambda": round(lam, 4),
                                "basis": (f"documented domestic revenue share {share:.0%}"
                                          + (f", raised to the floor {LAMBDA_FLOOR:.2f}"
                                             if share < LAMBDA_FLOOR else ""))})


# ── Documented lease figures (decided with Yllod, 28 Dec 2026) ───────────────
# lease_inputs.csv next to main.py (or env LEASE_INPUTS_CSV), kept in the repo.
# Columns: symbol, fiscal_year, basis, lease_liability_cr,
# lease_liability_opening_cr, lease_interest_cr, source, page, report_date, note
# Figures from the annual report's lease note (Ind AS 116). Used only when the
# row is for the store's latest fiscal year and the same reporting basis, has
# a source, and gives a plausible rate (2% to 25%). Otherwise the estimate is
# used and the reason is shown.
_LEASE_CACHE = {"mtime": None, "rows": {}}


def _load_lease_inputs():
    import csv as _csv
    path = os.environ.get("LEASE_INPUTS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "lease_inputs.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _LEASE_CACHE["mtime"] == mt:
        return _LEASE_CACHE["rows"]
    rows = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                sym = (r.get("symbol") or "").strip().upper().replace(".NS", "")
                if sym:
                    rows.setdefault(sym, []).append({k: (v or "").strip() for k, v in r.items() if k})
    except Exception:
        return {}
    _LEASE_CACHE.update(mtime=mt, rows=rows)
    return rows


def _lease_input_for(symbol, fiscal_year, basis):
    """(figures in rupees, None) for a valid documented row, else (None, reason)."""
    sym = (symbol or "").upper().replace(".NS", "")
    rows = _load_lease_inputs().get(sym) or []
    if not rows:
        return None, None
    why = []
    for r in rows:
        try:
            fy = int(float(r.get("fiscal_year") or 0))
        except ValueError:
            fy = 0
        if str(fy) != str(fiscal_year):
            why.append(f"row is for FY{fy}, the store's latest year is FY{fiscal_year}")
            continue
        rb = (r.get("basis") or "").lower()
        if basis and rb and rb != basis:
            why.append(f"row is {rb}, the store is {basis}")
            continue
        if not r.get("source"):
            why.append("row has no source")
            continue
        try:
            close = float(r.get("lease_liability_cr")) * 1e7
            opening = (float(r["lease_liability_opening_cr"]) * 1e7
                       if r.get("lease_liability_opening_cr") else None)
            interest = float(r.get("lease_interest_cr")) * 1e7
        except (TypeError, ValueError):
            why.append("lease liability or lease interest missing or not a number")
            continue
        base = (close + opening) / 2 if opening else close
        rate = interest / base if base > 0 else None
        if close <= 0 or rate is None or not 0.02 <= rate <= 0.25:
            why.append(f"implied lease rate {rate if rate is None else f'{rate:.2%}'} is outside 2% to 25%")
            continue
        return {"liability": close, "opening": opening, "interest": interest, "rate": rate,
                "source": r.get("source"), "page": r.get("page"),
                "report_date": r.get("report_date"), "note": r.get("note")}, None
    return None, "; ".join(why) or "no usable row"


def _cost_of_equity(rf, beta, total_erp, market, symbol=None):
    """Cost of equity, one rule for every endpoint (27 Dec 2026):
        Ke = risk-free + beta x mature-market ERP + lambda x country risk premium
    Beta applies only to the mature-market premium; the country premium is
    added in full (lambda = 1) unless a documented override exists. At beta 1
    and lambda 1 this equals risk-free + total ERP, as before; low-beta firms
    no longer carry only a fraction of the country's risk (beta 0.5 used to
    give India 9.05%, below an AAA company's 7.78% cost of debt + 1.5).
    total_erp = market return - risk-free (table value or the user's input)."""
    m = MARKET_INPUTS.get((market or "us").lower(), MARKET_INPUTS["us"])
    crp = float(m.get("country_risk_premium") or 0.0)
    lam, lam_detail = (_country_lambda(symbol) if crp > 0 else (1.0, None))
    mature = total_erp - crp
    ke = rf + beta * mature + lam * crp
    return ke, {
        "formula": ("risk-free + beta x mature-market premium + lambda x country risk premium"
                    if crp > 0 else "risk-free + beta x equity risk premium"),
        "risk_free": round(rf, 4), "beta": round(beta, 4),
        "mature_market_erp": round(mature, 4), "country_risk_premium": round(crp, 4),
        "lambda": round(lam, 4), "lambda_detail": lam_detail,
        "source": m.get("crp_source"),
    }


def _market_inputs(market, risk_free_rate=None, market_return=None):
    """Return (risk_free, equity_risk_premium, inputs_dict) for a market.
    A risk_free_rate or market_return passed in the URL overrides the table."""
    m = MARKET_INPUTS.get((market or "us").lower(), MARKET_INPUTS["us"])
    rf = (risk_free_rate if risk_free_rate is not None
          else m["gov_bond_yield"] - m["default_spread"])
    erp = (market_return - rf) if market_return is not None else m["erp"]
    return rf, erp, m




# ── Industry betas: Damodaran, Betas by Sector (Global), January 2026 ───────
# Unlevered beta CORRECTED FOR CASH, so it is the beta of the operating
# business. Used when a company's own regression beta is unreliable (the
# market explains less than 10% of its price moves, R² < 0.10), re-levered
# to the company's own debt-to-equity ratio. Global peers are used because
# Damodaran publishes the India table only as an Excel file; for a narrow
# local market he recommends global comparables for bottom-up betas.
INDUSTRY_BETAS_SOURCE = ("Damodaran, Betas by Sector (Global), data as of January 2026: "
                         "unlevered beta corrected for cash")
INDUSTRY_BETAS = {
    "Advertising": 1.09, "Aerospace/Defense": 1.17, "Air Transport": 0.68, "Apparel": 0.71,
    "Auto & Truck": 1.15, "Auto Parts": 1.35, "Bank (Money Center)": 0.36, "Banks (Regional)": 0.30,
    "Beverage (Alcoholic)": 0.73, "Beverage (Soft)": 0.54, "Broadcasting": 0.66,
    "Brokerage & Investment Banking": 0.49, "Building Materials": 0.90,
    "Business & Consumer Services": 0.91, "Cable TV": 0.59, "Chemical (Basic)": 1.00,
    "Chemical (Diversified)": 0.91, "Chemical (Specialty)": 1.04, "Coal & Related Energy": 1.13,
    "Computer Services": 1.07, "Computers/Peripherals": 1.47, "Construction Supplies": 0.92,
    "Diversified": 0.65, "Drugs (Biotechnology)": 1.18, "Drugs (Pharmaceutical)": 1.00,
    "Education": 0.74, "Electrical Equipment": 1.34, "Electronics (Consumer & Office)": 1.19,
    "Electronics (General)": 1.57, "Engineering/Construction": 0.76, "Entertainment": 0.98,
    "Environmental & Waste Services": 0.91, "Farming/Agriculture": 0.49,
    "Financial Svcs. (Non-bank & Insurance)": 0.30, "Food Processing": 0.56,
    "Food Wholesalers": 0.50, "Furn/Home Furnishings": 0.94, "Green & Renewable Energy": 0.57,
    "Healthcare Products": 1.12, "Healthcare Support Services": 0.78,
    "Heathcare Information and Technology": 1.21, "Homebuilding": 0.82,
    "Hospitals/Healthcare Facilities": 0.58, "Hotel/Gaming": 0.66, "Household Products": 0.77,
    "Information Services": 0.87, "Insurance (General)": 0.47, "Insurance (Life)": 0.79,
    "Insurance (Prop/Cas.)": 0.41, "Investments & Asset Management": 0.57, "Machinery": 1.33,
    "Metals & Mining": 1.13, "Office Equipment & Services": 0.71, "Oil/Gas (Integrated)": 0.63,
    "Oil/Gas (Production and Exploration)": 0.75, "Oil/Gas Distribution": 0.46,
    "Oilfield Svcs/Equip.": 0.80, "Packaging & Container": 0.58, "Paper/Forest Products": 0.61,
    "Power": 0.46, "Precious Metals": 1.37, "Publishing & Newspapers": 0.78, "R.E.I.T.": 0.36,
    "Real Estate (Development)": 0.45, "Real Estate (General/Diversified)": 0.60,
    "Real Estate (Operations & Services)": 0.51, "Recreation": 0.89, "Reinsurance": 0.95,
    "Restaurant/Dining": 0.66, "Retail (Automotive)": 0.63, "Retail (Building Supply)": 0.80,
    "Retail (Distributors)": 0.64, "Retail (General)": 0.94, "Retail (Grocery and Food)": 0.69,
    "Retail (REITs)": 0.41, "Retail (Special Lines)": 0.90, "Rubber& Tires": 0.78,
    "Semiconductor": 1.87, "Semiconductor Equip": 2.12, "Shipbuilding & Marine": 0.79,
    "Shoe": 0.89, "Software (Entertainment)": 1.23, "Software (Internet)": 1.34,
    "Software (System & Application)": 1.33, "Steel": 0.93, "Telecom (Wireless)": 0.60,
    "Telecom. Equipment": 1.30, "Telecom. Services": 0.50, "Tobacco": 0.37,
    "Transportation": 0.75, "Transportation (Railroads)": 0.55, "Trucking": 0.68,
    "Utility (General)": 0.33, "Utility (Water)": 0.45,
}

# Financial firms: Damodaran's LEVERED industry beta, used as is. For a bank
# or insurer, debt (deposits, policy liabilities) is the raw material of the
# business, not a financing choice, so un-levering and re-levering is not
# meaningful (it gave banks about 0.30). Same table, "Beta" column.
FINANCIAL_LEVERED_BETAS = {
    "Bank (Money Center)": 0.70, "Banks (Regional)": 0.51,
    "Brokerage & Investment Banking": 0.98, "Financial Svcs. (Non-bank & Insurance)": 0.82,
    "Insurance (General)": 0.51, "Insurance (Life)": 0.80, "Insurance (Prop/Cas.)": 0.43,
    "Investments & Asset Management": 0.75, "Reinsurance": 0.99, "R.E.I.T.": 0.56,
    "Retail (REITs)": 0.61,
}

# Store industry / sector labels -> Damodaran industry, with match quality.
# "exact": a specific industry label (Yahoo industry, NSE basic industry).
# "coarse": a broad label (NSE's top-level industry or a sector), which can
# put very different businesses together (NSE "Fast Moving Consumer Goods"
# covers HUL, ITC and Nestle). Override per company with beta_industry=.
_IND_EXACT = {
    # Yahoo industries
    "household & personal products": "Household Products", "packaged foods": "Food Processing",
    "tobacco": "Tobacco", "beverages - non-alcoholic": "Beverage (Soft)",
    "beverages - brewers": "Beverage (Alcoholic)", "beverages - wineries & distilleries": "Beverage (Alcoholic)",
    "confectioners": "Food Processing", "farm products": "Farming/Agriculture",
    "information technology services": "Computer Services",
    "software - application": "Software (System & Application)",
    "software - infrastructure": "Software (System & Application)",
    "internet content & information": "Software (Internet)", "internet retail": "Retail (General)",
    "drug manufacturers - general": "Drugs (Pharmaceutical)",
    "drug manufacturers - specialty & generic": "Drugs (Pharmaceutical)",
    "biotechnology": "Drugs (Biotechnology)", "medical care facilities": "Hospitals/Healthcare Facilities",
    "medical devices": "Healthcare Products", "medical instruments & supplies": "Healthcare Products",
    "diagnostics & research": "Healthcare Support Services",
    "auto manufacturers": "Auto & Truck", "auto parts": "Auto Parts",
    "building materials": "Construction Supplies", "steel": "Steel", "aluminum": "Metals & Mining",
    "copper": "Metals & Mining", "other industrial metals & mining": "Metals & Mining",
    "gold": "Precious Metals", "thermal coal": "Coal & Related Energy",
    "oil & gas integrated": "Oil/Gas (Integrated)", "oil & gas refining & marketing": "Oil/Gas (Integrated)",
    "oil & gas e&p": "Oil/Gas (Production and Exploration)",
    "oil & gas midstream": "Oil/Gas Distribution", "utilities - regulated gas": "Oil/Gas Distribution",
    "utilities - regulated electric": "Power", "utilities - independent power producers": "Power",
    "utilities - renewable": "Green & Renewable Energy", "utilities - diversified": "Utility (General)",
    "telecom services": "Telecom. Services", "communication equipment": "Telecom. Equipment",
    "specialty chemicals": "Chemical (Specialty)", "chemicals": "Chemical (Basic)",
    "agricultural inputs": "Chemical (Basic)", "engineering & construction": "Engineering/Construction",
    "specialty industrial machinery": "Machinery", "farm & heavy construction machinery": "Machinery",
    "electrical equipment & parts": "Electrical Equipment", "computer hardware": "Computers/Peripherals",
    "semiconductors": "Semiconductor", "consumer electronics": "Electronics (Consumer & Office)",
    "real estate - development": "Real Estate (Development)", "aerospace & defense": "Aerospace/Defense",
    "airlines": "Air Transport", "restaurants": "Restaurant/Dining", "lodging": "Hotel/Gaming",
    "luxury goods": "Retail (Special Lines)", "apparel manufacturing": "Apparel",
    "textile manufacturing": "Apparel", "entertainment": "Entertainment", "broadcasting": "Broadcasting",
    "conglomerates": "Diversified", "paper & paper products": "Paper/Forest Products",
    "packaging & containers": "Packaging & Container", "marine shipping": "Shipbuilding & Marine",
    "integrated freight & logistics": "Transportation", "railroads": "Transportation (Railroads)",
    "furnishings, fixtures & appliances": "Furn/Home Furnishings",
    # Yahoo financial-sector industries
    "banks - regional": "Banks (Regional)", "banks - diversified": "Bank (Money Center)",
    "credit services": "Financial Svcs. (Non-bank & Insurance)",
    "mortgage finance": "Financial Svcs. (Non-bank & Insurance)",
    "financial conglomerates": "Financial Svcs. (Non-bank & Insurance)",
    "capital markets": "Brokerage & Investment Banking",
    "asset management": "Investments & Asset Management",
    "insurance - life": "Insurance (Life)", "insurance - diversified": "Insurance (General)",
    "insurance - property & casualty": "Insurance (Prop/Cas.)",
    "insurance - specialty": "Insurance (General)", "insurance - reinsurance": "Reinsurance",
    "insurance brokers": "Insurance (General)",
    "financial data & stock exchanges": "Information Services",
    # NSE basic industries
    "personal care": "Household Products", "household products": "Household Products",
    "diversified fmcg": "Household Products", "dairy products": "Food Processing",
    "tea & coffee": "Food Processing", "edible oil": "Food Processing",
    "cigarettes & tobacco products": "Tobacco", "breweries & distilleries": "Beverage (Alcoholic)",
    "other beverages": "Beverage (Soft)", "computers - software & consulting": "Computer Services",
    "it enabled services": "Computer Services", "pharmaceuticals": "Drugs (Pharmaceutical)",
    "hospital": "Hospitals/Healthcare Facilities", "cement & cement products": "Construction Supplies",
    "passenger cars & utility vehicles": "Auto & Truck", "2/3 wheelers": "Auto & Truck",
    "commercial vehicles": "Auto & Truck", "tractors": "Auto & Truck",
    "auto components & equipments": "Auto Parts", "tyres & rubber products": "Rubber& Tires",
    "iron & steel": "Steel", "iron & steel products": "Steel", "aluminium": "Metals & Mining",
    "zinc": "Metals & Mining", "refineries & marketing": "Oil/Gas (Integrated)",
    "oil exploration & production": "Oil/Gas (Production and Exploration)",
    "gas transmission/marketing": "Oil/Gas Distribution", "lpg/cng/png/lng supplier": "Oil/Gas Distribution",
    "coal": "Coal & Related Energy", "power generation": "Power", "integrated power utilities": "Power",
    "power distribution": "Power", "power - transmission": "Power",
    "telecom - cellular & fixed line services": "Telecom (Wireless)", "paints": "Chemical (Specialty)",
    "fertilizers": "Chemical (Basic)", "pesticides & agrochemicals": "Chemical (Specialty)",
    "residential, commercial projects": "Real Estate (Development)",
    "civil construction": "Engineering/Construction", "heavy electrical equipment": "Electrical Equipment",
    "other electrical equipment": "Electrical Equipment", "industrial products": "Machinery",
    "compressors, pumps & diesel engines": "Machinery", "airline": "Air Transport",
    "shipping": "Shipbuilding & Marine", "port & port services": "Transportation",
    "hotels & resorts": "Hotel/Gaming", "restaurants & cafes": "Restaurant/Dining",
    "jewellery": "Retail (Special Lines)", "diversified retail": "Retail (General)",
    "speciality retail": "Retail (Special Lines)", "e-retail/ e-commerce": "Retail (General)",
    "internet & catalogue retail": "Software (Internet)",
    "private sector bank": "Banks (Regional)", "public sector bank": "Banks (Regional)",
    "other bank": "Banks (Regional)", "life insurance": "Insurance (Life)",
    "general insurance": "Insurance (General)",
    "non banking financial company (nbfc)": "Financial Svcs. (Non-bank & Insurance)",
    "housing finance company": "Financial Svcs. (Non-bank & Insurance)",
    "asset management company": "Investments & Asset Management",
    "stockbroking & allied": "Brokerage & Investment Banking",
    "depositories, clearing houses and other intermediaries": "Brokerage & Investment Banking",
    "exchange and data platform": "Information Services",
    "packaged foods": "Food Processing", "sugar": "Food Processing",
    "footwear": "Shoe", "garments & apparels": "Apparel", "other textile products": "Apparel",
    "consumer electronics": "Electronics (Consumer & Office)",
    "household appliances": "Electronics (Consumer & Office)",
    "pharmaceuticals & biotechnology": "Drugs (Pharmaceutical)",
    "healthcare service provider": "Healthcare Support Services",
    "medical equipment & supplies": "Healthcare Products",
    "telecom - infrastructure": "Telecom. Services", "media & entertainment": "Entertainment",
    "tv broadcasting & software production": "Broadcasting",
    "film production, distribution & exhibition": "Entertainment",
    "steel": "Steel", "logistics solution provider": "Transportation",
    "road assets-toll, annuity, hybrid-annuity": "Transportation",
    "ship building & allied services": "Shipbuilding & Marine",
    "electrical equipment": "Electrical Equipment", "cables - electricals": "Electrical Equipment",
    "plastic products - industrial": "Packaging & Container",
    "petrochemicals": "Chemical (Basic)", "commodity chemicals": "Chemical (Basic)",
    # 27 Dec 2026: RSG and WM were falling to the coarse "utilities" label
    # (Utility (General), beta 0.33).
    "waste management": "Environmental & Waste Services",
    "pollution & treatment controls": "Environmental & Waste Services",
    # 27 Dec 2026: the rest of Yahoo's industry list (61 labels had no entry
    # and fell back to the broad sector, e.g. DMART "Consumer Services").
    "advertising agencies": "Advertising",
    "airports & air services": "Air Transport",
    "apparel retail": "Retail (Special Lines)",
    "auto & truck dealerships": "Retail (Automotive)",
    "building products & equipment": "Building Materials",
    "business equipment & supplies": "Office Equipment & Services",
    "coking coal": "Coal & Related Energy",
    "consulting services": "Business & Consumer Services",
    "department stores": "Retail (General)",
    "discount stores": "Retail (General)",
    "education & training services": "Education",
    "electronic components": "Electronics (General)",
    "electronic gaming & multimedia": "Software (Entertainment)",
    "electronics & computer distribution": "Retail (Distributors)",
    "food distribution": "Food Wholesalers",
    "footwear & accessories": "Shoe",
    "gambling": "Hotel/Gaming",
    "grocery stores": "Retail (Grocery and Food)",
    "health information services": "Heathcare Information and Technology",
    "healthcare plans": "Healthcare Support Services",
    "home improvement retail": "Retail (Building Supply)",
    "industrial distribution": "Retail (Distributors)",
    "infrastructure operations": "Transportation",
    "leisure": "Recreation",
    "lumber & wood production": "Paper/Forest Products",
    "medical distribution": "Healthcare Support Services",
    "metal fabrication": "Machinery",
    "oil & gas drilling": "Oilfield Svcs/Equip.",
    "oil & gas equipment & services": "Oilfield Svcs/Equip.",
    "other precious metals & mining": "Precious Metals",
    "personal services": "Business & Consumer Services",
    "pharmaceutical retailers": "Retail (Special Lines)",
    "publishing": "Publishing & Newspapers",
    "real estate - diversified": "Real Estate (General/Diversified)",
    "real estate services": "Real Estate (Operations & Services)",
    "recreational vehicles": "Recreation",
    "reit - diversified": "R.E.I.T.",
    "reit - healthcare facilities": "R.E.I.T.",
    "reit - hotel & motel": "R.E.I.T.",
    "reit - industrial": "R.E.I.T.",
    "reit - mortgage": "R.E.I.T.",
    "reit - office": "R.E.I.T.",
    "reit - residential": "R.E.I.T.",
    "reit - retail": "Retail (REITs)",
    "reit - specialty": "R.E.I.T.",
    "rental & leasing services": "Business & Consumer Services",
    "residential construction": "Homebuilding",
    "resorts & casinos": "Hotel/Gaming",
    "scientific & technical instruments": "Electronics (General)",
    "security & protection services": "Business & Consumer Services",
    "semiconductor equipment & materials": "Semiconductor Equip",
    "silver": "Precious Metals",
    "solar": "Green & Renewable Energy",
    "specialty business services": "Business & Consumer Services",
    "specialty retail": "Retail (Special Lines)",
    "staffing & employment services": "Business & Consumer Services",
    "tools & accessories": "Machinery",
    "travel services": "Business & Consumer Services",
    "trucking": "Trucking",
    "uranium": "Metals & Mining",
    "utilities - regulated water": "Utility (Water)",
}
_IND_COARSE = {
    # NSE top-level industries (Nifty 500 list) and sectors
    "fast moving consumer goods": "Household Products", "information technology": "Computer Services",
    "healthcare": "Drugs (Pharmaceutical)", "automobile and auto components": "Auto & Truck",
    "capital goods": "Machinery", "chemicals": "Chemical (Specialty)",
    "construction": "Engineering/Construction", "construction materials": "Construction Supplies",
    "consumer durables": "Furn/Home Furnishings", "consumer services": "Retail (Special Lines)",
    "diversified": "Diversified", "forest materials": "Paper/Forest Products",
    "media entertainment & publication": "Entertainment", "metals & mining": "Metals & Mining",
    "oil gas & consumable fuels": "Oil/Gas (Integrated)", "power": "Power",
    "realty": "Real Estate (Development)", "services": "Business & Consumer Services",
    "telecommunication": "Telecom. Services", "textiles": "Apparel", "utilities": "Utility (General)",
    "financial services": "Financial Svcs. (Non-bank & Insurance)",
    "consumer defensive": "Food Processing", "technology": "Computer Services",
    "consumer cyclical": "Retail (Special Lines)", "industrials": "Machinery",
    "basic materials": "Metals & Mining", "energy": "Oil/Gas (Integrated)",
    "communication services": "Telecom. Services", "real estate": "Real Estate (Development)",
}

# Synthetic rating: interest coverage -> rating -> default spread.
# Damodaran, Ratings, Interest Coverage Ratios and Default Spread, large
# non-financial firms, January 2026. (upper bound of coverage, rating, spread)
SYNTHETIC_RATINGS_SOURCE = ("Damodaran, ratings / interest coverage / default spreads, "
                            "large non-financial firms, January 2026")
SYNTHETIC_RATINGS = [
    (0.20, "D2/D", 0.1900), (0.65, "C2/C", 0.1600), (0.80, "Ca2/CC", 0.1261),
    (1.25, "Caa/CCC", 0.0885), (1.50, "B3/B-", 0.0509), (1.75, "B2/B", 0.0321),
    (2.00, "B1/B+", 0.0275), (2.25, "Ba2/BB", 0.0184), (2.50, "Ba1/BB+", 0.0138),
    (3.00, "Baa2/BBB", 0.0111), (4.25, "A3/A-", 0.0089), (5.50, "A2/A", 0.0078),
    (6.50, "A1/A+", 0.0070), (8.50, "Aa2/AA", 0.0055), (float("inf"), "Aaa/AAA", 0.0040),
]


def _synthetic_rating(coverage):
    """(rating, default spread) for an interest coverage ratio."""
    if coverage is None:
        return None, None
    for upper, rating, spread in SYNTHETIC_RATINGS:
        if coverage < upper:
            return rating, spread
    return SYNTHETIC_RATINGS[-1][1], SYNTHETIC_RATINGS[-1][2]


def _damodaran_industry(info, override=None):
    """(industry, match, label_used) or (None, None, None).
    override: an exact Damodaran industry name (case-insensitive)."""
    if override:
        for name in INDUSTRY_BETAS:
            if name.lower() == override.strip().lower():
                return name, "chosen by user (beta_industry)", override
        raise ValueError(f"Unknown beta_industry '{override}'. Use one of: "
                         + "; ".join(sorted(INDUSTRY_BETAS)))
    # Detailed labels first (stored at ingest since Dec 2026): Yahoo's
    # industry, which follows Damodaran's vocabulary closely, then NSE's
    # basic industry. For live (non-store) data "industry" is Yahoo's.
    for field in ("industryYahoo", "industryNseBasic", "industry", "sector"):
        label = str((info or {}).get(field) or "").strip()
        low = label.lower()
        if low in _IND_EXACT:
            return _IND_EXACT[low], f"exact ({field}: '{label}')", label
    for field in ("industry", "sector"):
        label = str((info or {}).get(field) or "").strip()
        low = label.lower()
        if low in _IND_COARSE:
            return _IND_COARSE[low], f"coarse (broad label '{label}')", label
    return None, None, None


def _equity_beta(raw_ticker, info, floor=0.50, ceiling=2.50, market=None,
                 de_ratio=0.0, industry_override=None):
    """Beta for the cost of equity. One rule for every endpoint:
      1. our own 2-year regression beta when the market explains at least
         10% of the stock's movement (R² >= 0.10);
      2. otherwise the Damodaran industry beta (unlevered, corrected for
         cash), re-levered to this company's debt-to-equity ratio:
             levered = unlevered x (1 + (1 - marginal tax) x D/E);
      3. otherwise (no industry match) the stored / external figure, named
         for what it is. The India pipeline stores 1.0 as a placeholder,
         which used to be labelled "external (yfinance)".
    Raises ValueError for an unknown industry_override. Returns (beta, details)."""
    m = MARKET_INPUTS.get((market or "us").lower(), MARKET_INPUTS["us"])
    computed, r2 = None, None
    try:
        from data_store import _conn as _bconn
        with _bconn() as _bc:
            with _bc.cursor() as _bcur:
                _bcur.execute("""SELECT beta_2y, beta_r2 FROM stock_signatures
                                 WHERE ticker = %s AND beta_2y IS NOT NULL
                                 ORDER BY date DESC LIMIT 1""", (raw_ticker,))
                _br = _bcur.fetchone()
        if _br and _br[0] is not None:
            computed = float(_br[0])
            r2 = float(_br[1]) if _br[1] is not None else None
    except Exception:
        pass
    details = {"computed_beta": round(computed, 3) if computed is not None else None,
               "regression_r2": round(r2, 3) if r2 is not None else None,
               "bounds": [floor, ceiling]}
    # Lambda and beta (Yllod, 31 Dec 2026): Damodaran's lambda method pairs
    # lambda with a global (bottom-up) industry beta. Our regression is
    # against an Indian index, so an exporter's low regression beta already
    # reflects its low exposure to India; with lambda < 1 on top, that
    # exposure was taken out twice (COFORGE, LTM, PERSISTENT and six others
    # fell below cost of debt + 1.5). With a valid lambda override below 1,
    # the global industry beta is used instead of the regression.
    _lam_global = False
    if float(m.get("country_risk_premium") or 0.0) > 0:
        try:
            _lam_v, _ = _country_lambda(raw_ticker)
            _lam_global = _lam_v < 1.0
        except Exception:
            _lam_global = False
    if _lam_global:
        _ind_pre = _damodaran_industry(info, industry_override)[0]
        if not _ind_pre:
            _lam_global = False
            details["lambda_beta_note"] = ("lambda override below 1 but no Damodaran industry "
                                           "match, so the own regression rule applies")
    if computed is not None and r2 is not None and r2 >= 0.10 and not _lam_global:
        raw, source = computed, "computed from own price history (2y daily, R² >= 0.10)"
    else:
        ind, match, label = _damodaran_industry(info, industry_override)
        if ind and ind in FINANCIAL_LEVERED_BETAS:
            raw = FINANCIAL_LEVERED_BETAS[ind]
            source = f"industry beta: {ind} (Damodaran), levered"
            details.update({
                "why": ("lambda override below 1: global industry beta (Damodaran's pairing)"
                        if _lam_global else
                        "own regression R² below 0.10" if computed is not None
                        else "no own regression available"),
                "industry": ind, "industry_match": match, "industry_label_used": label,
                "levered_beta": raw, "industry_source": INDUSTRY_BETAS_SOURCE.replace(
                    "unlevered beta corrected for cash", "levered beta"),
                "financial_firm_note": ("debt is the raw material of a financial firm, so the "
                                        "industry's levered beta is used without re-levering"),
                "override": "add beta_industry=<Damodaran industry> to the URL to choose another"})
        elif ind:
            bu = INDUSTRY_BETAS[ind]
            t = m.get("marginal_tax", 0.25)
            de = max(float(de_ratio or 0.0), 0.0)
            raw = bu * (1 + (1 - t) * de)
            source = f"industry beta: {ind} (Damodaran), re-levered"
            details.update({
                "why": (("lambda override below 1: Damodaran's lambda method pairs lambda with a "
                         "global industry beta; a regression against the Indian index already "
                         "reflects low exposure to India"
                         + (f" (own regression {computed:.2f}, R² {r2:.2f}, not used)"
                            if computed is not None and r2 is not None else ""))
                        if _lam_global else
                        "own regression R² below 0.10" if computed is not None
                        else "no own regression available"),
                "industry": ind, "industry_match": match, "industry_label_used": label,
                "unlevered_beta": bu, "debt_to_equity": round(de, 4),
                "tax_for_relevering": t, "industry_source": INDUSTRY_BETAS_SOURCE,
                "override": "add beta_industry=<Damodaran industry> to the URL to choose another"})
        else:
            raw = float((info or {}).get("beta") or 1.0)
            ds = str((info or {}).get("_data_source") or "")
            source = ("stored value (the India pipeline stores 1.0 as a placeholder)"
                      if ds.startswith("store") else "external (data provider)")
            details["why"] = "own regression unusable and no industry match for this company"
    # The floor and ceiling guard against a bad SINGLE-STOCK estimate (a
    # regression or a provider's figure). An industry beta is an average
    # over hundreds of firms; flooring it would overstate the cost of
    # equity for genuinely defensive industries (tobacco 0.37, utilities
    # 0.33), so it is used as is.
    if source.startswith("industry beta"):
        used = raw
        details["bounds_note"] = "floor and ceiling apply to single-stock betas only"
    else:
        used = max(floor, min(raw, ceiling))
    details.update({"source": source, "raw": round(raw, 3), "used": round(used, 3),
                    "clamped": abs(raw - used) > 1e-9})
    return used, details


@app.get("/valuation")
def get_valuation(
    ticker: str = Query(...),
    market: str = Query("us"),
    advanced: bool = Query(False),          # kept for URL compatibility
    source: str = Query("auto"),
    risk_free_rate: Optional[float] = Query(None, description="Override; default from MARKET_INPUTS"),
    market_return: Optional[float] = Query(None, description="Override; default rf + ERP from MARKET_INPUTS"),
    beta_industry: Optional[str] = Query(None, description="Damodaran industry for the beta when own regression R² < 0.10"),
    growth_rate: Optional[float] = Query(None, description="Override for first-year earnings growth"),
    stable_growth: Optional[float] = Query(None, description="Override for stable growth"),
    high_growth_years: int = Query(5, description="Years before stable growth"),
    stable_roe: Optional[float] = Query(None, description="Override for ROE in the stable stage"),
):
    """Two-stage equity valuation (dividend discount with sustainable payout).

    Earnings belong to shareholders, so they are discounted at the COST OF
    EQUITY, not WACC. Growth has to be paid for: a company earning ROE can
    grow at g only by retaining g / ROE of its earnings, so the cash paid out
    is EPS x (1 - g / ROE). That ties growth to reinvestment instead of
    assuming earnings grow while all of them are paid out.

    Stage 1 (high_growth_years): growth fades in a straight line from the
    company's own earnings growth to stable growth, as in the DCF.
    Stage 2 (perpetuity): stable growth, capped at the risk-free rate.
        Value = sum of PV(EPS_t x payout_t) + PV(terminal value)
        terminal value = EPS_(N+1) x (1 - g_s / ROE_s) / (Ke - g_s)
    """
    try:
        info, income_df, balance_df, cashflow_df, data_source = get_company_data(
            ticker=ticker, market=market, source=source
        )
        notes = []
        raw_ticker = ticker.upper()
        if market.lower() == "india" and not raw_ticker.endswith(".NS"):
            raw_ticker += ".NS"

        def _num(v):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return None
            return v if v == v and abs(v) != float("inf") else None

        def _label(df, exact, contains, exclude=()):
            """Exact labels first, then the first label containing `contains`
            and none of `exclude`. Substring-first matching picked the wrong
            line before (for example a figure that includes minority holders)."""
            if df is None or df.empty:
                return None
            for e in exact:
                if e in df.index:
                    return e
            for idx in df.index:
                low = idx.lower()
                if contains in low and not any(x in low for x in exclude):
                    return idx
            return None

        def _col_year(c):
            y = getattr(c, "year", None)
            if y is not None:
                return int(y)
            try:
                return int(str(c)[:4])
            except ValueError:
                return None

        current_price = _num(info.get("currentPrice")) or _num(info.get("regularMarketPrice"))
        eps_latest    = _num(info.get("trailingEps"))
        book_value    = _num(info.get("bookValue"))
        shares        = _num(info.get("sharesOutstanding")) or _num(info.get("impliedSharesOutstanding"))
        market_cap    = _num(info.get("marketCap")) or (
            current_price * shares if current_price and shares else None)

        # ── Net income and equity by fiscal year (newest first) ─────────────
        ni_row = _label(income_df, ["Net Income Common Stockholders", "Net Income"],
                        "net income", exclude=("minority", "noncontrolling", "including"))
        eq_row = _label(balance_df, ["Total Stockholders Equity", "Stockholders Equity",
                                     "Common Stock Equity"],
                        "stockholders equity", exclude=("gross", "minority", "noncontrolling"))
        eq_by_year = {}
        if eq_row is not None:
            for c in balance_df.columns:
                y, v = _col_year(c), _num(balance_df.loc[eq_row, c])
                if y is not None and v is not None and y not in eq_by_year:
                    eq_by_year[y] = v
        years, ni_hist = [], []
        # Profit from DISCONTINUED operations (a demerger or sale) is a
        # one-off, not earnings the business will repeat, so it is removed:
        # parent profit - (total profit - profit excluding discontinued).
        # Example: HUL FY2026 includes a 4,407 cr gain from the ice cream
        # demerger, which inflated EPS by about 40%.
        _tot_r = ("Net Income Including Noncontrolling Interests"
                  if "Net Income Including Noncontrolling Interests" in income_df.index else None)
        _cont_r = ("Net Income Continuing Operations"
                   if "Net Income Continuing Operations" in income_df.index else None)
        _disc_years = []
        if ni_row is not None:
            for c in list(income_df.columns)[:6]:
                v = _num(income_df.loc[ni_row, c])
                if v is not None:
                    if _tot_r and _cont_r:
                        _t, _cn = _num(income_df.loc[_tot_r, c]), _num(income_df.loc[_cont_r, c])
                        if _t is not None and _cn is not None and abs(_t - _cn) > 1:
                            v -= (_t - _cn)
                            _disc_years.append(f"FY{_col_year(c)}")
                    years.append(_col_year(c))
                    ni_hist.append(v)
        if _disc_years:
            notes.append("Profit from discontinued operations is removed from net income for "
                         + ", ".join(_disc_years) + ".")

        # ── Earnings per share used ─────────────────────────────────────────
        # History uses today's share count for every year. Bonuses and splits
        # are then consistent, but new share issues overstate past EPS.
        eps_hist = [v / shares for v in ni_hist] if shares else []
        eps0 = eps_latest if eps_latest is not None else (eps_hist[0] if eps_hist else None)
        eps_used, eps_basis = eps0, "latest year"
        if eps0 is not None and len(eps_hist) >= 3:
            avg_eps = sum(eps_hist) / len(eps_hist)     # loss years included
            if avg_eps > 0 and eps0 <= 0:
                eps_used = avg_eps
                eps_basis = (f"{len(eps_hist)}-year average (the latest year was a "
                             f"loss, so the average is used)")
            elif avg_eps > 0 and (eps0 > avg_eps * 1.4 or eps0 < avg_eps / 1.4):
                eps_used = avg_eps
                eps_basis = (f"{len(eps_hist)}-year average (latest year was "
                             f"{eps0 / avg_eps:.2f}x the average, so it is treated "
                             f"as unusual in either direction)")
            elif avg_eps <= 0:
                eps_used, eps_basis = avg_eps, f"{len(eps_hist)}-year average (not positive)"
        if shares and len(eps_hist) >= 2:
            notes.append("Past EPS uses today's share count. If the company issued "
                         "new shares (QIP, rights, conversion), past EPS is overstated.")

        # ── Return on equity (opening equity, median over years) ────────────
        roe_obs = []
        for y, ni in zip(years, ni_hist):
            base = eq_by_year.get(y - 1) if y is not None else None
            basis = "opening"
            if not base or base <= 0:
                base, basis = (eq_by_year.get(y) if y is not None else None), "closing"
            if base and base > 0:
                roe_obs.append(ni / base)
        roe = sorted(roe_obs)[len(roe_obs) // 2] if roe_obs else None
        if roe is None and _num(info.get("returnOnEquity")) is not None:
            roe = _num(info.get("returnOnEquity"))
        roe_latest = roe_obs[0] if roe_obs else roe

        # ── Rates ────────────────────────────────────────────────────────────
        rf, erp, mkt = _market_inputs(market, risk_free_rate, market_return)
        _td_v = _num(info.get("totalDebt")) or 0.0
        beta, beta_info = _equity_beta(raw_ticker, info, market=market,
                                       de_ratio=(_td_v / market_cap if market_cap else 0.0),
                                       industry_override=beta_industry)
        ke, _ke_info = _cost_of_equity(rf, beta, erp, market, ticker)

        g_s = stable_growth if stable_growth is not None else mkt["stable_growth"]
        g_s_capped = g_s > rf
        if g_s_capped:
            g_s = rf
            notes.append("Stable growth was capped at the risk-free rate: no company "
                         "outgrows the economy forever.")

        # First-year growth: median year-on-year growth of net income
        if growth_rate is not None:
            g1, g1_basis = growth_rate, "user input"
        else:
            rates = [(ni_hist[i] - ni_hist[i + 1]) / ni_hist[i + 1]
                     for i in range(len(ni_hist) - 1)
                     if ni_hist[i] > 0 and ni_hist[i + 1] > 0]
            if rates:
                rates.sort()
                n_r = len(rates)
                g1 = (rates[n_r // 2] if n_r % 2
                      else (rates[n_r // 2 - 1] + rates[n_r // 2]) / 2)
                g1_basis = f"median year-on-year net income growth ({n_r} years)"
            else:
                g1, g1_basis = g_s, "no usable history: stable growth from year one"

        roe_s = stable_roe if stable_roe is not None else roe
        if roe is not None and g1 > roe:
            notes.append(f"First-year growth ({g1:.1%}) was above ROE ({roe:.1%}). "
                         f"Growing faster than ROE needs new equity, so it was "
                         f"capped at ROE.")
            g1 = roe

        n = max(int(high_growth_years), 1)
        path = [g1 + (g_s - g1) * (t / n) for t in range(n)]  # same fade as the DCF

        def _value(ke_, gs_):
            if eps_used is None or eps_used <= 0 or not roe or roe <= 0 \
                    or not roe_s or roe_s <= gs_ or ke_ <= gs_:
                return None, []
            path_ = [g1 + (gs_ - g1) * (t / n) for t in range(n)]
            rows, eps_t, pv_sum = [], eps_used, 0.0
            for t in range(n):
                g_t = path_[t]
                eps_t = eps_t * (1 + g_t)
                # Retention this year pays for NEXT year's growth
                g_next = path_[t + 1] if t + 1 < n else gs_
                payout = max(0.0, 1 - g_next / roe)
                dps = eps_t * payout
                pv = dps / ((1 + ke_) ** (t + 1))
                pv_sum += pv
                rows.append({"year": f"Year {t + 1}", "growth": round(g_t, 4),
                             "eps": round(eps_t, 2), "payout": round(payout, 4),
                             "dividend": round(dps, 2), "pv": round(pv, 2)})
            eps_next = eps_t * (1 + gs_)
            tv = eps_next * (1 - gs_ / roe_s) / (ke_ - gs_)
            pv_tv = tv / ((1 + ke_) ** n)
            rows.append({"year": "Terminal", "growth": round(gs_, 4),
                         "eps": round(eps_next, 2),
                         "payout": round(1 - gs_ / roe_s, 4),
                         "terminal_value": round(tv, 2), "pv": round(pv_tv, 2)})
            return pv_sum + pv_tv, rows

        intrinsic_value, stage_rows = _value(ke, g_s)
        valuation_low, _ = _value(ke + 0.01, g_s - 0.01)
        valuation_high, _ = _value(ke - 0.01, min(g_s + 0.01, rf))

        if intrinsic_value is None:
            if eps_used is None or eps_used <= 0:
                notes.append("Earnings are not positive, so an earnings-based value "
                             "cannot be calculated.")
            elif not roe or roe <= 0:
                notes.append("Return on equity is not positive or not available, so "
                             "the payout the company can afford cannot be set.")
            elif roe_s <= g_s:
                notes.append("ROE is at or below stable growth: growth would need new "
                             "equity, and the model is not meaningful.")
        pv_terminal_share = None
        if intrinsic_value and stage_rows:
            pv_terminal_share = stage_rows[-1]["pv"] / intrinsic_value

        # ── Ratios for display ───────────────────────────────────────────────
        net_income = ni_hist[0] if ni_hist else _num(info.get("netIncome"))
        equity = eq_by_year.get(years[0]) if years and years[0] in eq_by_year else (
            next(iter(eq_by_year.values()), None))
        total_debt, _, _ = resolve_debt_and_cash(info, balance_df)
        de_ratio = (total_debt / equity) if equity else None    # a ratio, not %
        pe_ratio = _num(info.get("trailingPE")) or (
            current_price / eps0 if current_price and eps0 and eps0 > 0 else None)
        pb_ratio = _num(info.get("priceToBook")) or (
            current_price / book_value if current_price and book_value else None)

        return {
            "ticker":          ticker.upper(),
            "market":          market,
            "data_source":     data_source,
            "model":           "Two-stage equity model (dividend discount, sustainable payout)",
            "current_price":   current_price,
            "eps":             round(eps0, 2) if eps0 is not None else None,
            "pe_ratio":        round(pe_ratio, 2) if pe_ratio else None,
            "forward_pe":      info.get("forwardPE"),
            "beta":            round(beta, 3),
            "pb_ratio":        round(pb_ratio, 2) if pb_ratio else None,
            "book_value":      round(book_value, 2) if book_value else None,
            "market_cap":      market_cap,
            "roe":             round(roe_latest, 4) if roe_latest is not None else None,
            "de_ratio":        round(de_ratio, 2) if de_ratio is not None else None,
            "intrinsic_value": round(intrinsic_value, 2) if intrinsic_value else None,
            "valuation_low":   round(valuation_low, 2) if valuation_low else None,
            "valuation_high":  round(valuation_high, 2) if valuation_high else None,
            "eps_used":        round(eps_used, 2) if eps_used is not None else None,
            "eps_basis":       eps_basis,
            "eps_latest":      round(eps0, 2) if eps0 is not None else None,
            "growth_rate_used":   round(g_s, 4),
            "discount_rate_used": round(ke, 4),
            "cost_of_equity":     round(ke, 4),
            "wacc":               None,   # not used: equity cash flows take the cost of equity
            "terminal_share_of_value": (round(pv_terminal_share, 4)
                                        if pv_terminal_share is not None else None),
            "stages":          stage_rows,
            "assumptions": {
                "risk_free_rate":   round(rf, 4),
                "risk_free_basis":  (f"{mkt['gov_bond_source']} ({mkt['gov_bond_yield']:.2%}) "
                                     f"minus default spread {mkt['default_spread']:.2%}"
                                     if risk_free_rate is None else "user input"),
                "equity_risk_premium": round(erp, 4),
                "erp_basis":        mkt["erp_source"] if market_return is None else "user input (market return minus risk-free)",
                "beta":             beta_info,
                "cost_of_equity":   round(ke, 4),
                "first_year_growth": round(g1, 4),
                "first_year_growth_basis": g1_basis,
                "high_growth_years": n,
                "growth_path":      [round(g, 4) for g in path],
                "stable_growth":    round(g_s, 4),
                "stable_growth_capped_at_risk_free": g_s_capped,
                "roe_used":         round(roe, 4) if roe is not None else None,
                "roe_basis":        f"median of {len(roe_obs)} years, net income / opening equity" if roe_obs else "external figure",
                "stable_roe":       round(roe_s, 4) if roe_s is not None else None,
                "range_rule":       "Low: cost of equity +1 point, stable growth -1 point. High: cost of equity -1 point, stable growth +1 point (capped at risk-free).",
                "inputs_build":     MARKET_INPUTS_BUILD,
            },
            "notes":           notes,
            **_ownership_block(ticker, market),
        }
    except Exception as e:
        return {"error": str(e)}

# ── CALENDAR + PAPER BOOK (paste into main.py) ───────────────────────────────
CALENDAR_ENDPOINTS_BUILD = "2026-09-27"
#
# Two read-only endpoints. All the work happens in the nightly job
# (events_calendar.py all, paper_portfolio.py run); these only read what it
# stored, so they are fast and cannot hit NSE rate limits from the app.

@app.get("/calendar")
def get_calendar(
    market: str = Query("india"),
    days: int = Query(30, ge=1, le=120),
    ticker: str = Query(None, description="Only this company"),
    kinds: str = Query(None, description="Comma-separated kinds to include"),
    holdings_only: bool = Query(False),
):
    try:
        from events_calendar import upcoming, KIND_LABELS
        if market.lower() != "india":
            return {"market": market, "events": [],
                    "note": "The known-events calendar covers NSE-listed "
                            "companies. US earnings dates are not collected yet."}

        tickers = None
        if ticker:
            t = ticker.upper()
            tickers = [t if t.endswith(".NS") else t + ".NS"]
        elif holdings_only:
            from data_store import _conn
            with _conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT ticker FROM holdings WHERE market='india'")
                    tickers = [r[0] for r in cur.fetchall()] or ["__none__"]

        kind_list = [k.strip() for k in kinds.split(",")] if kinds else None
        rows = upcoming(days=days, tickers=tickers, kinds=kind_list)

        events = []
        for t, d, kind, title, detail, cert in rows:
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except Exception:
                    detail = {}
            events.append({
                "ticker": t, "symbol": t.replace(".NS", ""),
                "company": (detail or {}).get("company"),
                "date": str(d), "kind": kind,
                "label": KIND_LABELS.get(kind, kind),
                "title": title, "certainty": cert, "detail": detail or {},
            })

        return {
            "market": "india", "days": days, "count": len(events),
            "events": events,
            "certainty_key": {
                "scheduled":  "Set by the company in a filing - a fact.",
                "rule_based": "Follows from SEBI rules applied to a known date "
                              "- the date is a fact; whether anyone sells is not.",
                "estimate":   "Our reading of NSE's index rules on our own data "
                              "- a watchlist, not an announcement.",
            },
        }
    except Exception as e:
        return {"error": f"Calendar unavailable: {e}"}


@app.get("/paper-portfolio")
def get_paper_portfolio(book: str = Query("shortlist-v1")):
    try:
        from paper_portfolio import report_data
        return report_data(book)
    except Exception as e:
        return {"error": f"Paper portfolio unavailable: {e}"}

 
@app.get("/financials")
def get_financials(
    ticker: str = Query(...),
    market: str = Query("us"),
    advanced: bool = Query(False),          # kept for URL compatibility
    source: str = Query("auto"),
):
    try:
        info, income_df, balance_df, cashflow_df, data_source = get_company_data(
            ticker=ticker, market=market, source=source
        )
        shares = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
 
        def df_to_serializable(df, n=6):
            if df is None or df.empty:
                return {}
            out = {}
            for col in df.columns[:n]:
                try:
                    yr = str(col.year)
                except Exception:
                    yr = str(col)
                row = {}
                for idx in df.index:
                    try:
                        v = float(df.loc[idx, col])
                        row[idx] = None if (math.isnan(v) or math.isinf(v)) else v
                    except Exception:
                        row[idx] = None
                out[yr] = row
            return out
 
        income        = df_to_serializable(income_df)
        cashflow      = df_to_serializable(cashflow_df)
        balance_sheet = df_to_serializable(balance_df)
 
        # Per-year Basic EPS derived from NI / shares (store has no EPS rows)
        if shares:
            for yr, row in income.items():
                ni = row.get("Net Income")
                if ni and "Basic EPS" not in row:
                    row["Basic EPS"] = round(ni / shares, 2)
 
        # ROE per year: DuPont when total assets exist, plain NI/equity otherwise
        roe_dupont = {}
        for year, row in income.items():
            ni  = row.get("Net Income") or 0
            bal = balance_sheet.get(year, {})
            equity = (bal.get("Total Stockholders Equity")
                      or bal.get("Stockholders Equity") or 0)
            assets = bal.get("Total Assets")
            try:
                if assets and equity and row.get("Total Revenue"):
                    rev = row["Total Revenue"]
                    roe_val = (ni / rev) * (rev / assets) * (assets / equity)
                elif equity:
                    roe_val = ni / equity
                else:
                    roe_val = 0.0
                roe_dupont[year] = 0.0 if (math.isnan(roe_val) or math.isinf(roe_val)) else roe_val
            except (ZeroDivisionError, TypeError):
                roe_dupont[year] = 0.0
 
        return {
            "data_source":      data_source,
            "income_statement": income,
            "cash_flow":        cashflow,
            "balance_sheet":    balance_sheet,
            "dupont_roe":       roe_dupont,
        }
    except Exception as e:
        return {"error": str(e)}


# ── Sector P/E medians (hardcoded, update quarterly) ──────────────────────────
SECTOR_PE_MEDIANS = {
    # India sectors
    "Financial Services":        18.0,
    "Banking":                   14.0,
    "Insurance":                 22.0,
    "Technology":                28.0,
    "Consumer Defensive":        35.0,
    "Consumer Cyclical":         30.0,
    "Healthcare":                32.0,
    "Energy":                    12.0,
    "Basic Materials":           14.0,
    "Industrials":               22.0,
    "Communication Services":    20.0,
    "Real Estate":               25.0,
    "Utilities":                 16.0,
    # US sectors
    "Information Technology":    30.0,
    "Health Care":               25.0,
    "Financials":                14.0,
    "Consumer Discretionary":    28.0,
    "Consumer Staples":          22.0,
    "Industrials_US":            22.0,
    "Materials":                 16.0,
    "Energy_US":                 12.0,
    "Utilities_US":              18.0,
    "Real Estate_US":            35.0,
    "Communication Services_US": 20.0,
    # Default
    "Unknown":                   20.0,
}
 
 
@app.get("/convergence")
def get_convergence(
    ticker: str = Query(...),
    market: str = Query("us"),
    source: str = Query("auto", description="auto / yfinance / fmp"),
    risk_free_rate: Optional[float] = Query(None),
    market_return: Optional[float] = Query(None),
    terminal_growth_rate: Optional[float] = Query(None, description="Default: rates table stable growth (India 5%, US 3%)"),
    margin_of_safety: float = Query(0.25),
    # The DCF tab's other inputs, so Convergence's DCF is the DCF tab's value
    projection_years: int = Query(10),
    beta_floor: float = Query(0.50),
    beta_ceiling: float = Query(2.50),
    margin_basis: Optional[str] = Query(None),
):
    """
    Convergence Engine - 5 valuation methods aggregated into one consensus signal.
 
    Methods:
    1. DCF (FCFF-based)         - cash flow intrinsic value
    2. Earnings Power Value     - zero-growth floor value (Bruce Greenwald)
    3. Graham Number            - Benjamin Graham's formula
    4. Relative Valuation       - sector P/E median × EPS
    5. Historical P/E Mean      - reversion to historical average multiple
 
    Outputs:
    - Individual intrinsic values per method
    - Upside/downside per method
    - Consensus intrinsic value (trimmed mean)
    - Confidence score (% of models agreeing on direction)
    - Model convergence signal
    - Margin of safety buy zone
    """
    # Rates from the same table as /dcf and /valuation
    _rf_in, _mr_in = risk_free_rate, market_return
    risk_free_rate, _erp_c, _ = _market_inputs(market, risk_free_rate, market_return)
    market_return = risk_free_rate + _erp_c
    try:
        # ── Fetch data ────────────────────────────────────────────────────────
        raw_ticker = ticker.upper()
        if market.lower() == "india" and not raw_ticker.endswith(".NS"):
            raw_ticker += ".NS"
        _reit = _india_reit_reason(raw_ticker, market)
        if _reit:
            return _reit
 
        try:
            info, income_df, balance_df, cashflow_df, data_source = get_company_data(
                ticker=ticker, market=market, source=source
            )
        except Exception as e:
            return {"error": f"Data fetch failed: {e}"}
        _reit = _india_reit_reason(raw_ticker, market, info.get("industry"))
        if _reit:
            return _reit
 
        # ── Info fields ───────────────────────────────────────────────────────
        current_price      = info.get("currentPrice") or info.get("regularMarketPrice")
        shares_outstanding = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
        market_cap         = info.get("marketCap")
        total_debt, total_cash, _debt_note = resolve_debt_and_cash(info, balance_df)
        _mc_b = market_cap or ((current_price * shares_outstanding)
                               if current_price and shares_outstanding else None)
        beta, _conv_beta_info = _equity_beta(raw_ticker, info, market=market,
                                             de_ratio=(total_debt / _mc_b if _mc_b else 0.0))
        eps                = info.get("trailingEps")
        pe_ratio           = info.get("trailingPE")
        book_value         = info.get("bookValue")
        sector             = info.get("sector", "Unknown")
        company_name       = info.get("longName", raw_ticker)
        roe                = info.get("returnOnEquity")
 
        if not current_price:
            return {"error": "Current price not available for this ticker."}
        if not shares_outstanding or shares_outstanding == 0:
            return {"error": "Shares outstanding not available."}
 
        # ── Helpers ───────────────────────────────────────────────────────────
        def find_row(df, *keywords):
            for idx in df.index:
                if all(k.lower() in idx.lower() for k in keywords):
                    return idx
            return None
 
        def safe_float(df, row_key, col=0):
            if row_key is None or df is None or df.empty:
                return None
            try:
                val = df.loc[row_key].iloc[col]
                if val is None or str(val) == "nan":
                    return None
                return float(val)
            except Exception:
                return None
 
        def upside(intrinsic, price):
            if intrinsic is None or price is None or price == 0:
                return None
            return round((intrinsic - price) / price * 100, 2)
 
        def signal(up):
            if up is None:
                return "N/A"
            if up > 30:  return "Strong Buy"
            if up > 10:  return "Buy"
            if up > -10: return "Hold"
            if up > -30: return "Sell"
            return "Strong Sell"
 
        # ── WACC ──────────────────────────────────────────────────────────────
        cost_of_equity, _ke_info = _cost_of_equity(
            risk_free_rate, beta, market_return - risk_free_rate, market, ticker)
        interest_row   = find_row(income_df, "interest", "expense")
        interest_exp   = abs(safe_float(income_df, interest_row) or 0.0)
        cost_of_debt   = max(0.03, min(interest_exp / total_debt, 0.15)) if total_debt > 0 and interest_exp > 0 else 0.06
 
        # Actual debt only: zero debt means WACC = cost of equity. (A missing
        # debt figure used to become 20% of market cap, and a missing price an
        # 80/20 split: debt the company does not have, which lowered WACC.)
        _mc_w = market_cap or ((current_price * shares_outstanding)
                               if current_price and shares_outstanding else None)
        equity_val = _mc_w or 1.0
        debt_val   = total_debt if (total_debt and total_debt > 0 and _mc_w) else 0.0
        total_capital = equity_val + debt_val
 
        # Approximate avg tax rate from income statement
        pretax_row = find_row(income_df, "pretax") or find_row(income_df, "income before tax")
        tax_row    = find_row(income_df, "tax", "provision") or find_row(income_df, "income tax")
        pretax_val = safe_float(income_df, pretax_row) or 0
        tax_val    = safe_float(income_df, tax_row)    or 0
        avg_tax    = max(0.05, min(abs(tax_val / pretax_val), 0.40)) if pretax_val != 0 else 0.25
 
        wacc = (
            (equity_val / total_capital) * cost_of_equity +
            (debt_val   / total_capital) * cost_of_debt
            * (1 - float(MARKET_INPUTS.get((market or "us").lower(), MARKET_INPUTS["us"]).get("marginal_tax") or 0.25))
        )
        _wacc_basis = "Convergence's own estimate (the DCF engine could not run)"
        _bridge_net = total_cash - total_debt      # replaced by the engine's bridge
        _bridge_basis = "cash - debt (the DCF engine could not run)"

        results = {}

        # ─────────────────────────────────────────────────────────────────────
        # METHOD 1: DCF, the SAME engine as the DCF tab (decided Dec 2026).
        # It used to be a one-year Gordon model with its own WACC, so the two
        # tabs gave different values for the same company. The engine's WACC,
        # tax rate and equity bridge are also used by Earnings Power Value.
        # ─────────────────────────────────────────────────────────────────────
        _eng = None
        try:
            _eng = _dcf_engine(ticker=ticker, market=market, source=source,
                               risk_free_rate=_rf_in, market_return=_mr_in,
                               terminal_growth_rate=terminal_growth_rate,
                               margin_of_safety=margin_of_safety,
                               projection_years=projection_years,
                               beta_floor=beta_floor, beta_ceiling=beta_ceiling,
                               margin_basis=margin_basis)
        except Exception as e:
            _eng = {"error": str(e)}
        if _eng and not _eng.get("error"):
            wacc           = _eng["wacc"]
            cost_of_equity = _eng["cost_of_equity"]
            cost_of_debt   = _eng["cost_of_debt"]
            avg_tax        = _eng["avg_tax_rate_used"]
            beta           = _eng["beta_used"]
            _wacc_basis    = "DCF engine (same as the DCF tab)"
            _bridge_net    = _eng["equity_value_dcf"] - _eng["enterprise_value"]
            _bridge_basis  = "DCF engine's equity bridge (same as the DCF tab)"
            dcf_value      = _eng.get("intrinsic_value_per_share")
            _eng_verdict   = _eng.get("verdict")
            # A value the DCF tab declines to rate does not vote in the
            # consensus; it is still shown.
            _excluded = _eng_verdict in ("Data Error", "Not Meaningful", "Model Not Reliable")
            results["dcf"] = {
                "method":          "DCF (FCFF)",
                "description":     "Free cash flow to the firm, discounted at WACC: the DCF tab's engine",
                "intrinsic_value": round(dcf_value, 2) if dcf_value is not None else None,
                "upside_pct":      upside(dcf_value, current_price),
                "signal":          (_eng_verdict if _excluded
                                    else signal(upside(dcf_value, current_price))),
                "confidence":      ("Low" if _excluded or not dcf_value or dcf_value <= 0
                                    else "High"),
                "excluded_from_consensus": bool(_excluded),
                "excluded_reason": _eng.get("reliability_warning") if _excluded else None,
                "inputs":          {"wacc": round(wacc, 4),
                                    "terminal_growth": _eng.get("derived_growth_rates", {}).get("terminal_growth"),
                                    "dcf_build": _eng.get("dcf_build"),
                                    "verdict_on_dcf_tab": _eng_verdict},
            }
        else:
            results["dcf"] = {"method": "DCF (FCFF)", "intrinsic_value": None,
                              "excluded_from_consensus": True,
                              "error": (_eng or {}).get("error", "DCF engine returned nothing")}
 
        # ─────────────────────────────────────────────────────────────────────
        # METHOD 2 - EARNINGS POWER VALUE (EPV)
        # Bruce Greenwald: value assuming zero growth - conservative floor
        # EPV = Normalized EBIT * (1 - tax) / WACC
        # ─────────────────────────────────────────────────────────────────────
        try:
            ebit_row = (find_row(income_df, "ebit")
                        or find_row(income_df, "operating income")
                        or find_row(income_df, "income from operations"))
 
            # Average EBIT over available years for normalization
            ebit_values = []
            _epv_ebit_basis = "income statement"
            if _eng and not _eng.get("error"):
                # Operating profit before interest from the DCF engine's
                # history (Ind-AS expenses include finance costs, which the
                # engine takes out), latest 5 years.
                ebit_values = [r["nop"] for r in (_eng.get("historical_table") or [])[:5]
                               if r.get("nop") is not None and r["nop"] > 0]
                _epv_ebit_basis = "DCF engine: revenue - operating expenses, before interest"
            if not ebit_values and ebit_row:
                for col in range(min(len(income_df.columns), 5)):
                    v = safe_float(income_df, ebit_row, col)
                    if v and v > 0:
                        ebit_values.append(v)
 
            if not ebit_values:
                revenue_row = find_row(income_df, "total revenue") or find_row(income_df, "revenue")
                opex_row    = (find_row(income_df, "total expenses")
                               or find_row(income_df, "total operating expenses")
                               or find_row(income_df, "operating expense"))
                # Derive EBIT from revenue - opex if no direct row
                rev_vals  = [safe_float(income_df, revenue_row, c) for c in range(min(len(income_df.columns), 5))]
                opex_vals = [safe_float(income_df, opex_row,    c) for c in range(min(len(income_df.columns), 5))]
                ebit_values = [r - o for r, o in zip(rev_vals, opex_vals)
                               if r is not None and o is not None and (r - o) > 0]
 
            if ebit_values and wacc > 0:
                norm_ebit  = sum(ebit_values) / len(ebit_values)
                nopat      = norm_ebit * (1 - avg_tax)
                ev_epv     = nopat / wacc
                equity_epv = ev_epv + _bridge_net
                epv_value  = equity_epv / shares_outstanding
            else:
                epv_value = None
 
            results["epv"] = {
                "method":          "Earnings Power Value",
                "description":     "Normalized EBIT × (1-t) / WACC - zero-growth conservative floor",
                "intrinsic_value": round(epv_value, 2) if epv_value else None,
                "upside_pct":      upside(epv_value, current_price),
                "signal":          signal(upside(epv_value, current_price)),
                "confidence":      "Medium",
                "inputs":          {"normalized_ebit_years": len(ebit_values), "wacc": round(wacc, 4),
                                    "ebit_basis": _epv_ebit_basis, "bridge_basis": _bridge_basis},
            }
        except Exception as e:
            results["epv"] = {"method": "Earnings Power Value", "intrinsic_value": None, "error": str(e)}
 
        # ─────────────────────────────────────────────────────────────────────
        # METHOD 3 - GRAHAM NUMBER
        # √(22.5 × EPS × Book Value per Share)
        # Benjamin Graham's formula - value investing classic
        # ─────────────────────────────────────────────────────────────────────
        try:
            # Get EPS from info or derive from net income / shares
            g_eps = eps
            if not g_eps or g_eps <= 0:
                ni_row = find_row(income_df, "net income")
                ni     = safe_float(income_df, ni_row)
                if ni and ni > 0 and shares_outstanding:
                    g_eps = ni / shares_outstanding
 
            # Get book value per share from info or derive from balance sheet
            g_bv = book_value
            if not g_bv or g_bv <= 0:
                eq_row = (find_row(balance_df, "stockholders equity")
                          or find_row(balance_df, "total equity")
                          or find_row(balance_df, "shareholders equity"))
                equity = safe_float(balance_df, eq_row)
                if equity and equity > 0 and shares_outstanding:
                    g_bv = equity / shares_outstanding
 
            if g_eps and g_bv and g_eps > 0 and g_bv > 0:
                graham_value = (22.5 * g_eps * g_bv) ** 0.5
            else:
                graham_value = None
 
            results["graham"] = {
                "method":          "Graham Number",
                "description":     "√(22.5 × EPS × Book Value) - Benjamin Graham's formula",
                "intrinsic_value": round(graham_value, 2) if graham_value else None,
                "upside_pct":      upside(graham_value, current_price),
                "signal":          signal(upside(graham_value, current_price)),
                "confidence":      "Medium",
                "inputs":          {
                    "eps":        round(g_eps, 2) if g_eps else None,
                    "book_value": round(g_bv,  2) if g_bv  else None,
                },
            }
        except Exception as e:
            results["graham"] = {"method": "Graham Number", "intrinsic_value": None, "error": str(e)}
 
        # ─────────────────────────────────────────────────────────────────────
        # METHOD 4 - RELATIVE VALUATION (Sector P/E)
        # Fair Value = EPS × Sector Median P/E
        # ─────────────────────────────────────────────────────────────────────
        try:
            sector_pe = SECTOR_PE_MEDIANS.get(sector, SECTOR_PE_MEDIANS["Unknown"])
 
            r_eps = eps
            if not r_eps or r_eps <= 0:
                ni_row = find_row(income_df, "net income")
                ni     = safe_float(income_df, ni_row)
                if ni and ni > 0 and shares_outstanding:
                    r_eps = ni / shares_outstanding
 
            if r_eps and r_eps > 0:
                relative_value = r_eps * sector_pe
            else:
                relative_value = None
 
            # P/E premium/discount to sector
            pe_vs_sector = None
            if pe_ratio and sector_pe:
                pe_vs_sector = round((pe_ratio - sector_pe) / sector_pe * 100, 1)
 
            results["relative"] = {
                "method":           "Relative Valuation",
                "description":      f"EPS × {sector} sector median P/E ({sector_pe}x)",
                "intrinsic_value":  round(relative_value, 2) if relative_value else None,
                "upside_pct":       upside(relative_value, current_price),
                "signal":           signal(upside(relative_value, current_price)),
                "confidence":       "Medium",
                "inputs":           {
                    "sector":          sector,
                    "sector_median_pe": sector_pe,
                    "stock_pe":        round(pe_ratio, 2) if pe_ratio else None,
                    "pe_vs_sector_pct": pe_vs_sector,
                },
            }
        except Exception as e:
            results["relative"] = {"method": "Relative Valuation", "intrinsic_value": None, "error": str(e)}
 
        # ─────────────────────────────────────────────────────────────────────
        # METHOD 5 - HISTORICAL P/E MEAN REVERSION
        # Fair Value = EPS × 5-year average P/E
        # Uses cache to avoid re-hitting yfinance
        # ─────────────────────────────────────────────────────────────────────
        try:
            hist_pe_value = None
            avg_hist_pe   = None
            hist_pe_years = 0
 
            # STORE FIRST: daily closes from our own price_history table.
            # yfinance only as fallback for tickers not yet price-backfilled.
            hist_price = None
            try:
                from data_store import get_price_history
                ph = get_price_history(raw_ticker, market, days=1900)
                if ph and len(ph) > 200:
                    import pandas as pd
                    hist_price = pd.DataFrame(ph, columns=["Date", "Close"])
                    hist_price["Date"] = pd.to_datetime(hist_price["Date"])
                    hist_price = hist_price.set_index("Date")
            except Exception:
                hist_price = None
 
            if hist_price is None:
                import yfinance as yf
                hist_cache_key = f"hist_price:{raw_ticker}"
                hist_price = _cache_get(hist_cache_key)
                if hist_price is None:
                    try:
                        stock_yf   = yf.Ticker(raw_ticker)
                        hist_price = _with_retry(
                            lambda: stock_yf.history(period="5y", interval="1mo"),
                            max_retries=3, base_delay=2.0
                        )
                        if hist_price is not None and not hist_price.empty:
                            _cache_set(hist_cache_key, hist_price)
                    except Exception:
                        hist_price = None
 
            if hist_price is not None and not hist_price.empty:
                # Get trailing EPS for each year from financials
                ni_row   = find_row(income_df, "net income")
                hist_pes = []
 
                if ni_row and shares_outstanding:
                    for col in range(min(len(income_df.columns), 5)):
                        ni_hist = safe_float(income_df, ni_row, col)
                        if ni_hist and ni_hist > 0:
                            eps_hist = ni_hist / shares_outstanding
                            # Get average price for that year
                            try:
                                year_str  = str(income_df.columns[col].year)
                                yr_prices = hist_price[hist_price.index.year == int(year_str)]["Close"]
                                if not yr_prices.empty:
                                    avg_price_yr = float(yr_prices.mean())
                                    pe_yr        = avg_price_yr / eps_hist
                                    if 0 < pe_yr < 200:   # sanity check
                                        hist_pes.append(pe_yr)
                            except Exception:
                                pass
 
                if hist_pes:
                    avg_hist_pe   = sum(hist_pes) / len(hist_pes)
                    hist_pe_years = len(hist_pes)
                    h_eps         = eps
                    if not h_eps or h_eps <= 0:
                        ni_row = find_row(income_df, "net income")
                        ni     = safe_float(income_df, ni_row)
                        if ni and ni > 0 and shares_outstanding:
                            h_eps = ni / shares_outstanding
                    if h_eps and h_eps > 0:
                        hist_pe_value = h_eps * avg_hist_pe
 
            results["historical_pe"] = {
                "method":          "Historical P/E Reversion",
                "description":     f"EPS × {hist_pe_years}-year avg P/E - mean reversion signal",
                "intrinsic_value": round(hist_pe_value, 2) if hist_pe_value else None,
                "upside_pct":      upside(hist_pe_value, current_price),
                "signal":          signal(upside(hist_pe_value, current_price)),
                "confidence":      "High" if hist_pe_years >= 4 else "Low",
                "inputs":          {
                    "avg_historical_pe": round(avg_hist_pe, 2) if avg_hist_pe else None,
                    "current_pe":        round(pe_ratio, 2)    if pe_ratio    else None,
                    "years_of_data":     hist_pe_years,
                },
            }
        except Exception as e:
            results["historical_pe"] = {"method": "Historical P/E Reversion", "intrinsic_value": None, "error": str(e)}
 
        # ─────────────────────────────────────────────────────────────────────
        # CONSENSUS - Trimmed mean of valid intrinsic values
        # ─────────────────────────────────────────────────────────────────────
        _voting = {k: r for k, r in results.items() if not r.get("excluded_from_consensus")}
        valid_values = [
            r["intrinsic_value"]
            for r in _voting.values()
            if r.get("intrinsic_value") is not None and r["intrinsic_value"] > 0
        ]
 
        consensus_value = None
        if valid_values:
            # Trimmed mean - drop highest and lowest if we have 4+ values
            sorted_vals = sorted(valid_values)
            if len(sorted_vals) >= 4:
                trimmed = sorted_vals[1:-1]
            else:
                trimmed = sorted_vals
            consensus_value = sum(trimmed) / len(trimmed)
 
        # ─────────────────────────────────────────────────────────────────────
        # CONFIDENCE SCORE - % of models agreeing on direction (Buy/Sell)
        # ─────────────────────────────────────────────────────────────────────
        buy_signals  = sum(1 for r in _voting.values()
                           if r.get("upside_pct") is not None and r["upside_pct"] > 10)
        sell_signals = sum(1 for r in _voting.values()
                           if r.get("upside_pct") is not None and r["upside_pct"] < -10)
        total_valid  = sum(1 for r in _voting.values() if r.get("upside_pct") is not None)
 
        if total_valid > 0:
            dominant    = max(buy_signals, sell_signals)
            confidence  = round((dominant / total_valid) * 100)
            direction   = "Bullish" if buy_signals >= sell_signals else "Bearish"
        else:
            confidence  = 0
            direction   = "Neutral"
 
        # ─────────────────────────────────────────────────────────────────────
        # CONVERGENCE SIGNAL
        # ─────────────────────────────────────────────────────────────────────
        consensus_upside = upside(consensus_value, current_price)
 
        if confidence >= 80 and consensus_upside and consensus_upside > 20:
            convergence_signal = "Strong Buy"
        elif confidence >= 60 and consensus_upside and consensus_upside > 10:
            convergence_signal = "Buy"
        elif confidence >= 80 and consensus_upside and consensus_upside < -20:
            convergence_signal = "Strong Sell"
        elif confidence >= 60 and consensus_upside and consensus_upside < -10:
            convergence_signal = "Sell"
        else:
            convergence_signal = "Hold / Inconclusive"
 
        # ─────────────────────────────────────────────────────────────────────
        # BUY ZONE (Margin of Safety applied to consensus)
        # ─────────────────────────────────────────────────────────────────────
        buy_zone = round(consensus_value * (1 - margin_of_safety), 2) if consensus_value else None
 
        at_buy_zone = (
            buy_zone is not None
            and current_price is not None
            and current_price <= buy_zone * 1.05  # within 5% of buy zone
        )
 
        # ─────────────────────────────────────────────────────────────────────
        # VALUE RANGE (bear / base / bull)
        # ─────────────────────────────────────────────────────────────────────
        bear_value = min(valid_values) if valid_values else None
        bull_value = max(valid_values) if valid_values else None
 
        # ─────────────────────────────────────────────────────────────────────
        # RESPONSE
        # ─────────────────────────────────────────────────────────────────────
        return {
            "ticker":       raw_ticker,
            "company_name": company_name,
            "sector":       sector,
            "market":       market,
            "data_source":  data_source,
            "debt_note":    _debt_note,
            "current_price": current_price,
 
            # Individual model results
            "models": results,
 
            # Consensus
            "consensus": {
                "intrinsic_value":   round(consensus_value, 2) if consensus_value else None,
                "upside_pct":        round(consensus_upside, 2) if consensus_upside else None,
                "convergence_signal": convergence_signal,
                "confidence_pct":    confidence,
                "direction":         direction,
                "models_used":       total_valid,
                "buy_signals":       buy_signals,
                "sell_signals":      sell_signals,
            },
 
            # Buy zone
            "buy_zone": {
                "price":          buy_zone,
                "mos_used":       margin_of_safety,
                "at_buy_zone":    at_buy_zone,
                "status":         "AT BUY ZONE ⚡" if at_buy_zone else (
                    f"{round((current_price - buy_zone) / buy_zone * 100, 1)}% above buy zone"
                    if buy_zone and current_price and current_price > buy_zone else "Below buy zone"
                ) if buy_zone else "N/A",
            },
 
            # Value range
            "value_range": {
                "bear": round(bear_value, 2) if bear_value else None,
                "base": round(consensus_value, 2) if consensus_value else None,
                "bull": round(bull_value, 2) if bull_value else None,
            },
 
            "method_note": ("Five methods; the consensus is a trimmed mean of the methods "
                            "with a positive value. The DCF is the DCF tab's engine; a DCF the "
                            "DCF tab does not rate (Data Error, Not Meaningful, Model Not "
                            "Reliable) is shown but does not vote."),
            "dcf_engine": ({"dcf_build": _eng.get("dcf_build"), "verdict": _eng.get("verdict"),
                            "sanity_checks": _eng.get("sanity_checks"),
                            "reliability_warning": _eng.get("reliability_warning"),
                            "data_quality_warnings": _eng.get("data_quality_warnings")}
                           if _eng and not _eng.get("error") else None),

            # Model assumptions
            "assumptions": {
                "wacc_basis":          _wacc_basis,
                "wacc":                round(wacc, 4),
                "cost_of_equity":      round(cost_of_equity, 4),
                "cost_of_debt":        round(cost_of_debt, 4),
                "avg_tax_rate":        round(avg_tax, 4),
                "beta":                beta,
                "risk_free_rate":      risk_free_rate,
                "market_return":       market_return,
                "terminal_growth":     _default_terminal_growth(market, terminal_growth_rate),
            },
        }
 
    except Exception as e:
        return {"error": str(e)}
 

# ─────────────────────────────────────────────────────────────────────────────
#  /dcf  - yfinance for India default, FMP for US / Advanced
# ─────────────────────────────────────────────────────────────────────────────

# Requires: from fmp_data_layer import get_company_data   (add this import to main.py)
DCF_BUILD = "2027-01-03b (share count moved to today by splits and bonuses with an ex-date after the count's own date (corporate_splits; interim count from its period end); a year with no cost line is missing data, not a 100% margin (revenue - operating income used when that exists; none for the latest year: not computed); fast growers: history growth above 25% capped in Year 1 at 30% (positive latest FCFF or median ROIC >= WACC + 5 points) or 25%, linear fade to terminal growth over 5 years, broker and volume paths unchanged; memory chips (MU, SNDK): margin = median of the last 5 actual years (Yllod, 2 Jan 2027); 2027-01-03a: default operating margin by sector: rolling 5-year margin for Energy and Basic Materials, latest year otherwise (Yllod, 2 Jan 2027); acquisitions.csv pro-forma revenue is also the base the revenue path grows from; interim balance sheet (India, from india_data_pipeline halfyear): equity bridge and share count at the interim date, value rolled forward to that date with only the rest of Year 1 counted; 2027-01-02a: acquisitions.csv: sourced pro-forma base-year revenue for base-year capital ratios when an acquisition was consolidated late in the year (TORNTPHARM/JB); history growth needs at least 3 year-on-year rates; forecast basis compared on the basis word only (MCX); 2027-01-01a: margin_basis=rolling5 option for calibration: each projected year's margin is the average of the 5 years before it, projected years included; default unchanged (current); 2026-12-31c: with a documented lambda below 1 the beta is the Damodaran global industry beta, not the regression against the Indian index (Yllod, 31 Dec 2026); 2026-12-31b: terminal-value check against the share of a company with the same growth path, constant cash margin, same WACC and terminal growth, + 10 points (Yllod, 31 Dec 2026; was the steady-state share at terminal growth from Year 1); cost-plus volume model from volume_inputs.csv: profit and plant follow volume, revenue and working capital follow volume x price, new plant only above the utilisation cap; 100-115% message no longer asks for a longer window at 10 years; beta clamped flag only when a bound applied; investments accounted for using the equity method added in the equity bridge; minority interest at or above total equity is not a data error when owners' equity is negative and the lines agree; default horizon 10 years (calibration of 31 Dec 2026: lowest median and 90th-percentile gap to price in both markets); listed stakes and listed subsidiaries' minority holders on shares held when entered, stake % otherwise; ROIC for the moat test and the capex-heavy exception on operating capital: CWIP left out except CWIP provably over 2 years old, strict ROIC shown alongside; minority holders of listed subsidiaries in holdings.csv at market value, the rest of the filed minority interest at book; under 2 years of revenue history: Not Meaningful unless a broker forecast for Years 1-2 or a given growth rate is used; documented lease figures from lease_inputs.csv; credit rating on borrowings only, lease-adjusted rating when lease-adjusted cover is below 1.5x; undocumented lease rate = government yield + 1 point; leases and borrowings each at their own rate; tax saving on debt at the marginal rate; India lease liabilities estimated from finance costs, bounded by lease payments, deducted as debt and in WACC; all 144 Yahoo industry labels mapped to Damodaran industries; cost of equity = risk-free + beta x mature-market premium + lambda x country risk premium, lambda 1 unless a documented override; actual cost of debt only up to the synthetic rate + 2 points and not below the risk-free rate; waste companies on Environmental & Waste Services; missing interest flagged; terminal value bands: capex-heavy exception only up to 100% of EV and with positive final-year FCFF; 100-115% forecast window too short; above 115% model breakdown; capex on producing assets: CWIP commissioned over 2 years, asset turnover fades to the historical median; terminal reinvestment = g / return on new capital, = WACC unless the ROIC moat test passes (then a 10-year fade to WACC); terminal sensitivity grid; broker forecast for Years 1-2 from forecasts.csv; cost of equity vs cost of debt and WACC-growth spread checks; terminal-value check against the steady-state share; terminal growth defaults to the rates table: India 5%, US 3%; working-capital check by industry; all three tabs take the DCF tab's inputs; one DCF engine for /dcf, /convergence and /reverse-dcf; sanity checks; missing years annualised; levered industry beta for financial firms; line-by-line working capital; maintenance + growth capex; industry beta on detailed industry, no floor on industry betas; synthetic cost of debt; no assumed debt; no MI cap; data-error gate)"

 
def _json_safe(fn):
    """A NaN or infinity anywhere in the result made FastAPI fail while
    encoding the JSON, so the caller saw a bare HTTP 500 and nobody could
    tell which number broke (ADBE, KO, MNST, HSY and seven others, every
    run). Now every non-finite number is found and named:
 
      - if a HEADLINE figure (intrinsic value, upside, WACC) is non-finite,
        the valuation is refused with the list of broken fields;
      - otherwise those fields become null and the reliability warning
        names them.
 
    Either way the cause is visible, so it can be fixed at its source."""
    import functools, math
 
    def walk(obj, path, bad):
        if isinstance(obj, dict):
            return {k: walk(v, f"{path}.{k}" if path else str(k), bad)
                    for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [walk(v, f"{path}[{i}]", bad) for i, v in enumerate(obj)]
        try:
            if isinstance(obj, (int, float)) and not isinstance(obj, bool) \
                    and not math.isfinite(float(obj)):
                bad.append(path)
                return None
        except (TypeError, ValueError, OverflowError):
            pass
        if type(obj).__module__ == "numpy" and hasattr(obj, "item"):
            return walk(obj.item(), path, bad)          # numpy scalar
        return obj
 
    HEADLINE = ("intrinsic_value_per_share", "upside_downside_pct", "wacc")
 
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        result = fn(*args, **kwargs)
        if not isinstance(result, dict):
            return result
        bad = []
        clean = walk(result, "", bad)
        if not bad:
            return clean
        shown = ", ".join(bad[:8]) + (" ..." if len(bad) > 8 else "")
        if any(b.split(".")[0].split("[")[0] in HEADLINE for b in bad):
            return {"error": (f"Valuation could not be computed: these figures "
                              f"came out as division-by-zero or infinite "
                              f"values: {shown}. The inputs behind them are "
                              f"missing or zero for this company."),
                    "ticker": clean.get("ticker"), "market": clean.get("market"),
                    "dcf_build": DCF_BUILD, "non_finite_fields": bad}
        note = (f"Some figures could not be computed and are left blank: "
                f"{shown}.")
        prev = clean.get("reliability_warning")
        clean["reliability_warning"] = f"{prev} {note}" if prev else note
        clean["non_finite_fields"] = bad
        return clean
    return wrapper
 
def resolve_debt_and_cash(info, balance_df):
    """Return (total_debt, total_cash, note).
 
    total_debt: the latest debt figure; if the latest filing has none, the
                most recent year that does; 0.0 only if no year has one.
    total_cash: the latest cash figure, 0.0 if missing.
    note:       a sentence explaining any substitution, or None.
    Never returns NaN or infinity.
    """
    def _finite(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if v == v and abs(v) != float("inf") else None
 
    note = None
    total_debt = _finite((info or {}).get("totalDebt"))
    if total_debt is None:
        hist = None
        try:
            if (balance_df is not None and not balance_df.empty
                    and "Total Debt" in balance_df.index):
                for col in balance_df.columns:              # newest first
                    v = _finite(balance_df.loc["Total Debt", col])
                    if v is not None:
                        hist = (str(col)[:4], v)
                        break
        except Exception:
            hist = None
        if hist:
            total_debt = hist[1]
            note = (f"The latest filing has no total-debt figure this app can "
                    f"read, so debt from FY{hist[0]} ({total_debt:,.0f}) is "
                    f"used. If the company has borrowed or repaid since, the "
                    f"equity value is off by that change.")
        else:
            total_debt = 0.0
            note = ("No debt figure in any filing year, so debt is treated as "
                    "zero. If the company does borrow, the equity value is "
                    "overstated.")
    total_cash = _finite((info or {}).get("totalCash")) or 0.0
    return total_debt, total_cash, note

# ── One DCF engine ───────────────────────────────────────────────────────────
# /dcf is the engine. /convergence and /reverse-dcf call it through
# _dcf_engine() instead of running their own simplified DCF maths, so all
# three tabs give the same value from the same inputs (decided Dec 2026).
# Reverse DCF evaluates the engine many times while solving for growth; the
# memo makes those calls share ONE data fetch, data check and beta estimate.
import contextvars as _contextvars
import copy as _copy

_ENGINE_MEMO = _contextvars.ContextVar("_ENGINE_MEMO", default=None)


def _engine_memo(key, fn, *args, **kwargs):
    """Call fn once per engine session; outside a session, call it normally.
    Results are deep-copied so one evaluation cannot change the next."""
    memo = _ENGINE_MEMO.get()
    if memo is None:
        return fn(*args, **kwargs)
    if key not in memo:
        memo[key] = fn(*args, **kwargs)
    return _copy.deepcopy(memo[key])


def _dcf_engine(memo=None, **overrides):
    """Run the /dcf engine from Python with its own defaults, plus overrides.
    Pass the same `memo` dict to several calls to share the data fetch."""
    import inspect
    kwargs = {}
    for name, p in inspect.signature(get_dcf).parameters.items():
        d = p.default
        kwargs[name] = getattr(d, "default", d) if d is not inspect.Parameter.empty else None
    kwargs.update(overrides)
    token = _ENGINE_MEMO.set(memo if memo is not None else {})
    try:
        return get_dcf(**kwargs)
    finally:
        _ENGINE_MEMO.reset(token)


# Industries whose working capital legitimately grows with sales by more
# than half of each extra rupee of revenue (long production or project
# cycles, heavy inventory, long receivables): the sanity check allows 100%.
WC_LONG_CYCLE_INDUSTRIES = {
    "Engineering/Construction", "Machinery", "Electrical Equipment",
    "Aerospace/Defense", "Shipbuilding & Marine", "Real Estate (Development)",
    "Homebuilding", "Steel", "Metals & Mining", "Computers/Peripherals",
}


# ── Acquisitions consolidated late in the base year (acquisitions.csv) ──────
# Decided with Yllod, 1 Jan 2027 (TORNTPHARM / JB Pharma): when an acquisition
# is consolidated near the end of the base year, the base-year balance sheet
# holds all of the acquired plant and working capital but only weeks of its
# revenue, so ratios on reported revenue read the next year's consolidation
# as organic growth that needs new plant and working capital. A sourced
# full-year (pro-forma) base revenue is used for those ratios only.
_ACQ_CACHE = {"mtime": None, "rows": {}}


# Default operating margin by sector (Yllod, 2 Jan 2027). Calibration of
# 2 Jan on 282 companies: in Energy and Basic Materials the rolling 5-year
# margin cut the median gap to price from 113% to 76% (values off by more
# than 2x from 55% to 39% of companies); elsewhere it made no difference
# (101% vs 104%) and failed where the window holds loss or COVID years of a
# business that has since changed. An explicit margin_basis always wins.
MARGIN_ROLLING_SECTORS = {"Energy", "Basic Materials"}
# Memory chips (Yllod, 2 Jan 2027): DRAM and NAND margins swing with the
# cycle (Micron 74.6% at the 2026 peak), so the margin held is the median of
# the last 5 actual years, not the latest year.
MEMORY_CYCLE_TICKERS = {"MU", "SNDK"}

# Fast growers (Yllod, 2 Jan 2027): see the DCF engine
FAST_GROWER_THRESHOLD = 0.25
FAST_GROWER_CAP_HIGH = 0.30
FAST_GROWER_CAP_LOW = 0.25
FAST_GROWER_ROIC_SPREAD = 0.05
FAST_GROWER_FADE_YEARS = 5


def _splits_since(raw_ticker, market, as_of):
    """(factor, [(ex_date, ratio)]) for splits and bonuses with an ex-date
    strictly after as_of (3 Jan 2027). (1.0, []) when none or unreadable."""
    try:
        from data_store import splits_after
        ev = splits_after(raw_ticker, as_of, market) if as_of else []
    except Exception:
        ev = []
    f = 1.0
    for _d, r in ev:
        f *= r
    return f, [(str(d), r) for d, r in ev]


def _interim_record(raw_ticker, market, info, base_fy):
    """The latest interim balance sheet for this company, on the store's
    reporting basis, when it falls inside the year after the latest annual
    year (base_fy). Returns (record with 'months' added, None) or
    (None, reason). India only: the pipeline stores it from the company's
    quarterly integrated filing (30 Sep for March year ends, 30 Jun for
    December year ends), with the filing's year-to-date length in days."""
    if str(market).lower() != "india" or not base_fy:
        return None, None
    basis = (str((info.get("_filing_basis") or {}).get(str(base_fy)) or "")
             .lower().split("(")[0].strip())
    if basis not in ("consolidated", "standalone"):
        return None, "the store does not record this company's reporting basis"
    try:
        from data_store import get_half_year
        rec = get_half_year(raw_ticker, basis=basis, market="india")
    except Exception as e:
        return None, f"could not be read ({str(e)[:80]})"
    if not rec:
        return None, "none stored (python india_data_pipeline.py halfyear-all)"
    ytd = rec.get("ytd_days")
    if not ytd:
        return None, ("stored without the filing's months into the year (before 3 Jan 2027); "
                      "rerun python india_data_pipeline.py halfyear-all")
    months = int(round(float(ytd) / 30.44))
    if not 1 <= months <= 11:
        return None, f"the filing covers {ytd} days, not part of a year"
    pe = rec["period_end"]
    y, m = pe.year, pe.month - months
    while m <= 0:
        m += 12
        y -= 1
    if y != int(base_fy):
        return None, (f"{pe} is {months} months after a year ending in {y}, not the latest "
                      f"annual year FY{base_fy} (an older interim period, or a newer annual "
                      f"year than the store holds)")
    rec = dict(rec, months=months, basis=basis)
    return rec, None


def _load_acquisitions():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "acquisitions.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _ACQ_CACHE["mtime"] == mt:
        return _ACQ_CACHE["rows"]
    import csv as _csv
    rows = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in _csv.DictReader(fh):
            try:
                sym = (r.get("symbol") or "").strip().upper()
                fy = int(r.get("fiscal_year") or 0)
                pf = float(r.get("pro_forma_revenue_cr") or 0)
                rep_ = float(r.get("reported_revenue_cr") or 0)
            except ValueError:
                continue
            if sym and fy and pf > 0 and (r.get("source") or "").strip():
                rows[(sym, fy)] = {"pro_forma_revenue_cr": pf, "reported_revenue_cr": rep_,
                                   "basis": (r.get("basis") or "").strip().lower(),
                                   "acquired": (r.get("acquired") or "").strip(),
                                   "consolidated_from": (r.get("consolidated_from") or "").strip(),
                                   "source": r["source"].strip(), "note": (r.get("note") or "").strip()}
    _ACQ_CACHE.update({"mtime": mt, "rows": rows})
    return rows


# ── Broker forecasts (forecasts.csv next to main.py) ────────────────────────
# Rows of type "estimate" give FY revenue in Rs crore on a stated basis. The
# DCF uses them for Years 1 and 2 when the basis matches the store's, then
# fades growth to terminal as usual. Other row types are reference only.
_FORECAST_CACHE = {"mtime": None, "rows": {}}


def _load_forecasts():
    import csv as _csv
    path = os.environ.get("FORECASTS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "forecasts.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _FORECAST_CACHE["mtime"] == mt:
        return _FORECAST_CACHE["rows"]
    rows = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                sym = (r.get("symbol") or "").strip().upper()
                try:
                    fy = int(str(r.get("fiscal_year") or "").strip())
                except ValueError:
                    continue
                rows.setdefault(sym, []).append({
                    "fy": fy, "type": (r.get("type") or "estimate").strip().lower(),
                    "revenue_cr": float(r["revenue_cr"]) if (r.get("revenue_cr") or "").strip() else None,
                    "eps": float(r["eps"]) if (r.get("eps") or "").strip() else None,
                    "basis": (r.get("basis") or "").strip().lower(),
                    "source": (r.get("source") or "").strip(),
                    "report_date": (r.get("report_date") or "").strip(),
                    "note": (r.get("note") or "").strip()})
    except Exception:
        return {}
    _FORECAST_CACHE.update(mtime=mt, rows=rows)
    return rows


DCF_METHOD = {
    "name": "FCFF DCF (discounted free cash flow to the firm)",
    "stages": ("explicit years: revenue growth fades from the observed rate to terminal "
               "growth; terminal value: Gordon growth on the year after the last "
               "explicit year"),
    "discount_rate": "WACC (cost of equity from CAPM; actual debt only)",
    "equity_bridge": ("enterprise value + cash, other bank balances, current investments, "
                      "current loans given, non-current investments and equity-accounted holdings - borrowings - lease liabilities (India: documented or estimated) - "
                      "non-current trade payables - minority interest"),
}


# ── Indian REITs (28 Dec 2026) ────────────────────────────────────────────────
# Listed on NSE as units of a trust. Known symbols, plus any India company
# whose stored industry label is a REIT label (Yahoo: "REIT - Office").
INDIA_REIT_SYMBOLS = {"EMBASSY", "MINDSPACE", "BIRET", "NXST", "KRT", "BAGMANE"}
REIT_STATUS = "DCF Not Applicable (REIT Structure)"


def _india_reit_reason(raw_ticker, market, industry=None):
    """The response for an Indian REIT, or None for anything else."""
    if (market or "").lower() != "india":
        return None
    sym = (raw_ticker or "").upper().replace(".NS", "")
    if sym not in INDIA_REIT_SYMBOLS and "reit" not in (industry or "").lower():
        return None
    return {"error": (f"{REIT_STATUS}: {sym} is a real estate investment trust. It must "
                      "pay out at least 90% of its net distributable cash flow, so it is "
                      "valued on its distributions and its net asset value (from the "
                      "semi-annual independent valuation), not on a company DCF. No DCF "
                      "figures are shown, to avoid a false signal."),
            "not_applicable": "REIT", "status": REIT_STATUS,
            "ticker": sym, "market": "india"}


@app.get("/dcf")
@_json_safe
def get_dcf(
    ticker: str = Query(...),
    market: str = Query("us"),
    source: str = Query("auto", description="Data source: auto / yfinance / fmp. Auto = yfinance for India, FMP for US."),
    projection_years: int = Query(10, description="Number of years to project FCFF"),
    risk_free_rate: Optional[float] = Query(None, description="Override; default from MARKET_INPUTS"),
    market_return: Optional[float] = Query(None, description="Override; default risk-free + ERP from MARKET_INPUTS"),
    terminal_growth_rate: Optional[float] = Query(None, description="Terminal growth rate for perpetuity (decimal); default: rates table stable growth (India 5%, US 3%)"),
    margin_of_safety: float = Query(0.25, description="Margin of safety (decimal, e.g. 0.25 = 25%)"),
    # ── Modelling guardrails, exposed rather than hidden ──────────────────
    # These were added to stop specific broken outputs (XOM's compounding
    # revenue decline, TSLA's inverted margins, XOM's 0.16 beta). They are
    # deliberately conservative, which systematically lowers intrinsic value.
    # Surfacing them lets the user see and change that conservatism.
    beta_floor: float         = Query(0.50,  description="Minimum beta used in WACC"),
    beta_ceiling: float       = Query(2.50,  description="Maximum beta used in WACC"),
    # ── Operating margin assumption ───────────────────────────────────────
    # Costs are projected as a FUNCTION OF REVENUE, not as an independent
    # exponential series. Projecting the two separately let their different
    # growth rates silently expand or compress the margin every year - for
    # NALCO it drove a 40.7% margin to 52.4% by year 5 and 61.8% by year 10,
    # far outside anything the company has ever achieved, with no assumption
    # having been made anywhere. Now the margin is an explicit input.
    margin_basis: Optional[str] = Query(None,
                                 description="current | average | median | median5 | rolling5 | custom; "
                                             "default: rolling5 for Energy and Basic Materials, "
                                             "median5 for memory chips (MU, SNDK), current otherwise"),
    interim_balance: bool = Query(True, description=(
        "India: use the latest interim balance sheet (30 Sep for March year ends) for the "
        "equity bridge and share count, and value the company at that date")),
    # Fitting a fixed/variable cost split on 4-6 annual observations can clear
    # an R2 threshold by chance, and when it fires it reintroduces margin drift
    # through operating leverage - the very effect the margin fix removed.
    # Off unless explicitly requested.
    use_cost_split: bool = Query(False,
                                 description="Fit fixed+variable costs instead of a flat margin"),
    custom_margin: float = Query(0.0, description="Used when margin_basis=custom"),
    # Working-capital days. Default: the latest actual year.
    target_dso: Optional[float] = Query(None, description="Target days sales outstanding"),
    target_dio: Optional[float] = Query(None, description="Target days inventory outstanding"),
    target_dpo: Optional[float] = Query(None, description="Target days payable outstanding"),
    # Beta when the company's own regression is unreliable (R² < 0.10): a
    # Damodaran industry name, e.g. "Household Products". Default: mapped
    # from the stored industry.
    beta_industry: Optional[str] = Query(None, description="Damodaran industry for the beta"),
    # Other bank balances can be restricted (margin money, escrow, unpaid
    # dividend accounts). true = leave them out of the equity bridge.
    exclude_bank_balances: bool = Query(False, description="Leave other bank balances out of the bridge"),
    capex_method: str = Query("maintenance_growth", description="maintenance_growth | pct_revenue"),
    # Scenario inputs. Reverse DCF uses them to solve for the growth the
    # price implies, on this same engine.
    start_growth: Optional[float] = Query(None, description="Year 1 revenue growth (decimal); default: observed median"),
    wacc_override: Optional[float] = Query(None, description="Use this WACC instead of the computed one"),
    growth_source: str = Query("auto", description="auto: broker forecast for Years 1-2 when available; history: always the company's own history"),
    # Calibration only (gap decomposition, 1 Jan 2027): the return earned on
    # new capital after the forecast years. "rule" = today's rule (WACC unless
    # the moat test passes, then a 10-year fade to WACC); "hist" = the
    # company's historical median ROIC for ever (not below WACC); "wacc";
    # or a number such as 0.2.
    terminal_ronic: Optional[str] = Query(None, description="rule | hist | wacc | a number"),
):
    """
    Cash-based FCFF DCF Valuation.

    Data source (hybrid):
      - India stocks default to yfinance (reliable for NSE)
      - US stocks default to FMP (more reliable financial statements than yfinance)
      - Pass source=fmp or source=yfinance to override
      - Built-in caching (15 min) + retry-with-backoff to avoid
        yfinance's "Too Many Requests" rate-limit errors

    Income Statement (Revenue, OpEx):
      - Each line has its own avg YoY growth rate from historical data
      - Projected by compounding that rate forward

    Balance Sheet lines (CA, CL, Cash, CPLTD, Net PPE, Depreciation):
      - Each line has its own avg YoY growth rate from historical data
      - Projected Years 1-N by compounding
      - Terminal Year = rolling avg of previous 5 projected years

    Derived each year:
      WC    = (CA - Cash - cash-like) - (CL - CPLTD)
      ΔNWC  = WC(year) - WC(year-1)
      CapEx = reported capex; fallback Net PPE + CWIP (year) - (year-1) + Depreciation
    Projected working capital: DSO / DIO / DPO plus other operating items.

    NOP   = Revenue - Total Expenses          (= EBIT; expenses include D&A)
    FCFF  = NOP*(1-t) + Depreciation - ΔNWC - CapEx
    TV    = FCFF_terminal / (WACC - terminal_growth_rate)
    EV    = Σ PV(FCFF) + PV(TV)
    Equity = EV + Cash + Investments - Debt - Minority Interest
    """
    terminal_growth_rate = _default_terminal_growth(market, terminal_growth_rate)
    try:
        # ── Rates: one table for every valuation endpoint ───────────────────
        _rf_given, _mr_given = risk_free_rate, market_return
        risk_free_rate, _erp_used, _mkt_inputs = _market_inputs(
            market, risk_free_rate, market_return)
        market_return = risk_free_rate + _erp_used

        # Terminal growth capped BEFORE the projection, so the growth fade
        # and the terminal year use the same rate. (The cap used to be applied
        # after the projection, so the fade could aim at an uncapped rate.)
        if terminal_growth_rate > risk_free_rate:
            terminal_growth_capped = True
            terminal_growth_rate = risk_free_rate
        else:
            terminal_growth_capped = False

        # ── Ticker setup + fetch via hybrid data layer ──────────────────────────
        raw_ticker = ticker.upper()
        if market.lower() == "india" and not raw_ticker.endswith(".NS"):
            raw_ticker += ".NS"

        # ── REITs: a company DCF does not apply (decided with Yllod, 28 Dec
        # 2026). Indian REITs file no company XBRL, so their figures come
        # from Yahoo, and a trust that must distribute 90% of its net
        # distributable cash flow is valued on distributions and NAV, not
        # on free cash flow to the firm. Checked before the data load so a
        # REIT with no stored data (BAGMANE) gets the same answer.
        _reit = _india_reit_reason(raw_ticker, market)
        if _reit:
            return _reit

        try:
            info, income_df, balance_df, cashflow_df, data_source = _engine_memo(
                ("data", ticker.upper(), market, source), get_company_data,
                ticker=ticker, market=market, source=source
            )
            _reit = _india_reit_reason(raw_ticker, market, info.get("industry"))
            if _reit:
                return _reit

            # ── DATA QUALITY GATE ───────────────────────────────────────────────
            # Refuse to publish a valuation built on inputs that fail accounting
            # sanity, rather than returning a confident wrong number.
            _ok, _why, _dq_warnings = _engine_memo(
                ("checks", ticker.upper(), market, source), validate_financials,
                info, income_df, balance_df, cashflow_df, market)
            if not _ok:
                return {"error": f"Data quality check failed: {_why}",
                        "ticker": ticker.upper(), "market": market,
                        "data_source": data_source}
        except Exception as fetch_err:
            return {"error": f"Could not fetch financial data: {fetch_err}"}

        # ── Info fields ───────────────────────────────────────────────────────
        current_price      = info.get("currentPrice") or info.get("regularMarketPrice")
        shares_outstanding = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
        beta               = info.get("beta", 1.0) or 1.0
        # ── Beta: prefer OUR OWN computed value over the external one ───────
        # yfinance reported beta 0.162 for ExxonMobil (real: ~0.9-1.1), which
        # produced a 4.77% WACC and a wildly inflated valuation. Rather than
        # clamp a bad number, use one regressed from our own 2 years of daily
        # returns against an equal-weight index of the same market - verifiable
        # and explainable. The external value remains the fallback.
        # Beta is set below, once shares and debt are known: the industry
        # beta is re-levered to this company's debt-to-equity ratio.
        market_cap         = info.get("marketCap")
        total_debt, total_cash, _debt_note = resolve_debt_and_cash(info, balance_df)
#         if _debt_note:
#             _dq_warnings.append(_debt_note)


        # Derive shares if missing: (a) marketCap/price, (b) netIncome/EPS
        if not shares_outstanding or shares_outstanding == 0:
            if market_cap and current_price:
                shares_outstanding = market_cap / current_price
            else:
                _eps = info.get("trailingEps")
                _ni  = info.get("netIncome")
                if _eps and _ni and _eps != 0:
                    derived = _ni / _eps
                    if 1e5 < abs(derived) < 1e12:
                        shares_outstanding = derived
        if not shares_outstanding or shares_outstanding == 0:
            return {"error": "Shares outstanding not available for this ticker "
                             f"(source: {data_source}). If this is an ingested "
                             "stock, re-run: python ingest.py one TICKER MARKET"}

        if capex_method not in ("maintenance_growth", "pct_revenue"):
            return {"error": "capex_method must be maintenance_growth or pct_revenue"}
        _mc_beta = (current_price * shares_outstanding if current_price and shares_outstanding
                    else market_cap)
        _de_beta = (total_debt / _mc_beta if _mc_beta else 0.0)
        beta, _beta_info = _engine_memo(
            ("beta", raw_ticker, market, beta_floor, beta_ceiling, round(_de_beta, 12), beta_industry),
            _equity_beta, raw_ticker, info, beta_floor, beta_ceiling,
            market=market, de_ratio=_de_beta, industry_override=beta_industry)
        raw_beta      = _beta_info["raw"]
        beta_source   = _beta_info["source"]
        computed_beta = _beta_info.get("computed_beta")
        beta_r2       = _beta_info.get("regression_r2")

        for label, df in [("Income statement", income_df),
                           ("Cash flow statement", cashflow_df),
                           ("Balance sheet", balance_df)]:
            if df is None or df.empty:
                return {"error": f"{label} not available for this ticker (source: {data_source})."}

        # ── Helpers ───────────────────────────────────────────────────────────
        def find_row(df, *keywords):
            for idx in df.index:
                if all(k.lower() in idx.lower() for k in keywords):
                    return idx
            return None

        def safe_float(df, row_key, col):
            if row_key is None:
                return None
            try:
                val = df.loc[row_key].iloc[col]
                if val is None or str(val) == "nan":
                    return None
                return float(val)
            except Exception:
                return None

        _growth_gaps = {}          # (newer FY, older FY) -> years between

        def _yr_int(y):
            try:
                return int(str(y)[:4])
            except (TypeError, ValueError):
                return None

        def avg_yoy_growth(series: list, years: list = None) -> float:
            """
            series = [most_recent, ..., oldest]; years = their fiscal years.
            Median of year-on-year rates. Neighbouring entries are paired BY
            FISCAL YEAR: when a year is missing (FY2022 next to FY2020), the
            change is annualised over the real gap, (new / old)^(1/gap) - 1,
            instead of being counted as one year's growth (decided Dec 2026).
            Falls back to CAGR. Returns 0.0 if insufficient data.
            """
            rates = []
            for i in range(len(series) - 1):
                v_new, v_old = series[i], series[i + 1]
                if v_new is None or v_old is None or v_old == 0:
                    continue
                if v_old < 0 or v_new < 0:
                    continue
                gap = 1
                if years is not None and i + 1 < len(years):
                    y_new, y_old = _yr_int(years[i]), _yr_int(years[i + 1])
                    if y_new is not None and y_old is not None and y_new - y_old >= 1:
                        gap = y_new - y_old
                if gap > 1:
                    _growth_gaps[(str(years[i]), str(years[i + 1]))] = gap
                    if v_new <= 0:
                        continue
                    rates.append((v_new / v_old) ** (1.0 / gap) - 1)
                else:
                    rates.append((v_new - v_old) / v_old)
            if rates:
                # MEDIAN, not mean. A single distorted year - a merger, a
                # demerger, or a near-zero base - dominates an average and
                # was the real reason a +-60% bound seemed necessary. The
                # median is robust to one bad observation, so the outlier is
                # ignored rather than clamped, and no magic number is needed.
                rates.sort()
                n_r = len(rates)
                return (rates[n_r // 2] if n_r % 2
                        else (rates[n_r // 2 - 1] + rates[n_r // 2]) / 2)
            valid = [(i, v) for i, v in enumerate(series) if v is not None and v > 0]
            if len(valid) >= 2:
                n = len(valid) - 1
                if years is not None:
                    y0, y1 = _yr_int(years[valid[0][0]]), _yr_int(years[valid[-1][0]])
                    if y0 is not None and y1 is not None and y0 > y1:
                        n = y0 - y1
                return (valid[0][1] / valid[-1][1]) ** (1 / n) - 1
            return 0.0

        def _bs_value(df, keyword, idx):
            if df is None or df.empty or idx >= len(df.columns):
                return None
            for r in df.index:
                if keyword.lower() in r.lower():
                    try:
                        v = float(df.iloc[df.index.get_loc(r), idx])
                        return None if v != v else v
                    except Exception:
                        return None
            return None

        def project_line(base: float, growth: float, years: int) -> list:
            """Project a single line item N years forward by compounding.
            If base is 0, returns flat zero series (can't grow from zero).

            No clamp here. Growth rates are already computed with a median
            (robust to outliers) and bounded once at the point of use. Two
            layers of clamping in different places made it impossible to say
            what the model had actually assumed.
            """
            if base == 0.0:
                return [0.0] * years
            return [base * ((1 + growth) ** y) for y in range(1, years + 1)]

        def rolling_avg_terminal(projected: list) -> float:
            """
            Terminal year = rolling avg of last 5 projected values.
            If fewer than 5 projected years exist, average all of them.
            Returns 0.0 if list is empty.
            """
            if not projected:
                return 0.0
            window = projected[-5:] if len(projected) >= 5 else projected
            return sum(window) / len(window)

        # ── Balance sheet columns matched to income years BY YEAR ────────────
        # Columns used to be matched by position (column 0 with column 0).
        # That is only right when both statements cover exactly the same
        # years. Matching by fiscal year also lets the model use a balance
        # sheet one year OLDER than the oldest income statement, so the
        # oldest year's change in working capital and capex can be computed
        # instead of shown as zero.
        def _col_year(c):
            y = getattr(c, "year", None)
            if y is not None:
                return int(y)
            try:
                return int(str(c)[:4])
            except ValueError:
                return None

        _bal_year_to_col = {}
        for _j, _c in enumerate(balance_df.columns):
            _y = _col_year(_c)
            if _y is not None and _y not in _bal_year_to_col:
                _bal_year_to_col[_y] = _j

        _cf_year_to_col = {}
        for _j, _c in enumerate(cashflow_df.columns):
            _y = _col_year(_c)
            if _y is not None and _y not in _cf_year_to_col:
                _cf_year_to_col[_y] = _j

        def _cf_col_for(inc_col):
            _y = _col_year(income_df.columns[inc_col])
            if _y is not None and _cf_year_to_col:
                return _cf_year_to_col.get(_y)
            return inc_col if inc_col < len(cashflow_df.columns) else None

        def _bal_col_for(inc_col, years_back=0):
            _y = _col_year(income_df.columns[inc_col])
            if _y is not None and _bal_year_to_col:
                return _bal_year_to_col.get(_y - years_back)
            # Labels without a year: fall back to position, as before
            _p = inc_col + years_back
            return _p if _p < len(balance_df.columns) else None

        # ── Identify rows ─────────────────────────────────────────────────────
        revenue_row  = find_row(income_df, "total revenue") or find_row(income_df, "revenue")
        opex_row     = (find_row(income_df, "total expenses")
                        or find_row(income_df, "total operating expenses")
                        or find_row(income_df, "operating expense")
                        or find_row(income_df, "cost of revenue"))
        pretax_row   = find_row(income_df, "pretax") or find_row(income_df, "income before tax")
        tax_row      = find_row(income_df, "tax", "provision") or find_row(income_df, "income tax")
        interest_row = find_row(income_df, "interest", "expense")

        def find_row_x(df, exact=(), contains=None, exclude=()):
            """Exact label first; then the first label containing every word
            in `contains` and none in `exclude`. Plain substring matching
            picked lines such as "Total Non Current Assets" for "current
            assets", or a combined cash-and-investments line for "cash"."""
            if df is None or df.empty:
                return None
            for e in exact:
                if e in df.index:
                    return e
            if contains:
                for idx in df.index:
                    low = idx.lower()
                    if (all(k in low for k in contains)
                            and not any(x in low for x in exclude)):
                        return idx
            return None

        # Balance sheet rows
        ca_row      = find_row_x(balance_df, ("Total Current Assets", "Current Assets"),
                                 ("current assets",), ("non",))
        cl_row      = find_row_x(balance_df, ("Total Current Liabilities", "Current Liabilities"),
                                 ("current liabilities",), ("non",))
        cash_row    = find_row_x(balance_df, ("Cash And Cash Equivalents",),
                                 ("cash and cash equivalents",), ("short term", "restricted"))
        cpltd_row   = (find_row_x(balance_df, ("Current Portion Of Long Term Debt",
                                               "Current Debt And Capital Lease Obligation",
                                               "Current Debt"))
                       or find_row(balance_df, "current portion", "long term")
                       or find_row(balance_df, "current", "long term debt")
                       or find_row(balance_df, "current portion"))
        net_ppe_row = (find_row(balance_df, "net ppe")
                       or find_row(balance_df, "net property plant")
                       or find_row(balance_df, "property plant equipment"))
        # Cash-like current assets: treated exactly like cash, so they are
        # taken OUT of working capital and ADDED in the equity bridge.
        obb_row     = find_row_x(balance_df, ("Other Bank Balances",),
                                 ("bank balances",), ("cash and cash",))
        cinv_row    = find_row_x(balance_df, ("Current Investments", "Other Short Term Investments",
                                              "Short Term Investments"),
                                 ("current investments",), ("non", "cash"))
        # Capital work in progress: part of the fixed-asset base
        cwip_row    = find_row_x(balance_df, ("Capital Work In Progress", "Construction In Progress"),
                                 ("work in progress",), ("inventor", "process"))
        # Line-by-line current items (stored since Dec 2026; exact labels
        # only, so a missing line can never be confused with a neighbour)
        loans_row   = find_row_x(balance_df, ("Current Loans",))
        cta_row     = find_row_x(balance_df, ("Current Tax Assets",))
        ctl_row     = find_row_x(balance_df, ("Current Tax Liabilities",))
        ocfa_row    = find_row_x(balance_df, ("Other Current Financial Assets",))
        oca_row     = find_row_x(balance_df, ("Other Current Assets",))
        ocfl_row    = find_row_x(balance_df, ("Other Current Financial Liabilities",))
        ocl_row     = find_row_x(balance_df, ("Other Current Liabilities",))
        prov_row    = find_row_x(balance_df, ("Current Provisions",))
        ntp_row     = find_row_x(balance_df, ("Non Current Trade Payables",))
        eqt_row     = find_row_x(balance_df, ("Total Equity Gross Minority Interest",))
        # Working-capital components
        ar_row      = find_row_x(balance_df, ("Accounts Receivable", "Trade Receivables"),
                                 ("receivable",), ("non", "other", "loan"))
        inv_row     = find_row_x(balance_df, ("Inventory", "Inventories"))
        ap_row      = find_row_x(balance_df, ("Accounts Payable", "Trade Payables"),
                                 ("payable",), ("non", "other", "tax", "dividend", "interest"))
        cogs_row    = find_row_x(income_df, ("Cost Of Revenue",), ("cost of revenue",))
        capex_rep_row = find_row_x(cashflow_df, ("Capital Expenditure",),
                                   ("capital expenditure",), ("reported",))

        # Depreciation - check income statement first, then cashflow
        depr_row_inc = (find_row(income_df, "reconciled depreciation")
                        or find_row(income_df, "depreciation amortization")
                        or find_row(income_df, "depreciation"))
        depr_row_cf  = (find_row(cashflow_df, "depreciation amortization")
                        or find_row(cashflow_df, "depreciation"))

        if not revenue_row:
            return {"error": "Could not find Revenue in income statement."}

        # ── Determine usable years ───────────────────────────────────────────────
        # Collect up to 6 years of data for richer growth rate calculation
        # Balance sheet needs col+1 for CapEx derivation, so allow 7 cols
        n_inc   = min(len(income_df.columns), 6)
        n_cf    = min(len(cashflow_df.columns), 6)
        n_bal   = min(len(balance_df.columns), 7)
        n_years = min(n_inc, n_cf, n_bal)

        if n_years == 0:
            return {"error": "Not enough historical data to compute FCFF."}

        # ── Collect historical series (index 0 = most recent year) ────────────
        # Income statement series
        revenue_series = []
        opex_series    = []
        tax_rates      = []
        year_labels    = []

        # Balance sheet series (raw values per year)
        ca_series      = []
        cl_series      = []
        cash_series    = []
        cpltd_series   = []
        net_ppe_series = []
        depr_series    = []
        # Prior-year balance sheet for each year (None when not available)
        wc_prior_series  = []
        ppe_prior_series = []
        ppe_prior_prod_series = []
        prior_year_labels = []
        cashlike_series  = []   # other bank balances + current investments
        cwip_series      = []
        ar_series, inv_series, ap_series, cogs_series = [], [], [], []
        capex_reported_series = []
        loans_series, cta_series, ctl_series, obb_series = [], [], [], []
        bs_present_series, nct_prior_series = [], []
        lines_present_series, prior_lines_series, prior_extra_series = [], [], []
        _fc_addback_years = []
        _opex_missing_years, _opex_from_ebit_years = [], []
        _year_sources = info.get("_year_sources") or {}

        for col in range(n_years):
            revenue  = safe_float(income_df, revenue_row, col) or 0.0

            # Skip years with zero/missing revenue
            if revenue == 0.0:
                continue

            pretax   = safe_float(income_df, pretax_row, col)
            tax_prov = safe_float(income_df, tax_row,    col)

            # Effective tax rate
            if pretax and pretax != 0 and tax_prov is not None and tax_prov != 0:
                # Effective rates genuinely fall outside a normal band in a
                # single year (loss carry-forwards, one-off credits, deferred
                # tax reversals), but those are transient accounting events,
                # not the rate a business pays in perpetuity. Bounds are set
                # to the plausible statutory range for the market rather than
                # an arbitrary 5-40%: India's headline corporate rate is
                # ~25% post-2019 and the US federal rate is 21%, so a
                # sustained effective rate above ~35% or below ~10% reflects
                # something temporary.
                _tax_lo, _tax_hi = (0.10, 0.35)
                yr_tax = max(_tax_lo, min(abs(tax_prov / pretax), _tax_hi))
            else:
                yr_tax = 0.25

            # OpEx. A year with no cost line is missing data, not a year with
            # no costs (3 Jan 2027, Yllod): it used to read as 0 and gave a
            # 100% operating margin (ETN 2022, CVNA 2021). Without the cost
            # line, revenue - operating income is used; with neither the year
            # has no cost (None) and is left out of margins and cost fits.
            ebit_row_fb = find_row(income_df, "ebit") or find_row(income_df, "operating income")
            _opx_raw = safe_float(income_df, opex_row, col) if opex_row else None
            if _opx_raw:
                opex = abs(_opx_raw)
            else:
                ebit_val = safe_float(income_df, ebit_row_fb, col)
                opex = abs(revenue - ebit_val) if ebit_val is not None else None
                if opex_row and opex is not None:
                    _opex_from_ebit_years.append(str(_col_year(income_df.columns[col]) or ""))

            # Ind-AS "total expenses" INCLUDE finance costs, so revenue minus
            # expenses is profit AFTER interest. Free cash flow to the firm is
            # before interest (interest belongs to lenders, whose claim is
            # deducted in the bridge), so finance costs are taken out of
            # operating expenses for years filed with NSE.
            _ylab = str(_col_year(income_df.columns[col]) or "")
            _int_y = safe_float(income_df, interest_row, col)
            if (opex_row and _opx_raw and _int_y
                    and "nse" in str(_year_sources.get(_ylab) or "").lower()):
                opex = max(opex - abs(_int_y), 0.0)
                _fc_addback_years.append(_ylab)
            if opex is not None and opex <= 0:
                opex = None                       # no costs at all: not data
            if opex is None:
                if col == 0 or not revenue_series:
                    return {"error": f"Operating costs are missing for the latest year "
                                     f"(FY{_ylab}): the margin would read as 100%, so the "
                                     f"DCF is not computed. Re-ingest the company."}
                _opex_missing_years.append(_ylab)

            # Balance sheet values, from the balance sheet of the SAME year
            bcol = _bal_col_for(col)
            def _bv(row, c=bcol):
                return (safe_float(balance_df, row, c) if c is not None else None) or 0.0
            ca      = _bv(ca_row)
            cl      = _bv(cl_row)
            csh     = _bv(cash_row)
            cpltd   = _bv(cpltd_row)
            cashlike = _bv(obb_row) + _bv(cinv_row)
            cwip    = _bv(cwip_row)
            loans_v, cta_v, ctl_v = _bv(loans_row), _bv(cta_row), _bv(ctl_row)
            obb_v   = _bv(obb_row)
            # Are the Dec 2026 lines reported for this year? (Years filled
            # from Yahoo, or stored before the change, do not have them.)
            # Checked line by line: (current loans, current tax assets,
            # current tax liabilities).
            _lines_here = tuple(bool(r) and bcol is not None
                                and safe_float(balance_df, r, bcol) is not None
                                for r in (loans_row, cta_row, ctl_row))
            # Fixed-asset base = net PP&E + capital work in progress. CWIP is
            # money already spent on assets not yet in use; leaving it out
            # understated capex in every build-out year.
            net_ppe = _bv(net_ppe_row) + cwip
            ar_v, inv_v, ap_v = _bv(ar_row), _bv(inv_row), _bv(ap_row)
            cogs_v  = safe_float(income_df, cogs_row, col)
            _cfc    = _cf_col_for(col)
            _cx     = safe_float(cashflow_df, capex_rep_row, _cfc) if _cfc is not None else None
            capex_rep = abs(_cx) if _cx is not None else None

            # ...and the balance sheet of the year BEFORE, for dNWC and capex.
            # Both years' balance sheets must exist; a missing one is not zero.
            pcol = _bal_col_for(col, years_back=1)
            _bs_here = bcol is not None and (safe_float(balance_df, ca_row, bcol) is not None
                                             or safe_float(balance_df, cl_row, bcol) is not None)
            if _bs_here and pcol is not None and (safe_float(balance_df, ca_row, pcol) is not None
                                     or safe_float(balance_df, cl_row, pcol) is not None):
                p_ca    = _bv(ca_row,    pcol)
                p_cl    = _bv(cl_row,    pcol)
                p_csh   = _bv(cash_row,  pcol)
                p_cpltd = _bv(cpltd_row, pcol)
                p_cashlike = _bv(obb_row, pcol) + _bv(cinv_row, pcol)
                p_loans = _bv(loans_row, pcol)
                p_cta   = _bv(cta_row, pcol)
                p_ctl   = _bv(ctl_row, pcol)
                wc_prior  = (p_ca - p_cl - p_csh - p_cashlike - p_loans - p_cta
                             + p_cpltd + p_ctl)
                nct_prior = p_ctl - p_cta
                p_lines = tuple(bool(r) and safe_float(balance_df, r, pcol) is not None
                                for r in (loans_row, cta_row, ctl_row))
                p_extra = (p_loans, p_cta, p_ctl)
                ppe_prior = safe_float(balance_df, net_ppe_row, pcol)
                if ppe_prior is not None:
                    ppe_prior += _bv(cwip_row, pcol)
                if safe_float(balance_df, net_ppe_row, bcol) is None:
                    ppe_prior = None
                # Producing assets only: accounting does not depreciate CWIP
                ppe_prior_prod = (ppe_prior - _bv(cwip_row, pcol)) if ppe_prior is not None else None
                prior_lbl = str(_col_year(balance_df.columns[pcol]) or "")
            else:
                wc_prior = ppe_prior = nct_prior = None
                ppe_prior_prod = None
                p_lines, p_extra = (False, False, False), (0.0, 0.0, 0.0)
                prior_lbl = None
            depr    = abs(safe_float(income_df,   depr_row_inc, col) or
                          (safe_float(cashflow_df, depr_row_cf, _cfc) if _cfc is not None else None)
                          or 0.0)

            col_val = income_df.columns[col]
            try:
                year_labels.append(str(col_val.year))
            except Exception:
                # SEC/store columns are already year strings like "2025"
                year_labels.append(str(col_val))

            revenue_series.append(revenue)
            opex_series.append(opex)
            tax_rates.append(yr_tax)
            ca_series.append(ca)
            cl_series.append(cl)
            cash_series.append(csh)
            cpltd_series.append(cpltd)
            net_ppe_series.append(net_ppe)
            depr_series.append(depr)
            wc_prior_series.append(wc_prior)
            ppe_prior_series.append(ppe_prior)
            ppe_prior_prod_series.append(ppe_prior_prod)
            prior_year_labels.append(prior_lbl)
            cashlike_series.append(cashlike)
            cwip_series.append(cwip)
            ar_series.append(ar_v)
            inv_series.append(inv_v)
            ap_series.append(ap_v)
            cogs_series.append(cogs_v)
            capex_reported_series.append(capex_rep)
            loans_series.append(loans_v)
            cta_series.append(cta_v)
            ctl_series.append(ctl_v)
            obb_series.append(obb_v)
            bs_present_series.append(bool(_bs_here))
            nct_prior_series.append(nct_prior)
            lines_present_series.append(_lines_here)
            prior_lines_series.append(p_lines)
            prior_extra_series.append(p_extra)

        if not revenue_series:
            return {"error": "No valid historical revenue data found for this ticker."}

        n_valid = len(revenue_series)

        # ── Derive historical WC and CapEx ────────────────────────────────────
        # Non-cash working capital
        #   = (CA - cash - other bank balances - current investments)
        #   - (CL - CPLTD)
        #   = CA - CL - cash - cash-like + CPLTD
        # CPLTD is ADDED back: it sits inside current liabilities, so taking
        # debt out of working capital means removing it from CL. The old
        # formula "CA - CL - Cash - CPLTD" subtracted it a second time, which
        # put every debt repayment or new short-term loan into dNWC, i.e.
        # financing flows inside unlevered free cash flow.
        # Also outside working capital (decided Dec 2026):
        #   current loans GIVEN: a financial asset, added in the bridge;
        #   current tax assets and liabilities: a separate FCFF line, "change
        #   in net current tax", so tax timing does not distort operating
        #   cash conversion.
        wc_series = [
            ca_series[i] - cl_series[i] - cash_series[i] - cashlike_series[i]
            - loans_series[i] - cta_series[i]
            + cpltd_series[i] + ctl_series[i]
            for i in range(n_valid)
        ]
        nct_series = [ctl_series[i] - cta_series[i] for i in range(n_valid)]

        # CapEx(year) = Net PPE(year) - Net PPE(year - 1) + Depr(year)
        # The prior year comes from the balance sheet dated one year earlier,
        # which may be a year older than the oldest income statement. With no
        # such balance sheet, capex for that year is None (shown as "-"),
        # not depreciation dressed up as capex.
        # Reported capex (cash flow statement) is the primary source: it is
        # what the company actually spent. The PP&E identity is the fallback,
        # and it is NOT floored at zero any more: a negative figure means
        # asset sales or impairments, which the old max(capex, 0) hid.
        capex_series, capex_basis_series = [], []
        for i in range(n_valid):
            if capex_reported_series[i] is not None:
                capex_series.append(capex_reported_series[i])
                capex_basis_series.append("reported (cash flow statement)")
            elif ppe_prior_series[i] is not None:
                capex_val = net_ppe_series[i] - ppe_prior_series[i] + depr_series[i]
                capex_series.append(capex_val)
                capex_basis_series.append(
                    "derived: change in PP&E + CWIP + depreciation"
                    + (" (negative: disposals or impairments)" if capex_val < 0 else ""))
            else:
                capex_series.append(None)
                capex_basis_series.append(None)


        # ── Historical ΔNWC ───────────────────────────────────────────────────
        # ΔNWC(i) = WC(i) - WC(i+1)  [i=0 most recent, i+1 prior year]
        # dNWC(year) = WC(year) - WC(year - 1); None when the prior balance
        # sheet is not available (previously shown as 0, which is a claim)
        delta_nwc_series = []
        for i in range(n_valid):
            if wc_prior_series[i] is not None:
                delta_nwc_series.append(wc_series[i] - wc_prior_series[i])
            else:
                delta_nwc_series.append(None)
        # Like-for-like history, LINE BY LINE: a separate line (current
        # loans, current tax assets, current tax liabilities) is taken out of
        # working capital only when BOTH years report it. Otherwise it stays
        # inside working capital in both years. (A year that reports loans
        # but not the tax lines used to have its tax counted as zero.)
        _signs = (1.0, 1.0, -1.0)            # loans, tax assets, tax liabilities
        for i in range(n_valid):
            if delta_nwc_series[i] is None:
                continue
            _here = (loans_series[i], cta_series[i], ctl_series[i])
            for k in range(3):
                if not (lines_present_series[i][k] and prior_lines_series[i][k]):
                    delta_nwc_series[i] += _signs[k] * (_here[k] - prior_extra_series[i][k])
        # Change in net current tax: only when each tax line is reported in
        # both years or in neither, and at least one is reported.
        def _tax_lines_comparable(i):
            h, p = lines_present_series[i], prior_lines_series[i]
            return (h[1] == p[1] and h[2] == p[2]) and (h[1] or h[2])
        d_nct_hist = [(nct_series[i] - nct_prior_series[i])
                      if (nct_prior_series[i] is not None and _tax_lines_comparable(i))
                      else None
                      for i in range(n_valid)]

        # ── Average growth rates ───────────────────────────────────────────────
        revenue_growth = avg_yoy_growth(revenue_series, year_labels)
        opex_growth    = avg_yoy_growth(opex_series, year_labels)
        # Soft cap on opex: can grow faster than revenue short term but not 2x+
        # Growth discipline:
        # - clamp revenue growth to a defensible band (extreme 4-yr windows
        #   - e.g. commodity peaks - otherwise compound into nonsense)
        # - margin freeze: opex can never compound faster than revenue,
        #   which previously inverted margins for TSLA-type profiles
        raw_revenue_growth = revenue_growth
        if start_growth is not None:
            # Scenario input (Reverse DCF solves for it): the engine is
            # otherwise unchanged, so the result is exactly what the DCF
            # would show if this were the observed growth.
            revenue_growth = float(start_growth)
        # opex growth is retained for the diagnostic report only - costs are
        # now derived from revenue at an explicit margin, not grown separately
        raw_opex_growth    = opex_growth

        # Growth FADE replaces the old hard clamp of -5%..+30%.
        #
        # The clamp was wrong in both directions: the +30% ceiling arbitrarily
        # penalised genuinely fast growers, and the -5% FLOOR made declining
        # businesses look BETTER than their own data - the opposite of
        # conservative. The real defect was never the rate itself, it was
        # holding ANY observed rate constant for five years, which turns a
        # cyclical window into a permanent trend.
        #
        # Standard practice instead: growth decays from the observed rate
        # toward terminal growth across the horizon. A 40% grower is allowed
        # to be a 40% grower in year one without being capped, and a company
        # in a downcycle is not assumed to shrink forever.
        #
        # No bound is applied. Growth is now a MEDIAN of year-on-year rates,
        # so a merger year or a near-zero base year no longer drags the
        # estimate - the outlier is simply not the middle observation. That
        # removes the reason the +-60% guard existed.
        # Cash-based DCF needs a real balance sheet - refuse garbage-in
        if (not any(v for v in ca_series if v)
                and not any(v for v in cl_series if v)
                and not any(v for v in net_ppe_series if v)):
            return {"error": "Balance-sheet data unavailable for this company - "
                             "cash-based FCFF DCF is not meaningful (common for "
                             "insurers/financial conglomerates). Use the "
                             "Convergence tab's earnings-based models instead.",
                    "data_source": data_source}

        ca_growth      = avg_yoy_growth(ca_series, year_labels)
        cl_growth      = avg_yoy_growth(cl_series, year_labels)
        cash_growth    = avg_yoy_growth(cash_series, year_labels)
        cpltd_growth   = avg_yoy_growth(cpltd_series, year_labels)
        net_ppe_growth = avg_yoy_growth(net_ppe_series, year_labels)
        depr_growth    = avg_yoy_growth(depr_series, year_labels)

        # ── Depreciation: derive the rate, never assume a constant ──────────
        # This previously assumed a flat 5% of net PPE whenever depreciation
        # was missing. 5% is arbitrary - real rates run roughly 4-7% for heavy
        # industry, 20-30% for IT and software, 6-10% for telecom. Worse, the
        # fabricated figure flows straight into capex (capex = dPPE + depr),
        # so a guess compounds into the valuation.
        #
        # Hierarchy, best evidence first:
        #   1. the company's own reported depreciation
        #   2. the company's own historical rate (depr / prior-year net PPE)
        #   3. the median rate among sector peers ALREADY IN OUR STORE
        #   4. no estimate at all - the DCF then refuses rather than inventing
        # Rate at which the company depreciates its opening asset base
        _dr = []
        for _i in range(len(depr_series)):
            _d, _p = depr_series[_i], ppe_prior_series[_i]
            if _d and _p and _p > 0:
                _r = _d / _p
                if 0.005 <= _r <= 0.60:
                    _dr.append(_r)
        _dr.sort()
        _depr_rate_on_ppe = _dr[len(_dr) // 2] if _dr else None
        # Same rate measured on PRODUCING assets (net PP&E without CWIP), the
        # base the projection depreciates (decided 26 Dec 2026). Identical to
        # the rate above for a company with no CWIP.
        _drp = []
        for _i in range(len(depr_series)):
            _d, _p = depr_series[_i], ppe_prior_prod_series[_i]
            if _d and _p and _p > 0:
                _r = _d / _p
                if 0.005 <= _r <= 0.60:
                    _drp.append(_r)
        _drp.sort()
        _depr_rate_prod = _drp[len(_drp) // 2] if _drp else None

        depr_basis = "reported"
        depr_rate_used = None
        depr_peer_n = None

        if all(d == 0.0 for d in depr_series) and any(p > 0 for p in net_ppe_series):
            own_rates = []
            for i in range(len(depr_series) - 1):
                _yi, _yp = _yr_int(year_labels[i]), _yr_int(year_labels[i + 1])
                if _yi is not None and _yp is not None and _yi - _yp != 1:
                    continue        # not the year before: a gap in the store
                d_i, p_prev = depr_series[i], net_ppe_series[i + 1]
                if d_i and p_prev and p_prev > 0:
                    r = d_i / p_prev
                    if 0.005 <= r <= 0.60:
                        own_rates.append(r)

            if own_rates:
                own_rates.sort()
                depr_rate_used = own_rates[len(own_rates) // 2]
                depr_basis = "company's own historical rate"
            else:
                try:
                    from data_store import get_sector_depreciation_rates
                    sector_rates = _engine_memo(("sector_depr",), get_sector_depreciation_rates)
                    entry = sector_rates.get(info.get("sector") or "")
                    if entry:
                        depr_rate_used = entry["median"]
                        depr_peer_n = entry["n_companies"]
                        depr_basis = (f"sector median ({info.get('sector')}, "
                                      f"{depr_peer_n} peers)")
                except Exception:
                    pass

            if depr_rate_used is None:
                return {"error": (
                    "Depreciation is not reported in any year, and no peer "
                    "estimate is available for this sector. A cash-flow DCF "
                    "cannot be built without it, because capital expenditure "
                    "is derived from depreciation. The earnings-based models "
                    "in the Convergence tab do not need this figure and will "
                    "still work for this company."),
                    "ticker": ticker.upper(), "market": market,
                    "data_source": data_source}

            depr_series = [n * depr_rate_used for n in net_ppe_series]
            depr_growth = net_ppe_growth

        # Cap all BS line growth rates at revenue growth
        # No balance sheet line can sustainably outgrow the business itself
        ca_growth      = min(ca_growth,      revenue_growth)
        cl_growth      = min(cl_growth,      revenue_growth)
        cash_growth    = min(cash_growth,    revenue_growth)
        cpltd_growth   = min(cpltd_growth,   revenue_growth)
        net_ppe_growth = min(net_ppe_growth, revenue_growth)
        depr_growth    = min(depr_growth,    revenue_growth)

        avg_tax_rate = sum(tax_rates) / len(tax_rates) if tax_rates else 0.25

        # ── Build historical table - show only 5 most recent valid years ────────
        # Year 6 data used for growth rates only, not displayed
        display_years = min(n_valid, 5)
        historical_table = []
        for i in range(display_years):
            rev    = revenue_series[i]
            opex   = opex_series[i]
            capex  = capex_series[i]
            t      = tax_rates[i]
            d_nwc  = delta_nwc_series[i]

            depr   = depr_series[i] if i < len(depr_series) else 0.0

            # Lower bound on CWIP older than 2 years (30 Dec 2026, Yllod's
            # guardrail on leaving CWIP out of ROIC): what is left of CWIP
            # after this year's and last year's capex, since CWIP cannot be
            # younger than the spending that built it. None when either capex
            # figure is missing (the age cannot be shown).
            _cw_i = cwip_series[i] or 0.0
            if _cw_i <= 0:
                _cwip_aged = 0.0
            elif (i + 1 < len(capex_series) and capex_series[i] is not None
                  and capex_series[i + 1] is not None):
                _cwip_aged = round(max(0.0, _cw_i - max(capex_series[i], 0.0)
                                       - max(capex_series[i + 1], 0.0)), 2)
            else:
                _cwip_aged = None

            # Total Expenses INCLUDES depreciation - in Ind-AS the tag
            # "Expenses" sums employee benefit + D&A + other expenses, and the
            # SEC "Total Expenses" line behaves the same way. So NOP here is
            # EBIT (post-depreciation), not a cash figure.
            #
            # Depreciation is a NON-CASH charge, so the standard formula adds
            # it back after tax:
            #     FCFF = EBIT x (1 - t) + D&A - dNWC - CapEx
            #
            # Without the add-back, depreciation was charged against the
            # company TWICE: once inside operating expenses, and again inside
            # CapEx (which is computed as dPP&E + depreciation). That
            # understated free cash flow by roughly the full D&A figure every
            # year, in every valuation this app has ever produced.
            nop    = rev - opex if opex is not None else None
            nop_at = nop * (1 - t) if nop is not None else None
            fcff   = (nop_at + depr - d_nwc - capex
                      if d_nwc is not None and capex is not None and nop_at is not None else None)

            historical_table.append({
                "year":               year_labels[i],
                "revenue":            round(rev,   2),
                "operating_expenses": round(-opex,  2) if opex is not None else None,
                "nop":                round(nop,   2) if nop is not None else None,
                "tax_rate":           round(t,     4),
                "nop_after_tax":      round(nop_at,2) if nop_at is not None else None,
                "depreciation_addback": round(depr, 2),
                "delta_nwc":          round(-d_nwc, 2) if d_nwc is not None else None,
                "capex":              round(-capex, 2) if capex is not None else None,
                "fcff":               round(fcff,  2) if fcff is not None else None,
                "capex_basis":        capex_basis_series[i],
                "prior_year_balance_sheet": prior_year_labels[i],
                "bs_wc_prior_year":   (round(wc_prior_series[i], 2)
                                       if wc_prior_series[i] is not None else None),
                # Balance sheet components for transparency. bs_ca / bs_cl
                # are OPERATING current assets / liabilities, so that
                # bs_ca - bs_cl = bs_wc in every row, actual or projected.
                "bs_ca":              round(ca_series[i] - cash_series[i] - cashlike_series[i]
                                            - loans_series[i] - cta_series[i], 2),
                "bs_cl":              round(cl_series[i] - cpltd_series[i] - ctl_series[i], 2),
                "bs_ca_total":        round(ca_series[i],      2),
                "bs_cl_total":        round(cl_series[i],      2),
                "bs_cash":            round(cash_series[i],    2),
                "bs_cash_like":       round(cashlike_series[i], 2),
                "bs_cpltd":           round(cpltd_series[i],   2),
                "bs_receivables":     round(ar_series[i],      2),
                "bs_inventory":       round(inv_series[i],     2),
                "bs_payables":        round(ap_series[i],      2),
                "bs_cwip":            round(cwip_series[i],    2),
                "cwip_over_2y_min":   _cwip_aged,
                "bs_net_ppe":         round(net_ppe_series[i], 2),
                "bs_depreciation":    round(depr_series[i],    2),
                "bs_wc":              round(wc_series[i],      2),
            })

        for i, row in enumerate(historical_table):
            row["net_current_tax_change"] = (round(d_nct_hist[i], 2)
                                             if d_nct_hist[i] is not None else None)
            if row.get("fcff") is not None and d_nct_hist[i] is not None:
                row["fcff"] = round(row["fcff"] + d_nct_hist[i], 2)
            row["bs_current_loans_given"] = round(loans_series[i], 2)
            row["bs_net_current_tax"]     = round(nct_series[i], 2)
            if not bs_present_series[i]:
                # No balance sheet in the filing for this year: "-", not 0
                for k in list(row):
                    if k.startswith("bs_"):
                        row[k] = None
                row["delta_nwc"] = None
                row["fcff"] = None

        # ── Data-error gate ───────────────────────────────────────────────────
        # Impossible balance sheets get "Data Error" instead of a verdict.
        _data_errors = []
        if bs_present_series and bs_present_series[0]:
            _floor_ca = cash_series[0] + ar_series[0] + inv_series[0]
            if ca_series[0] and _floor_ca > ca_series[0] * 1.001:
                _data_errors.append(
                    f"Current assets ({ca_series[0]:,.0f}) are less than cash + "
                    f"receivables + inventory ({_floor_ca:,.0f}).")
            _floor_cl = ap_series[0] + cpltd_series[0]
            if cl_series[0] and _floor_cl > cl_series[0] * 1.001:
                _data_errors.append(
                    f"Current liabilities ({cl_series[0]:,.0f}) are less than "
                    f"payables + current borrowings ({_floor_cl:,.0f}).")
            if cpltd_series[0] > (total_debt or 0.0) + 1.0:
                _data_errors.append(
                    f"Current borrowings ({cpltd_series[0]:,.0f}) exceed total "
                    f"debt ({(total_debt or 0.0):,.0f}).")
        _store_chk = str((info.get("_data_checks") or {}).get(year_labels[0]) or "")
        if "DIFFER" in _store_chk or "data error" in _store_chk:
            _data_errors.append(f"Ingest check for FY{year_labels[0]}: {_store_chk}.")

        # ── WACC ──────────────────────────────────────────────────────────────
        cost_of_equity, _ke_info = _cost_of_equity(
            risk_free_rate, beta, market_return - risk_free_rate, market, ticker)

        interest_expense = abs(safe_float(income_df, interest_row, 0) or 0.0)

        # Equity value for the weights: price x shares, the same share count
        # as the equity bridge.
        _mcap_basis = "stored marketCap"
        if current_price and shares_outstanding:
            market_cap  = current_price * shares_outstanding
            _mcap_basis = "current price x shares outstanding"

        # ── Cost of debt ──────────────────────────────────────────────────────
        # Synthetic rating from interest coverage (operating profit before
        # interest / finance costs), Damodaran's table. Pre-tax cost of debt
        # = risk-free + country default spread + company default spread (the
        # risk-free rate here has the country spread taken out).
        _ebit0 = revenue_series[0] - opex_series[0]
        _country_spread = _mkt_inputs["default_spread"]
        _gov = risk_free_rate + _country_spread
        _mtax = float(_mkt_inputs.get("marginal_tax") or 0.25)

        def _rating_for(_cv):
            """Synthetic rating and spread; no interest cost = top rating."""
            if _cv is None:
                return SYNTHETIC_RATINGS[-1][1], SYNTHETIC_RATINGS[-1][2]
            return _synthetic_rating(_cv)

        # Average borrowings, latest year and the year before (by fiscal year)
        _borr_avg = 0.0
        if total_debt > 0:
            _dby = []
            _yl0 = _yr_int(year_labels[0])
            for _yy in ((_yl0, _yl0 - 1) if _yl0 is not None else ()):
                _bci = _bal_year_to_col.get(_yy)
                _dd = _bs_value(balance_df, "total debt", _bci) if _bci is not None else None
                if _dd and _dd > 0:
                    _dby.append(_dd)
            _borr_avg = sum(_dby) / 2 if len(_dby) == 2 else total_debt

        # ── Lease liabilities (India; 27-28 Dec 2026) ─────────────────────
        # Under Ind AS 116 operating profit is before lease interest, so
        # leases are debt: deducted in the bridge and weighted in WACC.
        #  1. Documented figures (lease_inputs.csv, from the annual report's
        #     lease note) are used when valid: actual liability, actual lease
        #     interest, rate = interest / average liability.
        #  2. Otherwise estimated: lease interest = finance costs - borrowing
        #     rate x average borrowings, between 0 and the year's lease
        #     payments; liability = lease interest / lease rate, where the
        #     lease rate = government bond yield + 1 point (documented lessee
        #     rates: Bata 8.29%, Bajaj Auto India 8.60%).
        # US GAAP operating leases sit inside operating costs: no adjustment.
        _lease_liab, _lease_int, _lease_rate = 0.0, 0.0, None
        _lease = {"applied": False}
        if (market or "").lower() == "india":
            _sb = ((info.get("_filing_basis") or {}).get(str(year_labels[0])) or "").lower()
            _doc, _doc_why = _lease_input_for(ticker, year_labels[0], _sb)
            _lp_row = find_row(cashflow_df, "lease payments")
            _cfc0 = _cf_col_for(0)
            _lease_pay0 = (safe_float(cashflow_df, _lp_row, _cfc0)
                           if (_lp_row and _cfc0 is not None) else None)
            if _doc:
                _lease_int, _lease_liab, _lease_rate = _doc["interest"], _doc["liability"], _doc["rate"]
                _lease = {"applied": True, "basis": "documented (lease_inputs.csv)",
                          "lease_liability": round(_lease_liab, 2),
                          "lease_liability_opening": (round(_doc["opening"], 2) if _doc["opening"] else None),
                          "lease_interest": round(_lease_int, 2),
                          "rate": round(_lease_rate, 4),
                          "rate_basis": "lease interest / average lease liability (documented)",
                          "source": _doc["source"], "page": _doc["page"],
                          "report_date": _doc["report_date"], "note": _doc["note"],
                          "finance_costs": round(interest_expense, 2),
                          "lease_payments": (round(abs(_lease_pay0), 2) if _lease_pay0 else None)}
            elif _lease_pay0 is None:
                _lease["reason"] = ("lease payments for the latest year are not in the store "
                                    "(re-ingest with pipeline 2026-12-27a)")
            elif abs(_lease_pay0) <= 0:
                _lease["reason"] = "no lease payments reported"
            elif interest_expense <= 0:
                _lease["reason"] = "no finance costs reported"
            else:
                _lease_pay0 = abs(_lease_pay0)
                _lease_rate = _gov + 0.01
                # Lease interest and the borrowing rate depend on each other
                # (the rating uses cover on borrowings): solve together.
                _rt, _sp = _rating_for(_ebit0 / interest_expense)
                _li = 0.0
                for _it in range(12):
                    _kdb = risk_free_rate + _country_spread + _sp
                    _li = min(max(interest_expense - _kdb * _borr_avg, 0.0), _lease_pay0)
                    _fund = interest_expense - _li
                    _rt2, _sp2 = _rating_for((_ebit0 / _fund) if _fund > 0 else None)
                    if _sp2 == _sp:
                        break
                    _rt, _sp = _rt2, _sp2
                _raw_li = interest_expense - (risk_free_rate + _country_spread + _sp) * _borr_avg
                _lease_int = _li
                _lease_liab = _lease_int / _lease_rate if _lease_int > 0 else 0.0
                _lease = {"applied": _lease_liab > 0, "basis": "estimated",
                          "method": ("lease interest = finance costs - borrowing rate x average "
                                     "borrowings, between 0 and the year's lease payments; "
                                     "lease liability = lease interest / lease rate"),
                          "finance_costs": round(interest_expense, 2),
                          "average_borrowings": round(_borr_avg, 2),
                          "lease_payments": round(_lease_pay0, 2),
                          "lease_interest_estimated": round(_lease_int, 2),
                          "bounded_by_lease_payments": _raw_li > _lease_pay0,
                          "rate": round(_lease_rate, 4),
                          "rate_basis": (f"government bond yield {_gov:.2%} + 1 point "
                                         f"(no documented lease figures)"),
                          "lease_liability_estimated": round(_lease_liab, 2),
                          "note": ("an estimate: results filings carry no lease-liability balance; "
                                   "finance costs can include non-lease interest (Bata: 17 cr of "
                                   "134.6 cr); add documented figures to lease_inputs.csv")}
                if _lease_liab <= 0:
                    _lease["reason"] = "finance costs are covered by interest on borrowings"
            if _doc_why:
                _lease["documented_row_ignored"] = _doc_why

        # ── Credit rating: cover on borrowings (Yllod, 28 Dec 2026) ───────
        # Leases are debt, but a company whose "debt" is store or site leases
        # is not rated down for them: the rating uses operating profit /
        # interest on borrowings (finance costs less lease interest).
        # Safeguard: if lease-adjusted cover (operating profit / all finance
        # costs) is below 1.5x, rent is a real default risk and the
        # lease-adjusted rating is used instead.
        _funded_interest = max(interest_expense - _lease_int, 0.0)
        _coverage_lease_adj = (_ebit0 / interest_expense) if interest_expense > 0 else None
        _coverage = (_ebit0 / _funded_interest) if _funded_interest > 0 else None
        _rating_basis = ("operating profit / finance costs" if _lease_int <= 0 else
                         "operating profit / interest on borrowings (finance costs less lease interest)")
        _lease_safeguard = False
        if _lease_int > 0 and _coverage_lease_adj is not None and _coverage_lease_adj < 1.5:
            _lease_safeguard = True
            _coverage = _coverage_lease_adj
            _rating_basis = (f"lease-adjusted cover {_coverage_lease_adj:.2f}x is below 1.5x, so "
                             f"the rating counts lease interest")
        _syn_rating, _syn_spread = _rating_for(_coverage)
        _kd_synthetic = risk_free_rate + _country_spread + _syn_spread
        _kd_actual = None
        if total_debt > 0 and interest_expense > 0:
            # Average of the last two balances, matched BY YEAR (the old code
            # read balance-sheet columns by position).
            # The latest year and the year BEFORE it (by fiscal year: a gap in
            # the store used to pair the latest year with one two years back).
            _debt_by_year = []
            _y_latest = _yr_int(year_labels[0])
            for _yy in ((_y_latest, _y_latest - 1) if _y_latest is not None else ()):
                _bc_i = _bal_year_to_col.get(_yy)
                _d = _bs_value(balance_df, "total debt", _bc_i) if _bc_i is not None else None
                if _d and _d > 0:
                    _debt_by_year.append(_d)
            _avg_debt = (sum(_debt_by_year) / 2 if len(_debt_by_year) == 2 else total_debt)
            _kd_actual = (_funded_interest / _avg_debt) if _funded_interest > 0 else None
        if _kd_actual is not None and market_cap and total_debt < 0.02 * market_cap:
            cost_of_debt = _kd_synthetic
            kd_basis = (f"synthetic rating {_syn_rating}: borrowings are under 2% of market "
                        f"value, so interest / borrowings is not a reliable rate (finance "
                        f"costs also include lease and other interest)")
        # Decided with Yllod, 27 Dec 2026: the actual rate is used only when
        # it is plausible against the company's own synthetic rate. Finance
        # costs include lease interest and other charges while borrowings
        # exclude lease liabilities (results filings do not tag them), which
        # gave rates of 14-24% for MPHASIS, WAAREEENER, CEMPRO and others.
        elif _kd_actual is not None and _kd_actual > _kd_synthetic + 0.02:
            cost_of_debt = _kd_synthetic
            kd_basis = (f"synthetic rating {_syn_rating}: interest / average borrowings gave "
                        f"{_kd_actual:.2%}, more than 2 points above the synthetic rate "
                        f"{_kd_synthetic:.2%} (finance costs include lease and other interest "
                        f"that borrowings do not)")
        elif _kd_actual is not None and _kd_actual < risk_free_rate:
            cost_of_debt = _kd_synthetic
            kd_basis = (f"synthetic rating {_syn_rating}: interest / average borrowings gave "
                        f"{_kd_actual:.2%}, below the risk-free rate {risk_free_rate:.2%} "
                        f"(capitalised interest or debt raised late in the year)")
        elif _kd_actual is not None:
            cost_of_debt = _kd_actual
            kd_basis = (f"interest / average borrowings (last two years), not more than 2 "
                        f"points above the synthetic rate {_kd_synthetic:.2%}")
        else:
            cost_of_debt = _kd_synthetic
            if total_debt > 0 and interest_expense <= 0:
                kd_basis = (f"synthetic rating {_syn_rating}: NO finance cost reported although "
                            f"borrowings are {total_debt:,.0f}; the AAA spread is assumed and "
                            f"may understate the cost of debt")
                _w_int = ("Interest cost is missing from the filing although the company has "
                          "borrowings: cost of debt assumes an AAA spread and may be understated.")
                if _w_int not in _dq_warnings:
                    _dq_warnings.append(_w_int)
            else:
                kd_basis = (f"synthetic rating {_syn_rating}"
                            + ("; no borrowings, so debt has no weight in WACC"
                               if total_debt <= 0 else ""))

        # ── Borrowings and leases, each at its own rate ─────────────────────
        _kd_borrow, _kd_borrow_basis = cost_of_debt, kd_basis
        if _lease_liab > 0:
            _B = total_debt if total_debt and total_debt > 0 else 0.0
            cost_of_debt = (_B * _kd_borrow + _lease_liab * _lease_rate) / (_B + _lease_liab)
            kd_basis = (f"weighted: borrowings {_B:,.0f} at {_kd_borrow:.2%} "
                        f"({_kd_borrow_basis}); leases {_lease_liab:,.0f} at {_lease_rate:.2%} "
                        f"({_lease.get('rate_basis')})")

        # ── Capital weights: actual debt only ─────────────────────────────────
        # Zero debt means WACC = cost of equity. A missing debt figure used to
        # become 20% of market cap (HUL: 1,01,168 cr of debt it does not
        # have, which cut WACC from 12.59% to 11.43%), and a missing price an
        # assumed 80/20 split.
        if market_cap:
            equity_val = market_cap
        else:
            _eq_row_w = find_row(balance_df, "stockholders equity")
            _b0w = _bal_col_for(0)
            _eq_bv = (safe_float(balance_df, _eq_row_w, _b0w)
                      if (_eq_row_w and _b0w is not None) else None)
            equity_val = _eq_bv if _eq_bv and _eq_bv > 0 else None
            _mcap_basis = "book equity (no market price)" if equity_val else "unavailable"
        debt_val = total_debt if total_debt and total_debt > 0 else 0.0
        debt_val += _lease_liab          # estimated lease liabilities are debt
        if not equity_val:
            equity_val, debt_val = 1.0, 0.0
            _mcap_basis = "unavailable: WACC = cost of equity"
        total_capital = equity_val + debt_val

        wacc = (
            (equity_val / total_capital) * cost_of_equity +
            (debt_val   / total_capital) * cost_of_debt * (1 - _mtax)
        )

        wacc_computed = wacc
        if wacc_override is not None:
            wacc = float(wacc_override)

        if wacc <= terminal_growth_rate:
            return {"error": f"WACC ({wacc:.2%}) must be greater than terminal growth rate ({terminal_growth_rate:.2%})."}

        # ── Project Balance Sheet lines Years 1-N ─────────────────────────────
        base_ca      = ca_series[0]
        base_cl      = cl_series[0]
        base_cash    = cash_series[0]
        base_cpltd   = cpltd_series[0]
        base_net_ppe = net_ppe_series[0]
        base_depr    = depr_series[0]
        base_rev     = revenue_series[0]
        base_opex    = opex_series[0]

        proj_ca_list      = project_line(base_ca,      ca_growth,      projection_years)
        proj_cl_list      = project_line(base_cl,      cl_growth,      projection_years)
        proj_cash_list    = project_line(base_cash,    cash_growth,    projection_years)
        proj_cpltd_list   = project_line(base_cpltd,   cpltd_growth,   projection_years)
        proj_net_ppe_list = project_line(base_net_ppe, net_ppe_growth, projection_years)
        proj_depr_list    = project_line(base_depr,    depr_growth,    projection_years)
        def project_fading(base, start_g, end_g, years):
            """Growth decays linearly from the observed rate to terminal
            growth. Year 1 uses the observed rate; the final year uses
            terminal growth."""
            out, v = [], base
            for i in range(years):
                # Divide by `years`, not `years - 1`, so the final projected
                # year is still one step ABOVE terminal growth and the
                # business only reaches steady state in the terminal year.
                # Fading fully to terminal by year five assumes a durable
                # franchise decays to economy-level growth within five years,
                # which costs a stable compounder ~13% of its value for no
                # good reason.
                g = start_g if years == 1 else start_g + (end_g - start_g) * (i / years)
                v = v * (1 + g)
                out.append(v)
            return out

        # Pro-forma base (acquisitions.csv, Yllod 1-2 Jan 2027): when an
        # acquisition was consolidated for only part of the base year, its
        # full-year revenue is the base the revenue path grows from, and the
        # base for the capital ratios further down.
        try:
            _base_fy_acq = int(str(year_labels[0])[:4])
        except (TypeError, ValueError):
            _base_fy_acq = None
        _pf_k, _acq_info = 1.0, None
        _acq = (_load_acquisitions().get((raw_ticker.upper().replace(".NS", ""), _base_fy_acq))
                if _base_fy_acq else None)
        if _acq and base_rev and base_rev > 0:
            _rep_ok = (not _acq["reported_revenue_cr"]
                       or abs(_acq["reported_revenue_cr"] * 1e7 / base_rev - 1) <= 0.02)
            if _rep_ok and _acq["pro_forma_revenue_cr"] * 1e7 > base_rev:
                _pf_k = _acq["pro_forma_revenue_cr"] * 1e7 / base_rev
                _acq_info = dict(_acq, fiscal_year=_base_fy_acq, factor=round(_pf_k, 4),
                                 used_for="base revenue the revenue path grows from (unless a "
                                          "broker forecast sets Years 1-2), base-year "
                                          "working-capital days, other operating items, asset "
                                          "turnover and Year 1 growth capex")
            else:
                _acq_info = dict(_acq, fiscal_year=_base_fy_acq, used=False,
                                 why_not_used=("reported revenue in acquisitions.csv is more than 2% "
                                               "from the stored base year" if not _rep_ok else
                                               "pro-forma revenue is not above the reported revenue"))

        def _ic_operating(r):
            _cw = r.get("bs_cwip") or 0.0
            _aged = r.get("cwip_over_2y_min")
            _kept = _cw if _aged is None else min(_aged, _cw)
            return (r.get("bs_net_ppe") or 0.0) - _cw + _kept + (r.get("bs_wc") or 0.0)

        proj_rev_list  = project_fading(base_rev * _pf_k, revenue_growth,
                                        terminal_growth_rate, projection_years)
        growth_path    = [round(revenue_growth if projection_years == 1
                          else revenue_growth + (terminal_growth_rate - revenue_growth)
                               * (i / projection_years), 4)
                          for i in range(projection_years)]

        # ── Fast growers (Yllod, 2 Jan 2027) ─────────────────────────────────
        # A history growth rate above 25% (LLOYDSME 92%, PREMIERENE 107%,
        # NVDA 65%) faded over 10 years compounds into values far above the
        # price. Year 1 is capped, and growth fades linearly to terminal
        # growth over 5 years (terminal from Year 6). The higher cap (30%)
        # needs proof the growth pays for itself: positive free cash flow in
        # the latest year, or median ROIC at least WACC + 5 points; else 25%.
        # History growth only: a given start_growth (scenarios, Reverse DCF)
        # is left alone, and a broker forecast replaces Years 1-2 below.
        _fg_info = {"applies": False, "threshold": FAST_GROWER_THRESHOLD}
        if start_growth is None and revenue_growth > FAST_GROWER_THRESHOLD:
            _fcff_0 = historical_table[0].get("fcff") if historical_table else None
            _roics_fg = sorted(r["nop_after_tax"] / _ic_operating(r) for r in historical_table
                               if r.get("nop_after_tax") is not None and r.get("bs_wc") is not None
                               and r.get("bs_net_ppe") is not None and _ic_operating(r) > 0)
            _roic_fg = ((_roics_fg[len(_roics_fg) // 2] if len(_roics_fg) % 2 else
                         (_roics_fg[len(_roics_fg) // 2 - 1] + _roics_fg[len(_roics_fg) // 2]) / 2)
                        if _roics_fg else None)
            _fcf_ok = _fcff_0 is not None and _fcff_0 > 0
            _roic_ok = _roic_fg is not None and _roic_fg >= wacc + FAST_GROWER_ROIC_SPREAD
            _cap_fg = FAST_GROWER_CAP_HIGH if (_fcf_ok or _roic_ok) else FAST_GROWER_CAP_LOW
            _g1_fg = min(revenue_growth, _cap_fg)
            _n_fade = min(FAST_GROWER_FADE_YEARS, projection_years)
            _gp_fg = [_g1_fg + (terminal_growth_rate - _g1_fg) * min(i, _n_fade) / _n_fade
                      for i in range(projection_years)]
            _v, proj_rev_list = base_rev * _pf_k, []
            for _g in _gp_fg:
                _v *= (1 + _g)
                proj_rev_list.append(_v)
            growth_path = [round(x, 4) for x in _gp_fg]
            _fg_info = {"applies": True, "threshold": FAST_GROWER_THRESHOLD,
                        "history_growth": round(revenue_growth, 4),
                        "latest_fcff": round(_fcff_0, 2) if _fcff_0 is not None else None,
                        "median_roic": round(_roic_fg, 4) if _roic_fg is not None else None,
                        "roic_needed": round(wacc + FAST_GROWER_ROIC_SPREAD, 4),
                        "higher_cap_earned": bool(_fcf_ok or _roic_ok),
                        "year_one_cap": _cap_fg, "year_one_growth": round(_g1_fg, 4),
                        "fade_years": _n_fade,
                        "rule": ("history growth above 25%: Year 1 capped at 30% with positive "
                                 "latest free cash flow or median ROIC >= WACC + 5 points, else "
                                 "25%; linear fade to terminal growth over 5 years")}
            revenue_growth = _g1_fg

        # ── Broker forecast for Years 1 and 2 (decided with Yllod, 25 Dec) ───
        # Used only when: growth_source is auto, no start_growth was given
        # (Reverse DCF solves for growth itself), the estimates are on the
        # same basis as the store, and they cover the years right after the
        # latest actual year. Years 3+ fade from the Year 2 growth to
        # terminal growth.
        # Years with positive revenue: under 2 means growth cannot be measured.
        _rev_years = [year_labels[i] for i in range(min(len(revenue_series), len(year_labels)))
                      if revenue_series[i] is not None and revenue_series[i] > 0]
        _fc_info = {"used": False, "source": "history"}
        try:
            _base_fy = int(str(year_labels[0])[:4])
        except (TypeError, ValueError):
            _base_fy = None
        _fc_rows = (_load_forecasts().get(raw_ticker.upper().replace(".NS", "")) or []) \
            if growth_source == "auto" else []
        # The basis word only: "consolidated (yfinance)" names the data
        # source, not another basis (MCX's forecast was refused on it, 1 Jan 2027)
        _store_basis = (((info.get("_filing_basis") or {}).get(str(year_labels[0])) or "")
                        .lower().split("(")[0].strip())
        if _fc_rows and start_growth is None and _base_fy is not None and projection_years >= 2:
            _est = {r["fy"]: r for r in _fc_rows
                    if r["type"] == "estimate" and r["revenue_cr"]}
            _bases = {r["basis"] for r in _est.values()}
            _y1r, _y2r = _est.get(_base_fy + 1), _est.get(_base_fy + 2)
            if not _store_basis:
                _fc_info["why_not_used"] = "the store does not record this company's reporting basis"
            elif _y1r is None:
                _fc_info["why_not_used"] = (f"no estimate for FY{_base_fy + 1} (the year after the "
                                            f"latest actual, FY{_base_fy})")
            elif _y1r["basis"] != _store_basis:
                _fc_info["why_not_used"] = (f"forecast basis {_y1r['basis']} does not match the "
                                            f"store's {_store_basis}")
            else:
                _r1 = _y1r["revenue_cr"] * 1e7
                # growth on the pro-forma base: like for like after an acquisition
                _g1 = _r1 / (base_rev * _pf_k) - 1 if base_rev else None
                _two = _y2r is not None and _y2r["basis"] == _store_basis
                _g2 = (_y2r["revenue_cr"] * 1e7 / _r1 - 1) if _two else None
                if _g1 is not None:
                    _rev_path, _gp = [_r1], [_g1]
                    _g_from, _k0 = _g1, 1
                    if _two:
                        _rev_path.append(_y2r["revenue_cr"] * 1e7)
                        _gp.append(_g2)
                        _g_from, _k0 = _g2, 2
                    _rem = projection_years - _k0
                    _v = _rev_path[-1]
                    for _j in range(1, _rem + 1):
                        _g = _g_from + (terminal_growth_rate - _g_from) * (_j / (_rem + 1))
                        _v *= (1 + _g)
                        _rev_path.append(_v)
                        _gp.append(_g)
                    proj_rev_list = _rev_path[:projection_years]
                    growth_path = [round(x, 4) for x in _gp[:projection_years]]
                    if _fg_info.get("applies"):
                        # the broker's Years 1-2 replace the capped history path
                        revenue_growth = raw_revenue_growth
                        _fg_info = {"applies": False, "threshold": FAST_GROWER_THRESHOLD,
                                    "why_not_used": "a broker forecast sets Years 1-2"}
                    _fc_info = {"used": True, "source": "broker forecast",
                                "years": [f"FY{_base_fy + 1}"] + ([f"FY{_base_fy + 2}"] if _two else []),
                                "broker": _y1r["source"], "report_date": _y1r["report_date"],
                                "basis": _y1r["basis"],
                                "revenue_cr": [_y1r["revenue_cr"]] + ([_y2r["revenue_cr"]] if _two else []),
                                "implied_growth": [round(_g1, 4)] + ([round(_g2, 4)] if _two else []),
                                "history_growth": (round(raw_revenue_growth, 4) if len(_rev_years) >= 2 else None),
                                "note": _y1r["note"] or None}
                    _act = next((r for r in _fc_rows if r["type"] == "actual"
                                 and r["fy"] == _base_fy and r["basis"] == _store_basis
                                 and r["revenue_cr"]), None)
                    if _act and base_rev:
                        _gap = _act["revenue_cr"] * 1e7 / base_rev - 1
                        _fc_info["broker_base_vs_filing"] = round(_gap, 4)
                        if abs(_gap) > 0.05:
                            _dq_warnings.append(
                                f"The broker's FY{_base_fy} revenue differs from the filing by "
                                f"{_gap:+.1%}; its forecast may be on a different scope.")
                    if _y1r["source"].lower().startswith("derived"):
                        _dq_warnings.append(
                            f"Year 1-2 revenue is derived, not a broker figure: {_y1r['note']}. "
                            f"The operating margin is held at FY{_base_fy}'s, which may not "
                            f"reflect the new business mix.")

        # ── Cost-plus volume model (volume_inputs.csv; Yllod, 31 Dec 2026) ──
        _cp = None
        _vol_idx = None
        _cp_row, _cp_why = (_volume_inputs(raw_ticker) if (growth_source == "auto"
                                                            and start_growth is None)
                            else (None, None))
        if _cp_why:
            _dq_warnings.append(f"volume_inputs.csv row ignored: {_cp_why}")
        if _cp_row and base_rev and base_rev > 0:
            _vg1 = _cp_row["volume_growth_y1"]
            _n_cp = projection_years
            _vol_g = [(_vg1 if _n_cp == 1 else _vg1 + (terminal_growth_rate - _vg1) * (i / _n_cp))
                      for i in range(_n_cp)]
            # Price: flat, except the years a broker forecast covers, where
            # price = forecast revenue growth over volume growth.
            _px_g = [0.0] * _n_cp
            if _fc_info.get("used"):
                _fc_rev = [x * 1e7 for x in _fc_info.get("revenue_cr") or []]
                _prev_r = base_rev
                for _k, _rv in enumerate(_fc_rev[:_n_cp]):
                    _px_g[_k] = (_rv / _prev_r) / (1 + _vol_g[_k]) - 1 if _prev_r else 0.0
                    _prev_r = _rv
            _vol_idx, _px_idx, _v, _pz = [], [], 1.0, 1.0
            for _k in range(_n_cp):
                _v *= (1 + _vol_g[_k]); _pz *= (1 + _px_g[_k])
                _vol_idx.append(_v); _px_idx.append(_pz)
            proj_rev_list = [base_rev * _vol_idx[_k] * _px_idx[_k] for _k in range(_n_cp)]
            _gp_cp, _pr = [], base_rev
            for _rv in proj_rev_list:
                _gp_cp.append(_rv / _pr - 1); _pr = _rv
            growth_path = [round(x, 4) for x in _gp_cp]
            if _fg_info.get("applies"):
                revenue_growth = raw_revenue_growth
                _fg_info = {"applies": False, "threshold": FAST_GROWER_THRESHOLD,
                            "why_not_used": "the volume model (volume_inputs.csv) sets the revenue path"}
            _cp = {"applied": True,
                   "volume_growth_path": [round(x, 4) for x in _vol_g],
                   "price_change_path": [round(x, 4) for x in _px_g],
                   "price_basis": ("broker forecast revenue over volume growth for "
                                   + ", ".join(_fc_info.get("years") or []) + "; flat after"
                                   if _fc_info.get("used") else "flat (no broker forecast)"),
                   "utilisation": _cp_row["utilisation"],
                   "utilisation_cap": _cp_row["utilisation_cap"],
                   "source": _cp_row["source"], "report_date": _cp_row["report_date"],
                   "note": _cp_row["note"],
                   "rule": ("profit grows with volume (profit per unit held at the base year's); "
                            "revenue and working capital grow with volume x price; new plant only "
                            "once volume exceeds what today's producing assets carry at the "
                            "utilisation cap")}

        # ── Operating margin: forecast the MARGIN, derive the cost line ──────
        # Historical margins, newest first
        hist_margins = []
        for i in range(min(len(revenue_series), len(opex_series))):
            r_i, o_i = revenue_series[i], opex_series[i]
            if r_i and r_i > 0 and o_i is not None:
                hist_margins.append((r_i - o_i) / r_i)

        base_margin = (base_rev - base_opex) / base_rev if base_rev else 0.0
        # Rolling margin (Yllod, 1 Jan 2027; calibration option, not the
        # default): each projected year's margin is the average of the five
        # years before it, projected years included once they exist
        # (Year 1 = average of the last 5 actual years, Year 2 = the 4 latest
        # actual years and Year 1, ...). It settles at a recency-weighted
        # average of history (weights 1 to 5, newest heaviest), so one peak
        # or trough year is neither frozen nor ignored. Fewer than 5 actual
        # years: the window is as long as the history. The terminal year
        # continues the same rule.
        margin_path = None
        _margin_basis_source = "given"
        if margin_basis is None:
            margin_basis = ("rolling5" if (info.get("sector") or "") in MARGIN_ROLLING_SECTORS
                            else "current")
            _margin_basis_source = ("sector default (rolling 5-year margin for Energy and "
                                    "Basic Materials, latest year otherwise)")
            if raw_ticker.upper().replace(".NS", "") in MEMORY_CYCLE_TICKERS:
                margin_basis = "median5"
                _margin_basis_source = ("memory-chip cycle: median of the last 5 actual "
                                        "years' margins (Yllod, 2 Jan 2027)")
        if margin_basis == "rolling5" and hist_margins:
            _win = list(reversed(hist_margins[:5]))           # oldest -> newest
            _n_w = len(_win)
            margin_path = []
            for _k in range(len(proj_rev_list) + 1):          # + terminal year
                _m = sum(_win[-_n_w:]) / _n_w
                margin_path.append(_m)
                _win.append(_m)
            margin_used = margin_path[0]
        elif margin_basis == "average" and hist_margins:
            margin_used = sum(hist_margins) / len(hist_margins)
        elif margin_basis == "median5" and hist_margins:
            _w5 = sorted(hist_margins[:5])
            _n5 = len(_w5)
            margin_used = _w5[_n5 // 2] if _n5 % 2 else (_w5[_n5 // 2 - 1] + _w5[_n5 // 2]) / 2
        elif margin_basis == "median" and hist_margins:
            s = sorted(hist_margins)
            margin_used = s[len(s) // 2]
        elif margin_basis == "custom" and custom_margin:
            margin_used = custom_margin
        else:
            margin_basis = "current"
            margin_used = base_margin

        # ── Fixed vs variable cost decomposition ────────────────────────────
        # Textbook practice splits costs into a variable part that moves with
        # revenue and a fixed part that grows with inflation. Fitted by least
        # squares: opex = fixed + variable_rate * revenue.
        #
        # It is applied ONLY when the fit is economically sensible. For a
        # commodity producer like NALCO, revenue moves with OUTPUT prices
        # while costs move with INPUT prices (alumina, power, coal) - the two
        # are not mechanically linked, and the regression returns a negative
        # variable rate, which is meaningless. In that case the model falls
        # back to a flat margin and says so.
        cost_model = "flat margin"
        fixed_cost = variable_rate = None
        _pairs = [(revenue_series[i], opex_series[i])
                  for i in range(min(len(revenue_series), len(opex_series)))
                  if revenue_series[i] and opex_series[i] is not None
                  and revenue_series[i] > 0]
        if use_cost_split and len(_pairs) >= 4:
            _n = len(_pairs)
            _sx = sum(p[0] for p in _pairs)
            _sy = sum(p[1] for p in _pairs)
            _sxx = sum(p[0] * p[0] for p in _pairs)
            _sxy = sum(p[0] * p[1] for p in _pairs)
            _den = _n * _sxx - _sx * _sx
            if _den:
                _slope = (_n * _sxy - _sx * _sy) / _den
                _icept = (_sy - _slope * _sx) / _n
                _ybar = _sy / _n
                _ss_tot = sum((p[1] - _ybar) ** 2 for p in _pairs)
                _ss_res = sum((p[1] - (_icept + _slope * p[0])) ** 2 for p in _pairs)
                _r2 = 1 - (_ss_res / _ss_tot) if _ss_tot else 0
                # Sensible only if costs genuinely rise with revenue, the
                # fixed component is not negative, and the fit explains most
                # of the variation.
                if 0.05 < _slope < 1.0 and _icept >= 0 and _r2 >= 0.70:
                    variable_rate, fixed_cost = _slope, _icept
                    cost_model = (f"fixed + variable (variable {_slope*100:.0f}% "
                                  f"of revenue, R² {_r2:.2f})")

        if _cp:
            # Cost-plus: operating profit = base profit x volume index; the
            # cost line is whatever the revenue (volume x price) leaves.
            variable_rate = None
            cost_model = "cost-plus: profit per unit held, profit grows with volume"
            _base_op = margin_used * base_rev
            proj_opex_list = [r - (margin_path[i] if margin_path else margin_used) * base_rev * _vol_idx[i]
                              for i, r in enumerate(proj_rev_list)]
        elif variable_rate is not None:
            # Fixed costs grow with inflation, proxied by terminal growth
            proj_opex_list = [fixed_cost * ((1 + terminal_growth_rate) ** (i + 1))
                              + variable_rate * r
                              for i, r in enumerate(proj_rev_list)]
        else:
            # Costs follow revenue at the assumed margin. Holding the margin
            # flat makes NO claim that the business improves.
            proj_opex_list = [r * (1 - (margin_path[i] if margin_path else margin_used))
                              for i, r in enumerate(proj_rev_list)]

        # ── Build projection table ────────────────────────────────────────────
        projection_table = []
        pv_fcffs         = []
        # ── Working capital: driven by activity, not by four growth curves ──
        # Current assets, current liabilities, cash and CPLTD were each
        # projected with their own compounding growth rate. Nothing tied them
        # to the business, so DeltaNWC was effectively arbitrary.
        #
        # Standard practice instead: receivables scale with REVENUE (days
        # sales outstanding) while inventory and payables scale with COST OF
        # REVENUE (days inventory / days payable outstanding). Those ratios
        # are computed from the company's own history and held constant.
        def _series_from(df, *keywords):
            if df is None or df.empty:
                return []
            for idx in df.index:
                if all(k.lower() in idx.lower() for k in keywords):
                    out = []
                    for col in df.columns:
                        try:
                            v = float(df.loc[idx, col])
                            out.append(None if v != v else v)
                        except Exception:
                            out.append(None)
                    return out
            return []

        # Historical median ratios, for information (latest year drives)
        def _median_ratio(numer, denom):
            vals = []
            for i in range(min(len(numer), len(denom))):
                n_i, d_i = numer[i], denom[i]
                if n_i and d_i and d_i > 0:
                    r = n_i / d_i
                    if 0 < r < 3:            # discard extraction errors
                        vals.append(r)
            if not vals:
                return None
            vals.sort()
            return vals[len(vals) // 2]

        _has_cogs = cogs_series and cogs_series[0] not in (None, 0)
        _cost_hist = [c if c else None for c in cogs_series] if _has_cogs else opex_series
        dso_ratio = _median_ratio(ar_series,  revenue_series)
        dio_ratio = _median_ratio(inv_series, _cost_hist)
        dpo_ratio = _median_ratio(ap_series,  _cost_hist)

        # ── Working capital: driven by the business, line by line ───────────
        #   Receivables          = DSO / 365 x revenue
        #   Inventory            = DIO / 365 x cost of revenue
        #   Payables             = DPO / 365 x cost of revenue
        #   Other operating CA   grows with revenue
        #   Other operating CL   grows with operating expenses
        #   Cash, other bank balances, current investments: NOT working
        #     capital. They are valued once, at the balance-sheet date, in the
        #     equity bridge. Projecting cash (opening + net cash flow) would
        #     need financing assumptions (dividends, borrowing) and cannot
        #     change an unlevered FCFF value.
        #   CPLTD: debt, not working capital. Repayments are financing flows
        #     and do not touch FCFF; total debt (CPLTD included) is deducted
        #     in the bridge.
        # The opening balance is the ACTUAL latest balance sheet split into
        # the same lines, so Year 1 compares like with like.
        base_rev0  = revenue_series[0]
        base_opex0 = opex_series[0] if opex_series and opex_series[0] else None
        # Pro-forma factor (_pf_k, _acq_info): set before the revenue path
        _cogs_share = (cogs_series[0] / base_opex0) if (_has_cogs and base_opex0) else None
        cost_base_label = ("cost of revenue" if _cogs_share
                           else "total operating expenses (no cost-of-revenue line)")

        def _cost_for(opex_t):
            return opex_t * _cogs_share if _cogs_share else opex_t

        _base_cost = _cost_for(base_opex0) if base_opex0 else None
        dso_days = (target_dso if target_dso is not None
                    else (ar_series[0] / (base_rev0 * _pf_k) * 365 if base_rev0 else 0.0))
        dio_days = (target_dio if target_dio is not None
                    else (inv_series[0] / (_base_cost * _pf_k) * 365 if _base_cost else 0.0))
        dpo_days = (target_dpo if target_dpo is not None
                    else (ap_series[0] / (_base_cost * _pf_k) * 365 if _base_cost else 0.0))

        # Cash-like items missing from the balance sheet: the store does not
        # yet hold other bank balances or current investments for every
        # company. If the company's total cash figure is clearly larger than
        # balance-sheet cash, the difference is cash-like money sitting inside
        # current assets. It is taken out of working capital and added to the
        # bridge, the same treatment as rule 2, and flagged.
        _info_cash = total_cash
        _inferred_cashlike = 0.0
        _oca_before = (ca_series[0] - cash_series[0] - cashlike_series[0] - ar_series[0]
                       - inv_series[0] - loans_series[0] - cta_series[0])
        if (cashlike_series[0] == 0 and _info_cash
                and _info_cash > cash_series[0] * 1.10 and _oca_before > 0):
            _inferred_cashlike = min(_info_cash - cash_series[0], _oca_before)
            _dq_warnings.append(
                f"Other bank balances and current investments are not in the "
                f"stored balance sheet. Total cash per company data "
                f"({_info_cash:,.0f}) exceeds balance-sheet cash "
                f"({cash_series[0]:,.0f}), so the difference "
                f"({_inferred_cashlike:,.0f}) is treated as cash-like: out of "
                f"working capital, into the bridge. Re-ingest to use the "
                f"reported lines.")

        base_oca_other = _oca_before - _inferred_cashlike
        base_ocl_other = cl_series[0] - cpltd_series[0] - ap_series[0] - ctl_series[0]

        def _nwc_parts(rev_t, opex_t):
            cost_t = _cost_for(opex_t) if opex_t else rev_t
            ar_t   = dso_days / 365 * rev_t
            inv_t  = dio_days / 365 * cost_t
            ap_t   = dpo_days / 365 * cost_t
            oca_t  = base_oca_other * (rev_t / (base_rev0 * _pf_k))
            ocl_t  = (base_ocl_other * (opex_t / (base_opex0 * _pf_k)) if base_opex0
                      else base_ocl_other * (rev_t / (base_rev0 * _pf_k)))
            parts = {"receivables": ar_t, "inventory": inv_t, "payables": ap_t,
                     "other_operating_ca": oca_t, "other_operating_cl": ocl_t}
            return parts, ar_t + inv_t + oca_t - ap_t - ocl_t

        wc_method = "drivers: DSO, DIO, DPO; other operating items with revenue / opex"

        # Asset intensity: net PP&E per unit of revenue, from this company's
        # own history. Median, so one heavy-capex year does not set the norm.
        _ai = []
        for _i in range(min(len(net_ppe_series), len(revenue_series))):
            _p, _r = net_ppe_series[_i], revenue_series[_i]
            if _p and _r and _r > 0:
                _ratio = _p / _r
                if 0.01 <= _ratio <= 10:
                    _ai.append(_ratio)
        _ai.sort()
        asset_intensity = _ai[len(_ai) // 2] if _ai else None

        # ── Capex: maintenance + growth (default, decided Dec 2026) ─────────
        #   maintenance capex = depreciation (replaces what is used up)
        #   growth capex      = change in revenue / Year 0 asset turnover
        #   closing fixed assets = opening + capex - depreciation
        # Fixed assets therefore grow with revenue from TODAY's asset base.
        # (PP&E used to be reset to revenue x the MEDIAN historical intensity,
        # which moved the asset base to an old level in Year 1: for Bajaj it
        # cut PP&E from 78bn to 56bn and held capex at depreciation.)
        _turnover0 = (base_rev * _pf_k / base_net_ppe) if base_net_ppe and base_net_ppe > 0 else None
        _cx_pcts = [capex_series[i] / revenue_series[i]
                    for i in range(min(len(capex_series), 5))
                    if capex_series[i] is not None and revenue_series[i]
                    and str(capex_basis_series[i] or "").startswith("reported")]
        _hist_capex_pct = sum(_cx_pcts) / len(_cx_pcts) if _cx_pcts else None
        _capex_method_note = None
        if capex_method == "pct_revenue" and _hist_capex_pct is None:
            capex_method = "maintenance_growth"
            _capex_method_note = ("pct_revenue needs reported capex history; "
                                  "maintenance + growth used instead")

        def _capex_parts(rev_t, rev_prev, depr_t):
            """(maintenance, growth) capex for one projected year."""
            if capex_method == "pct_revenue":
                return depr_t, _hist_capex_pct * rev_t - depr_t
            growth = (rev_t - rev_prev) / _turnover0 if _turnover0 else 0.0
            return depr_t, growth

        # ── Capex on PRODUCING assets (decided with Yllod, 26 Dec 2026) ─────
        # A. CWIP is spent money on plant not yet producing. It is moved into
        #    producing assets in equal parts over Years 1 and 2 (filings give
        #    no commissioning dates), and new growth capex is charged only for
        #    revenue that needs more producing assets than exist plus the CWIP
        #    being commissioned: spare capacity is used first. (CWIP is cost
        #    to date, not the full project cost.)
        # B. Asset turnover (revenue / producing assets) fades from Year 0 to
        #    the company's own historical median over the explicit years, so a
        #    build-out or acquisition year does not set capital intensity for
        #    ever. Depreciation is charged on producing assets.
        # With no CWIP and turnover equal to its history, capex is exactly the
        # old maintenance + change in revenue / Year 0 turnover.
        _cwip0 = (cwip_series[0] or 0.0) if cwip_series else 0.0
        _P0 = (base_net_ppe or 0.0) - _cwip0
        _use_prod = bool(base_rev and base_rev > 0 and _P0 > 0)
        _T0p = _Th = None
        _turn_path, _commission, _prod_list = [], [], []
        _cwip_rem = _cwip0
        _turn_hist = []
        if _use_prod:
            _T0p = base_rev * _pf_k / _P0
            for _i in range(min(len(net_ppe_series), len(revenue_series), len(cwip_series))):
                _p = (net_ppe_series[_i] or 0.0) - (cwip_series[_i] or 0.0)
                _r = revenue_series[_i] * (_pf_k if _i == 0 else 1.0) if revenue_series[_i] else revenue_series[_i]
                if _p > 0 and _r and _r > 0 and 0.1 <= _r / _p <= 100:
                    _turn_hist.append(_r / _p)
            _th = sorted(_turn_hist)
            if len(_th) >= 2:
                _m = len(_th) // 2
                _Th = _th[_m] if len(_th) % 2 else (_th[_m - 1] + _th[_m]) / 2
            else:
                _Th = _T0p
            _n = projection_years
            _turn_path = [_T0p + (_Th - _T0p) * (k + 1) / _n for k in range(_n)]
            if _cwip0 > 0:
                _commission = ([_cwip0 / 2, _cwip0 / 2] + [0.0] * (_n - 2)) if _n >= 2 else [_cwip0]
            else:
                _commission = [0.0] * _n

        # ── Net current tax: payable minus receivable, a separate FCFF line ──
        # Held at the Year 0 ratio to operating tax, so it grows with tax.
        _nct0 = ctl_series[0] - cta_series[0]
        _optax0 = (base_rev - base_opex) * avg_tax_rate
        _nct_ratio = (_nct0 / _optax0) if _optax0 and _optax0 > 0 else 0.0
        _prev_nct = _nct0

        # Opening working capital: actual, same lines as the projection
        prev_wc          = wc_series[0] - _inferred_cashlike
        opening_wc_used  = prev_wc
        proj_depr_used   = []

        for year in range(projection_years):
            idx = year  # 0-indexed

            proj_ca      = proj_ca_list[idx]
            proj_cl      = proj_cl_list[idx]
            proj_csh     = proj_cash_list[idx]
            proj_cpltd   = proj_cpltd_list[idx]
            proj_net_ppe = proj_net_ppe_list[idx]
            # Depreciation is charged against the asset base that exists at
            # the START of the year, which is the standard schedule:
            #   Ending PP&E = Beginning PP&E + CapEx - Depreciation
            # Projecting it with its own independent growth rate let it drift
            # away from the PP&E it is supposed to be depreciating.
            _begin_ppe = proj_net_ppe_list[idx - 1] if idx > 0 else base_net_ppe
            _begin_prod = (_prod_list[idx - 1] if idx > 0 else _P0) if _use_prod else None
            if _use_prod and _depr_rate_prod and _begin_prod and _begin_prod > 0:
                proj_depr = _depr_rate_prod * _begin_prod
            elif _depr_rate_on_ppe and _begin_ppe:
                proj_depr = _depr_rate_on_ppe * _begin_ppe
            else:
                proj_depr = proj_depr_list[idx]
            proj_rev     = proj_rev_list[idx]
            proj_opex    = proj_opex_list[idx]

            # Working capital from its drivers
            _wcp, proj_wc = _nwc_parts(proj_rev, proj_opex)

            # ΔNWC = WC(this year) - WC(prior year)
            proj_delta_nwc = proj_wc - prev_wc
            prev_wc        = proj_wc

            # CapEx = Net Fixed Assets(this year) - Net Fixed Assets(prior year)
            #         + Depreciation(this year)
            #
            # The identity is right; the INPUT was wrong. Net PP&E used to be
            # projected with its own independent growth rate, so a company in
            # a build-out phase (VBL, DOMS) had that phase extrapolated for
            # ever: PP&E compounded faster than revenue, capex followed it,
            # and free cash flow was negative in every year by construction.
            #
            # PP&E is now tied to revenue through ASSET INTENSITY (PP&E per
            # rupee of revenue), held at the company's own historical level.
            # Because revenue growth fades, PP&E growth fades with it, and
            # capex falls toward maintenance level naturally rather than
            # assuming perpetual construction.
            # The standard derivation. Deliberately NOT normalised against a
            # historical capex/revenue ratio: smoothing would hide genuine
            # capital intensity, and for a company in a heavy investment cycle
            # the honest output is a warning (see the all-negative-FCFF guard),
            # not a comfortable number.
            prior_net_ppe = proj_net_ppe_list[idx - 1] if idx > 0 else base_net_ppe
            prior_rev     = proj_rev_list[idx - 1] if idx > 0 else base_rev * _pf_k
            _C_t = _T_t = _target_t = None
            if _use_prod:
                _C_t = _commission[idx]
                _T_t = _turn_path[idx]
                _P_prev = _prod_list[idx - 1] if idx > 0 else _P0
                if capex_method == "pct_revenue":
                    _cx_maint, _cx_growth = _capex_parts(proj_rev, prior_rev, proj_depr)
                else:
                    if _cp and _cp.get("utilisation"):
                        # Cost-plus: today's producing assets carry volume up
                        # to the utilisation cap; plant grows with volume beyond it.
                        _headroom = _cp["utilisation_cap"] / _cp["utilisation"]
                        _target_t = _P0 * max(1.0, _vol_idx[idx] / _headroom)
                    elif _cp:
                        _target_t = _P0 * _vol_idx[idx]
                    else:
                        _target_t = proj_rev / _T_t
                    # Growth capex only for producing assets the revenue needs
                    # beyond today's plus the CWIP commissioned this year. When
                    # revenue FALLS the asset base still runs down as before
                    # (cost-plus: only when VOLUME falls).
                    _need = _target_t - _P_prev - _C_t
                    if _cp:
                        _vprev = _vol_idx[idx - 1] if idx > 0 else 1.0
                        _floor = min(0.0, _P0 * (_vol_idx[idx] - _vprev))
                    else:
                        _floor = min(0.0, (proj_rev - prior_rev) / _T_t)
                    _cx_maint, _cx_growth = proj_depr, max(_need, _floor)
                proj_capex = max(_cx_maint + _cx_growth, 0.0)
                _P_t = _P_prev + _C_t + proj_capex - proj_depr
                _prod_list.append(_P_t)
                _cwip_rem = max(_cwip_rem - _C_t, 0.0)
                proj_net_ppe = _P_t + _cwip_rem
            else:
                _cx_maint, _cx_growth = _capex_parts(proj_rev, prior_rev, proj_depr)
                # Capex cannot be negative: a shrinking business spends less than
                # depreciation and its asset base runs down.
                proj_capex   = max(_cx_maint + _cx_growth, 0.0)
                proj_net_ppe = prior_net_ppe + proj_capex - proj_depr
            proj_net_ppe_list[idx] = proj_net_ppe

            proj_nop    = proj_rev - proj_opex
            proj_nop_at = proj_nop * (1 - avg_tax_rate)
            _nct_t    = _nct_ratio * proj_nop * avg_tax_rate
            _d_nct    = _nct_t - _prev_nct
            _prev_nct = _nct_t
            # Non-cash depreciation added back; change in net current tax added
            proj_fcff   = proj_nop_at + proj_depr - proj_delta_nwc - proj_capex + _d_nct
            proj_depr_used.append(proj_depr)

            pv = proj_fcff / ((1 + wacc) ** (year + 1))

            projection_table.append({
                "year":               f"Year {year + 1}",
                "revenue":            round(proj_rev,         2),
                "operating_expenses": round(-proj_opex,        2),
                "nop":                round(proj_nop,         2),
                "tax_rate":           round(avg_tax_rate,     4),
                "nop_after_tax":      round(proj_nop_at,      2),
                "depreciation_addback": round(proj_depr,       2),
                "delta_nwc":          round(-proj_delta_nwc,   2),
                "capex":              round(-proj_capex,        2),
                "capex_maintenance":  round(_cx_maint, 2),
                "capex_growth":       round(proj_capex - _cx_maint, 2),
                "capex_cross_check_pct_revenue": (round(_hist_capex_pct * proj_rev, 2)
                                                  if _hist_capex_pct else None),
                "net_current_tax_change": round(_d_nct, 2),
                "fcff":               round(proj_fcff,         2),
                "pv_fcff":            round(pv,                2),
                # Projected working-capital lines. Cash and CPLTD are not
                # projected: they are not working capital (see above).
                "bs_ca":              round(_wcp["receivables"] + _wcp["inventory"]
                                            + _wcp["other_operating_ca"], 2),
                "bs_cl":              round(_wcp["payables"] + _wcp["other_operating_cl"], 2),
                "bs_cash":            None,
                "bs_cpltd":           None,
                "bs_receivables":     round(_wcp["receivables"], 2),
                "bs_inventory":       round(_wcp["inventory"], 2),
                "bs_payables":        round(_wcp["payables"], 2),
                "bs_other_operating_ca": round(_wcp["other_operating_ca"], 2),
                "bs_other_operating_cl": round(_wcp["other_operating_cl"], 2),
                "bs_net_ppe":         round(proj_net_ppe,      2),
                "bs_depreciation":    round(proj_depr,         2),
                "bs_wc":              round(proj_wc,           2),
            })

            if _use_prod:
                projection_table[-1].update({
                    "bs_cwip": round(_cwip_rem, 2),
                    "bs_producing_assets": round(_prod_list[-1], 2),
                    "cwip_commissioned": round(_C_t, 2),
                    "asset_turnover_used": round(_T_t, 4),
                    "producing_assets_needed": (round(_target_t, 2)
                                                if _target_t is not None else None),
                })
            pv_fcffs.append(round(pv, 2))

        total_pv_fcff = sum(pv_fcffs)

        # ── Terminal Year ─────────────────────────────────────────────────────────
        # Everything rolls forward one more year with the same formulas.
        # (Terminal growth was capped against the risk-free rate at the top.)
        term_rev = proj_rev_list[-1] * (1 + terminal_growth_rate)
        if _cp:
            term_opex = term_rev - ((margin_path[-1] if margin_path else margin_used)
                                    * base_rev * _vol_idx[-1] * (1 + terminal_growth_rate))
        elif variable_rate is not None:
            # Same cost model as the projection years (it used a flat margin
            # here even when the projection used fixed + variable costs)
            term_opex = (fixed_cost * ((1 + terminal_growth_rate) ** (projection_years + 1))
                         + variable_rate * term_rev)
        else:
            term_opex = term_rev * (1 - (margin_path[-1] if margin_path else margin_used))

        # Working capital from the same drivers
        _twcp, term_wc = _nwc_parts(term_rev, term_opex)
        term_delta_nwc = term_wc - prev_wc   # prev_wc = WC at end of last projected year

        # PP&E roll-forward extended one year: terminal depreciation is
        # rate x OPENING fixed assets (= closing Year N), the same formula as
        # every projected year. It used to be a rolling average of a
        # separately compounded depreciation series.
        _term_open_ppe = proj_net_ppe_list[-1]
        _term_open_prod = (_prod_list[-1] if (_use_prod and _prod_list) else None)
        if _use_prod and _depr_rate_prod and _term_open_prod and _term_open_prod > 0:
            term_depr = _depr_rate_prod * _term_open_prod
        elif _depr_rate_on_ppe and _term_open_ppe:
            term_depr = _depr_rate_on_ppe * _term_open_ppe
        else:
            term_depr = (proj_depr_used[-1] if proj_depr_used else 0.0) * (1 + terminal_growth_rate)

        term_nop    = term_rev - term_opex
        term_nop_at = term_nop * (1 - avg_tax_rate)
        _term_d_nct = _nct_ratio * term_nop * avg_tax_rate - _prev_nct

        # ── Terminal reinvestment = g / return on new capital (26 Dec 2026) ──
        # Replaces "depreciation + g x opening fixed assets", which carried a
        # build-out year's capital intensity into perpetuity.
        # Return on NEW capital = WACC (growth adds no value) unless the ROIC
        # moat test passes: ROIC above WACC in every historical year (at least
        # 3 years) and a median at least WACC + 5 points. Then it fades
        # linearly from the historical median to WACC over 10 years, after
        # which the perpetuity runs at ROIC = WACC (value = NOPAT / WACC).
        # ROIC = NOPAT / operating invested capital (30 Dec 2026, Yllod):
        # fixed assets + working capital, with CWIP left out (plant not yet
        # earning) EXCEPT the part of it that is provably over 2 years old,
        # which stays in (stalled or bloated capex is not let off). When the
        # age cannot be shown (capex missing), all CWIP stays in. The strict
        # ROIC (all CWIP in) is shown alongside. Brands and goodwill are not
        # in either.
        _MOAT_FADE_YEARS = 10

        def _median(vals):
            v = sorted(vals)
            if not v:
                return None
            m = len(v) // 2
            return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2

        _roic_rows = []
        for _r in historical_table:
            _nop_h, _ppe_h, _wc_h = (_r.get("nop_after_tax"), _r.get("bs_net_ppe"), _r.get("bs_wc"))
            if _nop_h is None or _ppe_h is None or _wc_h is None:
                continue
            _ic_h = _ic_operating(_r)
            _ic_s = _ppe_h + _wc_h
            _roic_rows.append({"year": _r.get("year"),
                               "roic": (_nop_h / _ic_h) if _ic_h > 0 else None,
                               "roic_strict": (_nop_h / _ic_s) if _ic_s > 0 else None,
                               "cwip_left_out": round((_ppe_h + _wc_h) - _ic_h, 2),
                               "cwip_kept_over_2y": round(_ic_h - (_ppe_h - (_r.get("bs_cwip") or 0.0) + _wc_h), 2),
                               "nopat": _nop_h, "invested_capital": _ic_h,
                               "above_wacc": (_nop_h / _ic_h > wacc) if _ic_h > 0 else (_nop_h > 0)})
        _roic_hist_med = _median([x["roic"] for x in _roic_rows if x["roic"] is not None])
        _roic_hist_med_strict = _median([x["roic_strict"] for x in _roic_rows
                                         if x["roic_strict"] is not None])
        _moat = (len(_roic_rows) >= 3 and all(x["above_wacc"] for x in _roic_rows)
                 and _roic_hist_med is not None and _roic_hist_med >= wacc + 0.05)

        def _ronic_k(k):
            """Return on new capital in post-forecast year k (1 = terminal year)."""
            if not _moat:
                return wacc
            return _roic_hist_med + (wacc - _roic_hist_med) * min(k, _MOAT_FADE_YEARS) / _MOAT_FADE_YEARS

        _ronic_1 = _ronic_k(1)
        _ronic_override = None
        _tr = (str(terminal_ronic).strip().lower() if terminal_ronic is not None else "rule")
        if _tr not in ("", "rule", "none"):
            if _tr == "hist":
                _ronic_override = max(_roic_hist_med if _roic_hist_med is not None else wacc, wacc)
            elif _tr == "wacc":
                _ronic_override = wacc
            else:
                try:
                    _ronic_override = float(_tr)
                except ValueError:
                    _ronic_override = None
        if _ronic_override is not None:
            _ronic_1 = max(_ronic_override, terminal_growth_rate + 0.01)
        term_reinvestment = (terminal_growth_rate / _ronic_1) * max(term_nop_at, 0.0)
        # Net reinvestment = (capex - depreciation) + change in working capital
        term_capex   = max(term_depr + term_reinvestment - term_delta_nwc, 0.0)
        term_net_ppe = _term_open_ppe + term_capex - term_depr
        # Non-cash depreciation added back; change in net current tax added
        term_fcff   = term_nop_at + term_depr - term_delta_nwc - term_capex + _term_d_nct

        terminal_year = {
            "year":               f"Year {projection_years + 1} (Terminal)",
            "revenue":            round(term_rev,         2),
            "operating_expenses": round(-term_opex,        2),
            "nop":                round(term_nop,         2),
            "tax_rate":           round(avg_tax_rate,     4),
            "nop_after_tax":      round(term_nop_at,      2),
            "depreciation_addback": round(term_depr,       2),
            "delta_nwc":          round(-term_delta_nwc,   2),
            "capex":              round(-term_capex,        2),
            "net_current_tax_change": round(_term_d_nct, 2),
            "fcff":               round(term_fcff,         2),
            "bs_ca":              round(_twcp["receivables"] + _twcp["inventory"]
                                        + _twcp["other_operating_ca"], 2),
            "bs_cl":              round(_twcp["payables"] + _twcp["other_operating_cl"], 2),
            "bs_cash":            None,
            "bs_cpltd":           None,
            "bs_receivables":     round(_twcp["receivables"], 2),
            "bs_inventory":       round(_twcp["inventory"], 2),
            "bs_payables":        round(_twcp["payables"], 2),
            "bs_other_operating_ca": round(_twcp["other_operating_ca"], 2),
            "bs_other_operating_cl": round(_twcp["other_operating_cl"], 2),
            "bs_net_ppe":         round(term_net_ppe,      2),
            "bs_depreciation":    round(term_depr,         2),
            "bs_wc":              round(term_wc,           2),
        }

        # Terminal Value = FCFF_terminal / (WACC - g)
        # Gordon growth is only valid for positive terminal cash flow -
        # a negative TV would dominate EV with economically meaningless numbers
        reliability_warning = None
        _fade_path = []
        if term_fcff > 0:
            if _moat and _ronic_override is None:
                _g = terminal_growth_rate
                terminal_value = 0.0
                for _k in range(1, _MOAT_FADE_YEARS + 1):
                    if _k == 1:
                        _f = term_fcff
                    else:
                        _nop_k = term_nop_at * (1 + _g) ** (_k - 1)
                        _f = (_nop_k * (1 - _g / _ronic_k(_k))
                              + _term_d_nct * (1 + _g) ** (_k - 1))
                    _fade_path.append({"year": projection_years + _k,
                                       "return_on_new_capital": round(_ronic_k(_k), 4),
                                       "fcff": round(_f, 2)})
                    terminal_value += _f / ((1 + wacc) ** _k)
                _nop_after = term_nop_at * (1 + _g) ** _MOAT_FADE_YEARS
                _f_after = (_nop_after * (1 - _g / wacc)
                            + _term_d_nct * (1 + _g) ** _MOAT_FADE_YEARS)
                terminal_value += (_f_after / (wacc - _g)) / ((1 + wacc) ** _MOAT_FADE_YEARS)
            else:
                terminal_value    = term_fcff / (wacc - terminal_growth_rate)
            pv_terminal_value = terminal_value / ((1 + wacc) ** projection_years)
        else:
            terminal_value    = 0.0
            pv_terminal_value = 0.0
            reliability_warning = ("Projected terminal cash flow is negative - "
                                   "terminal value excluded; DCF output is not "
                                   "meaningful for this profile.")

        # ── Enterprise & Equity Value ─────────────────────────────────────────
        enterprise_value = total_pv_fcff + pv_terminal_value

        # ── Interim balance sheet (Yllod, 1-2 Jan 2027) ──────────────────────
        # The annual balance sheet can be most of a year old (31 Mar for an
        # Indian company valued in January). When the store holds the
        # company's interim balance sheet (30 Sep), the company is valued AT
        # that date: the equity bridge and the share count come from it, only
        # the part of Year 1 after it is counted (the rest has already
        # happened and sits in that balance sheet), and the cash flows are
        # discounted from it. Value at the interim date:
        #   (EV at year end - s x PV of Year 1) x (1 + WACC)^s,
        #   s = months elapsed / 12
        # which counts (1 - s) of Year 1 at (1 - s) years, Year k at k - s.
        _itm, _itm_why = (None, None)
        _itm_info = {"used": False}
        if interim_balance:
            _itm, _itm_why = _interim_record(raw_ticker, market, info, _base_fy)
        _itm_lines = (_itm or {}).get("lines") or {}
        if _itm is not None:
            _need = [k for k in ("cash", "total_debt", "total_equity") if _itm_lines.get(k) is None]
            _eq_a = None
            _eq_r = find_row(balance_df, "total equity") or find_row(balance_df, "stockholders equity")
            _bc0 = _bal_col_for(0)
            if _eq_r and _bc0 is not None:
                _eq_a = safe_float(balance_df, _eq_r, _bc0)
            _eq_h = _itm_lines.get("total_equity_incl_nci") or _itm_lines.get("total_equity")
            if _need:
                _itm_why = f"interim balance sheet lacks {', '.join(_need)}"
                _itm = None
            elif _eq_a and _eq_h and not 0.5 <= _eq_h / _eq_a <= 2.0:
                _itm_why = (f"interim equity {_eq_h:,.0f} is {_eq_h / _eq_a:.2f}x the annual "
                            f"{_eq_a:,.0f}: possible misread, annual balance sheet kept")
                _itm = None
        if _itm is not None:
            _s_el = _itm["months"] / 12.0
            _pv1 = pv_fcffs[0] if pv_fcffs else 0.0

            def _roll(_ev):
                return (_ev - _s_el * _pv1) * ((1 + wacc) ** _s_el)
            _itm_info = {"used": True, "period_end": str(_itm["period_end"]),
                         "months_after_year_end": _itm["months"], "basis": _itm["basis"],
                         "year_1_counted": round(1 - _s_el, 4),
                         "enterprise_value_at_year_end": round(enterprise_value, 2),
                         "source": _itm.get("source_url")}
        else:
            def _roll(_ev):
                return _ev
            if interim_balance and _itm_why:
                _itm_info["why_not_used"] = _itm_why
            elif not interim_balance:
                _itm_info["why_not_used"] = "interim_balance=false"
        enterprise_value_valued = _roll(enterprise_value)

        investments_row   = (find_row(balance_df, "long term investments")
                             or find_row(balance_df, "investments"))
        minority_row      = (find_row(balance_df, "minority interest")
                             or find_row(balance_df, "noncontrolling interest"))
        investments_raw   = safe_float(balance_df, investments_row, 0) or 0.0
        minority_interest = safe_float(balance_df, minority_row,    0) or 0.0

        # Cash in the bridge = exactly what was taken out of working capital:
        # cash + other bank balances + current investments at the latest
        # balance-sheet date (plus any inferred cash-like amount, flagged
        # above). The company-level total cash figure is used only when the
        # balance sheet has no cash line.
        _obb0 = obb_series[0] if obb_series else 0.0
        _obb_in_bridge = 0.0 if exclude_bank_balances else _obb0
        if cash_row is not None and any(cash_series):
            total_cash = (cash_series[0] + cashlike_series[0] - (_obb0 - _obb_in_bridge)
                          + _inferred_cashlike)
            cash_basis = ("balance sheet: cash + current investments"
                          + (" + other bank balances" if not exclude_bank_balances
                             else " (other bank balances left out: exclude_bank_balances=true)")
                          + (" + inferred cash-like amount" if _inferred_cashlike else ""))
        else:
            cash_basis = "company total cash (no balance-sheet cash line)"
        if _itm is not None:
            _L = _itm_lines
            total_cash = ((_L.get("cash") or 0.0) + (_L.get("current_investments") or 0.0)
                          + (0.0 if exclude_bank_balances else (_L.get("other_bank_balances") or 0.0)))
            cash_basis = (f"interim balance sheet {_itm['period_end']}: cash + current investments"
                          + (" + other bank balances" if not exclude_bank_balances else ""))
            investments_raw = _L.get("long_term_investments") or 0.0

        # Avoid double-counting: only add investments if different from total_cash
        # yfinance sometimes returns same value for both
        investments = 0.0 if abs(investments_raw - total_cash) < 1e6 else investments_raw
        # Investments accounted for using the equity method (31 Dec 2026):
        # associates and joint ventures in consolidated statements, and
        # subsidiaries at cost in standalone ones (Grasim: UltraTech, Aditya
        # Birla Capital). Their profits sit below operating profit, so they
        # are not in the free cash flows; their carrying value is added here.
        # Stored from pipeline 2026-12-31a on; 0 for rows ingested earlier.
        _eqm_row = find_row(balance_df, "equity accounted holdings")
        _eqm0 = safe_float(balance_df, _eqm_row, 0) or 0.0
        if _itm is not None:
            _eqm0 = _itm_lines.get("equity_method_investments") or 0.0

        # Minority interest: the filed figure, no cap. (The cap at 20% of EV
        # hid wrong data instead of fixing it; the pipeline now stores the
        # balance-sheet NonControllingInterest tag.) A minority interest at or
        # above total equity is impossible and is reported as a data error.
        minority_interest = abs(minority_interest)
        _bcol0 = _bal_col_for(0)
        _eq_total0 = (safe_float(balance_df, eqt_row, _bcol0)
                      if (eqt_row and _bcol0 is not None) else None)
        # Owners' equity at or below zero (accumulated losses: IDEA, GMR
        # Airports, IndiGo FY2023) makes minority interest >= total equity
        # real, not an error; the India pipeline has treated it so since 28 Dec
        # and this gate now agrees (31 Dec 2026). It is a data error only when
        # owners' equity is positive or missing (BAJAJHFL, where the minority
        # line repeated total equity).
        _own_row0 = find_row_x(balance_df, ("Total Stockholders Equity",))
        _own_eq0 = (safe_float(balance_df, _own_row0, _bcol0)
                    if (_own_row0 is not None and _bcol0 is not None) else None)
        _mi_consistent_neg = (_own_eq0 is not None and _own_eq0 <= 0 and _eq_total0 is not None
                              and abs((_own_eq0 + minority_interest) - _eq_total0)
                              <= 0.01 * max(abs(_eq_total0), 1))
        if (_eq_total0 is not None and minority_interest and minority_interest >= _eq_total0
                and not _mi_consistent_neg):
            _data_errors.append(f"Minority interest ({minority_interest:,.0f}) is not below "
                                f"total equity ({_eq_total0:,.0f}).")
        # Listed subsidiaries' minority holders at market value (decided with
        # Yllod, 30 Dec 2026): the consolidated cash flows include 100% of
        # each subsidiary, so its outside holders' claim is taken off at what
        # it is worth, not at book. Groups in holdings.csv only; never on a
        # standalone run (the sum of the parts' parent valuation).
        if _itm is not None:
            # the gate above checked the annual figures; the bridge takes the
            # interim date's (no tag in the filing = no minority holders)
            minority_interest = abs(_itm_lines.get("minority_interest") or 0.0)
        minority_interest_book = minority_interest
        _mi_listed = None
        _mi_basis = "filed (book value)"
        if not str(info.get("_data_source") or "").lower().startswith("standalone"):
            try:
                _mi_listed = _listed_minority(ticker, market)
            except Exception as _e:
                _dq_warnings.append(f"Listed subsidiaries' minority holders could not be "
                                    f"valued at market ({str(_e)[:100]}); filed figure used.")
        if _mi_listed and _mi_listed["subs"]:
            _mi_other = minority_interest_book - _mi_listed["book_part"]
            if _mi_other < 0:
                _dq_warnings.append(
                    f"Filed minority interest ({minority_interest_book:,.0f}) is below the listed "
                    f"subsidiaries' minority share of their own book equity "
                    f"({_mi_listed['book_part']:,.0f}); the rest of the minority interest is "
                    f"taken as 0. Check the filing or the stakes in holdings.csv.")
                _mi_other = 0.0
            minority_interest = _mi_other + _mi_listed["market_part"]
            _mi_basis = ("listed subsidiaries at market value ((1 - group stake) x market cap), "
                         "the rest of the filed figure at book")
        if _mi_listed and _mi_listed["skipped"]:
            _dq_warnings.append("Minority interest left at book for: "
                                + "; ".join(_mi_listed["skipped"]))
        # Current loans given: a financial asset, added in the bridge
        _loans0 = loans_series[0] if loans_series else 0.0
        if _itm is not None:
            _loans0 = _itm_lines.get("loans_current") or 0.0
        if _loans0 and ca_series[0] and _loans0 > 0.10 * ca_series[0]:
            _dq_warnings.append(
                f"Current loans given ({_loans0:,.0f}) are over 10% of current assets and "
                f"are added in the bridge as a financial asset. Leave them out if "
                f"recovery is doubtful.")
        # Non-current trade payables: long-dated supplier credit, debt-like
        _ntp0 = ((safe_float(balance_df, ntp_row, _bcol0) or 0.0)
                 if (ntp_row and _bcol0 is not None) else 0.0)
        if _itm is not None:
            _ntp0 = _itm_lines.get("trade_payables_noncurrent") or 0.0
        _debt_bridge = total_debt
        if _itm is not None:
            _debt_bridge = _itm_lines.get("total_debt") or 0.0
            _itm_info["bridge"] = {k: round(v, 2) for k, v in (
                ("cash", total_cash), ("total_debt", _debt_bridge),
                ("minority_interest_book", minority_interest_book),
                ("long_term_investments", investments), ("equity_method", _eqm0),
                ("loans_current", _loans0), ("noncurrent_trade_payables", _ntp0))}
            _itm_info["annual_total_debt"] = round(total_debt or 0.0, 2)
        if _ntp0 and enterprise_value and _ntp0 > 0.05 * abs(enterprise_value):
            _dq_warnings.append(
                f"Non-current trade payables ({_ntp0:,.0f}) are over 5% of enterprise "
                f"value and are deducted as debt-like. Check the filing: in a group with "
                f"a financial-services arm this line may not be supplier credit.")

        if (_lease_liab and enterprise_value and _lease_liab > 0.10 * abs(enterprise_value)
                and _lease.get("basis") == "estimated"):
            _dq_warnings.append(
                f"Estimated lease liabilities ({_lease_liab:,.0f}) are over 10% of enterprise "
                f"value and are deducted as debt. They are estimated from finance costs and "
                f"lease payments; documented figures in lease_inputs.csv would replace the estimate.")
        equity_value_dcf = (
            enterprise_value_valued
            + total_cash
            + _loans0
            + investments
            + _eqm0
            - _debt_bridge
            - _lease_liab
            - _ntp0
            - minority_interest
        )

        # Share count at the interim date, when the pipeline found it
        # consistent with Yahoo's or the annual count (else it stores none)
        if _itm is not None:
            _sh_i = _itm.get("shares")
            _itm_info["annual_shares"] = shares_outstanding
            if _sh_i and _sh_i > 0:
                # splits and bonuses with an ex-date after the interim date
                # (Bosch: x20 ex 23 Dec 2026 after a 30 Sep count)
                _f_i, _ev_i = _splits_since(raw_ticker, market, _itm.get("period_end"))
                shares_outstanding = float(_sh_i) * _f_i
                _itm_info["shares"] = shares_outstanding
                if _ev_i:
                    _itm_info["shares_filed"] = float(_sh_i)
                    _itm_info["splits_after_interim"] = _ev_i
            else:
                _itm_info["shares"] = None
                _itm_info["shares_note"] = "no checked share count in the interim filing; annual count kept"
            _itm_info["enterprise_value_at_interim_date"] = round(enterprise_value_valued, 2)

        # ── Intrinsic Value ───────────────────────────────────────────────────
        intrinsic_value_per_share = equity_value_dcf / shares_outstanding

        # ── Terminal sensitivity: terminal growth x return on new capital ────
        # Explicit years held as computed; each cell re-solves the terminal
        # value with one stage (no fade): FCFF = NOPAT x (1 - g / RONIC).
        _bridge_net = equity_value_dcf - enterprise_value_valued
        _g0 = terminal_growth_rate
        _cols = [("WACC", wacc), ("WACC + 2.5 pts", wacc + 0.025),
                 ("WACC + 5 pts", wacc + 0.05), ("WACC + 10 pts", wacc + 0.10)]
        _grid_rows = []
        for _dg in (-0.01, -0.005, 0.0, 0.005, 0.01):
            _gg = _g0 + _dg
            _cells = {}
            for _lbl, _ron in _cols:
                if _gg >= wacc - 0.01 or _ron <= 0:
                    _cells[_lbl] = None
                    continue
                _nop_g = term_nop_at * (1 + _gg) / (1 + _g0)
                _dn_g = _term_d_nct * (1 + _gg) / (1 + _g0)
                _f_g = _nop_g * (1 - _gg / _ron) + _dn_g
                _tv_g = _f_g / (wacc - _gg) if _f_g > 0 else 0.0
                _ev_g = _roll(total_pv_fcff + _tv_g / ((1 + wacc) ** projection_years))
                _cells[_lbl] = round((_ev_g + _bridge_net) / shares_outstanding, 2)
            _grid_rows.append({"terminal_growth": round(_gg, 4), "value_per_share": _cells})
        terminal_sensitivity = {
            "rows": _grid_rows,
            "columns": [c[0] for c in _cols],
            "note": ("value per share; explicit years held as computed; one-stage terminal "
                     "value FCFF = NOPAT x (1 - g / return on new capital) / (WACC - g); "
                     "blank where g is within 1 point of WACC"),
        }
        intrinsic_value_with_mos  = intrinsic_value_per_share * (1 - margin_of_safety)

        upside_pct = None
        if current_price and current_price > 0:
            upside_pct = ((intrinsic_value_per_share - current_price) / current_price) * 100

        verdict = (
            "Potentially Undervalued" if upside_pct is not None and upside_pct > 20
            else "Potentially Overvalued" if upside_pct is not None and upside_pct < -20
            else "Fairly Valued" if upside_pct is not None
            else None
        )
        # A valuation resting ENTIRELY on terminal value is not a defensible
        # DCF: if the business is projected to burn cash every single year,
        # the model cannot simultaneously claim a large terminal worth.
        _proj_fcffs = [r.get("fcff") for r in projection_table
                       if r.get("fcff") is not None]
        if _proj_fcffs and all(f < 0 for f in _proj_fcffs) and not reliability_warning:
            reliability_warning = (
                "Every projected year shows negative free cash flow, so the entire "
                "valuation would rest on terminal value alone. This usually means "
                "the company is in a heavy investment cycle that the model cannot "
                "reliably extrapolate - treat the earnings-based models in "
                "Convergence as primary for this stock.")

        if intrinsic_value_per_share < 0 and not reliability_warning:
            reliability_warning = ("Negative intrinsic value - projected cash "
                                   "flows don't support a meaningful DCF for "
                                   "this company profile.")
        # ── Too little history to measure growth (decided with Yllod, 28 Dec) ─
        # With one year of revenue (a demerger's first clean year, a new
        # listing) the history gives no growth rate and the engine would
        # value the company at 0% growth. Not rated unless the growth comes
        # from a broker forecast for Years 1-2 (forecasts.csv, same basis)
        # or was given (start_growth: a scenario or the Reverse DCF).
        # Raised to 3 year-on-year rates (4 years) with Yllod, 1 Jan 2027:
        # COHANCE's 2 years gave one rate (-13%, a merger year), extrapolated
        # as its growth. A median needs at least 3 rates to mean anything.
        if len(_rev_years) < 4 and start_growth is None and not _fc_info.get("used"):
            _yrs = ", ".join(f"FY{str(y)[:4]}" for y in _rev_years) or "none"
            _n_rates = max(len(_rev_years) - 1, 0)
            _short_msg = (f"Only {len(_rev_years)} year{'s' if len(_rev_years) != 1 else ''} of revenue "
                          f"history {'are' if len(_rev_years) != 1 else 'is'} stored ({_yrs}), "
                          f"giving {_n_rates} year-on-year rate{'s' if _n_rates != 1 else ''}; growth "
                          f"from the company's own figures needs at least 3, so the DCF is not rated. ")
            if growth_source != "auto":
                _short_msg += "Growth source is set to history; use auto to apply a broker forecast."
            elif _fc_info.get("why_not_used"):
                _short_msg += f"A broker forecast exists but was not used: {_fc_info['why_not_used']}."
            else:
                _short_msg += (f"A broker forecast for FY{(_base_fy or 0) + 1} in forecasts.csv "
                               f"(same reporting basis) lets it be valued.")
            reliability_warning = (f"{_short_msg} {reliability_warning}"
                                   if reliability_warning else _short_msg)
        if reliability_warning:
            verdict = "Not Meaningful"

        # ── Sanity checks: "Model Not Reliable" instead of a rating ─────────
        #   1. WACC below the risk-free rate + 3 points
        #   2. terminal value more than 85% of enterprise value
        #   3. Year 1 change in working capital more than the limit for the
        #      company's industry, as a share of the Year 1 change in revenue:
        #      100% for capital-intensive and long-cycle industries, 50% for
        #      the rest. Not tested when Year 1 revenue moves by under 1%
        #      (the ratio explodes on a tiny denominator) or when Year 0
        #      working capital is negative (growth releases cash there).
        #      (Decided with Yllod, 23 Dec 2026.)
        # Decided with Yllod, 26 Dec 2026, after the 25 Dec snapshot: the old
        # "WACC >= risk-free + 3" rejected genuinely low-beta companies (any
        # US beta under 0.67), and the fixed 85% terminal-value cap failed
        # steady Indian companies on arithmetic alone (5% growth, 5 years).
        _sanity = []
        # 1a. Equity must cost more than the company's own debt
        _thr_ke = cost_of_debt + 0.015
        _sanity.append({"check": "cost of equity at least pre-tax cost of debt + 1.5 points",
                        "value": round(cost_of_equity, 4), "threshold": round(_thr_ke, 4),
                        "passed": cost_of_equity >= _thr_ke,
                        "limit_basis": f"pre-tax cost of debt {cost_of_debt:.2%}"})
        # 1b. WACC must stay clear of terminal growth
        _spread = wacc - terminal_growth_rate
        _sanity.append({"check": "WACC at least terminal growth + 3 points",
                        "value": round(_spread, 4), "threshold": 0.03,
                        "passed": _spread >= 0.03,
                        "limit_basis": f"WACC {wacc:.2%} - terminal growth {terminal_growth_rate:.2%}"})
        # 2. Terminal value share against a steady company with the same WACC
        _tv_share = (pv_terminal_value / enterprise_value
                     if enterprise_value and enterprise_value > 0 else None)
        _steady = ((1 + terminal_growth_rate) / (1 + wacc)) ** projection_years
        # Benchmark (Yllod, 31 Dec 2026): the terminal-value share of a company
        # with THIS forecast's growth path (profit growth: volume under the
        # cost-plus model, revenue otherwise), a constant cash margin, the
        # same WACC and terminal growth. The steady-state share above assumes
        # growth at the terminal rate from Year 1, which a 10-year fade from
        # high growth departs from on arithmetic alone (20 of the 41 Model
        # Not Reliable names on 31 Dec were within 7 points of this
        # benchmark). The check now flags only cash flows that are weak for
        # the growth assumed: heavy capex, working-capital build, burn.
        _bench_path = (_cp["volume_growth_path"] if _cp else list(growth_path))
        _bench = None
        if wacc > terminal_growth_rate and _bench_path:
            _ix, _pvb = 1.0, 0.0
            for _t, _gt in enumerate(_bench_path[:projection_years], start=1):
                _ix *= (1 + _gt)
                _pvb += _ix / ((1 + wacc) ** _t)
            _tvb = (_ix * (1 + terminal_growth_rate) / (wacc - terminal_growth_rate)
                    / ((1 + wacc) ** len(_bench_path[:projection_years])))
            _bench = _tvb / (_pvb + _tvb) if (_pvb + _tvb) > 0 else None
        _tv_base = _bench if _bench is not None else _steady
        _tv_limit = min(_tv_base + 0.10, 1.0)
        _nopat_sum = sum(r["nop_after_tax"] for r in projection_table)
        _reinv_sum = sum((-r["capex"]) - r["depreciation_addback"] - r["delta_nwc"]
                         for r in projection_table)
        _reinv_rate = (_reinv_sum / _nopat_sum) if _nopat_sum and _nopat_sum > 0 else None
        _capex_heavy = _reinv_rate is not None and _reinv_rate > 0.5
        _last = projection_table[-1] if projection_table else {}
        # Capital-heavy test on PRODUCING assets (decided with Yllod, 30 Dec
        # 2026): CWIP is plant not yet earning, so a company in the middle of
        # a build-out shows a depressed historical ROIC, while the forecast's
        # final year has its CWIP commissioned. Both sides leave CWIP out.
        # When the producing-asset projection is not used (no positive
        # producing base), both sides keep CWIP in, as before.
        # Historical side: the moat test's operating invested capital (CWIP
        # out, except CWIP provably over 2 years old). Terminal side: the
        # final projected year, whose CWIP has been commissioned into
        # producing assets (any CWIP still unfinished there is left out).
        _ex_cwip = "bs_cwip" in _last
        _ic_T = ((_last.get("bs_net_ppe") or 0) - ((_last.get("bs_cwip") or 0) if _ex_cwip else 0)
                 + (_last.get("bs_wc") or 0))
        _roic_T = (term_nop_at / _ic_T) if _ic_T > 0 else None
        _ic_hist = _ic_operating if _ex_cwip else (
            lambda r: (r.get("bs_net_ppe") or 0) + (r.get("bs_wc") or 0))
        _hist_roic = sorted(r["nop_after_tax"] / _ic_hist(r)
                            for r in historical_table
                            if r.get("bs_wc") is not None and r.get("bs_net_ppe") is not None
                            and r.get("nop_after_tax") is not None and _ic_hist(r) > 0)
        _roic_basis = ("producing assets: CWIP left out except CWIP over 2 years old" if _ex_cwip
                       else "fixed assets incl. CWIP + working capital")
        _roic_med = (_hist_roic[len(_hist_roic) // 2] if len(_hist_roic) % 2
                     else (_hist_roic[len(_hist_roic) // 2 - 1] + _hist_roic[len(_hist_roic) // 2]) / 2) \
            if len(_hist_roic) >= 2 else None
        _tv_pass = (_tv_share <= _tv_limit) if _tv_share is not None else None
        _tv_note = None
        # Bands decided with Yllod, 26 Dec 2026 (DCF 26c). Above 100% of EV
        # the explicit years have negative value in total: the exception
        # never applies there. The forecast is NOT extended automatically
        # (the three tabs must show the same value for the same inputs).
        _fcff_last = projection_table[-1]["fcff"] if projection_table else None
        _tv_band = None
        if _tv_share is not None:
            _tv_band = ("within limit" if _tv_share <= _tv_limit else
                        "above limit, up to 100%" if _tv_share <= 1.0 else
                        "100% to 115%" if _tv_share <= 1.15 else "above 115%")
        if _tv_pass is False and _tv_share is not None and _tv_share > 1.15:
            _tv_note = (f"model breakdown: terminal value is {_tv_share:.0%} of enterprise value, "
                        f"so it does all the work while the explicit years burn cash "
                        f"(present value of Years 1-{projection_years}: {total_pv_fcff:,.0f})")
        elif _tv_pass is False and _tv_share is not None and _tv_share > 1.0:
            _tv_note = ((f"forecast window too short: terminal value is {_tv_share:.0%} of enterprise "
                         f"value and the explicit years have negative value in total "
                         f"({total_pv_fcff:,.0f}); rerun with 10 projection years")
                        if projection_years < 10 else
                        (f"explicit cash flow negative over {projection_years} years: terminal value "
                         f"is {_tv_share:.0%} of enterprise value and Years 1-{projection_years} "
                         f"have negative value in total ({total_pv_fcff:,.0f}); a longer window "
                         f"would not fix this; check the forecast itself (growth, margin, "
                         f"capital needed per rupee of new revenue)"))
        elif _tv_pass is False and _capex_heavy and not (_fcff_last is not None and _fcff_last > 0):
            _tv_note = (f"capex-heavy (reinvestment {_reinv_rate:.0%} of after-tax operating profit), "
                        f"but free cash flow in the final explicit year is not positive "
                        f"({_fcff_last if _fcff_last is None else f'{_fcff_last:,.0f}'}), so the "
                        f"exception does not apply")
        elif _tv_pass is False and _capex_heavy:
            if _roic_T is not None and _roic_med is not None and _roic_T <= _roic_med:
                _tv_pass = True
                _tv_note = (f"above the limit, but passed as capex-heavy: reinvestment is "
                            f"{_reinv_rate:.0%} of after-tax operating profit in the explicit "
                            f"years, and terminal ROIC {_roic_T:.1%} is no higher than the "
                            f"company's historical median {_roic_med:.1%} (both on {_roic_basis})")
            else:
                _tv_note = (f"capex-heavy (reinvestment {_reinv_rate:.0%} of after-tax operating "
                            f"profit), but terminal ROIC "
                            f"{'n/a' if _roic_T is None else f'{_roic_T:.1%}'} is above the "
                            f"historical median "
                            f"{'n/a' if _roic_med is None else f'{_roic_med:.1%}'} "
                            f"(both on {_roic_basis})")
        _sanity.append({"check": "terminal value share at most the growth-path share + 10 points",
                        "value": round(_tv_share, 4) if _tv_share is not None else None,
                        "threshold": round(_tv_limit, 4),
                        "passed": _tv_pass,
                        "limit_basis": ((f"share for a company with this forecast's "
                                         f"{'volume' if _cp else 'revenue'} growth path, constant "
                                         f"cash margin, same WACC and terminal growth = "
                                         f"{_bench:.1%}, + 10 points")
                                        if _bench is not None else
                                        (f"steady-state share ((1+g)/(1+WACC))^{projection_years} = "
                                         f"{_steady:.1%}, + 10 points")),
                        "growth_path_share": round(_bench, 4) if _bench is not None else None,
                        "steady_state_share": round(_steady, 4),
                        "detail": _tv_note,
                        "capex_heavy": _capex_heavy,
                        "band": _tv_band,
                        "final_year_fcff": round(_fcff_last, 2) if _fcff_last is not None else None,
                        "reinvestment_rate": round(_reinv_rate, 4) if _reinv_rate is not None else None,
                        "terminal_roic": round(_roic_T, 4) if _roic_T is not None else None,
                        "historical_median_roic": round(_roic_med, 4) if _roic_med is not None else None,
                        "roic_basis": _roic_basis})
        _y1 = projection_table[0] if projection_table else None
        _drev1 = (_y1["revenue"] - base_rev) if _y1 else None
        _dwc1 = (-_y1["delta_nwc"]) if _y1 else None
        try:
            _wc_ind = _damodaran_industry(info, beta_industry)[0]
        except Exception:
            _wc_ind = None
        _wc_long_cycle = _wc_ind in WC_LONG_CYCLE_INDUSTRIES
        _wc_limit = 1.00 if _wc_long_cycle else 0.50
        _wc_share, _wc_why = None, None
        if _drev1 is None or _dwc1 is None:
            _wc_why = "not tested: no Year 1 projection"
        elif not base_rev or abs(_drev1) < 0.01 * abs(base_rev):
            _wc_why = "not tested: Year 1 revenue changes by less than 1%"
        elif opening_wc_used < 0:
            _wc_why = ("not tested: working capital is negative in Year 0, so growth "
                       "releases cash")
        else:
            _wc_share = abs(_dwc1) / abs(_drev1)
        _sanity.append({"check": (f"Year 1 working-capital change at most {_wc_limit:.0%} "
                                  f"of the revenue change"),
                        "value": round(_wc_share, 4) if _wc_share is not None else None,
                        "threshold": _wc_limit,
                        "passed": (_wc_share <= _wc_limit) if _wc_share is not None else None,
                        "limit_basis": (f"{_wc_ind}: capital-intensive / long-cycle industry, 100%"
                                        if _wc_long_cycle else
                                        f"{_wc_ind or 'industry not matched'}: 50%"),
                        "detail": ({"year1_change_in_working_capital": round(_dwc1, 2),
                                    "year1_change_in_revenue": round(_drev1, 2),
                                    "year0_working_capital": round(opening_wc_used, 2)}
                                   if _wc_share is not None else _wc_why)})
        _failed = [c["check"] for c in _sanity if c["passed"] is False]
        if _failed:
            _why_nr = ("Model not reliable: failed " + "; ".join(_failed)
                       + ". The value is shown for inspection, without a rating.")
            if verdict != "Not Meaningful":
                verdict = "Model Not Reliable"
            reliability_warning = (f"{reliability_warning} {_why_nr}"
                                   if reliability_warning else _why_nr)

        # Missing fiscal years in the history used for growth
        _missing_years = []
        for (_yn, _yo), _gp in sorted(_growth_gaps.items(), reverse=True):
            _missing_years += [str(int(_yo) + k) for k in range(1, _gp)]
            _dq_warnings.append(
                f"FY{', FY'.join(str(int(_yo) + k) for k in range(1, _gp))} "
                f"{'is' if _gp == 2 else 'are'} missing from the store: growth from "
                f"FY{_yo} to FY{_yn} is annualised over {_gp} years.")
        if _data_errors:
            verdict = "Data Error"
            reliability_warning = ("Data error: " + " ".join(_data_errors)
                                   + " No verdict is given until the data is fixed.")

        # Opening components of the other operating lines (for display)
        def _v0(r):
            return (safe_float(balance_df, r, _bcol0)
                    if (r and _bcol0 is not None) else None)
        _oca_components = {"other_current_financial_assets": _v0(ocfa_row),
                           "other_current_assets": _v0(oca_row)}
        _ocl_components = {"other_current_financial_liabilities": _v0(ocfl_row),
                           "other_current_liabilities": _v0(ocl_row),
                           "current_provisions": _v0(prov_row)}
        _oca_components["not_itemised"] = round(
            base_oca_other - sum(v for v in _oca_components.values() if v), 2)
        _ocl_components["not_itemised"] = round(
            base_ocl_other - sum(v for v in _ocl_components.values() if v), 2)

        # ── Response ──────────────────────────────────────────────────────────
        return {
            "dcf_build":     DCF_BUILD,
            "computed_at":   __import__("datetime").datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "ticker":        raw_ticker,
            "market":        market,
            "data_source":   data_source,
            "valuation_method": DCF_METHOD,
            "sanity_checks": _sanity,
            "growth_source": _fc_info,
            "growth_history": {
                "fiscal_years_used": year_labels,
                "missing_years": _missing_years,
                "rule": ("year-on-year rates are paired by fiscal year; across a missing "
                         "year the change is annualised over the real gap"),
            },
            "scenario_inputs": {"start_growth": start_growth,
                                "wacc_override": wacc_override,
                                "wacc_computed": round(wacc_computed, 4)},
            "reliability_warning": reliability_warning,
            "data_quality_warnings": _dq_warnings,
            "current_price": current_price,

            # Growth rates used
            "derived_growth_rates": {
                "revenue_growth":  round(revenue_growth,  4),
                "opex_growth":     round(opex_growth,     4),
                "net_ppe_growth":  round(net_ppe_growth,  4),
                "depr_growth":     round(depr_growth,     4),
                "terminal_growth": terminal_growth_rate,
            },

            # Model assumptions
            "historical_years_used": display_years,
            "avg_tax_rate_used":     round(avg_tax_rate,    4),
            "wacc":                  round(wacc,            4),
            "cost_of_equity":        round(cost_of_equity,  4),
            "cost_of_debt":          round(cost_of_debt,    4),
            "beta_used":             beta,
            "projection_years":      projection_years,

            # Full model tables
            "historical_table": historical_table,
            "projection_table": projection_table,
            "terminal_year":    terminal_year,

            # Summary
            "pv_of_fcffs":       pv_fcffs,
            "total_pv_fcff":     round(total_pv_fcff,     2),
            "terminal_value":    round(terminal_value,    2),
            "pv_terminal_value": round(pv_terminal_value, 2),

            # Equity bridge
            "total_cash":         round(total_cash, 2),
            "cash_basis":         cash_basis,
            "cash_like_in_bridge": round(cashlike_series[0] + _inferred_cashlike, 2),
            "investments":        round(investments,       2),
            "total_debt":         total_debt,
            "total_debt_in_bridge": round(_debt_bridge, 2),
            "enterprise_value_valued": round(enterprise_value_valued, 2),
            "minority_interest":  round(minority_interest, 2),
            "minority_interest_book": round(minority_interest_book, 2),
            "minority_interest_basis": _mi_basis,
            "minority_listed_subsidiaries": (_mi_listed or {}).get("subs") or None,
            "shares_outstanding": shares_outstanding,
            "bridge_lines": {
                "as_of":                      (_itm_info.get("period_end") if _itm is not None
                                               else "latest annual balance sheet"),
                "enterprise_value":           round(enterprise_value_valued, 2),
                "cash_and_equivalents":       round(_itm_lines.get("cash") or 0.0, 2) if _itm is not None
                                              else round(cash_series[0], 2),
                "other_bank_balances":        (round(0.0 if exclude_bank_balances else
                                                     (_itm_lines.get("other_bank_balances") or 0.0), 2)
                                               if _itm is not None else round(_obb_in_bridge, 2)),
                "other_bank_balances_note":   ("may include restricted balances (margin money, "
                                               "escrow, unpaid dividend accounts); add "
                                               "exclude_bank_balances=true to leave them out"
                                               if _obb0 else None),
                "current_investments":        (round(_itm_lines.get("current_investments") or 0.0, 2)
                                               if _itm is not None else round(cashlike_series[0] - _obb0, 2)),
                "inferred_cash_like":         0.0 if _itm is not None else round(_inferred_cashlike, 2),
                "current_loans_given":        round(_loans0, 2),
                "non_current_investments":    round(investments, 2),
                "equity_accounted_holdings":  round(_eqm0, 2),
                "equity_accounted_holdings_note": ("investments accounted for using the equity "
                                                   "method, at carrying value: associates and joint "
                                                   "ventures (consolidated) or subsidiaries at cost "
                                                   "(standalone)" if _eqm0 else None),
                "borrowings":                 round(-_debt_bridge, 2),
                "lease_liabilities": round(-_lease_liab, 2),
                "lease_estimate":             _lease,
                "non_current_trade_payables": round(-_ntp0, 2),
                "non_current_trade_payables_source": ("XBRL TradePayablesNoncurrent (stored as "
                                                      "'Non Current Trade Payables')"
                                                      if _ntp0 else None),
                "minority_interest":          round(-minority_interest, 2),
                "minority_interest_filed":    round(-minority_interest_book, 2),
                "equity_value":               round(equity_value_dcf, 2),
            },
            "data_errors": _data_errors,

            # Output
            "enterprise_value":                     round(enterprise_value,          2),
            "equity_value_dcf":                     round(equity_value_dcf,          2),
            "intrinsic_value_per_share":             round(intrinsic_value_per_share, 2),
            "intrinsic_value_with_margin_of_safety": round(intrinsic_value_with_mos,  2),
            "terminal_sensitivity":                  terminal_sensitivity,
            "margin_of_safety_used":                 margin_of_safety,
            "wacc_components": {
                "cost_of_equity":    round(cost_of_equity, 4),
                "cost_of_equity_build": _ke_info,
                "cost_of_debt":      round(cost_of_debt, 4),
                "after_tax_cost_of_debt": round(cost_of_debt * (1 - _mtax), 4),
                "tax_rate_for_debt": _mtax,
                "tax_rate_for_debt_basis": ("marginal tax rate: interest saves tax at the "
                                            "marginal rate (Damodaran)"),
                "cost_of_debt_borrowings": round(_kd_borrow, 4),
                "lease_rate": (round(_lease_rate, 4) if _lease_liab > 0 else None),
                "rating_basis": _rating_basis,
                "interest_coverage_lease_adjusted": (round(_coverage_lease_adj, 2)
                                                     if _coverage_lease_adj is not None else None),
                "lease_adjusted_safeguard_applied": _lease_safeguard,
                "equity_value_used": round(equity_val, 2),
                "debt_value_used":   round(debt_val, 2),
                "equity_weight":     round(equity_val / total_capital, 4),
                "debt_weight":       round(debt_val / total_capital, 4),
                "cost_of_debt_basis": kd_basis,
                "synthetic_rating":  _syn_rating,
                "interest_coverage": (round(_coverage, 2) if _coverage is not None else None),
                "cost_of_debt_synthetic": round(_kd_synthetic, 4),
                "cost_of_debt_actual": (round(_kd_actual, 4) if _kd_actual is not None else None),
                "rating_source":     SYNTHETIC_RATINGS_SOURCE,
                "equity_basis":      _mcap_basis,
                "risk_free_rate":    round(risk_free_rate, 4),
                "risk_free_basis":   (f"{_mkt_inputs['gov_bond_source']} "
                                      f"({_mkt_inputs['gov_bond_yield']:.2%}) minus default "
                                      f"spread {_mkt_inputs['default_spread']:.2%}"
                                      if _rf_given is None else "user input"),
                "equity_risk_premium": round(_erp_used, 4),
                "erp_basis":         (_mkt_inputs["erp_source"] if _mr_given is None
                                      else "user input (market return minus risk-free)"),
                "market_return":     round(market_return, 4),
                "note": ("WACC = equity weight x cost of equity + debt weight x "
                         "after-tax cost of debt. Every input is listed here so "
                         "an implausible WACC can be traced to the input that "
                         "caused it rather than guessed at."),
            },
            "assumptions_applied": {
                "fast_grower": _fg_info,
                "revenue_growth": {
                    "raw_from_data":  round(raw_revenue_growth, 4),
                    "year_one_used":  round(revenue_growth, 4),
                    "data_error_guard_applied": False,
                    "start_growth_given": start_growth is not None,
                    "note": ("No growth cap or bound is applied. Growth is the median of "
                             "year-on-year rates, paired by fiscal year; across a missing "
                             "year the change is annualised."),
                },
                "opex_growth_note": (
                    "Operating expenses are no longer projected with their own "
                    "growth rate. They are derived from revenue at the margin "
                    "shown below, which is why the old 'margin freeze' setting "
                    "has been removed - it can no longer be needed."
                ),
                "beta": {
                    "source":        beta_source,
                    "raw_from_data": round(raw_beta, 3),
                    "used":          round(beta, 3),
                    "clamped":       bool(_beta_info.get("clamped")),
                    "bounds":        [beta_floor, beta_ceiling],
                    "computed_beta": (round(computed_beta, 3)
                                      if computed_beta is not None else None),
                    "regression_r2": (round(beta_r2, 3)
                                      if beta_r2 is not None else None),
                    "rule": ("own regression when R² >= 0.10; otherwise the Damodaran "
                             "industry beta re-levered to this company's debt/equity"),
                    "details": _beta_info,
                    "note": ("Beta is regressed from our own daily returns "
                             "against an equal-weight index of the same market. "
                             "R² shows how much of this stock's movement the "
                             "market explains - a low R² means beta is a weak "
                             "descriptor for this company regardless of its value."),
                },
                "growth_fade": {
                    "observed_rate":  round(raw_revenue_growth, 4),
                    "year_by_year":   growth_path,
                    "fades_to":       round(terminal_growth_rate, 4),
                    "note": ("Growth decays from the observed rate toward "
                             "terminal growth rather than being held flat, so "
                             "a single cyclical window is not projected as a "
                             "permanent trend."),
                },
                "terminal_reinvestment": {
                    "rule": ("return on new capital = WACC (growth adds no value) unless the ROIC "
                             "moat test passes; then it fades from the historical median ROIC to "
                             f"WACC over {_MOAT_FADE_YEARS} years, then ROIC = WACC for ever"),
                    "moat_test": ("ROIC above WACC in every historical year (at least 3 years) "
                                  "and median ROIC at least WACC + 5 points; ROIC on operating "
                                  "capital: CWIP left out except CWIP provably over 2 years old "
                                  "(left after the last 2 years' capex), all CWIP kept when capex "
                                  "is missing"),
                    "moat": _moat,
                    "historical_roic": [{"year": x["year"],
                                         "roic": round(x["roic"], 4) if x["roic"] is not None else None,
                                         "roic_strict": (round(x["roic_strict"], 4)
                                                         if x["roic_strict"] is not None else None),
                                         "cwip_left_out": x["cwip_left_out"],
                                         "cwip_kept_over_2y": x["cwip_kept_over_2y"],
                                         "above_wacc": x["above_wacc"]} for x in _roic_rows],
                    "historical_median_roic": (round(_roic_hist_med, 4)
                                               if _roic_hist_med is not None else None),
                    "historical_median_roic_strict": (round(_roic_hist_med_strict, 4)
                                                      if _roic_hist_med_strict is not None else None),
                    "wacc": round(wacc, 4),
                    "return_on_new_capital_terminal_year": round(_ronic_1, 4),
                    "override": (None if _ronic_override is None else
                                 f"terminal_ronic={terminal_ronic}: {round(_ronic_1, 4)} for ever, no fade"),
                    "reinvestment_rate_terminal_year": (round(terminal_growth_rate / _ronic_1, 4)
                                                        if _ronic_1 else None),
                    "fade_path": _fade_path,
                    "roic_definition": ("after-tax operating profit / (fixed assets incl. CWIP + "
                                        "working capital); brands and goodwill are not included"),
                },
                "terminal_growth": {
                    "used":    round(terminal_growth_rate, 4),
                    "capped_at_risk_free": terminal_growth_capped,
                    "note": ("Terminal growth cannot exceed the risk-free rate - "
                             "no company outgrows the economy in perpetuity."),
                },
                "capex": {
                    "method": capex_method,
                    "method_note": _capex_method_note,
                    "maintenance": ("depreciation (rate x opening producing assets; CWIP is not depreciated)"
                                    if _use_prod else "depreciation (rate x opening fixed assets)"),
                    "growth": (("producing assets needed (revenue / asset turnover) minus producing "
                                "assets already there and CWIP commissioned that year; spare capacity "
                                "is used first")
                               if (capex_method == "maintenance_growth" and _use_prod)
                               else "change in revenue / Year 0 asset turnover"
                               if capex_method == "maintenance_growth"
                               else "historical capex % of revenue minus depreciation"),
                    "producing_assets_year0": round(_P0, 2) if _use_prod else None,
                    "cwip_year0": round(_cwip0, 2),
                    "cwip_commissioning": ("equal parts in Years 1 and 2 (filings give no dates; "
                                           "CWIP is cost to date, not the full project cost)"
                                           if _use_prod and _cwip0 > 0 else None),
                    "asset_turnover_producing_year0": round(_T0p, 3) if _T0p else None,
                    "asset_turnover_historical_median": round(_Th, 3) if _Th else None,
                    "asset_turnover_history": [round(x, 3) for x in _turn_hist],
                    "asset_turnover_path": [round(x, 3) for x in _turn_path],
                    "depreciation_rate_producing": (round(_depr_rate_prod, 4)
                                                    if _depr_rate_prod else None),
                    "asset_turnover_year0": round(_turnover0, 3) if _turnover0 else None,
                    "fixed_asset_base": ("net PP&E + capital work in progress"
                                         if any(cwip_series) else "net PP&E (no CWIP line)"),
                    "historical_capex_pct_revenue": (round(_hist_capex_pct, 4)
                                                     if _hist_capex_pct is not None else None),
                    "cross_check": ("each projected year shows capex at the historical "
                                    "average % of revenue (capex_cross_check_pct_revenue) "
                                    "for comparison"),
                    "terminal": ("net reinvestment = terminal growth / return on new capital x "
                                 "after-tax operating profit; capex = depreciation + that "
                                 "reinvestment - change in working capital"),
                    "historical_capex_basis": capex_basis_series[:display_years],
                    "median_net_ppe_to_revenue": (round(asset_intensity, 3)
                                                  if asset_intensity else None),
                },
                "net_current_tax": {
                    "opening": round(_nct0, 2),
                    "ratio_to_operating_tax": round(_nct_ratio, 4),
                    "note": ("Current tax liabilities minus current tax assets, kept out "
                             "of working capital and shown as its own FCFF line. It is "
                             "held at the Year 0 ratio to operating tax."),
                },
                "operating_profit": {
                    "finance_costs_taken_out_of_expenses_for": _fc_addback_years,
                    "note": ("Ind-AS total expenses include finance costs; they are taken "
                             "out so operating profit is before interest, as free cash "
                             "flow to the firm requires."),
                },
                "working_capital": {
                    "method": wc_method,
                    "days_sales_outstanding":  round(dso_days, 1),
                    "days_inventory":          round(dio_days, 1),
                    "days_payable":            round(dpo_days, 1),
                    "days_basis": ("latest actual year"
                                   if (target_dso, target_dio, target_dpo) == (None, None, None)
                                   else "target days given in the request, latest year otherwise"),
                    "cost_base_for_inventory_and_payables": cost_base_label,
                    "historical_median_days": {
                        "dso": round(dso_ratio * 365, 1) if dso_ratio else None,
                        "dio": round(dio_ratio * 365, 1) if dio_ratio else None,
                        "dpo": round(dpo_ratio * 365, 1) if dpo_ratio else None,
                    },
                    "opening_working_capital": round(opening_wc_used, 2),
                    "other_operating_ca_opening": round(base_oca_other, 2),
                    "other_operating_cl_opening": round(base_ocl_other, 2),
                    "cash_like_inferred": round(_inferred_cashlike, 2),
                    "excluded_from_working_capital": {
                        "current_loans_given": round(loans_series[0], 2),
                        "current_tax_assets": round(cta_series[0], 2),
                        "current_tax_liabilities": round(ctl_series[0], 2),
                        "treatment": ("loans given: added in the equity bridge; current "
                                      "tax: separate FCFF line"),
                    },
                    "other_operating_ca_components_opening": _oca_components,
                    "other_operating_cl_components_opening": _ocl_components,
                    "mixed_lines_flag": ("other current financial assets and liabilities "
                                         "mix deposits, capex creditors, interest accrued "
                                         "and current lease liabilities; results filings "
                                         "do not split them, so they stay in working "
                                         "capital"),
                    "prior_year_balance_sheet": prior_year_labels[-1] if prior_year_labels else None,
                    "note": ("Receivables = DSO x revenue, inventory and payables "
                             "= DIO / DPO x cost of revenue, other operating "
                             "current assets grow with revenue, other operating "
                             "current liabilities with operating expenses. Cash, "
                             "other bank balances, current investments and the "
                             "current portion of debt are outside working "
                             "capital; cash-like items are added and debt "
                             "deducted in the equity bridge."),
                },
                "depreciation": {
                    "basis":      depr_basis,
                    "rate_used":  (round(depr_rate_used, 4)
                                   if depr_rate_used is not None else None),
                    "peer_count": depr_peer_n,
                    "note": ("Where depreciation is not reported, the rate is "
                             "derived from the company's own history or from "
                             "sector peers in the store - never from a fixed "
                             "constant, because the figure flows directly into "
                             "projected capital expenditure."),
                },
                "cost_plus_volume_model": _cp,
                "cost_model": {
                    "method":        cost_model,
                    "fixed_cost":    round(fixed_cost, 0) if fixed_cost else None,
                    "variable_rate": round(variable_rate, 4) if variable_rate else None,
                    "note": ("A fixed/variable split is used only when costs "
                             "demonstrably rise with revenue (positive variable "
                             "rate, non-negative fixed component, R² >= 0.70). "
                             "For commodity producers, revenue moves with output "
                             "prices while costs move with input prices, so the "
                             "fit fails and a flat margin is used instead."),
                },
                "acquisition_pro_forma": _acq_info,
                "interim_balance_sheet": _itm_info,
                # splits and bonuses after the annual count's date (3 Jan 2027)
                "share_count_splits": {
                    "filed_count": info.get("_shares_raw"),
                    "filed_as_of": (str(info.get("_shares_raw_as_of"))
                                    if info.get("_shares_raw_as_of") else None),
                    "factor":      info.get("_shares_split_factor", 1.0),
                    "events":      info.get("_shares_splits", []),
                    "note":        info.get("_shares_split_note"),
                },
                "operating_margin": {
                    "basis":            margin_basis,
                    "basis_source":     _margin_basis_source,
                    "used":             round(margin_used, 4),
                    "path":             ([round(m, 4) for m in margin_path]
                                         if margin_path else None),
                    "latest_year":      round(base_margin, 4),
                    "historical_range": ([round(min(hist_margins), 4),
                                          round(max(hist_margins), 4)]
                                         if hist_margins else None),
                    "historical_avg":   (round(sum(hist_margins)/len(hist_margins), 4)
                                         if hist_margins else None),
                    "years_without_costs": _opex_missing_years or None,
                    "years_cost_from_operating_income": _opex_from_ebit_years or None,
                    "note": ("Costs are projected as a function of revenue at "
                             "this margin, so margins stay flat unless you "
                             "change the basis. Previously revenue and costs "
                             "were projected independently, which let margins "
                             "drift far outside anything the company had "
                             "achieved."),
                },
                "note": ("These guardrails are deliberately conservative and "
                         "lower intrinsic value. Adjust them to see how much "
                         "of the valuation depends on them."),
            },
            "upside_downside_pct":                   round(upside_pct, 2) if upside_pct is not None else None,
            "verdict":                               verdict,
        }

    except Exception as e:
        return {"error": str(e)}
# ─────────────────────────────────────────────────────────────────────────────
#  /reverse-dcf  - What growth rate does the current price imply?
# ─────────────────────────────────────────────────────────────────────────────

"""
REVERSE DCF v2 (1 Dec 2026). Replaces the whole @app.get("/reverse-dcf") function.

What changed from v1:
  1. Risk-free rate and equity risk premium are set by market (India 6.5% and 6%,
     US 4% and 5%). Change the defaults in one place if the yields move.
  2. Capex is taken from the cash flow statement (3-year average as % of
     revenue). Depreciation is subtracted to get NET investment, so growth
     reinvests cash the way a real company does. v1 used depreciation as a
     stand-in for capex, which overstated free cash flow.
  3. Operating margin is an explicit input (3-year average of operating income
     over revenue) and is held constant. v1 let margins expand with growth.
  4. Growth fades linearly from the implied starting rate to the terminal rate
     over the projection years. v1 dropped straight to the terminal rate.
  5. A grid shows the implied growth for WACC -1%, base, +1%, so you can see
     how sensitive the answer is.

Every value used is returned under "assumptions", so the inputs can be audited.
"""

# ---------------------------------------------------------------------------
# PURE CORE: no data access, testable on its own. The endpoint below feeds it.
# ---------------------------------------------------------------------------

def _reverse_dcf_core(base_revenue, margin, net_capex_pct, tax_rate,
                      total_cash, total_debt, target_equity,
                      wacc, terminal_growth_rate, projection_years,
                      nwc_pct=0.0, terminal_roic=None,
                      lo=-0.50, hi=1.50):
    """Return (implied_growth, equity_at(g), path(g)).

    margin:         operating margin before tax, held constant.
    net_capex_pct:  (capex - depreciation) as a share of revenue.
    Growth path:    g_t fades linearly from the starting rate g (year 1) to
                    terminal_growth_rate (final year).
    """
    n = max(int(projection_years), 1)
    nopat_margin = margin * (1 - tax_rate)

    def growth_path(g):
        if n == 1:
            return [g]
        return [g + (terminal_growth_rate - g) * (t / (n - 1)) for t in range(n)]

    # Terminal reinvestment: growth must be funded. Reinvestment rate = g / ROIC,
    # so the terminal cash flow is NOPAT x (1 - g / ROIC). ROIC must beat g.
    roic = max(terminal_roic if terminal_roic else wacc + 0.03, terminal_growth_rate + 0.01)

    def equity_at(g):
        rev = base_revenue
        prev = base_revenue
        pv = 0.0
        for t, gt in enumerate(growth_path(g), start=1):
            rev = prev * (1 + gt)
            # explicit years: net capex plus working capital build on the revenue increase
            fcff = rev * (nopat_margin - net_capex_pct) - nwc_pct * (rev - prev)
            pv += fcff / ((1 + wacc) ** t)
            prev = rev
        if wacc <= terminal_growth_rate:
            tv = 0.0
        else:
            nopat_next = rev * (1 + terminal_growth_rate) * nopat_margin
            fcff_next = nopat_next * (1 - terminal_growth_rate / roic)
            tv = fcff_next / (wacc - terminal_growth_rate)
        pv += tv / ((1 + wacc) ** n)
        return pv + total_cash - total_debt

    # Binary search for the starting growth rate that matches the market value.
    a, b = lo, hi
    implied = None
    for _ in range(100):
        mid = (a + b) / 2
        eq = equity_at(mid)
        if abs(eq - target_equity) < target_equity * 0.0005:
            implied = mid
            break
        if eq < target_equity:
            a = mid
        else:
            b = mid
    if implied is None:
        implied = (a + b) / 2
    return implied, equity_at, growth_path


def _wacc(market_cap, total_debt, beta, rf, erp, kd_spread, tax_rate):
    cost_equity = rf + beta * erp
    cost_debt = (rf + kd_spread) * (1 - tax_rate)
    e = market_cap if market_cap else 1.0
    d = total_debt if total_debt else 0.0
    cap = e + d
    if cap <= 0:
        return cost_equity
    return (e / cap) * cost_equity + (d / cap) * cost_debt


# ---------------------------------------------------------------------------
# ENDPOINT
# ---------------------------------------------------------------------------

def _rows_by_year(df, *keywords):
    """Return {column: value} for the first row whose label contains all keywords."""
    if df is None or getattr(df, "empty", True):
        return None
    for idx in df.index:
        label = str(idx).lower()
        if all(k in label for k in keywords):
            return {c: df.loc[idx, c] for c in df.columns}
    return None


def _finite(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


@app.get("/reverse-dcf")
def get_reverse_dcf(
    ticker: str = Query(...),
    market: str = Query("us"),
    advanced: bool = Query(False),
    risk_free_rate: Optional[float] = Query(None, description="Default: MARKET_INPUTS table"),
    equity_risk_premium: Optional[float] = Query(None, description="Default: MARKET_INPUTS table"),
    terminal_growth_rate: Optional[float] = Query(None, description="Default: rates table stable growth (India 5%, US 3%)"),
    projection_years: int = Query(10),
    # The DCF tab's other inputs (market_return wins over equity_risk_premium)
    market_return: Optional[float] = Query(None),
    beta_floor: float = Query(0.50),
    beta_ceiling: float = Query(2.50),
    margin_basis: Optional[str] = Query(None),
):
    """Reverse DCF on the SAME engine as the DCF tab (Dec 2026).

    Solves for the Year 1 revenue growth at which the DCF value per share
    equals today's price. Everything else (margin, working-capital drivers,
    maintenance + growth capex, WACC, equity bridge, growth fade to terminal)
    is exactly what the DCF tab uses, so the two tabs cannot disagree about
    the model, only about the growth rate.

    It used to run its own simplified model (beta 1.0 placeholder, a fixed
    1.5% debt spread, working capital as a % of revenue, terminal ROIC
    assumed at WACC + 3 points), so its numbers were not comparable with
    the DCF tab's."""
    try:
        _rf_t, _erp_t, _ = _market_inputs(market)
        rf_eff = risk_free_rate if risk_free_rate is not None else _rf_t
        mr_in = (market_return if market_return is not None
                 else (rf_eff + equity_risk_premium) if equity_risk_premium is not None else None)
        memo = {}
        base_kw = dict(ticker=ticker, market=market,
                       source=("fmp" if advanced else "auto"),
                       risk_free_rate=risk_free_rate, market_return=mr_in,
                       terminal_growth_rate=terminal_growth_rate,
                       projection_years=projection_years,
                       beta_floor=beta_floor, beta_ceiling=beta_ceiling,
                       margin_basis=margin_basis)

        base = _dcf_engine(memo=memo, **base_kw)
        if not isinstance(base, dict) or base.get("error"):
            return {"error": (base or {}).get("error", "DCF engine returned nothing"),
                    **({"not_applicable": base["not_applicable"]}
                       if isinstance(base, dict) and base.get("not_applicable") else {})}
        price = base.get("current_price")
        shares = base.get("shares_outstanding")
        if not price or price <= 0 or not shares:
            return {"error": "Current price or shares outstanding not available."}
        wacc = base["wacc"]
        tg_used = (base.get("derived_growth_rates") or {}).get("terminal_growth", terminal_growth_rate)
        observed = (base.get("assumptions_applied") or {}).get("revenue_growth", {}).get("raw_from_data")

        cache = {}

        def run(g, w=None):
            k = (round(g, 10), None if w is None else round(w, 10))
            if k not in cache:
                cache[k] = _dcf_engine(memo=memo, start_growth=g, wacc_override=w, **base_kw)
            return cache[k]

        def value_ps(g, w=None):
            r = run(g, w)
            if r.get("error"):
                return None
            return r["equity_value_dcf"] / shares

        LO, HI = -0.50, 1.50

        def solve(w=None):
            """Growth g with value_ps(g) = price, by bisection on [LO, HI].
            Returns (g or None, note)."""
            f_lo, f_hi = value_ps(LO, w), value_ps(HI, w)
            if f_lo is None or f_hi is None:
                return None, "the engine could not value the company at the growth bounds"
            f_lo -= price
            f_hi -= price
            if f_lo == 0:
                return LO, None
            if f_lo * f_hi > 0:
                side = "above" if f_lo > 0 and f_hi > 0 else "below"
                return None, (f"the DCF value is {side} today's price for every Year 1 growth "
                              f"rate from {LO:.0%} to {HI:.0%}, so no growth rate in that range "
                              f"explains the price")
            a, b, fa = LO, HI, f_lo
            for _ in range(60):
                m = (a + b) / 2
                fm = value_ps(m, w) - price
                if abs(fm) <= price * 0.0005 or (b - a) < 1e-5:
                    return m, None
                if (fm < 0) == (fa < 0):
                    a, fa = m, fm
                else:
                    b = m
            return (a + b) / 2, None

        implied, why_none = solve()
        notes = [
            "Same engine as the DCF tab: margin, working-capital drivers, maintenance + "
            "growth capex, WACC and equity bridge are the DCF tab's. Only Year 1 revenue "
            "growth is solved for; it fades to terminal growth as on the DCF tab.",
        ]
        if base.get("reliability_warning"):
            notes.append(f"DCF tab warning for this company: {base['reliability_warning']}")
        for w_ in base.get("data_quality_warnings") or []:
            notes.append(w_)

        scenarios, grid, path = [], [], []
        if implied is not None:
            for label, g in [("Bear (-5%)", implied - 0.05), ("Bear (-2%)", implied - 0.02),
                             ("Base (Implied)", implied),
                             ("Bull (+2%)", implied + 0.02), ("Bull (+5%)", implied + 0.05)]:
                v = value_ps(g)
                scenarios.append({
                    "scenario": label,
                    "growth_rate": round(g * 100, 2),
                    "implied_equity_value": round(v * shares, 0) if v is not None else None,
                    "intrinsic_per_share": round(v, 2) if v is not None else None,
                    "vs_current_price": (round((v - price) / price * 100, 1)
                                         if v is not None else None),
                })
            path = [round(x * 100, 2) for x in
                    ((run(implied).get("assumptions_applied") or {})
                     .get("growth_fade", {}).get("year_by_year") or [])]
            for dw in (-0.01, 0.0, 0.01):
                w = wacc + dw
                if w <= tg_used:
                    continue
                g_w = implied if dw == 0 else solve(w)[0]
                grid.append({"wacc": round(w * 100, 2),
                             "implied_growth_rate": (round(g_w * 100, 2)
                                                     if g_w is not None else None)})

        if implied is None:
            interpretation = f"No implied growth: {why_none}."
        elif implied > 0.15:
            interpretation = ("The market is pricing in HIGH growth expectations, so the stock may be "
                              "expensive unless growth materializes.")
        elif implied > 0.05:
            interpretation = "The market expects MODERATE growth, fairly valued if historical growth continues."
        else:
            interpretation = "The market expects LOW or NO growth, potential value opportunity if business improves."
        if implied is not None and observed is not None:
            interpretation += (f" For comparison, the company's own median revenue growth is "
                               f"{observed * 100:.1f}% a year.")

        return {
            "ticker": base.get("ticker"),
            "market": market,
            "data_source": base.get("data_source"),
            "method": ("Reverse DCF on the DCF tab's FCFF engine: the Year 1 revenue growth "
                       "at which the DCF value per share equals today's price"),
            "dcf_build": base.get("dcf_build"),
            "current_price": price,
            "implied_growth_rate": round(implied * 100, 2) if implied is not None else None,
            "observed_growth_rate": round(observed * 100, 2) if observed is not None else None,
            "dcf_value_at_observed_growth": base.get("intrinsic_value_per_share"),
            "dcf_verdict_at_observed_growth": base.get("verdict"),
            "wacc_used": round(wacc * 100, 2),
            "terminal_growth_rate": round(tg_used * 100, 2),
            "projection_years": projection_years,
            "growth_path": path,
            "interpretation": interpretation,
            "scenarios": scenarios,
            "grid": grid,
            "assumptions": {
                "risk_free_rate": (base.get("wacc_components") or {}).get("risk_free_rate"),
                "equity_risk_premium": (base.get("wacc_components") or {}).get("equity_risk_premium"),
                "beta": base.get("beta_used"),
                "cost_of_equity": base.get("cost_of_equity"),
                "cost_of_debt": base.get("cost_of_debt"),
                "tax_rate": base.get("avg_tax_rate_used"),
                "operating_margin": ((base.get("assumptions_applied") or {})
                                     .get("operating_margin", {}).get("used")),
                "capex_method": ((base.get("assumptions_applied") or {})
                                 .get("capex", {}).get("method")),
                "growth_search_range": f"{LO:.0%} to {HI:.0%}",
            },
            "sanity_checks_at_observed_growth": base.get("sanity_checks"),
            "notes": notes,
            "engine_evaluations": len(cache) + 1,
        }

    except Exception as e:
        return {"error": str(e)}
# ─────────────────────────────────────────────────────────────────────────────
#  /insider-transactions  - FMP for US, yfinance fallback for India
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/insider-transactions")
def get_insider_transactions(
    ticker: str = Query(...),
    market: str = Query("us"),
    limit: int = Query(20),
):
    try:
        resolved, use_fmp = resolve_ticker(ticker, market, False)

        # FMP insider trades
        data = fmp_get(f"/insider-trading/{resolved}", {"limit": limit})
        if not data or not isinstance(data, list):
            # yfinance fallback
            if not use_fmp:
                stock = yf.Ticker(resolved)
                holders = stock.insider_transactions
                if holders is not None and not holders.empty:
                    # Convert Timestamps to strings to avoid JSON serialization error
                    records = []
                    for _, row in holders.iterrows():
                        rec = {}
                        for k, v in row.items():
                            try:
                                rec[str(k)] = v.isoformat() if hasattr(v, 'isoformat') else (None if (isinstance(v, float) and math.isnan(v)) else v)
                            except Exception:
                                rec[str(k)] = str(v)
                        records.append(rec)
                    return {"source": "yfinance", "transactions": records}
            return {"error": "No insider transaction data available."}

        transactions = []
        for t in data:
            # FMP transactionType values: "P-Purchase", "S-Sale", "S-Sale+OE",
            # "A-Award", "M-Exempt", "G-Gift", "F-InKind", "D-Return"
            ttype = t.get("transactionType") or ""
            shares = t.get("securitiesTransacted") or 0
            price  = t.get("price") or 0
            transactions.append({
                "date":               t.get("transactionDate") or t.get("filingDate"),
                "insider_name":       t.get("reportingName"),
                "title":              t.get("typeOfOwner"),
                "transaction_type":   ttype,
                "shares":             shares,
                "price":              price,
                "value":              shares * price if (shares and price) else 0,
                "shares_owned_after": t.get("securitiesOwned"),
            })

        # Summary stats
        # FMP transactionType starts with "P-" for purchase, "S-" for sale
        buys  = [t for t in transactions if (t.get("transaction_type") or "").upper().startswith("P-")
                 or "purchase" in (t.get("transaction_type") or "").lower()]
        sells = [t for t in transactions if (t.get("transaction_type") or "").upper().startswith("S-")
                 or "sale" in (t.get("transaction_type") or "").lower()]
        buy_value  = sum(t.get("value") or 0 for t in buys)
        sell_value = sum(t.get("value") or 0 for t in sells)

        sentiment = "Bullish" if buy_value > sell_value * 1.5 else "Bearish" if sell_value > buy_value * 1.5 else "Neutral"

        return {
            "ticker":       resolved,
            "source":       "FMP",
            "total_transactions": len(transactions),
            "buy_count":    len(buys),
            "sell_count":   len(sells),
            "total_buy_value":  round(buy_value, 0),
            "total_sell_value": round(sell_value, 0),
            "insider_sentiment": sentiment,
            "transactions": transactions,
        }

    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
#  /institutional-holders  - FMP for all markets
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/institutional-holders")
def get_institutional_holders(
    ticker: str = Query(...),
    market: str = Query("us"),
    limit: int = Query(15),
):
    try:
        resolved, _ = resolve_ticker(ticker, market, False)

        data = fmp_get(f"/institutional-holder/{resolved}", {"limit": limit})
        if not data or not isinstance(data, list):
            return {"error": "No institutional holder data available from FMP."}

        holders = []
        for h in data:
            holders.append({
                "holder":          h.get("holder"),
                "shares":          h.get("shares"),
                "date_reported":   h.get("dateReported"),
                "change":          h.get("change"),
                "change_pct":      round(h.get("change") / h.get("shares") * 100, 2) if (h.get("shares") and h.get("shares") != 0 and h.get("change") is not None) else None,
            })

        total_shares = sum(float(h.get("shares") or 0) for h in holders)
        net_change   = sum(float(h.get("change") or 0) for h in holders)

        return {
            "ticker":              resolved,
            "source":              "FMP",
            "top_holders_count":   len(holders),
            "total_shares_held":   total_shares,
            "net_institutional_change": net_change,
            "institutional_trend": "Accumulating" if net_change > 0 else "Distributing",
            "holders":             holders,
        }

    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
#  /analyst-targets  - FMP analyst price targets & recommendations
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/analyst-targets")
def get_analyst_targets(
    ticker: str = Query(...),
    market: str = Query("us"),
):
    try:
        resolved, _ = resolve_ticker(ticker, market, False)

        # Price targets
        targets_data = fmp_get(f"/price-target/{resolved}", {"limit": 20})
        # Consensus
        consensus_data = fmp_get(f"/analyst-stock-recommendations/{resolved}", {"limit": 10})
        # Estimate summary
        estimates_data = fmp_get(f"/analyst-estimates/{resolved}", {"limit": 4})

        targets = []
        if isinstance(targets_data, list):
            for t in targets_data[:15]:
                pt = t.get("priceTarget") or t.get("adjPriceTarget")
                targets.append({
                    "published_date":   t.get("publishedDate"),
                    "analyst_company":  t.get("analystCompany"),
                    "analyst":          t.get("analyst"),
                    "price_target":     float(pt) if pt is not None else None,
                    "adj_price_target": t.get("adjPriceTarget"),
                    "news_title":       t.get("newsTitle"),
                    "news_url":         t.get("newsURL"),
                })

        # Aggregate consensus - filter None and zero values
        all_targets = [t["price_target"] for t in targets
                       if t.get("price_target") is not None and t["price_target"] > 0]
        consensus_target = round(sum(all_targets) / len(all_targets), 2) if all_targets else None

        recommendations = []
        if isinstance(consensus_data, list):
            for r in consensus_data[:8]:
                # FMP real field names (confirmed from FMP v3 docs):
                # analystRatingsStrongBuy, analystRatingsbuy (lowercase b), analystRatingsHold,
                # analystRatingsSell, analystRatingsStrongSell
                recommendations.append({
                    "date":         r.get("date"),
                    "strong_buy":   r.get("analystRatingsStrongBuy") or 0,
                    "buy":          r.get("analystRatingsbuy") or 0,
                    "hold":         r.get("analystRatingsHold") or 0,
                    "sell":         r.get("analystRatingsSell") or 0,
                    "strong_sell":  r.get("analystRatingsStrongSell") or 0,
                })

        # Latest recommendation tally
        latest_rec = recommendations[0] if recommendations else {}
        strong_buy  = latest_rec.get("strong_buy") or 0
        buy         = latest_rec.get("buy") or 0
        hold        = latest_rec.get("hold") or 0
        sell        = latest_rec.get("sell") or 0
        strong_sell = latest_rec.get("strong_sell") or 0
        total_analysts = strong_buy + buy + hold + sell + strong_sell
        bullish = strong_buy + buy
        bearish = sell + strong_sell
        consensus_rating = (
            "Strong Buy" if strong_buy > total_analysts * 0.4 else
            "Buy"        if bullish  > total_analysts * 0.5 else
            "Hold"       if hold     > total_analysts * 0.4 else
            "Sell"       if bearish  > total_analysts * 0.3 else
            "N/A"
        )

        # EPS estimates
        eps_estimates = []
        if isinstance(estimates_data, list):
            for e in estimates_data:
                # FMP real fields: estimatedEpsAvg (NOT estimatedEpsAverage),
                # estimatedRevenueAvg (NOT estimatedRevenueAverage)
                eps_estimates.append({
                    "date":              e.get("date"),
                    "estimated_eps_avg": e.get("estimatedEpsAvg") or e.get("estimatedEpsAverage"),
                    "estimated_eps_low": e.get("estimatedEpsLow"),
                    "estimated_eps_high": e.get("estimatedEpsHigh"),
                    "estimated_revenue_avg": e.get("estimatedRevenueAvg") or e.get("estimatedRevenueAverage"),
                    "number_analysts_eps":   e.get("numberAnalystEstimatedEps") or e.get("numberAnalystsEstimatedEps"),
                })

        return {
            "ticker":              resolved,
            "source":              "FMP",
            "consensus_price_target": consensus_target,
            "total_price_targets": len(targets),
            "consensus_rating":    consensus_rating,
            "analyst_breakdown": {
                "strong_buy": strong_buy, "buy": buy, "hold": hold,
                "sell": sell, "strong_sell": strong_sell,
                "total": total_analysts,
            },
            "price_targets":    targets,
            "recommendations":  recommendations,
            "eps_estimates":    eps_estimates,
        }

    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
#  /earnings-calendar  - earnings dates + surprise history via FMP
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/earnings-calendar")
def get_earnings_calendar(
    ticker: str = Query(...),
    market: str = Query("us"),
    limit: int = Query(8),
):
    try:
        resolved, _ = resolve_ticker(ticker, market, False)

        # Historical earnings surprises
        hist_data = fmp_get(f"/historical/earning_calendar/{resolved}", {"limit": limit})
        # FMP /earning_calendar?from=&to= returns ALL companies - filter by symbol after.
        # Safer: use /historical/earning_calendar/{ticker} and filter by date >= today.
        today_str = _date.today().isoformat()
        # upcoming = entries from historical calendar with date >= today
        upcoming_data = [e for e in hist_data if isinstance(e, dict)
                         and (e.get("date") or "") >= today_str]
        if not upcoming_data:
            # Try dedicated upcoming endpoint as last resort
            raw_up = fmp_get(f"/earning_calendar/{resolved}")
            if isinstance(raw_up, list):
                upcoming_data = [e for e in raw_up if (e.get("date") or "") >= today_str]

        history = []
        if isinstance(hist_data, list):
            for e in hist_data:
                actual  = e.get("eps")
                est     = e.get("epsEstimated")
                surprise_pct = None
                if actual is not None and est and est != 0:
                    surprise_pct = round(((actual - est) / abs(est)) * 100, 2)
                beat = None
                if actual is not None and est is not None:
                    beat = float(actual) >= float(est)

                history.append({
                    "date":              e.get("date"),
                    "eps_actual":        actual,
                    "eps_estimated":     est,
                    "surprise_pct":      surprise_pct,
                    "beat":              beat,
                    "revenue_actual":    e.get("revenue") or e.get("actualRevenue"),
                    "revenue_estimated": e.get("revenueEstimated") or e.get("estimatedRevenue"),
                    "fiscal_quarter":    e.get("period") or e.get("fiscalQuarter"),
                    "time":              e.get("time"),
                })

        # Compute beat rate
        beats = [h for h in history if h.get("beat") is True]
        beat_rate = round(len(beats) / len(history) * 100, 1) if history else None
        avg_surprise = None
        surprises = [h["surprise_pct"] for h in history if h.get("surprise_pct") is not None]
        if surprises:
            avg_surprise = round(sum(surprises) / len(surprises), 2)

        upcoming = []
        if isinstance(upcoming_data, list):
            for e in upcoming_data[:3]:
                upcoming.append({
                    "date":          e.get("date"),
                    "eps_estimated": e.get("epsEstimated"),
                    "time":          e.get("time"),
                    "fiscal_quarter": e.get("period"),
                })

        return {
            "ticker":           resolved,
            "source":           "FMP",
            "beat_rate_pct":    beat_rate,
            "avg_eps_surprise_pct": avg_surprise,
            "upcoming_earnings": upcoming,
            "earnings_history":  history,
        }

    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
#  /screener  - yfinance for India, FMP for US
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/screener")
def get_screener(
    tickers: str = Query(...),
    market: str = Query("us"),
    min_pe: float = Query(None), max_pe: float = Query(None),
    min_pb: float = Query(None), max_pb: float = Query(None),
    min_roe: float = Query(None), max_roe: float = Query(None),
    min_market_cap: float = Query(None), max_market_cap: float = Query(None),
    min_de: float = Query(None), max_de: float = Query(None),
    min_dividend_yield: float = Query(None), max_dividend_yield: float = Query(None),
    min_eps: float = Query(None), max_eps: float = Query(None),
    min_week_change: float = Query(None), max_week_change: float = Query(None),
):
    raw_tickers = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not raw_tickers:
        return {"error": "No valid tickers provided."}
    if len(raw_tickers) > 50:
        return {"error": "Maximum 50 tickers per request."}

    results = []

    def in_range(val, mn, mx):
        """Check if val falls within [mn, mx]. None bounds are ignored. None val passes."""
        if val is None: return True
        if mn is not None and val < mn: return False
        if mx is not None and val > mx: return False
        return True

    for raw in raw_tickers:
        resolved, use_fmp = resolve_ticker(raw, market, False)
        try:
            if use_fmp:
                # Use raw FMP profile (no balance sheet call) to avoid 100 API calls for 50 tickers
                raw = fmp_get(f"/profile/{resolved}")
                raw0 = raw[0] if isinstance(raw, list) and raw else {}
                current_price  = raw0.get("price")
                pe_ratio       = raw0.get("pe")
                pb_ratio       = raw0.get("priceToBookRatio")
                roe            = raw0.get("roe")
                market_cap     = raw0.get("mktCap")
                de_ratio       = raw0.get("debtToEquityRatio")
                dividend_yield = raw0.get("lastDiv")
                eps            = raw0.get("eps")
                week_change    = None  # FMP profile doesn't include 1-week change directly
            else:
                stock = yf.Ticker(resolved)
                info  = stock.info
                current_price  = info.get("currentPrice") or info.get("regularMarketPrice")
                pe_ratio       = info.get("trailingPE")
                pb_ratio       = info.get("priceToBook")
                roe            = info.get("returnOnEquity")
                market_cap     = info.get("marketCap")
                de_ratio       = info.get("debtToEquity")
                dividend_yield = info.get("dividendYield")
                eps            = info.get("trailingEps")
                week_change    = None
                try:
                    hist = stock.history(period="5d")
                    if hist is not None and len(hist) >= 2:
                        price_now  = float(hist["Close"].iloc[-1])
                        price_prev = float(hist["Close"].iloc[0])
                        if price_prev and price_prev != 0:
                            week_change = ((price_now - price_prev) / price_prev) * 100
                except Exception:
                    pass

            passed = all([
                in_range(pe_ratio,       min_pe,             max_pe),
                in_range(pb_ratio,       min_pb,             max_pb),
                in_range(roe,            min_roe,            max_roe),
                in_range(market_cap,     min_market_cap,     max_market_cap),
                in_range(de_ratio,       min_de,             max_de),
                in_range(dividend_yield, min_dividend_yield, max_dividend_yield),
                in_range(eps,            min_eps,            max_eps),
                in_range(week_change,    min_week_change,    max_week_change),
            ])

            results.append({
                "ticker":          resolved,
                "data_source":     "FMP" if use_fmp else "yfinance",
                "current_price":   current_price,
                "pe_ratio":        round(pe_ratio, 2)       if pe_ratio       is not None else None,
                "pb_ratio":        round(pb_ratio, 2)       if pb_ratio       is not None else None,
                "roe":             round(roe, 4)             if roe            is not None else None,
                "market_cap":      market_cap,
                "de_ratio":        round(de_ratio, 2)       if de_ratio       is not None else None,
                "dividend_yield":  round(dividend_yield, 4) if dividend_yield is not None else None,
                "eps":             round(eps, 2)             if eps            is not None else None,
                "week_change_pct": round(week_change, 2)    if week_change    is not None else None,
                "passed_filters":  passed,
            })

        except Exception as e:
            results.append({"ticker": resolved, "error": str(e), "passed_filters": False})

    passed_count = sum(1 for r in results if r.get("passed_filters"))
    return {
        "market":            market,
        "tickers_scanned":   len(results),
        "passed_count":      passed_count,
        "filters_applied": {
            "pe": [min_pe, max_pe], "pb": [min_pb, max_pb],
            "roe": [min_roe, max_roe], "market_cap": [min_market_cap, max_market_cap],
            "de": [min_de, max_de], "dividend_yield": [min_dividend_yield, max_dividend_yield],
            "eps": [min_eps, max_eps], "week_change_pct": [min_week_change, max_week_change],
        },
        "results": results,
    }


# ─────────────────────────────────────────────────────────────────────────────
#  /ipos  - unchanged (Indian IPOs via yfinance)
# ─────────────────────────────────────────────────────────────────────────────

# ── IPO TRACKER (paste into main.py, replacing /ipos) ────────────────────────
IPO_BUILD = "2026-07-27 (live NSE issues + measured listing base rates)"

# The old /ipos returned a hardcoded list of two 2021 IPOs (Zomato, Paytm)
# forever. This replaces it with live NSE data, plus the one thing this app
# can add that an IPO listing site cannot: the MEASURED base rate of what
# happened to recent IPOs after listing, computed from our own price history.
#
# The honest framing matters here more than anywhere else in the app. An IPO
# has no financial history in our store, so DCF, Quality and base rates by
# signature CANNOT be run on it. The app says so plainly rather than
# implying analysis it cannot do.

@app.get("/ipos")
def get_ipos(market: str = Query("india")):
    try:
        if market != "india":
            return {"market": market, "current": [], "upcoming": [],
                    "note": "IPO tracking currently covers NSE listings only."}

        from india_data_pipeline import _nse_get_json

        def safe(url):
            try:
                d = _nse_get_json(url)
                return d if isinstance(d, list) else (d.get("data") or [])
            except Exception:
                return []

        current  = safe("https://www.nseindia.com/api/ipo-current-issue")
        upcoming = safe("https://www.nseindia.com/api/all-upcoming-issues?category=ipo")

        def clean_current(r):
            return {
                "symbol":        r.get("symbol"),
                "company":       r.get("companyName") or r.get("issueName"),
                "price_band":    (f"{r.get('issuePrice')}" if r.get("issuePrice")
                                  else f"{r.get('minPrice','?')}–{r.get('maxPrice','?')}"),
                "lot_size":      r.get("lotSize") or r.get("bidLot"),
                "issue_start":   r.get("issueStartDate") or r.get("bidStartDate"),
                "issue_end":     r.get("issueEndDate") or r.get("bidEndDate"),
                "issue_size":    r.get("issueSize"),
                "status":        r.get("status") or "open",
                "subscription":  r.get("noOfTimesSubscribed") or r.get("subscriptionTimes"),
                "series":        r.get("series"),
            }

        def clean_upcoming(r):
            return {
                "symbol":      r.get("symbol"),
                "company":     r.get("companyName") or r.get("issueName"),
                "issue_start": r.get("issueStartDate") or r.get("bidStartDate"),
                "issue_end":   r.get("issueEndDate") or r.get("bidEndDate"),
                "price_band":  (f"{r.get('minPrice','?')}–{r.get('maxPrice','?')}"
                                if r.get("minPrice") else None),
                "issue_size":  r.get("issueSize"),
                "series":      r.get("series"),
            }

        cur_list = [clean_current(r) for r in current][:20]
        up_list  = [clean_upcoming(r) for r in upcoming][:20]

        return {
            "market": "india",
            "current": cur_list,
            "upcoming": up_list,
            "source": "NSE",
            "what_this_app_cannot_do": [
                "A company listing for the first time has no filing history in "
                "this app's store, so DCF, Quality grading and signature-based "
                "base rates cannot be run on it - there is nothing to compute "
                "them from.",
                "Subscription numbers show demand, not value. A heavily "
                "subscribed issue can still list below its offer price.",
                "Once a company has been listed for a few quarters and files "
                "results, it enters the normal universe and every tool applies.",
            ],
        }
    except Exception as e:
        return {"error": f"IPO fetch failed: {e}"}


@app.get("/ipos/base-rates")
def get_ipo_base_rates(market: str = Query("india"), months_back: int = Query(36)):
    """What actually happened to recent listings - measured from our own price
    history, not asserted.

    This is the part an IPO listing site cannot give you: whether recent IPOs
    as a group beat the market after listing, with the sample size attached.
    """
    try:
        from data_store import _conn
        import numpy as np

        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '90s'")
                # Companies whose price history STARTS recently are, in this
                # universe, effectively recent listings.
                cur.execute("""
                    SELECT ticker, MIN(date) AS first_seen, MAX(date) AS last_seen
                    FROM stock_signatures WHERE market = %s
                    GROUP BY ticker
                    HAVING MIN(date) > CURRENT_DATE - (%s || ' months')::interval
                       AND MIN(date) < CURRENT_DATE - INTERVAL '3 months'
                """, (market, months_back))
                recents = cur.fetchall()
                if not recents:
                    return {"market": market, "n_listings": 0,
                            "message": "No recent listings with enough history "
                                       "to measure yet."}

                tickers = [r[0] for r in recents]
                cur.execute("""SELECT ticker, date, price FROM stock_signatures
                               WHERE ticker = ANY(%s) ORDER BY ticker, date""",
                            (tickers,))
                prices = cur.fetchall()

                cur.execute("""SELECT ticker, date, price FROM stock_signatures
                               WHERE market = %s AND price IS NOT NULL""", (market,))
                allp = cur.fetchall()

        import pandas as pd
        pdf = pd.DataFrame(prices, columns=["ticker", "date", "price"])
        pdf["date"] = pd.to_datetime(pdf["date"])

        # Equal-weight benchmark from per-stock RETURNS (not average price -
        # averaging prices makes a new listing look like a market move)
        adf = pd.DataFrame(allp, columns=["ticker", "date", "price"])
        adf["date"] = pd.to_datetime(adf["date"])
        adf = adf.sort_values(["ticker", "date"])
        adf["ret"] = adf.groupby("ticker")["price"].pct_change()
        bench = (1 + adf.groupby("date")["ret"].mean().fillna(0)).cumprod()

        HORIZONS = {"1m": 4, "3m": 13, "6m": 26, "12m": 52}   # weeks
        out = {h: [] for h in HORIZONS}
        for tkr, g in pdf.groupby("ticker"):
            g = g.sort_values("date").reset_index(drop=True)
            if g.empty:
                continue
            p0, d0 = g["price"].iloc[0], g["date"].iloc[0]
            b0 = bench.get(d0)
            for h, wk in HORIZONS.items():
                if wk >= len(g) or not p0 or p0 <= 0:
                    continue
                p1, d1 = g["price"].iloc[wk], g["date"].iloc[wk]
                b1 = bench.get(d1)
                if b0 and b1 and b0 > 0:
                    out[h].append((p1 / p0 - 1) - (b1 / b0 - 1))

        horizons = {}
        for h, vals in out.items():
            n = len(vals)
            if n < 10:
                horizons[h] = {"n": n, "conclusion": "too few listings to measure"}
                continue
            a = np.array(vals)
            horizons[h] = {
                "n_listings": n,
                "median_excess_pct": round(float(np.median(a)) * 100, 1),
                "beat_market_pct": round(float((a > 0).mean()) * 100, 1),
                "p25_pct": round(float(np.percentile(a, 25)) * 100, 1),
                "p75_pct": round(float(np.percentile(a, 75)) * 100, 1),
            }

        return {
            "market": market,
            "n_listings": len(tickers),
            "window": f"listings in the last {months_back} months",
            "horizons": horizons,
            "caveats": [
                "Measured from the first price we hold, which is the listing "
                "week - not the IPO allotment price. It therefore measures the "
                "return of BUYING AT LISTING, not of receiving an allotment.",
                "Returns are excess versus an equal-weight market average.",
                "Only companies in this app's universe are included, so small "
                "listings that never entered an index are absent.",
                "A few dozen listings over three years is a small sample from "
                "one market regime. Treat it as context, not a rule.",
            ],
        }
    except Exception as e:
        return {"error": f"IPO base rates failed: {e}"}

# ── IPO POST-LISTING PERFORMANCE (paste into main.py, below /ipos/base-rates) ─
# Reads what ipo_tracker.py stored - fast, and makes no Yahoo or NSE calls.
#   /ipos/performance                 every tracked mainboard IPO + cohort stats
#   /ipos/performance?min_days=252    only IPOs listed at least a year

@app.get("/ipos/performance")
def get_ipo_performance(min_days: int = Query(0, ge=0),
                        include_sme: bool = Query(False)):
    try:
        from ipo_tracker import report_data
        return report_data(min_days=min_days, include_sme=include_sme)
    except Exception as e:
        return {"error": f"IPO performance unavailable: {e}. "
                         f"Run `python ipo_tracker.py run` first."}
# ─────────────────────────────────────────────────────────────────────────────
#  /commodities  - unchanged
# ─────────────────────────────────────────────────────────────────────────────

# ── COMMODITY EXPOSURE (paste into main.py, replacing /commodities) ──────────
COMMODITY_BUILD = "2026-07-27b (week-period alignment)"

# The old /commodities tab showed four spot prices. A gold price on a screen
# does not help you value anything. The question that actually matters for a
# stock app is: WHICH COMPANIES MOVE WITH WHICH COMMODITY - and that is
# measurable from price history rather than assumed from a sector label.
#
# Sector labels are a poor guide here. "Materials" contains both an aluminium
# smelter (highly exposed to LME) and a speciality chemicals firm (barely
# exposed). Regressing actual returns separates them.
#
# Every number is reported with its R² so weak relationships are visible as
# weak rather than presented with false confidence.

@app.get("/commodities")
def get_commodity_exposure(
    commodity: str = Query("crude", description="crude | gold | silver | natgas | copper"),
    market: str = Query("india"),
    min_r2: float = Query(0.10, description="Hide relationships weaker than this"),
    limit: int = Query(25),
):
    try:
        from data_store import _conn
        import pandas as pd
        import numpy as np
        import yfinance as yf

        SYMBOLS = {
            "crude":  ("CL=F", "Crude Oil (WTI)"),
            "gold":   ("GC=F", "Gold"),
            "silver": ("SI=F", "Silver"),
            "natgas": ("NG=F", "Natural Gas"),
            "copper": ("HG=F", "Copper"),
        }
        if commodity not in SYMBOLS:
            return {"error": f"Choose one of: {list(SYMBOLS)}"}
        sym, label = SYMBOLS[commodity]

        # ── Commodity weekly returns (signatures are weekly) ─────────────────
        try:
            hist = yf.Ticker(sym).history(period="5y", interval="1wk")
            if hist is None or hist.empty:
                return {"error": f"No price history available for {label} right now. "
                                 f"The commodity feed is upstream of this app and is "
                                 f"currently unavailable."}
            cmd = hist[["Close"]].rename(columns={"Close": "cmd"})
            cmd.index = pd.to_datetime(cmd.index).tz_localize(None).normalize()
            cmd["cmd_ret"] = cmd["cmd"].pct_change()
            # yfinance dates a weekly bar to the START of the week (Monday),
            # while our signatures are sampled on Fridays. Merging on the exact
            # date therefore matched ZERO rows and every stock was silently
            # skipped for insufficient overlap - which is why this returned an
            # empty list rather than an error. Align on the week itself.
            cmd["wk"] = cmd.index.to_period("W")
            cmd = cmd.reset_index(drop=True)[["wk", "cmd_ret"]].dropna()
            latest_price = float(hist["Close"].iloc[-1])
            wk_change = float(hist["Close"].pct_change().iloc[-1] * 100)
        except Exception as e:
            return {"error": f"Could not load {label} prices: {str(e)[:120]}"}

        # ── Stock weekly returns from our own store ──────────────────────────
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '90s'")
                cur.execute("""
                    SELECT s.ticker, s.date, s.price, c.name, c.sector
                    FROM stock_signatures s
                    JOIN companies c ON c.ticker = s.ticker
                    WHERE s.market = %s AND s.price IS NOT NULL
                """, (market,))
                rows = cur.fetchall()
        if not rows:
            return {"error": "No price signatures available. Run signature_engine.py backfill."}

        df = pd.DataFrame(rows, columns=["ticker", "date", "price", "name", "sector"])
        df["date"] = pd.to_datetime(df["date"]).dt.normalize()
        df = df.sort_values(["ticker", "date"])
        df["ret"] = df.groupby("ticker")["price"].pct_change()

        df["wk"] = df["date"].dt.to_period("W")
        merged = df.merge(cmd, on="wk", how="inner")
        merged = merged.dropna(subset=["ret", "cmd_ret"])
        if merged.empty:
            return {"error": "No overlapping weeks between the commodity series "
                             "and stored price history. The commodity feed may "
                             "have returned a different date range than expected."}

        results = []
        for tkr, g in merged.groupby("ticker"):
            if len(g) < 60:            # need ~15 months of overlap
                continue
            x, y = g["cmd_ret"].values, g["ret"].values
            vx = np.var(x)
            if vx == 0:
                continue
            beta = np.cov(x, y)[0][1] / vx
            corr = np.corrcoef(x, y)[0][1]
            r2 = corr ** 2
            if r2 < min_r2:
                continue
            results.append({
                "ticker": tkr.replace(".NS", ""),
                "name": g["name"].iloc[0],
                "sector": g["sector"].iloc[0],
                "beta_to_commodity": round(float(beta), 2),
                "r_squared": round(float(r2), 3),
                "direction": "moves with" if beta > 0 else "moves against",
                "weeks_measured": int(len(g)),
            })

        results.sort(key=lambda r: abs(r["beta_to_commodity"]), reverse=True)
        positive = [r for r in results if r["beta_to_commodity"] > 0][:limit]
        negative = [r for r in results if r["beta_to_commodity"] < 0][:limit]

        return {
            "diagnostics": {
                "weeks_of_commodity_data": int(len(cmd)),
                "stocks_with_enough_overlap": int(
                    merged.groupby("ticker").size().ge(60).sum()),
                "stocks_passing_r2": len(results),
            },
            "commodity": label,
            "symbol": sym,
            "latest_price": round(latest_price, 2),
            "weekly_change_pct": round(wk_change, 2),
            "market": market,
            "measured_over": "up to 5 years of weekly returns",
            "min_r2_applied": min_r2,
            "moves_with": positive,
            "moves_against": negative,
            "how_to_read": [
                f"Beta is how much a stock moves for a 1% move in {label}. "
                f"A beta of 0.6 means roughly 0.6% for every 1%.",
                "R² is how much of the stock's movement this commodity explains. "
                "Low R² means the relationship is weak even if beta looks large - "
                "which is why anything below the threshold is hidden rather than "
                "shown with false confidence.",
                "This is measured from actual returns, not inferred from the "
                "sector label. Two companies in the same sector can have very "
                "different exposure.",
                "Correlation is not causation, and these relationships change "
                "with a company's hedging policy, contract structure and mix.",
            ],
        }
    except Exception as e:
        return {"error": f"Commodity exposure failed: {e}"}


# ── PORTFOLIO COMMODITY EXPOSURE ─────────────────────────────────────────────
@app.get("/commodities/portfolio")
def get_portfolio_commodity_exposure(market: str = Query("india")):
    """The same measurement, aimed at what you actually own - so a crude spike
    tells you which of YOUR holdings is affected, not which of 500 stocks."""
    try:
        from data_store import _conn
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT ticker FROM holdings WHERE market = %s", (market,))
                held = [r[0] for r in cur.fetchall()]
        if not held:
            return {"holdings": [], "message":
                    "No holdings recorded. Add them with: "
                    "python portfolio.py add TICKER india QTY COST"}

        out = {}
        for c in ("crude", "gold", "copper", "natgas"):
            res = get_commodity_exposure(commodity=c, market=market,
                                         min_r2=0.10, limit=500)
            if "error" in res:
                continue
            for bucket in ("moves_with", "moves_against"):
                for row in res[bucket]:
                    full = row["ticker"] + (".NS" if market == "india" else "")
                    if full in held:
                        out.setdefault(row["ticker"], []).append({
                            "commodity": res["commodity"],
                            "beta": row["beta_to_commodity"],
                            "r_squared": row["r_squared"],
                        })
        return {
            "market": market,
            "holdings_with_exposure": out,
            "note": ("Only relationships explaining at least 10% of a stock's "
                     "movement are shown. Holdings absent from this list have no "
                     "measurable commodity exposure over the period."),
        }
    except Exception as e:
        return {"error": f"Portfolio exposure failed: {e}"}


# ─────────────────────────────────────────────────────────────────────────────
#  /ai-verdict  - with competitor comparison + all new data sources
# ─────────────────────────────────────────────────────────────────────────────

# ── AI VERDICT (hardened drop-in) ─────────────────────────────────────────────
# ── AI VERDICT (paste into main.py, replacing the existing /ai-verdict) ──────
AI_VERDICT_BUILD = "2026-09-26 (reads news_events; gpt-oss models)"
#
# Two changes from the previous version:
#
# 1. It now reads the app's OWN news_events table. Previously news_fed was
#    always [], the prompt said "never invent headlines - leave
#    recent_headlines empty", and management_guidance was hardcoded to
#    {"capex": "N/A", "revenue": "N/A", "expansion": "N/A"} in the template.
#    So the N/A values were not a data failure - the prompt was asking for
#    them. With ~5,000 NSE announcements and ~400 US 8-K events already
#    stored, there is real material to work from.
#
# 2. The Groq model chain is updated. llama-3.3-70b-versatile and
#    llama-3.1-8b-instant moved to Enterprise-only tiers and now return 404
#    for standard accounts; gemma2-9b-it was decommissioned outright.

class AIVerdictRequest(BaseModel):
    ticker: str
    market: str = "us"
    dcf_result: dict = {}


_GROQ_MODELS = [
    "openai/gpt-oss-120b",   # primary - best synthesis quality
    "openai/gpt-oss-20b",    # faster fallback
    "qwen/qwen3.8-27b",      # last resort, different family
]


def _recent_events(ticker: str, market: str, days: int = 180, limit: int = 14):
    """Corporate filings for this company from our own store.

    Red flags first, then everything else by recency, so a limited prompt
    budget is spent on what matters rather than on routine disclosures.
    """
    try:
        from data_store import _conn
        t = ticker.upper()
        if market.lower() == "india" and not t.endswith(".NS"):
            t += ".NS"
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '20s'")
                cur.execute("""
                    SELECT event_date, category, severity, headline
                    FROM news_events
                    WHERE ticker = %s
                      AND event_date >= CURRENT_DATE - (%s || ' days')::interval
                    ORDER BY
                      CASE severity WHEN 'red_flag' THEN 0 WHEN 'watch' THEN 1
                                    WHEN 'positive' THEN 2 ELSE 3 END,
                      event_date DESC
                    LIMIT %s
                """, (t, days, limit))
                return cur.fetchall()
    except Exception:
        return []


def _governance_snapshot(ticker: str, market: str):
    """Promoter holding and encumbrance - facts the model should not have to
    infer from headlines."""
    if market.lower() != "india":
        return None
    try:
        from data_store import _conn
        t = ticker.upper()
        if not t.endswith(".NS"):
            t += ".NS"
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT quarter_end, promoter_pct, pledged_pct
                               FROM shareholding WHERE ticker = %s
                               ORDER BY quarter_end DESC LIMIT 2""", (t,))
                rows = cur.fetchall()
        if not rows:
            return None
        out = {"as_of": str(rows[0][0]), "promoter_pct": rows[0][1],
               "encumbered_pct": rows[0][2]}
        if len(rows) > 1 and rows[0][1] is not None and rows[1][1] is not None:
            out["promoter_change_pp"] = round(rows[0][1] - rows[1][1], 2)
        return out
    except Exception:
        return None


@app.post("/ai-verdict")
def ai_verdict(req: AIVerdictRequest):
    try:
        api_key = os.environ.get("GROQ_API_KEY", "")
        if not api_key:
            return {"error": "AI Verdict unavailable: GROQ_API_KEY not configured."}

        d = req.dcf_result or {}
        assumptions = d.get("assumptions_applied") or {}

        # A stale DCF is worse than none: the frontend caches the last DCF run
        # and posts it here, so after a redeploy this endpoint can silently
        # analyse numbers the current model would no longer produce. That is
        # what made a WACC of 5.60% appear for RELIANCE when the live model
        # cannot go below about 6.5% for it. The DCF now stamps its build, so
        # an unstamped or mismatched result is flagged rather than trusted.
        dcf_build = d.get("dcf_build")
        stale_note = None
        if d and not dcf_build:
            stale_note = ("This DCF result predates the current model version "
                          "(no build stamp). Re-run the DCF tab before relying "
                          "on the figures below.")
        elif dcf_build and "DCF_BUILD" in globals() and dcf_build != DCF_BUILD:
            stale_note = (f"This DCF result came from build {dcf_build}; the "
                          f"server is now on {DCF_BUILD}. Re-run the DCF tab.")

        summary = {
            "ticker":          req.ticker,
            "market":          req.market,
            "current_price":   d.get("current_price"),
            "intrinsic_value": d.get("intrinsic_value_per_share"),
            "upside_pct":      d.get("upside_downside_pct") or d.get("upside_pct"),
            "verdict":         d.get("verdict"),
            "wacc":            d.get("wacc"),
            "growth_rates":    d.get("derived_growth_rates"),
            "operating_margin": (assumptions.get("operating_margin") or {}).get("used"),
            "margin_history":   (assumptions.get("operating_margin") or {}).get("historical_range"),
            "beta":             (assumptions.get("beta") or {}).get("used"),
            "beta_r2":          (assumptions.get("beta") or {}).get("regression_r2"),
            "data_source":     d.get("data_source"),
            "warning":         d.get("reliability_warning"),
            "wacc_components": d.get("wacc_components"),
        }

        events = _recent_events(req.ticker, req.market)
        if events:
            ev_lines, red_flags = [], []
            for ev_date, cat, sev, headline in events:
                mark = {"red_flag": "[RED FLAG]", "watch": "[WATCH]",
                        "positive": "[POSITIVE]"}.get(sev, "")
                line = f"{ev_date} {mark} ({cat}) {headline[:180]}"
                ev_lines.append(line)
                if sev == "red_flag":
                    red_flags.append(f"{cat} on {ev_date}")
            news_block = "\n".join(ev_lines)
            news_fed = ev_lines[:6]
        else:
            news_block = ("No corporate filings recorded for this company in the "
                          "last 180 days.")
            news_fed, red_flags = [], []

        gov = _governance_snapshot(req.ticker, req.market)
        gov_block = json.dumps(gov) if gov else "Not available."

        prompt = f"""You are an equity analyst. Give a balanced verdict on this
company using the DCF output and the corporate filings below. Respond with ONLY
a JSON object, no markdown.

{{
  "verdict": "<one line: overall stance>",
  "confidence": "<High|Medium|Low> - <one-line reason>",
  "summary": "<3-4 sentence balanced analysis of the valuation>",
  "bull_case": "<2-3 sentences: the strongest case for upside>",
  "bear_case": "<2-3 sentences: the strongest case for downside>",
  "news_sentiment": "<Positive|Neutral|Negative> - <one line, based ONLY on the filings listed>",
  "management_guidance": {{
     "capex":     "<capex guidance IF a filing below states it, else N/A>",
     "revenue":   "<revenue guidance IF a filing below states it, else N/A>",
     "expansion": "<expansion or strategic plans IF a filing below states it, else N/A>"
  }},
  "governance_note": "<one line on promoter holding / encumbrance, or N/A>",
  "key_risks": ["<risk 1>", "<risk 2>", "<risk 3>"],
  "recent_headlines": ["<up to 4 of the most material filings below, verbatim>"]
}}

Rules:
- Be specific to the numbers given.
- recent_headlines must be copied from the CORPORATE FILINGS section. Never
  invent one. If that section says none were recorded, return an empty list.
- management_guidance must come from those filings only. Write "N/A" for
  anything not stated there - do not infer it from the sector or the DCF.
- If a reliability warning is present, lead with caution.
- If any filing is marked [RED FLAG], it must appear in key_risks.
- A low beta R-squared means beta is a weak descriptor for this company;
  mention it if it is below 0.3.

DCF DATA:
{json.dumps(summary)}

GOVERNANCE (from quarterly shareholding filings):
{gov_block}

CORPORATE FILINGS (last 180 days, most serious first):
{news_block}"""

        last_err = None
        for model in _GROQ_MODELS:
            try:
                with httpx.Client(timeout=45.0) as client:
                    resp = client.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {api_key}"},
                        json={"model": model,
                              "max_completion_tokens": 1100,
                              "temperature": 0.3,
                              "response_format": {"type": "json_object"},
                              "messages": [
                                  {"role": "system",
                                   "content": "Respond with valid JSON only."},
                                  {"role": "user", "content": prompt}]},
                    )
                if resp.status_code == 200:
                    text = (resp.json().get("choices") or [{}])[0] \
                        .get("message", {}).get("content", "")
                    try:
                        parsed = json.loads(text)
                    except Exception:
                        last_err = f"{model}: non-JSON reply"
                        continue

                    parsed.setdefault("verdict", "No verdict generated.")
                    parsed.setdefault("confidence", "Low")
                    parsed.setdefault("summary", "Analysis not available.")
                    parsed.setdefault("bull_case", "")
                    parsed.setdefault("bear_case", "")
                    parsed.setdefault("news_sentiment", "-")
                    parsed.setdefault("governance_note", "N/A")
                    if not isinstance(parsed.get("management_guidance"), dict):
                        parsed["management_guidance"] = {}
                    parsed.setdefault("key_risks", [])
                    parsed.setdefault("recent_headlines", [])

                    # The model can still hallucinate a headline. Anything not
                    # traceable to a stored filing is dropped rather than shown.
                    if events:
                        stored = [h for (_, _, _, h) in events]
                        parsed["recent_headlines"] = [
                            h for h in parsed["recent_headlines"]
                            if any(h[:40].lower() in s.lower() or
                                   s[:40].lower() in h.lower() for s in stored)
                        ][:4]
                    else:
                        parsed["recent_headlines"] = []

                    company_name, sector = req.ticker.upper(), "-"
                    try:
                        from data_store import get_from_store
                        stored_co = get_from_store(req.ticker, req.market)
                        if stored_co:
                            company_name = stored_co[0].get("longName") or company_name
                            sector       = stored_co[0].get("sector") or sector
                    except Exception:
                        pass

                    if stale_note:
                        parsed["stale_warning"] = stale_note

                    return {"ai_verdict":    parsed,
                            "stale_warning": stale_note,
                            "model_used":    model,
                            "ticker":        req.ticker.upper(),
                            "company_name":  company_name,
                            "sector":        sector,
                            "current_price": d.get("current_price"),
                            "news_fed":      news_fed,
                            "red_flags_found": red_flags,
                            "events_available": len(events)}
                last_err = f"{model}: HTTP {resp.status_code} {resp.text[:120]}"
            except Exception as e:
                last_err = f"{model}: {e}"

        return {"error": f"AI Verdict temporarily unavailable ({last_err})."}

    except Exception as e:
        return {"error": f"AI Verdict failed: {e}"}

# ── QUALITY & MOAT SCORE + RED-FLAG CHECKLIST (paste into main.py) ────────────
# v2: year-keyed joins (no positional misalignment), 3-state FCF flag,
# net-margin fallback for financials.

@app.get("/quality")
def get_quality(
    ticker: str = Query(...),
    market: str = Query("us"),
    source: str = Query("auto"),
):
    try:
        info, income_df, balance_df, cashflow_df, data_source = get_company_data(
            ticker=ticker, market=market, source=source
        )

        def series(df, *keywords, n=6):
            """{year_str: value} for the first fuzzy-matched row."""
            if df is None or df.empty:
                return {}
            for idx in df.index:
                if all(k.lower() in idx.lower() for k in keywords):
                    out = {}
                    for col in df.columns[:n]:
                        try:
                            yr = str(col.year)
                        except Exception:
                            yr = str(col)
                        try:
                            v = float(df.loc[idx, col])
                            if v == v:
                                out[yr] = v
                        except Exception:
                            pass
                    return out
            return {}

        def joined(a: dict, b: dict):
            """[(year, a_val, b_val)] for common years, newest first."""
            common = sorted(set(a) & set(b), reverse=True)
            return [(y, a[y], b[y]) for y in common]

        def newest(d: dict):
            if not d:
                return None
            return d[sorted(d, reverse=True)[0]]

        def desc_values(d: dict):
            return [d[y] for y in sorted(d, reverse=True)]

        revenue  = series(income_df, "total revenue")
        ni       = series(income_df, "net income")
        expenses = series(income_df, "total expenses")
        interest = series(income_df, "interest", "expense")
        depr     = series(income_df, "depreciation") or series(cashflow_df, "depreciation")
        equity   = series(balance_df, "stockholders equity") or series(balance_df, "total equity")
        debt     = series(balance_df, "total debt")
        ocf      = series(cashflow_df, "operating cash flow")
        capex    = series(cashflow_df, "capital expenditure")

        years_used = len(revenue)
        if years_used < 2:
            return {"error": "Insufficient multi-year data for quality scoring.",
                    "data_source": data_source}

        sector       = info.get("sector") or "Unknown"
        is_financial = sector in ("Financial Services", "Financials", "Banking")
        caveats = []

        # ── Component 1: ROE consistency (25) ────────────────────────────────
        roe_pairs = [(y, n_ / e) for y, n_, e in joined(ni, equity) if e]
        roe_score, roe_detail = 0, "insufficient data"
        if roe_pairs:
            vals   = [r for _, r in roe_pairs]
            avg    = sum(vals) / len(vals)
            steady = sum(1 for r in vals if r >= 0.12) / len(vals)
            roe_score  = max(0, min(25, round(min(avg / 0.15, 1.0) * 15 + steady * 10)))
            roe_detail = (f"avg ROE {avg*100:.1f}% over {len(vals)} yrs; "
                          f"{steady*100:.0f}% of years above 12%")

        # ── Component 2: Margin stability (20) ───────────────────────────────
        margin_label = "operating margin"
        margin_pairs = [(y, (r - e) / r) for y, r, e in joined(revenue, expenses) if r]
        if len(margin_pairs) < 2:
            # Financials (and any co. missing expenses): net-margin fallback
            margin_pairs = [(y, n_ / r) for y, r, n_ in joined(revenue, ni) if r]
            margin_label = "net margin"
            if is_financial:
                caveats.append("Margin component uses net margin (bank format "
                               "lacks operating-expense line).")
        m_score, m_detail = 0, "insufficient data"
        margins_desc = [m for _, m in margin_pairs]  # already newest-first
        if len(margins_desc) >= 2:
            avg_m  = sum(margins_desc) / len(margins_desc)
            spread = max(margins_desc) - min(margins_desc)
            stability = max(0.0, 1.0 - spread / max(abs(avg_m), 0.05) / 2)
            m_score  = max(0, min(20, round(min(max(avg_m, 0) / 0.15, 1.0) * 10 + stability * 10)))
            m_detail = (f"avg {margin_label} {avg_m*100:.1f}%; range "
                        f"{min(margins_desc)*100:.1f}%–{max(margins_desc)*100:.1f}%")

        # ── Component 3: Cash conversion (15) ────────────────────────────────
        conv = [o / n_ for _, o, n_ in joined(ocf, ni) if n_ and n_ > 0]
        c_score, c_detail = 0, "cash flow data unavailable"
        if conv:
            avg_conv = sum(conv) / len(conv)
            c_score  = round(min(max(avg_conv, 0) / 0.9, 1.0) * 15)
            c_detail = (f"operating cash flow averages {avg_conv*100:.0f}% of net "
                        f"income across {len(conv)} matched years")
        else:
            caveats.append("Cash conversion unscored - OCF not available.")

        # ── Component 4: Balance-sheet strength (20) ─────────────────────────
        b_score, b_detail = 0, "insufficient data"
        de_now = cover_now = None
        de_j = joined(debt, equity)
        if de_j and de_j[0][2]:
            de_now = de_j[0][1] / de_j[0][2]
        cov_j = joined(ni, interest)
        if cov_j and cov_j[0][2]:
            cover_now = (cov_j[0][1] + cov_j[0][2]) / cov_j[0][2]
        if is_financial:
            b_score  = 12
            b_detail = "financial-sector: leverage metrics not comparable; neutral score"
            caveats.append("Financial-sector company - D/E and coverage excluded from scoring.")
        else:
            s = 0
            if de_now is not None:
                s += 10 if de_now < 0.5 else 7 if de_now < 1.0 else 3 if de_now < 2.0 else 0
            if cover_now is not None:
                s += 10 if cover_now > 8 else 7 if cover_now > 4 else 3 if cover_now > 2 else 0
            elif de_now is not None and de_now < 0.1:
                s += 8
            b_score  = min(20, s)
            b_detail = (f"D/E {de_now:.2f}" if de_now is not None else "D/E n/a") + \
                       (f"; interest coverage ~{cover_now:.1f}x" if cover_now is not None else "")

        # ── Component 5: Growth quality (20) ─────────────────────────────────
        g_score, g_detail = 0, "insufficient data"
        rev_desc = desc_values(revenue)
        ni_desc  = desc_values(ni)
        if len(rev_desc) >= 3 and rev_desc[-1] > 0:
            yrs  = len(rev_desc) - 1
            cagr = (rev_desc[0] / rev_desc[-1]) ** (1 / yrs) - 1
            up_years   = sum(1 for i in range(yrs) if rev_desc[i] > rev_desc[i + 1])
            steadiness = up_years / yrs
            lever = 0
            if len(ni_desc) >= 3 and ni_desc[-1] > 0 and ni_desc[0] > 0:
                ni_cagr = (ni_desc[0] / ni_desc[-1]) ** (1 / (len(ni_desc) - 1)) - 1
                lever = 5 if ni_cagr >= cagr else 2
            g_score  = max(0, min(20, round(min(max(cagr, 0) / 0.12, 1.0) * 10 + steadiness * 5 + lever)))
            g_detail = f"revenue CAGR {cagr*100:.1f}%; grew in {up_years}/{yrs} years"

        quality_score = roe_score + m_score + c_score + b_score + g_score
        grade = ("A" if quality_score >= 80 else "B" if quality_score >= 65
                 else "C" if quality_score >= 50 else "D" if quality_score >= 35 else "F")

        # ── Munger Red-Flag Checklist ────────────────────────────────────────
        flags = []
        def flag(name, status, detail):
            flags.append({"check": name, "status": status, "detail": detail})

        if not is_financial:
            if cover_now is not None:
                flag("Interest coverage above 2x",
                     "pass" if cover_now > 2 else "fail", f"~{cover_now:.1f}x")
            else:
                flag("Interest coverage above 2x", "na", "interest expense not reported")
            if de_now is not None:
                flag("Debt/Equity below 2x",
                     "pass" if de_now < 2 else "fail", f"{de_now:.2f}")
        else:
            flag("Leverage checks", "na", "not comparable for financial-sector companies")

        fcf_j = [(y, o - abs(cx)) for y, o, cx in joined(ocf, capex)]
        if fcf_j:
            neg, tot = sum(1 for _, f_ in fcf_j if f_ < 0), len(fcf_j)
            status = ("pass" if neg * 2 < tot else
                      "warn" if neg * 2 == tot else "fail")
            flag("Free cash flow positive in most years", status,
                 f"negative FCF in {neg}/{tot} matched years")
        else:
            flag("Free cash flow positive in most years", "na", "OCF/capex not available")

        if conv:
            avg_conv = sum(conv) / len(conv)
            flag("Earnings backed by cash (OCF ≥ 50% of NI)",
                 "pass" if avg_conv >= 0.5 else "fail", f"avg {avg_conv*100:.0f}%")

        if len(rev_desc) >= 3:
            declining = rev_desc[0] < rev_desc[1] < rev_desc[2]
            flag("Revenue not in multi-year decline",
                 "fail" if declining else "pass",
                 "declined 2+ consecutive years" if declining else "no sustained decline")

        eq_desc = desc_values(equity)
        if len(eq_desc) >= 2 and ni_desc:
            shrinking_bad = eq_desc[0] < eq_desc[-1] and ni_desc[0] < 0
            flag("Equity base not eroding through losses",
                 "fail" if shrinking_bad else "pass",
                 "equity shrinking while loss-making" if shrinking_bad else "intact")

        if len(margins_desc) >= 3:
            collapse = margins_desc[0] < max(margins_desc) * 0.7 and max(margins_desc) > 0
            flag("No margin collapse from peak",
                 "warn" if collapse else "pass",
                 f"current {margins_desc[0]*100:.1f}% vs peak {max(margins_desc)*100:.1f}%"
                 if collapse else "margins near historical range")

        # ── Promoter holding trend (India) ───────────────────────────────
        # NSE's public feed publishes promoter/public percentages but NOT the
        # pledged percentage (verified against the live API - pledging appears
        # only in the quarterly shareholding-pattern PDFs). So this tracks
        # what is actually available: the direction of promoter ownership.
        # A promoter stake that keeps falling is a governance signal in its
        # own right, and it is not measured anywhere else in the app.
        if market.lower() == "india":
            try:
                from data_store import _conn as _shconn
                _t = ticker.upper()
                if not _t.endswith(".NS"):
                    _t += ".NS"
                with _shconn() as _shc:
                    with _shc.cursor() as _shcur:
                        _shcur.execute("""SELECT quarter_end, promoter_pct
                                          FROM shareholding
                                          WHERE ticker = %s AND promoter_pct IS NOT NULL
                                          ORDER BY quarter_end DESC LIMIT 6""", (_t,))
                        _shrows = _shcur.fetchall()
            except Exception:
                _shrows = []

            if len(_shrows) >= 2:
                _now, _then = _shrows[0][1], _shrows[-1][1]
                _chg = _now - _then
                _quarters = len(_shrows)
                if _chg <= -3:
                    _st = "fail"
                elif _chg <= -1:
                    _st = "warn"
                else:
                    _st = "pass"
                flag("Promoter holding not declining", _st,
                     f"{_now:.2f}% now vs {_then:.2f}% {_quarters} quarters ago "
                     f"({_chg:+.2f}pp)")
            elif _shrows:
                flag("Promoter holding not declining", "na",
                     f"only one quarter on record ({_shrows[0][1]:.2f}%) - "
                     f"trend needs at least two")
            else:
                flag("Promoter holding not declining", "na",
                     "shareholding data not fetched yet - "
                     "run: python news_engine.py shareholding")

            # Encumbrance, now available exactly from the shareholding-pattern
            # XBRL. Covers pledges, non-disposal undertakings and other
            # encumbrances together - Vedanta reports zero pledges but real
            # NDUs, and treating only "pledge" as the risk would miss that.
            try:
                with _shconn() as _pc:
                    with _pc.cursor() as _pcur:
                        _pcur.execute("""SELECT quarter_end, pledged_pct,
                                                encumbrance_declared
                                         FROM shareholding
                                         WHERE ticker = %s
                                           AND (pledged_pct IS NOT NULL
                                                OR encumbrance_declared IS NOT NULL)
                                         ORDER BY quarter_end DESC LIMIT 4""", (_t,))
                        _plrows = _pcur.fetchall()
            except Exception:
                _plrows = []

            if _plrows and _plrows[0][1] is None and _plrows[0][2]:
                # The filing declares encumbrance but reports no percentage.
                # Saying "0%" here would contradict the company's own
                # disclosure, so the honest output is that it exists but is
                # unquantified in the filing.
                flag("Promoter shares not encumbered", "warn",
                     f"encumbrance declared in the {_plrows[0][0]} filing, but "
                     f"no percentage is reported in it - check the filing directly")
            elif _plrows and _plrows[0][1] is not None:
                _pl = _plrows[0][1]
                _pst = "pass" if _pl < 5 else "warn" if _pl < 25 else "fail"
                _ptrend = ""
                if len(_plrows) > 1 and _plrows[1][1] is not None:
                    _pchg = _pl - _plrows[1][1]
                    if abs(_pchg) >= 1:
                        _ptrend = (f", {'up' if _pchg > 0 else 'down'} "
                                   f"{abs(_pchg):.1f}pp from prior quarter")
                        if _pchg > 0 and _pl >= 10:
                            _pst = "fail"
                flag("Promoter shares not encumbered", _pst,
                     f"{_pl:.2f}% encumbered (pledge, non-disposal undertaking "
                     f"or other) as of {_plrows[0][0]}{_ptrend}")
            else:
                flag("Promoter shares not encumbered", "na",
                     "shareholding data not fetched yet - "
                     "run: python news_engine.py shareholding")
        else:
            flag("Promoter share pledging", "na",
                 "applies to Indian listings only")

        fail_count = sum(1 for f_ in flags if f_["status"] == "fail")

        # ── Owner Earnings (Buffett 1986) ────────────────────────────────────
        owner = None
        shares = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
        ni_now = newest(ni)
        if ni_now is not None and shares:
            d0 = newest(depr) or 0
            cx_vals = sorted(abs(v) for v in capex.values())
            maint_capex = cx_vals[len(cx_vals) // 2] if cx_vals else d0
            oe = ni_now + d0 - maint_capex
            r, g_ = 0.10, 0.03
            if oe > 0:
                owner = {"owner_earnings": round(oe, 0),
                         "per_share_value": round(oe * (1 + g_) / (r - g_) / shares, 2),
                         "assumptions": {"discount": r, "growth": g_,
                                         "maint_capex": "median capex (proxy)"}}
            else:
                owner = {"owner_earnings": round(oe, 0), "per_share_value": None,
                         "note": "negative owner earnings - capex exceeds NI + depreciation"}

        caveats.append(f"Scored on {years_used} years of data; "
                       "longer histories give stronger signals.")

        return {
            "ticker":        ticker.upper(),
            "market":        market,
            "sector":        sector,
            "data_source":   data_source,
            "quality_score": quality_score,
            "grade":         grade,
            "components": {
                "roe_consistency":  {"score": roe_score, "max": 25, "detail": roe_detail},
                "margin_stability": {"score": m_score,  "max": 20, "detail": m_detail},
                "cash_conversion":  {"score": c_score,  "max": 15, "detail": c_detail},
                "balance_sheet":    {"score": b_score,  "max": 20, "detail": b_detail},
                "growth_quality":   {"score": g_score,  "max": 20, "detail": g_detail},
            },
            "red_flags":      flags,
            "red_flag_count": fail_count,
            "owner_earnings": owner,
            "years_used":     years_used,
            "caveats":        caveats,
        }
    except Exception as e:
        return {"error": str(e)}

# ── BASE RATES ENDPOINT (paste into main.py) ─────────────────────────────────
# Serves historical base rates: "what happened to stocks that looked like this
# one does today?" Reads pre-computed signatures from the store - no heavy
# computation at request time.
#
# Honest by construction: excess returns vs an equal-weight market proxy
# (so a bull market can't masquerade as signal), independent episodes only
# (60-day separation), and refusal to conclude below 15 episodes.

@app.get("/baserates")
def get_base_rates(
    ticker: str = Query(...),
    market: str = Query("us"),
    band: int = Query(7, description="± percentile band width for matching"),
):
    try:
        from data_store import _conn
        import numpy as np
        import pandas as pd

        MIN_EPISODES    = 15
        MIN_EPISODE_GAP = 12        # weeks (~60 trading days)
        MAX_SELECTIVITY = 0.15
        # Signatures are sampled WEEKLY, so these offsets are in WEEKS, not
        # trading days. Using trading-day counts against a weekly series
        # would silently make every horizon five times longer than its label.
        HORIZONS = {"1m": 4, "3m": 13, "6m": 26, "12m": 52}

        raw = ticker.upper()
        if market.lower() == "india" and not raw.endswith(".NS"):
            raw += ".NS"

        # ── 1. This stock's current signature ────────────────────────────────
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT date, rank_vs_200dma, rank_from_high,
                                      rank_from_low, rank_mom_3m, rank_mom_12m,
                                      rank_volatility, price
                               FROM stock_signatures WHERE ticker = %s
                               ORDER BY date DESC LIMIT 1""", (raw,))
                row = cur.fetchone()
        if not row:
            return {"error": f"No price-signature history available for {raw}. "
                             f"Base rates require at least 200 trading days of "
                             f"price history in the store."}

        sig_date, r200, rhigh, rlow, m3, m12, rvol, price = row
        signature = {
            "as_of": str(sig_date),
            "price": price,
            "percentiles": {
                "vs_200dma":      round(r200, 0) if r200 is not None else None,
                "from_52wk_high": round(rhigh, 0) if rhigh is not None else None,
                "from_52wk_low":  round(rlow, 0) if rlow is not None else None,
                "momentum_3m":    round(m3, 0) if m3 is not None else None,
                "momentum_12m":   round(m12, 0) if m12 is not None else None,
                "volatility":     round(rvol, 0) if rvol is not None else None,
            },
        }

        if r200 is None or rlow is None or m12 is None:
            return {"error": "Signature incomplete for this stock - "
                             "insufficient price history.",
                    "signature": signature}

        # ── 2. Find matching historical days ─────────────────────────────────
        def bnd(v):
            return (max(0, v - band), min(100, v + band))

        flo, fhi = bnd(rlow)
        dlo, dhi = bnd(r200)
        mlo, mhi = bnd(m12)

        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '120s'")
                cur.execute("SELECT COUNT(*) FROM stock_signatures")
                total_days = cur.fetchone()[0]
                cur.execute("""
                    SELECT ticker, date FROM stock_signatures
                    WHERE market = %s
                      AND rank_from_low  BETWEEN %s AND %s
                      AND rank_vs_200dma BETWEEN %s AND %s
                      AND rank_mom_12m   BETWEEN %s AND %s
                """, (market, flo, fhi, dlo, dhi, mlo, mhi))
                matches = cur.fetchall()

        if not matches:
            return {"signature": signature,
                    "error": "No comparable historical setups found."}

        match_df = pd.DataFrame(matches, columns=["ticker", "date"])
        match_df["date"] = pd.to_datetime(match_df["date"])
        selectivity = len(match_df) / max(total_days, 1)
        tickers = list(set(match_df["ticker"]))

        # ── 3. Prices for matched tickers + market benchmark ─────────────────
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '120s'")
                cur.execute("""SELECT ticker, date, price FROM stock_signatures
                               WHERE ticker = ANY(%s)""", (tickers,))
                prows = cur.fetchall()
                # Equal-weight index from per-stock RETURNS, not from the
                # average price. Averaging prices makes a high-priced stock
                # ENTERING the sample look like a market-wide move, which
                # corrupts every excess return computed against it.
                cur.execute("""SELECT ticker, date, price FROM stock_signatures
                               WHERE market = %s AND price IS NOT NULL""",
                            (market,))
                brows = cur.fetchall()

        prices = pd.DataFrame(prows, columns=["ticker", "date", "price"])
        prices["date"] = pd.to_datetime(prices["date"])
        prices = prices.sort_values(["ticker", "date"])

        bench = pd.DataFrame(brows, columns=["ticker", "date", "price"])
        bench["date"] = pd.to_datetime(bench["date"])
        bench = bench.sort_values(["ticker", "date"])
        bench["ret"] = bench.groupby("ticker")["price"].pct_change()
        _daily = bench.groupby("date")["ret"].mean().sort_index()
        _idx = (1 + _daily.fillna(0)).cumprod()
        bmap = dict(zip(_idx.index, _idx.values))

        # ── 4. Episodes → forward excess returns ─────────────────────────────
        results = {h: [] for h in HORIZONS}
        episode_count = 0

        for tkr, g in match_df.groupby("ticker"):
            series = prices[prices["ticker"] == tkr].reset_index(drop=True)
            if series.empty:
                continue
            pos = {d: i for i, d in enumerate(series["date"])}
            episodes, last = [], None
            for d in sorted(g["date"]):
                i = pos.get(d)
                if i is None:
                    continue
                if last is None or (i - last) >= MIN_EPISODE_GAP:
                    episodes.append(i)
                    last = i
            for start in episodes:
                episode_count += 1
                p0 = series["price"].iloc[start]
                b0 = bmap.get(series["date"].iloc[start])
                for hlabel, hdays in HORIZONS.items():
                    end = start + hdays
                    if end >= len(series) or not p0 or p0 <= 0:
                        continue
                    p1 = series["price"].iloc[end]
                    b1 = bmap.get(series["date"].iloc[end])
                    if b0 and b1 and b0 > 0:
                        results[hlabel].append((p1 / p0 - 1) - (b1 / b0 - 1))

        # ── 5. Honest summary ────────────────────────────────────────────────
        horizons_out = {}
        for hlabel, vals in results.items():
            n = len(vals)
            if n < MIN_EPISODES:
                horizons_out[hlabel] = {
                    "n_episodes": n, "confidence": "insufficient",
                    "message": f"Only {n} independent episodes "
                               f"(need {MIN_EPISODES}) - no conclusion drawn."}
                continue
            a = np.array(vals)
            horizons_out[hlabel] = {
                "n_episodes": n,
                "confidence": "low" if n < 30 else "moderate" if n < 75 else "adequate",
                "median_excess_pct":  round(float(np.median(a)) * 100, 1),
                "beat_market_pct":    round(float((a > 0).mean()) * 100, 1),
                "p25_pct":            round(float(np.percentile(a, 25)) * 100, 1),
                "p75_pct":            round(float(np.percentile(a, 75)) * 100, 1),
            }

        caveats = [
            "Returns shown are EXCESS vs an equal-weight market average - "
            "they strip out general market movement.",
            "Episodes are independent occurrences (minimum 60 trading days "
            "apart for the same stock), not individual matching days.",
            "Universe is today's index constituents - companies that were "
            "delisted or removed are absent (survivorship bias).",
            "History covers roughly 5 years: one market regime, not many. "
            "These are base rates for context, not predictions.",
        ]
        if selectivity > MAX_SELECTIVITY:
            caveats.insert(0, f"This setup matches {selectivity*100:.1f}% of all "
                              f"stock-days - broad enough that it describes the "
                              f"market more than a specific condition.")

        return {
            "ticker": raw,
            "market": market,
            "signature": signature,
            "match_criteria": {
                "band_pp": band,
                "from_52wk_low":  [round(flo), round(fhi)],
                "vs_200dma":      [round(dlo), round(dhi)],
                "momentum_12m":   [round(mlo), round(mhi)],
            },
            "selectivity_pct": round(selectivity * 100, 2),
            "total_episodes":  episode_count,
            "horizons":        horizons_out,
            "caveats":         caveats,
        }

    except Exception as e:
        return {"error": f"Base-rate analysis failed: {e}"}
        
# ── DATA QUALITY GATE (paste into main.py, ABOVE the /dcf block) ─────────────
# You cannot guarantee perfect XBRL extraction across 1,000 filers. You CAN
# guarantee that no valuation is ever published from inputs that fail
# accounting sanity. This runs before any model computes.
#
# Philosophy: refuse loudly rather than output a confident wrong number.
GATE_BUILD = "2026-10-08 (India credit services = lender; operating labels valued)"

# ── Financial-company classifier ─────────────────────────────────────────────
# A cash-flow DCF cannot value a balance-sheet business (bank, NBFC, housing
# finance, insurer) but values a fee business (exchange, depository, AMC,
# registrar, broker, ratings, payments) perfectly well. Two kinds of evidence:
#
#  1. ECONOMICS - a lender funds itself with other people's money, and that
#     shows in two numbers no label can hide. Measured on this app's own
#     store (FY2026): lenders pay 40-97% of revenue as interest, fee
#     businesses 0.0-0.5%; debt/equity 0.2-4.6 vs 0.00-0.05. The gap is so
#     wide the thresholds below are not sensitive. Economics OVERRIDES the
#     label: Capital One is labelled "Credit Services" but is a lender.
#
#  2. LABEL - needed because insurers look exactly like fee businesses on
#     those two numbers (HDFC Life: 0.2% interest, 0.17 debt/equity). Only
#     the detailed industry ("Life Insurance") gives them away. A coarse
#     label like "Financial Services" cannot, so it is treated as unknown.
#
# Fee phrases are checked BEFORE lender words so that "Insurance Brokers"
# and "Insurance Distributors" (AON, PolicyBazaar) are not mistaken for
# insurers.
LENDER_INTEREST_PCT = 20.0     # interest expense as % of revenue
LENDER_DEBT_EQUITY  = 2.0

_FEE_PHRASES = (
    "insurance broker", "insurance distributor", "distributor",
    "asset management", "stockbroking", "broking", "broker",
    "exchange", "depositor", "clearing", "rating", "registrar", "wealth",
    "payment", "fintech", "financial technology", "financial data",
    "capital market", "advisory", "investment banking", "credit services",
    "transaction",
)
_LENDER_WORDS = (
    "bank", "nbfc", "non banking", "housing finance", "microfinance",
    "financial institution", "finance company", "lending", "mortgage",
    "insurance", "insurer", "reinsurance", "asset reconstruction",
    "financial conglomerate",      # lending + insurance under one roof
)
_GENERIC = ("financial services", "financials", "other financial services",
            "investment company", "holding company", "diversified financial",
            "unknown", "")


def classify_financial(sector, industry, interest_pct=None, debt_equity=None,
                       market=None):
    """Pure function. Returns (verdict, why) where verdict is one of
    'not_financial' | 'fee' | 'lender' | 'unclear'."""
    sec = (sector or "").strip().lower()
    ind = (industry or "").strip().lower()
    fin_sector = sec in ("financial services", "financials", "banking",
                         "insurance")
    # Yahoo's "Credit Services" means different things by market. In the US
    # it covers Visa and Mastercard (fee networks) as well as card lenders.
    # In India it is how Yahoo labels NBFCs - Bajaj Finance, Shriram, Muthoot,
    # PFC, REC, SBI Card - every one a lender. SBI Card pays ~18% of revenue
    # as interest, just under the economic threshold, so the label must do it.
    india_credit = (market or "").lower() == "india" and "credit services" in ind
    fee_label = (not india_credit) and any(p in ind for p in _FEE_PHRASES)
    lender_label = india_credit or ((not fee_label)
                                    and any(w in ind for w in _LENDER_WORDS))
    if not (fin_sector or fee_label or lender_label):
        return "not_financial", None

    nums = []
    if interest_pct is not None:
        nums.append(f"interest is {interest_pct:.1f}% of revenue")
    if debt_equity is not None:
        nums.append(f"debt is {debt_equity:.2f}x equity")
    numtxt = ", ".join(nums)

    # Interest is the primary signal: a lender's cost of funds IS its
    # interest line. Debt/equity alone misfires on fee businesses that buy
    # back shares (buybacks shrink equity - Mastercard, AON), so debt only
    # counts when the interest line is missing or ~zero. Debt with no
    # interest cost is not a real business state; it means the interest
    # figure was not extracted (Bajaj Housing Finance: 0.0% on 4.6x debt).
    interest_missing = interest_pct is None or interest_pct < 0.5
    high_interest = interest_pct is not None and interest_pct >= LENDER_INTEREST_PCT
    debt_no_interest = (interest_missing and debt_equity is not None
                        and debt_equity >= LENDER_DEBT_EQUITY)
    if high_interest or debt_no_interest:
        return "lender", (f"its balance sheet is a lender's ({numtxt}), "
                          f"whatever its label says")
    if lender_label:
        return "lender", f"classified as '{industry}'"
    if fee_label:
        return "fee", (f"classified as '{industry}'"
                       + (f" and {numtxt}" if numtxt else ""))
    # A specific NON-financial label under a financial sector - CAMS and
    # KFintech as IT services, Paytm and Pine Labs as software - describes
    # an operating business with ordinary revenue and costs, which a DCF can
    # value. The economics above have already ruled out a hidden lender.
    if ind not in _GENERIC and not any(w in ind for w in ("financial", "invest",
                                                          "holding", "capital")):
        return "fee", (f"classified as '{industry}', an operating business"
                       + (f", and {numtxt}" if numtxt else ""))
    return "unclear", (f"its industry is recorded only as '{industry or sector}', "
                       f"which cannot tell an insurer from a fee business"
                       + (f" ({numtxt})" if numtxt else ""))


def validate_financials(info, income_df, balance_df, cashflow_df, market="us"):
    """Returns (ok: bool, reason: str|None, warnings: list[str])."""
    warnings = []

    def row(df, *keywords):
        if df is None or df.empty:
            return {}
        for idx in df.index:
            if all(k.lower() in idx.lower() for k in keywords):
                out = {}
                for col in df.columns:
                    try:
                        v = float(df.loc[idx, col])
                        if v == v:
                            out[str(col)] = v
                    except Exception:
                        pass
                return out
        return {}

    revenue  = row(income_df, "total revenue")
    expenses = row(income_df, "total expenses")
    ni       = row(income_df, "net income")
    depr     = row(income_df, "depreciation") or row(cashflow_df, "depreciation")
    interest = row(income_df, "interest", "expense")
    ocf      = row(cashflow_df, "operating cash flow")

    if not revenue:
        return False, "No revenue data available for this company.", warnings

    # ── Structural: a cash-flow DCF is the WRONG MODEL for banks and
    # insurers, not merely short of data. They have no working-capital cycle
    # (deposits are not debt, loans are not inventory) and no meaningful capex
    # cycle. Professionals use dividend-discount or residual-income models
    # here. Refusing outright is more useful than a number produced by an
    # inapplicable framework.
    # Which kind of financial company this is - see classify_financial()
    # at the top of this block for the evidence and thresholds.
    sector_raw = (info.get("sector") or "")

    # Latest year's economics, for the classifier
    _debt = row(balance_df, "total debt")
    _eq   = row(balance_df, "stockholders equity") or row(balance_df, "total equity")
    _yrs  = sorted(revenue.keys(), reverse=True)
    _y0   = _yrs[0] if _yrs else None
    _rev0 = revenue.get(_y0)
    _int0 = interest.get(_y0)
    interest_pct = (abs(_int0) / _rev0 * 100) if (_int0 is not None and _rev0) else None
    debt_equity = (_debt.get(_y0) / _eq.get(_y0)
                   if (_debt.get(_y0) is not None and _eq.get(_y0) and _eq.get(_y0) > 0)
                   else None)

    fin_verdict, fin_why = classify_financial(sector_raw, info.get("industry"),
                                              interest_pct, debt_equity, market)

    if fin_verdict in ("lender", "unclear"):
        head = ("A cash-flow DCF is not an appropriate framework for banks, "
                "NBFCs and insurers - they have no working-capital or capex "
                "cycle for the model to work with, which is why professional "
                "analysts use residual-income methods instead. Use the Residual "
                "Income tab, or the Convergence and Quality tabs.")
        if fin_verdict == "lender":
            return False, f"{head} Refused because {fin_why}.", warnings
        return False, (f"{head} Refused because {fin_why}. If this is a fee "
                       f"business (exchange, depository, AMC, broker), run "
                       f"`python fix_industry.py` to record NSE's detailed "
                       f"industry, and it will be valued."), warnings
    if fin_verdict == "fee":
        warnings.append(f"Financial-sector company valued by DCF because it is "
                        f"a fee business: {fin_why}.")

    years = sorted(revenue.keys(), reverse=True)

    # The newest fiscal year is often partial - merged from a secondary source
    # before the primary filing exists, so it may carry revenue but no expense
    # line. Refusing the whole company for that would discard three or four
    # perfectly good years. Instead, fall back to the newest year that has
    # BOTH revenue and expenses, and note the substitution.
    latest = years[0]
    if expenses.get(latest) is None:
        complete = [y for y in years
                    if revenue.get(y) and expenses.get(y) is not None]
        if complete:
            skipped = latest
            latest = complete[0]
            warnings.append(
                f"FY{skipped} has revenue but no expense figure yet (the "
                f"filing is likely not published). Validation used FY{latest} "
                f"as the most recent complete year.")
    rev_l = revenue.get(latest)

    # ── 1. Revenue must exist and be positive in the latest year ─────────────
    if not rev_l or rev_l <= 0:
        return False, (f"Latest fiscal year ({latest}) has no usable revenue "
                       f"figure - valuation would be meaningless."), warnings

    # ── 2. Operating margin must be economically possible ────────────────────
    exp_l = expenses.get(latest)
    if exp_l is not None and exp_l > 0:
        margin = (rev_l - exp_l) / rev_l
        if margin > 0.95:
            return False, (f"Extracted costs ({exp_l:,.0f}) imply a {margin*100:.0f}% "
                           f"operating margin - the cost data is incomplete for this "
                           f"filer, so a cash-flow valuation cannot be trusted."), warnings
        if margin < -2.0:
            warnings.append(f"Operating margin of {margin*100:.0f}% is extreme - "
                            f"verify against the company's filings.")
    elif exp_l is None:
        return False, (f"No total-expense figure could be extracted for {latest}; "
                       f"operating profit cannot be computed."), warnings

    # ── 3. Revenue must exceed depreciation and interest (scale sanity) ──────
    d_l = depr.get(latest)
    if d_l and d_l > rev_l:
        return False, (f"Depreciation ({d_l:,.0f}) exceeds revenue ({rev_l:,.0f}) - "
                       f"revenue is understated for this filer; refusing to value."), warnings

    is_fin = (info.get("sector") or "") in ("Financial Services", "Financials")
    i_l = interest.get(latest)
    if not is_fin and i_l and i_l > rev_l:
        return False, (f"Interest expense ({i_l:,.0f}) exceeds revenue ({rev_l:,.0f}) - "
                       f"inputs are inconsistent; refusing to value."), warnings

    # ── 4. Shares outstanding required for a per-share value ─────────────────
    shares = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
    if not shares or shares <= 0:
        return False, "Shares outstanding unavailable - per-share value cannot be derived.", warnings

    # ── 5. Cash-flow sanity (warn only - many businesses legitimately burn) ──
    o_l, n_l = ocf.get(latest), ni.get(latest)
    if o_l is not None and n_l and n_l > 0:
        base = n_l + (d_l or 0)
        if base > 0:
            conv = o_l / base
            if conv < -3 or conv > 5:
                warnings.append(
                    f"Operating cash flow is {conv:.1f}x (net income + D&A) - "
                    f"unusual; treat cash-based outputs with caution.")

    # ── 6. Series continuity - a source flip fabricates growth rates ─────────
    if len(years) >= 2:
        for a, b in zip(years, years[1:]):
            va, vb = revenue.get(a), revenue.get(b)
            if va and vb and vb > 0:
                yoy = va / vb - 1
                if abs(yoy) > 3.0:
                    warnings.append(
                        f"Revenue changed {yoy*100:+.0f}% between FY{b} and FY{a} - "
                        f"if this is not a genuine merger/demerger, growth rates "
                        f"derived from it are unreliable.")
                    break

    # (Banks and insurers never reach this point - they are refused above.
    # Fee businesses that do reach it carry an explanatory warning instead.)

    return True, None, warnings
    
# ── NEWS & CORPORATE EVENTS ENDPOINT (paste into main.py) ────────────────────
# Serves the events collected by news_engine.py. Red flags first, because a
# pledge creation or auditor resignation matters more than a routine filing.

@app.get("/events")
def get_events(
    ticker: str = Query(...),
    market: str = Query("india"),
    days: int = Query(180, description="Lookback window"),
):
    try:
        from data_store import _conn
        from datetime import date, timedelta

        raw = ticker.upper()
        if market.lower() == "india" and not raw.endswith(".NS"):
            raw += ".NS"
        cutoff = date.today() - timedelta(days=days)

        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT event_date, category, severity, headline, url, sentiment
                    FROM news_events
                    WHERE ticker = %s AND event_date >= %s
                    ORDER BY
                      CASE severity
                        WHEN 'red_flag' THEN 0 WHEN 'watch' THEN 1
                        WHEN 'positive' THEN 2 ELSE 3 END,
                      event_date DESC
                    LIMIT 60
                """, (raw, cutoff))
                rows = cur.fetchall()

        events, counts = [], {"red_flag": 0, "watch": 0, "positive": 0, "info": 0}
        for d, cat, sev, head, url, sent in rows:
            counts[sev] = counts.get(sev, 0) + 1
            events.append({
                "date":      str(d),
                "category":  cat,
                "severity":  sev,
                "headline":  head,
                "url":       url,
                "sentiment": sent,
            })

        # Plain-English summary of what the red flags actually mean
        FLAG_MEANING = {
            "auditor_change":    "An auditor resignation is one of the highest-signal "
                                 "warnings in Indian markets - auditors rarely resign "
                                 "from clean engagements.",
            "pledge_created":    "Promoters pledging shares means borrowing against "
                                 "their stake. If the price falls, lenders can force "
                                 "sales, which accelerates declines.",
            "regulatory_action": "A regulatory notice or penalty can carry financial "
                                 "cost and signals governance issues.",
            "management_exit":   "An abrupt CFO or MD departure often precedes "
                                 "restatements or strategy reversals.",
            "rating_downgrade":  "A credit downgrade raises borrowing costs and may "
                                 "signal deteriorating cash flows.",
        }
        explanations = []
        for e in events:
            if e["severity"] == "red_flag" and e["category"] in FLAG_MEANING:
                m = FLAG_MEANING[e["category"]]
                if m not in explanations:
                    explanations.append(m)

        return {
            "ticker": raw,
            "market": market,
            "window_days": days,
            "counts": counts,
            "events": events,
            "explanations": explanations,
            "caveats": [
                "Sourced from NSE corporate announcements. Categories are assigned "
                "by keyword rules, so an unusual filing may be miscategorised.",
                "Absence of red flags is not a clean bill of health - it means "
                "nothing matching was filed in this window.",
            ] if market.lower() == "india" else [
                "Corporate event tracking currently covers Indian listings only."
            ],
        }
    except Exception as e:
        return {"error": f"Event lookup failed: {e}"}
# ── IDEAS SCREENER (paste into main.py) ──────────────────────────────────────
# ── IDEAS SCREENER v2 (paste into main.py) ───────────────────────────────────
# A shortlist of stocks matching a DEFINED, TESTED setup - not a buy list.
#
# Every strategy ships with the base rate this app measured on its OWN data,
# including when that result was unfavourable. Governance red flags are used
# as an EXCLUSION filter (Munger's inversion: avoid the obvious ways to lose).
#
# v2 adds: sector filter, valuation context (P/E and price vs 52wk range),
# multiple sort orders, a transparent 0-100 composite score with a per-stock
# breakdown of WHY it ranks where it does, and full company names.

@app.get("/ideas")
def get_ideas(
    market: str = Query("india"),
    strategy: str = Query("quality_momentum",
                          description="quality_momentum | quality_value | "
                                      "clean_compounders | turnaround_watch | all"),
    min_quality_score: int = Query(65),
    exclude_red_flags: bool = Query(True),
    sector: str = Query("", description="Filter to one sector, blank = all"),
    max_pe: float = Query(0, description="Max trailing P/E, 0 = no limit"),
    sort_by: str = Query("composite",
                         description="composite | quality | momentum | value | pe"),
    limit: int = Query(25),
):
    try:
        from data_store import _conn

        BASE_RATES = {
            "quality_momentum": {
                "thesis": "Durable business with strong 12-month momentum and "
                          "trading above its 200-day trend.",
                "measured": "+12.4% median excess return at 12 months, beat the "
                            "market 60% of the time (n=860 independent episodes)",
                "warning": None,
                "cond": "s.rank_mom_12m >= 75 AND s.rank_vs_200dma >= 60",
            },
            "quality_value": {
                "thesis": "High-quality business trading near its 52-week low - "
                          "classic contrarian value.",
                "measured": "-1.7% median excess at 12 months, beat the market "
                            "only 48% of the time (n=1,418 episodes)",
                "warning": "Our own data does NOT support this over 2020-2025 - "
                           "value underperformed in a growth-led market. Treat it "
                           "as a hypothesis you are testing, not a validated edge.",
                "cond": "s.rank_from_low <= 30 AND s.rank_vs_200dma <= 40",
            },
            "clean_compounders": {
                "thesis": "Consistently high returns on equity, strong cash "
                          "conversion, low leverage, no governance red flags.",
                "measured": "Not a timing signal - no forward-return claim is made",
                "warning": None,
                "cond": "TRUE",
            },
            "turnaround_watch": {
                "thesis": "Quality business, beaten down, but momentum has begun "
                          "to turn - price recovering back toward its trend.",
                "measured": "Not separately validated - a narrower variant of the "
                            "value setup, which underperformed in our sample",
                "warning": "Untested combination. Shown for research, not as a "
                           "measured edge.",
                "cond": "s.rank_from_low <= 40 AND s.rank_mom_12m BETWEEN 40 AND 70 "
                        "AND s.rank_vs_200dma BETWEEN 40 AND 70",
            },
            "all": {
                "thesis": "Every company passing the quality and governance "
                          "filters, with no timing condition applied.",
                "measured": "No setup applied - this is the full filtered universe",
                "warning": None,
                "cond": "TRUE",
            },
        }
        if strategy not in BASE_RATES:
            return {"error": f"Unknown strategy. Choose: {list(BASE_RATES)}"}
        meta = BASE_RATES[strategy]

        params = [market, min_quality_score]
        extra = ""
        if sector:
            extra += " AND c.sector = %s"
            params.append(sector)
        flag_filter = "AND COALESCE(f.red_flags, 0) = 0" if exclude_red_flags else ""

        sort_map = {
            "composite": "composite DESC",
            "quality":   "q.score DESC",
            "momentum":  "s.rank_mom_12m DESC",
            "value":     "s.rank_from_low ASC",
            "pe":        "pe_ratio ASC NULLS LAST",
        }
        order = sort_map.get(sort_by, "composite DESC")

        sql = f"""
            WITH latest_sig AS (
                SELECT DISTINCT ON (ticker) ticker, price,
                       rank_vs_200dma, rank_from_low, rank_from_high,
                       rank_mom_12m, rank_mom_3m, rank_volatility
                FROM stock_signatures ORDER BY ticker, date DESC
            ),
            latest_q AS (
                SELECT DISTINCT ON (ticker) ticker, signal AS grade,
                       (detail->>'score')::float AS score
                FROM signal_journal WHERE source = 'quality'
                ORDER BY ticker, signal_date DESC
            ),
            flags AS (
                SELECT ticker, COUNT(*) AS red_flags
                FROM news_events
                WHERE severity = 'red_flag'
                  AND event_date >= CURRENT_DATE - INTERVAL '180 days'
                GROUP BY ticker
            ),
            -- splits and bonuses after the stored count's date (3 Jan 2027):
            -- the price is already on the new basis, EPS is not
            split_f AS (
                SELECT c2.ticker, EXP(SUM(LN(cs.ratio))) AS f
                FROM companies c2
                JOIN corporate_splits cs ON cs.ticker = c2.ticker
                                        AND cs.ex_date > c2.shares_as_of
                WHERE cs.ratio > 0
                GROUP BY c2.ticker
            ),
            c AS (
                SELECT c0.ticker, c0.name, c0.sector, c0.market,
                       c0.eps / COALESCE(sf.f, 1) AS eps,
                       c0.shares_outstanding * COALESCE(sf.f, 1) AS shares_outstanding
                FROM companies c0 LEFT JOIN split_f sf ON sf.ticker = c0.ticker
            )
            SELECT c.ticker, c.name, c.sector, c.eps, c.shares_outstanding,
                   q.grade, q.score,
                   s.price, s.rank_vs_200dma, s.rank_from_low, s.rank_from_high,
                   s.rank_mom_12m, s.rank_mom_3m, s.rank_volatility,
                   COALESCE(f.red_flags, 0) AS red_flags,
                   CASE WHEN c.eps > 0 THEN s.price / c.eps END AS pe_ratio,
                   (  q.score * 0.45
                    + COALESCE(s.rank_mom_12m, 50) * 0.30
                    + COALESCE(s.rank_vs_200dma, 50) * 0.15
                    + (100 - COALESCE(s.rank_volatility, 50)) * 0.10
                   ) AS composite
            FROM c
            JOIN latest_sig s ON s.ticker = c.ticker
            JOIN latest_q   q ON q.ticker = c.ticker
            LEFT JOIN flags f ON f.ticker = c.ticker
            WHERE c.market = %s
              AND q.score >= %s
              AND {meta['cond']}
              {flag_filter}
              {extra}
        """
        if max_pe and max_pe > 0:
            sql += " AND c.eps > 0 AND (s.price / c.eps) <= %s"
            params.append(max_pe)
        sql += f" ORDER BY {order} LIMIT %s"
        params.append(limit)

        try:                                   # corporate_splits, shares_as_of
            from data_store import _ensure_new_columns
            _ensure_new_columns()
        except Exception:
            pass
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '60s'")

                # Both source tables are INNER JOINed, so an empty one yields
                # zero results that look identical to "no stocks matched your
                # filters". Distinguish the two explicitly - a silent empty
                # list would send the user hunting through filter settings for
                # a problem that is actually a missing prerequisite.
                cur.execute("SELECT COUNT(*) FROM stock_signatures")
                n_sig = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM signal_journal WHERE source = 'quality'")
                n_q = cur.fetchone()[0]
                if n_sig == 0:
                    return {"error": "Price signatures have not been computed yet. "
                                     "Run: python signature_engine.py backfill"}
                if n_q == 0:
                    return {"error": "No quality scores recorded yet. "
                                     "Run: python signal_journal.py snapshot"}

                cur.execute(sql, params)
                rows = cur.fetchall()
                cur.execute("SELECT COUNT(DISTINCT ticker) FROM stock_signatures")
                n_sig_tickers = cur.fetchone()[0]
                cur.execute("""SELECT DISTINCT sector FROM companies
                               WHERE market = %s AND sector IS NOT NULL
                                 AND sector <> 'Unknown' ORDER BY sector""",
                            (market,))
                sectors = [r[0] for r in cur.fetchall()]

        ideas = []
        for (tkr, name, sec, eps, shares, grade, score, price, r200, rlow,
             rhigh, mom12, mom3, rvol, flags, pe, composite) in rows:

            # Transparent contribution breakdown - why this stock ranks here
            contrib = {
                "quality":      round((score or 0) * 0.45, 1),
                "momentum_12m": round((mom12 if mom12 is not None else 50) * 0.30, 1),
                "trend":        round((r200 if r200 is not None else 50) * 0.15, 1),
                "low_volatility": round((100 - (rvol if rvol is not None else 50)) * 0.10, 1),
            }

            reasons = []
            if score is not None:
                reasons.append(f"Quality {grade} ({int(score)}/100)")
            if mom12 is not None and mom12 >= 75:
                reasons.append(f"12m momentum: top {100-int(mom12)}% of market")
            elif mom12 is not None and mom12 <= 30:
                reasons.append(f"Weak 12m momentum ({int(mom12)}th pct)")
            if rlow is not None and rlow <= 30:
                reasons.append(f"Near 52-week low ({int(rlow)}th pct)")
            if rhigh is not None and rhigh >= 80:
                reasons.append("Near 52-week high")
            if r200 is not None and r200 >= 60:
                reasons.append("Above 200-day trend")
            if rvol is not None and rvol <= 30:
                reasons.append("Lower volatility than peers")
            if flags == 0:
                reasons.append("No red-flag filings (180d)")
            else:
                reasons.append(f"⚠ {flags} red-flag filing(s)")

            ideas.append({
                "ticker": tkr,
                "company_name": name or tkr.replace(".NS", ""),
                "sector": sec or "Unknown",
                "quality_grade": grade,
                "quality_score": int(score) if score is not None else None,
                "price": price,
                "pe_ratio": round(pe, 1) if pe else None,
                "eps": eps,
                "composite_score": round(composite, 1) if composite else None,
                "score_breakdown": contrib,
                "percentiles": {
                    "vs_200dma":     int(r200) if r200 is not None else None,
                    "from_52wk_low": int(rlow) if rlow is not None else None,
                    "from_52wk_high": int(rhigh) if rhigh is not None else None,
                    "momentum_12m":  int(mom12) if mom12 is not None else None,
                    "momentum_3m":   int(mom3) if mom3 is not None else None,
                    "volatility":    int(rvol) if rvol is not None else None,
                },
                "red_flags": flags,
                "reasons": reasons,
            })

        return {
            "market": market,
            "strategy": strategy,
            "thesis": meta["thesis"],
            "historical_base_rate": meta["measured"],
            "strategy_warning": meta["warning"],
            "composite_formula": ("45% quality score + 30% 12-month momentum "
                                  "+ 15% position vs 200-day trend "
                                  "+ 10% low-volatility preference"),
            "available_sectors": sectors,
            "filters_applied": {
                "min_quality_score": min_quality_score,
                "red_flags_excluded": exclude_red_flags,
                "sector": sector or "all",
                "max_pe": max_pe or None,
                "sort_by": sort_by,
            },
            "count": len(ideas),
            "universe_coverage": {
                "companies_with_signatures": n_sig_tickers,
                "companies_with_quality_scores": n_q,
            },
            "ideas": ideas,
            "disclaimers": [
                "This is a SCREEN, not investment advice. It lists companies "
                "matching defined conditions - nothing more.",
                "Base rates describe a ~5-year window covering one market "
                "regime, using today's index members only (survivorship bias). "
                "They are not predictions.",
                "No macro or market-outlook input is used. Corporate filings "
                "are used only to EXCLUDE companies with governance red flags, "
                "never to recommend one.",
                "The composite score is a ranking convenience, not a valuation. "
                "Run DCF, Convergence and Quality on anything here before "
                "forming a view, and consider speaking to a SEBI-registered "
                "adviser about your own circumstances.",
            ],
        }

    except Exception as e:
        return {"error": f"Idea screen failed: {e}"}
# ── TECHNICALS ENDPOINT (paste into main.py) ─────────────────────────────────
# Serves the price-based indicators the Trader horizon needs. Reads
# pre-computed values from stock_signatures - no computation at request time.
#
# Honest framing, applied throughout: these are DESCRIPTIONS of where price
# sits, not predictions. The base-rate engine is what turns a description
# into a measured historical tendency, and the two are shown side by side so
# the user can see how weak or strong the evidence actually is.

@app.get("/technicals")
def get_technicals(
    ticker: str = Query(...),
    market: str = Query("us"),
):
    try:
        from data_store import _conn

        raw = ticker.upper()
        if market.lower() == "india" and not raw.endswith(".NS"):
            raw += ".NS"

        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT date, price, rsi_14, dma_50, dma_200,
                           pct_vs_50dma, pct_vs_200dma,
                           pct_from_52wk_high, pct_from_52wk_low,
                           momentum_3m, momentum_12m, volatility_20d,
                           rank_vs_200dma, rank_mom_12m, rank_volatility
                    FROM stock_signatures WHERE ticker = %s
                    ORDER BY date DESC LIMIT 1
                """, (raw,))
                row = cur.fetchone()
                if not row:
                    return {"error": f"No price history for {raw}. Technicals need "
                                     f"at least 200 trading days of data."}
                # 30 days of RSI for trend context
                cur.execute("""
                    SELECT date, rsi_14, price FROM stock_signatures
                    WHERE ticker = %s ORDER BY date DESC LIMIT 30
                """, (raw,))
                recent = cur.fetchall()

        (d, price, rsi, dma50, dma200, p50, p200, phigh, plow,
         m3, m12, vol, r200, rm12, rvol) = row

        def pct(v):
            return round(v * 100, 1) if v is not None else None

        # RSI reading - conventional thresholds, with the honest caveat that
        # they are conventions, not laws
        if rsi is None:
            rsi_state, rsi_note = "unavailable", ""
        elif rsi >= 70:
            rsi_state = "overbought"
            rsi_note = ("Above 70 is conventionally 'overbought'. In practice a "
                        "strong uptrend can hold above 70 for weeks - this is a "
                        "description of recent buying pressure, not a sell signal.")
        elif rsi <= 30:
            rsi_state = "oversold"
            rsi_note = ("Below 30 is conventionally 'oversold'. Note that a stock "
                        "in genuine decline can stay below 30 for a long time.")
        else:
            rsi_state = "neutral"
            rsi_note = "Between 30 and 70 - no extreme in recent price action."

        # Trend structure from the two moving averages
        if dma50 and dma200:
            if price > dma50 > dma200:
                trend = "uptrend"
                trend_note = "Price above the 50-day, which is above the 200-day."
            elif price < dma50 < dma200:
                trend = "downtrend"
                trend_note = "Price below the 50-day, which is below the 200-day."
            elif price > dma200:
                trend = "mixed_above_200"
                trend_note = "Above the long-term average but the shorter average is not aligned."
            else:
                trend = "mixed_below_200"
                trend_note = "Below the long-term average; trend is not constructive."
        else:
            trend, trend_note = "insufficient_history", ""

        rsi_series = [{"date": str(x[0]), "rsi": round(x[1], 1) if x[1] else None,
                       "price": x[2]} for x in reversed(recent)]

        return {
            "ticker": raw,
            "market": market,
            "as_of": str(d),
            "price": price,
            "indicators": {
                "rsi_14":        round(rsi, 1) if rsi is not None else None,
                "rsi_state":     rsi_state,
                "rsi_note":      rsi_note,
                "dma_50":        round(dma50, 2) if dma50 else None,
                "dma_200":       round(dma200, 2) if dma200 else None,
                "pct_vs_50dma":  pct(p50),
                "pct_vs_200dma": pct(p200),
                "pct_from_52wk_high": pct(phigh),
                "pct_from_52wk_low":  pct(plow),
                "return_3m":     pct(m3),
                "return_12m":    pct(m12),
                "volatility_20d_annualised": round(vol * (252 ** 0.5) * 100, 1) if vol else None,
            },
            "trend": {"state": trend, "note": trend_note},
            "peer_percentiles": {
                "vs_200dma":   int(r200) if r200 is not None else None,
                "momentum_12m": int(rm12) if rm12 is not None else None,
                "volatility":  int(rvol) if rvol is not None else None,
            },
            "rsi_history_30d": rsi_series,
            "caveats": [
                "These indicators describe where price has been. They do not "
                "forecast where it goes next.",
                "RSI thresholds of 70/30 are conventions, not laws - strong "
                "trends routinely persist past them in both directions.",
                "For a measured historical tendency rather than a convention, "
                "use the Base Rates tab, which reports what actually followed "
                "similar setups across this universe.",
            ],
        }
    except Exception as e:
        return {"error": f"Technicals failed: {e}"}
        
# ── RESIDUAL INCOME MODEL AND JUSTIFIED PRICE TO BOOK ────────────────────────
RIM_BUILD = ("2027-01-03b (interim share count moved to today by splits and bonuses with an ex-date after the interim date; annual count likewise through the store read; 2027-01-03a: share count from the interim balance sheet when the store holds one for the year after the latest annual year (book value stays annual; decided with Yllod, 1 Jan 2027); 2026-12-29a (banks valued on adjusted book value, book less net NPAs, "
             "as Indian brokers do: residual income and justified P/B start from it, "
             "market P/ABV shown next to P/B; plain book, labelled, when no NPA is filed; "
             "justified price to book and market-implied ROE alongside; "
             "beta by the shared rule; ROE paired by fiscal year; payout from stored "
             "dividends, 25% shown as assumed when none are stored)")
#
# The valuation path for the companies a cash-flow DCF cannot touch: banks,
# NBFCs, housing finance companies and insurers.
#
# Why residual income rather than DCF, in one line: for a lender, debt is raw
# material rather than financing, so "free cash flow to the firm" has no
# meaning. Book value is the regulatory capital base and is meaningful, and a
# lender creates value only when it earns more on that capital than
# shareholders require.
#
#     Value = BV0 + SUM_t [ (ROE_t - r) x BV_(t-1) ] / (1+r)^t  +  PV(terminal)
#     BV_t  = BV_(t-1) x (1 + ROE_t x (1 - payout))
#
# where r is the cost of equity. The bracket is residual income: profit above
# what the equity capital had to earn. If ROE equals the cost of equity, the
# company is worth exactly its book value.
#
# Justified price to book (decided 28 Dec 2026) is the same model with ROE
# held at the measured level for ever and book value growing at the stable
# growth rate g (rates table, capped at the risk-free rate, as in the DCF):
#     P/B = (ROE - g) / (Ke - g)  =  1 + (ROE - Ke) / (Ke - g)
# so the gap between the two values is what the fade of ROE toward the cost
# of equity is worth. Read backwards from the market price, the same formula
# gives the ROE the price assumes: ROE = g + P/B x (Ke - g).


def _fy_of(label):
    """Fiscal year of a statement column: '2026' from the store, a Timestamp
    or date-like value from live data."""
    try:
        y = getattr(label, "year", None)
        if y is not None:
            return int(y)
        return int(str(label)[:4])
    except Exception:
        return None


def _by_year(df, exact, *kw):
    """{fiscal year: value} for a statement row: the exact label first, then
    the first row whose label contains all keywords. Pairing by year (not by
    column position) keeps two statements with different years aligned."""
    if df is None or df.empty:
        return {}, None
    idx = None
    for name in exact:
        if name in df.index:
            idx = name
            break
    if idx is None and kw:
        for name in df.index:
            if all(k.lower() in str(name).lower() for k in kw):
                idx = name
                break
    if idx is None:
        return {}, None
    out = {}
    for col in df.columns:
        y = _fy_of(col)
        if y is None:
            continue
        try:
            v = float(df.loc[idx, col])
        except Exception:
            continue
        if v == v:
            out[y] = v
    return out, idx


def _is_bank_like(info):
    """True for a bank by its industry label (Yahoo 'Banks - Regional' /
    'Banks - Diversified'); used only to explain a missing adjusted book."""
    ind = str(info.get("industryYahoo") or info.get("industry") or "").lower()
    return "bank" in ind and "investment bank" not in ind


def _justified_pb(roe, ke, g, bvps, price):
    """Justified P/B and the market-implied ROE. Returns a dict; 'status' is
    'ok' or the reason the figure is not meaningful."""
    out = {"formula": "(ROE - g) / (Ke - g)", "roe": round(roe, 4),
           "cost_of_equity": round(ke, 4), "growth": round(g, 4)}
    spread = ke - g
    market_pb = (price / bvps) if (price and bvps and bvps > 0) else None
    out["market_pb"] = round(market_pb, 3) if market_pb is not None else None
    # Same guard as the DCF's WACC >= g + 3 points: closer than that, the
    # perpetuity divides by a number small enough to make the result noise.
    if spread < 0.03:
        out["status"] = (f"not meaningful: cost of equity {ke*100:.2f}% is less than "
                         f"3 points above growth {g*100:.2f}%")
        return out
    out["market_implied_roe"] = (round(g + market_pb * spread, 4)
                                 if market_pb is not None else None)
    if roe <= g:
        out["status"] = (f"not meaningful: ROE {roe*100:.1f}% is at or below growth "
                         f"{g*100:.1f}%, so growing at g would need new capital every year")
        return out
    pb = (roe - g) / spread
    value = pb * bvps
    out.update({
        "status": "ok",
        "justified_pb": round(pb, 3),
        "value_per_share": round(value, 2),
        "implied_payout": round(1 - g / roe, 4),
        "upside_pct": (round((value - price) / price * 100, 2)
                       if price and price > 0 else None),
    })
    return out


@app.get("/residual-income")
def get_residual_income(
    ticker: str = Query(...),
    market: str = Query("india"),
    risk_free_rate: Optional[float] = Query(None),
    market_return: Optional[float] = Query(None),
    projection_years: int = Query(10, description="Years before terminal"),
    roe_basis: str = Query("median", description="median | average | latest"),
    fade_to_coe: bool = Query(True,
        description="Fade ROE toward cost of equity over the horizon"),
    terminal_persistence: float = Query(0.5,
        description="Share of final-year residual income assumed to persist (0-1)"),
    margin_of_safety: float = Query(0.25),
    beta_industry: Optional[str] = Query(None,
        description="Damodaran industry for the beta when own regression R² < 0.10"),
    stable_growth: Optional[float] = Query(None,
        description="Growth for justified P/B; default: rates table stable growth, capped at risk-free"),
):
    # Rates from the same table as /dcf and /valuation
    risk_free_rate, _erp_r, _ = _market_inputs(market, risk_free_rate, market_return)
    market_return = risk_free_rate + _erp_r
    try:
        from fmp_data_layer import get_company_data

        raw = ticker.upper()
        if market.lower() == "india" and not raw.endswith(".NS"):
            raw += ".NS"

        # Through the engine memo: outside a session this is a plain call; the
        # sum of the parts seeds it with the parent's standalone statements.
        info, income_df, balance_df, cashflow_df, data_source = _engine_memo(
            ("data", ticker.upper(), market, "auto"), get_company_data,
            ticker=ticker, market=market, source="auto")

        shares = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
        if not shares or shares <= 0:
            return {"error": "Shares outstanding unavailable, so a per-share value "
                             "cannot be computed."}

        # Parent's equity and profit, by fiscal year
        equity, _eq_row = _by_year(balance_df, ("Total Stockholders Equity",
                                                "Stockholders Equity", "Common Stock Equity"),
                                   "stockholders equity")
        if not equity:
            equity, _eq_row = _by_year(balance_df, (), "total equity")
        ni, _ni_row = _by_year(income_df, ("Net Income", "Net Income Common Stockholders"),
                               "net income")
        if not equity or not ni:
            return {"error": "Book value or net income is missing for this company, "
                             "so a residual income model cannot be built."}

        y_bv = max(equity)
        # Share count at the interim date (30 Sep for March year ends) when
        # stored: bonus issues, splits and mergers since the annual year end
        # are in it. Book value and earnings stay annual (decided 1 Jan 2027).
        _rim_itm_info = {"used": False}
        try:
            _ri, _ri_why = _interim_record(raw, market, info, y_bv)
        except Exception as _e:
            _ri, _ri_why = None, str(_e)[:100]
        if _ri and _ri.get("shares") and _ri["shares"] > 0:
            _f_r, _ev_r = _splits_since(raw, market, _ri.get("period_end"))
            _rim_itm_info = {"used": True, "period_end": str(_ri["period_end"]),
                             "shares": float(_ri["shares"]) * _f_r, "annual_shares": shares}
            if _ev_r:
                _rim_itm_info.update(shares_filed=float(_ri["shares"]), splits_after_interim=_ev_r)
            shares = float(_ri["shares"]) * _f_r
        elif _ri:
            _rim_itm_info["why_not_used"] = "the interim filing has no checked share count"
        elif _ri_why:
            _rim_itm_info["why_not_used"] = _ri_why
        bv0 = equity[y_bv]
        if not bv0 or bv0 <= 0:
            return {"error": "Book value is zero or negative. A residual income model "
                             "cannot value a company with no equity base."}

        # ── Adjusted book value (decided with Yllod, 29 Dec 2026) ────────────
        # Indian brokers value banks on book value less net NPAs: the bad
        # loans still carried after provisions are treated as a full loss.
        # The value starts from it; ROE history stays on reported book.
        # Only banks file NPAs; NBFCs and insurers stay on reported book.
        reported_bv0 = bv0
        npa_by_year, _npa_row = _by_year(balance_df, ("Net NPA",))
        net_npa = npa_by_year.get(y_bv)
        _npa_basis = (info.get("_npa_basis") or {}).get(str(y_bv))
        if net_npa is not None and 0 <= net_npa < bv0:
            bv0 = reported_bv0 - net_npa
            _amt = ((lambda v: f"Rs {v/1e7:,.0f} cr") if market.lower() == "india"
                    else (lambda v: f"${v/1e9:,.2f}B"))
            book_basis = (f"adjusted book value: book {_amt(reported_bv0)} less net NPAs "
                          f"{_amt(net_npa)} ({net_npa/reported_bv0*100:.1f}% of book, FY{y_bv}"
                          + (f", {_npa_basis}" if _npa_basis else "") + ")")
        elif net_npa is not None:
            return {"error": f"Net NPAs FY{y_bv} ({net_npa:,.0f}) are negative or at least "
                             f"the whole book value ({reported_bv0:,.0f}): a data error, "
                             f"no value is given."}
        elif market.lower() == "india" and _is_bank_like(info):
            book_basis = (f"reported book value FY{y_bv}: no NPA figures are filed for "
                          f"this year, so adjusted book value cannot be built")
        else:
            book_basis = f"reported book value FY{y_bv}"

        # ── ROE history ──────────────────────────────────────────────────────
        # Profit of year y over equity at the end of year y-1 (opening equity:
        # the capital actually put to work during the year). Paired by fiscal
        # year, so a statement with a missing year cannot shift the pairs.
        roe_by_year = {}
        for y in sorted(ni, reverse=True):
            bv_open = equity.get(y - 1)
            if bv_open and bv_open > 0:
                roe_by_year[y] = ni[y] / bv_open
        roe_note = None
        if not roe_by_year:
            if y_bv in ni:
                roe_by_year = {y_bv: ni[y_bv] / bv0}
                roe_note = ("only one year of book value, so ROE is measured on "
                            "closing equity, which flatters it slightly")
            else:
                return {"error": "Not enough history to estimate return on equity."}
        roes = [roe_by_year[y] for y in sorted(roe_by_year, reverse=True)]

        _sorted = sorted(roes)
        roe_median  = _sorted[len(_sorted) // 2]
        roe_average = sum(roes) / len(roes)
        roe_latest  = roes[0]
        # Median by default, for the same reason the DCF uses it for growth:
        # one distorted year (a provision write-back, a one-off gain) moves an
        # average but is not the middle observation.
        roe_start = {"median": roe_median, "average": roe_average,
                     "latest": roe_latest}.get(roe_basis, roe_median)

        # ── Cost of equity: the shared beta rule (own regression when R² >= 0.10,
        # else the Damodaran industry beta; for banks and insurers the industry's
        # levered beta), as in /dcf, /valuation and /convergence ──────────────
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        _mcap = (price * shares) if price else None
        _td = info.get("totalDebt") or 0.0
        try:
            beta, beta_info = _equity_beta(raw, info, market=market,
                                           de_ratio=(_td / _mcap if _mcap else 0.0),
                                           industry_override=beta_industry)
        except ValueError as _be:
            return {"error": str(_be)}
        coe, _ke_info = _cost_of_equity(
            risk_free_rate, beta, market_return - risk_free_rate, market, ticker)

        # ── Payout, to grow book value by retained earnings ──────────────────
        # Dividends paid from the cash flow statement (stored from Dec 2026),
        # over the same year's profit. Until a company is re-ingested there is
        # no figure and 25% is used, shown as assumed.
        divs, _dv_row = _by_year(cashflow_df, ("Dividends Paid", "Cash Dividends Paid",
                                               "Common Stock Dividend Paid"), "dividends paid")
        payout, payout_source = None, None
        for y in sorted(set(divs) & set(ni), reverse=True):
            if ni[y] and ni[y] > 0:
                raw_payout = abs(divs[y]) / ni[y]
                payout = min(max(raw_payout, 0.0), 0.9)
                payout_source = (f"dividends paid FY{y} / profit FY{y}"
                                 + (f" (capped at 90% from {raw_payout*100:.0f}%)"
                                    if raw_payout > 0.9 else ""))
                break
        if payout is None:
            payout = 0.25
            payout_source = ("assumed 25%: no dividends paid figure is stored for this "
                             "company yet (stored from the next re-ingest)")

        # ── Project residual income ──────────────────────────────────────────
        # ROE fades toward the cost of equity. An unfaded high ROE compounds
        # book value and residual income together, and assumes a permanent
        # competitive advantage.
        rows, pv_total, bv = [], 0.0, bv0
        for yr in range(1, projection_years + 1):
            if fade_to_coe and projection_years > 1:
                roe_t = roe_start + (coe - roe_start) * ((yr - 1) / projection_years)
            else:
                roe_t = roe_start

            ri     = (roe_t - coe) * bv          # residual income on opening BV
            pv_ri  = ri / ((1 + coe) ** yr)
            pv_total += pv_ri

            rows.append({
                "year":              f"Year {yr}",
                "opening_book_value": round(bv, 2),
                "roe":               round(roe_t, 4),
                "cost_of_equity":    round(coe, 4),
                "excess_return_pp":  round((roe_t - coe) * 100, 2),
                "residual_income":   round(ri, 2),
                "pv_residual_income": round(pv_ri, 2),
            })
            bv = bv * (1 + roe_t * (1 - payout))   # retained earnings compound

        # ── Terminal ─────────────────────────────────────────────────────────
        # The persistence factor is the share of final-year residual income
        # assumed to continue as a perpetuity: 0 means the advantage ends at
        # the horizon, 1 means it lasts for ever.
        last_ri = rows[-1]["residual_income"] if rows else 0.0
        terminal_ri = last_ri * max(0.0, min(terminal_persistence, 1.0))
        terminal_value = terminal_ri / coe if coe > 0 else 0.0
        pv_terminal = terminal_value / ((1 + coe) ** projection_years)

        equity_value = bv0 + pv_total + pv_terminal
        value_ps     = equity_value / shares
        value_mos    = value_ps * (1 - margin_of_safety)
        bvps         = bv0 / shares

        upside = ((value_ps - price) / price * 100) if price and price > 0 else None
        verdict = (None if upside is None else
                   "Potentially Undervalued" if upside > 20 else
                   "Potentially Overvalued"  if upside < -20 else "Fairly Valued")

        # ── Justified price to book, next to residual income ─────────────────
        g = _default_terminal_growth(market, stable_growth)
        g_capped = g > risk_free_rate
        if g_capped:
            g = risk_free_rate
        jpb = _justified_pb(roe_start, coe, g, bvps, price)
        jpb["book_basis"] = "adjusted book value" if bv0 != reported_bv0 else "reported book value"
        jpb["market_pb_reported"] = (round(price / (reported_bv0 / shares), 3)
                                     if price and reported_bv0 > 0 else None)
        jpb["growth_source"] = (("given" if stable_growth is not None else
                                 "rates table stable growth")
                                + (", capped at the risk-free rate" if g_capped else ""))
        jpb["roe_basis"] = roe_basis
        if jpb.get("status") == "ok":
            jpb["gap_to_residual_income_pct"] = round(
                (jpb["value_per_share"] - value_ps) / value_ps * 100, 1) if value_ps else None

        # Sanity: a model output far below book value for a profitable lender
        # usually means ROE was measured on a bad year rather than that the
        # company is worth less than its net assets.
        warning = None
        if value_ps < bvps * 0.5 and roe_start > 0:
            warning = ("The model values the company at less than half its book "
                       "value while ROE is positive. Check the ROE basis: one "
                       "weak year can drive this.")
        if roe_start <= 0:
            warning = ("Return on equity is negative over the measured history, "
                       "so residual income is negative throughout: the model is "
                       "saying this company destroys shareholder capital at its "
                       "current returns. Verify against the actual filings "
                       "before acting on it.")

        pb_line = (f"Justified price to book holds ROE at {roe_start*100:.1f}% for ever and "
                   f"grows book value at {g*100:.1f}%: P/B = (ROE - g) / (Ke - g) = "
                   f"{jpb['justified_pb']:.2f}x, or {jpb['value_per_share']:,.2f} per share. "
                   f"Residual income fades ROE toward the cost of equity instead, so the gap "
                   f"between the two is what that fade is worth."
                   if jpb.get("status") == "ok" else
                   f"Justified price to book is {jpb.get('status')}.")
        _bk = "adjusted book" if bv0 != reported_bv0 else "book"
        mkt_line = (f"At today's price the market pays {jpb['market_pb']:.2f}x {_bk}, which "
                    f"implies a lasting ROE of {jpb['market_implied_roe']*100:.1f}% "
                    f"(g + P/B x (Ke - g)), against {roe_start*100:.1f}% measured."
                    if jpb.get("market_implied_roe") is not None else None)

        return {
            "rim_build":  RIM_BUILD,
            "interim_share_count": _rim_itm_info,
            "share_count_splits": {"factor": info.get("_shares_split_factor", 1.0),
                                   "events": info.get("_shares_splits", []),
                                   "note": info.get("_shares_split_note")},
            "ticker":     raw,
            "market":     market,
            "data_source": data_source,
            "method":     "Residual Income (appropriate for lenders and insurers)",
            "current_price": price,

            "book_value_per_share":       round(bvps, 2),
            "book_value_year":            y_bv,
            "book_basis":                 book_basis,
            "reported_book_value_per_share": round(reported_bv0 / shares, 2),
            "net_npa":                    (round(net_npa, 2) if net_npa is not None else None),
            "net_npa_basis":              _npa_basis,
            "intrinsic_value_per_share":  round(value_ps, 2),
            "value_with_margin_of_safety": round(value_mos, 2),
            "upside_downside_pct":        round(upside, 2) if upside is not None else None,
            "verdict":                    verdict,
            "reliability_warning":        warning,

            "justified_pb": jpb,

            "inputs": {
                "roe_basis_used":   roe_basis,
                "roe_start":        round(roe_start, 4),
                "roe_median":       round(roe_median, 4),
                "roe_average":      round(roe_average, 4),
                "roe_latest":       round(roe_latest, 4),
                "roe_years_measured": len(roes),
                "roe_by_year":      {str(y): round(v, 4) for y, v in
                                     sorted(roe_by_year.items(), reverse=True)},
                "roe_note":         roe_note,
                "cost_of_equity":   round(coe, 4),
                "cost_of_equity_build": _ke_info,
                "beta_used":        round(beta, 3),
                "beta_source":      beta_info.get("source"),
                "beta_detail":      beta_info,
                "payout_ratio":     round(payout, 3),
                "payout_source":    payout_source,
                "payout_assumed":   payout_source.startswith("assumed"),
                "fade_to_coe":      fade_to_coe,
                "terminal_persistence": terminal_persistence,
                "projection_years": projection_years,
            },

            "bridge": {
                "opening_book_value":     round(bv0, 2),
                "reported_book_value":    round(reported_bv0, 2),
                "less_net_npa":           (round(reported_bv0 - bv0, 2) if bv0 != reported_bv0 else 0.0),
                "pv_residual_income":     round(pv_total, 2),
                "pv_terminal":            round(pv_terminal, 2),
                "equity_value":           round(equity_value, 2),
                "shares_outstanding":     shares,
            },

            "projection_table": rows,

            "how_to_read": [x for x in [
                "Value = book value today + the present value of profits ABOVE "
                "what shareholders require on that capital. If return on equity "
                "equals the cost of equity, the company is worth its book value "
                "and nothing more.",
                f"This company earned {roe_start*100:.1f}% on equity against a "
                f"{coe*100:.1f}% cost of equity: an excess of "
                f"{(roe_start-coe)*100:+.1f} percentage points.",
                "ROE is faded toward the cost of equity across the horizon "
                "because no lender sustains an advantage indefinitely. Turn the "
                "fade off to see what a permanent advantage would be worth.",
                pb_line,
                mkt_line,
            ] if x],

            "caveats": [x for x in [
                "This model is only as good as the book value, and for a lender "
                "that is where the risk hides. Book value depends on loan-loss "
                "provisioning: a lender under-provisioning against bad loans has "
                "an overstated book value, and this model inherits that in full.",
                ("Net NPAs are deducted from book value (adjusted book value), so "
                 "the bad loans already recognised are treated as a full loss. "
                 "Restructured loans, stressed accounts not yet classified as NPA "
                 "and sector concentration are not; check them separately."
                 if bv0 != reported_bv0 else
                 "Asset quality (non-performing assets, restructured loans, sector "
                 "concentration) is not modelled here. It is the single most "
                 "important thing to check separately."),
                "Regulatory capital requirements can force a rights issue or "
                "dilution that this model does not anticipate.",
                "For an insurer, embedded value is the more standard measure; "
                "residual income is a reasonable cross-check, not a replacement.",
                (None if bv0 != reported_bv0 else
                 "Justified price to book uses reported book value: no NPA figures "
                 "are filed for this company (NBFC and insurer filings carry none), "
                 "so adjusted book value cannot be built."
                 if market.lower() == "india" else
                 "Justified price to book uses reported book value. US analysts often "
                 "use tangible book value (less goodwill and intangibles), which is "
                 "not in the store."),
            ] if x],
        }

    except Exception as e:
        return {"error": f"Residual income model failed: {e}"}

# ── SUM OF THE PARTS (holding companies and groups) ──────────────────────────
SOTP_BUILD = ("2026-12-31b (holding company discount floored at 0: never valued above net assets; parent method 'segments': each standalone business at a sourced multiple from segments.csv, plus the standalone non-operating assets less debt, less the carrying amount of the listed stakes; equity-accounted holdings in the standalone bridge; avg3y months before a stake listed take it at its carrying amount (listed_on in holdings.csv); holding company discount rule avg3y: the group's own 3-year average market-implied discount, net_assets parents; listed stakes valued on shares held x price when the count is entered, stake % x shares outstanding otherwise; listed stakes at market value with our own value alongside; "
              "parent business on its standalone statements; holding company discount "
              "required with a source; no tax on stakes)")
#
# Decided with Yllod, 28 Dec 2026:
#   - Listed stakes at market value (stake % x subsidiary shares x price); our
#     own DCF or residual income value of each subsidiary is shown alongside.
#   - The parent's own business on its STANDALONE statements (separate
#     standalone_statements table, filled by ingest_standalone.py), by the
#     group's parent_method in holdings.csv:
#         dcf             our FCFF DCF (operating companies)
#         residual_income our residual income model (bank parents)
#         net_assets      standalone book equity (investment holding companies)
#     The standalone balance sheet carries the listed stakes at their cost, so
#     that cost (cost_in_parent_books_cr) is taken out before the market value
#     is added; unlisted subsidiaries stay in at the book value of the
#     investment.
#   - Holding company discount: no default. A group is not valued until every
#     listed stake has a discount with a source. The discount applies to the
#     investments (listed stakes, and the net assets of a net_assets parent),
#     not to an operating business.
#   - No capital gains tax on stakes.
#   - 31 Dec 2026 (Yllod): parent_method "segments" for a parent whose own
#     businesses a single standalone DCF cannot value (Grasim: paints and B2B
#     e-commerce still loss-making). Each business is valued in
#     segments.csv at a multiple with a source; the standalone balance
#     sheet's non-operating assets less debt (the DCF bridge lines) are added
#     once; the carrying amount of the listed stakes is taken out as before.
#   - 31 Dec 2026 (Yllod): for the avg3y discount, a stake that was not yet
#     listed in a month (listed_on in holdings.csv) counts at its carrying
#     amount in that month (Tata Capital, listed 13 Oct 2025).
_HOLDINGS_CACHE = {"mtime": None, "rows": {}, "path": None}
_SEGMENTS_CACHE = {"mtime": None, "rows": {}, "path": None}
SOTP_METHODS = ("dcf", "residual_income", "net_assets", "segments")
SEGMENT_METHODS = {"ev_ebitda": "EV / EBITDA", "invested_capital": "invested capital",
                   "sales": "sales"}


def _load_segments():
    """segments.csv next to main.py (or env SEGMENTS_CSV): {parent: [rows]}.
    Columns: parent_symbol, segment, method (ev_ebitda, invested_capital,
    sales), multiple, multiple_source, metric, metric_value_cr,
    metric_period, metric_source, alt_label, alt_value_cr, alt_source, notes.
    Every value is a business (enterprise) value; the parent's debt and cash
    are taken once, from the standalone balance sheet."""
    import csv as _csv
    path = os.environ.get("SEGMENTS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "segments.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}, path
    if _SEGMENTS_CACHE["mtime"] == mt and _SEGMENTS_CACHE["path"] == path:
        return _SEGMENTS_CACHE["rows"], path

    def _f(v):
        v = (v or "").strip().replace(",", "")
        try:
            return float(v) if v else None
        except ValueError:
            return None
    rows = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in _csv.DictReader(fh):
            p_ = (r.get("parent_symbol") or "").strip().upper()
            if not p_:
                continue
            rows.setdefault(p_, []).append({
                "segment": (r.get("segment") or "").strip(),
                "method": (r.get("method") or "").strip().lower(),
                "multiple": _f(r.get("multiple")),
                "multiple_source": (r.get("multiple_source") or "").strip(),
                "metric": (r.get("metric") or "").strip(),
                "metric_value_cr": _f(r.get("metric_value_cr")),
                "metric_period": (r.get("metric_period") or "").strip(),
                "metric_source": (r.get("metric_source") or "").strip(),
                "alt_label": (r.get("alt_label") or "").strip(),
                "alt_value_cr": _f(r.get("alt_value_cr")),
                "alt_source": (r.get("alt_source") or "").strip(),
                "notes": (r.get("notes") or "").strip(),
            })
    _SEGMENTS_CACHE.update(mtime=mt, rows=rows, path=path)
    return rows, path


def _load_holdings():
    """holdings.csv next to main.py (or env HOLDINGS_CSV): {parent: [rows]}."""
    import csv as _csv
    path = os.environ.get("HOLDINGS_CSV") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "holdings.csv")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}, path
    if _HOLDINGS_CACHE["mtime"] == mt and _HOLDINGS_CACHE["path"] == path:
        return _HOLDINGS_CACHE["rows"], path

    def _f(v):
        v = (v or "").strip().replace(",", "")
        try:
            return float(v) if v else None
        except ValueError:
            return None
    rows = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in _csv.DictReader(fh):
            p = (r.get("parent_symbol") or "").strip().upper()
            if not p:
                continue
            rows.setdefault(p, []).append({
                "parent_name": (r.get("parent_name") or "").strip(),
                "parent_method": (r.get("parent_method") or "").strip().lower(),
                "symbol": (r.get("subsidiary_symbol") or "").strip().upper(),
                "name": (r.get("subsidiary_name") or "").strip(),
                "stake_pct": _f(r.get("stake_pct")),
                "shares_held_cr": _f(r.get("shares_held_cr")),
                "as_of": (r.get("as_of") or "").strip(),
                "source": (r.get("source") or "").strip(),
                "source_url": (r.get("source_url") or "").strip(),
                "discount_pct": _f(r.get("holdco_discount_pct")),
                # "avg3y": the group's own 3-year average market-implied
                # discount, computed at request time (Yllod, 30 Dec 2026)
                "discount_rule": ("avg3y" if (r.get("holdco_discount_pct") or "").strip().lower()
                                  in ("avg3y", "avg 3y", "3y average") else None),
                "discount_source": (r.get("discount_source") or "").strip(),
                "cost_cr": _f(r.get("cost_in_parent_books_cr")),
                "cost_source": (r.get("cost_source") or "").strip(),
                "listed_on": (r.get("listed_on") or "").strip(),
                "notes": (r.get("notes") or "").strip(),
            })
    _HOLDINGS_CACHE.update(mtime=mt, rows=rows, path=path)
    return rows, path


def _endpoint_call(fn, **overrides):
    """Call an endpoint function from Python with its own Query defaults."""
    import inspect
    kwargs = {}
    for name, p in inspect.signature(fn).parameters.items():
        d = p.default
        kwargs[name] = getattr(d, "default", d) if d is not inspect.Parameter.empty else None
    kwargs.update(overrides)
    return fn(**kwargs)


_NO_RATING = ("Data Error", "Not Meaningful", "Model Not Reliable", "Not Rated")


def _own_value_per_share(symbol, market):
    """Our own value per share for a subsidiary: the DCF when it rates the
    company, residual income when the DCF refuses a financial company.
    Returns (value or None, method, status note)."""
    try:
        d = _dcf_engine(ticker=symbol, market=market)
    except Exception as e:
        d = {"error": str(e)}
    if isinstance(d, dict) and not d.get("error"):
        v = d.get("intrinsic_value_per_share")
        rating = str(d.get("verdict") or "")
        if v is not None and rating not in _NO_RATING:
            return float(v), "DCF", rating
        return None, "DCF", rating or "no value"
    err = str((d or {}).get("error") or "")
    if "residual" in err.lower() or "lender" in err.lower() or "insurer" in err.lower():
        try:
            r = _endpoint_call(get_residual_income, ticker=symbol, market=market)
        except Exception as e:
            r = {"error": str(e)}
        if not r.get("error") and r.get("intrinsic_value_per_share") is not None:
            return float(r["intrinsic_value_per_share"]), "Residual income", r.get("verdict") or ""
        return None, "Residual income", (r.get("error") or "no value")[:120]
    return None, "DCF", err[:120] or "no value"


def _listed_minority(ticker, market):
    """Minority holders' share of a group's LISTED subsidiaries, at book and
    at market (decided with Yllod, 30 Dec 2026). A subsidiary is a row of
    holdings.csv for this parent with a stake above 50% (consolidated, so its
    outside holders sit in the group's minority interest). For each one:
        at book   = (1 - stake) x the subsidiary's owners' equity
        at market = (1 - stake) x the subsidiary's market capitalisation
    The DCF bridge replaces the first with the second; the rest of the filed
    minority interest (unlisted subsidiaries, and the listed subsidiary's own
    minority holders) stays at book. Returns None when the group has no such
    row."""
    from fmp_data_layer import get_company_data
    sym = str(ticker or "").upper().replace(".NS", "")
    try:
        holdings, _path = _load_holdings()
    except Exception:
        return None
    rows = [r for r in holdings.get(sym, [])
            if r.get("symbol") and r.get("stake_pct") is not None and r["stake_pct"] > 50]
    if not rows:
        return None
    out = {"subs": [], "skipped": [], "book_part": 0.0, "market_part": 0.0}
    for r in rows:
        s = r["stake_pct"] / 100.0
        try:
            si, _si, sb, _sc, _src = _engine_memo(("data", r["symbol"], market, "auto"),
                                                   get_company_data, ticker=r["symbol"],
                                                   market=market, source="auto")
        except Exception as e:
            out["skipped"].append(f"{r['name']} ({r['symbol']}): data not read ({str(e)[:80]})")
            continue
        price = si.get("currentPrice") or si.get("regularMarketPrice")
        shares = si.get("sharesOutstanding")
        eq, eq_fy = None, None
        if sb is not None and not sb.empty:
            for lab in ("Total Stockholders Equity", "Stockholders Equity", "Common Stock Equity"):
                if lab in sb.index:
                    try:
                        v = float(sb.loc[lab].iloc[0])
                    except (TypeError, ValueError):
                        v = None
                    if v is not None and v == v:
                        eq, eq_fy = v, str(sb.columns[0])[:10]
                        break
        if not price or not shares or eq is None:
            out["skipped"].append(f"{r['name']} ({r['symbol']}): "
                                  + ("no price or share count" if (not price or not shares)
                                     else "owners' equity missing") + "; left at book")
            continue
        mcap = price * shares
        # Group's fraction from shares held when entered (same rule as the
        # sum of the parts); stake % only without a count, or when the count
        # exceeds the stored shares outstanding (stale share count).
        _held = (r.get("shares_held_cr") or 0) * 1e7
        _basis = "stake %"
        if 0 < _held <= shares:
            s, _basis = _held / shares, "shares held"
        elif _held > shares:
            out["skipped"].append(f"{r['name']} ({r['symbol']}): shares held exceed the stored "
                                  f"share count; stake % used")
        bk, mk = (1 - s) * eq, (1 - s) * mcap
        out["book_part"] += bk
        out["market_part"] += mk
        out["subs"].append({"subsidiary": r["name"], "symbol": r["symbol"],
                            "group_stake_pct": round(s * 100, 4), "stake_basis": _basis,
                            "stake_as_of": r["as_of"],
                            "owners_equity": round(eq, 2), "equity_date": eq_fy,
                            "market_cap": round(mcap, 2), "price": round(price, 2),
                            "minority_at_book": round(bk, 2),
                            "minority_at_market": round(mk, 2)})
    return out

def _split_fix(series):
    """Stored closes are adjusted when fetched, so a later split or bonus can
    leave older rows on the old basis: a one-day jump close to 1/k (k = 2, 3,
    4, 5, 10) or k. Rescale the rows before such a jump. Returns (series,
    notes)."""
    out, notes = [list(x) for x in series], []
    for i in range(1, len(out)):
        a, b = out[i - 1][1], out[i][1]
        if not a or not b:
            continue
        ratio = b / a
        for k in (2, 3, 4, 5, 10):
            for target in (1 / k, k):
                if abs(ratio / target - 1) < 0.03:
                    for j in range(i):
                        out[j][1] = out[j][1] * target
                    notes.append(f"{out[i][0]}: one-day move x{ratio:.3f} read as a 1:{k} "
                                 f"{'split or bonus' if target < 1 else 'consolidation'}; "
                                 f"earlier closes rescaled")
                    break
            else:
                continue
            break
    return out, notes


def _sotp_history_discount(sym, market, rows, shares, months=36, min_months=24):
    """The group's own market-implied holding company discount at each of the
    last `months` month-ends (rule avg3y, decided with Yllod, 30 Dec 2026):
        discount = 1 - parent market cap / (listed stakes at market + other net assets)
    Today's holdings (shares held, else stake % x today's share count) and
    today's other net assets (standalone book equity less the carrying amount
    of the listed stakes) are used for every month: past purchases and sales
    are not reflected, which the result says."""
    import datetime as _dt
    from data_store import get_price_history, get_standalone
    from fmp_data_layer import get_company_data
    CR = 1e7
    try:
        sa = get_standalone(sym, market)
    except Exception as e:
        return {"status": f"standalone statements could not be read ({e})"}
    if sa is None:
        return {"status": f"standalone statements not fetched yet (run python ingest_standalone.py {sym})"}
    s_bal = sa[2]
    bv = None
    if "Total Stockholders Equity" in s_bal.index:
        vals = [v for v in s_bal.loc["Total Stockholders Equity"].tolist() if v == v and v is not None]
        bv = vals[0] if vals else None
    if not bv:
        return {"status": "standalone book equity missing"}
    if any(r["cost_cr"] is None for r in rows if r["symbol"]):
        return {"status": "carrying amount of a listed stake missing"}
    ona = bv - sum(r["cost_cr"] for r in rows if r["symbol"]) * CR

    def monthly(ticker):
        ph = get_price_history(ticker, market, days=int(months * 31 + 40))
        fixed, notes = _split_fix([(d, float(c)) for d, c in ph if c])
        m = {}
        for d, c in fixed:
            m[(d.year, d.month)] = (d, c)          # last close of each month
        return m, notes

    p_m, notes = monthly(sym)
    legs, missing = [], []
    for r in rows:
        if not r["symbol"]:
            continue
        held = (r.get("shares_held_cr") or 0) * CR
        if not held:
            try:
                si = get_company_data(ticker=r["symbol"], market=market, source="auto")[0]
                held = (r["stake_pct"] or 0) / 100 * (si.get("sharesOutstanding") or 0)
            except Exception:
                held = 0
        if not held:
            missing.append(r["symbol"])
            continue
        m, n = monthly(r["symbol"])
        notes += [f"{r['symbol']} {x}" for x in n]
        lk = None
        if r.get("listed_on"):
            try:
                _ld = _dt.date.fromisoformat(r["listed_on"])
                lk = (_ld.year, _ld.month)
            except ValueError:
                return {"status": f"listed_on for {r['symbol']} is not a date (YYYY-MM-DD): "
                                  f"{r['listed_on']}"}
        legs.append((r["symbol"], held, m, lk, (r["cost_cr"] or 0) * CR))
    if missing:
        return {"status": "no share count for " + ", ".join(missing)}
    today = _dt.date.today()
    keys = []
    y, mo = today.year, today.month
    for _ in range(months):                         # completed months only
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
        keys.append((y, mo))
    series, at_cost = [], {}

    def _leg_value(k, h, m, lk, cost):
        if lk is not None and k < lk:
            return cost                      # not listed yet: carrying amount
        return h * m[k][1] if k in m else None

    for k in sorted(keys):
        if k not in p_m:
            continue
        vals_k = [(_s, _leg_value(k, h, m, lk, cost), lk is not None and k < lk)
                  for _s, h, m, lk, cost in legs]
        if any(v is None for _s, v, _c in vals_k):
            continue
        for _s, _v, c in vals_k:
            if c:
                at_cost[_s] = at_cost.get(_s, 0) + 1
        listed = sum(v for _s, v, _c in vals_k)
        gross = listed + ona
        if gross <= 0:
            continue
        mcap = p_m[k][1] * shares
        series.append({"month": f"{k[0]}-{k[1]:02d}", "discount_pct": round((1 - mcap / gross) * 100, 2)})
    if len(series) < min_months:
        return {"status": f"only {len(series)} month-ends with prices for the parent and every stake "
                          f"(need {min_months})", "notes": notes}
    vals = [x["discount_pct"] for x in series]
    srt = sorted(vals)
    med = srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2
    return {"status": "ok", "average_pct": round(sum(vals) / len(vals), 2),
            "median_pct": round(med, 2), "min_pct": min(vals), "max_pct": max(vals),
            "latest_month_pct": vals[-1], "months": len(series),
            "from": series[0]["month"], "to": series[-1]["month"],
            "other_net_assets_cr": round(ona / CR, 2), "series": series, "notes": notes,
            "months_at_carrying_amount": ({s: f"{n} month-ends before listing at the carrying "
                                              f"amount" for s, n in at_cost.items()} or None),
            "caveat": ("today's holdings and today's other net assets are used for every month; "
                       "past purchases and sales are not reflected, and stored closes are "
                       "dividend-adjusted as of the day they were fetched")}


@app.get("/sotp")
@_json_safe
def get_sotp(
    ticker: str = Query(...),
    market: str = Query("india"),
    own_values: bool = Query(True, description="Also run our own valuation of each listed stake"),
):
    """Sum of the parts for a holding company or group (see SOTP_BUILD)."""
    from fmp_data_layer import get_company_data
    from data_store import get_standalone
    CR = 1e7
    sym = ticker.upper().replace(".NS", "")
    holdings, path = _load_holdings()
    # Copies: the discount steps below fill in values per request, and the
    # cached rows must not keep them (a computed discount would go stale).
    rows = [dict(r) for r in (holdings.get(sym) or [])]
    if not rows:
        return {"error": f"{sym} has no rows in holdings.csv ({path}). Add the group's listed "
                         f"stakes there to value it on a sum of the parts."}
    warnings, problems = [], []

    # ── Parent: price and shares from the consolidated record ────────────────
    try:
        p_info, _pi, _pb, _pc, _ = get_company_data(ticker=sym, market=market, source="auto")
    except Exception as e:
        return {"error": f"Could not read {sym}: {e}"}
    price = p_info.get("currentPrice") or p_info.get("regularMarketPrice")
    shares = p_info.get("sharesOutstanding")
    if not price or not shares:
        return {"error": f"Price or share count missing for {sym}."}
    mcap = price * shares

    methods = {r["parent_method"] for r in rows if r["parent_method"]}
    method = methods.pop() if len(methods) == 1 else None
    if method not in SOTP_METHODS:
        return {"error": f"Set parent_method for {sym} in holdings.csv to one of "
                         f"{', '.join(SOTP_METHODS)} (same value on each of its rows)."}

    # ── Own 3-year average discount (rule "avg3y", net_assets parents) ───────
    hist_disc = None
    if any(r.get("discount_rule") == "avg3y" for r in rows):
        if method != "net_assets" or not all(r.get("discount_rule") == "avg3y" for r in rows):
            problems.append("the avg3y discount rule needs a net_assets parent and every row on it")
        else:
            hist_disc = _sotp_history_discount(sym, market, rows, shares)
            if hist_disc.get("status") != "ok":
                problems.append(f"3-year average discount not computed: {hist_disc.get('status')}")
            else:
                avg = hist_disc["average_pct"]
                used = max(avg, 0.0)
                hist_disc["discount_used_pct"] = used
                if used != avg:
                    hist_disc["floored"] = (f"the market priced the group at a {-avg:.2f}% premium "
                                            f"to its net assets on average; floored at 0, so the "
                                            f"value is never above net asset value (Yllod, 31 Dec 2026)")
                for r in rows:
                    r["discount_pct"] = used
                    r["discount_source"] = (f"own 3-year average market-implied discount, "
                                            f"{hist_disc['months']} month-ends {hist_disc['from']} to "
                                            f"{hist_disc['to']} (rule avg3y, decided with Yllod 30 Dec 2026)"
                                            + (f"; average {avg:.2f}%, floored at 0" if used != avg else ""))

    # A holding company is not worth more than what it holds (Yllod, 31 Dec
    # 2026): a negative discount (a premium) from any source is floored at 0.
    for r in rows:
        if r["discount_pct"] is not None and r["discount_pct"] < 0:
            r["discount_source"] = (f"{r['discount_source'] or ''}; {r['discount_pct']:.2f}% "
                                    f"(a premium) floored at 0").lstrip("; ")
            r["discount_pct"] = 0.0

    # ── Holding company discount: per row, or the group's single value ───────
    given = {(r["discount_pct"], r["discount_source"]) for r in rows
             if r["discount_pct"] is not None and r["discount_source"]}
    group_disc = given.pop() if len(given) == 1 else None
    for r in rows:
        if r["discount_pct"] is None or not r["discount_source"]:
            if group_disc:
                r["discount_pct"], r["discount_source"] = group_disc
    no_disc = [r["name"] for r in rows if r["discount_pct"] is None or not r["discount_source"]]
    if no_disc:
        problems.append("holding company discount (with a source) missing for: "
                        + ", ".join(no_disc))

    # ── Listed stakes ────────────────────────────────────────────────────────
    stakes, listed_total, listed_after = [], 0.0, 0.0
    for r in rows:
        s = {"subsidiary": r["name"], "symbol": r["symbol"] or None,
             "stake_pct": r["stake_pct"], "as_of": r["as_of"], "source": r["source"],
             "source_url": r["source_url"], "notes": r["notes"] or None,
             "discount_pct": r["discount_pct"], "discount_source": r["discount_source"] or None}
        if not r["symbol"]:
            s["status"] = "not priced: NSE symbol not entered in holdings.csv"
            problems.append(f"{r['name']}: no NSE symbol")
            stakes.append(s)
            continue
        try:
            si, _a, _b, _c, _src = get_company_data(ticker=r["symbol"], market=market, source="auto")
            sp = si.get("currentPrice") or si.get("regularMarketPrice")
            s_sh = si.get("sharesOutstanding")
        except Exception as e:
            sp, s_sh = None, None
            s["status"] = f"not priced: {str(e)[:100]}"
        if not sp:
            s.setdefault("status", "not priced: no current price")
            problems.append(f"{r['name']} ({r['symbol']}): no price")
            stakes.append(s)
            continue
        mv_stake = (r["stake_pct"] / 100 * s_sh * sp) if (r["stake_pct"] and s_sh) else None
        mv_held = (r["shares_held_cr"] * CR * sp) if r["shares_held_cr"] else None
        # Shares held first (Yllod, 30 Dec 2026): an exact count does not
        # drift when the subsidiary issues shares (conversions, allotments,
        # warrants) while the stated % lags or is rounded. Stake % x shares
        # outstanding only when no share count is entered.
        mv = mv_held if mv_held is not None else mv_stake
        if mv is None:
            s["status"] = "not priced: neither stake % with a share count nor shares held"
            problems.append(f"{r['name']}: no stake size")
            stakes.append(s)
            continue
        if mv_stake and mv_held and abs(mv_held / mv_stake - 1) > 0.05:
            warnings.append(f"{r['name']}: shares held x price differs from stake % x shares "
                            f"by {abs(mv_held / mv_stake - 1) * 100:.0f}% (split, bonus, new "
                            f"issue or a stale share count); shares held used, check the row")
        s.update({"status": "ok", "price": round(sp, 2),
                  "subsidiary_shares": s_sh,
                  "market_value_cr": round(mv / CR, 2),
                  "basis": ("shares held x price" if mv_held is not None
                            else "stake % x shares outstanding x price")})
        if r["discount_pct"] is not None:
            s["after_discount_cr"] = round(mv * (1 - r["discount_pct"] / 100) / CR, 2)
            listed_after += mv * (1 - r["discount_pct"] / 100)
        listed_total += mv
        if own_values:
            v, how, note = _own_value_per_share(r["symbol"], market)
            s["own_value"] = {"method": how, "status": note,
                              "value_per_share": round(v, 2) if v is not None else None,
                              "stake_value_cr": (round(mv / sp * v / CR, 2)
                                                 if v is not None else None)}
        stakes.append(s)

    # ── Parent's own business, standalone ────────────────────────────────────
    parent = {"method": method}
    cost_missing = [r["name"] for r in rows if r["symbol"] and r["cost_cr"] is None]
    cost_total = sum(r["cost_cr"] for r in rows if r["symbol"] and r["cost_cr"] is not None) * CR
    sa = None
    try:
        sa = get_standalone(sym, market)
    except Exception as e:
        warnings.append(f"standalone statements could not be read: {e}")
    parent_value = None
    if sa is None:
        parent["status"] = (f"not valued: standalone statements not fetched yet "
                            f"(run python ingest_standalone.py {sym})")
        problems.append("parent standalone statements missing")
    elif cost_missing:
        parent["status"] = ("not valued: cost of these listed stakes in the parent's books is "
                            "missing (cost_in_parent_books_cr), so they would be counted twice: "
                            + ", ".join(cost_missing))
        problems.append("cost of listed stakes in the parent's books missing")
    else:
        s_info, s_inc, s_bal, s_cf, s_meta = sa
        s_info = dict(s_info)
        s_info.update({"currentPrice": price, "regularMarketPrice": price,
                       "marketCap": price * (s_info.get("sharesOutstanding") or shares)})
        parent.update({"standalone_latest_fy": s_meta.get("latest_fy"),
                       "standalone_fetched": s_meta.get("updated_at"),
                       "cost_of_listed_stakes_cr": round(cost_total / CR, 2)})
        seed = {("data", sym, market, "auto"): (s_info, s_inc, s_bal, s_cf,
                                                 s_info.get("_data_source"))}
        if method == "dcf":
            d = _dcf_engine(memo=seed, ticker=sym, market=market, source="auto")
            if d.get("error"):
                parent["status"] = f"not valued: the standalone DCF failed ({d['error'][:160]})"
                problems.append("standalone DCF failed")
            else:
                eq = d.get("equity_value_dcf")
                bl = d.get("bridge_lines") or {}
                parent.update({
                    "dcf_verdict": d.get("verdict"),
                    "enterprise_value_cr": round(d.get("enterprise_value", 0) / CR, 2),
                    "equity_value_standalone_cr": round(eq / CR, 2),
                    "non_current_investments_cr": round((bl.get("non_current_investments") or 0) / CR, 2),
                })
                parent_value = eq - cost_total
                if str(d.get("verdict") or "") in _NO_RATING:
                    warnings.append(f"the standalone DCF is {d.get('verdict')}: "
                                    + "; ".join(str(c.get("check")) for c in (d.get("sanity_checks") or [])
                                                if not c.get("passed"))[:200])
        elif method == "residual_income":
            token = _ENGINE_MEMO.set(seed)
            try:
                ri = _endpoint_call(get_residual_income, ticker=sym, market=market)
            finally:
                _ENGINE_MEMO.reset(token)
            if ri.get("error"):
                parent["status"] = f"not valued: standalone residual income failed ({ri['error'][:160]})"
                problems.append("standalone residual income failed")
            else:
                eq = (ri.get("bridge") or {}).get("equity_value")
                parent.update({"residual_income_verdict": ri.get("verdict"),
                               "equity_value_standalone_cr": round(eq / CR, 2),
                               "book_value_standalone_cr": round(ri["bridge"]["opening_book_value"] / CR, 2)})
                parent_value = eq - cost_total
        elif method == "segments":
            seg_all, seg_path = _load_segments()
            segs = seg_all.get(sym) or []
            bad = [s["segment"] or "(unnamed)" for s in segs
                   if s["method"] not in SEGMENT_METHODS or s["multiple"] is None
                   or s["metric_value_cr"] is None or not s["multiple_source"]
                   or not s["metric_source"]]
            if not segs:
                parent["status"] = f"not valued: {sym} has no rows in segments.csv ({seg_path})"
                problems.append("segments.csv rows missing")
            elif bad:
                parent["status"] = ("not valued: method, multiple, figure and both sources are "
                                    "needed for every business; incomplete: " + ", ".join(bad))
                problems.append("segments.csv rows incomplete")
            else:
                d = _dcf_engine(memo=seed, ticker=sym, market=market, source="auto")
                if d.get("error"):
                    parent["status"] = ("not valued: the standalone balance sheet could not be "
                                        f"read ({d['error'][:160]})")
                    problems.append("standalone balance sheet unreadable")
                else:
                    bl = d.get("bridge_lines") or {}
                    # Non-operating assets less debt, exactly the DCF bridge:
                    # equity value - enterprise value
                    non_op = (d.get("equity_value_dcf") or 0) - (d.get("enterprise_value") or 0)
                    seg_out, seg_total = [], 0.0
                    for s in segs:
                        v = s["multiple"] * s["metric_value_cr"] * CR
                        seg_total += v
                        seg_out.append({
                            "segment": s["segment"],
                            "basis": f"{s['multiple']:g}x {SEGMENT_METHODS[s['method']]}",
                            "metric": s["metric"], "metric_value_cr": s["metric_value_cr"],
                            "metric_period": s["metric_period"] or None,
                            "metric_source": s["metric_source"],
                            "multiple": s["multiple"], "multiple_source": s["multiple_source"],
                            "value_cr": round(v / CR, 2),
                            "alternative": ({"label": s["alt_label"], "value_cr": s["alt_value_cr"],
                                             "source": s["alt_source"] or None,
                                             "note": "shown for comparison; not in the total"}
                                            if s["alt_value_cr"] is not None else None),
                            "notes": s["notes"] or None})
                    parent.update({
                        "segments_file": seg_path,
                        "segments": seg_out,
                        "segments_total_cr": round(seg_total / CR, 2),
                        "non_operating_net_cr": round(non_op / CR, 2),
                        "non_operating_lines_cr": {k: round(v / CR, 2) for k, v in bl.items()
                                                   if isinstance(v, (int, float)) and v
                                                   and k not in ("equity_value",
                                                                 "minority_interest_filed")},
                    })
                    parent_value = seg_total + non_op - cost_total
        else:   # net_assets
            bv = None
            for lab in ("Total Stockholders Equity",):
                if lab in s_bal.index:
                    vals = [v for v in s_bal.loc[lab].tolist() if v == v and v is not None]
                    bv = vals[0] if vals else None
            if not bv:
                parent["status"] = "not valued: standalone book equity missing"
                problems.append("standalone book equity missing")
            else:
                parent["book_value_standalone_cr"] = round(bv / CR, 2)
                parent_value = bv - cost_total
        if parent_value is not None:
            parent["status"] = "ok"
            parent["value_cr"] = round(parent_value / CR, 2)
            parent["label"] = {"dcf": "Own business (standalone DCF) less the cost of the listed stakes",
                               "residual_income": "Standalone bank (residual income) less the cost of the listed stakes",
                               "net_assets": "Other net assets at book (standalone equity less the cost of the listed stakes)",
                               "segments": ("Own businesses at sourced multiples (segments.csv) plus standalone "
                                            "non-operating assets less debt, less the cost of the listed stakes")}[method]

    # ── Total ────────────────────────────────────────────────────────────────
    out = {"sotp_build": SOTP_BUILD, "ticker": sym, "market": market,
           "history_discount": hist_disc,
           "parent_name": rows[0]["parent_name"] or sym, "current_price": price,
           "shares_outstanding": shares, "market_cap_cr": round(mcap / CR, 2),
           "holdings_file": path, "parent": parent, "listed_stakes": stakes,
           "listed_market_value_cr": round(listed_total / CR, 2),
           "warnings": warnings, "problems": problems,
           "not_included": [r["notes"] for r in rows if r["notes"] and
                            any(w in r["notes"].lower() for w in ("unlisted", "not included", "london"))]}
    if parent_value is not None and listed_total > 0:
        base_other = parent_value if method == "net_assets" else 0.0
        # Market-implied discount on the investments: what today's price says
        investments_gross = listed_total + base_other
        operating = 0.0 if method == "net_assets" else parent_value
        out["market_implied_discount_pct"] = round(
            (1 - (mcap - operating) / investments_gross) * 100, 1) if investments_gross > 0 else None
    if problems:
        out["status"] = "not valued: " + "; ".join(problems)
        return out
    d_group = group_disc[0] if group_disc else None
    other_after = parent_value * (1 - (d_group or 0) / 100) if method == "net_assets" else parent_value
    if method == "net_assets" and d_group is None:
        out["status"] = ("not valued: rows carry different discounts, so the discount on the "
                         "parent's other net assets is ambiguous; give the group one discount")
        return out
    equity = other_after + listed_after
    vps = equity / shares
    up = (vps - price) / price * 100
    out.update({
        "status": "ok",
        "discount_applied_cr": round((listed_total - listed_after
                                      + (parent_value - other_after)) / CR, 2),
        "equity_value_cr": round(equity / CR, 2),
        "value_per_share": round(vps, 2),
        "upside_pct": round(up, 2),
        "verdict": ("Potentially Undervalued" if up > 20 else
                    "Potentially Overvalued" if up < -20 else "Fairly Valued"),
        "how_to_read": [
            "Each listed stake is taken at today's market value; our own valuation of it is shown "
            "alongside for comparison but does not enter the total.",
            "The parent's own business is valued on its standalone statements. Those carry the listed "
            "stakes at cost, so that cost is removed before the stakes are added at market value.",
            "With the segments method, each of the parent's own businesses is valued at a multiple "
            "with a source (segments.csv), and the standalone cash, investments and debt are added "
            "once; an alternative value, where shown, is for comparison only.",
            "The holding company discount applies to the investments, not to an operating business. "
            "The market-implied discount is the one today's share price already applies.",
            "No tax is deducted on the stakes: strategic stakes are not expected to be sold.",
        ],
    })
    return out
