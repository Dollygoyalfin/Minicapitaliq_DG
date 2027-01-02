"""
MiniTradeIQ Data Store - Postgres (Supabase) Layer
====================================================
Stores slow-changing financial data (statements, shares, sector) in YOUR
database so you never hit yfinance/SEC live for fundamentals again.

Fast-changing data (current price) is fetched live via a tiny separate call.

Design:
  - financials refreshed QUARTERLY (via nightly ingestion job)
  - prices fetched LIVE (small, fast, rarely rate-limited)
  - your DCF/Convergence read fundamentals instantly from this store

Tables:
  companies          - ticker, name, sector, market, cik, shares
  income_statements  - per company per year
  balance_sheets     - per company per year
  cash_flows         - per company per year

Setup:
  1. Create a free Supabase project → get the connection string
  2. Set DATABASE_URL env var on Render
  3. Run init_db() once to create tables
  4. Run the ingestion script to populate

Requires: psycopg2-binary  (add to requirements.txt)
"""

import os
import json
import psycopg2
import psycopg2.extras
import pandas as pd
from datetime import datetime


def _conn():
    """Get a database connection from the DATABASE_URL env var.
    Sets a generous statement timeout - Supabase free-tier instances can
    stall briefly and the pooler's default timeout is short."""
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        raise RuntimeError("DATABASE_URL environment variable not set.")
    conn = psycopg2.connect(db_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '60s'")
        conn.commit()
    except Exception:
        pass
    return conn


# ── Schema ──────────────────────────────────────────────────────────────────────

def init_db():
    """Create all tables. Run once at setup."""
    ddl = """
    CREATE TABLE IF NOT EXISTS companies (
        ticker          TEXT PRIMARY KEY,
        name            TEXT,
        sector          TEXT,
        industry        TEXT,
        market          TEXT,              -- 'us' or 'india'
        cik             TEXT,              -- SEC CIK for US stocks
        shares_outstanding DOUBLE PRECISION,
        beta            DOUBLE PRECISION,
        total_debt      DOUBLE PRECISION,
        total_cash      DOUBLE PRECISION,
        book_value      DOUBLE PRECISION,
        eps             DOUBLE PRECISION,
        data_source     TEXT,
        updated_at      TIMESTAMP DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS income_statements (
        ticker          TEXT REFERENCES companies(ticker) ON DELETE CASCADE,
        fiscal_year     INTEGER,
        revenue         DOUBLE PRECISION,
        total_expenses  DOUBLE PRECISION,
        operating_income DOUBLE PRECISION,
        pretax_income   DOUBLE PRECISION,
        tax_provision   DOUBLE PRECISION,
        interest_expense DOUBLE PRECISION,
        net_income      DOUBLE PRECISION,
        depreciation    DOUBLE PRECISION,
        PRIMARY KEY (ticker, fiscal_year)
    );

    CREATE TABLE IF NOT EXISTS balance_sheets (
        ticker          TEXT REFERENCES companies(ticker) ON DELETE CASCADE,
        fiscal_year     INTEGER,
        current_assets  DOUBLE PRECISION,
        current_liabilities DOUBLE PRECISION,
        cash            DOUBLE PRECISION,
        cpltd           DOUBLE PRECISION,   -- current portion of long term debt
        net_ppe         DOUBLE PRECISION,
        long_term_investments DOUBLE PRECISION,
        minority_interest DOUBLE PRECISION,
        total_debt      DOUBLE PRECISION,
        total_equity    DOUBLE PRECISION,
        PRIMARY KEY (ticker, fiscal_year)
    );

    -- Working-capital components. Without these, DeltaNWC had to be derived
    -- from four independently-projected aggregate lines, which is arbitrary.
    -- With them, receivables can be driven by revenue (DSO) and inventory /
    -- payables by cost of revenue (DIO / DPO), which is how the balance
    -- sheet actually behaves.
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS accounts_receivable DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS inventory DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS accounts_payable DOUBLE PRECISION;
    ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS cost_of_revenue DOUBLE PRECISION;

    -- Line-by-line balance sheet (Dec 2026): cash-like items for the equity
    -- bridge, CWIP for the fixed-asset base, the other current lines so
    -- working capital is built from its parts, and per-year provenance.
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS total_equity_incl_nci DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_bank_balances DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_investments DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS cwip DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS loans_current DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_financial_assets DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_assets DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_tax_assets DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_financial_liabilities DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_liabilities DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS provisions_current DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_tax_liabilities DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS deferred_tax_assets DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS deferred_tax_liabilities DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS trade_payables_noncurrent DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS equity_method_investments DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS filing_basis TEXT;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS source TEXT;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS data_checks TEXT;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS gross_npa DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS net_npa DOUBLE PRECISION;
    ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS npa_basis TEXT;
    ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS net_income_total DOUBLE PRECISION;
    ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS net_income_continuing DOUBLE PRECISION;
    ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS filing_basis TEXT;
    ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS source TEXT;

    CREATE TABLE IF NOT EXISTS cash_flows (
        ticker          TEXT REFERENCES companies(ticker) ON DELETE CASCADE,
        fiscal_year     INTEGER,
        depreciation    DOUBLE PRECISION,
        capex           DOUBLE PRECISION,
        operating_cash_flow DOUBLE PRECISION,
        PRIMARY KEY (ticker, fiscal_year)
    );
    ALTER TABLE cash_flows ADD COLUMN IF NOT EXISTS lease_payments DOUBLE PRECISION;
    ALTER TABLE cash_flows ADD COLUMN IF NOT EXISTS dividends_paid DOUBLE PRECISION;

    -- Parent companies' STANDALONE statements for the sum of the parts (28 Dec
    -- 2026). Kept apart from the main tables so no universe query, refresh or
    -- screen ever sees them. One JSON payload per company.
    CREATE TABLE IF NOT EXISTS standalone_statements (
        ticker          TEXT PRIMARY KEY,
        payload         JSONB NOT NULL,
        latest_fy       INTEGER,
        pipeline_build  TEXT,
        updated_at      TIMESTAMP DEFAULT NOW()
    );

    ALTER TABLE companies ADD COLUMN IF NOT EXISTS pipeline_build TEXT;
    ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_yahoo TEXT;
    ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_nse_basic TEXT;
    ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_detail_updated TIMESTAMP;

    CREATE TABLE IF NOT EXISTS price_history (
        ticker  TEXT,
        date    DATE,
        close   DOUBLE PRECISION,
        volume  BIGINT,
        PRIMARY KEY (ticker, date)
    );

    CREATE INDEX IF NOT EXISTS idx_income_ticker  ON income_statements(ticker);
    CREATE INDEX IF NOT EXISTS idx_price_ticker   ON price_history(ticker);
    CREATE INDEX IF NOT EXISTS idx_balance_ticker ON balance_sheets(ticker);
    CREATE INDEX IF NOT EXISTS idx_cashflow_ticker ON cash_flows(ticker);
    CREATE INDEX IF NOT EXISTS idx_companies_market ON companies(market);
    """
    conn = _conn()
    conn.autocommit = True   # DDL statements commit individually
    try:
        with conn.cursor() as cur:
            # Raise the session timeout in case the project is resuming
            cur.execute("SET statement_timeout = '120s'")
            # Execute each statement separately - more robust through poolers
            for stmt in ddl.split(";"):
                stmt = stmt.strip()
                if stmt:
                    cur.execute(stmt + ";")
    finally:
        conn.close()
    print("✅ Database tables created.")


_SCHEMA_EXTENDED = False
_NEW_COLUMN_DDL = """
ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_yahoo TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_nse_basic TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_detail_updated TIMESTAMP;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS total_equity_incl_nci DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_bank_balances DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_investments DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS cwip DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS loans_current DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_financial_assets DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_assets DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_tax_assets DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_financial_liabilities DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS other_current_liabilities DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS provisions_current DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS current_tax_liabilities DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS deferred_tax_assets DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS deferred_tax_liabilities DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS trade_payables_noncurrent DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS equity_method_investments DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS filing_basis TEXT;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS data_checks TEXT;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS gross_npa DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS net_npa DOUBLE PRECISION;
ALTER TABLE balance_sheets ADD COLUMN IF NOT EXISTS npa_basis TEXT;
ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS net_income_total DOUBLE PRECISION;
ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS net_income_continuing DOUBLE PRECISION;
ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS filing_basis TEXT;
ALTER TABLE income_statements ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE cash_flows ADD COLUMN IF NOT EXISTS lease_payments DOUBLE PRECISION;
ALTER TABLE cash_flows ADD COLUMN IF NOT EXISTS dividends_paid DOUBLE PRECISION;
CREATE TABLE IF NOT EXISTS standalone_statements (
    ticker          TEXT PRIMARY KEY,
    payload         JSONB NOT NULL,
    latest_fy       INTEGER,
    pipeline_build  TEXT,
    updated_at      TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS half_year_balance (
    ticker          TEXT NOT NULL,
    period_end      DATE NOT NULL,
    basis           TEXT NOT NULL,
    shares          DOUBLE PRECISION,
    lines           JSONB NOT NULL,
    source_url      TEXT,
    pipeline_build  TEXT,
    updated_at      TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (ticker, period_end, basis)
);
ALTER TABLE half_year_balance ADD COLUMN IF NOT EXISTS ytd_days INTEGER;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS shares_as_of DATE;
CREATE TABLE IF NOT EXISTS corporate_splits (
    ticker      TEXT NOT NULL,
    ex_date     DATE NOT NULL,
    ratio       DOUBLE PRECISION NOT NULL,
    source      TEXT,
    note        TEXT,
    detected_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (ticker, ex_date)
);
ALTER TABLE half_year_balance ADD COLUMN IF NOT EXISTS shares_note TEXT;
"""


def _ensure_new_columns():
    """Add the Dec 2026 columns if init_db has not been re-run since.
    ADD COLUMN IF NOT EXISTS is a no-op once they exist; runs once per process."""
    global _SCHEMA_EXTENDED
    if _SCHEMA_EXTENDED:
        return
    conn = _conn()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for stmt in _NEW_COLUMN_DDL.split(";"):
                if stmt.strip():
                    cur.execute(stmt.strip() + ";")
        _SCHEMA_EXTENDED = True
    finally:
        conn.close()


def _retry_db(fn, attempts: int = 3):
    """Run a DB operation; on a dropped/closed connection, retry once with a
    fresh connection (Supabase pooler occasionally recycles sessions)."""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            last = e
            if i < attempts - 1:
                import time as _t
                _t.sleep(2)
    raise last


# ── Ingestion - write data into the store ──────────────────────────────────────

def upsert_company(info: dict, ticker: str, market: str, data_source: str):
    """Insert or update a company's slow-changing metadata."""
    return _retry_db(lambda: _upsert_company_inner(info, ticker, market, data_source))


def _current_build(market: str) -> str:
    """Code version that produced this row - lets the audit prove whether a
    backfill actually took effect instead of guessing from unchanged numbers."""
    try:
        if market.lower() == "india":
            from india_data_pipeline import INDIA_PIPELINE_BUILD
            return INDIA_PIPELINE_BUILD
        from sec_edgar_layer import SEC_LAYER_BUILD
        return SEC_LAYER_BUILD
    except Exception:
        return "unknown"


def _upsert_company_inner(info: dict, ticker: str, market: str, data_source: str):
    _ensure_new_columns()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO companies
                    (ticker, name, sector, industry, market, cik,
                     shares_outstanding, beta, total_debt, total_cash,
                     book_value, eps, data_source, pipeline_build,
                     industry_yahoo, industry_nse_basic, industry_detail_updated, updated_at,
                     shares_as_of)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        CASE WHEN %s THEN NOW() ELSE NULL END, NOW(), %s)
                ON CONFLICT (ticker) DO UPDATE SET
                    name = EXCLUDED.name,
                    sector = EXCLUDED.sector,
                    industry = EXCLUDED.industry,
                    market = EXCLUDED.market,
                    cik = EXCLUDED.cik,
                    -- A run that found no share count keeps the stored one
                    -- (28 Dec 2026: insurer filings have no face value or EPS)
                    shares_outstanding = COALESCE(EXCLUDED.shares_outstanding,
                                                  companies.shares_outstanding),
                    -- the date the share count is as of moves with the count
                    -- (3 Jan 2027: splits after it are applied by the DCF)
                    shares_as_of = CASE WHEN EXCLUDED.shares_outstanding IS NOT NULL
                                        THEN EXCLUDED.shares_as_of ELSE companies.shares_as_of END,
                    beta = EXCLUDED.beta,
                    total_debt = EXCLUDED.total_debt,
                    total_cash = EXCLUDED.total_cash,
                    book_value = COALESCE(EXCLUDED.book_value, companies.book_value),
                    eps = EXCLUDED.eps,
                    data_source = EXCLUDED.data_source,
                    pipeline_build = EXCLUDED.pipeline_build,
                    -- Keep stored labels when this write has none (other
                    -- pipelines, or a failed lookup on a later run)
                    industry_yahoo = COALESCE(EXCLUDED.industry_yahoo, companies.industry_yahoo),
                    industry_nse_basic = COALESCE(EXCLUDED.industry_nse_basic, companies.industry_nse_basic),
                    industry_detail_updated = COALESCE(EXCLUDED.industry_detail_updated,
                                                       companies.industry_detail_updated),
                    updated_at = NOW();
            """, (
                ticker, info.get("longName"), info.get("sector"), info.get("industry"),
                market, info.get("_cik"), info.get("sharesOutstanding"), info.get("beta"),
                info.get("totalDebt"), info.get("totalCash"), info.get("bookValue"),
                info.get("trailingEps"), data_source, _current_build(market),
                info.get("_industry_yahoo"), info.get("_industry_nse_basic"),
                bool(info.get("_industry_yahoo") or info.get("_industry_nse_basic")),
                info.get("_shares_as_of"),
            ))
        conn.commit()


def upsert_statements(ticker: str, income_df: pd.DataFrame,
                      balance_df: pd.DataFrame, cashflow_df: pd.DataFrame,
                      meta: dict = None):
    """Write income, balance, cashflow rows for each fiscal year.
    meta (optional): {fiscal_year: {"filing_basis", "source", "data_checks"}}."""
    out = _retry_db(lambda: _upsert_statements_inner(ticker, income_df, balance_df,
                                                     cashflow_df, meta))
    # SEC runs (frames carry the SEC layer's extraction report): a stored
    # year newer than the newest year this run wrote can only be a year the
    # old layer mislabelled (L3Harris's year ending 2 Jan 2026 was "2026"
    # before 28 Dec 2026), so it is deleted.
    try:
        if meta is None and getattr(income_df, "attrs", {}).get("extraction_report") is not None:
            years = [int(c) for c in income_df.columns if str(c).isdigit()]
            if years:
                gone = delete_years_after(ticker, max(years))
                if gone:
                    print(f"  store: removed FY{gone} (newer than the newest SEC year {max(years)})")
    except Exception as e:
        print(f"  store: could not check years after the newest SEC year ({e})")
    return out


def delete_years_after(ticker: str, last_year: int) -> list:
    """Delete stored years later than last_year from all three tables.
    Returns the fiscal years deleted."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT fiscal_year FROM income_statements "
                        "WHERE ticker = %s AND fiscal_year > %s ORDER BY 1", (ticker, int(last_year)))
            years = [int(r[0]) for r in cur.fetchall()]
            if years:
                for tbl in ("income_statements", "balance_sheets", "cash_flows"):
                    cur.execute(f"DELETE FROM {tbl} WHERE ticker = %s AND fiscal_year > %s",
                                (ticker, int(last_year)))
        conn.commit()
    return years


