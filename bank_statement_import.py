#!/usr/bin/env python3
"""Frost Bank statement importer (phase 1): scan, dry-run, controlled import, report.

  --scan      parse + validate every PDF under --source. No database, no key.
  --dry-run   --scan plus READ-ONLY database lookups (known accounts, duplicates):
              prints what --import would do. Writes nothing.
  --import    write VERIFIED statements to the bank_* tables (migration 69).
              Refuses a non-test database unless --production-authorized is given.
  --report    read-only summary of what the database already holds.
  --account NNNN        only statements whose account ends in these 4 digits
  --statement PATH|SHA  only this file (path under --source, or sha256 prefix >= 8)
  --register-accounts   --import may create bank_accounts rows for new accounts;
                        without it a new account is UNKNOWN_ACCOUNT (not imported)

Database: DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASS from the environment
(this tool never reads a .env file). Account fingerprint key: the file named by
BANK_IMPORT_KEY_FILE (default /etc/laynes/bank-import.key), root-owned, mode 0600,
at least 32 bytes. Required by --dry-run and --import.

Source PDFs are opened read-only; they are never moved, renamed or modified.
Output never contains a full account number, a transaction description or an
exception message: masked account (xxxxx1234), codes, counts and totals only.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
import stat
import sys
from collections import Counter, defaultdict
from decimal import Decimal

import bank_statement_parser as P

DEFAULT_SOURCE = "/root/bankstatement"
DEFAULT_KEY_FILE = "/etc/laynes/bank-import.key"
LOCK_KEY = 0x62616E6B  # 'bank' -- pg advisory lock serialising imports


class ImportRefused(Exception):
    """A precondition failed. The message is safe to print (no data)."""


# ---------------------------------------------------------------------------
# Files and key
# ---------------------------------------------------------------------------
def discover(source: str) -> list[str]:
    out = []
    for root, dirs, files in os.walk(source, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".pdf"):
                out.append(os.path.join(root, name))
    return out


def load_key(path: str) -> tuple[bytes, str]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise ImportRefused(f"fingerprint key file not found: {path}") from None
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
        raise ImportRefused("fingerprint key file must be a regular file with mode 0600")
    with open(path, "rb") as f:
        key = f.read().strip()
    if len(key) < 32:
        raise ImportRefused("fingerprint key must be at least 32 bytes")
    return key, hashlib.sha256(b"bank-import-key|" + key).hexdigest()[:12]


def select(paths, source, statement=None):
    if not statement:
        return paths
    if len(statement) >= 8 and all(c in "0123456789abcdef" for c in statement.lower()):
        return [p for p in paths if P.file_sha256(p).startswith(statement.lower())]
    want = os.path.realpath(os.path.join(source, statement))
    return [p for p in paths if os.path.realpath(p) == want]


def parse_all(paths, source, account=None):
    out = []
    for p in paths:
        st = P.parse_pdf(p)
        if account and st.account_suffix != account:
            continue
        st.relpath = os.path.relpath(p, source)
        st.size = os.path.getsize(p)
        out.append(st)
    return out


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def connect():
    import psycopg2
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ["DB_PASS"],
                            application_name="bank_statement_import")


def is_test_database() -> bool:
    return os.environ.get("DB_NAME", "").endswith("_test") and \
        str(os.environ.get("DB_PORT", "5432")) != "5432"


def _accounts(cur):
    cur.execute("""SELECT id, account_fingerprint, legal_entity, dba_names, product, active
                     FROM bank_accounts WHERE bank_name = %s""", (P.BANK_NAME,))
    return {r[1]: {"id": r[0], "legal_entity": r[2], "dba_names": list(r[3]),
                   "product": r[4], "active": r[5]} for r in cur.fetchall()}


def _existing(cur):
    cur.execute("""SELECT file_sha256, id, bank_account_id, statement_issued_date,
                          validation_status, period_start, period_end FROM bank_statements""")
    by_sha, by_period, periods = {}, {}, defaultdict(list)
    for sha, sid, acct, issued, status, ps, pe in cur.fetchall():
        by_sha[sha] = (sid, status)
        by_period[(acct, issued)] = (sid, sha, status)
        if ps and pe:
            periods[acct].append((ps, pe, sha))
    return by_sha, by_period, periods


@dataclasses.dataclass
class Plan:
    st: P.ParsedStatement
    outcome: str                  # IMPORT | UPGRADE | DUPLICATE_FILE | DUPLICATE_PERIOD |
                                  # REVIEW_REQUIRED | UNKNOWN_ACCOUNT | ERROR
    fingerprint: str | None = None
    account_id: int | None = None
    register: bool = False
    codes: list = dataclasses.field(default_factory=list)
    existing_id: int | None = None


def plan(statements, cur, key, register_accounts):
    """Decide each file's outcome. Pure reads; also used by --dry-run."""
    accounts = _accounts(cur)
    by_sha, by_period, periods = _existing(cur)
    seen_sha, seen_period = set(), {}
    plans = []
    for st in statements:
        fp = st.account_fingerprint(key)
        p = Plan(st, "IMPORT", fp)
        p.codes = sorted({i.code for i in st.issues} |
                         {f"CHECK_FAILED:{k}" for k, v in st.checks.items() if not v})
        prior = by_sha.get(st.file_sha256)
        if st.file_sha256 in seen_sha or (prior and prior[1] == "VERIFIED"):
            p.outcome = "DUPLICATE_FILE"
            plans.append(p)
            continue
        seen_sha.add(st.file_sha256)
        if fp is None:
            p.outcome = "REVIEW_REQUIRED"          # cannot even tell whose statement it is
            plans.append(p)
            continue
        acct = accounts.get(fp)
        if acct is None:
            if not register_accounts:
                p.outcome = "UNKNOWN_ACCOUNT"
                plans.append(p)
                continue
            if st.status != "VERIFIED":
                # an account is only ever registered from a VERIFIED statement
                p.outcome = "REVIEW_REQUIRED"
                plans.append(p)
                continue
            p.register = True
            accounts[fp] = acct = {"id": None, "legal_entity": st.legal_entity,
                                   "dba_names": st.dba_names, "product": st.product,
                                   "active": True}
        else:
            if acct["id"] is None:
                p.register = True                # registered earlier in this batch
            p.account_id = acct["id"]
            if (acct["legal_entity"], list(acct["dba_names"])) != (st.legal_entity, st.dba_names):
                p.codes.append("ACCOUNT_ENTITY_MISMATCH")
            if acct["product"] and st.product and acct["product"] != st.product:
                p.codes.append("ACCOUNT_PRODUCT_MISMATCH")
            if not acct["active"]:
                p.codes.append("ACCOUNT_INACTIVE")
        key_period = (fp, st.statement_issued)
        other = by_period.get((acct["id"], st.statement_issued)) if acct["id"] else None
        if key_period in seen_period or (other and other[1] != st.file_sha256):
            p.outcome = "DUPLICATE_PERIOD"       # same account+statement date, different file
            p.codes.append("DUPLICATE_PERIOD")
            plans.append(p)
            continue
        seen_period[key_period] = st.file_sha256
        if st.period_start and st.period_end and acct["id"]:
            for ps, pe, sha in periods.get(acct["id"], []):
                if sha != st.file_sha256 and ps <= st.period_end and st.period_start <= pe:
                    p.codes.append("PERIOD_OVERLAP")
        if prior:                                    # stored earlier as REVIEW_REQUIRED
            p.existing_id = prior[0]
        if st.status != "VERIFIED" or any(c in p.codes for c in (
                "ACCOUNT_ENTITY_MISMATCH", "ACCOUNT_PRODUCT_MISMATCH", "ACCOUNT_INACTIVE",
                "PERIOD_OVERLAP")):
            p.outcome = "REVIEW_REQUIRED"
        elif prior:
            p.outcome = "UPGRADE"
        plans.append(p)
    return plans


