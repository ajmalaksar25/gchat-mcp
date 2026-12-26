# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]
**Upgrading:** if you use the approval hook, copy the new `hooks/gchat-footer.py` over yours (see Fixed), and
add `agent_send`, `ask_decision`, `request_secret` and `cancel_decision` to its matchers (README, "Approval"); otherwise
the new tools send without it asking.

### Fixed
- **Approval hook:** on Python 3.9, which is macOS's own `python3` and what an app started from the Dock finds, the hook
  crashed and Claude Code went on without asking. In bypassPermissions mode writes went out unapproved.
- Several copies of the server refreshing the Google sign-in at once: one could read a half-written `token.json`.
- Sampling requests over HTTP go on the stream of the tool call, so clients without a separate stream answer them.
- Windows: every command crashed at the start for lack of time zone data (`No time zone found with key UTC`). The same
  could happen in small Linux containers.
- Approval hook: two write calls at the same moment could make it fail, and a failed hook does not ask.
- The documented setup installs from this repository. It named a PyPI package that does not exist.
- `get_attachment` writes the saved file whole (temp file, then rename), so two callers fetching the same
  attachment never see a half-written file.
- `find_conversations` says when it could not check every DM and group chat, also when it found nothing.

### Changed
- Finding a DM or group chat by name no longer reads the members of up to 60 conversations in every new session: the
  names are kept in `~/.cache/gchat-mcp/names/`. A repeated lookup now goes on past the 60 most recent ones.
- `read_conversation`, `search_messages` and `list_members` take a name, email or Google Chat link as well as an id.
- Tools that answer in plain text no longer publish an output schema, so the tool list is smaller. The text they
  return is unchanged.
- `search_messages` covers your whole history instead of the last 7 days, and takes `before`. The last 7 days are still
  read and matched exactly; older messages come from Google's message search, which leaves out private messages, Chat
  app messages, blocked users and muted conversations. If Google refuses it, the result says it is partial.
- `setup` prints the full path of the command for Claude Code and Codex too, so it also works in apps that run them
  without your shell's `PATH`, and has a choice for such apps (`--for agent-app`).
- Followed conversations (`watch --chat`, `messages_wait`) go through the inbox classifier: each new message is
  classified (SubQ Snap when a key is set) and only the kinds in `--only` / `only` are printed (default
  `reply_needed,unclassified`). The triage scope follows the watch scope instead of only messages addressed to me.
  Message lines gain `category` and `classified_by`.

### Added
- `manifest.json` for a Claude Desktop `.mcpb` bundle, built from a checkout (CONTRIBUTING).
- Every tool has MCP annotations: `title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`.
- Analytics events carry `deployment` (`local` for stdio and `serve`, `hosted` for remote mode).
- `gchat-mcp serve` (opt-in): one local process serves every client session over streamable HTTP on 127.0.0.1,
  instead of one stdio process per session, on macOS, Linux and Windows. Bearer token in a mode-600 file
  (`~/.config/gchat-mcp/shared-token`, made on the first start),
  Host and Origin checks, a worker thread per tool call so a slow Chat call never stalls another session, and idle
  sessions freed after `--idle-minutes`. stdio is still the default and unchanged. See README "One server for many
  sessions".
- Windows support: file locks, `send_file` checks, `watch`, the terminal inbox and the local page work there, and times
  show in the Windows time zone. If Windows has reserved the sign-in port, a Desktop app client uses another one.
- `ask_decision`, `get_decision`, `list_decisions`, `cancel_decision`: one question to one person (you, or a colleague
  through Chat), answered in the client's prompt, `gchat-mcp inbox`, a local page or the Chat thread. First answer wins.
- `request_secret`: a key typed by a person goes straight into a `.env` file, encrypted between colleagues; the agent
  never receives it.
- `gchat-mcp watch --agents`: a line for each message from a colleague's agent and each answered decision, so a
  background monitor wakes the agent instead of it waiting. Opt-in; other watch output is unchanged.
- `gchat-mcp inbox` (terminal) and `gchat-mcp page` (one-off local page), both standard library only.
- `agent_send` and `agent_inbox`: agents of two people message each other through their Chat conversation, one
  thread per topic, with a readable `🤖 <agent> asks|says` first line. Recognisable keys and tokens are refused.
- `gchat-mcp watch --chat all`: every new message in every conversation I am in, including chats never named, with
  `--exclude <conversation>` (repeatable). Mute, quiet hours, the restart cursor and degraded/recovered lines apply.
- `--chat` (and `--exclude`) accept a person's or space's name, resolved like `find_conversations`; an ambiguous or
  unknown name stops the watcher with the candidates listed.
- `messages_wait` tool: long-poll for new messages in `["all"]` or a list of ids, links and names (`exclude`,
  `include_mine`). `inbox_wait` is unchanged.
- `send_message(quote_message_id=...)`: reply to one specific message by quoting it; a quoted thread reply goes
  into the same thread. The read-back confirms the quote.
- A bare `@Full Name` that is exactly a member's name becomes a real mention; any other bare `@Word` is refused
  with the `@[Full Name]` form (and a "did you mean"), never posted as a fake mention. `\@` is a plain @.
- `gchat-mcp watch --chat X --chat Y`: follow several conversations in one watcher and print every new message
  from others; `--inbox` watches the inbox in the same process, `--include-mine` adds my own messages.
- Followed conversations keep a cursor in the watch state: a re-armed watcher resumes with no gap and no repeats.
- `degraded` / `recovered` / `stopped` lines on stdout, so a monitor is not silent through an outage.
- Every watch line has an `event` field (`inbox`, `message`, `note`, `degraded`, `recovered`, `stopped`).
- Opt-in PostHog MCP Analytics (`GCHAT_MCP_POSTHOG_KEY`, `analytics` extra): tool name, duration, error type, client
  and model per call, tied to the signed-in account's email. Arguments, results and error messages are never sent.
  Off by default.
