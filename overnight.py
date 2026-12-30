"""Overnight run (30-31 Dec 2026): every remaining step, one after another, so
nothing writes to the database at the same time as anything else.

    python overnight.py

Each step's output goes to its own file; overnight_log.txt records start,
end, minutes and exit code of every step. A failed step is logged and the
run moves on. Database writes come first, then the read-only checks against
the live app. Steps that call the live app are skipped if Render is not on
build 30d yet (DCF build 2026-12-30c).
"""
import json
import os
import subprocess
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

PY = sys.executable
API = os.environ.get("MINITRADEIQ_API", "https://minicapitaliq-dg.onrender.com").rstrip("/")
SOTP_GROUPS = ["GRASIM", "BAJAJHLDNG", "JSWHL", "TATAINVEST", "TSFINV"]
LOG = "overnight_log.txt"

# (label, command, output file, timeout in minutes, needs the live app)
STEPS = [
    ("India refresh, old builds only", ["refresh_stale.py", "india", "--before", "2026-12-28e"], "refresh2.txt", 240, False),
    ("US refresh, old builds", ["refresh_stale.py", "us"], "refresh_us.txt", 180, False),
    ("Standalone statements for every group", ["ingest_standalone.py"], "standalone.txt", 90, False),
    ("Bank rows check", ["check_bank_rows.py"], "banks.txt", 30, False),
    ("XOM diagnosis (read-only)", ["ingest.py", "diagnose", "XOM"], "xom.txt", 15, False),
    ("SUNDARMHLD to TSFINV merge, DRY RUN only", ["archive_tickers.py", "merge", "SUNDARMHLD.NS", "TSFINV.NS", "--dry-run"], "tsf_merge_dryrun.txt", 10, False),
    ("Store audit", ["audit_store.py", "--all"], "audit_all.txt", 30, False),
    ("Broker report comparison", ["compare_reports.py"], "reports.txt", 60, True),
    ("DCF snapshot, 300 names", ["signal_journal.py", "dcf-snapshot", "--limit", "300", "--min-quality", "65"], "snapshot.txt", 90, True),
    ("Defaults calibration, sample of 80", ["compare_defaults.py", "--sample", "80"], "compare.txt", 90, True),
    ("Defaults calibration, whole snapshot", ["compare_defaults.py"], "compare_full.txt", 120, True),
]


def log(line):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp}  {line}")
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp}  {line}\n")


def preflight():
    """Local files on the expected builds, and the live app's DCF build."""
    ok = True
    try:
        src = open("refresh_stale.py", encoding="utf-8").read()
        if "--before" not in src:
            log("STOP: refresh_stale.py is the old version (no --before); copy the new one first")
            return False, False
    except OSError:
        log("STOP: refresh_stale.py not found; run this from the repo folder")
        return False, False
    try:
        import india_data_pipeline as P
        log(f"local india pipeline {P.INDIA_PIPELINE_BUILD[:11]}")
        if not P.INDIA_PIPELINE_BUILD.startswith("2026-12-29b"):
            log("STOP: local india_data_pipeline.py is not 2026-12-29b")
            ok = False
    except Exception as e:
        log(f"STOP: india_data_pipeline import failed: {e}")
        ok = False
    live = False
    try:
        import httpx
        d = httpx.get(f"{API}/dcf", params={"ticker": "TCS", "market": "india"}, timeout=180).json()
        b = str(d.get("dcf_build") or "")
        live = b.startswith("2026-12-30c")
        log(f"live app DCF build {b[:11] or 'unknown'}" + ("" if live else
            " (not 30d: steps that call the live app will be skipped)"))
        if live:
            s = httpx.get(f"{API}/sotp", params={"ticker": "GRASIM", "market": "india"}, timeout=180).json()
            if "sotp_build" not in s:
                live = False
                log("the /sotp address does not answer with the sum of the parts (the 30a-30c "
                    "route bug): deploy main_updated_30Dec_d.py; live-app steps skipped")
    except Exception as e:
        log(f"live app not reachable: {e}")
    return ok, live


def run_step(label, args, out, minutes):
    log(f"START {label}: python {' '.join(args)} > {out}")
    t0 = time.time()
    try:
        with open(out, "w", encoding="utf-8") as fh:
            r = subprocess.run([PY] + args, stdout=fh, stderr=subprocess.STDOUT,
                               timeout=minutes * 60, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        code = r.returncode
    except subprocess.TimeoutExpired:
        code = "timeout"
    except Exception as e:
        code = f"error {e}"
    log(f"END   {label}: exit {code}, {(time.time() - t0) / 60:.1f} min")


def check_skyd():
    """SKYD (Paramount Skydance, merged from PSKY): stored revenue by year."""
    try:
        from data_store import _conn
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT fiscal_year, revenue FROM income_statements "
                            "WHERE ticker = 'SKYD' ORDER BY fiscal_year")
                rows = cur.fetchall()
        log("SKYD revenue: " + ", ".join(f"FY{y} {('%.2f bn' % (v / 1e9)) if v else 'MISSING'}"
                                         for y, v in rows))
    except Exception as e:
        log(f"SKYD check failed: {e}")


def fetch_sotp():
    import httpx
    for sym in SOTP_GROUPS:
        try:
            d = httpx.get(f"{API}/sotp", params={"ticker": sym, "market": "india",
                                                 "own_values": "true"}, timeout=600).json()
            with open(f"sotp_{sym}.json", "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, default=str)
            log(f"sotp {sym}: {d.get('status') or d.get('error')} | value/share {d.get('value_per_share')}")
        except Exception as e:
            log(f"sotp {sym}: failed {e}")


def main():
    log("=== overnight run starts")
    ok, live = preflight()
    if not ok:
        log("=== stopped before any step; nothing was run")
        return
    for label, args, out, minutes, needs_live in STEPS:
        if needs_live and not live:
            log(f"SKIP  {label}: live app is not on build 30d")
            continue
        run_step(label, args, out, minutes)
        if label.startswith("Store audit"):
            check_skyd()
            if live:
                fetch_sotp()
        if label == "Defaults calibration, sample of 80" and os.path.exists("compare_defaults.csv"):
            os.replace("compare_defaults.csv", "compare_defaults_sample.csv")
    log("=== overnight run done: send overnight_log.txt and the output files")


if __name__ == "__main__":
    main()
