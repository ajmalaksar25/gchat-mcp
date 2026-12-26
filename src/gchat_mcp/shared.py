"""`gchat-mcp serve`: one local process serves every client session over streamable HTTP (opt-in).

stdio stays the default: one process per session. With many sessions open on one machine that is one Python
process (and its imports) each; this serves them all from one. It is not a hosted service:

- It binds 127.0.0.1 only. A web page cannot reach it: Host must be 127.0.0.1:<port> or localhost:<port> and no
  Origin header is accepted (DNS-rebinding protection of the MCP SDK).
- Every request needs `Authorization: Bearer <token>`, compared in constant time. The token is read from a file
  that only you can read (mode 600), made on the first start, and is never logged or printed.
- It uses the same Google sign-in as stdio (`gchat-mcp login`) and acts as that one user, like every stdio process.
"""
import argparse
import hmac
import os
import secrets
import sys
from pathlib import Path

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import Response

from . import analytics, auth, files, server

HOST = "127.0.0.1"
DEFAULT_PORT = 8757
TOKEN_FILE = auth.DIR / "shared-token"
MIN_TOKEN = 32


def read_token(path: Path) -> str:
    """The bearer token in `path`, made on the first start; SystemExit saying what to fix when the file is unreadable,
    shared or too weak."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
        print(f"Made the token file {path}", file=sys.stderr)
    except FileExistsError:
        pass
    except OSError as e:
        raise SystemExit(f"Cannot make the token file {path} ({e.strerror}).") from None
    try:
        with open(path, encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not files.WINDOWS and (st.st_uid != os.getuid() or st.st_mode & 0o077):  # no such modes there: SECURITY.md
                raise SystemExit(f"{path} must be owned by you and readable only by you: chmod 600 {path}")
            token = f.read().strip()
    except (OSError, UnicodeDecodeError) as e:  # not UTF-8: what `>` writes in Windows PowerShell
        raise SystemExit(f"Cannot read the token file {path} ({e}). Delete it: the next start makes a new one.") from None
    if len(token) < MIN_TOKEN:
        raise SystemExit(f"The token in {path} is shorter than {MIN_TOKEN} characters.")
    return token


class Bearer:
    """ASGI middleware: 401 unless the request carries the token. Lifespan events pass through."""

    def __init__(self, app, token: str):
        self.app, self._token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scheme, _, got = Headers(scope=scope).get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(got.strip().encode(), self._token):
                await Response("Unauthorized", 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_app(token: str, port: int, idle_minutes: float):
    """The ASGI app: the server's streamable-HTTP endpoint (/mcp) behind the token check."""
    mcp = server.mcp
    if "session_idle_timeout" not in type(mcp.settings).model_fields:
        raise SystemExit("`gchat-mcp serve` needs a newer `mcp` package (session expiry): upgrade mcp to 1.30 or later.")
    server.SHARED = True
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=[f"{HOST}:{port}", f"localhost:{port}"], allowed_origins=[])
    mcp.settings.session_idle_timeout = idle_minutes * 60  # a client that vanished frees its session after this
    mcp.settings.max_sessions = 200
    return Bearer(mcp.streamable_http_app(), token)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="gchat-mcp serve", description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="loopback port (default: %(default)s)")
    p.add_argument("--token-file", type=Path, default=TOKEN_FILE, help="bearer token file, mode 600 (default: %(default)s)")
    p.add_argument("--idle-minutes", type=float, default=10,
                   help="free a session this long after its client went away (default: %(default)s)")
    a = p.parse_args(argv)
    app = build_app(read_token(a.token_file.expanduser()), a.port, a.idle_minutes)
    ph = analytics.enable(server.mcp)
    # Windows: asyncio's default loop there stops listening for good once a client resets a connection it was accepting
    loop = "asyncio:SelectorEventLoop" if files.WINDOWS else "auto"
    try:
        uvicorn.run(app, host=HOST, port=a.port, loop=loop, log_level="warning", access_log=False, server_header=False)
    finally:
        if ph:
            ph.shutdown()
    return 0
