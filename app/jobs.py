"""Durable background execution and same-scope result observations."""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Collection
from itertools import islice
from typing import Any

from app.workspace import MAX_CODE_CHARS, Workspace

SCHEMA = """
CREATE TABLE IF NOT EXISTS background_jobs (
    job_id                TEXT PRIMARY KEY,
    chat_id               INTEGER NOT NULL,
    topic_id              INTEGER,
    workflow_id           TEXT NOT NULL,
    anchor_message_id     INTEGER,
    kind                  TEXT NOT NULL CHECK (kind IN ('workspace', 'research')),
    brief                 TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN (
        'pending', 'running', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted'
    )),
    result_json           TEXT,
    error                 TEXT,
    observation_published INTEGER NOT NULL DEFAULT 0,
    created_at            REAL NOT NULL,
    updated_at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS background_jobs_scope
    ON background_jobs (chat_id, topic_id, created_at);
CREATE INDEX IF NOT EXISTS background_jobs_status
    ON background_jobs (status, created_at);
"""

MAX_RESEARCH_BRIEF_CHARS = 3_000
MAX_CONCURRENT_JOBS = 2
MAX_QUEUED_JOBS = 128
MAX_SCOPE_JOBS = 8
RESEARCH_TIMEOUT = 60
_ACTIVE = ('pending', 'running', 'cancelling')
_SECRET_FIELDS = frozenset({
    'api_key', 'access_token', 'auth', 'authorization', 'cookie', 'credentials',
    'headers', 'password', 'secret', 'token', 'error', 'exception',
})


def _error(code: str) -> dict[str, Any]:
    return {'ok': False, 'error': code}


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 250 and value.isascii() and all(
        char.isalnum() or char in '._:-' for char in value
    )


def _valid_scope(chat_id: int, topic_id: int | None) -> bool:
    return all(type(value) is int and -(2**63) <= value < 2**63
               for value in ((chat_id,) if topic_id is None else (chat_id, topic_id)))


def _bounded_result(result: dict) -> dict:
    """Bound traversal and serialized size independently of the provider's output."""
    remaining = 6_000
    nodes = 96

    def trim_string(value: str, limit: int) -> str:
        nonlocal remaining
        clean = value[:min(limit, remaining)].encode('utf-8', 'replace').decode('utf-8')
        remaining -= len(clean)
        return clean

    def trim(value: Any, depth: int) -> Any:
        nonlocal nodes
        if nodes <= 0 or depth > 4:
            return None
        nodes -= 1
        if isinstance(value, str):
            return trim_string(value, 4_000)
        if value is None or isinstance(value, bool):
            return value
        if type(value) is int:
            return value if value.bit_length() <= 64 else None
        if type(value) is float:
            return value if math.isfinite(value) else None
        if isinstance(value, dict):
            return {
                trim_string(key, 80): trim(item, depth + 1)
                for key, item in islice(value.items(), 32)
                if isinstance(key, str) and len(key) <= 80 and key.lower() not in _SECRET_FIELDS
                and remaining > 0 and nodes > 0
            }
        if isinstance(value, (list, tuple)):
            return [trim(item, depth + 1) for item in islice(value, 24) if nodes > 0]
        return None

    return trim(result, 0)


