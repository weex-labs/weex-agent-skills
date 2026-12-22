#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
MAPPING_PATH = ROOT / "references" / "mcp-capability-mapping.json"
BOUNDARY_PATH = ROOT / "references" / "mcp-boundary-contract-v2.json"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


LEGACY_ARGUMENTS = {
    "account.adjust_position_margin_trade": {"isolatedPositionId": "1", "amount": "1", "type": 1},
    "account.change_margin_mode_trade": {"symbol": "BTCUSDT", "marginType": "CROSSED"},
    "account.get_commission_rate": {"symbol": "BTCUSDT"},
    "account.get_single_position": {"symbol": "BTCUSDT"},
    "account.modify_auto_append_margin_trade": {"positionId": "1", "autoAppendMargin": True},
    "account.update_leverage_trade": {"symbol": "BTCUSDT", "crossLeverage": "5"},
    "market.get_depth_data": {"symbol": "BTCUSDT"},
    "market.get_funding_rate_history": {"symbol": "BTCUSDT"},
    "market.get_history_klines": {"symbol": "BTCUSDT", "interval": "1m"},
    "market.get_index_price_klines": {"symbol": "BTCUSDT", "interval": "1m"},
    "market.get_klines": {"symbol": "BTCUSDT", "interval": "1m"},
    "market.get_mark_price_klines": {"symbol": "BTCUSDT", "interval": "1m"},
    "market.get_open_interest": {"symbol": "BTCUSDT"},
    "market.get_recent_trades": {"symbol": "BTCUSDT"},
    "market.get_symbol_price": {"symbol": "BTCUSDT"},
    "sim.transaction.place_order": {
        "symbol": "BTCSUSDT",
        "side": "BUY",
        "positionSide": "LONG",
        "type": "MARKET",
        "quantity": "1",
        "newClientOrderId": "demo-1",
    },
    "spot.account.get_bill_records": {"after": 0, "before": 1700000001000},
    "spot.account.get_fund_bill_records": {"pageIndex": 1, "pageSize": 10},
    "spot.market.get_depth_data": {"symbol": "BTCUSDT"},
    "spot.market.get_k_line_data": {"symbol": "BTCUSDT", "interval": "1m"},
    "spot.market.get_ticker_info": {"symbols": ["BTCUSDT", "ETHUSDT"]},
    "spot.market.get_trade_data": {"symbol": "BTCUSDT"},
    "spot.order.bulk_cancel": {"orderIds": ["1"]},
    "spot.order.bulk_order": {
        "symbol": "BTCUSDT",
        "orderList": [
            {
                "side": "BUY",
                "type": "MARKET",
                "quantity": "1",
                "newClientOrderId": "spot-batch-1",
            }
        ],
    },
    "spot.order.cancel_order": {"orderId": "1", "origClientOrderId": "spot-1"},
    "spot.order.cancel_symbol_orders": {"symbol": "BTCUSDT"},
    "spot.order.history_orders": {"symbol": "BTCUSDT"},
    "spot.order.order_details": {"orderId": "1", "origClientOrderId": "spot-1"},
    "spot.order.place_order": {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "type": "MARKET",
        "quantity": "1",
        "newClientOrderId": "spot-1",
    },
    "spot.order.transaction_details": {"symbol": "BTCUSDT"},
    "spot.tax.get_spot_account_record": {"coin": "USDT", "month": "2026-11"},
    "transaction.cancel_order": {"orderId": "1"},
    "transaction.cancel_orders_batch": {"orderIdList": ["1"]},
    "transaction.cancel_pending_order": {"orderId": "1"},
    "transaction.get_single_order_info": {"orderId": "1"},
    "transaction.modify_tp_sl_order": {"orderId": "1", "triggerPrice": "100"},
    "transaction.place_order": {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "positionSide": "LONG",
        "type": "MARKET",
        "quantity": "1",
        "newClientOrderId": "futures-1",
    },
    "transaction.place_orders_batch": {
        "batchOrders": [
            {
                "symbol": "BTCUSDT",
                "side": "BUY",
                "positionSide": "LONG",
                "type": "MARKET",
                "quantity": "1",
                "newClientOrderId": "futures-batch-1",
            }
        ]
    },
    "transaction.place_pending_order": {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "positionSide": "LONG",
        "type": "STOP_MARKET",
        "quantity": "1",
        "triggerPrice": "100",
        "clientAlgoId": "algo-1",
    },
    "transaction.place_tp_sl_order": {
        "symbol": "BTCUSDT",
        "clientAlgoId": "tp-sl-1",
        "planType": "TAKE_PROFIT",
        "triggerPrice": "100",
        "quantity": "1",
        "positionSide": "LONG",
    },
}


