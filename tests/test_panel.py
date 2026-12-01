"""Drive the terminal panel with real terminal events and a local SQLite store."""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from nervipulsa.ports import ModelResponse, ToolCall
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from app import fixtures, logwatch, main, panel as panel_module
from app.bot import GroupAgent
from app.panel import _Panel, _PanelRuntime
from app.store import StoredMessage
from app.telegram import SendOutcome, SendStatus, TelegramClient, TransportError
from conftest import run


def make_bot(config, store, transport):
    return GroupAgent(config=config, store=store, client=TelegramClient(transport),
                      system_prompt="", agent_factory=lambda spec: None)


def record_message(store, message_id, topic_id, text):
    message = StoredMessage(
        chat_id=fixtures.TEST_CHAT, topic_id=topic_id, message_id=message_id,
        sender_id=fixtures.ALICE, sender_label="Alice", is_bot=False,
        text=text, created_at=time.time(),
    )
    store.record_inbound_message(message, update_id=message_id, payload={"text": text})


@pytest.mark.parametrize("columns", [74, 112])
def test_panel_switches_scope_and_pauses_and_confirms_stop(columns, config, store, transport, caplog):
    chat = fixtures.TEST_CHAT
    config.dry_run = True
    with store.batch():
        for message_id in range(1, 27):
            record_message(store, message_id, fixtures.TOPIC_A, "Sibling topic inbox")
        record_message(store, 27, fixtures.TOPIC_B, "Selected topic inbox: staging runs on Asia/Shanghai")
        for action_id, status, text, error in (
            ("a-unknown", "unknown", "Unconfirmed deployment\n" + "进度" * 80 + "\nFinal delivery text",
             "Telegram did not confirm delivery"),
            ("b-failed", "failed", "Latest failure", "Telegram rejected this request"),
        ):
            latest = store.pending_observations(chat, fixtures.TOPIC_B)[-1]["sequence"]
            store.prepare_action(action_id=action_id, workflow_id=None, chat_id=chat,
                                 topic_id=fixtures.TOPIC_B, text=text, observed_through=latest)
            assert store.claim_action(action_id) == "claimed"
            store.finish_action(action_id, status, error=error)
        for index in range(31):
            store.prepare_action(action_id=f"pending-{index}", workflow_id=None, chat_id=chat,
                                 topic_id=fixtures.TOPIC_B, text="Selected topic outbox", observed_through=29)
        store.prepare_action(action_id="sibling", workflow_id=None, chat_id=chat, topic_id=fixtures.TOPIC_A,
                             text="Sibling topic outbox", observed_through=29)
        source = dict(memory_id="staging-timezone", chat_id=chat, topic_id=fixtures.TOPIC_B, kind="experience",
                      source_sequences=[27], observed_through=27, certainty="observed")
        store.remember_memory(**source, summary="Staging runs on UTC")
        store.remember_memory(**source, summary="Staging runs on Asia/Shanghai", expected_revision=1)

    class Terminal(DummyOutput):
        def get_size(self):
            return Size(rows=24, columns=columns)

    async def scenario():
        bot = make_bot(config, store, transport)
        update = fixtures.message(update_id=50, message_id=50, chat_id=chat,
                                  sender_id=fixtures.ALICE, username="alice", topic_id=fixtures.TOPIC_A,
                                  text="New update from the group", date=int(time.time()))
        update["message"]["chat"]["title"] = "Deployers"
        await bot.step([update], run=False)
        stop = asyncio.Event()
        rendered = asyncio.Event()
        frame = ""

        def capture(app):
            nonlocal frame
            screen = app.renderer.last_rendered_screen
            if screen is None:
                return
            frame = "\n".join("".join(screen.data_buffer[y][x].char for x in range(columns))
                              for y in range(24))
            rendered.set()

        async def visible(*text):
            while not all(value in frame for value in text):
                rendered.clear()
                await rendered.wait()
            return frame

        def click(pipe, label):
            for row, line in enumerate(frame.splitlines(), 1):
                if label in line:
                    column = get_cwidth(line[:line.index(label)]) + 1
                    pipe.send_text(f"\x1b[<0;{column};{row}M\x1b[<0;{column};{row}m")
                    return
            raise AssertionError(f"{label!r} is not visible:\n{frame}")

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
            close = Future()
            panel = _Panel(_PanelRuntime(bot, stop), config)
            panel.app.after_render += capture
            task = asyncio.create_task(panel.run(close))
            try:
                await visible("现在在做什么", "模拟发送", "30 条记录尚未处理完")
                if columns == 112:
                    click(pipe, "2 收件")
                    await visible("尚未处理完的记录", "Deployers / #22")
                    click(pipe, "Deployers / #22")
                else:
                    pipe.send_text("2/missing")
                    await visible("没有匹配的会话")
                    pipe.send_text("\x7f" * len("missing") + "deployers 22\r")
                selected = await visible("正在查看 Deployers / #22", "Selected topic inbox")
                assert "Sibling topic inbox" not in selected
                pipe.send_text("3")
                outbox = await visible("Selected topic outbox", "待发及发送中")
                assert "Sibling topic outbox" not in outbox
                assert "Unconfirmed deployment" not in outbox

                if columns == 112:
                    click(pipe, "失败、未确认及取消")
                else:
                    pipe.send_text("ff")
                filtered = await visible("Latest failure", "Unconfirmed deployment")
                assert "Selected topic outbox" not in filtered
                if columns == 112:
                    click(pipe, "Unconfirmed deployment")
                else:
                    pipe.send_text("\x1b[B\r")
                await visible("发送记录 a-unknown", "尝试 1 次", "Telegram did not confirm delivery")
                pipe.send_text("\x1b[F")
                await visible("Final delivery text")
                pipe.send_text("\x1b")
                await visible("› Telegram 未确认送达", "Latest failure")

                pipe.send_text("5")
                await visible("› 经验  第 2 版")
                pipe.send_text("\r")
                await visible("记忆 ID  staging-timezone", "消息 #27", "第 1 版   有效   Staging runs on UTC")
                pipe.send_text("\x1b")
                await visible("最近事件", "› 经验  第 2 版")
                pipe.send_text("r")
                await visible("已刷新")

                pipe.send_text("p")
                await visible("发送已暂停", "已暂停新发送，Bot 仍在收取和处理消息。")
                pipe.send_text("p")
                assert "发送已暂停" not in await visible("已恢复发送，Bot 会重新检查待发回复。")

                logger = logging.getLogger(__name__)
                logger.warning("sibling event %s", logwatch.scope(chat, fixtures.TOPIC_A))
                logger.warning("selected event chat_id=%s topic_id=%s", chat, fixtures.TOPIC_B)
                with caplog.at_level(logging.INFO):
                    logger.info("batch activated %s workflow=wf_diagnostics", logwatch.scope(chat, fixtures.TOPIC_B),
                                extra={"panel_event": "detail"})
                    logger.info("batch skipped %s reason=proactive_disabled", logwatch.scope(chat, fixtures.TOPIC_B),
                                extra={"panel_event": "skipped", "panel_count": 1,
                                       "panel_outcome": "proactive_disabled"})
                pipe.send_text("6")
                concise = await visible("selected event", "1 条记录已收录")
                assert "sibling event" not in concise and "wf_diagnostics" not in concise
                pipe.send_text("f")
                await visible("详细 [f]", "wf_diagnostics")
                pipe.send_text("f")
                warnings = await visible("仅异常 [f]", "selected event")
                assert "1 条记录已收录" not in warnings

                pipe.send_text("7")
                await visible("本次运行", "群聊主动参与   关", "私聊查群消息   关")
                pipe.send_text("\r")
                await visible("群聊主动参与   开", "群聊主动参与已开启")
                assert config.proactive_enabled is True
                pipe.send_text("\x1b[B\r")
                await visible("私聊查群消息   开", "私聊查群消息已开启")
                assert config.cross_chat_history is True
                pipe.send_text("\x1b[B\r")
                await visible("日志显示       简明")
                pipe.send_text("6")
                await visible("简明 [f]", "1 条记录已收录")

                pipe.send_text("q")
                await visible("停止 Bot？")
                pipe.send_text("n")
                await visible("/ 查找会话")
                assert not stop.is_set()
                pipe.send_text("qy")
                await task
                assert stop.is_set()
            finally:
                close.set_result(None)
                await task

    run(asyncio.wait_for(scenario(), timeout=8))


