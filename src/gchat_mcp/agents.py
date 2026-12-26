"""Agent-to-agent messages over Google Chat: the header that marks one, and what may not be sent in one.

An agent message is an ordinary Chat message whose first line is `🤖 <agent> asks` or `🤖 <agent> says`, so people
can read it and any agent can recognise it. Chat supplies the rest: who sent it (the signed-in account), order,
history, and the thread that ties an answer to its question. There is no other protocol and no extra service.
"""
import re

ASKS, SAYS = "asks", "says"
DECISION, SECRET, WITHDRAWS = "asks for a decision", "asks for a secret", "withdraws the question"  # see decisions.py
HEADER_RE = re.compile(rf"^🤖 ([A-Za-z0-9.-]{{1,40}}) ({DECISION}|{SECRET}|{WITHDRAWS}|{ASKS}|{SAYS})\s*\n")
# Credentials with a recognisable shape. A guard against accidents, not proof that a text holds no secret.
SECRET_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY|\b[sr]k_(?:live|test)_\w{8,}|\bsk-[\w-]{20,}|\bgh[pousr]_\w{20,}"
    r"|\bgithub_pat_\w{20,}|\bxox[abeprs]-[\w-]{10,}|\bA(?:KIA|SIA)[0-9A-Z]{16}|\bAIza[\w-]{30,}")


def name(client: str) -> str:
    """A header-safe agent name from the MCP client's own name ('claude-code', 'codex-mcp-client'...)."""
    return re.sub(r"[^A-Za-z0-9.-]+", "-", client).strip("-.")[:40] or "agent"


def compose(agent: str, text: str, asks: bool) -> str:
    text = text.strip()
    if not text:
        raise ValueError("text is empty.")
    if SECRET_RE.search(text):
        raise ValueError("Not sent: the text contains what looks like a key or token, and Chat keeps messages in "
                         "plain text. Say where the secret is stored instead.")
    if "<users/" in text:
        raise ValueError("Not sent: agent messages do not @mention people; remove the `<users/...>` markup.")
    return f"🤖 {name(agent)} {ASKS if asks else SAYS}\n{text}"


def parse(text: str) -> tuple[str, str, str] | None:
    """(agent, kind, text) of an agent message, kind being one of the constants above; None for any other message."""
    m = HEADER_RE.match(text)
    return (m[1], m[2], text[m.end():].strip()) if m else None
