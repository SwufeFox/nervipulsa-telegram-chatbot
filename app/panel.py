"""Full-screen operator views for the running bot."""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from collections import deque
from contextlib import contextmanager
from functools import partial
from textwrap import wrap
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, NamedTuple

from prompt_toolkit.application import Application
from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import TextArea

from . import logwatch
from .console import Console, _age, parse_scope
from .memory import MAX_RECALL_RESULTS

if TYPE_CHECKING:
    from .bot import GroupAgent
    from .config import AppConfig

log = logging.getLogger(__name__)
_PAGES = ("Overview", "Inbox", "Outbox", "Work", "Memory", "Logs")
_SEND_FILTERS = (
    ("All", ()),
    ("Pending / sending", ("pending", "sending")),
    ("Failed / unknown", ("failed", "unknown")),
)
_TOPIC_WIDTH = 32
_WIDE_TERMINAL = 92
_REFRESH_SECONDS = 5.0
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_LOG_TOPIC = re.compile(r"\bchat_id=(-?\d+) topic_id=(None|-?\d+)\b")
_STYLE = Style.from_dict({
    "": "bg:#141f24 #e2ecef",
    "bar": "bg:#1f3139 #e2ecef",
    "brand": "bg:#84d6c8 #141f24 bold",
    "accent": "#84d6c8 bold",
    "muted": "#9bb0ba",
    "warn": "#ffc583 bold",
    "selected": "bg:#1f3139 #84d6c8 bold",
    "search": "bg:#1f3139 #e2ecef",
    "tab": "#9bb0ba",
})
_Scope = tuple[int, int | None]
_Line = tuple[str, str]


class _Row(NamedTuple):
    text: str
    style: str = ""
    key: str | None = None


def _fit(text: str, width: int) -> str:
    if get_cwidth(text) <= width:
        return text
    remaining = max(0, width - 1)
    for index, character in enumerate(text):
        remaining -= get_cwidth(character)
        if remaining < 0:
            return text[:index].rstrip() + "…"
    return text


def _wrap_line(text: str, width: int) -> Iterator[str]:
    for line in wrap(text, width=width, replace_whitespace=False) or [""]:
        if get_cwidth(line) <= width:
            yield line
            continue
        start = column = 0
        for index, character in enumerate(line):
            cells = get_cwidth(character)
            if column + cells > width:
                yield line[start:index]
                start, column = index, 0
            column += cells
        yield line[start:]


def _text(value: str) -> str:
    return _CONTROL.sub(" ", logwatch.redact(value))


class _LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self._entries: deque[tuple[_Scope | None, _Line]] = deque(maxlen=250)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = _text(record.getMessage())
            parsed = parse_scope(message)
            scope = (parsed[0], parsed[1]) if parsed else None
            if scope is None and (match := _LOG_TOPIC.search(message)):
                chat_id, topic_id = match.groups()
                scope = int(chat_id), None if topic_id == "None" else int(topic_id)
            stamp = time.strftime("%H:%M:%S", time.localtime(record.created))
            style = "class:warn" if record.levelno >= logging.WARNING else ""
            self._entries.append((scope, (style, f"{stamp} {record.levelname:<7} {message[:400]}")))
        except Exception:
            # A malformed record must not break the panel or write to its terminal.
            return

    def lines(self, scope: _Scope | None) -> list[_Line]:
        self.acquire()
        try:
            return [line for source, line in self._entries
                    if scope is None or source is None or source == scope]
        finally:
            self.release()


@contextmanager
def _capture_terminal_logs(feed: _LogBuffer) -> Iterator[None]:
    root = logging.getLogger()
    terminal_handlers = [handler for handler in root.handlers
                         if isinstance(handler, logging.StreamHandler)
                         and (handler.stream is sys.stdout or handler.stream is sys.stderr)]

    def suppress_terminal_output(_record: logging.LogRecord) -> bool:
        return False

    root.addHandler(feed)
    for handler in terminal_handlers:
        handler.addFilter(suppress_terminal_output)
    try:
        yield
    finally:
        for handler in terminal_handlers:
            handler.removeFilter(suppress_terminal_output)
        root.removeHandler(feed)


