"""Scoped reminder scheduling, workflow staging and restart behavior."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import pytest

from app.reminders import ReminderError, Reminders
from app.store import Store
from conftest import FakeClock


CHAT = -100_001
OTHER_CHAT = -100_002
SCOPE = (CHAT, 17)


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def _open_workflow(store: Store, scope: tuple[int, int | None] = SCOPE) -> str:
    return store.open_workflow(
        chat_id=scope[0], topic_id=scope[1], first_sequence=0, last_sequence=0,
        workflow_id=f"workflow:{scope[0]}:{scope[1]}",
    )


def test_staged_one_shot_survives_restart_and_fires_once(tmp_path, clock):
    path = tmp_path / "bot.sqlite3"
    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "UTC")
        workflow_id = _open_workflow(store)
        reminder = reminders.create(
            SCOPE, workflow_id=workflow_id, anchor_message_id=42,
            prompt="Check the discussion", schedule="in 30 minutes", now=clock(),
        )
        assert reminder.next_due_at == clock.advance(30 * 60)
        assert not reminder.recurring
        assert reminders.fire_due({CHAT}, clock()) == set()
        assert store.pending_observations(*SCOPE) == []
        assert store.close_workflow(workflow_id, "completed")
    finally:
        store.close()

    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "UTC")
        assert reminders.list(SCOPE) == [reminder]
        assert reminders.fire_due({OTHER_CHAT}, clock()) == set()
        assert reminders.fire_due({CHAT}, clock()) == {SCOPE}
        assert reminders.fire_due({CHAT}, clock()) == set()
        assert reminders.list(SCOPE) == []
        assert store.scopes_with_pending_observations() == [SCOPE]
        (row,) = store.pending_observations(*SCOPE)
        assert row["kind"] == "reminder"
        assert row["received_at"] == clock()
        assert json.loads(row["payload_json"]) == {
            "reminder_id": reminder.reminder_id,
            "purpose": "Check the discussion",
            "anchor_message_id": 42,
            "scheduled_at": clock(),
            "recurring": False,
        }
    finally:
        store.close()


def test_absolute_one_shot_is_scoped_and_cancellable_after_restart(tmp_path):
    path = tmp_path / "bot.sqlite3"
    clock = FakeClock(_epoch("2024-01-01T00:00:00Z"))
    no_topic = (CHAT, None)
    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "UTC")
        workflow_id = _open_workflow(store, no_topic)
        reminder = reminders.create(
            no_topic, workflow_id=workflow_id, prompt="One time only",
            schedule="2024-01-02T15:00:00+09:00", now=clock(),
        )
        assert reminder.next_due_at == _epoch("2024-01-02T06:00:00Z")
        assert store.close_workflow(workflow_id, "completed")
        with pytest.raises(ReminderError, match="^workflow_not_found$"):
            reminders.create(
                SCOPE, workflow_id=workflow_id, prompt="Cross-topic",
                schedule="1m", now=clock(),
            )
    finally:
        store.close()

    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "UTC")
        assert reminders.list(SCOPE) == []
        assert not reminders.cancel(SCOPE, reminder.reminder_id)
        assert reminders.list(no_topic) == [reminder]
        assert reminders.cancel(no_topic, reminder.reminder_id)
        assert not reminders.cancel(no_topic, reminder.reminder_id)
        assert reminders.fire_due({CHAT}, clock.advance(2 * 86_400)) == set()
    finally:
        store.close()


@pytest.mark.parametrize("state", ["failed", "deferred"])
def test_failed_or_deferred_workflow_discards_staged_reminders(store, clock, state):
    reminders = Reminders(store, "UTC")
    workflow_id = _open_workflow(store)
    reminders.create(
        SCOPE, workflow_id=workflow_id, prompt="Future task", schedule="1d", now=clock(),
    )
    assert store.close_workflow(workflow_id, state)
    assert reminders.list(SCOPE) == []
    assert reminders.fire_due({CHAT}, clock.advance(2 * 86_400)) == set()
    assert store.pending_observations(*SCOPE) == []
    with pytest.raises(ReminderError, match="^workflow_not_completed$"):
        reminders.create(
            SCOPE, workflow_id=workflow_id, prompt="Future task", schedule="1d", now=clock(),
        )


def test_cron_keeps_its_timezone_across_dst_and_restart(tmp_path):
    path = tmp_path / "bot.sqlite3"
    clock = FakeClock(_epoch("2024-03-08T12:00:00Z"))
    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "America/New_York")
        workflow_id = _open_workflow(store)
        reminder = reminders.create(
            SCOPE, workflow_id=workflow_id, prompt="Weekday check-in",
            schedule="0 9 * * MON-FRI", now=clock(),
        )
        assert reminder.next_due_at == _epoch("2024-03-08T14:00:00Z")
        assert reminder.recurring
        assert store.close_workflow(workflow_id, "completed")
    finally:
        store.close()

    clock.now = _epoch("2024-03-11T13:01:00Z")
    store = Store(path, clock=clock)
    try:
        reminders = Reminders(store, "Asia/Tokyo")
        assert reminders.fire_due({CHAT}, clock()) == {SCOPE}
        (next_reminder,) = reminders.list(SCOPE)
        assert next_reminder.timezone == "America/New_York"
        assert next_reminder.next_due_at == _epoch("2024-03-12T13:00:00Z")
        assert reminders.fire_due({CHAT}, clock()) == set()
        (row,) = store.pending_observations(*SCOPE)
        payload = json.loads(row["payload_json"])
        assert payload["scheduled_at"] == reminder.next_due_at
        assert payload["recurring"] is True
    finally:
        store.close()


def test_cron_fall_back_has_distinct_occurrences(store):
    now = _epoch("2024-11-03T05:00:00Z")
    reminders = Reminders(store, "America/New_York")
    workflow_id = _open_workflow(store)
    reminder = reminders.create(
        SCOPE, workflow_id=workflow_id, prompt="Nightly check",
        schedule="30 1 * * *", now=now,
    )
    assert store.close_workflow(workflow_id, "completed")
    first = _epoch("2024-11-03T05:30:00Z")
    second = _epoch("2024-11-03T06:30:00Z")
    assert reminder.next_due_at == first
    assert reminders.fire_due({CHAT}, first) == {SCOPE}
    assert reminders.list(SCOPE)[0].next_due_at == second
    assert reminders.fire_due({CHAT}, second) == {SCOPE}
    assert reminders.list(SCOPE)[0].next_due_at == _epoch("2024-11-04T06:30:00Z")
    assert [json.loads(row["payload_json"])["scheduled_at"]
            for row in store.pending_observations(*SCOPE)] == [first, second]


def test_cron_coalesces_years_of_missed_minute_occurrences(store):
    now = _epoch("2024-01-01T00:00:12Z")
    reminders = Reminders(store, "UTC")
    workflow_id = _open_workflow(store)
    reminder = reminders.create(
        SCOPE, workflow_id=workflow_id, prompt="Frequent check",
        schedule="* * * * *", now=now,
    )
    assert reminder.next_due_at == _epoch("2024-01-01T00:01:00Z")
    assert store.close_workflow(workflow_id, "completed")
    much_later = _epoch("2054-01-01T00:00:34Z")
    assert reminders.fire_due({CHAT}, much_later) == {SCOPE}
    assert reminders.fire_due({CHAT}, much_later) == set()
    assert reminders.list(SCOPE)[0].next_due_at == _epoch("2054-01-01T00:01:00Z")
    assert len(store.pending_observations(*SCOPE)) == 1


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ("5,10-20/5 9 * * MON-FRI", "2024-02-05T09:05:00Z"),
        ("0 9 31 FEB MON", "2024-02-05T09:00:00Z"),
        ("0 9 * * 7", "2024-02-04T09:00:00Z"),
    ],
)
def test_five_field_cron_supports_lists_ranges_steps_and_names(store, schedule, expected):
    reminders = Reminders(store, "UTC")
    reminder = reminders.create(
        SCOPE, workflow_id=_open_workflow(store), prompt="Check in",
        schedule=schedule, now=_epoch("2024-02-03T00:00:00Z"),
    )
    assert reminder.next_due_at == _epoch(expected)


@pytest.mark.parametrize(
    ("schedule", "reason"),
    [
        ("0s", "relative_delay_out_of_range"),
        ("366d", "relative_delay_out_of_range"),
        ("2027-01-01T09:00:00", "schedule_timezone_required"),
        ("2000-01-01T00:00:00Z", "schedule_not_in_future"),
        ("0 0 31 2 *", "invalid_schedule"),
        ("*/0 * * * *", "invalid_schedule"),
        ("R 0 * * *", "invalid_schedule"),
        ("0 0 * * * *", "invalid_schedule"),
    ],
)
def test_invalid_schedule_creates_no_reminder(store, clock, schedule, reason):
    reminders = Reminders(store, "UTC")
    with pytest.raises(ReminderError, match=f"^{reason}$"):
        reminders.create(
            SCOPE, workflow_id=_open_workflow(store), prompt="Check later",
            schedule=schedule, now=clock(),
        )
    assert reminders.list(SCOPE) == []


def test_reminder_observation_rolls_back_with_reminder_state(store, clock):
    reminders = Reminders(store, "UTC")
    workflow_id = _open_workflow(store)
    reminder = reminders.create(
        SCOPE, workflow_id=workflow_id, prompt="Try again", schedule="1s", now=clock(),
    )
    assert store.close_workflow(workflow_id, "completed")
    with store._write() as conn:
        conn.execute(
            "CREATE TEMP TRIGGER fail_reminder_delete BEFORE DELETE ON reminders BEGIN"
            " SELECT RAISE(ABORT, 'write interrupted'); END"
        )
    clock.advance(1)
    with pytest.raises(sqlite3.IntegrityError, match="write interrupted"):
        reminders.fire_due({CHAT}, clock())
    assert store.pending_observations(*SCOPE) == []
    assert reminders.list(SCOPE) == [reminder]
    with store._write() as conn:
        conn.execute("DROP TRIGGER fail_reminder_delete")
    assert reminders.fire_due({CHAT}, clock()) == {SCOPE}
    assert len(store.pending_observations(*SCOPE)) == 1


def test_purge_chat_removes_reminders_across_topics(store, clock):
    reminders = Reminders(store, "UTC")
    no_topic = (CHAT, None)
    other_scope = (OTHER_CHAT, SCOPE[1])
    for scope in (SCOPE, no_topic, other_scope):
        workflow_id = _open_workflow(store, scope)
        reminders.create(
            scope, workflow_id=workflow_id, prompt="Scoped task", schedule="1s", now=clock(),
        )
        assert store.close_workflow(workflow_id, "completed")
    store.purge_chat(CHAT)
    assert reminders.list(SCOPE) == reminders.list(no_topic) == []
    assert reminders.fire_due({CHAT, OTHER_CHAT}, clock.advance(1)) == {other_scope}
