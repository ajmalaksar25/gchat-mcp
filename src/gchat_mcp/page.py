"""`gchat-mcp page <decision>`: one request on a local web page, for what a terminal does badly (long context, a
secret) or when no terminal is open. Plain HTML from the standard library, no JavaScript.

It listens on 127.0.0.1 only, on a random port, under an unguessable path, and stops once it is answered here or
after 15 minutes. An open form leaves the browser before that, so it can never be sent to whatever has the port next.
"""
import contextlib
import hashlib
import html
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from . import decisions, files
from .decisions import Decision

LIFETIME = 15 * 60
LEAVE = 90  # seconds before the end at which a form that is still open goes away (background tabs run timers late)
MAX_BODY = 1 << 20
STYLE = """
:root{color-scheme:light dark;--bg:light-dark(#fafaf9,#161618);--card:light-dark(#fff,#1e1e21);
--line:light-dark(#dddcd8,#3a3a40);--ink:light-dark(#1b1b1a,#ececea);--soft:light-dark(#64635f,#a3a29d);
--accent:light-dark(#0b6b50,#5cc9a3);--on:light-dark(#fff,#10231c);--bad:light-dark(#a3261b,#ff9d92)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:40rem;margin:0 auto;padding:clamp(1.5rem,8vh,5rem) 1.25rem 3rem}
h1{font-size:1.5rem;line-height:1.3;font-weight:600;margin:.25rem 0 1rem;overflow-wrap:anywhere;text-wrap:balance}
p{margin:0}.soft{color:var(--soft);font-size:.9rem}.bad{color:var(--bad);margin:0 0 1rem}
.text{white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 1.5rem}
fieldset{border:0;padding:0;margin:0 0 1.25rem;display:grid;gap:.5rem}
.option{display:flex;gap:.75rem;align-items:baseline;padding:.75rem 1rem;background:var(--card);
border:1px solid var(--line);border-radius:.5rem;cursor:pointer}
.option:hover{border-color:var(--soft)}.option:has(:checked){border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.option span{flex:1;overflow-wrap:anywhere}input[type=radio]{accent-color:var(--accent);margin:0}
label.field{display:block;font-size:.9rem;color:var(--soft);margin:0 0 1.25rem}
textarea{display:block;width:100%;margin-top:.35rem;padding:.65rem .75rem;font:inherit;color:var(--ink);
background:var(--card);border:1px solid var(--line);border-radius:.5rem}
textarea{min-height:5.5rem;resize:vertical}textarea.secret{min-height:0;resize:none;-webkit-text-security:disc}
.row{display:flex;gap:.75rem;flex-wrap:wrap}
button{font:inherit;font-weight:600;padding:.6rem 1.1rem;border-radius:.5rem;border:1px solid var(--line);
background:transparent;color:var(--ink);cursor:pointer}button.main{background:var(--accent);border-color:var(--accent);color:var(--on)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.after{margin-top:1.25rem}
details{margin:0 0 1.5rem}summary{cursor:pointer;color:var(--soft);font-size:.9rem}
.msg{padding:.75rem 0;border-bottom:1px solid var(--line)}.msg .text{margin:0}
"""
e = html.escape


def ago(at: float, now: float | None = None) -> str:
    s = max(0, (now or time.time()) - at)
    return "now" if s < 60 else f"{s // 60:.0f}m" if s < 3600 else f"{s // 3600:.0f}h" if s < 86400 else f"{s // 86400:.0f}d"


def where(d: Decision) -> str:
    """Where an answer goes, in words."""
    if d.incoming:
        return "Encrypted here, then sent in your Google Chat thread" if d.kind == "secret" else \
            "Your answer goes to your Google Chat thread"
    return f"It will be saved to {d.save_to}. The agent is told that, not the value" if d.kind == "secret" else \
        "Your answer goes to the agent on this computer"


def shell(title: str, body: str, nonce: str, leave: int = 0) -> str:
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            + (f'<meta http-equiv="refresh" content="{leave};url=about:blank">' if leave else "") +
            f'<title>{e(title)}</title><style nonce="{nonce}">{STYLE}</style><main>{body}</main></html>')


