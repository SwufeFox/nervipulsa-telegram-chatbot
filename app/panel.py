"""Full-screen operator views for the running bot."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from collections import deque
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from sqlite3 import Row as DbRow
from textwrap import wrap
from typing import TYPE_CHECKING, Any, Callable, Iterator, NamedTuple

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
from .config import PANEL_LOG_MODES
from .console import parse_scope
from .memory import MAX_RECALL_RESULTS

if TYPE_CHECKING:
    from .bot import GroupAgent
    from .config import AppConfig
    from .store import Store

log = logging.getLogger(__name__)
_PAGE_TITLES = {
    "Overview": "总览", "Inbox": "收件", "Outbox": "发送",
    "Work": "待办", "Memory": "记忆", "Logs": "日志", "Settings": "设置",
}
_PAGES = tuple(_PAGE_TITLES)
_LOCAL_PAGES = {"Logs", "Settings", "Help"}
_LOG_MODES = dict(zip(PANEL_LOG_MODES, ("简明", "详细", "仅异常")))
_SEND_FILTERS = (
    ("全部", ()),
    ("待发及发送中", ("pending", "sending")),
    ("失败、未确认及取消", ("failed", "unknown", "cancelled")),
)
_POLL_ERRORS = {
    "pool_timeout": "连接池超时", "timeout": "等待响应超时", "network": "网络异常",
    "conflict": "轮询冲突", "api_rejected": "请求被 Telegram 拒绝", "processing": "处理更新出错",
}
_DECISIONS = {
    "silent": "看过后决定不回复", "no_action": "本轮没有发言动作", "speak": "已拟好回复",
    "waiting": "决定等之后再处理", "noted": "仅在本地记录了信息",
    "undecided": "模型没有给出明确决定", "agent_error": "处理消息时出错",
    "no_agent": "无法启动模型会话", "interrupted_by_restart": "本轮在 Bot 重启时中断",
    "model_activation_failed": "这次模型调用没有完成",
    "proactive_disabled": "群聊主动参与已关闭",
    "classifier_declined": "参与筛选跳过了这批群消息",
    "bot_only_batch": "这批消息都来自机器人",
}
_DELIVERY_ERRORS = {
    "needs_refresh: unobserved events": "拟好回复后会话有新进展，原回复已过时。",
    "expired_unexecuted": "回复在等待发送时过期。",
    "workflow_not_completed": "处理过程没有完成，回复已取消。",
    "intent_closed_unexecuted": "回复对应的待办已关闭。",
    "memory_revision_conflict": "回复引用的记忆已更新。",
    "memory_needs_review": "回复引用的记忆需要复核。",
    "unknown_memory": "回复引用的记忆已失效。",
}
_EVENT_TITLES = {
    "message": "消息", "message_edit": "消息编辑", "bot_message": "Bot 消息",
    "action_result": "发送结果", "feedback": "反馈", "timer": "等待到期", "intent_expired": "待办到期",
}
_MEMORY_TITLES = {"experience": "经验", "person": "人物", "interest": "兴趣", "preference": "偏好"}
_TOPIC_WIDTH = 32
_WIDE_TERMINAL = 92
_REFRESH_SECONDS = 5.0
_STATUS_SECONDS = 0.5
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


class _View(NamedTuple):
    page: str
    scope: _Scope | None
    send_filter: int
    detail: str | None
    width: int


class _Snapshot(NamedTuple):
    at: float
    scopes: dict[_Scope, dict[str, Any]]
    totals: dict[str, int]


@dataclass(frozen=True)
class _LiveStatus:
    paused: bool = False
    last_poll_success: float | None = None
    poll_error: str | None = None
    poll_failures: int = 0
    telegram_privacy_restricted: bool = False
    proactive_enabled: bool = True
    cross_chat_history: bool = False
    chat_titles: dict[int, str] = field(default_factory=dict)
    activation_limit: int | None = None
    queue_status: dict[_Scope, str] = field(default_factory=dict)
    throttled_actions: frozenset[str] = frozenset()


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


def _topic_parts(scope: _Scope | None, titles: Mapping[int, str]) -> tuple[str, str]:
    if scope is None:
        return "全部会话", ""
    chat_id, topic_id = scope
    title = logwatch.summary(titles.get(chat_id), 80) or str(chat_id)
    return _text(title), f" / #{topic_id}" if topic_id is not None else ""


def _stamp(moment: float, pattern: str = "%m-%d %H:%M:%S") -> str:
    return time.strftime(pattern, time.localtime(moment))


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def _wait_status(wait: Mapping[str, Any] | DbRow) -> str:
    due = wait["due_at"]
    if due is not None:
        return f"等到 {_stamp(due, '%m-%d %H:%M')} 再查看"
    expires = wait["expires_at"]
    until = f"（截至 {_stamp(expires, '%m-%d %H:%M')}）" if expires is not None else ""
    return f"等待后续消息或事件{until}"


class _LogEntry(NamedTuple):
    scope: _Scope | None
    stamp: str
    level: int
    levelname: str
    raw: str
    concise: str


def _concise_log(record: logging.LogRecord, message: str) -> str:
    event = getattr(record, "panel_event", None)
    outcome = getattr(record, "panel_outcome", "")
    if event == "detail":
        return ""
    if event == "model":
        return f"模型开始处理 {record.panel_count} 条记录"
    if event == "skipped":
        return f"{record.panel_count} 条记录已收录 · {_DECISIONS.get(outcome, '跳过模型')}"
    if event == "decision":
        return _DECISIONS.get(outcome, "本轮处理已结束")
    if event == "model_failed":
        return {"timeout": "等待模型超时", "paused": "模型会话已暂停",
                "rejected": "模型请求被拒绝"}.get(outcome, "模型调用失败")
    if event == "budget":
        return f"达到本会话的每小时模型额度 {outcome.removeprefix('activations_per_hour')}，等待重试"
    if event == "throttled":
        return "达到发送频率限制，回复待发"
    if event == "delivery":
        return {"sent": "已发送", "simulated": "已模拟发送", "failed": "发送失败",
                "unknown": "Telegram 未确认送达", "cancelled": "已取消过时回复"}.get(outcome, message)
    return message


class _LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self._entries: deque[_LogEntry] = deque(maxlen=250)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = _text(record.getMessage())
            parsed = parse_scope(message)
            scope = (parsed[0], parsed[1]) if parsed else None
            if scope is None and (match := _LOG_TOPIC.search(message)):
                chat_id, topic_id = match.groups()
                scope = int(chat_id), None if topic_id == "None" else int(topic_id)
            self._entries.append(_LogEntry(scope, _stamp(record.created, "%H:%M:%S"), record.levelno,
                                           record.levelname, message[:400], _concise_log(record, message[:400])))
        except Exception:
            # A malformed record must not break the panel or write to its terminal.
            return

    def lines(self, scope: _Scope | None, *, mode: str, titles: Mapping[int, str]) -> list[_Line]:
        with self.lock:
            entries = [entry for entry in self._entries
                       if scope is None or entry.scope is None or entry.scope == scope]
        rows = []
        for entry in entries:
            style = "class:warn" if entry.level >= logging.WARNING else ""
            if mode == "detail":
                rows.append((style, f"{entry.stamp} {entry.levelname:<7} {entry.raw}"))
                continue
            if not entry.concise or (mode == "warnings" and entry.level < logging.WARNING):
                continue
            source = ""
            if scope is None and entry.scope is not None:
                name, suffix = _topic_parts(entry.scope, titles)
                source = _fit(name, 26) + suffix + "  "
            rows.append((style, f"{entry.stamp}  {source}{entry.concise}"))
        return rows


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


class _PanelViews:
    def __init__(self, store: Store, config: AppConfig, view: _View,
                 live: _LiveStatus, snapshot: _Snapshot) -> None:
        self.store = store
        self.config = config
        self.view = view
        self.watching = view.scope
        self.live = live
        self.scopes = snapshot.scopes
        self.totals = snapshot.totals

    def _topic_name(self, scope: _Scope) -> str:
        name, suffix = _topic_parts(scope, self.live.chat_titles)
        return name + suffix

    def _source(self, row: DbRow) -> str:
        return "" if self.watching is not None else self._topic_name((row["chat_id"], row["topic_id"])) + "   "

    def _scope_filter(self, prefix: str = "") -> tuple[str, tuple[int | None, ...]]:
        if self.watching is None:
            return "", ()
        return f" AND {prefix}chat_id = ? AND {prefix}topic_id IS ?", self.watching

    def _topic_activity(self, scope: _Scope, entry: dict[str, Any]) -> _Row:
        if not self.config.allows_chat(scope[0]):
            return _Row("当前配置未监听这个会话", "class:muted")
        if running := entry["running"]:
            return _Row(f"模型正在处理本轮，已用 {_duration(running['age'])}")
        if pending := entry["pending"]:
            limit = self.live.activation_limit
            if limit is not None and entry["activations"] >= limit:
                return _Row(f"群内模型处理次数已达每小时上限，{pending} 条待处理", "class:warn")
            status = self.live.queue_status.get(scope, "queued")
            label = {
                "collecting": "等这段对话告一段落", "retry": "等待重试处理",
                "queued": "排队等待模型处理",
            }[status]
            return _Row(f"{label}，{pending} 条待处理")
        if wait := entry["wait"]:
            return _Row(_wait_status(wait))
        if entry["pending_actions"] or entry["sending_actions"]:
            return _Row("本轮处理已结束，回复正在走发送流程")
        idle = "没有已接收内容待处理" if self.live.poll_error else "等待新消息"
        return _Row(idle, "class:muted")

    def _silence_reason(self, decision: DbRow, detail: dict[str, Any]) -> str:
        if "silence_reason" in detail:
            return logwatch.summary(detail["silence_reason"], 160)
        # Older workflows already journalled the arguments. If more than one
        # finish call was proposed, the old record can't identify the reason.
        calls = self.store._query(
            "SELECT json_extract(c.arguments_json, '$.reason') AS reason"
            " FROM json_each(?, '$.activations') a"
            " JOIN autonomous_responses r ON r.activation_id = json_extract(a.value, '$.activation_id')"
            " JOIN autonomous_calls c USING(activation_id)"
            " WHERE r.chat_id = ? AND r.topic_id IS ? AND c.name = 'finish_silently' LIMIT 2",
            (decision["detail_json"], decision["chat_id"], decision["topic_id"]),
        )
        return logwatch.summary(calls[0]["reason"], 160) if len(calls) == 1 else ""

    def _recent_decision(self) -> list[_Row]:
        where, scope = self._scope_filter()
        rows = self.store._query(
            "SELECT workflow_id, chat_id, topic_id, updated_at, state, outcome, detail_json"
            " FROM workflows WHERE state != 'running'" + where
            + " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            scope,
        )
        if not rows:
            return []
        decision = rows[0]
        outcome = decision["outcome"]
        label = _DECISIONS.get(outcome, "本轮处理已结束")
        explanation = ""
        if outcome == "silent":
            if self.store._query(
                "SELECT 1 FROM actions WHERE chat_id = ? AND topic_id IS ? AND workflow_id = ? LIMIT 1",
                (decision["chat_id"], decision["topic_id"], decision["workflow_id"]),
            ):
                label = "已拟好回复并结束本轮"
            else:
                reason = self._silence_reason(decision, json.loads(decision["detail_json"]))
                explanation = f"模型说明  {reason}" if reason else "本轮未记录具体理由。"
        elif outcome == "model_activation_failed":
            detail = json.loads(decision["detail_json"])
            activation = detail.get("detail") or {}
            error = activation.get("error_kind") if isinstance(activation, dict) else None
            if detail.get("activation_status") == "paused" or error in (
                    "response_unknown", "commit_interrupted", "response_commit_failed"):
                explanation = "这个会话的模型运行已暂停，待处理记录仍在。"
            elif detail.get("activation_status") == "timeout":
                explanation = "等待模型超时。"
        style = "class:warn" if decision["state"] == "failed" or outcome == "undecided" else ""
        rows = [_Row("最近一次处理", "class:accent"),
                _Row(f"{_stamp(decision['updated_at'])}   {self._source(decision)}{label}", style)]
        if explanation:
            rows.append(_Row(explanation, "class:muted"))
        return rows

    def _overview(self) -> list[_Row]:
        stats = self.live
        rows = [_Row("现在在做什么", "class:accent")]
        if stats.poll_error:
            rows.append(_Row("收取异常期间，Telegram 的新消息可能还没进来。", "class:warn"))
            if stats.poll_error == "conflict":
                rows.append(_Row("检查同一个 Bot 是否还在别处运行，或是否配置了 Webhook。"))
        if stats.telegram_privacy_restricted and (self.watching is None or self.watching[0] < 0):
            rows.append(_Row("Telegram 群组隐私模式已开启，普通群消息可能收不到。", "class:warn"))
        if not stats.proactive_enabled and (self.watching is None or self.watching[0] < 0):
            rows.append(_Row("群聊主动参与已关闭，按 7 打开设置。", "class:muted"))

        if self.watching is None:
            counts = self.totals
            current = []
            if counts["running"]:
                current.append(f"模型正在处理 {counts['running']} 个会话")
            if counts["pending"]:
                current.append(f"{counts['pending']} 条记录尚未处理完")
            if counts["waiting"]:
                current.append(f"{counts['waiting']} 个会话在等后续事件")
            if not current:
                current.append("暂无已接收内容待处理" if stats.poll_error else "暂无待处理内容，等待新消息")
            rows.append(_Row("   ".join(current)))
        else:
            counts = self.scopes[self.watching]
            rows.append(self._topic_activity(self.watching, counts))
            if counts["wait"] and not counts["running"] and not counts["pending"]:
                rows.append(_Row(logwatch.summary(counts["wait"]["purpose"], 120), "class:muted"))

        if counts["sending_actions"]:
            rows.append(_Row(f"正在发送 {counts['sending_actions']} 条回复"))
        if counts["pending_actions"]:
            cause = "发送已暂停，按 p 恢复" if stats.paused else "等待投递检查，可到发送页查看"
            rows.append(_Row(f"有 {counts['pending_actions']} 条待发回复，{cause}"))

        if decision := self._recent_decision():
            rows.extend([_Row(""), *decision])
        actions = self.store.recent_actions(scope=self.watching, limit=1)
        if actions:
            action = actions[0]
            rows.extend([_Row(""), _Row("最近一条回复", "class:accent"),
                         _Row(f"{_stamp(action['updated_at'])}   {self._source(action)}{self._send_status(action)}")])
            if error := _DELIVERY_ERRORS.get(action["error"]):
                rows.append(_Row(error, "class:muted"))
        if self.watching is None and self.scopes:
            rows.extend([_Row(""), _Row("各会话近况", "class:accent")])
            for scope, entry in self.scopes.items():
                activity = self._topic_activity(scope, entry)
                rows.append(_Row(f"{self._topic_name(scope)}   {activity.text}", activity.style))
        return rows

    def _outbox(self) -> list[_Row]:
        _, statuses = _SEND_FILTERS[self.view.send_filter]
        actions = self.store.recent_actions(scope=self.watching, statuses=statuses)
        rows = []
        for action in actions:
            when = _stamp(action["updated_at"], "%H:%M:%S")
            style = "class:warn" if action["status"] in ("failed", "unknown") else ""
            preview = logwatch.summary(action["text"], 64)
            rows.append(_Row(f"{self._send_status(action)}   {when}   {self._source(action)}{preview}",
                             style, action["action_id"]))
        return rows or [_Row("此筛选下没有发送记录。", "class:muted")]

    def _send_status(self, action: DbRow) -> str:
        status = action["status"]
        if status == "pending":
            if self.live.paused:
                return "待发（发送已暂停）"
            if action["action_id"] in self.live.throttled_actions:
                return "待发（受发送频率限制）"
        if status == "sent" and action["telegram_message_id"] is not None and action["telegram_message_id"] < 0:
            return "已模拟发送"
        return {"pending": "待发", "sending": "发送中", "sent": "已发送",
                "failed": "发送失败", "unknown": "Telegram 未确认送达", "cancelled": "已取消"}[status]

    def _send_detail(self, key: str) -> list[_Row]:
        action = self.store.get_action(key)
        if action is None:
            return [_Row("此发送记录已不可用。", "class:muted")]
        scope = action["chat_id"], action["topic_id"]
        if self.watching is not None and scope != self.watching:
            return [_Row("此发送记录不属于当前会话。", "class:muted")]
        updated = _stamp(action["updated_at"], "%Y-%m-%d %H:%M:%S")
        rows = [
            _Row(f"{self._send_status(action)}   {updated}   尝试 {action['attempts']} 次", "class:accent"),
            _Row(f"发送记录 {key}   会话 {scope[0]}" + (f"   话题 #{scope[1]}" if scope[1] is not None else "")),
        ]
        for label, field in (("处理记录", "workflow_id"), ("回复的消息", "reply_to"),
                             ("Telegram 消息 ID", "telegram_message_id"), ("关联待办", "intent_id")):
            if action[field] is not None:
                rows.append(_Row(f"{label} {action[field]}"))
        if action["memory_id"] is not None:
            rows.append(_Row(f"关联记忆 {action['memory_id']}，第 {action['memory_revision']} 版"))
        if action["status"] == "unknown":
            rows.append(_Row("消息可能已送达，Bot 不会自动重发。", "class:warn"))
        if action["error"]:
            error = _DELIVERY_ERRORS.get(action["error"], action["error"])
            rows.extend([_Row(""), _Row("发送详情", "class:warn"), _Row(error)])
        rows.extend([_Row(""), _Row("消息内容", "class:accent"), _Row(action["text"])])
        return rows

    def _inbox(self) -> list[_Row]:
        where, scope = self._scope_filter("o.")
        store = self.store
        pending = store._query(
            "SELECT o.* FROM observation_events o LEFT JOIN observation_cursors c"
            " ON c.chat_id = o.chat_id AND c.topic_id IS o.topic_id"
            " WHERE o.sequence > COALESCE(c.last_processed, 0)" + where + " ORDER BY o.sequence LIMIT 24",
            scope,
        )
        rows = [_Row("尚未处理完的记录", "class:accent")]
        for event in pending:
            payload = json.loads(event["payload_json"])
            kind = _EVENT_TITLES.get(event["kind"], "事件")
            media_hint = (payload.get("media") or {}).get("hint")
            preview = logwatch.summary(payload.get("text") or payload.get("purpose") or media_hint, 72)
            who = payload.get("sender_label") or ""
            rows.append(_Row(f"{_stamp(event['received_at'], '%H:%M:%S')}   "
                             f"{self._source(event)}{kind}  {who}  {preview}"))
        if not pending:
            rows.append(_Row("这里没有待处理内容。", "class:muted"))
        rows.extend([_Row(""), _Row("最近收存的消息", "class:accent")])
        where, scope = self._scope_filter()
        messages = store._query(
            "SELECT chat_id, topic_id, created_at, sender_label, is_bot, text FROM messages"
            " WHERE 1" + where + " ORDER BY created_at DESC, message_id DESC LIMIT 15", scope,
        )
        for message in messages:
            sender = "Bot" if message["is_bot"] else message["sender_label"]
            rows.append(_Row(f"{_stamp(message['created_at'], '%H:%M:%S')}   {self._source(message)}{sender}  "
                             f"{logwatch.summary(message['text'], 72)}"))
        if not messages:
            rows.append(_Row("这里还没有消息。", "class:muted"))
        return rows

    def _work(self) -> list[_Row]:
        store = self.store
        where, scope = self._scope_filter()
        waits = store._query(
            "SELECT chat_id, topic_id, due_at, expires_at, purpose, intent_id, memory_id FROM agent_waits"
            " WHERE status = 'active' AND (expires_at IS NULL OR expires_at > ?)" + where
            + " ORDER BY due_at IS NULL, due_at, created_at LIMIT 24",
            (time.time(), *scope),
        )
        rows = [_Row("Bot 在等什么", "class:accent")]
        for wait in waits:
            rows.append(_Row(f"{self._source(wait)}{_wait_status(wait)}   {logwatch.summary(wait['purpose'], 96)}"))
            links = [f"{label} {wait[key]}" for label, key in (("待办", "intent_id"), ("记忆", "memory_id"))
                     if wait[key] is not None]
            if links:
                rows.append(_Row("   " + "   ".join(links), "class:muted"))
        if not waits:
            rows.append(_Row("没有设置等待。", "class:muted"))
        rows.extend([_Row(""), _Row("还没完成的事项", "class:accent")])
        intents = store._query(
            "SELECT chat_id, topic_id, goal, anchor_message_id, owner_id, expires_at,"
            " (SELECT COUNT(*) FROM agent_waits w WHERE w.intent_id = i.intent_id AND w.status = 'active') AS waits"
            " FROM agent_intents i WHERE status = 'open'" + where + " ORDER BY created_at, intent_id LIMIT 24", scope,
        )
        for intent in intents:
            anchor = f"（来自消息 #{intent['anchor_message_id']}）" if intent["anchor_message_id"] is not None else ""
            rows.append(_Row(f"{self._source(intent)}{logwatch.summary(intent['goal'], 100)}{anchor}"))
            details = []
            if intent["owner_id"] is not None:
                details.append(f"关联用户 {intent['owner_id']}")
            if intent["expires_at"] is not None:
                details.append(f"截至 {_stamp(intent['expires_at'], '%m-%d %H:%M')}")
            if intent["waits"]:
                details.append(f"等待 {intent['waits']} 项后续事件")
            if details:
                rows.append(_Row("   " + "   ".join(details), "class:muted"))
        if not intents:
            rows.append(_Row("没有未完成的事项。", "class:muted"))
        return rows

    def _memory_rows(self) -> list[_Row]:
        scope = self.watching
        if scope is None:
            return [_Row("选一个会话查看记忆和来源。按 / 查找会话。", "class:muted")]
        store = self.store
        rows = [_Row("当前记忆", "class:accent")]
        for memory in store.recall_memories(*scope, limit=MAX_RECALL_RESULTS):
            label = f"{_MEMORY_TITLES[memory['kind']]}  第 {memory['revision']} 版"
            if memory["needs_review"]:
                label += "  待复核"
            preview = logwatch.summary(memory["summary"], 76)
            rows.append(_Row(f"{label}   {preview}", "class:warn" if memory["needs_review"] else "",
                             memory["memory_id"]))
        if len(rows) == 1:
            rows.append(_Row("这里还没有记忆。", "class:muted"))
        rows.extend([_Row(""), _Row("最近事件", "class:accent")])
        through = store._query(
            "SELECT COALESCE(MAX(sequence), 0) FROM observation_events WHERE chat_id = ? AND topic_id IS ?", scope,
        )[0][0]
        for event in store.read_history(*scope, observed_through=through, limit=10):
            kind = _EVENT_TITLES.get(event["type"], "事件")
            payload = event["payload"]
            preview = logwatch.summary(payload.get("text") or payload.get("reply_text"), 90)
            rows.append(_Row(f"{_stamp(event['received_at'], '%H:%M:%S')}   {kind}   {preview}"))
        return rows

    def _memory_detail(self, key: str) -> list[_Row]:
        if self.watching is None:
            return [_Row("选一个会话查看记忆。", "class:muted")]
        store = self.store
        chat_id, topic_id = self.watching
        memory = store.get_memory(key, chat_id=chat_id, topic_id=topic_id, include_inactive=True)
        if memory is None:
            return [_Row("这条记忆已不可用。", "class:muted")]
        status = {"active": "有效", "forgotten": "已忘记", "expired": "已过期"}
        rows = [_Row(f"{_MEMORY_TITLES[memory['kind']]}   第 {memory['revision']} 版   "
                     f"{status.get(memory['status'], '已停用')}", "class:accent"),
                _Row(memory["summary"]), _Row(f"记忆 ID  {key}")]
        certainty = "来自观察" if memory["certainty"] == "observed" else "由模型推断"
        context = [certainty]
        if memory["person_ids"]:
            context.append("关联用户 " + "、".join(map(str, memory["person_ids"])))
        if memory["tags"]:
            context.append("标签 " + "、".join(memory["tags"]))
        if memory["expires_at"] is not None:
            context.append(f"有效至 {_stamp(memory['expires_at'], '%m-%d %H:%M')}")
        rows.append(_Row("   ".join(context), "class:muted"))
        if memory["needs_review"]:
            rows.append(_Row("来源有变化，这条记忆需要复核。", "class:warn"))
        rows.extend([_Row(""), _Row("来源摘录", "class:accent")])
        for source in memory["sources"]:
            label = f"记录 #{source['sequence']}"
            if source["message_id"] is not None:
                label += f"，消息 #{source['message_id']}"
            if source["sender_id"] is not None:
                label += f"，发送者 {source['sender_id']}"
            excerpt = "（截取）" if source["truncated"] else ""
            rows.append(_Row(f"{label}   {logwatch.summary(source['text'], 240)}{excerpt}"))
        rows.extend([_Row(""), _Row("修订历史", "class:accent")])
        for revision in store.memory_history(key, chat_id=chat_id, topic_id=topic_id)[-5:]:
            rows.append(_Row(f"第 {revision['revision']} 版   {status.get(revision['status'], '已停用')}   "
                             f"{logwatch.summary(revision['summary'], 100)}"))
        return rows

    def rows(self) -> list[_Row]:
        page = self.view.page
        if key := self.view.detail:
            detail = self._send_detail(key) if page == "Outbox" else self._memory_detail(key)
            return [_Row(part, row.style) for row in detail for line in row.text.split("\n")
                    for part in _wrap_line(_text(line), self.view.width)]
        if page == "Overview":
            return self._overview()
        if page == "Outbox":
            return self._outbox()
        if page == "Memory":
            return self._memory_rows()
        if page == "Inbox":
            return self._inbox()
        return self._work()


def _read_view(store: Store, config: AppConfig, view: _View, live: _LiveStatus,
               snapshot: _Snapshot | None) -> tuple[_Snapshot, list[_Row] | None]:
    if snapshot is None:
        data = logwatch.status_snapshot(store)
        scopes = {(row["chat_id"], row["topic_id"]): row for row in data["scopes"]}
        snapshot = _Snapshot(data["at"], scopes, data["totals"])
    if view.page in _LOCAL_PAGES or (view.scope is not None and view.scope not in snapshot.scopes):
        return snapshot, None
    return snapshot, _PanelViews(store, config, view, live, snapshot).rows()


class _PanelRuntime:
    """Send commands to the bot loop and return snapshots of its live state."""

    def __init__(self, bot: GroupAgent, stop: asyncio.Event) -> None:
        self.bot = bot
        self.loop = asyncio.get_running_loop()
        self.stop = stop

    async def _status(self, pending: dict[_Scope, int], *, toggle: str | None) -> _LiveStatus:
        bot = self.bot
        stats = bot.stats
        if toggle and not self.stop.is_set():
            if toggle == "delivery":
                (bot.resume if stats.paused else bot.pause)()
            elif toggle == "proactive":
                bot.set_proactive(not stats.proactive_enabled)
            elif toggle == "cross_chat_history":
                bot.config.cross_chat_history = not bot.config.cross_chat_history
        loop = bot.autonomy
        return _LiveStatus(
            paused=stats.paused, last_poll_success=stats.last_poll_success,
            poll_error=stats.poll_error, poll_failures=stats.poll_failures,
            telegram_privacy_restricted=stats.telegram_privacy_restricted,
            proactive_enabled=stats.proactive_enabled,
            cross_chat_history=bot.config.cross_chat_history,
            chat_titles=dict(bot.chat_titles),
            activation_limit=loop.max_activations_per_hour if loop else None,
            queue_status={scope: loop.queue_status(*scope, count) for scope, count in pending.items()}
            if loop else {},
            throttled_actions=loop.throttled_action_ids() if loop else frozenset(),
        )

    async def status(self, pending: dict[_Scope, int], *, toggle: str | None = None) -> _LiveStatus:
        future = asyncio.run_coroutine_threadsafe(self._status(pending, toggle=toggle), self.loop)
        return await asyncio.wrap_future(future)

    async def read(self, config: AppConfig, view: _View, live: _LiveStatus,
                   snapshot: _Snapshot | None) -> tuple[_Snapshot, list[_Row] | None]:
        store = self.bot.store
        if str(store.path) == ":memory:":
            # A private in-memory database is only accessible on its owner loop.
            async def read_memory():
                return _read_view(store, config, view, live, snapshot)

            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(read_memory(), self.loop))

        def read_file():
            with store.read_snapshot() as reader:
                return _read_view(reader, config, view, live, snapshot)

        return await asyncio.to_thread(read_file)

    def request_stop(self) -> None:
        self.loop.call_soon_threadsafe(self.stop.set)


class _Panel:
    def __init__(self, runtime: _PanelRuntime, config: AppConfig) -> None:
        self.runtime = runtime
        self.config = config
        self.live = _LiveStatus(proactive_enabled=config.proactive_enabled is not False,
                                cross_chat_history=config.cross_chat_history)
        self.watching: _Scope | None = None
        self.logs = _LogBuffer()
        self.page = "Overview"
        self.help_from = self.page
        self.send_filter = 0
        self.detail_key: str | None = None
        self.scopes: dict[_Scope, dict[str, Any]] = {}
        self.topic_keys: list[_Scope | None] = [None]
        self.snapshot: _Snapshot | None = None
        self.rows: list[_Row] = []
        self.topic_row = 0
        self.content_row = 0
        self.follow_logs = True
        self.log_mode = config.panel_log_mode
        self.confirm_stop = False
        self.last_refresh = float("-inf")
        self._view_changed = asyncio.Event()
        self._refresh_topics = True
        self._manual_refresh = False
        self._keep: str | None = None
        self._setting_task: asyncio.Task[None] | None = None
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
            Window(FormattedTextControl(self._telegram_status), height=1),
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
        paused = self.live.paused
        identity = self.config.bot_name or "Nervipulsa"
        if self.config.bot_username:
            identity += f" @{self.config.bot_username}"
        mode = ("class:warn", "  模拟发送") if self.config.dry_run else ("class:accent", "  正式发送")
        return [
            ("class:brand", f" {_text(identity)} "), mode,
            ("class:warn", "   发送已暂停") if paused else ("", ""),
        ]

    def _telegram_status(self) -> list[_Line]:
        stats = self.live
        last = stats.last_poll_success
        if stats.poll_error:
            reason = _POLL_ERRORS.get(stats.poll_error, "收取更新出错")
            status = f"Telegram 收取异常（{reason}，连续 {stats.poll_failures} 次）"
            style = "class:warn"
        else:
            status = "Telegram 正在收取更新" if last is not None else "等待 Telegram 首次返回更新"
            style = "class:accent" if last is not None else "class:muted"
        if last is not None:
            status += f"   上次成功 {_stamp(last, '%H:%M:%S')}"
        return [(style, " " + _fit(status, max(2, self.columns - 1)))]

    def _tabs(self) -> StyleAndTextTuples:
        if self.columns < 8 * len(_PAGES):
            return [self._button(" ‹ ", partial(self._step_page, -1)),
                    ("class:selected", f" {_PAGE_TITLES.get(self.page, '帮助')} "),
                    self._button(" › ", partial(self._step_page, 1)),
                    ("class:muted", "  1–7 切换")]
        return [self._button(f" {index} {title} ", partial(self._select_page, page),
                             style="class:selected" if page == self.page else "class:tab")
                for index, (page, title) in enumerate(_PAGE_TITLES.items(), 1)]

    def _topic_name(self, scope: _Scope | None) -> str:
        name, suffix = _topic_parts(scope, self.live.chat_titles)
        return name + suffix

    def _topic_heading(self) -> StyleAndTextTuples:
        return [("class:accent" if self._topics_focused() else "", " 会话   "),
                self._button("/ 查找", partial(self._show_topics, search=True))]

    def _topic_text(self) -> StyleAndTextTuples:
        if not self.topic_keys:
            return [("class:muted", " 没有匹配的会话。清空搜索或按 Esc 返回。")]
        width = _TOPIC_WIDTH if self.columns >= _WIDE_TERMINAL else self.columns
        fragments: StyleAndTextTuples = []
        for index, scope in enumerate(self.topic_keys):
            name, suffix = _topic_parts(scope, self.live.chat_titles)
            pending = self.scopes[scope]["pending"] if scope is not None else 0
            if pending:
                suffix += f"   {pending} 条待处理"
            marker = "› " if scope == self.watching else "  "
            text = marker + _fit(name, max(2, width - get_cwidth(marker + suffix))) + suffix
            selected = index == self.topic_row and self._topics_focused()
            fragments.append(self._button(text + "\n", partial(self._select_scope, scope),
                                          style="class:selected" if selected else ""))
        return fragments

    def _heading(self) -> StyleAndTextTuples:
        if self.page == "Settings":
            return [("class:accent", " 设置"), ("class:muted", "  本次运行")]
        reserved = 44 if self.page == "Logs" else 25
        name = _fit(self._topic_name(self.watching), max(6, self._content_width() - reserved))
        scope_link = self._button(f"  {name}  ▾", self._show_topics, style="class:muted")
        title = _PAGE_TITLES.get(self.page, "帮助")
        if self.detail_key is not None:
            return [self._button(f" ‹ {title} ", self._close_detail), ("", " 详情 "), scope_link]
        following = "  跟随新日志" if self.follow_logs else "  已停止跟随 · End 恢复"
        heading = [("class:accent", f" {title}"), scope_link]
        if self.page == "Logs":
            heading.extend([self._button(f"  {_LOG_MODES[self.log_mode]} [f]", self._cycle_log_mode),
                            ("class:muted", following)])
        return heading

    def _outbox_filters(self) -> StyleAndTextTuples:
        return [self._button(f" {title} ", partial(self._set_send_filter, index),
                             style="class:selected" if index == self.send_filter else "class:tab")
                for index, (title, _) in enumerate(_SEND_FILTERS)]

    def _status_line(self) -> list[_Line]:
        if self.refresh_error:
            return [("class:warn", " " + self.refresh_error)]
        if time.monotonic() < self.notice_until:
            return [("class:accent", " " + self.notice)]
        if self.snapshot is None:
            return []
        return [("class:muted", f" 界面更新于 {_stamp(self.snapshot.at, '%H:%M:%S')}")]

    def _footer(self) -> StyleAndTextTuples:
        if self.confirm_stop:
            return [("class:warn", " 停止 Bot？  "),
                    self._button(" y 停止 ", self._stop_bot, confirmation=True),
                    self._button(" Esc 继续运行 ", self._cancel_stop, confirmation=True)]
        if self._topics_focused():
            return [("", " ↑↓ 选择   Enter 应用   "), self._button("Esc 返回", self._leave_topics)]
        if self.detail_key is not None:
            return [self._button(" Esc 返回 ", self._close_detail), ("", " ↑↓ 滚动")]
        if self.page == "Settings":
            return [("", " ↑↓ 选择   Enter 切换   "), self._button("? 帮助", self._toggle_help)]
        pause = "恢复发送" if self.live.paused else "暂停发送"
        primary = [self._button(" / 查找会话 ", partial(self._show_topics, search=True)),
                   self._button(f" p {pause} ", self._toggle_sends),
                   self._button(" ? 帮助 ", self._toggle_help)]
        if self._current_key() is not None:
            primary.insert(0, ("", " Enter 详情 "))
        if self.page == "Outbox":
            primary.append(self._button(" f 筛选 ", self._cycle_send_filter))
        if self.columns >= 68:
            primary.extend([self._button(" r 刷新 ", partial(self._refresh, manual=True)),
                            self._button(" q 停止 ", self._confirm_shutdown)])
        return primary

    def _content_text(self) -> StyleAndTextTuples:
        if not self.rows:
            return [("class:muted", " 正在读取…")]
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
            fragments.append(self._button(f"{marker}{text}\n", partial(self._activate_row, row.key),
                                          style=style))
        return fragments

    def _content_cursor(self) -> Point:
        last = max(0, len(self.rows) - 1)
        row = last if self.page == "Logs" and self.follow_logs else min(self.content_row, last)
        return Point(0, row)

    def _content_width(self) -> int:
        return self.columns - (_TOPIC_WIDTH + 1 if self.columns >= _WIDE_TERMINAL else 0)

    def _local_rows(self) -> list[_Row]:
        if self.page == "Logs":
            width = max(2, self._content_width() - 1)
            return [_Row(text if self.log_mode == "detail" else _fit(text, width), style)
                    for style, text in self.logs.lines(self.watching, mode=self.log_mode,
                                                       titles=self.live.chat_titles)] or [
                _Row("当前没有异常日志。" if self.log_mode == "warnings" else "当前没有可显示的日志。",
                     "class:muted")]
        if self.page == "Settings":
            proactive = "开" if self.live.proactive_enabled else "关"
            history = "开" if self.live.cross_chat_history else "关"
            return [
                _Row(f"群聊主动参与   {proactive}", key="proactive"),
                _Row("  允许模型判断何时加入普通群聊。", "class:muted"),
                _Row(f"私聊查群消息   {history}", key="cross_chat_history"),
                _Row("  仅白名单内的管理员私聊可查已收录的群消息。", "class:muted"),
                _Row(f"日志显示       {_LOG_MODES[self.log_mode]}", key="log_mode"),
                _Row("  简明、详细、仅异常。", "class:muted"),
            ]
        return [
            _Row("查看会话", "class:accent"),
            _Row("1–7 或 ←→    切换页面"),
            _Row("/ 或 Tab     查找会话或聚焦会话列表"),
            _Row("↑↓           移动选项或滚动"),
            _Row("Enter       选定会话，或展开回复和记忆详情"),
            _Row("Esc         返回列表或关闭会话选择"),
            _Row("PgUp/PgDn   翻页"),
            _Row("Home / End  跳到开头或末尾。End 恢复跟随新日志"),
            _Row(""),
            _Row("运行控制", "class:accent"),
            _Row("f            更改发送筛选或切换日志显示"),
            _Row("r            刷新面板"),
            _Row("p            暂停或恢复所有会话的新发送"),
            _Row("q            确认停止 Bot"),
            _Row("Ctrl+C       停止 Bot"),
        ]

    def _current_key(self) -> str | None:
        return self.rows[self._content_cursor().y].key if self.rows else None

    def _set_rows(self, rows: list[_Row], *, keep: str | None = None) -> None:
        key = keep if keep is not None else self._current_key()
        select_first = not self.rows or key is not None
        self.rows = rows
        self.content_row = min(self.content_row, max(0, len(self.rows) - 1))
        if self.detail_key is None and select_first:
            selectable = {row.key: index for index, row in enumerate(self.rows) if row.key is not None}
            if selectable:
                self.content_row = selectable.get(key, next(iter(selectable.values())))

    def _filter_topics(self, _buffer=None) -> None:
        selected = self.topic_keys[self.topic_row] if self.topic_keys else self.watching
        terms = self.search.text.casefold().split()
        self.topic_keys = [None, *self.scopes]
        if terms:
            matches = []
            for scope in self.topic_keys:
                if scope is None:
                    label = "全部会话 all topics"
                else:
                    chat_id, topic_id = scope
                    title = self.live.chat_titles.get(chat_id, "")
                    label = f"{title} {chat_id} {f'#{topic_id}' if topic_id is not None else ''}".casefold()
                if all(term in label for term in terms):
                    matches.append(scope)
            self.topic_keys = matches
        self.topic_row = self.topic_keys.index(selected) if selected in self.topic_keys else 0

    def _view(self) -> _View:
        width = max(2, self._content_width() - 1) if self.detail_key is not None else 0
        return _View(self.page, self.watching, self.send_filter, self.detail_key, width)

    def _request_view(self) -> None:
        if self.page in _LOCAL_PAGES:
            self._set_rows(self._local_rows())
        else:
            self._view_changed.set()

    def _refresh(self, *, manual: bool = False) -> None:
        self.last_refresh = time.monotonic()
        self._refresh_topics = True
        if manual:
            self._manual_refresh = True
            self._notify("正在刷新…")
        self._view_changed.set()

    async def _read_views(self) -> None:
        # Only one read can be in flight. Navigation during that read replaces
        # the requested view instead of queueing database work for each key.
        while True:
            await self._view_changed.wait()
            self._view_changed.clear()
            view = self._view()
            refresh, self._refresh_topics = self._refresh_topics, False
            manual, self._manual_refresh = self._manual_refresh, False
            if not refresh and view.page in _LOCAL_PAGES:
                continue
            try:
                snapshot, rows = await self.runtime.read(
                    self.config, view, self.live, None if refresh else self.snapshot,
                )
            except Exception as exc:
                self.refresh_error = f"界面读取失败（{type(exc).__name__}），按 r 重试。"
                if view == self._view() and not self.rows:
                    self._set_rows([_Row(self.refresh_error, "class:warn")])
                self.app.invalidate()
                continue
            self.refresh_error = ""
            if snapshot is not self.snapshot:
                self.snapshot = snapshot
                self.scopes = snapshot.scopes
                self._filter_topics()
                if self.watching is not None and self.watching not in self.scopes:
                    self.watching = None
                    self._reset_view()
                    self._notify("所选会话已不可用，正在查看全部会话。")
                    self.app.invalidate()
                    continue
            if rows is not None and view == self._view():
                self._set_rows(rows, keep=self._keep)
                self._keep = None
            if manual:
                self._notify("已刷新")
            self.app.invalidate()

    async def _update_status(self, *, toggle: str | None = None) -> None:
        pending = {scope: row["pending"] for scope, row in self.scopes.items() if row["pending"]}
        live = await self.runtime.status(pending, toggle=toggle)
        previous, self.live = self.live, live
        if previous.chat_titles != live.chat_titles:
            self._filter_topics()
        if self.page == "Overview" and (previous.poll_error != live.poll_error
                or previous.telegram_privacy_restricted != live.telegram_privacy_restricted
                or previous.queue_status != live.queue_status or previous.chat_titles != live.chat_titles
                or previous.proactive_enabled != live.proactive_enabled):
            self._request_view()
        elif self.page in {"Overview", "Outbox"} and previous.paused != live.paused:
            self._request_view()
        if self.page == "Settings" and previous != live:
            self._request_view()
        if toggle == "delivery":
            self._notify("已暂停新发送，Bot 仍在收取和处理消息。" if live.paused
                         else "已恢复发送，Bot 会重新检查待发回复。")
        elif toggle == "proactive":
            self._notify(f"群聊主动参与已{'开启' if live.proactive_enabled else '关闭'}")
        elif toggle == "cross_chat_history":
            self._notify(f"私聊查群消息已{'开启' if live.cross_chat_history else '关闭'}")
        if previous != live or toggle:
            self.app.invalidate()

    async def _watch_status(self) -> None:
        while True:
            await self._update_status()
            await asyncio.sleep(_STATUS_SECONDS)

    def _before_render(self, app: Application[None]) -> None:
        size = app.output.get_size()
        resized = size.columns != self.columns
        self.columns, self.height = size.columns, size.rows
        if time.monotonic() - self.last_refresh >= _REFRESH_SECONDS:
            self._refresh()
        if self.page == "Logs" or (resized and self.detail_key is not None):
            self._request_view()

    def _notify(self, message: str) -> None:
        self.notice = message
        self.notice_until = time.monotonic() + 5.0

    def _show_topics(self, *, search: bool = False) -> None:
        self.app.layout.focus(self.search.control if search else self.topics)

    def _leave_topics(self) -> None:
        self.search.text = ""
        self.topic_row = self.topic_keys.index(self.watching)
        self.app.layout.focus(self.content)

    def _select_scope(self, scope: _Scope | None) -> None:
        if scope is not None and scope not in self.scopes:
            self._notify("这个会话已不可用。")
            return
        changed = self.watching != scope
        self.watching = scope
        self._leave_topics()
        if changed:
            self._reset_view()
            self._notify(f"正在查看 {self._topic_name(scope)}")

    def _reset_view(self) -> None:
        self.detail_key = None
        self.rows = []
        self.content_row = 0
        self.follow_logs = True
        self._keep = None
        self._request_view()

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

    def _cycle_log_mode(self) -> None:
        modes = PANEL_LOG_MODES
        self.log_mode = modes[(modes.index(self.log_mode) + 1) % len(modes)]
        if self.page == "Logs":
            self.follow_logs = True
        self._request_view()

    def _activate_row(self, key: str) -> None:
        if self.page == "Settings":
            if key == "log_mode":
                self._cycle_log_mode()
            else:
                self._toggle_setting(key)
            return
        self.detail_key = key
        self.content_row = 0
        self._leave_topics()
        self.rows = []
        self._keep = None
        self._request_view()

    def _close_detail(self) -> None:
        key, self.detail_key = self.detail_key, None
        self.content_row = 0
        self.rows = []
        self._keep = key
        self._request_view()

    def _scroll(self, delta: int, *, topics: bool) -> None:
        if self.confirm_stop:
            return
        if topics:
            self._show_topics(search=self._search_focused())
            self.topic_row = max(0, min(len(self.topic_keys) - 1, self.topic_row + delta))
            return
        if self._topics_focused():
            self._leave_topics()
        if self.page == "Settings":
            options = [index for index, row in enumerate(self.rows) if row.key is not None]
            selected = options.index(self.content_row)
            self.content_row = options[max(0, min(len(options) - 1, selected + delta))]
            return
        self.content_row = max(0, min(len(self.rows) - 1, self._content_cursor().y + delta))
        self.follow_logs = False

    def _toggle_sends(self) -> None:
        self._toggle_setting("delivery")

    def _toggle_setting(self, setting: str) -> None:
        if self._setting_task is None or self._setting_task.done():
            self._notify("等待 Bot 应用设置…")
            self._setting_task = self.app.create_background_task(self._update_status(toggle=setting))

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
        self.runtime.request_stop()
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
                self._activate_row(key)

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

        @keys.add("f", filter=normal & Condition(lambda: self.page in {"Outbox", "Logs"}
                                               and self.detail_key is None))
        def change_filter(_event):
            (self._cycle_log_mode if self.page == "Logs" else self._cycle_send_filter)()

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

    async def run(self, close: Future[None]) -> None:
        async def exit_on_stop() -> None:
            await asyncio.shield(asyncio.wrap_future(close))
            if not self.app.is_done:
                self.app.exit()

        def start_tasks() -> None:
            self.app.create_background_task(exit_on_stop())
            self.app.create_background_task(self._read_views())
            self.app.create_background_task(self._watch_status())

        with _capture_terminal_logs(self.logs):
            await self.app.run_async(pre_run=start_tasks, handle_sigint=False, set_exception_handler=False)


async def run_panel(bot: GroupAgent, config: AppConfig, stop: asyncio.Event) -> None:
    runtime = _PanelRuntime(bot, stop)
    close: Future[None] = Future()

    def terminal_thread() -> None:
        async def display() -> None:
            await _Panel(runtime, config).run(close)

        asyncio.run(display())

    terminal = asyncio.create_task(asyncio.to_thread(terminal_thread))
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((terminal, stopped), return_when=asyncio.FIRST_COMPLETED)
    finally:
        close.set_result(None)
        stopped.cancel()
        await asyncio.gather(terminal, stopped, return_exceptions=True)
    try:
        terminal.result()
    except EOFError:
        stop.set()
    except Exception as exc:
        log.error("terminal panel closed (error_type=%s), continuing with logs", type(exc).__name__)
