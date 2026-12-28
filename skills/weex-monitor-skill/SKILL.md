---
name: weex-monitor-skill
description: Use when the user wants a WEEX automated monitor for position or order-baseline PnL.
compatibility: Requires Python for the bundled monitor task scripts. Profile storage, vault access, confirmation, and order orchestration belong to weex-trader-skill; verified MCP owns REST routing, signing, and HTTP transport behind Trader.
---

# WEEX Monitor Skill

Read `manifest.json` for routing rules. Open `file-index.json` only when you need file-level guidance.

This skill owns WEEX position-PnL and order-baseline-PnL automated monitor orchestration. It converts a constrained PnL monitor intent into a task DSL, renders localized monitor confirmation text with a confirmation token, requires explicit monitor confirmation, stores local task state in SQLite, appends audit events, evaluates local PnL triggers, can activate and start a bounded account PnL loop from one combined user confirmation, can run account PnL checks or a bounded account loop through `weex-trader-skill`, and reports results to the current thread.

This skill does not own API credentials, profile storage, vault unlock, REST signing, or direct REST submission. It continues to call `weex-trader-skill` for profile/Vault, confirmation, and execution orchestration; the verified MCP owns REST routing, signing, and HTTP transport behind Trader. Account monitor commands are orchestration wrappers around `weex-trader-skill` guard flows and require internal execution authorization that matches the task `trading_mode`. Do not use internal flag names in user-facing wording; tell the user plainly whether they are authorizing `真实盘` access and real order execution or `模拟盘` access and demo order execution. Use localized trading-mode labels, not environment labels such as raw `live` or `demo` and not account labels, in user-facing dialogue and confirmation text. For Chinese, use `模拟盘` and `真实盘`; for English, use `demo trading` and `real trading`. Every Chinese user-visible monitor confirmation or monitor result report that references private account state, a monitor action, or order execution authority must start with the exact first-line prefix `当前交易环境： ` followed by `模拟盘` or `真实盘`; do not replace it with `盘别:` or move it below the title. Keep raw `live` or `demo` only for internal task fields and command flags. A single user confirmation may authorize monitor activation and execution only when the confirmation text includes the matched real-trading position or demo-trading position, close action, final task details, trading mode, and mode/order authority; PnL account loops must also include a finite live duration. User-facing monitor confirmation must ask for one simple localized reply word: `确认` for Chinese copy or `confirm` for English copy; do not ask for longer localized phrases such as "confirm start monitoring."

## AI natural-language parsing

When the user gives a natural-language monitor request, the AI layer of this skill must convert the user's monitor instruction into the Task DSL before calling the deterministic script. The script intentionally accepts JSON only; do not pass raw chat text to the script and treat a missing DSL field as a clarification need, not as permission to infer a risky value.

Required extraction fields:

- monitor object: `profile`, `trading_mode`, `symbol`, and `position_side`; profile is always required before calling the CLI because the monitor task must bind to a saved WEEX profile name, and `trading_mode` must be `live` or `demo`; if the user did not clearly choose `模拟盘` or `真实盘` in Chinese, or `demo trading` or `real trading` in English, ask them to choose before creating or starting the monitor
- profile selection: if the current turn, prior conversation, and configured default do not resolve one saved profile and trader finds multiple usable profiles, use trader's numbered profile-choice rule before creating the task. Show only profile display names as a numbered list, ask the user for the number or exact profile name, and make it a standalone account-selection question rather than combining it with trading mode or another missing field. Do not infer a profile or start the CLI until the user chooses.
- monitor frequency: `frequency_seconds` for PnL monitors, defaulting to `5` when omitted
- trigger condition: for `position_pnl_monitor`, metric must be `unrealized_pnl`, with an operator and numeric threshold; for `order_baseline_pnl_monitor`, metric must be `baseline_unrealized_pnl`, with an operator and numeric threshold
- execution action: only `market_close` targeting the same `position_side`; for `position_pnl_monitor`, `action.quantity` is optional and, when omitted, live execution uses the matched position size from the fresh account snapshot; for `order_baseline_pnl_monitor`, `action.quantity` is fixed to `baseline.quantity` and a different explicit quantity must be rejected
- A separated position is eligible for automatic close only when the user requests the entire matched position and omits `action.quantity`. The live confirmation must bind the same position ID; if the match is ambiguous or has no ID, do not request confirmation. Before closing, recheck the position and size. Fixed-quantity requests, including order-baseline tasks, require manual review on a separated position even if the quantity currently matches its full size. Do not create a Trader preview or substitute a symbol-level order in that case.
- Order-baseline monitor requests, such as requests to monitor "this order" after a known fill, should use `order_baseline_pnl_monitor` when the fill price and fill quantity are known. This monitor calculates local order-baseline estimated unrealized PnL from `baseline.entry_price`, `baseline.quantity`, current/mark price, and `position_side`; it is not exchange-native isolated single-order PnL. WEEX account snapshots still expose aggregate `symbol` + `position_side` position unrealized PnL and aggregate position size, so live confirmation and execution must still match the aggregate position before closing the fixed baseline quantity.
- live run scope for combined create-and-start PnL flows: finite `duration_seconds` or an absolute expiry time that the AI converts to `duration_seconds`; do not ask users for iteration counts
- position confirmation for combined create-and-start PnL flows: before asking the user to confirm, collect the matching account position through `weex-trader-skill` using the task `trading_mode`, find the exact `symbol` + `position_side` match, and show its side, size, and detailed real-trading position snapshot fields or demo-trading position snapshot fields such as entry price, current/mark price, leverage, margin mode, closable quantity, liquidation price, position update time, account available balance, trading mode, and confirmation snapshot time. For `position_pnl_monitor`, show aggregate total unrealized PnL and fixed monitor/close quantity prorated unrealized PnL when `action.quantity` is present. For `order_baseline_pnl_monitor`, show baseline entry price, baseline quantity, current price, current local order-baseline estimated unrealized PnL, aggregate position size, and a warning that the baseline estimate is not exchange-native isolated single-order PnL. If a field is not returned, show the missing-value placeholder localized to the confirmation language, such as `not returned` in English
- Agent status reporting for live PnL flows: default reporting interval is `60` seconds; if the user asks for a different interval, convert it to `reporting_interval_seconds` as a whole-minute interval no lower than `60` seconds
- callback: only `current_thread`

If any required field is absent or ambiguous, ask for the missing field and keep the task as a draft. Do not create a monitor for price-threshold conditions, open, add, reverse, leverage, transfer, arbitrary script, or spot actions. For price-based conditional closes, direct the user to WEEX official conditional orders via `weex-trader-skill`; do not create a local monitor task. Do not submit orders by bypassing the trader guard; live execution must be delegated to `weex-trader-skill` and requires explicit user authorization for `真实盘` access and real order execution.

Examples:

- User: `Close the BTCUSDT long position automatically when unrealized PnL is above 50; check every 5 seconds.`
  - DSL: `position_pnl_monitor`, `profile=<saved-profile>`, `symbol=BTCUSDT`, `position_side=LONG`, `condition.metric=unrealized_pnl`, `condition.operator=>`, `condition.threshold=50`, `action.target=LONG`, `frequency_seconds=5`.
- User: `Monitor this BTCUSDT long order filled at 70000 for quantity 0.01 and close it as soon as it is profitable.`
  - DSL: `order_baseline_pnl_monitor`, `profile=<saved-profile>`, `symbol=BTCUSDT`, `position_side=LONG`, `baseline.entry_price=70000`, `baseline.quantity=0.01`, `condition.metric=baseline_unrealized_pnl`, `condition.operator=>`, `condition.threshold=0`, `action.target=LONG`, `action.quantity=0.01`, `frequency_seconds=5`.