class McpRequestDescriptionIntegrationTests(unittest.TestCase):
    def test_spot_history_order_id_reaches_the_wire_without_a_symbol(self) -> None:
        from weex_mcp_read_compat import McpReadFacade, LocalMcpReadSettings
        from weex_spot_api import ENDPOINTS

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        facade = McpReadFacade(settings=LocalMcpReadSettings(
            profile_id=None, spot_base_url="https://api-spot.weex.com",
            futures_base_url="https://api-contract.weex.com", timeout_seconds=3, locale="en-US",
        ))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")):
            description = facade.describe(
                product="spot", endpoint=ENDPOINTS["spot.order.history_orders"],
                query={"orderId": "123", "limit": 200}, body={},
            )
        self.assertEqual(description["query"], {"orderId": "123", "limit": "200"})

    def test_spot_bill_request_mapping_preserves_time_bound_fields(self) -> None:
        from weex_mcp_read_compat import _map_arguments

        mapping = json.loads(MAPPING_PATH.read_text(encoding="utf-8"))
        entry = next(
            item for item in mapping["capabilities"]
            if item["legacy_key"] == "spot.account.get_bill_records"
        )

        self.assertEqual(
            _map_arguments(entry, query={}, body={"after": 0, "before": 1700000001000}),
            {
                "market": "spot",
                "trading_mode": "live",
                "bill_type": "account",
                "after": "0",
                "before": "1700000001000",
            },
        )

    def test_account_descriptions_use_the_pinned_wheel_through_trader(self) -> None:
        import weex_contract_api as contract
        import weex_mcp_read_compat as read
        import weex_spot_api as spot

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        facade = read.McpReadFacade(settings=read.LocalMcpReadSettings(
            profile_id=None, spot_base_url="https://api-spot.weex.com",
            futures_base_url="https://api-contract.weex.com", timeout_seconds=3, locale="en-US",
        ))
        for product, endpoint, query, path in (
            ("contract", contract.ENDPOINTS["sim.account.get_account_balance"], {}, "/capi/v3/sim/balance"),
            ("contract", contract.ENDPOINTS["sim.account.get_all_positions"], {}, "/capi/v3/sim/position/allPosition"),
            ("contract", contract.ENDPOINTS["sim.transaction.get_order_history"], {"page": 0, "limit": 5}, "/capi/v3/sim/order/history"),
            ("contract", contract.ENDPOINTS["account.get_account_balance"], {}, "/capi/v3/account/balance"),
            ("spot", spot.ENDPOINTS["spot.account.get_account_balance"], {}, "/api/v3/account"),
        ):
            with self.subTest(endpoint=endpoint.key):
                description = facade.describe(product=product, endpoint=endpoint, query=query, body={})
                self.assertEqual(urlsplit(description["url"]).path, path)
                headers = {name.lower(): item for name, item in description["headers"].items()}
                self.assertEqual(headers["access-passphrase"], "[REDACTED]")
                self.assertEqual(headers["access-key"], "***")
                self.assertEqual(headers["access-sign"], "***")
                self.assertEqual(headers["access-timestamp"], "<generated-at-send>")

    def test_trader_spot_config_points_to_existing_account_read_before_credentials(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, McpGatewayError

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        binding_key = "offline-test-local-binding-key-for-spot-config"
        binding_status = {
            "present": True, "valid": True, "length": len(binding_key),
            "fp_sha256": hashlib.sha256(binding_key.encode()).hexdigest()[:16],
        }
        credential_loader = mock.Mock(return_value=SimpleNamespace(
            api_key="fixture-key", api_secret="fixture-secret", api_passphrase="fixture-pass",
        ))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")):
            gateway = LocalMcpGateway(
                profile_id="offline-spot-config",
                effective_spot_base_url="https://api-spot.weex.com",
                effective_futures_base_url="https://api-contract.weex.com",
                trade_enabled=False, wallet_enabled=False, timeout_seconds=3,
                profile_loader=lambda profile_id: {"profile_id": profile_id},
                credential_loader=credential_loader, binding_key_loader=lambda: binding_key,
                binding_key_status_loader=lambda: binding_status,
            )
            with self.assertRaises(McpGatewayError) as error:
                gateway.call_typed_tool("account_get_config", {"market": "spot", "trading_mode": "live"})
        self.assertEqual(error.exception.code, "unsupported_tool")
        self.assertIn("spot.account.get_account_balance", error.exception.message)
        credential_loader.assert_not_called()

    def test_standard_demo_domains_describe_the_existing_four_routes(self) -> None:
        import weex_contract_api as contract
        import weex_mcp_read_compat as read
        import weex_mcp_trade_compat as trade

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        for origin in ("https://api-sim.weex.com", "https://stg-api-sim.weex.tech"):
            with self.subTest(origin=origin), mock.patch(
                "urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request"),
            ):
                facade = read.McpReadFacade(settings=read.LocalMcpReadSettings(
                    profile_id=None, spot_base_url="https://api-spot.weex.com",
                    futures_base_url=origin, timeout_seconds=3, locale="en-US",
                ))
                for key, query, path in (
                    ("sim.account.get_account_balance", {}, "/capi/v3/account/balance"),
                    ("sim.account.get_all_positions", {}, "/capi/v3/account/position/allPosition"),
                    ("sim.transaction.get_order_history", {"symbol": "ENSUSDT", "limit": 20}, "/capi/v3/order/history"),
                ):
                    description = facade.describe(product="contract", endpoint=contract.ENDPOINTS[key], query=query, body={})
                    self.assertEqual(description["method"], "GET")
                    self.assertEqual(description["url"].split("?")[0], origin + path)
                    if "symbol" in query:
                        self.assertEqual(description["query"]["symbol"], "ENSUSDT")
                orders = trade.McpTradeFacade(settings=trade.LocalMcpTradeSettings(
                    profile_id="offline", spot_base_url="https://api-spot.weex.com",
                    futures_base_url=origin, timeout_seconds=3, locale="en-US",
                ))
                key = "sim.transaction.place_order"
                description = orders.describe(product="contract", endpoint=contract.ENDPOINTS[key], query={},
                                              body={**LEGACY_ARGUMENTS[key], "symbol": "ENSUSDT"})
                self.assertEqual((description["method"], description["url"]), ("POST", origin + "/capi/v3/order"))
                self.assertEqual(description["body"]["symbol"], "ENSUSDT")

    def test_contract_cli_demo_dry_run_uses_the_independent_profile_address(self) -> None:
        import weex_contract_api as contract

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        profile = SimpleNamespace(
            profile_id="offline", name="offline", contract_base_url="https://api-contract.weex.com",
            demo_base_url="https://stg-api-sim.weex.tech",
        )
        argv = ["weex_contract_api.py", "--profile", "offline", "call", "--dry-run", "--trading-mode", "demo",
                "--endpoint", "sim.account.get_account_balance"]
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(contract, "ensure_private_runtime_ready"),
            mock.patch.object(contract, "resolve_runtime_profile", return_value=profile),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(contract.main(), 0)
        self.assertEqual(json.loads(out.getvalue())["url"], "https://stg-api-sim.weex.tech/capi/v3/account/balance")

    def test_demo_setting_does_not_replace_saved_live_or_spot_route(self) -> None:
        from weex_mcp_read_compat import resolve_local_mcp_read_settings
        from weex_mcp_trade_compat import resolve_local_mcp_trade_settings

        live = "https://stg-api-contract.weex.tech"
        spot = "https://stg-spotpro-openapi.weex.tech"
        demo = "https://stg-api-sim.weex.tech"
        profile = SimpleNamespace(profile_id="offline", contract_base_url=live, spot_base_url=spot, demo_base_url=demo)
        env = {"WEEX_CONTRACT_API_BASE": "https://env.weex.tech"}
        self.assertEqual(resolve_local_mcp_read_settings(profile=profile, active_product="spot", environ=env).spot_base_url, spot)
        self.assertEqual(resolve_local_mcp_trade_settings(profile=profile, active_product="contract", environ=env).futures_base_url, live)
        read_demo = resolve_local_mcp_read_settings(profile=profile, active_product="contract", trading_mode="demo", environ=env)
        trade_demo = resolve_local_mcp_trade_settings(profile=profile, active_product="contract", trading_mode="demo", environ=env)
        self.assertEqual((read_demo.futures_base_url, trade_demo.futures_base_url), (demo, demo))
        with self.assertRaisesRegex(SystemExit, "demo_profile_origin_mismatch"):
            resolve_local_mcp_read_settings(
                profile=profile, active_product="contract", trading_mode="demo",
                explicit_futures_base_url="https://api-sim.weex.com", environ=env,
            )

    def test_demo_address_default_and_legacy_stg_remain_distinct(self) -> None:
        from weex_mcp_read_compat import resolve_local_mcp_read_settings

        cases = (
            ("", "", "https://api-sim.weex.com"),
            ("https://api-contract.weex.com:443/", None, "https://api-sim.weex.com"),
            ("https://stg-api-sim.weex.tech", None, "https://stg-api-sim.weex.tech"),
            ("https://stg-api-contract.weex.tech", "https://api-sim.weex.com", "https://api-sim.weex.com"),
        )
        for saved_contract, configured_demo, expected in cases:
            with self.subTest(saved_contract=saved_contract, configured_demo=configured_demo):
                profile = SimpleNamespace(profile_id="offline", contract_base_url=saved_contract, demo_base_url=configured_demo)
                result = resolve_local_mcp_read_settings(
                    profile=profile, active_product="contract", trading_mode="demo",
                    environ={"WEEX_CONTRACT_API_BASE": "https://api-contract.weex.com"},
                )
                self.assertEqual(result.futures_base_url, expected)

    def test_signed_demo_requires_a_saved_origin_when_live_routes_are_not_official(self) -> None:
        from weex_mcp_read_compat import McpReadCompatibilityError, resolve_local_mcp_read_settings

        cases = (
            ({"contract_base_url": "https://stg-api-contract.weex.tech"}, {}),
            ({"spot_base_url": "https://stg-spotpro-openapi.weex.tech", "demo_base_url": ""}, {}),
            ({"contract_base_url": "https://stg-api-sim.weex.tech", "demo_base_url": ""}, {}),
            ({}, {"WEEX_CONTRACT_API_BASE": "https://gateway.weex.com"}),
            ({}, {"WEEX_API_BASE": "https://gateway.weex.tech"}),
        )
        for routes, environ in cases:
            with self.subTest(routes=routes, environ=environ):
                profile = SimpleNamespace(profile_id="offline", **routes)
                with self.assertRaises(McpReadCompatibilityError) as error:
                    resolve_local_mcp_read_settings(
                        profile=profile,
                        active_product="contract",
                        trading_mode="demo",
                        explicit_futures_base_url="https://api-sim.weex.com",
                        environ=environ,
                    )
                self.assertEqual(error.exception.code, "demo_profile_origin_required")

    def test_signed_demo_preserves_official_defaults_for_existing_production_routes(self) -> None:
        from weex_mcp_read_compat import resolve_local_mcp_read_settings

        for contract_url, spot_url in (
            ("https://API-CONTRACT.WEEX.COM", "https://API-SPOT.WEEX.COM"),
            ("https://api-sim.weex.com:443/", "https://api-spot.weex.com"),
        ):
            with self.subTest(contract_url=contract_url, spot_url=spot_url):
                profile = SimpleNamespace(
                    profile_id="existing-production", contract_base_url=contract_url,
                    spot_base_url=spot_url, demo_base_url="",
                )
                try:
                    settings = resolve_local_mcp_read_settings(
                        profile=profile, active_product="contract", trading_mode="demo", environ={},
                    )
                except Exception as exc:
                    self.fail(f"Existing official route was rejected: {exc}")
                self.assertEqual(settings.futures_base_url, "https://api-sim.weex.com")

    def test_signed_contract_demo_cli_reports_missing_demo_origin_before_creating_client(self) -> None:
        import weex_contract_api as contract

        profile = SimpleNamespace(
            profile_id="offline", name="offline", contract_base_url="https://stg-api-contract.weex.tech",
        )
        argv = ["weex_contract_api.py", "--profile", "offline", "call", "--trading-mode", "demo",
                "--endpoint", "sim.account.get_account_balance"]
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(contract, "refresh_agent_records"),
            mock.patch.object(contract, "ensure_private_runtime_ready"),
            mock.patch.object(contract, "resolve_runtime_profile", return_value=profile),
            mock.patch.object(contract, "WeexContractClient") as client,
            contextlib.redirect_stdout(out),
        ):
            client.return_value.read_endpoint.return_value = {"ok": True, "status": 200, "data": {}}
            exit_code = contract.main()
        client.assert_not_called()
        self.assertEqual(exit_code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["result"]["code"], "demo_profile_origin_required")
        self.assertIn("--demo-base-url", payload["result"]["message"])
        self.assertNotIn("stg-api-contract.weex.tech", out.getvalue())

    def test_gateway_does_not_load_credentials_after_demo_origin_changes(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, McpGatewayError

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        stage = "https://stg-api-sim.weex.tech"
        live = "https://api-contract.weex.com"
        profile = {"profile_id": "offline-demo", "contract_base_url": live, "demo_base_url": stage}
        key = "offline-test-local-binding-key-for-demo-route"
        status = {"present": True, "valid": True, "length": len(key),
                  "fp_sha256": hashlib.sha256(key.encode()).hexdigest()[:16]}
        loads = mock.Mock(side_effect=AssertionError("wrong route must not load credentials"))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")):
            gateway = LocalMcpGateway(
                profile_id="offline-demo", effective_spot_base_url="https://api-spot.weex.com",
                effective_futures_base_url=stage, trade_enabled=False, timeout_seconds=3,
                profile_loader=lambda _: profile, credential_loader=loads,
                binding_key_loader=lambda: key, binding_key_status_loader=lambda: status,
            )
            profile["demo_base_url"] = ""
            with self.assertRaises(McpGatewayError) as changed:
                gateway.call_typed_tool("account_get_balance", {"market": "futures", "trading_mode": "demo"})
            self.assertEqual(changed.exception.code, "demo_profile_origin_mismatch")
        loads.assert_not_called()

    def test_gateway_requires_an_explicit_demo_origin_for_saved_stg_credentials(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, McpGatewayError

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        key = "offline-test-local-binding-key-for-demo-route"
        status = {"present": True, "valid": True, "length": len(key),
                  "fp_sha256": hashlib.sha256(key.encode()).hexdigest()[:16]}
        loads = mock.Mock(side_effect=AssertionError("unbound demo route must not load credentials"))
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")),
            self.assertRaises(McpGatewayError) as error,
        ):
            LocalMcpGateway(
                profile_id="offline-demo", effective_spot_base_url="https://api-spot.weex.com",
                effective_futures_base_url="https://api-sim.weex.com", trade_enabled=False, timeout_seconds=3,
                profile_loader=lambda id_: {"profile_id": id_, "contract_base_url": "https://stg-api-contract.weex.tech"},
                credential_loader=loads, binding_key_loader=lambda: key, binding_key_status_loader=lambda: status,
            )
        self.assertEqual(error.exception.code, "demo_profile_origin_required")
        loads.assert_not_called()

    def test_demo_cannot_use_the_retired_production_route_or_cross_profile_origins(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, McpGatewayError

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        live = "https://api-contract.weex.com"
        stage = "https://stg-api-sim.weex.tech"
        key = "offline-test-local-binding-key-for-demo-route"
        status = {"present": True, "valid": True, "length": len(key),
                  "fp_sha256": hashlib.sha256(key.encode()).hexdigest()[:16]}
        loads = mock.Mock(side_effect=AssertionError("out-of-scope routes must not load credentials"))

        def make(saved, effective):
            return LocalMcpGateway(
                profile_id="offline-demo", effective_spot_base_url="https://api-spot.weex.com",
                effective_futures_base_url=effective, trade_enabled=True, timeout_seconds=3,
                profile_loader=lambda id_: {"profile_id": id_, "contract_base_url": saved},
                credential_loader=loads, binding_key_loader=lambda: key, binding_key_status_loader=lambda: status,
            )

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")):
            with self.assertRaises(McpGatewayError) as error:
                make(live, stage)
            self.assertEqual(error.exception.code, "demo_profile_origin_mismatch")
            for retired in (live, live + "."):
                with self.subTest(retired=retired):
                    gateway = make(retired, retired)
                    with self.assertRaises(McpGatewayError) as error:
                        gateway.call_typed_tool("account_get_balance", {"market": "futures", "trading_mode": "demo"})
                    self.assertEqual(error.exception.code, "legacy_demo_route_removed")
            gateway = make(stage, stage)
            with self.assertRaises(McpGatewayError) as error:
                gateway.call_typed_tool("account_get_balance", {"market": "futures", "trading_mode": "live"})
            self.assertEqual(error.exception.code, "demo_route_operation_unsupported")
            with self.assertRaises(McpGatewayError) as error:
                gateway.prepare_mutation("trade_cancel_order", {"market": "futures", "trading_mode": "demo", "order_id": "1"})
            self.assertEqual(error.exception.code, "demo_route_operation_unsupported")
        loads.assert_not_called()

    def test_pinned_embedded_catalog_ignores_ambient_broker_serve_profile(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, McpGatewayError

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        binding_key = "offline-test-local-binding-key-for-catalog"
        binding_status = {
            "present": True, "valid": True, "length": len(binding_key),
            "fp_sha256": hashlib.sha256(binding_key.encode()).hexdigest()[:16],
        }
        credential_loader = mock.Mock(side_effect=AssertionError("catalog checks must not read credentials"))
        broker_tools = {
            "broker_oauth_generate_authorization_url",
            "broker_oauth_exchange_code_for_api_key",
        }
        with (
            mock.patch.dict(os.environ, {"WEEX_MCP_PROFILE": "broker_server"}),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")),
        ):
            for trade_enabled, wallet_enabled, expected_count in (
                (False, False, 32), (False, True, 33), (True, False, 46), (True, True, 47),
            ):
                with self.subTest(trade_enabled=trade_enabled, wallet_enabled=wallet_enabled):
                    gateway = LocalMcpGateway(
                        profile_id="offline-catalog-profile",
                        effective_spot_base_url="https://api-spot.weex.com",
                        effective_futures_base_url="https://api-contract.weex.com",
                        trade_enabled=trade_enabled, wallet_enabled=wallet_enabled, timeout_seconds=3,
                        profile_loader=lambda profile_id: {"profile_id": profile_id},
                        credential_loader=credential_loader,
                        binding_key_loader=lambda: binding_key,
                        binding_key_status_loader=lambda: binding_status,
                    )
                    tools = gateway._fresh_preflight()
                    self.assertEqual(gateway.runtime_status()["runtime_profile"], "embedded")
                    self.assertEqual(len(tools), expected_count)
                    self.assertIn("account_get_funding_balances", tools)
                    self.assertEqual("wallet_transfer_self" in tools, wallet_enabled)
                    self.assertTrue(broker_tools.isdisjoint(tools))
                    with self.assertRaises(McpGatewayError) as unconfirmed:
                        gateway.call_typed_tool("wallet_transfer_self", {})
                    self.assertEqual(
                        unconfirmed.exception.code,
                        "execution_grant_required" if wallet_enabled else "unsupported_tool",
                    )
                    for name in broker_tools:
                        with self.assertRaises(McpGatewayError) as error:
                            gateway.call_typed_tool(name, {})
                        self.assertEqual(error.exception.code, "unsupported_tool")
        credential_loader.assert_not_called()

    def test_pinned_embedded_funding_and_wallet_use_bound_credential_and_one_confirmed_post(self) -> None:
        from weex_mcp_gateway import LocalMcpGateway, _require_runtime_package
        from weex_mcp_read_compat import LocalMcpReadSettings, McpReadFacade
        from weex_mcp_trade_compat import LocalMcpTradeSettings, McpTradeFacade

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        candidate = json.loads(MAPPING_PATH.read_text(encoding="utf-8"))["verified_mcp_candidate"]
        _require_runtime_package(candidate["package_version"])
        from weex_mcp.adapters.account import WeexHttpResponse

        profile = "embedded-wallet-test"
        spot = "https://api-spot.weex.com"
        futures = "https://api-contract.weex.com"
        key = "offline-test-local-binding-key-for-wallet"
        status = {"present": True, "valid": True, "length": len(key),
                  "fp_sha256": hashlib.sha256(key.encode()).hexdigest()[:16]}
        credential = SimpleNamespace(api_key="fixture-key", api_secret="fixture-secret", api_passphrase="fixture-pass")
        coin_balance = {"asset": "USDT", "balance": "2.000000010", "available": "2.000000010",
                        "frozen": "0", "locked": "0"}
        requests = []

        def transport(request, _timeout):
            requests.append(request)
            if request["method"] == "GET":
                data = [coin_balance]
            else:
                data = {"bizId": "openapi_" + json.loads(request["data"])["bizId"],
                        "result": True, "transferId": None}
            return WeexHttpResponse(status=200, body=json.dumps({"code": 0, "data": data}).encode())

        def make_gateway(**options):
            gateway = LocalMcpGateway(
                **options, profile_loader=lambda name: {"profile_id": name},
                credential_loader=lambda _: credential, binding_key_loader=lambda: key,
                binding_key_status_loader=lambda: status,
            )
            gateway._service.account_adapter.transport = transport
            if options.get("wallet_enabled"):
                gateway._service._wallet_adapter.transport = transport
            return gateway

        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.dict(os.environ, {"WEEX_TRADER_SKILL_HOME": home, "WEEX_WALLET_ENABLED": "true"}),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP request")),
        ):
            read = McpReadFacade(settings=LocalMcpReadSettings(
                profile_id=profile, spot_base_url=spot, futures_base_url=futures,
                timeout_seconds=3, locale="en-US",
            ), gateway_factory=make_gateway)
            result = read.funding_balances(coin="USDT")
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["data"]["balances"], [coin_balance])
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["url"], spot + "/api/v3/account/funding-assets?coin=USDT")
            self.assertEqual(requests[0]["headers"]["ACCESS-KEY"], credential.api_key)

            def wallet_facade():
                return McpTradeFacade(settings=LocalMcpTradeSettings(
                    profile_id=profile, spot_base_url=spot, futures_base_url=futures,
                    timeout_seconds=3, locale="en-US",
                ), gateway_factory=make_gateway)

            preview = wallet_facade().preview_wallet_transfer({
                "from_account_type": "FUNDING", "to_account_type": "UNIMARGIN",
                "coin": "USDT", "amount": "0.00000001",
            })
            self.assertTrue(preview["ok"], preview)
            self.assertEqual(len(requests), 1)
            binding = {"intent_id": preview["intent_id"], "prepared_artifact_digest": preview["risk_signature"]}
            confirmation = wallet_facade().confirm_intent(**binding)
            self.assertTrue(confirmation["ok"], confirmation)
            self.assertEqual(confirmation["data"]["result"], True)
            wallet_facade().confirm_intent(**binding)
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[1]["method"], "POST")
            self.assertEqual(requests[1]["url"], spot + "/api/v3/wallet/transfer/self")
            self.assertEqual(requests[1]["headers"]["ACCESS-KEY"], credential.api_key)
            self.assertEqual(json.loads(requests[1]["data"]), {
                "fromAccountType": "FUNDING", "toAccountType": "UNIMARGIN",
                "coin": "USDT", "amount": "0.00000001", "bizId": preview["summary"]["transfer"]["biz_id"],
            })

    def test_all_51_reads_and_21_writes_match_mcp_routes(self) -> None:
        from weex_mcp_gateway import _require_runtime_package

        mapping = json.loads(MAPPING_PATH.read_text(encoding="utf-8"))
        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("verified weex-mcp package is not installed")
        _require_runtime_package(mapping["verified_mcp_candidate"]["package_version"])
        try:
            from weex_mcp import __version__
            from weex_mcp.local import describe_request
            from weex_mcp.settings import Settings
        except ModuleNotFoundError:
            self.skipTest("verified weex-mcp package is not installed")
        except ImportError as exc:
            self.fail(f"installed weex-mcp lacks the request-description API: {exc}")

        import weex_mcp_read_compat as read_compat
        import weex_mcp_trade_compat as trade_compat

        boundary = json.loads(BOUNDARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            __version__,
            mapping["verified_mcp_candidate"]["package_version"],
        )
        write_operations = trade_compat._build_trade_operations(mapping, boundary)
        self.assertEqual(len(write_operations), 21)
        self.assertEqual(len({operation["direct_tool"] for operation in write_operations.values()}), 14)
        descriptions = {}
        selected = [
            entry
            for entry in mapping["capabilities"]
            if entry["product"] in {"contract", "spot"}
        ]
        self.assertEqual(
            sum(entry["target"]["variant"] == "read" for entry in selected), 51,
        )
        self.assertEqual(len(selected), 51 + len(write_operations))
        for entry in selected:
            with self.subTest(legacy_key=entry["legacy_key"]):
                supplied = LEGACY_ARGUMENTS.get(entry["legacy_key"], {})
                query = supplied if entry["request_transport"] == "query" else {}
                body = supplied if entry["request_transport"] == "body" else {}
                if entry["target"]["variant"] == "read":
                    name = entry["target"]["tool"]
                    arguments = read_compat._map_arguments(entry, query=query, body=body)
                else:
                    operation = write_operations[(entry["product"], entry["legacy_key"])]
                    name = operation["direct_tool"]
                    arguments = trade_compat._map_trade_arguments(
                        operation,
                        query=query,
                        body=body,
                        client_id_factory=lambda: "stable-description-id",
                    )
                description = describe_request(
                    settings=Settings(trade_enabled=True), name=name, arguments=arguments,
                    runtime_profile="embedded",
                )
                parsed = urlsplit(description["url"])
                self.assertEqual(description["method"], entry["method"])
                self.assertEqual(parsed.path, entry["path"])
                self.assertEqual(
                    f"{parsed.scheme}://{parsed.netloc}",
                    (
                        "https://api-spot.weex.com"
                        if entry["product"] == "spot"
                        else "https://api-contract.weex.com"
                    ),
                )
                descriptions[entry["legacy_key"]] = description

        self.assertEqual(
            descriptions["spot.market.get_ticker_info"]["query"],
            {"symbols": '["BTCUSDT","ETHUSDT"]'},
        )
        self.assertEqual(
            descriptions["spot.account.get_bill_records"]["body"],
            {"after": 0, "before": 1700000001000},
        )
        self.assertEqual(
            descriptions["spot.account.get_fund_bill_records"]["body"],
            {"pageIndex": 1, "pageSize": 10},
        )
        self.assertEqual(descriptions["spot.order.order_details"]["query"], {"orderId": "1"})
        self.assertEqual(
            descriptions["spot.order.cancel_order"]["query"],
            {"orderId": "1", "origClientOrderId": "spot-1"},
        )
        self.assertEqual(
            descriptions["spot.tax.get_spot_account_record"]["body"],
            {"coin": "USDT", "month": "2026-11"},
        )
        self.assertEqual(
            descriptions["account.update_leverage_trade"]["body"]["crossLeverage"],
            "5",
        )
        self.assertEqual(
            descriptions["transaction.place_tp_sl_order"]["body"]["planType"],
            "TAKE_PROFIT",
        )


if __name__ == "__main__":
    unittest.main()