def test_overview_distinguishes_receive_failure_from_a_saved_silence(config, store, transport, monkeypatch):
    chat, topic = fixtures.TEST_CHAT, fixtures.TOPIC_A
    record_message(store, 1, topic, "First message")
    activation = SimpleNamespace(id="old-activation")
    response = ModelResponse(content="", model="scripted", tool_calls=[ToolCall(
        id="finish", name="finish_silently", arguments={"reason": "群友已经回答。"},
    )])
    store.commit_autonomous_response(chat, topic, activation, response)
    workflow = store.open_workflow(chat_id=chat, topic_id=topic, first_sequence=1,
                                   last_sequence=1, workflow_id="old-workflow")
    store.close_workflow(workflow, "completed", outcome="silent",
                         detail={"activations": [{"activation_id": activation.id}]})

    async def failed_poll(**_kwargs):
        raise TransportError(kind="indeterminate", detail="pool unavailable", category="pool_timeout")

    async def scenario():
        bot = make_bot(config, store, transport)
        with monkeypatch.context() as patch:
            patch.setattr(bot.client, "get_updates", failed_poll)
            offset, _ = await bot.poll_once(offset=42)
        assert offset == 42

        rendered = asyncio.Event()
        close = Future()
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            panel = _Panel(_PanelRuntime(bot, asyncio.Event()), config)
            panel.app.after_render += lambda _app: rendered.set()
            task = asyncio.create_task(panel.run(close))

            async def visible(text):
                while True:
                    overview = "\n".join(row.text for row in panel.rows)
                    if text in overview:
                        return overview
                    rendered.clear()
                    await rendered.wait()

            try:
                await visible("模型说明  群友已经回答。")
                panel._select_scope((chat, topic))
                overview = await visible("Telegram 的新消息可能还没进来")
                status = "".join(text for _, text in panel._telegram_status())
                assert "收取异常（连接池超时，连续 1 次）" in status
                assert "看过后决定不回复" in overview
                assert "模型说明  群友已经回答。" in overview

                await bot.poll_once(offset=offset)
                store.add_wait(wait_id="timer", chat_id=chat, topic_id=topic, kind="until",
                               due_at=time.time() + 300, purpose="等部署窗口再检查")
                await panel._update_status()
                pipe.send_text("r")
                overview = await visible("等部署窗口再检查")
                status = "".join(text for _, text in panel._telegram_status())
                assert "Telegram 正在收取更新" in status and "上次成功" in status
                assert "收取异常" not in overview

                record_message(store, 2, topic, "New message")
                store.open_workflow(chat_id=chat, topic_id=topic, first_sequence=2,
                                    last_sequence=2, workflow_id="processing-new-message")
                pipe.send_text("r")
                await visible("模型正在处理本轮")
            finally:
                close.set_result(None)
                await task

    run(asyncio.wait_for(scenario(), timeout=6))


