#!/usr/bin/env python3
"""Manage which app users may see which bank accounts in AI Chat.

  bank_chat_grants.py --list
  bank_chat_grants.py --verify                    # what each active user can see, via the real bank role
  bank_chat_grants.py --verify --expect 1=30 --expect 2=30   # exit 1 unless EXACTLY these users have access
  bank_chat_grants.py --grant --user-id N --all-current-accounts --by NAME
  bank_chat_grants.py --grant  (--user-id N | --user EMAIL) (--account NNNN | --entity "LEGAL ENTITY") --by NAME [--note TEXT]
  bank_chat_grants.py --revoke (--user-id N | --user EMAIL) (--account NNNN | --entity "LEGAL ENTITY") --by NAME

Deny by default: a user with no active grant sees no bank data. Grants are per
account (last four digits; preferred) or per legal entity. An entity grant
covers only the accounts that exist when it is granted, unless
--include-future-accounts is given. Revoking keeps the row (audit).
--list prints user ids, not emails.
Runs as the table owner (DB_* from the environment); prints masked accounts only.

--list and --verify are READ-ONLY: they open a session the server itself keeps
read-only (default_transaction_read_only + a read-only session, asserted before
any query), so a health check can never change a grant. Only --grant and
--revoke write. Do not test revocation against production: the revoke path is
covered by tests/test_bank_chat.py on an isolated *_test database.
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg2


def connect(readonly=False):
    conn = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ["DB_PASS"], application_name="bank_chat_grants",
                            options="-c default_transaction_read_only=on" if readonly else None)
    if readonly:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            if cur.fetchone()[0] != "on":
                conn.close()
                raise SystemExit("refusing: could not open a read-only session")
    return conn


def _expectations(pairs):
    """--expect UID=N (repeatable) -> {uid: n}."""
    out = {}
    for p in pairs or ():
        uid, sep, n = p.partition("=")
        if not (sep and uid.isdigit() and n.isdigit()):
            raise SystemExit(f"--expect takes USER_ID=ACCOUNT_COUNT, got {p!r}")
        out[int(uid)] = int(n)
    return out


def _user_id(cur, email=None, user_id=None):
    if user_id is not None:
        cur.execute("SELECT id, is_active FROM app_users WHERE id = %s", (user_id,))
    else:
        cur.execute("SELECT id, is_active FROM app_users WHERE email = %s", (email,))
    row = cur.fetchone()
    if not row:
        raise SystemExit("no such user")
    return row[0]


def _target(cur, account, entity):
    if account:
        if not (len(account) == 4 and account.isdigit()):
            raise SystemExit("--account takes the last four digits")
        cur.execute("SELECT id FROM bank_accounts WHERE account_suffix = %s", (account,))
        rows = cur.fetchall()
        if len(rows) != 1:
            raise SystemExit("account suffix not found or not unique")
        return rows[0][0], None
    cur.execute("SELECT DISTINCT legal_entity FROM bank_accounts WHERE upper(legal_entity) = upper(%s)",
                (entity,))
    rows = cur.fetchall()
    if len(rows) != 1:
        raise SystemExit("legal entity not found")
    return None, rows[0][0]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    m = ap.add_mutually_exclusive_group(required=True)
    m.add_argument("--list", action="store_true")
    m.add_argument("--grant", action="store_true")
    m.add_argument("--revoke", action="store_true")
    m.add_argument("--verify", action="store_true")
    ap.add_argument("--user", help="email")
    ap.add_argument("--user-id", type=int)
    t = ap.add_mutually_exclusive_group()
    t.add_argument("--account")
    t.add_argument("--entity")
    t.add_argument("--all-current-accounts", action="store_true",
                   help="one explicit ACCOUNT grant per currently active account (no future accounts)")
    ap.add_argument("--include-future-accounts", action="store_true",
                    help="entity grant also covers accounts imported later (default: no)")
    ap.add_argument("--by")
    ap.add_argument("--note")
    ap.add_argument("--expect", action="append", metavar="USER_ID=N",
                    help="with --verify: user USER_ID must see exactly N accounts through N active "
                         "account grants, and every user not named must see 0 (exit 1 otherwise)")
    a = ap.parse_args(argv)
    if a.expect and not a.verify:
        ap.error("--expect is only valid with --verify")
    expect = _expectations(a.expect)
    conn = connect(readonly=a.list or a.verify)
    cur = conn.cursor()
    if a.list:
        cur.execute("""
            SELECT u.id, u.is_active, coalesce('xxxxx' || ba.account_suffix, g.legal_entity),
                   CASE WHEN g.legal_entity IS NOT NULL THEN
                        CASE WHEN g.include_future_accounts THEN 'entity+future' ELSE 'entity(existing)' END
                        ELSE 'account' END,
                   g.granted_by, g.granted_at::date, g.revoked_at::date
              FROM bank_chat_access g JOIN app_users u ON u.id = g.user_id
              LEFT JOIN bank_accounts ba ON ba.id = g.bank_account_id
             ORDER BY u.id, g.id""")
        for r in cur.fetchall():
            print(" | ".join("" if v is None else str(v) for v in r))
        return 0
    if a.verify:
        import bank_chat
        cur.execute("""SELECT u.id, u.role, u.is_active,
                              count(g.id) FILTER (WHERE g.revoked_at IS NULL AND g.bank_account_id IS NOT NULL),
                              count(g.id) FILTER (WHERE g.revoked_at IS NULL AND g.legal_entity IS NOT NULL)
                         FROM app_users u LEFT JOIN bank_chat_access g ON g.user_id = u.id
                        GROUP BY u.id, u.role, u.is_active ORDER BY u.id""")
        users = cur.fetchall()
        known = {r[0] for r in users}
        bad = [f"user {u} named in --expect does not exist" for u in expect if u not in known]
        for uid_, role, active, acct_grants, entity_grants in users:
            n = bank_chat._query("SELECT count(*) AS n FROM v_bank_accounts_llm", user_id=uid_)[0]["n"]
            print(f"user {uid_} | {role} | active={active} | visible bank accounts={n}"
                  + (f" | active grants: {acct_grants} account, {entity_grants} entity" if expect else ""))
            if expect:
                want = expect.get(uid_, 0)
                if n != want:
                    bad.append(f"user {uid_}: sees {n} accounts, expected {want}")
                if uid_ in expect and (acct_grants != want or entity_grants):
                    bad.append(f"user {uid_}: {acct_grants} active account grants and {entity_grants} "
                               f"entity grants, expected {want} account grants only")
        conn.rollback()
        if expect:
            for b in bad:
                print("MISMATCH " + b)
            print("VERIFY: " + ("PASS" if not bad else "FAIL"))
            return 0 if not bad else 1
        return 0
    if not (a.user or a.user_id) or not (a.account or a.entity or a.all_current_accounts) or not a.by:
        ap.error("--user/--user-id, --account/--entity/--all-current-accounts and --by are required")
    uid = _user_id(cur, a.user, a.user_id)
    if a.all_current_accounts:
        if a.include_future_accounts:
            ap.error("--all-current-accounts grants existing accounts only")
        cur.execute("SELECT id FROM bank_accounts WHERE active ORDER BY id")
        n = 0
        for (acct_id,) in cur.fetchall():
            if a.grant:
                cur.execute("""INSERT INTO bank_chat_access (user_id, bank_account_id, granted_by, note)
                               VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                            (uid, acct_id, a.by, a.note))
            else:
                cur.execute("""UPDATE bank_chat_access SET revoked_at = now()
                                WHERE user_id = %s AND bank_account_id = %s AND revoked_at IS NULL""",
                            (uid, acct_id))
            n += cur.rowcount
        conn.commit()
        print(f"{'granted' if a.grant else 'revoked'}: {n}")
        return 0
    acct, ent = _target(cur, a.account, a.entity)
    if a.grant:
        if a.include_future_accounts and not ent:
            ap.error("--include-future-accounts applies to --entity grants only")
        cur.execute("""INSERT INTO bank_chat_access (user_id, bank_account_id, legal_entity,
                           granted_by, note, include_future_accounts)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (uid, acct, ent, a.by, a.note, a.include_future_accounts))
    else:
        cur.execute("""UPDATE bank_chat_access SET revoked_at = now()
                        WHERE user_id = %s AND revoked_at IS NULL
                          AND bank_account_id IS NOT DISTINCT FROM %s
                          AND legal_entity IS NOT DISTINCT FROM %s""", (uid, acct, ent))
    n = cur.rowcount
    conn.commit()
    print(f"{'granted' if a.grant else 'revoked'}: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
