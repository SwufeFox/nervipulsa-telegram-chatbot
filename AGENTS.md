# Repository Guidelines

## Project Overview

A restrained Telegram group participant built on the Nervipulsa runtime. Silence is a normal outcome: the model reads scoped group observations and decides whether to speak, wait, record something, or finish silently. Only the `send_message` tool stages a Telegram post — ordinary assistant text never leaves the process. The application keeps durable records of accepted input, workflows, commitments, memories, and outbound actions.

## Architecture & Data Flow

Startup in `app/main.py` resolves configuration and the composed prompt, then wires PTB `Bot` → `PythonTelegramBotTransport` → `TelegramClient`, a synchronous SQLite `Store`, and `GroupAgent`, which owns an `AutonomousLoop`. Each `(chat_id, topic_id)` scope gets its own `NervipulsaAgent` and Runtime, created lazily by `GroupAgent._agent_for()`.

The live path, in order:

1. **Ingest.** `poll_once()` opens one `Store.batch()`, records each update (deduplicated on `update_id`), and advances the Telegram offset in the same transaction. A later edit of a known `(chat_id, message_id)` becomes a separate `message_edit` observation.
2. **Schedule.** `AutonomousLoop.tick()` dispatches scopes that became ready by idle time, batch age, or capacity. `activate()` takes a per-scope lock, freezes the pending observation range, and opens a workflow.
3. **Decide.** `_render()` builds the payload (observations, working state, episode, waits, open commitments). The Runtime activation returns tool calls; `commit_autonomous_response()` journals them before dispatch.
4. **Stage.** `_ActionHandler` writes durable effects. Sends land in `actions` as `pending`; identical sends inside one workflow are deduplicated.
5. **Close.** `close_workflow(..., "completed")` advances the scope's observation watermark in one transaction. Failed workflows leave the watermark and cancel their pending actions; a turn that still decides nothing is audited `undecided`.
6. **Deliver.** `flush_actions()` → `Store.claim_action()` (`BEGIN IMMEDIATE`, re-checks freshness, intent and memory validity, budgets) flips `pending` to `sending`. Outcome becomes `sent`, `failed`, or `unknown`.

`--replay` uses the legacy turn and policy stack (`turns.py`, `policy.py`, `conversation.py`). In live mode, `/pause` and the terminal panel hold new delivery claims while ingestion and autonomous decisions continue. Resume uses the normal outbox checks.

Long-term memory is pull-based: nothing is injected into ordinary payloads. The model calls `recall_memories` for stored records and `read_history` for accepted source events; recent dialogue and pending work are the working context.

## Key Directories

- `app/` — runtime, Telegram integration, autonomy, persistence, config, prompts, console.
- `app/prompts/` — `soul.md` (identity, hard limits) composed before `introduction.md` (participation, tone). `config.fox.toml` overrides both with the `fox-*` files.
- `tests/` — 55 pytest modules; unit, integration, and real-runtime acceptance.
- `experiments/` — offline probes, real-model quality runners, replay utilities. Never production entry points.
- `docs/` — architecture notes, `INTEGRATION_CONTRACT.md`, `HUMAN_NATURALNESS.md`, `RUNTIME_GAPS.md`.
- `docs/evaluations/` — dated JSON evidence from those runners; add a new file per run, don't rewrite history.
- `tools/` — `prune-stuck-budget.py` only, and it is deliberately disabled (prints a notice, exits `2`). It is not a repair command.

## Development Commands

```sh
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # or: source .venv/bin/activate
python -m pip install -e ".[dev]"

python -m pytest -q                    # full suite
python -m pytest -q tests/test_autonomous_loop.py

python -m app.main --check             # redacted config; no Telegram, no model
python -m app.main --replay            # offline legacy fixtures, no network
python -m app.main --dry-run           # real model + durable writes, sends simulated
python -m app.main                     # live polling (there is no --live flag)
```

`--check` takes precedence over `--replay`. `--replay` needs `TELEGRAM_ALLOWED_CHAT_IDS` set to produce a reply. `run-fox.ps1` wraps `-Check` / `-DryRun` for Windows, prefers `.venv\Scripts\python.exe`, and supplies default Magpie endpoint/model variables.

## Code Conventions & Common Patterns

