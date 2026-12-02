#!/usr/bin/env python3
"""Bank Intelligence chat retention: expire bank conversation content after N days.

  bank_chat_retention.py                     dry-run (default): counts only, changes nothing
  bank_chat_retention.py --apply --authorized
  bank_chat_retention.py --hold CONVERSATION_ID | --release CONVERSATION_ID

POLICY (migration 71, docs/BANK_INTELLIGENCE_CHAT.md "Retention"):
  * A conversation is bank-bearing once any of its turns ran a bank tool:
    chat_conversations.contains_bank_data, or a bank_tool step in chat_query_log.
  * Clock: each MESSAGE's own created_at. A message in a bank-bearing
    conversation is deleted once it is older than --days (default 90), however
    recently the conversation was used. Both user and assistant messages are
    expired (a question can quote bank figures too).
  * The chat_query_log rows and chat_jobs rows of those turns keep their
    metadata (user, time, model, duration) but lose all text: question, SQL,
    errors and tool arguments. The bank_tool names are kept so the
    conversation stays recognisable as bank-bearing.
  * A conversation whose first message has expired loses its title (titles are
    taken from the first question).
  * chat_conversations.legal_hold = true exempts a conversation entirely.
  * Never touches bank_* tables, statements, PDFs or accounting records.
  * One transaction; a run row with COUNTS ONLY goes to bank_chat_retention_runs.
Runs as the table owner (DB_* from the environment); prints counts only.
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg2

DEFAULT_DAYS = 90
EXPIRED = "[expired under the bank-conversation retention policy]"

BANK_CONVERSATIONS_SQL = """
    SELECT c.id, c.legal_hold
      FROM chat_conversations c
     WHERE c.contains_bank_data
        OR EXISTS (SELECT 1 FROM chat_query_log l WHERE l.conversation_id = c.id
                     AND jsonb_path_exists(l.steps, '$[*].bank_tool'))"""


def connect():
    if "DB_HOST" not in os.environ:
        # same contract as the other release jobs: read (never write) the
        # repository's .env for DB_* when not provided by the environment
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ["DB_PASS"],
                            application_name="bank_chat_retention")


def run(conn, days: int, apply: bool) -> dict:
    cur = conn.cursor()
    cur.execute("SET LOCAL lock_timeout = '5s'")
    cur.execute("SELECT now() - make_interval(days => %s)", (days,))
    cutoff = cur.fetchone()[0]
    cur.execute(BANK_CONVERSATIONS_SQL)
    rows = cur.fetchall()
    ids = [r[0] for r in rows if not r[1]]
    held = sum(1 for r in rows if r[1])
    out = dict(bank_conversations=len(rows), held_conversations=held, messages_expired=0,
               query_log_scrubbed=0, jobs_scrubbed=0, titles_scrubbed=0)
    if ids:
        # chat_jobs.*_message_id are ON DELETE SET NULL; scrub the job text too.
        cur.execute("""UPDATE chat_jobs SET question = %s, error_message = NULL
                        WHERE conversation_id = ANY(%s) AND created_at < %s
                          AND question IS DISTINCT FROM %s""", (EXPIRED, ids, cutoff, EXPIRED))
        out["jobs_scrubbed"] = cur.rowcount
        cur.execute("""UPDATE chat_query_log l
                          SET question = %s, generated_sql = NULL, error = NULL,
                              steps = (SELECT coalesce(jsonb_agg(jsonb_build_object(
                                                'bank_tool', s->>'bank_tool', 'expired', true))
                                                FILTER (WHERE s ? 'bank_tool'), '[]'::jsonb)
                                         FROM jsonb_array_elements(l.steps) s)
                        WHERE l.conversation_id = ANY(%s) AND l.asked_at < %s
                          AND l.question IS DISTINCT FROM %s""", (EXPIRED, ids, cutoff, EXPIRED))
        out["query_log_scrubbed"] = cur.rowcount
        cur.execute("""UPDATE chat_conversations c SET title = 'Expired bank conversation'
                        WHERE c.id = ANY(%s) AND c.created_at < %s
                          AND c.title IS DISTINCT FROM 'Expired bank conversation'""",
                    (ids, cutoff))
        out["titles_scrubbed"] = cur.rowcount
        cur.execute("DELETE FROM chat_messages WHERE conversation_id = ANY(%s) AND created_at < %s",
                    (ids, cutoff))
        out["messages_expired"] = cur.rowcount
    cur.execute("""INSERT INTO bank_chat_retention_runs (mode, retention_days, cutoff,
                       bank_conversations, held_conversations, messages_expired,
                       query_log_scrubbed, jobs_scrubbed, titles_scrubbed)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                ("apply" if apply else "dry-run", days, cutoff, out["bank_conversations"],
                 held, out["messages_expired"], out["query_log_scrubbed"],
                 out["jobs_scrubbed"], out["titles_scrubbed"]))
    if apply:
        conn.commit()         # content changes and the audit row together
    else:
        conn.rollback()       # a dry-run computes the counts and changes nothing (no audit row)
    out["mode"] = "apply" if apply else "dry-run"
    out["cutoff"] = cutoff.isoformat()
    return out


def set_hold(conn, cid: int, hold: bool) -> int:
    cur = conn.cursor()
    cur.execute("UPDATE chat_conversations SET legal_hold = %s WHERE id = %s", (hold, cid))
    n = cur.rowcount
    conn.commit()
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--authorized", action="store_true",
                    help="required with --apply: the retention policy has been approved")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--hold", type=int, metavar="CONVERSATION_ID")
    g.add_argument("--release", type=int, metavar="CONVERSATION_ID")
    a = ap.parse_args(argv)
    if a.days < 1:
        ap.error("--days must be >= 1")
    if a.apply and not a.authorized:
        print("REFUSED: --apply deletes chat content; pass --authorized once the policy is approved",
              file=sys.stderr)
        return 2
    conn = connect()
    try:
        if a.hold or a.release:
            n = set_hold(conn, a.hold or a.release, bool(a.hold))
            print(f"legal_hold {'set' if a.hold else 'released'}: {n}")
            return 0
        out = run(conn, a.days, a.apply)
        print(" ".join(f"{k}={v}" for k, v in out.items()))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
