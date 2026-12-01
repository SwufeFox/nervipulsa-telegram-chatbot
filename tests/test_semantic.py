from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import app.semantic as semantic
from app.semantic import EmbeddingError, OpenAIEmbeddings, SemanticIndex
from app.store import Store

ENDPOINT = "https://embeddings.example/v1/embeddings"
CHAT = -10


def _event(store: Store, text: str, *, chat_id: int = CHAT, topic_id: int | None = None,
           kind: str = "message", **payload) -> int:
    sequence = store.append_synthetic_observation(
        dedupe_key=text, chat_id=chat_id, topic_id=topic_id, kind=kind,
        payload={"text": text, **payload},
    )
    assert sequence is not None
    return sequence


def _response(vectors: list[list[float]]) -> httpx.Response:
    return httpx.Response(200, json={"data": [
        {"index": index, "embedding": vector} for index, vector in reversed(list(enumerate(vectors)))
    ]})


def test_semantic_ranking_keeps_original_scope_and_snapshot(store):
    original = _event(store, "Book a physician.", message_id=1, sender_id=7,
                      reply_to_message_id=99, created_at=10.0)
    other_topic = _event(store, "Topic private excerpt.", topic_id=3)
    other_chat = _event(store, "Chat private excerpt.", chat_id=-20)
    edited = _event(store, "Use the clinic appointment desk.", kind="message_edit", message_id=1,
                    sender_id=7, reply_to_message_id=99, created_at=11.0)
    bot = _event(store, "The train leaves at noon.", kind="bot_message", message_id=2,
                 sender_id=8, reply_to=99)
    feedback = _event(store, "System-only excerpt.", kind="feedback")
    future = _event(store, "Call the doctor now.", message_id=3)
    embeddings = {
        "Book a physician.": [2, 0], "Use the clinic appointment desk.": [4, 1],
        "The train leaves at noon.": [0, 1], "Call the doctor now.": [5, 0],
        "Topic private excerpt.": [1, 0], "Chat private excerpt.": [1, 0],
        "medical consultation": [3, 0],
    }
    batches = []

    def serve(request):
        assert str(request.url) == ENDPOINT
        data = json.loads(request.content)
        assert data["model"] == "medical"
        batches.append(data["input"])
        return _response([embeddings[text] for text in data["input"]])

    index = SemanticIndex(store, OpenAIEmbeddings(ENDPOINT, model="medical",
                                                 transport=httpx.MockTransport(serve)), batch_size=2)

    async def scenario():
        assert set(index.pending_scopes()) == {(CHAT, None, future), (CHAT, 3, other_topic),
                                               (-20, None, other_chat)}
        pending = await index.advance(CHAT, None, future)
        assert (pending["indexed_through"], pending["reason"]) == (edited, "semantic_index_pending")
        assert batches == [["Book a physician.", "Use the clinic appointment desk."]]
        results, coverage = await index.search(CHAT, None, query="medical consultation", observed_through=future)
        assert [item["sequence"] for item in results] == [original, edited]
        assert coverage["indexed_through"] == edited
        assert coverage["complete"] is False

        assert (await index.advance(CHAT, None, future))["complete"] is True
        await index.advance(CHAT, 3, other_topic)
        await index.advance(-20, None, other_chat)
        assert index.pending_scopes() == []
        results, coverage = await index.search(CHAT, None, query="medical consultation", observed_through=feedback)
        expected = {row["sequence"]: row for row in store.read_history(CHAT, None, observed_through=feedback)}
        assert [item["sequence"] for item in results] == [original, edited, bot]
        assert [item["score"] for item in results] == pytest.approx([1, 4 / (17 ** 0.5), 0])
        for item in results:
            assert {k: v for k, v in item.items() if k != "score"} == expected[item["sequence"]]
        assert coverage["indexed_through"] == feedback
        assert coverage["complete"] is True

        filters = {"query": "medical consultation", "observed_through": future}
        results, _ = await index.search(CHAT, None, **filters, person_id=7, message_id=1,
                                        reply_to=99, since=11.0, until=11.0)
        assert [item["sequence"] for item in results] == [edited]
        bot_received_at = expected[bot]["received_at"]
        results, _ = await index.search(CHAT, None, **filters, reply_to=99,
                                        since=bot_received_at, until=bot_received_at)
        assert [item["sequence"] for item in results] == [bot]
        results, _ = await index.search(CHAT, None, **filters, before_sequence=edited)
        assert [item["sequence"] for item in results] == [original]
        results, _ = await index.search(CHAT, 3, **filters)
        assert [item["sequence"] for item in results] == [other_topic]

    asyncio.run(scenario())


