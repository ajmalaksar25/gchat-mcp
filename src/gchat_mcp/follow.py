"""Follow chosen conversations: every new message in them, from someone other than me, as one JSON line each.

Each new message goes through the same classifier as the inbox (`classify`), so the triage scope is the
followed conversations, not only the messages addressed to me; callers keep the kinds they ask for.

`gchat-mcp watch --chat X --chat Y` uses this. Each followed conversation keeps a cursor (the create time of the
last message reported) in the per-user watch state, so a watcher that is stopped and started again (a background
monitor that expires and is re-armed) resumes where the last one stopped: nothing in the gap is lost and nothing
is printed twice, even when two watchers follow the same conversation.

`--chat all` follows every conversation I am in. It reads the space list each poll and rescans only the spaces
whose last activity moved, like the inbox loop (no space cap). Its cursor is one time (`follow_all`: everything
before it was scanned) plus one per conversation that had messages; a conversation that could not be read, or
was held back by quiet hours, is pinned in `follow_hold` so nothing in it is skipped when it is read later.
"""
import re
from datetime import datetime, timedelta, timezone

from . import chat, fmt, snap, state, targets, triage

FETCH_CAP = 200  # newest messages read per conversation per poll
TEXT_CAP = 400
CONTEXT = 3  # earlier messages of the same read given to the classifier
CATCH_UP = timedelta(hours=6)  # a cursor older than this restarts at "now" instead of replaying the backlog
URL_RE = re.compile(r"chat\.google\.com/(?:u/\d+/)?(?:dm|room|space|app/chat)/([A-Za-z0-9_-]+)"
                    r"|mail\.google\.com/chat/.*#chat/(?:dm|space)/([A-Za-z0-9_-]+)")


def now() -> datetime:
    return datetime.now(timezone.utc)


def conversation(ref: str) -> str:
    """`spaces/X` from `spaces/X`, a bare id, or a Google Chat link; ValueError otherwise."""
    m = URL_RE.search(ref)
    return targets.space_id(next(g for g in m.groups() if g) if m else ref)


class NoMatch(ValueError):
    """A conversation name that matches none or several conversations; the message lists the candidates."""


def is_ref(ref: str) -> bool:
    """True when `ref` is a `spaces/X` id or a Google Chat link, so it needs no lookup."""
    return ref.strip().startswith("spaces/") or bool(URL_RE.search(ref))


def resolve(refs: list[str]) -> list[str]:
    """Conversation ids for ids, links and names. A name is looked up as find_conversations does: an exact
    (case-insensitive) match wins over a partial one. ValueError, listing the candidates, when a name matches
    several conversations or none."""
    from . import server  # server imports nothing from here; kept lazy so `follow` stays light to import
    sp = None
    out = []
    for r in refs:
        if is_ref(r):
            out.append(conversation(r))
            continue
        r = r.strip()
        if sp is None:
            sp, _ = chat.spaces()
        if any(s["name"] == f"spaces/{r}" for s in sp):
            out.append(f"spaces/{r}")
            continue
        notes = []
        hits = server.name_matches(sp, r, notes)
        exact = [s for s in hits if chat.label(s).lower() == r.lower()]
        hits = exact or hits
        if len(hits) == 1:
            out.append(hits[0]["name"])
        elif hits:
            kinds = {"SPACE": "space", "GROUP_CHAT": "group chat", "DIRECT_MESSAGE": "DM"}
            raise NoMatch(f"{r!r} matches {len(hits)} conversations; use one id instead:\n" + "\n".join(
                f"  {s['name']} | {chat.label(s)} | {kinds.get(s.get('spaceType'), s.get('spaceType', '?'))}"
                for s in hits[:20]))
        else:
            raise NoMatch(f"No conversation matches {r!r} (find_conversations lists them)." + "".join(f" {n}" for n in notes))
    return list(dict.fromkeys(out))


def line(space: dict, label: str, m: dict, mine: bool = False) -> dict:
    thread = m.get("thread", {}).get("name", "")
    return {"event": "message", "conversation": label, "conversation_id": space["name"],
            "sender": chat.who(m.get("sender", {})), "mine": mine, "message_id": m["name"],
            "thread_id": thread.split("/")[-1] if thread else "", "reply": bool(m.get("threadReply")),
            "link": space.get("spaceUri", ""),
            "text": " ".join(triage._text(m, chat.who, TEXT_CAP).split()),
            "sent_at_local": fmt.fmt_time(m["createTime"])}