def delete_unsourced_years(ticker: str, keep_years) -> list:
    """Delete stored years that carry NO source in either the income or the
    balance sheet table (rows written before per-year provenance existed,
    Dec 2026) and that the run just finished did not write (keep_years).
    Decided with Yllod 28 Dec 2026: such rows survived every re-ingest
    because upserts never delete (UCOBANK FY2026 partial year, CUB FY2023
    with minority interest = total equity). A year that has a source is
    never deleted here, so a temporary NSE failure cannot remove good
    history. Returns the fiscal years deleted."""
    keep = {int(y) for y in keep_years}
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT y FROM (
                    SELECT fiscal_year AS y FROM income_statements WHERE ticker = %s
                    UNION SELECT fiscal_year FROM balance_sheets WHERE ticker = %s
                    UNION SELECT fiscal_year FROM cash_flows WHERE ticker = %s) a
                WHERE NOT EXISTS (SELECT 1 FROM income_statements i
                                  WHERE i.ticker = %s AND i.fiscal_year = a.y AND i.source IS NOT NULL)
                  AND NOT EXISTS (SELECT 1 FROM balance_sheets b
                                  WHERE b.ticker = %s AND b.fiscal_year = a.y AND b.source IS NOT NULL)
            """, (ticker,) * 5)
            years = sorted(int(r[0]) for r in cur.fetchall() if int(r[0]) not in keep)
            if years:
                for tbl in ("income_statements", "balance_sheets", "cash_flows"):
                    cur.execute(f"DELETE FROM {tbl} WHERE ticker = %s AND fiscal_year = ANY(%s)",
                                (ticker, years))
        conn.commit()
    return years


def delete_other_basis_years(ticker: str, basis: str, keep_years) -> list:
    """Delete stored years on a different reporting basis from the run just
    finished (basis "consolidated" or "standalone"; Yahoo rows count as
    consolidated) that the run did not write (keep_years). Added 28 Dec
    2026 with the new basis rule: RELIANCE moves from standalone to
    consolidated, and its year with no consolidated filing would otherwise
    keep the old standalone row next to consolidated years. A year on the
    same basis is never deleted here. Returns the fiscal years deleted."""
    keep = {int(y) for y in keep_years}
    fam = (basis or "").split(" ")[0].lower()
    if fam not in ("consolidated", "standalone"):
        return []
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT fiscal_year, filing_basis FROM income_statements WHERE ticker = %s
                UNION ALL
                SELECT fiscal_year, filing_basis FROM balance_sheets WHERE ticker = %s
            """, (ticker, ticker))
            years = sorted({int(y) for y, b in cur.fetchall()
                            if b and int(y) not in keep
                            and str(b).split(" ")[0].lower() != fam})
            if years:
                for tbl in ("income_statements", "balance_sheets", "cash_flows"):
                    cur.execute(f"DELETE FROM {tbl} WHERE ticker = %s AND fiscal_year = ANY(%s)",
                                (ticker, years))
        conn.commit()
    return years


