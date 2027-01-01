"""Old records of renamed and delisted tickers (decided with Yllod, 28 Dec 2026).

  merge   a ticker change of the SAME company: every row of the old symbol,
          in every table with a ticker column (statements, prices, journal,
          holdings...), moves to the new symbol. Where the new symbol already
          has that row (same year, same date), the new symbol's row is kept
          and the old one dropped. Multi-year history stays continuous.
            ICICIPRULI.NS -> ICICILIFE.NS   (NSE symbol change, 23 Oct 2026)
            PSKY -> SKYD                    (Paramount Skydance renamed Skydance, Oct 2026)

  archive a company that is gone (acquired, merged away, delisted): its rows
          in companies and the statement tables move to archived_* copies of
          those tables, so screens, snapshots and refreshes no longer see it,
          while the data stays for backtests (no survivorship bias). Price
          history and journal rows are left where they are.
            AVB, EQR (merged into Vivmark Residential, VMRK, 17 Aug 2026; VMRK's
            accounts follow AvalonBay as the accounting acquirer, so neither
            old record is VMRK's history), WBD (acquired by Skydance), and EA,
            KVUE, AES, TECH (no longer in the SEC ticker list)

  restore moves an archived ticker back.

    python archive_tickers.py --dry-run          # the default plan, nothing written
    python archive_tickers.py                    # run the default plan
    python archive_tickers.py merge OLD NEW [--dry-run]
    python archive_tickers.py archive T1 T2 ... [--dry-run]
    python archive_tickers.py restore T1 ... [--dry-run]
"""
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from data_store import _conn

DEFAULT_MERGES = [("ICICIPRULI.NS", "ICICILIFE.NS"), ("PSKY", "SKYD")]
DEFAULT_ARCHIVE = ["AVB", "EQR", "WBD", "EA", "KVUE", "AES", "TECH"]
ARCHIVE_TABLES = ["income_statements", "balance_sheets", "cash_flows",
                  "standalone_statements", "companies"]      # companies last


def _ticker_tables(cur):
    cur.execute("""SELECT table_name FROM information_schema.columns
                   WHERE table_schema = 'public' AND column_name = 'ticker'
                     AND table_name NOT LIKE 'archived\\_%%' ORDER BY 1""")
    return [r[0] for r in cur.fetchall()]


def _key_columns(cur, table):
    """Columns of the primary key or first unique constraint that includes
    ticker, other than ticker itself; None if there is none."""
    cur.execute("""
        SELECT tc.constraint_name, kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
        WHERE tc.table_schema = 'public' AND tc.table_name = %s
          AND tc.constraint_type IN ('PRIMARY KEY', 'UNIQUE')
        ORDER BY tc.constraint_type, tc.constraint_name, kcu.ordinal_position""", (table,))
    cons = {}
    for name, col in cur.fetchall():
        cons.setdefault(name, []).append(col)
    for cols in cons.values():
        if "ticker" in cols:
            return [c for c in cols if c != "ticker"]
    return None


def _variants(t):
    """A symbol as stored in different tables: with and without .NS."""
    t = t.upper()
    return [(t, None)] if not t.endswith(".NS") else [(t, ".NS"), (t[:-3], "")]


def _columns(cur, table):
    cur.execute("""SELECT column_name FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = %s
                   ORDER BY ordinal_position""", (table,))
    return [r[0] for r in cur.fetchall()]


def merge(cur, old, new):
    """companies is handled around the others: the statement tables point at
    it with ON DELETE CASCADE, so the new symbol's company row must exist
    before rows move, and the old one may only go once they have moved."""
    print(f"\nmerge {old} -> {new}")
    o_co, n_co = old.upper(), new.upper()
    cur.execute("SELECT 1 FROM companies WHERE ticker = %s", (n_co,))
    new_exists = cur.fetchone() is not None
    cur.execute("SELECT 1 FROM companies WHERE ticker = %s", (o_co,))
    old_exists = cur.fetchone() is not None
    if old_exists and not new_exists:
        cols = [c for c in _columns(cur, "companies") if c != "ticker"]
        cur.execute(f"INSERT INTO companies (ticker, {', '.join(cols)}) "
                    f"SELECT %s, {', '.join(cols)} FROM companies WHERE ticker = %s", (n_co, o_co))
        print(f"  {'companies':28} {o_co}: copied to {n_co}")
    for table in _ticker_tables(cur):
        if table == "companies":
            continue
        keys = _key_columns(cur, table)
        for (o, suffix), (n, _) in zip(_variants(old), _variants(new)):
            cur.execute(f"SELECT count(*) FROM {table} WHERE ticker = %s", (o,))
            total = cur.fetchone()[0]
            if not total:
                continue
            if keys is not None:
                cond = " AND ".join(f"n.{k} IS NOT DISTINCT FROM o.{k}" for k in keys) or "TRUE"
                cur.execute(f"""UPDATE {table} o SET ticker = %s WHERE o.ticker = %s
                                AND NOT EXISTS (SELECT 1 FROM {table} n
                                                WHERE n.ticker = %s AND {cond})""", (n, o, n))
            else:
                cur.execute(f"""UPDATE {table} SET ticker = %s WHERE ticker = %s""", (n, o))
            moved = cur.rowcount
            cur.execute(f"DELETE FROM {table} WHERE ticker = %s", (o,))
            dropped = cur.rowcount
            print(f"  {table:28} {o}: {moved} row(s) moved"
                  + (f", {dropped} dropped ({n} already had them)" if dropped else ""))
    if old_exists:
        cur.execute("DELETE FROM companies WHERE ticker = %s", (o_co,))
        print(f"  {'companies':28} {o_co}: removed ({n_co} kept)")