def _verified(p: Plan) -> bool:
    return p.outcome in ("IMPORT", "UPGRADE")


def write_statement(cur, p: Plan, run_id: int, key_id: str):
    st = p.st
    if p.account_id is None:
        cur.execute("SELECT id FROM bank_accounts WHERE bank_name = %s AND account_fingerprint = %s",
                    (st.bank_name, p.fingerprint))
        row = cur.fetchone()
        p.account_id = row[0] if row else None
    if p.account_id is None:
        if not p.register:
            raise RuntimeError("account not registered")
        cur.execute("""INSERT INTO bank_accounts (bank_name, account_fingerprint, fingerprint_key_id,
                           account_suffix, product, legal_entity, dba_names, currency,
                           registered_by_run_id)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (st.bank_name, p.fingerprint, key_id, st.account_suffix, st.product,
                     st.legal_entity, st.dba_names, st.currency, run_id))
        p.account_id = cur.fetchone()[0]
    status = "VERIFIED" if _verified(p) else "REVIEW_REQUIRED"
    issues = sorted(set(p.codes))
    vals = dict(
        bank_account_id=p.account_id, import_run_id=run_id,
        statement_issued_date=st.statement_issued, period_start=st.period_start,
        period_end=st.period_end, opening_balance=st.opening_balance,
        closing_balance=st.closing_balance, total_credits=st.total_credits,
        total_debits=st.total_debits,
        fees_total=st.fees_total if status == "VERIFIED" else None,
        credit_item_count=st.credit_count, debit_item_count=st.debit_count,
        transaction_count=len(st.transactions) if status == "VERIFIED" else 0,
        post_cutoff_item_count=st.post_cutoff_items, page_count=st.page_count,
        currency=st.currency, source_filename=os.path.basename(st.source_path),
        source_relpath=st.relpath, file_sha256=st.file_sha256, file_size_bytes=st.size,
        parser_version=P.PARSER_VERSION, validation_status=status,
        validation_checks=json.dumps(st.checks, sort_keys=True),
        validation_issues=json.dumps(issues))
    if p.existing_id:
        sets = ", ".join(f"{k} = %({k})s" for k in vals)
        cur.execute(f"UPDATE bank_statements SET {sets}, updated_at = now() "
                    f"WHERE id = %(id)s AND validation_status = 'REVIEW_REQUIRED' RETURNING id",
                    dict(vals, id=p.existing_id))
        row = cur.fetchone()
        if row is None:
            raise RuntimeError("statement changed concurrently")
        sid = row[0]
    else:
        cols = ", ".join(vals)
        ph = ", ".join(f"%({k})s" for k in vals)
        cur.execute(f"INSERT INTO bank_statements ({cols}) VALUES ({ph}) RETURNING id", vals)
        sid = cur.fetchone()[0]
    if status != "VERIFIED":
        return sid, 0
    for t in st.transactions:
        cur.execute("""INSERT INTO bank_transactions (statement_id, bank_account_id, line_seq,
                           txn_date, section, direction, credit, debit, signed_amount, currency,
                           transaction_type, description, category, check_number,
                           counterparty_suffix, posted_after_cutoff, source_page)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (sid, p.account_id, t.seq, t.txn_date, t.section, t.direction, t.credit,
                     t.debit, t.signed_amount, st.currency, t.transaction_type, t.description,
                     t.category, t.check_number, t.counterparty_suffix,
                     t.txn_date > st.statement_issued, t.page))
        tid = cur.fetchone()[0]
        cur.execute("INSERT INTO bank_transaction_source_text (transaction_id, source_text) "
                    "VALUES (%s, %s)", (tid, t.source_text))
    # Post-write proof, inside the same transaction: what is stored adds up.
    cur.execute("""SELECT count(*), coalesce(sum(credit), 0), coalesce(sum(debit), 0)
                     FROM bank_transactions WHERE statement_id = %s""", (sid,))
    n, cr, db = cur.fetchone()
    if n != len(st.transactions) or cr != st.total_credits or db != st.total_debits:
        raise RuntimeError("stored totals do not match the statement")
    return sid, n