class _ScrollPane(FormattedTextControl):
    def __init__(self, text: Callable[[], StyleAndTextTuples],
                 cursor: Callable[[], Point], scroll: Callable[[int], None]) -> None:
        super().__init__(text, focusable=True, get_cursor_position=cursor, show_cursor=False)
        self.scroll = scroll

    def mouse_handler(self, event: MouseEvent):
        if event.event_type == MouseEventType.SCROLL_UP:
            self.scroll(-3)
        elif event.event_type == MouseEventType.SCROLL_DOWN:
            self.scroll(3)
        else:
            return super().mouse_handler(event)
        return None


class _Panel:
    def __init__(self, bot: GroupAgent, config: AppConfig, stop: asyncio.Event) -> None:
        self.bot = bot
        self.config = config
        self.stop = stop
        self.console = Console(bot=bot, config=config)
        self.logs = _LogBuffer()
        self.page = "Overview"
        self.help_from = self.page
        self.send_filter = 0
        self.detail_key: str | None = None
        self.scopes: dict[_Scope, dict[str, Any]] = {}
        self.topic_keys: list[_Scope | None] = [None]
        self.totals: dict[str, int] = {}
        self.rows: list[_Row] = []
        self.topic_row = 0
        self.content_row = 0
        self.follow_logs = True
        self.confirm_stop = False
        self.last_refresh = float("-inf")
        self.updated_at: float | None = None
        self.refresh_error = ""
        self.notice = ""
        self.notice_until = 0.0
        self.columns = 80
        self.height = 24

        self.search = TextArea(multiline=False, wrap_lines=False, focus_on_click=True,
                               prompt=" / ", style="class:search")
        self.search.buffer.on_text_changed += self._filter_topics
        self.topics = _ScrollPane(self._topic_text, lambda: Point(0, self.topic_row),
                                  partial(self._scroll, topics=True))
        self.content = _ScrollPane(self._content_text, self._content_cursor,
                                   partial(self._scroll, topics=False))
        self.topic_window = Window(self.topics, always_hide_cursor=True)
        self.content_window = Window(self.content, wrap_lines=True, always_hide_cursor=True)
        wide = Condition(lambda: self.columns >= _WIDE_TERMINAL)
        topic_focus = Condition(self._topics_focused)
        topic_pane = HSplit([
            Window(FormattedTextControl(self._topic_heading), height=1, style="class:bar"),
            ConditionalContainer(self.search, filter=topic_focus),
            self.topic_window,
        ], width=lambda: Dimension.exact(_TOPIC_WIDTH) if wide() else Dimension())
        content_pane = HSplit([
            Window(FormattedTextControl(self._heading), height=1, style="class:bar"),
            ConditionalContainer(
                Window(FormattedTextControl(self._outbox_filters), height=1),
                filter=Condition(lambda: self.page == "Outbox" and self.detail_key is None),
            ),
            self.content_window,
        ])
        layout = Layout(HSplit([
            Window(FormattedTextControl(self._header), height=1, style="class:bar"),
            Window(FormattedTextControl(self._metrics), height=1),
            Window(FormattedTextControl(self._tabs), height=1),
            VSplit([
                ConditionalContainer(topic_pane, filter=wide | topic_focus),
                ConditionalContainer(Window(width=1, char="│", style="class:muted"), filter=wide),
                ConditionalContainer(content_pane, filter=wide | ~topic_focus),
            ]),
            ConditionalContainer(
                Window(FormattedTextControl(self._status_line), height=1),
                filter=Condition(lambda: self.height >= 12),
            ),
            Window(FormattedTextControl(self._footer), height=1, style="class:bar"),
        ]), focused_element=self.content)
        self.app: Application[None] = Application(
            layout=layout, full_screen=True, style=_STYLE, key_bindings=self._keys(),
            before_render=self._before_render, refresh_interval=1.0, mouse_support=True,
        )

    def _search_focused(self) -> bool:
        return self.app.layout.has_focus(self.search.control)

    def _topics_focused(self) -> bool:
        return self.app.layout.has_focus(self.topics) or self._search_focused()

    def _button(self, text: str, action: Callable[[], None], *,
                style: str = "class:accent", confirmation: bool = False) -> tuple[
                    str, str, Callable[[MouseEvent], Any]
                ]:
        def click(event: MouseEvent):
            if (self.confirm_stop == confirmation and event.event_type == MouseEventType.MOUSE_UP
                    and event.button in (MouseButton.LEFT, MouseButton.UNKNOWN)):
                action()
                self.app.invalidate()
                return None
            return NotImplemented

        return style, text, click

    def _header(self) -> list[_Line]:
        paused = self.bot.stats.paused
        identity = self.config.bot_name
        if self.config.bot_username:
            identity += f" @{self.config.bot_username}"
        mode = ("class:warn", "  Dry run") if self.config.dry_run else ("class:accent", "  Live")
        return [
            ("class:brand", " Nervipulsa "), mode,
            ("class:warn" if paused else "", "   Sends paused" if paused else "   Sends enabled"),
            ("class:muted", f"   {_text(identity)}"),
        ]

    def _metrics(self) -> StyleAndTextTuples:
        if not self.totals:
            return [("class:muted", " Status unavailable")]
        scope = self.console.watching
        counts = self.scopes[scope] if scope is not None else self.totals
        working = int(counts["running"] is not None) if scope is not None else counts["running"]
        return [
            self._button(f" Inbox {counts['pending']} ", partial(self._select_page, "Inbox")),
            ("class:muted", f"  Active {working}  "),
            self._button(f" Pending sends {counts['pending_actions']} ",
                         partial(self._select_page, "Outbox")),
        ]

    def _tabs(self) -> StyleAndTextTuples:
        if self.columns < 57:
            return [self._button(" ‹ ", partial(self._step_page, -1)),
                    ("class:selected", f" {self.page} "),
                    self._button(" › ", partial(self._step_page, 1)),
                    ("class:muted", "  1–6 views")]
        return [self._button(f" {index} {page} ", partial(self._select_page, page),
                             style="class:selected" if page == self.page else "class:tab")
                for index, page in enumerate(_PAGES, 1)]

    def _topic_parts(self, scope: _Scope | None) -> tuple[str, str]:
        if scope is None:
            return "All topics", ""
        chat_id, topic_id = scope
        title = logwatch.summary(self.bot.chat_titles.get(chat_id), 80) or str(chat_id)
        return _text(title), f" / #{topic_id}" if topic_id is not None else ""

    def _topic_name(self, scope: _Scope | None) -> str:
        name, suffix = self._topic_parts(scope)
        return name + suffix

    def _topic_heading(self) -> StyleAndTextTuples:
        return [("class:accent" if self._topics_focused() else "", " Topics   "),
                self._button("/ Find", partial(self._show_topics, search=True))]

    def _topic_text(self) -> StyleAndTextTuples:
        if not self.topic_keys:
            return [("class:muted", " No matching topics. Clear the search or press Esc.")]
        width = _TOPIC_WIDTH if self.columns >= _WIDE_TERMINAL else self.columns
        fragments: StyleAndTextTuples = []
        for index, scope in enumerate(self.topic_keys):
            name, suffix = self._topic_parts(scope)
            pending = self.scopes[scope]["pending"] if scope is not None else 0
            if pending:
                suffix += f"   {pending} queued"
            marker = "› " if scope == self.console.watching else "  "
            text = marker + _fit(name, max(2, width - get_cwidth(marker + suffix))) + suffix
            selected = index == self.topic_row and self._topics_focused()
            fragments.append(self._button(text + "\n", partial(self._select_scope, scope),
                                          style="class:selected" if selected else ""))
        return fragments

    def _heading(self) -> StyleAndTextTuples:
        name = _fit(self._topic_name(self.console.watching), max(10, self._content_width() - 29))
        scope_link = self._button(f"  {name}  ▾", self._show_topics, style="class:muted")
        if self.detail_key is not None:
            return [self._button(f" ‹ {self.page} ", self._close_detail), ("", " Details "), scope_link]
        following = "  Following" if self.follow_logs else "  Paused · End follows"
        return [("class:accent", f" {self.page}"), scope_link,
                ("class:muted", following if self.page == "Logs" else "")]

    def _outbox_filters(self) -> StyleAndTextTuples:
        return [self._button(f" {title} ", partial(self._set_send_filter, index),
                             style="class:selected" if index == self.send_filter else "class:tab")
                for index, (title, _) in enumerate(_SEND_FILTERS)]

    def _status_line(self) -> list[_Line]:
        if self.refresh_error:
            return [("class:warn", " " + self.refresh_error)]
        if time.monotonic() < self.notice_until:
            return [("class:accent", " " + self.notice)]
        if self.updated_at is None:
            return []
        stamp = time.strftime("%H:%M:%S", time.localtime(self.updated_at))
        return [("class:muted", f" Updated {stamp}")]

    def _footer(self) -> StyleAndTextTuples:
        if self.confirm_stop:
            return [("class:warn", " Stop the bot?  "),
                    self._button(" y Stop ", self._stop_bot, confirmation=True),
                    self._button(" Esc Keep running ", self._cancel_stop, confirmation=True)]
        if self._topics_focused():
            return [("", " ↑↓ Pick   Enter apply   "), self._button("Esc back", self._leave_topics)]
        if self.detail_key is not None:
            return [self._button(" Esc Back ", self._close_detail), ("", " ↑↓ Scroll")]
        pause = "Resume" if self.bot.stats.paused else "Pause"
        primary = [self._button(" / Find topic ", partial(self._show_topics, search=True)),
                   self._button(f" p {pause} ", self._toggle_sends),
                   self._button(" ? Keys ", self._toggle_help)]
        if self._current_key() is not None:
            primary.insert(0, ("", " Enter details "))
        if self.page == "Outbox":
            primary.append(self._button(" f Filter ", self._cycle_send_filter))
        if self.columns >= 68:
            primary.extend([self._button(" r Refresh ", partial(self._refresh, manual=True)),
                            self._button(" q Stop ", self._confirm_shutdown)])
        return primary

    def _content_text(self) -> StyleAndTextTuples:
        fragments: StyleAndTextTuples = []
        cursor = self._content_cursor().y
        for index, row in enumerate(self.rows):
            text = _text(row.text)
            if row.key is None:
                fragments.append((row.style, f" {text}\n"))
                continue
            selected = index == cursor and not self._topics_focused()
            marker = "› " if selected else "  "
            style = f"class:selected {row.style}" if selected else row.style
            fragments.append(self._button(f"{marker}{text}\n", partial(self._open_detail, row.key),
                                          style=style))
        return fragments

    def _content_cursor(self) -> Point:
        last = max(0, len(self.rows) - 1)
        row = last if self.page == "Logs" and self.follow_logs else min(self.content_row, last)
        return Point(0, row)

    def _content_width(self) -> int:
        return self.columns - (_TOPIC_WIDTH + 1 if self.columns >= _WIDE_TERMINAL else 0)

    def _overview(self) -> list[_Row]:
        if self.console.watching is not None:
            entry = self.scopes[self.console.watching]
            running = entry["running"]
            pending = entry["pending"]
            age = _age(entry["oldest_age"])
            return [
                _Row("Scheduling", "class:accent"),
                _Row(f"Waiting observations  {pending}" + (f"   Oldest {age}" if pending else "")),
                _Row(f"Workflow {running['workflow_id']}   Age {_age(running['age'])}"
                     if running else "No workflow in flight"),
                _Row(""),
                _Row("Hourly usage for this chat", "class:accent"),
                _Row(f"Activations  {entry['activations']} / {self.config.max_activations_per_hour}"),
                _Row(f"Sends counted  {entry['delivered']} / {self.config.max_actions_per_hour}"),
            ]
        stats = self.bot.stats
        loop = self.bot.autonomy
        return [
            _Row("This process", "class:accent"),
            _Row(f"Uptime  {_age(time.time() - stats.started_at)}   Poll cycles  {stats.ticks}"),
            _Row(f"Updates  {stats.total.updates}   Stored messages  {stats.total.messages_stored}"),
            _Row(f"Model calls  {loop.model_calls if loop else stats.total.model_calls}   "
                 f"Sends completed  {(loop.actions_sent if loop else 0) + stats.total.sends_ok}"),
            _Row(f"Errors  {stats.total.errors}", "class:warn" if stats.total.errors else ""),
            _Row(""),
            _Row("Choose a topic to inspect its queue and history." if self.scopes
                 else "Waiting for the first Telegram update.", "class:muted"),
        ]

    def _outbox(self) -> list[_Row]:
        title, statuses = _SEND_FILTERS[self.send_filter]
        scope = self.console.watching
        actions = self.bot.store.recent_actions(scope=scope, statuses=statuses)
        rows = []
        for action in actions:
            when = time.strftime("%H:%M:%S", time.localtime(action["updated_at"]))
            status = action["status"]
            source = "" if scope is not None else f"{self._topic_name((action['chat_id'], action['topic_id']))}  "
            preview = logwatch.summary(action["text"], 64)
            style = "class:warn" if status in ("failed", "unknown") else ""
            rows.append(_Row(f"{status:<9} {when}  {source}{preview}", style, action["action_id"]))
        return rows or [_Row(f"No sends in this view ({title.lower()}).", "class:muted")]

    def _send_detail(self, key: str) -> list[_Row]:
        action = self.bot.store.get_action(key)
        if action is None:
            return [_Row("This send is no longer available.", "class:muted")]
        scope = action["chat_id"], action["topic_id"]
        if self.console.watching is not None and scope != self.console.watching:
            return [_Row("This send is no longer available in this topic.", "class:muted")]
        updated = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(action["updated_at"]))
        rows = [
            _Row(f"{action['status'].capitalize()}   {updated}   Attempts {action['attempts']}", "class:accent"),
            _Row(f"Action {key}   Chat {scope[0]}" + (f"   Topic #{scope[1]}" if scope[1] is not None else "")),
        ]
        for label, field in (("Workflow", "workflow_id"), ("Reply to", "reply_to"),
                             ("Telegram message", "telegram_message_id"), ("Commitment", "intent_id")):
            if action[field] is not None:
                rows.append(_Row(f"{label} {action[field]}"))
        if action["memory_id"] is not None:
            rows.append(_Row(f"Memory {action['memory_id']} r{action['memory_revision']}"))
        if action["error"]:
            rows.extend([_Row(""), _Row("Delivery detail", "class:warn"), _Row(action["error"])])
        rows.extend([_Row(""), _Row("Message", "class:accent"), _Row(action["text"])])
        return rows

    @staticmethod
    def _section(title: str, lines: Iterable[str]) -> list[_Row]:
        return [_Row(title, "class:accent"), *(_Row(line.lstrip()) for line in lines)]

    def _memory_rows(self) -> list[_Row]:
        scope = self.console.watching
        if scope is None:
            return [_Row("Choose a topic to inspect its memories and history. Press / to find one.", "class:muted")]
        rows = [_Row("Active memories", "class:accent")]
        for memory in self.bot.store.recall_memories(*scope, limit=MAX_RECALL_RESULTS):
            label = f"{memory['kind']} r{memory['revision']}"
            if memory["needs_review"]:
                label += " · Needs review"
            preview = logwatch.summary(memory["summary"], 76)
            rows.append(_Row(f"{label}  {preview}", "class:warn" if memory["needs_review"] else "",
                             memory["memory_id"]))
        if len(rows) == 1:
            rows.append(_Row("No active memories.", "class:muted"))
        rows.extend([_Row(""), *self._section("Accepted history", self.console.cmd_history(["10"]))])
        return rows

    def _view_rows(self) -> list[_Row]:
        console = self.console
        if self.detail_key is not None:
            detail = (self._send_detail(self.detail_key) if self.page == "Outbox" else
                      [_Row(line.removeprefix("  ")) for line in console.cmd_memory([self.detail_key])])
            width = max(2, self._content_width() - 1)
            return [_Row(part, row.style) for row in detail for line in row.text.split("\n")
                    for part in _wrap_line(_text(line), width)]
        if self.page == "Overview":
            return self._overview()
        if self.page == "Outbox":
            return self._outbox()
        if self.page == "Memory":
            return self._memory_rows()
        if self.page == "Logs":
            return [_Row(text, style) for style, text in self.logs.lines(console.watching)] or [
                _Row("Waiting for log events.", "class:muted")]
        if self.page == "Inbox":
            return [*self._section("Pending observations", console.cmd_queue(["24"])), _Row(""),
                    *self._section("Recent messages", console.cmd_tail(["15"]))]
        if self.page == "Work":
            return [*self._section("Open commitments", console.cmd_intents(["24"])), _Row(""),
                    *self._section("Active waits", console.cmd_waits(["24"]))]
        return [
            _Row("Navigation", "class:accent"),
            _Row("1–6 or ←/→    Switch views"),
            _Row("/ or Tab      Find a topic or focus the topic list"),
            _Row("↑/↓           Move selection or scroll"),
            _Row("Enter         Select a topic or inspect a send or memory"),
            _Row("Esc           Return to the list or close the topic picker"),
            _Row("PgUp/PgDn     Scroll a page"),
            _Row("Home / End    Jump to start or end. End follows new logs."),
            _Row(""),
            _Row("Controls", "class:accent"),
            _Row("f             Change the outbox filter"),
            _Row("r             Refresh the snapshot"),
            _Row("p             Pause or resume new sends for all topics"),
            _Row("q             Confirm shutdown"),
            _Row("Ctrl+C        Stop the bot"),
        ]

    def _current_key(self) -> str | None:
        return self.rows[self._content_cursor().y].key if self.rows else None

    def _load_view(self, *, keep: str | None = None) -> bool:
        key = keep if keep is not None else self._current_key()
        select_first = not self.rows or key is not None
        try:
            self.rows = self._view_rows()
        except Exception as exc:
            self.rows = [_Row(f"Could not load this view ({type(exc).__name__}). Press r to retry.",
                              "class:warn")]
            self.content_row = 0
            return False
        self.content_row = min(self.content_row, max(0, len(self.rows) - 1))
        if self.detail_key is None and select_first:
            selectable = {row.key: index for index, row in enumerate(self.rows) if row.key is not None}
            if selectable:
                self.content_row = selectable.get(key, next(iter(selectable.values())))
        return True

    def _filter_topics(self, _buffer=None) -> None:
        selected = self.topic_keys[self.topic_row] if self.topic_keys else self.console.watching
        terms = self.search.text.casefold().split()
        self.topic_keys = [None, *self.scopes]
        if terms:
            matches = []
            for scope in self.topic_keys:
                if scope is None:
                    label = "all topics"
                else:
                    chat_id, topic_id = scope
                    title = self.bot.chat_titles.get(chat_id, "")
                    label = f"{title} {chat_id} {f'#{topic_id}' if topic_id is not None else ''}".casefold()
                if all(term in label for term in terms):
                    matches.append(scope)
            self.topic_keys = matches
        self.topic_row = self.topic_keys.index(selected) if selected in self.topic_keys else 0

    def _refresh(self, *, manual: bool = False) -> None:
        self.last_refresh = time.monotonic()
        try:
            snapshot = logwatch.status_snapshot(self.bot.store)
        except Exception as exc:
            self.refresh_error = f"Could not refresh ({type(exc).__name__}). Press r to retry."
            return
        self.totals = snapshot["totals"]
        self.scopes = {(row["chat_id"], row["topic_id"]): row for row in snapshot["scopes"]}
        self.updated_at = snapshot["at"]
        self.refresh_error = ""
        self._filter_topics()
        if self.console.watching is not None and self.console.watching not in self.scopes:
            self.console.watching = None
            self._reset_view()
            self._notify("The selected topic is unavailable. Showing all topics.")
        elif self._load_view() and manual:
            self._notify("Refreshed")

    def _before_render(self, app: Application[None]) -> None:
        size = app.output.get_size()
        resized = size.columns != self.columns
        self.columns, self.height = size.columns, size.rows
        if time.monotonic() - self.last_refresh >= _REFRESH_SECONDS:
            self._refresh()
        elif self.page == "Logs" or (resized and self.detail_key is not None):
            self._load_view()

    def _notify(self, message: str) -> None:
        self.notice = message
        self.notice_until = time.monotonic() + 5.0

    def _show_topics(self, *, search: bool = False) -> None:
        self.app.layout.focus(self.search.control if search else self.topics)

    def _leave_topics(self) -> None:
        self.search.text = ""
        self.topic_row = self.topic_keys.index(self.console.watching)
        self.app.layout.focus(self.content)

    def _select_scope(self, scope: _Scope | None) -> None:
        changed = self.console.watching != scope
        self.console.watching = scope
        self._leave_topics()
        if changed:
            self._reset_view()
            self._notify(f"Showing {self._topic_name(scope)}")

    def _reset_view(self) -> None:
        self.detail_key = None
        self.rows = []
        self.content_row = 0
        self.follow_logs = True
        self._load_view()

    def _select_page(self, page: str) -> None:
        self.page = page
        self._leave_topics()
        self._reset_view()

    def _step_page(self, step: int) -> None:
        current = self.help_from if self.page == "Help" else self.page
        self._select_page(_PAGES[(_PAGES.index(current) + step) % len(_PAGES)])

    def _set_send_filter(self, selected: int) -> None:
        self.send_filter = selected
        self._leave_topics()
        self._reset_view()

    def _cycle_send_filter(self) -> None:
        self._set_send_filter((self.send_filter + 1) % len(_SEND_FILTERS))

    def _open_detail(self, key: str) -> None:
        self.detail_key = key
        self.content_row = 0
        self._leave_topics()
        self._load_view()

    def _close_detail(self) -> None:
        key, self.detail_key = self.detail_key, None
        self.content_row = 0
        self._load_view(keep=key)

    def _scroll(self, delta: int, *, topics: bool) -> None:
        if self.confirm_stop:
            return
        if topics:
            self._show_topics(search=self._search_focused())
            self.topic_row = max(0, min(len(self.topic_keys) - 1, self.topic_row + delta))
            return
        if self._topics_focused():
            self._leave_topics()
        self.content_row = max(0, min(len(self.rows) - 1, self._content_cursor().y + delta))
        self.follow_logs = False

    def _toggle_sends(self) -> None:
        if self.bot.stats.paused:
            self.bot.resume()
            self._notify("Delivery resumed. Pending sends will be checked.")
        else:
            self.bot.pause()
            self._notify("New sends held. Ingest continues.")

    def _toggle_help(self) -> None:
        if self.page == "Help":
            self._select_page(self.help_from)
        else:
            self.help_from = self.page
            self._select_page("Help")

    def _confirm_shutdown(self) -> None:
        self.confirm_stop = True

    def _cancel_stop(self) -> None:
        self.confirm_stop = False

    def _stop_bot(self) -> None:
        self.stop.set()
        self.app.exit()

    def _keys(self) -> KeyBindings:
        keys = KeyBindings()
        confirming = Condition(lambda: self.confirm_stop)
        normal = ~confirming & ~Condition(self._search_focused)
        for index, page in enumerate(_PAGES, 1):
            keys.add(str(index), filter=normal)(lambda _event, page=page: self._select_page(page))

        @keys.add("left", filter=normal)
        @keys.add("right", filter=normal)
        def switch_page(event):
            self._step_page(-1 if event.key_sequence[-1].key == "left" else 1)

        @keys.add("/", filter=normal)
        def search(_event):
            self._show_topics(search=True)

        @keys.add("tab", filter=~confirming)
        @keys.add("s-tab", filter=~confirming)
        def focus_pane(_event):
            if self._topics_focused():
                self._leave_topics()
            else:
                self._show_topics()

        @keys.add("enter", filter=~confirming)
        def open_selection(_event):
            if self._topics_focused():
                if self.topic_keys:
                    self._select_scope(self.topic_keys[self.topic_row])
            elif (key := self._current_key()) is not None:
                self._open_detail(key)

        @keys.add("up", filter=~confirming)
        @keys.add("down", filter=~confirming)
        @keys.add("pageup", filter=~confirming)
        @keys.add("pagedown", filter=~confirming)
        @keys.add("home", filter=normal)
        @keys.add("end", filter=normal)
        def scroll(event):
            topics = self._topics_focused()
            window = self.topic_window if topics else self.content_window
            height = window.render_info.window_height if window.render_info else 1
            key = event.key_sequence[-1].key
            if key == "home" or key == "end":
                distance = len(self.topic_keys) if topics else len(self.rows)
                self._scroll(-distance if key == "home" else distance, topics=topics)
                if not topics and self.page == "Logs":
                    self.follow_logs = key == "end"
            else:
                shifts = {"up": -1, "down": 1, "pageup": -height, "pagedown": height}
                self._scroll(shifts[key], topics=topics)

        @keys.add("f", filter=normal & Condition(lambda: self.page == "Outbox" and self.detail_key is None))
        def filter_sends(_event):
            self._cycle_send_filter()

        @keys.add("r", filter=normal)
        def refresh(_event):
            self._refresh(manual=True)

        @keys.add("p", filter=normal)
        def toggle_sends(_event):
            self._toggle_sends()

        @keys.add("?", filter=normal)
        def help_page(_event):
            self._toggle_help()

        @keys.add("q", filter=normal)
        def confirm_stop(_event):
            self._confirm_shutdown()

        @keys.add("escape", eager=True)
        def back(_event):
            if self.confirm_stop:
                self._cancel_stop()
            elif self._topics_focused():
                self._leave_topics()
            elif self.detail_key is not None:
                self._close_detail()
            elif self.page == "Help":
                self._toggle_help()

        @keys.add("n", filter=confirming)
        def keep_running(_event):
            self._cancel_stop()

        @keys.add("y", filter=confirming)
        @keys.add("c-c")
        def stop_bot(_event):
            self._stop_bot()

        return keys

    async def run(self) -> None:
        async def exit_on_stop() -> None:
            await self.stop.wait()
            if not self.app.is_done:
                self.app.exit()

        with _capture_terminal_logs(self.logs):
            await self.app.run_async(pre_run=lambda: self.app.create_background_task(exit_on_stop()),
                                     handle_sigint=False, set_exception_handler=False)


async def run_panel(bot: GroupAgent, config: AppConfig, stop: asyncio.Event) -> None:
    try:
        await _Panel(bot, config, stop).run()
    except EOFError:
        stop.set()
    except Exception as exc:
        log.error("terminal panel closed (error_type=%s), continuing with logs", type(exc).__name__)
