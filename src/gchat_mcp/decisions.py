"""Decisions: one question an agent needs a person to settle, however and wherever that person answers it.

One request, many surfaces: the agent client's own prompt, the terminal inbox (`tui`), a one-off local page (`page`)
or a Google Chat thread. All of them read and end the same record here, and the first answer wins.

Stored as files under ~/.config/gchat-mcp/decisions (0700, files 0600): `<id>.json` is the request and never changes;
`<id>.end.json` is how it ended, created once by an atomic link, so two surfaces cannot both answer. No daemon and no
lock. This module imports nothing heavy at load (Google code only when a colleague is involved), which is what keeps
the inbox and the page small.
"""
import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import agents, secretfile

try:
    import fcntl
except ImportError:  # pragma: no cover (Windows)
    fcntl = None

OPEN, ANSWERED, DECLINED, EXPIRED, CANCELLED = "open", "answered", "declined", "expired", "cancelled"
KEEP_SECONDS = 7 * 86400  # requests are forgotten this long after they expire
DAYS, SPACES, PER_SPACE = 3, 60, 200  # how far the Chat scan looks
ID_RE = re.compile(r"^d-[0-9a-f]{12}$")


@dataclass
class Decision:
    id: str  # d-... for one asked here; the Chat message name for one a colleague's agent asked me
    kind: str  # choice | text | secret
    question: str  # one line; the variable name for a secret
    options: list[str] = field(default_factory=list)
    recommended: str = ""
    context: str = ""
    asked_by: str = ""
    asked_to: str = ""  # blank: my own user
    created: float = 0
    expires: float = 0
    save_to: str = ""  # secret, asked here: the .env file
    key: str = ""  # secret, across Chat: the public key to seal it for
    space: str = ""
    thread: str = ""
    message: str = ""
    # how it ended
    status: str = OPEN
    choice: str = ""  # one of `options`, or blank when the person wrote their own answer in `note`
    note: str = ""
    by: str = ""
    via: str = ""  # prompt | terminal | page | chat | agent
    at: float = 0

    @property
    def incoming(self) -> bool:
        return not self.id.startswith("d-")


# --- text from other people and agents
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean(text: str) -> str:
    """Without terminal control codes and direction overrides, so a question cannot redraw the screen around it."""
    return CONTROL_RE.sub("", text.replace("\r\n", "\n"))


def one_line(text: str) -> str:
    return " ".join(clean(text).split())


# --- store
def root() -> Path:
    env = os.environ.get("GCHAT_MCP_DECISIONS_DIR")
    return Path(env).expanduser() if env else Path.home() / ".config" / "gchat-mcp" / "decisions"