def _result(p: Plan, outcome=None, error=None):
    st = p.st
    r = {"file": st.relpath, "sha256": st.file_sha256, "outcome": outcome or p.outcome,
         "account": st.masked_account,
         "period_end": str(st.period_end) if st.period_end else None,
         "transactions": len(st.transactions), "codes": sorted(set(p.codes))}
    if error:
        r["error"] = error
    return r


def run_import(statements, conn, key, key_id, source, register_accounts,
               hook=None) -> dict:
    """Each statement commits on its own; a failure rolls back only that file."""
    cur = conn.cursor()
    cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
    if not cur.fetchone()[0]:
        conn.rollback()
        raise ImportRefused("another bank import is running")
    try:
        cur.execute("""UPDATE bank_import_runs SET status = 'INTERRUPTED', completed_at = now()
                        WHERE status = 'RUNNING'""")
        cur.execute("""INSERT INTO bank_import_runs (parser_version, source_root, file_count)
                       VALUES (%s, %s, %s) RETURNING id""",
                    (P.PARSER_VERSION, source, len(statements)))
        run_id = cur.fetchone()[0]
        conn.commit()

        plans = plan(statements, cur, key, register_accounts)
        conn.rollback()            # planning was read-only
        results, counts, txns = [], Counter(), 0
        for p in plans:
            if p.outcome in ("DUPLICATE_FILE", "DUPLICATE_PERIOD", "UNKNOWN_ACCOUNT") or \
                    (p.outcome == "REVIEW_REQUIRED" and p.account_id is None and not p.register):
                counts[p.outcome] += 1
                results.append(_result(p))
                continue
            try:
                if hook:
                    hook("before", p)
                sid, n = write_statement(cur, p, run_id, key_id)
                if hook:
                    hook("after_write", p)
                conn.commit()
                txns += n
                counts["IMPORTED" if _verified(p) else "REVIEW_REQUIRED"] += 1
                results.append(_result(p, "IMPORTED" if _verified(p) else "REVIEW_REQUIRED"))
            except Exception as e:  # noqa: BLE001 -- one file must not sink the batch
                conn.rollback()
                code = getattr(e, "pgcode", None) or type(e).__name__
                counts["ERROR"] += 1
                results.append(_result(p, "ERROR", error=code))
        status = "COMPLETE" if not counts["ERROR"] else (
            "PARTIAL" if counts["IMPORTED"] or counts["REVIEW_REQUIRED"] else "FAILED")
        cur.execute("""UPDATE bank_import_runs SET status = %s, completed_at = now(),
                           imported_count = %s, duplicate_count = %s,
                           review_required_count = %s, unknown_account_count = %s,
                           error_count = %s, transaction_count = %s, file_results = %s,
                           error_summary = %s
                        WHERE id = %s""",
                    (status, counts["IMPORTED"],
                     counts["DUPLICATE_FILE"] + counts["DUPLICATE_PERIOD"],
                     counts["REVIEW_REQUIRED"], counts["UNKNOWN_ACCOUNT"], counts["ERROR"],
                     txns, json.dumps(results),
                     json.dumps(dict(Counter(r.get("error") for r in results if r.get("error"))))
                     or None, run_id))
        conn.commit()
        return {"run_id": run_id, "status": status, "counts": dict(counts),
                "transactions": txns, "results": results}
    finally:
        try:
            conn.rollback()
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            conn.commit()
        except Exception:  # noqa: BLE001 -- connection may already be gone
            pass