def test_semantic_cursor_survives_failure_and_reindexes_on_provider_change(tmp_path, monkeypatch):
    path = tmp_path / "semantic.db"
    first_store = Store(path)
    first = _event(first_store, "Old dialogue.")
    second = _event(first_store, "New dialogue.")
    other = _event(first_store, "A different topic.", topic_id=1)
    fail_new = True
    calls = []

    def serve(request):
        assert request.headers["authorization"] == "Bearer test-key"
        data = json.loads(request.content)
        calls.append((data["model"], data["input"]))
        if fail_new and data["input"] == ["New dialogue."]:
            return httpx.Response(401, text="test-key and private upstream details")
        if data["input"] == ["provider busy"]:
            return httpx.Response(429, text="private upstream details")
        if data["input"] == ["unexpected dimensions"]:
            return _response([[1]])
        vector = [1, 0] if data["model"] == "old" else [0, 0, 1]
        return _response([vector] * len(data["input"]))

    def index_for(store, model, endpoint=ENDPOINT):
        return SemanticIndex(store, OpenAIEmbeddings(endpoint, model=model, api_key="test-key",
                                                     transport=httpx.MockTransport(serve)), batch_size=1)

    async def fail_then_close():
        try:
            index = index_for(first_store, "old")
            assert (await index.advance(CHAT, None, first))["complete"] is True
            coverage = await index.advance(CHAT, None, second)
            assert coverage["indexed_through"] == first
            assert coverage["reason"] == "embedding_provider_authentication_failed"
            assert index.pending_scopes(limit=1) == [(CHAT, 1, other)]
            results, coverage = await index.search(CHAT, None, query="query", observed_through=first)
            assert [item["sequence"] for item in results] == [first]
            assert coverage["complete"] is True
        finally:
            first_store.close()

    asyncio.run(fail_then_close())
    reopened = Store(path)

    async def resume_and_reindex():
        nonlocal fail_new
        try:
            index = index_for(reopened, "old")
            results, coverage = await index.search(CHAT, None, query="query", observed_through=second)
            assert [item["sequence"] for item in results] == [first]
            assert coverage["reason"] == "embedding_provider_authentication_failed"
            fail_new = False
            calls.clear()
            assert (await index.advance(CHAT, None, second))["complete"] is True
            assert calls == [("old", ["New dialogue."])]

            updated = index_for(reopened, "new")
            results, coverage = await updated.search(CHAT, None, query="query", observed_through=second)
            assert results == []
            assert coverage["indexed_through"] == 0
            assert coverage["reason"] == "semantic_index_pending"
            assert (await updated.advance(CHAT, None, second))["indexed_through"] == first
            assert (await updated.advance(CHAT, None, second))["complete"] is True
            for query, reason in (
                ("provider busy", "embedding_provider_rate_limited"),
                ("unexpected dimensions", "embedding_dimensions_changed"),
            ):
                results, coverage = await updated.search(CHAT, None, query=query, observed_through=second)
                assert results == []
                assert coverage["index_complete"] is True
                assert coverage["complete"] is False
                assert coverage["reason"] == reason

            endpoint_changed = index_for(reopened, "new", "https://other.example/v1/embeddings")
            results, coverage = await endpoint_changed.search(CHAT, None, query="query", observed_through=second)
            assert results == []
            assert coverage["index_complete"] is False

            monkeypatch.setattr(semantic, "MAX_CANDIDATES", 1)
            results, coverage = await updated.search(CHAT, None, query="query", observed_through=second)
            assert [item["sequence"] for item in results] == [second]
            assert coverage["index_complete"] is True
            assert coverage["complete"] is False
            assert coverage["scan_truncated"] is True
            assert coverage["evaluated_candidates"] == 1
        finally:
            reopened.close()

    asyncio.run(resume_and_reindex())


def test_purge_cancels_publication_of_in_flight_embeddings(store):
    initial = _event(store, "Indexed before purge.")
    old = _event(store, "In flight before purge.")
    unrelated = _event(store, "Preserved topic.", chat_id=-20)

    async def scenario():
        requested = asyncio.Event()
        finish = asyncio.Event()

        async def serve(request):
            if json.loads(request.content)["input"] == ["In flight before purge."]:
                requested.set()
                await finish.wait()
            return _response([[1, 1]])

        index = SemanticIndex(store, OpenAIEmbeddings(ENDPOINT, model="local",
                                                     transport=httpx.MockTransport(serve)))
        await index.advance(CHAT, None, initial)
        await index.advance(-20, None, unrelated)
        in_flight = asyncio.create_task(index.advance(CHAT, None, old))
        await requested.wait()
        store.purge_chat(CHAT)
        assert not store._query("SELECT * FROM semantic_scopes WHERE chat_id=?", (CHAT,))
        assert [row["sequence"] for row in store._query("SELECT sequence FROM semantic_embeddings")] == [unrelated]
        new = _event(store, "Accepted after purge.")
        await index.advance(CHAT, None, new)
        finish.set()
        await in_flight
        results, coverage = await index.search(CHAT, None, query="query", observed_through=new)
        assert [item["sequence"] for item in results] == [new]
        assert coverage["complete"] is True

    asyncio.run(scenario())


def test_embedding_requests_stay_on_configured_endpoint_and_reject_bad_responses(monkeypatch):
    requests = []
    response = httpx.Response(307, headers={"location": "https://elsewhere.example/embeddings"})

    def serve(request):
        requests.append(str(request.url))
        if response is None:
            raise httpx.ReadTimeout("private upstream information", request=request)
        return response

    provider = OpenAIEmbeddings(ENDPOINT, model="local", api_key="test-key", transport=httpx.MockTransport(serve))
    with pytest.raises(EmbeddingError, match="^embedding_provider_unavailable$"):
        asyncio.run(provider.embed(["query"]))
    assert requests == [ENDPOINT]

    response = None
    with pytest.raises(EmbeddingError, match="^embedding_provider_timeout$"):
        asyncio.run(provider.embed(["query"]))
    response = httpx.Response(200, json={"data": [{"index": 0, "embedding": [0, 0]}]})
    with pytest.raises(EmbeddingError, match="^invalid_embedding_response$"):
        asyncio.run(provider.embed(["query"]))
    response = _response([[1, 0]])
    monkeypatch.setattr(semantic, "_MAX_RESPONSE_BYTES", 4)
    with pytest.raises(EmbeddingError, match="^invalid_embedding_response$"):
        asyncio.run(provider.embed(["query"]))
