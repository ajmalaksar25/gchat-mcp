"""Secrets that never pass through a model: sealed for the one request that asked, written straight to a .env file."""
import base64
import fnmatch
import os
import re
import secrets
import subprocess
from pathlib import Path

from . import files

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
FILE_NAMES = (".env", ".env.*")  # the names send_file refuses to upload (safefile)
SHARED = (".example", ".sample", ".template", ".dist", ".defaults")  # copies meant to be committed


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def target(path: str) -> Path:
    """The .env file a secret may be written to; ValueError with the reason otherwise."""
    if (m := re.match(r"^([A-Za-z]):[\\/](.*)$", path)) and is_wsl():  # an agent on Windows, this server in WSL
        path = f"/mnt/{m[1].lower()}/" + m[2].replace("\\", "/")
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ValueError(f"save_to must be a full path, got {path!r}.")
    if not any(fnmatch.fnmatch(p.name, pat) for pat in FILE_NAMES):
        raise ValueError(f"save_to must be a .env file (.env, .env.local), got {p.name!r}.")
    if p.name.endswith(SHARED):
        raise ValueError(f"save_to must not be {p.name}: such files are shared; use the real .env file.")
    if p.is_symlink() or (p.exists() and not p.is_file()):
        raise ValueError(f"Refusing {p}: it is not a regular file.")
    if not p.parent.is_dir():
        raise ValueError(f"The folder {p.parent} does not exist.")
    return p


ASSIGN_RE = re.compile(r"[ \t]*(?:export[ \t]+)?([A-Za-z_][\w.-]*)[ \t]*=[ \t]*")
DOUBLE = r"\"(?:[^\"\\]|\\.)*\""
# A shell ends '...' at the next quote; the dotenv libraries skip a \' in it.
SHELL_RE = re.compile(DOUBLE + r"|'[^']*'|`[^`]*`", re.S)
DOTENV_RE = re.compile(DOUBLE + r"|'(?:\\'|[^'])*'|`(?:\\`|[^`])*`", re.S)


def _values(text: str, name: str) -> list[tuple[int, int]]:
    """Where NAME's values stand; ValueError when that depends on who reads the file."""
    found, open_ = _scan(text, name, DOTENV_RE)
    if open_ or found != _scan(text, name, SHELL_RE)[0]:
        raise ValueError(f"{name} cannot be set safely: a quote in this .env file is not closed, or can be read in two "
                         "ways. Correct that line first.")
    return found


def _left_open(rest: str) -> bool:
    """Whether a quote starts in the part of a line that is no plain NAME=value, and may go on over the next lines."""
    rest = re.sub(r"(^|\s)#.*", "", rest)
    return bool(re.search("=.*[\"'`]", rest) or re.search("[\"'`]", DOTENV_RE.sub("", rest)))


def _scan(text: str, name: str, quotes: re.Pattern) -> tuple[list[tuple[int, int]], bool]:
    """After each `NAME=`, to the end of the line; and whether a quote outside a plain value was left open. Text inside another variable's quoted value over several lines is
    not an assignment, even when it looks like one."""
    out, at, open_ = [], 0, False
    while at < len(text):
        end = at
        if m := ASSIGN_RE.match(text, at):
            quoted = quotes.match(text, m.end())
            end = quoted.end() if quoted else m.end()
        line = re.compile(r"[^\r\n]*").match(text, end).end()
        if m and m[1] == name:
            out.append((text.index("=", m.end(1)) + 1, line))
        if not m or end > m.end():  # no assignment, or what follows a quoted value
            open_ = open_ or _left_open(text[end:line])
        at = line + 1
    return out, open_


def _read(p: Path) -> str:
    try:
        with open(p, encoding="utf-8", newline="") as f:  # newline="": keep CRLF as it is
            return f.read()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"Cannot read {p}: {e}") from e


def check_old(p: Path, name: str) -> None:
    """ValueError when NAME already has a value over several lines: replacing one line of it would break the file."""
    text = _read(p)
    for a, b in _values(text, name):
        if "\n" in text[a:b]:
            raise ValueError(f"{name} in {p} holds a value of several lines: remove it there first.")


def _quoted(value: str) -> str:
    if re.fullmatch(r"[\w./:@%+=,-]*", value):
        return value
    if "'" not in value and not value.endswith("\\"):  # dotenv libraries read \' as a quote inside the value
        return f"'{value}'"
    return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'


