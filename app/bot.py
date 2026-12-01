"""The orchestrator: durable inbound → turn → decision → runtime → durable outbox.

This is the one module that knows the whole flow. It is deliberately a single
class rather than seven services: the transitions are short and the ordering
between them is the thing being tested, so splitting them would hide the
ordering in wiring.

Sequence for one poll batch:

    for each update:
        authorize chat         (unauthorized → dropped, counted, no row)
        dedupe on update_id    (duplicate → dropped, counted, no row)
        persist update + message                        [durable]
    advance poll offset                                 [durable, after input]

    ready turns = turn_manager.ready()                  [debounce]
    for each turn:
        policy.decide()                                 [deterministic first]
        record decision (reply OR silent)                [durable]
        if reply:
            prepare send row (status=pending)            [durable]
            claim → status=sending                       [durable, before network]
            await agent.ask(...)                         [runtime]
            check superseded / duplicate
            send via Telegram
            sent → record message id ; unknown → status=unknown
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from . import logwatch
from .agent import AgentAdapter, AgentResult
from .autonomy import AutonomousLoop
from .capabilities import ChatCapabilities
from .config import AppConfig
from .conversation import build_prompt, is_duplicate_of_history, parse_reply
from .policy import (
    Decision,
    ParticipationPolicy,
    PolicyConfig,
    TRIGGER_MENTION,
    TRIGGER_PROACTIVE,
    TRIGGER_REPLY,
    TurnContext,
    proactive_score,
    _mentions,
)
from .store import SendRecord, Store, StoredMessage
from .telegram import (
    InboundMessage,
    InboundReaction,
    SendOutcome,
    SendStatus,
    TelegramClient,
    parse_reaction_update,
    safe_error_category,
)
from .turns import Turn, TurnManager

log = logging.getLogger(__name__)

# After sending, remember the reply's message id so the local log matches what
# Telegram shows without needing a second round trip.
BOT_LABEL = "bot"


@dataclass
class TickStats:
    """One poll cycle, for diagnostics. Counts, never message text."""

    updates: int = 0
    duplicates: int = 0
    unauthorized: int = 0
    ignored: int = 0
    messages_stored: int = 0
    turns_closed: int = 0
    replies_decided: int = 0
    silences_decided: int = 0
    superseded: int = 0
    duplicate_replies: int = 0
    sends_ok: int = 0
    sends_failed: int = 0
    sends_unknown: int = 0
    model_calls: int = 0
    feedback_updates: int = 0
    errors: int = 0
    admin_commands: int = 0
    admin_refused: int = 0


@dataclass
class BotStats:
    started_at: float = field(default_factory=time.time)
    ticks: int = 0
    total: TickStats = field(default_factory=TickStats)
    last_tick: TickStats | None = None
    paused: bool = False
    proactive_enabled: bool = False
    last_poll_success: float | None = None
    poll_error: str | None = None
    poll_failures: int = 0
    telegram_privacy_restricted: bool = False

    def record_poll_failure(self, reason: str) -> None:
        self.poll_error = reason
        self.poll_failures += 1

    def absorb(self, tick: TickStats) -> None:
        self.ticks += 1
        self.last_tick = tick
        for name in TickStats.__dataclass_fields__:
            setattr(self.total, name, getattr(self.total, name) + getattr(tick, name))

    def as_dict(self) -> dict[str, Any]:
        data = {
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "ticks": self.ticks,
            "paused": self.paused,
            "proactive_enabled": self.proactive_enabled,
        }
        data["total"] = dict(self.total.__dict__)
        if self.last_tick is not None:
            data["last_tick"] = dict(self.last_tick.__dict__)
        return data


class AgentFactory(Protocol):
    def __call__(self, spec: "AgentSpec") -> AgentAdapter: ...


@dataclass
class AgentSpec:
    """Everything the factory needs to build a per-chat agent."""

    chat_id: int
    workspace: Path
    system_prompt: str
    tool_catalog: Any = None
    response_commit_hook: Any = None
    session_id: str | None = None
    restore: bool = False
    vision_resolver: Any = None
    vision_observation_check: Any = None
    vision_options: dict[str, Any] | None = None
    model: str | None = None


class GroupAgent:
    """Owns the store, the turn manager, the policy, the agents, and the client."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: Store,
        client: TelegramClient,
        system_prompt: str,
        agent_factory: AgentFactory,
        turn_manager: TurnManager | None = None,
        policy: ParticipationPolicy | None = None,
        bot_user_id: int | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = asyncio.sleep,
        autonomy: AutonomousLoop | None = None,
        legacy_policy: bool = False,
        capabilities: ChatCapabilities | None = None,
    ) -> None:
        self.config = config
        self.store = store
        # The store's clock is chosen at construction (`Store(path, clock=...)`)
        # rather than overwritten here: a caller may deliberately give storage
        # and scheduling different time sources, and silently swapping it would
        # break that. Pass the same clock to both when they must agree.
        self.client = client
        self.system_prompt = system_prompt
        self._agent_factory = agent_factory
        self.turns = turn_manager or TurnManager(
            debounce_seconds=config.debounce_seconds,
            max_messages=config.max_turn_messages,
        )
        self.policy = policy or ParticipationPolicy(
            PolicyConfig(
                proactive_enabled=bool(config.proactive_enabled),
                min_interval_seconds=config.proactive_min_interval_seconds,
                max_per_hour=config.proactive_max_per_hour,
                # This was configured and read into AppConfig but never reached
                # the policy, so the knob did nothing.
                threshold=config.proactive_min_confidence,
            )
        )
        self.bot_user_id = bot_user_id
        self._clock = clock
        self._sleep = sleep
        # Keyed by (chat_id, topic_id): a forum topic gets its own runtime.
        self._agents: dict[tuple[int, int | None], AgentAdapter] = {}
        self._agent_failures: dict[tuple[int, int | None], str] = {}
        # Turns closed by the size cap during ingest, waiting for run_turns.
        self._pending_turns: list[Turn] = []
        # Set by an admin command; surfaced in diagnostics so a pause is visible.
        self._admin_note: str | None = None
        # How many inbound messages startup had to re-open. Diagnostic only.
        self.recovered_inbound = 0
        self.stats = BotStats(proactive_enabled=bool(config.proactive_enabled) if legacy_policy
                              else config.proactive_enabled is not False)
        self._started = False
        self._recovered_sends: list[SendRecord] = []
        self._recovered_decisions: list[Any] = []
        self._topic_locks: dict[tuple[int, int | None], asyncio.Lock] = {}
        # chat_id -> Bot API chat type, learned while ingesting. A log line
        # reading `chat:-1004…(group)` is worth much more than the bare id.
        self.chat_kinds: dict[int, str] = {}
        self.chat_titles: dict[int, str] = {}
        self._workers: set[asyncio.Task] = set()
        self._worker_limit = asyncio.Semaphore(4)
        # Guarded in `_autonomous_pass`: the wake loop must not start a second
        # pass while one is still waiting on the model.
        self._pass_running = False
        # The default participation model: observations wake the agent, and
        # the agent decides what to do with the opportunity. The legacy
        # policy path is retained only for explicitly constructed callers and
        # for replaying old data, never as a fallback when the agent is unsure.
        self.autonomy: AutonomousLoop | None = None
        self.legacy_policy = legacy_policy
        self.capabilities = None if legacy_policy else capabilities or ChatCapabilities(config, store, client)
        if self.capabilities is not None:
            self.capabilities.chat_titles = self.chat_titles
        if autonomy is None and not legacy_policy:
            self.autonomy = AutonomousLoop(
                store=self.store,
                agent_for=self._agent_for,
                system_prompt=self.system_prompt,
                clock=self._clock,
                idle_seconds=getattr(config, "idle_seconds", 2.0),
                max_batch_seconds=getattr(config, "max_batch_seconds", 15.0),
                max_batch_observations=getattr(config, "max_batch_observations", 24),
                send=self._send_action,
                send_content=self._send_content,
                capabilities=self.capabilities,
                bot_name=config.bot_name,
                bot_user_id=bot_user_id,
                max_activations_per_hour=getattr(config, "max_activations_per_hour", 60),
                max_actions_per_hour=getattr(config, "max_actions_per_hour", 20),
                min_action_interval_seconds=getattr(
                    config, "min_action_interval_seconds", 20.0),
                # Debounce lives on the monotonic clock; persistence, budgets
                # and wait deadlines stay on the wall clock.
                monotonic_clock=(
                    self._clock if self._clock is not time.time else time.monotonic
                ),
            )
            # Shared, not copied: the ingest path learns a chat's type on the
            # first message, and autonomy's log lines should see it.
            self.autonomy.chat_kinds = self.chat_kinds
            self.autonomy.summary_chars = getattr(config, "log_summary_chars", 0)
        else:
            self.autonomy = autonomy
            if autonomy is not None:
                autonomy.capabilities = self.capabilities
                autonomy._send_content = self._send_content

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        # Startup recovery, in the order that matters:
        # 1. A 'sending' row outlived its process → UNKNOWN, never retried.
        orphaned = self.store.recover_orphaned_sends()
        if orphaned:
            log.warning(
                "marked %d orphaned send(s) as unknown (delivery unconfirmed): %s",
                len(orphaned), ", ".join(orphaned[:5]),
            )
        # 2. 'pending' rows are safe: the intent was recorded, the request was not.
        self._recovered_sends = self.store.recover_pending_sends()
        self._recovered_decisions = self.store.unfinished_decisions()

        if self.autonomy is not None:
            # Autonomous recovery is driven by the observation cursor, not by
            # turns: any observation past the watermark is replayed by the
            # next activation, and a 'sending' action is never retried.
            orphaned_actions = self.store.recover_orphaned_actions()
            if orphaned_actions:
                log.warning(
                    "marked %d interrupted action(s) as unknown delivery: %s",
                    len(orphaned_actions), ", ".join(orphaned_actions[:5]),
                )
            for row in self.store.running_workflows():
                # A workflow that never reached a terminal state did not move
                # the cursor, so its observations will be seen again. Mark the
                # stale row so the audit trail does not claim it finished.
                self.store.close_workflow(
                    str(row["workflow_id"]), "failed",
                    outcome="interrupted_by_restart",
                )
            # A delivered reply whose process died before closing its episode
            # leaves a row that looks like unfinished work. Reconciliation has
            # to happen before any new observation is attributed to an episode,
            # so it runs here rather than lazily on the first wake.
            stale = self.store.close_stale_episodes()
            if stale:
                log.warning("closed %d episode(s) with no goal or wait left: %s",
                            len(stale), ", ".join(stale[:5]))
            # Episodes deliberately survive a restart: the identity is what a
            # replayed observation resumes into. Reporting them keeps the
            # difference visible - "interrupted and resumed" is not "fresh".
            for episode in self.store.open_episodes():
                chat_id = int(episode["chat_id"])
                log.info("resuming episode %s episode=%s activations=%s",
                         logwatch.scope(chat_id, episode["topic_id"],
                                        self.chat_kinds.get(chat_id)),
                         episode["episode_id"],
                         len(self.store.episode_activations(str(episode["episode_id"]))))
            # A restart should answer what it missed, not what ended hours ago.
            # Skipping happens before re-arming, because re-arming is what
            # makes the scope get looked at.
            expired = self.store.expire_stale_observations(
                older_than=self.config.stale_observation_seconds)
            for chat_id, topic_id, skipped in expired:
                log.warning("skipped %d observation(s) older than %.0fs in %s",
                            skipped, self.config.stale_observation_seconds,
                            logwatch.scope(chat_id, topic_id,
                                           self.chat_kinds.get(chat_id)))
            self.recovered_inbound = self._count_pending_observations()
            if self.recovered_inbound:
                # Counting is not recovering. Without re-arming the batch for
                # every scope that still has unprocessed observations, those
                # messages sit past the cursor forever and only get looked at
                # if some later message happens to arrive in the same topic.
                for chat_id, topic_id in self.store.scopes_with_pending_observations():
                    if not self.config.allows_chat(chat_id):
                        continue
                    self.autonomy.note_activity(chat_id, topic_id)
                log.warning("queued %d observation(s) past the cursor for replay",
                            self.recovered_inbound)
            return

        revived = 0
        covered: set[tuple[int, int]] = set()
        for row in self.store.recover_open_turns():
            if not self.config.allows_chat(row["chat_id"]):
                continue
            messages = [m for m in self.store.messages_for_turn(row) if not self._is_admin_command(m)]
            if not messages:
                continue
            covered.update((m.chat_id, m.message_id) for m in messages)
            self._pending_turns.append(Turn(
                turn_id=row["turn_id"], chat_id=row["chat_id"], topic_id=row["topic_id"],
                messages=messages, opened_at=0, closed_at=0))
            revived += len(messages)
        for message in self.store.recover_unanswered_messages(limit=1000000):
            if (message.chat_id, message.message_id) in covered:
                continue
            if not self.config.allows_chat(message.chat_id):
                continue
            if self._is_admin_command(message):
                continue
            if message.is_bot and message.sender_id == self.bot_user_id:
                continue
            full = self.turns.observe(message)
            if full is not None:
                self._pending_turns.append(full)
            revived += 1
        self.recovered_inbound = revived
        if revived:
            log.warning(
                "recovered %d ingested message(s) with no decision; "
                "they will be decided on the next turn pass", revived,
            )

    async def stop(self) -> None:
        # Stop dispatchers before taking the activation snapshot to drain;
        # otherwise a pending pass can start work after that snapshot.
        workers = tuple(self._workers)
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self.autonomy is not None:
            await self.autonomy.drain()
        if self.capabilities is not None:
            await self.capabilities.shutdown()
        for (chat_id, topic_id), agent in list(self._agents.items()):
            try:
                await agent.stop()
            except Exception as exc:
                log.warning("agent for chat %s topic %s failed to stop (error_type=%s)",
                            chat_id, topic_id, type(exc).__name__)
        self._agents.clear()
        self._started = False

    # -- one poll cycle ----------------------------------------------------

    async def poll_once(self, *, offset: int | None, background: bool = False,
                        timeout: int | None = None) -> tuple[int | None, TickStats]:
        """Fetch one batch, ingest it durably, then close and answer turns.

        `timeout` overrides the long-poll window. A caller draining a backlog
        passes 0: there is already work queued, so waiting would only delay the
        next batch.
        """
        tick = TickStats()
        try:
            updates = await self.client.get_updates(
                offset=offset,
                timeout=self.config.poll_timeout if timeout is None else timeout,
            )
        except Exception as exc:
            # The class name alone cannot tell these apart, and they need
            # different responses: a 409 means another instance is polling with
            # the same token (stop one of them), while a timeout or network
            # error is retried. `TransportError` already carries that
            # classification - dropping it turned a diagnosable failure into a
            # repeated "TransportError".
            error_category = getattr(exc, "category", None)
            category = safe_error_category(error_category if isinstance(error_category, str) else None)
            status = getattr(exc, "status", None)
            self.stats.record_poll_failure("conflict" if status == 409 else category)
            detail = str(getattr(exc, "detail", "") or "")[:300]
            log.warning("getUpdates failed (error_type=%s category=%s status=%s)%s",
                        type(exc).__name__, category, status,
                        f": {detail}" if detail else "")
            tick.errors += 1
            self.stats.absorb(tick)
            return offset, tick

        tick.updates = len(updates)
        highest: int | None = None
        after_commit: list[Callable[[], None]] = []
        new_offset = offset
        with self.store.batch():
            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    highest = update_id if highest is None else max(highest, update_id)
                reaction = parse_reaction_update(update)
                if reaction is not None:
                    self._ingest_reaction(reaction, tick, update, after_commit=after_commit)
                    continue
                self._ingest(update, tick, after_commit=after_commit)

            # Keep the cursor in the same atomic batch as input. If any handler
            # fails, neither the input rows nor the poll cursor are committed.
            if highest is not None:
                new_offset = highest + 1
                self.store.set_update_cursor(new_offset)

        for effect in after_commit:
            effect()

        self.stats.last_poll_success = time.time()
        self.stats.poll_error = None
        self.stats.poll_failures = 0
        if background:
            self.schedule_turns()
        else:
            await self.run_turns(tick)
        self.stats.absorb(tick)
        return new_offset, tick

    # A shared tick for the whole `step()` call, so ingest and turn counters land
    # in the same record instead of one being discarded.
    async def step(self, updates: list[dict[str, Any]], *,
                   run: bool | None = None) -> tuple[TickStats, list[Decision]]:
        """Ingest a batch, then close and answer turns. The unit tests' entry point.

        Same ordering as `poll_once` minus the network fetch, so a test exercises
        the production sequence instead of a parallel one.

        `run=False` ingests only, matching `poll_once(background=True)` in live
        mode where a separate wake loop drives activations. Tests that want to
        control when the model is consulted need that separation; without it a
        call to `step()` silently performs an activation and any later explicit
        pass has nothing left to do.
        """
        tick = TickStats()
        tick.updates = len(updates)
        for update in updates:
            reaction = parse_reaction_update(update)
            if reaction is not None:
                self._ingest_reaction(reaction, tick, update)
                continue
            self._ingest(update, tick)
        # In the legacy path a turn is decided synchronously, so running is
        # what callers expect. The autonomous path is driven by a scheduler:
        # letting step() also activate would hide when the model is consulted
        # and make an explicit pass afterwards a no-op. Default accordingly,
        # and let a caller override either way.
        should_run = (self.autonomy is None) if run is None else run
        decisions = await self.run_turns(tick) if should_run else []
        self.stats.absorb(tick)
        return tick, decisions

    async def autonomous_step(self, *, force: bool = True) -> list[Any]:
        """One autonomous pass, for tests that drive the clock directly."""
        if self.autonomy is None:
            return []
        return await self.autonomy.tick(force=force)

    # -- ingest ------------------------------------------------------------

    def _ingest_reaction(self, reaction: InboundReaction, tick: TickStats,
                         update: dict[str, Any], *,
                         after_commit: list[Callable[[], None]] | None = None) -> None:
        if not self.config.allows_chat(reaction.chat_id):
            tick.unauthorized += 1
            chat = update.get("message_reaction", {}).get("chat", {})
            log.warning("unauthorized update chat_id=%s chat_type=%s update_type=message_reaction",
                        reaction.chat_id, _safe_chat_type(chat.get("type")))
            return
        result = self.store.record_reaction_feedback(
            update_id=reaction.update_id,
            chat_id=reaction.chat_id,
            message_id=reaction.message_id,
            old_vote=reaction.old_vote,
            new_vote=reaction.new_vote,
        )
        if result == "recorded":
            tick.feedback_updates += 1
            if self.autonomy is not None:
                target = self.store.feedback_target(reaction.chat_id, reaction.message_id)
                if target is not None:
                    def observe_feedback() -> None:
                        self.autonomy.note_activity(reaction.chat_id, target["topic_id"])
                    if after_commit is None:
                        observe_feedback()
                    else:
                        after_commit.append(observe_feedback)
        elif result == "duplicate":
            tick.duplicates += 1
        else:
            tick.ignored += 1

    def _ingest(self, update: dict[str, Any], tick: TickStats, *,
                after_commit: list[Callable[[], None]] | None = None) -> None:
        inbound = _parse(update)
        if inbound is None:
            tick.ignored += 1
            return

        if not self.config.allows_chat(inbound.chat_id):
            # Reject before persistence or scheduling.
            tick.unauthorized += 1
            log.warning("unauthorized update chat_id=%s chat_type=%s update_type=message "
                        "(add this id to allowed_chat_ids to include it)",
                        inbound.chat_id, _safe_chat_type(inbound.chat_type))
            return

        message = StoredMessage(
            chat_id=inbound.chat_id,
            message_id=inbound.message_id,
            topic_id=inbound.topic_id,
            sender_id=inbound.sender_id,
            sender_label=inbound.sender_label,
            is_bot=inbound.is_bot,
            text=inbound.text,
            created_at=inbound.created_at or self._clock(),
            reply_to_bot=(
                self.bot_user_id is not None
                and inbound.reply_to_sender_id == self.bot_user_id
            ),
            media_kind=inbound.media_kind,
            media_hint=inbound.media_hint,
            media_file_id=inbound.media_file_id,
            media_preview=inbound.media_preview,
        )
        control = self._is_admin_command(message)
        self_echo = inbound.is_bot and inbound.sender_id == self.bot_user_id
        payload = _minimal_payload(inbound)
        if control or self_echo:
            payload["excluded_from_model"] = True
        if message.reply_to_bot or _mentions(inbound.text, self.config.bot_name, self.config.bot_username):
            payload["addressed"] = True
        status = self.store.record_inbound_message(
            message, update_id=inbound.update_id, payload=payload,
        )
        if status == "duplicate_update":
            tick.duplicates += 1
            return
        if status == "message_edit":
            # durable in `observation_events` as `message_edit`, so the topic
            # must be re-armed or it would never be looked at.
            effects = after_commit if after_commit is not None else []
            effects.append(lambda: log.info(
                "edited message chat_id=%s message_id=%s queued for review",
                inbound.chat_id, inbound.message_id))
            if self.autonomy is not None and not (control or self_echo):
                effects.append(lambda: self.autonomy.note_activity(
                    inbound.chat_id, inbound.topic_id))
            if after_commit is None:
                for effect in effects:
                    effect()
            else:
                tick.duplicates += 1
            return

        tick.messages_stored += 1

        def remember_chat() -> None:
            if inbound.chat_type:
                self.chat_kinds[inbound.chat_id] = inbound.chat_type
            if inbound.chat_title:
                self.chat_titles[inbound.chat_id] = inbound.chat_title

        if after_commit is None:
            remember_chat()
        else:
            after_commit.append(remember_chat)
        preview = logwatch.summary(inbound.text, self.config.log_summary_chars)
        stored_log = lambda: log.info(
            "stored %s message_id=%s sender=%s kind=%s%s",
            logwatch.scope(inbound.chat_id, inbound.topic_id, inbound.chat_type),
            inbound.message_id, inbound.sender_label, inbound.media_kind or "text",
            f' text="{preview}"' if preview else "", extra={"panel_event": "detail"})
        if after_commit is None:
            stored_log()
        else:
            after_commit.append(stored_log)

        # Our own message echoed back by the API: keep it in the log for context,
        # but never open a turn on it.
        if self_echo:
            return

        # Admin commands are handled here and never become model input.
        if self._handle_admin(message, tick, after_commit=after_commit):
            return

        if self.autonomy is not None:
            # Wake only after the batch transaction commits.
            if after_commit is None:
                self.autonomy.note_activity(message.chat_id, message.topic_id)
            else:
                after_commit.append(lambda: self.autonomy.note_activity(
                    message.chat_id, message.topic_id))
            return
        def observe_message() -> None:
            full = self.turns.observe(message)
            if full is not None:
                tick.turns_closed += 1
                # Turns closed by the size cap are processed by run_turns via
                # the queue below; ready() only returns time-closed turns.
                self._pending_turns.append(full)

        if after_commit is None:
            observe_message()
        else:
            after_commit.append(observe_message)

    # -- turn processing ---------------------------------------------------

    def _schedule(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._workers.add(task)
        task.add_done_callback(self._workers.discard)

    def schedule_turns(self) -> None:
        """Schedule each ready topic independently of polling and other topics."""
        if self.autonomy is not None:
            # `run_turns()` is the autonomous pass; it must not also run the
            # legacy turn path or there would be two participation models.
            # Sends prepared before the upgrade still need to be resumed, and
            # they go through the same atomic claim as any other send.
            for work in self._take_recovery(TickStats(), sends_only=True):
                self._schedule(work)
            self._schedule(self._autonomous_pass())
            return
        for work in self._take_recovery(TickStats()):
            self._schedule(work)
        closed = list(self._pending_turns)
        self._pending_turns.clear()
        closed.extend(self.turns.ready())
        closed.sort(key=lambda turn: turn.opened_at)
        for turn in closed:
            self._schedule(self._scheduled_turn(turn))

    async def _scheduled_turn(self, turn: Turn) -> None:
        tick = TickStats()
        try:
            decision = await self._run_one(turn, tick)
            tick.turns_closed += 1
            if decision.is_reply:
                tick.replies_decided += 1
            else:
                tick.silences_decided += 1
        except Exception:
            tick.errors += 1
            log.error("turn %s failed", turn.turn_id)
            self._record_failed_turn(turn, tick)
        finally:
            self.stats.absorb(tick)

    async def _run_one(self, turn: Turn, tick: TickStats) -> Decision:
        key = (turn.chat_id, turn.topic_id)
        lock = self._topic_locks.setdefault(key, asyncio.Lock())
        async with lock:
            async with self._worker_limit:
                return await self._process_turn(turn, tick)

    def _take_recovery(self, tick: TickStats, *, sends_only: bool = False) -> list[Any]:
        if self.stats.paused:
            return []
        sends, self._recovered_sends = self._recovered_sends, []
        decisions = []
        if not sends_only:
            decisions, self._recovered_decisions = self._recovered_decisions, []
        work = []
        for record in sends:
            rows = self.store._query(
                "SELECT t.opened_at FROM decisions d JOIN turns t ON t.turn_id = d.turn_id"
                " WHERE d.decision_id = ?", (record.decision_id,))
            work.append((rows[0]["opened_at"] if rows else 0, self._recover_send(record, tick)))
        work.extend((row["opened_at"], self._recover_decision(row, tick)) for row in decisions)
        return [coroutine for _, coroutine in sorted(work, key=lambda item: item[0])]

    async def _recover_send(self, record: SendRecord, tick: TickStats) -> None:
        async with self._topic_locks.setdefault((record.chat_id, record.topic_id), asyncio.Lock()):
            async with self._worker_limit:
                if not self.config.allows_chat(record.chat_id) or self.store.pending_obsolete(record.decision_id):
                    self.store.cancel_pending(record.decision_id, "obsolete or unauthorized")
                    return
                rows = self.store._query("SELECT turn_id FROM decisions WHERE decision_id = ?", (record.decision_id,))
                if not rows:
                    self.store.cancel_pending(record.decision_id, "missing decision")
                    return
                turn = Turn(rows[0]["turn_id"], record.chat_id, record.topic_id, [], 0, 0)
                await self._deliver(decision_id=record.decision_id, chat_id=record.chat_id,
                                    topic_id=record.topic_id, reply_to=record.reply_to,
                                    text=record.text, turn=turn, tick=tick)

    async def _recover_decision(self, row: Any, tick: TickStats) -> None:
        async with self._topic_locks.setdefault((row["chat_id"], row["topic_id"]), asyncio.Lock()):
            async with self._worker_limit:
                if not self.config.allows_chat(row["chat_id"]):
                    return
                if time.time() - min(row["created_at"], row["opened_at"]) > 86400:
                    self.store.close_turn(row["turn_id"], "expired")
                    return
                messages = [m for m in self.store.messages_for_turn(row) if not self._is_admin_command(m)]
                if not messages:
                    return
                turn = Turn(row["turn_id"], row["chat_id"], row["topic_id"], messages, 0, 0)
                import json
                decision = Decision(row["outcome"], row["reason"], row["trigger"], detail=json.loads(row["detail_json"]))
                history = self.store.recent_messages(turn.chat_id, topic_id=turn.topic_id, limit=self.config.history_messages)
                await self._reply(turn, decision, row["decision_id"], history, tick)

    async def _recover_work(self, tick: TickStats) -> None:
        await asyncio.gather(*self._take_recovery(tick))

    def _session_id_for(self, chat_id: int, topic_id: int | None) -> str:
        """A stable per-scope session id, derived rather than random.

        The journal stores the transcript under this id, so it must not change
        between restarts. Scope is included because one sqlite journal can
        serve several chats; sharing an id would leak one group's history into
        another's model view.
        """
        scope = f"chat_{chat_id}" if topic_id is None else f"chat_{chat_id}_topic_{topic_id}"
        generation, _ = self.store.scope_session(chat_id, topic_id)
        return f"tg_{scope}_{generation}" if generation else f"tg_{scope}"

    def _tool_catalog_for(self, chat_id: int) -> Any:
        """One catalog per agent; the handler is rebound per workflow."""
        if self.autonomy is None:
            return None
        from .autonomous_tools import AutonomousToolCatalog

        capabilities = self.capabilities
        return AutonomousToolCatalog(features=capabilities.tool_names_for(chat_id) if capabilities else (),
                                     semantic_history=bool(capabilities and capabilities.semantic))

    def _response_hook_for(self, chat_id: int, topic_id: int | None) -> Any:
        """A hook bound to one scope, so concurrent topics cannot cross-talk.

        The runtime calls it after response validation and before tool
        dispatch. Raising here prevents every tool effect: an intent that
        cannot be recorded must not happen.
        """
        if self.autonomy is None:
            return None

        async def hook(activation: Any, response: Any) -> None:
            self.store.commit_autonomous_response(chat_id, topic_id, activation, response)

        return hook

    async def _send_action(self, *, chat_id: int, topic_id: int | None, text: str,
                           reply_to: int | None) -> Any:
        """Transport boundary for an already-claimed action intent."""
        if not self.config.allows_chat(chat_id):
            return SendOutcome(SendStatus.FAILED, error="chat_not_allowed")
        outcome = await self.client.send_message(
            chat_id=chat_id, text=text, reply_to_message_id=reply_to, topic_id=topic_id,
        )
        log.info("autonomous send chat_id=%s topic_id=%s status=%s dry_run=%s error_category=%s",
                 chat_id, topic_id, outcome.status.value, self.client.dry_run,
                 safe_error_category(getattr(outcome, "error_category", None)),
                 extra={"panel_event": "detail"})
        return outcome

    async def _send_content(self, *, chat_id: int, **arguments: Any) -> SendOutcome:
        if not self.config.allows_chat(chat_id):
            return SendOutcome(SendStatus.FAILED, error="chat_not_allowed")
        return await self.client.send_content(chat_id=chat_id, **arguments)

    def _count_pending_observations(self) -> int:
        """Unprocessed observations across all known scopes, for diagnostics."""
        rows = self.store._query(
            "SELECT o.chat_id, o.topic_id, COUNT(*) AS n FROM observation_events o"
            " LEFT JOIN observation_cursors c"
            "   ON c.chat_id = o.chat_id AND c.topic_id IS o.topic_id"
            " WHERE o.sequence > COALESCE(c.last_processed, 0)"
            " GROUP BY o.chat_id, o.topic_id"
        )
        return sum(int(row["n"]) for row in rows)

    def queued_topics(self) -> list[tuple[int, int | None]]:
        return sorted(self.autonomy._batch_started) if self.autonomy else []

    async def _autonomous_pass(self) -> None:
        """One scheduler pass, with at most one in flight.

        The wake loop calls this every 100ms. Without the guard, a slow model
        call would let passes pile up: each new one creates tasks that can only
        wait for a slot, and nothing bounds how many of those accumulate. A
        pass that is already running is itself the wake-up for whatever is
        still pending, so skipping the duplicate loses nothing.
        """
        assert self.autonomy is not None
        if self._pass_running:
            return
        self._pass_running = True
        try:
            # Dispatch only: a model call can take a minute, and a pass that
            # waited for it would also be the pass responsible for starting the
            # scopes queued behind the concurrency cap.
            await self.autonomy.tick(await_tasks=False)
        except Exception as exc:
            # A bare type name is not actionable for a database fault: it names
            # neither the statement nor the constraint. SQLite errors carry only
            # our own schema and identifiers, so those get a traceback. Every
            # other exception stays type-only, because its message can quote
            # user text or a remote response.
            internal = isinstance(exc, (sqlite3.Error, OSError))
            log.error("autonomous pass failed (stage=autonomous_pass error_type=%s)",
                      type(exc).__name__, exc_info=exc if internal else None)
        finally:
            self._pass_running = False

    async def run_turns(self, tick: TickStats | None = None) -> list[Decision]:
        if self.autonomy is not None:
            await asyncio.gather(*self._take_recovery(tick or TickStats(), sends_only=True))
            await self._autonomous_pass()
            # Live mode wants the non-blocking dispatch; an explicit
            # `run_turns()` call means "do the work now", so wait for it.
            await self.autonomy.drain()
            return []
        """Process every closed turn.

        Counters go into the caller's `tick` when one is supplied (so `step()` and
        `poll_once()` keep ingest and turn counts in one record); otherwise they go
        into a fresh one that is absorbed immediately.
        """
        owns_tick = tick is None
        if tick is None:
            tick = TickStats()
        try:
            await self._recover_work(tick)
            closed = list(self._pending_turns)
            self._pending_turns.clear()
            closed.extend(self.turns.ready())
            closed.sort(key=lambda turn: turn.opened_at)

            decisions: list[Decision] = []
            for turn in closed:
                # One bad turn must not take the batch with it. A failure is
                # recorded on that turn, the rest still get decided, and the
                # caller never sees an exception that would stop the poll loop.
                try:
                    decision = await self._run_one(turn, tick)
                except Exception as exc:
                    tick.errors += 1
                    log.error(
                        "turn %s failed (chat=%s topic=%s stage=run_turn error_type=%s); continuing with the rest",
                        turn.turn_id, turn.chat_id, turn.topic_id, type(exc).__name__,
                    )
                    self._record_failed_turn(turn, tick)
                    continue
                decisions.append(decision)
                tick.turns_closed += 1
                if decision.is_reply:
                    tick.replies_decided += 1
                else:
                    tick.silences_decided += 1
            return decisions
        finally:
            if owns_tick:
                self.stats.absorb(tick)

    def _record_failed_turn(self, turn: Turn, tick: TickStats) -> None:
        """Persist a turn that raised, so it is visible and not silently lost.

        `open_turn` writes the window's high-water mark, which is what stops the
        same batch being answered twice after a restart. It is written here too:
        if the failure happened after the claim, re-opening it on restart would
        duplicate whatever did get sent.
        """
        try:
            self.store.open_turn(
                turn_id=turn.turn_id, chat_id=turn.chat_id, topic_id=turn.topic_id,
                first_message=turn.first_message_id, last_message=turn.last_message_id,
                trigger="error",
            )
            self.store.record_decision(
                decision_id=f"dec_{uuid.uuid4().hex[:12]}",
                chat_id=turn.chat_id, topic_id=turn.topic_id, turn_id=turn.turn_id,
                outcome="silent", reason="turn_failed",
                detail={"messages": len(turn.messages), "error": True},
                trigger=TRIGGER_PROACTIVE,
            )
            self.store.close_turn(turn.turn_id, "error")
        except Exception as exc:
            log.error("could not record the failed turn %s (stage=record_failed_turn error_type=%s)",
                      turn.turn_id, type(exc).__name__)

    async def _process_turn(self, turn: Turn, tick: TickStats) -> Decision:
        decision_id = f"dec_{uuid.uuid4().hex[:12]}"
        history = self.store.recent_messages(
            turn.chat_id, topic_id=turn.topic_id, limit=self.config.history_messages
        )
        # A paused bot still ingests (see main.run_live) but never replies.
        if self.stats.paused:
            decision = Decision.silent(
                reason="operator_paused", trigger=TRIGGER_PROACTIVE,
                confidence=0.0, detail={"messages": len(turn.messages)},
            )
            self.store.open_turn(
                turn_id=turn.turn_id, chat_id=turn.chat_id, topic_id=turn.topic_id,
                first_message=turn.first_message_id, last_message=turn.last_message_id,
                trigger=decision.trigger,
            )
            self.store.record_decision(
                decision_id=decision_id, chat_id=turn.chat_id, topic_id=turn.topic_id,
                turn_id=turn.turn_id, outcome=decision.outcome,
                reason=decision.reason, detail=decision.detail, trigger=decision.trigger,
            )
            self.store.close_turn(turn.turn_id, "silent")
            log.info("silent chat=%s turn=%s reason=operator_paused",
                     turn.chat_id, turn.turn_id)
            return decision

        context = self._context(turn, history)
        decision = self.policy.decide(context)

        # Claim the window BEFORE deciding, so a crash between here and the send
        # cannot make the same batch of messages the subject of a second turn on
        # the next start. `last_message` is the recovery high-water mark; leaving
        # it unwritten until after the model call would turn every crash into a
        # duplicate answer.
        self.store.open_turn(
            turn_id=turn.turn_id,
            chat_id=turn.chat_id,
            topic_id=turn.topic_id,
            first_message=turn.first_message_id,
            last_message=turn.last_message_id,
            trigger=decision.trigger,
        )
        self.store.record_decision(
            decision_id=decision_id,
            chat_id=turn.chat_id,
            topic_id=turn.topic_id,
            turn_id=turn.turn_id,
            outcome=decision.outcome,
            reason=decision.reason,
            detail=decision.detail,
            trigger=decision.trigger,
        )

        if decision.is_silent:
            self.store.close_turn(turn.turn_id, "silent")
            log.info(
                "silent chat=%s turn=%s reason=%s",
                turn.chat_id, turn.turn_id, decision.reason,
            )
            return decision

        await self._reply(turn, decision, decision_id, history, tick)
        return decision

    async def _reply(
        self,
        turn: Turn,
        decision: Decision,
        decision_id: str,
        history: Sequence[StoredMessage],
        tick: TickStats,
    ) -> None:
        agent = await self._agent_for(turn.chat_id, turn.topic_id)
        if agent is None:
            self.store.close_turn(turn.turn_id, "silent")
            log.warning("no agent available for chat %s topic %s",
                        turn.chat_id, turn.topic_id)
            return

        prompt = build_prompt(
            chat_id=turn.chat_id,
            topic_id=turn.topic_id,
            history=[m for m in history if not self._is_admin_command(m)],
            turn_messages=[m for m in turn.messages if not self._is_admin_command(m)],
            bot_user_id=self.bot_user_id,
            bot_name=self.config.bot_name,
        )

        # Supersede older reply decisions for this chat that never got sent.
        for row in self.store.recent_decisions(turn.chat_id, limit=5):
            if (
                row["decision_id"] != decision_id
                and row["topic_id"] == turn.topic_id
                and row["outcome"] == "reply"
                and row["superseded_by"] is None
            ):
                send = self.store.get_send(row["decision_id"])
                if send is None or send.status == "pending":
                    if self.store.supersede(row["decision_id"], decision_id):
                        tick.superseded += 1

        tick.model_calls += 1
        started = self._clock()
        try:
            result = await agent.ask(chat_id=turn.chat_id, prompt=prompt.text, tag=decision_id)
        except Exception as exc:
            tick.errors += 1
            log.error("agent call failed for chat %s (stage=agent_call error_type=%s)",
                      turn.chat_id, type(exc).__name__)
            self.store.close_turn(turn.turn_id, "error")
            return
        latency_ms = int((self._clock() - started) * 1000)

        reply = parse_reply(result.text or "", bot_name=self.config.bot_name)
        detail = {
            **decision.detail,
            "decision_id": decision_id,
            "latency_ms": latency_ms,
            "activation": result.detail,
            "prompt_chars": len(prompt.text),
            "prompt_messages": prompt.included_messages,
        }
        # The activation's usage is only known now. Persist it onto the reply
        # decision, which was written before the model call: otherwise successful
        # replies have no token/cache accounting on record.
        self.store.update_decision_detail(decision_id, detail)

        if result.status in {"error", "timeout", "rejected", "paused"}:
            # An adapter/provider failure is not an intentional empty answer.
            # Keep the failed attempt visible in diagnostics and error metrics.
            tick.errors += 1
            self.store.record_decision(
                decision_id=decision_id + "_error",
                chat_id=turn.chat_id, topic_id=turn.topic_id, turn_id=turn.turn_id,
                outcome="silent", reason="model_activation_failed",
                detail=detail, trigger=decision.trigger,
            )
            self.store.close_turn(turn.turn_id, "error")
            log.warning("agent activation failed: status=%s chat_id=%s", result.status, turn.chat_id)
            return

        if reply is None:
            # The model produced nothing usable. This is not a silent decision;
            # it is a failed attempt, and it is recorded as such.
            self.store.record_decision(
                decision_id=decision_id + "_empty",
                chat_id=turn.chat_id, topic_id=turn.topic_id, turn_id=turn.turn_id,
                outcome="silent", reason="model_returned_nothing",
                detail=detail, trigger=decision.trigger,
            )
            self.store.close_turn(turn.turn_id, "empty")
            log.warning("activation produced nothing sendable chat_id=%s", turn.chat_id)
            return

        # Superseded while we were waiting for the model?
        if self.store.is_superseded(decision_id):
            tick.superseded += 1
            self.store.close_turn(turn.turn_id, "superseded")
            log.info("dropped superseded reply for chat %s", turn.chat_id)
            return

        if is_duplicate_of_history(reply.text, history):
            tick.duplicate_replies += 1
            self.store.close_turn(turn.turn_id, "duplicate")
            log.info("dropped duplicate reply for chat %s", turn.chat_id)
            return

        newer_rows = self.store._query(
            "SELECT * FROM messages WHERE chat_id = ? AND topic_id IS ? AND is_bot = 0"
            " AND message_id > ? ORDER BY message_id",
            (turn.chat_id, turn.topic_id, turn.last_message_id),
        )
        if newer_rows:
            from .store import _row_to_message
            newer = [_row_to_message(row) for row in newer_rows]
            turn.messages.extend(newer)
            with self.store._write() as conn:
                conn.execute("UPDATE turns SET last_message = ? WHERE turn_id = ?",
                             (turn.last_message_id, turn.turn_id))
            history = self.store.recent_messages(turn.chat_id, topic_id=turn.topic_id,
                                                 limit=self.config.history_messages)
            await self._reply(turn, decision, decision_id, history, tick)
            return

        self.store.prepare_send(
            decision_id=decision_id,
            chat_id=turn.chat_id,
            topic_id=turn.topic_id,
            reply_to=turn.last_message_id,
            text=reply.text,
        )
        await self._deliver(
            decision_id=decision_id,
            chat_id=turn.chat_id,
            topic_id=turn.topic_id,
            reply_to=turn.last_message_id,
            text=reply.text,
            turn=turn,
            tick=tick,
        )

    async def _deliver(
        self,
        *,
        decision_id: str,
        chat_id: int,
        topic_id: int | None,
        reply_to: int | None,
        text: str,
        turn: Turn,
        tick: TickStats,
    ) -> None:
        """Claim, send, record. The claim is the last durable step before I/O."""
        if self.stats.paused:
            record = self.store.get_send(decision_id)
            if record is not None and record.status == "pending":
                self._recovered_sends.append(record)
            return
        if not self.store.mark_sending(decision_id):
            log.warning("send %s was not claimable; skipping", decision_id)
            self.store.cancel_pending(decision_id, "obsolete or not claimable")
            return

        outcome: SendOutcome = await self.client.send_message(
            chat_id=chat_id,
            text=text,
            reply_to_message_id=reply_to,
            topic_id=topic_id,
        )
        log.info("legacy send chat_id=%s topic_id=%s status=%s dry_run=%s",
                 chat_id, topic_id, outcome.status.value, self.client.dry_run)
        if outcome.status is SendStatus.SENT:
            tick.sends_ok += 1
            message = None
            if outcome.telegram_message_id and outcome.telegram_message_id > 0:
                message = StoredMessage(chat_id=chat_id, message_id=outcome.telegram_message_id,
                                        topic_id=topic_id, sender_id=self.bot_user_id,
                                        sender_label=self.config.bot_name, is_bot=True,
                                        text=text, created_at=self._clock())
            self.store.finish_sent(decision_id, outcome.telegram_message_id or 0, message)
        elif outcome.status is SendStatus.UNKNOWN:
            tick.sends_unknown += 1
            self.store.mark_send_unknown(decision_id, outcome.error or "unknown")
            self.store.close_turn(turn.turn_id, "unknown")
            log.warning("send %s has unknown delivery for chat %s", decision_id, chat_id)
        else:
            tick.sends_failed += 1
            self.store.mark_send_failed(decision_id, outcome.error or "rejected")
            self.store.close_turn(turn.turn_id, "failed")
            log.warning("send %s rejected for chat %s", decision_id, chat_id)

    # -- context and agents ------------------------------------------------

    def _context(self, turn: Turn, history: Sequence[StoredMessage]) -> TurnContext:
        now = self._clock()
        last_bot_at = None
        last_bot_text = None
        for message in reversed(history):
            if message.is_bot or (
                self.bot_user_id is not None and message.sender_id == self.bot_user_id
            ):
                last_bot_at = message.created_at
                last_bot_text = message.text
                break

        hour_ago = now - 3600
        replies_last_hour = 0
        for row in self.store.recent_decisions(turn.chat_id, limit=50):
            if row["outcome"] != "reply":
                continue
            created = float(row["created_at"])
            if created < hour_ago:
                break
            send = self.store.get_send(row["decision_id"])
            if send is not None and send.status in {"sent", "unknown"}:
                replies_last_hour += 1

        return TurnContext(
            turn=turn,
            recent_messages=history,
            bot_user_id=self.bot_user_id,
            bot_name=self.config.bot_name,
            bot_username=self.config.bot_username,
            last_bot_message_at=last_bot_at,
            last_bot_reply_text=last_bot_text,
            replies_last_hour=replies_last_hour,
            now=now,
        )

    def _trusted_observations(self, chat_id: int, topic_id: int | None, envelope: dict) -> bool:
        import json
        payload = envelope.get("payload", {})
        if not self.config.allows_chat(chat_id) or payload.get("chat_id") != chat_id or payload.get("topic_id") != topic_id:
            return False
        for observation in payload.get("observations", []):
            if not isinstance(observation, dict) or not isinstance(observation.get("sequence"), int):
                return False
            rows = self.store._query(
                "SELECT kind, payload_json FROM observation_events WHERE sequence = ? AND chat_id = ? AND topic_id IS ?",
                (observation["sequence"], chat_id, topic_id),
            )
            if not rows or rows[0]["kind"] != observation.get("type") or json.loads(rows[0]["payload_json"]) != observation.get("payload"):
                return False
        return True

    async def _agent_for(self, chat_id: int, topic_id: int | None) -> AgentAdapter | None:
        """One agent per (chat, topic).

        Keying by chat alone would let two forum topics share one `Transcript`,
        which is the runtime's model view and is append-only for the life of a
        Runtime. A live simulation caught exactly that: asked in topic B "what did
        we just say about the timeout", the bot answered from topic A's history.
        The application's store already scopes by topic; the agent must match it.
        """
        key = (chat_id, topic_id)
        existing = self._agents.get(key)
        if existing is not None:
            return existing
        suffix = f"chat_{chat_id}" if topic_id is None else f"chat_{chat_id}_topic_{topic_id}"
        _, saved_model = self.store.scope_session(chat_id, topic_id)
        model = saved_model if saved_model in self.config.allowed_models else None
        vision_options: dict[str, Any] = {}
        if self.config.media_ffmpeg:
            vision_options.update(attachment_resolver=self.client.download_attachment,
                                  ffmpeg_path=self.config.media_ffmpeg)
        if self.config.media_hybrid:
            vision_options.update(
                description_get=lambda sequence: self.store.media_description(chat_id, topic_id, sequence),
                description_put=lambda sequence, text: self.store.save_media_description(chat_id, topic_id, sequence, text),
            )
        spec = AgentSpec(
            chat_id=chat_id,
            workspace=Path(self.config.workspace) / suffix,
            system_prompt=self.system_prompt,
            tool_catalog=self._tool_catalog_for(chat_id),
            response_commit_hook=self._response_hook_for(chat_id, topic_id),
            session_id=self._session_id_for(chat_id, topic_id),
            restore=self.autonomy is not None,
            vision_resolver=self.client.download_image,
            vision_observation_check=lambda envelope: self._trusted_observations(chat_id, topic_id, envelope),
            vision_options=vision_options,
            model=model,
        )
        try:
            agent = self._agent_factory(spec)
            await agent.start()
        except Exception as exc:
            self._agent_failures[key] = str(exc)
            log.error("could not start an agent for chat %s topic %s (stage=agent_start error_type=%s)",
                      chat_id, topic_id, type(exc).__name__)
            return None
        self._agents[key] = agent
        return agent

    # -- admin -------------------------------------------------------------

    ADMIN_COMMANDS = ("pause", "resume", "proactive", "stats", "purge", "help", "status",
                      "reminders", "task", "box", "model", "new", "compact")
    LIVE_ADMIN_COMMANDS = frozenset({"help", "status", "reminders", "task", "box", "model", "new", "compact"})

    def hold_open_turns(self) -> int:
        """Close every open debounce window so shutdown can answer them.

        The caller then runs `run_turns()`. Returns how many windows were closed.
        """
        closed = self.turns.flush()
        self._pending_turns.extend(closed)
        return len(closed)

    @classmethod
    def _is_admin_command(cls, message: StoredMessage) -> bool:
        text = message.text.strip()
        return bool(text.startswith("/") and text.split(maxsplit=1)[0].lstrip("/").split("@")[0].lower() in cls.ADMIN_COMMANDS)

    def _handle_admin(self, message: StoredMessage, tick: TickStats, *,
                      after_commit: list[Callable[[], None]] | None = None) -> bool:
        """Handle an admin command. Returns True if the message was consumed.

        Only a configured admin, only in an authorized chat, and only a bare
        `/command`. The message is never forwarded to the model, and a refused
        command is dropped rather than answered — replying "you are not an
        admin" in a public group would leak the admin list's existence.
        """
        text = message.text.strip()
        if not text.startswith("/"):
            return False
        parts = text.split(maxsplit=1)
        head, _, addressed_bot = parts[0].lstrip("/").partition("@")
        head = head.lower()
        if head not in self.ADMIN_COMMANDS:
            return False
        if addressed_bot and addressed_bot.casefold() != self.config.bot_username.casefold():
            return True
        if not self.config.is_admin(message.sender_id):
            tick.admin_refused += 1
            log.warning("refused admin command %r from non-admin %s",
                        head, message.sender_id)
            return True

        argument = parts[1].strip() if len(parts) > 1 else ""
        if head in self.LIVE_ADMIN_COMMANDS:
            if self.autonomy is not None:
                def submit() -> None:
                    self._schedule(self._run_live_admin(message, head, argument))
                if after_commit is None:
                    submit()
                else:
                    after_commit.append(submit)
            tick.admin_commands += 1
            return True
        argument = argument.lower()
        enabled = argument in {"on", "1", "true", "yes"}
        if head == "pause":
            note = "paused"
        elif head == "resume":
            note = "resumed"
        elif head == "proactive":
            note = f"proactive {'on' if enabled else 'off'}"
        elif head == "purge":
            # Store changes join the poll transaction so a failed batch rolls them back.
            self.purge(message.chat_id)
            note = "purged this chat"
        else:  # stats and help
            note = None

        def apply_admin_state() -> None:
            if head == "pause":
                self.pause()
            elif head == "resume":
                self.resume()
            elif head == "proactive":
                self.set_proactive(enabled)
            self._admin_note = note

        if after_commit is None:
            apply_admin_state()
        else:
            after_commit.append(apply_admin_state)
        tick.admin_commands += 1
        success_log = lambda: log.info(
            "admin command %r applied for chat %s", head, message.chat_id)
        if after_commit is None:
            success_log()
        else:
            after_commit.append(success_log)
        return True

    async def _run_live_admin(self, message: StoredMessage, command: str, argument: str) -> None:
        assert self.autonomy is not None and self.capabilities is not None
        scope = (message.chat_id, message.topic_id)
        lock = self.autonomy._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            try:
                text = await self._live_admin_reply(scope, command, argument)
            except Exception as exc:
                log.warning("admin command failed chat_id=%s topic_id=%s command=%s error_type=%s",
                            *scope, command, type(exc).__name__)
                text = "操作失败，请查看运行日志。"
            self.store.prepare_action(
                action_id=f"admin_{message.chat_id}_{message.message_id}", workflow_id=None,
                chat_id=message.chat_id, topic_id=message.topic_id, text=text[:4096],
                reply_to=message.message_id, observed_through=self.store.observation_cursor(*scope),
                freshness="bounded", max_unobserved=2**31 - 1, expires_at=self._clock() + 180,
            )
        await self.autonomy.flush_actions()

    async def _live_admin_reply(self, scope: tuple[int, int | None], command: str, argument: str) -> str:
        assert self.capabilities is not None
        if command == "help":
            return ("/status 查看状态 · /model 切换模型 · /new 新会话 · /compact 压缩上下文\n"
                    "/reminders 查看提醒 · /task 查看任务 · 在命令后加 cancel 和编号可取消\n"
                    "/proactive on 或 off 切换主动参与 · /pause 和 /resume 暂停和恢复发送\n"
                    "/box reset 清空本话题工作区")
        _, saved_model = self.store.scope_session(*scope)
        current_model = saved_model if saved_model in self.config.allowed_models else self.config.model
        if command == "status":
            agent = self._agents.get(scope)
            stats = getattr(agent, "stats", lambda: {})()
            status = "已暂停" if self.stats.paused else "运行中"
            text = f"发送 {status}\n模型 {current_model}\n主动参与 {'开' if self.stats.proactive_enabled else '关'}"
            if stats.get("transcript_chars") is not None:
                text += f"\n上下文 {stats['transcript_chars']}/{stats.get('context_limit_chars', '?')} 字符"
            pending = len(self.store.pending_observations(*scope, limit=101))
            return text + f"\n本话题待处理 {'100+' if pending > 100 else pending} 条"
        if command in ("model", "new"):
            choices = tuple(dict.fromkeys((self.config.model, *self.config.allowed_models)))
            if command == "model" and not argument:
                return f"当前模型 {current_model}\n可选模型\n" + "\n".join(choices) + "\n用 /model 模型名称 切换。"
            if command == "model" and argument not in choices:
                return "该模型不在本部署的可选列表。使用 /model 查看。"
            if command == "new" and argument:
                return "用 /new 开启本话题的新会话。"
            agent = self._agents.pop(scope, None)
            if agent is not None:
                await agent.stop()
            self._agent_failures.pop(scope, None)
            if command == "new":
                self.store.set_scope_session(*scope, generation=uuid.uuid4().hex[:16])
                return "已开启本话题的新会话。群史、提醒和任务仍可查询。"
            self.store.set_scope_session(*scope, model=argument)
            return f"本话题已切换到 {argument}。"
        if command == "compact":
            agent = await self._agent_for(*scope)
            compact = getattr(agent, "compact_context", None)
            if compact is None:
                return "本话题的运行时暂时无法压缩。"
            result = await compact()
            if result.get("status") == "applied":
                return f"已压缩本话题上下文，节省 {result['chars_recovered']} 字符。"
            return f"上下文保留原样。{result.get('reason', 'nothing_compactable')}"
        verb, _, identifier = argument.partition(" ")
        if command == "reminders":
            if verb == "cancel" and identifier.strip():
                return "已取消提醒。" if self.capabilities.reminders.cancel(scope, identifier.strip()) else "未找到本话题的提醒。"
            reminders = self.capabilities.reminders.list(scope)
            return "\n".join(
                f"{item.reminder_id} {item.schedule} → {datetime.fromtimestamp(item.next_due_at, timezone.utc).isoformat()}"
                for item in reminders
            ) or "本话题暂无提醒。"
        if command == "task":
            if verb == "cancel" and identifier.strip():
                result = self.capabilities.jobs.cancel(*scope, identifier.strip())
                return "已请求取消。" if result.get("ok") else "未找到可取消的本话题任务。"
            result = self.capabilities.jobs.list(*scope)
            return "\n".join(f"{job['job_id']} {job['kind']} {job['status']}"
                             for job in result.get("jobs", [])) or "本话题暂无后台任务。"
        if command == "box" and argument == "reset":
            workspace = self.capabilities.workspace
            if workspace is None:
                return "本部署未启用工作区。"
            result = await workspace.reset(*scope)
            return "已清空本话题工作区。" if result.get("ok") else "工作区暂时无法清空。"
        return "使用 /box reset 清空本话题工作区。"

    def pause(self) -> None:
        self.stats.paused = True
        if self.autonomy is not None:
            self.autonomy.delivery_paused = True
        log.info("send delivery paused (collection continues)")

    def resume(self) -> None:
        self.stats.paused = False
        if self.autonomy is not None:
            self.autonomy.delivery_paused = False
        log.info("send delivery resumed")

    def set_proactive(self, enabled: bool) -> None:
        self.stats.proactive_enabled = enabled
        self.policy.config.proactive_enabled = enabled
        self.config.proactive_enabled = enabled

    def purge(self, chat_id: int) -> None:
        self.store.purge_chat(chat_id)

    def diagnostics(self) -> dict[str, Any]:
        data = self.stats.as_dict()
        data["config"] = self.config.describe()
        data["store"] = self.store.stats()
        data["agents"] = {
            f"{chat_id}" if topic_id is None else f"{chat_id}/topic_{topic_id}": {
                "failed": self._agent_failures.get((chat_id, topic_id)),
                "stats": getattr(agent, "stats", lambda: {})() if hasattr(agent, "stats") else {},
            }
            for (chat_id, topic_id), agent in self._agents.items()
        }
        data["open_turns"] = [list(key) for key in self.turns.open_keys()]
        data["last_admin_action"] = self._admin_note
        data["recovered_inbound"] = self.recovered_inbound
        return data


def _safe_chat_type(value: Any) -> str:
    return value if value in ("private", "group", "supergroup", "channel") else "unknown"


def _parse(update: dict[str, Any]) -> InboundMessage | None:
    from .telegram import parse_update

    return parse_update(update)


def _minimal_payload(inbound: InboundMessage) -> dict[str, Any]:
    """What we persist about an update.

    Deliberately not the raw Telegram JSON: it contains the sender's full name,
    username, and every service field. We keep identity we need to answer, and
    nothing else. `raw` stays in memory only for the duration of one ingest.
    """
    return {
        "update_id": inbound.update_id,
        "chat_id": inbound.chat_id,
        "message_id": inbound.message_id,
        "topic_id": inbound.topic_id,
        "sender_id": inbound.sender_id,
        "sender_label": inbound.sender_label,
        "is_bot": inbound.is_bot,
        "reply_to_message_id": inbound.reply_to_message_id,
        "date": inbound.created_at,
        "len": len(inbound.text),
        **({"attachment": {
            "attachment_file_id": inbound.attachment_file_id,
            **({"attachment_name": inbound.attachment_name} if inbound.attachment_name else {}),
            **({"attachment_size": inbound.attachment_size} if inbound.attachment_size is not None else {}),
        }} if inbound.attachment_file_id else {}),
    }
