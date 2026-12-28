"""
READ-ONLY dump of what the store holds for banks, NBFCs and insurers.
Changes nothing.

    python check_bank_rows.py
    python check_bank_rows.py HDFCBANK UCOBANK

With no symbols it checks the default list below (India). It prints, per
company: the companies row (industry labels, source, shares), then every
stored income statement and balance sheet field for every year, with the
filing basis, source and data checks of each year. Empty fields are left out.
Output also goes to check_bank_rows_output.txt so you can upload it.

Run it from the folder that holds data_store.py, with the same database
settings as ingest.py.
"""
import io
import sys

from data_store import _conn

DEFAULT = ["HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK",
           "BAJFINANCE", "BAJAJHFL", "UCOBANK", "CUB", "INDUSINDBK",
           "KARURVYSYA", "HDFCLIFE", "ICICIGI", "SBILIFE"]


def fmt(v):
    if isinstance(v, (int, float)):
        if v != v:
            return "-"
        return f"{v / 1e7:,.2f} cr" if abs(v) >= 1e5 else f"{v:,.4g}"
    return str(v)


def rows(cur, sql, args):
    cur.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def dump_table(out, title, recs):
    out.write(f"-- {title} --\n")
    if not recs:
        out.write("   (no rows)\n")
        return
    skip = {"ticker", "fiscal_year", "id", "created_at", "updated_at"}
    fields = [k for k in recs[0] if k not in skip
              and any(r.get(k) is not None for r in recs)]
    years = [str(r["fiscal_year"]) for r in recs]
    out.write(f"{'field':<38}" + "".join(f"{y:>20}" for y in years) + "\n")
    for k in fields:
        out.write(f"{k:<38}" + "".join(f"{fmt(r.get(k)):>20}"[:20].rjust(20)
                                         for r in recs) + "\n")


def report(sym, out):
    t = sym.upper()
    if not t.endswith(".NS"):
        t += ".NS"
    out.write(f"\n{'=' * 78}\n{t}\n{'=' * 78}\n")
    with _conn() as conn:
        with conn.cursor() as cur:
            comp = rows(cur, "SELECT * FROM companies WHERE ticker = %s", (t,))
            if not comp:
                out.write("Not in the store (this is what makes the page return 404).\n")
                return
            out.write("-- companies row --\n")
            for k, v in comp[0].items():
                if v is not None and k != "ticker":
                    out.write(f"   {k:<26} {fmt(v)}\n")
            dump_table(out, "income_statements", rows(
                cur, "SELECT * FROM income_statements WHERE ticker = %s "
                     "ORDER BY fiscal_year DESC", (t,)))
            dump_table(out, "balance_sheets", rows(
                cur, "SELECT * FROM balance_sheets WHERE ticker = %s "
                     "ORDER BY fiscal_year DESC", (t,)))


if __name__ == "__main__":
    syms = sys.argv[1:] or DEFAULT
    buf = io.StringIO()
    for s in syms:
        try:
            report(s, buf)
        except Exception as e:
            buf.write(f"\n{s}: FAILED: {e}\n")
    text = buf.getvalue()
    print(text)
    with open("check_bank_rows_output.txt", "w", encoding="utf-8") as f:
        f.write(text)
    print("Saved to check_bank_rows_output.txt")