def _write(path: Path, data: dict | str, once: bool = False) -> bool:
    """Write a 0600 file atomically; with `once`, False when it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))
        if not once:
            os.replace(tmp, path)
            return True
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def new(question: str, options: list[str] | None = None, recommended: str = "", context: str = "", asked_by: str = "",
        asked_to: str = "", minutes: int = 1440, secret: bool = False, save_to: str = "") -> Decision:
    """A checked request, not stored yet. ValueError says what to change."""
    question, options = one_line(question), [one_line(o) for o in options or []]
    if not question or len(question) > 300:
        raise ValueError("question: one line, 1 to 300 characters; put the background in context.")
    if options and not 2 <= len(options) <= 9:
        raise ValueError("options: give 2 to 9, or none for a written answer.")
    if len({o.casefold() for o in options}) != len(options) or any(not 0 < len(o) <= 120 for o in options):
        raise ValueError("options: each must be different and 1 to 120 characters.")
    if recommended and one_line(recommended) not in options:
        raise ValueError("recommended: must be exactly one of the options.")
    if len(context) > 8000:
        raise ValueError("context: at most 8000 characters.")
    if secret:
        if not secretfile.NAME_RE.match(question):
            raise ValueError(f"name: must be an environment variable name, got {question!r}.")
        save_to = str(secretfile.target(save_to))
    now = time.time()
    return Decision(id=f"d-{secrets.token_hex(6)}", kind="secret" if secret else "choice" if options else "text",
                    question=question, options=options, recommended=one_line(recommended), context=clean(context).strip(),
                    asked_by=agents.name(asked_by), asked_to=asked_to, created=now, save_to=save_to,
                    expires=now + 60 * max(1, min(minutes, 7 * 1440)))


def save(d: Decision, private_key: str = "") -> Decision:
    prune()
    if private_key:
        _write(root() / f"{d.id}.key", private_key)
    _write(root() / f"{d.id}.json", asdict(d))
    return d


def get(id_: str) -> Decision:
    if not ID_RE.match(id_):
        raise ValueError(f"Not a decision id: {id_!r}")
    try:
        d = Decision(**json.loads((root() / f"{id_}.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise ValueError(f"No decision {id_} here (forgotten after a week, or asked on another machine).") from None
    try:
        for k, v in json.loads((root() / f"{id_}.end.json").read_text(encoding="utf-8")).items():
            setattr(d, k, v)
    except FileNotFoundError:
        if time.time() >= d.expires:
            d.status = EXPIRED
    return d


def all_() -> list[Decision]:
    """Every decision asked from this machine, newest first."""
    out = []
    for p in root().glob("d-*.json"):
        if ID_RE.match(p.stem):
            with contextlib.suppress(ValueError, TypeError):  # a half-deleted or foreign file is not a decision
                out.append(get(p.stem))
    return sorted(out, key=lambda d: d.created, reverse=True)


def stamp() -> int:
    """Changes whenever a request or an answer is written: one stat, so a screen can poll it for free."""
    try:
        return root().stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def told(d: Decision) -> bool:
    """Record that an agent has heard how this ended (a tool returned it, or a watcher printed it). True for the
    first to say so, which is how each ending is printed once, whatever number of watchers run."""
    return _write(root() / f"{d.id}.told", "", once=True)


def untold(settle: float = 2.0) -> tuple[list[Decision], bool]:
    """Requests that ended and that no agent has heard about, oldest first, now marked as told; and whether one ended
    less than `settle` seconds ago and was left for the tool that may be waiting for it."""
    ended = [d for d in reversed(all_()) if d.status != OPEN and not (root() / f"{d.id}.told").exists()]
    fresh = [d for d in ended if time.time() - (d.at or d.expires) < settle]
    return [d for d in ended if d not in fresh and told(d)], bool(fresh)


def prune() -> None:
    for d in all_():
        if time.time() > d.expires + KEEP_SECONDS:
            for ext in (".json", ".end.json", ".key", ".told"):
                (root() / f"{d.id}{ext}").unlink(missing_ok=True)


def end(d: Decision, status: str, choice: str = "", note: str = "", by: str = "you", via: str = "") -> Decision:
    """Record how it ended; the first end wins. ValueError when it is not open any more."""
    now = get(d.id)
    if now.status == OPEN and _write(root() / f"{d.id}.end.json", {
            "status": status, "choice": choice, "note": clean(note).strip(), "by": by, "via": via, "at": time.time()},
            once=True):
        (root() / f"{d.id}.key").unlink(missing_ok=True)
        return get(d.id)
    raise ValueError(f"This request is already {get(d.id).status}.")


def answer(d: Decision, via: str, choice: str = "", note: str = "", declined: bool = False, secret: str = "") -> str:
    """A person's answer from one of our surfaces, to whoever asked. Returns what happened, for the screen."""
    note = clean(note).strip()
    if choice and choice not in d.options:
        raise ValueError(f"Not one of the options: {choice!r}")
    if d.kind == "secret" and not declined:
        if not secret.strip():
            raise ValueError("Type the value first.")
    elif not declined and not choice and not note:
        raise ValueError("Pick an option or write an answer.")
    if d.incoming:
        return _answer_chat(d, choice, note, declined, secret)
    if d.asked_to:
        raise ValueError(f"This one is waiting for {d.asked_to}.")
    if declined:
        end(d, DECLINED, note=note, via=via)
        return "Declined."
    if d.kind == "secret":
        if get(d.id).status != OPEN:
            raise ValueError(f"This request is already {get(d.id).status}.")
        warning = secretfile.write(d.save_to, d.question, secret)
        end(d, ANSWERED, note=f"Saved to {d.save_to}. {warning}".strip(), via=via)
        return f"Saved {d.question} to {d.save_to}. {warning}".strip()
    end(d, ANSWERED, choice, note, via=via)
    return f"Answered: {choice or one_line(note)}"


