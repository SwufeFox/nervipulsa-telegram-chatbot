"""Bounded semantic search over accepted, scoped dialogue observations."""
from __future__ import annotations

import asyncio
import hashlib
import heapq
import json
import math
import sqlite3
import struct
import time
from collections.abc import Collection
from operator import mul
from typing import TYPE_CHECKING, Any

import httpx

from app.memory import MAX_RECALL_QUERY_CHARS, MAX_RECALL_RESULTS

if TYPE_CHECKING:
    from app.store import Store

MAX_BATCH_SIZE = 32
MAX_CANDIDATES = 1024
_MAX_EMBEDDING_CHARS = 4096
_MAX_DIMENSIONS = 4096
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_INTEGER = (1 << 63) - 1
_DIALOGUE = "('message', 'message_edit', 'bot_message')"
_OBSERVATION_TIME = "COALESCE(CAST(json_extract(o.payload_json, '$.created_at') AS REAL), o.received_at)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS semantic_scopes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    topic_id INTEGER,
    identity TEXT NOT NULL,
    indexed_through INTEGER NOT NULL DEFAULT 0,
    dimensions INTEGER,
    failure_sequence INTEGER,
    failure_reason TEXT,
    last_attempt_at REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS semantic_scopes_with_topic
    ON semantic_scopes (chat_id, topic_id) WHERE topic_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS semantic_scopes_without_topic
    ON semantic_scopes (chat_id) WHERE topic_id IS NULL;

