"""Decisions: one question an agent needs a person to settle, however and wherever that person answers it.

One request, many surfaces: the agent client's own prompt, the terminal inbox (`tui`), a one-off local page (`page`)
or a Google Chat thread. All of them read and end the same record here, and the first answer wins.

Stored as files under ~/.config/gchat-mcp/decisions (0700, files 0600): `<id>.json` is the request and never changes;
`<id>.end.json` is how it ended, created once by an atomic link, so two surfaces cannot both answer. A short lock per
request makes "write the secret" and "this is settled" one step, so a cancelled request never changes a file. No daemon. This module imports nothing heavy at load (Google code only when a colleague is involved), which is what keeps
the inbox and the page small.
"""
import contextlib
import json
import math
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

from . import agents, files, secretfile

OPEN, ANSWERED, DECLINED, EXPIRED, CANCELLED = "open", "answered", "declined", "expired", "cancelled"
KEEP_SECONDS = 7 * 86400  # requests are forgotten this long after they expire
DAYS, SPACES, PER_SPACE = 7, 60, 200  # how far the Chat scan looks; a request is open for at most 7 days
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

    @property
    def unsettled(self) -> bool:
        """Still to be looked up in Chat: open, or expired before anyone looked whether an answer came in time."""
        return self.status == OPEN or (self.status == EXPIRED and bool(self.space) and not self.at)


class Unclear(ValueError):
    """An answer in Chat could not be tied to this question any more. The request can still be withdrawn."""


class Gone(Unclear):
    """The conversation cannot be read any more."""


def is_dm(space: dict) -> bool:
    """A conversation with exactly one other person: only there is it clear who asks and who answers."""
    return space.get("spaceType") == "DIRECT_MESSAGE" and not space.get("singleUserBotDm")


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
            files.replace(tmp, path)
            return True
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        files.unlink(tmp)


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
    if any(o.casefold().endswith("(recommended)") for o in options):
        raise ValueError("options: leave out \"(recommended)\"; pass that option as `recommended`.")
    if recommended and one_line(recommended) not in options:
        raise ValueError("recommended: must be exactly one of the options.")
    if len(context) > 8000:
        raise ValueError("context: at most 8000 characters.")
    if secret:
        if not secretfile.NAME_RE.match(question):
            raise ValueError(f"name: must be an environment variable name, got {question!r}.")
        if KEY_RE.search(context):
            raise ValueError("reason: must not contain a `key:` line; the encryption key is added here.")
        save_to = str(secretfile.target(save_to))
        secretfile.check_old(Path(save_to), question)
    now = time.time()
    return Decision(id=f"d-{secrets.token_hex(6)}", kind="secret" if secret else "choice" if options else "text",
                    question=question, options=options, recommended=one_line(recommended), context=clean(context).strip(),
                    asked_by=agents.name(asked_by), asked_to=asked_to, created=now, save_to=save_to,
                    # a whole minute, as the Chat text says it, so both sides close at the same moment
                    expires=60 * math.ceil(now / 60 + max(1, min(minutes, 7 * 1440 - 1))))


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
        d = Decision(**json.loads(files.read_text(root() / f"{id_}.json")))
    except FileNotFoundError:
        raise ValueError(f"No decision {id_} here (forgotten after a week, or asked on another machine).") from None
    try:
        for k, v in json.loads(files.read_text(root() / f"{id_}.end.json")).items():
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
            with contextlib.suppress(ValueError, TypeError, OSError):  # a half-deleted, foreign or unreadable file
                out.append(get(p.stem))
    return sorted(out, key=lambda d: d.created, reverse=True)


def stamp() -> int:
    """Changes whenever a request or an answer is written: one stat, so a screen can poll it for free."""
    try:
        return root().stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def told(d: Decision, who: str = "tool") -> None:
    """Record that an agent has heard how this ended: a tool returned it, or a watcher printed it."""
    _write(root() / f"{d.id}.told", who, once=True)