def form(d: Decision, thread: list[tuple[str, str]], error: str, nonce: str, leave: int = LIFETIME - LEAVE) -> str:
    asked = ago(d.created)
    head = (f'<p class="soft">{e(d.asked_by)} asked {"just now" if asked == "now" else asked + " ago"}</p>'
            f'<h1>{"Needs " if d.kind == "secret" else ""}{e(d.question)}</h1>')
    text = f'<p class="text">{e(d.context)}</p>' if d.context else ""
    if len(thread) > 1:
        text += (f"<details><summary>Whole thread ({len(thread)} messages)</summary>" + "".join(
            f'<div class="msg"><p class="soft">{e(who)}</p><p class="text">{e(t)}</p></div>' for who, t in thread)
            + "</details>")
    if d.kind == "secret":
        fields = ('<label class="field">Value<textarea class="secret" name="secret" rows="1" autocomplete="off" '
                  'autocapitalize="off" spellcheck="false" data-gramm="false" data-gramm_editor="false" '
                  'data-enable-grammarly="false" autofocus></textarea></label>')  # writing assistants stay out. It keeps
        # line breaks, so that a value of several lines is refused; a password field would join them without a word
    else:
        rec = '<small class="soft">Recommended</small>'
        fields = "<fieldset>" + "".join(
            f'<label class="option"><input type="radio" name="choice" value="{i}"><span>{e(o)}</span>'
            f'{rec if o == d.recommended else ""}</label>' for i, o in enumerate(d.options)) + "</fieldset>"
        fields += (f'<label class="field">{"Add a note, or write your own answer" if d.options else "Your answer"}'
                   f'<textarea name="note"{"" if d.options else " autofocus"}></textarea></label>')
    main = "Save" if d.kind == "secret" and not d.incoming else "Encrypt and send" if d.kind == "secret" else "Send answer"
    return shell(d.question, head + text + (f'<p class="bad" role="alert">{e(error)}</p>' if error else "")
                 + f'<form method="post">{fields}<div class="row"><button class="main" name="do" value="answer">{main}'
                 f'</button><button name="do" value="decline">Decline</button></div></form>'
                 f'<p class="soft after">{e(where(d))}. '
                 f'This page closes by itself after {max(1, leave // 60)} minutes.</p>', nonce, leave)


def closed(title: str, text: str, nonce: str) -> str:
    return shell(title, f'<h1>{e(title)}</h1><p class="soft">{e(text)}</p>', nonce)


class Page(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, d: Decision, thread: list[tuple[str, str]]):
        super().__init__(("127.0.0.1", 0), Handler)
        self.d, self.thread, self.path, self.lock = d, thread, f"/{secrets.token_urlsafe(24)}", threading.Lock()
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.url, self.done, self.closing = f"http://{self.host}{self.path}", False, False
        self.lifetime, self.stop, self.forms = LIFETIME, time.monotonic() + LIFETIME, 0  # forms: how many tabs may still show one

    def settled(self) -> str:
        """The status when it was settled elsewhere (terminal, prompt), else ''."""
        if self.d.incoming:
            return ""
        status = decisions.get(self.d.id).status
        return "" if status == decisions.OPEN else status

    def wait(self, lifetime: float = LIFETIME) -> None:
        """Serve until answered or out of time. While a form may be open in a tab, the port is kept even when the
        request was settled elsewhere."""
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
        self.lifetime, self.stop = lifetime, time.monotonic() + lifetime
        while time.monotonic() < self.stop and (self.forms or not (self.done or self.settled())):
            time.sleep(0.5)
        self.closing = True  # no new form: it could be sent after the port is free
        time.sleep(0.5)  # let the last response leave
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    server: Page
    timeout = 20

    def log_message(self, *a):  # the path is a credential; print nothing
        pass

    def reply(self, status: int, make) -> None:
        nonce = secrets.token_urlsafe(16)
        body = make(nonce).encode()
        self.send_response(status)
        for k, v in {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(body)),
                     "Cache-Control": "no-store", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
                     "Content-Security-Policy": f"default-src 'none'; style-src 'nonce-{nonce}'; form-action 'self'; "
                                                "frame-ancestors 'none'; base-uri 'none'"}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def form(self, status: int, error: str) -> None:
        s = self.server
        if s.closing:  # a form shown now could be sent after the port is free
            return self.reply(200, lambda n: closed("This page has closed", f"{error} Open it again from your agent or "
                                                    "the inbox.".strip(), n))
        s.stop = max(s.stop, time.monotonic() + s.lifetime)  # opened again, or a mistake to correct: full time again
        leave = max(1, int(s.stop - time.monotonic()) - LEAVE)
        self.reply(status, lambda n: form(s.d, s.thread, error, n, leave))

    def allowed(self) -> bool:
        """Right path, and really addressed to this page (not through another site's name or form)."""
        s, origin = self.server, self.headers.get("Origin")
        ok = (secrets.compare_digest(self.path.encode(), s.path.encode()) and self.headers.get("Host") == s.host
              and origin in ((None, f"http://{s.host}") if self.command == "GET" else (f"http://{s.host}",)))
        if not ok:
            self.reply(404, lambda n: closed("Not found", "Open the page again from your agent or the inbox.", n))
        return ok

    def do_GET(self):
        if not self.allowed():
            return
        s = self.server
        if status := ("settled" if s.done else s.settled()):
            return self.reply(200, lambda n: closed(f"Already {status}", "You can close this tab.", n))
        s.forms += not s.closing
        self.form(200, "")

    def do_POST(self):
        if not self.allowed():
            return
        s, length = self.server, self.headers.get("Content-Length", "")
        size = int(length) if length.isdecimal() else MAX_BODY + 1
        if size > MAX_BODY:
            return self.reply(413, lambda n: closed("Too long", "Shorten the answer and try again.", n))
        got = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode("utf-8", "replace")).items()}
        i = got.get("choice", "")
        choice = s.d.options[int(i)] if i.isdecimal() and int(i) < len(s.d.options) else ""
        with s.lock:  # a double click is one answer
            if status := ("settled" if s.done else s.settled()):
                s.forms = max(0, s.forms - 1)
                return self.reply(200, lambda n: closed(f"Already {status}", "You can close this tab.", n))
            try:
                said = decisions.answer(s.d, "page", choice, got.get("note", ""), got.get("do") == "decline",
                                        got.get("secret", ""))
            except Exception as err:  # noqa: BLE001 (shown to the person, who can fix it or try again)
                return self.form(400, str(err))
            self.reply(200, lambda n: closed(said, "You can close this tab.", n))
            s.done, s.forms = True, max(0, s.forms - 1)


