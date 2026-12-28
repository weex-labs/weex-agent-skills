#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


MIN_FREQUENCY_SECONDS = 3
DEFAULT_FREQUENCY_SECONDS = 5
DEFAULT_AGENT_REPORTING_INTERVAL_SECONDS = 60
MIN_AGENT_REPORTING_INTERVAL_SECONDS = 60
DEFAULT_CODEX_REPORTING_INTERVAL_SECONDS = DEFAULT_AGENT_REPORTING_INTERVAL_SECONDS
MIN_CODEX_REPORTING_INTERVAL_SECONDS = MIN_AGENT_REPORTING_INTERVAL_SECONDS
TASK_STORE_FILENAME = "monitor-tasks.json"
TASK_DB_FILENAME = "monitor-tasks.sqlite3"
POSITION_PNL_MONITOR = "position_pnl_monitor"
ORDER_BASELINE_PNL_MONITOR = "order_baseline_pnl_monitor"
SEPARATED_FIXED_QUANTITY_UNSUPPORTED = "separated_position_fixed_quantity_unsupported"
SEPARATED_FIXED_QUANTITY_DETAIL = "A separated position can only be closed automatically in full by its position ID. Review the fixed close quantity manually."
_TRADER_INTENT_CONFLICT = "intent_conflict"
VALID_TASK_TYPES = {POSITION_PNL_MONITOR, ORDER_BASELINE_PNL_MONITOR}
PNL_MONITOR_TASK_TYPES = {POSITION_PNL_MONITOR, ORDER_BASELINE_PNL_MONITOR}
VALID_POSITION_SIDES = {"LONG", "SHORT"}
VALID_OPERATORS = {">", ">=", "<", "<="}
VALID_CALLBACK_TYPES = {"current_thread"}
VALID_MARKETS = {"futures"}
_POSITION_PRICE_KEYS = ("mark_price", "markPrice", "last_price", "lastPrice", "current_price", "price")
_AVAILABLE_QUANTITY_KEYS = ("available_quantity", "availableQuantity", "availableQty", "availQty", "available")
DEFAULT_TRADING_MODE = "live"
VALID_TRADING_MODES = {"live", "demo"}
DEMO_EXECUTION_ALLOWED_DEGRADED_REASONS = {
    "demo_futures_open_orders_unavailable",
    "demo_futures_conditional_orders_unavailable",
    "demo_futures_tp_sl_state_unavailable",
}
CONFIRMATION_REPLY_TEXT_BY_LANGUAGE = {
    "zh": "确认",
    "en": "confirm",
}
VALID_LANGUAGES = {"zh", "en"}


class MonitorInputError(ValueError):
    """Raised when a monitor task cannot be safely normalized or evaluated."""


class _MonitorAccountBindingError(MonitorInputError):
    pass


class _MonitorPreviewIntentConflict(MonitorInputError):
    pass


def _now_ms() -> int:
    return int(time.time() * 1000)


def monitor_home() -> Path:
    configured = os.environ.get("WEEX_MONITOR_SKILL_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".weex-monitor-skill"


def tasks_path() -> Path:
    return monitor_home() / TASK_STORE_FILENAME


def db_path() -> Path:
    return monitor_home() / TASK_DB_FILENAME


def trader_scripts_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "weex-trader-skill" / "scripts"


def _trader_script_command(script_name: str, *args: str) -> list[str]:
    return [sys.executable, str(trader_scripts_dir() / script_name), *args]


def _run_json_command(command: list[str]) -> Any:
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        try:
            failure = json.loads(completed.stdout)
        except json.JSONDecodeError:
            failure = None
        if command[2:3] == ["confirm-order"]:
            # Only the structured failure can establish whether a dispatched close was sent.
            return failure if isinstance(failure, dict) and failure.get("ok") is False else None
        if isinstance(failure, dict):
            if failure.get("code") == "monitor_account_binding_mismatch":
                raise _MonitorAccountBindingError("The confirmed monitor account binding changed. Confirm a new live monitor.")
            if (
                command[2:3] == ["preview-order"]
                and failure.get("ok") is False
                and failure.get("code") == _TRADER_INTENT_CONFLICT
            ):
                raise _MonitorPreviewIntentConflict("Trader could not reserve a manual intent for this preview.")
        detail = (completed.stderr or completed.stdout or "").strip()
        raise MonitorInputError(f"delegated command failed ({completed.returncode}): {detail}")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise MonitorInputError("delegated command did not return JSON") from exc


def _normalize_trading_mode(value: Any) -> str:
    mode = str(value or DEFAULT_TRADING_MODE).strip().lower()
    if mode not in VALID_TRADING_MODES:
        raise MonitorInputError("trading_mode must be live or demo")
    return mode


def _environment_for_trading_mode(trading_mode: str, market: str) -> dict[str, Any]:
    mode = _normalize_trading_mode(trading_mode)
    if mode == "demo":
        return {
            "trading_mode": "demo",
            "label": "demo",
            "market": market,
            "uses_real_funds": False,
            "notice": "This monitor targets WEEX futures demo mode.",
        }
    return {
        "trading_mode": "live",
        "label": "live",
        "market": market,
        "uses_real_funds": True,
        "notice": "This monitor targets real WEEX futures trading.",
    }


def _user_facing_trading_mode_label(trading_mode: str, *, language: str = "zh") -> str:
    mode = _normalize_trading_mode(trading_mode)
    if language == "en":
        return "demo trading" if mode == "demo" else "real trading"
    return "模拟盘" if mode == "demo" else "真实盘"


def _environment_prefix_for_trading_mode(trading_mode: str, *, language: str = "zh") -> str:
    label = _user_facing_trading_mode_label(trading_mode, language=language)
    if language == "en":
        return f"Current trading mode: {label}"
    return f"当前交易环境： {label}"


def _confirm_flag_for_trading_mode(trading_mode: str) -> str:
    return "--confirm-demo" if _normalize_trading_mode(trading_mode) == "demo" else "--confirm-live"


def _validate_execution_authorization(
    trading_mode: str,
    *,
    confirm_live: bool,
    confirm_demo: bool,
    command_name: str,
) -> None:
    if confirm_live and confirm_demo:
        raise MonitorInputError(f"{command_name} accepts only one matching confirmation flag")
    mode = _normalize_trading_mode(trading_mode)
    if mode == "demo":
        if not confirm_demo or confirm_live:
            raise MonitorInputError(f"{command_name} for demo trading_mode requires --confirm-demo")
        return
    if not confirm_live or confirm_demo:
        raise MonitorInputError(f"{command_name} for live trading_mode requires --confirm-live")


def load_tasks() -> list[dict[str, Any]]:
    database = db_path()
    if database.exists():
        with _connect() as conn:
            rows = conn.execute(
                "SELECT task_json FROM monitor_tasks ORDER BY created_at_ms, task_id"
            ).fetchall()
        return [json.loads(row["task_json"]) for row in rows]

    path = tasks_path()
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise MonitorInputError(f"{path} must contain a JSON array")
    return payload


def save_tasks(tasks: list[dict[str, Any]]) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM monitor_tasks")
        for task in tasks:
            _upsert_task(conn, task, updated_at_ms=_now_ms())


def _redact_event_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: ("<redacted>" if key == "confirmation_token" else _redact_event_payload(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_event_payload(item) for item in value]
    return value


def load_events(task_id: str | None = None) -> list[dict[str, Any]]:
    if not db_path().exists():
        return []
    query = "SELECT event_id, task_id, event_type, created_at_ms, payload_json FROM monitor_events"
    params: tuple[Any, ...] = ()
    if task_id is not None:
        query += " WHERE task_id = ?"
        params = (task_id,)
    query += " ORDER BY event_id"
    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "task_id": row["task_id"],
            "event_type": row["event_type"],
            "created_at_ms": row["created_at_ms"],
            "payload": _redact_event_payload(json.loads(row["payload_json"])),
        }
        for row in rows
    ]


def normalize_task(raw_task: dict[str, Any], *, now_ms: int | None = None) -> dict[str, Any]:
    if not isinstance(raw_task, dict):
        raise MonitorInputError("task must be a JSON object")

    task_type = _required_string(raw_task, "task_type")
    if task_type not in VALID_TASK_TYPES:
        raise MonitorInputError(f"unsupported task_type: {task_type}")

    profile = _required_string(raw_task, "profile")
    market = _normalize_market(raw_task.get("market"))
    trading_mode = _normalize_trading_mode(_required_string(raw_task, "trading_mode"))
    symbol = _required_string(raw_task, "symbol").upper()
    if not symbol.replace("-", "").replace("/", "").replace(" ", "").replace("_", "").isalnum():
        raise MonitorInputError("Unsupported symbol format.")
    position_side = _normalize_position_side(raw_task.get("position_side"))
    baseline = (
        _normalize_baseline(raw_task.get("baseline"))
        if task_type == ORDER_BASELINE_PNL_MONITOR
        else None
    )
    condition = _normalize_condition(raw_task.get("condition"), task_type)
    action = _normalize_action(raw_task.get("action"), position_side, task_type, baseline=baseline)
    callback = _normalize_callback(raw_task.get("callback"))
    frequency_seconds = _normalize_frequency(raw_task.get("frequency_seconds"))
    created_at_ms = now_ms if now_ms is not None else _now_ms()

    task_id = str(raw_task.get("task_id") or _new_task_id())
    task: dict[str, Any] = {
        "task_id": task_id,
        "task_type": task_type,
        "profile": profile,
        "market": market,
        "trading_mode": trading_mode,
        "environment": _environment_for_trading_mode(trading_mode, market),
        "symbol": symbol,
        "position_side": position_side,
        "frequency_seconds": frequency_seconds,
        "condition": condition,
        "action": action,
        "callback": callback,
        "status": str(raw_task.get("status") or "draft"),
        "created_at_ms": created_at_ms,
        "execution_delegate": "weex-trader-skill",
    }
    if baseline is not None:
        task["baseline"] = baseline
    if "reporting_language" in raw_task:
        task["reporting_language"] = _normalize_language(raw_task["reporting_language"])

    return task


