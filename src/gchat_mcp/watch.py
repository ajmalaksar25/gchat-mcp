"""`gchat-mcp watch`: a long-running process that prints one JSON line per new item.

Three sources, in one process: the inbox (the inbox_wait loop: items waiting on me) and followed conversations
(`--chat`, every new message from someone else; `--chat all` follows every conversation I am in). Both go through
the same classifier and the same `--only` filter. The third, only with `--agents`, is what other agents write to mine
and how the decisions asked from this machine ended; both print unfiltered. Meant to run under a background monitor that wakes
an agent on each line. Both keep their cursors in the per-user watch state shared with the MCP tools, so a watcher
that is restarted resumes where the last one stopped. Read-only on Chat; never sends anything.
"""
import argparse
import contextlib
import contextvars
import json
import signal
import sys
import time

import anyio

from . import auth, chat, decisions, files, follow, server

KINDS = ("reply_needed", "worth_a_look", "no_reply_needed", "unclassified")
BACKOFF_MAX = 30  # seconds; longest wait after repeated API errors (blips are short; a late message costs more)
POLL_DEADLINE = 120  # seconds; a --chat read that takes longer is abandoned and counted as a failure
DEGRADED_AFTER = 3  # consecutive failed polls before a `degraded` line goes to stdout (one per outage)
TEXT_CAP = 160
AGENT_CAP = 2000  # an agent message is a request to act on, so its line carries more of it
ANSWER_LOOK = 1.0  # seconds between looks at the local decisions folder (one stat) while waiting for the next poll


def line(i) -> str:
    return json.dumps({
        "event": "inbox", "category": i.category or "unclassified", "classified_by": i.classified_by,
        "sender": i.sender, "conversation": i.conversation, "conversation_id": i.conversation_id, "message_id": i.id,
        "link": i.conversation_url, "text": " ".join(i.message.split())[:TEXT_CAP], "sent_at_local": i.sent_at_local,
    }, ensure_ascii=False)


def emit(d: dict, out) -> None:
    print(json.dumps(d, ensure_ascii=False), file=out, flush=True)


async def _in_thread(fn, abandon: bool = False):
    def run():
        with chat.call():
            return fn()
    return await anyio.to_thread.run_sync(contextvars.copy_context().run, run, abandon_on_cancel=abandon)


class Agents:
    """`--agents`: messages from colleagues' agents (the cursor of the agent_inbox tool) and ended decisions."""

    def __init__(self):
        self.seen: dict[str, str] = {}
        self.notes: set[str] = set()
        self.stamp, self.done, self.since = -1, set(), time.time()
        decisions.prune()
        self.printed: set[str] = set()  # message ids, so the chats and the inbox do not print them again

    def ended(self, always: bool = False) -> list[dict]:
        """Local only: decisions that ended since the last look. Reads the folder when it changed, or `always`."""
        stamp = decisions.stamp()
        if stamp == self.stamp and not always:
            return []
        found, again = decisions.untold(self.done, self.since)
        # a folder changed within the last second is looked at again: file times are too coarse to tell two writes apart
        self.stamp = -1 if again or time.time_ns() - stamp < 1_000_000_000 else stamp
        return [{"event": "decision", "decision_id": d.id, "status": d.status, "question": d.question,
                 "choice": d.choice, "note": d.note[:AGENT_CAP], "answered_by": d.by, "via": d.via,
                 "asked_to": d.asked_to} for d in found]

    def poll(self) -> tuple[list[dict], Exception | None]:
        """One look at Chat. A request whose thread cannot be read does not silence the rest."""
        error, out, notes = None, [], []
        for d, _, e in server._fan(decisions.refresh, decisions.in_chat()):
            if isinstance(e, auth.AuthError):
                raise e
            if isinstance(e, ValueError):  # on this computer, such as a folder that is gone; Chat is fine
                notes.append(f"{d.id} ({d.question}): {e}")
            elif e:
                error = e
        messages, more = server._agent_new(server._since("", server.AGENT_DAYS), self.seen)
        notes += more
        for a in messages:
            if a.message_id in self.printed:  # it arrived between two reads and was printed as a chat message
                continue
            self.printed.add(a.message_id)
            out.append({"event": "agent", **a.model_dump(), "text": a.text[:AGENT_CAP],
                        **({"truncated": True} if len(a.text) > AGENT_CAP else {})})
        out += [{"event": "note", "text": n} for n in notes if n not in self.notes]
        self.notes = set(notes)
        return out, error


