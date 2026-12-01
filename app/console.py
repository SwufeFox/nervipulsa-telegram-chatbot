"""The interactive front end: a fixed prompt, completion, and a log that cannot
eat what you are typing.

Why this exists rather than a bare `input()` loop: a running bot writes logs
constantly, and a plain `readline()` shares its line with them. The prompt is
redrawn wherever the last log line stopped, half-typed text gets interleaved
with a status block, and there is no way to discover a command's name or its
arguments without reading the source. That is a worse experience than not
having a console at all - which is why half of what this module contains is not
about commands.

Design:

* `Console` still owns every command and stays synchronous, so it is testable
  without a terminal (that is what the existing tests drive).
* `InteractiveConsole` is the terminal layer: prompt_toolkit draws the prompt at
  the bottom, reserves the lines it needs, and repaints after each log line.
  Logs are written through `prompt_toolkit`'s own output, never with `print`,
  so they cannot land in the middle of the input line.
* Completion is generated from the same tables the dispatcher uses, so a
  command that exists is a command that completes. Argument completion is
  offered where the value is finite (on/off, known chat ids).
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from typing import Any, Callable, Iterable, Sequence

from . import logwatch
from .memory import MAX_RECALL_RESULTS

# The exact shape `logwatch.scope()` renders. Parsing our own format is safe
# because these strings are built in one place; relying on it for user input
# would not be.
_SCOPE = re.compile(r"chat:(-?\d+)\(([a-z]+)\)(?:/topic:(\d+))?")

_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
_RESET = "\x1b[0m"


def parse_scope(text: str) -> tuple[int, int | None, str] | None:
    """Pull a scope out of a formatted log line."""
    match = _SCOPE.search(text)
    if match is None:
        return None
    chat_id = int(match.group(1))
    kind = match.group(2)
    topic = match.group(3)
    return chat_id, (int(topic) if topic is not None else None), kind


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _clip(text: Any, limit: int = 60) -> str:
    flat = " ".join(logwatch.redact(str(text or "")).split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "…"


class LiveFeed(logging.Handler):
    """Mirrors log records to the console, filtered to one scope on demand."""

    def __init__(self, console: "Console") -> None:
        super().__init__(level=logging.INFO)
        self._console = console

    def emit(self, record: logging.LogRecord) -> None:
        try:
            console = self._console
            message = record.getMessage()
            scope = parse_scope(message)
            if console.watching is not None:
                if scope is None:
                    return
                chat_id, topic_id, _kind = scope
                if (chat_id, topic_id) != console.watching:
                    return
            elif console.quiet_unfocused and scope is not None:
                # Quiet mode keeps the status blocks and startup lines and
                # drops per-conversation chatter.
                return
            sink = console._live_writer
            text = f"{_DIM}{time.strftime('%H:%M:%S')}{_RESET} {message}"
            if sink is not None:
                sink(text)
            else:
                self._console.write(text)
        except Exception:  # a broken feed must not kill logging
            self.handleError(record)


class Console:
    """A REPL bound to the running bot.

    `bot` needs `store`, `chat_kinds`, `stats`, `config`, and optionally
    `pause`/`resume`/`diagnostics`; anything missing degrades to a message
    instead of an exception.
    """

    HELP = [
        ("help", "list every command"),
        ("status", "whole-bot snapshot: backlog, in-flight turns, budget usage"),
        ("chats", "every known conversation, with pending and delivered counts"),
        ("watch <chat> [topic]", "show only that conversation's live events"),
        ("unwatch", "stop filtering (show everything again)"),
        ("quiet on|off", "hide per-conversation events, keep status lines"),
        ("tail [n]", "recent stored messages for the watched conversation"),
        ("queue [n]", "pending observations, oldest first, with age"),
        ("actions [n]", "recent send intents and how they ended"),
        ("turns", "workflow turns still running"),
        ("waits [n]", "active agent waits, with their purpose and deadline"),
        ("intents [n]", "open commitments, source messages, owners, and linked waits"),
        ("memories [n]", "sourced memories and interests in the watched conversation"),
        ("memory <id>", "a watched memory's evidence, current status, and revisions"),
        ("history [n]", "accepted conversation observations in the watched scope"),
        ("stats", "counters since start"),
        ("pause", "hold new sends while recording messages"),
        ("resume", "resume delivery of eligible replies"),
        ("quit", "shut down cleanly"),
    ]

    def __init__(self, *, bot: Any, config: Any, stream: Any = None,
                 level: int = logging.INFO) -> None:
        self.bot = bot
        self.config = config
        self.stream = stream or sys.stdout
        self.watching: tuple[int, int | None] | None = None
        # Off by default: the console mirrors the log until asked to be quiet.
        # A monitor that silently drops lines is worse than a noisy one.
        self.quiet_unfocused = False
        self._feed = LiveFeed(self)
        self._feed.setLevel(level)
        self._muted: list[tuple[logging.Handler, int]] = []
        self._closed = False
        self._stop: asyncio.Event | None = None
        self._live_writer: Callable[[str], None] | None = None
        self._colour = self._supports_colour()

    # -- output ------------------------------------------------------------

    def _supports_colour(self) -> bool:
        try:
            return bool(self.stream.isatty())
        except Exception:
            return False

    def write(self, text: str = "") -> None:
        if self._closed:
            return
        if not self._colour:
            text = text.replace(_DIM, "").replace(_BOLD, "").replace(_RESET, "")
        try:
            self.stream.write(text + "\n")
            self.stream.flush()
        except Exception:
            self._closed = True

    def attach(self) -> None:
        """Start mirroring the log, without printing every line twice.

        `logging.basicConfig` already sends INFO to stdout. The console feed
        prints the same records in a more readable shape, so the base handler
        is raised to WARNING while attached: warnings and errors still reach
        it - and a traceback stays intact - while the routine chatter comes
        from the feed only.
        """
        root = logging.getLogger()
        root.addHandler(self._feed)
        for handler in root.handlers:
            if handler is self._feed:
                continue
            self._muted.append((handler, handler.level))
            if handler.level < logging.WARNING or handler.level == logging.NOTSET:
                handler.setLevel(logging.WARNING)

    def detach(self) -> None:
        logging.getLogger().removeHandler(self._feed)
        for handler, level in self._muted:
            handler.setLevel(level)
        self._muted.clear()
        self._closed = True

    # -- lifecycle ---------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Read commands until EOF or `quit`.

        A real terminal gets prompt_toolkit's fixed prompt, completion and
        repaint-safe logs. A pipe or test gets the plain reader so redirected
        stdin keeps its existing behavior.
        """
        self._stop = stop
        self.attach()
        try:
            if self._interactive():
                self.write(f"{_BOLD}console ready{_RESET} — Tab completes, Up/Down recalls,"
                           " 'help' lists commands")
                await _run_interactive(self, stop)
                return
            self.write(f"{_BOLD}console ready{_RESET} — 'help' for commands, "
                       "'watch <chat_id>' to follow one conversation")
            while not stop.is_set():
                try:
                    line = await asyncio.to_thread(sys.stdin.readline)
                except (OSError, ValueError):
                    break
                if line == "":  # EOF: no interactive terminal
                    break
                self.dispatch(line)
                if stop.is_set():
                    break
        finally:
            self.detach()

    def _interactive(self) -> bool:
        try:
            return bool(sys.stdin.isatty() and self.stream.isatty())
        except Exception:
            return False

    def dispatch(self, line: str) -> None:
        """Run one input line, reporting errors instead of raising."""
        line = line.strip()
        if not line:
            return
        try:
            self.handle(line)
        except Exception as exc:  # never let a typo kill the bot
            self.write(f"error: {type(exc).__name__}: {exc}")

    def handle(self, line: str) -> None:
        """Dispatch one command. Kept synchronous so tests can call it."""
        parts = line.split()
        command = parts[0].lstrip("/").lower()
        args = parts[1:]
        handler = getattr(self, f"cmd_{command}", None)
        if handler is None:
            self.write(f"unknown command {command!r}; try 'help'")
            return
        output = handler(args)
        if output is None:
            return
        for row in output:
            self.write(row)

    # -- completion --------------------------------------------------------

    def command_names(self) -> list[str]:
        """Every dispatchable command, from the dispatcher itself.

        Derived rather than listed twice: a `HELP` entry that no longer has a
        `cmd_*` (or a `cmd_*` missing from HELP) would otherwise complete into
        an error or be undiscoverable.
        """
        return sorted(name[4:] for name in dir(self)
                      if name.startswith("cmd_") and callable(getattr(self, name)))

    def argument_choices(self, command: str) -> list[str]:
        """Finite argument values worth completing, for one command."""
        if command == "quiet":
            return ["on", "off"]
        if command == "watch":
            return [str(chat_id) for chat_id in self._kinds()]
        return []

    def help_for(self, command: str) -> str:
        for name, description in self.HELP:
            if name.split()[0] == command:
                return description
        return ""

    # -- helpers -----------------------------------------------------------

    @property
    def store(self) -> Any:
        return getattr(self.bot, "store", None)

    def _kinds(self) -> dict[int, str]:
        return getattr(self.bot, "chat_kinds", {}) or {}

    def _label(self, chat_id: int, topic_id: int | None) -> str:
        return logwatch.scope(chat_id, topic_id, self._kinds().get(chat_id))

    def _limits(self) -> dict[str, Any]:
        return {
            "max_activations_per_hour": getattr(self.config, "max_activations_per_hour", "?"),
            "max_actions_per_hour": getattr(self.config, "max_actions_per_hour", "?"),
        }

    @staticmethod
    def _int(value: str, *, default: int | None = None) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _limit(self, args: Sequence[str], *, default: int, ceiling: int = 200) -> int:
        """Optional numeric argument, clamped. Missing or nonsense keeps `default`."""
        value = self._int(args[0], default=default) if args else default
        return max(1, min(ceiling, int(value or default)))

    # -- commands ----------------------------------------------------------

    def cmd_help(self, args: Sequence[str]) -> Iterable[str]:
        width = max(len(name) for name, _ in self.HELP)
        return [f"  {name.ljust(width)}  {description}"
                for name, description in self.HELP]

    def cmd_status(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        snapshot = logwatch.status_snapshot(self.store)
        lines = logwatch.status_lines(snapshot, kinds=self._kinds(),
                                      limits=self._limits())
        extra = []
        paused = getattr(getattr(self.bot, "stats", None), "paused", None)
        if paused is not None:
            extra.append(f"  paused={paused} watching={self._watching_label()}")
        # What the agent is currently waiting for is part of "where do we
        # stand": a silent bot with an armed timer is behaving correctly, and
        # that looks identical to one that is stuck unless it is shown.
        armed = self.store._query(
            "SELECT chat_id, topic_id, kind, purpose, due_at, expires_at"
            " FROM agent_waits WHERE status = 'active' ORDER BY created_at")
        now = time.time()
        for row in armed:
            deadline = row["due_at"] or row["expires_at"]
            when = (f"due in {_age(float(deadline) - now)}" if deadline
                    else "no deadline")
            extra.append(f"  waiting {self._label(int(row['chat_id']), row['topic_id'])}"
                         f" {row['kind']} {when}: {_clip(row['purpose'], 40)}")
        return list(lines) + extra

    def cmd_chats(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        snapshot = logwatch.status_snapshot(self.store)
        if not snapshot["scopes"]:
            return ["no conversations seen yet"]
        return [line for line in
                logwatch.status_lines(snapshot, kinds=self._kinds(),
                                      limits=self._limits())[1:]]

    def _watching_label(self) -> str:
        if self.watching is None:
            return "all"
        return self._label(*self.watching)

    def cmd_watch(self, args: Sequence[str]) -> Iterable[str]:
        if not args:
            return [f"watching: {self._watching_label()}",
                    "usage: watch <chat_id> [topic_id]"]
        chat_id = self._int(args[0])
        if chat_id is None:
            return [f"not a chat id: {args[0]!r}"]
        topic_id = self._int(args[1]) if len(args) > 1 else None
        self.watching = (chat_id, topic_id)
        output = [f"watching {self._label(chat_id, topic_id)} — "
                  "'unwatch' to see everything again"]
        if self.store is not None:
            known_in_status = any(
                int(scope["chat_id"]) == chat_id
                for scope in logwatch.status_snapshot(self.store)["scopes"]
            )
            known_in_messages = bool(self.store._query(
                "SELECT 1 FROM messages WHERE chat_id = ? LIMIT 1", (chat_id,)
            ))
            if not known_in_status and not known_in_messages:
                output.append("no activity recorded yet for this chat; "
                              "use 'chats' to see observed IDs")
        return output

    def cmd_unwatch(self, args: Sequence[str]) -> Iterable[str]:
        self.watching = None
        return ["watching: all"]

    def cmd_quiet(self, args: Sequence[str]) -> Iterable[str]:
        choice = (args[0].lower() if args else "on")
        if choice in {"off", "0", "false", "no"}:
            self.quiet_unfocused = False
        elif choice in {"on", "1", "true", "yes"}:
            self.quiet_unfocused = True
        else:
            return [f"usage: quiet on|off (currently {'on' if self.quiet_unfocused else 'off'})"]
        return [f"quiet: {'on' if self.quiet_unfocused else 'off'}"]

    def cmd_tail(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        limit = self._int(args[0], default=15) if args else 15
        limit = max(1, min(200, int(limit or 15)))
        if self.watching is None:
            rows = self.store._query(
                "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,))
        else:
            chat_id, topic_id = self.watching
            rows = self.store._query(
                "SELECT * FROM messages WHERE chat_id = ? AND topic_id IS ?"
                " ORDER BY created_at DESC LIMIT ?", (chat_id, topic_id, limit))
        if not rows:
            return ["no stored messages"]
        now = time.time()
        out = []
        for row in reversed(rows):
            who = row["sender_label"]
            if row["is_bot"]:
                who = f"{who}*"
            out.append(f"  {_age(now - float(row['created_at'])):>5}  "
                       f"{self._label(int(row['chat_id']), row['topic_id'])}  "
                       f"{who}: {_clip(row['text'])}")
        return out

    def cmd_queue(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        limit = self._limit(args, default=20)
        import json

        where = " WHERE o.sequence > COALESCE(c.last_processed, 0)"
        scope = self.watching or ()
        if scope:
            where += " AND o.chat_id = ? AND o.topic_id IS ?"
        rows = self.store._query(
            "SELECT o.* FROM observation_events o"
            " LEFT JOIN observation_cursors c"
            "   ON c.chat_id = o.chat_id AND c.topic_id IS o.topic_id"
            + where + " ORDER BY o.sequence LIMIT ?", (*scope, limit),
        )
        if not rows:
            return ["queue empty"]
        now = time.time()
        out = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            moment = payload.get("created_at") or payload.get("date") or row["received_at"]
            kind = row["kind"]
            text = payload.get("text") or (payload.get("media") or {}).get("hint") or ""
            out.append(f"  seq={row['sequence']:<5} {_age(now - float(moment)):>5}  "
                       f"{self._label(int(row['chat_id']), row['topic_id'])}  "
                       f"{kind} {payload.get('sender_label') or '?'}: {_clip(text)}")
        return out

    def cmd_actions(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        limit = self._limit(args, default=15)
        rows = self.store.recent_actions(scope=self.watching, limit=limit)
        if not rows:
            return ["no send intents yet"]
        now = time.time()
        out = []
        for row in reversed(rows):
            error = row["error"] or ""
            out.append(f"  {_age(now - float(row['created_at'])):>5}  "
                       f"{str(row['status']):<9} "
                       f"{self._label(int(row['chat_id']), row['topic_id'])}  "
                       f"{_clip(row['text'], 40)}"
                       + (f"  [{_clip(error, 50)}]" if error else "")
                       + (f"  memory={row['memory_id']}@{row['memory_revision']}"
                          if row["memory_id"] else ""))
        return out

    def cmd_turns(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        rows = self.store.running_workflows()
        if not rows:
            return ["no turn in flight"]
        now = time.time()
        return [f"  {row['workflow_id']} "
                f"{self._label(int(row['chat_id']), row['topic_id'])} "
                f"seq={row['first_sequence']}-{row['last_sequence']} "
                f"age={_age(now - float(row['created_at']))}"
                for row in rows]

    def cmd_intents(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        where = " WHERE i.status = 'open'"
        params: list[Any] = []
        if self.watching is not None:
            where += " AND i.chat_id = ? AND i.topic_id IS ?"
            params.extend(self.watching)
        params.append(self._limit(args, default=20))
        rows = self.store._query(
            "SELECT i.*, (SELECT COUNT(*) FROM agent_waits w"
            " WHERE w.intent_id = i.intent_id AND w.status = 'active') AS waits"
            " FROM agent_intents i" + where +
            " ORDER BY i.created_at, i.intent_id LIMIT ?", params,
        )
        if not rows:
            return ["no open commitments"]
        out = []
        for row in rows:
            anchor = (f"message:{row['anchor_message_id']}"
                      if row["anchor_message_id"] is not None else "source:unrecorded")
            owner = row["owner_id"] if row["owner_id"] is not None else "unrecorded"
            out.append(
                f"  {row['intent_id']} {self._label(int(row['chat_id']), row['topic_id'])} "
                f"{anchor} owner={owner} waits={row['waits']}  {_clip(row['goal'], 80)}"
            )
        return out

    def cmd_memories(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        if self.watching is None:
            return ["watch <chat_id> [topic_id] before inspecting memories"]
        memories = self.store.recall_memories(
            *self.watching, limit=self._limit(args, default=10, ceiling=MAX_RECALL_RESULTS),
        )
        if not memories:
            return ["no active memories in the watched conversation"]
        return [
            f"  {memory['memory_id']} r{memory['revision']} {memory['kind']} "
            f"{memory['certainty']}"
            + (" needs_review" if memory["needs_review"] else "")
            + f" people={','.join(map(str, memory['person_ids'])) or 'self/context'}  "
            + _clip(memory["summary"], 100)
            for memory in memories
        ]

    def cmd_memory(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        if self.watching is None:
            return ["watch <chat_id> [topic_id] before inspecting a memory"]
        if len(args) != 1:
            return ["usage: memory <id>"]
        memory = self.store.get_memory(
            args[0], chat_id=self.watching[0], topic_id=self.watching[1], include_inactive=True,
        )
        if memory is None:
            return ["no memory with that ID in the watched conversation"]
        out = [
            f"  {memory['memory_id']} r{memory['revision']} {memory['status']} "
            f"{memory['kind']} {memory['certainty']}"
            + (" needs_review" if memory["needs_review"] else ""),
            f"  {memory['summary']}",
            f"  people={','.join(map(str, memory['person_ids'])) or 'self/context'} "
            f"tags={','.join(memory['tags']) or '-'} expires_at={memory['expires_at']}",
        ]
        for source in memory["sources"]:
            out.append(
                f"  source seq={source['sequence']} {source['type']} "
                f"message={source['message_id']} sender={source['sender_id']}  "
                + _clip(source["text"], 240)
                + (" [excerpt]" if source["truncated"] else "")
            )
        for revision in self.store.memory_history(
                args[0], chat_id=self.watching[0], topic_id=self.watching[1])[-5:]:
            out.append(
                f"  revision {revision['revision']} {revision['status']}: "
                + _clip(revision["summary"], 100)
            )
        return out

    def cmd_history(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        if self.watching is None:
            return ["watch <chat_id> [topic_id] before inspecting history"]
        through = self.store._query(
            "SELECT COALESCE(MAX(sequence), 0) AS sequence FROM observation_events"
            " WHERE chat_id = ? AND topic_id IS ?", self.watching,
        )[0]["sequence"]
        events = self.store.read_history(
            *self.watching, observed_through=int(through),
            limit=self._limit(args, default=10, ceiling=MAX_RECALL_RESULTS),
        )
        if not events:
            return ["no accepted conversation history in the watched scope"]
        return [
            f"  seq={event['sequence']} {event['type']} "
            f"message={event['payload'].get('message_id')} "
            f"sender={event['payload'].get('sender_id', 'anonymous/system')}  "
            + _clip(str(event["payload"].get("text") or event["payload"].get("reply_text") or ""), 100)
            for event in events
        ]

    def cmd_waits(self, args: Sequence[str]) -> Iterable[str]:
        if self.store is None:
            return ["no store attached"]
        scope = self.watching or ()
        where = " AND chat_id = ? AND topic_id IS ?" if scope else ""
        limit = " LIMIT ?" if args else ""
        params = (*scope, self._limit(args, default=20)) if args else scope
        rows = self.store._query(
            "SELECT * FROM agent_waits WHERE status = 'active'" + where
            + " ORDER BY created_at" + limit, params,
        )
        if not rows:
            return ["no active waits"]
        now = time.time()
        out = []
        for row in rows:
            due = row["due_at"] or row["expires_at"]
            when = f"due in {_age(float(due) - now)}" if due else "no deadline"
            out.append(f"  {self._label(int(row['chat_id']), row['topic_id'])}  "
                       f"{row['kind']}  {when}  {_clip(row['purpose'], 40)}"
                       + (f"  intent={row['intent_id']}" if row["intent_id"] else "")
                       + (f"  memory={row['memory_id']}" if row["memory_id"] else ""))
        return out

    def cmd_stats(self, args: Sequence[str]) -> Iterable[str]:
        stats = getattr(self.bot, "stats", None)
        if stats is None or not hasattr(stats, "as_dict"):
            return ["no stats available"]
        data = stats.as_dict()
        total = data.pop("total", {})
        out = [f"  {key}: {value}" for key, value in data.items()]
        if total:
            non_zero = {k: v for k, v in total.items() if v}
            out.append(f"  totals: {non_zero}")
        return out

    def cmd_pause(self, args: Sequence[str]) -> Iterable[str]:
        if not hasattr(self.bot, "pause"):
            return ["this bot cannot be paused"]
        self.bot.pause()
        return ["delivery paused: still recording messages"]

    def cmd_resume(self, args: Sequence[str]) -> Iterable[str]:
        if not hasattr(self.bot, "resume"):
            return ["this bot cannot be resumed"]
        self.bot.resume()
        return ["resumed"]

    def cmd_quit(self, args: Sequence[str]) -> Iterable[str]:
        if self._stop is not None:
            self._stop.set()
        return ["shutting down"]

# -- terminal layer ----------------------------------------------------------
#
# Everything below needs a real terminal. It is deliberately kept out of
# `Console` so the command objects stay import-safe and testable without one.
#
# Threading note, because it is the whole difficulty here: a bot writes logs
# from its own thread while the user types. The naive fix - `input()` in a
# worker thread plus `print()` for logs - is what this replaces, and it fails
# because both write to the same line. `prompt_toolkit` solves it, but only if
# the prompt runs on the *same* event loop that does the logging: its stdout
# proxy schedules writes onto the loop that was active when it was created, so
# building it in another thread would send terminal writes to a loop nobody is
# running. So the prompt is an asyncio task on the bot's loop, and log lines are
# handed to the prompt application's own output.


async def _run_interactive(console: "Console", stop: asyncio.Event) -> None:
    """Run the prompt as a task on the caller's loop, not in a thread."""
    await _PromptDriver(console).run(stop)


class _PromptDriver:
    """Owns the prompt session and the log sink while it is active.

    Threading is the whole difficulty here. Log records arrive from the bot's
    worker threads while the user is typing, and both write to one terminal
    line. `StdoutProxy` solves it - it prints above the prompt and asks the
    renderer to redraw the input - but only when writes are scheduled onto the
    loop the prompt is running on. So the prompt is a task on the bot's own
    loop, and log output goes through a proxy created on that same loop.
    """

    def __init__(self, console: "Console") -> None:
        self.console = console

    async def run(self, stop: asyncio.Event) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import ANSI
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.patch_stdout import patch_stdout

        history = _history_path()
        history.parent.mkdir(parents=True, exist_ok=True)
        session: Any = PromptSession(
            completer=_completer(self.console),
            history=FileHistory(str(history)),
            complete_while_typing=False,
            enable_history_search=True,
        )
        self.console._live_writer = self.write

        async def pump() -> None:
            while not stop.is_set():
                try:
                    line = await session.prompt_async(
                        ANSI(f"{_BOLD}>{_RESET} "),
                        bottom_toolbar=_toolbar(self.console))
                except (EOFError, KeyboardInterrupt):
                    stop.set()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # A terminal that cannot be driven (no console handle, a
                    # pty that closed) must not take the bot down with it.
                    self.console.write(f"console disabled: {type(exc).__name__}")
                    return
                self.console.dispatch(line)

        prompt_task = asyncio.create_task(pump())
        stop_task = asyncio.create_task(stop.wait())
        try:
            # patch_stdout's proxy is documented as safe to write from other
            # threads. It schedules output onto this loop and redraws the prompt.
            with patch_stdout(raw=True):
                await asyncio.wait(
                    (prompt_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (prompt_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(prompt_task, stop_task, return_exceptions=True)
            self.console._live_writer = None

    def write(self, text: str) -> None:
        """Write through prompt_toolkit's thread-safe stdout proxy."""
        if not self.console._colour:
            text = text.replace(_DIM, "").replace(_BOLD, "").replace(_RESET, "")
        try:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except Exception:
            pass


def _completer(console: "Console") -> Any:
    from prompt_toolkit.completion import Completer, Completion

    class CommandCompleter(Completer):
        """Completes commands, then their arguments, from the live state."""

        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            parts = text.split(" ")
            if len(parts) == 1:
                stem = parts[0].lstrip("/").lower()
                for name in console.command_names():
                    if name.startswith(stem):
                        yield Completion(name, start_position=-len(parts[0]),
                                         display_meta=console.help_for(name))
                return
            command = parts[0].lstrip("/").lower()
            stem = parts[-1]
            for value in console.argument_choices(command):
                if value.startswith(stem):
                    yield Completion(value, start_position=-len(stem))

    return CommandCompleter()


def _toolbar(console: "Console") -> Any:
    """A one-line state strip under the prompt: what you are watching, paused."""
    def render() -> str:
        parts = [f"watching={console._watching_label()}"]
        paused = getattr(getattr(console.bot, "stats", None), "paused", None)
        if paused is not None:
            parts.append("PAUSED" if paused else "live")
        if console.quiet_unfocused:
            parts.append("quiet")
        parts.append("Tab: complete  \u2191\u2193: history  Ctrl+D: quit")
        return "  ".join(parts)
    return render


def _history_path() -> Any:
    from pathlib import Path

    return Path.home() / ".nervipulsa-console-history"