def delete_statement_years(ticker: str, years=None, before: int = None) -> int:
    """Delete stored statement years for one company, from the income,
    balance sheet and cash flow tables, in one transaction.

    years:  fiscal years to delete (e.g. a short changeover year).
    before: delete every year earlier than this (e.g. years before a known
            year-end change).

    Called by the India pipeline ONLY for years it deliberately rejected,
    never for a year that is merely missing from one run, so an NSE outage
    cannot wipe good history. Upserts never remove a year, so without this
    a rejected year would stay in the store from earlier runs.
    Returns the number of income-statement rows deleted."""
    years = sorted({int(y) for y in (years or [])})
    if not years and before is None:
        return 0

    def _run():
        deleted = 0
        with _conn() as conn:
            with conn.cursor() as cur:
                for table in ("income_statements", "balance_sheets", "cash_flows"):
                    cur.execute(
                        f"DELETE FROM {table} WHERE ticker = %s AND "
                        f"(fiscal_year = ANY(%s) OR (%s::int IS NOT NULL AND fiscal_year < %s::int))",
                        (ticker, years, before, before))
                    if table == "income_statements":
                        deleted = cur.rowcount
            conn.commit()
        return deleted
    return _retry_db(_run)


def _upsert_statements_inner(ticker: str, income_df: pd.DataFrame,
                             balance_df: pd.DataFrame, cashflow_df: pd.DataFrame,
                             meta: dict = None):
    _ensure_new_columns()
    meta = meta or {}

    def gv(df, row_name, col):
        """Fuzzy row lookup: exact first, then case-insensitive substring
        (yfinance names rows 'Stockholders Equity' / 'Current Assets' where
        our pipelines use 'Total Stockholders Equity' etc.)."""
        if df is None or df.empty:
            return None
        try:
            v = df.loc[row_name].iloc[col]
            return None if (v is None or str(v) == "nan") else float(v)
        except Exception:
            pass
        needle = row_name.lower().replace("total ", "")
        for idx in df.index:
            if needle in idx.lower() or idx.lower() in row_name.lower():
                try:
                    v = df.loc[idx].iloc[col]
                    return None if (v is None or str(v) == "nan") else float(v)
                except Exception:
                    return None
        return None

    def gx(df, row_name, col):
        """Exact row only. Used for the Dec 2026 fields so the fuzzy lookup
        above can never pick a neighbouring line for them (for example
        "Other Current Assets" for a missing "Current Tax Assets")."""
        if df is None or df.empty or row_name not in df.index:
            return None
        try:
            v = df.loc[row_name].iloc[col]
            return None if (v is None or str(v) == "nan") else float(v)
        except Exception:
            return None

    years = [int(c) for c in income_df.columns if str(c).isdigit()]

    with _conn() as conn:
        with conn.cursor() as cur:
            for i, col_label in enumerate(income_df.columns):
                # Columns are year strings ("2024") from our pipelines, but
                # DATETIMES from yfinance-fallback data - int(Timestamp)
                # raised and silently skipped EVERY column (hollow rows)
                try:
                    fy = int(col_label)
                except (ValueError, TypeError):
                    try:
                        fy = int(col_label.year)
                    except Exception:
                        continue

                # Income statement
                cur.execute("""
                    INSERT INTO income_statements
                        (ticker, fiscal_year, revenue, total_expenses,
                         operating_income, pretax_income, tax_provision,
                         interest_expense, net_income, depreciation,
                         cost_of_revenue, net_income_total, net_income_continuing,
                         filing_basis, source)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (ticker, fiscal_year) DO UPDATE SET
                        revenue = EXCLUDED.revenue,
                        total_expenses = EXCLUDED.total_expenses,
                        operating_income = EXCLUDED.operating_income,
                        pretax_income = EXCLUDED.pretax_income,
                        tax_provision = EXCLUDED.tax_provision,
                        interest_expense = EXCLUDED.interest_expense,
                        net_income = EXCLUDED.net_income,
                        depreciation = EXCLUDED.depreciation,
                        cost_of_revenue = EXCLUDED.cost_of_revenue,
                        net_income_total = EXCLUDED.net_income_total,
                        net_income_continuing = EXCLUDED.net_income_continuing,
                        filing_basis = EXCLUDED.filing_basis,
                        source = EXCLUDED.source;
                """, (
                    ticker, fy,
                    gv(income_df, "Total Revenue", i),
                    gv(income_df, "Total Expenses", i),
                    gv(income_df, "Operating Income", i),
                    gv(income_df, "Pretax Income", i),
                    gv(income_df, "Tax Provision", i),
                    gv(income_df, "Interest Expense", i),
                    gv(income_df, "Net Income", i),
                    gv(income_df, "Reconciled Depreciation", i),
                    gv(income_df, "Cost Of Revenue", i),
                    gx(income_df, "Net Income Including Noncontrolling Interests", i),
                    gx(income_df, "Net Income Continuing Operations", i),
                    (meta.get(fy) or {}).get("filing_basis"),
                    (meta.get(fy) or {}).get("source"),
                ))

                # Balance sheet
                cur.execute("""
                    INSERT INTO balance_sheets
                        (ticker, fiscal_year, current_assets, current_liabilities,
                         cash, cpltd, net_ppe, long_term_investments,
                         minority_interest, total_debt, total_equity,
                         accounts_receivable, inventory, accounts_payable,
                         total_equity_incl_nci, other_bank_balances, current_investments, cwip, loans_current, other_current_financial_assets, other_current_assets, current_tax_assets, other_current_financial_liabilities, other_current_liabilities, provisions_current, current_tax_liabilities, deferred_tax_assets, deferred_tax_liabilities, trade_payables_noncurrent, filing_basis, source, data_checks, gross_npa, net_npa, npa_basis, equity_method_investments)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (ticker, fiscal_year) DO UPDATE SET
                        current_assets = EXCLUDED.current_assets,
                        current_liabilities = EXCLUDED.current_liabilities,
                        cash = EXCLUDED.cash,
                        cpltd = EXCLUDED.cpltd,
                        net_ppe = EXCLUDED.net_ppe,
                        long_term_investments = EXCLUDED.long_term_investments,
                        minority_interest = EXCLUDED.minority_interest,
                        accounts_receivable = EXCLUDED.accounts_receivable,
                        inventory = EXCLUDED.inventory,
                        accounts_payable = EXCLUDED.accounts_payable,
                        total_debt = EXCLUDED.total_debt,
                        total_equity = EXCLUDED.total_equity,
                        total_equity_incl_nci = EXCLUDED.total_equity_incl_nci,
                        other_bank_balances = EXCLUDED.other_bank_balances,
                        current_investments = EXCLUDED.current_investments,
                        cwip = EXCLUDED.cwip,
                        loans_current = EXCLUDED.loans_current,
                        other_current_financial_assets = EXCLUDED.other_current_financial_assets,
                        other_current_assets = EXCLUDED.other_current_assets,
                        current_tax_assets = EXCLUDED.current_tax_assets,
                        other_current_financial_liabilities = EXCLUDED.other_current_financial_liabilities,
                        other_current_liabilities = EXCLUDED.other_current_liabilities,
                        provisions_current = EXCLUDED.provisions_current,
                        current_tax_liabilities = EXCLUDED.current_tax_liabilities,
                        deferred_tax_assets = EXCLUDED.deferred_tax_assets,
                        deferred_tax_liabilities = EXCLUDED.deferred_tax_liabilities,
                        trade_payables_noncurrent = EXCLUDED.trade_payables_noncurrent,
                        filing_basis = EXCLUDED.filing_basis,
                        source = EXCLUDED.source,
                        data_checks = EXCLUDED.data_checks,
                        gross_npa = EXCLUDED.gross_npa,
                        net_npa = EXCLUDED.net_npa,
                        npa_basis = EXCLUDED.npa_basis,
                        equity_method_investments = EXCLUDED.equity_method_investments;
                """, (
                    ticker, fy,
                    gv(balance_df, "Total Current Assets", i),
                    gv(balance_df, "Total Current Liabilities", i),
                    gv(balance_df, "Cash And Cash Equivalents", i),
                    gv(balance_df, "Current Portion Of Long Term Debt", i),
                    gv(balance_df, "Net PPE", i),
                    gv(balance_df, "Long Term Investments", i),
                    gv(balance_df, "Minority Interest", i),
                    gv(balance_df, "Total Debt", i),
                    gv(balance_df, "Total Stockholders Equity", i),
                    gv(balance_df, "Accounts Receivable", i),
                    gv(balance_df, "Inventory", i),
                    gv(balance_df, "Accounts Payable", i),
                    gx(balance_df, "Total Equity Gross Minority Interest", i),
                    gx(balance_df, "Other Bank Balances", i),
                    gx(balance_df, "Current Investments", i),
                    gx(balance_df, "Capital Work In Progress", i),
                    gx(balance_df, "Current Loans", i),
                    gx(balance_df, "Other Current Financial Assets", i),
                    gx(balance_df, "Other Current Assets", i),
                    gx(balance_df, "Current Tax Assets", i),
                    gx(balance_df, "Other Current Financial Liabilities", i),
                    gx(balance_df, "Other Current Liabilities", i),
                    gx(balance_df, "Current Provisions", i),
                    gx(balance_df, "Current Tax Liabilities", i),
                    gx(balance_df, "Deferred Tax Assets", i),
                    gx(balance_df, "Deferred Tax Liabilities", i),
                    gx(balance_df, "Non Current Trade Payables", i),
                    (meta.get(fy) or {}).get("filing_basis"),
                    (meta.get(fy) or {}).get("source"),
                    (meta.get(fy) or {}).get("data_checks"),
                    gx(balance_df, "Gross NPA", i),
                    gx(balance_df, "Net NPA", i),
                    (meta.get(fy) or {}).get("npa_basis"),
                    gx(balance_df, "Equity Accounted Holdings", i),
                ))

                # Cash flow
                cur.execute("""
                    INSERT INTO cash_flows
                        (ticker, fiscal_year, depreciation, capex, operating_cash_flow,
                         lease_payments, dividends_paid)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (ticker, fiscal_year) DO UPDATE SET
                        depreciation = EXCLUDED.depreciation,
                        capex = EXCLUDED.capex,
                        operating_cash_flow = EXCLUDED.operating_cash_flow,
                        lease_payments = EXCLUDED.lease_payments,
                        dividends_paid = EXCLUDED.dividends_paid;
                """, (
                    ticker, fy,
                    gv(cashflow_df, "Depreciation Amortization", i),
                    gv(cashflow_df, "Capital Expenditure", i),
                    gv(cashflow_df, "Operating Cash Flow", i),
                    # Lease payments for the year (Ind AS 116 cash flow line,
                    # 27 Dec 2026); used to bound the lease-liability estimate
                    gv(cashflow_df, "Lease Payments", i),
                    # Dividends paid (28 Dec 2026), for the residual income
                    # payout; exact row so no neighbouring line is taken
                    gx(cashflow_df, "Dividends Paid", i),
                ))
        conn.commit()