# --- the same thing as Chat text: readable by people, exact for programs
DECISION, SECRET, WITHDRAWS = agents.DECISION, agents.SECRET, agents.WITHDRAWS
OPTION_RE = re.compile(r"^\[(\d)\] (.+?)( \(recommended\))?$")
KEY_RE = re.compile(r"^key:([0-9a-f]{64})$", re.M)
SECRET_HOW = "Answer with `gchat-mcp inbox`: it is encrypted on your machine for the agent that asked. Never paste it here."
YES, TEXT, NO, SEALED = "✅ Decision: ", "✅ Answer", "🚫 Declined", "🔒 "


def ask_text(d: Decision) -> str:
    parts = [d.question, d.context]
    if d.kind == "secret":
        parts.append(f"{SECRET_HOW}\nkey:{d.key}")
    parts.append("\n".join(f"[{i}] {o}{' (recommended)' if o == d.recommended else ''}"
                           for i, o in enumerate(d.options, 1)))
    body = agents.compose(d.asked_by, "\n\n".join(p for p in parts if p), True)
    return body.replace(f" {agents.ASKS}\n", f" {SECRET if d.kind == 'secret' else DECISION}\n", 1)


def parse_ask(kind: str, text: str) -> dict:
    """The fields of a Decision from an agent's message. Anything unexpected stays visible as text."""
    lines, options, rec = clean(text).strip().split("\n"), [], ""
    out = {"kind": "text"}
    if kind == SECRET:
        if (m := KEY_RE.search(text)) and secretfile.NAME_RE.match(lines[0].strip()):
            out = {"kind": "secret", "key": m[1]}
            lines = [x for x in lines if not KEY_RE.match(x) and x.strip() != SECRET_HOW]
    elif kind == DECISION:
        while len(lines) > 1 and (m := OPTION_RE.match(lines[-1].strip())):
            options.insert(0, m[2])
            rec = m[2] if m[3] else rec
            lines.pop()
        if len(options) > 1:
            out = {"kind": "choice", "options": options, "recommended": rec}
    return {**out, "question": one_line(lines[0]), "context": "\n".join(lines[1:]).strip()}


def answer_text(d: Decision, choice: str, note: str, declined: bool, secret: str) -> str:
    if agents.SECRET_RE.search(note):
        raise ValueError("Not sent: the text contains what looks like a key or token, and Chat keeps it in plain text.")
    if declined:
        return f"{NO}\n{note}".strip()
    if d.kind == "secret":
        return f"{SEALED}{d.question} (encrypted)\n{secretfile.seal(d.key, d.question, secret.strip(chr(13) + chr(10)))}"
    return f"{YES}[{d.options.index(choice) + 1}] {choice}\n{note}".strip() if choice else f"{TEXT}\n{note}"


