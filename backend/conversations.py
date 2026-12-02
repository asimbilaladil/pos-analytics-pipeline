"""Conversation persistence. Every read and write is scoped to the owning user.

Ownership is enforced in SQL (WHERE user_id = %s) rather than by filtering
afterwards, so a guessed conversation id returns nothing instead of another
user's transcript.
"""

from __future__ import annotations

import json

from .db import query

MAX_IMPORT_MESSAGES = 500
MAX_MESSAGE_CHARS = 100_000


def list_for_user(user_id, limit=100):
    return query(
        "SELECT id, title, model, updated_at FROM chat_conversations "
        "WHERE user_id = %s ORDER BY updated_at DESC LIMIT %s",
        (user_id, limit),
    )


def create(user_id, title, model=None) -> int:
    row = query(
        "INSERT INTO chat_conversations (user_id, title, model) "
        "VALUES (%s,%s,%s) RETURNING id",
        (user_id, (title or "New chat")[:120], model), fetch="one", commit=True,
    )
    return row["id"]


def owned(conversation_id, user_id):
    return query(
        "SELECT id, title, model FROM chat_conversations "
        "WHERE id = %s AND user_id = %s",
        (conversation_id, user_id), fetch="one",
    )


def messages(conversation_id, user_id, with_model: bool = False):
    """Messages for a conversation the user owns; None if they do not.

    with_model adds, for an assistant message, the model of the job that wrote
    it (chat_jobs.assistant_message_id). Display only: history sent to a model
    is always plain role/content, whichever provider wrote it.
    """
    if not owned(conversation_id, user_id):
        return None
    if with_model:
        rows = query(
            # One job writes one assistant message; conversation_id keeps the
            # join on chat_jobs_conversation_idx.
            "SELECT m.role, m.content, j.model FROM chat_messages m "
            "LEFT JOIN chat_jobs j ON j.assistant_message_id = m.id "
            "  AND j.conversation_id = m.conversation_id "
            "WHERE m.conversation_id = %s ORDER BY m.created_at, m.id",
            (conversation_id,),
        )
        return [{"role": r["role"], "content": r["content"], "model": r["model"]}
                for r in rows]
    # created_at goes to the chat engine, which dates each earlier turn
    # (chat_sql.annotate_history) and strips it before the provider call.
    rows = query(
        "SELECT role, content, created_at FROM chat_messages WHERE conversation_id = %s "
        "ORDER BY created_at, id",
        (conversation_id,),
    )
    return [{"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
            for r in rows]


def add_message(conversation_id, role, content):
    query("INSERT INTO chat_messages (conversation_id, role, content) VALUES (%s,%s,%s)",
          (conversation_id, role, content[:MAX_MESSAGE_CHARS]), fetch=None, commit=True)


def add_message_returning_id(conversation_id, role, content) -> int:
    """add_message, but hands back the row id.

    Chat jobs reference the user and assistant messages they produced, so a
    client reattaching after a dropped connection can be pointed at the exact
    persisted answer instead of guessing the latest row.
    """
    row = query(
        "INSERT INTO chat_messages (conversation_id, role, content) "
        "VALUES (%s,%s,%s) RETURNING id",
        (conversation_id, role, content[:MAX_MESSAGE_CHARS]),
        fetch="one", commit=True)
    return int(row["id"])


def touch(conversation_id, title=None):
    if title is not None:
        query("UPDATE chat_conversations SET updated_at = NOW(), title = %s WHERE id = %s",
              (title[:120], conversation_id), fetch=None, commit=True)
    else:
        query("UPDATE chat_conversations SET updated_at = NOW() WHERE id = %s",
              (conversation_id,), fetch=None, commit=True)


def set_model(conversation_id, model):
    query("UPDATE chat_conversations SET model = %s WHERE id = %s",
          (model, conversation_id), fetch=None, commit=True)


def delete(conversation_id, user_id) -> bool:
    """Delete a conversation the user owns, preserving the audit trail.

    chat_query_log.conversation_id is a NO ACTION foreign key, so deleting a
    conversation that has ever been asked a question fails outright. Cascading
    would be the wrong fix: "every question is logged" is a promise the app
    makes to its users, and the log must outlive the transcript. So the log
    rows are DETACHED (conversation_id -> NULL) and keep their question, SQL,
    timing and user; only the link to the deleted thread goes.

    chat_messages cascades, which is correct -- those ARE the transcript.
    """
    if not owned(conversation_id, user_id):
        return False
    query("UPDATE chat_query_log SET conversation_id = NULL WHERE conversation_id = %s",
          (conversation_id,), fetch=None, commit=True)
    query("DELETE FROM chat_conversations WHERE id = %s AND user_id = %s",
          (conversation_id, user_id), fetch=None, commit=True)
    return True


def export_payload(conversation_id, user_id):
    convo = query(
        "SELECT id, title, model, created_at FROM chat_conversations "
        "WHERE id = %s AND user_id = %s",
        (conversation_id, user_id), fetch="one",
    )
    if not convo:
        return None
    msgs = messages(conversation_id, user_id) or []
    return {
        "title": convo["title"],
        "model": convo["model"],
        "created_at": convo["created_at"].isoformat() if convo["created_at"] else None,
        "messages": msgs,
    }


def import_payload(user_id, title, msgs, model=None) -> int:
    """Create a conversation from an uploaded transcript.

    Validated rather than trusted: unknown roles, oversized files and non-string
    content are rejected before anything is written.
    """
    if not isinstance(msgs, list) or not msgs:
        raise ValueError("No messages found in that file.")
    if len(msgs) > MAX_IMPORT_MESSAGES:
        raise ValueError(f"Too many messages (limit {MAX_IMPORT_MESSAGES}).")
    clean = []
    for m in msgs:
        if not isinstance(m, dict):
            raise ValueError("Each message must be an object.")
        role, content = m.get("role"), m.get("content")
        if role not in ("user", "assistant"):
            raise ValueError("Each message needs role 'user' or 'assistant'.")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Each message needs non-empty text content.")
        clean.append((role, content[:MAX_MESSAGE_CHARS]))
    cid = create(user_id, title or "Imported conversation", model)
    for role, content in clean:
        add_message(cid, role, content)
    touch(cid)
    return cid


# ── super-admin read-only views ─────────────────────────────────────────────
# These deliberately bypass the per-user scoping above. They are only ever
# called behind the admin_user dependency in api.py.
def admin_users():
    return query(
        "SELECT u.id, u.email, u.full_name, u.role, u.is_active, u.last_login_at, "
        "       COUNT(c.id) AS conversation_count, MAX(c.updated_at) AS last_chat_at "
        "FROM app_users u LEFT JOIN chat_conversations c ON c.user_id = u.id "
        "GROUP BY u.id ORDER BY MAX(c.updated_at) DESC NULLS LAST, u.email",
    )


def admin_conversation(conversation_id):
    convo = query(
        "SELECT id, title, model, user_id FROM chat_conversations WHERE id = %s",
        (conversation_id,), fetch="one",
    )
    if not convo:
        return None
    return convo, messages(conversation_id, convo["user_id"], with_model=True) or []


def has_bank_data(conversation_id) -> bool:
    """True once any turn of this conversation ran a Bank Intelligence tool."""
    import bank_chat
    try:
        row = query(bank_chat.BANK_CONVERSATION_SQL, {"c": conversation_id}, fetch="one")
    except Exception:
        return True                      # fail closed: treat as bank-bearing
    return bool(row and next(iter(row.values())))


def mark_bank_data(conversation_id) -> None:
    """Durably flag a conversation as bank-bearing. Raises if it cannot."""
    import bank_chat
    row = query(bank_chat.MARK_BANK_CONVERSATION_SQL, (conversation_id,), fetch="one", commit=True)
    if not row:
        raise RuntimeError("conversation not found")


BANK_WITHHELD = ("[Answer withheld: this conversation contains Bank Intelligence data, "
                 "which is visible only to the user who asked.]")


def auto_title(first_prompt: str) -> str:
    t = " ".join((first_prompt or "").split())
    return (t[:57] + "…") if len(t) > 58 else (t or "New chat")


def log_query(user_id, question, steps, answer, error, duration_ms,
              conversation_id=None, model=None):
    """Mirror of the Streamlit app's audit log -- every question stays logged."""
    last_sql = steps[-1]["sql"] if steps else None
    row_count = steps[-1]["row_count"] if steps else None
    try:
        query(
            "INSERT INTO chat_query_log (user_id, question, generated_sql, row_count, "
            "error, duration_ms, model, steps, conversation_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (user_id, question, last_sql, row_count, error, duration_ms, model,
             json.dumps(steps or []), conversation_id),
            fetch=None, commit=True,
        )
    except Exception:
        # Logging must never take down an answer the user already received.
        pass
