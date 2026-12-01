"""Exercise the added tools through GroupAgent, Core, and the durable outbox."""
from __future__ import annotations

import asyncio
import json
from contextlib import closing
from dataclasses import replace

import pytest

from nervipulsa.config import Settings
from nervipulsa.ports import ModelResponse, ToolCall
from nervipulsa.providers import ScriptedBackend

from app import fixtures
from app.agent import NervipulsaAgent
from app.bot import GroupAgent
from app.store import Store
from app.telegram import TelegramClient
from conftest import FakeTransport


class MediaTransport(FakeTransport):
    def call(self, method, payload):
        if method in {"setMessageReaction", "sendRichMessage", "sendSticker", "sendPhoto", "sendDocument"}:
            self.calls.append((method, payload))
            self.next_message_id += 1
            return {"ok": True, "result": True if method == "setMessageReaction"
                    else {"message_id": self.next_message_id}}
        return super().call(method, payload)


def message(mid, text, *, sender=fixtures.ALICE, topic=fixtures.TOPIC_A, **kwargs):
    return fixtures.message(update_id=mid, message_id=mid, sender_id=sender,
                            username="alice" if sender == fixtures.ALICE else "bob",
                            topic_id=topic, text=text, **kwargs)


def tool(name, identifier="tool", **arguments):
    return ModelResponse(tool_calls=[ToolCall(identifier, name, arguments)])


def observation(request):
    return json.loads(request.messages[-1]["content"])["payload"]


def build(config, store, clock, transport, responder):
    backend = ScriptedBackend(responder)

    def factory(spec):
        return NervipulsaAgent(
            settings=Settings(model=spec.model or config.model, context_limit=config.context_limit), workspace=spec.workspace,
            system_prompt=spec.system_prompt, backend=backend, timeout=4.0,
            tool_catalog=spec.tool_catalog, response_commit_hook=spec.response_commit_hook,
            session_id=spec.session_id, restore=spec.restore,
            compaction_model=config.compaction_model,
        )

    return GroupAgent(config=config, store=store, client=TelegramClient(transport),
                      system_prompt="Use tools to participate in the group.",
                      agent_factory=factory, clock=clock, bot_user_id=fixtures.ALMA), backend


async def ingest(bot, transport, updates):
    transport.updates.append(updates)
    await bot.poll_once(offset=None)
    if bot._workers:
        await asyncio.gather(*tuple(bot._workers))