class Jobs:
    def __init__(
        self, store: Any, workspace: Workspace | None = None,
        research: Callable[[str], Awaitable[dict]] | None = None,
    ) -> None:
        self.store = store
        self.workspace = workspace
        self.research = research
        self._tasks: dict[str, tuple[tuple[int, int | None], asyncio.Task]] = {}
        self._wakes: set[tuple[int, int | None]] = set()
        self._recovered = False
        self._closing = False

    def start(
        self, chat_id: int, topic_id: int | None, *, workflow_id: str,
        anchor_message_id: int | None, kind: str, brief: str, job_id: str | None = None,
    ) -> dict:
        if not _valid_scope(chat_id, topic_id):
            return _error('invalid_job_scope')
        if not isinstance(kind, str) or kind not in ('workspace', 'research'):
            return _error('invalid_job_kind')
        limit = MAX_CODE_CHARS if kind == 'workspace' else MAX_RESEARCH_BRIEF_CHARS
        if not isinstance(brief, str) or not brief.strip() or len(brief) > limit:
            return _error('invalid_job_brief')
        try:
            brief.encode('utf-8')
        except UnicodeEncodeError:
            return _error('invalid_job_brief')
        if not _valid_id(workflow_id) or (job_id is not None and not _valid_id(job_id)):
            return _error('invalid_job_origin')
        if anchor_message_id is not None and (
            type(anchor_message_id) is not int or not 0 < anchor_message_id <= 2**63 - 1
        ):
            return _error('invalid_job_origin')
        if job_id is None:
            job_id = uuid.uuid4().hex
        with self.store._write(immediate=True) as conn:
            existing = conn.execute('SELECT * FROM background_jobs WHERE job_id = ?', (job_id,)).fetchone()
            if existing is not None:
                keys = ('chat_id', 'topic_id', 'workflow_id', 'anchor_message_id', 'kind', 'brief')
                if tuple(existing[key] for key in keys) != (
                    chat_id, topic_id, workflow_id, anchor_message_id, kind, brief,
                ):
                    return _error('job_conflict')
                return self._receipt(existing)
            if self._closing:
                return _error('jobs_stopping')
            if kind == 'workspace' and self.workspace is None:
                return _error('workspace_disabled')
            if kind == 'research' and self.research is None:
                return _error('research_disabled')
            workflow = conn.execute(
                'SELECT state FROM workflows WHERE workflow_id = ? AND chat_id = ? AND topic_id IS ?',
                (workflow_id, chat_id, topic_id),
            ).fetchone()
            if workflow is None or workflow['state'] not in ('running', 'completed'):
                return _error('workflow_not_available')
            total, scoped = conn.execute(
                'SELECT COUNT(*), COALESCE(SUM(chat_id = ? AND topic_id IS ?), 0)'
                ' FROM background_jobs WHERE status IN (?, ?, ?)', (chat_id, topic_id, *_ACTIVE),
            ).fetchone()
            if total >= MAX_QUEUED_JOBS or scoped >= MAX_SCOPE_JOBS:
                return _error('job_queue_full')
            now = self.store._now()
            conn.execute(
                'INSERT INTO background_jobs (job_id, chat_id, topic_id, workflow_id, anchor_message_id,'
                ' kind, brief, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (job_id, chat_id, topic_id, workflow_id, anchor_message_id, kind, brief, 'pending', now, now),
            )
            row = conn.execute('SELECT * FROM background_jobs WHERE job_id = ?', (job_id,)).fetchone()
            return self._receipt(row)

    def list(self, chat_id: int, topic_id: int | None, *, limit: int = 10) -> dict:
        if not _valid_scope(chat_id, topic_id):
            return _error('invalid_job_scope')
        if type(limit) is not int or not 1 <= limit <= 20:
            return _error('invalid_job_limit')
        rows = self.store._query(
            'SELECT * FROM background_jobs WHERE chat_id = ? AND topic_id IS ?'
            ' ORDER BY created_at DESC, rowid DESC LIMIT ?', (chat_id, topic_id, limit),
        )
        return {'ok': True, 'jobs': [self._describe(row) for row in rows]}

    def cancel(self, chat_id: int, topic_id: int | None, job_id: str) -> dict:
        if not _valid_scope(chat_id, topic_id):
            return _error('invalid_job_scope')
        if not _valid_id(job_id):
            return _error('unknown_job')
        wake = None
        with self.store.batch():
            rows = self.store._query(
                'SELECT * FROM background_jobs WHERE job_id = ? AND chat_id = ? AND topic_id IS ?',
                (job_id, chat_id, topic_id),
            )
            if not rows:
                return _error('unknown_job')
            row = rows[0]
            if row['status'] == 'pending':
                wake = self._finish(row, 'cancelled', error='cancelled_before_execution')
            elif row['status'] == 'running':
                with self.store._write() as conn:
                    conn.execute(
                        "UPDATE background_jobs SET status = 'cancelling', updated_at = ? WHERE job_id = ?",
                        (self.store._now(), job_id),
                    )
            row = self.store._query('SELECT * FROM background_jobs WHERE job_id = ?', (job_id,))[0]
        if wake is not None:
            self._wakes.add(wake)
        if row['status'] == 'cancelling' and job_id in self._tasks:
            task = self._tasks[job_id][1]
            if not task.cancelling():
                task.cancel()
        return self._receipt(row)

    async def tick(
        self, *, allowed_chat_ids: Collection[int] | None = None,
    ) -> set[tuple[int, int | None]]:
        """Schedule work without waiting for containers or research to finish."""
        if self._closing:
            return set()
        if not self._recovered:
            for row in self.store._query("SELECT * FROM background_jobs WHERE status IN ('running', 'cancelling')"):
                self._finish_and_wake(row, 'interrupted', error='execution_outcome_unconfirmed')
            self._recovered = True
        self._reconcile_origins()

        busy = {scope for scope, _task in self._tasks.values()}
        available = MAX_CONCURRENT_JOBS - len(self._tasks)
        if available > 0:
            rows = self.store._query(
                "SELECT j.* FROM background_jobs j JOIN workflows w USING (workflow_id)"
                " WHERE j.status = 'pending' AND w.state = 'completed'"
                ' ORDER BY j.created_at, j.rowid',
            )
            for row in rows:
                scope = self._scope(row)
                if scope in busy or (allowed_chat_ids is not None and scope[0] not in allowed_chat_ids):
                    continue
                job_id = str(row['job_id'])
                self._tasks[job_id] = (scope, asyncio.create_task(self._execute(row)))
                busy.add(scope)
                available -= 1
                if available == 0:
                    break

        wakes = self._wakes if allowed_chat_ids is None else {
            scope for scope in self._wakes if scope[0] in allowed_chat_ids
        }
        self._wakes = self._wakes - wakes
        return wakes

    async def shutdown(self) -> None:
        self._closing = True
        tasks = [task for _scope, task in self._tasks.values()]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _execute(self, row: sqlite3.Row) -> None:
        job_id = str(row['job_id'])
        try:
            with self.store._write(immediate=True) as conn:
                claimed = conn.execute(
                    "UPDATE background_jobs SET status = 'running', updated_at = ?"
                    " WHERE job_id = ? AND status = 'pending' AND EXISTS ("
                    " SELECT 1 FROM workflows w WHERE w.workflow_id = background_jobs.workflow_id"
                    " AND w.chat_id = background_jobs.chat_id AND w.topic_id IS background_jobs.topic_id"
                    " AND w.state = 'completed')", (self.store._now(), job_id),
                ).rowcount
            if not claimed:
                return
            try:
                status, result, error = await self._perform(row)
            except asyncio.CancelledError:
                if self._cancellation_requested(job_id):
                    self._finish_and_wake(row, 'cancelled', error='cancelled_during_execution')
                else:
                    self._finish_and_wake(row, 'interrupted', error='execution_outcome_unconfirmed')
                raise
            if self._cancellation_requested(job_id):
                self._finish_and_wake(row, 'cancelled', error='cancelled_during_execution')
            else:
                self._finish_and_wake(row, status, result=result, error=error)
        finally:
            self._tasks.pop(job_id, None)

    async def _perform(self, row: sqlite3.Row) -> tuple[str, dict | None, str | None]:
        kind = str(row['kind'])
        try:
            if kind == 'workspace':
                if self.workspace is None:
                    return 'failed', None, 'workspace_disabled'
                response = await self.workspace.run(*self._scope(row), str(row['brief']))
                if response.get('ok') is not True:
                    return 'failed', _bounded_result(response), response['error']
                if 'files' in response:
                    response = {'files': response['files'], **response}
            else:
                if self.research is None:
                    return 'failed', None, 'research_disabled'
                async with asyncio.timeout(RESEARCH_TIMEOUT):
                    response = await self.research(str(row['brief']))
                if not isinstance(response, dict) or response.get('ok') is False:
                    return 'failed', None, 'research_failed'
            return 'completed', _bounded_result(response), None
        except TimeoutError:
            return 'failed', None, f'{kind}_timeout'
        except Exception:
            return 'failed', None, f'{kind}_failed'

    def _cancellation_requested(self, job_id: str) -> bool:
        return bool(self.store._query(
            "SELECT 1 FROM background_jobs WHERE job_id = ? AND status = 'cancelling'", (job_id,),
        ))

    def _reconcile_origins(self) -> None:
        unavailable_origin = (
            " WHERE status='pending' AND NOT EXISTS (SELECT 1 FROM workflows w"
            " WHERE w.workflow_id=background_jobs.workflow_id AND w.chat_id=background_jobs.chat_id"
            " AND w.topic_id IS background_jobs.topic_id AND w.state IN ('running', 'completed'))"
        )
        if self.store._query("SELECT 1 FROM background_jobs" + unavailable_origin + " LIMIT 1"):
            with self.store._write(immediate=True) as conn:
                conn.execute(
                    "UPDATE background_jobs SET status='cancelled', error='workflow_not_completed', updated_at=?"
                    + unavailable_origin, (self.store._now(),),
                )
        for row in self.store._query(
            'SELECT j.* FROM background_jobs j JOIN workflows w USING (workflow_id)'
            " WHERE j.status = 'cancelled' AND j.error = 'cancelled_before_execution'"
            " AND j.observation_published = 0 AND w.state = 'completed'",
        ):
            with self.store.batch():
                wake = self._publish(row)
            if wake is not None:
                self._wakes.add(wake)

    def _finish_and_wake(
        self, row: sqlite3.Row, status: str, *, result: dict | None = None, error: str | None = None,
    ) -> None:
        with self.store.batch():
            wake = self._finish(row, status, result=result, error=error)
        if wake is not None:
            self._wakes.add(wake)

    def _finish(
        self, row: sqlite3.Row, status: str, *, result: dict | None = None, error: str | None = None,
    ) -> tuple[int, int | None] | None:
        with self.store._write() as conn:
            cursor = conn.execute(
                'UPDATE background_jobs SET status = ?, result_json = ?, error = ?, updated_at = ?'
                ' WHERE job_id = ? AND status IN (?, ?, ?)',
                (status, json.dumps(result, ensure_ascii=False) if result is not None else None,
                 error, self.store._now(), row['job_id'], *_ACTIVE),
            )
            if not cursor.rowcount:
                return None
            final = conn.execute('SELECT * FROM background_jobs WHERE job_id = ?', (row['job_id'],)).fetchone()
        return self._publish(final)

    def _publish(self, row: sqlite3.Row) -> tuple[int, int | None] | None:
        if row['observation_published'] or not self.store._query(
            "SELECT 1 FROM workflows WHERE workflow_id = ? AND chat_id = ? AND topic_id IS ? AND state = 'completed'",
            (row['workflow_id'], *self._scope(row)),
        ):
            return None
        chat_id, topic_id = self._scope(row)
        sequence = self.store.append_synthetic_observation(
            dedupe_key=f"job-result:{row['job_id']}", chat_id=chat_id, topic_id=topic_id,
            kind='job_result', payload=self._describe(row),
        )
        with self.store._write() as conn:
            conn.execute('UPDATE background_jobs SET observation_published = 1 WHERE job_id = ?', (row['job_id'],))
        return (chat_id, topic_id) if sequence is not None else None

    @staticmethod
    def _scope(row: sqlite3.Row) -> tuple[int, int | None]:
        return row['chat_id'], row['topic_id']

    @staticmethod
    def _receipt(row: sqlite3.Row) -> dict:
        return {'ok': True, 'job_id': row['job_id'], 'status': row['status']}

    @staticmethod
    def _describe(row: sqlite3.Row) -> dict:
        origin = {'workflow_id': row['workflow_id'], 'anchor_message_id': row['anchor_message_id']}
        result = {'job_id': row['job_id'], 'kind': row['kind'], 'status': row['status'], **origin, 'origin': origin}
        if row['result_json'] is not None:
            result['result'] = json.loads(row['result_json'])
        if row['error'] is not None:
            result['error'] = row['error']
        if row['kind'] == 'workspace' and row['status'] in ('interrupted', 'cancelled') and (
            row['error'] != 'cancelled_before_execution'
        ):
            result['note'] = 'Workspace changes may have been committed. Check the workspace before repeating the job.'
        return result
