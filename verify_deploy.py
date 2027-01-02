"""Check that the files in this repo folder are the latest builds (2 Jan 2027).

For every file: its own build stamp (at least the expected build), a marker
only today's version has, and none of the OTHER modules' stamps. The last
check catches a file saved under the wrong name, which is what happened on
1 Jan 2027: signal_journal.py was saved over signature_engine.py, so the
signature recompute after the price rebuild printed the journal's usage and
"passed" doing nothing.

    python verify_deploy.py            (in the repo folder; reads files only)
Exit code 1 when anything is wrong.
"""
import os
import re
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# file: (stamp variable, minimum build, marker text that today's version has)
FILES = {
    "main.py":                ("DCF_BUILD",            "2027-01-03b", "def _splits_since"),
    "price_refresh.py":       ("PRICE_BUILD",          "2027-01-03b", "def _nse_split_events"),
    "data_store.py":          (None,                   None,          "def apply_splits"),
    "signature_engine.py":    ("SIGNATURE_BUILD",      "2027-01-03b", "new_splits_since"),
    "signal_journal.py":      ("JOURNAL_BUILD",        "2027-01-01",  "by_ticker"),
    "sec_edgar_layer.py":     ("SEC_LAYER_BUILD",      "2027-01-03a", "def implied_shares"),
    "india_data_pipeline.py": ("INDIA_PIPELINE_BUILD", "2027-01-03d", "def apply_presentation_restatement"),
    "paper_portfolio.py":     ("PAPER_BUILD",          "2027-01-03b", "def approx_tri_series"),
    "ingest.py":              (None,                   None,          "from price_refresh import rebuild_market"),
    "archive_tickers.py":     (None,                   None,          "def _column_types"),
    "fix_industry.py":        (None,                   None,          "CDSL.NS"),
    "compare_defaults.py":    (None,                   None,          "MARGIN_VARIANTS"),
    "gap_decomp.py":          (None,                   None,          "failed_in_a_row"),
    "overnight.py":           (None,                   None,          "bridge_check.py"),
    "base_rate_engine.py":    ("BASE_RATE_BUILD",      "2026-07-27a", None),
    "news_engine.py":         ("NEWS_BUILD",           "2026-07-27l", None),
    "us_events_engine.py":    ("US_EVENTS_BUILD",      "2026-07-27a", None),
    "portfolio.py":           ("PORTFOLIO_BUILD",      "2027-01-03a", "def _plain"),
    "audit_store.py":         ("AUDIT_BUILD",          "2026-12-28a", None),
    "fmp_data_layer.py":      (None,                   None,          "from data_store import apply_splits"),
    "forecast_check.py":      (None,                   None,          "CHECK, reviewed: kept"),
    "index.html":             (None,                   None,          "safeFetch"),
    "service_worker.js":      (None,                   None,          "minitradeiq-shell-v3"),
    "bridge_check.py":        (None,                   None,          "bridge"),
    "price_sources.csv":      (None,                   None,          "NSE.NS"),
    "acquisitions.csv":       (None,                   None,          "revenue path grows from"),
    "forecasts.csv":          (None,                   None,          "reviewed 3 Jan 2027"),
    "dcf_review.csv":         (None,                   None,          "ticker,reviewed_on,verdict"),
    "restated_years.csv":     (None,                   None,          "COALINDIA,2025"),
    os.path.join(".github", "workflows", "price_rebuild.yml"): (None, None, "queue: max"),
    os.path.join(".github", "workflows", "bridge_check.yml"):  (None, None, "bridge_check.py"),
    # one waiting run per group unless queue: max (3 Jan 2027)
    os.path.join(".github", "workflows", "nightly_refresh.yml"): (None, None, "queue: max"),
    os.path.join(".github", "workflows", "full_backfill.yml"):   (None, None, "queue: max"),
    os.path.join(".github", "workflows", "overnight.yml"):       (None, None, "queue: max"),
}
# Blocks pasted INTO main.py (each must be there, at least this build)
MAIN_BLOCKS = {
    "DCF_BUILD": "2027-01-03b", "SOTP_BUILD": "2026-12-31b", "RIM_BUILD": "2027-01-03b",
    "GATE_BUILD": "2026-10-08", "VALUATION_BUILD": "2026-07-27c", "MARKET_INPUTS_BUILD": "2026-12-13",
    "AI_VERDICT_BUILD": "2026-09-26", "CALENDAR_ENDPOINTS_BUILD": "2026-09-27",
    "COMMODITY_BUILD": "2026-07-27b", "IPO_BUILD": "2026-07-27",
}
# stamps that belong to one file only: finding one elsewhere means a mix-up
OWN_STAMPS = {v[0]: f for f, v in FILES.items() if v[0] and f != "main.py"}
OWN_STAMPS.update({k: "main.py" for k in MAIN_BLOCKS})


def stamp(text, var):
    m = re.search(rf'^{var}\s*=\s*\(?\s*"([^"]*)"', text, re.M)
    return m.group(1) if m else None


def main():
    bad = 0
    print(f"{'file':<42} {'result':<8} detail")
    for f, (var, need, marker) in FILES.items():
        if not os.path.exists(f):
            print(f"{f:<42} {'MISSING':<8}")
            bad += 1
            continue
        text = open(f, encoding="utf-8", errors="replace").read()
        problems = []
        got = None
        if f == "main.py":
            for blk, blk_need in MAIN_BLOCKS.items():
                g = stamp(text, blk)
                if not g:
                    problems.append(f"no {blk} (block not pasted)")
                elif g[:len(blk_need)] < blk_need:
                    problems.append(f"{blk} {g[:11]} is older than {blk_need}")
        if var:
            got = stamp(text, var)
            if not got:
                problems.append(f"no {var}")
            elif got[:len(need)] < need:
                problems.append(f"{var} {got[:11]} is older than {need}")
        if marker and marker not in text:
            problems.append(f"missing '{marker}' (an older version?)")
        if f.endswith(".py"):
            for other_var, other_file in OWN_STAMPS.items():
                if other_file == "main.py" and f != "main.py" and other_var != "DCF_BUILD":
                    continue            # small shared blocks may be imported elsewhere
                if other_file != f and re.search(rf'^{other_var}\s*=', text, re.M):
                    problems.append(f"contains {other_var}: this looks like {other_file} saved under the wrong name")
        if problems:
            bad += 1
            print(f"{f:<42} {'WRONG':<8} " + "; ".join(problems))
        else:
            print(f"{f:<42} {'ok':<8} " + (got[:11] if got else ""))
    print(f"\n{'All files are the expected builds.' if not bad else f'{bad} file(s) need replacing before the next run.'}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
