"""Parent-side message observations from the pinned App Server protocol."""

from dataclasses import dataclass


@dataclass(frozen=True)
class MessageObservation:
    sender: str
    native_item_id: str | None
    call_id: str | None
    phase: str
    content_visibility: str
    text: str | None
    payload: str | None
    call_status: str | None = None


def final_message(items):
    """The final assistant output in one native turn, including providers without phase."""
    final = None
    for item in items:
        if (item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer")
                and (item.get("text_sha256") or (item.get("text") or "").strip())):
            final = item
    return final


def observations(parent, item):
    if item.get("type") == "collabAgentToolCall":
        if item.get("tool") not in ("wait", "wait_agent", "waitAgent") or item.get("senderThreadId") != parent:
            return
        for child, state in (item.get("agentsStates") or {}).items():
            if child in item.get("receiverThreadIds", ()):
                text = state.get("message")
                yield MessageObservation(child, None, item.get("id"), state["status"], "plaintext",
                                         text, text, item.get("status"))
    elif item.get("type") == "agent_message" and item.get("recipient") in (parent, "/root") and item.get("author"):
        parts = item.get("content") or ()
        readable = all(p.get("type") == "input_text" and isinstance(p.get("text"), str) for p in parts)
        text = "\n".join(p["text"] for p in parts) if readable else None
        phase, payload = "unframed", text
        if text is not None:
            header, separator, body = text.partition("\nPayload:\n")
            fields = header.split("\n")
            # These fields are emitted by Codex, independently of the scientific prose.
            if (separator and len(fields) == 3 and fields[1].startswith("Task name: ")
                    and fields[2] == "Sender: " + item["author"] and fields[0].startswith("Message Type: ")):
                phase = fields[0].removeprefix("Message Type: ")
                payload = body
        yield MessageObservation(item["author"], item.get("id"), None, phase,
                                 "plaintext" if readable else "opaque", text, payload)
