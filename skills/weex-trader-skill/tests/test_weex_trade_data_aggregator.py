#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import weex_trade_data_aggregator as aggregator  # noqa: E402
import weex_risk_review_core as risk_review  # noqa: E402


def _spot_failure(
    endpoint_key: str,
    *,
    code: str | None = None,
    http_status: int | None = None,
    error_code: str = "upstream_error",
    public: bool = False,
) -> aggregator.AggregationInputError:
    fetcher = aggregator.WeexApiFetcher()
    api = mock.Mock(ENDPOINTS={endpoint_key: object()})
    client = mock.Mock()
    client.read_endpoint.return_value = {
        "ok": False,
        "status": None if public else http_status,
        "error": {
            "code": error_code,
            "details": {"upstream_code": code, "http_status": http_status if public else None},
        },
    }
    builder = "_build_public_spot_client" if public else "_build_spot_client"
    with mock.patch.object(fetcher, builder, return_value=(api, client)):
        try:
            fetcher._send_spot_request(
                profile_name="demo", endpoint_key=endpoint_key, query={}, public=public,
            )
        except aggregator.AggregationInputError as exc:
            return exc
    raise AssertionError("A failed MCP read must raise AggregationInputError")

class WindowSplitTests(unittest.TestCase):
    def test_split_time_range_chunks_ranges_larger_than_ninety_days(self) -> None:
        end_ms = 105 * aggregator.DAY_MS

        windows = aggregator.split_time_range(0, end_ms, max_span_days=90)

        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0].start_ms, 0)
        self.assertEqual(windows[0].end_ms, (90 * aggregator.DAY_MS) - 1)
        self.assertEqual(windows[1].start_ms, 90 * aggregator.DAY_MS)
        self.assertEqual(windows[1].end_ms, end_ms)


