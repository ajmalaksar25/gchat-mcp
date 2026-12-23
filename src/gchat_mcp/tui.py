"""`gchat-mcp inbox`: what is waiting for me, in the terminal. Standard library only.

`Inbox` is the whole interface as plain state: `key()` changes it, `render()` returns the lines to show. `main()`
connects it to a real terminal. One background thread does everything slow (Google Chat, writing files); between key
presses the process sleeps, waking once a second to check one file time.
"""
import codecs
import os
import queue
import re
import select
import signal
import sys
import threading
import time
import unicodedata
from contextlib import suppress
from pathlib import Path

from . import decisions
from .decisions import Decision, one_line
from .page import ago, where

CHAT_EVERY = 60  # seconds between looks at Google Chat
TOKEN = Path.home() / ".config" / "gchat-mcp" / "token.json"  # auth.TOKEN, without importing auth
BOLD, DIM, ACCENT, OFF = "\x1b[1m", "\x1b[2m", "\x1b[36m", "\x1b[0m"
KEYS = {"\x1b[A": "up", "\x1b[B": "down", "\x1bOA": "up", "\x1bOB": "down", "\x1b[H": "home", "\x1b[F": "end",
        "\x1b[1~": "home", "\x1b[4~": "end", "\r": "enter", "\n": "enter", "\t": "tab", "\x7f": "back", "\x08": "back",
        "\x1b": "esc", "\x03": "quit", "\x15": "clear"}
KEY_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|O.)|.", re.S)
HELP = ["↑ ↓ or j k     move", "Home End g G   first, last", "enter          open, or send the selected answer",
        "1 to 9         select an option", "r              write an answer", "d              decline, with a reason if you like",
        "o              open as a web page (long text, whole Chat thread)", "tab            needs you / waiting on others",
        "esc            back", "q              quit"]


def width(s: str) -> int:
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def fit(s: str, n: int) -> str:
    """`s` in exactly `n` columns."""
    if width(s) > n:
        while s and width(s) > n - 1:
            s = s[:-1]
        s += "…"[:max(0, n)]
    return s + " " * (n - width(s))


def wrap(text: str, n: int) -> list[str]:
    """Lines of at most `n` columns, broken at spaces where possible (textwrap counts characters, not columns)."""
    out = []
    for para in text.split("\n"):
        line = ""
        for word in para.split(" "):
            if line and width(line) + 1 + width(word) <= n:
                line += " " + word
                continue
            if line:
                out.append(line)
            while width(word) > n:
                cut = next(i for i in range(len(word), 0, -1) if i == 1 or width(word[:i]) <= n)
                out.append(word[:cut])
                word = word[cut:]
            line = word
        out.append(line)
    return out