async def run(only: set[str], poll: int, since: str = "", min_age: int = 0, polls: int | None = None,
              out=sys.stdout, chats: list[str] | None = None, inbox: bool = True,
              include_mine: bool = False, exclude: list[str] | None = None, agents: bool = False) -> int:
    """Poll forever (or `polls` times) and print the new items whose kind is in `only`, from the inbox and from the
    followed chats (each new message in them is classified), and with `agents` what concerns agents. Returns an exit
    code."""
    w, fails, n, down_since = server.Watch(), 0, 0, None
    f = follow.Follow(chats, since, include_mine, exclude) if chats else None
    ag = Agents() if agents else None
    printed = ag.printed if ag else ()

    async def rest(seconds: float):
        """Sleep; with `agents`, print a decision answered on this machine within a second or so, not a poll later."""
        while ag and seconds > ANSWER_LOOK:
            await anyio.sleep(ANSWER_LOOK)
            seconds -= ANSWER_LOOK
            for e in ag.ended():
                emit(e, out)
        await anyio.sleep(seconds)

    def keep(items):
        return [i for i in items if (i.category or "unclassified") in only]

    while polls is None or n < polls:
        n += 1
        errors = []
        try:  # the sources fail independently: one that cannot be read never silences the others
            if ag and f and not f.resolved:
                try:  # a wrong name stops the watcher, so before anything is read and counted as told
                    await _in_thread(f.resolve)
                except (auth.AuthError, follow.NoMatch):
                    raise
                except Exception as e:
                    errors.append(e)
            if ag and not errors:
                for e in ag.ended(always=True):  # local, so before anything that may wait for Chat
                    emit(e, out)
                try:
                    events, err = await _in_thread(ag.poll)
                    for e in events:
                        emit(e, out)
                    if err:
                        errors.append(err)
                except auth.AuthError:
                    raise
                except Exception as e:
                    errors.append(e)
                for e in ag.ended(always=True):
                    emit(e, out)
            if f:
                try:  # the read may be abandoned at the deadline; cursors move only in the commit after it
                    with anyio.fail_after(POLL_DEADLINE):
                        fetched, events = await _in_thread(f.fetch, abandon=True)
                    for e in events + await _in_thread(lambda: f.classify(f.commit(fetched), only)):
                        if e.get("message_id") not in printed:
                            emit(e, out)
                            if ag and e.get("message_id"):
                                printed.add(e["message_id"])
                except (auth.AuthError, follow.NoMatch):
                    raise
                except Exception as e:
                    errors.append(e)
            if inbox:
                try:
                    result = await server.poll(None, w, since, min_age, keep)
                    for i in result.items if result else []:
                        if i.id not in printed:
                            print(line(i), file=out, flush=True)
                except auth.AuthError:
                    raise
                except Exception as e:
                    errors.append(e)
        except auth.AuthError as e:
            print(f"gchat-mcp watch: {e}", file=sys.stderr, flush=True)
            emit({"event": "stopped", "error": str(e)[:300]}, out)
            return 2
        except follow.NoMatch as e:  # a name that matches none or several conversations: watch nothing
            print(f"gchat-mcp watch: {e}", file=sys.stderr, flush=True)
            emit({"event": "stopped", "error": str(e)[:600]}, out)
            return 1
        if errors:  # Chat or network error, or a read past the deadline: back off and keep watching
            e = errors[0]
            fails += 1
            err = "poll took longer than %d s" % POLL_DEADLINE if isinstance(e, TimeoutError) else \
                f"{type(e).__name__}: {str(e)[:200]}"
            wait = min(5 * fails, BACKOFF_MAX)
            print(f"gchat-mcp watch: {err}; retrying in {wait} s", file=sys.stderr, flush=True)
            if fails == DEGRADED_AFTER:
                down_since = time.monotonic()
                emit({"event": "degraded", "error": err, "failed_polls": fails,
                      "text": "Google Chat is not answering; still retrying, nothing is lost"}, out)
            await rest(wait)
            continue
        if down_since is not None:
            emit({"event": "recovered", "down_seconds": round(time.monotonic() - down_since)}, out)
            down_since = None
        fails = 0
        if polls is None or n < polls:
            await rest(poll)
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="gchat-mcp watch",
        description="Print one JSON line per new Chat item of the kinds in --only. Without --chat: items waiting on me "
                    "(the inbox). With --chat: every new message from others in those conversations, classified the "
                    "same way (add --inbox for both). "
                    "Restarting resumes where the last watcher stopped. Read-only. Stops cleanly on SIGTERM or Ctrl-C.",
        epilog="Lines carry \"event\": inbox | message | agent | decision | note | degraded | "
               "recovered | stopped.")
    p.add_argument("--chat", action="append", default=[], metavar="CONVERSATION",
                   help="conversation to follow: `all` (every conversation I am in), spaces/X, X, a Google Chat link, "
                        "or a person's or space's name; repeat or comma-separate")
    p.add_argument("--exclude", action="append", default=[], metavar="CONVERSATION",
                   help="with --chat all, skip this conversation (id, link or name); repeat or comma-separate")
    p.add_argument("--inbox", action="store_true", help="with --chat or --agents, also watch the inbox")
    p.add_argument("--agents", action="store_true",
                   help="print messages from colleagues' agents and the answers to decisions asked from this machine; "
                        "alone, or together with --chat and --inbox")
    p.add_argument("--include-mine", action="store_true", help="with --chat, also print my own messages")
    p.add_argument("--only", default="reply_needed,unclassified",
                   help=f"kinds to print, inbox and chats, from {', '.join(KINDS)} (default: %(default)s)")
    p.add_argument("--poll", type=int, default=30, help=f"seconds between polls, min {server.POLL_MIN} (default: 30)")
    p.add_argument("--since", default="",
                   help="ISO-8601 start of the first scan (inbox default: 3 days ago; chats default: now)")
    p.add_argument("--min-age", type=int, default=0, help="inbox: skip triggers newer than this many minutes")
    a = p.parse_args(argv)
    only = {k.strip() for k in a.only.split(",") if k.strip()}
    if not only or only - set(KINDS):
        p.error(f"--only takes {', '.join(KINDS)}")
    chats = [c.strip() for v in a.chat for c in v.split(",") if c.strip()]
    exclude = [c.strip() for v in a.exclude for c in v.split(",") if c.strip()]
    if exclude and not any(c.lower() == "all" for c in chats):
        p.error("--exclude goes with --chat all")
    try:
        for c in chats + exclude:
            if c.lower() != "all" and c.startswith("spaces/"):
                follow.conversation(c)
    except ValueError as e:
        p.error(str(e))
    code = 0

    async def go():
        nonlocal code
        async with anyio.create_task_group() as tg:
            async def stop():
                with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as sigs:
                    async for _ in sigs:
                        tg.cancel_scope.cancel()
                        return
            if not files.WINDOWS:  # its event loop takes no signal handlers; Ctrl-C is the KeyboardInterrupt below
                tg.start_soon(stop)
            code = await run(only, max(server.POLL_MIN, a.poll), a.since, a.min_age, chats=chats,
                             inbox=a.inbox or not (chats or a.agents), include_mine=a.include_mine, exclude=exclude,
                             agents=a.agents)
            tg.cancel_scope.cancel()

    with contextlib.suppress(KeyboardInterrupt):
        anyio.run(go)
    return code