def read_answer(d: Decision, text: str) -> dict | None:
    """How a reply in the thread settles the request: from our own surfaces, an agent, or typed by hand ("1",
    "Postgres"). None when it settles nothing ("let me check")."""
    text, via = clean(text).strip(), "chat"
    if msg := agents.parse(text + "\n"):
        if msg[1] != agents.SAYS:
            return None
        text, via = msg[2], "agent"
    first, _, rest = text.partition("\n")
    first, rest = first.strip(), rest.strip()
    if first == NO:
        return {"status": DECLINED, "note": rest, "via": via}
    if d.kind == "secret":
        return {"sealed": rest} if first == f"{SEALED}{d.question} (encrypted)" and via == "chat" else None
    if d.kind == "text":
        return {"status": ANSWERED, "note": rest if first == TEXT else text, "via": via} if text else None
    if first == TEXT:
        return {"status": ANSWERED, "note": rest, "via": via}
    pick = first.removeprefix(YES)
    m = re.match(r"^\[?(\d)[\].)]?(?: (.+))?$", pick)
    for i, o in enumerate(d.options, 1):
        if pick.casefold() == o.casefold() or (m and int(m[1]) == i and (not m[2] or m[2].casefold() == o.casefold())):
            return {"status": ANSWERED, "choice": o, "note": rest, "via": via}
    return None


# --- Google Chat (imported late: it is most of the start-up time)
def _text(m: dict) -> str:
    return m.get("formattedText") or m.get("text", "")


def post(space: str, text: str, thread: str = "") -> dict:
    from . import chat
    params, body = {"requestId": secrets.token_hex(16)}, {"text": text}
    if thread:
        params["messageReplyOption"], body["thread"] = "REPLY_MESSAGE_OR_FAIL", {"name": thread}
    return chat.post(f"{space}/messages", "messages.create", params, body)


def send(d: Decision, space: str) -> Decision:
    """Ask a colleague: post the request, then remember it here."""
    private = ""
    if d.kind == "secret":
        private, d.key = secretfile.new_key()
    from . import chat
    d.space, d.message = space, post(space, ask_text(d))["name"]
    d.thread = chat.get(d.message, "messages.get").get("thread", {}).get("name", "")
    return save(d, private)


def refresh(d: Decision) -> list[str]:
    """Look for a colleague's answer to a request sent from here and record it. Returns their other replies."""
    from . import chat, targets
    if d.status != OPEN or not d.space:
        return []
    me, others = chat.me_id(), []
    for m in reversed(chat.messages(d.space, "", d.thread, 100)[0]):  # oldest first
        if m["name"] == d.message or targets.sender_is_me(m, me):
            continue
        a = read_answer(d, _text(m))
        if a and "sealed" in a:
            try:
                value = secretfile.unseal((root() / f"{d.id}.key").read_text(), d.question, a["sealed"])
            except (ValueError, FileNotFoundError):
                continue  # not for this request, or already settled by another process
            warning = secretfile.write(d.save_to, d.question, value)
            a = {"status": ANSWERED, "note": f"Saved to {d.save_to}. {warning}".strip(), "via": "chat"}
        if a:
            with contextlib.suppress(ValueError):  # another process recorded it first
                end(d, by=chat.who(m.get("sender", {})), **a)
            return others
        others.append("(a reply; open Chat to read it)" if d.kind == "secret" else clean(_text(m)).strip())
    return others


def cancel(d: Decision) -> None:
    if (status := get(d.id).status) != OPEN:
        raise ValueError(f"This request is already {status}.")
    if d.space:  # first, so a failure here leaves it open and can be tried again
        post(d.space, f"🤖 {d.asked_by} {WITHDRAWS}\nNo answer needed any more.", d.thread)
    end(d, CANCELLED)


def _incoming(space: dict, m: dict, kind: str, agent: str, text: str) -> Decision:
    from . import chat, fmt
    at = fmt.parse_ts(m["createTime"]).timestamp()
    return Decision(id=m["name"], asked_by=f"{one_line(chat.who(m.get('sender', {})))} · {agent}", created=at,
                    expires=at + 7 * 86400, space=space["name"], thread=m.get("thread", {}).get("name", ""),
                    message=m["name"], **parse_ask(kind, text))