# ---------------------------------------------------------------------------
# Reports (masked)
# ---------------------------------------------------------------------------
def scan_report(statements) -> dict:
    status = Counter(s.status for s in statements)
    accounts = defaultdict(list)
    for s in statements:
        accounts[s.account_suffix].append(s)
    shas = Counter(s.file_sha256 for s in statements)
    return {
        "pdfs": len(statements),
        "status": dict(status),
        "accounts": len([a for a in accounts if a]),
        "transactions": sum(len(s.transactions) for s in statements if s.status == "VERIFIED"),
        "duplicate_files": sum(v - 1 for v in shas.values() if v > 1),
        "periods": dict(Counter(f"{s.period_start}..{s.period_end}" for s in statements)),
        "issues": dict(Counter(i.code for s in statements for i in s.issues)),
        "failed_checks": dict(Counter(k for s in statements for k, v in s.checks.items()
                                      if not v)),
        "statements": [P.summary(s) | {"file": s.relpath} for s in statements],
    }


def db_report(cur, account=None) -> dict:
    q = """SELECT a.account_suffix, a.product, a.legal_entity, s.statement_issued_date,
                  s.period_start, s.period_end, s.validation_status, s.transaction_count,
                  s.opening_balance, s.closing_balance, s.reconciliation_status
             FROM bank_statements s JOIN bank_accounts a ON a.id = s.bank_account_id"""
    args = ()
    if account:
        q += " WHERE a.account_suffix = %s"
        args = (account,)
    cur.execute(q + " ORDER BY a.account_suffix, s.statement_issued_date", args)
    rows = cur.fetchall()
    by_acct = defaultdict(list)
    for r in rows:
        by_acct[r[0]].append(r)
    breaks = 0
    for rs in by_acct.values():
        ver = [r for r in rs if r[6] == "VERIFIED"]
        for a, b in zip(ver, ver[1:]):
            if a[9] != b[8]:
                breaks += 1
    cur.execute("SELECT id, status, started_at, imported_count, duplicate_count, "
                "review_required_count, error_count FROM bank_import_runs ORDER BY id DESC LIMIT 5")
    runs = [dict(zip(("id", "status", "started_at", "imported", "duplicates", "review", "errors"),
                     r)) for r in cur.fetchall()]
    return {"accounts": len(by_acct), "statement_count": len(rows),
            "status": dict(Counter(r[6] for r in rows)),
            "transactions": sum(r[7] for r in rows),
            "continuity_breaks": breaks, "recent_runs": runs,
            "rows": [{"account": f"xxxxx{r[0]}", "product": r[1], "entity": r[2],
                      "issued": r[3], "period": [r[4], r[5]], "status": r[6],
                      "transactions": r[7], "reconciliation": r[10]} for r in rows]}


