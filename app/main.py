"""Entry point: long polling, graceful shutdown, and the offline replay modes.

Runs:
    python -m app.main --check              # validate config, print redacted report
    python -m app.main --replay fixtures/   # offline, scripted model, no network
    python -m app.main                      # live long polling
    python -m app.main --tui                # full-screen operator panel
    python -m app.main --console            # enable the command prompt
    python -m app.main --no-console         # logs only; never read stdin

Live mode requires TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_CHAT_IDS, and a model
key. `--dry-run` keeps the whole pipeline but never calls the Telegram send API,
so a first run against a real group cannot post anything.

Admin commands are read from the chat and are NOT sent to the model:
    /pause /resume /proactive on|off /stats /purge
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import shutil
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import logwatch
from .agent import NervipulsaAgent, ScriptedAgent, build_backend
from .bot import GroupAgent
from .capabilities import ChatCapabilities
from .console import Console
from .config import PANEL_LOG_MODES, AppConfig, load_config, load_profile, load_system_prompt
from .store import Store
from .telegram import PythonTelegramBotTransport, TelegramClient, TransportError, create_telegram_bot
from .turns import TurnManager


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Never let a library log the token or a full update payload.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_settings(config: AppConfig):
    from nervipulsa.config import Settings

    return Settings(
        provider=config.provider,
        base_url=config.base_url or "http://127.0.0.1:3425/v1",
        model=config.model,
        api_key=config.model_api_key or "magpie",
        workspace=config.workspace,
        context_limit=config.context_limit,
        max_output_tokens=config.max_output_tokens,
        # The model HTTP timeout has to follow the reply budget: an unlimited
        # reply can legitimately take minutes. `default_timeout` stays short
        # because it bounds ordinary tool execution. This app exposes only its
        # closed action tools, with no Python host for arbitrary code.
        max_timeout=config.request_timeout,
        default_timeout=min(30.0, config.request_timeout),
    )


def build_agent_factory(config: AppConfig, system_prompt: str, *, offline: bool = False):
    settings = build_settings(config)

    def factory(spec):
        if offline:
            return ScriptedAgent(_offline_responder)
        return NervipulsaAgent(
            settings=replace(settings, model=spec.model) if getattr(spec, "model", None) else settings,
            workspace=spec.workspace,
            system_prompt=system_prompt,
            timeout=config.request_timeout,
            # The autonomous path gives the model a closed set of action
            # tools. Passing the catalog here (not later) matters: the actor
            # snapshots its schema list at construction.
            tool_catalog=getattr(spec, "tool_catalog", None),
            response_commit_hook=getattr(spec, "response_commit_hook", None),
            session_id=getattr(spec, "session_id", None),
            restore=getattr(spec, "restore", False),
            vision_resolver=getattr(spec, "vision_resolver", None),
            vision_observation_check=getattr(spec, "vision_observation_check", None),
            vision_options=getattr(spec, "vision_options", None),
            compaction_model=config.compaction_model,
        )

    return factory


def _offline_responder(prompt: str) -> str:
    """A canned participant. Used only by --replay, never in live mode."""
    body = prompt.split("--- new messages ---")[-1].lower()
    if "timezone" in body or "cron" in body:
        return "the cron runs in UTC"
    if "deploy" in body:
        return "it went out five minutes ago"
    return "I'd need to check that one"


def profile_files(config: AppConfig) -> list[tuple[str, str]]:
    """The identity files this config reads, as (label, path)."""
    if config.system_prompt_path and not config.introduction_path:
        return [("system prompt", config.system_prompt_path)]
    return [
        ("soul", config.soul_path),
        ("introduction", config.introduction_path),
    ]


def describe_profile(config: AppConfig) -> str:
    return " + ".join(path for _label, path in profile_files(config))


def _feature_problems(config: AppConfig) -> list[str]:
    from .semantic import OpenAIEmbeddings

    problems = []
    try:
        ZoneInfo(config.reminder_timezone)
    except (ValueError, ZoneInfoNotFoundError):
        problems.append("reminder_timezone must be a known IANA timezone")
    if config.embedding_model or config.embedding_endpoint:
        try:
            OpenAIEmbeddings(config.embedding_endpoint, model=config.embedding_model,
                             api_key=config.embedding_api_key, timeout=15)
        except ValueError as exc:
            problems.append(f"invalid embeddings configuration ({exc})")
    if config.media_ffmpeg and shutil.which(config.media_ffmpeg) is None:
        problems.append("media_ffmpeg was configured but the executable was not found")
    if config.workspace_image and shutil.which("docker") is None:
        problems.append("workspace_image requires the Docker CLI")
    if config.classifier_model and (not math.isfinite(config.proactive_min_confidence)
                                    or not 0 <= config.proactive_min_confidence <= 1):
        problems.append("proactive_min_confidence must be between 0 and 1 for the classifier")
    if config.panel_log_mode not in PANEL_LOG_MODES:
        problems.append("panel_log_mode must be summary, detail, or warnings")
    if "cross_chat_history" in config.raw and type(config.raw["cross_chat_history"]) is not bool:
        problems.append("cross_chat_history must be a Boolean")
    return problems


def print_check(config: AppConfig) -> int:
    print(json.dumps({"config": config.describe()}, indent=2, ensure_ascii=False))
    problems = _feature_problems(config)
    # A key nobody consumes is a file that lies about its own configuration.
    # Report it rather than let it silently do nothing.
    for key in config.unknown_keys:
        problems.append(
            f"unknown config key {key!r}; it has no effect "
            f"(see config.example.toml for the accepted names)"
        )
    if not config.telegram_token:
        problems.append("TELEGRAM_BOT_TOKEN is missing")
    if not config.allowed_chat_ids:
        problems.append("TELEGRAM_ALLOWED_CHAT_IDS is empty; the bot would refuse every chat")
    if not config.model:
        problems.append("NERVIPULSA_MODEL is empty")
    # Report the identity files individually: "which one is missing" is the
    # whole question when the bot refuses to start.
    for label, path in profile_files(config):
        if not path:
            problems.append(f"{label} is not configured")
            continue
        if not Path(path).exists():
            problems.append(f"{label} not found: {path}")
    try:
        text = load_profile(config)
    except (OSError, ValueError) as exc:
        problems.append(str(exc))
    else:
        print(f"agent profile: {len(text)} chars from {describe_profile(config)}")
    if problems:
        print("\nNOT READY:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nconfiguration looks usable")
    return 0


async def replay(config: AppConfig, system_prompt: str) -> int:
    """Milestone A as a CLI: no token, no key, no network."""
    from . import fixtures

    store = Store(":memory:")
    transport = _RecordingTransport()
    agent = ScriptedAgent(_offline_responder)
    clock = [1_700_000_000.0]
    # --replay deliberately demonstrates the *legacy* rule path: it exists to
    # reproduce old fixtures offline, not to model the production agent. The
    # autonomous loop needs a tool-calling responder, which a canned offline
    # responder is not. Say so rather than let the output imply the bot still
    # works this way.
    bot = GroupAgent(
        legacy_policy=True,
        config=config,
        store=store,
        client=TelegramClient(transport),
        system_prompt=system_prompt,
        agent_factory=lambda spec: agent,
        turn_manager=TurnManager(debounce_seconds=config.debounce_seconds,
                                 clock=lambda: clock[0]),
        bot_user_id=fixtures.ALMA,
        clock=lambda: clock[0],
    )
    await bot.start()
    for label, updates in (
        ("ordinary chat", fixtures.plain_chat()),
        ("mention", [fixtures.mention()]),
        ("burst", fixtures.three_in_a_row()),
        ("unauthorized", fixtures.unauthorized()),
    ):
        await bot.step(updates)
        clock[0] += config.debounce_seconds + 1
        decisions = await bot.run_turns()
        print(f"{label:16} → {[(d.outcome, d.reason) for d in decisions]}")
    print("\nsends:")
    for payload in transport.sends:
        print(f"  {payload['text']}")
    print(f"\nstore: {json.dumps(store.stats(), ensure_ascii=False)}")
    print("\nnote: --replay exercises the legacy rule path for offline fixtures;")
    print("      live mode lets the agent decide through its action tools.")
    await bot.stop()
    store.close()
    return 0


class _RecordingTransport:
    def __init__(self) -> None:
        self.sends: list[dict] = []
        self._next = 1000

    def call(self, method: str, payload: dict) -> dict:
        if method == "sendMessage":
            self._next += 1
            self.sends.append(payload)
            return {"ok": True, "result": {"message_id": self._next}}
        return {"ok": True, "result": []}


def log_poll_ingress(tick, *, paused: bool) -> None:
    if tick.updates or tick.messages_stored:
        logging.getLogger(__name__).info(
            "poll ingress: updates=%d stored=%d duplicates=%d unauthorized=%d "
            "ignored=%d feedback=%d%s; sends run in background",
            tick.updates, tick.messages_stored, tick.duplicates, tick.unauthorized,
            tick.ignored, tick.feedback_updates, " (paused)" if paused else "",
            extra={"panel_event": "detail"},
        )


def _is_tty(stream: Any) -> bool:
    """Services, pipes, and test runners may have closed or absent streams."""
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def log_status(bot, config: AppConfig) -> None:
    """Print the periodic status block.

    Per-event lines answer "what happened"; this answers "where do we stand".
    A backlog, a stuck turn or a nearly exhausted budget is otherwise only
    visible by querying SQLite by hand.
    """
    log = logging.getLogger("app.status")
    try:
        snapshot = logwatch.status_snapshot(
            bot.store, window=3600.0,
        )
        lines = logwatch.status_lines(
            snapshot,
            kinds=bot.chat_kinds,
            limits={
                "max_activations_per_hour": config.max_activations_per_hour,
                "max_actions_per_hour": config.max_actions_per_hour,
            },
        )
    except Exception as exc:
        log.warning("status snapshot failed (error_type=%s)", type(exc).__name__)
        return
    for line in lines:
        log.info("%s", line, extra={"panel_event": "detail"})


async def run_live(config: AppConfig, system_prompt: str, *,
                   console_enabled: bool = False, tui_enabled: bool = False) -> int:
    if not config.telegram_token:
        print("TELEGRAM_BOT_TOKEN is required for live mode", file=sys.stderr)
        return 2
    if not config.allowed_chat_ids:
        print("TELEGRAM_ALLOWED_CHAT_IDS is required; refusing to run open", file=sys.stderr)
        return 2

    problems = _feature_problems(config)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 2

    store = Store(config.db_path)
    bot_api = create_telegram_bot(config.telegram_token)
    transport = PythonTelegramBotTransport(bot_api)
    client = TelegramClient(transport, dry_run=config.dry_run)
    backend = None
    if config.classifier_model or config.search_api_key:
        backend = build_backend(replace(build_settings(config), model=""),
                                timeout=min(config.request_timeout, 40))
    capabilities = ChatCapabilities(config, store, client, backend)
    if capabilities.workspace is not None:
        workspace_check = await capabilities.workspace.preflight()
        if not workspace_check.get("ok"):
            print(f"workspace preflight failed ({workspace_check.get('error', 'unavailable')})", file=sys.stderr)
            store.close()
            return 2

    me: dict[str, Any] = {}
    try:
        await client.start()
        me = await client.get_me()
    except TransportError as exc:
        print(f"cannot reach Telegram (stage=telegram_start error_type={type(exc).__name__} "
              f"error_kind={exc.kind} error_category={exc.category})", file=sys.stderr)
        await client.close()
        store.close()
        return 2
    bot_user_id = me.get("id")
    if isinstance(bot_user_id, int):
        config.bot_user_id = bot_user_id  # type: ignore[attr-defined]
    if me.get("username"):
        config.bot_username = str(me["username"])

    # Privacy mode decides what this bot can perceive. It defaults to ON for
    # new bots, which means Telegram delivers only mentions and replies - every
    # other group message never reaches the process. Autonomous participation
    # depends on seeing ordinary conversation, so say so loudly instead of
    # silently behaving like a mention-only bot.
    privacy_restricted = me.get("can_read_all_group_messages") is False
    if privacy_restricted:
        print(
            "WARNING: privacy mode is ON - Telegram will only deliver mentions and\n"
            "         replies. Ordinary group messages will never arrive, so the\n"
            "         agent cannot observe the conversation it is supposed to join.\n"
            "         Fix: BotFather -> /setprivacy -> Disable, then remove and\n"
            "         re-add the bot to the group for it to take effect.",
            file=sys.stderr,
        )

    if config.dry_run:
        print("DRY RUN: replies are logged and recorded, never sent to Telegram")

    bot = GroupAgent(
        config=config,
        store=store,
        client=client,
        system_prompt=system_prompt,
        agent_factory=build_agent_factory(config, system_prompt),
        turn_manager=TurnManager(
            debounce_seconds=config.debounce_seconds,
            max_messages=config.max_turn_messages,
        ),
        bot_user_id=bot_user_id if isinstance(bot_user_id, int) else None,
        capabilities=capabilities,
    )
    bot.stats.telegram_privacy_restricted = privacy_restricted
    await bot.start()

    stop = asyncio.Event()

    def request_stop(*_args) -> None:
        stop.set()

    try:
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
    except (ValueError, AttributeError):
        pass  # not on the main thread (tests) — signals are optional

    print(f"{config.bot_name} is listening on chat(s) {list(config.allowed_chat_ids)}; "
          "mode=autonomous")
    logging.getLogger(__name__).info(
        "limits: activations_per_hour=%s actions_per_hour=%s min_action_interval_seconds=%s "
        "idle_seconds=%s max_batch_seconds=%s max_batch_observations=%s",
        config.max_activations_per_hour, config.max_actions_per_hour,
        config.min_action_interval_seconds, config.idle_seconds,
        config.max_batch_seconds, config.max_batch_observations,
    )

    # The outbox pause leaves polling and durable ingress running.
    offset = store.get_update_cursor()
    log = logging.getLogger(__name__)
    status_seconds = getattr(config, "log_status_seconds", 0) or 0
    last_status = 0.0

    async def wake_due_turns() -> None:
        nonlocal last_status
        while not stop.is_set():
            bot.schedule_turns()
            # Checked here rather than on its own task so it shares the same
            # 100 ms tick and cannot drift from the scheduler it reports on.
            if status_seconds > 0 and time.monotonic() - last_status >= status_seconds:
                last_status = time.monotonic()
                log_status(bot, config)
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.1)
            except asyncio.TimeoutError:
                pass

    timer = asyncio.create_task(wake_due_turns())

    console_task: asyncio.Task[None] | None = None
    if tui_enabled:
        from .panel import run_panel

        console_task = asyncio.create_task(run_panel(bot, config, stop), name="terminal-panel")
    elif console_enabled:
        console = Console(bot=bot, config=config,
                          level=getattr(logging, config.log_level.upper(), logging.INFO))
        console_task = asyncio.create_task(console.run(stop), name="console")

    poll_task: asyncio.Task | None = None
    stop_task: asyncio.Task | None = None
    graceful = False
    try:
        while not stop.is_set():
            try:
                poll_task = asyncio.create_task(bot.poll_once(offset=offset, background=True))
                stop_task = asyncio.create_task(stop.wait())
                done, _ = await asyncio.wait((poll_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done and not poll_task.done():
                    poll_task.cancel()
                    await asyncio.gather(poll_task, return_exceptions=True)
                    break
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)
                offset, tick = await poll_task

                # Drain a backlog without letting repeated empty polls block
                # model scheduling or the stop signal.
                drained = 0
                while (not stop.is_set() and tick.updates and drained < 64
                       and tick.errors == 0):
                    drained += 1
                    offset, extra = await bot.poll_once(offset=offset, background=True,
                                                        timeout=0)
                    tick.updates += extra.updates
                    tick.errors += extra.errors
                    if not extra.updates:
                        break
                    log_poll_ingress(extra, paused=bot.stats.paused)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                bot.stats.record_poll_failure("processing")
                log.error("poll cycle failed (%d in a row; stage=poll error_type=%s)",
                          bot.stats.poll_failures, type(exc).__name__)
            else:
                log_poll_ingress(tick, paused=bot.stats.paused)
            if bot.stats.poll_failures:
                delay = 2.0 ** min(bot.stats.poll_failures, 4)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        graceful = True
    finally:
        stop.set()
        background = [timer, *[task for task in (poll_task, stop_task, console_task)
                              if task is not None]]
        for task in background:
            if not task.done():
                task.cancel()
        outcomes = await asyncio.gather(*background, return_exceptions=True)
        for task, outcome in zip(background, outcomes):
            if isinstance(outcome, Exception):
                log.warning("background task failed during shutdown (task=%s error_type=%s)",
                            task.get_name(), type(outcome).__name__)
        try:
            if graceful:
                pending = bot.hold_open_turns()
                print(f"\nshutting down; {pending} open turn(s) to process")
                if pending:
                    try:
                        await asyncio.wait_for(bot.run_turns(), timeout=10)
                    except Exception as exc:
                        log.warning("final turn pass failed (error_type=%s)", type(exc).__name__)
            await bot.stop()
        finally:
            try:
                await client.close()
            finally:
                store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nervipulsa-telegram-bot")
    parser.add_argument("--config", type=Path, default=None,
                        help="path to config.toml (or a legacy .json)")
    parser.add_argument("--check", action="store_true", help="validate configuration and exit")
    parser.add_argument("--replay", action="store_true", help="offline replay, no network")
    parser.add_argument("--dry-run", action="store_true", help="never call the send API")
    parser.add_argument("--proactive", action="store_true", help="enable proactive participation")
    parser.add_argument("--tui", dest="console_mode", action="store_const", const="tui",
                        help="open the full-screen operator panel on a terminal")
    parser.add_argument("--console", dest="console_mode", action="store_const", const="prompt",
                        help="enable the command prompt, including with redirected input")
    parser.add_argument("--no-console", dest="console_mode", action="store_const", const="off",
                        help="never read stdin, log output only")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.dry_run:
        config.dry_run = True
    if args.proactive:
        config.proactive_enabled = True
    setup_logging(config.log_level)

    if args.check:
        return print_check(config)

    try:
        system_prompt = load_profile(config)
    except (OSError, ValueError) as exc:
        print(f"cannot load the agent profile: {exc}", file=sys.stderr)
        return 2

    if args.replay:
        return asyncio.run(replay(config, system_prompt))

    terminal = _is_tty(sys.stdin) and _is_tty(sys.stdout)
    mode = args.console_mode
    if mode == "tui" and not terminal:
        parser.error("--tui requires a terminal on both stdin and stdout")
    if mode is None:
        mode = "prompt" if config.console_enabled and terminal else "off"

    return asyncio.run(run_live(config, system_prompt,
                                console_enabled=mode == "prompt", tui_enabled=mode == "tui"))


if __name__ == "__main__":
    sys.exit(main())
