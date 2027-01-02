"""
SEC EDGAR Data Layer for MiniTradeIQ
=====================================
Pulls US company financial statements directly from the SEC's official
EDGAR XBRL API - completely free, no API key, no rate-limit blocking like
yfinance. This is the SAME source FMP and other data vendors use.

Returns data in the SAME yfinance-compatible shape (income_df, balance_df,
cashflow_df + info dict) so dcf_endpoint.py / convergence_endpoint.py don't
need to change their find_row() logic.

Rate limit: SEC allows 10 req/sec. We need ~1 call per company (companyfacts
returns everything), so this is extremely efficient.

Requirements:
- A descriptive User-Agent header is MANDATORY (SEC blocks requests without it)
- CIK must be 10-digit zero-padded

Usage:
    info, income_df, balance_df, cashflow_df = get_sec_company_data("AAPL")
"""

SEC_LAYER_BUILD = "2027-01-03a (share count: every class on the latest cover-page date summed (one filing), checked against profit / basic EPS on one basis (to common after preferred, else continuing operations); replaced by the implied count beyond 5%, noted from 3%; its as-of date kept for splits after it (Mastercard: 122.5 million stored against about 865 million Class A); 2027-01-02a: interest paid from the cash flow statement fills a year without a tagged interest expense, for filers that tag it in other years (NVR 2025); 2027-01-01a: pre-tax income rebuilt from net income + tax when no pre-tax line is tagged; cost of goods excluding D&A read, with D&A added to total expenses when the identity shows it sits outside operating expenses (CASY); 2026-12-28g: a bank's Revenues line judged as a whole against the net series, so real growth is kept: Robinhood, Schwab 2020, VICI; bank revenue on one definition, net interest income + non-interest income: the reported net revenue line first, then the net components, a Revenues line only when it is not the gross sum; gap-fill nearest year first; industry revenue preferred when the standard series misses recent years; no SEC revenue for the latest year raises so the fallback source is used; years ending in the first week of January belong to the year before; SYY read from its predecessor CIK until the new parent files a 10-K; bank revenue needs both interest and non-interest income; dividends paid stored; current marketable securities as current investments, out of working capital; Yahoo detailed industry stored at ingest; per-year tag merge; pretax-based expense fallback; debt double count fixed)"


import time
import httpx
import pandas as pd

# SEC REQUIRES a descriptive User-Agent with contact info, or it blocks you.
# Replace with your real email before production.
SEC_HEADERS = {
    "User-Agent": "MiniTradeIQ youremail@example.com",
    "Accept-Encoding": "gzip, deflate",
}

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL   = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"

# SIC code ranges → sector (maps SEC's industry classification to our sectors)
def _sic_to_sector(sic: str) -> str:
    try:
        code = int(sic)
    except (ValueError, TypeError):
        return "Unknown"
    if 100   <= code <= 999:   return "Basic Materials"      # Agriculture
    if 1000  <= code <= 1499:  return "Energy"               # Mining
    if 1500  <= code <= 1799:  return "Industrials"          # Construction
    if 2000  <= code <= 2199:  return "Consumer Defensive"   # Food
    if 2200  <= code <= 2799:  return "Consumer Cyclical"    # Textiles/Apparel
    if 2800  <= code <= 2899:  return "Basic Materials"      # Chemicals
    if 2900  <= code <= 2999:  return "Energy"               # Petroleum
    if 3000  <= code <= 3999:  return "Industrials"          # Manufacturing
    if 4000  <= code <= 4899:  return "Industrials"          # Transport/Comms
    if 4900  <= code <= 4999:  return "Utilities"            # Utilities
    if 5000  <= code <= 5199:  return "Consumer Cyclical"    # Wholesale
    if 5200  <= code <= 5999:  return "Consumer Cyclical"    # Retail
    if 6000  <= code <= 6799:  return "Financial Services"   # Finance
    if 7000  <= code <= 8999:  return "Technology"           # Services/Tech
    return "Unknown"

# ── Ticker → CIK cache (loaded once, reused) ──────────────────────────────────
_TICKER_CIK_MAP: dict = {}
_CIK_CACHE: dict = {}
_CIK_CACHE_TTL = 86400  # 24 hours - financials change quarterly at most


