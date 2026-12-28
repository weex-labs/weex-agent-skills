#!/usr/bin/env python3
from __future__ import annotations

import json
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SCRIPT = SCRIPTS / "weex_monitor_cli.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import weex_monitor_cli as monitor  # noqa: E402

MONITOR_ACCOUNT_BINDING = "sha256:" + "a" * 64
MONITOR_ACCOUNT_RECEIPT = {"account_binding": MONITOR_ACCOUNT_BINDING, "profile_reference": "profile-id"}


class MonitorTaskTests(unittest.TestCase):
    def test_order_baseline_combined_ignores_zero_open_order_id(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor",
            "profile": "main",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "baseline": {"entry_price": "2251.92", "quantity": "0.001"},
            "condition": {
                "metric": "baseline_unrealized_pnl", "operator": ">=", "threshold": "0",
            },
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        for parent in (
            {"separated_open_order_id": "0"},
            {"raw": {"separatedOpenOrderId": 0}},
        ):
            with self.subTest(parent=parent):
                position = {
                    "symbol": "ETHUSDT", "side": "LONG", "position_id": "41",
                    "position_mode": "COMBINED", "quantity": "0.002",
                    **parent,
                }
                result = monitor.evaluate_order_baseline_pnl_task(
                    task, [position], account_payload={"market_snapshot": {"current_price": "2252"}}
                )
                self.assertTrue(result["triggered"], result)
                self.assertEqual(result["close_order"]["quantity"], "0.001")
                self.assertNotIn("position_id", result["close_order"])

    def test_order_baseline_binds_unique_separated_position_by_open_order_id(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor",
            "profile": "main",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "baseline": {
                "order_id": "open-order-2",
                "entry_price": "2251.92",
                "quantity": "0.001",
            },
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">=",
                "threshold": "-100",
            },
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        positions = [
            {
                "position_id": "position-1",
                "separated_open_order_id": "open-order-1",
                "position_mode": "SEPARATED",
                "symbol": "ETHUSDT",
                "side": "LONG",
                "quantity": "0.01",
            },
            {
                "position_id": "position-2",
                "separated_open_order_id": "open-order-2",
                "position_mode": "SEPARATED",
                "symbol": "ETHUSDT",
                "side": "LONG",
                "quantity": "0.001",
            },
        ]

        target, error = monitor._resolve_order_baseline_position(monitor.normalize_task(task), positions)
        self.assertIsNone(error)
        self.assertEqual(target["position_id"], "position-2")

        result = monitor.evaluate_order_baseline_pnl_task(
            task,
            positions,
            account_payload={"market_snapshot": {"current_price": "2252"}},
        )

        self.assertFalse(result["triggered"])
        self.assertEqual(result["reason"], "separated_position_fixed_quantity_unsupported")
        self.assertNotIn("close_order", result)

    def test_position_pnl_multiple_separated_positions_fail_closed(self) -> None:
        task = monitor.normalize_task(
            {
                "task_type": "position_pnl_monitor",
                "profile": "main",
                "trading_mode": "live",
                "symbol": "ETHUSDT",
                "position_side": "LONG",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">=",
                    "threshold": "1",
                },
                "action": {"type": "market_close", "target": "LONG"},
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )
        positions = [
            {
                "position_id": "position-1",
                "separated_open_order_id": "open-order-1",
                "position_mode": "SEPARATED",
                "symbol": "ETHUSDT",
                "side": "LONG",
                "quantity": "0.01",
                "unrealized_pnl": "1",
            },
            {
                "position_id": "position-2",
                "separated_open_order_id": "open-order-2",
                "position_mode": "SEPARATED",
                "symbol": "ETHUSDT",
                "side": "LONG",
                "quantity": "0.02",
                "unrealized_pnl": "2",
            },
        ]

        result = monitor.evaluate_pnl_task(task, positions)

        self.assertFalse(result["triggered"])
        self.assertEqual(result["reason"], "separated_position_ambiguous")

    def test_order_baseline_keeps_source_order_id_on_combined_position(self) -> None:
        task = monitor.normalize_task({
            "task_type": "order_baseline_pnl_monitor", "profile": "main",
            "trading_mode": "demo", "symbol": "BTCUSDT", "position_side": "LONG",
            "baseline": {"order_id": "open-1", "entry_price": "90000", "quantity": "0.002"},
            "condition": {"metric": "baseline_unrealized_pnl", "operator": ">=", "threshold": "3.6"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        })
        position = {
            "symbol": "BTCUSDT", "side": "LONG", "position_mode": "COMBINED",
            "separated_open_order_id": "0", "quantity": "0.003", "mark_price": "91800",
        }
        result = monitor.evaluate_monitor_task(task, [position])
        self.assertTrue(result["triggered"], result)
        self.assertEqual(result["close_order"]["quantity"], "0.002")
        self.assertNotIn("position_id", result["close_order"])

    def test_fixed_quantity_monitor_does_not_plan_more_than_position_or_available(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor", "profile": "main",
            "trading_mode": "demo", "symbol": "BTCUSDT", "position_side": "LONG",
            "baseline": {"entry_price": "90000", "quantity": "0.002"},
            "condition": {"metric": "baseline_unrealized_pnl", "operator": ">=", "threshold": "3.6"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        position = {"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.003", "mark_price": "91800"}
        for short in (
            {"quantity": "0.001"}, {"available_quantity": "0.001"},
            {"availableQuantity": "0"}, {"available_quantity": "NaN"},
        ):
            with self.subTest(short=short):
                result = monitor.evaluate_monitor_task(task, [position | short])
                self.assertFalse(result["triggered"], result)
                self.assertEqual(result["reason"], "insufficient_close_quantity")
                self.assertNotIn("close_order", result)
        self.assertTrue(monitor.evaluate_monitor_task(task, [position | {"available_quantity": "0.002"}])["triggered"])

    def test_position_pnl_missing_on_matching_position_is_non_executable(self) -> None:
        task = {
            "task_type": "position_pnl_monitor", "profile": "main", "trading_mode": "demo",
            "symbol": "BTCUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">=", "threshold": "1"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        position = {"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.003"}
        try:
            result = monitor.evaluate_monitor_task(task, [position])
        except monitor.MonitorInputError as exc:
            self.fail(f"Missing PnL must leave the task non-executable: {exc}")
        self.assertFalse(result["triggered"], result)
        self.assertEqual(result["reason"], "pnl_not_found")

    def test_nonfinite_position_pnl_is_non_executable(self) -> None:
        task = self._account_bound_direction_monitor()
        position = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.01"}
        for pnls in (("NaN",), ("Infinity",), ("-Infinity",), ("Infinity", "-Infinity")):
            with self.subTest(pnls=pnls):
                result = monitor.evaluate_monitor_task(task, [{**position, "unrealized_pnl": pnl} for pnl in pnls])
                self.assertFalse(result["triggered"])
                self.assertEqual(result["reason"], "pnl_not_found")
                self.assertNotIn("close_order", result)
        self.assertTrue(monitor.evaluate_monitor_task(task, [{**position, "unrealized_pnl": "5"}])["triggered"])

    def test_nonfinite_available_quantity_blocks_a_full_position_close(self) -> None:
        task = self._account_bound_direction_monitor()
        row = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "1", "unrealized_pnl": "20"}
        for positions in ([row], [row, dict(row)]):
            for quantity in ("Infinity", "NaN", "-Infinity"):
                with self.subTest(members=len(positions), quantity=quantity):
                    invalid = [{**positions[0], "available_quantity": quantity}, *positions[1:]]
                    result = monitor.evaluate_monitor_task(task, invalid)
                    self.assertFalse(result["triggered"])
                    self.assertEqual(result["reason"], "insufficient_close_quantity")

    def test_nonfinite_matched_quantity_blocks_the_position_bucket(self) -> None:
        task = self._account_bound_direction_monitor()
        position = {"symbol": task["symbol"], "side": task["position_side"],
                    "quantity": "0.01", "unrealized_pnl": "5"}
        for size in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(size=size):
                result = monitor.evaluate_monitor_task(task, [position, {**position, "quantity": size}])
                self.assertFalse(result["triggered"])
                self.assertNotIn("close_order", result)

    def test_nonfinite_available_quantity_in_aggregated_baseline_cannot_be_ignored(self) -> None:
        task = self._account_bound_direction_monitor(task_type="order_baseline_pnl_monitor")
        position = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.01",
                    "mark_price": "100000"}
        result = monitor.evaluate_monitor_task(task, [
            {**position, "available_quantity": "Infinity"}, {**position, "available_quantity": "-Infinity"},
        ])
        self.assertFalse(result["triggered"])
        self.assertEqual(result["reason"], "insufficient_close_quantity")
        self.assertNotIn("close_order", result)

    def _prepare_and_confirm(
        self,
        task_json: dict[str, object],
        *,
        now_ms: int = 1000,
    ) -> dict[str, object]:
        prepared = monitor.prepare_confirmation(task_json, now_ms=now_ms)
        return monitor.confirm_task(
            prepared["task"],
            confirm_monitor=True,
            confirmation_token=prepared["confirmation_token"],
            now_ms=now_ms + 1,
        )

    def test_symbol_price_monitor_is_no_longer_supported(self) -> None:
        task_json = {
            "task_type": "symbol_price_monitor",
            "profile": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "last_price",
                "operator": ">",
                "threshold": "70000",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
                "quantity": "0.01",
            },
            "callback": {"type": "current_thread"},
        }

        with self.assertRaisesRegex(monitor.MonitorInputError, "unsupported task_type"):
            monitor.normalize_task(task_json, now_ms=1000)

        parser = monitor.build_parser()
        self.assertIsNone(parser._subparsers._group_actions[0].choices.get("build-price-order"))
        self.assertIsNone(parser._subparsers._group_actions[0].choices.get("submit-price-order"))
        self.assertIsNone(parser._subparsers._group_actions[0].choices.get("reconcile-price-order"))

    def test_position_pnl_monitor_defaults_to_five_seconds_and_rejects_too_fast(self) -> None:
        base_task = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">=",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
            },
            "callback": {"type": "current_thread"},
        }

        task = monitor.normalize_task(base_task, now_ms=1000)

        self.assertEqual(task["frequency_seconds"], 5)
        self.assertEqual(task["trading_mode"], "demo")
        self.assertEqual(task["environment"]["trading_mode"], "demo")

        too_fast = dict(base_task)
        too_fast["frequency_seconds"] = 2
        with self.assertRaisesRegex(monitor.MonitorInputError, "frequency_seconds"):
            monitor.normalize_task(too_fast, now_ms=1000)

    def test_position_pnl_monitor_requires_explicit_trading_mode(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">=",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
            },
            "callback": {"type": "current_thread"},
        }

        with self.assertRaisesRegex(monitor.MonitorInputError, "trading_mode is required"):
            monitor.normalize_task(task_json, now_ms=1000)

    def test_position_pnl_monitor_accepts_explicit_demo_trading_mode(self) -> None:
        task = monitor.normalize_task(
            {
                "task_type": "position_pnl_monitor",
                "profile": "demo-profile",
                "trading_mode": "demo",
                "symbol": "BTCSUSDT",
                "position_side": "LONG",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">",
                    "threshold": "10",
                },
                "action": {
                    "type": "market_close",
                    "target": "LONG",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )

        self.assertEqual(task["trading_mode"], "demo")
        self.assertEqual(task["environment"]["trading_mode"], "demo")
        self.assertFalse(task["environment"]["uses_real_funds"])

    def test_order_baseline_monitor_normalizes_baseline_and_fixed_quantity(self) -> None:
        task = monitor.normalize_task(
            {
                "task_id": "mon_order_baseline",
                "task_type": "order_baseline_pnl_monitor",
                "profile": "demo-profile",
                "trading_mode": "demo",
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "baseline": {
                    "entry_price": "70000",
                    "quantity": "0.01",
                },
                "condition": {
                    "metric": "baseline_unrealized_pnl",
                    "operator": ">",
                    "threshold": "0",
                },
                "action": {
                    "type": "market_close",
                    "target": "LONG",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )

        self.assertEqual(task["task_type"], "order_baseline_pnl_monitor")
        self.assertEqual(task["baseline"], {"entry_price": "70000", "quantity": "0.01"})
        self.assertEqual(task["condition"]["metric"], "baseline_unrealized_pnl")
        self.assertEqual(task["action"]["quantity"], "0.01")

        mismatched_quantity = json.loads(json.dumps(task))
        mismatched_quantity["action"]["quantity"] = "0.02"
        with self.assertRaisesRegex(monitor.MonitorInputError, "baseline.quantity"):
            monitor.normalize_task(mismatched_quantity, now_ms=1000)

    def test_order_baseline_pnl_trigger_uses_long_baseline_quantity(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "baseline": {"entry_price": "70000", "quantity": "0.01"},
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        positions = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "quantity": "0.05",
                "current_price": "70010",
                "unrealized_pnl": "9.99",
            }
        ]

        result = monitor.evaluate_order_baseline_pnl_task(task, positions)

        self.assertTrue(result["triggered"])
        self.assertEqual(result["trigger_snapshot"]["baseline_unrealized_pnl"], "0.10")
        self.assertEqual(result["trigger_snapshot"]["current_price"], "70010")
        self.assertEqual(result["trigger_snapshot"]["baseline_entry_price"], "70000")
        self.assertEqual(result["close_order"]["quantity"], "0.01")
        self.assertEqual(result["close_order"]["side"], "SELL")

    def test_order_baseline_pnl_trigger_uses_short_formula(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "SHORT",
            "baseline": {"entry_price": "70000", "quantity": "0.02"},
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
            },
            "callback": {"type": "current_thread"},
        }
        positions = [{"symbol": "BTCUSDT", "side": "SHORT", "quantity": "0.02", "markPrice": "69980"}]

        result = monitor.evaluate_order_baseline_pnl_task(task, positions)

        self.assertTrue(result["triggered"])
        self.assertEqual(result["trigger_snapshot"]["baseline_unrealized_pnl"], "0.40")
        self.assertEqual(result["close_order"]["side"], "BUY")

    def test_order_baseline_pnl_missing_current_price_does_not_trigger(self) -> None:
        task = {
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "baseline": {"entry_price": "70000", "quantity": "0.01"},
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        result = monitor.evaluate_order_baseline_pnl_task(
            task,
            [{"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01"}],
        )

        self.assertFalse(result["triggered"])
        self.assertEqual(result["reason"], "price_not_found")
        self.assertNotIn("close_order", result)

    def test_nonfinite_baseline_current_price_is_non_executable(self) -> None:
        task = self._account_bound_direction_monitor(task_type="order_baseline_pnl_monitor")
        position = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.01"}
        for price in ("NaN", "Infinity", "-Infinity"):
            for price_field in ("position", "market_snapshot", "member"):
                with self.subTest(price=price, price_field=price_field):
                    if price_field == "position":
                        positions, payload = [{**position, "mark_price": price}], None
                    elif price_field == "market_snapshot":
                        positions, payload = [position], {"market_snapshot": {"current_price": price}}
                    else:
                        positions = [{**position, "mark_price": "100000"}, {**position, "mark_price": price}]
                        payload = {"market_snapshot": {"current_price": "100000"}}
                    result = monitor.evaluate_monitor_task(task, positions, account_payload=payload)
                    self.assertFalse(result["triggered"])
                    self.assertEqual(result["reason"], "price_not_found")
                    self.assertNotIn("close_order", result)

    def test_price_threshold_condition_error_points_to_official_conditional_orders(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo-profile",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "price",
                "operator": ">",
                "threshold": "70000",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with self.assertRaises(monitor.MonitorInputError) as raised:
            monitor.normalize_task(task_json, now_ms=1000)

        message = str(raised.exception)
        self.assertIn("unrealized_pnl", message)
        self.assertIn("weex-trader-skill", message)
        self.assertIn("official conditional orders", message)

    def test_confirmation_fingerprint_binds_trading_mode(self) -> None:
        base_task = {
            "task_type": "position_pnl_monitor",
            "profile": "demo-profile",
            "trading_mode": "live",
            "symbol": "BTCSUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        live_task = dict(base_task, trading_mode="live")
        demo_task = dict(base_task, trading_mode="demo")

        self.assertNotEqual(
            monitor._confirmation_fingerprint(live_task),
            monitor._confirmation_fingerprint(demo_task),
        )

    def test_pnl_trigger_builds_directional_market_close_plan_without_live_execution(self) -> None:
        task = monitor.normalize_task(
            {
                "task_type": "position_pnl_monitor",
                "profile": "demo",
                "trading_mode": "live",
                "symbol": "ETHUSDT",
                "position_side": "SHORT",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">",
                    "threshold": "25",
                },
                "action": {
                    "type": "market_close",
                    "target": "SHORT",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )
        positions = [
            {
                "symbol": "ETHUSDT",
                "side": "SHORT",
                "size": "0.2",
                "unrealizePnl": "31.5",
            }
        ]

        result = monitor.evaluate_pnl_task(task, positions)

        self.assertTrue(result["triggered"])
        self.assertEqual(result["reason"], "condition_matched")
        self.assertEqual(result["execution_delegate"], "weex-trader-skill")
        self.assertEqual(
            result["close_order"],
            {
                "symbol": "ETHUSDT",
                "side": "BUY",
                "position_side": "SHORT",
                "order_type": "MARKET",
                "quantity": "0.2",
            },
        )

    def test_live_delegate_plan_carries_trading_mode(self) -> None:
        task = monitor.normalize_task(
            {
                "task_type": "position_pnl_monitor",
                "profile": "demo-profile",
                "trading_mode": "demo",
                "symbol": "BTCSUSDT",
                "position_side": "LONG",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">",
                    "threshold": "10",
                },
                "action": {
                    "type": "market_close",
                    "target": "LONG",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )
        evaluation_result = {
            "triggered": True,
            "close_order": {
                "symbol": "BTCSUSDT",
                "side": "SELL",
                "position_side": "LONG",
                "order_type": "MARKET",
                "quantity": "0.01",
            },
            "trigger_snapshot": {"unrealized_pnl": "11"},
        }

        plan = monitor.build_live_delegate_plan(task, evaluation_result, purpose="dry-run-trigger")

        self.assertEqual(plan["trading_mode"], "demo")
        self.assertEqual(plan["environment"]["trading_mode"], "demo")
        self.assertEqual(plan["requires_trading_mode_authorization"], True)
        self.assertEqual(plan["requires_real_trading_authorization"], False)
        self.assertEqual(plan["requires_demo_trading_authorization"], True)
        self.assertNotIn("requires_trading_environment_authorization", plan)
        self.assertNotIn("requires_real_trading_environment_authorization", plan)
        self.assertNotIn("requires_simulated_futures_environment_authorization", plan)
        self.assertNotIn("requires_demo_account_authorization", plan)
        self.assertIn("--trading-mode demo", plan["instruction"])

    def test_collect_live_account_payload_delegates_with_task_trading_mode(self) -> None:
        task = monitor.normalize_task(
            {
                "task_type": "position_pnl_monitor",
                "profile": "demo-profile",
                "trading_mode": "demo",
                "symbol": "BTCSUSDT",
                "position_side": "LONG",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">",
                    "threshold": "10",
                },
                "action": {
                    "type": "market_close",
                    "target": "LONG",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )

        with mock.patch.object(
            monitor,
            "_run_json_command",
            return_value={"positions": [], "trading_mode": "demo"},
        ) as run_mock:
            payload = monitor._collect_live_account_payload(task)

        command = run_mock.call_args.args[0]
        self.assertEqual(payload["trading_mode"], "demo")
        self.assertIn("--trading-mode", command)
        self.assertIn("demo", command)

    def test_confirm_requires_explicit_monitor_confirmation_before_active_task_is_saved(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            with self.assertRaisesRegex(monitor.MonitorInputError, "confirm-monitor"):
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                    monitor.confirm_task(task_json, confirm_monitor=False, now_ms=1000)
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with self.assertRaisesRegex(monitor.MonitorInputError, "confirmation-token"):
                    monitor.confirm_task(task_json, confirm_monitor=True, now_ms=1000)
                prepared = monitor.prepare_confirmation(task_json, now_ms=1000)
                confirmed = monitor.confirm_task(
                    prepared["task"],
                    confirm_monitor=True,
                    confirmation_token=prepared["confirmation_token"],
                    now_ms=1001,
                )
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(confirmed["status"], "active")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], confirmed["task_id"])
        self.assertEqual(
            [event["event_type"] for event in events],
            ["task_confirmation_rendered", "task_confirmed"],
        )

    def test_load_events_redacts_confirmation_tokens(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                prepared = monitor.prepare_confirmation(task_json, now_ms=1000)
                token = prepared["confirmation_token"]
                events = monitor.load_events(prepared["task"]["task_id"])

        rendered_event = events[0]
        self.assertEqual(rendered_event["event_type"], "task_confirmation_rendered")
        self.assertIn("confirmation_token", rendered_event["payload"])
        self.assertNotEqual(rendered_event["payload"]["confirmation_token"], token)
        self.assertEqual(rendered_event["payload"]["confirmation_token"], "<redacted>")

    def test_explicit_pnl_close_quantity_must_be_positive(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "25",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
                "quantity": "0",
            },
            "callback": {"type": "current_thread"},
        }

        with self.assertRaisesRegex(monitor.MonitorInputError, "action.quantity"):
            monitor.normalize_task(task_json, now_ms=1000)

    def test_monitor_market_scope_is_futures_only(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "market": "spot",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with self.assertRaisesRegex(monitor.MonitorInputError, "market"):
            monitor.normalize_task(task_json, now_ms=1000)

    def test_confirm_persists_to_sqlite_and_writes_event(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

                self.assertTrue(monitor.db_path().exists())

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "active")
        self.assertEqual([event["event_type"] for event in events], ["task_confirmation_rendered", "task_confirmed"])
        self.assertEqual(events[-1]["payload"]["status"], "active")

    def test_monitor_store_uses_owner_only_permissions(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            home = Path(tempdir) / "monitor-home"
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": str(home)}, clear=False):
                monitor.prepare_confirmation(task_json, now_ms=1000)

                home_mode = home.stat().st_mode & 0o777
                db_mode = monitor.db_path().stat().st_mode & 0o777

        self.assertEqual(home_mode, 0o700)
        self.assertEqual(db_mode, 0o600)

    def test_confirmation_token_consumption_detects_concurrent_use(self) -> None:
        task = monitor.normalize_task(
            {
                "task_id": "mon_token_race",
                "task_type": "position_pnl_monitor",
                "profile": "demo",
                "trading_mode": "live",
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "condition": {
                    "metric": "unrealized_pnl",
                    "operator": ">",
                    "threshold": "10",
                },
                "action": {
                    "type": "market_close",
                    "target": "LONG",
                },
                "callback": {"type": "current_thread"},
            },
            now_ms=1000,
        )

        class FakeCursor:
            def __init__(self, rowcount: int) -> None:
                self.rowcount = rowcount

        class FakeConnection:
            def __init__(self) -> None:
                self.update_sql = ""

            def execute(self, sql: str, params: tuple[object, ...] = ()) -> object:
                if sql.lstrip().upper().startswith("SELECT"):
                    return self
                if sql.lstrip().upper().startswith("UPDATE"):
                    self.update_sql = sql
                    if "used_at_ms IS NULL" in sql:
                        return FakeCursor(rowcount=0)
                    return FakeCursor(rowcount=1)
                raise AssertionError(f"unexpected SQL: {sql}")

            def fetchone(self) -> dict[str, object]:
                return {
                    "task_id": task["task_id"],
                    "task_hash": monitor._confirmation_fingerprint(task),
                    "used_at_ms": 1500,
                }

        fake_conn = FakeConnection()

        with self.assertRaisesRegex(monitor.MonitorInputError, "already been used"):
            monitor._consume_confirmation_token(
                fake_conn,  # type: ignore[arg-type]
                confirmation_token="token-race",
                task=task,
                used_at_ms=2000,
            )
        self.assertIn("used_at_ms IS NULL", fake_conn.update_sql)

    def test_cancel_updates_sqlite_status_and_writes_event(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)
                cancelled = monitor.cancel_task(confirmed["task_id"], now_ms=2000)
                self.assertEqual(monitor.cancel_task(confirmed["task_id"], now_ms=3000), cancelled)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled.get("cancel_reason"), "monitor_cancelled_by_user")
        self.assertEqual(tasks[0]["status"], "cancelled")
        self.assertEqual(tasks[0].get("cancel_reason"), "monitor_cancelled_by_user")
        self.assertEqual(events[-1]["payload"]["task"].get("cancel_reason"), "monitor_cancelled_by_user")
        self.assertEqual(
            [event["event_type"] for event in events],
            ["task_confirmation_rendered", "task_confirmed", "task_cancelled"],
        )

    def test_legacy_cancel_noop_keeps_original_json_store_visible(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                completed = {**self._account_bound_direction_monitor(), "status": "completed"}
                other = {**completed, "task_id": "mon_legacy_other", "status": "active"}
                cancelled = {**completed, "task_id": "mon_legacy_cancelled", "status": "cancelled"}
                monitor.tasks_path().write_text(json.dumps([completed, other, cancelled]), encoding="utf-8")
                with self.assertRaisesRegex(monitor.MonitorInputError, "task_id not found"):
                    monitor.cancel_task("mon_missing", now_ms=1000)
                self.assertFalse(monitor.db_path().exists())
                self.assertEqual(monitor.cancel_task(completed["task_id"], now_ms=1001), completed)
                self.assertEqual(monitor.cancel_task(cancelled["task_id"], now_ms=1002), cancelled)
                self.assertFalse(monitor.db_path().exists())
                self.assertEqual(monitor.load_tasks(), [completed, other, cancelled])

    def test_confirmation_text_mentions_task_details_without_internal_flags(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        text = monitor.render_confirmation_text(task_json, now_ms=1000)

        self.assertIn("自动化监控", text)
        self.assertIn("BTCUSDT", text)
        self.assertIn("多单", text)
        self.assertIn("未实现盈亏 > 50", text)
        self.assertIn("授权使用真实盘", text)
        self.assertTrue(text.startswith("当前交易环境： 真实盘\n"))
        self.assertIn("资金说明: 会使用真实资金", text)
        self.assertNotIn("盘别:", text)
        self.assertIn("请回复：确认", text)
        self.assertNotIn("确认启动监控", text)
        self.assertNotIn("--confirm-monitor", text)
        self.assertNotIn("--confirm-live", text)

    def test_demo_confirmation_text_labels_demo_market_close_action(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": "<",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
                "quantity": "0.001",
            },
            "callback": {"type": "current_thread"},
        }

        text = monitor.render_confirmation_text(task_json, now_ms=1000)

        self.assertTrue(text.startswith("当前交易环境： 模拟盘\n"))
        self.assertIn("资金说明: 不会使用真实资金", text)
        self.assertNotIn("盘别:", text)
        self.assertNotIn("盘别: demo", text)
        self.assertIn("提交模拟盘市价平多单", text)
        self.assertNotIn("提交真实市价平多单", text)

    def test_demo_confirmation_text_labels_demo_position_snapshot(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "1",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        position_snapshot = {
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": "0.001",
            "unrealized_pnl": "2",
        }

        zh_text = monitor.render_confirmation_text(
            task_json,
            now_ms=1000,
            position_snapshot=position_snapshot,
            language="zh",
        )
        en_text = monitor.render_confirmation_text(
            task_json,
            now_ms=1000,
            position_snapshot=position_snapshot,
            language="en",
        )

        self.assertIn("已匹配模拟盘持仓", zh_text)
        self.assertNotIn("已匹配真实持仓", zh_text)
        self.assertIn("Matched simulated futures position", en_text)
        self.assertNotIn("Matched simulated account position", en_text)
        self.assertNotIn("Matched demo position", en_text)
        self.assertNotIn("Matched live position", en_text)

    def test_demo_dry_run_thread_report_uses_demo_authorization_wording(self) -> None:
        report = monitor.render_thread_report(
            {
                "task_id": "demo-task",
                "live_delegate_plan": {
                    "trading_mode": "demo",
                    "environment": {
                        "trading_mode": "demo",
                        "uses_real_funds": False,
                    },
                },
                "result": {
                    "triggered": True,
                    "trigger_snapshot": {
                        "symbol": "BTCUSDT",
                        "position_side": "LONG",
                        "unrealized_pnl": "-1",
                        "operator": "<",
                        "threshold": "0",
                    },
                    "close_order": {
                        "symbol": "BTCUSDT",
                        "side": "SELL",
                        "position_side": "LONG",
                        "order_type": "MARKET",
                        "quantity": "0.001",
                    },
                },
            }
        )

        self.assertTrue(report.startswith("当前交易环境： 模拟盘\n"))
        self.assertIn("Demo trading authorization is required", report)
        self.assertNotIn("Demo-account authorization is required", report)
        self.assertNotIn("Real-account authorization is required", report)

    def test_english_confirmation_text_uses_simple_localized_reply_word(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": "<",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        text = monitor.render_confirmation_text(task_json, now_ms=1000, language="en")

        self.assertTrue(text.startswith("Current trading mode: real trading\n"))
        self.assertIn("Automated Monitor Confirmation", text)
        self.assertIn("Monitor target: BTCUSDT long position", text)
        self.assertIn("Funds: uses real funds", text)
        self.assertNotIn("Trading environment:", text)
        self.assertNotIn("Trading mode: real account", text)
        self.assertNotIn("Trading mode: real trading (uses real funds)", text)
        self.assertIn("Trigger condition: Unrealized PnL < 0", text)
        self.assertIn("Reply: confirm", text)
        self.assertNotIn("Trading mode: live", text)
        self.assertNotIn("Reply: 确认", text)
        self.assertNotIn("请回复", text)
        self.assertNotIn("--confirm-monitor", text)
        self.assertNotIn("--confirm-live", text)

    def test_confirmation_text_binds_close_quantity_semantics(self) -> None:
        fixed_quantity_task = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">=",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
                "quantity": "0.05",
            },
            "callback": {"type": "current_thread"},
        }
        matched_size_task = json.loads(json.dumps(fixed_quantity_task))
        del matched_size_task["action"]["quantity"]

        fixed_text = monitor.render_confirmation_text(fixed_quantity_task, now_ms=1000)
        matched_text = monitor.render_confirmation_text(matched_size_task, now_ms=1000)

        self.assertIn("平仓数量: 0.05", fixed_text)
        self.assertIn("平仓数量: 触发时匹配持仓数量", matched_text)

    def test_live_confirmation_text_includes_matched_position_snapshot(self) -> None:
        task_json = {
            "task_id": "mon_live_confirm",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "12.34",
                    "entry_price": "78000",
                    "margin_type": "CROSSED",
                    "leverage": "10",
                    "available_quantity": "0.008",
                    "liquidation_price": "65000",
                    "updated_time": "1710000000000",
                }
            ],
            "account_snapshot": {
                "available_balance": "123.45",
            },
            "market_snapshot": {
                "current_price": "78123.4",
            },
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload) as runner:
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                    )
                tasks = monitor.load_tasks()
                events = monitor.load_events(task_json["task_id"])

        runner.assert_called_once()
        self.assertEqual(prepared["task"]["status"], "draft")
        self.assertEqual(prepared["task"]["live_position_confirmation"]["quantity"], "0.01")
        self.assertEqual(prepared["duration_seconds"], 3600.0)
        self.assertIn("已匹配真实持仓", prepared["confirmation_text"])
        self.assertIn("BTCUSDT 多单", prepared["confirmation_text"])
        self.assertIn("持仓数量: 0.01", prepared["confirmation_text"])
        self.assertIn("当前未实现盈亏: 12.34", prepared["confirmation_text"])
        self.assertIn("仓位明细:", prepared["confirmation_text"])
        self.assertIn("开仓均价: 78000", prepared["confirmation_text"])
        self.assertIn("标记/最新价: 78123.4", prepared["confirmation_text"])
        self.assertIn("杠杆: 10", prepared["confirmation_text"])
        self.assertIn("保证金模式: CROSSED", prepared["confirmation_text"])
        self.assertIn("可平数量: 0.008", prepared["confirmation_text"])
        self.assertIn("强平价: 65000", prepared["confirmation_text"])
        self.assertIn("仓位更新时间: 1710000000000", prepared["confirmation_text"])
        self.assertIn("账户可用余额: 123.45", prepared["confirmation_text"])
        self.assertIn("确认快照时间:", prepared["confirmation_text"])
        self.assertIn("授权使用真实盘", prepared["confirmation_text"])
        self.assertTrue(prepared["confirmation_text"].startswith("当前交易环境： 真实盘\n"))
        self.assertNotIn("盘别:", prepared["confirmation_text"])
        self.assertIn("请回复：确认", prepared["confirmation_text"])
        self.assertNotIn("确认启动监控", prepared["confirmation_text"])
        self.assertNotIn("--confirm-live", prepared["confirmation_text"])
        self.assertNotIn("--confirm-monitor", prepared["confirmation_text"])
        self.assertEqual(tasks[0]["live_position_confirmation"]["quantity"], "0.01")
        self.assertEqual(tasks[0]["live_position_confirmation"]["entry_price"], "78000")
        self.assertEqual(tasks[0]["live_position_confirmation"]["current_price"], "78123.4")
        self.assertEqual(events[0]["payload"]["live_position_confirmation"]["quantity"], "0.01")

    def test_position_snapshot_accepts_official_liquidate_price_wire_name(self) -> None:
        task = {
            "task_type": "position_pnl_monitor",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "50"},
        }

        snapshot = monitor._position_snapshot_for_task(
            task,
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "quantity": "0.02",
                "unrealized_pnl": "-85.569",
                "liquidatePrice": "12345",
            },
            snapshot_at_ms=1000,
        )

        self.assertEqual(snapshot["liquidation_price"], "12345")

    def test_position_snapshot_entry_fallback_uses_open_value_not_current_notional(self) -> None:
        task = {
            "task_type": "position_pnl_monitor",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "50"},
        }

        snapshot = monitor._position_snapshot_for_task(
            task,
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "quantity": "0.02",
                "open_value": "1801.067",
                "notional": "1715.498",
                "unrealized_pnl": "-85.569",
            },
            snapshot_at_ms=1000,
        )

        self.assertEqual(snapshot["entry_price"], "90053.35")

    def test_position_snapshot_compacts_binary_float_artifacts(self) -> None:
        task = {
            "task_type": "position_pnl_monitor",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "50"},
        }

        snapshot = monitor._position_snapshot_for_task(
            task,
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "quantity": 0.02,
                "entry_price": 90053.34999999999,
                "mark_price": 85774.9,
                "unrealized_pnl": -85.569,
            },
            snapshot_at_ms=1000,
        )

        self.assertEqual(snapshot["entry_price"], "90053.35")

    def test_live_confirmation_text_warns_when_fixed_close_quantity_differs_from_aggregate_position(self) -> None:
        task_json = {
            "task_id": "mon_live_aggregate_warning",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "2",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
                "quantity": "0.01",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.022",
                    "unrealized_pnl": "-4.86",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    zh_prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                        language="zh",
                    )
                    en_prepared = monitor.prepare_live_confirmation(
                        dict(task_json, task_id="mon_live_aggregate_warning_en"),
                        duration_seconds=3600,
                        now_ms=2000,
                        language="en",
                    )

        self.assertIn("聚合持仓未实现盈亏", zh_prepared["confirmation_text"])
        self.assertIn("不是单笔订单独立盈亏", zh_prepared["confirmation_text"])
        self.assertIn("聚合持仓数量 0.022 与固定平仓数量 0.01 不同", zh_prepared["confirmation_text"])
        self.assertIn(
            "已匹配模拟盘持仓: BTCUSDT 多单, 持仓数量: 0.022, "
            "聚合持仓总未实现盈亏: -4.86, "
            "按固定平仓数量 0.01 折算未实现盈亏: -2.20909091",
            zh_prepared["confirmation_text"],
        )
        self.assertNotIn("当前未实现盈亏: -4.86", zh_prepared["confirmation_text"])
        self.assertIn("aggregate position unrealized PnL", en_prepared["confirmation_text"])
        self.assertIn("not isolated single-order PnL", en_prepared["confirmation_text"])
        self.assertIn(
            "aggregate position size 0.022 differs from fixed close quantity 0.01",
            en_prepared["confirmation_text"],
        )
        self.assertIn(
            "Matched simulated futures position: BTCUSDT long position, position size: 0.022, "
            "aggregate total unrealized PnL: -4.86, "
            "unrealized PnL prorated to fixed close quantity 0.01: -2.20909091",
            en_prepared["confirmation_text"],
        )
        self.assertNotIn("current unrealized PnL: -4.86", en_prepared["confirmation_text"])

    def test_order_baseline_live_confirmation_text_uses_baseline_scope(self) -> None:
        task_json = {
            "task_id": "mon_live_order_baseline",
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "baseline": {
                "entry_price": "70000",
                "quantity": "0.01",
            },
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.022",
                    "unrealized_pnl": "-4.86",
                }
            ],
            "market_snapshot": {"current_price": "70010"},
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                        language="zh",
                    )

        text = prepared["confirmation_text"]
        self.assertIn("订单基准估算未实现盈亏", text)
        self.assertIn("不是交易所原生单订单盈亏", text)
        self.assertIn("基准开仓价: 70000", text)
        self.assertIn("基准数量: 0.01", text)
        self.assertIn("当前基准估算未实现盈亏: 0.10", text)
        self.assertIn("聚合持仓数量 0.022", text)
        self.assertNotIn("按固定平仓数量 0.01 折算未实现盈亏", text)

    def test_live_confirmation_defaults_codex_reporting_to_one_minute(self) -> None:
        task_json = {
            "task_id": "mon_live_report_default",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "12.34",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                    )

        reporting = prepared["reporting"]
        agent_reporting = prepared["agent_reporting"]
        self.assertTrue(reporting["enabled"])
        self.assertEqual(reporting["interval_seconds"], 60)
        self.assertEqual(prepared["task"]["codex_reporting"]["interval_seconds"], 60)
        self.assertEqual(prepared["task"]["agent_reporting"]["interval_seconds"], 60)
        self.assertIn("状态汇报: 每 1 分钟", prepared["confirmation_text"])
        self.assertIn("mon_live_report_default", reporting["heartbeat_prompt"])
        self.assertIn("events --task-id mon_live_report_default", reporting["heartbeat_prompt"])
        self.assertIn("当前交易环境： 真实盘", reporting["heartbeat_prompt"])
        self.assertIn("Start the status report with this exact first line", reporting["heartbeat_prompt"])
        self.assertIn("sanitized summaries", reporting["heartbeat_prompt"])
        self.assertNotIn("include those", reporting["heartbeat_prompt"])
        self.assertIn("Do not output HTML entities", reporting["heartbeat_prompt"])
        self.assertIn("less than", reporting["heartbeat_prompt"])
        self.assertIn("小于", reporting["heartbeat_prompt"])
        self.assertNotIn("&lt;", reporting["heartbeat_prompt"])
        self.assertNotIn("&gt;", reporting["heartbeat_prompt"])
        self.assertIn("codex", agent_reporting["runtimes"])
        self.assertIn("claude_code", agent_reporting["runtimes"])
        self.assertIn("openclaw", agent_reporting["runtimes"])
        self.assertEqual(agent_reporting["runtimes"]["claude_code"]["type"], "claude_code_loop")
        self.assertIn("/loop 1m", agent_reporting["runtimes"]["claude_code"]["loop_command"])
        self.assertIn(
            "events --task-id mon_live_report_default",
            agent_reporting["runtimes"]["claude_code"]["loop_prompt"],
        )
        self.assertIn(
            "Do not output HTML entities",
            agent_reporting["runtimes"]["claude_code"]["loop_prompt"],
        )
        self.assertEqual(agent_reporting["runtimes"]["openclaw"]["type"], "openclaw_cron")
        self.assertEqual(
            agent_reporting["runtimes"]["openclaw"]["create_job_args"][:8],
            [
                "openclaw",
                "cron",
                "add",
                "--name",
                "WEEX monitor mon_live_report_default status",
                "--every",
                "1m",
                "--session",
            ],
        )
        self.assertEqual(
            agent_reporting["runtimes"]["openclaw"]["create_job_args"][7:12],
            ["--session", "current", "--session-key", "<current-session-key>", "--message"],
        )
        self.assertIn(
            "events --task-id mon_live_report_default",
            agent_reporting["runtimes"]["openclaw"]["message"],
        )
        self.assertIn(
            "Do not output HTML entities",
            agent_reporting["runtimes"]["openclaw"]["message"],
        )

    def test_live_confirmation_accepts_explicit_codex_reporting_interval(self) -> None:
        task_json = {
            "task_id": "mon_live_report_explicit",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "12.34",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        reporting_interval_seconds=120,
                        now_ms=1000,
                    )

        self.assertEqual(prepared["reporting"]["interval_seconds"], 120)
        self.assertEqual(prepared["reporting"]["rrule"], "FREQ=MINUTELY;INTERVAL=2")
        self.assertEqual(prepared["agent_reporting"]["runtimes"]["claude_code"]["interval"], "2m")
        self.assertIn("/loop 2m", prepared["agent_reporting"]["runtimes"]["claude_code"]["loop_command"])
        self.assertIn("--every", prepared["agent_reporting"]["runtimes"]["openclaw"]["create_job_args"])
        self.assertIn("2m", prepared["agent_reporting"]["runtimes"]["openclaw"]["create_job_args"])
        self.assertIn("状态汇报: 每 2 分钟", prepared["confirmation_text"])

    def test_live_confirmation_reports_cadence_without_claiming_a_scheduler(self) -> None:
        task = self._account_bound_direction_monitor()
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"],
                    "position_side": task["position_side"], "quantity": "0.001"}
        for language, interval, expected in (
            ("zh", None, "状态汇报: 每 1 分钟（当前会话支持定期汇报时）"),
            ("en", 120, "Status reporting: every 2 minutes if the current session supports scheduled reporting"),
        ):
            with (
                self.subTest(language=language),
                tempfile.TemporaryDirectory() as tempdir,
                mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
                mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot),
            ):
                prepared = monitor.prepare_live_confirmation(
                    task, duration_seconds=180, reporting_interval_seconds=interval, now_ms=1000, language=language,
                )
                self.assertIn(expected, prepared["confirmation_text"].splitlines())

    def test_live_confirmation_rejects_invalid_reporting_interval_before_account_read(self) -> None:
        task = self._account_bound_direction_monitor()
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"],
                    "position_side": task["position_side"], "quantity": "0.001"}
        with tempfile.TemporaryDirectory() as tempdir:
            with (
                mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
                mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot) as collect,
            ):
                with self.assertRaisesRegex(monitor.MonitorInputError, "whole-minute interval"):
                    monitor.prepare_live_confirmation(
                        task, duration_seconds=60, reporting_interval_seconds=90, now_ms=1000,
                    )
                collect.assert_not_called()
                self.assertEqual(monitor.load_tasks(), [])

    def test_live_confirmation_text_marks_missing_position_details_as_not_returned(self) -> None:
        task_json = {
            "task_id": "mon_live_confirm_missing_details",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "12.34",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                    )

        self.assertIn("开仓均价: 未返回", prepared["confirmation_text"])
        self.assertIn("标记/最新价: 未返回", prepared["confirmation_text"])
        self.assertIn("杠杆: 未返回", prepared["confirmation_text"])
        self.assertIn("保证金模式: 未返回", prepared["confirmation_text"])
        self.assertIn("可平数量: 未返回", prepared["confirmation_text"])
        self.assertIn("强平价: 未返回", prepared["confirmation_text"])
        self.assertIn("账户可用余额: 未返回", prepared["confirmation_text"])

    def test_english_live_confirmation_marks_missing_position_details_as_not_returned(self) -> None:
        task_json = {
            "task_id": "mon_live_confirm_missing_details_en",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "12.34",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(
                        task_json,
                        duration_seconds=3600,
                        now_ms=1000,
                        language="en",
                    )

        self.assertIn("entry price: not returned", prepared["confirmation_text"])
        self.assertIn("mark/latest price: not returned", prepared["confirmation_text"])
        self.assertIn("leverage: not returned", prepared["confirmation_text"])
        self.assertIn("margin mode: not returned", prepared["confirmation_text"])
        self.assertIn("closable quantity: not returned", prepared["confirmation_text"])
        self.assertIn("liquidation price: not returned", prepared["confirmation_text"])
        self.assertIn("account available balance: not returned", prepared["confirmation_text"])
        self.assertNotIn("未返回", prepared["confirmation_text"])
        self.assertEqual(prepared["live_position_confirmation"]["entry_price"], "not returned")
        self.assertEqual(prepared["live_position_confirmation"]["account_available_balance"], "not returned")

    def test_live_confirmation_requires_matching_live_position(self) -> None:
        task_json = {
            "task_id": "mon_live_confirm_missing",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    with self.assertRaisesRegex(monitor.MonitorInputError, "live position"):
                        monitor.prepare_live_confirmation(task_json, duration_seconds=3600, now_ms=1000)
                tasks = monitor.load_tasks()

        self.assertEqual(tasks, [])

    def test_confirm_text_cli_persists_draft_and_confirm_requires_token(self) -> None:
        task_json = {
            "task_id": "mon_cli_confirm",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            env = {**os.environ, "WEEX_MONITOR_SKILL_HOME": tempdir}
            rendered = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "confirm-text",
                    "--task-json",
                    json.dumps(task_json),
                ],
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
            rendered_payload = json.loads(rendered.stdout)
            self.assertIn("自动化监控", rendered_payload["confirmation_text"])
            self.assertIn("confirmation_token", rendered_payload)
            self.assertEqual(rendered_payload["task"]["status"], "draft")

            rejected = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "confirm",
                    "--task-json",
                    json.dumps(rendered_payload["task"]),
                    "--confirm-monitor",
                ],
                text=True,
                capture_output=True,
                check=False,
                env=env,
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("confirmation-token", rejected.stderr)
            self.assertIn("confirm-text returned task", rejected.stderr)

            confirmed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "confirm",
                    "--task-json",
                    json.dumps(rendered_payload["task"]),
                    "--confirm-monitor",
                    "--confirmation-token",
                    rendered_payload["confirmation_token"],
                ],
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
            confirmed_payload = json.loads(confirmed.stdout)

        self.assertEqual(confirmed_payload["status"], "active")

    def test_list_accepts_pretty_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {**os.environ, "WEEX_MONITOR_SKILL_HOME": tempdir}
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "list", "--pretty"],
                text=True,
                capture_output=True,
                check=False,
                env=env,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), [])

    def test_confirm_text_live_requires_duration_in_help_and_parser(self) -> None:
        help_result = subprocess.run(
            [sys.executable, str(SCRIPT), "confirm-text-live", "--help"],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--duration-seconds", help_result.stdout)
        self.assertIn("required", help_result.stdout.lower())

        parser = monitor.build_parser()
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            with self.assertRaises(SystemExit):
                parser.parse_args(["confirm-text-live", "--task-json", "{}"])
        self.assertIn("--duration-seconds", stderr.getvalue())

    def test_run_loop_missing_mode_error_mentions_confirm_demo(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = {**os.environ, "WEEX_MONITOR_SKILL_HOME": tempdir}
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "run-loop"],
                text=True,
                capture_output=True,
                check=False,
                env=env,
            )

        self.assertEqual(completed.returncode, 2)
        self.assertIn("--confirm-demo", completed.stderr)

    def test_prepare_confirmation_refuses_to_overwrite_non_draft_task(self) -> None:
        task_json = {
            "task_id": "mon_no_overwrite",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "10",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)

                with self.assertRaisesRegex(monitor.MonitorInputError, "non-draft"):
                    monitor.prepare_confirmation(task_json, now_ms=2000)

                with mock.patch.object(monitor, "_run_json_command") as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "non-draft"):
                        monitor.prepare_live_confirmation(
                            task_json,
                            duration_seconds=3600,
                            now_ms=3000,
                        )
                completed = dict(confirmed)
                completed["status"] = "completed"
                with monitor._connect() as conn:
                    monitor._upsert_task(conn, completed, updated_at_ms=4000)

                with self.assertRaisesRegex(monitor.MonitorInputError, "non-draft"):
                    monitor.prepare_confirmation(task_json, now_ms=5000)
                tasks = monitor.load_tasks()

        runner.assert_not_called()
        self.assertEqual(confirmed["status"], "active")
        self.assertEqual(tasks[0]["status"], "completed")

    def test_idempotency_key_is_deterministic_and_changes_with_condition(self) -> None:
        task_json = {
            "task_id": "mon_fixed",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        changed = json.loads(json.dumps(task_json))
        changed["condition"]["threshold"] = "75"

        first = monitor.build_idempotency_key(task_json, "pnl-trigger")
        second = monitor.build_idempotency_key(task_json, "pnl-trigger")
        third = monitor.build_idempotency_key(changed, "pnl-trigger")

        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertTrue(first.startswith("monitor:mon_fixed:pnl-trigger:"))

    def test_run_once_dry_run_records_trigger_without_live_execution(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "25",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
            },
            "callback": {"type": "current_thread"},
        }
        positions = [
            {
                "symbol": "ETHUSDT",
                "side": "SHORT",
                "size": "0.2",
                "unrealizePnl": "31.5",
            }
        ]
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)
                results = monitor.run_once_dry_run(positions, now_ms=2000)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["result"]["triggered"])
        self.assertEqual(results[0]["dry_run"], True)
        self.assertEqual(tasks[0]["status"], "triggered")
        self.assertEqual(results[0]["result"]["execution_delegate"], "weex-trader-skill")
        self.assertIn("idempotency_key", results[0])
        self.assertNotIn("exchange_response", results[0])
        self.assertEqual(
            [event["event_type"] for event in events],
            ["task_confirmation_rendered", "task_confirmed", "dry_run_evaluated", "dry_run_triggered"],
        )

    def test_run_loop_dry_run_is_one_shot_and_returns_thread_report(self) -> None:
        task_json = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "25",
            },
            "action": {
                "type": "market_close",
                "target": "SHORT",
            },
            "callback": {"type": "current_thread"},
        }
        positions_sequence = [
            [
                {
                    "symbol": "ETHUSDT",
                    "side": "SHORT",
                    "size": "0.2",
                    "unrealizePnl": "31.5",
                }
            ],
            [
                {
                    "symbol": "ETHUSDT",
                    "side": "SHORT",
                    "size": "0.2",
                    "unrealizePnl": "50",
                }
            ],
        ]
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)
                loop_result = monitor.run_loop_dry_run(
                    positions_sequence,
                    iterations=2,
                    sleep_seconds=0,
                    now_ms=2000,
                )
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(loop_result["dry_run"], True)
        self.assertEqual(loop_result["iterations_requested"], 2)
        self.assertEqual(loop_result["iterations_completed"], 2)
        self.assertEqual(loop_result["triggered_count"], 1)
        self.assertEqual(tasks[0]["status"], "triggered")
        self.assertIn("thread_report", loop_result["iterations"][0]["results"][0])
        self.assertTrue(
            loop_result["iterations"][0]["results"][0]["thread_report"].startswith(
                "当前交易环境： 真实盘\n"
            )
        )
        self.assertIn("Real trading authorization is required", loop_result["iterations"][0]["results"][0]["thread_report"])
        self.assertNotIn("Real-account authorization is required", loop_result["iterations"][0]["results"][0]["thread_report"])
        self.assertNotIn("授权使用真实账户", loop_result["iterations"][0]["results"][0]["thread_report"])
        self.assertEqual(
            [event["event_type"] for event in events],
            ["task_confirmation_rendered", "task_confirmed", "dry_run_evaluated", "dry_run_triggered"],
        )

    def test_dry_run_reports_carry_the_task_mode_before_and_after_trigger(self) -> None:
        task = self._account_bound_direction_monitor()
        position = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.01"}
        snapshots = [[{**position, "unrealized_pnl": "-100"}], [{**position, "unrealized_pnl": "100"}]]
        for mode, label in (("demo", "模拟盘"), ("live", "真实盘")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                    self._prepare_and_confirm({**task, "trading_mode": mode})
                    loop = monitor.run_loop_dry_run(snapshots, iterations=2, now_ms=2000)
                    eval_events = [event for event in monitor.load_events(task["task_id"])
                                   if event["event_type"] == "dry_run_evaluated"]
                results = [item["results"][0] for item in loop["iterations"]]
                self.assertEqual([result["result"]["triggered"] for result in results], [False, True])
                self.assertNotIn("live_delegate_plan", results[0])
                self.assertEqual(len(eval_events), 2)
                for result, event in zip(results, eval_events):
                    self.assertTrue(result["thread_report"].startswith(f"当前交易环境： {label}\n"))
                    self.assertEqual(event["payload"]["thread_report"], result["thread_report"])

    def test_trigger_result_builds_live_delegate_plan_without_submitting(self) -> None:
        task_json = {
            "task_id": "mon_delegate",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "ETHUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "25",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        result = monitor.evaluate_pnl_task(
            task_json,
            [{"symbol": "ETHUSDT", "side": "LONG", "size": "0.3", "unrealizePnl": "31.5"}],
        )

        delegate_plan = monitor.build_live_delegate_plan(task_json, result, purpose="pnl-trigger")

        self.assertEqual(delegate_plan["delegate_skill"], "weex-trader-skill")
        self.assertEqual(delegate_plan["requires_real_trading_authorization"], True)
        self.assertNotIn("requires_real_trading_environment_authorization", delegate_plan)
        self.assertNotIn("requires_live_account_authorization", delegate_plan)
        self.assertEqual(delegate_plan["mutating_request_submitted"], False)
        self.assertEqual(delegate_plan["close_order"]["side"], "SELL")
        self.assertTrue(delegate_plan["idempotency_key"].startswith("monitor:mon_delegate:pnl-trigger:"))

    def test_run_live_once_rejects_forged_active_task_without_persisted_confirmation(self) -> None:
        forged_active_task = {
            "task_id": "mon_pnl_forged",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "status": "active",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                task = monitor.normalize_task(forged_active_task, now_ms=1000)
                task["status"] = "active"
                with monitor._connect() as conn:
                    monitor._upsert_task(conn, task, updated_at_ms=1000)
                with mock.patch.object(monitor, "_run_json_command") as runner:
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                tasks = monitor.load_tasks()
                events = monitor.load_events(task["task_id"])

        self.assertEqual(results[0]["status"], "review_required")
        self.assertEqual(results[0]["result"]["reason"], "missing_monitor_confirmation")
        self.assertEqual(tasks[0]["status"], "review_required")
        runner.assert_not_called()
        self.assertIn("live_order_failed", [event["event_type"] for event in events])

    def test_run_live_once_requires_review_for_fixed_quantity_separated_closes(self) -> None:
        for task_type in ("position_pnl_monitor", "order_baseline_pnl_monitor"):
            with self.subTest(task_type=task_type), tempfile.TemporaryDirectory() as tempdir:
                baseline = task_type == "order_baseline_pnl_monitor"
                task = {
                    "task_id": "mon_separated_fixed", "task_type": task_type,
                    "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
                    "condition": {"metric": "baseline_unrealized_pnl" if baseline else "unrealized_pnl",
                                  "operator": ">", "threshold": "0"},
                    "action": {"type": "market_close", "target": "LONG", "quantity": "0.001"},
                    "callback": {"type": "current_thread"},
                }
                if baseline:
                    task["baseline"] = {"order_id": "1002", "entry_price": "2000", "quantity": "0.001"}
                account = {
                    **MONITOR_ACCOUNT_RECEIPT,
                    "positions": [{"symbol": "ETHUSDT", "side": "LONG", "position_id": "1001",
                                   "separated_open_order_id": "1002", "position_mode": "SEPARATED",
                                   "quantity": "0.001", "unrealized_pnl": "1"}],
                    "market_snapshot": {"current_price": "2010"}, "partial": False, "degraded_reasons": [],
                }
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                    self._confirm_bound_account(task)
                    with (
                        mock.patch.object(monitor, "_collect_live_account_payload", return_value=account),
                        mock.patch.object(monitor, "_run_json_command", side_effect=[
                            {"intent_id": "test-intent", "risk_signature": "test-signature"},
                            {"ok": True, "orderId": "1010", "status": "FILLED"},
                        ]) as runner,
                    ):
                        result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]
                    self.assertEqual(result["status"], "review_required")
                    self.assertEqual(result["result"]["reason"], "separated_position_fixed_quantity_unsupported")
                    self.assertIn("请人工核对固定平仓数量", result["thread_report"])
                    self.assertEqual(monitor.load_tasks()[0]["status"], "review_required")
                    runner.assert_not_called()

    def _account_bound_direction_monitor(self, *, task_type="position_pnl_monitor"):
        order_baseline = task_type == "order_baseline_pnl_monitor"
        return {
            "task_id": "mon_bound", "task_type": task_type, "profile": "main",
            "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {
                "metric": "baseline_unrealized_pnl" if order_baseline else "unrealized_pnl",
                "operator": ">", "threshold": "0",
            },
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
            **({"baseline": {"entry_price": "2000", "quantity": "0.001"}} if order_baseline else {}),
        }

    def _confirm_bound_account(self, task, *, language=None):
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"],
                    "position_side": task["position_side"], "quantity": "0.001"}
        with mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot):
            prepared = monitor.prepare_live_confirmation(task, duration_seconds=60, now_ms=1000, language=language)
        return monitor.confirm_task(
            prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"], now_ms=1001,
        )

    def test_confirmation_rejects_malformed_futures_symbol_before_draft_or_account_read(self) -> None:
        task = self._account_bound_direction_monitor()
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"],
                    "position_side": task["position_side"], "quantity": "0.001"}
        with (
            tempfile.TemporaryDirectory() as tempdir,
            mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
            mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot) as collect,
        ):
            for prepare, options in (
                (monitor.prepare_confirmation, {}),
                (monitor.prepare_live_confirmation, {"duration_seconds": 60}),
            ):
                for symbol in ("ETH?USDT", " -_/ ", "ETH\nUSDT"):
                    with self.subTest(prepare=prepare.__name__, symbol=symbol):
                        with self.assertRaisesRegex(monitor.MonitorInputError, "Unsupported symbol format"):
                            prepare({**task, "symbol": symbol}, now_ms=1000, **options)
            collect.assert_not_called()
            self.assertFalse(monitor.db_path().exists())

    def test_confirmation_preserves_futures_symbol_aliases(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
        ):
            for trading_mode, symbol, expected in (
                ("live", " btcusdt ", "BTCUSDT"),
                ("demo", "btcsusdt", "BTCSUSDT"),
                ("live", "cmt_btcusdt", "CMT_BTCUSDT"),
                ("demo", "eth/usdt", "ETH/USDT"),
                ("live", "eth-usdc", "ETH-USDC"),
                ("live", "btc usdt", "BTC USDT"),
            ):
                with self.subTest(trading_mode=trading_mode, symbol=symbol):
                    task = {**self._account_bound_direction_monitor(), "trading_mode": trading_mode, "symbol": symbol}
                    prepared = monitor.prepare_confirmation(task, now_ms=1000)
                    self.assertEqual(prepared["task"]["symbol"], expected)

    def test_live_monitor_refuses_rebound_account_or_old_unbound_task(self) -> None:
        task = self._account_bound_direction_monitor()
        for bound in (False, True):
            with self.subTest(bound=bound), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                    if bound:
                        self._confirm_bound_account(task)
                    else:
                        self._prepare_and_confirm(task)
                    account = {
                        "account_binding": "sha256:" + "b" * 64, "profile_reference": "other-profile-id",
                        "positions": [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.001",
                                       "unrealized_pnl": "1"}],
                        "partial": False, "degraded_reasons": [],
                    }
                    with mock.patch.object(monitor, "_run_json_command", side_effect=[
                        account, account, {"intent_id": "test-intent", "risk_signature": "test-signature"},
                        {"ok": True, "orderId": "1010"},
                    ]) as runner:
                        result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]
                    self.assertEqual(result["status"], "review_required")
                    self.assertEqual(runner.call_count, int(bound))
                    if bound:
                        command = runner.call_args.args[0]
                        self.assertEqual(command[command.index("--profile") + 1], "profile-id")
                        self.assertEqual(command[command.index("--account-binding") + 1], MONITOR_ACCOUNT_BINDING)

    def test_separated_baseline_without_order_id_requires_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(self._account_bound_direction_monitor(task_type="order_baseline_pnl_monitor"))
                account = {
                    "account_binding": MONITOR_ACCOUNT_BINDING, "profile_reference": "profile-id",
                    "positions": [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.001",
                                   "unrealized_pnl": "1", "position_mode": "SEPARATED", "position_id": "1001"}],
                    "market_snapshot": {"current_price": "2010"}, "partial": False, "degraded_reasons": [],
                }
                with mock.patch.object(monitor, "_run_json_command", return_value=account) as runner:
                    result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]
                self.assertEqual(result["status"], "review_required")
                self.assertEqual(result["result"]["reason"], "separated_position_fixed_quantity_unsupported")
                self.assertEqual(runner.call_count, 1)

    def test_monitor_confirm_requires_draft_and_invalidates_sibling_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                task = self._account_bound_direction_monitor()
                first = monitor.prepare_confirmation(task, now_ms=1000)
                sibling = monitor.prepare_confirmation(task, now_ms=1001)
                monitor.confirm_task(
                    first["task"], confirm_monitor=True, confirmation_token=first["confirmation_token"], now_ms=1002,
                )
                monitor.cancel_task(task["task_id"], now_ms=1003)
                with self.assertRaises(monitor.MonitorInputError):
                    monitor.confirm_task(
                        sibling["task"], confirm_monitor=True,
                        confirmation_token=sibling["confirmation_token"], now_ms=1004,
                    )
                self.assertEqual(monitor.load_tasks()[0]["status"], "cancelled")
                with monitor._connect() as conn:
                    self.assertIsNone(conn.execute(
                        "SELECT 1 FROM monitor_confirmations WHERE confirmation_token = ?",
                        (sibling["confirmation_token"],),
                    ).fetchone())

    def test_monitor_cancel_stops_pending_confirm_and_keeps_late_outcome(self) -> None:
        for cancel_during in ("preview-order", "confirm-order"):
            with self.subTest(cancel_during=cancel_during), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                    task = self._account_bound_direction_monitor()
                    self._confirm_bound_account(task)
                    account = {
                        "account_binding": MONITOR_ACCOUNT_BINDING, "profile_reference": "profile-id",
                        "positions": [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.001",
                                       "unrealized_pnl": "1"}],
                        "partial": False, "degraded_reasons": [],
                    }
                    commands = []

                    def run(command):
                        route = command[2]
                        commands.append(route)
                        if route == cancel_during:
                            cancelled = monitor.cancel_task(task["task_id"], now_ms=2001)
                            self.assertEqual(cancelled["status"], "cancelled")
                            self.assertEqual(bool(cancelled.get("dispatch_started_at_ms")), route == "confirm-order")
                        if route == "collect-account-risk":
                            return account
                        if route == "preview-order":
                            return {"intent_id": "test-intent", "risk_signature": "test-signature"}
                        if route == "discard-preview":
                            return {"ok": True, "status": "DISCARDED"}
                        if route == "confirm-order":
                            return {"ok": True, "orderId": "1010"}
                        self.fail(f"unexpected delegate command: {route}")

                    with mock.patch.object(monitor, "_run_json_command", side_effect=run):
                        monitor.run_live_once(confirm_live=True, now_ms=2000)
                    self.assertEqual(monitor.load_tasks()[0]["status"], "cancelled")
                    events = [row["event_type"] for row in monitor.load_events(task["task_id"])]
                    if cancel_during == "preview-order":
                        self.assertNotIn("confirm-order", commands)
                        self.assertIn("discard-preview", commands)
                        self.assertNotIn("live_order_submitted", events)
                    else:
                        self.assertIn("confirm-order", commands)
                        self.assertIn("live_order_submitted", events)

    def test_live_confirmation_and_execution_preserve_explicit_whole_separated_position(self) -> None:
        task = {
            "task_id": "mon_separated_full", "task_type": "position_pnl_monitor",
            "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        account = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [{"symbol": "ETHUSDT", "side": "LONG", "position_id": "1001",
                           "position_mode": "SEPARATED", "quantity": "0.001", "unrealized_pnl": "1"}],
            "partial": False, "degraded_reasons": [],
        }
        with (
            tempfile.TemporaryDirectory() as tempdir,
            mock.patch.object(monitor, "_collect_live_account_payload", return_value=account),
        ):
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                fixed = {**task, "action": {**task["action"], "quantity": "0.001"}}
                with self.assertRaisesRegex(monitor.MonitorInputError, "Review the fixed close quantity manually"):
                    monitor.prepare_live_confirmation(fixed, duration_seconds=60, now_ms=1000, language="en")
                self.assertEqual(monitor.load_tasks(), [])

                prepared = monitor.prepare_live_confirmation(task, duration_seconds=60, now_ms=1000, language="en")
                self.assertIn("Close the entire matched separated position by ID (1001)", prepared["confirmation_text"])
                monitor.confirm_task(
                    prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"], now_ms=1001,
                )
                with mock.patch.object(monitor, "_run_json_command", side_effect=[
                    {"intent_id": "intent-full", "risk_signature": "sig-full"},
                    {
                        "ok": True, "status": "accepted", "scope": "position", "affected_count": 1,
                        "request_identity": {"scope": "position", "position_id": "1001"},
                        "items": [{
                            "status": "accepted", "request_identity": {"scope": "position", "position_id": "1001"},
                            "upstream_order_id": "1010",
                        }],
                    },
                ]) as runner:
                    result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]

        self.assertEqual(result["status"], "completed")
        preview = runner.call_args_list[0].args[0]
        close_order = json.loads(preview[preview.index("--order-json") + 1])
        self.assertEqual(close_order["position_id"], "1001")
        self.assertNotIn("new_client_order_id", close_order)
        self.assertEqual(result["exchange_response"]["order_id"], "1010")
        self.assertNotIn("request_identity", result["exchange_response"])

    def test_exact_close_summary_omits_an_unbound_upstream_order_id(self) -> None:
        item = {
            "status": "accepted", "request_identity": {"scope": "position", "position_id": "1001"},
            "upstream_order_id": "1010",
        }
        receipt = {
            "ok": True, "status": "accepted", "scope": "position", "affected_count": 1,
            "request_identity": {"scope": "position", "position_id": "1001"},
        }
        for response in (
            {**receipt, "items": [{**item, "request_identity": {"scope": "position", "position_id": "1009"}}]},
            {**receipt, "items": [item, item]},
            {"ok": True, "status": "accepted", "id": "1001"},
            {**receipt, "scope": "symbol", "items": [item], "id": "1001"},
        ):
            with self.subTest(response=response):
                summary = monitor._exchange_response_summary(response, position_id="1001")
                self.assertNotIn("order_id", summary)
        ordinary = monitor._exchange_response_summary({"ok": True, "status": "FILLED", "orderId": "1010"})
        self.assertEqual(ordinary["order_id"], "1010")

    def test_live_confirmation_refuses_ambiguous_or_unidentified_separated_position(self) -> None:
        task = {
            "task_id": "mon_unbound_separated", "task_type": "position_pnl_monitor",
            "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        position = {"symbol": "ETHUSDT", "side": "LONG", "position_mode": "SEPARATED",
                    "quantity": "0.001", "unrealized_pnl": "1"}
        for rows, reason in (
            ([dict(position, position_id="1001"), dict(position, position_id="1002")], "separated_position_ambiguous"),
            ([position], "separated_position_id_missing"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tempdir:
                account = {"positions": rows, "partial": False, "degraded_reasons": []}
                with (
                    mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False),
                    mock.patch.object(monitor, "_collect_live_account_payload", return_value=account),
                ):
                    with self.assertRaisesRegex(monitor.MonitorInputError, reason):
                        monitor.prepare_live_confirmation(task, duration_seconds=60, now_ms=1000)
                    self.assertEqual(monitor.load_tasks(), [])

    def test_live_monitor_does_not_swap_signed_close_scope_for_the_same_position_id(self) -> None:
        task = {
            "task_id": "mon_scope_change", "task_type": "position_pnl_monitor",
            "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }

        def account(mode):
            return {
                **MONITOR_ACCOUNT_RECEIPT,
                "positions": [{"symbol": "ETHUSDT", "side": "LONG", "position_id": "1001", "position_mode": mode,
                               "quantity": "0.001", "unrealized_pnl": "1"}],
                "partial": False, "degraded_reasons": [],
            }

        for confirmed_mode, changed_mode in (("SEPARATED", "COMBINED"), ("COMBINED", "SEPARATED")):
            for change_at_recheck in (False, True):
                with self.subTest(confirmed_mode=confirmed_mode, change_at_recheck=change_at_recheck), tempfile.TemporaryDirectory() as tempdir:
                    confirmed_account = account(confirmed_mode)
                    changed_account = account(changed_mode)
                    with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                        with mock.patch.object(monitor, "_collect_live_account_payload", return_value=confirmed_account):
                            prepared = monitor.prepare_live_confirmation(task, duration_seconds=60, now_ms=1000)
                        monitor.confirm_task(
                            prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"], now_ms=1001,
                        )
                        first_account = confirmed_account if change_at_recheck else changed_account
                        with (
                            mock.patch.object(monitor, "_collect_live_account_payload", side_effect=[first_account, changed_account]),
                            mock.patch.object(monitor, "_run_json_command", side_effect=[
                                {"intent_id": "wrong-scope", "risk_signature": "sig"},
                                {"ok": True, "orderId": "1010", "status": "FILLED"},
                            ]) as runner,
                        ):
                            result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]
                        self.assertFalse(result["result"]["triggered"])
                        self.assertEqual(result["result"]["reason"], "confirmed_position_scope_changed")
                        runner.assert_not_called()

    def test_old_or_plain_confirmation_cannot_close_newly_single_separated_position(self) -> None:
        task = {
            "task_id": "mon_unbound_old", "task_type": "position_pnl_monitor",
            "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        legacy_snapshot = {"symbol": "ETHUSDT", "position_side": "LONG", "quantity": "0.002",
                           "position_id": None, "unrealized_pnl": "2"}
        for signed_snapshot in (None, legacy_snapshot, dict(legacy_snapshot, position_mode="SEPARATED")):
            with self.subTest(signed_snapshot=signed_snapshot), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                    prepared = monitor.prepare_confirmation(task, now_ms=1000)
                    if signed_snapshot is not None:
                        # Restore the confirmation shape written before account binding existed.
                        prepared["task"]["live_position_confirmation"] = signed_snapshot
                        with monitor._connect() as conn:
                            conn.execute(
                                "UPDATE monitor_confirmations SET task_json = ? WHERE confirmation_token = ?",
                                (json.dumps(prepared["task"]), prepared["confirmation_token"]),
                            )
                    forged = {**prepared["task"], "live_position_confirmation": {**legacy_snapshot, "position_id": "1003"}}
                    with self.assertRaisesRegex(monitor.MonitorInputError, "confirmed position ID"):
                        monitor.confirm_task(
                            forged, confirm_monitor=True, confirmation_token=prepared["confirmation_token"], now_ms=1001,
                        )
                    monitor.confirm_task(
                        prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"], now_ms=1001,
                    )
                    with mock.patch.object(monitor, "_run_json_command") as runner:
                        result = monitor.run_live_once(confirm_live=True, now_ms=2000)[0]
                    self.assertEqual(result["status"], "review_required")
                    self.assertEqual(result["result"]["reason"], "monitor_account_confirmation_required")
                    runner.assert_not_called()

    def test_fixed_separated_review_does_not_resurrect_task_cancelled_during_evaluation(self) -> None:
        task = {
            "task_id": "mon_cancel_before_review", "task_type": "position_pnl_monitor",
            "profile": "main", "trading_mode": "live", "symbol": "ETHUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG", "quantity": "0.001"},
            "callback": {"type": "current_thread"},
        }

        def collect_then_cancel(_task):
            monitor.cancel_task(task["task_id"], now_ms=2001)
            return {
                **MONITOR_ACCOUNT_RECEIPT,
                "positions": [{"symbol": "ETHUSDT", "side": "LONG", "position_id": "1001",
                               "position_mode": "SEPARATED", "quantity": "0.001", "unrealized_pnl": "1"}],
                "partial": False, "degraded_reasons": [],
            }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task)
                with (
                    mock.patch.object(monitor, "_collect_live_account_payload", side_effect=collect_then_cancel),
                    mock.patch.object(monitor, "_run_json_command") as runner,
                ):
                    monitor.run_live_once(confirm_live=True, now_ms=2000)
                self.assertEqual(monitor.load_tasks()[0]["status"], "cancelled")
                self.assertNotIn("live_order_failed", [item["event_type"] for item in monitor.load_events(task["task_id"])])
                runner.assert_not_called()

    def test_expired_live_confirmation_stops_before_reading_the_account(self) -> None:
        task = {**self._account_bound_direction_monitor(), "task_id": "mon_expired_before_read"}
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task)
                with mock.patch.object(
                    monitor, "_run_json_command", return_value={**MONITOR_ACCOUNT_RECEIPT, "positions": []},
                ) as runner:
                    result, = monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=61001)
                self.assertEqual(monitor.load_tasks()[0]["status"], "cancelled")

        runner.assert_not_called()
        self.assertEqual(result["result"]["reason"], "monitor_duration_expired")

    def test_preview_is_discarded_if_monitor_expires_before_dispatch(self) -> None:
        task = {**self._account_bound_direction_monitor(), "task_id": "mon_expires_in_preview"}
        account = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.001", "unrealized_pnl": "1"}],
        }
        tick = [0.0]
        commands = []

        def delegate(command):
            commands.append(command)
            if "collect-account-risk" in command:
                return account
            if "preview-order" in command:
                tick[0] = 60
                return {"intent_id": "intent-close", "risk_signature": "sig-close"}
            return {"ok": True, "orderId": "9001"}

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task)
                with (
                    mock.patch.object(monitor, "_run_json_command", side_effect=delegate),
                    mock.patch.object(monitor.time, "monotonic", side_effect=lambda: tick[0]),
                ):
                    result, = monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=2000)
                self.assertEqual(monitor.load_tasks()[0]["status"], "cancelled")

        self.assertIn("discard-preview", commands[-1])
        self.assertFalse(any("confirm-order" in command for command in commands))
        self.assertEqual(result["result"]["reason"], "monitor_duration_expired")

    def test_monitor_does_not_start_revalidation_after_first_read_crosses_expiry(self) -> None:
        task = {**self._account_bound_direction_monitor(), "task_id": "mon_expired_first_read"}
        tick = [0.0]

        def account_read(_command):
            tick[0] = 60
            return {
                **MONITOR_ACCOUNT_RECEIPT,
                "positions": [{"symbol": "ETHUSDT", "side": "LONG", "quantity": "0.001", "unrealized_pnl": "1"}],
            }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task)
                with (
                    mock.patch.object(monitor, "_run_json_command", side_effect=account_read) as runner,
                    mock.patch.object(monitor.time, "monotonic", side_effect=lambda: tick[0]),
                ):
                    result, = monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=2000)

        self.assertEqual(runner.call_count, 1)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["result"]["reason"], "monitor_duration_expired")

    def test_mixed_modes_are_rejected_before_reading_any_selected_account(self) -> None:
        real = {**self._account_bound_direction_monitor(), "task_id": "mon_a_real"}
        demo = {**self._account_bound_direction_monitor(), "task_id": "mon_b_demo", "trading_mode": "demo"}
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(real)
                self._confirm_bound_account(demo)
                with mock.patch.object(
                    monitor, "_run_json_command", return_value={**MONITOR_ACCOUNT_RECEIPT, "positions": []},
                ) as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "--confirm-demo"):
                        monitor.run_live_once(confirm_live=True, now_ms=2000)

        runner.assert_not_called()

    def test_combined_live_loop_does_not_sleep_past_the_confirmed_duration(self) -> None:
        task = {**self._account_bound_direction_monitor(), "task_id": "mon_bounded_sleep"}
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": "ETHUSDT", "position_side": "LONG", "quantity": "0.001"}
        tick = [0.0]

        def sleep(seconds):
            tick[0] += seconds

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot):
                    prepared = monitor.prepare_live_confirmation(task, duration_seconds=6, now_ms=1000)
                with (
                    mock.patch.object(monitor, "_run_json_command", return_value={**MONITOR_ACCOUNT_RECEIPT, "positions": []}) as delegate,
                    mock.patch.object(monitor.time, "monotonic", side_effect=lambda: tick[0]),
                    mock.patch.object(monitor.time, "sleep", side_effect=sleep),
                ):
                    result = monitor.confirm_and_run_live_loop(
                        prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"],
                        confirm_live=True, duration_seconds=6, sleep_seconds=20, now_ms=2000,
                    )
                stored, = monitor.load_tasks()
                events = monitor.load_events(task["task_id"])
        self.assertEqual(tick[0], 6)
        self.assertEqual(delegate.call_count, 1)
        self.assertEqual(result["confirmed_task"]["status"], "cancelled")
        self.assertEqual(result["confirmed_task"].get("cancel_reason"), "monitor_duration_expired")
        self.assertEqual(stored.get("cancel_reason"), "monitor_duration_expired")
        self.assertEqual(events[-1]["payload"]["task"].get("cancel_reason"), "monitor_duration_expired")
        self.assertEqual(result["loop_result"]["submitted_count"], 0)

    def test_combined_live_loop_preserves_an_already_recorded_cancel_reason(self) -> None:
        task = self._account_bound_direction_monitor()
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"], "position_side": "LONG", "quantity": "0.001"}
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": []}
        for cancelled_by_user, expected_reason in (
            (False, "monitor_duration_expired"),
            (True, "monitor_cancelled_by_user"),
        ):
            with self.subTest(cancelled_by_user=cancelled_by_user), tempfile.TemporaryDirectory() as tempdir:
                tick = [0.0]

                def delegate(command):
                    self.assertEqual(command[2], "collect-account-risk")
                    if cancelled_by_user:
                        monitor.cancel_task(task["task_id"], now_ms=2001)
                    tick[0] = 6.0
                    return account

                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                    with mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot):
                        prepared = monitor.prepare_live_confirmation(task, duration_seconds=6, now_ms=1000)
                    with (
                        mock.patch.object(monitor.time, "monotonic", side_effect=lambda: tick[0]),
                        mock.patch.object(monitor, "_run_json_command", side_effect=delegate) as runner,
                    ):
                        result = monitor.confirm_and_run_live_loop(
                            prepared["task"], confirm_monitor=True, confirmation_token=prepared["confirmation_token"],
                            confirm_live=True, duration_seconds=6, sleep_seconds=0, now_ms=2000,
                        )
                    stored, = monitor.load_tasks()
                    cancelled, = [event for event in monitor.load_events(task["task_id"])
                                  if event["event_type"] == "task_cancelled"]
                runner.assert_called_once()
                self.assertEqual(result["confirmed_task"]["status"], "cancelled")
                self.assertEqual(result["confirmed_task"].get("cancel_reason"), expected_reason)
                self.assertEqual(stored.get("cancel_reason"), expected_reason)
                self.assertEqual(cancelled["payload"]["task"].get("cancel_reason"), expected_reason)
                self.assertEqual(result["loop_result"]["submitted_count"], 0)
                check, = result["loop_result"]["iterations"][0]["results"]
                self.assertEqual(check["result"]["reason"], expected_reason)

    def test_live_revalidation_that_no_longer_matches_keeps_trading_mode_in_report(self) -> None:
        task = {
            "task_id": "mon_recheck",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "50"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        position = {"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01"}
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        {**MONITOR_ACCOUNT_RECEIPT, "positions": [{**position, "unrealized_pnl": "51"}]},
                        {**MONITOR_ACCOUNT_RECEIPT, "positions": [{**position, "unrealized_pnl": "49"}]},
                    ],
                ) as runner:
                    result, = monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=2000)
                events = monitor.load_events(task["task_id"])

        self.assertEqual(result["status"], "active")
        self.assertFalse(result["result"]["triggered"])
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(events[-1]["event_type"], "live_revalidation_failed")
        self.assertTrue(result["thread_report"].startswith("当前交易环境： 真实盘\n"))

    def test_nonfinite_live_recheck_does_not_delegate_a_trade(self) -> None:
        for kind, field, reason in (("position_pnl_monitor", "unrealized_pnl", "pnl_not_found"),
                                    ("order_baseline_pnl_monitor", "mark_price", "price_not_found")):
            task = self._account_bound_direction_monitor(task_type=kind)
            position = {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.01",
                        "unrealized_pnl": "100", "mark_price": "100000"}
            for first_read_invalid in (False, True):
                with self.subTest(kind=kind, first_read_invalid=first_read_invalid), tempfile.TemporaryDirectory() as tempdir:
                    with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                        self._confirm_bound_account(task)
                        good = {**MONITOR_ACCOUNT_RECEIPT, "positions": [position]}
                        bad = {**MONITOR_ACCOUNT_RECEIPT, "positions": [{**position, field: "Infinity"}]}
                        payloads = [bad] if first_read_invalid else [good, bad]

                        def delegate(command):
                            self.assertIn("collect-account-risk", command, "unexpected Trader write path")
                            self.assertTrue(payloads, "unexpected extra account read")
                            return payloads.pop(0)

                        with mock.patch.object(monitor, "_run_json_command", side_effect=delegate):
                            result, = monitor.run_live_once(confirm_live=True, now_ms=2000)
                        self.assertEqual(payloads, [])
                    self.assertEqual(result["status"], "active")
                    self.assertEqual(result["result"]["reason"], reason)
                    self.assertFalse(result["result"]["triggered"])

    def test_run_live_once_executes_triggered_pnl_close_through_trader_guard(self) -> None:
        task_json = {
            "task_id": "mon_pnl_live",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "51.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-close", "risk_signature": "sig-close"},
                        {
                            "ok": True,
                            "orderId": "9001",
                            "clientOrderId": "monitor_mon_pnl_live",
                            "status": "FILLED",
                            "avgPrice": "70001.2",
                            "accountBalance": "999.99",
                            "rawPosition": {"quantity": "0.01", "entryPrice": "70000"},
                        },
                    ],
                ) as runner:
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["result"]["triggered"])
        self.assertEqual(results[0]["status"], "completed")
        self.assertEqual(
            results[0]["exchange_response"],
            {
                "ok": True,
                "order_id": "9001",
                "client_order_id": "monitor_mon_pnl_live",
                "status": "FILLED",
            },
        )
        self.assertTrue(results[0]["thread_report"].startswith("当前交易环境： 真实盘\n"))
        self.assertIn("已提交平仓订单", results[0]["thread_report"])
        self.assertIn("订单号：9001", results[0]["thread_report"])
        self.assertNotIn("avgPrice", results[0]["thread_report"])
        self.assertNotIn("accountBalance", results[0]["thread_report"])
        self.assertEqual(tasks[0]["status"], "completed")
        self.assertEqual(tasks[0]["exchange_response"], results[0]["exchange_response"])
        self.assertIn("live_order_submitted", [event["event_type"] for event in events])
        submitted_events = [event for event in events if event["event_type"] == "live_order_submitted"]
        submitted_payload = json.dumps(submitted_events[-1]["payload"], sort_keys=True)
        self.assertIn("order_id", submitted_payload)
        self.assertNotIn("avgPrice", submitted_payload)
        self.assertNotIn("accountBalance", submitted_payload)
        self.assertNotIn("rawPosition", submitted_payload)
        preview_command = runner.call_args_list[2].args[0]
        confirm_command = runner.call_args_list[3].args[0]
        self.assertIn("preview-order", preview_command)
        self.assertIn("--monitor-deadline-ms", preview_command)
        self.assertEqual(
            preview_command[preview_command.index("--monitor-deadline-ms") + 1],
            str(confirmed["confirmed_at_ms"] + 60_000),
        )
        self.assertIn("confirm-order", confirm_command)
        self.assertNotIn("--monitor-deadline-ms", confirm_command)
        self.assertIn("--confirm-live", confirm_command)
        preview_order_json = preview_command[preview_command.index("--order-json") + 1]
        preview_order = json.loads(preview_order_json)
        self.assertEqual(preview_order["side"], "SELL")
        self.assertEqual(preview_order["position_side"], "LONG")
        self.assertEqual(preview_order["new_client_order_id"], "monitor_mon_pnl_live")

    def test_run_live_once_executes_triggered_order_baseline_close_through_trader_guard(self) -> None:
        task_json = {
            "task_id": "mon_order_baseline_live",
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "baseline": {"entry_price": "70000", "quantity": "0.01"},
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.05",
                }
            ],
            "market_snapshot": {"current_price": "70010"},
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-order-close", "risk_signature": "sig-order-close"},
                        {
                            "ok": True,
                            "upstream_order_id": "9101",
                            "request_identity": {"client_order_id": "monitor_mon_order_baseline_live"},
                            "status": "accepted",
                        },
                    ],
                ) as runner:
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                tasks = monitor.load_tasks()
                preview_command = runner.call_args_list[2].args[0]

        self.assertEqual(results[0]["status"], "completed")
        self.assertTrue(results[0]["result"]["triggered"])
        self.assertEqual(results[0]["result"]["trigger_snapshot"]["baseline_unrealized_pnl"], "0.10")
        self.assertEqual(results[0]["close_order"]["quantity"], "0.01")
        self.assertEqual(tasks[0]["status"], "completed")
        preview_order_json = preview_command[preview_command.index("--order-json") + 1]
        preview_order = json.loads(preview_order_json)
        self.assertEqual(preview_order["side"], "SELL")
        self.assertEqual(preview_order["quantity"], "0.01")
        self.assertEqual(preview_order["new_client_order_id"], "monitor_mon_order_baseline_live")
        self.assertEqual(results[0]["exchange_response"]["order_id"], "9101")
        self.assertNotIn("request_identity", results[0]["exchange_response"])

    def test_run_live_once_rechecks_fixed_close_quantity_before_trader_preview(self) -> None:
        task = {
            "task_id": "mon_short_at_recheck",
            "task_type": "position_pnl_monitor", "profile": "demo", "trading_mode": "live",
            "symbol": "BTCUSDT", "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">=", "threshold": "1"},
            "action": {"type": "market_close", "target": "LONG", "quantity": "0.002"},
            "callback": {"type": "current_thread"},
        }
        position = {"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.003", "unrealized_pnl": "2"}
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": [position], "partial": False}
        recheck = account | {"positions": [position | {"quantity": "0.001"}]}

        with tempfile.TemporaryDirectory() as tempdir, mock.patch.dict(
            os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}
        ):
            with mock.patch.object(monitor, "_run_json_command", return_value=recheck):
                with self.assertRaisesRegex(monitor.MonitorInputError, "insufficient_close_quantity"):
                    monitor.prepare_live_confirmation(task, duration_seconds=60)
            self._confirm_bound_account(task)
            with mock.patch.object(
                monitor, "_run_json_command", side_effect=[account, recheck, {}]
            ) as runner:
                results = monitor.run_live_once(confirm_live=True, now_ms=2000)

        self.assertEqual(runner.call_count, 2)
        self.assertEqual(results[0]["status"], "active")
        self.assertEqual(results[0]["result"]["reason"], "insufficient_close_quantity")
        self.assertNotIn("close_order", results[0]["result"])

    def test_single_close_summary_does_not_take_order_id_from_another_client_order(self) -> None:
        receipt = {
            "ok": True,
            "status": "accepted",
            "request_identity": {"client_order_id": "another-close"},
            "upstream_order_id": "9101",
            "id": "9999",
        }
        summary = monitor._exchange_response_summary(receipt, client_order_id="owned-close")
        self.assertNotIn("order_id", summary)

    def test_run_live_once_allows_demo_known_degraded_payload_and_uses_confirm_demo(self) -> None:
        task_json = {
            "task_id": "mon_pnl_demo",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "demo",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "-999999",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "trading_mode": "demo",
            "environment": {"trading_mode": "demo", "uses_real_funds": False},
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.001",
                    "unrealized_pnl": "-1.2",
                }
            ],
            "degraded_reasons": [
                "demo_futures_open_orders_unavailable",
                "demo_futures_conditional_orders_unavailable",
                "demo_futures_tp_sl_state_unavailable",
            ],
            "partial": True,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-demo-close", "risk_signature": "sig-demo-close"},
                        {"ok": True, "orderId": "demo-9001", "clientOrderId": "monitor_mon_pnl_demo"},
                    ],
                ) as runner:
                    results = monitor.run_live_once(confirm_live=False, confirm_demo=True, now_ms=2000)

        self.assertEqual(results[0]["status"], "completed")
        self.assertTrue(results[0]["thread_report"].startswith("当前交易环境： 模拟盘\n"))
        self.assertIn("已提交平仓订单", results[0]["thread_report"])
        confirm_command = runner.call_args_list[3].args[0]
        self.assertIn("--confirm-demo", confirm_command)
        self.assertNotIn("--confirm-live", confirm_command)

    def test_run_live_loop_uses_confirm_live_and_reuses_active_frequency(self) -> None:
        task_json = {
            "task_id": "mon_pnl_loop",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 3,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "51.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-close", "risk_signature": "sig-close"},
                        {"ok": True, "orderId": "9001", "clientOrderId": "monitor_mon_pnl_loop"},
                    ],
                ):
                    loop_result = monitor.run_live_loop(
                        confirm_live=True,
                        iterations=2,
                        sleep_seconds=0,
                        now_ms=2000,
                    )
                tasks = monitor.load_tasks()

        self.assertEqual(loop_result["live"], True)
        self.assertEqual(loop_result["iterations_requested"], 2)
        self.assertEqual(loop_result["iterations_completed"], 1)
        self.assertEqual(loop_result["submitted_count"], 1)
        self.assertEqual(loop_result["effective_sleep_seconds"], 0)
        self.assertEqual(tasks[0]["status"], "completed")

    def test_run_live_once_skips_duplicate_active_monitor_for_same_position_bucket(self) -> None:
        base_task = {
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">=",
                "threshold": "0",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "1",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                for suffix in ("a", "b"):
                    task = dict(base_task)
                    task["task_id"] = f"mon_duplicate_{suffix}"
                    task["profile"] = "demo" if suffix == "a" else "profile-id"
                    self._confirm_bound_account(task)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-close", "risk_signature": "sig-close"},
                        {"ok": True, "orderId": "9001"},
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-close-2", "risk_signature": "sig-close-2"},
                        {"ok": True, "orderId": "9002"},
                    ],
                ) as runner:
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                tasks = sorted(monitor.load_tasks(), key=lambda item: item["task_id"])
                duplicate_events = monitor.load_events("mon_duplicate_b")

        self.assertEqual(runner.call_count, 4)
        self.assertEqual([result["status"] for result in results], ["completed", "review_required"])
        self.assertEqual(results[1]["result"]["reason"], "position_execution_already_claimed")
        self.assertEqual([task["status"] for task in tasks], ["completed", "review_required"])
        self.assertIn("live_execution_skipped", [event["event_type"] for event in duplicate_events])

    def test_preview_intent_conflict_keeps_bound_monitor_and_peer_eligible(self) -> None:
        task = self._account_bound_direction_monitor()
        peer = {**task, "task_id": "mon_bound_peer"}
        account = {
            **MONITOR_ACCOUNT_RECEIPT, "positions": [
                {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.001",
                 "unrealized_pnl": "1"},
            ],
        }

        def delegate(command, **_kwargs):
            route = command[2]
            if route == "collect-account-risk":
                return subprocess.CompletedProcess(command, 0, json.dumps(account), "")
            self.assertEqual(route, "preview-order")
            return subprocess.CompletedProcess(command, 1, json.dumps({
                "ok": False, "code": "intent_conflict", "error": "Manual slot is busy.",
            }), "")

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                bound = self._confirm_bound_account(task)
                self._confirm_bound_account(peer)
                with mock.patch.object(monitor.subprocess, "run", side_effect=delegate) as runner:
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                self.assertEqual([call.args[0][2] for call in runner.call_args_list], [
                    "collect-account-risk", "collect-account-risk", "preview-order",
                ])
                self.assertEqual(results[0]["status"], "active")
                self.assertEqual(results[0]["result"]["reason"], "intent_conflict")
                restored, untouched_peer = monitor.load_tasks()
                self.assertEqual(restored, bound)
                self.assertEqual(untouched_peer["status"], "active")
                event = monitor.load_events(task["task_id"])[-1]
                self.assertEqual(event["event_type"], "live_execution_skipped")
                self.assertEqual(event["payload"]["result"]["reason"], "intent_conflict")
                with mock.patch.object(monitor, "_run_json_command", side_effect=[
                    account, account, {"intent_id": "intent-close", "risk_signature": "sig-close"},
                    {"ok": True, "orderId": "9001"},
                ]) as runner:
                    result, = monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=2001)
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual(monitor.run_live_once(confirm_live=True, task_id=task["task_id"], now_ms=2002), [])
                self.assertEqual([call.args[0][2] for call in runner.call_args_list].count("confirm-order"), 1)
                self.assertEqual(monitor._load_task_by_id(peer["task_id"])["status"], "review_required")

    def test_preview_intent_conflict_does_not_reactivate_expired_or_cancelled_monitor(self) -> None:
        task = self._account_bound_direction_monitor()
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": [
            {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.001",
             "unrealized_pnl": "1"},
        ]}
        for action, reason in (
            ("expire", "monitor_duration_expired"), ("cancel", "monitor_cancelled_by_user"),
        ):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tempdir:
                tick = [0.0]

                def delegate(command, **_kwargs):
                    route = command[2]
                    if route == "collect-account-risk":
                        return subprocess.CompletedProcess(command, 0, json.dumps(account), "")
                    self.assertEqual(route, "preview-order")
                    if action == "expire":
                        tick[0] = 60.0
                    else:
                        monitor.cancel_task(task["task_id"], now_ms=2001)
                    return subprocess.CompletedProcess(command, 1, json.dumps({
                        "ok": False, "code": "intent_conflict", "error": "Manual slot is busy.",
                    }), "")

                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                    self._confirm_bound_account(task)
                    with (
                        mock.patch.object(monitor.time, "monotonic", side_effect=lambda: tick[0]),
                        mock.patch.object(monitor.subprocess, "run", side_effect=delegate),
                    ):
                        result, = monitor.run_live_once(confirm_live=True, now_ms=2000)
                        self.assertEqual(result["status"], "cancelled")
                        self.assertEqual(result["result"]["reason"], reason)
                        self.assertEqual(monitor.run_live_once(confirm_live=True, now_ms=2002), [])
                    event = monitor.load_events(task["task_id"])[-1]
                    self.assertEqual(event["event_type"], "live_execution_skipped")
                    self.assertEqual(event["payload"]["result"]["delegate_error_code"], "intent_conflict")

    def test_only_structured_pre_dispatch_conflicts_are_retryable(self) -> None:
        task = self._account_bound_direction_monitor()
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": [
            {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.001",
             "unrealized_pnl": "1"},
        ]}
        for failure_route, payload, reason in (
            ("preview-order", {"ok": False, "error": "intent_conflict: Manual slot is busy."},
             "live_order_preview_failed"),
            ("confirm-order", {"ok": False, "code": "intent_conflict", "error": "Manual slot is busy."},
             "live_order_confirm_failed"),
        ):
            with self.subTest(failure_route=failure_route), tempfile.TemporaryDirectory() as tempdir:
                def delegate(command, **_kwargs):
                    route = command[2]
                    if route == failure_route:
                        return subprocess.CompletedProcess(command, 1, json.dumps(payload), "")
                    response = account if route == "collect-account-risk" else {
                        "intent_id": "intent-close", "risk_signature": "sig-close",
                    }
                    return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

                with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                    self._confirm_bound_account(task)
                    with mock.patch.object(monitor.subprocess, "run", side_effect=delegate):
                        result, = monitor.run_live_once(confirm_live=True, now_ms=2000)
                        self.assertEqual(result["status"], "review_required")
                        self.assertEqual(result["result"]["reason"], reason)
                        self.assertEqual(monitor.run_live_once(confirm_live=True, now_ms=2001), [])

    def _run_monitor_with_confirm_response(self, *, returncode, stdout, language="zh"):
        task = self._account_bound_direction_monitor()
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": [
            {"symbol": task["symbol"], "side": task["position_side"], "quantity": "0.001",
             "unrealized_pnl": "1"},
        ]}
        commands = []

        def delegate(command, **_kwargs):
            route = command[2]
            commands.append(route)
            if route == "confirm-order":
                return subprocess.CompletedProcess(command, returncode, stdout, "private upstream detail")
            response = account if route == "collect-account-risk" else {
                "intent_id": "intent-close", "risk_signature": "sig-close",
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                self._confirm_bound_account(task, language=language)
                with mock.patch.object(monitor.subprocess, "run", side_effect=delegate):
                    result, = monitor.run_live_once(confirm_live=True, now_ms=2000)
                    self.assertEqual(monitor.run_live_once(confirm_live=True, now_ms=2001), [])
                saved_task, = monitor.load_tasks()
                self.assertEqual(saved_task["status"], result["status"])
                event = monitor.load_events(task["task_id"])[-1]
        self.assertEqual(commands.count("confirm-order"), 1)
        return result, event, saved_task

    def test_confirm_failure_reports_definite_not_sent_only_from_structured_outcome(self) -> None:
        outcome = {"class": "not_sent", "write_attempted": False, "grant_disposition": "not_sent_terminal"}
        result, event, _ = self._run_monitor_with_confirm_response(
            returncode=1,
            stdout=json.dumps({
                "ok": False, "status": "NOT_SENT", "review_required": False,
                "outcome": {**outcome, "message": "private upstream detail"},
                "error": {"message": "private upstream detail"},
            }),
        )
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["result"].get("submission_outcome"), "not_sent")
        self.assertIn("未提交平仓订单", result["thread_report"])
        self.assertEqual(event["event_type"], "live_order_failed")
        self.assertEqual(event["payload"]["result"], result["result"])
        self.assertEqual(event["payload"]["delegate_context"]["confirm_response"]["outcome"], outcome)
        self.assertNotIn("private upstream detail", json.dumps(event))

    def test_confirm_failure_reports_unknown_for_unverified_or_missing_receipt(self) -> None:
        for returncode, stdout in (
            (1, json.dumps({"ok": False, "status": "REVIEW_REQUIRED", "review_required": True,
                            "outcome": {"class": "unknown", "write_attempted": True,
                                        "grant_disposition": "review_required"}})),
            (1, json.dumps({"ok": False, "status": "NOT_SENT"})),
            (1, json.dumps({"ok": False, "status": "NOT_SENT",
                            "outcome": {"class": "not_sent", "write_attempted": True,
                                        "grant_disposition": "not_sent_terminal"}})),
            (1, "private upstream detail: NOT_SENT"),
            (0, "private upstream detail: malformed receipt"),
            (0, "[]"),
            (0, json.dumps({"ok": True})),
            (0, json.dumps({"ok": True, "orderId": "9001", "status": "unknown"})),
            (0, json.dumps({"ok": True, "result": {"orderId": "9001", "status": "definitive_rejection"}})),
            (1, json.dumps({"ok": False, "status": "NOT_SENT",
                            "outcome": {"class": "not_sent", "write_attempted": False,
                                        "grant_disposition": "not_sent_terminal"}})),
        ):
            with self.subTest(returncode=returncode, stdout=stdout):
                result, event, _ = self._run_monitor_with_confirm_response(returncode=returncode, stdout=stdout)
                self.assertEqual(result["status"], "review_required")
                self.assertEqual(result["result"].get("submission_outcome"), "unknown")
                self.assertIn("无法确认平仓订单是否已提交", result["thread_report"])
                self.assertNotIn("未提交", result["thread_report"])
                self.assertEqual(event["event_type"], "live_order_failed")
                self.assertEqual(event["payload"]["result"], result["result"])
                self.assertNotIn("private upstream detail", json.dumps(event))

    def test_live_close_report_accepts_production_shaped_outcome_without_an_order_id(self) -> None:
        result, event, _ = self._run_monitor_with_confirm_response(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "outcome": {"class": "accepted", "write_attempted": True, "grant_disposition": "accepted"},
                "warning": {"message": "private upstream detail"},
            }),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(event["payload"]["exchange_response"], {"ok": True, "status": "accepted"})
        self.assertIn("订单状态：已受理", result["thread_report"])
        self.assertNotIn("private upstream detail", json.dumps(event))

    def test_live_close_report_uses_confirmation_language_and_selected_receipt_fields(self) -> None:
        result, event, saved_task = self._run_monitor_with_confirm_response(
            returncode=0,
            stdout=json.dumps({
                "ok": True, "orderId": "9001", "status": "FILLED",
                "message": "private upstream detail", "accountBalance": "private balance",
            }),
            language="en",
        )
        self.assertEqual(result["status"], "completed")
        report = result["thread_report"]
        self.assertTrue(report.startswith("Current trading mode: real trading\n"))
        self.assertIn("Live close order submitted", report)
        self.assertIn("Order ID: 9001", report)
        self.assertIn("Filled", report)
        self.assertIn("Trigger: 1 is greater than 0", report)
        self.assertNotIn("{", report)
        self.assertNotIn("private upstream detail", report)
        self.assertNotIn("private balance", report)
        self.assertIn("Current trading mode: real trading", saved_task["codex_reporting"]["heartbeat_prompt"])
        self.assertEqual(event["payload"]["exchange_response"], {"ok": True, "order_id": "9001", "status": "FILLED"})

    def test_directional_close_ids_stay_stable_without_colliding_for_custom_tasks(self) -> None:
        base_task = self._account_bound_direction_monitor()
        ids = (
            "same_task_prefix_for_twenty_characters_a", "same_task_prefix_for_twenty_characters_b",
            "with-hyphen", "with_hyphen", "任务",
        )
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": [{
            "symbol": base_task["symbol"], "side": base_task["position_side"],
            "quantity": "0.01", "unrealized_pnl": "100",
        }]}
        client_ids = {}
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                for task_id in ids:
                    self._confirm_bound_account({**base_task, "task_id": task_id})
                    with mock.patch.object(monitor, "_run_json_command", side_effect=[
                        account, account, {"intent_id": "intent-close", "risk_signature": "sig-close"},
                        {"ok": True, "orderId": "1010"},
                    ]) as runner:
                        result, = monitor.run_live_once(confirm_live=True, task_id=task_id, now_ms=2000)
                        self.assertEqual(result["status"], "completed")
                        self.assertEqual(monitor.run_live_once(confirm_live=True, task_id=task_id, now_ms=2001), [])
                    self.assertEqual(runner.call_count, 4)
                    client_ids[task_id] = result["close_order"]["new_client_order_id"]
                    self.assertEqual(monitor.load_events(task_id)[-1]["payload"]["close_order"]["new_client_order_id"],
                                     client_ids[task_id])
        self.assertEqual(client_ids["with_hyphen"], "monitor_with_hyphen")
        self.assertEqual(len(set(client_ids.values())), len(ids))
        for client_id in client_ids.values():
            self.assertRegex(client_id, r"^[A-Za-z0-9_]{1,36}$")

    def test_confirm_and_run_live_loop_uses_duration_seconds_from_one_confirmation(self) -> None:
        task_json = {
            "task_id": "mon_pnl_combined",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "4.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    return_value={
                        **MONITOR_ACCOUNT_RECEIPT,
                        "positions": [
                            {
                                "symbol": "BTCUSDT",
                                "side": "LONG",
                                "quantity": "0.01",
                                "unrealized_pnl": "4.2",
                            }
                        ],
                        "degraded_reasons": [],
                        "partial": False,
                    },
                ):
                    prepared = monitor.prepare_live_confirmation(task_json, duration_seconds=11, now_ms=1000)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        account_payload,
                    ],
                ) as runner:
                    result = monitor.confirm_and_run_live_loop(
                        prepared["task"],
                        confirm_monitor=True,
                        confirmation_token=prepared["confirmation_token"],
                        confirm_live=True,
                        duration_seconds=11,
                        sleep_seconds=0,
                        now_ms=2000,
                    )
                tasks = monitor.load_tasks()
                events = monitor.load_events(task_json["task_id"])

        self.assertEqual(result["confirmed_task"]["status"], "cancelled")
        self.assertEqual(result["confirmed_task"].get("cancel_reason"), "monitor_iteration_budget_exhausted")
        self.assertEqual(result["duration_seconds"], 11.0)
        self.assertEqual(result["loop_result"]["live"], True)
        self.assertEqual(result["loop_result"]["iterations_requested"], 3)
        self.assertEqual(result["loop_result"]["submitted_count"], 0)
        self.assertTrue(result["reporting"]["enabled"])
        self.assertEqual(result["reporting"]["interval_seconds"], 60)
        self.assertIn("mon_pnl_combined", result["reporting"]["heartbeat_prompt"])
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(tasks[0]["status"], "cancelled")
        self.assertEqual(tasks[0].get("cancel_reason"), "monitor_iteration_budget_exhausted")
        self.assertIn("task_confirmed", [event["event_type"] for event in events])
        self.assertIn("task_cancelled", [event["event_type"] for event in events])
        cancelled, = [event for event in events if event["event_type"] == "task_cancelled"]
        self.assertEqual(cancelled["payload"]["task"].get("cancel_reason"), "monitor_iteration_budget_exhausted")
        self.assertNotIn("live_order_submitted", [event["event_type"] for event in events])

    def test_live_confirmation_does_not_authorize_a_replacement_position(self) -> None:
        task = {
            "task_id": "mon_confirmed_position",
            "task_type": "position_pnl_monitor",
            "profile": "main",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        original = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [{
                "symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01",
                "unrealized_pnl": "1", "position_id": "101",
            }],
            "partial": False,
            "degraded_reasons": [],
        }
        replacement = {
            **original,
            "positions": [dict(original["positions"][0], position_id="102")],
        }
        for first_read, second_read, expected_submissions in (
            (replacement, replacement, 0), (original, replacement, 0), (original, original, 1)
        ):
            with self.subTest(
                first_position=first_read["positions"][0]["position_id"],
                second_position=second_read["positions"][0]["position_id"],
            ):
                with (
                    tempfile.TemporaryDirectory() as tempdir,
                    mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
                ):
                    with mock.patch.object(monitor, "_run_json_command", return_value=original):
                        prepared = monitor.prepare_live_confirmation(task, duration_seconds=1, now_ms=1000)
                    with mock.patch.object(
                        monitor,
                        "_run_json_command",
                        side_effect=[
                            first_read, second_read,
                            {"intent_id": "intent-close", "risk_signature": "sig-close"},
                            {"ok": True, "orderId": "9001"},
                        ],
                    ) as runner:
                        result = monitor.confirm_and_run_live_loop(
                            prepared["task"],
                            confirm_monitor=True,
                            confirmation_token=prepared["confirmation_token"],
                            confirm_live=True,
                            duration_seconds=1,
                            sleep_seconds=0,
                            now_ms=2000,
                        )

                loop = result["loop_result"]
                self.assertEqual(loop["submitted_count"], expected_submissions)
                if expected_submissions:
                    self.assertEqual(result["confirmed_task"]["status"], "completed")
                    self.assertEqual(loop["iterations"][0]["results"][0]["status"], "completed")
                    self.assertNotIn("exchange_response", result["confirmed_task"])
                else:
                    self.assertEqual(
                        loop["iterations"][0]["results"][0]["result"]["reason"],
                        "confirmed_position_changed",
                    )
                    self.assertTrue(all("collect-account-risk" in call.args[0] for call in runner.call_args_list))

    def test_plain_confirm_keeps_the_saved_live_position_id(self) -> None:
        task = {
            "task_id": "mon_plain_confirm_bound",
            "task_type": "position_pnl_monitor",
            "profile": "main",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {"metric": "unrealized_pnl", "operator": ">", "threshold": "0"},
            "action": {"type": "market_close", "target": "LONG"},
            "callback": {"type": "current_thread"},
        }
        payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [{
                "symbol": "BTCUSDT", "side": "LONG", "quantity": "0.01",
                "unrealized_pnl": "1", "position_id": "101",
            }],
            "partial": False,
            "degraded_reasons": [],
        }
        for replacement_id in (None, "102"):
            with (
                self.subTest(replacement_id=replacement_id),
                tempfile.TemporaryDirectory() as tempdir,
                mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}),
            ):
                with mock.patch.object(monitor, "_run_json_command", return_value=payload):
                    prepared = monitor.prepare_live_confirmation(task, duration_seconds=1, now_ms=1000)
                original = prepared["task"]
                token = prepared["confirmation_token"]
                changed = (
                    None if replacement_id is None
                    else dict(original["live_position_confirmation"], position_id=replacement_id)
                )
                with self.assertRaisesRegex(monitor.MonitorInputError, "confirmed position ID"):
                    monitor.confirm_task(
                        dict(original, live_position_confirmation=changed),
                        confirm_monitor=True,
                        confirmation_token=token,
                        now_ms=2000,
                    )
                self.assertEqual(monitor.load_tasks()[0]["status"], "draft")

                accepted = monitor.confirm_task(
                    original, confirm_monitor=True, confirmation_token=token, now_ms=2001
                )
                self.assertEqual(accepted["live_position_confirmation"]["position_id"], "101")

                # A task saved by an older client must still agree with the consumed confirmation.
                with monitor._connect() as conn:
                    monitor._upsert_task(
                        conn, dict(accepted, live_position_confirmation=changed), updated_at_ms=2001
                    )
                with mock.patch.object(monitor, "_run_json_command", return_value=payload) as runner:
                    result = monitor.run_live_once(confirm_live=True, task_id=accepted["task_id"], now_ms=3000)
                runner.assert_not_called()
                self.assertEqual(result[0]["status"], "review_required")
                self.assertEqual(result[0]["result"]["reason"], "missing_monitor_confirmation")

    def test_confirm_and_run_live_loop_accepts_order_baseline_monitor(self) -> None:
        task_json = {
            "task_id": "mon_order_baseline_combined",
            "task_type": "order_baseline_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 3,
            "baseline": {"entry_price": "70000", "quantity": "0.01"},
            "condition": {
                "metric": "baseline_unrealized_pnl",
                "operator": ">",
                "threshold": "100",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [{"symbol": "BTCUSDT", "side": "LONG", "quantity": "0.05"}],
            "market_snapshot": {"current_price": "70010"},
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(task_json, duration_seconds=3, now_ms=1000)
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload) as runner:
                    result = monitor.confirm_and_run_live_loop(
                        prepared["task"],
                        confirm_monitor=True,
                        confirmation_token=prepared["confirmation_token"],
                        confirm_live=True,
                        duration_seconds=3,
                        sleep_seconds=0,
                        now_ms=2000,
                    )
                tasks = monitor.load_tasks()

        self.assertEqual(result["confirmed_task"]["status"], "cancelled")
        self.assertEqual(result["loop_result"]["submitted_count"], 0)
        self.assertEqual(tasks[0]["status"], "cancelled")
        self.assertEqual(runner.call_count, 1)

    def test_confirm_and_run_live_loop_requires_finite_duration_before_activation(self) -> None:
        task_json = {
            "task_id": "mon_pnl_combined_guard",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                prepared = monitor.prepare_confirmation(task_json, now_ms=1000)
                with mock.patch.object(monitor, "_run_json_command") as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "live position confirmation"):
                        monitor.confirm_and_run_live_loop(
                            prepared["task"],
                            confirm_monitor=True,
                            confirmation_token=prepared["confirmation_token"],
                            confirm_live=True,
                            duration_seconds=3600,
                            sleep_seconds=0,
                            now_ms=2000,
                        )
                tasks = monitor.load_tasks()
                events = monitor.load_events(task_json["task_id"])

        runner.assert_not_called()
        self.assertEqual(tasks[0]["status"], "draft")
        self.assertNotIn("task_confirmed", [event["event_type"] for event in events])

    def test_confirm_and_run_rejects_invalid_reporting_interval_before_consuming_token(self) -> None:
        task = self._account_bound_direction_monitor()
        snapshot = {**MONITOR_ACCOUNT_RECEIPT, "symbol": task["symbol"],
                    "position_side": task["position_side"], "quantity": "0.001"}
        account = {**MONITOR_ACCOUNT_RECEIPT, "positions": []}
        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}):
                with mock.patch.object(monitor, "_collect_live_position_confirmation", return_value=snapshot):
                    prepared = monitor.prepare_live_confirmation(
                        task, duration_seconds=3, reporting_interval_seconds=120, now_ms=1000,
                    )
                run_args = {
                    "confirm_monitor": True, "confirmation_token": prepared["confirmation_token"],
                    "confirm_live": True, "duration_seconds": 3, "sleep_seconds": 0, "now_ms": 2000,
                }
                with mock.patch.object(monitor, "_run_json_command", return_value=account) as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "whole-minute interval"):
                        monitor.confirm_and_run_live_loop(
                            prepared["task"], reporting_interval_seconds=90, **run_args,
                        )
                    runner.assert_not_called()
                    self.assertEqual(monitor.load_tasks()[0]["status"], "draft")
                    result = monitor.confirm_and_run_live_loop(prepared["task"], **run_args)
                self.assertEqual(result["reporting"]["interval_seconds"], 120)

    def test_confirm_and_run_live_loop_rejects_plain_confirmation_with_forged_live_snapshot(self) -> None:
        task_json = {
            "task_id": "mon_pnl_plain_token",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                prepared = monitor.prepare_confirmation(task_json, now_ms=1000)
                forged_live_task = dict(prepared["task"])
                forged_live_task["live_position_confirmation"] = {
                    "symbol": "BTCUSDT",
                    "position_side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "4.2",
                }
                account_payload = {
                    **MONITOR_ACCOUNT_RECEIPT,
                    "positions": [
                        {
                            "symbol": "BTCUSDT",
                            "side": "LONG",
                            "quantity": "0.01",
                            "unrealized_pnl": "4.2",
                        }
                    ],
                    "degraded_reasons": [],
                    "partial": False,
                }
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload) as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "live confirmation"):
                        monitor.confirm_and_run_live_loop(
                            forged_live_task,
                            confirm_monitor=True,
                            confirmation_token=prepared["confirmation_token"],
                            confirm_live=True,
                            duration_seconds=5,
                            sleep_seconds=0,
                            now_ms=2000,
                        )
                tasks = monitor.load_tasks()
                events = monitor.load_events(task_json["task_id"])

        runner.assert_not_called()
        self.assertEqual(tasks[0]["status"], "draft")
        self.assertNotIn("task_confirmed", [event["event_type"] for event in events])

    def test_confirm_and_run_live_loop_token_mismatch_mentions_confirm_text_live_returned_task(self) -> None:
        task_json = {
            "task_id": "mon_pnl_live_token_mismatch",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "4.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(task_json, duration_seconds=5, now_ms=1000)
                mismatched_task = dict(prepared["task"])
                mismatched_task["task_id"] = "mon_pnl_other_task"
                with mock.patch.object(monitor, "_run_json_command") as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "confirm-text-live returned task"):
                        monitor.confirm_and_run_live_loop(
                            mismatched_task,
                            confirm_monitor=True,
                            confirmation_token=prepared["confirmation_token"],
                            confirm_live=True,
                            duration_seconds=5,
                            sleep_seconds=0,
                            now_ms=2000,
                        )

        runner.assert_not_called()

    def test_confirm_and_run_live_loop_rejects_duration_mismatch_from_live_confirmation(self) -> None:
        task_json = {
            "task_id": "mon_pnl_duration_mismatch",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "4.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                with mock.patch.object(monitor, "_run_json_command", return_value=account_payload):
                    prepared = monitor.prepare_live_confirmation(task_json, duration_seconds=5, now_ms=1000)
                with mock.patch.object(monitor, "_run_json_command") as runner:
                    with self.assertRaisesRegex(monitor.MonitorInputError, "duration"):
                        monitor.confirm_and_run_live_loop(
                            prepared["task"],
                            confirm_monitor=True,
                            confirmation_token=prepared["confirmation_token"],
                            confirm_live=True,
                            duration_seconds=10,
                            sleep_seconds=0,
                            now_ms=2000,
                        )
                tasks = monitor.load_tasks()
                events = monitor.load_events(task_json["task_id"])

        runner.assert_not_called()
        self.assertEqual(tasks[0]["status"], "draft")
        self.assertNotIn("task_confirmed", [event["event_type"] for event in events])

    def test_run_live_loop_records_actual_iteration_timestamps(self) -> None:
        with mock.patch.object(monitor, "_now_ms", side_effect=[2000, 7000]):
            with mock.patch.object(monitor, "run_live_once", return_value=[]) as run_once:
                with mock.patch.object(monitor, "_has_active_pnl_tasks", side_effect=[True, False]):
                    monitor.run_live_loop(confirm_live=True, iterations=2, sleep_seconds=0)

        self.assertEqual(
            [call.kwargs["now_ms"] for call in run_once.call_args_list],
            [2000, 7000],
        )

    def test_run_live_loop_stops_after_target_task_completes(self) -> None:
        task_json = {
            "task_id": "mon_pnl_stop_after_complete",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "frequency_seconds": 5,
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "51.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        {"intent_id": "intent-close", "risk_signature": "sig-close"},
                        {"ok": True, "orderId": "9001", "clientOrderId": "monitor_mon_pnl_stop_after_complete"},
                    ],
                ) as runner:
                    loop_result = monitor.run_live_loop(
                        confirm_live=True,
                        iterations=5,
                        sleep_seconds=0,
                        now_ms=2000,
                        task_id=task_json["task_id"],
                    )

        self.assertEqual(loop_result["submitted_count"], 1)
        self.assertEqual(loop_result["iterations_completed"], 1)
        self.assertEqual(runner.call_count, 4)

    def test_live_delegate_failure_is_recorded_and_moves_task_to_review_required(self) -> None:
        task_json = {
            "task_id": "mon_pnl_fail",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }
        account_payload = {
            **MONITOR_ACCOUNT_RECEIPT,
            "positions": [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "quantity": "0.01",
                    "unrealized_pnl": "51.2",
                }
            ],
            "degraded_reasons": [],
            "partial": False,
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._confirm_bound_account(task_json)
                with mock.patch.object(
                    monitor,
                    "_run_json_command",
                    side_effect=[
                        account_payload,
                        account_payload,
                        monitor.MonitorInputError("preview failed"),
                    ],
                ):
                    results = monitor.run_live_once(confirm_live=True, now_ms=2000)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertEqual(results[0]["status"], "review_required")
        self.assertEqual(results[0]["result"]["reason"], "live_order_preview_failed")
        self.assertEqual(tasks[0]["status"], "review_required")
        self.assertIn("live_order_failed", [event["event_type"] for event in events])

    def test_execution_claim_is_atomic_for_active_task(self) -> None:
        task_json = {
            "task_id": "mon_claim",
            "task_type": "position_pnl_monitor",
            "profile": "demo",
            "trading_mode": "live",
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "condition": {
                "metric": "unrealized_pnl",
                "operator": ">",
                "threshold": "50",
            },
            "action": {
                "type": "market_close",
                "target": "LONG",
            },
            "callback": {"type": "current_thread"},
        }

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.dict(os.environ, {"WEEX_MONITOR_SKILL_HOME": tempdir}, clear=False):
                confirmed = self._prepare_and_confirm(task_json, now_ms=1000)
                first_claim = monitor.claim_task_for_execution(confirmed, now_ms=2000)
                second_claim = monitor.claim_task_for_execution(confirmed, now_ms=2001)
                tasks = monitor.load_tasks()
                events = monitor.load_events(confirmed["task_id"])

        self.assertTrue(first_claim)
        self.assertFalse(second_claim)
        self.assertEqual(tasks[0]["status"], "executing")
        self.assertIn("live_execution_claimed", [event["event_type"] for event in events])


if __name__ == "__main__":
    unittest.main()