def test_panel_can_navigate_while_bot_and_database_are_blocked(config, store, transport, monkeypatch):
    record_message(store, 1, fixtures.TOPIC_A, "Fresh inbox record")
    reading, release_read, bot_blocked, release_bot = (threading.Event() for _ in range(4))
    confirming, inbox_loading, inbox_loaded = (threading.Event() for _ in range(3))
    wrong_page = threading.Event()
    snapshot = logwatch.status_snapshot

    def delayed_snapshot(reader):
        reading.set()
        assert release_read.wait(5), "terminal did not release the slow query"
        return snapshot(reader)

    class Terminal(DummyOutput):
        def get_size(self):
            return Size(rows=24, columns=112)

    class ObservedPanel(_Panel):
        def __init__(self, *args):
            super().__init__(*args)
            self.app.after_render += self.capture

        def capture(self, app):
            screen = app.renderer.last_rendered_screen
            if screen is None:
                return
            frame = "\n".join("".join(screen.data_buffer[y][x].char for x in range(112))
                              for y in range(24))
            if "查看会话" in frame and "停止 Bot？" in frame:
                confirming.set()
            if "收件  全部会话" in frame:
                if "正在读取…" in frame:
                    inbox_loading.set()
                if "Fresh inbox record" in frame:
                    inbox_loaded.set()
                if "现在在做什么" in frame:
                    wrong_page.set()

    monkeypatch.setattr(panel_module, "_Panel", ObservedPanel)
    monkeypatch.setattr(logwatch, "status_snapshot", delayed_snapshot)

    def drive(pipe):
        try:
            assert bot_blocked.wait(4), "initial read did not start"
            pipe.send_text("?q")
            assert confirming.wait(2), "help or stop confirmation was blocked"
            pipe.send_text("n2")
            assert inbox_loading.wait(2), "page switch was blocked"
            release_read.set()
            assert inbox_loaded.wait(2), "inbox read did not complete while the bot was blocked"
            assert not wrong_page.is_set(), "the stale overview replaced the inbox"
            pipe.send_text("qy")
        finally:
            release_read.set()
            release_bot.set()

    async def scenario():
        stop = asyncio.Event()
        bot = make_bot(config, store, transport)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
            terminal = asyncio.create_task(panel_module.run_panel(bot, config, stop))
            keys = asyncio.create_task(asyncio.to_thread(drive, pipe))
            try:
                assert await asyncio.to_thread(reading.wait, 4), "SQLite snapshot did not start"
                bot_blocked.set()
                assert release_bot.wait(5), "the terminal waited for the bot event loop"
                await keys
                await asyncio.wait_for(stop.wait(), 2)
            finally:
                stop.set()
                release_read.set()
                release_bot.set()
                await asyncio.gather(terminal, keys, return_exceptions=True)

    run(asyncio.wait_for(scenario(), timeout=12))


