"""Drive the terminal panel with real terminal events and a local SQLite store."""
from __future__ import annotations

import asyncio
import logging
import sys
import time

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app import fixtures, logwatch, main
from app.bot import GroupAgent
from app.panel import _Panel
from app.store import StoredMessage
from app.telegram import SendOutcome, SendStatus, TelegramClient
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
def test_panel_switches_scope_and_pauses_and_confirms_stop(columns, config, store, transport):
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
                    column = line.index(label) + 1
                    pipe.send_text(f"\x1b[<0;{column};{row}M\x1b[<0;{column};{row}m")
                    return
            raise AssertionError(f"{label!r} is not visible:\n{frame}")

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
            panel = _Panel(bot, config, stop)
            panel.app.after_render += capture
            task = asyncio.create_task(panel.run())
            try:
                await visible("This process", "Dry run", "Inbox 30")
                if columns == 112:
                    click(pipe, "2 Inbox")
                    await visible("Pending observations", "Deployers / #22")
                    click(pipe, "Deployers / #22")
                else:
                    pipe.send_text("2/missing")
                    await visible("No matching topics")
                    pipe.send_text("\x7f" * len("missing") + "deployers 22\r")
                selected = await visible("Showing Deployers / #22", "Selected topic inbox")
                assert "Sibling topic inbox" not in selected
                pipe.send_text("3")
                outbox = await visible("Selected topic outbox", "Pending sends 31")
                assert "Sibling topic outbox" not in outbox
                assert "Unconfirmed deployment" not in outbox

                if columns == 112:
                    click(pipe, "Failed / unknown")
                else:
                    pipe.send_text("ff")
                filtered = await visible("Latest failure", "Unconfirmed deployment")
                assert "Selected topic outbox" not in filtered
                if columns == 112:
                    click(pipe, "Unconfirmed deployment")
                else:
                    pipe.send_text("\x1b[B\r")
                await visible("Action a-unknown", "Attempts 1", "Telegram did not confirm delivery")
                pipe.send_text("\x1b[F")
                await visible("Final delivery text")
                pipe.send_text("\x1b")
                await visible("› unknown", "Latest failure")

                pipe.send_text("5\r")
                await visible("staging-timezone r2", "source seq=27", "revision 1 active: Staging runs on UTC")
                pipe.send_text("\x1b")
                await visible("Accepted history", "› experience r2")
                pipe.send_text("r")
                await visible("Refreshed")

                pipe.send_text("p")
                await visible("Sends paused", "New sends held. Ingest continues.")
                pipe.send_text("p")
                await visible("Sends enabled", "Delivery resumed.")

                logger = logging.getLogger(__name__)
                logger.warning("sibling event %s", logwatch.scope(chat, fixtures.TOPIC_A))
                logger.warning("selected event chat_id=%s topic_id=%s", chat, fixtures.TOPIC_B)
                pipe.send_text("6")
                assert "sibling event" not in await visible("selected event")

                pipe.send_text("q")
                await visible("Stop the bot?")
                pipe.send_text("n")
                await visible("/ Find topic")
                assert not stop.is_set()
                pipe.send_text("qy")
                await task
                assert stop.is_set()
            finally:
                stop.set()
                await task

    run(asyncio.wait_for(scenario(), timeout=8))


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