def checked(value: str) -> str:
    """The value as it will be saved; ValueError when a .env file cannot hold it. Both sides ask before anything is
    sent or written."""
    value = value.strip("\r\n")
    if not value.strip():
        raise ValueError("The value is empty.")
    if re.search(r"[\r\n\0]", value):
        raise ValueError("The value has more than one line; a .env file cannot hold it.")
    if "-----BEGIN" in value and "\\n" not in value:  # its line breaks were lost on the way
        raise ValueError("This looks like a key of several lines; a .env file cannot hold it. Save it as its own file.")
    return value


def write(path: str, name: str, value: str) -> str:
    """Set NAME in the .env file (created with mode 0600), keeping every other line. Returns a warning or ''."""
    p, value = target(path), checked(value)
    if not NAME_RE.match(name):
        raise ValueError(f"Not an environment variable name: {name!r}")
    check_old(p, name)
    old = _read(p)
    eol = "\r\n" if "\r\n" in old else "\n"
    new, places = old, _values(old, name)
    for a, b in reversed(places):
        new = new[:a] + _quoted(value) + new[b:]
    if not places:
        new = old + (eol if old and not old.endswith("\n") else "") + f"{name}={_quoted(value)}{eol}"
    if {new[a:b] for a, b in _values(new, name)} != {_quoted(value)}:  # an earlier quote is still open there
        raise ValueError(f"{name} cannot be set safely: a quote in {p} is not closed. Correct that line first.")
    mode = p.stat().st_mode & 0o777 if p.exists() else 0o600
    tmp = p.with_name(f".env.tmp{secrets.token_hex(6)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.chmod(tmp, mode)
        files.replace(tmp, p)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"Could not write {p}: {e.strerror}") from e
    odd = "" if not re.search(r"['\\]|\$\{", value) else (
        f"{name} has a quote, backslash or ${{...}}, which .env readers treat differently: check that your app loads it.")
    seen = "Every user of this computer can read the file: run chmod 600 on it." if mode & 0o004 and not (
        files.WINDOWS or is_wsl() and str(p).startswith("/mnt/")) else ""  # Windows files always look like that
    lines = len(re.findall(rf"^[ \t]*(?:export[ \t]+)?{name}[ \t]*=", old, re.M))
    inner = "" if lines <= len(places) else (
        f"The file also has a line `{name}=...` inside another variable's quoted value, which was left as it is: if that is "
        "an old value, a quote above it is not closed.")
    return " ".join(x for x in (odd, inner, seen, _git_warning(p)) if x)


def _git_warning(p: Path) -> str:
    try:
        # no stdin: on Windows a child that shares the server's own would wait for the client's next message
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(p.parent), "check-ignore", "-q", p.name],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return f"{p.name} is not ignored by git: add it to .gitignore before committing." if r.returncode == 1 else ""


# --- sealing for a colleague's agent: X25519 + HKDF-SHA256 + ChaCha20-Poly1305, a fresh key pair on both sides
def new_key() -> tuple[str, str]:
    """(private, public) as hex, for one request."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    k = X25519PrivateKey.generate()
    return k.private_bytes_raw().hex(), k.public_key().public_bytes_raw().hex()


def _cipher(shared: bytes, sender: bytes, receiver: bytes, name: str):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return ChaCha20Poly1305(HKDF(hashes.SHA256(), 32, sender + receiver, b"gchat-mcp secret v1\0" + name.encode())
                            .derive(shared))


NONCE = bytes(12)  # safe: every message has its own key, from a key pair used once


def seal(public: str, name: str, value: str) -> str:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    to, mine = bytes.fromhex(public), X25519PrivateKey.generate()
    me = mine.public_key().public_bytes_raw()
    shared = mine.exchange(X25519PublicKey.from_public_bytes(to))
    return base64.b64encode(me + _cipher(shared, me, to, name).encrypt(NONCE, value.encode(), None)).decode()


def unseal(private: str, name: str, sealed: str) -> str:
    """The value; ValueError when it was not sealed for this request and name."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    try:
        raw, mine = base64.b64decode(sealed, validate=True), X25519PrivateKey.from_private_bytes(bytes.fromhex(private))
        shared = mine.exchange(X25519PublicKey.from_public_bytes(raw[:32]))
        return _cipher(shared, raw[:32], mine.public_key().public_bytes_raw(), name).decrypt(NONCE, raw[32:], None).decode()
    except (InvalidTag, ValueError) as e:
        raise ValueError("this was not encrypted for this request") from e
