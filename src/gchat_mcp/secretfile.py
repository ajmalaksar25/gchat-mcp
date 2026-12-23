"""Secrets that never pass through a model: sealed for the one request that asked, written straight to a .env file."""
import base64
import fnmatch
import os
import re
import subprocess
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
FILE_NAMES = (".env", ".env.*", "*.env")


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
        raise ValueError(f"save_to must be a .env file (.env, .env.local, app.env), got {p.name!r}.")
    if p.is_symlink() or (p.exists() and not p.is_file()):
        raise ValueError(f"Refusing {p}: it is not a regular file.")
    if not p.parent.is_dir():
        raise ValueError(f"The folder {p.parent} does not exist.")
    return p


def _quoted(value: str) -> str:
    if re.fullmatch(r"[\w./:@%+=,-]*", value):
        return value
    if "'" not in value:
        return f"'{value}'"
    return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'


def write(path: str, name: str, value: str) -> str:
    """Set NAME in the .env file (created with mode 0600), keeping every other line. Returns a warning or ''."""
    p, value = target(path), value.strip("\r\n")
    if not NAME_RE.match(name):
        raise ValueError(f"Not an environment variable name: {name!r}")
    if not value.strip():
        raise ValueError("The value is empty.")
    if re.search(r"[\r\n\0]", value):
        raise ValueError("The value has more than one line; a .env file cannot hold it.")
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    line = re.compile(rf"^([ \t]*(?:export[ \t]+)?){name}[ \t]*=.*$", re.M)
    new, n = line.subn(lambda m: f"{m[1]}{name}={_quoted(value)}", old)
    if not n:
        new = old + ("\n" if old and not old.endswith("\n") else "") + f"{name}={_quoted(value)}\n"
    mode = p.stat().st_mode & 0o777 if p.exists() else 0o600
    tmp = p.with_name(f".env.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new)
        os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return _git_warning(p)


def _git_warning(p: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(p.parent), "check-ignore", "-q", p.name], capture_output=True, timeout=5)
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