# ── Reading - rebuild yfinance-shaped DataFrames FROM the store ────────────────

def get_from_store(ticker: str, market: str = "us"):
    """
    Read a company's data from YOUR store and rebuild it into the same
    (info, income_df, balance_df, cashflow_df) shape the DCF expects.

    Returns None if the company isn't in the store yet (caller can then
    fall back to live fetch + ingest).
    """
    raw_ticker = ticker.upper()
    if market.lower() == "india" and not raw_ticker.endswith(".NS"):
        raw_ticker += ".NS"

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM companies WHERE ticker = %s", (raw_ticker,))
            company = cur.fetchone()
            if not company:
                return None

            cur.execute("SELECT * FROM income_statements WHERE ticker = %s ORDER BY fiscal_year DESC", (raw_ticker,))
            income_rows = cur.fetchall()

            cur.execute("SELECT * FROM balance_sheets WHERE ticker = %s ORDER BY fiscal_year DESC", (raw_ticker,))
            balance_rows = cur.fetchall()

            cur.execute("SELECT * FROM cash_flows WHERE ticker = %s ORDER BY fiscal_year DESC", (raw_ticker,))
            cashflow_rows = cur.fetchall()

    if not income_rows:
        return None
    out = _frames_from_rows(company, income_rows, balance_rows, cashflow_rows)
    _apply_splits_safe(out[0], raw_ticker, market)
    return out