class McpReadBoundaryTests(unittest.TestCase):
    @staticmethod
    def _fixture_contract_routes():
        live_origin = "https://stg-api-contract.weex.tech"
        demo_origin = "https://stg-api-sim.weex.tech"
        profile = SimpleNamespace(profile_id="profile-a", name="main", contract_base_url=live_origin, demo_base_url=demo_origin)
        endpoints = {
            key: key for key in (
                "account.get_account_balance", "sim.account.get_account_balance", "sim.account.get_all_positions",
                "sim.transaction.get_order_history", "market.get_symbol_price", "market.get_history_klines",
            )
        }
        contract_api = mock.Mock(ENDPOINTS=endpoints)
        contract_api.resolve_runtime_profile.return_value = profile

        def read_settings(*, profile, active_product, explicit_futures_base_url=None, trading_mode="live"):
            saved = (profile.demo_base_url if trading_mode == "demo" else profile.contract_base_url) if profile else None
            return SimpleNamespace(
                profile_id=profile.profile_id if profile else None,
                futures_base_url=explicit_futures_base_url or saved or live_origin,
                timeout_seconds=10, locale="en-US",
            )

        calls = []

        def make_client(**kwargs):
            origin = kwargs["base_url"]
            client = mock.Mock(base_url=origin)

            def read_endpoint(*, endpoint, query, body):
                calls.append((endpoint, origin, query))
                data = [] if endpoint in {"sim.transaction.get_order_history", "market.get_history_klines"} else {"origin": origin}
                return {"ok": True, "data": data}

            client.read_endpoint.side_effect = read_endpoint
            return client

        contract_api.WeexContractClient.side_effect = make_client
        return live_origin, demo_origin, contract_api, read_settings, calls

    def test_bound_futures_fetcher_does_not_reuse_live_client_for_demo_reads(self) -> None:
        fetcher = aggregator.WeexApiFetcher(bind_account=True)
        live, demo, contract_api, resolver, calls = self._fixture_contract_routes()
        with (
            mock.patch.object(fetcher, "_contract_module", return_value=contract_api),
            mock.patch.object(aggregator, "resolve_local_mcp_read_settings", side_effect=resolver),
        ):
            fetcher.fetch_futures_balance(profile_name="main")
            fetcher.fetch_futures_balance(profile_name="main", trading_mode="demo")
            fetcher.fetch_futures_positions(profile_name="main", trading_mode="demo")
            fetcher.fetch_futures_orders(profile_name="main", trading_mode="demo", start_ms=10, end_ms=20, symbol="BTCUSDT")
            fetcher.fetch_futures_balance(profile_name="main")

        self.assertEqual([(endpoint, origin) for endpoint, origin, _ in calls], [
            ("account.get_account_balance", live), ("sim.account.get_account_balance", demo),
            ("sim.account.get_all_positions", demo), ("sim.transaction.get_order_history", demo),
            ("account.get_account_balance", live),
        ])
        self.assertEqual(calls[3][2]["symbol"], "BTCUSDT")
        self.assertEqual(calls[3][2]["limit"], aggregator.FUTURES_ORDER_LIMIT)

    def test_public_futures_demo_uses_saved_demo_route_without_credentials(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        _, demo, contract_api, _, calls = self._fixture_contract_routes()
        profile = contract_api.resolve_runtime_profile.return_value
        with mock.patch.object(fetcher, "_contract_module", return_value=contract_api):
            for configured, expected in ((demo, demo), ("", "https://api-sim.weex.com")):
                with self.subTest(configured=configured):
                    profile.demo_base_url = configured
                    result = fetcher._send_contract_request(
                        profile_name="main", endpoint_key="market.get_symbol_price", query={"symbol": "BTCUSDT"},
                        public=True, trading_mode="demo",
                    )
                    self.assertEqual(result, {"origin": expected})
                    self.assertEqual(calls[-1], ("market.get_symbol_price", expected, {"symbol": "BTCUSDT"}))
        kwargs = contract_api.WeexContractClient.call_args.kwargs
        self.assertIsNone(kwargs["mcp_read_settings"].profile_id)
        for field in ("api_key", "api_secret", "api_passphrase", "profile_name"):
            self.assertIsNone(kwargs[field])
        contract_api.ensure_private_runtime_ready.assert_not_called()

    def test_demo_account_aggregation_stops_with_a_structured_missing_origin_error(self) -> None:
        _, _, contract_api, _, _ = self._fixture_contract_routes()
        contract_api.resolve_runtime_profile.return_value.demo_base_url = None
        out = io.StringIO()
        with (
            mock.patch.object(aggregator.WeexApiFetcher, "_contract_module", return_value=contract_api),
            mock.patch("sys.stdout", out),
        ):
            exit_code = aggregator.main([
                "collect-account-risk", "--profile", "main", "--market", "futures", "--trading-mode", "demo",
            ])
        self.assertEqual(exit_code, 1)
        self.assertEqual(json.loads(out.getvalue())["code"], "demo_profile_origin_required")
        contract_api.WeexContractClient.assert_not_called()

    def test_public_futures_read_uses_the_named_profile_route_without_credentials(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        contract_api = fetcher._contract_module()
        stg_origin = "https://stg-api-contract.weex.tech"
        profile = mock.Mock(contract_base_url=stg_origin)
        with (
            mock.patch.object(contract_api, "refresh_agent_records"),
            mock.patch.object(contract_api, "resolve_runtime_profile", return_value=profile) as resolve,
            mock.patch.object(contract_api, "WeexContractClient") as client_cls,
        ):
            client_cls.return_value.read_endpoint.return_value = {"ok": True, "data": {"price": "100"}}
            payload = fetcher._send_contract_request(
                profile_name="stg", endpoint_key="market.get_symbol_price",
                query={"symbol": "BTCUSDT", "priceType": "MARK"}, public=True,
            )

        self.assertEqual(payload, {"price": "100"})
        kwargs = client_cls.call_args.kwargs
        self.assertEqual(kwargs["base_url"], stg_origin)
        self.assertIsNone(kwargs["mcp_read_settings"].profile_id)
        for key in ("api_key", "api_secret", "api_passphrase", "profile_name"):
            self.assertIsNone(kwargs[key])
        resolve.assert_called_once_with(requested_profile="stg", allow_invalid_default=False)

    def test_contract_fetcher_uses_explicit_read_endpoint_without_prepare_or_send(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        endpoint = object()
        contract_api = mock.Mock()
        contract_api.ENDPOINTS = {"market.get_server_time": endpoint}
        client = mock.Mock()
        client.read_endpoint.return_value = {
            "ok": True,
            "status": 200,
            "data": {"serverTime": 123},
        }

        with mock.patch.object(
            fetcher,
            "_build_public_contract_client",
            return_value=(contract_api, client),
        ):
            payload = fetcher._send_contract_request(
                profile_name="",
                endpoint_key="market.get_server_time",
                query={},
                public=True,
            )

        self.assertEqual(payload, {"serverTime": 123})
        client.read_endpoint.assert_called_once_with(
            endpoint=endpoint,
            query={},
            body={},
        )
        client.describe_request.assert_not_called()

    def test_spot_fetcher_uses_explicit_read_endpoint_without_prepare_or_send(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        endpoint = object()
        spot_api = mock.Mock()
        spot_api.ENDPOINTS = {"spot.market.get_ticker_info": endpoint}
        client = mock.Mock()
        client.read_endpoint.return_value = {
            "ok": True,
            "status": 200,
            "data": {"symbol": "BTCUSDT", "price": "100"},
        }

        with mock.patch.object(
            fetcher,
            "_build_public_spot_client",
            return_value=(spot_api, client),
        ):
            payload = fetcher._send_spot_request(
                profile_name="",
                endpoint_key="spot.market.get_ticker_info",
                query={"symbol": "BTCUSDT"},
                public=True,
            )

        self.assertEqual(payload, {"symbol": "BTCUSDT", "price": "100"})
        client.read_endpoint.assert_called_once_with(
            endpoint=endpoint,
            query={"symbol": "BTCUSDT"},
            body={},
        )
        client.describe_request.assert_not_called()


class ReplayCollectionTests(unittest.TestCase):
    def test_normalized_fills_preserve_reported_assets_and_do_not_guess(self) -> None:
        for market in ("spot", "futures"):
            with self.subTest(market=market):
                rows = aggregator._normalize_fills([
                    {"symbol": "BTCUSDT", "commission": "0.01", "commissionAsset": "btc", "isMaker": True},
                    {"symbol": "BTCUSDT", "commission": "1", "commissionAsset": None, "maker": False},
                    {"symbol": "BTCUSDT", "commission": "0", "isMaker": None},
                ], market)
                self.assertEqual([row.get("commission_asset") for row in rows], ["BTC", None, None])
                self.assertEqual([row.get("is_maker") for row in rows], [True, False, None])
                self.assertTrue(all(row.get("realized_pnl_asset") is None for row in rows))

    def test_replay_reports_missing_futures_realized_pnl_asset_without_guessing(self) -> None:
        analysis_scripts = ROOT.parent / "weex-analysis-skill" / "scripts"
        with mock.patch.object(sys, "path", [str(analysis_scripts), *sys.path]):
            from weex_analysis_cli import analyze_replay

        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = [{"asset": "USDT", "balance": "1000"}]
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_historical_pending_orders.return_value = []
        fetcher.fetch_futures_klines.return_value = []
        fetcher.fetch_futures_bills.return_value = {"items": [{
            "billId": 31, "asset": "USDT", "symbol": "BTCUSDT", "income": "10",
            "incomeType": "position_close_long", "time": 1710001800000,
        }]}
        common = {"symbol": "BTCUSDT", "positionSide": "LONG", "qty": "0.01",
                  "commission": "0.5", "commissionAsset": "USDT", "maker": False}
        opening = {**common, "id": 21, "orderId": 11, "side": "BUY", "price": "65000",
                   "quoteQty": "650", "realizedPnl": "0", "time": 1710000000000}
        closing = {**common, "id": 22, "orderId": 12, "side": "SELL", "price": "66000",
                   "quoteQty": "660", "realizedPnl": "10", "time": 1710001800000}
        reason = "futures_realized_pnl_asset_unavailable"
        for explicit_asset, expected_net in ((None, None), ("USDT", 9.0), ("USDC", None)):
            with self.subTest(explicit_asset=explicit_asset):
                fetcher.fetch_futures_fills.return_value = [
                    opening, {**closing, **({"realizedPnlAsset": explicit_asset} if explicit_asset else {})},
                ]
                payload = aggregator.TradeDataAggregator(fetcher=fetcher).collect_replay_payload(
                    profile_name="fixture", market="futures", period="7d", symbol="BTCUSDT",
                )
                self.assertEqual(payload["reconstructed_closed_trade_count"], 1)
                self.assertEqual(payload["fills"][1]["realized_pnl"], 10.0)
                self.assertEqual(payload["fills"][1]["realized_pnl_asset"], explicit_asset)
                self.assertEqual(payload["fills"][1]["commission_asset"], "USDT")
                report = analyze_replay(payload)
                self.assertEqual(report["metrics"]["net_pnl"], expected_net)
                self.assertEqual(report["metrics"]["net_pnl_asset"], "USDT" if expected_net is not None else None)
                self.assertEqual(reason in payload["degraded_reasons"], explicit_asset is None)
                self.assertEqual(reason in report["degraded_reasons"], explicit_asset is None)

    def test_account_risk_normalizes_separated_position_identity(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = []
        fetcher.fetch_futures_positions.return_value = [
            {
                "id": 785178733873988293,
                "symbol": "ETHUSDT",
                "positionSide": "LONG",
                "size": "0.001",
                "separatedMode": "SEPARATED",
                "separatedOpenOrderId": 785178733848822469,
            }
        ]
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_orders.return_value = []

        payload = aggregator.TradeDataAggregator(fetcher=fetcher).collect_account_risk_payload(
            profile_name="main",
            market="futures",
            trading_mode="live",
            symbol="ETHUSDT",
        )

        self.assertEqual(payload["positions"][0]["position_id"], "785178733873988293")
        self.assertEqual(
            payload["positions"][0]["separated_open_order_id"],
            "785178733848822469",
        )

    def test_extract_latest_price_rejects_non_positive_and_non_finite_values(self) -> None:
        for raw_price in ("0", "-1", "nan", "inf", "-inf"):
            with self.subTest(raw_price=raw_price):
                self.assertIsNone(
                    aggregator._extract_latest_price(
                        {"symbol": "SBETUSDT", "price": raw_price}
                    )
                )

    def test_spot_order_snapshot_does_not_replace_missing_quote_balance_with_total_equity(self) -> None:
        account_snapshot, _ = aggregator._build_spot_account_estimates(
            balances=[
                {
                    "asset": "BTC",
                    "balance": 0.1,
                    "available_balance": 0.1,
                }
            ],
            symbol="BTCUSDT",
            fetch_spot_latest_price=lambda *, symbol: {
                "symbol": symbol,
                "price": "65000",
            },
            degraded_reasons=[],
        )

        self.assertEqual(account_snapshot["equity"], 6500.0)
        self.assertIsNone(account_snapshot["available_balance"])

    def test_spot_order_snapshot_exposes_distinct_base_and_quote_available_balances(self) -> None:
        account_snapshot, _ = aggregator._build_spot_account_estimates(
            balances=[
                {"asset": "BTC", "balance": 0.4, "available_balance": 0.3},
                {"asset": "USDT", "balance": 100, "available_balance": 80},
            ],
            symbol="BTCUSDT",
            fetch_spot_latest_price=lambda *, symbol: {
                "symbol": symbol,
                "price": "65000",
            },
            degraded_reasons=[],
        )

        self.assertEqual(account_snapshot["base_asset"], "BTC")
        self.assertEqual(account_snapshot["base_available_quantity"], 0.3)
        self.assertEqual(account_snapshot["quote_asset"], "USDT")
        self.assertEqual(account_snapshot["quote_available_balance"], 80.0)
        self.assertEqual(account_snapshot["quote_available_balance_u"], 80.0)
        self.assertEqual(account_snapshot["available_balance"], 80.0)

    def test_collect_replay_payload_rejects_spot_market_without_symbol(self) -> None:
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=mock.Mock())

        with self.assertRaises(aggregator.AggregationInputError) as exc_info:
            trade_aggregator.collect_replay_payload(
                profile_name="demo",
                market="spot",
                period="7d",
                symbol=None,
            )

        self.assertIn("symbol", str(exc_info.exception))
        self.assertIn("spot", str(exc_info.exception))

    def test_collect_replay_payload_normalizes_futures_history_and_account_state(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "620",
            "unrealizePnl": "30",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "marginType": "CROSSED",
                "separatedMode": "COMBINED",
                "size": "0.01",
                "openValue": "650",
                "leverage": "10",
                "createdTime": 1710000000000,
                "updatedTime": 1710003600000,
            }
        ]
        fetcher.fetch_futures_orders.return_value = [
            {
                "symbol": "BTCUSDT",
                "orderId": 11,
                "clientOrderId": "abc",
                "side": "BUY",
                "positionSide": "LONG",
                "marginType": "CROSSED",
                "separatedMode": "COMBINED",
                "type": "LIMIT",
                "status": "FILLED",
                "origQty": "0.01",
                "executedQty": "0.01",
                "cumQuote": "650",
                "avgPrice": "65000",
                "price": "65000",
                "time": 1710000000000,
                "updateTime": 1710003600000,
            }
        ]
        fetcher.fetch_futures_fills.return_value = [
            {
                "id": 21,
                "orderId": 11,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "positionSide": "LONG",
                "marginType": "CROSSED",
                "separatedMode": "COMBINED",
                "price": "65000",
                "qty": "0.01",
                "quoteQty": "650",
                "realizedPnl": "12",
                "commission": "0.5",
                "time": 1710003600000,
            }
        ]
        fetcher.fetch_futures_bills.return_value = {
            "items": [
                {
                    "billId": 31,
                    "asset": "USDT",
                    "symbol": "BTCUSDT",
                    "income": "12",
                    "incomeType": "position_close_long",
                    "fillFee": "0.5",
                    "time": 1710003600000,
                }
            ]
        }
        fetcher.fetch_futures_klines.return_value = [
            [1710000000000, "64000", "66000", "63500", "65000", "100", 1710003599999, "6500000", 120, "55", "3575000"]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="futures",
            period="7d",
            symbol="BTCUSDT",
        )

        self.assertEqual(result["market"], "futures")
        self.assertEqual(result["closed_trade_count"], 1)
        self.assertEqual(result["balances"][0]["account_scope"], "personal_futures")
        self.assertEqual(result["balances"][0]["available_balance"], 620.0)
        self.assertEqual(result["positions"][0]["account_scope"], "personal_futures")
        self.assertEqual(result["positions"][0]["symbol"], "BTCUSDT")
        self.assertEqual(result["positions"][0]["margin_type"], "CROSSED")
        self.assertEqual(result["positions"][0]["position_mode"], "COMBINED")
        self.assertEqual(result["orders"][0]["account_scope"], "personal_futures")
        self.assertEqual(result["orders"][0]["status"], "FILLED")
        self.assertEqual(result["orders"][0]["margin_type"], "CROSSED")
        self.assertEqual(result["orders"][0]["position_mode"], "COMBINED")
        self.assertEqual(result["fills"][0]["account_scope"], "personal_futures")
        self.assertEqual(result["fills"][0]["realized_pnl"], 12.0)
        self.assertEqual(result["fills"][0]["margin_type"], "CROSSED")
        self.assertEqual(result["fills"][0]["position_mode"], "COMBINED")
        self.assertEqual(result["bills"][0]["type"], "position_close_long")
        self.assertEqual(result["price_series"][0]["close"], 65000.0)
        self.assertEqual(result["price_series"][0]["symbol"], "BTCUSDT")

    def test_normalize_positions_preserves_open_and_current_value_semantics(self) -> None:
        positions = aggregator._normalize_positions(
            [
                {
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "size": "0.020000",
                    "openValue": "1801.0670000",
                    "unrealizePnl": "-85.5690000",
                    "marginSize": "90.05335",
                    "liquidatePrice": "0",
                },
                {
                    "symbol": "ETHUSDT",
                    "side": "SHORT",
                    "size": "0.5",
                    "openValue": "1500",
                    "unrealizePnl": "100",
                    "marginSize": "150",
                    "liquidatePrice": "4200",
                },
            ],
            "futures",
        )

        long_position, short_position = positions
        self.assertEqual(long_position["open_value"], 1801.067)
        self.assertAlmostEqual(long_position["entry_price"], 90053.35)
        self.assertAlmostEqual(long_position["notional"], 1715.498)
        self.assertAlmostEqual(long_position["mark_price"], 85774.9)
        self.assertEqual(long_position["margin_size"], 90.05335)
        self.assertEqual(long_position["liquidation_price"], 0.0)
        self.assertEqual(short_position["open_value"], 1500.0)
        self.assertEqual(short_position["entry_price"], 3000.0)
        self.assertEqual(short_position["notional"], 1400.0)
        self.assertEqual(short_position["mark_price"], 2800.0)
        self.assertEqual(short_position["liquidation_price"], 4200.0)

    def test_normalize_positions_keeps_current_value_unknown_without_current_evidence(self) -> None:
        position = aggregator._normalize_positions(
            [
                {
                    "symbol": "GOMININGUSDT",
                    "side": "LONG",
                    "size": "460",
                    "openValue": "152.4",
                }
            ],
            "futures",
        )[0]

        self.assertEqual(position["open_value"], 152.4)
        self.assertAlmostEqual(position["entry_price"], 152.4 / 460.0)
        self.assertIsNone(position["notional"])
        self.assertIsNone(position["mark_price"])

    def test_collect_replay_payload_marks_demo_futures_as_partial_without_live_fallback(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "900",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCSUSDT",
                "side": "LONG",
                "size": "0.01",
                "openValue": "650",
                "unrealizePnl": "12",
            }
        ]
        fetcher.fetch_futures_orders.return_value = [
            {
                "symbol": "BTCSUSDT",
                "orderId": "demo-order-1",
                "clientOrderId": "demo-client-1",
                "side": "BUY",
                "positionSide": "LONG",
                "type": "MARKET",
                "status": "FILLED",
                "origQty": "0.01",
                "executedQty": "0.01",
                "time": 1710000000000,
            }
        ]
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        with mock.patch.object(aggregator, "resolve_language", return_value="zh"):
            result = trade_aggregator.collect_replay_payload(
                profile_name="demo",
                market="futures",
                trading_mode="demo",
                period="7d",
                symbol="BTCUSDT",
            )

        self.assertEqual(result["trading_mode"], "demo")
        self.assertEqual(result["environment"]["trading_mode"], "demo")
        self.assertEqual(result["user_environment_prefix"], "当前交易环境：模拟盘")
        self.assertEqual(
            result["environment"]["notice"],
            "This operation targets WEEX futures demo mode.",
        )
        self.assertNotIn("account environment", result["environment"]["notice"])
        self.assertEqual(result["balances"][0]["account_scope"], "sim_futures")
        self.assertEqual(result["positions"][0]["account_scope"], "sim_futures")
        self.assertEqual(result["positions"][0]["symbol"], "BTCUSDT")
        self.assertEqual(result["orders"][0]["account_scope"], "sim_futures")
        self.assertEqual(result["orders"][0]["symbol"], "BTCUSDT")
        self.assertTrue(result["partial"])
        self.assertIn("demo_futures_fills_unavailable", result["degraded_reasons"])
        self.assertIn("demo_futures_bills_unavailable", result["degraded_reasons"])
        self.assertIn("demo_futures_conditional_orders_unavailable", result["degraded_reasons"])
        fetcher.fetch_futures_balance.assert_called_once_with(profile_name="demo", trading_mode="demo")
        fetcher.fetch_futures_positions.assert_called_once_with(profile_name="demo", trading_mode="demo")
        fetcher.fetch_futures_orders.assert_called_once()
        self.assertEqual(fetcher.fetch_futures_orders.call_args.kwargs["trading_mode"], "demo")
        self.assertEqual(fetcher.fetch_futures_klines.call_args.kwargs.get("trading_mode"), "demo")
        fetcher.fetch_futures_fills.assert_not_called()
        fetcher.fetch_futures_bills.assert_not_called()
        fetcher.fetch_futures_historical_pending_orders.assert_not_called()

    def test_collect_replay_payload_includes_futures_historical_pending_orders_for_discipline_review(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = []
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_fills.return_value = []
        fetcher.fetch_futures_bills.return_value = []
        fetcher.fetch_futures_historical_pending_orders.return_value = {
            "orders": [
                {
                    "algoId": 91,
                    "actualOrderId": 901,
                    "symbol": "BTCUSDT",
                    "orderType": "TAKE_PROFIT_MARKET",
                    "side": "SELL",
                    "positionSide": "LONG",
                    "algoStatus": "CANCELED",
                    "quantity": "0.01",
                    "tpTriggerPrice": "70000",
                    "closePosition": True,
                    "reduceOnly": True,
                    "createTime": 1710001000000,
                    "updateTime": 1710002000000,
                }
            ]
        }
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="futures",
            period="7d",
            symbol=None,
        )

        matching_orders = [
            order
            for order in result["orders"]
            if order["symbol"] == "BTCUSDT" and order["order_type"] == "take_profit_market"
        ]

        self.assertEqual(len(matching_orders), 1)
        self.assertEqual(matching_orders[0]["status"], "CANCELED")
        self.assertEqual(matching_orders[0]["order_id"], "901")
        self.assertEqual(matching_orders[0]["tp_trigger_price"], 70000.0)

    def test_normalize_conditional_order_uses_algo_id_when_actual_order_id_is_zero(self) -> None:
        normalized = aggregator._normalize_orders(
            [
                {
                    "algoId": 91,
                    "actualOrderId": 0,
                    "symbol": "BTCUSDT",
                    "orderType": "TAKE_PROFIT_MARKET",
                    "side": "SELL",
                    "positionSide": "LONG",
                    "algoStatus": "CANCELED",
                    "quantity": "0.01",
                    "reduceOnly": False,
                    "closePosition": False,
                    "createTime": 1710001000000,
                    "updateTime": 1710002000000,
                }
            ],
            "futures",
        )[0]

        self.assertEqual(normalized["order_id"], "91")
        self.assertEqual(normalized["time"], 1710001000000)
        self.assertFalse(normalized["reduce_only"])
        self.assertFalse(normalized["close_position"])

    def test_normalize_conditional_order_preserves_client_algo_id(self) -> None:
        normalized = aggregator._normalize_orders(
            [
                {
                    "algoId": 91,
                    "actualOrderId": 0,
                    "clientAlgoId": "mon_price_demo",
                    "symbol": "BTCUSDT",
                    "orderType": "TAKE_PROFIT_MARKET",
                    "side": "SELL",
                    "positionSide": "LONG",
                    "algoStatus": "NOT_TRIGGER",
                    "quantity": "0.01",
                    "tpTriggerPrice": "70000",
                    "createTime": 1710001000000,
                }
            ],
            "futures",
        )[0]

        self.assertEqual(normalized["client_order_id"], "mon_price_demo")

    def test_normalize_order_parses_string_false_boolean_fields(self) -> None:
        normalized = aggregator._normalize_orders(
            [
                {
                    "orderId": 11,
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "positionSide": "LONG",
                    "reduceOnly": "false",
                    "closePosition": "false",
                    "origQty": "0.01",
                    "executedQty": "0",
                    "time": 1710000000000,
                }
            ],
            "futures",
        )[0]

        self.assertFalse(normalized["reduce_only"])
        self.assertFalse(normalized["close_position"])

    def test_collect_replay_payload_normalizes_spot_symbol_specific_data(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {
                    "asset": "USDT",
                    "free": "520",
                    "locked": "10",
                }
            ]
        }
        fetcher.fetch_spot_orders.return_value = [
            {
                "symbol": "ETHUSDT",
                "orderId": 41,
                "clientOrderId": "spot-1",
                "side": "BUY",
                "type": "LIMIT",
                "status": "FILLED",
                "origQty": "0.5",
                "executedQty": "0.5",
                "cummulativeQuoteQty": "1500",
                "price": "3000",
                "time": 1710000000000,
                "updateTime": 1710003600000,
            }
        ]
        fetcher.fetch_spot_fills.return_value = [
            {
                "id": 51,
                "orderId": 41,
                "symbol": "ETHUSDT",
                "price": "3000",
                "qty": "0.5",
                "quoteQty": "1500",
                "commission": "1.2",
                "time": 1710003600000,
                "isBuyer": True,
            }
        ]
        fetcher.fetch_spot_bills.return_value = {
            "items": [
                {
                    "billId": 61,
                    "coinName": "USDT",
                    "bizType": "trade_out",
                    "deltaAmount": "-1500",
                    "afterAmount": "520",
                    "fees": "1.2",
                    "cTime": "1710003600000",
                }
            ]
        }
        fetcher.fetch_spot_klines.return_value = [
            [1710000000000, "2950", "3050", "2940", "3000", "90", 1710003599999, "270000", 80]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="7d",
            symbol="ETHUSDT",
        )

        self.assertEqual(result["market"], "spot")
        self.assertEqual(result["balances"][0]["account_scope"], "personal_spot")
        self.assertEqual(result["balances"][0]["asset"], "USDT")
        self.assertEqual(result["balances"][0]["balance"], 530.0)
        self.assertEqual(result["balances"][0]["available_balance"], 520.0)
        self.assertEqual(result["orders"][0]["account_scope"], "personal_spot")
        self.assertEqual(result["orders"][0]["order_id"], "41")
        self.assertIsNone(result["orders"][0]["margin_type"])
        self.assertIsNone(result["orders"][0]["position_mode"])
        self.assertEqual(result["fills"][0]["account_scope"], "personal_spot")
        self.assertEqual(result["fills"][0]["symbol"], "ETHUSDT")
        self.assertEqual(result["fills"][0]["side"], "buy")
        self.assertIsNone(result["fills"][0]["margin_type"])
        self.assertIsNone(result["fills"][0]["position_mode"])
        self.assertEqual(result["bills"][0]["type"], "trade_out")
        self.assertEqual(result["price_series"][0]["close"], 3000.0)

    def test_collect_replay_payload_marks_spot_episode_pnl_as_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {
                    "asset": "USDT",
                    "free": "520",
                    "locked": "10",
                }
            ]
        }
        fetcher.fetch_spot_orders.return_value = [
            {
                "symbol": "ETHUSDT",
                "orderId": 41,
                "clientOrderId": "spot-open",
                "side": "BUY",
                "type": "LIMIT",
                "status": "FILLED",
                "origQty": "0.5",
                "executedQty": "0.5",
                "price": "3000",
                "time": 1710000000000,
                "updateTime": 1710000000000,
            },
            {
                "symbol": "ETHUSDT",
                "orderId": 42,
                "clientOrderId": "spot-close",
                "side": "SELL",
                "type": "LIMIT",
                "status": "FILLED",
                "origQty": "0.5",
                "executedQty": "0.5",
                "price": "3050",
                "time": 1710003600000,
                "updateTime": 1710003600000,
            },
        ]
        fetcher.fetch_spot_fills.return_value = [
            {
                "id": 51,
                "orderId": 41,
                "symbol": "ETHUSDT",
                "price": "3000",
                "qty": "0.5",
                "quoteQty": "1500",
                "commission": "1.2",
                "time": 1710000000000,
                "isBuyer": True,
            },
            {
                "id": 52,
                "orderId": 42,
                "symbol": "ETHUSDT",
                "price": "3050",
                "qty": "0.5",
                "quoteQty": "1525",
                "commission": "1.2",
                "time": 1710003600000,
                "isBuyer": False,
            },
        ]
        fetcher.fetch_spot_bills.return_value = {"items": []}
        fetcher.fetch_spot_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="7d",
            symbol="ETHUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertEqual(result["closed_trade_count"], 1)
        self.assertIn("replay_episode_pnl_unavailable", result["degraded_reasons"])

    def test_collect_replay_payload_uses_degraded_mode_for_all_market_without_symbol(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "600",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_fills.return_value = []
        fetcher.fetch_futures_bills.return_value = {"items": []}
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="all",
            period="7d",
            symbol=None,
        )

        self.assertEqual(result["market"], "all")
        self.assertTrue(result["partial"])
        self.assertEqual(result["balances"][0]["account_scope"], "personal_futures")
        self.assertIn(
            {"code": "spot_symbol_required", "message": "spot history is only collected when symbol is provided."},
            result["constraints"],
        )
        self.assertIn("spot_history_skipped_without_symbol", result["degraded_reasons"])
        fetcher.fetch_spot_balance.assert_not_called()
        fetcher.fetch_spot_orders.assert_not_called()
        fetcher.fetch_spot_fills.assert_not_called()
        fetcher.fetch_spot_bills.assert_not_called()
        fetcher.fetch_spot_klines.assert_not_called()

    def test_collect_replay_payload_propagates_partial_and_degraded_reasons(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "600",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = {
            "items": [],
            "_meta": {
                "partial": True,
                "degraded_reasons": ["orders_window_truncated"],
            },
        }
        fetcher.fetch_futures_fills.return_value = []
        fetcher.fetch_futures_bills.return_value = {"items": []}
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="futures",
            period="7d",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertIn("orders_window_truncated", result["degraded_reasons"])

    def test_collect_replay_payload_counts_closed_episode_instead_of_entry_fill(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "600",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = [
            {
                "symbol": "BTCUSDT",
                "orderId": 101,
                "side": "BUY",
                "positionSide": "LONG",
                "status": "FILLED",
                "origQty": "0.01",
                "executedQty": "0.01",
                "price": "65000",
                "time": 1710000000000,
                "updateTime": 1710000000000,
            },
            {
                "symbol": "BTCUSDT",
                "orderId": 102,
                "side": "SELL",
                "positionSide": "LONG",
                "status": "FILLED",
                "reduceOnly": True,
                "origQty": "0.01",
                "executedQty": "0.01",
                "price": "65100",
                "time": 1710001800000,
                "updateTime": 1710001800000,
            },
        ]
        fetcher.fetch_futures_fills.return_value = [
            {
                "id": 201,
                "orderId": 101,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "positionSide": "LONG",
                "price": "65000",
                "qty": "0.01",
                "quoteQty": "650",
                "realizedPnl": "0",
                "commission": "0.5",
                "time": 1710000000000,
            },
            {
                "id": 202,
                "orderId": 102,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "positionSide": "LONG",
                "price": "65100",
                "qty": "0.01",
                "quoteQty": "651",
                "realizedPnl": "10",
                "commission": "0.5",
                "time": 1710001800000,
            },
        ]
        fetcher.fetch_futures_bills.return_value = {"items": []}
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="futures",
            period="7d",
            symbol="BTCUSDT",
        )

        self.assertEqual(result["closed_trade_count"], 1)

    def test_collect_replay_payload_does_not_count_entry_only_history_as_closed_trade(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {
                    "asset": "USDT",
                    "free": "520",
                    "locked": "10",
                }
            ]
        }
        fetcher.fetch_spot_orders.return_value = [
            {
                "symbol": "ETHUSDT",
                "orderId": 41,
                "clientOrderId": "spot-1",
                "side": "BUY",
                "type": "LIMIT",
                "status": "FILLED",
                "origQty": "0.5",
                "executedQty": "0.5",
                "cummulativeQuoteQty": "1500",
                "price": "3000",
                "time": 1710000000000,
                "updateTime": 1710003600000,
            }
        ]
        fetcher.fetch_spot_fills.return_value = [
            {
                "id": 51,
                "orderId": 41,
                "symbol": "ETHUSDT",
                "price": "3000",
                "qty": "0.5",
                "quoteQty": "1500",
                "commission": "1.2",
                "time": 1710003600000,
                "isBuyer": True,
            }
        ]
        fetcher.fetch_spot_bills.return_value = {"items": []}
        fetcher.fetch_spot_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="7d",
            symbol="ETHUSDT",
        )

        self.assertEqual(result["closed_trade_count"], 0)

    def test_collect_replay_payload_marks_exit_only_history_as_partial_carry_in(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "600",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = [
            {
                "symbol": "BTCUSDT",
                "orderId": 11,
                "clientOrderId": "carry-in-close",
                "side": "SELL",
                "positionSide": "LONG",
                "type": "MARKET",
                "status": "FILLED",
                "reduceOnly": True,
                "origQty": "0.01",
                "executedQty": "0.01",
                "cumQuote": "650",
                "avgPrice": "65000",
                "price": "0",
                "time": 1710000000000,
                "updateTime": 1710000000000,
            }
        ]
        fetcher.fetch_futures_fills.return_value = [
            {
                "id": 21,
                "orderId": 11,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "positionSide": "LONG",
                "price": "65000",
                "qty": "0.01",
                "quoteQty": "650",
                "realizedPnl": "12",
                "commission": "0.5",
                "time": 1710000000000,
            }
        ]
        fetcher.fetch_futures_bills.return_value = {"items": []}
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="futures",
            period="7d",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertEqual(result["closed_trade_count"], 1)
        self.assertIn("replay_carry_in_detected", result["degraded_reasons"])

    def test_collect_replay_payload_degrades_when_spot_balance_endpoint_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.side_effect = _spot_failure("spot.account.get_account_balance", code="-1000", http_status=200)
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_fills.return_value = []
        fetcher.fetch_spot_bills.return_value = {"items": []}
        fetcher.fetch_spot_klines.return_value = [
            [1710000000000, "64000", "66000", "63500", "65000", "90", 1710003599999, "270000", 80]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="7d",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertEqual(result["balances"], [])
        self.assertEqual(result["price_series"][0]["close"], 65000.0)
        self.assertIn("spot_balance_unavailable", result["degraded_reasons"])

    def test_collect_replay_payload_degrades_when_spot_klines_are_rate_limited(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "100", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_fills.return_value = []
        fetcher.fetch_spot_bills.return_value = {"items": []}
        fetcher.fetch_spot_klines.side_effect = _spot_failure("spot.market.get_k_line_data", http_status=429, public=True)
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="30d",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertEqual(result["price_series"], [])
        self.assertIn("spot_kline_unavailable", result["degraded_reasons"])

    def test_collect_replay_payload_degrades_when_spot_bills_are_rate_limited(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "100", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_fills.return_value = []
        fetcher.fetch_spot_bills.side_effect = _spot_failure("spot.account.get_bill_records", code="-1059", http_status=400)
        fetcher.fetch_spot_klines.return_value = [
            [1710000000000, "64000", "66000", "63500", "65000", "90", 1710003599999, "270000", 80]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_replay_payload(
            profile_name="demo",
            market="spot",
            period="30d",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertEqual(result["bills"], [])
        self.assertIn("spot_bills_unavailable", result["degraded_reasons"])

    def test_collect_order_risk_payload_reads_live_pending_orders_for_futures_tp_sl(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "size": "0.01",
                "openValue": "650",
                "leverage": "10",
            }
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = [
            {
                "symbol": "BTCUSDT",
                "positionSide": "LONG",
                "origQty": "0.01",
                "executedQty": "0",
                "tpTriggerPrice": "68000",
                "slTriggerPrice": "62000",
            }
        ]
        fetcher.fetch_futures_klines.return_value = [
            [1710000000000, "64000", "66000", "63500", "65000", "100", 1710003599999, "6500000", 120]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_order_risk_payload(
            profile_name="demo",
            market="futures",
            raw_order={
                "symbol": "BTCUSDT",
                "side": "BUY",
                "position_side": "LONG",
                "order_type": "LIMIT",
                "quantity": 0.01,
                "price": 65000,
            },
        )

        self.assertFalse(result["tp_sl"]["has_take_profit"])
        self.assertFalse(result["tp_sl"]["has_stop_loss"])
        self.assertAlmostEqual(result["tp_sl"]["required_covered_qty"], 0.02)
        self.assertAlmostEqual(result["tp_sl"]["take_profit_covered_qty"], 0.01)
        self.assertAlmostEqual(result["tp_sl"]["stop_loss_covered_qty"], 0.01)

    def test_collect_order_risk_payload_includes_recent_order_history_for_frequency_alert(self) -> None:
        now_ms = 1710004200000
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "620",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {"symbol": "BTCUSDT", "price": "65000"}
        fetcher.fetch_futures_orders.return_value = [
            {
                "orderId": 100 + index,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "positionSide": "LONG",
                "type": "MARKET",
                "status": "FILLED",
                "origQty": "0.001",
                "executedQty": "0.001",
                "time": now_ms - (index * 5 * 60 * 1000),
            }
            for index in range(7)
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        with mock.patch.object(aggregator.time, "time", return_value=now_ms / 1000):
            payload = trade_aggregator.collect_order_risk_payload(
                profile_name="main",
                market="futures",
                trading_mode="live",
                raw_order={
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "positionSide": "LONG",
                    "type": "MARKET",
                    "quantity": "0.001",
                },
            )

        self.assertEqual(len(payload["recent_orders"]), 7)
        self.assertTrue(
            hasattr(aggregator, "RECENT_ORDER_LOOKBACK_MS"),
            "recent order lookback should be a named constant",
        )
        fetcher.fetch_futures_orders.assert_called_once_with(
            profile_name="main",
            trading_mode="live",
            start_ms=now_ms - getattr(aggregator, "RECENT_ORDER_LOOKBACK_MS"),
            end_ms=now_ms,
            symbol="BTCUSDT",
        )
        result = risk_review.analyze_order_risk(payload)
        self.assertIn("high_trade_frequency", {alert["type"] for alert in result["alerts"]})

    def test_collect_order_risk_payload_marks_partial_when_recent_order_history_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "620",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {"symbol": "BTCUSDT", "price": "65000"}
        fetcher.fetch_futures_orders.side_effect = aggregator.AggregationInputError("order history unavailable")
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        try:
            payload = trade_aggregator.collect_order_risk_payload(
                profile_name="main",
                market="futures",
                trading_mode="live",
                raw_order={
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "positionSide": "LONG",
                    "type": "MARKET",
                    "quantity": "0.001",
                },
            )
        except aggregator.AggregationInputError as exc:
            self.fail(f"order history failure should degrade instead of aborting preview: {exc}")

        self.assertTrue(payload["partial"])
        self.assertIn(aggregator.RECENT_ORDER_HISTORY_UNAVAILABLE, payload["degraded_reasons"])
        self.assertEqual(payload["recent_orders"], [])

    def test_collect_account_risk_payload_marks_partial_when_recent_order_history_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "620",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {"symbol": "BTCUSDT", "price": "65000"}
        fetcher.fetch_futures_orders.side_effect = aggregator.AggregationInputError("order history unavailable")
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        try:
            payload = trade_aggregator.collect_account_risk_payload(
                profile_name="main",
                market="futures",
                trading_mode="live",
                symbol="BTCUSDT",
            )
        except aggregator.AggregationInputError as exc:
            self.fail(f"order history failure should degrade instead of aborting account scan: {exc}")

        self.assertTrue(payload["partial"])
        self.assertIn(aggregator.RECENT_ORDER_HISTORY_UNAVAILABLE, payload["degraded_reasons"])
        self.assertEqual(payload["recent_orders"], [])

    def test_fetch_futures_open_orders_paginates_all_pages(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        def fake_send_contract_request(**kwargs):
            query = kwargs["query"]
            page = query["page"]
            if page == 0:
                return {
                    "items": [
                        {
                            "orderId": 100 + index,
                            "clientOrderId": f"page0-{index}",
                            "symbol": "BTCUSDT",
                            "time": 1710000000000 + index,
                        }
                        for index in range(aggregator.FUTURES_OPEN_ORDER_LIMIT)
                    ]
                }
            if page == 1:
                return {
                    "items": [
                        {
                            "orderId": 200,
                            "clientOrderId": "page1-0",
                            "symbol": "BTCUSDT",
                            "time": 1710000100000,
                        }
                    ]
                }
            return {"items": []}

        with mock.patch.object(fetcher, "_send_contract_request", side_effect=fake_send_contract_request) as send_mock:
            rows = fetcher.fetch_futures_open_orders(profile_name="demo", symbol="BTCUSDT")

        self.assertEqual(len(rows), aggregator.FUTURES_OPEN_ORDER_LIMIT + 1)
        self.assertEqual(rows[-1]["orderId"], 200)
        self.assertEqual([call.kwargs["query"]["page"] for call in send_mock.call_args_list], [0, 1])

    def test_fetch_futures_bills_consumes_next_key_cursor(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        responses = [
            {
                "hasNextPage": True,
                "nextKey": {"nextKeyId": 101, "nextKeyTime": 1001},
                "items": [{"billId": 1, "time": 1000, "symbol": "BTCUSDT", "incomeType": "position_funding"}],
            },
            {
                "hasNextPage": False,
                "items": [{"billId": 2, "time": 999, "symbol": "BTCUSDT", "incomeType": "position_funding"}],
            },
        ]

        with mock.patch.object(fetcher, "_send_contract_request", side_effect=responses) as send_mock:
            result = fetcher.fetch_futures_bills(
                profile_name="demo",
                start_ms=0,
                end_ms=aggregator.MIN_SPLIT_WINDOW_MS,
                symbol="BTCUSDT",
            )

        items = result["items"] if isinstance(result, dict) else result
        self.assertEqual([item["billId"] for item in items], [1, 2])
        self.assertFalse(aggregator._extract_meta(result).get("partial", False))
        self.assertEqual(send_mock.call_count, 2)
        second_body = send_mock.call_args_list[1].kwargs["body"]
        self.assertEqual(second_body["nextKeyId"], 101)
        self.assertEqual(second_body["nextKeyTime"], 1001)

    def test_collect_order_risk_payload_keeps_partial_live_tp_sl_as_partial_coverage(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "size": "1.0",
                "openValue": "65000",
                "leverage": "10",
            }
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = [
            {
                "symbol": "BTCUSDT",
                "positionSide": "LONG",
                "origQty": "0.1",
                "executedQty": "0",
                "tpTriggerPrice": "68000",
                "slTriggerPrice": "62000",
            }
        ]
        fetcher.fetch_futures_klines.return_value = [
            [1710000000000, "64000", "66000", "63500", "65000", "100", 1710003599999, "6500000", 120]
        ]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_order_risk_payload(
            profile_name="demo",
            market="futures",
            raw_order={
                "symbol": "BTCUSDT",
                "side": "BUY",
                "position_side": "LONG",
                "order_type": "LIMIT",
                "quantity": 0.1,
                "price": 65000,
            },
        )

        self.assertFalse(result["tp_sl"]["has_take_profit"])
        self.assertFalse(result["tp_sl"]["has_stop_loss"])
        self.assertAlmostEqual(result["tp_sl"]["required_covered_qty"], 1.1)
        self.assertAlmostEqual(result["tp_sl"]["take_profit_covered_qty"], 0.1)
        self.assertAlmostEqual(result["tp_sl"]["stop_loss_covered_qty"], 0.1)

    def test_collect_order_risk_payload_degrades_when_spot_balance_endpoint_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.side_effect = _spot_failure("spot.account.get_account_balance", code="-1000", http_status=200)
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.return_value = {
            "symbol": "BTCUSDT",
            "lastPrice": "65000",
        }
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_order_risk_payload(
            profile_name="demo",
            market="spot",
            raw_order={
                "symbol": "BTCUSDT",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": 0.01,
                "price": 65000,
            },
        )

        self.assertTrue(result["partial"])
        self.assertIsNone(result["account_snapshot"]["equity"])
        self.assertIsNone(result["account_snapshot"]["available_balance"])
        self.assertEqual(result["market_snapshot"]["current_price"], 65000.0)
        self.assertIn("spot_balance_unavailable", result["degraded_reasons"])
        self.assertIn("spot_tp_sl_state_unavailable", result["degraded_reasons"])

    def test_collect_order_risk_payload_degrades_when_futures_market_snapshot_lookup_fails(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_klines.side_effect = aggregator.AggregationInputError(
            "Contract request failed for market.get_history_klines: {'code': -1142, 'msg': \"Parameter 'symbol' is invalid.\"}"
        )
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_order_risk_payload(
            profile_name="demo",
            market="futures",
            raw_order={
                "symbol": "GOMININGUSDT",
                "side": "BUY",
                "position_side": "LONG",
                "order_type": "LIMIT",
                "quantity": 50,
                "price": 0.3313,
            },
        )

        self.assertIsNone(result["market_snapshot"]["current_price"])
        self.assertTrue(result["partial"])
        self.assertIn("futures_market_snapshot_unavailable", result["degraded_reasons"])

    def test_collect_order_risk_payload_estimates_spot_equity_and_uses_latest_price(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "100", "locked": "20"},
                {"asset": "BTC", "free": "1.0", "locked": "0.1"},
            ]
        }
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.side_effect = lambda *, symbol, profile_name: {
            "BTCUSDT": {"symbol": "BTCUSDT", "lastPrice": "50000"},
            "ETHUSDT": {"symbol": "ETHUSDT", "lastPrice": "3000"},
        }[symbol]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_order_risk_payload(
            profile_name="demo",
            market="spot",
            raw_order={
                "symbol": "ETHUSDT",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": 0.01,
                "price": 2900,
            },
        )

        self.assertAlmostEqual(result["account_snapshot"]["equity"], 55120.0)
        self.assertAlmostEqual(result["account_snapshot"]["available_balance"], 100.0)
        self.assertEqual(result["market_snapshot"]["current_price"], 3000.0)
        fetcher.fetch_spot_klines.assert_not_called()

    def test_collect_order_risk_payload_includes_recent_spot_order_history_for_frequency_alert(self) -> None:
        now_ms = 1710004200000
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "1000", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.return_value = [
            {
                "orderId": 200 + index,
                "symbol": "ETHUSDT",
                "side": "BUY",
                "type": "MARKET",
                "status": "FILLED",
                "origQty": "0.01",
                "executedQty": "0.01",
                "time": now_ms - (index * 5 * 60 * 1000),
            }
            for index in range(6)
        ]
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.return_value = {"symbol": "ETHUSDT", "lastPrice": "3000"}
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        with mock.patch.object(aggregator.time, "time", return_value=now_ms / 1000):
            payload = trade_aggregator.collect_order_risk_payload(
                profile_name="main",
                market="spot",
                raw_order={
                    "symbol": "ETHUSDT",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "0.01",
                },
            )

        self.assertEqual(len(payload["recent_orders"]), 6)
        fetcher.fetch_spot_orders.assert_called_once_with(
            profile_name="main",
            start_ms=now_ms - aggregator.RECENT_ORDER_LOOKBACK_MS,
            end_ms=now_ms,
            symbol="ETHUSDT",
        )
        result = risk_review.analyze_order_risk(payload)
        self.assertIn("high_trade_frequency", {alert["type"] for alert in result["alerts"]})

    def test_collect_order_risk_payload_marks_partial_when_recent_spot_order_history_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "1000", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.side_effect = aggregator.AggregationInputError("spot order history unavailable")
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.return_value = {"symbol": "ETHUSDT", "lastPrice": "3000"}
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        try:
            payload = trade_aggregator.collect_order_risk_payload(
                profile_name="main",
                market="spot",
                raw_order={
                    "symbol": "ETHUSDT",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "0.01",
                },
            )
        except aggregator.AggregationInputError as exc:
            self.fail(f"spot order history failure should degrade instead of aborting preview: {exc}")

        self.assertTrue(payload["partial"])
        self.assertIn(aggregator.RECENT_ORDER_HISTORY_UNAVAILABLE, payload["degraded_reasons"])
        self.assertEqual(payload["recent_orders"], [])

    def test_collect_account_risk_payload_marks_partial_when_recent_spot_order_history_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "free": "1000", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.side_effect = aggregator.AggregationInputError("spot order history unavailable")
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.return_value = {"symbol": "ETHUSDT", "lastPrice": "3000"}
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        try:
            payload = trade_aggregator.collect_account_risk_payload(
                profile_name="main",
                market="spot",
                symbol="ETHUSDT",
            )
        except aggregator.AggregationInputError as exc:
            self.fail(f"spot order history failure should degrade instead of aborting account scan: {exc}")

        self.assertTrue(payload["partial"])
        self.assertIn(aggregator.RECENT_ORDER_HISTORY_UNAVAILABLE, payload["degraded_reasons"])
        self.assertEqual(payload["recent_orders"], [])

    def test_collect_account_risk_payload_without_symbol_uses_primary_futures_position_price_anchor(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "size": "0.01",
                "openValue": "300",
                "leverage": "5",
                "unrealizePnl": "51.2",
            },
            {
                "symbol": "ETHUSDT",
                "side": "LONG",
                "size": "0.5",
                "openValue": "900",
                "leverage": "4",
            },
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {
            "symbol": "ETHUSDT",
            "price": "3150",
        }
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_account_risk_payload(
            profile_name="demo",
            market="futures",
            symbol=None,
        )

        self.assertIsNone(result["symbol"])
        self.assertEqual(result["market_snapshot"]["current_price"], 3150.0)
        eth_position = next(row for row in result["positions"] if row["symbol"] == "ETHUSDT")
        self.assertEqual(eth_position["mark_price"], 3150.0)
        self.assertEqual(eth_position["notional"], 1575.0)
        self.assertEqual(result["positions"][0]["unrealized_pnl"], 51.2)
        fetcher.fetch_futures_latest_price.assert_called_once_with(profile_name="demo", symbol="ETHUSDT")

    def test_collect_account_risk_payload_does_not_use_open_value_when_market_lookup_fails(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "GOMININGUSDT",
                "side": "LONG",
                "size": "460",
                "openValue": "152.4",
                "leverage": "20",
            }
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.side_effect = aggregator.AggregationInputError(
            "Contract request failed for market.get_symbol_price: {'code': -1142, 'msg': \"Parameter 'symbol' is invalid.\"}"
        )
        fetcher.fetch_futures_klines.side_effect = aggregator.AggregationInputError(
            "Contract request failed for market.get_history_klines: {'code': -1142, 'msg': \"Parameter 'symbol' is invalid.\"}"
        )
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_account_risk_payload(
            profile_name="demo",
            market="futures",
            symbol=None,
        )

        self.assertIsNone(result["market_snapshot"]["current_price"])
        self.assertTrue(result["partial"])
        self.assertNotIn("futures_market_snapshot_estimated_from_position", result["degraded_reasons"])
        self.assertIn("futures_market_snapshot_unavailable", result["degraded_reasons"])

    def test_collect_account_risk_payload_estimates_current_price_from_position_pnl(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "500",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "size": "0.02",
                "openValue": "1801.067",
                "unrealizePnl": "-85.569",
                "leverage": "20",
            }
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_open_orders.return_value = []
        fetcher.fetch_futures_pending_orders.return_value = []
        fetcher.fetch_futures_latest_price.side_effect = aggregator.AggregationInputError(
            "latest price unavailable"
        )
        fetcher.fetch_futures_klines.side_effect = aggregator.AggregationInputError(
            "kline price unavailable"
        )
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_account_risk_payload(
            profile_name="demo",
            market="futures",
            symbol="BTCUSDT",
        )

        self.assertAlmostEqual(result["market_snapshot"]["current_price"], 85774.9)
        self.assertAlmostEqual(result["positions"][0]["notional"], 1715.498)
        self.assertIn("futures_market_snapshot_estimated_from_position", result["degraded_reasons"])
        self.assertNotIn("futures_market_snapshot_unavailable", result["degraded_reasons"])

    def test_collect_account_risk_payload_degrades_when_spot_balance_endpoint_is_unavailable(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.side_effect = _spot_failure("spot.account.get_account_balance", code="-1000", http_status=200)
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.return_value = {
            "symbol": "BTCUSDT",
            "lastPrice": "65000",
        }
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_account_risk_payload(
            profile_name="demo",
            market="spot",
            symbol="BTCUSDT",
        )

        self.assertTrue(result["partial"])
        self.assertIsNone(result["account_snapshot"]["equity"])
        self.assertIsNone(result["account_snapshot"]["available_balance"])
        self.assertEqual(result["market_snapshot"]["current_price"], 65000.0)
        self.assertIn("spot_balance_unavailable", result["degraded_reasons"])
        self.assertIn("spot_tp_sl_state_unavailable", result["degraded_reasons"])

    def test_collect_account_risk_payload_estimates_spot_positions_from_balances(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_spot_balance.return_value = {
            "balances": [
                {"asset": "USDT", "availableBalance": "1000", "locked": "0"},
                {"asset": "BTC", "availableBalance": "0.1", "locked": "0"},
                {"asset": "ETH", "availableBalance": "1.0", "locked": "0"},
            ]
        }
        fetcher.fetch_spot_orders.return_value = []
        fetcher.fetch_spot_open_orders.return_value = []
        fetcher.fetch_spot_latest_price.side_effect = lambda *, symbol, profile_name: {
            "BTCUSDT": {"symbol": "BTCUSDT", "lastPrice": "65000"},
            "ETHUSDT": {"symbol": "ETHUSDT", "lastPrice": "3000"},
        }[symbol]
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        result = trade_aggregator.collect_account_risk_payload(
            profile_name="demo",
            market="spot",
            symbol=None,
        )

        self.assertAlmostEqual(result["account_snapshot"]["equity"], 10500.0)
        self.assertAlmostEqual(result["account_snapshot"]["available_balance"], 10500.0)
        self.assertIsNone(result["market_snapshot"]["current_price"])
        self.assertEqual(
            result["positions"],
            [
                {
                    "account_scope": "personal_spot",
                    "market": "spot",
                    "symbol": "BTCUSDT",
                    "side": "long",
                    "margin_type": None,
                    "position_mode": "COMBINED",
                    "quantity": 0.1,
                    "notional": 6500.0,
                    "leverage": 1.0,
                    "created_time": 0,
                    "updated_time": 0,
                },
                {
                    "account_scope": "personal_spot",
                    "market": "spot",
                    "symbol": "ETHUSDT",
                    "side": "long",
                    "margin_type": None,
                    "position_mode": "COMBINED",
                    "quantity": 1.0,
                    "notional": 3000.0,
                    "leverage": 1.0,
                    "created_time": 0,
                    "updated_time": 0,
                },
            ],
        )

    def test_fetch_futures_orders_paginates_until_page_is_exhausted(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        first_page = [{"orderId": index, "symbol": "BTCUSDT"} for index in range(1, 101)]
        second_page = [{"orderId": 101, "symbol": "BTCUSDT"}]

        with mock.patch.object(
            fetcher,
            "_send_contract_request",
            side_effect=[
                first_page,
                second_page,
                [],
            ],
        ) as send_mock:
            payload = fetcher.fetch_futures_orders(
                profile_name="demo",
                start_ms=10,
                end_ms=20,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, first_page + second_page)
        self.assertEqual(
            [(c.kwargs["query"]["page"], c.kwargs["query"]["limit"]) for c in send_mock.call_args_list],
            [(0, 100), (1, 100)],
        )

    def test_fetch_futures_fills_splits_requests_into_seven_day_windows(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        def fake_send_contract_request(*, profile_name: str, endpoint_key: str, query: dict[str, object]) -> list[dict[str, object]]:
            self.assertEqual(endpoint_key, "transaction.get_trade_details")
            self.assertLessEqual(
                int(query["endTime"]) - int(query["startTime"]),
                (7 * aggregator.DAY_MS) - 1,
            )
            return []

        with mock.patch.object(
            fetcher,
            "_send_contract_request",
            side_effect=fake_send_contract_request,
        ) as send_mock:
            payload = fetcher.fetch_futures_fills(
                profile_name="demo",
                start_ms=0,
                end_ms=30 * aggregator.DAY_MS,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [])
        self.assertGreater(send_mock.call_count, 1)

    def test_fetch_spot_fills_splits_large_windows_before_requesting_history(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        queries: list[dict[str, object]] = []

        def fake_send_spot_request(*, profile_name: str, endpoint_key: str, query: dict[str, object], **_: object) -> dict[str, object]:
            self.assertEqual(profile_name, "demo")
            self.assertEqual(endpoint_key, "spot.order.transaction_details")
            queries.append(dict(query))
            return {"items": []}

        with mock.patch.object(
            fetcher,
            "_send_spot_request",
            side_effect=fake_send_spot_request,
        ):
            payload = fetcher.fetch_spot_fills(
                profile_name="demo",
                start_ms=0,
                end_ms=(181 * aggregator.DAY_MS) - 1,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [])
        self.assertGreater(len(queries), 1)
        for query in queries:
            self.assertLessEqual(
                int(query["endTime"]) - int(query["startTime"]),
                (90 * aggregator.DAY_MS) - 1,
            )

    def test_fetch_spot_bills_splits_large_windows_before_requesting_history(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        bodies: list[dict[str, object]] = []

        def fake_send_spot_request(
            *,
            profile_name: str,
            endpoint_key: str,
            query: dict[str, object],
            body: dict[str, object] | None = None,
            **_: object,
        ) -> dict[str, object]:
            self.assertEqual(profile_name, "demo")
            self.assertEqual(endpoint_key, "spot.account.get_bill_records")
            self.assertEqual(query, {})
            self.assertIsNotNone(body)
            bodies.append(dict(body or {}))
            return {"items": []}

        with mock.patch.object(
            fetcher,
            "_send_spot_request",
            side_effect=fake_send_spot_request,
        ):
            payload = fetcher.fetch_spot_bills(
                profile_name="demo",
                start_ms=0,
                end_ms=(181 * aggregator.DAY_MS) - 1,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [])
        self.assertGreater(len(bodies), 1)
        for body in bodies:
            self.assertLessEqual(
                int(body["before"]) - int(body["after"]),
                90 * aggregator.DAY_MS,
            )
        self.assertEqual(
            [body["before"] for body in bodies[:-1]], [body["after"] for body in bodies[1:]],
        )

    def test_fetch_spot_bills_maps_closed_windows_to_gapless_half_open_bounds(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        bodies: list[dict[str, object]] = []
        times = [
            999, 1000, 3_601_000, 3_601_001, 7_201_000, 7_201_001,
            *range(2_000, 2_000 + aggregator.SPOT_BILL_LIMIT // 2),
            *range(4_000_000, 4_000_000 + aggregator.SPOT_BILL_LIMIT // 2),
        ]
        rows = [{"billId": str(index), "cTime": str(time)} for index, time in enumerate(times)]

        def fake_send_spot_request(
            *,
            profile_name: str,
            endpoint_key: str,
            query: dict[str, object],
            body: dict[str, object] | None = None,
            **_: object,
        ) -> dict[str, object]:
            self.assertEqual(profile_name, "demo")
            self.assertEqual(endpoint_key, "spot.account.get_bill_records")
            self.assertEqual(query, {})
            bodies.append(dict(body or {}))
            request = bodies[-1]
            self.assertEqual(set(request), {"after", "before", "limit"})
            matches = [
                row for row in rows
                if int(request["after"]) <= int(row["cTime"]) < int(request["before"])
            ]
            return {"items": matches[: int(request["limit"])]}

        with mock.patch.object(fetcher, "_send_spot_request", side_effect=fake_send_spot_request):
            payload = fetcher.fetch_spot_bills(
                profile_name="demo",
                start_ms=1000,
                end_ms=7_201_000,
                symbol=None,
            )

        self.assertEqual(
            [(body["after"], body["before"]) for body in bodies],
            [
                (1000, 7_201_001),
                (1000, 3_601_001),
                (3_601_001, 7_201_001),
            ],
        )
        self.assertEqual(
            sorted(int(row["cTime"]) for row in payload),
            sorted(time for time in times if 1000 <= time <= 7_201_000),
        )

    def test_fetch_spot_bills_sends_inclusive_epoch_start(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        with mock.patch.object(fetcher, "_send_spot_request", return_value={"items": []}) as send_mock:
            fetcher.fetch_spot_bills(
                profile_name="demo",
                start_ms=0,
                end_ms=1000,
                symbol=None,
            )

        body = send_mock.call_args.kwargs["body"]
        self.assertEqual(body["after"], 0)
        self.assertEqual(body["before"], 1001)


class ProfileCollectionTests(unittest.TestCase):
    def test_profile_30d_history_covers_the_full_range_in_ordered_windows(self) -> None:
        import weex_contract_api as contract

        end_ms = 1_790_000_000_000
        start_ms = end_ms - 30 * aggregator.DAY_MS
        expected = [
            (start, min(start + 7 * aggregator.DAY_MS - 1, end_ms))
            for start in range(start_ms, end_ms + 1, 7 * aggregator.DAY_MS)
        ]

        for fail_last in (False, True):
            with self.subTest(fail_last=fail_last):
                fetcher = aggregator.WeexApiFetcher()
                client = mock.Mock()
                seen = []

                def read(*, endpoint, query, body):
                    if endpoint.key == "transaction.get_order_history":
                        start, end = query["startTime"], query["endTime"]
                        seen.append((start, end, query["page"], query["limit"]))
                        if end - start >= 7 * aggregator.DAY_MS or (fail_last and end == end_ms):
                            return {"ok": False, "status": 400, "error": {
                                "code": "upstream_error", "details": {"http_status": 400, "upstream_code": "-1140"},
                            }}
                    return {"ok": True, "data": []}

                client.read_endpoint.side_effect = read
                collect = aggregator.TradeDataAggregator(fetcher=fetcher)
                with (
                    mock.patch.object(aggregator.time, "time", return_value=end_ms / 1000),
                    mock.patch.object(aggregator, "PROFILE_PERIODS", ("30d",)),
                    mock.patch.object(fetcher, "_build_contract_client", return_value=(contract, client)),
                    mock.patch.object(fetcher, "_build_public_contract_client", return_value=(contract, client)),
                ):
                    if fail_last:
                        with self.assertRaisesRegex(aggregator.AggregationInputError, "-1140"):
                            collect.collect_profile_payload(profile_name="fixture", market="futures", symbol="ETHUSDT")
                    else:
                        payload = collect.collect_profile_payload(profile_name="fixture", market="futures", symbol="ETHUSDT")
                        self.assertEqual(payload["selected_period"], "30d")
                self.assertEqual(seen, [(start, end, 0, 100) for start, end in expected])

    def test_collect_profile_payload_falls_back_until_sample_is_not_minimal(self) -> None:
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=mock.Mock())
        replay_payloads = [
            {
                "period": "30d",
                "market": "futures",
                "closed_trade_count": 5,
                "fills": [{"symbol": "BTCUSDT"}],
            },
            {
                "period": "90d",
                "market": "futures",
                "closed_trade_count": 12,
                "fills": [{"symbol": "ETHUSDT"}],
            },
        ]

        with mock.patch.object(
            trade_aggregator,
            "collect_replay_payload",
            side_effect=replay_payloads,
        ) as collect_mock:
            result = trade_aggregator.collect_profile_payload(
                profile_name="demo",
                market="futures",
            )

        self.assertEqual(collect_mock.call_count, 2)
        self.assertEqual(result["selected_period"], "90d")
        self.assertTrue(result["fallback_applied"])
        self.assertEqual(result["closed_trade_count"], 12)
        self.assertEqual(result["fills"][0]["symbol"], "ETHUSDT")
        self.assertEqual(result["sample_quality"], "limited")

    def test_collect_profile_keeps_fills_from_previous_window_when_expansion_is_rate_limited(self) -> None:
        collector = aggregator.TradeDataAggregator(fetcher=mock.Mock())
        fills = [{"symbol": "BTCUSDT", "order_id": "first"}, {"symbol": "BTCUSDT", "order_id": "last"}]
        orders = [{"symbol": "BTCUSDT", "order_id": "last"}]
        previous = {
            "period": "30d", "market": "futures", "closed_trade_count": 1, "fills": fills, "orders": orders,
            "time_range": {"start_ms": 10, "end_ms": 40}, "partial": False, "degraded_reasons": [], "constraints": [],
        }
        limited = {
            "period": "90d", "market": "futures", "closed_trade_count": 0, "fills": [],
            "orders": [{"symbol": "BTCUSDT", "order_id": "older-only"}],
            "time_range": {"start_ms": 1, "end_ms": 40}, "partial": True,
            "degraded_reasons": ["futures_order_history_rate_limited"],
        }
        with mock.patch.object(collector, "collect_replay_payload", side_effect=[previous, limited]) as collect:
            result = collector.collect_profile_payload(profile_name="fixture", market="futures", symbol="BTCUSDT")

        self.assertEqual([call.kwargs["period"] for call in collect.call_args_list], ["30d", "90d"])
        self.assertEqual(result["selected_period"], "30d")
        self.assertEqual(result["time_range"], {"start_ms": 10, "end_ms": 40})
        self.assertEqual(result["fills"], fills)
        self.assertEqual(result["orders"], orders)
        self.assertEqual(result["closed_trade_count"], 1)
        self.assertFalse(result["fallback_applied"])
        self.assertTrue(result["partial"])
        self.assertIn("futures_order_history_rate_limited", result["degraded_reasons"])
        constraint = next(
            item["message"] for item in result["constraints"]
            if item["code"] == "profile_window_expansion_rate_limited"
        )
        self.assertIn("90d", constraint)
        self.assertIn("30d", constraint)

    def test_collect_profile_payload_uses_closed_trade_count_for_sample_gate_when_reconstruction_is_partial(self) -> None:
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=mock.Mock())
        replay_payloads = [
            {
                "period": "30d",
                "market": "futures",
                "closed_trade_count": 10,
                "reconstructed_closed_trade_count": 0,
                "partial": True,
                "degraded_reasons": ["replay_carry_in_detected"],
                "fills": [{"symbol": "BTCUSDT"}],
            },
            {
                "period": "90d",
                "market": "futures",
                "closed_trade_count": 12,
                "reconstructed_closed_trade_count": 12,
                "fills": [{"symbol": "ETHUSDT"}],
            },
        ]

        with mock.patch.object(
            trade_aggregator,
            "collect_replay_payload",
            side_effect=replay_payloads,
        ) as collect_mock:
            result = trade_aggregator.collect_profile_payload(
                profile_name="demo",
                market="futures",
            )

        self.assertEqual(collect_mock.call_count, 1)
        self.assertEqual(result["selected_period"], "30d")
        self.assertFalse(result["fallback_applied"])
        self.assertEqual(result["closed_trade_count"], 10)
        self.assertEqual(result["raw_closed_trade_count"], 10)
        self.assertEqual(result["reconstructed_closed_trade_count"], 0)
        self.assertEqual(result["sample_quality"], "limited")

    def test_collect_profile_payload_returns_last_window_when_all_candidates_are_minimal(self) -> None:
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=mock.Mock())
        replay_payloads = [
            {"period": "30d", "market": "futures", "closed_trade_count": 2, "fills": []},
            {"period": "90d", "market": "futures", "closed_trade_count": 4, "fills": []},
            {"period": "180d", "market": "futures", "closed_trade_count": 5, "fills": []},
            {"period": "360d", "market": "futures", "closed_trade_count": 6, "fills": [{"symbol": "ETHUSDT"}]},
        ]

        with mock.patch.object(
            trade_aggregator,
            "collect_replay_payload",
            side_effect=replay_payloads,
        ) as collect_mock:
            result = trade_aggregator.collect_profile_payload(
                profile_name="demo",
                market="futures",
            )

        self.assertEqual(collect_mock.call_count, 4)
        self.assertEqual(result["selected_period"], "360d")
        self.assertTrue(result["fallback_applied"])
        self.assertEqual(result["closed_trade_count"], 6)
        self.assertEqual(result["sample_quality"], "minimal")

    def test_collect_profile_payload_keeps_sample_quality_but_leaves_metrics_to_analysis_skill(self) -> None:
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=mock.Mock())
        replay_payloads = [
            {
                "period": "30d",
                "market": "futures",
                "closed_trade_count": 12,
                "orders": [
                    {"order_id": "o1-open", "symbol": "BTCUSDT", "status": "FILLED", "side": "BUY", "position_side": "LONG", "quantity": 0.01, "time": 1710000000000, "update_time": 1710000000000},
                    {"order_id": "o1-close", "symbol": "BTCUSDT", "status": "FILLED", "side": "SELL", "position_side": "LONG", "reduce_only": True, "quantity": 0.01, "time": 1710001800000, "update_time": 1710001800000},
                    {"order_id": "o2-open", "symbol": "BTCUSDT", "status": "FILLED", "side": "BUY", "position_side": "LONG", "quantity": 0.02, "time": 1710086400000, "update_time": 1710086400000},
                    {"order_id": "o2-close", "symbol": "BTCUSDT", "status": "FILLED", "side": "SELL", "position_side": "LONG", "reduce_only": True, "quantity": 0.02, "time": 1710088200000, "update_time": 1710088200000},
                    {"order_id": "o3-open", "symbol": "BTCUSDT", "status": "FILLED", "side": "BUY", "position_side": "LONG", "quantity": 0.03, "time": 1710172800000, "update_time": 1710172800000},
                    {"order_id": "o3-close", "symbol": "BTCUSDT", "status": "FILLED", "side": "SELL", "position_side": "LONG", "reduce_only": True, "quantity": 0.03, "time": 1710176400000, "update_time": 1710176400000},
                ],
                "fills": [
                    {"order_id": "o1-open", "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG", "quantity": 0.01, "price": 65000, "realized_pnl": 0, "fee": 0, "time": 1710000000000},
                    {"order_id": "o1-close", "symbol": "BTCUSDT", "side": "SELL", "position_side": "LONG", "quantity": 0.01, "price": 65200, "realized_pnl": 12, "fee": 0, "time": 1710001800000},
                    {"order_id": "o2-open", "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG", "quantity": 0.02, "price": 65300, "realized_pnl": 0, "fee": 0, "time": 1710086400000},
                    {"order_id": "o2-close", "symbol": "BTCUSDT", "side": "SELL", "position_side": "LONG", "quantity": 0.02, "price": 65100, "realized_pnl": -6, "fee": 0, "time": 1710088200000},
                    {"order_id": "o3-open", "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG", "quantity": 0.03, "price": 65400, "realized_pnl": 0, "fee": 0, "time": 1710172800000},
                    {"order_id": "o3-close", "symbol": "BTCUSDT", "side": "SELL", "position_side": "LONG", "quantity": 0.03, "price": 65700, "realized_pnl": 18, "fee": 0, "time": 1710176400000},
                ],
                "positions": [],
                "balances": [],
                "bills": [],
                "price_series": [],
                "constraints": [],
            }
        ]

        with mock.patch.object(
            trade_aggregator,
            "collect_replay_payload",
            side_effect=replay_payloads,
        ):
            result = trade_aggregator.collect_profile_payload(
                profile_name="demo",
                market="futures",
            )

        self.assertEqual(result["sample_quality"], "limited")
        self.assertEqual(result["selected_period"], "30d")
        self.assertNotIn("metrics", result)

class AggregatorCliTests(unittest.TestCase):
    def test_cmd_collect_replay_pretty_prints_json(self) -> None:
        args = mock.Mock(
            profile="demo",
            market="futures",
            period="7d",
            symbol="BTCUSDT",
            focus=None,
            pretty=True,
        )
        payload = {"analysis_type": "replay", "market": "futures", "closed_trade_count": 1}

        aggregator_instance = mock.Mock()
        aggregator_instance.collect_replay_payload.return_value = payload

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.cmd_collect_replay(args)

        self.assertEqual(exit_code, 0)
        self.assertIn('"analysis_type": "replay"', stream.getvalue())

    def test_cmd_collect_profile_uses_selected_period_payload(self) -> None:
        args = mock.Mock(
            profile="demo",
            market="futures",
            symbol=None,
            pretty=False,
        )
        payload = {"analysis_type": "profile", "selected_period": "90d", "fallback_applied": True}

        aggregator_instance = mock.Mock()
        aggregator_instance.collect_profile_payload.return_value = payload

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.cmd_collect_profile(args)

        self.assertEqual(exit_code, 0)
        self.assertIn('"selected_period": "90d"', stream.getvalue())

    def test_cmd_collect_order_risk_pretty_prints_raw_payload(self) -> None:
        args = mock.Mock(
            profile="demo",
            market="futures",
            order_json='{"symbol":"BTCUSDT","side":"BUY","position_side":"LONG","order_type":"LIMIT","quantity":0.01,"price":65000}',
            pretty=True,
        )
        payload = {"order_preview": {"symbol": "BTCUSDT"}, "market_snapshot": {"current_price": 65000}}

        aggregator_instance = mock.Mock()
        aggregator_instance.collect_order_risk_payload.return_value = payload

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.cmd_collect_order_risk(args)

        self.assertEqual(exit_code, 0)
        self.assertIn('"order_preview"', stream.getvalue())
        self.assertIn('"current_price": 65000', stream.getvalue())

    def test_cmd_collect_account_risk_pretty_prints_raw_payload(self) -> None:
        args = mock.Mock(
            profile="demo",
            market="futures",
            symbol="BTCUSDT",
            pretty=True,
        )
        payload = {"market": "futures", "account_snapshot": {"equity": 1000}}

        aggregator_instance = mock.Mock()
        aggregator_instance.collect_account_risk_payload.return_value = payload

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.cmd_collect_account_risk(args)

        self.assertEqual(exit_code, 0)
        self.assertIn('"account_snapshot"', stream.getvalue())
        self.assertIn('"market": "futures"', stream.getvalue())

    def test_cmd_collect_account_risk_accepts_language_for_environment_prefix(self) -> None:
        args = aggregator.build_parser().parse_args(
            [
                "collect-account-risk",
                "--profile",
                "demo",
                "--market",
                "futures",
                "--trading-mode",
                "demo",
                "--symbol",
                "BTCUSDT",
                "--language",
                "zh",
            ]
        )
        aggregator_instance = mock.Mock()
        aggregator_instance.collect_account_risk_payload.return_value = {"ok": True}

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.cmd_collect_account_risk(args)

        self.assertEqual(exit_code, 0)
        aggregator_instance.collect_account_risk_payload.assert_called_once_with(
            profile_name="demo",
            market="futures",
            trading_mode="demo",
            symbol="BTCUSDT",
            language="zh",
        )

    def test_collect_account_risk_demo_futures_uses_demo_scope_and_degraded_state(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "900",
        }
        fetcher.fetch_futures_positions.return_value = [
            {
                "symbol": "BTCSUSDT",
                "side": "LONG",
                "size": "0.01",
                "openValue": "650",
                "unrealizePnl": "12",
            }
        ]
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {"symbol": "BTCSUSDT", "price": "65000"}
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        with mock.patch.object(aggregator, "resolve_language", return_value="zh"):
            result = trade_aggregator.collect_account_risk_payload(
                profile_name="demo",
                market="futures",
                trading_mode="demo",
                symbol="BTCUSDT",
            )

        self.assertEqual(result["trading_mode"], "demo")
        self.assertEqual(result["environment"]["trading_mode"], "demo")
        self.assertEqual(result["user_environment_prefix"], "当前交易环境：模拟盘")
        self.assertEqual(
            result["environment"]["notice"],
            "This operation targets WEEX futures demo mode.",
        )
        self.assertNotIn("account environment", result["environment"]["notice"])
        self.assertEqual(result["account_snapshot"]["account_scope"], "sim_futures")
        self.assertEqual(result["positions"][0]["account_scope"], "sim_futures")
        self.assertEqual(result["positions"][0]["symbol"], "BTCUSDT")
        self.assertTrue(result["partial"])
        self.assertIn("demo_futures_open_orders_unavailable", result["degraded_reasons"])
        self.assertIn("demo_futures_conditional_orders_unavailable", result["degraded_reasons"])
        fetcher.fetch_futures_balance.assert_called_once_with(profile_name="demo", trading_mode="demo")
        fetcher.fetch_futures_positions.assert_called_once_with(profile_name="demo", trading_mode="demo")
        self.assertEqual(fetcher.fetch_futures_orders.call_args.kwargs["trading_mode"], "demo")
        self.assertEqual(fetcher.fetch_futures_latest_price.call_args.kwargs.get("trading_mode"), "demo")
        fetcher.fetch_futures_open_orders.assert_not_called()
        fetcher.fetch_futures_pending_orders.assert_not_called()

    def test_collect_account_risk_explicit_language_controls_environment_prefix(self) -> None:
        fetcher = mock.Mock()
        fetcher.fetch_futures_balance.return_value = {
            "asset": "USDT",
            "balance": "1000",
            "availableBalance": "900",
        }
        fetcher.fetch_futures_positions.return_value = []
        fetcher.fetch_futures_orders.return_value = []
        fetcher.fetch_futures_latest_price.return_value = {"symbol": "BTCUSDT", "price": "65000"}
        fetcher.fetch_futures_klines.return_value = []
        trade_aggregator = aggregator.TradeDataAggregator(fetcher=fetcher)

        with mock.patch.object(aggregator, "resolve_language", side_effect=lambda value=None: value or "en"):
            result = trade_aggregator.collect_account_risk_payload(
                profile_name="demo",
                market="futures",
                trading_mode="demo",
                symbol="BTCUSDT",
                language="zh",
            )

        self.assertEqual(result["user_environment_prefix"], "当前交易环境：模拟盘")
        self.assertEqual(result["language"], "zh")

    def test_main_returns_structured_json_when_aggregation_fails(self) -> None:
        aggregator_instance = mock.Mock()
        aggregator_instance.collect_account_risk_payload.side_effect = _spot_failure("spot.account.get_account_balance", code="-1000", http_status=200)

        with mock.patch.object(aggregator, "TradeDataAggregator", return_value=aggregator_instance):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = aggregator.main(["collect-account-risk", "--profile", "demo", "--market", "spot"])

        self.assertEqual(exit_code, 1)
        self.assertIn('"ok": false', stream.getvalue().lower())
        self.assertIn("spot.account.get_account_balance", stream.getvalue())


class ApiFetcherTests(unittest.TestCase):
    def test_fetch_futures_orders_uses_contract_order_history_endpoint(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_contract_request", return_value=[]) as send_mock:
            fetcher.fetch_futures_orders(
                profile_name="demo",
                start_ms=10,
                end_ms=20,
                symbol="BTCUSDT",
            )

        send_mock.assert_called_once_with(
            profile_name="demo",
            endpoint_key="transaction.get_order_history",
            query={
                "symbol": "BTCUSDT",
                "startTime": 10,
                "endTime": 20,
                "limit": 100,
                "page": 0,
            },
        )

    def test_repeated_futures_history_uses_bounded_time_windows_without_losing_orders(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        records = [
            {"orderId": index, "symbol": "BTCUSDT", "time": index}
            for index in (12, 17, 18)
        ]
        queries = []

        def fetch(*, query, **_):
            if len(queries) == 7:
                self.fail("order history kept asking for the same page")
            queries.append((query["startTime"], query["endTime"], query["page"]))
            return [
                row for row in reversed(records)
                if query["startTime"] <= row["time"] <= query["endTime"]
            ][:query["limit"]]

        with mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 2), mock.patch.object(
            fetcher, "_send_contract_request", side_effect=fetch,
        ):
            payload = fetcher.fetch_futures_orders(
                profile_name="demo", start_ms=10, end_ms=19, symbol="BTCUSDT",
            )

        self.assertCountEqual(payload, records)
        self.assertEqual(queries[:2], [(10, 19, 0), (10, 19, 1)])
        self.assertIn((10, 14, 0), queries)
        self.assertIn((15, 19, 0), queries)

    def test_futures_history_in_one_millisecond_marks_partial_and_keeps_known_rows(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        page = [{"orderId": index, "symbol": "BTCUSDT", "time": 10} for index in (41, 42)]
        with mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 2), mock.patch.object(
            fetcher, "_send_contract_request", side_effect=[page, page, []],
        ) as send:
            payload = fetcher.fetch_futures_orders(
                profile_name="demo", start_ms=10, end_ms=10, symbol="BTCUSDT",
            )

        self.assertEqual([c.kwargs["query"]["page"] for c in send.call_args_list], [0, 1])
        self.assertEqual(payload["items"], page)
        self.assertTrue(payload["_meta"]["partial"])

    def test_futures_history_request_budget_spans_split_windows(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        page = [{"orderId": 1, "symbol": "BTCUSDT", "time": 10}]
        with mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 1), mock.patch.object(
            aggregator, "FUTURES_ORDER_HISTORY_MAX_REQUESTS", 3,
        ), mock.patch.object(fetcher, "_send_contract_request", return_value=page) as send:
            payload = fetcher.fetch_futures_orders(
                profile_name="demo", start_ms=10, end_ms=20, symbol="BTCUSDT",
            )

        self.assertEqual(send.call_count, 3)
        self.assertEqual(payload["items"], page)
        self.assertTrue(payload["_meta"]["partial"])
        self.assertIn("futures_order_history_request_limit", payload["_meta"]["degraded_reasons"])

    def _futures_history_split_responses(self, failure):
        endpoint = "transaction.get_order_history"
        api = mock.Mock(ENDPOINTS={endpoint: object()})
        client = mock.Mock()
        known = [{"orderId": index, "symbol": "BTCUSDT", "time": index} for index in (17, 18)]
        sibling = {"orderId": 16, "symbol": "BTCUSDT", "time": 16}
        client.read_endpoint.side_effect = [
            {"ok": True, "data": known},
            {"ok": True, "data": known},
            failure,
            {"ok": True, "data": [sibling]},
        ]
        return api, client, known, sibling

    def test_futures_history_keeps_known_orders_after_recoverable_child_error(self) -> None:
        for error, reason in (
            (
                {"code": "upstream_error", "details": {"reason": "TimeoutError"}},
                "futures_order_history_recovery_timeout",
            ),
            (
                {
                    "code": "invalid_arguments",
                    "message": "start_time and end_time must span no more than 7776000000 milliseconds.",
                },
                "futures_order_history_recovery_time_range",
            ),
        ):
            with self.subTest(reason=reason):
                api, client, known, sibling = self._futures_history_split_responses(
                    {"ok": False, "error": error}
                )
                fetcher = aggregator.WeexApiFetcher()
                with (
                    mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 2),
                    mock.patch.object(fetcher, "_build_contract_client", return_value=(api, client)),
                ):
                    result = fetcher.fetch_futures_orders(
                        profile_name="fixture", start_ms=10, end_ms=19, symbol="BTCUSDT",
                    )
                self.assertCountEqual(result["items"], [*known, sibling])
                self.assertTrue(result["_meta"]["partial"])
                self.assertIn(reason, result["_meta"]["degraded_reasons"])

    def test_futures_history_rate_limit_stops_recovery_without_losing_known_orders(self) -> None:
        for status, details in (
            (429, {"http_status": 429}),
            (None, {"http_status": 200, "upstream_code": "429"}),
            (None, {"http_status": 429, "upstream_code": "-1000"}),
        ):
            with self.subTest(status=status, details=details):
                api, client, known, _ = self._futures_history_split_responses(
                    {"ok": False, "status": status, "error": {"code": "upstream_error", "details": details}}
                )
                fetcher = aggregator.WeexApiFetcher()
                with (
                    mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 2),
                    mock.patch.object(fetcher, "_build_contract_client", return_value=(api, client)),
                ):
                    result = fetcher.fetch_futures_orders(
                        profile_name="fixture", start_ms=10, end_ms=19, symbol="BTCUSDT",
                    )
                self.assertEqual(result["items"], known)
                self.assertTrue(result["_meta"]["partial"])
                self.assertIn("futures_order_history_rate_limited", result["_meta"]["degraded_reasons"])
                self.assertEqual(
                    [(query["startTime"], query["endTime"], query["page"]) for query in
                     (call.kwargs["query"] for call in client.read_endpoint.call_args_list)],
                    [(10, 19, 0), (10, 19, 1), (10, 14, 0)],
                )

    def test_futures_history_child_does_not_hide_binding_permission_or_ambiguous_errors(self) -> None:
        for error in (
            {"code": "reconciliation_binding_mismatch"},
            {"code": "permission_denied"},
            {"code": "upstream_error", "details": {"http_status": 403, "upstream_code": "-1056"}},
            {"code": "upstream_error", "details": {"http_status": 429, "upstream_code": "-1056"}},
            {"code": "upstream_error", "details": {"http_status": 200, "upstream_code": "-1000"}},
            {"code": "upstream_error", "details": {"http_status": 400, "upstream_code": "-1140"}},
            {"code": "upstream_error", "details": {"reason": "URLError"}},
            {"code": "invalid_arguments", "message": "Unsupported order history symbol."},
        ):
            with self.subTest(error=error):
                api, client, _, _ = self._futures_history_split_responses(
                    {"ok": False, "error": error}
                )
                fetcher = aggregator.WeexApiFetcher()
                with (
                    mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 2),
                    mock.patch.object(fetcher, "_build_contract_client", return_value=(api, client)),
                ):
                    with self.assertRaises(aggregator.AggregationInputError):
                        fetcher.fetch_futures_orders(
                            profile_name="fixture", start_ms=10, end_ms=19, symbol="BTCUSDT",
                        )
                self.assertEqual(client.read_endpoint.call_count, 3)

    def test_futures_profile_does_not_continue_other_reads_after_history_recovery_rate_limit(self) -> None:
        import weex_contract_api as contract

        fetcher = aggregator.WeexApiFetcher()
        client = mock.Mock()
        looked_up = []
        def read(*, endpoint, query, body):
            looked_up.append(endpoint.key)
            if endpoint.key != "transaction.get_order_history":
                self.assertIn(endpoint.key, ("account.get_account_balance", "account.get_all_positions"))
                return {"ok": True, "data": []}
            if len(looked_up) == 5:
                return {"ok": False, "status": 429, "error": {"code": "upstream_error"}}
            return {"ok": True, "data": [
                {"orderId": 1, "symbol": "BTCUSDT", "time": query["endTime"], "status": "NEW"}
            ]}
        client.read_endpoint.side_effect = read
        collect = aggregator.TradeDataAggregator(fetcher=fetcher)
        with (
            mock.patch.object(aggregator, "FUTURES_ORDER_LIMIT", 1),
            mock.patch.object(fetcher, "_build_contract_client", return_value=(contract, client)),
        ):
            result = collect.collect_profile_payload(profile_name="fixture", market="futures", symbol="BTCUSDT")

        self.assertEqual(len(looked_up), 5)
        self.assertEqual(result["selected_period"], "30d")
        self.assertTrue(result["partial"])
        self.assertIn("futures_order_history_rate_limited", result["degraded_reasons"])
        self.assertIn("futures_order_history_rate_limited", {item["code"] for item in result["constraints"]})
        self.assertEqual([item["order_id"] for item in result["orders"]], ["1"])

    def test_futures_risk_keeps_known_history_without_more_reads_after_recovery_rate_limit(self) -> None:
        for kind in ("order", "account"):
            with self.subTest(kind=kind):
                fetcher = mock.Mock()
                fetcher.fetch_futures_balance.return_value = []
                fetcher.fetch_futures_positions.return_value = []
                fetcher.fetch_futures_orders.return_value = {
                    "items": [{"orderId": 1, "symbol": "BTCUSDT", "time": 1000, "status": "NEW"}],
                    "_meta": {"partial": True, "degraded_reasons": ["futures_order_history_rate_limited"]},
                }
                fetcher.fetch_futures_open_orders.side_effect = AssertionError("unexpected read after rate limit")
                collector = aggregator.TradeDataAggregator(fetcher=fetcher)
                if kind == "order":
                    result = collector.collect_order_risk_payload(
                        profile_name="fixture", market="futures", raw_order={"symbol": "BTCUSDT"},
                    )
                else:
                    result = collector.collect_account_risk_payload(
                        profile_name="fixture", market="futures", symbol="BTCUSDT",
                    )

                self.assertTrue(result["partial"])
                self.assertIn("futures_order_history_rate_limited", result["degraded_reasons"])
                self.assertIn("futures_order_history_rate_limited", {item["code"] for item in result["constraints"]})
                self.assertEqual([item["order_id"] for item in result["recent_orders"]], ["1"])
                fetcher.fetch_futures_open_orders.assert_not_called()
                fetcher.fetch_futures_pending_orders.assert_not_called()
                fetcher.fetch_futures_latest_price.assert_not_called()

    def test_fetch_historical_pending_orders_splits_has_more_windows_without_undocumented_page(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        queries: list[dict[str, object]] = []

        def fake_send(*, profile_name: str, endpoint_key: str, query: dict[str, object], **_: object) -> dict[str, object]:
            self.assertEqual(profile_name, "demo")
            self.assertEqual(endpoint_key, "transaction.get_historical_pending_orders")
            self.assertNotIn("page", query)
            self.assertEqual(query["limit"], 1000)
            queries.append(dict(query))
            span = int(query["endTime"]) - int(query["startTime"])
            return {
                "orders": [
                    {
                        "algoId": f"{query['startTime']}-{query['endTime']}",
                        "createTime": query["startTime"],
                        "symbol": "BTCUSDT",
                    }
                ],
                "hasMore": span > aggregator.MIN_SPLIT_WINDOW_MS,
            }

        with mock.patch.object(fetcher, "_send_contract_request", side_effect=fake_send):
            payload = fetcher.fetch_futures_historical_pending_orders(
                profile_name="demo",
                start_ms=0,
                end_ms=2 * aggregator.MIN_SPLIT_WINDOW_MS,
                symbol="BTCUSDT",
            )

        self.assertIsInstance(payload, list)
        self.assertGreater(len(queries), 1)
        self.assertTrue(all("page" not in query for query in queries))

    def test_fetch_historical_pending_orders_marks_partial_when_minimum_window_is_truncated(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        row = {"algoId": "stalled", "createTime": 0, "symbol": "BTCUSDT"}
        with mock.patch.object(
            fetcher,
            "_send_contract_request",
            side_effect=[{"orders": [row], "hasMore": True}, {"orders": [], "hasMore": False}],
        ) as send_mock:
            payload = fetcher.fetch_futures_historical_pending_orders(
                profile_name="demo",
                start_ms=0,
                end_ms=aggregator.MIN_SPLIT_WINDOW_MS,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload["items"], [row])
        self.assertTrue(payload["_meta"]["partial"])
        self.assertIn(
            "futures_historical_pending_orders_window_truncated",
            payload["_meta"]["degraded_reasons"],
        )
        self.assertEqual(send_mock.call_count, 1)

    def test_fetch_futures_balance_uses_sim_endpoint_for_demo_mode(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_contract_request", return_value={"asset": "USDT"}) as send_mock:
            payload = fetcher.fetch_futures_balance(profile_name="demo", trading_mode="demo")

        self.assertEqual(payload, {"asset": "USDT"})
        send_mock.assert_called_once_with(
            profile_name="demo",
            endpoint_key="sim.account.get_account_balance",
            query={},
            trading_mode="demo",
        )

    def test_fetch_futures_orders_uses_sim_history_for_demo_mode(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        client = (object(), mock.Mock(base_url="https://stg-api-contract.weex.tech"))

        with mock.patch.object(fetcher, "_build_contract_client", return_value=client), mock.patch.object(
            fetcher, "_send_contract_request", return_value=[]
        ) as send_mock:
            fetcher.fetch_futures_orders(
                profile_name="demo",
                trading_mode="demo",
                start_ms=10,
                end_ms=20,
                symbol="BTCSUSDT",
            )

        send_mock.assert_called_once_with(
            profile_name="demo",
            endpoint_key="sim.transaction.get_order_history",
            query={
                "symbol": "BTCSUSDT",
                "startTime": 10,
                "endTime": 20,
                "limit": 1000,
                "page": 0,
            },
            trading_mode="demo",
            contract_client=client,
        )

    def test_fetch_futures_orders_omits_normal_symbol_for_demo_and_filters_locally(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        client = (object(), mock.Mock(base_url="https://stg-api-contract.weex.tech"))
        upstream_rows = [
            {"orderId": 1, "symbol": "BTCUSDT"},
            {"orderId": 2, "symbol": "ETHUSDT"},
        ]

        with mock.patch.object(fetcher, "_build_contract_client", return_value=client), mock.patch.object(
            fetcher,
            "_send_contract_request",
            return_value=upstream_rows,
        ) as send_mock:
            payload = fetcher.fetch_futures_orders(
                profile_name="demo",
                trading_mode="demo",
                start_ms=10,
                end_ms=20,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [{"orderId": 1, "symbol": "BTCUSDT"}])
        send_mock.assert_called_once_with(
            profile_name="demo",
            endpoint_key="sim.transaction.get_order_history",
            query={
                "startTime": 10,
                "endTime": 20,
                "limit": 1000,
                "page": 0,
            },
            trading_mode="demo",
            contract_client=client,
        )

    def test_official_futures_demo_uses_native_symbol_and_full_100_row_pages(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        client = (object(), mock.Mock(base_url="https://api-sim.weex.com"))
        records = [{"orderId": i + 1, "symbol": "ENSUSDT"} for i in range(101)]
        with mock.patch.object(fetcher, "_build_contract_client", return_value=client), mock.patch.object(
            fetcher, "_send_contract_request", side_effect=[records[:100], records[100:]]
        ) as send:
            result = fetcher.fetch_futures_orders(
                profile_name="demo", trading_mode="demo", start_ms=10, end_ms=20, symbol="ENSUSDT"
            )
        self.assertEqual(result, records)
        self.assertEqual(
            [item.kwargs["query"] for item in send.call_args_list],
            [
                {"startTime": 10, "endTime": 20, "limit": 100, "page": 0, "symbol": "ENSUSDT"},
                {"startTime": 10, "endTime": 20, "limit": 100, "page": 1, "symbol": "ENSUSDT"},
            ],
        )
        self.assertTrue(all(item.kwargs["contract_client"] == client for item in send.call_args_list))

    def test_fetch_spot_balance_uses_spot_account_balance_endpoint(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_spot_request", return_value={"balances": []}) as send_mock:
            payload = fetcher.fetch_spot_balance(profile_name="demo")

        self.assertEqual(payload, {"balances": []})
        send_mock.assert_called_once_with(
            profile_name="demo",
            endpoint_key="spot.account.get_account_balance",
            query={},
        )

    def test_public_spot_client_uses_selected_profile_base_url_without_credentials(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        spot_api = mock.Mock()
        spot_api.DEFAULT_BASE_URL = "https://api-spot.weex.com"
        spot_api.DEFAULT_LOCALE = "en-US"
        spot_api.DEFAULT_TIMEOUT = 15
        profile = mock.Mock()
        profile.profile_id = "profile-staging"
        profile.name = "staging-profile"
        profile.contract_base_url = ""
        profile.spot_base_url = "https://stg-spotpro-openapi.weex.tech"
        spot_api.resolve_runtime_profile.return_value = profile
        public_client = object()
        spot_api.WeexSpotClient.return_value = public_client

        with (
            mock.patch.object(fetcher, "_spot_module", return_value=spot_api),
            mock.patch.dict(
                os.environ,
                {"WEEX_SPOT_API_BASE": "", "WEEX_API_BASE": ""},
            ),
        ):
            resolved_module, resolved_client = fetcher._build_public_spot_client(
                "staging-profile"
            )

        self.assertIs(resolved_module, spot_api)
        self.assertIs(resolved_client, public_client)
        spot_api.resolve_runtime_profile.assert_called_once_with(
            requested_profile="staging-profile",
            allow_invalid_default=False,
        )
        spot_api.WeexSpotClient.assert_called_once_with(
            base_url="https://stg-spotpro-openapi.weex.tech",
            timeout=15.0,
            locale="en-US",
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            profile_name=None,
            mcp_read_settings=mock.ANY,
        )

    def test_fetch_spot_latest_price_uses_selected_profile_ticker_endpoint(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_spot_request", return_value={"symbol": "BTCUSDT", "lastPrice": "65000"}) as send_mock:
            payload = fetcher.fetch_spot_latest_price(
                profile_name="staging-profile",
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, {"symbol": "BTCUSDT", "lastPrice": "65000"})
        send_mock.assert_called_once_with(
            profile_name="staging-profile",
            endpoint_key="spot.market.get_ticker_info",
            query={"symbol": "BTCUSDT"},
            public=True,
        )

    def test_fetch_spot_klines_uses_selected_profile_market_endpoint(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_spot_request", return_value=[]) as send_mock:
            payload = fetcher.fetch_spot_klines(
                profile_name="staging-profile",
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [])
        send_mock.assert_called_once_with(
            profile_name="staging-profile",
            endpoint_key="spot.market.get_k_line_data",
            query={"symbol": "BTCUSDT", "interval": "1h"},
            public=True,
        )

    def test_fetch_futures_latest_price_uses_contract_symbol_price_endpoint(self) -> None:
        fetcher = aggregator.WeexApiFetcher()

        with mock.patch.object(fetcher, "_send_contract_request", return_value={"symbol": "BTCUSDT", "price": "65000"}) as send_mock:
            payload = fetcher.fetch_futures_latest_price(symbol="BTCUSDT")

        self.assertEqual(payload, {"symbol": "BTCUSDT", "price": "65000"})
        send_mock.assert_called_once_with(
            profile_name="",
            endpoint_key="market.get_symbol_price",
            query={"symbol": "BTCUSDT", "priceType": "MARK"},
            public=True,
        )

    def test_fetch_spot_orders_pages_with_the_downstream_limit(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        start = 1710000000000
        end = start + aggregator.HOUR_MS
        first = [
            {
                "symbol": "BTCUSDT", "orderId": i,
                "clientOrderId": f"spot-{i}", "time": start + i,
            }
            for i in range(1, 201)
        ]
        last = dict(first[-1], orderId=201, clientOrderId="spot-201")
        queries = []

        def send(*, profile_name, endpoint_key, query):
            self.assertEqual(profile_name, "stg")
            self.assertEqual(endpoint_key, "spot.order.history_orders")
            queries.append(query)
            if query["limit"] > 200:
                raise aggregator.AggregationInputError("Spot order history: -1140")
            return {"orders": first if query["page"] == 1 else [last]}

        with mock.patch.object(fetcher, "_send_spot_request", side_effect=send):
            orders = fetcher.fetch_spot_orders(
                profile_name="stg", symbol="BTCUSDT", start_ms=start, end_ms=end
            )

        self.assertEqual(orders, [*first, last])
        self.assertEqual(
            queries,
            [
                dict(symbol="BTCUSDT", startTime=start, endTime=end, limit=200, page=1),
                dict(symbol="BTCUSDT", startTime=start, endTime=end, limit=200, page=2),
            ],
        )

    def test_fetch_spot_orders_retries_with_conservative_limit_after_stg_unknown_error(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        row = {
            "symbol": "BTCUSDT",
            "orderId": 41,
            "clientOrderId": "spot-1",
            "time": 1710000000000,
        }

        with mock.patch.object(
            fetcher,
            "_send_spot_request",
            side_effect=[
                _spot_failure("spot.order.history_orders", code="-1000", http_status=200),
                {"items": [row]},
            ],
        ) as send_mock:
            payload = fetcher.fetch_spot_orders(
                profile_name="demo",
                start_ms=10,
                end_ms=20,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [row])
        self.assertEqual(send_mock.call_count, 2)
        self.assertEqual(send_mock.call_args_list[0].kwargs["query"]["limit"], 200)
        self.assertEqual(send_mock.call_args_list[1].kwargs["query"]["limit"], 100)

    def test_repeated_spot_history_page_keeps_rows_and_marks_incomplete(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        page = [{"orderId": index, "symbol": "BTCUSDT"} for index in range(1, 201)]
        with mock.patch.object(fetcher, "_send_spot_request", side_effect=[page, page, []]) as send:
            payload = fetcher.fetch_spot_orders(
                profile_name="demo", start_ms=10, end_ms=20, symbol="BTCUSDT",
            )

        self.assertIsInstance(payload, dict)
        self.assertEqual(payload["items"], page)
        self.assertTrue(payload["_meta"]["partial"])
        self.assertIn("spot_order_history_pagination_not_advanced", payload["_meta"]["degraded_reasons"])
        self.assertEqual([c.kwargs["query"]["page"] for c in send.call_args_list], [1, 2])

    def test_fetch_spot_history_does_not_retry_rate_limit_or_local_error(self) -> None:
        for status, error_code in (
            (429, "upstream_error"), (403, "upstream_error"), (404, "upstream_error"),
            (405, "upstream_error"), (None, "mcp_contract_mismatch"),
        ):
            with self.subTest(status=status, error_code=error_code):
                fetcher = aggregator.WeexApiFetcher()
                error = _spot_failure(
                    "spot.order.history_orders", code="-1000", http_status=status, error_code=error_code,
                )
                with mock.patch.object(fetcher, "_send_spot_request", side_effect=error) as send:
                    with self.assertRaises(aggregator.AggregationInputError):
                        fetcher.fetch_spot_orders(
                            profile_name="demo", start_ms=10, end_ms=20, symbol="BTCUSDT",
                        )
                send.assert_called_once()

    def test_fetch_spot_orders_splits_large_windows_before_requesting_history(self) -> None:
        fetcher = aggregator.WeexApiFetcher()
        queries: list[dict[str, object]] = []

        def fake_send_spot_request(*, profile_name: str, endpoint_key: str, query: dict[str, object], **_: object) -> dict[str, object]:
            self.assertEqual(profile_name, "demo")
            self.assertEqual(endpoint_key, "spot.order.history_orders")
            queries.append(dict(query))
            return {"items": []}

        with mock.patch.object(fetcher, "_send_spot_request", side_effect=fake_send_spot_request):
            payload = fetcher.fetch_spot_orders(
                profile_name="demo",
                start_ms=0,
                end_ms=(181 * aggregator.DAY_MS) - 1,
                symbol="BTCUSDT",
            )

        self.assertEqual(payload, [])
        self.assertGreater(len(queries), 1)
        for query in queries:
            self.assertLessEqual(
                int(query["endTime"]) - int(query["startTime"]),
                (90 * aggregator.DAY_MS) - 1,
            )


if __name__ == "__main__":
    unittest.main()