def test_delivery_pause_leaves_new_claims_pending_and_resume_checks_freshness(config, store, transport):
    async def scenario():
        config.min_action_interval_seconds = 0
        bot = make_bot(config, store, transport)
        entered = asyncio.Event()
        release = asyncio.Event()
        attempts = []

        async def send_message(**kwargs):
            attempts.append(kwargs["text"])
            entered.set()
            await release.wait()
            return SendOutcome(SendStatus.SENT, 100 + len(attempts))

        bot.client.send_message = send_message
        for action_id, topic in [("a", fixtures.TOPIC_A), ("b", fixtures.TOPIC_B)]:
            store.prepare_action(action_id=action_id, workflow_id=None, chat_id=fixtures.TEST_CHAT,
                                 topic_id=topic, text=action_id, observed_through=0)

        flush = asyncio.create_task(bot.autonomy.flush_actions())
        try:
            await entered.wait()
            bot.pause()
        finally:
            release.set()
            await flush
        assert store.get_action("a")["status"] == "sent"
        assert (store.get_action("b")["status"], store.get_action("b")["attempts"]) == ("pending", 0)
        await bot.autonomy.flush_actions()
        assert attempts == ["a"]

        record_message(store, 1, fixtures.TOPIC_B, "Conversation moved on")
        bot.resume()
        await bot.autonomy.flush_actions()
        assert store.get_action("b")["status"] == "cancelled"
        assert attempts == ["a"]

        sequence = store.pending_observations(fixtures.TEST_CHAT, fixtures.TOPIC_B)[-1]["sequence"]
        store.prepare_action(action_id="c", workflow_id=None, chat_id=fixtures.TEST_CHAT,
                             topic_id=fixtures.TOPIC_B, text="c", observed_through=sequence)
        await bot.autonomy.flush_actions()
        assert store.get_action("c")["status"] == "sent"
        assert attempts == ["a", "c"]

    run(asyncio.wait_for(scenario(), timeout=5))


def test_tui_cli_requires_a_terminal_on_both_streams(monkeypatch, capsys):
    monkeypatch.setattr(main, "_is_tty", lambda stream: stream is sys.stdin)
    with pytest.raises(SystemExit) as error:
        main.main(["--tui"])
    assert error.value.code == 2
    assert "--tui requires a terminal on both stdin and stdout" in capsys.readouterr().err