def _default(o):
    if isinstance(o, (Decimal, dt.date, dt.datetime)):
        return str(o)
    raise TypeError(type(o).__name__)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scan", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--import", dest="do_import", action="store_true")
    mode.add_argument("--report", action="store_true")
    ap.add_argument("--source", default=DEFAULT_SOURCE)
    ap.add_argument("--account", help="last four digits")
    ap.add_argument("--statement", help="path under --source, or sha256 prefix (>= 8 hex)")
    ap.add_argument("--register-accounts", action="store_true")
    ap.add_argument("--production-authorized", action="store_true",
                    help="required for --import into a non-test database")
    ap.add_argument("--json", action="store_true", help="full JSON instead of the summary")
    a = ap.parse_args(argv)
    if a.account and not (len(a.account) == 4 and a.account.isdigit()):
        ap.error("--account takes the last four digits")
    try:
        if a.report:
            conn = connect()
            conn.set_session(readonly=True)
            out = db_report(conn.cursor(), a.account)
            conn.close()
        else:
            source = os.path.realpath(a.source)
            paths = select(discover(source), source, a.statement)
            statements = parse_all(paths, source, a.account)
            out = scan_report(statements)
            if a.dry_run or a.do_import:
                key, key_id = load_key(os.environ.get("BANK_IMPORT_KEY_FILE", DEFAULT_KEY_FILE))
                if a.do_import and not is_test_database() and not a.production_authorized:
                    raise ImportRefused("refusing to write a non-test database without "
                                        "--production-authorized")
                conn = connect()
                if a.dry_run:
                    conn.set_session(readonly=True)
                    plans = plan(statements, conn.cursor(), key, a.register_accounts)
                    conn.rollback()
                    out["dry_run"] = {"would": dict(Counter(p.outcome for p in plans)),
                                      "files": [_result(p) for p in plans]}
                else:
                    out["import"] = run_import(statements, conn, key, key_id, source,
                                               a.register_accounts)
                conn.close()
    except ImportRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(out, default=_default, indent=1))
    else:
        brief = {k: v for k, v in out.items() if k not in ("statements", "rows")}
        if "dry_run" in brief:
            brief["dry_run"] = {"would": brief["dry_run"]["would"]}
        if "import" in brief:
            brief["import"] = {k: v for k, v in brief["import"].items() if k != "results"}
        print(json.dumps(brief, default=_default, indent=1))
    if "import" in out and out["import"]["status"] != "COMPLETE":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