def _load_ticker_cik_map():
    """Load and cache the SEC's ticker→CIK mapping (one-time, persisted to disk)."""
    global _TICKER_CIK_MAP
    if _TICKER_CIK_MAP:
        return _TICKER_CIK_MAP

    # Try loading from disk cache first (avoids re-fetching the 10MB file)
    import os, json
    cache_file = "/tmp/sec_ticker_cik_map.json"
    try:
        if os.path.exists(cache_file):
            age = time.time() - os.path.getmtime(cache_file)
            # SEC_CACHE_DAYS=0 (the backfill, refresh_stale.py) always
            # refetches: a week-old map misses renamed and new tickers
            if age < 7 * 86400 and float(os.environ.get("SEC_CACHE_DAYS", "7")) > 0:
                with open(cache_file, "r") as f:
                    _TICKER_CIK_MAP = json.load(f)
                if _TICKER_CIK_MAP:
                    return _TICKER_CIK_MAP
    except Exception:
        pass

    headers = {"User-Agent": SEC_HEADERS["User-Agent"]}
    last_err = None
    for attempt in range(3):
        try:
            if attempt > 0:
                time.sleep(2 ** attempt)  # 2s, 4s backoff
            with httpx.Client(timeout=20.0) as client:
                resp = client.get(SEC_TICKERS_URL, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                for entry in data.values():
                    ticker = entry.get("ticker", "").upper()
                    cik    = entry.get("cik_str")
                    title  = entry.get("title", "")
                    if ticker and cik:
                        _TICKER_CIK_MAP[ticker] = {"cik": cik, "title": title}
                # Persist to disk
                try:
                    with open(cache_file, "w") as f:
                        json.dump(_TICKER_CIK_MAP, f)
                except Exception:
                    pass
                return _TICKER_CIK_MAP
            last_err = f"HTTP {resp.status_code}"
        except Exception as e:
            last_err = str(e)

    raise RuntimeError(f"SEC ticker map fetch failed: {last_err}")


def ticker_to_cik(ticker: str) -> str | None:
    """Resolve a ticker symbol to its 10-digit zero-padded CIK."""
    mapping = _load_ticker_cik_map()
    entry   = mapping.get(ticker.upper())
    if not entry:
        return None
    return str(entry["cik"]).zfill(10)


def company_title(ticker: str) -> str:
    mapping = _load_ticker_cik_map()
    entry   = mapping.get(ticker.upper())
    return entry["title"] if entry else ticker.upper()


# ── Fetch company facts (all XBRL data in one call) ────────────────────────────

_FACTS_CACHE_MAX = 3   # companyfacts JSONs are multi-MB - keep RAM bounded

# ── Disk cache ────────────────────────────────────────────────────────────────
# companyfacts JSONs are 5-50MB each; downloading 503 of them takes hours.
# The SEC data changes at most quarterly, but the PARSER changes constantly
# during development - so cache raw JSON on disk and re-parse locally.
# Set SEC_CACHE_DIR to change location, SEC_CACHE_DAYS=0 to force refresh.
import os as _os
import json as _json
import gzip as _gzip

_DISK_CACHE_DIR  = _os.environ.get("SEC_CACHE_DIR", "sec_cache")
_DISK_CACHE_DAYS = float(_os.environ.get("SEC_CACHE_DAYS", "7"))


def _disk_cache_path(cik: str) -> str:
    return _os.path.join(_DISK_CACHE_DIR, f"{cik}.json.gz")


def _disk_cache_read(cik: str):
    if _DISK_CACHE_DAYS <= 0:
        return None
    path = _disk_cache_path(cik)
    try:
        age_days = (time.time() - _os.path.getmtime(path)) / 86400.0
        if age_days > _DISK_CACHE_DAYS:
            return None
        with _gzip.open(path, "rt", encoding="utf-8") as fh:
            return _json.load(fh)
    except Exception:
        return None


def _disk_cache_write(cik: str, data: dict):
    try:
        _os.makedirs(_DISK_CACHE_DIR, exist_ok=True)
        with _gzip.open(_disk_cache_path(cik), "wt", encoding="utf-8") as fh:
            _json.dump(data, fh)
    except Exception:
        pass


def _fetch_company_facts(cik: str) -> dict:
    cache_key = f"sec_facts:{cik}"
    cached = _CIK_CACHE.get(cache_key)
    if cached and (time.time() - cached["time"]) < _CIK_CACHE_TTL:
        return cached["data"]

    disk = _disk_cache_read(cik)
    if disk is not None:
        while len(_CIK_CACHE) >= _FACTS_CACHE_MAX:
            oldest = min(_CIK_CACHE, key=lambda k: _CIK_CACHE[k]["time"])
            del _CIK_CACHE[oldest]
        _CIK_CACHE[cache_key] = {"data": disk, "time": time.time()}
        return disk

    url = SEC_FACTS_URL.format(cik=cik)
    time.sleep(0.12)  # respect 10 req/sec limit
    with httpx.Client(timeout=30.0) as client:
        resp = client.get(url, headers=SEC_HEADERS)
    if resp.status_code != 200:
        raise RuntimeError(f"SEC companyfacts failed for CIK {cik}: {resp.status_code}")

    data = resp.json()
    _disk_cache_write(cik, data)
    # Evict oldest entries beyond the cap (prevents unbounded RAM growth
    # on small servers - each cached facts dict can be tens of MB)
    while len(_CIK_CACHE) >= _FACTS_CACHE_MAX:
        oldest = min(_CIK_CACHE, key=lambda k: _CIK_CACHE[k]["time"])
        del _CIK_CACHE[oldest]
    _CIK_CACHE[cache_key] = {"data": data, "time": time.time()}
    return data


# ── Extract a concept's annual values ──────────────────────────────────────────

def _fiscal_year_of(end: str) -> int:
    """Fiscal year of a period ending on `end` (28 Dec 2026). A 52/53-week
    year that ends in the first week of January belongs to the year before:
    L3Harris's years ended 29 Dec 2023, 3 Jan 2025 and 2 Jan 2026, which the
    plain end year labelled 2023, 2025 and 2026, so 2024 vanished and growth
    paired 2025 with 2023."""
    from datetime import datetime
    d = datetime.fromisoformat(end)
    return d.year - 1 if (d.month == 1 and d.day <= 7) else d.year


def _get_concept_annual(facts: dict, *tags, unit: str = "USD") -> dict:
    """
    Extract annual (FY) values for the first matching XBRL tag.
    Returns {year: value} dict keyed by the PERIOD END YEAR (reliable),
    not the 'fy' filing-year field (unreliable - a 10-K tags multiple
    years of comparatives with the same fy).
    Tries multiple tag names since companies use different ones.
    """
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    from datetime import datetime

    for tag in tags:
        if tag not in us_gaap:
            continue
        units = us_gaap[tag].get("units", {})
        unit_data = units.get(unit) or (list(units.values())[0] if units else [])

        annual = {}
        for item in unit_data:
            form  = item.get("form", "")
            val   = item.get("val")
            start = item.get("start")
            end   = item.get("end")

            # Accept 10-K, 10-K/A (amended), 20-F (foreign filers)
            if not (str(form).startswith("10-K") or str(form).startswith("20-F")) \
                    or val is None or not end:
                continue

            # Period must be a full year (~365 days) - skip quarterly chunks
            if start and end:
                try:
                    d0 = datetime.fromisoformat(start)
                    d1 = datetime.fromisoformat(end)
                    days = (d1 - d0).days
                    if days < 300 or days > 400:
                        continue
                except Exception:
                    continue
            else:
                continue

            # Key by the period END YEAR - this is the actual data year
            try:
                period_year = _fiscal_year_of(end)
            except Exception:
                continue

            # Keep the value; later filings overwrite earlier (latest restatement wins)
            annual[period_year] = val

        if annual:
            return dict(sorted(annual.items(), key=lambda x: x[0], reverse=True))

    return {}


def _get_concept_instant(facts: dict, *tags, unit: str = "USD") -> dict:
    """
    Extract instantaneous (balance sheet) values - point-in-time.
    Keyed by the period END YEAR (reliable), not the fy field.
    Returns {year: value} most recent first.
    """
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    from datetime import datetime

    for tag in tags:
        if tag not in us_gaap:
            continue
        units = us_gaap[tag].get("units", {})
        unit_data = units.get(unit) or (list(units.values())[0] if units else [])

        annual = {}
        for item in unit_data:
            form = item.get("form", "")
            val  = item.get("val")
            end  = item.get("end")
            # Accept 10-K, 10-K/A (amended), 20-F (foreign filers)
            if not (str(form).startswith("10-K") or str(form).startswith("20-F")) \
                    or val is None or not end:
                continue
            try:
                period_year = _fiscal_year_of(end)
            except Exception:
                continue
            # Latest filing wins for each year-end
            annual[period_year] = val

        if annual:
            return dict(sorted(annual.items(), key=lambda x: x[0], reverse=True))

    return {}


# ── Build yfinance-shaped DataFrames ───────────────────────────────────────────

def _series_to_columns(*concept_dicts, limit=6):
    """Find common fiscal years across concepts, return sorted year list."""
    all_years = set()
    for d in concept_dicts:
        all_years.update(d.keys())
    years = sorted(all_years, reverse=True)[:limit]
    return years



# ── Industry statement-structure profiles ────────────────────────────────────
# Different industries publish fundamentally different income statements.
# Rather than guessing with a blanket rule, detect which structure THIS filer
# uses from the tags present in its own XBRL, then apply that industry's
# composition rules: an explicit total line when the filer reports one,
# otherwise the sum of that industry's standard revenue components.

def _has_tag(facts: dict, tag: str) -> bool:
    return tag in facts.get("facts", {}).get("us-gaap", {})


def _latest_val(facts: dict, tag: str):
    d = _get_concept_annual(facts, tag) or {}
    if not d:
        return None
    return d[max(d.keys())]


def _material(facts: dict, tag: str, ref: float, threshold: float = 0.2) -> bool:
    """True only if this tag carries a MATERIAL share of the company's income
    statement. Many ordinary companies incidentally report a small
    OperatingLeaseLeaseIncome (subleasing office space) - presence alone must
    never reclassify them as a REIT."""
    v = _latest_val(facts, tag)
    return v is not None and ref and v >= threshold * ref


def _detect_filer_profile(facts: dict) -> str:
    # Reference scale: the largest ordinary revenue line reported
    ref = 0.0
    for t in ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
              "SalesRevenueNet"):
        v = _latest_val(facts, t)
        if v and v > ref:
            ref = v

    # If the filer publishes NO conventional revenue line, it is definitively
    # not a standard filer - materiality cannot be judged against a zero
    # reference, so fall back to presence-based classification.
    if not ref:
        if _has_tag(facts, "PremiumsEarnedNet"):
            return "insurance"
        if (_has_tag(facts, "InterestAndDividendIncomeOperating")
                or _has_tag(facts, "InterestIncomeExpenseNet")):
            return "bank"
        if (_has_tag(facts, "OperatingLeaseLeaseIncome")
                or _has_tag(facts, "RealEstateRevenueNet")):
            return "reit"
        if _has_tag(facts, "RegulatedAndUnregulatedOperatingRevenue"):
            return "utility"

    if _material(facts, "PremiumsEarnedNet", ref):
        return "insurance"
    if (_material(facts, "InterestAndDividendIncomeOperating", ref)
            or _material(facts, "InterestIncomeExpenseNet", ref)):
        return "bank"
    if (_material(facts, "OperatingLeaseLeaseIncome", ref, 0.5)
            or _material(facts, "RealEstateRevenueNet", ref, 0.5)):
        return "reit"
    if _has_tag(facts, "RegulatedAndUnregulatedOperatingRevenue"):
        return "utility"
    if (_has_tag(facts, "PaymentsToExploreAndDevelopOilAndGasProperties")
            or _has_tag(facts, "DepletionOfOilAndGasProperties")
            or _has_tag(facts, "PaymentsToAcquireOilAndGasProperty")):
        return "energy"
    return "standard"


REVENUE_RULES = {
    # totals: authoritative single-line revenue, in preference order
    # parts:  components to SUM when the filer reports no total line
    "reit": {
        "totals": ["Revenues", "RealEstateRevenueNet"],
        "parts":  ["OperatingLeaseLeaseIncome", "TenantReimbursementRevenue",
                   "RevenueFromContractWithCustomerExcludingAssessedTax"],
    },
    "bank": {
        "totals": ["RevenuesNetOfInterestExpense", "Revenues"],
        "parts":  ["InterestAndDividendIncomeOperating", "NoninterestIncome"],
        "compose": "bank",       # all components required (see _revenue_by_rules)
    },
    "insurance": {
        "totals": ["Revenues"],
        "parts":  ["PremiumsEarnedNet", "NetInvestmentIncome",
                   "RevenueFromContractWithCustomerExcludingAssessedTax"],
    },
    "utility": {
        "totals": ["Revenues", "RegulatedAndUnregulatedOperatingRevenue"],
        "parts":  [],
    },
    "standard": {
        # EXACT original priority order - standard filers must extract
        # identically to before these industry profiles were introduced
        "totals": ["RevenueFromContractWithCustomerExcludingAssessedTax",
                   "Revenues",
                   "SalesRevenueNet",
                   "RevenueFromContractWithCustomerIncludingAssessedTax"],
        "parts":  [],
    },
}

# Expense structure differs by industry too: insurers report
# BenefitsLossesAndExpenses; banks report NoninterestExpense; REITs and
# utilities report OperatingExpenses AS their full operating cost (no COGS),
# whereas for a manufacturer OperatingExpenses excludes COGS and must not be
# used alone.
EXPENSE_RULES = {
    "insurance": ["BenefitsLossesAndExpenses", "CostsAndExpenses"],
    "bank":      ["NoninterestExpense", "CostsAndExpenses"],
    "reit":      ["CostsAndExpenses", "OperatingExpenses"],
    "utility":   ["CostsAndExpenses", "OperatingExpenses"],
    "standard":  ["CostsAndExpenses"],
}


