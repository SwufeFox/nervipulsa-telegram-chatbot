"""Stage reminders with a workflow and publish due occurrences as observations."""
from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from croniter import CroniterError, croniter

if TYPE_CHECKING:
    from app.store import Store


SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    reminder_id       TEXT PRIMARY KEY,
    chat_id           INTEGER NOT NULL,
    topic_id          INTEGER,
    workflow_id       TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
    anchor_message_id INTEGER,
    prompt            TEXT NOT NULL,
    schedule          TEXT NOT NULL,
    timezone          TEXT,
    next_due_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS reminders_scope ON reminders (chat_id, topic_id, next_due_at);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders (chat_id, next_due_at);
CREATE INDEX IF NOT EXISTS reminders_workflow ON reminders (workflow_id);
CREATE TRIGGER IF NOT EXISTS reminders_discard_failed_workflow
AFTER UPDATE OF state ON workflows
WHEN NEW.state IN ('failed', 'deferred')
BEGIN
    DELETE FROM reminders WHERE workflow_id = NEW.workflow_id;
END;
"""

MAX_SCHEDULE_CHARS = 128
MAX_PROMPT_CHARS = 500
MAX_RELATIVE_DELAY_SECONDS = 365 * 86_400
MAX_SCOPE_REMINDERS = 16
MAX_DUE_REMINDERS = 32
_RELATIVE_DELAY = re.compile(
    r"(?:in[ \t]+)?(?P<count>[0-9]+)[ \t]*"
    r"(?P<unit>s(?:econds?)?|m(?:inutes?)?|h(?:ours?)?|d(?:ays?)?|w(?:eeks?)?)",
    re.ASCII | re.IGNORECASE,
)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3_600, "d": 86_400, "w": 604_800}
_CRON_VALUE = r"(?:[0-9]{1,2}|[a-z]{3})"
_CRON_TERM = re.compile(rf"(?:\*|{_CRON_VALUE}(?:-{_CRON_VALUE})?)(?:/[0-9]+)?", re.ASCII)
# A leap-day schedule can span eight calendar years across a non-leap century.
_CRON_SEARCH_YEARS = 8

Scope = tuple[int, int | None]


class ReminderError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Reminder:
    reminder_id: str
    chat_id: int
    topic_id: int | None
    workflow_id: str
    anchor_message_id: int | None
    prompt: str
    schedule: str
    timezone: str | None
    next_due_at: float

    @property
    def recurring(self) -> bool:
        return self.timezone is not None


def _next_cron(schedule: str, zone: ZoneInfo, now: float) -> float:
    try:
        local_now = datetime.fromtimestamp(now, zone)
        return croniter(
            schedule, local_now, max_years_between_matches=_CRON_SEARCH_YEARS,
        ).get_next(float)
    except (CroniterError, OverflowError, OSError) as exc:
        raise ReminderError("invalid_schedule") from exc


def _next_schedule(schedule: str, zone: ZoneInfo, now: float) -> tuple[float, str | None]:
    relative = _RELATIVE_DELAY.fullmatch(schedule)
    if relative:
        seconds = int(relative["count"]) * _UNIT_SECONDS[relative["unit"][0].lower()]
        if not 1 <= seconds <= MAX_RELATIVE_DELAY_SECONDS:
            raise ReminderError("relative_delay_out_of_range")
        return now + seconds, None

    try:
        instant = datetime.fromisoformat(schedule)
    except ValueError:
        fields = schedule.lower().split()
        if len(fields) != 5 or any(
            _CRON_TERM.fullmatch(term) is None for field in fields for term in field.split(",")
        ):
            raise ReminderError("invalid_schedule") from None
        return _next_cron(" ".join(fields), zone, now), zone.key

    if instant.tzinfo is None:
        raise ReminderError("schedule_timezone_required")
    due_at = instant.timestamp()
    if due_at <= now:
        raise ReminderError("schedule_not_in_future")
    return due_at, None


class Reminders:
    def __init__(self, store: Store, timezone: str) -> None:
        self._store = store
        self._zone = ZoneInfo(timezone)

    def create(
        self, scope: Scope, *, workflow_id: str, anchor_message_id: int | None = None,
        prompt: str, schedule: str, now: float,
    ) -> Reminder:
        if not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_CHARS or not prompt.strip():
            raise ReminderError("invalid_purpose")
        if not isinstance(schedule, str) or len(schedule) > MAX_SCHEDULE_CHARS:
            raise ReminderError("invalid_schedule")
        if anchor_message_id is not None and (
            type(anchor_message_id) is not int or not 0 < anchor_message_id < 2**63
        ):
            raise ReminderError("invalid_anchor_message_id")

        schedule = " ".join(schedule.split())
        due_at, timezone = _next_schedule(schedule, self._zone, now)
        reminder_id = f"rem_{uuid.uuid4().hex}"
        reminder = Reminder(
            reminder_id, *scope, workflow_id, anchor_message_id,
            prompt.strip(), schedule, timezone, due_at,
        )
        with self._store._write(immediate=True) as conn:
            workflow = conn.execute(
                "SELECT state FROM workflows WHERE workflow_id = ? AND chat_id = ? AND topic_id IS ?",
                (workflow_id, *scope),
            ).fetchone()
            if workflow is None:
                raise ReminderError("workflow_not_found")
            if workflow["state"] not in {"running", "completed"}:
                raise ReminderError("workflow_not_completed")
            count = conn.execute("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND topic_id IS ?", scope).fetchone()[0]
            if count >= MAX_SCOPE_REMINDERS:
                raise ReminderError("reminder_limit_reached")
            conn.execute(
                "INSERT INTO reminders (reminder_id, chat_id, topic_id, workflow_id,"
                " anchor_message_id, prompt, schedule, timezone, next_due_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (reminder_id, *scope, workflow_id, anchor_message_id,
                 reminder.prompt, schedule, timezone, due_at),
            )
        return reminder

    def list(self, scope: Scope) -> list[Reminder]:
        rows = self._store._query(
            "SELECT * FROM reminders WHERE chat_id = ? AND topic_id IS ?"
            " ORDER BY next_due_at, rowid", scope,
        )
        return [Reminder(**row) for row in rows]

    def cancel(self, scope: Scope, reminder_id: str) -> bool:
        with self._store._write() as conn:
            deleted = conn.execute(
                "DELETE FROM reminders WHERE reminder_id = ? AND chat_id = ? AND topic_id IS ?",
                (reminder_id, *scope),
            )
        return bool(deleted.rowcount)

    def fire_due(self, allowed_chats: Collection[int], now: float) -> set[Scope]:
        """Publish at most one due occurrence per reminder and skip missed repeats."""
        if not allowed_chats:
            return set()
        placeholders = ",".join("?" for _ in allowed_chats)
        eligible = (
            " FROM reminders r JOIN workflows w ON w.workflow_id=r.workflow_id"
            " WHERE r.next_due_at<=? AND w.state='completed'"
            f" AND r.chat_id IN ({placeholders})"
        )
        params = (now, *allowed_chats)
        if not self._store._query("SELECT 1" + eligible + " LIMIT 1", params):
            return set()
        affected: set[Scope] = set()
        with self._store.batch(), self._store._write() as conn:
            rows = conn.execute("SELECT r.*" + eligible + " ORDER BY r.next_due_at, r.rowid LIMIT ?",
                                (*params, MAX_DUE_REMINDERS)).fetchall()
            for row in rows:
                if self._fire(conn, row, now):
                    affected.add((row["chat_id"], row["topic_id"]))
        return affected

    def _fire(self, conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> bool:
        reminder_id = row["reminder_id"]
        scheduled_at = row["next_due_at"]
        timezone = row["timezone"]
        sequence = self._store.append_synthetic_observation(
            dedupe_key=f"reminder:{reminder_id}:{scheduled_at}",
            chat_id=row["chat_id"], topic_id=row["topic_id"], kind="reminder",
            payload={
                "reminder_id": reminder_id,
                "purpose": row["prompt"],
                "anchor_message_id": row["anchor_message_id"],
                "scheduled_at": scheduled_at,
                "recurring": timezone is not None,
            },
        )
        if timezone is None:
            conn.execute("DELETE FROM reminders WHERE reminder_id = ?", (reminder_id,))
        else:
            next_due_at = _next_cron(row["schedule"], ZoneInfo(timezone), now)
            conn.execute(
                "UPDATE reminders SET next_due_at = ? WHERE reminder_id = ?",
                (next_due_at, reminder_id),
            )
        return sequence is not None