def _frames_from_rows(company, income_rows, balance_rows, cashflow_rows):
    """(info, income_df, balance_df, cashflow_df) from store-shaped rows: one
    dict per fiscal year keyed by the store's column names, newest first.
    Shared by the main store and the standalone statements (sum of the
    parts), so both reach the DCF in exactly the same shape."""
    years = [str(r["fiscal_year"]) for r in income_rows]

    def build_df(rows, field_map):
        data = {}
        for display_name, db_field in field_map.items():
            data[display_name] = [r.get(db_field) for r in rows]
        return pd.DataFrame(data, index=[str(r["fiscal_year"]) for r in rows]).T

    income_df = build_df(income_rows, {
        "Total Revenue":           "revenue",
        "Total Expenses":          "total_expenses",
        "Operating Income":        "operating_income",
        "EBIT":                    "operating_income",
        "Pretax Income":           "pretax_income",
        "Tax Provision":           "tax_provision",
        "Interest Expense":        "interest_expense",
        "Net Income":              "net_income",
        "Reconciled Depreciation": "depreciation",
        "Cost Of Revenue":         "cost_of_revenue",
        # Added after the existing rows on purpose: several endpoints take the
        # first row whose label CONTAINS "net income".
        "Net Income Including Noncontrolling Interests": "net_income_total",
        "Net Income Continuing Operations":              "net_income_continuing",
    })

    balance_df = build_df(balance_rows, {
        "Total Current Assets":              "current_assets",
        "Total Current Liabilities":         "current_liabilities",
        "Cash And Cash Equivalents":         "cash",
        "Current Portion Of Long Term Debt": "cpltd",
        "Net PPE":                           "net_ppe",
        "Long Term Investments":             "long_term_investments",
        "Minority Interest":                 "minority_interest",
        "Total Debt":                        "total_debt",
        "Total Stockholders Equity":         "total_equity",
        "Accounts Receivable":               "accounts_receivable",
        "Inventory":                         "inventory",
        "Accounts Payable":                  "accounts_payable",
        # Dec 2026 rows, after the existing ones (endpoints match "current
        # assets" etc. by first label containing the phrase)
        "Total Equity Gross Minority Interest": "total_equity_incl_nci",
        "Other Bank Balances": "other_bank_balances",
        "Current Investments": "current_investments",
        "Capital Work In Progress": "cwip",
        "Current Loans": "loans_current",
        "Other Current Financial Assets": "other_current_financial_assets",
        "Other Current Assets": "other_current_assets",
        "Current Tax Assets": "current_tax_assets",
        "Other Current Financial Liabilities": "other_current_financial_liabilities",
        "Other Current Liabilities": "other_current_liabilities",
        "Current Provisions": "provisions_current",
        "Current Tax Liabilities": "current_tax_liabilities",
        "Deferred Tax Assets": "deferred_tax_assets",
        "Deferred Tax Liabilities": "deferred_tax_liabilities",
        "Non Current Trade Payables": "trade_payables_noncurrent",
        # Banks (29 Dec 2026): non-performing assets, for adjusted book value
        "Gross NPA": "gross_npa",
        "Net NPA": "net_npa",
        # 31 Dec 2026: investments accounted for using the equity method
        # (subsidiaries at cost in standalone statements). The label has no
        # word "investments", so endpoints that look for "investments" by
        # name never pick it up by accident.
        "Equity Accounted Holdings": "equity_method_investments",
    }) if balance_rows else pd.DataFrame()

    cashflow_df = build_df(cashflow_rows, {
        "Depreciation Amortization": "depreciation",
        "Capital Expenditure":       "capex",
        "Operating Cash Flow":       "operating_cash_flow",
        "Lease Payments":            "lease_payments",
        "Dividends Paid":            "dividends_paid",
    }) if cashflow_rows else pd.DataFrame()

    # Info dict - price fields filled live by caller
    info = {
        "longName":           company["name"],
        "sector":             company["sector"],
        "industry":           company["industry"],
        # Detailed labels for the DCF's industry beta (None before Dec 2026)
        "industryYahoo":      company.get("industry_yahoo"),
        "industryNseBasic":   company.get("industry_nse_basic"),
        "sharesOutstanding":  company["shares_outstanding"],
        "_shares_as_of":      company.get("shares_as_of"),
        "beta":               company["beta"] or 1.0,
        "totalDebt":          company["total_debt"],
        "totalCash":          company["total_cash"],
        "bookValue":          company["book_value"],
        "trailingEps":        company["eps"],
        "netIncome":          (income_rows[0].get("net_income")
                               if income_rows else None),
        "currentPrice":       None,   # filled live
        "regularMarketPrice": None,
        "marketCap":          None,
        "trailingPE":         None,
        "priceToBook":        None,
        "returnOnEquity":     None,
        "_cik":               company["cik"],
        "_data_source":       f"store ({company['data_source']})",
        "_updated_at":        str(company["updated_at"]),
        # Per-year provenance (None for rows written before Dec 2026)
        "_filing_basis":      {str(r["fiscal_year"]): r.get("filing_basis") for r in balance_rows},
        "_year_sources":      {str(r["fiscal_year"]): r.get("source") for r in balance_rows},
        "_data_checks":       {str(r["fiscal_year"]): r.get("data_checks") for r in balance_rows},
        "_npa_basis":         {str(r["fiscal_year"]): r.get("npa_basis") for r in balance_rows},
    }
    return info, income_df, balance_df, cashflow_df


def _apply_splits_safe(info, ticker, market):
    try:
        apply_splits(info, ticker, market)
    except Exception as e:                      # never block a read
        info["_shares_split_note"] = f"splits not checked ({str(e)[:80]})"
    return info


# ── Standalone statements for the sum of the parts ─────────────────────────────