# Capex and depreciation vary by industry as much as revenue does.
# REIT capex = acquisitions + development + capital improvements (three
# separate lines). Energy capex = exploration & development spending.
# Depreciation may be one combined line, or components to be summed
# (energy adds depletion, which dwarfs ordinary depreciation).
CAPEX_RULES = {
    "reit": {"totals": [],
             "parts": ["PaymentsToAcquireRealEstate",
                       "PaymentsToDevelopRealEstateAssets",
                       "PaymentsForCapitalImprovements",
                       "PaymentsToAcquirePropertyPlantAndEquipment"]},
    "energy": {"totals": [],
               "parts": ["PaymentsToExploreAndDevelopOilAndGasProperties",
                         "PaymentsToAcquireOilAndGasProperty",
                         "PaymentsToAcquirePropertyPlantAndEquipment"]},
    "bank": {"totals": ["PaymentsToAcquirePropertyPlantAndEquipment"], "parts": []},
    "insurance": {"totals": ["PaymentsToAcquirePropertyPlantAndEquipment"], "parts": []},
    "utility": {"totals": ["PaymentsToAcquirePropertyPlantAndEquipment",
                           "PaymentsToAcquireProductiveAssets"], "parts": []},
    "standard": {"totals": ["PaymentsToAcquirePropertyPlantAndEquipment",
                            "PaymentsToAcquireProductiveAssets"], "parts": []},
}

DEPRECIATION_RULES = {
    "energy": {"totals": ["DepreciationDepletionAndAmortization"],
               "parts": ["Depreciation", "DepletionOfOilAndGasProperties",
                         "AmortizationOfIntangibleAssets"]},
    "standard": {"totals": ["DepreciationDepletionAndAmortization",
                            "DepreciationAmortizationAndAccretionNet",
                            "DepreciationAndAmortization"],
                 "parts": ["Depreciation", "AmortizationOfIntangibleAssets"]},
}


def _compose_revenue(facts: dict, profile: str):
    """Standard extraction is authoritative. The industry series replaces it
    only if the standard series is structurally impossible MORE OFTEN - and
    the decision is made ONCE for the whole company, so the series never
    switches source between years."""
    std, std_basis = _revenue_by_rules(facts, REVENUE_RULES["standard"])
    if profile == "standard":
        if std:
            return std, std_basis
        # Standard extraction found nothing at all - try every industry's
        # component set rather than returning a company with no revenue.
        for _prof, _rules in REVENUE_RULES.items():
            if _prof == "standard" or not _rules.get("parts"):
                continue
            alt, alt_basis = _revenue_by_rules(facts, _rules)
            if alt:
                return alt, alt_basis
        return std, std_basis

    if profile == "bank":
        _b, _bb = _bank_revenue(facts)
        if _b:
            return _b, _bb
    ind, ind_basis = _revenue_by_rules(
        facts, REVENUE_RULES.get(profile, REVENUE_RULES["standard"]))

    dep = _get_concept_annual(facts, "DepreciationDepletionAndAmortization",
                              "DepreciationAndAmortization") or {}
    iex = _get_concept_annual(facts, "InterestExpense") or {}

    def violation_rate(series):
        if not series:
            return 1.0
        bad = 0
        for y, v in series.items():
            if v is None or v <= 0:
                bad += 1
                continue
            d, x = dep.get(y), iex.get(y)
            if (d and v < d) or (x and v < x):
                bad += 1
        return bad / len(series)

    vs, vi = violation_rate(std), violation_rate(ind)
    recent = _recent_years(facts)
    latest = max(recent) if recent else None
    if latest is not None and latest not in std and latest in ind:
        # The standard series stops before the filer's latest year and the
        # industry one does not (Xcel, DTE: Revenues ends 2017-18, regulated
        # and unregulated operating revenue runs to 2025). 28 Dec 2026.
        out, out_basis = ind, ind_basis
    elif vi < vs:                  # industry series is structurally sounder
        out, out_basis = ind, ind_basis
    elif std:
        out, out_basis = std, std_basis
    else:
        out, out_basis = ind, ind_basis
    if profile == "bank" and out:
        # A bank whose total line stops (M&T, Wells Fargo: latest year
        # missing) gets that year from its complete components, if it is
        # scale-consistent with the nearest year (28 Dec 2026).
        out, out_basis = dict(out), dict(out_basis)
        for y, v in _bank_revenue_parts(facts).items():
            if y in out or not v or v <= 0:
                continue
            nearest = min(out.keys(), key=lambda yy: abs(yy - y))
            ref = out.get(nearest)
            if ref and 0.33 <= v / ref <= 3.0:
                out[y] = v
                out_basis[y] = "fill_sum:net interest income+NoninterestIncome"
        keys = sorted(out, reverse=True)
        out, out_basis = {y: out[y] for y in keys}, {y: out_basis[y] for y in keys}
    return out, out_basis


def _compose_by_rules(facts: dict, rules: dict):
    """Totals first (authoritative single line); else SUM the components."""
    result, basis = {}, {}
    for tag in rules.get("totals", []):
        for y, v in (_get_concept_annual(facts, tag) or {}).items():
            if v is not None and y not in result:
                result[y] = v
                basis[y]  = f"total:{tag}"
    parts = rules.get("parts", [])
    if parts:
        part_data = [(t, _get_concept_annual(facts, t) or {}) for t in parts]
        years = set()
        for _, d in part_data:
            years |= set(d.keys())
        for y in years:
            if y in result:
                continue
            present = [(t, d[y]) for t, d in part_data if d.get(y) is not None]
            if present:
                result[y] = sum(v for _, v in present)
                basis[y]  = "sum:" + "+".join(t for t, _ in present)
    return result, basis