- User: `Create and start a BTCUSDT long-position PnL monitor; close the long position when unrealized PnL is above 50; run for 1 hour.`
  - DSL: same `position_pnl_monitor` as above plus live run scope `duration_seconds=3600` and explicit `trading_mode`; first call `confirm-text-live` so the user sees the matched live position or demo position, then after the user replies with the localized simple confirmation word from the summary, use `confirm-and-run-loop` with the internal confirmation token and matching execution authorization.

## Supported Scenarios

- `position_pnl_monitor`: monitor one futures position by `symbol` and `position_side`, compare `unrealized_pnl` against a threshold, then use `weex-trader-skill` to preview and confirm a direction-specific market-close order when an authorized live runner is used.
- `order_baseline_pnl_monitor`: monitor one futures position bucket by `symbol` and `position_side`, calculate local order-baseline estimated unrealized PnL from baseline entry price, baseline quantity, current/mark price, and side, compare `baseline_unrealized_pnl` against a threshold, then use `weex-trader-skill` to preview and confirm a direction-specific market-close order for exactly `baseline.quantity` when an authorized live runner is used.

Do not expand this skill to price-threshold monitors, open positions, add margin, change leverage, reverse positions, spot trading, grid trading, trailing stops, multi-account tasks, or arbitrary script execution unless the skill policy and tests are updated first.

## Core Entry Point

- `scripts/weex_monitor_cli.py`: normalize position and order-baseline PnL monitor tasks, render monitor confirmation text and a confirmation token, render live-position confirmation text with `confirm-text-live`, localize confirmation copy and the simple reply word with `--language zh|en`, require `--confirm-monitor` plus a matching `--confirmation-token`, persist draft/active/executing/completed/cancelled/review_required tasks, append events, evaluate PnL snapshots, run dry-run checks and dry-run loops, run live PnL checks and bounded live loops through `weex-trader-skill`, activate and run a bounded PnL live loop with `confirm-and-run-loop`, return `agent_reporting` metadata for Codex heartbeat, Claude Code `/loop`, and OpenClaw cron status reporting, list tasks/events, and cancel local tasks.

## Safety Policy

- Never send mutating requests directly from this skill's REST code path; live execution must go through `weex-trader-skill` guard commands.
- Never send mutating requests without explicit user confirmation that they authorize `真实盘` access and real order execution.
- Use this skill to create, confirm, store, evaluate, and run monitor tasks; use `weex-trader-skill` for profile lookup, vault operations, confirmation, and order orchestration. Trader delegates REST routing, signing, and HTTP transport to the verified MCP.
- Do not import trader internals such as `weex_contract_api`, `weex_trade_guard`, or `weex_profile_store` into this skill's deterministic monitor script.
- Do not default to WEEX `closePositions(symbol)` for "close long" or "close short"; that endpoint cannot express `positionSide`.
- Directional close is mandatory. If a directional close cannot be represented or verified, report the trigger and ask for manual handling instead of submitting a live order.
- The first callback channel is `current_thread` only.

## Task DSL

```json
{
  "task_type": "position_pnl_monitor",
  "profile": "demo",
  "trading_mode": "live",
  "market": "futures",
  "symbol": "BTCUSDT",
  "position_side": "LONG",
  "frequency_seconds": 5,
  "condition": {
    "metric": "unrealized_pnl",
    "operator": ">",
    "threshold": "50"
  },
  "action": {
    "type": "market_close",
    "target": "LONG"
  },
  "callback": {
    "type": "current_thread"
  }
}
```

```json
{
  "task_type": "order_baseline_pnl_monitor",
  "profile": "demo",
  "trading_mode": "live",
  "market": "futures",
  "symbol": "BTCUSDT",
  "position_side": "LONG",
  "frequency_seconds": 5,
  "baseline": {
    "entry_price": "70000",
    "quantity": "0.01"
  },
  "condition": {
    "metric": "baseline_unrealized_pnl",
    "operator": ">",
    "threshold": "0"
  },
  "action": {
    "type": "market_close",
    "target": "LONG",
    "quantity": "0.01"
  },
  "callback": {
    "type": "current_thread"
  }
}
```