def _column_types(cur, table):
    """[(column, exact type)] of a table, in order."""
    cur.execute("""SELECT a.attname, format_type(a.atttypid, a.atttypmod)
                   FROM pg_attribute a
                   WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0
                     AND NOT a.attisdropped ORDER BY a.attnum""", (f"public.{table}",))
    return cur.fetchall()


def _ensure_archive(cur, table):
    """The archive copy, with every column the live table has TODAY. The copy
    is made once; columns the pipeline adds later (equity_method_investments,
    31 Dec 2026) are added to it here, otherwise archiving fails on them
    (JBCHEPHARM, 1 Jan 2027)."""
    cur.execute(f"""CREATE TABLE IF NOT EXISTS archived_{table}
                    (LIKE {table} INCLUDING DEFAULTS)""")
    cur.execute(f"""ALTER TABLE archived_{table}
                    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ DEFAULT NOW()""")
    have = {c for c, _ in _column_types(cur, f"archived_{table}")}
    for col, typ in _column_types(cur, table):
        if col not in have:
            cur.execute(f'ALTER TABLE archived_{table} ADD COLUMN "{col}" {typ}')
            print(f"  archived_{table}: column {col} ({typ}) added")


def _table_exists(cur, table):
    cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
    return cur.fetchone()[0] is not None


def archive(cur, tickers):
    print(f"\narchive {', '.join(tickers)}")
    for t in tickers:
        for table in ARCHIVE_TABLES:
            if not _table_exists(cur, table):
                continue
            _ensure_archive(cur, table)
            cur.execute(f"SELECT count(*) FROM {table} WHERE ticker = %s", (t,))
            if not cur.fetchone()[0]:
                continue
            cols = ", ".join(_columns(cur, table))
            cur.execute(f"INSERT INTO archived_{table} ({cols}) SELECT {cols} FROM {table} "
                        f"WHERE ticker = %s", (t,))
            n = cur.rowcount
            cur.execute(f"DELETE FROM {table} WHERE ticker = %s", (t,))
            print(f"  {t:8} {table:24} {n} row(s) archived")


def restore(cur, tickers):
    print(f"\nrestore {', '.join(tickers)}")
    for t in tickers:
        for table in reversed(ARCHIVE_TABLES):            # companies first
            if not (_table_exists(cur, table) and _table_exists(cur, f"archived_{table}")):
                continue
            _ensure_archive(cur, table)        # rows archived before a column was added
            cols = ", ".join(_columns(cur, table))
            cur.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM archived_{table} "
                        f"WHERE ticker = %s ON CONFLICT DO NOTHING", (t,))
            n = cur.rowcount
            cur.execute(f"DELETE FROM archived_{table} WHERE ticker = %s", (t,))
            if n:
                print(f"  {t:8} {table:24} {n} row(s) restored")


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    args = [a for a in args if a != "--dry-run"]
    with _conn() as conn:
        with conn.cursor() as cur:
            if not args:
                for old, new in DEFAULT_MERGES:
                    merge(cur, old, new)
                archive(cur, DEFAULT_ARCHIVE)
            elif args[0] == "merge" and len(args) == 3:
                merge(cur, args[1], args[2])
            elif args[0] == "archive" and len(args) > 1:
                archive(cur, args[1:])
            elif args[0] == "restore" and len(args) > 1:
                restore(cur, args[1:])
            else:
                raise SystemExit(__doc__)
        if dry:
            conn.rollback()
            print("\nDry run: everything above was rolled back, nothing changed.")
        else:
            conn.commit()
            print("\nDone.")


if __name__ == "__main__":
    main()