BALANCE_RULES = {
    "reit": {
        "net_ppe": ["RealEstateInvestmentPropertyNet",
                    "RealEstateInvestmentPropertyAtCost",
                    "PropertyPlantAndEquipmentNet"],
        "cash":    ["CashAndCashEquivalentsAtCarryingValue"],
        "investments": ["EquityMethodInvestments", "LongTermInvestments"],
    },
    "bank": {
        "net_ppe": ["PropertyPlantAndEquipmentNet", "PremisesAndEquipmentNet"],
        "cash":    ["CashAndDueFromBanks", "CashAndCashEquivalentsAtCarryingValue",
                    "InterestBearingDepositsInBanks"],
        "investments": ["AvailableForSaleSecuritiesDebtSecurities",
                        "HeldToMaturitySecurities", "LongTermInvestments"],
    },
    "insurance": {
        "net_ppe": ["PropertyPlantAndEquipmentNet"],
        "cash":    ["CashAndCashEquivalentsAtCarryingValue"],
        "investments": ["DebtSecuritiesAvailableForSaleExcludingAccruedInterest",
                        "AvailableForSaleSecuritiesDebtSecurities",
                        "HeldToMaturitySecurities", "LongTermInvestments"],
    },
    "standard": {
        "net_ppe": ["PropertyPlantAndEquipmentNet"],
        "cash":    ["CashAndCashEquivalentsAtCarryingValue",
                    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
        "investments": ["LongTermInvestments", "MarketableSecuritiesNoncurrent",
                        "AvailableForSaleSecuritiesNoncurrent"],
    },
}


def _compose_annual(facts: dict, tags: list):
    """Per-year merge of alternative tags for the SAME line, in priority order.

    _get_concept_annual stops at the first tag that has any data at all, even
    when that tag was abandoned years ago. Live examples: KLA's
    OperatingIncomeLoss ends in FY2014 and ConocoPhillips' CostsAndExpenses in
    2016, so a first-tag-wins read returns a series that misses every year the
    model uses. Here each year is taken from the first tag that reports it.
    Returns ({year: value}, {year: tag}) most recent first.
    """
    out, basis = {}, {}
    for tag in tags:
        for y, v in (_get_concept_annual(facts, tag) or {}).items():
            if v is not None and y not in out:
                out[y], basis[y] = v, tag
    keys = sorted(out, reverse=True)
    return {y: out[y] for y in keys}, {y: basis[y] for y in keys}


# Current marketable securities (decided 27 Dec 2026). Not cash, so the cash
# tags miss them, and without their own line they fell inside "other current
# assets" and so inside WORKING CAPITAL: Arista's $9.0B Year 0 working capital
# was mostly securities, every year of growth "invested" more of it, and the
# equity bridge never added it. The DCF takes a "Current Investments" line
# out of working capital and adds it in the bridge, as for India. Alternative
# tags for the same line: the first one reported for a year is used.
CURRENT_INVESTMENT_TAGS = [
    "ShortTermInvestments",
    "MarketableSecuritiesCurrent",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "AvailableForSaleSecuritiesCurrent",
    "HeldToMaturitySecuritiesCurrent",
    "OtherShortTermInvestments",
    "TradingSecuritiesCurrent",
]


def _compose_instant(facts: dict, tags: list):
    """First authoritative instant tag wins (balance-sheet lines are totals,
    not components - summing them would double-count)."""
    out = {}
    for tag in tags:
        for y, v in (_get_concept_instant(facts, tag) or {}).items():
            if v is not None and y not in out:
                out[y] = v
    return out


def _bank_net_interest_income(facts: dict) -> dict:
    """Net interest income, {year: value}: its own tag, or gross interest
    income less interest expense."""
    nii, _ = _compose_annual(facts, ["InterestIncomeExpenseNet"])
    gross, _ = _compose_annual(facts, ["InterestAndDividendIncomeOperating",
                                       "InterestIncomeOperating"])
    iexp, _ = _compose_annual(facts, ["InterestExpense", "InterestExpenseOperating"])
    for y, g in gross.items():
        if y not in nii and iexp.get(y) is not None:
            nii[y] = g - iexp[y]
    return nii


def _bank_gross_parts(facts: dict) -> dict:
    """Gross interest income + non-interest income, {year: value}. Used only
    to recognise a Revenues line that is the gross sum (rejected for banks)."""
    gross, _ = _compose_annual(facts, ["InterestAndDividendIncomeOperating",
                                       "InterestIncomeOperating"])
    nii, _ = _compose_annual(facts, ["InterestIncomeExpenseNet"])
    iexp, _ = _compose_annual(facts, ["InterestExpense", "InterestExpenseOperating"])
    for y, v in nii.items():
        if y not in gross and iexp.get(y) is not None:
            gross[y] = v + iexp[y]
    nonint, _ = _compose_annual(facts, ["NoninterestIncome"])
    return {y: gross[y] + nonint[y] for y in set(gross) & set(nonint)}


def _bank_revenue_parts(facts: dict) -> dict:
    """Bank revenue from its components on the NET definition, {year: value},
    only for years with BOTH net interest income and non-interest income.

    Decided with Yllod, 28 Dec 2026: every bank on one definition, net
    interest income + non-interest income (the "total revenue" banks report
    and brokers use). Before (28b-28e) the components were summed GROSS while
    banks that file a total line were stored NET, so US banks sat on three
    definitions: Wells Fargo net, Synchrony gross, and M&T net to FY2023 then
    gross (a false +39% in FY2024). Net revenue is never larger than gross,
    so the lender test (interest expense as a share of revenue) can only read
    higher, never lower."""
    nii = _bank_net_interest_income(facts)
    nonint, _ = _compose_annual(facts, ["NoninterestIncome"])
    return {y: nii[y] + nonint[y] for y in sorted(set(nii) & set(nonint), reverse=True)}


def _bank_revenue(facts: dict):
    """One net revenue series for a bank, ({year: value}, {year: basis}).
    Per year: the bank's reported net revenue line (RevenuesNetOfInterestExpense),
    else net interest income + non-interest income, else a Revenues line,
    used only when, on the years it shares with the net series, it is the
    same figure (median within 5%), and never for a year where it equals the
    gross sum (within 3%)."""
    rep, _ = _compose_annual(facts, ["RevenuesNetOfInterestExpense"])
    parts = _bank_revenue_parts(facts)
    out, basis = {}, {}
    for y in set(rep) | set(parts):
        if rep.get(y) is not None and rep[y] > 0:
            out[y], basis[y] = rep[y], "total:RevenuesNetOfInterestExpense"
        elif parts.get(y) is not None and parts[y] > 0:
            out[y], basis[y] = parts[y], "sum:net interest income+NoninterestIncome"
    revs, _ = _compose_annual(facts, ["Revenues"])
    gp = _bank_gross_parts(facts)
    # Classify the Revenues line as a whole on the years it shares with the
    # net series: used only when it is the same figure (median within 5%).
    # A ratio test against the NEAREST year (28f) rejected real growth:
    # Robinhood, Schwab 2020 (TD Ameritrade) and VICI lost years in the 28f
    # comparison. With no shared year it is used, except a year equal to
    # the gross sum.
    shared = [y for y in revs if y in out and revs[y] and out[y]]
    use_revs = True
    if out and shared:
        ratios = sorted(revs[y] / out[y] for y in shared)
        use_revs = abs(ratios[len(ratios) // 2] - 1) <= 0.05
    for y, v in sorted(revs.items(), reverse=True):
        if not use_revs or y in out or v is None or v <= 0:
            continue
        g = gp.get(y)
        if g and abs(v / g - 1) <= 0.03:
            continue                       # the gross sum, not net revenue
        out[y], basis[y] = v, "total:Revenues"
    keys = sorted(out, reverse=True)
    return {y: out[y] for y in keys}, {y: basis[y] for y in keys}


def _recent_years(facts: dict, n: int = 6) -> set:
    """The filer's latest n fiscal years, from its net income line."""
    ni = _get_concept_annual(facts, "NetIncomeLoss", "ProfitLoss",
                             "NetIncomeLossAvailableToCommonStockholdersBasic") or {}
    return set(sorted(ni, reverse=True)[:n])


def _revenue_by_rules(facts: dict, rules: dict):
    """Pick ONE concept for the whole series, never a different tag per year.

    A source that flips mid-series (Revenues in FY2024, a small fee-income
    tag in FY2023) manufactures fake growth rates like -84% / +579% - and
    DCF projections are driven by exactly those year-over-year changes, so
    an inconsistent series is more damaging than a uniformly imperfect one.
    Selection = best year coverage, ties broken by the rules' priority order.
    """
    # Select by year coverage first. Among concepts with (near-)equal
    # coverage, prefer the one with the larger median value: an aggregate
    # revenue line cannot be SMALLER than a concept nested inside it
    # (ASC-606 contract revenue is a subset of total Revenues). Extra Space
    # Storage reports both - Revenues ~$3.3B and contract revenue ~$0.16B of
    # tenant fees - and list-order tiebreaking picked the $0.16B line.
    import statistics as _stats
    _cands = []
    for tag in rules["totals"]:
        d = _get_concept_annual(facts, tag) or {}
        if d:
            _cands.append((tag, d))

    best_tag, best_data, best_cov = None, {}, 0
    if _cands:
        # Most years of history, then the larger median (unchanged). On
        # 28 Dec 2026 a recent-years rule was tried here and reverted: on all
        # 517 US companies it swapped total revenue for contract revenue only
        # (Walmart without membership income, Centene, Molson Coors gross of
        # excise, Snap-on without financial services). L3Harris is fixed by
        # the nearest-year gap-fill below instead.
        _top_cov = max(len(d) for _, d in _cands)
        _finalists = [(t, d) for t, d in _cands if len(d) >= _top_cov - 1]
        best_tag, best_data = max(
            _finalists,
            key=lambda td: _stats.median([v for v in td[1].values() if v is not None] or [0]))
        best_cov = len(best_data)

    if best_cov:
        result = dict(best_data)
        basis  = {y: f"total:{best_tag}" for y in best_data}
        # Gap-fill missing years from the other candidate tags, but ONLY when
        # the value is scale-consistent with its nearest known year. This keeps
        # full coverage (a missing latest year breaks the DCF entirely) while
        # still blocking the order-of-magnitude source flips that fabricated
        # -84% / +579% growth rates.
        # Nearest years first, repeated until nothing changes, so each fill
        # is checked against an adjacent year, not a distant one.
        _pool = {}
        for tag in rules["totals"]:
            if tag == best_tag:
                continue
            for y, v in (_get_concept_annual(facts, tag) or {}).items():
                if v is not None and v > 0 and y not in result:
                    _pool.setdefault(y, []).append((v, tag))   # tags in rule order
        while _pool and result:
            y = min(_pool, key=lambda yy: min(abs(yy - k) for k in result))
            ref = result[min(result.keys(), key=lambda yy: abs(yy - y))]
            for v, tag in _pool.pop(y):
                if ref and 0.33 <= v / ref <= 3.0:
                    result[y] = v
                    basis[y]  = f"fill:{tag}"
                    break

        # Still-missing years: compose from this industry's COMPONENTS.
        # Banks in particular often stop publishing a single Revenues line
        # for the newest year while the components (interest income +
        # non-interest income) are present - previously unreachable because
        # the totals branch never fell through to parts.
        parts = rules.get("parts", [])
        if rules.get("compose") == "bank":
            for y, v in _bank_revenue_parts(facts).items():
                if y in result or v is None or v <= 0:
                    continue
                nearest = min(result.keys(), key=lambda yy: abs(yy - y), default=None)
                ref = result.get(nearest) if nearest is not None else None
                if ref and 0.33 <= v / ref <= 3.0:
                    result[y] = v
                    basis[y] = "fill_sum:net interest income+NoninterestIncome"
            parts = []          # never a partial sum of components
        if parts:
            pdata = [(t, _get_concept_annual(facts, t) or {}) for t in parts]
            pdata = [(t, d) for t, d in pdata if d]
            if pdata:
                pyears = set()
                for _, d in pdata:
                    pyears |= set(d.keys())
                for y in sorted(pyears):
                    if y in result:
                        continue
                    present = [(t, d[y]) for t, d in pdata if d.get(y) is not None]
                    if not present:
                        continue
                    v = sum(val for _, val in present)
                    nearest = min(result.keys(), key=lambda yy: abs(yy - y),
                                  default=None)
                    if nearest is None:
                        continue
                    ref = result[nearest]
                    if ref and v > 0 and 0.33 <= v / ref <= 3.0:
                        result[y] = v
                        basis[y]  = "fill_sum:" + "+".join(t for t, _ in present)
        return result, basis

    # No single total line - compose from this industry's components, using
    # only years where the SAME component set is available
    parts = rules.get("parts", [])
    if not parts:
        return {}, {}
    if rules.get("compose") == "bank":
        comp = _bank_revenue_parts(facts)
        return dict(comp), {y: "sum:net interest income+NoninterestIncome" for y in comp}
    part_data = [(t, _get_concept_annual(facts, t) or {}) for t in parts]
    part_data = [(t, d) for t, d in part_data if d]
    if not part_data:
        return {}, {}
    common_years = set.intersection(*[set(d.keys()) for _, d in part_data])
    if not common_years:                      # fall back to the widest part
        t, d = max(part_data, key=lambda td: len(td[1]))
        return dict(d), {y: f"part:{t}" for y in d}
    label = "sum:" + "+".join(t for t, _ in part_data)
    result = {y: sum(d[y] for _, d in part_data) for y in common_years}
    return result, {y: label for y in result}


def _build_dataframes(facts: dict):
    # ── Income statement concepts ─────────────────────────────────────────────
    # ── Filer profile: read the STRUCTURE of this company's own statements ──
    profile = _detect_filer_profile(facts)
    revenue, revenue_basis = _compose_revenue(facts, profile)

    # Alternative tags for the same line are merged year by year, so a tag the
    # filer abandoned years ago no longer hides the one it uses now.
    cost_revenue, _ = _compose_annual(facts, ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"])
    # CostsAndExpenses = TOTAL costs incl COGS + OpEx (what we want for NOP).
    # OperatingExpenses alone EXCLUDES COGS for most companies.
    costs_and_expenses = _get_concept_annual(facts, "CostsAndExpenses")
    operating_expenses = _get_concept_annual(facts, "OperatingExpenses")
    operating_income = _get_concept_annual(facts, "OperatingIncomeLoss")
    pretax, _ = _compose_annual(facts, [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"])
    tax_expense  = _get_concept_annual(facts, "IncomeTaxExpenseBenefit")
    interest_exp, _ = _compose_annual(facts, [
        "InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
        "InterestExpenseBorrowings", "InterestAndDebtExpense"])
    # A year whose income statement tags no interest (NVR 2025: expense tagged
    # for 2022-2024, nothing for 2025) takes the interest paid from the cash
    # flow statement, which is close to the expense (NVR 2024: 29.2 paid vs
    # 27.8 expensed, $m). Only for filers that tag interest expense in some
    # year: a filer that never does (PACCAR, whose captive finance arm's
    # borrowing costs are operating costs) is left without, not guessed.
    if interest_exp:
        _ipaid = _get_concept_annual(facts, "InterestPaidNet", "InterestPaid")
        for _y, _v in _ipaid.items():
            if _y not in interest_exp and _v is not None:
                interest_exp[_y] = abs(_v)
    # Interest income is REVENUE for a bank but other income for a corporate.
    # Extracted but not yet consumed downstream - a bank-specific valuation
    # model would need it; the cash-flow DCF correctly refuses banks instead.
    _interest_income_unused = _get_concept_annual(
        facts, "InvestmentIncomeInterest", "InterestAndDividendIncomeOperating")
    # Net income: NetIncomeLoss is the standard tag, but REITs and companies
    # with non-controlling interests frequently report only ProfitLoss (total
    # incl. NCI) or the available-to-common variant. AvalonBay had NI for just
    # 2 of 6 years and Essex none at all - which silently broke ROE, cash
    # conversion and tax-rate derivation downstream.
    net_income = _get_concept_annual(facts, "NetIncomeLoss")
    for _ni_tag in ("ProfitLoss",
                    "NetIncomeLossAvailableToCommonStockholdersBasic",
                    "IncomeLossFromContinuingOperationsIncludingPortionAttributableToNoncontrollingInterest",
                    "IncomeLossFromContinuingOperations"):
        _extra = _get_concept_annual(facts, _ni_tag) or {}
        for _y, _v in _extra.items():
            if _y not in net_income and _v is not None:
                net_income[_y] = _v
    depreciation, depr_basis = _compose_by_rules(
        facts, DEPRECIATION_RULES.get(profile, DEPRECIATION_RULES["standard"]))

    # Pre-tax income for filers that tag no pre-tax line (Casey's, found
    # 1 Jan 2027: no ...BeforeIncomeTaxes tag in any year, so pre-tax income
    # and every expense series built from it were empty). Rebuilt as profit
    # including minority interests, less discontinued operations, plus the
    # tax charge; only in years where the tax charge is reported.
    _pl  = _get_concept_annual(facts, "ProfitLoss")
    _nil = _get_concept_annual(facts, "NetIncomeLoss")
    _nci = _get_concept_annual(facts, "NetIncomeLossAttributableToNoncontrollingInterest")
    _disc = _get_concept_annual(
        facts, "IncomeLossFromDiscontinuedOperationsNetOfTax",
        "IncomeLossFromDiscontinuedOperationsNetOfTaxAttributableToReportingEntity")
    pretax_basis = {}
    for _y, _tx in tax_expense.items():
        if _y in pretax or _tx is None:
            continue
        if _pl.get(_y) is not None:
            _ni = _pl[_y]
        elif _nil.get(_y) is not None:
            _ni = _nil[_y] + (_nci.get(_y) or 0)
        else:
            continue
        pretax[_y] = _ni - (_disc.get(_y) or 0) + _tx
        pretax_basis[_y] = "net income + tax"

    # Cost of goods EXCLUDING depreciation (Casey's: "cost of goods sold,
    # exclusive of depreciation and amortization, shown separately below").
    # Kept out of cost_revenue on purpose: COGS + OpEx built from it would
    # leave depreciation out of total expenses, and the DCF (operating profit
    # = revenue - total expenses, then depreciation added back) would never
    # deduct it. It is used for the stored cost of revenue (inventory and
    # payable days) and for its own expense series below.
    cogs_ex_da = _get_concept_annual(
        facts, "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization")

    # ── Balance sheet concepts (instantaneous) ────────────────────────────────
    current_assets      = _get_concept_instant(facts, "AssetsCurrent")
    current_liabilities = _get_concept_instant(facts, "LiabilitiesCurrent")
    # ── Working-capital components ───────────────────────────────────────
    # Receivables scale with revenue; inventory and payables scale with cost
    # of revenue. Without these three lines, working capital had to be
    # projected from aggregate current assets/liabilities as independent
    # growth curves, which is arbitrary.
    accounts_receivable = _compose_instant(facts, [
        "AccountsReceivableNetCurrent",
        "ReceivablesNetCurrent",
        "AccountsAndOtherReceivablesNetCurrent",
        "AccountsReceivableGrossCurrent",
    ])
    inventory = _compose_instant(facts, [
        "InventoryNet",
        "InventoryGross",
        "InventoryFinishedGoodsNetOfReserves",
    ])
    accounts_payable = _compose_instant(facts, [
        "AccountsPayableCurrent",
        "AccountsPayableTradeCurrent",
        "AccountsPayableAndAccruedLiabilitiesCurrent",
    ])

    _bs_rules = BALANCE_RULES.get(profile, BALANCE_RULES["standard"])
    cash                = _compose_instant(facts, _bs_rules["cash"])
    # Debt. Same definition as before (borrowings due within a year plus
    # long-term borrowings), but alternative tags are merged year by year.
    # "LongTermDebt" is the TOTAL including the current portion, so it is kept
    # separate: adding LongTermDebtCurrent to it counted the current portion
    # twice. Finance-lease variants are the same balance-sheet line tagged by
    # filers that combine debt and finance leases.
    short_term_debt     = _compose_instant(facts, ["LongTermDebtCurrent", "DebtCurrent",
                                                   "LongTermDebtAndCapitalLeaseObligationsCurrent"])
    net_ppe             = _compose_instant(facts, _bs_rules["net_ppe"])
    long_term_debt      = _compose_instant(facts, ["LongTermDebtNoncurrent",
                                                   "LongTermDebtAndCapitalLeaseObligations"])
    long_term_debt_total = _compose_instant(facts, ["LongTermDebt"])
    total_equity        = _get_concept_instant(facts, "StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
    long_term_inv       = _compose_instant(facts, _bs_rules["investments"])
    # Only for filers with a classified balance sheet; banks and insurers
    # hold securities as their operating assets.
    current_inv         = (_compose_instant(facts, CURRENT_INVESTMENT_TAGS)
                           if profile not in ("bank", "insurance") else {})
    minority_interest   = _get_concept_instant(facts, "MinorityInterest")

    # ── Cash flow concepts ────────────────────────────────────────────────────
    capex, capex_basis  = _compose_by_rules(
        facts, CAPEX_RULES.get(profile, CAPEX_RULES["standard"]))
    operating_cf        = _get_concept_annual(
        facts,
        "NetCashProvidedByUsedInOperatingActivities",
        # some filers report only the continuing-operations variant
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
    # Dividends paid to common shareholders, for the residual income payout
    # (preferred dividends are not the common holders' payout)
    dividends_paid = {y: abs(v) for y, v in _get_concept_annual(
        facts, "PaymentsOfDividendsCommonStock", "PaymentsOfDividends").items()
        if v is not None}

    # ── Determine common years ────────────────────────────────────────────────
    years = _series_to_columns(revenue, current_assets, net_income, limit=6)
    if not years:
        raise RuntimeError("No annual financial data found in SEC filings.")

    col_labels = [str(y) for y in years]

    def row(concept_dict):
        return [concept_dict.get(y) for y in years]

    # ── Total Expenses: pick ONE consistent series for all years ─────────────
    # A source that changes between years (CostsAndExpenses in FY24, a partial
    # line in FY23) fabricates growth rates that flow straight into the DCF
    # projection. Priority order preserved; COGS+OpEx requires BOTH present
    # (treating a missing COGS as zero produced McKesson's 98% margin).
    _exp_series = []
    if costs_and_expenses:
        _exp_series.append(("CostsAndExpenses", costs_and_expenses))
    _both = {y: cost_revenue[y] + operating_expenses[y]
             for y in set(cost_revenue) & set(operating_expenses)}
    if _both:
        _exp_series.append(("COGS+OpEx", _both))
    # COGS excluding D&A + OpEx, with D&A added when it sits outside OpEx.
    # Which one holds is read from the accounting identity, year by year:
    # revenue - total expenses = operating profit = pre-tax income + interest
    # (other non-operating items aside). D&A is added when that brings the
    # identity closer; a year where neither version comes within 2% of
    # revenue, or where pre-tax income or interest is missing, is left out
    # rather than guessed.
    _exda = {}
    for y in set(cogs_ex_da) & set(operating_expenses) & set(depreciation):
        r_y, pt_y, ie_y = revenue.get(y), pretax.get(y), interest_exp.get(y)
        c_y, o_y, d_y = cogs_ex_da[y], operating_expenses[y], depreciation[y]
        if not r_y or pt_y is None or ie_y is None or None in (c_y, o_y, d_y):
            continue
        target = r_y - (pt_y + abs(ie_y))
        with_da, without = c_y + o_y + d_y, c_y + o_y
        best = with_da if abs(with_da - target) <= abs(without - target) else without
        if abs(best - target) <= 0.02 * abs(r_y):
            _exda[y] = best
    if _exda:
        _exp_series.append(("COGS ex D&A+OpEx(+D&A)", _exda))
    _derived = {y: revenue[y] - operating_income[y]
                for y in set(revenue) & set(operating_income)}
    if _derived:
        _exp_series.append(("Revenue-EBIT", _derived))
    for _tag in EXPENSE_RULES.get(profile, EXPENSE_RULES["standard"]):
        _d = _get_concept_annual(facts, _tag) or {}
        if _d:
            _exp_series.append((_tag, _d))
    # Last resort, for filers whose income statement has no operating-income
    # or total-cost line at all (Eli Lilly goes straight from expense lines to
    # "income before income taxes"). Operating profit is rebuilt as pre-tax
    # income plus interest expense, the usual EBIT approximation; other
    # non-operating income stays inside it. Only for operating companies:
    # banks and insurers have interest as an operating cost. Interest must be
    # reported for the year, otherwise the year is skipped rather than
    # assuming zero.
    if profile not in ("bank", "insurance"):
        _pt = {y: revenue[y] - (pretax[y] + interest_exp[y])
               for y in set(revenue) & set(pretax) & set(interest_exp)
               if revenue.get(y) and pretax.get(y) is not None
               and interest_exp.get(y) is not None}
        if _pt:
            _exp_series.append(("Revenue-(Pretax+Interest)", _pt))

    # ── Choose the expense series, validated against accounting identities ──
    # Two failures found in live SEC data:
    #  (a) HP redefined CostsAndExpenses in FY2022 - it now excludes COGS, so
    #      the tag reports $8.2B against $43.9B of cost of revenue. Total
    #      expenses can NEVER be less than cost of revenue, so that series is
    #      rejected outright rather than trusted for having long history.
    #  (b) AvalonBay's CostsAndExpenses covers 8 years vs 16 for
    #      OperatingIncomeLoss - measuring coverage over ALL history rejected
    #      the correct series even though it covers every year we use.
    #      Coverage is therefore measured over the TARGET years only.
    def _covers(series):
        return sum(1 for y in years if series.get(y) is not None)

    def _series_valid(series):
        for y in years:
            v = series.get(y)
            if v is None:
                continue
            if v <= 0:
                return False
            cogs_y = cost_revenue.get(y)
            if cogs_y and v < cogs_y * 0.999:      # expenses < COGS: impossible
                return False
            d_y = depreciation.get(y)
            if d_y and v < d_y * 0.999:            # expenses < D&A: impossible
                return False
        # internal discontinuity not mirrored by revenue implies the filer
        # changed the tag's meaning mid-series
        ys = [y for y in years if series.get(y) is not None]
        for a, b in zip(ys, ys[1:]):
            va, vb = series[a], series[b]
            ra, rb = revenue.get(a), revenue.get(b)
            if vb and va / vb > 3.0 or (vb and va / vb < 0.34):
                if ra and rb and rb > 0 and 0.5 <= (ra / rb) <= 2.0:
                    return False                   # expenses jumped, revenue didn't
        return True

    _target_cov = max((_covers(d) for _, d in _exp_series), default=0)
    _chosen_name, _chosen = None, {}
    for _name, _d in _exp_series:                  # priority order preserved
        if _covers(_d) >= _target_cov - 1 and _covers(_d) > 0 and _series_valid(_d):
            _chosen_name, _chosen = _name, _d
            break
    if not _chosen:                                # relax validity, keep coverage
        for _name, _d in _exp_series:
            if _covers(_d) >= _target_cov - 1 and _covers(_d) > 0:
                _chosen_name, _chosen = _name, _d
                break
    if not _chosen and _exp_series:
        _chosen_name, _chosen = max(_exp_series, key=lambda nd: _covers(nd[1]))

    # Same treatment for expenses: fill gaps from other series when the value
    # is scale-consistent, so a single missing year doesn't void the row.
    _exp_final = dict(_chosen)
    for _name, _d in _exp_series:
        if _name == _chosen_name:
            continue
        for _y, _v in _d.items():
            if _y in _exp_final or _v is None or _v <= 0:
                continue
            _near = min(_exp_final.keys(), key=lambda yy: abs(yy - _y), default=None)
            if _near is None:
                continue
            _ref = _exp_final[_near]
            if _ref and 0.33 <= _v / _ref <= 3.0:
                _exp_final[_y] = _v

    total_expenses_row = [_exp_final.get(y) for y in years]

    # Income statement DataFrame (index names match find_row searches)
    income_data = {
        "Total Revenue":           row(revenue),
        "Cost Of Revenue":         row({**cogs_ex_da, **cost_revenue}),
        "Total Expenses":          total_expenses_row,
        "Operating Income":        row(operating_income),
        "EBIT":                    row(operating_income),
        "Pretax Income":           row(pretax),
        "Tax Provision":           row(tax_expense),
        "Interest Expense":        row(interest_exp),
        "Net Income":              row(net_income),
        "Reconciled Depreciation": row(depreciation),
    }
    income_df = pd.DataFrame(income_data, index=col_labels).T

    # ── Total Debt = Long Term Debt + Current/Short Term Debt ──────────────────
    total_debt_row, debt_basis = [], {}
    for y in years:
        ltd = long_term_debt.get(y)
        std = short_term_debt.get(y)
        tot = long_term_debt_total.get(y)
        if ltd is not None:
            total_debt_row.append(ltd + (std or 0))
            debt_basis[y] = "noncurrent+current" if std is not None else "noncurrent only"
        elif tot is not None:
            # LongTermDebt already contains the current portion of long-term
            # debt; only short-term borrowings outside it would be missing.
            total_debt_row.append(tot)
            debt_basis[y] = "LongTermDebt (incl. current portion)"
        elif std is not None:
            total_debt_row.append(std)
            debt_basis[y] = "current only"
        else:
            total_debt_row.append(None)
            debt_basis[y] = "not reported"

    # Balance sheet DataFrame
    balance_data = {
        "Total Current Assets":              row(current_assets),
        "Total Current Liabilities":         row(current_liabilities),
        "Cash And Cash Equivalents":         row(cash),
        "Current Portion Of Long Term Debt": row(short_term_debt),
        "Net PPE":                           row(net_ppe),
        "Long Term Investments":             row(long_term_inv),
        "Current Investments":               row(current_inv),
        "Minority Interest":                 row(minority_interest),
        "Total Debt":                        total_debt_row,
        "Total Stockholders Equity":         row(total_equity),
        "Accounts Receivable":               row(accounts_receivable),
        "Inventory":                         row(inventory),
        "Accounts Payable":                  row(accounts_payable),
    }
    balance_df = pd.DataFrame(balance_data, index=col_labels).T

    # Cash flow DataFrame
    cashflow_data = {
        "Depreciation Amortization": row(depreciation),
        "Capital Expenditure":       row(capex),
        "Operating Cash Flow":       row(operating_cf),
        "Dividends Paid":            row(dividends_paid),
    }
    cashflow_df = pd.DataFrame(cashflow_data, index=col_labels).T

    # Structural metadata for downstream models: banks/insurers file
    # UNCLASSIFIED balance sheets - working capital is not merely missing,
    # it is undefined for them, and a cash-flow DCF is inappropriate.
    try:
        income_df.attrs["filer_profile"]  = profile
        income_df.attrs["nwc_applicable"] = profile not in ("bank", "insurance")
        income_df.attrs["revenue_basis"]  = revenue_basis
    except Exception:
        pass

    # Provenance for diagnosis: which concept produced each series
    try:
        income_df.attrs["extraction_report"] = {
            "profile":        profile,
            "revenue_basis":  revenue_basis,
            "expense_source": _chosen_name,
            "capex_basis":    capex_basis,
            "depr_basis":     depr_basis,
            "revenue":        dict(revenue),
            "total_expenses": {y: v for y, v in zip(years, total_expenses_row)},
            "operating_cf":   dict(operating_cf),
            "net_income":     dict(net_income),
            "depreciation":   dict(depreciation),
            "capex":          dict(capex),
            "debt_basis":     debt_basis,
            "total_debt":     {y: v for y, v in zip(years, total_debt_row)},
        }
    except Exception:
        pass

    return income_df, balance_df, cashflow_df, net_income, total_equity


# ── Public entry point ──────────────────────────────────────────────────────────

# A ticker the SEC map now gives to a new listed parent that has filed no
# 10-K yet: its history is in the predecessor's filings (28 Dec 2026).
PREDECESSOR_CIK = {
    "SYY": ("0000096021", "Sysco Corp; Sysco Holdings Corp, formed for the Jetro "
                          "Restaurant Depot deal, now carries the ticker"),
}


def _has_annual_facts(facts: dict) -> bool:
    for node in facts.get("facts", {}).get("us-gaap", {}).values():
        for items in node.get("units", {}).values():
            if any(str(it.get("form", "")).startswith("10-K") for it in items):
                return True
    return False


def get_sec_company_data(ticker: str):
    """
    Returns (info, income_df, balance_df, cashflow_df) for a US ticker,
    using SEC EDGAR as the data source. Raises if ticker is not a US filer.

    Note: SEC provides financial statements but NOT live price/market cap.
    Those still need to come from a price source (yfinance quote, or a
    cheap price-only API). The `info` dict here fills financial fields and
    leaves price fields as None for the caller to populate.
    """
    cik = ticker_to_cik(ticker)
    if not cik:
        raise RuntimeError(f"{ticker} not found in SEC EDGAR (not a US filer?).")

    facts = _fetch_company_facts(cik)
    pred = PREDECESSOR_CIK.get(ticker.upper())
    if pred and not _has_annual_facts(facts):
        print(f"  {ticker}: CIK {cik} has filed no 10-K yet; using the predecessor "
              f"CIK {pred[0]} ({pred[1]})")
        facts = _fetch_company_facts(pred[0])
    income_df, balance_df, cashflow_df, net_income, total_equity = _build_dataframes(facts)
    # No revenue line for the latest year in the SEC data (APA, Vivmark and
    # Skydance file theirs only under their own extension tags, which the
    # companyfacts API does not carry): a valuation on it is impossible, so
    # the caller's fallback source is used instead (28 Dec 2026).
    _latest = income_df.columns[0] if len(income_df.columns) else None
    _rev = (income_df.loc["Total Revenue", _latest]
            if (_latest is not None and "Total Revenue" in income_df.index) else None)
    if _rev is None or _rev != _rev or _rev <= 0:
        raise RuntimeError(f"{ticker}: SEC filings carry no revenue line for FY{_latest} "
                           f"(extension tag only); use the fallback source")

    # Most recent year's values for the info dict
    def latest(df, row_name):
        # None, not NaN, when the latest year is missing: NaN is truthy, so
        # "latest(...) or 0.0" used to pass NaN through to the DCF.
        try:
            v = float(df.loc[row_name].iloc[0])
            return v if v == v and abs(v) != float("inf") else None
        except Exception:
            return None

    total_debt = latest(balance_df, "Total Debt") or 0.0
    total_cash = latest(balance_df, "Cash And Cash Equivalents") or 0.0
    equity_latest = latest(balance_df, "Total Stockholders Equity")

    # Shares outstanding from SEC (dei taxonomy)
    shares, shares_as_of, shares_note = _get_shares_outstanding(facts, with_detail=True)
    if shares_note:
        print(f"  {ticker}: shares: {shares_note}")

    # Sector from SEC submissions (SIC code) - needed for Relative Valuation
    sector = "Unknown"
    try:
        sub_url = SEC_SUBMISSIONS_URL.format(cik=cik)
        time.sleep(0.12)
        with httpx.Client(timeout=20.0) as client:
            sub_resp = client.get(sub_url, headers=SEC_HEADERS)
        if sub_resp.status_code == 200:
            sub_data = sub_resp.json()
            sic      = sub_data.get("sic", "")
            sector   = _sic_to_sector(sic)
    except Exception:
        pass

    info = {
        # Financial fields from SEC
        "longName":           company_title(ticker),
        "totalDebt":          total_debt,
        "totalCash":          total_cash,
        "netIncome":          latest(income_df, "Net Income"),
        "sharesOutstanding":  shares,
        "_shares_as_of":      shares_as_of,
        "_shares_note":       shares_note,
        # Price fields - filled by _enrich_with_price() below
        "currentPrice":       None,
        "regularMarketPrice": None,
        "beta":               None,
        "marketCap":          None,
        "trailingEps":        (latest(income_df, "Net Income") / shares) if (shares and latest(income_df, "Net Income")) else None,
        "trailingPE":         None,
        "priceToBook":        None,
        "bookValue":          (equity_latest / shares) if (shares and equity_latest) else None,
        "returnOnEquity":     (latest(income_df, "Net Income") / equity_latest) if (equity_latest and latest(income_df, "Net Income")) else None,
        "sector":             sector,
        "industry":           sector,
        "_data_source":       "sec_edgar",
        "_cik":               cik,
    }

    # Detailed industry for the DCF's industry beta (27 Dec 2026). The SIC
    # code only gives a broad sector: waste companies (SIC 4953) came out as
    # "Utilities" (beta 0.33) and Arista as "Industrials" (Machinery). Yahoo's
    # industry matches Damodaran's list closely and is what India already
    # stores. Fetched only during ingest, and only when the stored label is
    # missing or older than 90 days; the DCF reads the stored label.
    if _os.environ.get("MINITRADEIQ_INGEST"):
        _yi = _us_yahoo_industry(ticker)
        if _yi:
            info["_industry_yahoo"] = _yi
            info["industryYahoo"] = _yi

    # Enrich with live price + beta + sector from a price source
    info = _enrich_with_price(ticker, info)

    return info, income_df, balance_df, cashflow_df


_YAHOO_BLOCKED = None   # set after the first rate-limit answer in a run


def _us_yahoo_industry(ticker: str):
    """Yahoo's detailed industry for a US ticker, or None. Skipped when the
    store already has a label fresher than 90 days, and for the rest of the
    run once Yahoo rate-limits us (a blocked call costs time and returns
    nothing)."""
    global _YAHOO_BLOCKED
    try:
        from data_store import get_industry_details
        stored = get_industry_details(ticker.upper(), max_age_days=90)
        if stored and stored.get("yahoo") and stored.get("fresh"):
            return None
    except Exception:
        pass
    if _YAHOO_BLOCKED:
        return None
    try:
        import logging
        import yfinance as yf
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        tk = yf.Ticker(ticker.upper())
        yinfo = tk.get_info() if hasattr(tk, "get_info") else tk.info
        label = (yinfo.get("industry") or yinfo.get("industryDisp") or "").strip()
        return label or None
    except Exception as e:
        if "429" in str(e) or "Too Many Requests" in str(e) or "Rate" in str(e):
            _YAHOO_BLOCKED = str(e)[:80]
        return None


SHARE_CHECK_NOTE = 0.03      # Yllod, 2 Jan 2027: variance below this is ordinary
SHARE_CHECK_REPLACE = 0.05   # (buybacks, period end vs weighted average); above
                             # this the cover-page count is not used


def _annual_fact(us_gaap: dict, tag: str, unit_prefix: str):
    """{fiscal year end: (value, filed)} for full-year 10-K / 20-F facts of one tag,
    the latest filing's value when a year was filed more than once."""
    out = {}
    node = us_gaap.get(tag) or {}
    for unit, rows in (node.get("units") or {}).items():
        if not unit.startswith(unit_prefix):
            continue
        for x in rows:
            if x.get("val") is None or not str(x.get("form", "")).startswith(("10-K", "20-F")):
                continue
            st, en = x.get("start"), x.get("end")
            if not (st and en):
                continue
            try:
                from datetime import date as _d
                days = (_d.fromisoformat(en) - _d.fromisoformat(st)).days
            except ValueError:
                continue
            if not 350 <= days <= 380:
                continue
            prev = out.get(en)
            if prev is None or str(x.get("filed", "")) >= prev[1]:
                out[en] = (float(x["val"]), str(x.get("filed", "")))
    return out                           # {end: (value, filed date)}


def implied_shares(us_gaap: dict):
    """(shares, as-of date, basis) = profit / basic EPS for the latest
    full year, numerator and EPS on ONE basis: to common shareholders (after
    preferred dividends, discontinued operations included on both sides),
    else continuing operations on both sides, else net income / EPS (may be
    off by preferred dividends). None when EPS is too small to divide by.
    The as-of date is the FILING date, not the year end: EPS is restated for
    a split or bonus that happens after the year end but before the accounts
    are issued (ASC 260), so a split between the two is already in it."""
    pairs = (("NetIncomeLossAvailableToCommonStockholdersBasic", "EarningsPerShareBasic",
              "profit to common / basic EPS"),
             ("IncomeLossFromContinuingOperations", "IncomeLossFromContinuingOperationsPerBasicShare",
              "continuing profit / continuing basic EPS"),
             ("NetIncomeLoss", "EarningsPerShareBasic",
              "net income / basic EPS (may include preferred dividends)"))
    for num_tag, eps_tag, basis in pairs:
        num = _annual_fact(us_gaap, num_tag, "USD")
        eps = _annual_fact(us_gaap, eps_tag, "USD")
        common = sorted(set(num) & set(eps), reverse=True)
        if not common:
            continue
        en = common[0]
        (n, _f1), (e, f2) = num[en], eps[en]
        if abs(e) < 0.05 or not n:
            return None, en, f"{basis}: EPS {e} too small to divide by"
        return abs(n / e), (f2 or en), f"{basis}, FY ending {en}"
    return None, None, "no profit and EPS pair for the same year"


def _cover_page_shares(facts: dict):
    """(total shares, as-of date) from dei EntityCommonStockSharesOutstanding:
    every class reported for the latest date, from one filing, summed.
    SEC's company facts drop the class, so a two-class company (Mastercard
    A and B, Alphabet A, B and C) shows several values on one date; taking
    any single one of them undercounts."""
    dei = facts.get("facts", {}).get("dei", {})
    rows = [x for x in ((dei.get("EntityCommonStockSharesOutstanding") or {})
                        .get("units", {}).get("shares", [])) if x.get("val") and x.get("end")]
    if not rows:
        return None, None
    end = max(x["end"] for x in rows)
    same = [x for x in rows if x["end"] == end]
    last_filed = max(str(x.get("filed", "")) for x in same)
    one = [x for x in same if str(x.get("filed", "")) == last_filed]
    accn = one[0].get("accn")
    one = [x for x in one if x.get("accn") == accn]
    vals = sorted({float(x["val"]) for x in one})
    return sum(vals), end


def _get_shares_outstanding(facts: dict, with_detail: bool = False):
    """Shares outstanding (3 Jan 2027). Cover-page count (all classes summed)
    checked against profit / basic EPS for the latest full year; beyond 5%
    the implied count is used. with_detail=True returns (shares, as-of date,
    note)."""
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    shares, as_of, note = None, None, None
    cover, cover_date = _cover_page_shares(facts)
    imp, imp_end, imp_basis = implied_shares(us_gaap)
    if cover:
        shares, as_of = cover, cover_date
        if imp:
            gap = cover / imp - 1
            if abs(gap) > SHARE_CHECK_REPLACE:
                shares, as_of = imp, imp_end
                note = (f"cover-page count {cover:,.0f} ({cover_date}) is {gap:+.1%} from "
                        f"{imp_basis} {imp:,.0f}: implied count used (as of filing {imp_end})")
            elif abs(gap) > SHARE_CHECK_NOTE:
                note = (f"cover-page count {cover:,.0f} is {gap:+.1%} from {imp_basis} "
                        f"{imp:,.0f}: kept (within 5%)")
    if shares is None:
        # us-gaap instant counts, then the implied count, then weighted average
        for tag in ["CommonStockSharesOutstanding", "CommonStockSharesIssued"]:
            rows = [x for x in ((us_gaap.get(tag) or {}).get("units", {}).get("shares", []))
                    if x.get("val") and x.get("end")]
            if rows:
                x = max(rows, key=lambda r: (r["end"], str(r.get("filed", ""))))
                shares, as_of = float(x["val"]), x["end"]
                break
        if shares and imp and abs(shares / imp - 1) > SHARE_CHECK_REPLACE:
            note = (f"balance-sheet count {shares:,.0f} is {shares / imp - 1:+.1%} from "
                    f"{imp_basis}: implied count used")
            shares, as_of = imp, imp_end
        if shares is None and imp:
            shares, as_of, note = imp, imp_end, f"no share count tag: {imp_basis}"
    if shares is None:
        for tag in ["WeightedAverageNumberOfSharesOutstandingBasic",
                    "WeightedAverageNumberOfDilutedSharesOutstanding"]:
            wa = _annual_fact(us_gaap, tag, "shares")
            if wa:
                en = max(wa)
                # restated for splits up to the filing, like EPS
                shares, as_of = wa[en][0], (wa[en][1] or en)
                note = f"weighted average ({tag}, FY ending {en})"
                break
    if with_detail:
        return shares, as_of, note
    return shares


def _enrich_with_price(ticker: str, info: dict) -> dict:
    """
    SEC has no live price. Pull current price + market cap from yfinance
    fast_info - a lightweight, cached call that rarely rate-limits (it does
    NOT hit the heavy /quoteSummary endpoint that .info uses).

    We deliberately AVOID t.info here since that's the heavy call that gets
    rate-limited. Beta defaults to 1.0 if unavailable; sector stays Unknown.
    Price/PE are derived from fast_info + SEC-derived EPS.
    """
    import os as _os
    if _os.environ.get("MINITRADEIQ_INGEST"):
        # Background ingestion: financials only, no live price needed
        if info.get("beta") is None:
            info["beta"] = 1.0
        return info

    try:
        import yfinance as yf
        t = yf.Ticker(ticker)

        # fast_info is a lightweight object (NOT a dict) - use getattr only
        fast = t.fast_info

        price = None
        for attr in ("last_price", "lastPrice", "regular_market_price"):
            try:
                v = getattr(fast, attr, None)
                if v:
                    price = float(v)
                    break
            except Exception:
                continue

        if price:
            info["currentPrice"]       = price
            info["regularMarketPrice"] = price

            # Market cap from fast_info
            try:
                mc = getattr(fast, "market_cap", None)
                if mc:
                    info["marketCap"] = float(mc)
            except Exception:
                pass

            # Derive market cap from price × shares if not available
            if not info.get("marketCap") and info.get("sharesOutstanding"):
                info["marketCap"] = price * info["sharesOutstanding"]

            # Derive trailing P/E from price and SEC-derived EPS
            if info.get("trailingEps") and info["trailingEps"] > 0:
                info["trailingPE"] = price / info["trailingEps"]

            # Derive Price/Book from price and SEC-derived book value
            if info.get("bookValue") and info["bookValue"] > 0:
                info["priceToBook"] = price / info["bookValue"]

        # Beta: default to 1.0 (avoids the heavy .info call).
        # A more accurate beta can be computed from price history later.
        if info.get("beta") is None:
            info["beta"] = 1.0

    except Exception:
        # yfinance failed entirely - financials still work; default beta
        if info.get("beta") is None:
            info["beta"] = 1.0

    # ── Stooq fallback: if yfinance gave no price, try Stooq (free CSV) ──────
    if not info.get("currentPrice"):
        try:
            from fmp_data_layer import get_stooq_price
            sp = get_stooq_price(ticker, "us")
            if sp:
                info["currentPrice"]       = sp
                info["regularMarketPrice"] = sp
                if info.get("sharesOutstanding"):
                    info["marketCap"] = sp * info["sharesOutstanding"]
                if info.get("trailingEps") and info["trailingEps"] > 0:
                    info["trailingPE"] = sp / info["trailingEps"]
                if info.get("bookValue") and info["bookValue"] > 0:
                    info["priceToBook"] = sp / info["bookValue"]
        except Exception:
            pass

    return info


def diagnose(ticker: str) -> dict:
    """Return exactly what was extracted and WHICH us-gaap concept produced it.
    Removes guesswork when a company's numbers look wrong."""
    cik = ticker_to_cik(ticker)
    facts = _fetch_company_facts(cik)
    income_df, balance_df, cashflow_df, ni, eq = _build_dataframes(facts)
    rep = income_df.attrs.get("extraction_report", {})

    print(f"\n=== {ticker}  (CIK {cik}) ===")
    print(f"filer profile : {rep.get('profile')}")
    print(f"expense source: {rep.get('expense_source')}")
    print(f"\n{'year':<8}{'revenue':>16}{'expenses':>16}{'margin':>9}"
          f"{'OCF':>16}{'NI':>14}{'D&A':>14}{'capex':>14}")
    rev  = rep.get("revenue", {})
    exp  = rep.get("total_expenses", {})
    ocf  = rep.get("operating_cf", {})
    nirep= rep.get("net_income", {})
    dep  = rep.get("depreciation", {})
    cx   = rep.get("capex", {})
    for y in sorted(rev.keys(), reverse=True)[:6]:
        r, e = rev.get(y), exp.get(y)
        m = f"{(r-e)/r*100:7.1f}%" if (r and e is not None and r != 0) else "      -"
        def f(v):
            return f"{v:>16.4g}" if v is not None else f"{'-':>16}"
        print(f"{y:<8}{f(r)}{f(e)}{m:>9}{f(ocf.get(y))}"
              f"{str(round(nirep.get(y))) if nirep.get(y) is not None else '-':>14}"
              f"{str(round(dep.get(y))) if dep.get(y) is not None else '-':>14}"
              f"{str(round(cx.get(y))) if cx.get(y) is not None else '-':>14}")

    print("\nrevenue concept by year:")
    for y, b in sorted(rep.get("revenue_basis", {}).items(), reverse=True)[:6]:
        print(f"  {y}: {b}")

    print("\nAVAILABLE us-gaap revenue/expense concepts in this filing:")
    ug = facts.get("facts", {}).get("us-gaap", {})
    for tag in sorted(ug):
        low = tag.lower()
        if any(k in low for k in ("revenue", "costsandexpenses", "operatingexpenses",
                                  "costofrevenue", "costofgoods", "benefitslosses",
                                  "noninterestexpense", "operatingincomeloss")):
            annual = _get_concept_annual(facts, tag)
            if annual:
                latest = max(annual)
                print(f"  {tag:<62} {latest}: {annual[latest]:.4g}  ({len(annual)} yrs)")

    print("\nincome before tax and interest concepts:")
    for tag in sorted(ug):
        low = tag.lower()
        if ("beforeincometaxes" in low or low.startswith("interestexpense")
                or low == "interestanddebtexpense"):
            annual = _get_concept_annual(facts, tag)
            if annual:
                latest = max(annual)
                print(f"  {tag:<62} {latest}: {annual[latest]:.4g}  ({len(annual)} yrs)")

    print("\ndebt used by the model:")
    for y, b in sorted(rep.get("debt_basis", {}).items(), reverse=True):
        v = rep.get("total_debt", {}).get(y)
        print(f"  {y}: {v if v is None else f'{v:.4g}'}  ({b})")
    print("\nAVAILABLE us-gaap debt concepts (balance-sheet values, latest year):")
    for tag in sorted(ug):
        low = tag.lower()
        if any(k in low for k in ("debt", "borrowing", "notespayable",
                                  "commercialpaper", "leaseobligation")):
            inst = _get_concept_instant(facts, tag)
            if inst and abs(inst[max(inst)] or 0) > 1e5:   # skip rates and counts
                latest = max(inst)
                print(f"  {tag:<62} {latest}: {inst[latest]:.4g}")
    return rep