def untold(seen: set[str], since: float, settle: float = 2.0) -> tuple[list[Decision], bool]:
    """For one watcher: requests that ended and that it should print, oldest first; and whether one ended less than
    `settle` seconds ago and was left for the tool that may be waiting for it. Every watcher running at the time
    prints it (each may belong to the session that asked); one started later does not repeat it. `seen`: the ids this
    watcher is done with, updated here. `since`: when it started."""
    out, fresh = [], False
    for d in reversed(all_()):
        if d.unsettled or d.id in seen:
            continue
        at = d.at or d.expires
        if time.time() - at < settle:
            fresh = True
            continue
        seen.add(d.id)
        try:
            heard = (root() / f"{d.id}.told").read_text()
        except FileNotFoundError:
            heard = ""
        if not heard or (heard == "watcher" and at >= since):
            told(d, "watcher")
            out.append(d)
    return out, fresh


def prune() -> None:
    for d in all_():
        if time.time() > d.expires + KEEP_SECONDS:
            _forget(d)


def _forget(d: Decision) -> None:
    for ext in (".json", ".end.json", ".key", ".told", ".lock"):
        with contextlib.suppress(PermissionError):  # Windows: open in another process; the next prune gets it
            (root() / f"{d.id}{ext}").unlink(missing_ok=True)


