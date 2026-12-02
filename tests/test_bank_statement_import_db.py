#!/usr/bin/env python3
"""Bank statement importer against an ISOLATED database.

Refuses unless DB_NAME ends in _test on a non-5432 port. Builds its schema from
migrations/69_bank_statements.sql, generates INVENTED statements with
tests/bank_fixture_pdf.py into a private temp directory, and never reads .env.

  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> DB_PASS=... \\
  RO_ROLE=ro_t MONITOR_ROLE=monitor_t venv/bin/python tests/test_bank_statement_import_db.py
"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal as D

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]

if not (os.environ.get("DB_NAME", "").endswith("_test") and os.environ.get("DB_PORT") != "5432"):
    sys.exit("refusing: isolated *_test database on a non-5432 port required")

import psycopg2  # noqa: E402

import bank_fixture_pdf as F  # noqa: E402
import bank_statement_import as I  # noqa: E402
import bank_statement_parser as P  # noqa: E402

results = []


def check(name, ok):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)


def d(m, day, y=2026):
    return dt.date(y, m, day)


TABLES = ["bank_transaction_source_text", "bank_transactions", "bank_statements",
          "bank_accounts", "bank_import_runs"]
ACCTS = {"A": "141234567", "B": "149876543", "C": "501112223"}   # invented

conn = I.connect()
cur = conn.cursor()
cur.execute("DROP TABLE IF EXISTS " + ", ".join(TABLES) + " CASCADE")
conn.commit()
subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", os.environ["DB_HOST"],
                "-p", os.environ["DB_PORT"], "-U", os.environ["DB_USER"], "-d",
                os.environ["DB_NAME"], "-f", os.path.join(ROOT, "migrations",
                                                          "69_bank_statements.sql")],
               check=True, env=dict(os.environ, PGPASSWORD=os.environ["DB_PASS"]))
check("migration 69 applies cleanly", True)

TMP = tempfile.mkdtemp(prefix="bankimport-")
os.chmod(TMP, 0o700)
SRC = os.path.join(TMP, "statements")
KEYF = os.path.join(TMP, "bank-import.key")
with open(KEYF, "wb") as f:
    f.write(os.urandom(48).hex().encode())
os.chmod(KEYF, 0o600)
os.environ["BANK_IMPORT_KEY_FILE"] = KEYF
KEY, KEY_ID = I.load_key(KEYF)


def place(rel, **spec):
    path = os.path.join(SRC, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    F.write(path, **spec)
    return path


def month(acct_key, m, opening, **kw):
    issued = {8: d(8, 31), 9: d(9, 30), 10: d(10, 30)}[m]
    prev = {8: d(7, 31), 9: d(8, 31), 10: d(9, 30)}[m]
    other = ACCTS["B"][-4:] if acct_key == "A" else ACCTS["A"][-4:]
    spec = dict(account=ACCTS[acct_key], issued=issued, prev=prev, opening=opening,
                entity="EXAMPLE FOODS LLC", dba=(f"DBA STORE {acct_key} LLC",),
                deposits=[(d(m, 3), D("500.00"), "ELECTRONIC DEPOSIT", "CARD SETTLEMENT"),
                          (d(m, 10), D("250.00"), "FROST CONNECT TRANSFER",
                           f"FROM ACCOUNT xxxxx{other}")],
                debits=[(d(m, 3), D("500.00"), "ELECTRONIC DEBIT", "VENDOR PAY"),
                        (d(m, 10), D("250.00"), "FROST CONNECT TRANSFER",
                         f"TO ACCOUNT xxxxx{other}"),
                        (d(m, 19), D("15.00"), "ANALYSIS CHARGE", "")])
    spec.update(kw)
    return spec


def closing(spec):
    return spec["opening"] + sum(a for _, a, _, _ in spec["deposits"]) - \
        sum(a for _, a, _, _ in spec["debits"])


def import_(register=True, statement=None, account=None, hook=None, source=SRC):
    paths = I.select(I.discover(source), source, statement)
    sts = I.parse_all(paths, source, account)
    c = I.connect()
    try:
        return I.run_import(sts, c, KEY, KEY_ID, source, register, hook=hook)
    finally:
        c.close()


def q(sql, args=()):
    cur.execute(sql, args)
    r = cur.fetchall() if cur.description else None
    conn.commit()
    return r


def counts():
    return tuple(q(f"SELECT count(*) FROM {t}")[0][0] for t in TABLES[:4])


def run_main(*argv):
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = I.main(list(argv))
    return rc, buf.getvalue() + err.getvalue()


try:
    # Two accounts x three months, + a money-market account (October only)
    specs = {}
    bal = {"A": D("1000.00"), "B": D("2000.00")}
    for m, folder in ((8, "09"), (9, "10"), (10, "11")):
        for k in ("A", "B"):
            spec = month(k, m, bal[k])
            rel = f"{folder}/{'Reconciled/' if k == 'A' and m < 10 else ''}stmt_{k}_{m}.pdf"
            place(rel, **spec)
            specs[(k, m)] = spec
            bal[k] = closing(spec)
    mm = dict(account=ACCTS["C"], product="BUSINESS MONEY MARKET", dba=(), issued=d(10, 30),
              prev=d(9, 30), opening=D("-12.00"),
              deposits=[(d(10, 1), D("100.00"), "FROST CONNECT TRANSFER", "FROM ACCOUNT xxxxx4567"),
                        (d(10, 31), D("1.14"), "INTEREST PAID", "")],
              debits=[(d(10, 31), D("12.00"), "SERVICE CHARGE/FEE", "MONTHLY SERVICE CHARGE")])
    place("11/stmt_C_10.pdf", **mm)
    src_state = {p: (P.file_sha256(p), os.stat(p).st_mtime_ns) for p in I.discover(SRC)}

    # ---- dry-run: read-only ------------------------------------------------
    rc, out = run_main("--dry-run", "--source", SRC, "--json")
    dr = json.loads(out)["dry_run"]["would"]
    check("dry-run without --register-accounts: all 7 UNKNOWN_ACCOUNT", dr == {"UNKNOWN_ACCOUNT": 7})
    rc, out = run_main("--dry-run", "--source", SRC, "--register-accounts", "--json")
    check("dry-run with --register-accounts: would import 7", json.loads(out)["dry_run"]["would"]
          == {"IMPORT": 7})
    check("dry-run wrote nothing", counts() == (0, 0, 0, 0)
          and q("SELECT count(*) FROM bank_import_runs")[0][0] == 0)

    # ---- unknown account: not imported without explicit registration -------
    r = import_(register=False)
    check("import without registration: 7 UNKNOWN_ACCOUNT, nothing stored",
          r["counts"] == {"UNKNOWN_ACCOUNT": 7} and counts() == (0, 0, 0, 0)
          and r["status"] == "COMPLETE")

    # ---- multiple accounts, multiple months ---------------------------------
    r = import_()
    n_txn = sum(len(s["deposits"]) + len(s["debits"]) for s in specs.values()) + 3
    check("import: 7 statements, 3 accounts", r["counts"] == {"IMPORTED": 7}
          and counts()[2:] == (7, 3))
    check("import: every transaction stored once", counts()[1] == n_txn == r["transactions"]
          and q("SELECT count(*) FROM bank_transaction_source_text")[0][0] == n_txn)
    check("all statements VERIFIED, all NOT_RECONCILED",
          q("SELECT validation_status, reconciliation_status, count(*) FROM bank_statements "
            "GROUP BY 1, 2") == [("VERIFIED", "NOT_RECONCILED", 7)])
    check("stored transactions sum exactly to each statement's totals", q("""
        SELECT bool_and(s.total_credits = coalesce(t.cr, 0) AND s.total_debits = coalesce(t.db, 0)
                        AND s.opening_balance + s.total_credits - s.total_debits = s.closing_balance)
          FROM bank_statements s LEFT JOIN (SELECT statement_id, sum(credit) cr, sum(debit) db
                FROM bank_transactions GROUP BY 1) t ON t.statement_id = s.id""")[0][0])
    check("transactions linked to their statement's account", q("""
        SELECT count(*) FROM bank_transactions t JOIN bank_statements s ON s.id = t.statement_id
         WHERE t.bank_account_id <> s.bank_account_id""")[0][0] == 0)
    check("month-to-month continuity (closing = next opening) per account", q("""
        SELECT count(*) FROM (SELECT closing_balance, lead(opening_balance) OVER w nxt
                                FROM bank_statements WINDOW w AS (PARTITION BY bank_account_id
                                ORDER BY period_end)) x
         WHERE nxt IS NOT NULL AND nxt <> closing_balance""")[0][0] == 0)
    check("bank fees: fees_total = sum of BANK_FEE debits", q("""
        SELECT bool_and(s.fees_total = coalesce((SELECT sum(debit) FROM bank_transactions t
               WHERE t.statement_id = s.id AND t.category = 'BANK_FEE'), 0)) FROM bank_statements s
        """)[0][0])
    check("money market: negative opening stored, month-end items flagged after cut-off", q("""
        SELECT s.opening_balance, s.period_end, s.post_cutoff_item_count,
               (SELECT count(*) FROM bank_transactions t WHERE t.statement_id = s.id
                 AND t.posted_after_cutoff)
          FROM bank_statements s JOIN bank_accounts a ON a.id = s.bank_account_id
         WHERE a.product = 'BUSINESS MONEY MARKET'""") == [(D("-12.00"), d(10, 31), 2, 2)])
    check("signed amounts: credits positive, debits negative", q("""
        SELECT bool_and(CASE direction WHEN 'CREDIT' THEN signed_amount = credit
                                       ELSE signed_amount = -debit END) FROM bank_transactions""")[0][0])
    pairs = q("""
        SELECT count(*) FROM bank_transactions o
          JOIN bank_accounts ao ON ao.id = o.bank_account_id
          JOIN bank_transactions i ON i.direction = 'CREDIT' AND i.txn_date = o.txn_date
               AND i.credit = o.debit AND i.counterparty_suffix = ao.account_suffix
          JOIN bank_accounts ai ON ai.id = i.bank_account_id AND ai.account_suffix = o.counterparty_suffix
         WHERE o.direction = 'DEBIT' AND o.category = 'TRANSFER'""")[0][0]
    check("internal transfers pair up across accounts (TO A->B matches FROM A on B)", pairs == 6)

    # ---- no full account number anywhere -----------------------------------
    dump = json.dumps([q(f"SELECT row_to_json(x)::text FROM {t} x") for t in TABLES], default=str)
    check("no full account number stored in any bank table",
          not any(n in dump or n[2:] in dump for n in ACCTS.values()))
    check("accounts carry only last four + keyed fingerprint", q(
        "SELECT bool_and(account_suffix ~ '^[0-9]{4}$' AND account_fingerprint ~ '^[0-9a-f]{64}$') "
        "FROM bank_accounts")[0][0])

    # ---- repeated import is idempotent; duplicate PDFs never import twice ---
    before = counts()
    r = import_()
    check("repeat import: 7 DUPLICATE_FILE, no new rows", r["counts"] == {"DUPLICATE_FILE": 7}
          and counts() == before)
    shutil.copy(os.path.join(SRC, "10/stmt_B_9.pdf"), os.path.join(SRC, "10/copy_of_B_9.pdf"))
    r = import_()
    check("byte-identical copy under another name: DUPLICATE_FILE", r["counts"] ==
          {"DUPLICATE_FILE": 8} and counts() == before)
    place("dup/stmt_B_9_regenerated.pdf", **dict(specs[("B", 9)], rows_per_page=15))
    r = import_(statement="dup/stmt_B_9_regenerated.pdf")
    check("same account + statement date, different file: DUPLICATE_PERIOD, not imported",
          r["counts"] == {"DUPLICATE_PERIOD": 1} and counts() == before)
    os.remove(os.path.join(SRC, "dup/stmt_B_9_regenerated.pdf"))
    os.remove(os.path.join(SRC, "10/copy_of_B_9.pdf"))

    # ---- REVIEW_REQUIRED: stored without transactions, never VERIFIED ------
    nov = month("A", 10, closing(specs[("A", 10)]), issued=d(11, 30), prev=d(10, 30),
                deposits=[(d(11, 3), D("500.00"), "ELECTRONIC DEPOSIT", "CARD SETTLEMENT")],
                debits=[(d(11, 4), D("100.00"), "ELECTRONIC DEBIT", "VENDOR PAY")])
    place("12/bad_close_A_11.pdf", **dict(nov, override={"closing": closing(nov) + D("1.00")}))
    r = import_(statement="12/bad_close_A_11.pdf")
    st = q("""SELECT validation_status, transaction_count, validation_issues::text, fees_total
                FROM bank_statements WHERE source_relpath = '12/bad_close_A_11.pdf'""")
    check("incorrect closing balance: stored REVIEW_REQUIRED with 0 transactions",
          r["counts"] == {"REVIEW_REQUIRED": 1} and st and st[0][0] == "REVIEW_REQUIRED"
          and st[0][1] == 0 and "summary_balances" in st[0][2]
          and counts()[1] == before[1])
    place("12/missing_txn_A_11.pdf", **dict(nov, issued=d(11, 27), drop={("dep", 0)}))
    r = import_(statement="12/missing_txn_A_11.pdf")
    check("missing transaction: REVIEW_REQUIRED, nothing fabricated",
          r["counts"] == {"REVIEW_REQUIRED": 1} and counts()[1] == before[1])
    place("12/unknown_D.pdf", **dict(month("A", 8, D("5.00")), account="149990001",
                                     override={"closing": D("1.00")}))
    r = import_(statement="12/unknown_D.pdf")
    check("unverified statement never registers a new account",
          r["counts"] == {"REVIEW_REQUIRED": 1} and counts()[3] == 3)
    place("12/entity_B_11.pdf", **dict(month("B", 10, closing(specs[("B", 10)]),
                                             issued=d(11, 30), prev=d(10, 30),
                                             deposits=[], debits=[]),
                                       entity="SOMEONE ELSE LLC"))
    r = import_(statement="12/entity_B_11.pdf")
    check("account identity: different legal entity -> REVIEW_REQUIRED (ACCOUNT_ENTITY_MISMATCH)",
          r["counts"] == {"REVIEW_REQUIRED": 1}
          and "ACCOUNT_ENTITY_MISMATCH" in r["results"][0]["codes"])
    for f in ("bad_close_A_11", "missing_txn_A_11", "unknown_D", "entity_B_11"):
        os.remove(os.path.join(SRC, f"12/{f}.pdf"))
    q("DELETE FROM bank_statements WHERE validation_status = 'REVIEW_REQUIRED'")

    # ---- REVIEW_REQUIRED row upgraded when the same file later verifies ----
    place("12/good_A_11.pdf", **nov)
    real_validate = P.validate

    def failing_validate(st):
        real_validate(st)
        st.checks["daily_balances_replay"] = False
    P.validate = failing_validate
    r1 = import_(statement="12/good_A_11.pdf")
    P.validate = real_validate
    r2 = import_(statement="12/good_A_11.pdf")
    st = q("SELECT validation_status, transaction_count FROM bank_statements "
           "WHERE source_relpath = '12/good_A_11.pdf'")
    check("REVIEW_REQUIRED row upgraded in place once it verifies (no duplicate row)",
          r1["counts"] == {"REVIEW_REQUIRED": 1} and r2["counts"] == {"IMPORTED": 1}
          and st == [("VERIFIED", 2)])
    before = counts()

    # ---- partial batch failure, database rollback --------------------------
    for k, m in (("A", 12), ("B", 12)):
        prior = q("""SELECT closing_balance FROM bank_statements s JOIN bank_accounts a
                       ON a.id = s.bank_account_id WHERE a.account_suffix = %s
                      ORDER BY period_end DESC LIMIT 1""", (ACCTS[k][-4:],))[0][0]
        place(f"01/stmt_{k}_12.pdf", **month(k, 10, prior, issued=d(12, 31), prev=d(11, 30),
              deposits=[(d(12, 2), D("10.00"), "ELECTRONIC DEPOSIT", "X")],
              debits=[(d(12, 3), D("10.00"), "ELECTRONIC DEBIT", "Y")]))

    def boom_on_b(stage, p):
        if stage == "after_write" and p.st.account_suffix == ACCTS["B"][-4:]:
            raise RuntimeError("simulated failure after rows were written")
    r = import_(statement=None, hook=boom_on_b, source=os.path.join(SRC, "01"))
    check("partial batch failure: one ERROR, other file committed, run PARTIAL",
          r["counts"] == {"IMPORTED": 1, "ERROR": 1} and r["status"] == "PARTIAL")
    check("rollback: failed statement left no statement, transaction or source-text rows",
          counts()[2] == before[2] + 1 and counts()[1] == before[1] + 2
          and q("SELECT count(*) FROM bank_transaction_source_text")[0][0] == counts()[1])
    check("error recorded as a code only (no message text)",
          [x["error"] for x in r["results"] if x["outcome"] == "ERROR"] == ["RuntimeError"])
    r = import_(source=os.path.join(SRC, "01"))
    check("re-run after failure imports only the missing file",
          r["counts"] == {"IMPORTED": 1, "DUPLICATE_FILE": 1})
    before = counts()

    # ---- interrupted import ---------------------------------------------------
    for k in ("A", "B"):
        prior = q("""SELECT closing_balance FROM bank_statements s JOIN bank_accounts a
                       ON a.id = s.bank_account_id WHERE a.account_suffix = %s
                      ORDER BY period_end DESC LIMIT 1""", (ACCTS[k][-4:],))[0][0]
        place(f"02/stmt_{k}_1.pdf", **month(k, 10, prior, issued=d(1, 29, 2027),
              prev=d(12, 31), deposits=[(d(1, 5, 2027), D("7.00"), "ELECTRONIC DEPOSIT", "X")],
              debits=[]))
    seen = []

    def kill_second(stage, p):
        if stage == "before":
            seen.append(p)
            if len(seen) == 2:
                raise KeyboardInterrupt  # BaseException: the process dies mid-batch
    try:
        import_(hook=kill_second, source=os.path.join(SRC, "02"))
        check("interrupt propagates", False)
    except KeyboardInterrupt:
        check("interrupt propagates (not swallowed)", True)
    check("interrupted: first statement fully committed, second absent",
          counts()[2] == before[2] + 1 and counts()[1] == before[1] + 1)
    check("interrupted run left as RUNNING", q(
        "SELECT status FROM bank_import_runs ORDER BY id DESC LIMIT 1")[0][0] == "RUNNING")
    r = import_(source=os.path.join(SRC, "02"))
    check("next run marks it INTERRUPTED and finishes the batch exactly once",
          q("SELECT count(*) FROM bank_import_runs WHERE status = 'INTERRUPTED'")[0][0] == 1
          and r["counts"] == {"IMPORTED": 1, "DUPLICATE_FILE": 1}
          and counts()[2] == before[2] + 2 and counts()[1] == before[1] + 2)

    # ---- concurrency + production guard ------------------------------------
    holder = I.connect()
    hc = holder.cursor()
    hc.execute("SELECT pg_advisory_lock(%s)", (I.LOCK_KEY,))
    try:
        import_()
        check("concurrent import refused", False)
    except I.ImportRefused:
        check("concurrent import refused while another holds the lock", True)
    holder.close()
    saved = dict(os.environ)
    os.environ.update(DB_NAME="laynes", DB_PORT="5432", DB_HOST="/nonexistent")
    rc, out = run_main("--import", "--source", SRC, "--register-accounts")
    os.environ.clear()
    os.environ.update(saved)
    check("--import into a non-test database refused without --production-authorized",
          rc == 2 and "REFUSED" in out)

    # ---- database guards (constraints) -------------------------------------
    sid, acct = q("SELECT id, bank_account_id FROM bank_statements WHERE validation_status = "
                  "'VERIFIED' LIMIT 1")[0]
    other_acct = q("SELECT id FROM bank_accounts WHERE id <> %s LIMIT 1", (acct,))[0][0]

    def rejects(sql, args):
        try:
            cur.execute(sql, args)
            conn.rollback()
            return False
        except psycopg2.Error:
            conn.rollback()
            return True
    check("constraint: transaction cannot point at another account's statement", rejects(
        """INSERT INTO bank_transactions (statement_id, bank_account_id, line_seq, txn_date,
               section, direction, credit, signed_amount, transaction_type, description, source_page)
           VALUES (%s, %s, 999, '2026-08-01', 'DEPOSITS/CREDITS', 'CREDIT', 1, 1, 'X', 'X', 1)""",
        (sid, other_acct)))
    check("constraint: credit and debit cannot both be set", rejects(
        """INSERT INTO bank_transactions (statement_id, bank_account_id, line_seq, txn_date,
               section, direction, credit, debit, signed_amount, transaction_type, description,
               source_page)
           VALUES (%s, %s, 999, '2026-08-01', 'DEPOSITS/CREDITS', 'CREDIT', 1, 1, 1, 'X', 'X', 1)""",
        (sid, acct)))
    check("stored money columns are numeric(14,2), never float", q("""
        SELECT bool_and(data_type = 'numeric' AND numeric_scale = 2)
          FROM information_schema.columns
         WHERE table_name LIKE 'bank%%' AND column_name IN ('opening_balance', 'closing_balance',
               'total_credits', 'total_debits', 'fees_total', 'credit', 'debit',
               'signed_amount')""")[0][0])
    check("constraint: a VERIFIED statement must balance", rejects(
        """UPDATE bank_statements SET closing_balance = closing_balance + 0.01 WHERE id = %s""",
        (sid,)))

    # ---- access control -----------------------------------------------------
    for role in (os.environ.get("RO_ROLE", "ro_t"), os.environ.get("MONITOR_ROLE", "monitor_t")):
        priv = q("SELECT bool_or(has_table_privilege(%s, t, 'SELECT')) FROM unnest(%s::text[]) t",
                 (role, TABLES))[0][0]
        check(f"role {role} (AI chat / monitor stand-in) has no access to bank tables", not priv)
    check("PUBLIC has no privileges on bank tables", q("""
        SELECT count(*) FROM information_schema.role_table_grants
         WHERE grantee = 'PUBLIC' AND table_name LIKE 'bank%%'""")[0][0] == 0)

    # ---- report + logs ------------------------------------------------------
    rc, out = run_main("--report", "--json")
    rep = json.loads(out)
    check("--report: masked accounts, continuity intact", rc == 0 and rep["continuity_breaks"] == 0
          and all(r["account"].startswith("xxxxx") for r in rep["rows"]))
    rc2, out2 = run_main("--scan", "--source", SRC, "--json")
    rc3, out3 = run_main("--dry-run", "--source", SRC, "--json")
    check("no full account number in any CLI output (scan/dry-run/report)",
          not any(n in o or n[2:] in o for n in ACCTS.values() for o in (out, out2, out3)))
    rc, out = run_main("--scan", "--source", SRC, "--account", ACCTS["C"][-4:], "--json")
    check("--account filters by last four", json.loads(out)["pdfs"] == 1)
    sha = P.file_sha256(os.path.join(SRC, "11/stmt_C_10.pdf"))
    rc, out = run_main("--scan", "--source", SRC, "--statement", sha[:12], "--json")
    check("--statement selects one file by checksum prefix", json.loads(out)["pdfs"] == 1)

    # ---- source PDFs untouched ---------------------------------------------
    check("original PDFs unchanged and unmoved (checksum + mtime)", all(
        os.path.exists(p) and (P.file_sha256(p), os.stat(p).st_mtime_ns) == v
        for p, v in src_state.items()))
    check("ran against an isolated database only",
          os.environ["DB_NAME"].endswith("_test") and os.environ["DB_PORT"] != "5432")
finally:
    shutil.rmtree(TMP, ignore_errors=True)
    conn.close()

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed"
      + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