def test_new_delivery_types_stage_and_use_real_topic_targets(config, clock, tmp_path):
    config.idle_seconds = 0
    config.min_action_interval_seconds = 0
    transport = MediaTransport()
    sticker = message(201, "")
    sticker["message"]["sticker"] = {"file_id": "stickerFile", "emoji": "👍"}
    photo = message(202, "")
    photo["message"]["photo"] = [{"file_id": "photoFile", "width": 10, "height": 10}]
    document = message(203, "")
    document["message"]["document"] = {"file_id": "docFile", "file_name": "example.csv"}
    foreign = message(204, "", topic=fixtures.TOPIC_B)
    foreign["message"]["photo"] = [{"file_id": "foreignFile", "width": 10, "height": 10}]
    request = message(205, "@alma_bot please share these")

    def respond(_request):
        return ModelResponse(tool_calls=[
            ToolCall("rich", "send_message", {"rich": "## Results", "reply_to": 205}),
            ToolCall("reaction", "send_message", {"reaction": "👍", "reply_to": 205}),
            ToolCall("sticker", "send_message", {"sticker_message_id": 201}),
            ToolCall("photo", "send_message", {"attachment_message_id": 202, "caption": "Example"}),
            ToolCall("document", "send_message", {"attachment_message_id": 203}),
            ToolCall("foreign", "send_message", {"attachment_message_id": 204}),
        ])

    async def scenario():
        with closing(Store(tmp_path / "db", clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                await ingest(bot, transport, [sticker, photo, document, foreign, request])
                await bot.autonomous_step(force=True)
                sends = {method: payload for method, payload in transport.calls if method != "getUpdates"}
                assert sends["sendRichMessage"]["rich_message"] == {"markdown": "## Results"}
                assert sends["sendRichMessage"]["message_thread_id"] == fixtures.TOPIC_A
                assert sends["setMessageReaction"]["message_id"] == 205
                assert sends["sendSticker"]["sticker"] == "stickerFile"
                assert sends["sendPhoto"]["photo"] == "photoFile"
                assert sends["sendPhoto"]["caption"] == "Example"
                assert sends["sendDocument"]["document"] == "docFile"
                rows = store._query("SELECT content_kind,status,telegram_message_id FROM actions")
                assert len(rows) == 5
                assert {row["status"] for row in rows} == {"sent"}
                assert next(row for row in rows if row["content_kind"] == "reaction")["telegram_message_id"] is None
            finally:
                await bot.stop()

    asyncio.run(scenario())


def test_reminder_wakes_after_restart_and_pages_scoped_history(config, clock, tmp_path):
    config.idle_seconds = 0
    config.min_action_interval_seconds = 0
    path = tmp_path / "db"
    transport = FakeTransport()

    def schedule(request):
        payload = observation(request)
        if payload["kind"] == "memory_tool_results":
            assert payload["memory_tool_results"][0]["recorded"]
            return tool("finish_silently", "done")
        return tool("schedule_reminder", schedule="2s", purpose="Check the deploy", anchor_message_id=303)

    def wake(request):
        payload = observation(request)
        if payload["kind"] == "memory_tool_results":
            receipt = payload["memory_tool_results"][-1]
            if receipt["history"][0]["payload"]["message_id"] == 302:
                assert receipt["next_before_sequence"] == receipt["history"][0]["sequence"]
                return tool("read_history", "older", reply_to=301, limit=1,
                            sender="@Alice", before_sequence=receipt["next_before_sequence"])
            assert receipt["history"][0]["payload"]["message_id"] == 300
            assert "next_before_sequence" not in receipt
            return tool("send_message", "report", text="Check the deploy", reply_to=303)
        assert payload["observations"][-1]["type"] == "reminder"
        return tool("read_history", reply_to=301, sender="@Alice", limit=1)

    async def scenario():
        with closing(Store(path, clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, schedule)
            older_reply = message(300, "It is building", reply_to_message_id=301)
            older_reply["message"]["from"]["username"] = "former_alice"
            await bot.start()
            try:
                await ingest(bot, transport, [message(301, "Deployment"),
                                              older_reply,
                                              message(302, "It is ready", reply_to_message_id=301),
                                              message(303, "@alma_bot remind us to check")])
                await bot.autonomous_step(force=True)
                assert not transport.sends
            finally:
                await bot.stop()
        clock.advance(3)
        with closing(Store(path, clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, wake)
            await bot.start()
            try:
                await bot.autonomous_step(force=True)
                assert [send["text"] for send in transport.sends] == ["Check the deploy"]
                await bot.autonomous_step(force=True)
                assert len(transport.sends) == 1
            finally:
                await bot.stop()

    asyncio.run(scenario())


def test_live_admin_commands_and_proactive_switch_are_scope_aware(config, clock, tmp_path):
    config = replace(config, proactive_enabled=True, allowed_models=("OtherModel",),
                     idle_seconds=0, min_action_interval_seconds=0, max_activations_per_hour=1)
    transport = FakeTransport()

    async def scenario():
        with closing(Store(tmp_path / "db", clock=clock)) as store:
            bot, backend = build(config, store, clock, transport, lambda _request: tool("finish_silently"))
            scope = (fixtures.TEST_CHAT, fixtures.TOPIC_A)
            other_scope = (fixtures.TEST_CHAT, fixtures.TOPIC_B)
            await bot.start()
            try:
                await ingest(bot, transport, [message(401, "/model OtherModel", sender=fixtures.BOB),
                                              message(402, "/proactive off"), message(403, "ordinary discussion")])
                await bot.autonomous_step(force=True)
                assert backend.calls == 0
                assert store.scope_session(*scope) == (None, None)
                assert not transport.sends
                await ingest(bot, transport, [message(404, "/model OtherModel"), message(405, "/new")])
                generation, model = store.scope_session(*scope)
                assert generation and model == "OtherModel"
                assert store.scope_session(*other_scope) == (None, None)
                await ingest(bot, transport, [message(406, "/proactive on"), message(407, "New group discussion")])
                await bot.autonomous_step(force=True)
                assert backend.requests[-1].model == "OtherModel"
                assert [event["payload"]["message_id"] for event in observation(backend.requests[-1])["observations"]] == [407]
                assert len(transport.sends) == 2
            finally:
                await bot.stop()

    asyncio.run(scenario())


def test_private_message_reaches_model_after_restart_with_proactive_off(config, clock, tmp_path):
    chat_id = fixtures.ALICE
    config = replace(config, allowed_chat_ids=(*config.allowed_chat_ids, chat_id),
                     proactive_enabled=False, idle_seconds=0)
    transport = FakeTransport()
    path = tmp_path / "db"
    update = message(451, "Are you there?", chat_id=chat_id, topic=None)
    update["message"]["chat"] = {"id": chat_id, "type": "private"}

    def respond(request):
        payload = observation(request)
        assert payload["chat_type"] == "private"
        assert payload["observations"][0]["payload"]["addressed"] is True
        return tool("send_message", text="I'm here.", reply_to=451)

    async def scenario():
        with closing(Store(path, clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                await ingest(bot, transport, [update])
            finally:
                await bot.stop()

        with closing(Store(path, clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                await bot.autonomous_step(force=True)
                assert [(send["chat_id"], send["text"]) for send in transport.sends] == [
                    (chat_id, "I'm here.")
                ]
            finally:
                await bot.stop()

    asyncio.run(scenario())


def test_operator_dm_reads_group_evidence_across_topics(config, clock, tmp_path):
    group = fixtures.TEST_CHAT
    retired = fixtures.OTHER_CHAT
    config = replace(config, allowed_chat_ids=(group, retired, fixtures.ALICE, fixtures.BOB),
                     proactive_enabled=False, cross_chat_history=True, idle_seconds=0)
    transport = FakeTransport()
    dm = message(470, "Who has spoken in the group?", chat_id=fixtures.ALICE, topic=None)
    dm["message"]["chat"] = {"id": fixtures.ALICE, "type": "private"}

    def respond(request):
        payload = observation(request)
        assert payload["chat_id"] == fixtures.ALICE
        if payload["kind"] == "group_observations":
            return tool("read_group_history", view="participants")
        result, = payload["memory_tool_results"]
        assert [(person["chat_id"], person["topic_id"], person["sender_label"])
                for person in result["participants"]] == [
                    (group, fixtures.TOPIC_B, "bob"), (group, fixtures.TOPIC_A, "alice"),
                ]
        return tool("send_message", "reply", text="Alice and Bob have posted recently.")

    async def scenario():
        with closing(Store(tmp_path / "db", clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                await ingest(bot, transport, [
                    message(461, "orchid planning"), message(462, "orchid update", sender=fixtures.BOB, topic=fixtures.TOPIC_B),
                    message(463, "automated post", sender=fixtures.CAROL, is_bot=True),
                    message(464, "retired group message", chat_id=retired, sender=fixtures.CAROL),
                    message(465, "other DM", chat_id=fixtures.BOB, topic=None), dm,
                    message(471, "fresh group message outside the DM snapshot", sender=fixtures.CAROL),
                ])
                config.allowed_chat_ids = (group, fixtures.ALICE, fixtures.BOB)
                assert bot.autonomy is not None
                await bot.autonomy.activate(fixtures.ALICE, None)
                assert [(send["chat_id"], send["text"]) for send in transport.sends] == [
                    (fixtures.ALICE, "Alice and Bob have posted recently.")
                ]
                caps = bot.capabilities
                assert caps is not None
                for origin in (group, fixtures.BOB):
                    assert "read_group_history" not in caps.tool_names_for(origin)
                    with pytest.raises(ValueError, match="cross_chat_forbidden"):
                        await caps.read_tool("read_group_history", {}, chat_id=origin,
                                             topic_id=None, observed_through=100)
                with pytest.raises(ValueError, match="source_chat_not_allowed"):
                    await caps.read_tool("read_group_history", {"chat_id": retired}, chat_id=fixtures.ALICE,
                                         topic_id=None, observed_through=100)

                async def history(arguments):
                    return await caps.read_tool("read_group_history", arguments, chat_id=fixtures.ALICE,
                                                topic_id=None, observed_through=100)

                latest = await history({"query": "orchid", "limit": 1})
                assert latest["history"][0]["payload"]["message_id"] == 462
                earlier = await history({"query": "orchid", "before_sequence": latest["next_before_sequence"]})
                assert [(entry["topic_id"], entry["payload"]["text"]) for entry in earlier["history"]] == [
                    (fixtures.TOPIC_A, "orchid planning")
                ]
                one_topic = await history({"chat_id": group, "topic_id": fixtures.TOPIC_B, "query": "orchid"})
                assert [entry["payload"]["message_id"] for entry in one_topic["history"]] == [462]
                config.cross_chat_history = False
                with pytest.raises(ValueError, match="cross_chat_history_disabled"):
                    await history({})
            finally:
                await bot.stop()

    asyncio.run(scenario())


def test_group_compact_uses_independent_model_and_checkpoints(config, clock, tmp_path):
    config = replace(config, idle_seconds=0, min_action_interval_seconds=0,
                     context_limit=30_000, compaction_model="small-summary")
    transport = FakeTransport()
    scope = (fixtures.TEST_CHAT, fixtures.TOPIC_A)
    path = tmp_path / "db"

    def respond(request):
        if request.purpose == "context_summary":
            assert request.model == "small-summary" and request.tools == []
            return ModelResponse(content="The group discussed the deploy.")
        return tool("finish_silently")

    async def scenario():
        with closing(Store(path, clock=clock)) as store:
            bot, backend = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                for mid in range(501, 505):
                    await ingest(bot, transport, [message(mid, "@alma_bot deploy " + "x" * 1200)])
                    await bot.autonomous_step()
                assert all(request.purpose != "context_summary" for request in backend.requests)
                await ingest(bot, transport, [message(505, "/compact")])
                assert "已压缩本话题上下文" in transport.sends[-1]["text"]
                runtime = bot._agents[scope].runtime
                expected = runtime.actor.transcript.snapshot()
                assert any("The group discussed the deploy." in item["content"] for item in expected)
            finally:
                await bot.stop()
        with closing(Store(path, clock=clock)) as store:
            bot, _ = build(config, store, clock, transport, respond)
            await bot.start()
            try:
                agent = await bot._agent_for(*scope)
                assert agent.runtime.actor.transcript.snapshot() == expected
            finally:
                await bot.stop()

    asyncio.run(scenario())