_SA_COMPANY_KEYS = ("name", "sector", "industry", "industry_yahoo", "industry_nse_basic",
                    "shares_outstanding", "beta", "total_debt", "total_cash",
                    "book_value", "eps", "cik", "data_source", "shares_as_of")


def save_standalone(ticker: str, info: dict, yearly: dict, meta: dict,
                    data_source: str, pipeline_build: str = None) -> None:
    """Store a parent's standalone statements. `yearly` is {fiscal year:
    {store column name: value}} as the India pipeline builds it; `meta` is
    {fiscal year: {filing_basis, source, data_checks}}."""
    import json as _json

    def _num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if f != f else f

    company = {"name": info.get("longName") or ticker, "sector": info.get("sector"),
               "industry": info.get("industry"),
               "industry_yahoo": info.get("_industry_yahoo"),
               "industry_nse_basic": info.get("_industry_nse_basic"),
               "shares_outstanding": _num(info.get("sharesOutstanding")),
               "beta": _num(info.get("beta")), "total_debt": _num(info.get("totalDebt")),
               "total_cash": _num(info.get("totalCash")),
               "book_value": _num(info.get("bookValue")), "eps": _num(info.get("trailingEps")),
               "cik": None, "data_source": data_source,
               # the count's date, for splits after it (3 Jan 2027)
               "shares_as_of": (str(info["_shares_as_of"]) if info.get("_shares_as_of") else None)}
    years = {}
    for fy, rec in yearly.items():
        row = {k: _num(v) for k, v in rec.items()
               if not str(k).startswith("_") and _num(v) is not None}
        row.update({k: (meta.get(fy) or {}).get(k)
                    for k in ("filing_basis", "source", "data_checks", "npa_basis")})
        years[str(int(fy))] = row
    payload = {"company": company, "years": years}
    latest = max(int(y) for y in years) if years else None
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO standalone_statements (ticker, payload, latest_fy, pipeline_build, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (ticker) DO UPDATE SET payload = EXCLUDED.payload,
                    latest_fy = EXCLUDED.latest_fy, pipeline_build = EXCLUDED.pipeline_build,
                    updated_at = NOW();
            """, (ticker.upper(), _json.dumps(payload), latest, pipeline_build))
        conn.commit()


# ── Price-only companies (3 Jan 2027) ────────────────────────────────────────
# A listed company with no usable annual year yet (HEGAM and HEGRAPHITE, from
# the HEG demerger of 1 Sep 2026): a companies row with data_source
# 'price_only', so prices, signatures and news are tracked, and no
# statements, so no valuation is shown until its first clean annual year.
PRICE_ONLY = "price_only"


def ensure_price_only_company(ticker: str, market: str, name: str = None,
                              note: str = None) -> str:
    """Create the row, or mark an existing one price-only (its statements are
    removed by the pipeline, which knows why). Company-level figures from an
    earlier business (shares, debt, cash, book value, EPS) are cleared.
    Returns 'created' or 'marked'."""
    _ensure_new_columns()                 # shares_as_of (3 Jan 2027)
    t = ticker.upper()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM companies WHERE ticker = %s", (t,))
            existed = cur.fetchone() is not None
            cur.execute("""
                INSERT INTO companies (ticker, name, market, data_source, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (ticker) DO UPDATE SET
                    data_source = EXCLUDED.data_source,
                    name = COALESCE(companies.name, EXCLUDED.name),
                    shares_outstanding = NULL, shares_as_of = NULL,
                    total_debt = NULL, total_cash = NULL,
                    book_value = NULL, eps = NULL, updated_at = NOW()
            """, (t, name or t.replace(".NS", ""), market.lower(), PRICE_ONLY))
        conn.commit()
    return "marked" if existed else "created"


def is_price_only(ticker: str, market: str = "india"):
    """(True, data_source) when the company is tracked for prices only."""
    t = ticker.upper()
    if market.lower() == "india" and not t.endswith(".NS"):
        t += ".NS"
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT data_source FROM companies WHERE ticker = %s", (t,))
                r = cur.fetchone()
    except Exception:
        return False
    return bool(r and r[0] == PRICE_ONLY)


# ── Splits and bonus issues (3 Jan 2027) ─────────────────────────────────────
# Stored prices are split-adjusted (split-only), so today's price is on the
# post-split basis; a share count taken before a split or bonus is not. The
# DCF multiplies the count by every ratio whose ex-date is strictly after the
# date the count is as of (Bosch: 1 share -> 20 on 23 Dec 2026, after the
# 30 Sep 2026 count). ratio = shares after / shares before.
SPLIT_SAME_ACTION_DAYS = 3


def save_split(ticker: str, ex_date, ratio: float, source: str, note: str = None) -> bool:
    """Insert or refresh one event; True when it was not stored before.
    An event already stored within 3 days is the same action under another
    source's date (Yahoo and NSE can differ by a day): it is not stored
    twice, or the DCF would apply it twice. NSE's date wins over Yahoo's."""
    import datetime as _dt
    _ensure_new_columns()
    if isinstance(ex_date, str):
        ex_date = _dt.date.fromisoformat(ex_date[:10])
    t = ticker.upper()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT ex_date, ratio, source, detected_at FROM corporate_splits
                           WHERE ticker = %s AND ex_date <> %s
                             AND ex_date BETWEEN %s AND %s""",
                        (t, ex_date, ex_date - _dt.timedelta(days=SPLIT_SAME_ACTION_DAYS),
                         ex_date + _dt.timedelta(days=SPLIT_SAME_ACTION_DAYS)))
            near = cur.fetchone()
            if near:
                n_date, n_ratio, n_src, n_at = near
                if str(source).startswith("NSE") and not str(n_src or "").startswith("NSE"):
                    cur.execute("DELETE FROM corporate_splits WHERE ticker = %s AND ex_date = %s",
                                (t, n_date))
                    cur.execute("""INSERT INTO corporate_splits
                                       (ticker, ex_date, ratio, source, note, detected_at)
                                   VALUES (%s, %s, %s, %s, %s, %s)""",
                                (t, ex_date, float(ratio), source,
                                 note or f"{n_src} had {n_date} x{n_ratio:g}", n_at))
                    conn.commit()
                return False
            cur.execute("""
                INSERT INTO corporate_splits (ticker, ex_date, ratio, source, note, detected_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (ticker, ex_date) DO UPDATE SET
                    ratio = EXCLUDED.ratio, source = EXCLUDED.source, note = EXCLUDED.note
                WHERE NOT (COALESCE(corporate_splits.source, '') LIKE 'NSE%%'
                           AND COALESCE(EXCLUDED.source, '') NOT LIKE 'NSE%%')
                RETURNING (xmax = 0)
            """, (t, ex_date, float(ratio), source, note))
            row = cur.fetchone()            # None: an NSE row was kept
            new = bool(row[0]) if row else False
        conn.commit()
    return new


def new_splits_since(hours: int = 72) -> int:
    """How many events were first recorded in the last `hours` (the signature
    update then rebuilds in full, so older weekly rows move to the new basis)."""
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT COUNT(*) FROM corporate_splits
                               WHERE detected_at > NOW() - (%s || ' hours')::interval""", (hours,))
                return int(cur.fetchone()[0])
    except psycopg2.errors.UndefinedTable:
        return 0


def splits_after(ticker: str, as_of, market: str = "india", upto=None):
    """[(ex_date, ratio)] with ex_date strictly after as_of (and on or before
    `upto` when given), oldest first; [] when none (or no table yet)."""
    t = ticker.upper()
    if market.lower() == "india" and not t.endswith(".NS"):
        t += ".NS"
    if as_of is None:
        return []
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT ex_date, ratio FROM corporate_splits
                               WHERE ticker = %s AND ex_date > %s
                                 AND (%s::date IS NULL OR ex_date <= %s::date)
                               ORDER BY ex_date""",
                            (t, as_of, upto, upto))
                return [(r[0], float(r[1])) for r in cur.fetchall()]
    except psycopg2.errors.UndefinedTable:
        return []