@contextlib.contextmanager
def _lock(name: str):
    fd = os.open(root() / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        files.lock(fd)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _settling(d: Decision, given: float | None = None):
    """Held while a request is being ended. ValueError when it is not open any more. `given`: when a colleague
    answered, so an answer that came in time still counts when it is read after the request expired."""
    with _lock(f"{d.id}.lock"):
        now = get(d.id)
        if now.status != OPEN and not (now.unsettled and given is not None and given <= now.expires):
            raise ValueError(f"This request is already {now.status}.")
        yield


def _end(d: Decision, status: str, choice: str = "", note: str = "", by: str = "you", via: str = "") -> Decision:
    if not _write(root() / f"{d.id}.end.json", {"status": status, "choice": choice, "note": clean(note).strip(),
                                                "by": by, "via": via, "at": time.time()}, once=True):
        raise ValueError(f"This request is already {get(d.id).status}.")
    (root() / f"{d.id}.key").unlink(missing_ok=True)
    return get(d.id)


def end(d: Decision, status: str, choice: str = "", note: str = "", by: str = "you", via: str = "",
        given: float | None = None) -> Decision:
    """Record how it ended; the first end wins. ValueError when it is not open any more."""
    with _settling(d, given):
        return _end(d, status, choice, note, by, via)


def _save_secret(d: Decision, value: str, given: float | None = None, **how) -> str:
    """Write the value to the file and end the request, or neither. Returns what was saved, for people."""
    with _settling(d, given), _lock("env.lock"):  # one file write at a time: two keys may go to the same file
        said = f"to {d.save_to}. {secretfile.write(d.save_to, d.question, value)}".strip()
        _end(d, ANSWERED, note=f"Saved {said}", **how)
    return f"Saved {d.question} {said}"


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
        return _save_secret(d, secret, via=via)
    end(d, ANSWERED, choice, note, via=via)
    return f"Answered: {choice or one_line(note)}"


# --- the same thing as Chat text: readable by people, exact for programs
DECISION, SECRET, WITHDRAWS = agents.DECISION, agents.SECRET, agents.WITHDRAWS
OPTION_RE = re.compile(r"^\[(\d)\] (.+?)( \(recommended\))?$")
KEY_RE = re.compile(r"^key:([0-9a-f]{64})$", re.M)
SECRET_HOW = ("Answer with `gchat-mcp inbox` (github.com/ajmalaksar25/gchat-mcp): it is encrypted on your machine for the "
              "agent that asked. Never paste it here.")
HOW = {"secret": SECRET_HOW, "choice": "Reply in this thread with a number.",
       "text": "Reply in this thread: your next message there is the answer."}
HOW_RE = re.compile(rf"^(?:{'|'.join(map(re.escape, HOW.values()))}) Open until (\d{{4}}-\d\d-\d\d \d\d:\d\d) UTC\.$")
YES, TEXT, NO, SEALED = "✅ Decision: ", "✅ Answer", "🚫 Declined", "🔒 "


def ask_text(d: Decision) -> str:
    parts = [d.question, d.context]
    how = f"{HOW[d.kind]} Open until {datetime.fromtimestamp(d.expires, timezone.utc):%Y-%m-%d %H:%M} UTC."
    parts.append("\n".join([how, *([f"key:{d.key}"] if d.kind == "secret" else []), *(
        f"[{i}] {o}{' (recommended)' if o == d.recommended else ''}" for i, o in enumerate(d.options, 1))]))
    body = agents.compose(d.asked_by, "\n\n".join(p for p in parts if p), True)
    return body.replace(f" {agents.ASKS}\n", f" {SECRET if d.kind == 'secret' else DECISION}\n", 1)


def parse_ask(kind: str, text: str) -> dict:
    """The fields of a Decision from an agent's message. Anything unexpected stays visible as text."""
    lines, options, rec = clean(text).strip().split("\n"), [], ""
    out = {"kind": "broken" if kind == SECRET else "text"}  # a damaged secret request must not become a question
    if kind == SECRET:
        keys = KEY_RE.findall(text)
        if len(keys) == 1 and secretfile.NAME_RE.match(lines[0].strip()):  # two keys: not ours, do not pick one
            out = {"kind": "secret", "key": keys[0]}
            lines = [x for x in lines if not KEY_RE.match(x)]
    elif kind == DECISION:
        while len(lines) > 1 and (m := OPTION_RE.match(lines[-1].strip())):
            options.insert(0, m[2])
            rec = m[2] if m[3] else rec
            lines.pop()
        if len(options) > 1:
            out = {"kind": "choice", "options": options, "recommended": rec}
    if len(lines) > 1 and (m := HOW_RE.match(lines[-1].strip())):
        with contextlib.suppress(ValueError):  # not a real date
            out["expires"] = datetime.strptime(m[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
            lines.pop()
    return {**out, "question": one_line(lines[0]), "context": "\n".join(lines[1:]).strip()}


def answer_text(d: Decision, choice: str, note: str, declined: bool, secret: str) -> str:
    if agents.SECRET_RE.search(note):
        raise ValueError("Not sent: the text contains what looks like a key or token, and Chat keeps it in plain text.")
    if declined:
        return f"{NO}\n{note}".strip()
    if d.kind == "secret":
        return f"{SEALED}{d.question} (encrypted)\n{secretfile.seal(d.key, d.question, secretfile.checked(secret))}"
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
    if pick != first and (m := re.match(r"^\[(\d)\] (.+)$", pick)):  # from one of our surfaces: exact, or nothing
        o = d.options[int(m[1]) - 1] if 0 < int(m[1]) <= len(d.options) else ""
        return {"status": ANSWERED, "choice": o, "note": rest, "via": via} if o == m[2] else None
    m = re.match(r"^\[?(\d)[\].)]?(?: (.+))?$", pick)
    fits = [o for i, o in enumerate(d.options, 1) if pick.casefold() == o.casefold()
            or (m and int(m[1]) == i and (not m[2] or m[2].casefold() == o.casefold()))]
    # "1" can be the first option and the text of another: then it says nothing
    return {"status": ANSWERED, "choice": fits[0], "note": rest, "via": via} if len(fits) == 1 else None


# --- Google Chat (imported late: it is most of the start-up time)
def _text(m: dict) -> str:
    return m.get("formattedText") or m.get("text", "")


def post(space: str, text: str, thread: str = "") -> dict:
    from . import chat
    params, body = {"requestId": secrets.token_hex(16)}, {"text": text}
    if thread:
        params["messageReplyOption"], body["thread"] = "REPLY_MESSAGE_OR_FAIL", {"name": thread}
    try:
        return chat.post(f"{space}/messages", "messages.create", params, body)
    except chat.ApiError as lost:
        if lost.status != "network error":
            raise
        try:  # it may have arrived: with the same requestId Chat does not post it twice
            return chat.post(f"{space}/messages", "messages.create", params, body)
        except chat.ApiError:
            raise lost from None  # a refusal now says nothing about the first one


def send(d: Decision, space: str) -> Decision:
    """Ask a colleague: post the request, then remember it here."""
    private = ""
    if d.kind == "secret":
        private, d.key = secretfile.new_key()
    from . import chat
    d.space = space
    save(d, private)  # first: a question whose key or record could not be stored must not go out
    try:
        posted = post(space, ask_text(d))
    except chat.ApiError as e:
        if isinstance(e.status, int) and e.status < 500:  # refused
            _forget(d)
            raise
        return d  # it may be there: keep the key, and `refresh` looks for it
    except BaseException:
        _forget(d)
        raise
    d.message, d.thread = posted["name"], posted.get("thread", {}).get("name", "")
    with contextlib.suppress(chat.ApiError, OSError):  # it was sent: `refresh` finds it, and looks again
        _note(d, message=d.message, thread=d.thread)
        _read_back(d)
    return d


def _read_back(d: Decision) -> None:
    """Check that the question is in Chat, and note its thread, where the answer will be."""
    from . import chat
    d.thread = chat.get(d.message, "messages.get").get("thread", {}).get("name", "")
    _note(d, thread=d.thread)


def _note(d: Decision, **known) -> None:
    p = root() / f"{d.id}.json"
    _write(p, {**json.loads(files.read_text(p)), **known})


def _find(d: Decision) -> bool:
    """Look for a question whose sending Chat did not confirm."""
    from . import chat, fmt, targets

    def asked(msg: tuple[str, str, str]) -> dict:  # all of it: the same words can ask about something else
        got = parse_ask(*msg[1:])
        return {**got, "context": one_line(got["context"])}
    me, want = chat.me_id(), asked(agents.parse(ask_text(d)))
    since = fmt.rfc3339(datetime.fromtimestamp(d.created - 300, timezone.utc))  # the clocks may differ
    for m in chat.messages(d.space, since, cap=3000)[0]:
        msg = agents.parse(_text(m))
        if msg and targets.sender_is_me(m, me) and asked(msg) == want:
            d.message, d.thread = m["name"], m.get("thread", {}).get("name", "")
            _note(d, message=d.message, thread=d.thread)
            return True
    return False


def in_chat() -> list[Decision]:
    """The requests to look up in Chat. One being sent at this moment, by another process, is left alone."""
    return [d for d in all_() if d.unsettled and d.space and (d.message or time.time() - d.created > 60)]


def refresh(d: Decision) -> list[str]:
    """Look for a colleague's answer to a request sent from here and record it; one that expired without an answer
    is then settled as expired. Returns their other replies."""
    from . import chat, fmt, targets
    if not d.unsettled or not d.space:
        return []
    me, others, over = chat.me_id(), [], time.time() >= d.expires
    try:
        if not d.message and not _find(d):
            if over:
                _expire(d)
                return []
            raise Unclear(f"Google Chat did not confirm the question to {d.asked_to}, and it is not in the conversation "
                          "so far. Look again in a minute; if it is still not there, cancel this one and ask again.")
        if not d.thread:
            _read_back(d)
        # without its thread, any "1" in the conversation would look like the answer
        found = chat.messages(d.space, "", d.thread, 500)[0] if d.thread else []
    except chat.ApiError as e:
        if e.status not in (403, 404) or e.scope_missing:  # signing in again gives access back
            raise
        if over:  # the conversation is gone for me: no answer will be read any more
            _expire(d)
            return []
        raise Gone(f"The conversation with {d.asked_to} cannot be read any more ({e}).") from e

    def at(m: dict) -> float:  # an edited message counts from its edit: it may only then have become an answer
        return max(fmt.parse_ts(t).timestamp() for t in (m["createTime"], m.get("lastUpdateTime")) if t)
    # once my question was edited, nobody can tell which words an answer was to; a sealed secret names what it is for
    edited = d.kind != "secret" and any(m["name"] == d.message and m.get("lastUpdateTime") for m in found)
    for m in sorted(found, key=at):  # the first answer wins
        if m["name"] == d.message or targets.sender_is_me(m, me) or m.get("sender", {}).get("type") == "BOT":
            continue
        given = at(m)
        if given > d.expires or edited:
            continue
        a, by = read_answer(d, _text(m)), chat.who(m.get("sender", {}))
        if a and "sealed" in a:
            try:
                value = secretfile.checked(
                    secretfile.unseal((root() / f"{d.id}.key").read_text(), d.question, a["sealed"]))
            except (ValueError, FileNotFoundError):
                continue  # not for this request, not usable, or already settled by another process
            try:
                _save_secret(d, value, given, by=by, via="chat")
            except ValueError:
                if get(d.id).unsettled:  # the file could not be written; else another process was first
                    raise
            return others
        if a:
            if d.kind == "secret" and a["note"]:  # may hold the value, typed in the wrong place
                a["note"] = "(a reason; open Chat to read it)"
            with contextlib.suppress(ValueError):  # another process recorded it first
                end(d, by=by, given=given, **a)
            return others
        others.append("(a reply; open Chat to read it)" if d.kind == "secret" else clean(_text(m)).strip())
    if over:
        _expire(d)
    elif edited:
        raise Unclear("The question was edited in Google Chat after it was asked, so an answer there no longer counts. "
                      "Cancel this one and ask again.")
    return others


def _expire(d: Decision) -> None:
    with _lock(f"{d.id}.lock"):
        if get(d.id).unsettled:
            _end(d, EXPIRED, by="")


def cancel(d: Decision) -> str:
    """Withdraw it. Returns the Chat message that tells a colleague so, if any."""
    sent, gone = "", False
    if d.space:
        try:
            refresh(d)  # they may have answered already: then that counts, and it must not be lost
        except Unclear as e:
            gone = isinstance(e, Gone)  # nobody can be told there
    if (status := get(d.id).status) != OPEN:
        raise ValueError(f"This request is already {status}.")
    if d.message and not gone:  # first, so a failure here leaves it open and can be tried again
        sent = post(d.space, f"🤖 {d.asked_by} {WITHDRAWS}\nNo answer needed any more.", d.thread)["name"]
    end(d, CANCELLED)
    return sent


def _incoming(space: dict, m: dict, kind: str, agent: str, text: str) -> Decision:
    from . import chat, fmt
    at, ask = fmt.parse_ts(m["createTime"]).timestamp(), parse_ask(kind, text)
    return Decision(id=m["name"], asked_by=f"{one_line(chat.who(m.get('sender', {})))} · {agent}", created=at,
                    space=space["name"], thread=m.get("thread", {}).get("name", ""), message=m["name"],
                    **{**ask, "expires": min(ask.get("expires", at + 7 * 86400), at + 7 * 86400)})


def _open_in(space: dict, msgs: list[dict], me: str) -> list[Decision]:
    """The requests in these messages (newest first) that still wait for me."""
    from . import targets
    waiting: dict[str, tuple[str, Decision]] = {}  # thread -> (sender, request)
    for m in reversed(msgs):
        thread, text = m.get("thread", {}).get("name", ""), _text(m)
        msg, held, by = agents.parse(text), waiting.get(thread), m.get("sender", {})
        if targets.sender_is_me(m, me):
            if held and (held[1].kind == "text" or read_answer(held[1], text)):
                del waiting[thread]
        elif msg and msg[1] in (agents.ASKS, DECISION, SECRET) and by.get("name") and by.get("type") != "BOT":
            d = _incoming(space, m, msg[1], msg[0], msg[2])
            waiting.pop(thread, None)
            if d.kind != "broken":
                waiting[thread] = (by["name"], d)
        elif msg and msg[1] == WITHDRAWS and held and held[0] == by.get("name"):
            del waiting[thread]
    return [d for _, d in waiting.values() if time.time() < d.expires]


class Incoming:
    """Requests colleagues' agents sent me. Re-reads only conversations that moved since the last look. Only DMs: in a
    group, or from a bot, it would not be clear who asks and whom."""

    def __init__(self):
        self.unread = ""  # why a conversation could not be read in the last look
        self.seen: dict[str, tuple[str, list[Decision]]] = {}

    def scan(self) -> list[Decision]:
        from . import chat, fmt, state
        since = fmt.rfc3339(datetime.now(timezone.utc) - timedelta(days=DAYS))
        me, self.unread = chat.me_id(), ""
        with state.store().transact(me) as st:
            settings = st["settings"]
        out = []
        for s in [s for s in chat.spaces()[0] if s.get("lastActiveTime", since) >= since][:SPACES]:
            if not is_dm(s) or state.space_pref(settings, s["name"]) == "mute":
                continue
            active = s.get("lastActiveTime", "")
            if self.seen.get(s["name"], (None,))[0] != active:
                try:
                    self.seen[s["name"]] = (active, _open_in(s, chat.messages(s["name"], since, cap=PER_SPACE)[0], me))
                except (chat.ApiError, OSError) as e:  # tried again next time; the others still show
                    self.unread = f"One conversation could not be read: {one_line(str(e))}"
                    continue
            out += [d for d in self.seen[s["name"]][1] if time.time() < d.expires]
        return sorted(out, key=lambda d: d.created, reverse=True)

    def forget(self, d: Decision) -> None:
        self.seen.pop(d.space, None)


def load_incoming(message: str) -> tuple[Decision, list[dict]]:
    """One request from Chat, checked to be still open, and its whole thread (oldest first) for the page."""
    from . import chat, targets
    m = chat.get(targets.message_ref(message), "messages.get")
    space = chat.get("/".join(message.split("/")[:2]), "spaces.get")
    if not is_dm(space):
        raise ValueError("Only a request in a direct message can be answered here.")
    msgs = chat.messages(space["name"], "", m.get("thread", {}).get("name", ""), 50)[0]
    for d in _open_in(space, msgs, chat.me_id()):
        if d.id == message:
            return d, msgs[::-1]
    raise ValueError("This request is not open any more (settled, expired or changed).")


def asks(d: Decision) -> tuple:
    """What the person read when they decided."""
    return d.kind, d.question, d.options, d.recommended, d.key, d.context


def _answer_chat(d: Decision, choice: str, note: str, declined: bool, secret: str) -> str:
    text = answer_text(d, choice, note, declined, secret)
    now = load_incoming(d.id)[0]  # still open? it may have been answered from the phone meanwhile
    if asks(now) != asks(d):
        raise ValueError("Not sent: the request was changed after you opened it. Open it again to see what it asks now.")
    post(d.space, text, d.thread)
    return f"Sent to {d.asked_by}."


# --- which surfaces can show a request right now
@contextlib.contextmanager
def inbox_open():
    """Held by the terminal inbox while it runs, so nothing else pops up."""
    root().mkdir(parents=True, exist_ok=True)
    fd = os.open(root() / "inbox.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        files.lock(fd, shared=True)
        yield
    finally:
        os.close(fd)


def inbox_is_open() -> bool:
    try:
        fd = os.open(root() / "inbox.lock", os.O_RDWR)
    except OSError:
        return False
    try:
        files.lock(fd, wait=False)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def browser_command() -> list[str]:
    """How to open a page in a browser the user can see; [] when there is none (SSH, headless, switched off).

    The address is a password for the page and every user of a computer can read command lines, so it is not an
    argument: macOS and Windows get it on standard input, and `xdg-open` gets a private file that leads there."""
    if os.environ.get("GCHAT_MCP_PAGE", "").lower() == "off" or os.environ.get("SSH_CONNECTION"):
        return []
    if sys.platform == "darwin":
        return ["osascript", "-"]
    if files.WINDOWS:
        from .windows import powershell
        shell = powershell()
    else:
        shell = POWERSHELL if secretfile.is_wsl() else ""
    if shell and os.path.exists(shell):
        return [shell, "-NoProfile", "-NonInteractive", "-Command", "Start-Process ([Console]::In.ReadLine())"]
    if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("xdg-open"):
        return ["xdg-open"]
    return []


def open_page(d: Decision) -> bool:
    """Start the one-off page for this request in its own small process, unless one is already open."""
    if not browser_command():
        return False
    # -P: without it Python would import from the current folder first, which is often someone's project
    subprocess.Popen([sys.executable, "-P", "-m", "gchat_mcp.cli", "page", d.id], start_new_session=True,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True