- Typed Python: `snake_case` functions, `PascalCase` classes, `UPPER_CASE` constants, `_leading` for private helpers. Records are dataclasses — frozen where the value is a message or decision.
- Keep I/O async; `Store` is intentionally synchronous (one locked connection, WAL, `synchronous=FULL`, thread-local transaction nesting) and is called inline from handlers. Preserve its transaction boundaries.
- Inject what needs determinism: clocks, sleeps, transports, agent factories, model backends, tool handlers. Monotonic time for debounce, wall time for durable timestamps and budgets.
- Scope everything by `(chat_id, topic_id)`, with `None` for no topic. Sessions, locks, prompts, memories, waits, and budgets are all scope-local.
- Preserve durable ordering: commit ingress before advancing the poll cursor; record outbound intent before calling Telegram. Keep `failed` (definite rejection) and `unknown` (ambiguous) distinct — `unknown` is terminal and never auto-retried.
- Keep the tool catalog closed at **11** tools (`send_message`, `finish_silently`, `wait_for_event`, `wait_until`, `update_state`, `set_intent`, `resolve_intent`, `remember`, `recall_memories`, `read_history`, `forget_memory`). Startup verifies the exposed set matches, and `python_host=False` keeps shell/Python/file access absent.
- Tools validate before dispatch and reject with structured receipts (`status="rejected"`, `reason`, `executed=False`). Never raise model-supplied errors into the workflow; return a reason code.
- Config precedence: dataclass defaults → file → environment → CLI flags. Files are discovered as `--config`, `BOT_CONFIG`, then `config.toml` / `config.local.toml` / `config.local.json`. Unknown keys are surfaced by `--check`.
- Secrets (`TELEGRAM_BOT_TOKEN`, `NERVIPULSA_API_KEY`) come from the environment only and render as `set` / `missing`. Never log tokens; previews are bounded and scrubbed.
- Log with named loggers and `%s` arguments; include scope and workflow IDs at boundaries.

## Important Files

- `pyproject.toml` — packaging, pinned dependencies, console script, pytest settings. Version lives here (`0.2.0`); `app.__version__` is stale.
- `app/main.py` — CLI modes, live wiring, polling loop, shutdown.
- `app/bot.py` — `GroupAgent`: ingest ordering, scoped agent creation, scheduling, delivery, admin commands.
- `app/autonomy.py` — workflow lifecycle, `_ActionHandler`, outbox flush.
- `app/autonomous_tools.py` — the closed catalog, schemas, validation.
- `app/store.py` — SQLite schema, migrations, transactions, action/intent/memory state.
- `app/memory.py` — memory bounds, literal search terms, bounded result shaping.
- `app/agent.py`, `app/telegram.py` — Nervipulsa adapter and Bot API transport/error mapping.
- `app/config.py` — config resolution and prompt composition.
- `docs/INTEGRATION_CONTRACT.md` — authoritative compatibility boundary for upgrading Nervipulsa or python-telegram-bot.
- `docs/HUMAN_NATURALNESS.md` — the fixed real-model scenario suite and its evidence convention.

## Runtime/Tooling Preferences

- Python 3.11+ with pip and setuptools. No Node/Bun toolchain, no compiled extensions of our own.
- Production pins: Nervipulsa at a specific Git commit, `python-telegram-bot==22.8`. Both are deliberate — see `docs/INTEGRATION_CONTRACT.md` before touching either. Development extra is `pytest>=8`.
- No lint, formatter, type-checker, or coverage command is configured. Match the surrounding style rather than introducing a toolchain.

## Testing & QA

Run `python -m pytest -q`; use a focused module while iterating. Most tests are offline: shared fixtures provide a temporary SQLite database, a manually advanced fake clock, a recording transport, and a scripted backend, so there is no network and no real sleeping. Acceptance modules spin a real Runtime and some use subprocesses.

`pyproject.toml` sets `testpaths = tests`, adds `-ra -p no:cacheprovider`, and turns `DeprecationWarning` into an error — third-party deprecations must be filtered deliberately, not silenced broadly. No coverage threshold exists.

Behavior changes that affect participation, recall, or tone belong in `experiments/human_naturalness.py`; record the dated report under `docs/evaluations/` and keep the human review questions unanswered by automation. When bumping a pin, follow `docs/INTEGRATION_CONTRACT.md` and update its supported-revision table with observed results.
