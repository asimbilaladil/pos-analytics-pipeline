#!/usr/bin/env python3
"""Manage which app users may see which bank accounts in AI Chat.

  bank_chat_grants.py --list
  bank_chat_grants.py --grant  (--user-id N | --user EMAIL) (--account NNNN | --entity "LEGAL ENTITY") --by NAME [--note TEXT]
  bank_chat_grants.py --revoke (--user-id N | --user EMAIL) (--account NNNN | --entity "LEGAL ENTITY") --by NAME

Deny by default: a user with no active grant sees no bank data. Grants are per
account (last four digits; preferred) or per legal entity. An entity grant
covers only the accounts that exist when it is granted, unless
--include-future-accounts is given. Revoking keeps the row (audit).
--list prints user ids, not emails.
Runs as the table owner (DB_* from the environment); prints masked accounts only.
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg2


def connect():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ["DB_PASS"], application_name="bank_chat_grants")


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
    ap.add_argument("--user", help="email")
    ap.add_argument("--user-id", type=int)
    t = ap.add_mutually_exclusive_group()
    t.add_argument("--account")
    t.add_argument("--entity")
    ap.add_argument("--include-future-accounts", action="store_true",
                    help="entity grant also covers accounts imported later (default: no)")
    ap.add_argument("--by")
    ap.add_argument("--note")
    a = ap.parse_args(argv)
    conn = connect()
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
    if not (a.user or a.user_id) or not (a.account or a.entity) or not a.by:
        ap.error("--user/--user-id, --account/--entity and --by are required")
    uid = _user_id(cur, a.user, a.user_id)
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