class Inbox:
    def __init__(self, act):
        self.act = act  # act(decision, **answer): send it, in the background
        self.local: list[Decision] = []
        self.chat: list[Decision] = []
        self.chat_note = "Connecting to Google Chat…"
        self.tab, self.at, self.option = 0, "", 0  # `at`: id of the selected request, so new ones do not move it
        self.view = "list"  # list | detail | help
        self.typing = ""  # what the input line is for: answer | decline | secret
        self.text, self.status, self.sending = "", "", set()
        self.running = True

    # --- data
    def rows(self, tab: int | None = None) -> list[Decision]:
        tab = self.tab if tab is None else tab
        mine = [d for d in self.local if d.status == decisions.OPEN and bool(d.asked_to) == bool(tab)]
        rows = mine + ([] if tab else self.chat)
        return sorted((d for d in rows if d.id not in self.sending), key=lambda d: d.created, reverse=True)

    def current(self) -> Decision | None:
        rows = self.rows()
        return next((d for d in rows if d.id == self.at), None) or (rows[0] if rows and self.view == "list" else None)

    def sent(self, d: Decision, said: str, ok: bool) -> None:
        if ok:
            self.chat = [x for x in self.chat if x.id != d.id]
        self.sending.discard(d.id)
        self.status = said

    # --- keys
    def key(self, k: str) -> None:
        if k == "quit":
            self.running = False
        elif self.typing:
            self._type(k)
        elif self.view == "help":
            self.view = "list"
        elif k == "q":
            self.running = False
        elif k == "?":
            self.view = "help"
        else:
            self.status = ""
            d = self.current()
            if self.view == "detail" and d is None:  # settled somewhere else meanwhile
                self.view = "list"
            elif self.view == "detail":
                self._detail(k, d)
            else:
                self._list(k, d)

    def _list(self, k: str, d: Decision | None) -> None:
        rows = self.rows()
        if k == "tab":
            self.tab, self.at = 1 - self.tab, ""
        elif d is None:
            return
        elif k in ("up", "k", "down", "j", "home", "g", "end", "G"):
            i = rows.index(d)
            i = {"up": i - 1, "k": i - 1, "down": i + 1, "j": i + 1, "home": 0, "g": 0}.get(k, len(rows) - 1)
            self.at = rows[max(0, min(i, len(rows) - 1))].id
        elif k == "enter":
            self.at, self.view, self.option = d.id, "detail", 0
        else:
            self.at = d.id
            self._common(k, d)

    def _detail(self, k: str, d: Decision) -> None:
        n = len(d.options)
        if k == "esc":
            self.view = "list"
        elif n and k in ("up", "k", "down", "j"):
            self.option = max(0, min(self.option + (1 if k in ("down", "j") else -1), n - 1))
        elif k.isdecimal() and 0 < int(k) <= n:
            self.option = int(k) - 1
        elif k == "enter" and not d.asked_to:
            if n:
                self._send(d, choice=d.options[self.option])
            else:
                self._start("secret" if d.kind == "secret" else "answer")
        else:
            self._common(k, d)

    def _common(self, k: str, d: Decision) -> None:
        if d.asked_to:
            if k in "rdo":
                self.status = f"This one is waiting for {d.asked_to}."
        elif k == "r":
            self._start("secret" if d.kind == "secret" else "answer")
        elif k == "d":
            self._start("decline")
        elif k == "o":
            self.status = "Opened in your browser." if decisions.open_page(d) else "No browser here. Answer in this screen."

    def _start(self, what: str) -> None:
        self.typing, self.text, self.view, self.status = what, "", "detail", ""

    def _type(self, k: str) -> None:
        if k == "esc":
            self.typing = self.text = ""
        elif k == "enter":
            what, text, d = self.typing, self.text, self.current()
            if what != "decline" and not text.strip():
                return
            self.typing = self.text = ""
            if d:
                self._send(d, **({"declined": True, "note": text} if what == "decline" else
                                 {"secret": text} if what == "secret" else {"note": text}))
        elif k == "back":
            self.text = self.text[:-1]
        elif k == "clear":
            self.text = ""
        elif len(k) == 1 and k.isprintable():
            self.text += k

    def _send(self, d: Decision, **answer) -> None:
        self.sending.add(d.id)
        self.view, self.status = "list", "Sending…"
        self.act(d, **answer)

    # --- screen
    def render(self, w: int, h: int) -> list[str]:
        w = max(w, 20)
        if self.view == "help":
            body, keys = ["", *(" " + fit(x, w - 2) for x in HELP)], "any key  back"
        elif self.view == "detail" and (d := self.current()):
            body, keys = self._detail_lines(d, w, h - 4)
        elif self.view == "detail":
            body, keys = ["", *(" " + x for x in wrap("This one was settled somewhere else.", w - 2))], "any key  back"
        else:
            body, keys = self._list_lines(w, h - 4), "↑↓ move  enter open  r reply  d decline  o page  ? help  q quit"
        names = [f"{t} ({len(self.rows(i))})" for i, t in enumerate(("Needs you", "Waiting on others"))]
        if sum(map(width, names)) + 4 > w:  # narrow: only the one in view
            tabs = BOLD + fit(names[self.tab], w - 1) + OFF
        else:
            tabs = "   ".join(f"{BOLD if i == self.tab else DIM}{t}{OFF}" for i, t in enumerate(names))
        body = body[:max(0, h - 4)]
        return [" " + tabs, *body, *[""] * (h - 4 - len(body)), "",
                " " + fit(self.status or self.chat_note, w - 2), f"{DIM} {fit(keys, w - 2)}{OFF}"][:h]

    def _list_lines(self, w: int, h: int) -> list[str]:
        rows, now, cur = self.rows(), time.time(), self.current()
        if not rows:
            return ["", *(" " + x for x in wrap("Nothing is waiting for " + ("anyone else." if self.tab else "you."), w - 2))]
        who_w = min(26, max(width(self._who(d)) for d in rows), w // 3)
        top = max(0, min(rows.index(cur) - h // 2, len(rows) - (h - 1)))
        out = [""]
        for d in rows[top:top + h - 1]:
            title = f"Needs {d.question}" if d.kind == "secret" else d.question
            line = f"{fit(self._who(d), who_w)}  {fit(title, w - who_w - 10)} {ago(d.created, now):>3}"
            out.append(f"{ACCENT} > {OFF}{BOLD}{line}{OFF}" if d is cur else f"   {line}")
        return out

    @staticmethod
    def _who(d: Decision) -> str:
        return one_line(d.asked_to or d.asked_by)

    def _detail_lines(self, d: Decision, w: int, h: int) -> tuple[list[str], str]:
        title = f"Needs {d.question}" if d.kind == "secret" else d.question
        top = ["", *(f" {BOLD}{x}{OFF}" for x in wrap(title, w - 2)),
               f" {DIM}{fit(f'{self._who(d)}, {ago(d.created)}', w - 2)}{OFF}", ""]
        end = []
        for i, o in enumerate(d.options):
            mark = f"{ACCENT} > {OFF}{BOLD}" if i == self.option and not self.typing and not d.asked_to else "   "
            end.append(f"{mark}{fit(f'{i + 1}  {o}' + ('  (recommended)' if o == d.recommended else ''), w - 4)}{OFF}")
        if self.typing:
            label = {"answer": "Your answer", "decline": "Reason (optional)", "secret": "Value (hidden)"}[self.typing]
            label = label if width(label) < w - 10 else ""
            shown = "•" * len(self.text) if self.typing == "secret" else self.text
            room = max(4, w - width(label) - 6)
            while width(shown) > room:
                shown = shown[1:]
            end += ["", f" {label + ': ' if label else ''}{shown}{ACCENT}▏{OFF}"]
        elif not d.asked_to:
            end += ["", *(f" {DIM}{x}{OFF}" for x in wrap(where(d) + ".", w - 2))]
        text = wrap(d.context, w - 2) + [""] if d.context else []
        room = h - len(top) - len(end)
        if len(text) > room:
            text = text[:max(0, room - 2)] + [fit("… press o to read all of it", w - 2), ""]
        keys = ("enter " + ("decline" if self.typing == "decline" else "send") + "  esc cancel" if self.typing else
                "esc back  q quit" if d.asked_to else
                "↑↓ choose  enter send  r write  d decline  o page  esc back" if d.options else
                "enter write  d decline  o page  esc back")
        return top + [f" {x}" for x in text] + end, keys


class Worker(threading.Thread):
    """Everything slow, one thing at a time. Results come back as calls to run on the screen's thread."""

    def __init__(self, inbox: Inbox, wake):
        super().__init__(daemon=True)
        self.inbox, self.wake, self.jobs, self.results = inbox, wake, queue.Queue(), queue.Queue()
        self.incoming, self.next_chat = decisions.Incoming(), 0.0

    def run(self):
        while True:
            try:
                d, answer = self.jobs.get(timeout=max(0, self.next_chat - time.monotonic()))
            except queue.Empty:
                self._chat()
                self.next_chat = time.monotonic() + CHAT_EVERY
                continue
            try:
                said, ok = decisions.answer(d, "terminal", **answer), True
                self.incoming.forget(d)
            except Exception as e:  # noqa: BLE001 (shown on the status line; the request stays in the list)
                said, ok = one_line(str(e)), False
            self._back(lambda d=d, said=said, ok=ok: self.inbox.sent(d, said, ok))

    def _chat(self):
        try:
            if not TOKEN.exists():
                found, note = [], "Google Chat is not signed in (gchat-mcp login). Showing requests on this computer."
            else:
                from . import chat  # here: the first screen, and use without Chat, do without Google's libraries
                with chat.call():
                    found, note = self.incoming.scan(), ""
                    for d in decisions.all_():
                        decisions.refresh(d)
        except Exception as e:  # noqa: BLE001 (an outage must not end the inbox)
            return self._back(lambda e=e: setattr(self.inbox, "chat_note", f"Google Chat: {one_line(str(e))}"))

        def show():
            self.inbox.chat, self.inbox.chat_note = found, note
        self._back(show)

    def _back(self, fn):
        self.results.put(fn)
        self.wake()


def keys_in(text: str) -> list[str]:
    return [KEYS.get(k, k) for k in KEY_RE.findall(text)]


def main() -> int:
    try:
        import termios
        import tty
    except ImportError:
        print("The inbox needs macOS, Linux or WSL.", file=sys.stderr)
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run `gchat-mcp inbox` in a terminal.", file=sys.stderr)
        return 1
    fd, out = sys.stdin.fileno(), sys.stdout
    r, wr = os.pipe()
    os.set_blocking(wr, False)

    def wake(*_):
        with suppress(BlockingIOError):
            os.write(wr, b"x")
    inbox = Inbox(lambda d, **answer: worker.jobs.put((d, answer)))
    worker = Worker(inbox, wake)
    old, decode = termios.tcgetattr(fd), codecs.getincrementaldecoder("utf-8")("ignore").decode
    signal.signal(signal.SIGWINCH, wake)
    signal.signal(signal.SIGTERM, lambda *_: (inbox.key("quit"), wake()))
    shown, seen, minute = None, None, 0
    with decisions.inbox_open():
        try:
            tty.setraw(fd)
            out.write("\x1b[?1049h\x1b[?25l")
            while inbox.running:
                while not worker.results.empty():
                    worker.results.get()()
                if (now := (decisions.stamp(), int(time.time() // 30))) != (seen, minute):  # 30 s: ages and expiry
                    seen, minute = now
                    inbox.local = decisions.all_()
                w, h = os.get_terminal_size(out.fileno())
                screen = "\x1b[H" + "\r\n".join(x + "\x1b[K" for x in inbox.render(w or 80, h or 24)) + "\x1b[J"
                if screen != shown:
                    out.write(screen)
                    out.flush()
                    shown = screen
                if not worker.is_alive():
                    worker.start()  # after the first paint
                ready = select.select([fd, r], [], [], 1)[0]
                if r in ready:
                    os.read(r, 4096)
                if fd in ready:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    for k in keys_in(decode(data)):
                        inbox.key(k)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            out.write("\x1b[?25h\x1b[?1049l")
            out.flush()
    return 0