CREATE TABLE IF NOT EXISTS semantic_embeddings (
    sequence INTEGER PRIMARY KEY REFERENCES observation_events (sequence) ON DELETE CASCADE,
    scope_id INTEGER NOT NULL REFERENCES semantic_scopes (id) ON DELETE CASCADE,
    vector BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS semantic_embeddings_scope ON semantic_embeddings (scope_id, sequence);
"""


class EmbeddingError(Exception):
    """An embedding failure with a fixed reason safe for a tool receipt."""


class OpenAIEmbeddings:
    """Post bounded batches to one configured OpenAI-compatible embeddings URL."""

    def __init__(self, endpoint: str, *, model: str, api_key: str = "", timeout: float = 8.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        try:
            url = httpx.URL(endpoint)
        except (httpx.InvalidURL, TypeError, ValueError):
            raise ValueError("invalid_embedding_endpoint") from None
        if (url.scheme not in {"http", "https"} or not url.host
                or url.userinfo or url.fragment):
            raise ValueError("invalid_embedding_endpoint")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("invalid_embedding_model")
        if not _finite_number(timeout) or timeout <= 0:
            raise ValueError("invalid_embedding_timeout")
        self._endpoint = url
        self._model = model
        self._timeout = timeout
        self._headers = {"Accept-Encoding": "identity"}
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._transport = transport
        # Authentication can rotate independently of the endpoint/model's vector space.
        identity = json.dumps(["openai-embeddings-v1", str(url), model]).encode()
        self.identity = hashlib.sha256(identity).hexdigest()

    async def embed(self, texts: list[str]) -> list[tuple[float, ...]]:
        """Return unit vectors in the same order as the input texts."""
        if not 1 <= len(texts) <= MAX_BATCH_SIZE or any(
            not 1 <= len(text) <= _MAX_EMBEDDING_CHARS for text in texts
        ):
            raise ValueError("invalid_embedding_input")
        try:
            async with asyncio.timeout(self._timeout):
                async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False,
                                             trust_env=False, transport=self._transport) as client:
                    async with client.stream(
                        "POST", self._endpoint, headers=self._headers,
                        json={"model": self._model, "input": texts},
                    ) as response:
                        if response.status_code in {401, 403}:
                            raise EmbeddingError("embedding_provider_authentication_failed")
                        if response.status_code == 429:
                            raise EmbeddingError("embedding_provider_rate_limited")
                        if not response.is_success:
                            raise EmbeddingError("embedding_provider_unavailable")
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise EmbeddingError("invalid_embedding_response")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                                raise EmbeddingError("invalid_embedding_response")
                            body.extend(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise EmbeddingError("embedding_provider_timeout") from None
        except UnicodeEncodeError:
            raise ValueError("invalid_embedding_input") from None
        except httpx.HTTPError:
            raise EmbeddingError("embedding_provider_unavailable") from None
        try:
            return _decode_vectors(json.loads(body), len(texts))
        except (ValueError, RecursionError, OverflowError):
            raise EmbeddingError("invalid_embedding_response") from None


def _decode_vectors(body: Any, count: int) -> list[tuple[float, ...]]:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != count:
        raise ValueError("invalid data")
    by_index: dict[int, tuple[float, ...]] = {}
    dimensions = None
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("invalid item")
        index, values = item.get("index"), item.get("embedding")
        if type(index) is not int or not 0 <= index < count or index in by_index:
            raise ValueError("invalid index")
        if (not isinstance(values, list) or not 1 <= len(values) <= _MAX_DIMENSIONS
                or (dimensions is not None and len(values) != dimensions)
                or not all(_finite_number(value) for value in values)):
            raise ValueError("invalid vector")
        magnitude = math.hypot(*values)
        if not math.isfinite(magnitude) or magnitude == 0:
            raise ValueError("invalid magnitude")
        dimensions = len(values)
        by_index[index] = tuple(value / magnitude for value in values)
    return [by_index[index] for index in range(count)]


def _finite_number(value: Any) -> bool:
    if type(value) not in (float, int):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_sequence(value: Any, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= _MAX_INTEGER


def _text(payload: dict[str, Any]) -> str:
    text = payload.get("text")
    return text[:_MAX_EMBEDDING_CHARS].strip() if isinstance(text, str) else ""


def _state(conn: sqlite3.Connection, chat_id: int, topic_id: int | None) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM semantic_scopes WHERE chat_id=? AND topic_id IS ?", (chat_id, topic_id),
    ).fetchone()


def _coverage(state: sqlite3.Row | None, required: int, through: int, *,
              reason: str | None = None, evaluated: int = 0,
              scan_truncated: bool = False) -> dict[str, Any]:
    cursor = state["indexed_through"] if state is not None else 0
    index_complete = cursor >= required
    if reason is None and not index_complete:
        reason = "semantic_index_pending"
        if state is not None and state["failure_sequence"] is not None and state["failure_sequence"] <= through:
            reason = state["failure_reason"]
    if reason is None and scan_truncated:
        reason = "semantic_scan_truncated"
    return {
        "requested_through": through,
        "indexed_through": through if index_complete else cursor,
        "index_complete": index_complete,
        "complete": index_complete and not scan_truncated and reason is None,
        "reason": reason,
        "evaluated_candidates": evaluated,
        "scan_truncated": scan_truncated,
    }


class SemanticIndex:
    """Index dialogue in sequence batches and rank matching evidence by cosine similarity."""

    def __init__(self, store: Store, provider: OpenAIEmbeddings, *, batch_size: int = 16) -> None:
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise ValueError("invalid_embedding_batch_size")
        self._store = store
        self._provider = provider
        self._batch_size = batch_size

    def pending_scopes(self, *, limit: int = 16,
                       allowed_chat_ids: Collection[int] | None = None) -> list[tuple[int, int | None, int]]:
        """Oldest attempts first so a failing scope cannot starve the others."""
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("invalid_semantic_scope_limit")
        if allowed_chat_ids is not None and not allowed_chat_ids:
            return []
        allowed = ""
        params: list[Any] = [self._provider.identity]
        if allowed_chat_ids is not None:
            allowed = " AND o.chat_id IN (" + ",".join("?" for _ in allowed_chat_ids) + ")"
            params.extend(allowed_chat_ids)
        rows = self._store._query(
            "SELECT o.chat_id, o.topic_id, MAX(o.sequence) AS through_sequence"
            " FROM observation_events o LEFT JOIN semantic_scopes s"
            " ON s.chat_id=o.chat_id AND s.topic_id IS o.topic_id AND s.identity=?"
            f" WHERE o.kind IN {_DIALOGUE} AND o.sequence>COALESCE(s.indexed_through, 0)" + allowed +
            " GROUP BY o.chat_id, o.topic_id"
            " ORDER BY COALESCE(s.last_attempt_at, 0), through_sequence LIMIT ?",
            (*params, limit),
        )
        return [(row["chat_id"], row["topic_id"], row["through_sequence"]) for row in rows]

    def _latest(self, conn: sqlite3.Connection, chat_id: int, topic_id: int | None,
                through: int) -> int:
        return conn.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM observation_events WHERE chat_id=?"
            f" AND topic_id IS ? AND sequence<=? AND kind IN {_DIALOGUE}",
            (chat_id, topic_id, through),
        ).fetchone()[0]

    async def advance(self, chat_id: int, topic_id: int | None, through_sequence: int) -> dict[str, Any]:
        """Commit at most one batch. Leave the cursor in place after a failed request."""
        if not _valid_sequence(through_sequence):
            raise ValueError("invalid_source")
        identity = self._provider.identity
        with self._store._write(immediate=True) as conn:
            required = self._latest(conn, chat_id, topic_id, through_sequence)
            if not required:
                return _coverage(None, required, through_sequence)
            state = _state(conn, chat_id, topic_id)
            if state is not None and state["identity"] != identity:
                conn.execute("DELETE FROM semantic_scopes WHERE id=?", (state["id"],))
                state = None
            if required <= (state["indexed_through"] if state is not None else 0):
                return _coverage(state, required, through_sequence)
            if state is None:
                conn.execute("INSERT INTO semantic_scopes (chat_id, topic_id, identity) VALUES (?, ?, ?)",
                             (chat_id, topic_id, identity))
                state = _state(conn, chat_id, topic_id)
                assert state is not None
            state_id, cursor = state["id"], state["indexed_through"]
            rows = conn.execute(
                "SELECT sequence, payload_json FROM observation_events WHERE chat_id=? AND topic_id IS ?"
                f" AND sequence>? AND sequence<=? AND kind IN {_DIALOGUE} ORDER BY sequence LIMIT ?",
                (chat_id, topic_id, cursor, required, self._batch_size),
            ).fetchall()
            conn.execute("UPDATE semantic_scopes SET last_attempt_at=? WHERE id=?", (time.time(), state_id))

        documents = []
        for row in rows:
            text = _text(json.loads(row["payload_json"]))
            if text:
                documents.append((row["sequence"], text))
        vectors = []
        dimensions = state["dimensions"]
        failure = None
        if documents:
            try:
                vectors = await self._provider.embed([text for _, text in documents])
                if dimensions is not None and dimensions != len(vectors[0]):
                    raise EmbeddingError("embedding_dimensions_changed")
                dimensions = len(vectors[0])
            except EmbeddingError as exc:
                failure = str(exc)

        with self._store._write(immediate=True) as conn:
            # A purge, model switch, or concurrent successful advance may have replaced this work.
            current = _state(conn, chat_id, topic_id)
            if current is None or current["id"] != state_id or current["indexed_through"] != cursor:
                if current is not None and current["identity"] != identity:
                    current = None
                required = self._latest(conn, chat_id, topic_id, through_sequence)
                return _coverage(current, required, through_sequence)
            if failure is not None:
                conn.execute(
                    "UPDATE semantic_scopes SET failure_sequence=?, failure_reason=? WHERE id=?",
                    (documents[0][0], failure, state_id),
                )
            else:
                if vectors:
                    pack = struct.Struct(f"<{dimensions}f").pack
                    conn.executemany(
                        "INSERT INTO semantic_embeddings (sequence, scope_id, vector) VALUES (?, ?, ?)",
                        ((sequence, state_id, pack(*vector)) for (sequence, _), vector in zip(documents, vectors)),
                    )
                conn.execute(
                    "UPDATE semantic_scopes SET indexed_through=?, dimensions=?,"
                    " failure_reason=NULL, failure_sequence=NULL WHERE id=?",
                    (rows[-1]["sequence"], dimensions, state_id),
                )
            return _coverage(_state(conn, chat_id, topic_id), required, through_sequence)

    async def search(self, chat_id: int, topic_id: int | None, *, query: str, observed_through: int,
                     limit: int = 5, person_id: int | None = None, message_id: int | None = None,
                     reply_to: int | None = None, since: float | None = None, until: float | None = None,
                     before_sequence: int | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return scoped evidence from the currently indexed portion of the frozen snapshot."""
        if (type(query) is not str or not 1 <= len(query) <= MAX_RECALL_QUERY_CHARS or not query.strip()
                or type(limit) is not int or not 1 <= limit <= MAX_RECALL_RESULTS):
            raise ValueError("invalid_memory")
        if (not _valid_sequence(observed_through)
                or any(value is not None and not _valid_sequence(value, minimum=1)
                       for value in (person_id, message_id, reply_to, before_sequence))
                or any(value is not None and not _finite_number(value) for value in (since, until))
                or (since is not None and until is not None and since > until)):
            raise ValueError("invalid_source")
        through = observed_through if before_sequence is None else min(observed_through, before_sequence - 1)
        with self._store.read_snapshot() as snapshot:
            required = self._latest(snapshot._conn, chat_id, topic_id, through)
            state = _state(snapshot._conn, chat_id, topic_id)
            if state is None or state["identity"] != self._provider.identity:
                return [], _coverage(None, required, through)
            if state["dimensions"] is None or not required:
                return [], _coverage(state, required, through)
            sql = (
                "SELECT e.sequence, e.vector FROM semantic_embeddings e"
                " JOIN observation_events o ON o.sequence=e.sequence"
                f" WHERE e.scope_id=? AND e.sequence<=? AND o.chat_id=? AND o.topic_id IS ? AND o.kind IN {_DIALOGUE}"
            )
            params: list[Any] = [state["id"], min(state["indexed_through"], through), chat_id, topic_id]
            for clause, value in (
                ("json_extract(o.payload_json, '$.sender_id')=?", person_id),
                ("json_extract(o.payload_json, '$.message_id')=?", message_id),
                ("COALESCE(json_extract(o.payload_json, '$.reply_to_message_id'),"
                 " json_extract(o.payload_json, '$.reply_to'))=?", reply_to),
                (f"{_OBSERVATION_TIME}>=?", float(since) if since is not None else None),
                (f"{_OBSERVATION_TIME}<=?", float(until) if until is not None else None),
            ):
                if value is not None:
                    sql += " AND " + clause
                    params.append(value)
            candidates = snapshot._query(sql + " ORDER BY e.sequence DESC LIMIT ?", (*params, MAX_CANDIDATES + 1))

        if not candidates:
            return [], _coverage(state, required, through)
        scan_truncated = len(candidates) > MAX_CANDIDATES
        if scan_truncated:
            candidates.pop()
        try:
            (needle,) = await self._provider.embed([query.strip()])
            if len(needle) != state["dimensions"]:
                raise EmbeddingError("embedding_dimensions_changed")
        except EmbeddingError as exc:
            return [], _coverage(state, required, through, reason=str(exc), scan_truncated=scan_truncated)

        unpack = struct.Struct(f"<{len(needle)}f").unpack
        ranked = heapq.nlargest(limit, (
            (sum(map(mul, needle, unpack(row["vector"]))), row["sequence"])
            for row in candidates
        ))
        scores = {sequence: max(-1.0, min(1.0, score)) for score, sequence in ranked}
        placeholders = ", ".join("?" for _ in scores)
        rows = self._store._query(
            "SELECT o.sequence, o.kind, o.received_at, o.payload_json FROM observation_events o"
            " JOIN semantic_embeddings e USING (sequence)"
            f" WHERE e.scope_id=? AND o.chat_id=? AND o.topic_id IS ? AND o.sequence<=?"
            f" AND o.sequence IN ({placeholders})",
            (state["id"], chat_id, topic_id, through, *scores),
        )
        if len(rows) != len(scores):
            with self._store.read_snapshot() as snapshot:
                current = _state(snapshot._conn, chat_id, topic_id)
                if current is not None and current["identity"] != self._provider.identity:
                    current = None
                required = self._latest(snapshot._conn, chat_id, topic_id, through)
            return [], _coverage(current, required, through, reason="semantic_index_changed")
        evidence = {row["sequence"]: row for row in rows}
        records = [
            {"sequence": sequence, "type": evidence[sequence]["kind"],
             "received_at": evidence[sequence]["received_at"],
             "payload": json.loads(evidence[sequence]["payload_json"]), "score": score}
            for sequence, score in scores.items()
        ]
        return records, _coverage(state, required, through, evaluated=len(candidates), scan_truncated=scan_truncated)