def _open_in(space: dict, msgs: list[dict], me: str) -> list[Decision]:
    """The requests in these messages (newest first) that still wait for me."""
    from . import targets
    waiting: dict[str, tuple[str, Decision]] = {}  # thread -> (sender, request)
    for m in reversed(msgs):
        thread, text = m.get("thread", {}).get("name", ""), _text(m)
        msg, held = agents.parse(text), waiting.get(thread)
        if targets.sender_is_me(m, me):
            if held and (held[1].kind == "text" or read_answer(held[1], text)):
                del waiting[thread]
        elif msg and msg[1] in (agents.ASKS, DECISION, SECRET):
            waiting[thread] = (m["sender"]["name"], _incoming(space, m, msg[1], msg[0], msg[2]))
        elif msg and msg[1] == WITHDRAWS and held and held[0] == m["sender"]["name"]:
            del waiting[thread]
    return [d for _, d in waiting.values()]


class Incoming:
    """Requests colleagues' agents sent me. Re-reads only conversations that moved since the last look."""

    def __init__(self):
        self.seen: dict[str, tuple[str, list[Decision]]] = {}

    def scan(self) -> list[Decision]:
        from . import chat, fmt, state
        since = fmt.rfc3339(datetime.now(timezone.utc) - timedelta(days=DAYS))
        me = chat.me_id()
        with state.store().transact(me) as st:
            settings = st["settings"]
        out = []
        for s in [s for s in chat.spaces()[0] if s.get("lastActiveTime", since) >= since][:SPACES]:
            if state.space_pref(settings, s["name"]) == "mute":
                continue
            active = s.get("lastActiveTime", "")
            if self.seen.get(s["name"], (None,))[0] != active:
                self.seen[s["name"]] = (active, _open_in(s, chat.messages(s["name"], since, cap=PER_SPACE)[0], me))
            out += self.seen[s["name"]][1]
        return sorted(out, key=lambda d: d.created, reverse=True)

    def forget(self, d: Decision) -> None:
        self.seen.pop(d.space, None)


def load_incoming(message: str) -> tuple[Decision, list[dict]]:
    """One request from Chat, checked to be still open, and its whole thread (oldest first) for the page."""
    from . import chat, targets
    m = chat.get(targets.message_ref(message), "messages.get")
    space = {"name": "/".join(message.split("/")[:2])}
    msgs = chat.messages(space["name"], "", m.get("thread", {}).get("name", ""), 50)[0]
    for d in _open_in(space, msgs, chat.me_id()):
        if d.id == message:
            return d, msgs[::-1]
    raise ValueError("This request is already settled.")


def _answer_chat(d: Decision, choice: str, note: str, declined: bool, secret: str) -> str:
    text = answer_text(d, choice, note, declined, secret)
    load_incoming(d.id)  # still open? it may have been answered from the phone meanwhile
    post(d.space, text, d.thread)
    return f"Sent to {d.asked_by}."


# --- which surfaces can show a request right now
@contextlib.contextmanager
def inbox_open():
    """Held by the terminal inbox while it runs, so nothing else pops up."""
    root().mkdir(parents=True, exist_ok=True)
    fd = os.open(root() / "inbox.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def inbox_is_open() -> bool:
    try:
        fd = os.open(root() / "inbox.lock", os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


RUNDLL = "/mnt/c/Windows/System32/rundll32.exe"


def browser_command() -> list[str]:
    """How to open a URL in a browser the user can see; [] when there is none (SSH, headless, switched off)."""
    if os.environ.get("GCHAT_MCP_PAGE", "").lower() == "off" or os.environ.get("SSH_CONNECTION"):
        return []
    if sys.platform == "darwin":
        return ["open"]
    if secretfile.is_wsl() and os.path.exists(RUNDLL):
        return [RUNDLL, "url.dll,FileProtocolHandler"]
    if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
        return ["xdg-open"]
    return []


def open_page(d: Decision) -> bool:
    """Start the one-off page for this request in its own small process, unless one is already open."""
    if not browser_command():
        return False
    subprocess.Popen([sys.executable, "-m", "gchat_mcp.cli", "page", d.id], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True