def evaluate_monitor_task(
    task: dict[str, Any],
    positions: list[dict[str, Any]],
    *,
    account_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = normalize_task(task)
    if normalized["task_type"] == POSITION_PNL_MONITOR:
        return evaluate_pnl_task(normalized, positions)
    if normalized["task_type"] == ORDER_BASELINE_PNL_MONITOR:
        return evaluate_order_baseline_pnl_task(
            normalized,
            positions,
            account_payload=account_payload,
        )
    raise MonitorInputError(f"unsupported task_type: {normalized['task_type']}")


def evaluate_pnl_task(task: dict[str, Any], positions: list[dict[str, Any]]) -> dict[str, Any]:
    normalized = normalize_task(task)
    if normalized["task_type"] != POSITION_PNL_MONITOR:
        raise MonitorInputError("evaluate_pnl_task requires position_pnl_monitor")
    if not isinstance(positions, list):
        raise MonitorInputError("positions must be a JSON array")

    target = _find_position(normalized, positions)
    if target is None:
        return {
            "triggered": False,
            "reason": "position_not_found",
            "execution_delegate": "weex-trader-skill",
        }

    position_id, exact_close_error = _exact_close_position_id(target, fixed_quantity="quantity" in normalized["action"])
    if exact_close_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
        return {"triggered": False, "reason": exact_close_error, "execution_delegate": "weex-trader-skill"}
    pnl_raw = _first_present(target, ("unrealizePnl", "unrealizedPnl", "unrealized_pnl"))
    pnl_value = _finite_snapshot_decimal(pnl_raw, "unrealized_pnl")
    if pnl_value is None:
        return {"triggered": False, "reason": "pnl_not_found", "execution_delegate": "weex-trader-skill"}
    threshold = Decimal(normalized["condition"]["threshold"])
    operator = normalized["condition"]["operator"]
    matched = _compare(pnl_value, operator, threshold)
    if not matched:
        return {
            "triggered": False,
            "reason": "condition_not_matched",
            "current_value": str(pnl_value),
            "threshold": str(threshold),
            "execution_delegate": "weex-trader-skill",
        }

    fixed_quantity = normalized["action"].get("quantity")
    quantity = fixed_quantity or _position_size(target)
    if not _has_sufficient_close_quantity(target, fixed_quantity):
        exact_close_error = "insufficient_close_quantity"
    if exact_close_error is not None:
        return {
            "triggered": False,
            "reason": exact_close_error,
            "current_value": str(pnl_value),
            "threshold": str(threshold),
            "execution_delegate": "weex-trader-skill",
        }
    close_order = {
        "symbol": normalized["symbol"],
        "side": _close_order_side(normalized["position_side"]),
        "position_side": normalized["position_side"],
        "order_type": "MARKET",
        "quantity": str(quantity),
    }
    if position_id is not None:
        close_order["position_id"] = position_id
    return {
        "triggered": True,
        "reason": "condition_matched",
        "execution_delegate": "weex-trader-skill",
        "trigger_snapshot": {
            "symbol": normalized["symbol"],
            "position_side": normalized["position_side"],
            "unrealized_pnl": str(pnl_value),
            "threshold": normalized["condition"]["threshold"],
            "operator": operator,
        },
        "close_order": close_order,
    }


def evaluate_order_baseline_pnl_task(
    task: dict[str, Any],
    positions: list[dict[str, Any]],
    *,
    account_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = normalize_task(task)
    if normalized["task_type"] != ORDER_BASELINE_PNL_MONITOR:
        raise MonitorInputError("evaluate_order_baseline_pnl_task requires order_baseline_pnl_monitor")
    if not isinstance(positions, list):
        raise MonitorInputError("positions must be a JSON array")

    target, binding_error = _resolve_order_baseline_position(normalized, positions)
    if binding_error is not None or target is None:
        return {
            "triggered": False,
            "reason": binding_error or "position_not_found",
            "execution_delegate": "weex-trader-skill",
        }

    position_id, exact_close_error = _exact_close_position_id(target, fixed_quantity=True)
    if exact_close_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
        return {"triggered": False, "reason": exact_close_error, "execution_delegate": "weex-trader-skill"}
    current_price_raw = _current_price_for_position(target, account_payload)
    if current_price_raw is None:
        return {
            "triggered": False,
            "reason": "price_not_found",
            "execution_delegate": "weex-trader-skill",
        }

    current_price = _decimal_from_any(current_price_raw, "current_price")
    baseline = normalized["baseline"]
    entry_price = Decimal(baseline["entry_price"])
    quantity = Decimal(baseline["quantity"])
    pnl_value = _baseline_unrealized_pnl(
        position_side=normalized["position_side"],
        entry_price=entry_price,
        current_price=current_price,
        quantity=quantity,
    )
    threshold = Decimal(normalized["condition"]["threshold"])
    operator = normalized["condition"]["operator"]
    if not _compare(pnl_value, operator, threshold):
        return {
            "triggered": False,
            "reason": "condition_not_matched",
            "current_value": str(pnl_value),
            "threshold": str(threshold),
            "execution_delegate": "weex-trader-skill",
        }

    if not _has_sufficient_close_quantity(target, baseline["quantity"]):
        exact_close_error = "insufficient_close_quantity"
    if exact_close_error is not None:
        return {
            "triggered": False,
            "reason": exact_close_error,
            "current_value": str(pnl_value),
            "threshold": str(threshold),
            "execution_delegate": "weex-trader-skill",
        }
    close_order = {
        "symbol": normalized["symbol"],
        "side": _close_order_side(normalized["position_side"]),
        "position_side": normalized["position_side"],
        "order_type": "MARKET",
        "quantity": baseline["quantity"],
    }
    if position_id is not None:
        close_order["position_id"] = position_id
    return {
        "triggered": True,
        "reason": "condition_matched",
        "execution_delegate": "weex-trader-skill",
        "trigger_snapshot": {
            "symbol": normalized["symbol"],
            "position_side": normalized["position_side"],
            "baseline_entry_price": baseline["entry_price"],
            "baseline_quantity": baseline["quantity"],
            "current_price": str(current_price_raw).strip(),
            "baseline_unrealized_pnl": str(pnl_value),
            "threshold": normalized["condition"]["threshold"],
            "operator": operator,
        },
        "close_order": close_order,
    }


def prepare_confirmation(
    raw_task: dict[str, Any],
    *,
    now_ms: int | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    rendered_at_ms = now_ms if now_ms is not None else _now_ms()
    resolved_language = _normalize_language(language)
    task = normalize_task(raw_task, now_ms=rendered_at_ms)
    task["status"] = "draft"
    confirmation_text = render_confirmation_text(
        task,
        now_ms=rendered_at_ms,
        language=resolved_language,
    )
    confirmation_token = _new_confirmation_token()
    fingerprint = _confirmation_fingerprint(task)
    output = {
        "task": task,
        "confirmation_text": confirmation_text,
        "confirmation_token": confirmation_token,
        "confirmation_fingerprint": fingerprint,
    }
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_can_write_draft_task(conn, task)
        _upsert_task(conn, task, updated_at_ms=rendered_at_ms)
        _store_confirmation(
            conn,
            confirmation_token=confirmation_token,
            task=task,
            task_hash=fingerprint,
            confirmation_text=confirmation_text,
            created_at_ms=rendered_at_ms,
        )
        _append_event(
            conn,
            task["task_id"],
            "task_confirmation_rendered",
            output,
            created_at_ms=rendered_at_ms,
        )
    return output


def prepare_live_confirmation(
    raw_task: dict[str, Any],
    *,
    duration_seconds: Any = None,
    reporting_interval_seconds: Any = None,
    now_ms: int | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    rendered_at_ms = now_ms if now_ms is not None else _now_ms()
    resolved_language = _normalize_language(language)
    task_type = _required_string(raw_task, "task_type")
    if task_type not in PNL_MONITOR_TASK_TYPES:
        raise MonitorInputError("live position confirmation requires a supported PnL monitor task")

    task = normalize_task(raw_task, now_ms=rendered_at_ms)
    duration_seconds_float = _normalize_duration_seconds(duration_seconds)
    reporting_interval = _normalize_reporting_interval_seconds(reporting_interval_seconds)
    with _connect() as conn:
        _ensure_can_write_draft_task(conn, task)
    live_position_confirmation = _collect_live_position_confirmation(
        task,
        snapshot_at_ms=rendered_at_ms,
        language=resolved_language,
    )
    if _monitor_account_binding(live_position_confirmation) is None:
        raise _MonitorAccountBindingError("A bound Trader account is required for live monitor confirmation.")
    task["status"] = "draft"
    task["live_position_confirmation"] = live_position_confirmation
    task["live_run_duration_seconds"] = duration_seconds_float
    task["reporting_language"] = resolved_language
    agent_reporting = build_agent_reporting_metadata(task, interval_seconds=reporting_interval)
    reporting = agent_reporting["runtimes"]["codex"]
    task["codex_reporting"] = reporting
    task["agent_reporting"] = agent_reporting
    confirmation_text = render_confirmation_text(
        task,
        now_ms=rendered_at_ms,
        position_snapshot=live_position_confirmation,
        duration_seconds=duration_seconds_float,
        language=resolved_language,
    )
    confirmation_token = _new_confirmation_token()
    fingerprint = _confirmation_fingerprint(task)
    output = {
        "task": task,
        "confirmation_text": confirmation_text,
        "confirmation_token": confirmation_token,
        "confirmation_fingerprint": fingerprint,
        "live_position_confirmation": live_position_confirmation,
        "duration_seconds": duration_seconds_float,
        "reporting": reporting,
        "agent_reporting": agent_reporting,
    }
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_can_write_draft_task(conn, task)
        _upsert_task(conn, task, updated_at_ms=rendered_at_ms)
        _store_confirmation(
            conn,
            confirmation_token=confirmation_token,
            task=task,
            task_hash=fingerprint,
            confirmation_text=confirmation_text,
            created_at_ms=rendered_at_ms,
        )
        _append_event(
            conn,
            task["task_id"],
            "task_confirmation_rendered",
            output,
            created_at_ms=rendered_at_ms,
        )
    return output


def confirm_task(
    raw_task: dict[str, Any],
    *,
    confirm_monitor: bool,
    confirmation_token: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    if not confirm_monitor:
        raise MonitorInputError("refusing to activate monitor task without --confirm-monitor")
    if confirmation_token is None or str(confirmation_token).strip() == "":
        raise MonitorInputError(
            "confirmation-token is required before activating monitor task; reuse the confirm-text returned task and confirmation_token"
        )
    confirmed_at_ms = now_ms if now_ms is not None else _now_ms()
    task = _merge_normalized_task(raw_task, now_ms=confirmed_at_ms)
    task["status"] = "active"
    task["confirmed_at_ms"] = confirmed_at_ms
    with _connect() as conn:
        _consume_confirmation_token(
            conn,
            confirmation_token=str(confirmation_token).strip(),
            task=task,
            used_at_ms=confirmed_at_ms,
        )
        _upsert_task(conn, task, updated_at_ms=confirmed_at_ms)
        _append_event(
            conn,
            task["task_id"],
            "task_confirmed",
            {"status": "active", "task": task},
            created_at_ms=confirmed_at_ms,
        )
    return task


def cancel_task(
    task_id: str, *, now_ms: int | None = None, cancel_reason: str = "monitor_cancelled_by_user",
) -> dict[str, Any]:
    cancelled_at_ms = now_ms if now_ms is not None else _now_ms()
    legacy = None
    database = db_path()
    if not database.exists():
        legacy = next((task for task in load_tasks() if task.get("task_id") == task_id), None)
        if not database.exists():
            if legacy is None:
                raise MonitorInputError(f"task_id not found: {task_id}")
            if legacy.get("status") in {"completed", "cancelled"}:
                return legacy
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT task_json FROM monitor_tasks WHERE task_id = ?", (task_id,)).fetchone()
        task = json.loads(row["task_json"]) if row is not None else legacy
        if task is None:
            raise MonitorInputError(f"task_id not found: {task_id}")
        if task.get("status") in {"completed", "cancelled"}:
            return task
        task["status"] = "cancelled"
        task["cancelled_at_ms"] = cancelled_at_ms
        task["cancel_reason"] = cancel_reason
        if task.get("dispatch_started_at_ms") is not None:
            task["cancel_notice"] = "The close was already authorized for dispatch. Check its exchange outcome."
        _upsert_task(conn, task, updated_at_ms=cancelled_at_ms)
        conn.execute("DELETE FROM monitor_confirmations WHERE task_id = ? AND used_at_ms IS NULL", (task_id,))
        _append_event(
            conn, task_id, "task_cancelled", {"status": "cancelled", "task": task}, created_at_ms=cancelled_at_ms,
        )
        return task


def render_confirmation_text(
    raw_task: dict[str, Any],
    *,
    now_ms: int | None = None,
    position_snapshot: dict[str, Any] | None = None,
    duration_seconds: float | None = None,
    language: str | None = None,
) -> str:
    resolved_language = _normalize_language(language)
    reply_text = _confirmation_reply_text(resolved_language)
    task = normalize_task(raw_task, now_ms=now_ms)
    condition = task["condition"]
    action = task["action"]
    position_snapshot = position_snapshot or raw_task.get("live_position_confirmation")
    duration_seconds = (
        duration_seconds
        if duration_seconds is not None
        else raw_task.get("live_run_duration_seconds")
    )
    if resolved_language == "en":
        funds_text = "uses real funds" if task["environment"]["uses_real_funds"] else "does not use real funds"
        parts = [
            _environment_prefix_for_trading_mode(task["trading_mode"], language=resolved_language),
            "Automated Monitor Confirmation",
            f"Task ID: {task['task_id']}",
            f"Account: {task['profile']}",
            f"Funds: {funds_text}",
        ]
    else:
        funds_text = "会使用真实资金" if task["environment"]["uses_real_funds"] else "不会使用真实资金"
        parts = [
            _environment_prefix_for_trading_mode(task["trading_mode"], language=resolved_language),
            "自动化监控确认",
            f"任务编号: {task['task_id']}",
            f"账户: {task['profile']}",
            f"资金说明: {funds_text}",
        ]

    if position_snapshot is not None:
        if resolved_language == "en":
            position_match_label = (
                "Matched simulated futures position"
                if task["trading_mode"] == "demo"
                else "Matched real-trading position"
            )
            parts.append(
                (
                    f"{position_match_label}: "
                    f"{position_snapshot['symbol']} {_position_side_label(position_snapshot['position_side'], language=resolved_language)}, "
                    f"position size: {position_snapshot['quantity']}, "
                    f"{_position_pnl_summary(task, action, position_snapshot, language=resolved_language)}"
                ),
            )
        else:
            position_match_label = "已匹配模拟盘持仓" if task["trading_mode"] == "demo" else "已匹配真实持仓"
            parts.append(
                (
                    f"{position_match_label}: "
                    f"{position_snapshot['symbol']} {_position_side_label(position_snapshot['position_side'])}, "
                    f"持仓数量: {position_snapshot['quantity']}, "
                    f"{_position_pnl_summary(task, action, position_snapshot, language=resolved_language)}"
                ),
            )
        parts.append(_pnl_scope_line(task, action, position_snapshot, language=resolved_language))
        if task["task_type"] == ORDER_BASELINE_PNL_MONITOR:
            parts.append(_baseline_detail_line(task, position_snapshot, language=resolved_language))
        parts.append(_position_detail_line(position_snapshot, language=resolved_language))

    if resolved_language == "en":
        parts.append(f"Monitor target: {task['symbol']} {_position_side_label(task['position_side'], language=resolved_language)}")
        parts.append(f"Trigger condition: {_condition_label(condition, language=resolved_language)}")
    else:
        parts.append(f"监控对象: {task['symbol']} {_position_side_label(task['position_side'])}")
        parts.append(f"触发条件: {_condition_label(condition)}")

    if position_snapshot is not None:
        current_condition_line = _current_condition_line(position_snapshot, language=resolved_language)
        if current_condition_line is not None:
            parts.append(current_condition_line)

    if resolved_language == "en":
        parts.append(f"Check frequency: every {task['frequency_seconds']} seconds")
    else:
        parts.append(f"检查频率: 每 {task['frequency_seconds']} 秒")

    if duration_seconds is not None:
        if resolved_language == "en":
            parts.append(f"Run duration: {_duration_label(float(duration_seconds), language=resolved_language)}")
        else:
            parts.append(f"运行时长: {_duration_label(float(duration_seconds))}")

    reporting = raw_task.get("agent_reporting", raw_task.get("codex_reporting"))
    if isinstance(reporting, dict) and reporting.get("enabled"):
        interval_seconds = _normalize_reporting_interval_seconds(reporting.get("interval_seconds"))
        interval_label = _duration_label(float(interval_seconds), language=resolved_language)
        reporting_line = (
            f"Status reporting: every {interval_label} if the current session supports scheduled reporting"
            if resolved_language == "en"
            else f"状态汇报: 每 {interval_label}（当前会话支持定期汇报时）"
        )
        parts.append(reporting_line)

    action_label = _action_label(action, language=resolved_language, trading_mode=task["trading_mode"])
    if position_snapshot is not None and _is_separated_position(position_snapshot) and not action.get("quantity"):
        position_id = _snapshot_value(position_snapshot.get("position_id"), language=resolved_language)
        action_label = (
            f"Close the entire matched separated position by ID ({position_id}); the position and size must be rechecked."
            if resolved_language == "en"
            else f"按仓位 ID（{position_id}）全平匹配的分仓；提交前须复核仓位和数量。"
        )
    if resolved_language == "en":
        parts.extend(
            [
                f"Trigger action: {action_label}",
                f"Callback: {task['callback']['type']}",
                "After confirmation, the local monitor rule will be saved; account positions will be read and an order will be submitted only after you authorize the matching trading mode and real-trading access when applicable.",
                f"If you confirm the monitor settings and authorization above, Reply: {reply_text}",
            ]
        )
    else:
        parts.extend(
            [
                f"触发动作: {action_label}",
                f"回报位置: {task['callback']['type']}",
                "确认后会先保存本地监控规则；只有在你授权使用真实盘或匹配的模拟盘后，才会读取仓位并在触发时提交委托。",
                f"如果你确认上述监控设置与授权，请回复：{reply_text}",
            ]
        )
    return "\n".join(parts)


def build_idempotency_key(raw_task: dict[str, Any], purpose: str) -> str:
    if not purpose or str(purpose).strip() == "":
        raise MonitorInputError("purpose is required")
    task = normalize_task(raw_task)
    fingerprint_payload = {
        "task_type": task["task_type"],
        "trading_mode": task["trading_mode"],
        "symbol": task["symbol"],
        "position_side": task["position_side"],
        "baseline": task.get("baseline"),
        "condition": task["condition"],
        "action": task["action"],
        "purpose": str(purpose).strip(),
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"monitor:{task['task_id']}:{purpose}:{fingerprint}"


def run_once_dry_run(
    positions: list[dict[str, Any]],
    *,
    task_id: str | None = None,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    evaluated_at_ms = now_ms if now_ms is not None else _now_ms()
    if not isinstance(positions, list):
        raise MonitorInputError("positions must be a JSON array")

    results: list[dict[str, Any]] = []
    for task in load_tasks():
        if task.get("status") != "active":
            continue
        if task_id is not None and task.get("task_id") != task_id:
            continue
        if task.get("task_type") not in PNL_MONITOR_TASK_TYPES:
            continue

        result = evaluate_monitor_task(task, positions)
        idempotency_key = build_idempotency_key(task, "dry-run-trigger")
        output = {
            "task_id": task["task_id"],
            "dry_run": True,
            "idempotency_key": idempotency_key,
            "result": result,
        }
        if result.get("triggered"):
            output["live_delegate_plan"] = build_live_delegate_plan(
                task,
                result,
                purpose="dry-run-trigger",
            )
        output["thread_report"] = render_thread_report({**output, "trading_mode": task["trading_mode"]})
        with _connect() as conn:
            _append_event(
                conn,
                task["task_id"],
                "dry_run_evaluated",
                output,
                created_at_ms=evaluated_at_ms,
            )
            if result.get("triggered"):
                updated_task = dict(task)
                updated_task["status"] = "triggered"
                updated_task["triggered_at_ms"] = evaluated_at_ms
                updated_task["trigger_snapshot"] = result.get("trigger_snapshot", {})
                updated_task["last_dry_run"] = True
                if _update_task_status(conn, updated_task, expected_status="active", now_ms=evaluated_at_ms):
                    _append_event(
                        conn, task["task_id"], "dry_run_triggered", output, created_at_ms=evaluated_at_ms,
                    )
        results.append(output)
    return results


def run_loop_dry_run(
    positions_sequence: list[list[dict[str, Any]]],
    *,
    iterations: int,
    task_id: str | None = None,
    sleep_seconds: float | None = 0,
    now_ms: int | None = None,
) -> dict[str, Any]:
    if sleep_seconds is None:
        sleep_seconds = 0
    if iterations < 1:
        raise MonitorInputError("iterations must be >= 1")
    if sleep_seconds < 0:
        raise MonitorInputError("sleep_seconds must be >= 0")
    if not isinstance(positions_sequence, list) or not positions_sequence:
        raise MonitorInputError("positions_sequence must be a non-empty JSON array")

    loop_started_at_ms = now_ms if now_ms is not None else _now_ms()
    iteration_outputs: list[dict[str, Any]] = []
    triggered_count = 0
    for index in range(iterations):
        positions = positions_sequence[min(index, len(positions_sequence) - 1)]
        if not isinstance(positions, list):
            raise MonitorInputError("each positions_sequence item must be a JSON array")
        results = run_once_dry_run(
            positions,
            task_id=task_id,
            now_ms=loop_started_at_ms + index,
        )
        triggered_count += sum(1 for item in results if item.get("result", {}).get("triggered"))
        iteration_outputs.append(
            {
                "iteration": index + 1,
                "results": results,
            }
        )
        if sleep_seconds and index + 1 < iterations:
            time.sleep(sleep_seconds)

    return {
        "dry_run": True,
        "iterations_requested": iterations,
        "iterations_completed": len(iteration_outputs),
        "triggered_count": triggered_count,
        "iterations": iteration_outputs,
        "mutating_request_submitted": False,
    }


def run_live_loop(
    *,
    confirm_live: bool,
    confirm_demo: bool = False,
    iterations: int,
    task_id: str | None = None,
    sleep_seconds: float | None = None,
    now_ms: int | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    if not confirm_live and not confirm_demo:
        raise MonitorInputError("run-loop live mode requires --confirm-live or --confirm-demo")
    if confirm_live and confirm_demo:
        raise MonitorInputError("run-loop accepts only one matching confirmation flag")
    if iterations < 1:
        raise MonitorInputError("iterations must be >= 1")
    if sleep_seconds is not None and sleep_seconds < 0:
        raise MonitorInputError("sleep_seconds must be >= 0")

    effective_sleep_seconds = (
        sleep_seconds
        if sleep_seconds is not None
        else _minimum_active_pnl_frequency_seconds(task_id=task_id)
    )
    iteration_outputs: list[dict[str, Any]] = []
    submitted_count = 0
    for index in range(iterations):
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            break
        evaluated_at_ms = now_ms + index if now_ms is not None else _now_ms()
        results = run_live_once(
            confirm_live=confirm_live,
            confirm_demo=confirm_demo,
            task_id=task_id,
            now_ms=evaluated_at_ms,
        )
        submitted_count += sum(
            1 for item in results if item.get("status") == "completed" or item.get("mutating_request_submitted") is True
        )
        iteration_outputs.append(
            {
                "iteration": index + 1,
                "results": results,
            }
        )
        if not _has_active_pnl_tasks(task_id=task_id):
            break
        if effective_sleep_seconds and index + 1 < iterations:
            delay = effective_sleep_seconds
            if deadline_monotonic is not None:
                delay = min(delay, deadline_monotonic - time.monotonic())
            if delay > 0:
                time.sleep(delay)

    return {
        "live": True,
        "iterations_requested": iterations,
        "iterations_completed": len(iteration_outputs),
        "submitted_count": submitted_count,
        "effective_sleep_seconds": effective_sleep_seconds,
        "iterations": iteration_outputs,
        "mutating_request_delegate": "weex-trader-skill",
    }


def confirm_and_run_live_loop(
    raw_task: dict[str, Any],
    *,
    confirm_monitor: bool,
    confirmation_token: str | None,
    confirm_live: bool,
    confirm_demo: bool = False,
    duration_seconds: Any = None,
    reporting_interval_seconds: Any = None,
    sleep_seconds: float | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    duration_seconds_float = _normalize_duration_seconds(duration_seconds)
    if reporting_interval_seconds is not None:
        reporting_interval_seconds = _normalize_reporting_interval_seconds(reporting_interval_seconds)
    if sleep_seconds is not None and sleep_seconds < 0:
        raise MonitorInputError("sleep_seconds must be >= 0")

    requested = normalize_task(raw_task)
    if requested["task_type"] not in PNL_MONITOR_TASK_TYPES:
        raise MonitorInputError("confirm-and-run-loop requires a supported PnL monitor task")
    _validate_execution_authorization(
        requested["trading_mode"],
        confirm_live=confirm_live,
        confirm_demo=confirm_demo,
        command_name="confirm-and-run-loop",
    )
    if not isinstance(raw_task.get("live_position_confirmation"), dict):
        raise MonitorInputError("live position confirmation is required before starting live monitor")
    _validate_live_confirmation_token(raw_task, confirmation_token, duration_seconds=duration_seconds_float)
    iterations = _iterations_for_duration_seconds(
        duration_seconds_float,
        requested["frequency_seconds"],
    )

    deadline_monotonic = time.monotonic() + duration_seconds_float
    confirmed = confirm_task(
        raw_task,
        confirm_monitor=confirm_monitor,
        confirmation_token=confirmation_token,
        now_ms=now_ms,
    )
    loop_result = run_live_loop(
        confirm_live=confirm_live,
        confirm_demo=confirm_demo,
        iterations=iterations,
        task_id=confirmed["task_id"],
        sleep_seconds=sleep_seconds,
        now_ms=now_ms,
        deadline_monotonic=deadline_monotonic,
    )
    final_task = confirmed
    iteration_budget_exhausted = loop_result["iterations_completed"] >= iterations
    if (
        loop_result.get("submitted_count") == 0
        and (iteration_budget_exhausted or time.monotonic() >= deadline_monotonic)
        and _has_active_pnl_tasks(task_id=confirmed["task_id"])
    ):
        final_task = cancel_task(
            confirmed["task_id"],
            cancel_reason="monitor_iteration_budget_exhausted" if iteration_budget_exhausted else "monitor_duration_expired",
        )
    else:
        current = _load_task_by_id(confirmed["task_id"])
        if current is not None:
            final_task = {**confirmed, "status": current["status"]}
            if current["status"] == "cancelled" and (reason := current.get("cancel_reason")):
                final_task["cancel_reason"] = reason
    agent_reporting = _agent_reporting_metadata_from_task(
        final_task,
        reporting_interval_seconds=reporting_interval_seconds,
    )
    reporting = agent_reporting["runtimes"]["codex"]
    return {
        "combined_confirmation": True,
        "duration_seconds": duration_seconds_float,
        "derived_iterations": iterations,
        "confirmed_task": final_task,
        "loop_result": loop_result,
        "reporting": reporting,
        "agent_reporting": agent_reporting,
    }


def build_agent_reporting_metadata(raw_task: dict[str, Any], *, interval_seconds: int) -> dict[str, Any]:
    task = normalize_task(raw_task)
    interval = _normalize_reporting_interval_seconds(interval_seconds)
    return {
        "enabled": True,
        "type": "agent_status_reporting",
        "interval_seconds": interval,
        "task_id": task["task_id"],
        "status_prompt": _build_status_reporting_prompt(task, runtime_label="agent session"),
        "runtimes": {
            "codex": build_codex_reporting_metadata(task, interval_seconds=interval),
            "claude_code": build_claude_code_reporting_metadata(task, interval_seconds=interval),
            "openclaw": build_openclaw_reporting_metadata(task, interval_seconds=interval),
        },
    }


def build_codex_reporting_metadata(raw_task: dict[str, Any], *, interval_seconds: int) -> dict[str, Any]:
    task = normalize_task(raw_task)
    interval = _normalize_reporting_interval_seconds(interval_seconds)
    interval_minutes = interval // 60
    task_id = task["task_id"]
    prompt = _build_status_reporting_prompt(task, runtime_label="Codex thread")
    return {
        "enabled": True,
        "type": "codex_thread_heartbeat",
        "interval_seconds": interval,
        "rrule": f"FREQ=MINUTELY;INTERVAL={interval_minutes}",
        "name": f"WEEX monitor {task_id} status",
        "task_id": task_id,
        "heartbeat_prompt": prompt,
    }


def build_claude_code_reporting_metadata(raw_task: dict[str, Any], *, interval_seconds: int) -> dict[str, Any]:
    task = normalize_task(raw_task)
    interval = _normalize_reporting_interval_seconds(interval_seconds)
    interval_label = _minute_interval_token(interval)
    task_id = task["task_id"]
    prompt = _build_status_reporting_prompt(task, runtime_label="Claude Code session")
    return {
        "enabled": True,
        "type": "claude_code_loop",
        "interval_seconds": interval,
        "interval": interval_label,
        "task_id": task_id,
        "name": f"WEEX monitor {task_id} status",
        "loop_prompt": prompt,
        "loop_command": f"/loop {interval_label} {_one_line(prompt)}",
        "list_instruction": "Ask Claude Code: what scheduled tasks do I have?",
        "cancel_instruction": f"Ask Claude Code to cancel the WEEX monitor {task_id} status loop.",
    }


def build_openclaw_reporting_metadata(raw_task: dict[str, Any], *, interval_seconds: int) -> dict[str, Any]:
    task = normalize_task(raw_task)
    interval = _normalize_reporting_interval_seconds(interval_seconds)
    interval_label = _minute_interval_token(interval)
    task_id = task["task_id"]
    name = f"WEEX monitor {task_id} status"
    prompt = _build_status_reporting_prompt(task, runtime_label="OpenClaw session")
    return {
        "enabled": True,
        "type": "openclaw_cron",
        "interval_seconds": interval,
        "interval": interval_label,
        "task_id": task_id,
        "name": name,
        "message": prompt,
        "create_job_args": [
            "openclaw",
            "cron",
            "add",
            "--name",
            name,
            "--every",
            interval_label,
            "--session",
            "current",
            "--session-key",
            "<current-session-key>",
            "--message",
            prompt,
        ],
        "list_jobs_args": ["openclaw", "cron", "list"],
        "recent_runs_args": ["openclaw", "cron", "runs", "--id", "<job-id>", "--limit", "20"],
        "remove_job_args": ["openclaw", "cron", "remove", "<job-id>"],
        "heartbeat_fallback": {
            "file": "HEARTBEAT.md",
            "task_name": name,
            "note": "Use only when the OpenClaw heartbeat cadence can satisfy the requested interval.",
            "message": prompt,
        },
    }


def _build_status_reporting_prompt(raw_task: dict[str, Any], *, runtime_label: str) -> str:
    task = normalize_task(raw_task)
    skill_root = Path(__file__).resolve().parents[1]
    task_id = task["task_id"]
    language = _normalize_language(raw_task.get("reporting_language"))
    environment_prefix = _environment_prefix_for_trading_mode(task["trading_mode"], language=language)
    return (
        f"Report WEEX monitor status for the current {runtime_label} in {'English' if language == 'en' else 'Chinese'}.\n"
        f"Task id: {task_id}\n"
        f"Start the status report with this exact first line: {environment_prefix}\n"
        f"Internal trading_mode: {task['trading_mode']}\n"
        f"Skill directory: {skill_root}\n"
        "Read-only commands to run from the skill directory:\n"
        f"- python3 scripts/weex_monitor_cli.py list\n"
        f"- python3 scripts/weex_monitor_cli.py events --task-id {task_id}\n"
        "Find the task by task_id. Summarize task status, symbol, position side, condition, "
        "latest evaluated current_value, threshold, trigger state, and reason. If the latest "
        "events include exchange_response, live_order_result, close_order, or error details, "
        "include only sanitized summaries such as order id, client order id, status, reason, "
        "or a known error code; do not quote raw exchange responses or errors, full close order JSON, "
        "account snapshots, or position details. If a close was dispatched without a verified outcome, report "
        "that submission is uncertain and requires review; say it was not sent only when there is a "
        "confirmed not_sent outcome or the monitor never dispatched the close. "
        "Do not output HTML entities or entity spellings for less-than, "
        "greater-than, or ampersand characters; render "
        "comparison operators as readable words in the response language, for example less than "
        "or 小于 for '<', greater than or 大于 for '>', greater than or equal to for '>=', and "
        "less than or equal to for '<='. Do not submit, amend, or cancel WEEX orders. If task status is not "
        "active or executing, report the final state and stop or pause this status reporting job "
        "when the runtime automation tool allows it."
    )


def build_live_delegate_plan(
    raw_task: dict[str, Any],
    evaluation_result: dict[str, Any],
    *,
    purpose: str,
) -> dict[str, Any]:
    task = normalize_task(raw_task)
    if not isinstance(evaluation_result, dict):
        raise MonitorInputError("evaluation_result must be a JSON object")
    if not evaluation_result.get("triggered"):
        raise MonitorInputError("live delegate plan requires a triggered evaluation result")
    close_order = evaluation_result.get("close_order")
    if not isinstance(close_order, dict):
        raise MonitorInputError("triggered evaluation result is missing close_order")

    is_live_mode = task["trading_mode"] == "live"
    return {
        "delegate_skill": "weex-trader-skill",
        "requires_trading_mode_authorization": True,
        "requires_real_trading_authorization": is_live_mode,
        "requires_demo_trading_authorization": not is_live_mode,
        "mutating_request_submitted": False,
        "task_id": task["task_id"],
        "profile": task["profile"],
        "market": task["market"],
        "trading_mode": task["trading_mode"],
        "environment": task["environment"],
        "idempotency_key": build_idempotency_key(task, purpose),
        "close_order": close_order,
        "trigger_snapshot": evaluation_result.get("trigger_snapshot", {}),
        "instruction": (
            "Submit only through weex-trader-skill with "
            f"--trading-mode {task['trading_mode']} and {_confirm_flag_for_trading_mode(task['trading_mode'])} "
            "after the user authorizes the matching trading mode and order execution."
        ),
    }


def _load_confirmed_active_task(
    raw_task: dict[str, Any],
    *,
    expected_task_type: str,
) -> tuple[dict[str, Any], int | None]:
    requested = normalize_task(raw_task)
    if requested["task_type"] != expected_task_type:
        raise MonitorInputError(f"confirmed live monitor requires {expected_task_type}")

    with _connect() as conn:
        row = conn.execute(
            """
            SELECT task_json
            FROM monitor_tasks
            WHERE task_id = ? AND status = 'active'
            """,
            (requested["task_id"],),
        ).fetchone()
        if row is None:
            raise MonitorInputError(
                "confirmed active monitor task was not found or is no longer active"
            )
        stored_task = _merge_normalized_task(json.loads(row["task_json"]), now_ms=_now_ms())
        if stored_task["task_type"] != expected_task_type:
            raise MonitorInputError(f"confirmed active monitor task is not {expected_task_type}")
        if _confirmation_fingerprint(stored_task) != _confirmation_fingerprint(requested):
            raise MonitorInputError("task details do not match the confirmed active monitor task")
        confirmed_at_ms = stored_task.get("confirmed_at_ms")
        confirmation_row = conn.execute(
            """
            SELECT task_json, used_at_ms
            FROM monitor_confirmations
            WHERE task_id = ? AND task_hash = ? AND used_at_ms IS NOT NULL
              AND (? IS NULL OR used_at_ms = ?)
            ORDER BY used_at_ms DESC, created_at_ms DESC
            LIMIT 1
            """,
            (stored_task["task_id"], _confirmation_fingerprint(stored_task), confirmed_at_ms, confirmed_at_ms),
        ).fetchone()
        if confirmation_row is None:
            raise MonitorInputError(
                "confirmed active monitor task was not found or is no longer active"
            )
        rendered_task = json.loads(confirmation_row["task_json"])
        _require_confirmed_position_binding(stored_task, rendered_task)
        expires_at_ms = None
        if _confirmed_live_account_binding(stored_task) is not None:
            duration = _normalize_duration_seconds(rendered_task.get("live_run_duration_seconds"))
            expires_at_ms = confirmation_row["used_at_ms"] + math.ceil(Decimal(str(duration)) * 1000)
    return stored_task, expires_at_ms


def run_live_once(
    *,
    confirm_live: bool,
    confirm_demo: bool = False,
    task_id: str | None = None,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    if not confirm_live and not confirm_demo:
        raise MonitorInputError("run-live-once requires --confirm-live or --confirm-demo")
    if confirm_live and confirm_demo:
        raise MonitorInputError("run-live-once accepts only one matching confirmation flag")
    evaluated_at_ms = now_ms if now_ms is not None else _now_ms()
    started_monotonic = time.monotonic()

    def current_ms() -> int:
        return evaluated_at_ms + int((time.monotonic() - started_monotonic) * 1000)

    outputs: list[dict[str, Any]] = []
    claimed_position_buckets: set[tuple[str, str, str, str, str]] = set()

    selected = [
        task for task in load_tasks()
        if task.get("status") == "active"
        and (task_id is None or task.get("task_id") == task_id)
        and task.get("task_type") in PNL_MONITOR_TASK_TYPES
    ]
    for task in selected:
        _validate_execution_authorization(
            normalize_task(task)["trading_mode"],
            confirm_live=confirm_live,
            confirm_demo=confirm_demo,
            command_name="run-live-once",
        )
    for task in selected:
        position_bucket = _position_execution_key(task)
        if position_bucket in claimed_position_buckets:
            current_task = _load_task_by_id(str(task["task_id"])) or task
            failure = current_task.get("last_failure")
            reason = "position_execution_already_claimed"
            detail = None
            if isinstance(failure, dict):
                reason = str(failure.get("reason") or reason)
                detail = failure.get("detail")
            outputs.append(
                _live_not_executed_output(
                    current_task,
                    reason,
                    status=str(current_task.get("status") or "review_required"),
                    detail=str(detail) if detail is not None else None,
                )
            )
            continue
        try:
            task, expires_at_ms = _load_confirmed_active_task(task, expected_task_type=task["task_type"])
        except MonitorInputError as exc:
            outputs.append(
                _mark_task_review_required(
                    task,
                    reason="missing_monitor_confirmation",
                    detail=str(exc),
                    event_type="live_order_failed",
                    now_ms=evaluated_at_ms,
                    only_if_active=True,
                )
            )
            continue

        if expired_output := _stop_expired_live_task(task, expires_at_ms, now_ms=current_ms()):
            outputs.append(expired_output)
            continue

        account_binding = _confirmed_live_account_binding(task)
        if account_binding is None or expires_at_ms is None:
            outputs.append(_mark_task_review_required(
                task, reason="monitor_account_confirmation_required",
                detail="Confirm a new live monitor for this account.",
                event_type="live_order_failed", now_ms=evaluated_at_ms, only_if_active=True,
            ))
            continue
        profile_reference, account_digest = account_binding
        try:
            first_payload = _collect_live_account_payload(task)
        except _MonitorAccountBindingError as exc:
            outputs.append(_mark_task_review_required(
                task, reason="monitor_account_binding_changed", detail=str(exc),
                event_type="live_order_failed", now_ms=evaluated_at_ms, only_if_active=True,
            ))
            continue
        if expired_output := _stop_expired_live_task(task, expires_at_ms, now_ms=current_ms()):
            outputs.append(expired_output)
            continue
        first_blocker = _live_payload_blocker(first_payload)
        if first_blocker is not None:
            output = _live_not_executed_output(task, first_blocker)
            _append_live_event(task["task_id"], "live_evaluated", output, evaluated_at_ms)
            outputs.append(output)
            continue

        first_result = _evaluate_live_monitor_task(task, first_payload)
        if not first_result.get("triggered") and first_result.get("reason") != SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
            output = {
                "task_id": task["task_id"],
                "status": "active",
                "result": first_result,
                "thread_report": render_live_thread_report(task, first_result, None),
            }
            _append_live_event(task["task_id"], "live_evaluated", output, evaluated_at_ms)
            outputs.append(output)
            continue

        recheck_result = first_result
        if first_result.get("triggered"):
            try:
                recheck_payload = _collect_live_account_payload(task)
            except _MonitorAccountBindingError as exc:
                outputs.append(_mark_task_review_required(
                    task, reason="monitor_account_binding_changed", detail=str(exc),
                    event_type="live_order_failed", now_ms=evaluated_at_ms, only_if_active=True,
                ))
                continue
            if expired_output := _stop_expired_live_task(task, expires_at_ms, now_ms=current_ms()):
                outputs.append(expired_output)
                continue
            recheck_blocker = _live_payload_blocker(recheck_payload)
            if recheck_blocker is not None:
                output = _live_not_executed_output(task, f"revalidation_{recheck_blocker}")
                _append_live_event(task["task_id"], "live_revalidation_failed", output, evaluated_at_ms)
                outputs.append(output)
                continue
            recheck_result = _evaluate_live_monitor_task(task, recheck_payload)
        if recheck_result.get("reason") == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
            outputs.append(_mark_task_review_required(
                task,
                reason=SEPARATED_FIXED_QUANTITY_UNSUPPORTED,
                detail=SEPARATED_FIXED_QUANTITY_DETAIL,
                event_type="live_order_failed",
                now_ms=evaluated_at_ms,
                only_if_active=True,
            ))
            continue
        if not recheck_result.get("triggered"):
            output = {
                "task_id": task["task_id"],
                "status": "active",
                "result": recheck_result,
                "thread_report": render_live_thread_report(task, recheck_result, None),
            }
            _append_live_event(task["task_id"], "live_revalidation_failed", output, evaluated_at_ms)
            outputs.append(output)
            continue

        close_order = dict(recheck_result["close_order"])
        if close_order.get("position_id") in (None, ""):
            close_order["new_client_order_id"] = _live_client_order_id(task["task_id"])
        if not claim_task_for_execution(task, current_ms=current_ms, expires_at_ms=expires_at_ms):
            current = _load_task_by_id(task["task_id"]) or task
            output = _live_not_executed_output(
                current, current.get("cancel_reason") or "execution_already_claimed", status=current["status"],
            )
            _append_live_event(task["task_id"], "live_execution_skipped", output, current_ms())
            outputs.append(output)
            continue
        claimed_position_buckets.add(position_bucket)
        try:
            preview = _run_json_command(
                _trader_script_command(
                    "weex_trade_guard.py",
                    "preview-order",
                    "--profile",
                    profile_reference,
                    "--account-binding",
                    account_digest,
                    "--monitor-deadline-ms",
                    str(expires_at_ms),
                    "--market",
                    task["market"],
                    "--trading-mode",
                    task["trading_mode"],
                    "--order-json",
                    json.dumps(close_order, ensure_ascii=False, separators=(",", ":")),
                    "--ttl-seconds",
                    "300",
                    "--pretty",
                )
            )
            intent_id = _required_delegate_field(preview, "intent_id")
            risk_signature = _required_delegate_field(preview, "risk_signature")
        except _MonitorPreviewIntentConflict:
            outputs.append(_release_live_preview_conflict(
                task, current_ms=current_ms, expires_at_ms=expires_at_ms,
            ))
            continue
        except MonitorInputError as exc:
            outputs.append(
                _mark_task_review_required(
                    task,
                    reason="live_order_preview_failed",
                    detail=str(exc),
                    event_type="live_order_failed",
                    now_ms=evaluated_at_ms,
                    extra={"result": recheck_result, "close_order": close_order},
                    claim_position_peers=True,
                )
            )
            continue
        dispatch_task = _start_live_dispatch(task["task_id"], current_ms=current_ms, expires_at_ms=expires_at_ms)
        if dispatch_task is None:
            current = _load_task_by_id(task["task_id"])
            output = _live_not_executed_output(
                current or task, (current or {}).get("cancel_reason") or "monitor_no_longer_active",
                status=current["status"] if current is not None else "skipped",
            )
            try:
                _run_json_command(_trader_script_command(
                    "weex_trade_guard.py", "discard-preview", "--intent-id", intent_id,
                    "--risk-signature", risk_signature, "--pretty",
                ))
            except MonitorInputError as exc:
                output["preview_discard_error"] = str(exc)
                output["intent_id"] = intent_id
            _append_live_event(task["task_id"], "live_execution_skipped", output, current_ms())
            outputs.append(output)
            continue
        task = dispatch_task
        try:
            raw_exchange_response = _run_json_command(
                _trader_script_command(
                    "weex_trade_guard.py",
                    "confirm-order",
                    "--intent-id",
                    intent_id,
                    "--risk-signature",
                    risk_signature,
                    "--trading-mode",
                    task["trading_mode"],
                    _confirm_flag_for_trading_mode(task["trading_mode"]),
                    "--pretty",
                )
            )
        except (MonitorInputError, OSError, UnicodeError, subprocess.SubprocessError):
            raw_exchange_response = None

        exchange_response = _confirmed_close_receipt(
            raw_exchange_response,
            position_id=_position_identity(close_order, "position_id"),
            client_order_id=_position_identity(close_order, "new_client_order_id"),
        )
        if exchange_response is None:
            submission_outcome, evidence = _close_submission_failure(raw_exchange_response)
            extra = {"preview": {"intent_id": intent_id}, "result": recheck_result, "close_order": close_order}
            if evidence:
                extra["confirm_response"] = evidence
            outputs.append(
                _mark_task_review_required(
                    task,
                    reason="live_order_confirm_failed",
                    detail=(
                        "Trader confirmed that no close order was sent."
                        if submission_outcome == "not_sent" else "Trader did not confirm the close order outcome."
                    ),
                    event_type="live_order_failed",
                    now_ms=current_ms(),
                    extra=extra,
                    submission_outcome=submission_outcome,
                )
            )
            continue
        output = {
            "task_id": task["task_id"],
            "status": "completed",
            "result": recheck_result,
            "close_order": close_order,
            "exchange_response": exchange_response,
            "mutating_request_submitted": True,
            "thread_report": render_live_thread_report(task, recheck_result, exchange_response),
        }
        updated_task = dict(task)
        updated_task["status"] = "completed"
        updated_task["triggered_at_ms"] = evaluated_at_ms
        completed_at_ms = current_ms()
        updated_task["completed_at_ms"] = completed_at_ms
        updated_task["trigger_snapshot"] = recheck_result.get("trigger_snapshot", {})
        updated_task["close_order"] = close_order
        updated_task["exchange_response"] = exchange_response
        with _connect() as conn:
            _append_event(conn, task["task_id"], "live_evaluated", {"result": first_result}, created_at_ms=evaluated_at_ms)
            _append_event(conn, task["task_id"], "live_triggered", {"result": recheck_result}, created_at_ms=evaluated_at_ms)
            _append_event(conn, task["task_id"], "live_order_previewed", {"preview": preview, "close_order": close_order}, created_at_ms=evaluated_at_ms)
            if not _update_task_status(conn, updated_task, expected_status="executing", now_ms=completed_at_ms):
                row = conn.execute("SELECT status FROM monitor_tasks WHERE task_id = ?", (task["task_id"],)).fetchone()
                output["status"] = row["status"] if row is not None else "skipped"
            _append_event(conn, task["task_id"], "live_order_submitted", output, created_at_ms=completed_at_ms)
        outputs.append(output)
    return outputs


def _required_delegate_field(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is None or str(value).strip() == "":
        raise MonitorInputError(f"delegated preview response missing {key}")
    return str(value).strip()


def _update_task_status(
    conn: sqlite3.Connection, task: dict[str, Any], *, expected_status: str, now_ms: int,
) -> bool:
    return conn.execute(
        """
        UPDATE monitor_tasks SET status = ?, updated_at_ms = ?, task_json = ?
        WHERE task_id = ? AND status = ?
        """,
        (
            task["status"], now_ms, json.dumps(task, ensure_ascii=False, sort_keys=True),
            task["task_id"], expected_status,
        ),
    ).rowcount == 1


def _expire_live_task(conn: sqlite3.Connection, task: dict[str, Any], *, now_ms: int) -> dict[str, Any] | None:
    expired = {**task, "status": "cancelled", "cancelled_at_ms": now_ms, "cancel_reason": "monitor_duration_expired"}
    if not _update_task_status(conn, expired, expected_status=task["status"], now_ms=now_ms):
        return None
    _append_event(conn, task["task_id"], "task_cancelled", {"status": "cancelled", "task": expired}, created_at_ms=now_ms)
    return expired


def _stop_expired_live_task(
    task: dict[str, Any], expires_at_ms: int | None, *, now_ms: int,
) -> dict[str, Any] | None:
    if expires_at_ms is None or now_ms < expires_at_ms:
        return None
    with _connect() as conn:
        expired = _expire_live_task(conn, task, now_ms=now_ms)
    current = expired or _load_task_by_id(task["task_id"]) or task
    reason = "monitor_duration_expired"
    if current["status"] == "cancelled":
        reason = current.get("cancel_reason") or "monitor_no_longer_active"
    return _live_not_executed_output(current, reason, status=current["status"])


def _start_live_dispatch(
    task_id: str, *, current_ms: Callable[[], int], expires_at_ms: int | None,
) -> dict[str, Any] | None:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT task_json FROM monitor_tasks WHERE task_id = ? AND status = 'executing'", (task_id,),
        ).fetchone()
        if row is None:
            return None
        task = json.loads(row["task_json"])
        if task.get("dispatch_started_at_ms") is not None:
            return None
        now_ms = current_ms()
        if expires_at_ms is not None and now_ms >= expires_at_ms:
            _expire_live_task(conn, task, now_ms=now_ms)
            return None
        task["dispatch_started_at_ms"] = now_ms
        if _update_task_status(conn, task, expected_status="executing", now_ms=now_ms):
            _mark_position_peers_review_required(conn, task, now_ms=now_ms)
            return task
        return None


def _release_live_preview_conflict(
    task: dict[str, Any], *, current_ms: Callable[[], int], expires_at_ms: int,
) -> dict[str, Any]:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT task_json FROM monitor_tasks WHERE task_id = ?", (task["task_id"],),
        ).fetchone()
        now_ms = current_ms()
        status = "skipped"
        reason = "monitor_no_longer_active"
        if row is not None:
            task = json.loads(row["task_json"])
            status = task["status"]
            reason = task.get("cancel_reason") or reason
            if status == "executing" and task.get("dispatch_started_at_ms") is None:
                if now_ms >= expires_at_ms:
                    if expired := _expire_live_task(conn, task, now_ms=now_ms):
                        status = expired["status"]
                        reason = expired["cancel_reason"]
                else:
                    released = {**task, "status": "active"}
                    released.pop("executing_at_ms", None)
                    if _update_task_status(conn, released, expected_status="executing", now_ms=now_ms):
                        status = "active"
                        reason = _TRADER_INTENT_CONFLICT
        output = _live_not_executed_output(task, reason, status=status)
        output["result"]["delegate_error_code"] = _TRADER_INTENT_CONFLICT
        _append_event(conn, task["task_id"], "live_execution_skipped", output, created_at_ms=now_ms)
        return output


def claim_task_for_execution(
    raw_task: dict[str, Any], *, now_ms: int | None = None,
    current_ms: Callable[[], int] | None = None, expires_at_ms: int | None = None,
) -> bool:
    claimed_at_ms = now_ms if now_ms is not None else _now_ms()
    task = _merge_normalized_task(raw_task, now_ms=claimed_at_ms)
    executing_task = dict(task)
    executing_task["status"] = "executing"
    executing_task["executing_at_ms"] = claimed_at_ms
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if current_ms is not None and expires_at_ms is not None:
            claimed_at_ms = current_ms()
            if claimed_at_ms >= expires_at_ms:
                _expire_live_task(conn, task, now_ms=claimed_at_ms)
                return False
            executing_task["executing_at_ms"] = claimed_at_ms
        # A pending preview reserves the bucket without disabling peers before a send is possible.
        if _position_execution_peers(conn, task, status="executing"):
            return False
        if not _update_task_status(conn, executing_task, expected_status="active", now_ms=claimed_at_ms):
            return False
        _append_event(
            conn,
            task["task_id"],
            "live_execution_claimed",
            {"status": "executing", "task": executing_task},
            created_at_ms=claimed_at_ms,
        )
    return True


def _position_execution_peers(
    conn: sqlite3.Connection, task: dict[str, Any], *, status: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT task_json
        FROM monitor_tasks
        WHERE task_id <> ?
          AND status = ?
          AND task_type IN (?, ?)
          AND symbol = ?
          AND position_side = ?
        ORDER BY created_at_ms, task_id
        """,
        (
            task["task_id"], status, POSITION_PNL_MONITOR, ORDER_BASELINE_PNL_MONITOR,
            task["symbol"], task["position_side"],
        ),
    ).fetchall()
    key = _position_execution_key(task)
    peers = [json.loads(row["task_json"]) for row in rows]
    return [peer for peer in peers if _position_execution_key(peer) == key]


def _mark_position_peers_review_required(
    conn: sqlite3.Connection, task: dict[str, Any], *, now_ms: int,
) -> None:
    for peer in _position_execution_peers(conn, task, status="active"):
        peer["status"] = "review_required"
        peer["review_required_at_ms"] = now_ms
        reason = "position_execution_already_claimed"
        detail = (
            "another active monitor for this account, symbol, and position side "
            f"was claimed by {task['task_id']}"
        )
        peer["last_failure"] = {"reason": reason, "detail": detail}
        if _update_task_status(conn, peer, expected_status="active", now_ms=now_ms):
            output = _live_not_executed_output(peer, reason, status="review_required", detail=detail)
            _append_event(conn, peer["task_id"], "live_execution_skipped", output, created_at_ms=now_ms)


def _mark_task_review_required(
    raw_task: dict[str, Any],
    *,
    reason: str,
    detail: str,
    event_type: str,
    now_ms: int,
    extra: dict[str, Any] | None = None,
    only_if_active: bool = False,
    claim_position_peers: bool = False,
    submission_outcome: str | None = None,
) -> dict[str, Any]:
    task = _merge_normalized_task(raw_task, now_ms=now_ms)
    task["status"] = "review_required"
    task["review_required_at_ms"] = now_ms
    task["last_failure"] = {
        "reason": reason,
        "detail": detail,
    }
    result = {
        "triggered": False,
        "reason": reason,
        "detail": detail,
        "execution_delegate": "weex-trader-skill",
    }
    if submission_outcome is not None:
        result["submission_outcome"] = submission_outcome
        task["last_failure"]["submission_outcome"] = submission_outcome
    output: dict[str, Any] = {
        "task_id": task["task_id"],
        "status": "review_required",
        "result": result,
        "thread_report": render_live_thread_report(task, result, None),
    }
    if extra:
        output["delegate_context"] = extra
        task["last_failure"]["extra"] = extra
    with _connect() as conn:
        expected_status = "active" if only_if_active else "executing"
        if _update_task_status(conn, task, expected_status=expected_status, now_ms=now_ms):
            if claim_position_peers:
                _mark_position_peers_review_required(conn, task, now_ms=now_ms)
        else:
            row = conn.execute(
                "SELECT status, task_json FROM monitor_tasks WHERE task_id = ?", (task["task_id"],),
            ).fetchone()
            if only_if_active:
                return _live_not_executed_output(
                    json.loads(row["task_json"]) if row is not None else task,
                    "monitor_no_longer_active", status=row["status"] if row is not None else "skipped",
                )
            output["status"] = row["status"] if row is not None else "skipped"
        _append_event(conn, task["task_id"], event_type, output, created_at_ms=now_ms)
    return output


def _merge_normalized_task(raw_task: dict[str, Any], *, now_ms: int) -> dict[str, Any]:
    created_at_ms = raw_task.get("created_at_ms", now_ms)
    try:
        created_at_int = int(created_at_ms)
    except (TypeError, ValueError):
        created_at_int = now_ms
    normalized = normalize_task(raw_task, now_ms=created_at_int)
    task = dict(raw_task)
    task.update(normalized)
    return task


def _minimum_active_pnl_frequency_seconds(*, task_id: str | None = None) -> int:
    frequencies = [
        int(task.get("frequency_seconds", DEFAULT_FREQUENCY_SECONDS))
        for task in load_tasks()
        if task.get("status") == "active"
        and task.get("task_type") in PNL_MONITOR_TASK_TYPES
        and (task_id is None or task.get("task_id") == task_id)
    ]
    return min(frequencies) if frequencies else DEFAULT_FREQUENCY_SECONDS


def _has_active_pnl_tasks(*, task_id: str | None = None) -> bool:
    return any(
        task.get("status") == "active"
        and task.get("task_type") in PNL_MONITOR_TASK_TYPES
        and (task_id is None or task.get("task_id") == task_id)
        for task in load_tasks()
    )


def _collect_live_account_payload(task: dict[str, Any]) -> dict[str, Any]:
    expected = _confirmed_live_account_binding(task)
    profile_reference = expected[0] if expected is not None else str(task["profile"])
    binding_args = ("--account-binding", expected[1]) if expected is not None else ("--bind-account",)
    payload = _run_json_command(
        _trader_script_command(
            "weex_trade_data_aggregator.py",
            "collect-account-risk",
            "--profile",
            profile_reference,
            *binding_args,
            "--market",
            str(task["market"]),
            "--trading-mode",
            str(task["trading_mode"]),
            "--symbol",
            str(task["symbol"]),
            "--pretty",
        )
    )
    if not isinstance(payload, dict):
        raise MonitorInputError("account-risk payload must be a JSON object")
    if expected is not None and _monitor_account_binding(payload) != expected:
        raise _MonitorAccountBindingError("The monitor account changed or could not be verified. Confirm a new live monitor.")
    return payload


def _positions_from_account_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    positions = payload.get("positions")
    if not isinstance(positions, list):
        raise MonitorInputError("account-risk payload positions must be a JSON array")
    return [item for item in positions if isinstance(item, dict)]


def _monitor_account_binding(payload: dict[str, Any]) -> tuple[str, str] | None:
    profile = payload.get("profile_reference")
    binding = payload.get("account_binding")
    if (
        isinstance(profile, str) and profile
        and isinstance(binding, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", binding) is not None
    ):
        return profile, binding
    return None


def _confirmed_live_account_binding(task: dict[str, Any]) -> tuple[str, str] | None:
    snapshot = task.get("live_position_confirmation")
    return _monitor_account_binding(snapshot) if isinstance(snapshot, dict) else None


def _confirmed_live_position_id(task: dict[str, Any]) -> str | None:
    snapshot = task.get("live_position_confirmation")
    return _position_identity(snapshot, "position_id") if isinstance(snapshot, dict) else None


def _confirmed_live_position_scope(task: dict[str, Any]) -> str | None:
    snapshot = task.get("live_position_confirmation")
    if isinstance(snapshot, dict):
        if _is_separated_position(snapshot):
            return "position"
        if "position_mode" in snapshot:
            return "direction"
    return None


def _require_confirmed_position_binding(task: dict[str, Any], rendered_task: dict[str, Any]) -> None:
    if _confirmed_live_position_id(task) != _confirmed_live_position_id(rendered_task):
        raise MonitorInputError("task does not match the confirmed position ID")
    if _confirmed_live_position_scope(task) != _confirmed_live_position_scope(rendered_task):
        raise MonitorInputError("task does not match the confirmed position scope")
    if _confirmed_live_account_binding(task) != _confirmed_live_account_binding(rendered_task):
        raise _MonitorAccountBindingError("task does not match the confirmed monitor account binding")


def _evaluate_live_monitor_task(
    task: dict[str, Any], account_payload: dict[str, Any]
) -> dict[str, Any]:
    positions = _positions_from_account_payload(account_payload)
    expected_id = _confirmed_live_position_id(task)
    if expected_id is not None:
        if task["task_type"] == ORDER_BASELINE_PNL_MONITOR:
            target, binding_error = _resolve_order_baseline_position(task, positions)
            if binding_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
                return evaluate_monitor_task(task, positions, account_payload=account_payload)
        else:
            target = _find_position(task, positions)
        if target is not None and "quantity" in task["action"]:
            _, close_error = _exact_close_position_id(target, fixed_quantity=True)
            if close_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
                return evaluate_monitor_task(task, positions, account_payload=account_payload)
        if target is None or _position_identity(target, "position_id", "positionId", "id") != expected_id:
            return {
                "triggered": False,
                "reason": "confirmed_position_changed",
                "execution_delegate": "weex-trader-skill",
            }
    result = evaluate_monitor_task(task, positions, account_payload=account_payload)
    close_order = result.get("close_order", {})
    close_id = close_order.get("position_id")
    if close_id not in (None, expected_id):
        return {
            "triggered": False,
            "reason": "separated_position_confirmation_required",
            "execution_delegate": "weex-trader-skill",
        }
    confirmed_scope = _confirmed_live_position_scope(task)
    close_scope = "position" if close_id is not None else "direction"
    if result.get("triggered") and confirmed_scope is not None and confirmed_scope != close_scope:
        return {
            "triggered": False,
            "reason": "confirmed_position_scope_changed",
            "execution_delegate": "weex-trader-skill",
        }
    return result


def _collect_live_position_confirmation(
    task: dict[str, Any],
    *,
    snapshot_at_ms: int | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    payload = _collect_live_account_payload(task)
    blocker = _live_payload_blocker(payload)
    if blocker is not None:
        raise MonitorInputError(f"live position confirmation failed: {blocker}")
    positions = _positions_from_account_payload(payload)
    if task["task_type"] == ORDER_BASELINE_PNL_MONITOR:
        target, binding_error = _resolve_order_baseline_position(task, positions)
    else:
        target = _find_position(task, positions)
        binding_error = None if target is not None else "position_not_found"
    if binding_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
        raise MonitorInputError(SEPARATED_FIXED_QUANTITY_DETAIL)
    if binding_error is not None or target is None:
        raise MonitorInputError(
            f"live position confirmation failed: {binding_error or 'position_not_found'}"
        )
    _, close_error = _exact_close_position_id(target, fixed_quantity="quantity" in task["action"])
    if close_error == SEPARATED_FIXED_QUANTITY_UNSUPPORTED:
        raise MonitorInputError(SEPARATED_FIXED_QUANTITY_DETAIL)
    if close_error is not None:
        raise MonitorInputError(f"live position confirmation failed: {close_error}")
    fixed_quantity = task["action"].get("quantity")
    if fixed_quantity and not _has_sufficient_close_quantity(target, fixed_quantity):
        raise MonitorInputError("live position confirmation failed: insufficient_close_quantity")

    snapshot = _position_snapshot_for_task(
        task,
        target,
        account_payload=payload,
        snapshot_at_ms=snapshot_at_ms,
        language=language,
    )
    binding = _monitor_account_binding(payload)
    if binding is None:
        raise _MonitorAccountBindingError("A bound Trader account is required for live monitor confirmation.")
    snapshot.update(profile_reference=binding[0], account_binding=binding[1])
    return snapshot


def _position_snapshot_for_task(
    task: dict[str, Any],
    position: dict[str, Any],
    *,
    account_payload: dict[str, Any] | None = None,
    snapshot_at_ms: int | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    resolved_language = _normalize_language(language)
    quantity = _position_size(position)
    snapshot: dict[str, Any] = {
        "symbol": task["symbol"],
        "position_side": task["position_side"],
        "quantity": quantity,
        "position_id": _position_identity(position, "position_id", "positionId", "id"),
        "position_mode": _first_present(position, ("position_mode", "positionMode", "separatedMode")),
        "separated_open_order_id": _position_identity(
            position,
            "separated_open_order_id",
            "separatedOpenOrderId",
        ),
        "entry_price": _snapshot_value(_entry_price_for_position(position), language=resolved_language),
        "current_price": _snapshot_value(_current_price_for_position(position, account_payload), language=resolved_language),
        "leverage": _snapshot_value(_first_present(position, ("leverage",)), language=resolved_language),
        "margin_type": _snapshot_value(_first_present(position, ("margin_type", "marginType")), language=resolved_language),
        "available_quantity": _snapshot_value(
            _first_present(position, _AVAILABLE_QUANTITY_KEYS),
            language=resolved_language,
        ),
        "liquidation_price": _snapshot_value(
            _first_present(
                position,
                (
                    "liquidation_price",
                    "liquidatePrice",
                    "liquidationPrice",
                    "liq_price",
                    "liqPrice",
                ),
            ),
            language=resolved_language,
        ),
        "position_updated_time": _snapshot_value(
            _first_present(position, ("updated_time", "updatedTime", "updateTime", "updated_at_ms")),
            language=resolved_language,
        ),
        "account_available_balance": _snapshot_value(_account_available_balance(account_payload), language=resolved_language),
        "confirmation_snapshot_time": _snapshot_time_label(snapshot_at_ms, language=resolved_language),
    }
    pnl_value = _first_present(position, ("unrealizePnl", "unrealizedPnl", "unrealized_pnl"))
    if _finite_snapshot_decimal(pnl_value, "unrealized_pnl") is not None:
        snapshot["unrealized_pnl"] = str(pnl_value).strip()
    condition_snapshot = _condition_snapshot_for_task(
        task,
        position,
        account_payload=account_payload,
        language=resolved_language,
    )
    if condition_snapshot is not None:
        snapshot["condition_snapshot"] = condition_snapshot
    return snapshot


def _condition_snapshot_for_task(
    task: dict[str, Any],
    position: dict[str, Any],
    *,
    account_payload: dict[str, Any] | None = None,
    language: str | None = None,
) -> dict[str, str] | None:
    resolved_language = _normalize_language(language)
    metric = task["condition"]["metric"]
    current_value: Any | None = None
    if metric == "unrealized_pnl":
        current_value = _first_present(
            position,
            ("unrealizePnl", "unrealizedPnl", "unrealized_pnl"),
        )
        if _finite_snapshot_decimal(current_value, "unrealized_pnl") is None:
            return None
    elif metric == "baseline_unrealized_pnl":
        current_price_raw = _current_price_for_position(position, account_payload)
        if current_price_raw is None:
            current_value = None
        else:
            baseline = task["baseline"]
            current_value = str(
                _baseline_unrealized_pnl(
                    position_side=task["position_side"],
                    entry_price=Decimal(baseline["entry_price"]),
                    current_price=_decimal_from_any(current_price_raw, "current_price"),
                    quantity=Decimal(baseline["quantity"]),
                )
            )
    if current_value is None or str(current_value).strip() == "":
        return None
    return {
        "metric": metric,
        "label": _metric_label(metric, language=resolved_language),
        "current_value": str(current_value).strip(),
    }


def _entry_price_for_position(position: dict[str, Any]) -> Any:
    direct_value = _first_present(
        position,
        (
            "entry_price",
            "entryPrice",
            "avg_entry_price",
            "avgEntryPrice",
            "avgOpenPrice",
            "averageOpenPrice",
            "open_price",
            "openPrice",
        ),
    )
    if direct_value is not None:
        return direct_value if _finite_snapshot_decimal(direct_value, "entry_price") is not None else None

    open_value = _first_present(position, ("open_value", "openValue"))
    quantity_value = _first_present(position, ("size", "quantity", "qty"))
    opening_notional = _finite_snapshot_decimal(open_value, "position.open_value")
    quantity = _finite_snapshot_decimal(quantity_value, "position.quantity")
    if opening_notional is None or quantity is None or quantity <= 0:
        return None
    return str(opening_notional / quantity)


def _current_price_for_position(
    position: dict[str, Any],
    account_payload: dict[str, Any] | None,
) -> Any:
    position_value = _first_present(position, _POSITION_PRICE_KEYS)
    if position_value is not None:
        return position_value if _finite_snapshot_decimal(position_value, "current_price") is not None else None
    if _has_invalid_member_value(position, _POSITION_PRICE_KEYS, "current_price"):
        return None
    if not isinstance(account_payload, dict):
        return None
    market_snapshot = account_payload.get("market_snapshot")
    if not isinstance(market_snapshot, dict):
        return None
    market_price = _first_present(market_snapshot, ("current_price", "currentPrice", "markPrice", "lastPrice", "price"))
    return market_price if _finite_snapshot_decimal(market_price, "current_price") is not None else None


def _account_available_balance(account_payload: dict[str, Any] | None) -> Any:
    if not isinstance(account_payload, dict):
        return None
    account_snapshot = account_payload.get("account_snapshot")
    if not isinstance(account_snapshot, dict):
        return None
    return _first_present(account_snapshot, ("available_balance", "availableBalance"))


def _missing_value_label(language: str = "zh") -> str:
    return "not returned" if _normalize_language(language) == "en" else "未返回"


def _snapshot_value(value: Any, *, language: str = "zh") -> str:
    if isinstance(value, float):
        text = format(value, ".15g")
    else:
        text = "" if value is None else str(value).strip()
    if text in {"", "未返回", "not returned"}:
        return _missing_value_label(language)
    return text


def _snapshot_time_label(snapshot_at_ms: int | None, *, language: str = "zh") -> str:
    if snapshot_at_ms is None:
        return _missing_value_label(language)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snapshot_at_ms / 1000))


def _live_payload_blocker(payload: dict[str, Any]) -> str | None:
    degraded_reasons = payload.get("degraded_reasons")
    reason_set = (
        {str(reason) for reason in degraded_reasons if reason not in (None, "")}
        if isinstance(degraded_reasons, list)
        else set()
    )
    environment = payload.get("environment")
    if not isinstance(environment, dict):
        environment = {}
    mode = _normalize_trading_mode(payload.get("trading_mode") or environment.get("trading_mode"))
    if mode == "demo" and reason_set and reason_set.issubset(DEMO_EXECUTION_ALLOWED_DEGRADED_REASONS):
        return None
    if payload.get("partial"):
        return "live_data_partial"
    if reason_set:
        return "live_data_degraded"
    return None


def _live_not_executed_output(
    task: dict[str, Any],
    reason: str,
    *,
    status: str = "active",
    detail: str | None = None,
) -> dict[str, Any]:
    result = {
        "triggered": False,
        "reason": reason,
        "execution_delegate": "weex-trader-skill",
    }
    if detail:
        result["detail"] = detail
    if task.get("dispatch_started_at_ms") is not None:
        result["submission_outcome"] = "unknown"
    return {
        "task_id": task["task_id"],
        "status": status,
        "result": result,
        "thread_report": render_live_thread_report(task, result, None),
    }


def _append_live_event(task_id: str, event_type: str, output: dict[str, Any], created_at_ms: int) -> None:
    with _connect() as conn:
        _append_event(conn, task_id, event_type, output, created_at_ms=created_at_ms)


def _live_client_order_id(task_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_]{1,28}", task_id):
        return f"monitor_{task_id}"
    # Keep a separate namespace from existing readable IDs within WEEX's 36-character limit.
    return "monh_" + hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:31]


_CLOSE_RECEIPT_STATUS_FIELDS = ("status", "state", "orderStatus", "order_status")
_LIVE_ORDER_STATUS_LABELS = {
    "ACCEPTED": ("已受理", "Accepted"),
    "NEW": ("已创建", "New"),
    "FILLED": ("已成交", "Filled"),
    "PARTIALLY_FILLED": ("部分成交", "Partially filled"),
    "CANCELED": ("已取消", "Canceled"),
    "CANCELLED": ("已取消", "Canceled"),
    "EXPIRED": ("已过期", "Expired"),
}
_LIVE_OPERATOR_LABELS = {
    ">": ("大于", "is greater than"),
    ">=": ("大于或等于", "is greater than or equal to"),
    "<": ("小于", "is less than"),
    "<=": ("小于或等于", "is less than or equal to"),
}
_LIVE_CHECK_REASON_LABELS = {
    "condition_not_matched": ("未达到触发条件", "Trigger condition not met"),
    "position_not_found": ("未找到目标仓位", "Target position not found"),
    "pnl_not_found": ("未返回未实现盈亏", "Unrealized PnL was unavailable"),
    "price_not_found": ("未返回当前价格", "Current price was unavailable"),
    "insufficient_close_quantity": ("可平数量不足", "Insufficient closable quantity"),
    "missing_monitor_confirmation": ("未找到有效的监控确认", "A valid monitor confirmation was not found"),
    "monitor_account_confirmation_required": ("请为该账户重新确认监控", "Confirm a new monitor for this account"),
    "monitor_account_binding_changed": ("已确认的交易账户发生变化", "The confirmed trading account changed"),
    "live_data_partial": ("交易账户数据不完整", "Trading account data was incomplete"),
    "live_data_degraded": ("交易账户数据不可用", "Trading account data was degraded"),
    "revalidation_live_data_partial": ("复核时交易账户数据不完整", "Trading account data was incomplete during recheck"),
    "revalidation_live_data_degraded": ("复核时交易账户数据不可用", "Trading account data was degraded during recheck"),
    "confirmed_position_changed": ("已确认的仓位发生变化", "The confirmed position changed"),
    "separated_position_confirmation_required": ("请按匹配的分仓 ID 重新确认监控", "Confirm a new monitor for the matching separated position ID"),
    "confirmed_position_scope_changed": ("仓位模式已变化，请重新确认监控", "The position mode changed; confirm a new monitor"),
    "separated_position_not_found": ("未找到匹配的分仓", "No matching separated position was found"),
    "separated_position_ambiguous": ("无法唯一匹配分仓", "The matching separated position was ambiguous"),
    "separated_position_id_missing": ("未返回分仓 ID", "The separated position ID was unavailable"),
    SEPARATED_FIXED_QUANTITY_UNSUPPORTED: ("分仓仅支持按仓位 ID 自动全平，请人工核对固定平仓数量", SEPARATED_FIXED_QUANTITY_DETAIL),
    "monitor_no_longer_active": ("监控已停止", "The monitor is no longer active"),
    "monitor_duration_expired": ("监控时限已到", "The monitor duration expired"),
    "monitor_iteration_budget_exhausted": ("已用完本次监控的检查次数", "The monitor reached its check limit"),
    "monitor_cancelled_by_user": ("用户已取消监控", "The user cancelled the monitor"),
    "execution_already_claimed": ("已有检查接手本次执行", "Another check already claimed execution"),
    "position_execution_already_claimed": ("已有其他监控接手此仓位的平仓", "Another monitor already claimed this position"),
    _TRADER_INTENT_CONFLICT: ("Trader 正在处理另一项订单预览", "Trader is holding another order preview"),
    "live_order_preview_failed": ("Trader 未能预览订单，请人工核对", "Trader could not preview the order; review required"),
}


def render_live_thread_report(
    task: dict[str, Any],
    result: dict[str, Any],
    exchange_response: dict[str, Any] | None,
) -> str:
    language = _normalize_language(task.get("reporting_language"))
    english = language == "en"
    locale = 1 if english else 0
    trading_mode = task.get("trading_mode") or DEFAULT_TRADING_MODE
    prefix = _environment_prefix_for_trading_mode(trading_mode, language=language)
    title = f"WEEX monitor {task['task_id']}" if english else f"WEEX 监控 {task['task_id']}"
    if result.get("triggered") and exchange_response is not None:
        snapshot = result["trigger_snapshot"]
        side = _position_side_label(snapshot["position_side"], language=language)
        label = "Demo" if trading_mode == "demo" else "Live"
        target = f"{snapshot['symbol']} {side}"
        submitted = f"{label} close order submitted for {target}." if english else f"已提交平仓订单：{target}。"
        operator = _LIVE_OPERATOR_LABELS[snapshot["operator"]][locale]
        comparison = f"{_trigger_snapshot_value(snapshot)} {operator} {snapshot['threshold']}"
        lines = [prefix, f"{title}: {submitted}", f"Trigger: {comparison}" if english else f"触发条件：{comparison}"]
        if order_id := exchange_response.get("order_id"):
            lines.append(f"Order ID: {order_id}" if english else f"订单号：{order_id}")
        if client_order_id := exchange_response.get("client_order_id"):
            lines.append(f"Client order ID: {client_order_id}" if english else f"客户订单号：{client_order_id}")
        if status := exchange_response.get("status"):
            if labels := _LIVE_ORDER_STATUS_LABELS.get(status.upper()):
                lines.append(f"Status: {labels[locale]}" if english else f"订单状态：{labels[locale]}")
        return "\n".join(lines)
    submission_outcome = result.get("submission_outcome")
    if submission_outcome == "not_sent":
        detail = (
            "Trader confirmed that no close order was submitted. Review required; no automatic retry."
            if english else "Trader 已确认未提交平仓订单。请人工核对；系统不会自动重试。"
        )
    elif submission_outcome == "unknown" or task.get("dispatch_started_at_ms") is not None:
        detail = (
            "Could not confirm whether the close order was submitted. Check Trader records and exchange orders; no automatic retry."
            if english else "无法确认平仓订单是否已提交。请核对 Trader 记录和交易所订单；系统不会自动重试。"
        )
    else:
        reason = _LIVE_CHECK_REASON_LABELS.get(result.get("reason"), ("检查未执行平仓", "The check did not execute a close"))[locale]
        detail = f"{reason.rstrip('.')}. No close order was submitted." if english else f"{reason}，未提交平仓订单。"
    return f"{prefix}\n{title}: {detail}"


def render_thread_report(output: dict[str, Any]) -> str:
    task_id = str(output.get("task_id", "unknown"))
    result = output.get("result", {})
    if not isinstance(result, dict):
        raise MonitorInputError("result output must be a JSON object")
    environment = output.get("environment")
    if not isinstance(environment, dict):
        environment = {}
    delegate_plan = output.get("live_delegate_plan")
    if not isinstance(delegate_plan, dict):
        delegate_plan = {}
    delegate_environment = delegate_plan.get("environment")
    if not isinstance(delegate_environment, dict):
        delegate_environment = {}
    trading_mode = _normalize_trading_mode(
        output.get("trading_mode")
        or environment.get("trading_mode")
        or delegate_plan.get("trading_mode")
        or delegate_environment.get("trading_mode")
    )
    prefix = _environment_prefix_for_trading_mode(trading_mode)
    if trading_mode == "demo":
        authorization_sentence = "Demo trading authorization is required before a demo order can be submitted. "
        no_order_sentence = "No order was submitted by weex-monitor-skill."
    else:
        authorization_sentence = "Real trading authorization is required before a real order can be submitted. "
        no_order_sentence = "No live order was submitted by weex-monitor-skill."
    if result.get("triggered"):
        snapshot = result.get("trigger_snapshot", {})
        close_order = result.get("close_order", {})
        return (
            f"{prefix}\n"
            f"WEEX monitor {task_id} dry-run triggered: "
            f"{snapshot.get('symbol')} {snapshot.get('position_side')} "
            f"{_trigger_snapshot_value(snapshot)} {snapshot.get('operator')} {snapshot.get('threshold')}. "
            f"Planned close order: {close_order}. "
            f"{authorization_sentence}"
            f"{no_order_sentence}"
        )
    return (
        f"{prefix}\n"
        f"WEEX monitor {task_id} dry-run not triggered: "
        f"{result.get('reason', 'unknown_reason')}. "
        f"{no_order_sentence}"
    )


def _trigger_snapshot_value(snapshot: dict[str, Any]) -> Any:
    return snapshot.get("baseline_unrealized_pnl", snapshot.get("unrealized_pnl"))


@contextmanager
def _connect() -> Any:
    home = monitor_home()
    _ensure_private_monitor_store(home, db_path())
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_private_monitor_store(home: Path, database: Path) -> None:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    home.chmod(0o700)
    fd = os.open(database, os.O_RDWR | os.O_CREAT, 0o600)
    os.close(fd)
    database.chmod(0o600)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS monitor_tasks (
            task_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            task_type TEXT NOT NULL,
            profile TEXT NOT NULL,
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            task_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS monitor_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS monitor_confirmations (
            confirmation_token TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            task_hash TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            used_at_ms INTEGER,
            task_json TEXT NOT NULL,
            confirmation_text TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_monitor_tasks_status ON monitor_tasks(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_monitor_events_task_id ON monitor_events(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_monitor_confirmations_task_id ON monitor_confirmations(task_id)")


def _upsert_task(conn: sqlite3.Connection, task: dict[str, Any], *, updated_at_ms: int) -> None:
    conn.execute(
        """
        INSERT INTO monitor_tasks (
            task_id, status, task_type, profile, symbol, position_side, created_at_ms, updated_at_ms, task_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            status = excluded.status,
            task_type = excluded.task_type,
            profile = excluded.profile,
            symbol = excluded.symbol,
            position_side = excluded.position_side,
            updated_at_ms = excluded.updated_at_ms,
            task_json = excluded.task_json
        """,
        (
            task["task_id"],
            task["status"],
            task["task_type"],
            task["profile"],
            task["symbol"],
            task["position_side"],
            int(task.get("created_at_ms", updated_at_ms)),
            updated_at_ms,
            json.dumps(task, ensure_ascii=False, sort_keys=True),
        ),
    )


def _ensure_can_write_draft_task(conn: sqlite3.Connection, task: dict[str, Any]) -> None:
    row = conn.execute(
        "SELECT status FROM monitor_tasks WHERE task_id = ?",
        (task["task_id"],),
    ).fetchone()
    if row is not None and row["status"] != "draft":
        raise MonitorInputError(
            f"task_id {task['task_id']} already exists as non-draft status {row['status']}"
        )


def _load_task_by_id(task_id: str) -> dict[str, Any] | None:
    if not db_path().exists():
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT task_json FROM monitor_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    if row is None:
        return None
    return json.loads(row["task_json"])


def _append_event(
    conn: sqlite3.Connection,
    task_id: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    created_at_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO monitor_events (task_id, event_type, created_at_ms, payload_json)
        VALUES (?, ?, ?, ?)
        """,
        (
            task_id,
            event_type,
            created_at_ms,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
        ),
    )


def _store_confirmation(
    conn: sqlite3.Connection,
    *,
    confirmation_token: str,
    task: dict[str, Any],
    task_hash: str,
    confirmation_text: str,
    created_at_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO monitor_confirmations (
            confirmation_token, task_id, task_hash, created_at_ms, used_at_ms, task_json, confirmation_text
        ) VALUES (?, ?, ?, ?, NULL, ?, ?)
        ON CONFLICT(confirmation_token) DO UPDATE SET
            task_id = excluded.task_id,
            task_hash = excluded.task_hash,
            created_at_ms = excluded.created_at_ms,
            used_at_ms = NULL,
            task_json = excluded.task_json,
            confirmation_text = excluded.confirmation_text
        """,
        (
            confirmation_token,
            task["task_id"],
            task_hash,
            created_at_ms,
            json.dumps(task, ensure_ascii=False, sort_keys=True),
            confirmation_text,
        ),
    )


def _consume_confirmation_token(
    conn: sqlite3.Connection,
    *,
    confirmation_token: str,
    task: dict[str, Any],
    used_at_ms: int,
) -> None:
    task_hash = _confirmation_fingerprint(task)
    cursor = conn.execute(
        """
        UPDATE monitor_confirmations
        SET used_at_ms = ?
        WHERE confirmation_token = ?
          AND task_id = ?
          AND task_hash = ?
          AND used_at_ms IS NULL
          AND EXISTS (SELECT 1 FROM monitor_tasks WHERE task_id = monitor_confirmations.task_id AND status = 'draft')
        """,
        (used_at_ms, confirmation_token, task["task_id"], task_hash),
    )
    if cursor.rowcount == 1:
        row = conn.execute(
            "SELECT task_json FROM monitor_confirmations WHERE confirmation_token = ?",
            (confirmation_token,),
        ).fetchone()
        rendered_task = json.loads(row["task_json"])
        _require_confirmed_position_binding(task, rendered_task)
        task["reporting_language"] = _normalize_language(rendered_task.get("reporting_language"))
        conn.execute(
            "DELETE FROM monitor_confirmations WHERE task_id = ? AND used_at_ms IS NULL",
            (task["task_id"],),
        )
        return

    row = conn.execute(
        """
        SELECT task_id, task_hash, used_at_ms
        FROM monitor_confirmations
        WHERE confirmation_token = ?
        """,
        (confirmation_token,),
    ).fetchone()
    if row is None:
        raise MonitorInputError("confirmation-token was not rendered by confirm-text; reuse the confirm-text returned task")
    if row["used_at_ms"] is not None:
        raise MonitorInputError("confirmation-token has already been used")
    if row["task_id"] != task["task_id"]:
        raise MonitorInputError("confirmation-token does not match task_id; reuse the confirm-text returned task")
    if row["task_hash"] != task_hash:
        raise MonitorInputError("confirmation-token does not match monitor task details; reuse the confirm-text returned task")
    raise MonitorInputError("only a draft monitor task can be confirmed")


def _validate_live_confirmation_token(
    raw_task: dict[str, Any],
    confirmation_token: str | None,
    *,
    duration_seconds: float,
) -> None:
    if confirmation_token is None or str(confirmation_token).strip() == "":
        raise MonitorInputError("live confirmation token is required before starting live monitor")
    rendered_live_snapshot = raw_task.get("live_position_confirmation")
    if not isinstance(rendered_live_snapshot, dict):
        raise MonitorInputError("live confirmation snapshot is required before starting live monitor")

    with _connect() as conn:
        row = conn.execute(
            """
            SELECT task_id, task_hash, used_at_ms, task_json
            FROM monitor_confirmations
            WHERE confirmation_token = ?
            """,
            (str(confirmation_token).strip(),),
    ).fetchone()
    if row is None:
        raise MonitorInputError(
            "live confirmation token was not rendered by confirm-text-live; reuse the confirm-text-live returned task"
        )
    if row["used_at_ms"] is not None:
        raise MonitorInputError("live confirmation token has already been used")

    stored_task = json.loads(row["task_json"])
    if row["task_id"] != normalize_task(raw_task)["task_id"]:
        raise MonitorInputError(
            "live confirmation token does not match task_id; reuse the confirm-text-live returned task"
        )
    if row["task_hash"] != _confirmation_fingerprint(raw_task):
        raise MonitorInputError(
            "live confirmation token does not match monitor task details; reuse the confirm-text-live returned task"
        )
    stored_live_snapshot = stored_task.get("live_position_confirmation")
    if not isinstance(stored_live_snapshot, dict):
        raise MonitorInputError(
            "live confirmation token was not rendered by confirm-text-live; reuse the confirm-text-live returned task"
        )
    if stored_live_snapshot != rendered_live_snapshot:
        raise MonitorInputError("live confirmation snapshot does not match rendered confirmation")
    stored_duration = stored_task.get("live_run_duration_seconds")
    if stored_duration is None:
        raise MonitorInputError("live confirmation duration is missing from rendered confirmation")
    if Decimal(str(stored_duration)) != Decimal(str(duration_seconds)):
        raise MonitorInputError("live confirmation duration does not match rendered confirmation")


def _confirmation_fingerprint(raw_task: dict[str, Any]) -> str:
    task = normalize_task(raw_task)
    payload: dict[str, Any] = {
        "task_id": task["task_id"],
        "task_type": task["task_type"],
        "profile": task["profile"],
        "market": task["market"],
        "trading_mode": task["trading_mode"],
        "symbol": task["symbol"],
        "position_side": task["position_side"],
        "frequency_seconds": task["frequency_seconds"],
        "baseline": task.get("baseline"),
        "condition": task["condition"],
        "action": task["action"],
        "callback": task["callback"],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _new_confirmation_token() -> str:
    return f"mconf_{uuid.uuid4().hex}"


def _position_execution_key(raw_task: dict[str, Any]) -> tuple[str, str, str, str, str]:
    task = normalize_task(raw_task)
    binding = _confirmed_live_account_binding(raw_task)
    account_key = f"account:{binding[1]}" if binding is not None else f"profile:{task['profile']}"
    return (
        account_key,
        task["trading_mode"],
        task["market"],
        task["symbol"],
        task["position_side"],
    )


def _confirmed_close_receipt(
    response: Any, *, position_id: str | None, client_order_id: str | None,
) -> dict[str, Any] | None:
    if not isinstance(response, dict) or response.get("ok") is not True or response.get("review_required") is True:
        return None
    if "status" in response:
        status = response["status"]
        if not isinstance(status, str) or status.upper() not in _LIVE_ORDER_STATUS_LABELS:
            return None
    summary = _exchange_response_summary(response, position_id=position_id, client_order_id=client_order_id)
    if "outcome" in response:
        outcome = response["outcome"]
        if not (
            isinstance(outcome, dict)
            and outcome.get("class") == "accepted"
            and outcome.get("write_attempted") is True
            and outcome.get("grant_disposition") == "accepted"
        ):
            return None
        summary.setdefault("status", "accepted")
        return summary
    for candidate in _exchange_response_summary_candidates(response):
        for field in _CLOSE_RECEIPT_STATUS_FIELDS:
            if field in candidate:
                status = candidate[field]
                if not isinstance(status, str) or status.upper() not in _LIVE_ORDER_STATUS_LABELS:
                    return None
    return summary if "order_id" in summary else None


def _close_submission_failure(response: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(response, dict) or response.get("ok") is not False:
        return "unknown", {}
    evidence: dict[str, Any] = {}
    status = response.get("status")
    if status in ("NOT_SENT", "REJECTED", "REVIEW_REQUIRED"):
        evidence["status"] = status
    review_required = response.get("review_required")
    if isinstance(review_required, bool):
        evidence["review_required"] = review_required
    outcome = response.get("outcome")
    if not isinstance(outcome, dict):
        return "unknown", evidence

    outcome_class = outcome.get("class")
    disposition = outcome.get("grant_disposition")
    attempted = outcome.get("write_attempted")
    outcome_evidence: dict[str, Any] = {}
    if outcome_class in ("invocation_rejected", "not_sent", "unknown", "partial", "definitive_rejection"):
        outcome_evidence["class"] = outcome_class
    if disposition in ("unchanged", "not_sent_terminal", "review_required", "definitive_rejection"):
        outcome_evidence["grant_disposition"] = disposition
    if isinstance(attempted, bool):
        outcome_evidence["write_attempted"] = attempted
    if outcome_evidence:
        evidence["outcome"] = outcome_evidence
    if (
        status == "NOT_SENT"
        and attempted is False
        and review_required is False
        and (outcome_class, disposition) in (("not_sent", "not_sent_terminal"), ("invocation_rejected", "unchanged"))
    ):
        return "not_sent", evidence
    return "unknown", evidence


def _exchange_response_summary(
    response: Any, *, position_id: str | None = None, client_order_id: str | None = None
) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {
            "status": "response_returned",
            "response_type": type(response).__name__,
        }

    summary: dict[str, Any] = {}
    field_aliases: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("ok", ("ok", "success")),
        ("order_id", ("order_id", "orderId", "ordId", "id")),
        (
            "client_order_id",
            ("client_order_id", "clientOrderId", "clientOid", "newClientOrderId"),
        ),
        ("status", _CLOSE_RECEIPT_STATUS_FIELDS),
    )
    candidates = _exchange_response_summary_candidates(response)
    for output_key, aliases in field_aliases:
        value = _first_summary_value(candidates, aliases)
        if value is not None:
            summary[output_key] = value
    if position_id is not None:
        summary.pop("order_id", None)
        order_id = _exact_close_receipt_order_id(response, position_id)
        if order_id is not None:
            summary["order_id"] = order_id
    elif client_order_id is not None and ("request_identity" in response or "upstream_order_id" in response):
        summary.pop("order_id", None)
        upstream_order_id = response.get("upstream_order_id")
        if (
            response.get("ok") is True
            and response.get("status") == "accepted"
            and response.get("request_identity") == {"client_order_id": client_order_id}
            and isinstance(upstream_order_id, str)
            and re.fullmatch(r"[1-9][0-9]*", upstream_order_id)
        ):
            summary["order_id"] = upstream_order_id
    for key in ("order_id", "client_order_id"):
        value = summary.get(key)
        if (
            not isinstance(value, (str, int))
            or isinstance(value, bool)
            or value in (0, "0")
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", str(value))
        ):
            summary.pop(key, None)
    status = summary.get("status")
    if not isinstance(status, str) or status.upper() not in _LIVE_ORDER_STATUS_LABELS:
        summary.pop("status", None)
    if not summary:
        summary["status"] = "response_returned"
    return summary


def _exact_close_receipt_order_id(response: dict[str, Any], position_id: str) -> str | None:
    identity = {"scope": "position", "position_id": position_id}
    outer = response.get("request_identity")
    items = response.get("items")
    count = response.get("affected_count")
    if (
        response.get("ok") is not True
        or response.get("status") != "accepted"
        or response.get("scope") != "position"
        or type(count) is not int
        or count != 1
        or not isinstance(outer, dict)
        or any(outer.get(key) != value for key, value in identity.items())
        or not isinstance(items, list) or len(items) != 1
        or not isinstance(items[0], dict)
        or items[0].get("status") != "accepted"
        or items[0].get("request_identity") != identity
    ):
        return None
    order_id = items[0].get("upstream_order_id")
    if isinstance(order_id, str) and re.fullmatch(r"[1-9][0-9]*", order_id):
        return order_id
    return None


def _exchange_response_summary_candidates(response: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = [response]
    for key in ("data", "result", "order"):
        value = response.get(key)
        if isinstance(value, dict):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(item for item in value if isinstance(item, dict))
    return candidates


def _first_summary_value(candidates: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for candidate in candidates:
        value = _first_present(candidate, keys)
        if isinstance(value, (str, int, float, bool)):
            return value
    return None


def _required_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is None or str(value).strip() == "":
        raise MonitorInputError(f"{key} is required")
    return str(value).strip()


def _normalize_position_side(value: Any) -> str:
    if value is None:
        raise MonitorInputError("position_side is required")
    side = str(value).strip().upper()
    if side not in VALID_POSITION_SIDES:
        raise MonitorInputError("position_side must be LONG or SHORT")
    return side


def _normalize_market(value: Any) -> str:
    market = str(value or "futures").strip().lower()
    if market not in VALID_MARKETS:
        raise MonitorInputError("market must be futures")
    return market


def _normalize_condition(value: Any, task_type: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise MonitorInputError("condition must be a JSON object")

    metric = _required_string(value, "metric")
    expected_metric = (
        "baseline_unrealized_pnl"
        if task_type == ORDER_BASELINE_PNL_MONITOR
        else "unrealized_pnl"
    )
    if metric != expected_metric:
        raise MonitorInputError(
            f"{task_type} condition metric must be {expected_metric}. "
            "Price-threshold closes are not local monitor tasks; use weex-trader-skill "
            "official conditional orders or TP/SL instead."
        )

    operator = _required_string(value, "operator")
    if operator not in VALID_OPERATORS:
        raise MonitorInputError("condition.operator must be one of >, >=, <, <=")

    threshold_value = _decimal_from_any(value.get("threshold"), "condition.threshold")
    if not threshold_value.is_finite():
        raise MonitorInputError("condition.threshold must be finite")
    threshold = str(value.get("threshold")).strip()
    return {
        "metric": metric,
        "operator": operator,
        "threshold": threshold,
    }


def _normalize_baseline(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise MonitorInputError("baseline must be a JSON object")
    baseline = {
        "entry_price": _positive_decimal_text(value.get("entry_price"), "baseline.entry_price"),
        "quantity": _positive_decimal_text(value.get("quantity"), "baseline.quantity"),
    }
    order_id = value.get("order_id", value.get("orderId"))
    if order_id not in (None, ""):
        baseline["order_id"] = str(order_id).strip()
    return baseline


def _normalize_action(
    value: Any,
    position_side: str,
    task_type: str,
    *,
    baseline: dict[str, str] | None = None,
) -> dict[str, str]:
    if not isinstance(value, dict):
        raise MonitorInputError("action must be a JSON object")
    action_type = _required_string(value, "type")
    if action_type != "market_close":
        raise MonitorInputError("only market_close action is supported")
    target = _normalize_position_side(value.get("target"))
    if target != position_side:
        raise MonitorInputError("action.target must match position_side")

    action = {
        "type": action_type,
        "target": target,
    }
    quantity = value.get("quantity")
    if quantity is not None and str(quantity).strip() != "":
        action["quantity"] = _positive_decimal_text(quantity, "action.quantity")
    if task_type == ORDER_BASELINE_PNL_MONITOR:
        if baseline is None:
            raise MonitorInputError("baseline is required for order_baseline_pnl_monitor")
        baseline_quantity = baseline["quantity"]
        if "quantity" in action:
            if _decimal_from_any(action["quantity"], "action.quantity") != _decimal_from_any(
                baseline_quantity,
                "baseline.quantity",
            ):
                raise MonitorInputError("action.quantity must match baseline.quantity")
        else:
            action["quantity"] = baseline_quantity
    return action


def _normalize_callback(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise MonitorInputError("callback must be a JSON object")
    callback_type = _required_string(value, "type")
    if callback_type not in VALID_CALLBACK_TYPES:
        raise MonitorInputError("only current_thread callback is supported")
    return {"type": callback_type}


def _normalize_frequency(value: Any) -> int:
    if value is None:
        return DEFAULT_FREQUENCY_SECONDS
    try:
        frequency = int(value)
    except (TypeError, ValueError) as exc:
        raise MonitorInputError("frequency_seconds must be an integer") from exc
    if frequency < MIN_FREQUENCY_SECONDS:
        raise MonitorInputError(f"frequency_seconds must be >= {MIN_FREQUENCY_SECONDS}")
    return frequency


def _normalize_duration_seconds(value: Any) -> float:
    duration = _decimal_from_any(value, "duration-seconds")
    if not duration.is_finite():
        raise MonitorInputError("duration-seconds must be finite")
    if duration <= 0:
        raise MonitorInputError("duration-seconds must be > 0")
    return float(duration)


def _normalize_reporting_interval_seconds(value: Any) -> int:
    if value is None:
        return DEFAULT_AGENT_REPORTING_INTERVAL_SECONDS
    try:
        interval = int(value)
    except (TypeError, ValueError) as exc:
        raise MonitorInputError("reporting_interval_seconds must be an integer") from exc
    if interval < MIN_AGENT_REPORTING_INTERVAL_SECONDS:
        raise MonitorInputError(
            f"reporting_interval_seconds must be >= {MIN_AGENT_REPORTING_INTERVAL_SECONDS}"
        )
    if interval % 60 != 0:
        raise MonitorInputError("reporting_interval_seconds must be a whole-minute interval")
    return interval


def _minute_interval_token(interval_seconds: int) -> str:
    interval = _normalize_reporting_interval_seconds(interval_seconds)
    return f"{interval // 60}m"


def _one_line(value: str) -> str:
    return " ".join(str(value).split())


def _agent_reporting_metadata_from_task(
    raw_task: dict[str, Any],
    *,
    reporting_interval_seconds: Any = None,
) -> dict[str, Any]:
    if reporting_interval_seconds is not None:
        return build_agent_reporting_metadata(
            raw_task,
            interval_seconds=_normalize_reporting_interval_seconds(reporting_interval_seconds),
        )
    agent_reporting = raw_task.get("agent_reporting")
    if isinstance(agent_reporting, dict) and agent_reporting.get("enabled"):
        return dict(agent_reporting)
    reporting = raw_task.get("codex_reporting")
    if isinstance(reporting, dict) and reporting.get("enabled"):
        interval = _normalize_reporting_interval_seconds(reporting.get("interval_seconds"))
        return build_agent_reporting_metadata(raw_task, interval_seconds=interval)
    return build_agent_reporting_metadata(
        raw_task,
        interval_seconds=DEFAULT_AGENT_REPORTING_INTERVAL_SECONDS,
    )


def _reporting_metadata_from_task(
    raw_task: dict[str, Any],
    *,
    reporting_interval_seconds: Any = None,
) -> dict[str, Any]:
    return _agent_reporting_metadata_from_task(
        raw_task,
        reporting_interval_seconds=reporting_interval_seconds,
    )["runtimes"]["codex"]


def _normalize_language(value: str | None) -> str:
    language = str(value or "zh").strip().lower()
    if language not in VALID_LANGUAGES:
        raise MonitorInputError("language must be zh or en")
    return language


def _confirmation_reply_text(language: str) -> str:
    return CONFIRMATION_REPLY_TEXT_BY_LANGUAGE[_normalize_language(language)]


def _iterations_for_duration_seconds(duration_seconds: float, frequency_seconds: int) -> int:
    if frequency_seconds < 1:
        raise MonitorInputError("frequency_seconds must be >= 1")
    return max(1, math.ceil(duration_seconds / frequency_seconds))


def _position_side_label(position_side: str, *, language: str = "zh") -> str:
    if language == "en":
        return "long position" if position_side == "LONG" else "short position"
    return "多单" if position_side == "LONG" else "空单"


def _metric_label(metric: str, *, language: str = "zh") -> str:
    metric_labels = {
        "unrealized_pnl": "未实现盈亏",
        "baseline_unrealized_pnl": "订单基准估算未实现盈亏",
    }
    if language == "en":
        metric_labels = {
            "unrealized_pnl": "Unrealized PnL",
            "baseline_unrealized_pnl": "Order-baseline estimated unrealized PnL",
        }
    return metric_labels.get(metric, metric)


def _condition_label(condition: dict[str, str], *, language: str = "zh") -> str:
    metric = _metric_label(condition["metric"], language=language)
    return f"{metric} {condition['operator']} {condition['threshold']}"


def _current_condition_line(position_snapshot: dict[str, Any], *, language: str = "zh") -> str | None:
    condition_snapshot = position_snapshot.get("condition_snapshot")
    if not isinstance(condition_snapshot, dict):
        return None
    if condition_snapshot.get("metric") == "unrealized_pnl":
        return None
    label = condition_snapshot.get("label")
    current_value = condition_snapshot.get("current_value")
    if label is None or current_value is None or str(current_value).strip() == "":
        return None
    if language == "en":
        return f"Current {label}: {current_value}"
    return f"当前{label}: {current_value}"


def _position_detail_line(position_snapshot: dict[str, Any], *, language: str = "zh") -> str:
    detail_fields = (
        ("开仓均价", "entry_price"),
        ("标记/最新价", "current_price"),
        ("杠杆", "leverage"),
        ("保证金模式", "margin_type"),
        ("可平数量", "available_quantity"),
        ("强平价", "liquidation_price"),
        ("仓位更新时间", "position_updated_time"),
        ("账户可用余额", "account_available_balance"),
        ("确认快照时间", "confirmation_snapshot_time"),
    )
    if language == "en":
        detail_fields = (
            ("entry price", "entry_price"),
            ("mark/latest price", "current_price"),
            ("leverage", "leverage"),
            ("margin mode", "margin_type"),
            ("closable quantity", "available_quantity"),
            ("liquidation price", "liquidation_price"),
            ("position update time", "position_updated_time"),
            ("account available balance", "account_available_balance"),
            ("confirmation snapshot time", "confirmation_snapshot_time"),
        )
    details = [
        f"{label}: {_snapshot_value(position_snapshot.get(key), language=language)}"
        for label, key in detail_fields
    ]
    if language == "en":
        return "Position details: " + ", ".join(details)
    return "仓位明细: " + ", ".join(details)


def _pnl_scope_line(
    task: dict[str, Any],
    action: dict[str, str],
    position_snapshot: dict[str, Any],
    *,
    language: str = "zh",
) -> str:
    symbol = str(position_snapshot.get("symbol") or task["symbol"])
    position_side = str(position_snapshot.get("position_side") or task["position_side"])
    position_size = str(position_snapshot.get("quantity") or "unknown")
    action_quantity = action.get("quantity")

    if _is_separated_position(position_snapshot) and not action_quantity:
        return (
            "PnL scope: unrealized PnL of the matched separated position."
            if language == "en" else "盈亏口径: 匹配分仓的未实现盈亏。"
        )
    if task["task_type"] == ORDER_BASELINE_PNL_MONITOR:
        baseline = task["baseline"]
        baseline_quantity = baseline["quantity"]
        if language == "en":
            side_label = _position_side_label(position_side, language=language)
            base = (
                f"PnL scope: this monitor evaluates local order-baseline estimated unrealized PnL "
                f"for {symbol} {side_label}, using baseline entry price {baseline['entry_price']} "
                f"and baseline quantity {baseline_quantity}; it is not exchange-native isolated "
                "single-order PnL."
            )
            if _decimal_texts_differ(position_size, baseline_quantity):
                return (
                    f"{base} The aggregate position size {position_size} differs from baseline quantity "
                    f"{baseline_quantity}; if triggered, only the baseline quantity will be submitted."
                )
            return f"{base} If triggered, the baseline quantity {baseline_quantity} will be submitted."

        side_label = _position_side_label(position_side)
        base = (
            f"盈亏口径: 本监控按 {symbol} {side_label} 订单基准估算未实现盈亏触发，"
            f"基准开仓价 {baseline['entry_price']}，基准数量 {baseline_quantity}；"
            "这是本地按当前价估算，不是交易所原生单订单盈亏。"
        )
        if _decimal_texts_differ(position_size, baseline_quantity):
            return (
                f"{base} 聚合持仓数量 {position_size} 与基准数量 {baseline_quantity} 不同；"
                "触发时只会提交基准数量。"
            )
        return f"{base} 触发时会提交基准数量 {baseline_quantity}。"

    if language == "en":
        side_label = _position_side_label(position_side, language=language)
        base = (
            f"PnL scope: this monitor evaluates aggregate position unrealized PnL for "
            f"{symbol} {side_label}, not isolated single-order PnL."
        )
        if action_quantity:
            if _decimal_texts_differ(position_size, action_quantity):
                return (
                    f"{base} The aggregate position size {position_size} differs from fixed close quantity "
                    f"{action_quantity}; if triggered, only the fixed close quantity will be submitted."
                )
            return f"{base} If triggered, the fixed close quantity {action_quantity} will be submitted."
        return f"{base} If triggered, the matched position size at trigger time will be submitted."

    side_label = _position_side_label(position_side)
    base = f"盈亏口径: 本监控按 {symbol} {side_label} 聚合持仓未实现盈亏触发，不是单笔订单独立盈亏。"
    if action_quantity:
        if _decimal_texts_differ(position_size, action_quantity):
            return (
                f"{base} 聚合持仓数量 {position_size} 与固定平仓数量 {action_quantity} 不同；"
                "触发时只会提交固定平仓数量。"
            )
        return f"{base} 触发时会提交固定平仓数量 {action_quantity}。"
    return f"{base} 触发时会提交触发时匹配持仓数量。"


def _position_pnl_summary(
    task: dict[str, Any],
    action: dict[str, str],
    position_snapshot: dict[str, Any],
    *,
    language: str = "zh"
) -> str:
    if task["task_type"] == ORDER_BASELINE_PNL_MONITOR:
        baseline_pnl = _baseline_pnl_snapshot_value(task, position_snapshot, language=language)
        if language == "en":
            return f"current order-baseline estimated unrealized PnL: {baseline_pnl}"
        return f"当前基准估算未实现盈亏: {baseline_pnl}"

    action_quantity = action.get("quantity")
    total_pnl = _snapshot_value(position_snapshot.get("unrealized_pnl"), language=language)
    if not action_quantity:
        if language == "en":
            return f"current unrealized PnL: {total_pnl}"
        return f"当前未实现盈亏: {total_pnl}"

    prorated_pnl = _prorated_pnl_value(position_snapshot, action_quantity, language=language)
    if language == "en":
        return (
            f"aggregate total unrealized PnL: {total_pnl}, "
            f"unrealized PnL prorated to fixed close quantity {action_quantity}: {prorated_pnl}"
        )
    return (
        f"聚合持仓总未实现盈亏: {total_pnl}, "
        f"按固定平仓数量 {action_quantity} 折算未实现盈亏: {prorated_pnl}"
    )


def _baseline_detail_line(
    task: dict[str, Any],
    position_snapshot: dict[str, Any],
    *,
    language: str = "zh",
) -> str:
    baseline = task["baseline"]
    current_price = _snapshot_value(position_snapshot.get("current_price"), language=language)
    baseline_pnl = _baseline_pnl_snapshot_value(task, position_snapshot, language=language)
    order_id = baseline.get("order_id")
    binding = ""
    if order_id not in (None, ""):
        position_id = _snapshot_value(position_snapshot.get("position_id"), language=language)
        if language == "en":
            binding = f"source order: {order_id}, bound position ID: {position_id}, "
        else:
            binding = f"基准订单: {order_id}, 绑定仓位 ID: {position_id}, "
    if language == "en":
        return (
            "Order baseline: "
            f"{binding}"
            f"baseline entry price: {baseline['entry_price']}, "
            f"baseline quantity: {baseline['quantity']}, "
            f"current price: {current_price}, "
            f"current order-baseline estimated unrealized PnL: {baseline_pnl}"
        )
    return (
        "订单基准: "
        f"{binding}"
        f"基准开仓价: {baseline['entry_price']}, "
        f"基准数量: {baseline['quantity']}, "
        f"当前价: {current_price}, "
        f"当前基准估算未实现盈亏: {baseline_pnl}"
    )


def _baseline_pnl_snapshot_value(
    task: dict[str, Any],
    position_snapshot: dict[str, Any],
    *,
    language: str = "zh",
) -> str:
    current_price = _finite_snapshot_decimal(position_snapshot.get("current_price"), "current_price")
    if current_price is None:
        return _missing_value_label(language)
    baseline = task["baseline"]
    return str(
        _baseline_unrealized_pnl(
            position_side=task["position_side"],
            entry_price=Decimal(baseline["entry_price"]),
            current_price=current_price,
            quantity=Decimal(baseline["quantity"]),
        )
    )


def _prorated_pnl_value(
    position_snapshot: dict[str, Any],
    action_quantity: Any,
    *,
    language: str = "zh",
) -> str:
    try:
        total_pnl = _decimal_from_any(position_snapshot.get("unrealized_pnl"), "unrealized_pnl")
        position_size = _decimal_from_any(position_snapshot.get("quantity"), "position_size")
        fixed_quantity = _decimal_from_any(action_quantity, "action_quantity")
    except MonitorInputError:
        return _missing_value_label(language)
    if not total_pnl.is_finite() or not position_size.is_finite() or not fixed_quantity.is_finite():
        return _missing_value_label(language)
    if position_size == 0:
        return _missing_value_label(language)
    return _format_decimal_for_display(total_pnl * fixed_quantity / position_size)


def _format_decimal_for_display(value: Decimal) -> str:
    if value == 0:
        return "0"
    quantized = value.quantize(Decimal("0.00000001"))
    return format(quantized.normalize(), "f")


def _decimal_texts_differ(left: Any, right: Any) -> bool:
    try:
        return _decimal_from_any(left, "left") != _decimal_from_any(right, "right")
    except MonitorInputError:
        return str(left).strip() != str(right).strip()


def _action_label(action: dict[str, str], *, language: str = "zh", trading_mode: str = DEFAULT_TRADING_MODE) -> str:
    if action["type"] == "market_close":
        if action.get("quantity"):
            quantity_label = action["quantity"]
        else:
            quantity_label = "matched position size at trigger time" if language == "en" else "触发时匹配持仓数量"
        mode = _normalize_trading_mode(trading_mode)
        if language == "en":
            side_label = "long" if action["target"] == "LONG" else "short"
            trading_mode_label = _user_facing_trading_mode_label(mode, language=language)
            return f"Submit a market close-{side_label} order using {trading_mode_label}, close quantity: {quantity_label}"
        trading_mode_label = "模拟盘" if mode == "demo" else "真实盘"
        return f"提交{trading_mode_label}市价平{_position_side_label(action['target'])}，平仓数量: {quantity_label}"
    return action["type"]


def _duration_label(duration_seconds: float, *, language: str = "zh") -> str:
    if duration_seconds % 3600 == 0:
        hours = duration_seconds / 3600
        if language == "en":
            unit = "hour" if hours == 1 else "hours"
            return f"{hours:g} {unit}"
        return f"{hours:g} 小时"
    if duration_seconds % 60 == 0:
        minutes = duration_seconds / 60
        if language == "en":
            unit = "minute" if minutes == 1 else "minutes"
            return f"{minutes:g} {unit}"
        return f"{minutes:g} 分钟"
    if language == "en":
        unit = "second" if duration_seconds == 1 else "seconds"
        return f"{duration_seconds:g} {unit}"
    return f"{duration_seconds:g} 秒"


def _positive_decimal_text(value: Any, field_name: str) -> str:
    decimal_value = _decimal_from_any(value, field_name)
    if not decimal_value.is_finite():
        raise MonitorInputError(f"{field_name} must be finite")
    if decimal_value <= 0:
        raise MonitorInputError(f"{field_name} must be > 0")
    return str(value).strip()


def _decimal_from_any(value: Any, field_name: str) -> Decimal:
    if value is None or str(value).strip() == "":
        raise MonitorInputError(f"{field_name} is required")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise MonitorInputError(f"{field_name} must be numeric") from exc


def _finite_snapshot_decimal(value: Any, field_name: str) -> Decimal | None:
    try:
        number = _decimal_from_any(value, field_name)
    except MonitorInputError:
        return None
    return number if number.is_finite() else None


def _new_task_id() -> str:
    return f"mon_{uuid.uuid4().hex[:24]}"


def _compare(left: Decimal, operator: str, right: Decimal) -> bool:
    if operator == ">":
        return left > right
    if operator == ">=":
        return left >= right
    if operator == "<":
        return left < right
    if operator == "<=":
        return left <= right
    raise MonitorInputError(f"unsupported operator: {operator}")


def _baseline_unrealized_pnl(
    *,
    position_side: str,
    entry_price: Decimal,
    current_price: Decimal,
    quantity: Decimal,
) -> Decimal:
    if position_side == "LONG":
        return (current_price - entry_price) * quantity
    if position_side == "SHORT":
        return (entry_price - current_price) * quantity
    raise MonitorInputError("position_side must be LONG or SHORT")


def _find_position(task: dict[str, Any], positions: list[dict[str, Any]]) -> dict[str, Any] | None:
    matches = _matching_positions(task, positions)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    return _aggregate_position_bucket(matches)


def _matching_positions(task: dict[str, Any], positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for position in positions:
        if not isinstance(position, dict):
            continue
        symbol = str(_first_present(position, ("symbol", "contract", "instId")) or "").upper()
        side = str(_first_present(position, ("side", "positionSide", "position_side", "holdSide")) or "").upper()
        if symbol != task["symbol"] or side != task["position_side"]:
            continue
        try:
            size = Decimal(_position_size(position))
        except MonitorInputError:
            continue
        if not size.is_finite():
            return []
        if size > 0:
            matches.append(position)
    return matches


def _position_identity(position: dict[str, Any], *keys: str) -> str | None:
    value = _first_present(position, keys)
    if value in (None, ""):
        raw = position.get("raw")
        if isinstance(raw, dict):
            value = _first_present(raw, keys)
    identity = str(value).strip() if value is not None else ""
    return None if identity in ("", "0") else identity


def _is_separated_position(position: dict[str, Any]) -> bool:
    mode = str(
        _first_present(position, ("position_mode", "positionMode", "separatedMode")) or ""
    ).strip().upper()
    return mode == "SEPARATED" or _position_identity(
        position,
        "separated_open_order_id",
        "separatedOpenOrderId",
    ) is not None


def _resolve_order_baseline_position(
    task: dict[str, Any],
    positions: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    matches = _matching_positions(task, positions)
    if not matches:
        return None, "position_not_found"
    order_id = str(task.get("baseline", {}).get("order_id") or "").strip()
    separated = [position for position in matches if _is_separated_position(position)]
    if not separated:
        return (matches[0] if len(matches) == 1 else _aggregate_position_bucket(matches)), None
    if not order_id:
        return None, SEPARATED_FIXED_QUANTITY_UNSUPPORTED

    bound = [
        position
        for position in separated
        if _position_identity(
            position,
            "separated_open_order_id",
            "separatedOpenOrderId",
        )
        == order_id
    ]
    if not bound:
        return None, "separated_position_not_found"
    if len(bound) != 1:
        return None, "separated_position_ambiguous"
    return bound[0], None


def _exact_close_position_id(
    position: dict[str, Any],
    *,
    fixed_quantity: bool,
) -> tuple[str | None, str | None]:
    members = position.get("members")
    member_rows = (
        [item for item in members if isinstance(item, dict)]
        if isinstance(members, list)
        else [position]
    )
    separated = [item for item in member_rows if _is_separated_position(item)]
    if not separated:
        return None, None
    if fixed_quantity:
        return None, SEPARATED_FIXED_QUANTITY_UNSUPPORTED
    if len(member_rows) != 1 or len(separated) != 1:
        return None, "separated_position_ambiguous"
    target = separated[0]
    position_id = _position_identity(target, "position_id", "positionId", "id")
    if position_id is None:
        return None, "separated_position_id_missing"
    return position_id, None


def _aggregate_position_bucket(positions: list[dict[str, Any]]) -> dict[str, Any]:
    quantities = [_decimal_from_any(_position_size(position), "position.size") for position in positions]
    total_quantity = sum(quantities, Decimal("0"))
    aggregate: dict[str, Any] = {
        "symbol": str(_first_present(positions[0], ("symbol", "contract", "instId")) or "").upper(),
        "side": str(
            _first_present(positions[0], ("side", "positionSide", "position_side", "holdSide")) or ""
        ).upper(),
        "quantity": str(total_quantity),
        "members": sorted(
            (dict(position) for position in positions),
            key=lambda position: (
                _position_identity(position, "position_id", "positionId", "id") or "",
                json.dumps(position, ensure_ascii=False, sort_keys=True, default=str),
            ),
        ),
    }

    _set_aggregate_sum(
        aggregate,
        "unrealized_pnl",
        positions,
        ("unrealizePnl", "unrealizedPnl", "unrealized_pnl"),
    )
    _set_aggregate_sum(
        aggregate,
        "available_quantity",
        positions,
        _AVAILABLE_QUANTITY_KEYS,
    )
    _set_aggregate_sum(aggregate, "open_value", positions, ("open_value", "openValue"))
    _set_aggregate_sum(aggregate, "notional", positions, ("notional", "positionValue"))

    entry_prices = [_entry_price_for_position(position) for position in positions]
    if all(value is not None and str(value).strip() != "" for value in entry_prices):
        weighted_total = sum(
            (
                _decimal_from_any(value, "position.entry_price") * quantity
                for value, quantity in zip(entry_prices, quantities)
            ),
            Decimal("0"),
        )
        aggregate["entry_price"] = str(weighted_total / total_quantity)

    for output_key, aliases in (
        ("mark_price", _POSITION_PRICE_KEYS),
        ("leverage", ("leverage",)),
        ("margin_type", ("margin_type", "marginType")),
        ("position_mode", ("position_mode", "positionMode", "separatedMode")),
        ("liquidation_price", ("liquidation_price", "liquidatePrice", "liquidationPrice", "liq_price", "liqPrice")),
    ):
        common_value = _common_position_value(positions, aliases)
        if common_value is not None:
            aggregate[output_key] = common_value

    updated_times = [
        _first_present(position, ("updated_time", "updatedTime", "updateTime", "updated_at_ms"))
        for position in positions
    ]
    if all(value is not None and str(value).strip() != "" for value in updated_times):
        aggregate["updated_time"] = max(updated_times, key=lambda value: str(value))
    return aggregate


def _set_aggregate_sum(
    aggregate: dict[str, Any],
    output_key: str,
    positions: list[dict[str, Any]],
    aliases: tuple[str, ...],
) -> None:
    values = []
    for position in positions:
        number = _finite_snapshot_decimal(_first_present(position, aliases), output_key)
        if number is None:
            return
        values.append(number)
    aggregate[output_key] = str(sum(values, Decimal("0")))


def _has_invalid_member_value(position: dict[str, Any], aliases: tuple[str, ...], field_name: str) -> bool:
    members = position.get("members")
    if not isinstance(members, list):
        return False
    for member in members:
        if isinstance(member, dict):
            value = _first_present(member, aliases)
            if value is not None and _finite_snapshot_decimal(value, field_name) is None:
                return True
    return False


def _common_position_value(positions: list[dict[str, Any]], aliases: tuple[str, ...]) -> Any:
    values = [_first_present(position, aliases) for position in positions]
    if not all(value is not None and str(value).strip() != "" for value in values):
        return None
    first = str(values[0]).strip()
    if all(str(value).strip() == first for value in values[1:]):
        return values[0]
    return None


def _first_present(payload: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = payload.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _position_size(position: dict[str, Any]) -> str:
    value = _first_present(position, ("size", "positionAmt", "quantity", "qty", "available"))
    _decimal_from_any(value, "position.size")
    return str(value)


def _has_sufficient_close_quantity(position: dict[str, Any], quantity: str | None) -> bool:
    if quantity is not None and Decimal(quantity) > Decimal(_position_size(position)):
        return False
    available = _first_present(position, _AVAILABLE_QUANTITY_KEYS)
    if available is None:
        return not _has_invalid_member_value(position, _AVAILABLE_QUANTITY_KEYS, "available_quantity")
    available_quantity = _finite_snapshot_decimal(available, "available_quantity")
    return available_quantity is not None and (quantity is None or Decimal(quantity) <= available_quantity)


def _close_order_side(position_side: str) -> str:
    return "SELL" if position_side == "LONG" else "BUY"


def _read_json_arg(value: str | None, file_path: str | None, *, name: str) -> Any:
    if value and file_path:
        raise MonitorInputError(f"use either --{name}-json or --{name}-file, not both")
    if file_path:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    if value:
        return json.loads(value)
    raise MonitorInputError(f"--{name}-json or --{name}-file is required")


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WEEX monitor task helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name in ("preview", "confirm", "confirm-text"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--task-json")
        sub.add_argument("--task-file")
        if name == "confirm-text":
            sub.add_argument("--language", choices=("zh", "en"), default=None)
        if name == "confirm":
            sub.add_argument("--confirm-monitor", action="store_true")
            sub.add_argument("--confirmation-token")

    live_confirm = subparsers.add_parser("confirm-text-live")
    live_confirm.add_argument("--task-json")
    live_confirm.add_argument("--task-file")
    live_confirm.add_argument(
        "--duration-seconds",
        type=float,
        required=True,
        help="Required finite live run duration in seconds.",
    )
    live_confirm.add_argument("--reporting-interval-seconds", type=int)
    live_confirm.add_argument("--language", choices=("zh", "en"), default=None)

    eval_pnl = subparsers.add_parser("evaluate-pnl")
    eval_pnl.add_argument("--task-json")
    eval_pnl.add_argument("--task-file")
    eval_pnl.add_argument("--positions-json")
    eval_pnl.add_argument("--positions-file")

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")

    events = subparsers.add_parser("events")
    events.add_argument("--task-id")

    run_once = subparsers.add_parser("run-once")
    run_once.add_argument("--dry-run", action="store_true")
    run_once.add_argument("--task-id")
    run_once.add_argument("--positions-json")
    run_once.add_argument("--positions-file")

    run_live_once_parser = subparsers.add_parser("run-live-once")
    run_live_once_parser.add_argument("--confirm-live", action="store_true")
    run_live_once_parser.add_argument("--confirm-demo", action="store_true")
    run_live_once_parser.add_argument("--task-id")

    run_loop = subparsers.add_parser("run-loop")
    run_loop.add_argument("--dry-run", action="store_true")
    run_loop.add_argument("--confirm-live", action="store_true")
    run_loop.add_argument("--confirm-demo", action="store_true")
    run_loop.add_argument("--task-id")
    run_loop.add_argument("--iterations", type=int, default=1)
    run_loop.add_argument("--sleep-seconds", type=float)
    run_loop.add_argument("--positions-sequence-json")
    run_loop.add_argument("--positions-sequence-file")

    confirm_and_run = subparsers.add_parser("confirm-and-run-loop")
    confirm_and_run.add_argument("--task-json")
    confirm_and_run.add_argument("--task-file")
    confirm_and_run.add_argument("--confirm-monitor", action="store_true")
    confirm_and_run.add_argument("--confirmation-token")
    confirm_and_run.add_argument("--confirm-live", action="store_true")
    confirm_and_run.add_argument("--confirm-demo", action="store_true")
    confirm_and_run.add_argument("--duration-seconds", type=float, required=True)
    confirm_and_run.add_argument("--reporting-interval-seconds", type=int)
    confirm_and_run.add_argument("--sleep-seconds", type=float)

    cancel = subparsers.add_parser("cancel")
    cancel.add_argument("--task-id", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "preview":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            _print_json(normalize_task(task))
        elif args.command == "confirm":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            _print_json(
                confirm_task(
                    task,
                    confirm_monitor=args.confirm_monitor,
                    confirmation_token=args.confirmation_token,
                )
            )
        elif args.command == "confirm-text":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            _print_json(prepare_confirmation(task, language=args.language))
        elif args.command == "confirm-text-live":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            _print_json(
                prepare_live_confirmation(
                    task,
                    duration_seconds=args.duration_seconds,
                    reporting_interval_seconds=args.reporting_interval_seconds,
                    language=args.language,
                )
            )
        elif args.command == "evaluate-pnl":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            positions = _read_json_arg(args.positions_json, args.positions_file, name="positions")
            _print_json(evaluate_monitor_task(task, positions))
        elif args.command == "list":
            _print_json(load_tasks())
        elif args.command == "events":
            _print_json(load_events(args.task_id))
        elif args.command == "run-once":
            if not args.dry_run:
                raise MonitorInputError("run-once currently requires --dry-run")
            positions = _read_json_arg(args.positions_json, args.positions_file, name="positions")
            _print_json(run_once_dry_run(positions, task_id=args.task_id))
        elif args.command == "run-live-once":
            _print_json(
                run_live_once(
                    confirm_live=args.confirm_live,
                    confirm_demo=args.confirm_demo,
                    task_id=args.task_id,
                )
            )
        elif args.command == "run-loop":
            if args.dry_run and (args.confirm_live or args.confirm_demo):
                raise MonitorInputError("run-loop uses either --dry-run or one confirm flag, not both")
            if args.confirm_live or args.confirm_demo:
                _print_json(
                    run_live_loop(
                        confirm_live=args.confirm_live,
                        confirm_demo=args.confirm_demo,
                        iterations=args.iterations,
                        task_id=args.task_id,
                        sleep_seconds=args.sleep_seconds,
                    )
                )
            else:
                if not args.dry_run:
                    raise MonitorInputError("run-loop requires --dry-run, --confirm-live, or --confirm-demo")
                positions_sequence = _read_json_arg(
                    args.positions_sequence_json,
                    args.positions_sequence_file,
                    name="positions-sequence",
                )
                _print_json(
                    run_loop_dry_run(
                        positions_sequence,
                        iterations=args.iterations,
                        task_id=args.task_id,
                        sleep_seconds=args.sleep_seconds,
                    )
                )
        elif args.command == "confirm-and-run-loop":
            task = _read_json_arg(args.task_json, args.task_file, name="task")
            _print_json(
                confirm_and_run_live_loop(
                    task,
                    confirm_monitor=args.confirm_monitor,
                    confirmation_token=args.confirmation_token,
                    confirm_live=args.confirm_live,
                    confirm_demo=args.confirm_demo,
                    duration_seconds=args.duration_seconds,
                    reporting_interval_seconds=args.reporting_interval_seconds,
                    sleep_seconds=args.sleep_seconds,
                )
            )
        elif args.command == "cancel":
            _print_json(cancel_task(args.task_id))
        else:
            parser.error(f"unsupported command: {args.command}")
    except (MonitorInputError, json.JSONDecodeError, OSError) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