## Operating Rules

- A task starts as `draft`; `confirm-text` renders localized monitor confirmation text, including the required simple reply word (`确认` or `confirm`), writes the draft locally, and returns a `confirmation_token`.
- Always pass `--language zh` for Chinese user copy. Always pass `--language en` for English user copy when calling `confirm-text` or `confirm-text-live`; choose from the current user's language context, and do not rely on the script default language for user-facing confirmation copy.
- A task becomes `active` only after the caller passes both `--confirm-monitor` and the matching `--confirmation-token`; do not activate a task that has not first gone through `confirm-text`.
- PnL monitors default to `5` seconds and reject values below `3` seconds.
- The CLI checks futures symbol syntax locally before saving a draft or reading account data. Live confirmation still requires an exact position match.
- `order_baseline_pnl_monitor` requires positive `baseline.entry_price` and `baseline.quantity`; it auto-fills omitted `action.quantity` from `baseline.quantity`, and rejects any different explicit close quantity.
- Agent status reporting defaults to `60` seconds and rejects lower or non-whole-minute intervals. Pass `--reporting-interval-seconds` to `confirm-text-live` when the user asks for a different reporting cadence. Confirmation shows that cadence if the current session supports scheduled reporting; rendering the confirmation does not schedule a report.
- Do not create local price-threshold monitors. WEEX official conditional orders should be used for price-based conditional closes.
- One task should trigger at most once. Persist the final task state and report the outcome.
- Treat missing fields, missing positions, zero size, unknown degraded input, or ambiguous direction as non-executable. For `trading_mode=demo`, account payloads that are partial only because WEEX lacks simulated open-order, conditional-order, or TP/SL state endpoints may still execute after the matching demo authorization because the fresh position snapshot is enough for directional PnL close evaluation.
- Local task state is stored in `monitor-tasks.sqlite3` under an owner-only monitor directory; the directory must be `0700` and the SQLite file must be `0600`. Legacy `monitor-tasks.json` may only be read as a fallback.
- dry-run commands still write local SQLite task state and events so trigger handling, one-shot behavior, and reporting can be audited.
- `run-once` requires `--dry-run` and must never submit a live order.
- `run-loop --dry-run` consumes caller-supplied position snapshots and must never submit a live order.
- Account `run-loop` runs a bounded account loop for active PnL monitors. It uses the smallest active task `frequency_seconds` as the default sleep interval unless `--sleep-seconds` is provided, delegates every account read and order action to `weex-trader-skill`, passes the task `trading_mode`, and requires explicit user authorization for the matching trading mode before any order execution.
- If the user asks to create and start a PnL monitor in one flow, prefer one combined confirmation summary over separate chat confirmations. The summary must include the exact matched real-trading position or demo-trading position, detailed position snapshot fields, task DSL details, finite `duration_seconds` or absolute expiry time, trading mode, matching account/order authority, and one-shot close behavior, and it must ask the user to reply with the localized simple confirmation word (`确认` for Chinese, `confirm` for English). Use `confirm-text-live` to collect the position and render that summary; after the user replies with that word, call `confirm-and-run-loop` with the internal confirmation token, matching execution authorization, and duration.
- After starting the live loop and verifying the task is still `active` or `executing`, create a runtime-native status reporting loop from returned `agent_reporting` metadata. In Codex, use `agent_reporting.runtimes.codex` or the backward-compatible `codex_reporting` / `reporting` metadata with `automation_update` to create a thread heartbeat. In Claude Code, use `agent_reporting.runtimes.claude_code` with the native `/loop` scheduled task capability and ask Claude Code what scheduled tasks exist before creating a duplicate. In OpenClaw, use `agent_reporting.runtimes.openclaw` with `openclaw cron add` for exact interval reporting; use `HEARTBEAT.md` only when its configured heartbeat cadence can satisfy the requested interval. Runtime-native reporting must report task status, condition, latest current value, threshold, trigger state, reason, and sanitized summaries for close order, exchange response, or error details; do not quote raw exchange responses, full close order JSON, account snapshots, or position details.
- For OpenClaw, replace `<current-session-key>` in `create_job_args` with the canonical key of the current native session before running the command. A session ID or display name is not a session key. Keep delivery enabled for that session. If the host cannot resolve its current session key, treat the reporting metadata as advisory and do not create an unbound cron job.
- Do not output HTML entities such as `&lt;`, `&gt;`, or `&amp;` in runtime-native status reports. Render comparison operators as readable words in the response language, such as `less than` for `<`, so users do not see escaped symbols in automated monitor updates.
- If a runtime status reporter sees a terminal task state such as `completed`, `cancelled`, or `review_required`, it should report the final state and stop, cancel, pause, or remove its own recurring job when the host runtime allows it. If the current runtime has no Codex `automation_update`, Claude Code `/loop`, OpenClaw cron, or equivalent scheduled-task tool, treat `agent_reporting` / `codex_reporting` / `reporting` as advisory metadata and continue the monitor without automated status reporting. Do not emulate runtime automation with live WEEX actions, ad hoc shell loops, or unconfirmed order operations.
- `confirm-and-run-loop` is only for supported PnL monitors, requires a matching monitor confirmation token from `confirm-text-live`, requires internal live-execution authorization, requires finite `--duration-seconds > 0`, converts duration to internal iterations from `frequency_seconds`, activates the task, then runs only that task through the bounded live loop.
- The confirmed duration starts when the token is consumed. The same cutoff limits the Trader preview and its execution grant even if the Trader command starts before the cutoff. Once it expires, do not start another account check or send a close. If a request was already sent, report its actual outcome.
- For a cancelled combined run, report the saved `confirmed_task.cancel_reason` when present: confirmed duration expired, planned checks exhausted, or user cancelled the monitor. A missing reason is unknown. Cancelling the monitor does not cancel an exchange order.
- Use `confirm-text-live` before authorizing any live or demo execution. Trader verifies the same saved account and route for each account read and order preview. If the account binding changes, or an older task lacks it, create a new monitor and get fresh confirmation. A plain confirmation remains suitable for local dry runs.
- Triggered dry-runs may produce a live delegate plan, but that plan is only a summary for `weex-trader-skill` and is not an execution request.
- `run-live-once` requires internal execution authorization that matches task `trading_mode`; it only runs active PnL tasks that still match a consumed monitor confirmation token, collects account risk data through `weex-trader-skill`, evaluates active PnL monitors, re-collects and revalidates the target position before submission, matches the confirmed position ID in both reads when the confirmation included one, atomically claims the task as `executing`, then executes the market close through `weex-trader-skill preview-order` and `confirm-order` with the same `trading_mode`.
- Live PnL execution writes `completed` and a sanitized exchange response summary only after trader guard returns a successful response. Failed delegated orders write `review_required` plus a `live_order_failed` event, except for a structured Trader `intent_conflict` during the preview: no close is dispatched, the skip is recorded, and the same confirmed task remains eligible for a later check while its original duration and cancellation state allow it.
- Live thread reports use the language selected at confirmation and show selected order receipt fields only. After dispatch, report that the close was not sent only when Trader's structured outcome proves no write was attempted. If the receipt is missing, malformed, or uncertain, report that submission could not be confirmed. Keep the task in review and do not retry automatically.
- Execution claim is local SQLite active-to-executing compare-and-set. If another runner has already claimed the task, report `execution_already_claimed` and do not submit a duplicate order.
- Cancelling stops future runs and invalidates unused confirmation tokens. If cancellation wins before dispatch of the close, the monitor discards its pending Trader preview. If dispatch is already in progress, cancellation does not retract the exchange request; report the confirmed outcome or review status from the task events.
