"""Overnight run (31 Dec 2026 to 1 Jan 2027): the Week 4 fixes, one step
after another, so nothing writes to the database at the same time as
anything else.

    python overnight.py

Each step's output goes to its own file; overnight_log.txt records start,
end, minutes and exit code of every step. A failed step is logged and the
run moves on. Database writes come first, then the read-only checks against
the live app. Steps that call the live app are skipped if Render is not on
build 31b yet (DCF build 2026-12-31a, SOTP build 2026-12-31a).

The SUNDARMHLD to TSFINV merge is not needed: the dry run moved no rows (the
old symbol was never stored).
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
AMCS = ["HDFCAMC", "NAM-INDIA", "UTIAMC", "ABSLAMC", "ICICIAMC"]
DCF_CHECKS = AMCS + ["GMRAIRPORT", "ITC", "TCS", "ULTRACEMCO", "TATASTEEL", "DATAPATTNS"]
LOG = "overnight_log.txt"
NEEDED = ["backfill_prices_new.py", "segments.csv", "forecasts.csv", "holdings.csv",
          "ingest_standalone.py", "compare_reports.py"]

# (label, command, output file, timeout in minutes, needs the live app)
STEPS = (
    [("Price backfill, holdings symbols (missing dates only)", ["backfill_prices_new.py"], "prices_backfill.txt", 30, False),
     ("Standalone statements for every group (equity-method line)", ["ingest_standalone.py"], "standalone.txt", 90, False)]
    + [(f"Asset manager refresh {a} (fee revenue, filing balance sheet)", ["ingest.py", "one", a, "india"],
        f"amc_{a}.txt", 15, False) for a in AMCS]
    + [("Broker report comparison", ["compare_reports.py"], "reports.txt", 60, True),
       ("DCF snapshot, 300 names (10-year default)", ["signal_journal.py", "dcf-snapshot", "--limit", "300", "--min-quality", "65"], "snapshot.txt", 90, True)]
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
        if not P.INDIA_PIPELINE_BUILD.startswith("2026-12-31a"):
            log("STOP: local india_data_pipeline.py is not 2026-12-31a")
            ok = False
    except Exception as e:
        log(f"STOP: india_data_pipeline import failed: {e}")
        ok = False
    live = False
    try:
        import httpx
        d = httpx.get(f"{API}/dcf", params={"ticker": "TCS", "market": "india"}, timeout=180).json()
        b = str(d.get("dcf_build") or "")
        live = b.startswith("2026-12-31a")
        log(f"live app DCF build {b[:11] or 'unknown'}" + ("" if live else
            " (not 31b: steps that call the live app will be skipped)"))
        if live:
            s = httpx.get(f"{API}/sotp", params={"ticker": "GRASIM", "market": "india",
                                                 "own_values": "false"}, timeout=180).json()
            if not str(s.get("sotp_build") or "").startswith("2026-12-31a"):
                live = False
                log("the /sotp answer is not on SOTP build 2026-12-31a: deploy "
                    "main_updated_31Dec_b.py; live-app steps skipped")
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
    """DCF output of the companies changed today, for checking by hand."""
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
            log(f"SKIP  {label}: live app is not on build 31b")
            continue
        run_step(label, args, out, minutes)
        if label.startswith("Asset manager refresh " + AMCS[-1]) and live:
            fetch_sotp()
            fetch_dcf()
    log("=== overnight run done: send overnight_log.txt and the output files")


if __name__ == "__main__":
    main()