def apply_splits(info: dict, ticker: str, market: str) -> dict:
    """Share count moved to today's basis (3 Jan 2027, decided with Yllod):
    multiplied by every split or bonus whose EX-DATE is strictly after the
    date the count is as of (the balance-sheet date, the cover-page date, or
    the filing date for a count implied from EPS, which is restated up to
    the filing), so one already in the count is never applied again.
    Per-share EPS and book value are divided by the same factor.

    Idempotent: the adjusted count is then as of the latest applied ex-date,
    so writing this info back to the store (ingest.py) and reading it again
    adds nothing. The filed count stays in _shares_raw / _shares_raw_as_of."""
    raw, as_of = info.get("sharesOutstanding"), info.get("_shares_as_of")
    info.setdefault("_shares_raw", raw)
    info.setdefault("_shares_raw_as_of", as_of)
    if not raw or raw <= 0:
        return info
    if as_of is None:
        import datetime as _dt
        recent = splits_after(ticker, _dt.date.today() - _dt.timedelta(days=550), market)
        if recent:
            info["_shares_split_note"] = (
                f"{len(recent)} split or bonus event(s) since {recent[0][0]}, but the share "
                f"count has no date (stored before 3 Jan 2027), so none is applied; "
                f"re-ingest the company")
        return info
    ev = splits_after(ticker, as_of, market)
    if not ev:
        return info
    f = 1.0
    for _d, r in ev:
        f *= r
    info["sharesOutstanding"] = raw * f
    for k in ("trailingEps", "bookValue"):
        if info.get(k):
            info[k] = info[k] / f
    info["_shares_as_of"] = ev[-1][0]
    info["_shares_split_factor"] = f
    info["_shares_splits"] = [(str(d), r) for d, r in ev]
    info["_shares_split_note"] = (
        f"filed count {raw / 1e7:,.2f} cr ({raw:,.0f}) as of {as_of} x {f:g} for "
        + ", ".join(f"x{r:g} ex {d}" for d, r in ev))
    return info


def save_half_year(ticker: str, period_end, basis: str, lines: dict,
                   shares: float = None, source_url: str = None,
                   pipeline_build: str = None, ytd_days: int = None,
                   shares_note: str = None) -> None:
    """Interim balance sheet (2 Jan 2027; 30 Sep for March year ends, 30 Jun
    for December year ends). `lines` is {store column name: rupees} as the
    India pipeline reads it; `shares` = paid-up capital / face value when it
    passed the pipeline's check, else None with `shares_note` saying why;
    `ytd_days` = length of the filing's year-to-date period (3 Jan 2027),
    which tells the DCF how far into the year the balance sheet falls."""
    import json as _json
    _ensure_new_columns()
    clean = {}
    for k, v in (lines or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f:
            clean[k] = f
    t = ticker.upper()
    if not t.endswith(".NS"):
        t += ".NS"
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO half_year_balance (ticker, period_end, basis, shares, lines,
                                               source_url, pipeline_build, ytd_days,
                                               shares_note, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (ticker, period_end, basis) DO UPDATE SET
                    shares = EXCLUDED.shares, lines = EXCLUDED.lines,
                    source_url = EXCLUDED.source_url,
                    pipeline_build = EXCLUDED.pipeline_build,
                    ytd_days = EXCLUDED.ytd_days, shares_note = EXCLUDED.shares_note,
                    updated_at = NOW();
            """, (t, period_end, basis.lower(), shares, _json.dumps(clean), source_url,
                  pipeline_build, ytd_days, shares_note))
        conn.commit()


def get_half_year(ticker: str, basis: str = None, market: str = "india"):
    """The latest stored half-year balance sheet ({'period_end', 'basis',
    'shares', 'lines', 'source_url', 'updated_at'}), on `basis` when given;
    None when there is none (or the table was never created)."""
    t = ticker.upper()
    if market.lower() == "india" and not t.endswith(".NS"):
        t += ".NS"
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if basis:
                    cur.execute("""SELECT * FROM half_year_balance WHERE ticker = %s
                                   AND basis = %s ORDER BY period_end DESC LIMIT 1""",
                                (t, basis.lower()))
                else:
                    cur.execute("""SELECT * FROM half_year_balance WHERE ticker = %s
                                   ORDER BY period_end DESC LIMIT 1""", (t,))
                rec = cur.fetchone()
    except psycopg2.errors.UndefinedTable:
        return None
    if not rec:
        return None
    lines = rec["lines"]
    if isinstance(lines, str):
        import json as _json
        lines = _json.loads(lines)
    return {"period_end": rec["period_end"], "basis": rec["basis"], "shares": rec["shares"],
            "lines": lines, "source_url": rec["source_url"], "updated_at": rec["updated_at"],
            "ytd_days": rec.get("ytd_days"), "shares_note": rec.get("shares_note")}


def get_standalone(ticker: str, market: str = "india"):
    """A parent's standalone statements in the store's (info, income_df,
    balance_df, cashflow_df) shape, plus {'updated_at', 'latest_fy',
    'pipeline_build'}; None if they were never fetched."""
    t = ticker.upper()
    if market.lower() == "india" and not t.endswith(".NS"):
        t += ".NS"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM standalone_statements WHERE ticker = %s", (t,))
            rec = cur.fetchone()
    if not rec:
        return None
    payload = rec["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    company = {k: (payload.get("company") or {}).get(k) for k in _SA_COMPANY_KEYS}
    company["updated_at"] = rec.get("updated_at")
    rows = [dict(fiscal_year=int(y), **v) for y, v in
            sorted((payload.get("years") or {}).items(), key=lambda kv: -int(kv[0]))]
    if not rows:
        return None
    info, inc, bal, cf = _frames_from_rows(company, rows, rows, rows)
    info["_data_source"] = f"standalone ({company.get('data_source')})"
    _apply_splits_safe(info, t, market)
    return (info, inc, bal, cf, {"updated_at": str(rec.get("updated_at")),
                                 "latest_fy": rec.get("latest_fy"),
                                 "pipeline_build": rec.get("pipeline_build")})


# ── Live price fetch (the ONE fast-changing thing we don't store) ─────────────

_PRICE_SOURCES = None
_PRICE_SOURCES_SINCE = {}


def price_source_since(ticker: str):
    """First date on which the other exchange is the ONLY source of closes
    (price_sources.csv 'since'; HERCULES: 2 Jan 2026, when NSE suspended it).
    None when not set."""
    price_sources()
    return _PRICE_SOURCES_SINCE.get(ticker.upper())


def price_sources():
    """{store ticker: [Yahoo symbols, tried in order]} from price_sources.csv,
    for companies whose price must come from another exchange (1 Jan 2027:
    HERCULES left NSE on 9 Jan 2026 and trades only on BSE). Empty when the
    file is missing."""
    global _PRICE_SOURCES
    if _PRICE_SOURCES is None:
        import csv, os
        from datetime import date as _d
        out = {}
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "price_sources.csv")
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    t = (r.get("ticker") or "").strip().upper()
                    syms = [x.strip() for x in (r.get("yahoo_symbols") or "").split("|") if x.strip()]
                    if t and syms:
                        out[t] = syms
                        try:
                            _PRICE_SOURCES_SINCE[t] = _d.fromisoformat((r.get("since") or "").strip())
                        except ValueError:
                            pass
        except FileNotFoundError:
            pass
        _PRICE_SOURCES = out
    return _PRICE_SOURCES


def _yahoo_last(symbol):
    import yfinance as yf
    fast = yf.Ticker(symbol).fast_info
    for attr in ("last_price", "lastPrice", "regular_market_price"):
        try:
            v = getattr(fast, attr, None)
            if v:
                return float(v)
        except Exception:
            continue
    return None


def get_live_price(ticker: str, market: str = "us"):
    """
    Fetch ONLY the current price - small, fast, rarely rate-limited.
    Everything else comes from the store.
    """
    raw_ticker = ticker.upper()
    if market.lower() == "india" and not raw_ticker.endswith(".NS"):
        raw_ticker += ".NS"

    # Listed on another exchange only (price_sources.csv): that exchange's
    # price or nothing. The NSE symbol would give a frozen pre-delisting price.
    alt = price_sources().get(raw_ticker)
    if alt:
        for sym in alt:
            try:
                v = _yahoo_last(sym)
                if v:
                    return v
            except Exception:
                continue
        return None

    try:
        import yfinance as yf
        t    = yf.Ticker(raw_ticker)
        fast = t.fast_info
        for attr in ("last_price", "lastPrice", "regular_market_price"):
            try:
                v = getattr(fast, attr, None)
                if v:
                    return float(v)
            except Exception:
                continue
    except Exception:
        pass

    # Stooq fallback for US (free, no auth)
    try:
        from fmp_data_layer import get_stooq_price
        sp = get_stooq_price(ticker, market)
        if sp:
            return sp
    except Exception:
        pass

    # NSE quote fallback for India (Stooq doesn't cover NSE)
    if market.lower() == "india":
        try:
            from india_data_pipeline import _nse_get_json, _q
            sym = raw_ticker.replace(".NS", "")
            data = _nse_get_json(
                f"https://www.nseindia.com/api/quote-equity?symbol={_q(sym)}"
            )
            p = (data.get("priceInfo") or {}).get("lastPrice")
            if p:
                return float(str(p).replace(",", ""))
        except Exception:
            pass

    # LAST RESORT: most recent stored close. We hold 1.18M daily closes, so a
    # blank price (which also blanks P/E, P/B and market cap) is never
    # justified just because every live quote source is rate-limited or
    # blocking datacenter IPs. Slightly stale beats missing.
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT close FROM price_history
                               WHERE ticker = %s ORDER BY date DESC LIMIT 1""",
                            (raw_ticker,))
                row = cur.fetchone()
                if row and row[0]:
                    return float(row[0])
    except Exception:
        pass
    return None


def upsert_prices(ticker: str, rows: list) -> int:
    """Bulk-write daily prices. rows = [(date, close, volume_or_None), ...]"""
    if not rows:
        return 0
    from psycopg2.extras import execute_values

    def _do():
        conn = _conn()
        try:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    """INSERT INTO price_history (ticker, date, close, volume)
                       VALUES %s
                       ON CONFLICT (ticker, date) DO UPDATE
                       SET close = EXCLUDED.close, volume = EXCLUDED.volume""",
                    [(ticker, d, c_, v) for d, c_, v in rows],
                    page_size=500,
                )
            conn.commit()
        finally:
            conn.close()
        return len(rows)

    return _retry_db(_do)