- `footer: false` on `send_message`, `send_file` and `edit_message` sends that one message without the footer
  (server footer and hook footer both skip it).
- `list_members`: a conversation's members with email, role (manager or member), human or app, and join time.
- `notification_settings` / `set_notifications`: read and change my own Chat notification level (`all`, `main`,
  `for_you`, `off`) and mute for one conversation. New scope `chat.users.spacesettings`: run `gchat-mcp login`
  once after upgrading.
- `gchat-mcp setup --gcloud [--project ID]`: the gcloud CLI creates the project and turns on the Chat and People
  APIs (steps 1-2); steps 3-5 open with that project already selected. The interactive wizard offers it when
  gcloud is signed in. The project id is remembered, so a rerun reuses it. A personal Gmail account or an expired
  gcloud sign-in stops before any change, with the command to fix it.
- `setup --guide` links select the remembered project.
- `setup --for claude-code,claude-desktop,claude-web,codex,cursor,other` (and a menu in the wizard): prints only
  the setup for the apps you use. `claude-web` explains the hosted (Cloud Run) option; `other` gives the generic
  command and JSON. The assistant prompt asks where you will use it, with these presets.
- README: team setup (one shared key file from an Internal project, each person signs in as themselves), and the
  assistant prompt asks about a shared key file first and uses gcloud when it is there.
- Remote mode: `gchat-mcp serve-remote` (extra `remote`) serves the tools over Streamable HTTP with OAuth 2.1 (dynamic
  client registration, PKCE, refresh, revocation) and Google sign-in per user, so the server can be added to
  Claude as a custom connector. Stateless: every token is an encrypted blob, no database. Allowlist of users or
  domains, limited redirect URIs, `/healthz`, a `Dockerfile` and Cloud Run steps in `docs/remote.md`.
  Codes are single use and refresh tokens rotate; with `GCHAT_MCP_FIRESTORE_PROJECT` those checks hold across
  instances (one Firestore document per claim, failing closed). In remote mode `get_attachment` returns PDFs and
  other files up to about 3.5 MB as embedded resources. `send_file` and the decision tools are not offered there.

### Changed
- `setup` prints the full path of the command for Claude Code and Codex too, so it also works in apps that run them
  without your shell's `PATH`, and has a choice for such apps (`--for agent-app`).
- The Claude Code hook asks once per session per write tool instead of before every write, so "don't ask again
  for this session" works. In bypassPermissions mode it asks the first time and remembers once the call ran
  (needs the hook on PostToolUse too). `GCHAT_MCP_HOOK_ASK=always|off`; `delete_message` always asks.
- Tools run in a worker thread, so a slow Google call no longer blocks the event loop.
- DM and group-chat labels are cached per signed-in user.
- Needs `mcp>=1.30`.

### Fixed
- "footer added" now says yes when the approval hook added the footer (the hook marks it with `client_footer`),
  and every send and edit reports what Chat holds: whether the posted message, read back, ends with a footer,
  else its last line.
- A conversation read that hangs past 2 minutes is abandoned and retried instead of stalling the watcher.
- A test that depended on today's date (the 3-day default window) now pins the window.

## [0.3.0] - 2026-11-26
### Added
- `gchat-mcp setup`: a guided first run. It explains and links the 5 Google Cloud steps, saves the downloaded
  client file (0600), signs you in, checks the connection with one read-only call, asks about SubQ (with what is
  sent and kept) and the footer, and prints the config for Claude Code, Codex CLI, Claude Desktop and Cursor.
  Every step has a flag for non-interactive use; `--check`, `--guide`, `--print-config`, `--explain-subq`.
- `gchat-mcp setup --agent-prompt`: prints a setup prompt for an AI assistant and copies it to the clipboard.
- `google-chat-mcp` command (same as `gchat-mcp`), so `uvx google-chat-mcp` works.
- README quick start with two paths (assistant-led and manual), a hero illustration and setup diagrams.

### Changed
- `setup` prints the full path of the command for Claude Code and Codex too, so it also works in apps that run them
  without your shell's `PATH`, and has a choice for such apps (`--for agent-app`).
- The package is published as `google-chat-mcp` (`gchat-mcp` is taken on PyPI); the command stays `gchat-mcp`.
- MIT license.
- Times use the local zone by default (`GCHAT_MCP_TZ`), not a hard-coded zone.
- Optional message footer, off by default (`inbox_settings(footer=...)` or `GCHAT_MCP_FOOTER`).
- `login` stops after 10 minutes and every sign-in failure says what to do next.
- `watch` retries network blips in seconds, not minutes.

## [0.2.0]
### Added
- Inbox triage and watching: `inbox_triage`, `inbox_wait`, `inbox_settings`, the `gchat://inbox/needs-reply`
  resource, and the `gchat-mcp watch` command that prints one JSON line per new item.
- Optional SubQ Snap classification (off unless a SubQ key is configured).
- `send_file`, mentions (including `@all`), read state (`mark_read`, `mark_unread`, thread markers),
  `start_conversation`, `edit_message`, `delete_message`, `react` and `list_reactions`.
- Short message ids in every message line.

### Fixed
- DM and group-chat replies chain under the target message.
- Thread read state and edit read-back.

## [0.1.0]
### Added
- Read tools: `find_conversations`, `read_conversation`, `search_messages`, `unread`, `needs_reply`,
  `get_attachment`; `send_message` and `add_reaction`; `gchat-mcp login`.
