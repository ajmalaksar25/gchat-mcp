"""The names of my DMs and group chats, kept in a small file so that a new process need not look them up again.

Google gives these conversations no name: it takes one request per conversation to read who is in it. The file holds
conversation ids, the other members' names, a member count and the time of the lookup: no message text, and an email only for a person without a
profile name.
One file per Google account under `~/.cache/gchat-mcp/names/`, 0600. A hosted server, and `$GCHAT_MCP_STATE=memory`,
keep the names in the process only.
"""
import sys
import threading
import time
from pathlib import Path

from . import auth, state

ROOT = Path.home() / ".cache" / "gchat-mcp" / "names"
RECHECK = 24 * 3600  # seconds after which a name is read again when a lookup depends on it

_tables: dict[str, dict[str, dict]] = {}  # my user id -> conversation id -> {"name", "members", "at"}
_changes: dict[str, dict[str, dict | None]] = {}  # the same, only what the file does not have yet; None: remove
_lock = threading.Lock()


def _file() -> state.FileStore | None:
    if auth.is_remote() or not isinstance(state.store(), state.FileStore):
        return None
    return state.FileStore(ROOT)


def _read(store: state.FileStore, me: str) -> dict[str, dict]:
    raw = store.load(state.user_key(me))
    saved = raw.get("names") if isinstance(raw, dict) else None
    return {k: v for k, v in saved.items() if _ok(v)} if isinstance(saved, dict) else {}


def _ok(v) -> bool:
    return (isinstance(v, dict) and isinstance(v.get("name"), str) and isinstance(v.get("at"), (int, float))
            and isinstance(v.get("members"), (int, type(None))))


def _table(me: str) -> dict[str, dict]:
    """This user's table, read from the file on first use. Call with the lock held."""
    if me not in _tables:
        store = _file()
        try:
            _tables[me] = _read(store, me) if store else {}
        except OSError as e:
            _complain("read", e)
            _tables[me] = {}
    return _tables[me]


def _complain(what: str, e: Exception) -> None:
    """The names can always be looked up again, so an unreadable file costs time and never fails a tool call."""
    print(f"gchat-mcp: could not {what} the saved conversation names ({e})", file=sys.stderr)


def get(me: str, space: str, members: int | None = None) -> str | None:
    """The known name, or None when there is none or the conversation has another number of members now."""
    with _lock:
        e = _table(me).get(space)
    if not e or (members is not None and e["members"] not in (None, members)):
        return None
    return e["name"]


def old(me: str, space: str) -> bool:
    with _lock:
        e = _table(me).get(space)
    return bool(e) and time.time() - e["at"] > RECHECK


def put(me: str, space: str, name: str, members: int | None, keep: bool = True) -> None:
    """Remember a name; `keep` false: in this process only."""
    with _lock:
        e = _table(me)[space] = {"name": name, "members": members, "at": int(time.time())}
        if keep:
            _changes.setdefault(me, {})[space] = e


def listed(me: str, spaces: set[str]) -> None:
    """`spaces` is every conversation I am in: forget the others."""
    with _lock:
        table = _table(me)
        for s in set(table) - spaces:
            del table[s]
            _changes.setdefault(me, {})[s] = None


def save() -> None:
    """Write what changed here to the file. Other processes write it too, so only the changes are merged in."""
    with _lock:
        changes = dict(_changes)
        _changes.clear()
    store = _file() if changes else None
    for me, changed in changes.items() if store else ():
        key = state.user_key(me)
        try:
            with store.lock(key):
                merged = {**_read(store, me), **changed}
                store.save(key, {"names": {k: v for k, v in merged.items() if v}})
        except OSError as e:
            _complain("save", e)


def reset() -> None:
    with _lock:
        _tables.clear()
        _changes.clear()