def get_price_history(ticker: str, market: str = "us", days: int = 1825) -> list:
    """Read daily closes from the store. Returns [(date, close), ...] ascending."""
    raw_ticker = ticker.upper()
    if market.lower() == "india" and not raw_ticker.endswith(".NS"):
        raw_ticker += ".NS"
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT date, close FROM price_history
                   WHERE ticker = %s AND date >= CURRENT_DATE - %s
                   ORDER BY date ASC""",
                (raw_ticker, days),
            )
            return cur.fetchall()


_SECTOR_DEPR_CACHE = {"data": None, "time": 0}


def get_sector_depreciation_rates(max_age_hours: float = 12.0) -> dict:
    """Median depreciation rate (depreciation / net PPE) by sector, computed
    from every company in the store that reports both.

    Why this exists: the DCF previously assumed a flat 5% depreciation rate
    whenever the figure was missing. 5% is arbitrary - real rates run 4-7%
    for heavy industry, 20-30% for IT and software, 6-10% for telecom. With
    1,000 companies already in the store, a sector median derived from actual
    peers is both defensible and verifiable, and it is far better than a
    single constant applied to everything.
    """
    import time as _t
    now = _t.time()
    if (_SECTOR_DEPR_CACHE["data"] is not None
            and (now - _SECTOR_DEPR_CACHE["time"]) < max_age_hours * 3600):
        return _SECTOR_DEPR_CACHE["data"]

    rates = {}
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = '60s'")
                cur.execute("""
                    SELECT c.sector,
                           i.depreciation / NULLIF(b.net_ppe, 0) AS rate
                    FROM income_statements i
                    JOIN balance_sheets b
                      ON b.ticker = i.ticker AND b.fiscal_year = i.fiscal_year
                    JOIN companies c ON c.ticker = i.ticker
                    WHERE i.depreciation > 0
                      AND b.net_ppe > 0
                      AND c.sector IS NOT NULL
                      AND c.sector <> 'Unknown'
                """)
                buckets = {}
                for sector, rate in cur.fetchall():
                    if rate is None:
                        continue
                    r = float(rate)
                    # Discard implausible values - these indicate a bad
                    # extraction rather than an unusual asset base
                    if 0.005 <= r <= 0.60:
                        buckets.setdefault(sector, []).append(r)
                for sector, vals in buckets.items():
                    if len(vals) >= 3:          # need a real peer group
                        vals.sort()
                        rates[sector] = {
                            "median": vals[len(vals) // 2],
                            "n_companies": len(vals),
                        }
    except Exception:
        pass

    _SECTOR_DEPR_CACHE["data"] = rates
    _SECTOR_DEPR_CACHE["time"] = now
    return rates


def get_industry_details(ticker: str, max_age_days: int = 90):
    """Stored detailed industry labels: {"yahoo", "nse_basic", "fresh"} or None."""
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT industry_yahoo, industry_nse_basic,
                                      industry_detail_updated > NOW() - (%s || ' days')::interval
                               FROM companies WHERE ticker = %s""", (str(max_age_days), ticker))
                row = cur.fetchone()
    except Exception:
        return None
    if not row:
        return None
    return {"yahoo": row[0], "nse_basic": row[1], "fresh": bool(row[2])}


def store_has_ticker(ticker: str, market: str = "us") -> bool:
    raw_ticker = ticker.upper()
    if market.lower() == "india" and not raw_ticker.endswith(".NS"):
        raw_ticker += ".NS"
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM companies WHERE ticker = %s", (raw_ticker,))
            return cur.fetchone() is not None
