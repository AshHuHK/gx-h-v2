"""Translate public thread identities at the process boundary, leaving tool payloads alone.

Existing GX rows retain their IDs. When two independent Codex homes allocate the same
ID, the second binding needs a distinct SQLite key. Codex always receives its own ID.
"""
from .pools import KIMI_POOL, OAUTH_POOL

def native_id(value):
    if isinstance(value, str):
        prefix, sep, tid = value.partition(":")
        if sep and prefix in (KIMI_POOL, OAUTH_POOL):
            return tid
    return value


def translate(fields, resolve, *, thread=False, data=None):
    """Visit typed protocol fields only. Messages, arguments and tool results are opaque."""
    if not isinstance(fields, dict):
        return fields
    mapped = fields.copy()
    for key in ("threadId", "senderThreadId", "parentThreadId", "sessionId", "agentThreadId",
                "forkedFromId", "parent_thread_id", "agent_thread_id"):
        if isinstance(fields.get(key), str):
            mapped[key] = resolve(fields[key])
    if thread and isinstance(fields.get("id"), str):
        mapped["id"] = resolve(fields["id"])
    if fields.get("type") == "agent_message":
        for key in ("author", "recipient"):
            value = fields.get(key)
            if isinstance(value, str) and not value.startswith("/"):
                mapped[key] = resolve(value)
    for key in ("receiverThreadIds", "receiver_thread_ids"):
        if isinstance(fields.get(key), list):
            mapped[key] = [resolve(t) for t in fields[key]]
    if isinstance(fields.get("agentsStates"), dict):
        mapped["agentsStates"] = {resolve(t): state for t, state in fields["agentsStates"].items()}
    for key in ("thread", "turn", "item", "goal", "source", "subAgent", "thread_spawn"):
        if isinstance(fields.get(key), dict):
            mapped[key] = translate(fields[key], resolve, thread=key == "thread")
    for key in ("items", "turns"):
        if isinstance(fields.get(key), list):
            mapped[key] = [translate(v, resolve) for v in fields[key]]
    if data and isinstance(fields.get("data"), list):
        mapped["data"] = [translate(v, resolve, thread=data == "thread/list") for v in fields["data"]]
    return mapped