def show(url: str) -> None:
    """Open it in the user's browser, if there is one, without the address in any command line."""
    command, given = decisions.browser_command(), url + "\n"
    if not command:
        return
    if command[0] == "osascript":
        given = f'open location "{url}"\n'
    elif command[0] == "xdg-open":
        # in the home folder, not hidden: a browser from a snap can read nothing else of ours
        path = Path.home() / f"gchat-mcp-{secrets.token_hex(4)}.html"
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(f'<!doctype html><meta http-equiv="refresh" content="0;url={url}">')
        threading.Timer(20, path.unlink, kwargs={"missing_ok": True}).start()
        command, given = [*command, str(path)], ""
    with contextlib.suppress(OSError):
        p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        p.stdin.write(given)
        p.stdin.close()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: gchat-mcp page <decision id>", file=sys.stderr)
        return 2
    thread = []
    try:
        if argv[0].startswith("d-"):
            d = decisions.get(argv[0])
            if d.status != decisions.OPEN or d.asked_to:
                raise ValueError(f"This request is {'waiting for ' + d.asked_to if d.asked_to else d.status}.")
        else:
            from . import chat
            d, msgs = decisions.load_incoming(argv[0])
            thread = [(chat.who(m.get("sender", {})), decisions.clean(m.get("text", ""))) for m in msgs]
    except Exception as err:  # noqa: BLE001 (one line instead of a traceback)
        print(err, file=sys.stderr)
        return 1
    lock = decisions.root() / f"page-{hashlib.sha256(d.id.encode()).hexdigest()[:16]}.lock"
    decisions.root().mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        files.lock(fd, wait=False)
    except BlockingIOError:
        print("This request is already open in a page.", file=sys.stderr)
        show(lock.read_text().strip())  # the tab may have been closed
        return 0
    try:
        page = Page(d, thread)
        os.truncate(fd, 0)
        os.write(fd, page.url.encode())
        print(page.url, flush=True)
        show(page.url)
        with contextlib.suppress(KeyboardInterrupt):
            page.wait()
    finally:
        if files.WINDOWS:  # an open file cannot be deleted there, by us or while a second page has it open
            os.close(fd)
            with contextlib.suppress(PermissionError):
                lock.unlink(missing_ok=True)
        else:
            lock.unlink(missing_ok=True)
            os.close(fd)
    return 0