class Follow:
    """The followed conversations of one watcher, with their space records (read once)."""

    def __init__(self, refs: list[str], since: str = "", include_mine: bool = False, exclude: list[str] | None = None):
        refs = [r.strip() for r in refs if r.strip()]
        self.all = any(r.lower() == "all" for r in refs)
        self.refs = [r for r in refs if r.lower() != "all"]
        self.exclude_refs = [r for r in (exclude or []) if r.strip()]
        self.resolved = not any(not is_ref(r) for r in self.refs + self.exclude_refs)
        self.spaces = list(dict.fromkeys(conversation(r) for r in self.refs if is_ref(r)))
        self.excluded = {conversation(r) for r in self.exclude_refs if is_ref(r)}
        self.since = since
        self.include_mine = include_mine
        self.info: dict[str, tuple[dict, str]] = {}
        self.failing: set[str] = set()  # conversations whose last read failed (reported once per outage)
        self.read_at: datetime | None = None
        self.seen: dict[str, str] = {}  # all: each conversation's last activity at the last committed look
        self._seen: dict[str, str] = {}
        self._holds: dict[str, str] = {}
        self._rec: dict[str, dict] = {}
        self._ctx: dict[str, list[dict]] = {}

    def resolve(self) -> None:
        """Turn names into ids (a lookup; ValueError when a name is ambiguous or unknown). Idempotent."""
        if self.resolved:
            return
        self.excluded = set(resolve(self.exclude_refs)) if self.exclude_refs else set()
        self.spaces = resolve(self.refs) if self.refs else []
        self.resolved = True

    def _start(self, now: datetime) -> str:
        return fmt.rfc3339(fmt.parse_ts(self.since)) if self.since else fmt.rfc3339(now)

    def fetch(self, at: datetime | None = None) -> tuple[dict, list[dict]]:
        """Read the messages after each cursor (no cursor moves yet, so an abandoned fetch loses nothing).
        Returns ({conversation: messages oldest first}, notes). A conversation that cannot be read is reported
        once and skipped while the others go on; only when none can be read does this raise."""
        at = at or now()
        self.resolve()
        notes: list[dict] = []
        cur, settings, ac = self._cursors(at, notes)
        targets_, until = (self._targets(cur, settings, ac, at) if self.all else (self.spaces, None))
        self._holds = {}
        if until:  # quiet hours: only important conversations are read; the rest wait, pinned where they stand
            held = [s for s in targets_ if state.space_pref(settings, s) != "important"]
            self._holds = {s: cur[s] for s in held}
            targets_ = [s for s in targets_ if s not in held]

        def read(s):
            msgs, more = chat.messages(s, since=cur[s], cap=FETCH_CAP)
            if msgs:
                self._space(s)  # read the label now: once cursors move, nothing may fail before printing
            return msgs, more

        if self.all:
            from . import server
            results = list(server._fan(read, targets_))
        else:  # a few named conversations: one at a time
            results = []
            for s in targets_:
                try:
                    results.append((s, read(s), None))
                except Exception as e:
                    results.append((s, None, e))
        fetched, error = {}, None
        for s, res, e in results:
            if e is not None:  # this conversation only; the others are still read
                error = e
                self._holds.setdefault(s, cur[s])
                if s not in self.failing:
                    self.failing.add(s)
                    notes.append({"event": "note", "conversation_id": s,
                                  "text": f"cannot read this conversation ({type(e).__name__}: {str(e)[:160]}); "
                                          "still trying, the others are watched"})
                continue
            msgs, more = res
            if s in self.failing:
                self.failing.discard(s)
                notes.append({"event": "note", "conversation_id": s, "text": "readable again"})
            fetched[s] = sorted(msgs, key=lambda m: fmt.parse_ts(m["createTime"]))
            if more:
                notes.append({"event": "note", "conversation_id": s,
                              "text": f"more than {FETCH_CAP} new messages; only the newest {FETCH_CAP} are shown"})
        if error is not None and not fetched:
            raise error
        self.read_at = at
        return fetched, notes

    def _cursors(self, at: datetime, notes: list[dict]):
        """Start (or restart) the cursors in one state transaction. Returns ({conversation: cursor to read
        after}, settings, the `all` cursor)."""
        cur, ac = {}, ""
        with state.store().transact(chat.me_id()) as st:
            settings = st["settings"]
            if self.all:
                ac = st["follow_all"]
                if not ac:
                    st["follow_all"] = ac = self._start(at)
                elif fmt.parse_ts(ac) < at - CATCH_UP and not self.since:
                    st["follow_all"] = ac = fmt.rfc3339(at)
                    notes.append({"event": "note", "text": "last looked more than 6 hours ago; older messages were "
                                  "not replayed (read_conversation shows them)"})
                for s, c in st["follow"].items():
                    cur[s] = max(c, ac, key=fmt.parse_ts)
                for s, c in st["follow_hold"].items():
                    cur[s] = c
                return cur, settings, ac
            cur = dict(st["follow"])
            for s in self.spaces:
                c = cur.get(s)
                looked = st["follow_checked"].get(s) or c  # last successful read; older state has only the cursor
                if c is None:
                    st["follow"][s] = cur[s] = self._start(at)
                elif fmt.parse_ts(looked) < at - CATCH_UP and not self.since:
                    st["follow"][s] = cur[s] = fmt.rfc3339(at)
                    notes.append({"event": "note", "conversation_id": s,
                                  "text": f"last looked {fmt.fmt_time(looked)}; older messages were not replayed "
                                          "(read_conversation shows them)"})
        return cur, settings, ac

    def _targets(self, cur: dict, settings: dict, ac: str, at: datetime):
        """`all`: the conversations to read now: those whose last activity moved since the last look (on the
        first look: since their cursor), plus pinned ones; not muted, not excluded. Returns (ids, quiet-until)."""
        sp, trunc = chat.spaces()
        self._rec = {s["name"]: s for s in sp}
        self._seen = {s["name"]: s.get("lastActiveTime", "") for s in sp}
        with state.store().transact(chat.me_id()) as st:
            pinned = set(st["follow_hold"])
        first = not self.seen
        out = []
        for s in sp:
            n = s["name"]
            if n in self.excluded or state.space_pref(settings, n) == "mute":
                continue
            cur.setdefault(n, ac)
            last = s.get("lastActiveTime", "")
            moved = (not last or fmt.parse_ts(last) > fmt.parse_ts(cur[n])) if first else self.seen.get(n) != last
            if moved or n in pinned or n in self.failing:
                out.append(n)
        return out, state.quiet_until(settings, at)

    def _space(self, name: str) -> tuple[dict, str]:
        if name not in self.info:
            sp = self._rec.get(name) or chat.get(name, "spaces.get")
            self.info[name] = (sp, chat.label(sp))
        return self.info[name]

    def commit(self, fetched: dict) -> list[dict]:
        """Move the cursors past `fetched` in one state transaction and return the messages to report, oldest
        first. A message a concurrent watcher already reported is behind the cursor and is skipped."""
        me, out = chat.me_id(), []
        looked = fmt.rfc3339(self.read_at or now())
        with state.store().transact(me) as st:
            for s, msgs in fetched.items():
                st["follow_checked"][s] = looked
                c = st["follow"].get(s)
                if self.all:  # a pinned conversation is read from its pin; else from the later of cursor and scan
                    c = st["follow_hold"].pop(s, None) or max(filter(None, [c, st["follow_all"]]), key=fmt.parse_ts)
                new = [m for m in msgs if c is None or fmt.parse_ts(m["createTime"]) > fmt.parse_ts(c)]
                if not new:
                    continue
                st["follow"][s] = new[-1]["createTime"]
                out += [(s, m) for m in new if self.include_mine or not targets.sender_is_me(m, me)]
            if self.all:
                for s, c in self._holds.items():
                    st["follow_hold"].setdefault(s, c)
                if not st["follow_all"] or fmt.parse_ts(st["follow_all"]) < fmt.parse_ts(looked):
                    st["follow_all"] = looked
        if self.all:
            self.seen = {n: t for n, t in self._seen.items() if n not in self._holds}
        out.sort(key=lambda sm: fmt.parse_ts(sm[1]["createTime"]))
        self._ctx = {m["name"]: [x for x in fetched[s] if fmt.parse_ts(x["createTime"]) < fmt.parse_ts(m["createTime"])]
                     [-CONTEXT:] + [m] for s, m in out}
        return [line(*self._space(s), m, targets.sender_is_me(m, me)) for s, m in out]  # labels were read in fetch

    def classify(self, events: list[dict], only: set[str]) -> list[dict]:
        """Classify the new messages from others in `events` like inbox items (SubQ Snap when a key is set, else
        unclassified) and keep those whose kind is in `only`. My own messages (`--include-mine`) and other events
        pass unclassified. Runs after `commit`, outside the state lock."""
        from . import server
        msgs = [e for e in events if e["event"] == "message" and not e["mine"]]
        if not msgs:
            return events
        me = chat.me_id()
        items = [triage.item(*self._space(e["conversation_id"]), "f", self._ctx[e["message_id"]], chat.who, me,
                             True, False) for e in msgs]
        notes = snap.classify(items, server._me_name(me))
        by = {i.id: i for i in items}
        out = []
        for e in events:
            if e["event"] != "message" or e["mine"]:
                out.append(e)
                continue
            i = by[e["message_id"]]
            if (i.category or "unclassified") in only:
                out.append({**e, "category": i.category or "unclassified", "classified_by": i.classified_by})
        return out + [{"event": "note", "text": n} for n in notes]

    def step(self, at: datetime | None = None) -> list[dict]:
        fetched, notes = self.fetch(at)
        return notes + self.commit(fetched)
