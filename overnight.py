"""Overnight run (from 1 Jan 2027): one run, everything in order, so nothing
writes to the database at the same time as anything else.

    python overnight.py

Database writes first: BSE's industry label (fix_industry.py, so the DCF
values it as an exchange), then Cohance re-ingested on pipeline 2026-12-31c
with its restated FY2025 from restated_years.csv. Then the read-only steps
against the live app (DCF build 2026-12-31c or later): DCF output of the
companies changed in this release, broker report comparison, the equity
bridge check, the DCF snapshot, and mnr_reasons.py on the new snapshot. Each
step's output goes to its own file; overnight_log.txt records start, end,
minutes and exit code. A failed step is logged and the run moves on.
Live-app steps are skipped if Render is on an older build.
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
SOTP_GROUPS = ["GRASIM", "BAJAJHLDNG", "BAJAJFINSV", "JSWHL", "TATAINVEST", "TSFINV"]
REFRESH = ["COHANCE"]
DCF_CHECKS = ["COHANCE", "WAAREEENER", "MCX", "BSE", "TORNTPHARM", "CCL", "ULTRACEMCO", "HDFCAMC",
              "PAGEIND", "TENNIND", "PERSISTENT", "LTM", "COFORGE", "OFSS", "CONCORDBIO"]
NEED_PIPELINE, NEED_DCF, NEED_SOTP = "2026-12-31c", "2026-12-31c", "2026-12-31b"
LOG = "overnight_log.txt"
NEEDED = ["broker_reports.csv", "forecasts.csv", "holdings.csv", "lambda_overrides.csv",
          "volume_inputs.csv", "restated_years.csv", "compare_reports.py", "mnr_reasons.py",
          "signal_journal.py", "bridge_check.py", "fix_industry.py"]

# (label, command, output file, timeout in minutes, needs the live app)
STEPS = (
    [("Industry labels for financial companies (BSE)", ["fix_industry.py"], "fix_industry.txt", 30, False)]
    + [(f"Refresh {a} from NSE filings", ["ingest.py", "one", a, "india"], f"refresh_{a}.txt", 20, False)
       for a in REFRESH]
    + [("Broker report comparison", ["compare_reports.py"], "reports.txt", 60, True),
       ("Equity bridge check", ["bridge_check.py"], "bridge_check.txt", 60, True),
       ("DCF snapshot, 300 names (10-year default)", ["signal_journal.py", "dcf-snapshot", "--limit", "300", "--min-quality", "65"], "snapshot.txt", 90, True),
       ("Model Not Reliable reasons on the new snapshot", ["mnr_reasons.py"], "mnr.txt", 30, True)]
)


def log(line):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp}  {line}")
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp}  {line}\n")


def preflight():
    """Local files on the expected builds, and the live app's DCF build."""
    ok = True
    missing = [f for f in NEEDED if not os.path.exists(f)]
    if missing:
        log("STOP: not found next to overnight.py: " + ", ".join(missing))
        return False, False
    try:
        import india_data_pipeline as P
        log(f"local india pipeline {P.INDIA_PIPELINE_BUILD[:11]}")
        if P.INDIA_PIPELINE_BUILD[:11] < NEED_PIPELINE:
            log(f"STOP: local india_data_pipeline.py is older than {NEED_PIPELINE}")
            ok = False
    except Exception as e:
        log(f"STOP: india_data_pipeline import failed: {e}")
        ok = False
    live = False
    try:
        import httpx
        d = httpx.get(f"{API}/dcf", params={"ticker": "TCS", "market": "india"}, timeout=180).json()
        b = str(d.get("dcf_build") or "")
        live = b[:11] >= NEED_DCF
        log(f"live app DCF build {b[:11] or 'unknown'}" + ("" if live else
            f" (older than {NEED_DCF}: steps that call the live app will be skipped)"))
        if live:
            s = httpx.get(f"{API}/sotp", params={"ticker": "GRASIM", "market": "india",
                                                 "own_values": "false"}, timeout=180).json()
            if str(s.get("sotp_build") or "")[:11] < NEED_SOTP:
                live = False
                log(f"the /sotp answer is older than SOTP build {NEED_SOTP}: deploy "
                    "main_updated_31Dec_e.py; live-app steps skipped")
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


def fetch_dcf():
    """DCF output of the companies changed in this release, for checking by hand."""
    import httpx
    for sym in DCF_CHECKS:
        try:
            d = httpx.get(f"{API}/dcf", params={"ticker": sym, "market": "india"}, timeout=600).json()
            with open(f"dcf_{sym}.json", "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, default=str)
            log(f"dcf {sym}: {d.get('verdict') or d.get('error', '')[:80]} | value/share "
                f"{d.get('intrinsic_value_per_share')} | price {d.get('current_price')}")
        except Exception as e:
            log(f"dcf {sym}: failed {e}")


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
            log(f"SKIP  {label}: live app is older than build {NEED_DCF}")
            continue
        run_step(label, args, out, minutes)
        if label == f"Refresh {REFRESH[-1]} from NSE filings" and live:
            fetch_dcf()
    log("=== overnight run done: send overnight_log.txt and the output files")


if __name__ == "__main__":
    main()
