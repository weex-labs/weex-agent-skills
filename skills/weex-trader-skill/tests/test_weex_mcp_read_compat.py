#!/usr/bin/env python3
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
MAPPING_PATH = ROOT / "references" / "mcp-capability-mapping.json"
MODULE_PATH = SCRIPTS / "weex_mcp_read_compat.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def load_compat_module():
    if not MODULE_PATH.exists():
        return None
    spec = importlib.util.spec_from_file_location("weex_mcp_read_compat", MODULE_PATH)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_mapping() -> dict[str, object]:
    return json.loads(MAPPING_PATH.read_text(encoding="utf-8"))


def mapping_entry(mapping: dict[str, object], legacy_key: str) -> dict[str, object]:
    matches = [
        entry
        for entry in mapping["capabilities"]
        if entry["legacy_key"] == legacy_key
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one mapping for {legacy_key}, got {len(matches)}")
    return matches[0]


def endpoint_from_mapping(entry: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(
        key=entry["legacy_key"],
        method=entry["method"],
        path=entry["path"],
        permission=entry["auth"],
        request_transport=entry["request_transport"],
    )


def gateway_wrapper(
    payload: object,
    *,
    transport_meta: dict[str, object] | None = None,
) -> dict[str, object]:
    ok = payload.get("ok") if isinstance(payload, dict) else None
    return {
        "structured_content": copy.deepcopy(payload),
        "is_error": isinstance(ok, bool) and not ok,
        "transport_meta": copy.deepcopy(transport_meta),
    }


def request_wrapper(description: object) -> dict[str, object]:
    return gateway_wrapper(
        {"ok": True, "result": {"request": copy.deepcopy(description)}}
    )


class FakeGateway:
    def __init__(
        self,
        payload: dict[str, object] | None = None,
        *,
        transport_meta: dict[str, object] | None = None,
        **kwargs: object,
    ):
        self.init_kwargs = kwargs
        self.payload = payload or {
            "ok": True,
            "data": {
                "raw": [],
                "transport": {"http_status": 200},
            },
        }
        self.transport_meta = transport_meta
        self.calls: list[tuple[str, dict[str, object]]] = []

    def call_typed_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        self.calls.append((name, copy.deepcopy(arguments)))
        return gateway_wrapper(self.payload, transport_meta=self.transport_meta)


class McpReadCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compat = load_compat_module()
        self.assertIsNotNone(
            self.compat,
            "weex_mcp_read_compat.py is missing; expected T5 RED.",
        )
        self.mapping = load_mapping()

    def settings(self, *, profile_id: str | None = "profile-a"):
        return self.compat.LocalMcpReadSettings(
            profile_id=profile_id,
            spot_base_url="https://api-spot.weex.com",
            futures_base_url="https://api-contract.weex.com",
            timeout_seconds=15.0,
            locale="zh-CN",
        )

    def facade(self, gateway: FakeGateway, *, profile_id: str | None = "profile-a"):
        return self.compat.McpReadFacade(
            settings=self.settings(profile_id=profile_id),
            gateway_factory=lambda **kwargs: gateway,
            mapping_loader=lambda: copy.deepcopy(self.mapping),
        )

    def test_funding_balances_use_only_the_bound_private_coin_query(self) -> None:
        balances = [{"asset": "USDT", "balance": "1.23000000", "available": "1.23",
                     "frozen": "0", "locked": "0"}]
        gateway = FakeGateway({"ok": True, "data": {"balances": balances}})
        facade = self.facade(gateway)
        self.assertEqual(facade.funding_balances(coin="USDT")["data"]["balances"], balances)
        self.assertEqual(facade.funding_balances()["data"]["balances"], balances)
        self.assertEqual(gateway.calls, [
            ("account_get_funding_balances", {"coin": "USDT"}),
            ("account_get_funding_balances", {}),
        ])
        with self.assertRaises(self.compat.McpReadCompatibilityError):
            self.facade(gateway, profile_id=None).funding_balances()

    def test_mapping_read_inventory_and_spot_aliases_are_frozen(self) -> None:
        read_entries = [
            entry
            for entry in self.mapping["capabilities"]
            if entry["target"]["variant"] == "read"
        ]
        counts = {
            product: sum(entry["product"] == product for entry in read_entries)
            for product in ("contract", "spot")
        }
        self.assertEqual(counts, {"contract": 31, "spot": 20})

        aliases = {
            "spot.account.get_bill_records": {
                "after": "after",
                "before": "before",
            },
            "spot.account.get_fund_bill_records": {
                "pageIndex": "page",
                "pageSize": "limit",
            },
            "spot.tax.get_spot_account_record": {"coin": "asset"},
        }
        for legacy_key, expected in aliases.items():
            with self.subTest(legacy_key=legacy_key):
                entry = mapping_entry(self.mapping, legacy_key)
                actual = {
                    field: entry["field_decisions"][field]["target"]
                    for field in expected
                }
                self.assertEqual(actual, expected)

        scalar_policy = self.mapping["shared_policies"]["request_fields"]
        self.assertEqual(
            scalar_policy["scalar_encoding"],
            "finite_json_number_to_canonical_string_v1",
        )

    def test_legacy_spot_csv_symbols_are_mapped_to_the_same_array_as_json(self) -> None:
        for key in (
            "spot.config.get_product_info",
            "spot.market.get_all_ticker_info",
            "spot.market.get_book_ticker",
            "spot.market.get_ticker_info",
        ):
            with self.subTest(key=key):
                entry = mapping_entry(self.mapping, key)
                gateway = FakeGateway()
                facade = self.facade(gateway, profile_id=None)
                for symbols in (" BTCUSDT , ETHUSDT ", ["BTCUSDT", "ETHUSDT"], ' ["BTCUSDT", "ETHUSDT"] '):
                    facade.execute(
                        product="spot", endpoint=endpoint_from_mapping(entry),
                        query={"symbols": symbols}, body={},
                    )
                self.assertEqual(gateway.calls[0], gateway.calls[1])
                self.assertEqual(gateway.calls[0], gateway.calls[2])
                self.assertEqual(gateway.calls[0][1]["symbols"], ["BTCUSDT", "ETHUSDT"])
                for invalid in ("[", "[]", '[7]', '["", "ETHUSDT"]'):
                    with self.subTest(invalid=invalid):
                        with self.assertRaises(self.compat.McpReadCompatibilityError) as raised:
                            facade.execute(
                                product="spot", endpoint=endpoint_from_mapping(entry),
                                query={"symbols": invalid}, body={},
                            )
                        self.assertEqual(raised.exception.code, "invalid_arguments")
                self.assertEqual(len(gateway.calls), 3)

    def test_all_51_read_operations_match_catalog_and_frozen_golden(self) -> None:
        import weex_contract_api as contract
        import weex_spot_api as spot

        read_entries = sorted(
            (
                entry
                for entry in self.mapping["capabilities"]
                if entry["product"] in {"contract", "spot"}
                and entry["target"]["variant"] == "read"
            ),
            key=lambda entry: (entry["product"], entry["legacy_key"]),
        )
        matrix = [
            {
                "legacy_key": entry["legacy_key"],
                "product": entry["product"],
                "method": entry["method"],
                "path": entry["path"],
                "request_transport": entry["request_transport"],
                "catalog_request_fields": entry["catalog_request_fields"],
                "field_targets": {
                    key: value["target"]
                    for key, value in entry["field_decisions"].items()
                },
                "tool": entry["target"]["tool"],
                "fixed_arguments": entry["target"]["fixed_arguments"],
                "legacy_container": entry["response"]["legacy_container"],
            }
            for entry in read_entries
        ]
        digest = hashlib.sha256(
            json.dumps(
                matrix,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(
            digest,
            "ded98daca7d0000ec0397cd04c1cdb897339b727de1aad2a54d4c739eadfa99b",
        )
        self.assertEqual(
            self.mapping["compatibility_gates"]["t5_read"],
            {
                "status": "golden_verified",
                "contract_operations": 31,
                "spot_operations": 20,
                "operation_matrix_sha256": digest,
                "test": "tests/test_weex_mcp_read_compat.py",
                "direct_rest_fallback": False,
            },
        )

        mapped = {
            "contract": {
                entry["legacy_key"]
                for entry in read_entries
                if entry["product"] == "contract"
            },
            "spot": {
                entry["legacy_key"]
                for entry in read_entries
                if entry["product"] == "spot"
            },
        }
        self.assertEqual(
            mapped["contract"],
            {
                key
                for key, endpoint in contract.ENDPOINTS.items()
                if not endpoint.mutating
            },
        )
        self.assertEqual(
            mapped["spot"],
            {
                key
                for key, endpoint in spot.ENDPOINTS.items()
                if not spot.is_mutating(endpoint)
            },
        )

        facade = self.facade(FakeGateway())
        self.assertEqual(
            set(facade._operations),
            {
                (entry["product"], entry["legacy_key"])
                for entry in read_entries
            },
        )

    def test_direct_settings_construction_revalidates_routes_and_runtime_values(self) -> None:
        with self.assertRaises(self.compat.McpReadCompatibilityError):
            self.compat.LocalMcpReadSettings(
                profile_id="profile-a",
                spot_base_url="https://attacker.example.com",
                futures_base_url="https://api-contract.weex.com",
                timeout_seconds=15.0,
                locale="en-US",
            )
        for timeout in (True, 0, math.inf):
            with self.subTest(timeout=timeout):
                with self.assertRaises(self.compat.McpReadCompatibilityError):
                    self.compat.LocalMcpReadSettings(
                        profile_id=None,
                        spot_base_url="https://api-spot.weex.com",
                        futures_base_url="https://api-contract.weex.com",
                        timeout_seconds=timeout,
                        locale="en-US",
                    )

    def test_describe_maps_typed_arguments_without_building_gateway(self) -> None:
        entry = mapping_entry(self.mapping, "spot.market.get_ticker_info")
        calls = []
        facade = self.compat.McpReadFacade(
            settings=self.settings(profile_id=None),
            gateway_factory=lambda **_kwargs: self.fail(
                "request description must not construct a gateway"
            ),
            request_describer=lambda **kwargs: calls.append(kwargs)
            or request_wrapper({
                "method": "GET",
                "url": "https://api-spot.weex.com/api/v3/market/ticker/price?symbol=BTCUSDT",
                "headers": {},
                "query": {"symbol": "BTCUSDT"},
                "body": {},
            }),
            mapping_loader=lambda: copy.deepcopy(self.mapping),
        )

        description = facade.describe(
            product="spot",
            endpoint=endpoint_from_mapping(entry),
            query={"symbol": "BTCUSDT"},
            body={},
        )

        self.assertEqual(description["method"], "GET")
        self.assertEqual(calls[0]["name"], "market_get_symbol_price")
        self.assertEqual(
            calls[0]["arguments"],
            {"market": "spot", "symbol": "BTCUSDT"},
        )
        self.assertFalse(calls[0]["trade_enabled"])

    def test_describe_rejects_method_path_and_origin_drift(self) -> None:
        entry = mapping_entry(self.mapping, "spot.market.get_ticker_info")
        endpoint = endpoint_from_mapping(entry)
        valid = {
            "method": "GET",
            "url": "https://api-spot.weex.com/api/v3/market/ticker/price?symbol=BTCUSDT",
            "headers": {},
            "query": {"symbol": "BTCUSDT"},
            "body": {},
        }
        mutations = (
            {**valid, "method": "POST"},
            {**valid, "url": "https://api-spot.weex.com/api/v3/time"},
            {**valid, "url": "https://evil.example/api/v3/market/ticker/price"},
        )
        for description in mutations:
            with self.subTest(description=description):
                facade = self.compat.McpReadFacade(
                    settings=self.settings(profile_id=None),
                    request_describer=lambda **_kwargs: request_wrapper(description),
                    mapping_loader=lambda: copy.deepcopy(self.mapping),
                )
                with self.assertRaises(self.compat.McpReadCompatibilityError) as exc_info:
                    facade.describe(
                        product="spot",
                        endpoint=endpoint,
                        query={"symbol": "BTCUSDT"},
                        body={},
                    )
                self.assertEqual(exc_info.exception.code, "request_description_mismatch")

    def test_resolver_keeps_origin_timeout_locale_precedence_and_profile_id(self) -> None:
        profile = SimpleNamespace(
            profile_id="stable-id",
            contract_base_url="https://profile-contract.weex.tech",
            spot_base_url="https://profile-spot.weex.tech",
        )
        resolved = self.compat.resolve_local_mcp_read_settings(
            profile=profile,
            explicit_futures_base_url="https://explicit-contract.weex.tech/",
            explicit_spot_base_url=None,
            explicit_timeout=7.5,
            environ={
                "WEEX_CONTRACT_API_BASE": "https://env-contract.weex.tech",
                "WEEX_SPOT_API_BASE": "https://env-spot.weex.tech",
                "WEEX_API_TIMEOUT": "99",
                "WEEX_LOCALE": "zh-CN",
            },
        )

        self.assertEqual(resolved.profile_id, "stable-id")
        self.assertEqual(
            resolved.futures_base_url,
            "https://explicit-contract.weex.tech",
        )
        self.assertEqual(resolved.spot_base_url, "https://profile-spot.weex.tech")
        self.assertEqual(resolved.timeout_seconds, 7.5)
        self.assertEqual(resolved.locale, "zh-CN")

        public = self.compat.resolve_local_mcp_read_settings(
            profile=None,
            environ={"WEEX_API_BASE": "https://generic.weex.tech"},
        )
        self.assertIsNone(public.profile_id)
        self.assertEqual(public.futures_base_url, "https://generic.weex.tech")
        self.assertEqual(public.spot_base_url, "https://generic.weex.tech")
        self.assertEqual(public.timeout_seconds, 15.0)
        self.assertEqual(public.locale, "en-US")

        contract_only = self.compat.resolve_local_mcp_read_settings(
            profile=None,
            active_product="contract",
            environ={
                "WEEX_CONTRACT_API_BASE": "https://contract.weex.tech",
                "WEEX_SPOT_API_BASE": "https://attacker.example.com",
            },
        )
        self.assertEqual(
            contract_only.futures_base_url,
            "https://contract.weex.tech",
        )
        self.assertEqual(contract_only.spot_base_url, "https://api-spot.weex.com")

    def test_read_maps_aliases_and_canonical_scalars_before_one_typed_call(self) -> None:
        entry = mapping_entry(self.mapping, "spot.account.get_bill_records")
        gateway = FakeGateway(
            payload={
                "ok": True,
                "data": {
                    "bills": [{"billId": "b-1"}],
                    "http_status": 200,
                },
            },
            transport_meta={"version": 1, "request_id": "read", "attempt_count": 1, "http_status": 206},
        )
        response = self.facade(gateway).execute(
            product="spot",
            endpoint=endpoint_from_mapping(entry),
            query={},
            body={
                "coinId": 7,
                "bizType": "TRADE",
                "after": 1000,
                "before": 2000,
                "limit": 50,
            },
        )

        self.assertEqual(
            gateway.calls,
            [
                (
                    "account_get_bills",
                    {
                        "market": "spot",
                        "trading_mode": "live",
                        "bill_type": "account",
                        "coin_id": "7",
                        "biz_type": "TRADE",
                        "after": "1000",
                        "before": "2000",
                        "limit": "50",
                    },
                )
            ],
        )
        self.assertEqual(
            response,
            {"ok": True, "status": 206, "data": [{"billId": "b-1"}]},
        )

    def test_invalid_gateway_wrapper_fails_closed(self) -> None:
        entry = mapping_entry(self.mapping, "account.get_account_balance")
        gateway = FakeGateway()
        gateway.call_typed_tool = lambda *_args, **_kwargs: {
            "structured_content": {"ok": True, "data": {"raw": []}},
            "transport_meta": None,
        }

        response = self.facade(gateway).execute(
            product="contract",
            endpoint=endpoint_from_mapping(entry),
            query={},
            body={},
        )

        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "compat_response_invalid")

    def test_mapping_requires_recognized_read_auth_before_selecting_gateway(self) -> None:
        for auth in (None, "TRADE", []):
            with self.subTest(auth=auth):
                mapping = copy.deepcopy(self.mapping)
                entry = mapping_entry(mapping, "market.get_symbol_price")
                if auth is None:
                    entry.pop("auth")
                else:
                    entry["auth"] = auth
                with self.assertRaises(self.compat.McpReadCompatibilityError) as info:
                    self.compat.McpReadFacade(
                        settings=self.settings(),
                        gateway_factory=lambda **kwargs: self.fail("invalid map used a gateway"),
                        mapping_loader=lambda: mapping,
                    )
                self.assertEqual(info.exception.code, "mapping_invalid")

    def test_public_market_reads_keep_routes_without_binding_saved_profile(self) -> None:
        for product, key in (
            ("spot", "spot.market.get_ticker_info"),
            ("contract", "market.get_symbol_price"),
        ):
            with self.subTest(product=product):
                gateways = []
                profile = SimpleNamespace(
                    profile_id="saved-profile",
                    spot_base_url="https://profile-spot.weex.tech",
                    contract_base_url="https://profile-contract.weex.tech",
                )
                settings = self.compat.resolve_local_mcp_read_settings(profile=profile, environ={})

                def gateway_factory(**kwargs):
                    gateway = FakeGateway(**kwargs)
                    gateways.append(gateway)
                    if kwargs["profile_id"] is not None:
                        raise self.compat.McpGatewayError("binding_key_required", "Vault locked.")
                    gateway.payload = {"ok": True, "data": {
                        "symbol": "BTCUSDT", "price": "11", "time": 1700000000001,
                    }}
                    return gateway

                facade = self.compat.McpReadFacade(settings=settings, gateway_factory=gateway_factory)
                public_endpoint = endpoint_from_mapping(mapping_entry(self.mapping, key))
                private_endpoint = endpoint_from_mapping(mapping_entry(
                    self.mapping, "account.get_account_balance"
                ))
                public = facade.execute(product=product, endpoint=public_endpoint,
                                        query={"symbol": "BTCUSDT"}, body={})
                private = facade.execute(product="contract", endpoint=private_endpoint, query={}, body={})
                self.assertTrue(public["ok"], public)
                self.assertEqual(private["error"]["code"], "binding_key_required")
                self.assertEqual([g.init_kwargs["profile_id"] for g in gateways], [None, "saved-profile"])
                self.assertEqual(gateways[0].init_kwargs["effective_spot_base_url"], profile.spot_base_url)
                self.assertEqual(gateways[0].init_kwargs["effective_futures_base_url"], profile.contract_base_url)
                self.assertEqual(len(gateways[0].calls), 1)
                self.assertEqual(gateways[1].calls, [])

    def test_multi_symbol_is_identity_and_does_not_fan_out(self) -> None:
        entry = mapping_entry(self.mapping, "spot.market.get_book_ticker")
        gateway = FakeGateway(
            payload={
                "ok": True,
                "data": {
                    "book_tickers": [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}],
                    "transport": {"http_status": 200},
                },
            }
        )
        response = self.facade(gateway, profile_id=None).execute(
            product="spot",
            endpoint=endpoint_from_mapping(entry),
            query={"symbols": ["BTCUSDT", "ETHUSDT"]},
            body={},
        )

        self.assertEqual(
            gateway.calls,
            [
                (
                    "market_get_book_ticker",
                    {
                        "market": "spot",
                        "symbols": ["BTCUSDT", "ETHUSDT"],
                    },
                )
            ],
        )
        self.assertEqual(response, {
            "ok": True, "status": None,
            "data": [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}],
        })

    def test_typed_market_success_uses_shape_and_never_requires_raw(self) -> None:
        entry = mapping_entry(self.mapping, "market.get_symbol_price")
        gateway = FakeGateway(payload={
            "ok": True, "data": {"symbol": "BTCUSDT", "price": "11", "time": 1700000000001, "http_status": 200},
        })
        response = self.facade(gateway).execute(
            product="contract",
            endpoint=endpoint_from_mapping(entry),
            query={"symbol": "BTCUSDT"},
            body={},
        )
        self.assertEqual(response, {
            "ok": True, "status": None,
            "data": {"symbol": "BTCUSDT", "price": "11", "time": 1700000000001},
        })

        gateway.payload = {"ok": True, "data": {"raw": {"price": "11"}}}
        invalid = self.facade(gateway).execute(
            product="contract",
            endpoint=endpoint_from_mapping(entry),
            query={"symbol": "BTCUSDT"},
            body={},
        )
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["status"], None)
        self.assertEqual(invalid["error"]["code"], "compat_response_invalid")

    def test_error_uses_typed_error_and_wrapper_transport_metadata(self) -> None:
        entry = mapping_entry(self.mapping, "spot.order.history_orders")
        gateway = FakeGateway(
            payload={
                "ok": False,
                "error": {
                    "code": "upstream_error",
                    "message": "WEEX account API returned an error.",
                    "details": {
                        "http_status": 429,
                        "upstream_code": "-1059",
                        "upstream_payload": {"code": "-1059", "msg": "too many requests"},
                    },
                },
            },
            transport_meta={"http_status": 429},
        )
        response = self.facade(gateway).execute(
            product="spot",
            endpoint=endpoint_from_mapping(entry),
            query={"symbol": "BTCUSDT"},
            body={},
        )
        self.assertEqual(response["status"], 429)
        self.assertEqual(response["error"]["code"], "upstream_error")
        self.assertEqual(response["error"]["details"]["upstream_code"], "-1059")
        self.assertNotIn("upstream_payload", response["error"]["details"])

        gateway.transport_meta = None
        gateway.payload = {
            "ok": False,
            "error": {"code": "invalid_arguments", "message": "limit is invalid"},
        }
        typed = self.facade(gateway).execute(
            product="spot",
            endpoint=endpoint_from_mapping(entry),
            query={"symbol": "BTCUSDT"},
            body={},
        )
        self.assertEqual(typed["status"], None)
        self.assertEqual(typed["error"]["code"], "invalid_arguments")

    def test_trade_unknown_fields_and_mapping_drift_fail_before_gateway_call(self) -> None:
        gateway = FakeGateway()
        facade = self.facade(gateway)
        write_entry = mapping_entry(self.mapping, "spot.order.place_order")
        with self.assertRaises(self.compat.McpReadCompatibilityError):
            facade.execute(
                product="spot",
                endpoint=endpoint_from_mapping(write_entry),
                query={},
                body={"symbol": "BTCUSDT"},
            )

        read_entry = mapping_entry(self.mapping, "market.get_server_time")
        with self.assertRaises(self.compat.McpReadCompatibilityError):
            facade.execute(
                product="contract",
                endpoint=endpoint_from_mapping(read_entry),
                query={"undocumented": "value"},
                body={},
            )

        drifted = endpoint_from_mapping(read_entry)
        drifted.path = "/capi/v3/market/other"
        with self.assertRaises(self.compat.McpReadCompatibilityError):
            facade.execute(
                product="contract",
                endpoint=drifted,
                query={},
                body={},
            )
        self.assertEqual(gateway.calls, [])

    def test_non_finite_numbers_are_rejected_before_gateway_call(self) -> None:
        entry = mapping_entry(self.mapping, "market.get_depth_data")
        gateway = FakeGateway()
        for value in (True, math.nan, math.inf):
            with self.subTest(value=value):
                with self.assertRaises(self.compat.McpReadCompatibilityError):
                    self.facade(gateway, profile_id=None).execute(
                        product="contract",
                        endpoint=endpoint_from_mapping(entry),
                        query={"symbol": "BTCUSDT", "limit": value},
                        body={},
                    )
        self.assertEqual(gateway.calls, [])


class AccountTypedProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compat = load_compat_module()
        self.mapping = load_mapping()

    def project(self, key: str, data: dict[str, object]):
        self.assertTrue(hasattr(self.compat, "_project_typed_account_data"), "typed Account projection is missing")
        return self.compat._project_typed_account_data(mapping_entry(self.mapping, key), data)

    def test_spot_balance_keeps_only_approved_account_fields(self) -> None:
        data = {
            "market": "spot", "trading_mode": "live", "source": "weex_private_rest",
            "accountType": "SPOT", "balances": [{"asset": "USDT", "free": "1", "locked": "0"}],
            "canTrade": False, "canDeposit": True, "canWithdraw": False,
            "makerCommission": 0, "takerCommission": 8,
            "commissionRates": {"maker": "0.0", "taker": "0.0008"},
            "symbolCommissions": {"BTCUSDT": {"makerCommission": "0.0001"}},
            "permissions": ["SPOT"], "uid": 9_007_199_254_740_993, "updateTime": 1_751_234_567_890,
            "brokered": True, "unknown": "omit", "raw": {"canTrade": True}, "http_status": 200,
        }
        self.assertEqual(self.project("spot.account.get_account_balance", data), {
            "accountType": "SPOT", "balances": [{"asset": "USDT", "free": "1", "locked": "0"}],
            "canTrade": False, "canDeposit": True, "canWithdraw": False,
            "makerCommission": 0, "takerCommission": 8,
            "commissionRates": {"maker": "0.0", "taker": "0.0008"},
            "symbolCommissions": {"BTCUSDT": {"makerCommission": "0.0001"}},
            "permissions": ["SPOT"], "uid": 9_007_199_254_740_993, "updateTime": 1_751_234_567_890,
        })

    def test_account_legacy_lists_use_only_the_selected_typed_container(self) -> None:
        fixtures = (
            ("account.get_account_balance", "balances", {"asset": "USDT", "availableBalance": "0"}),
            ("sim.account.get_account_balance", "balances", {"asset": "USDT", "balance": "2"}),
            ("account.get_all_positions", "positions", {"size": "0.1", "symbol": "BTCUSDT"}),
            ("account.get_single_position", "positions", {"size": "0", "symbol": "BTCUSDT"}),
            ("sim.account.get_all_positions", "positions", {"size": "0.1", "symbol": "BTCUSDT"}),
            ("account.get_symbol_config", "symbol_configs", {"symbol": "BTCUSDT", "marginType": "crossed"}),
            ("spot.account.transfer_records", "transfer_records", {"tradeTime": "1", "fromSymbol": "BTCUSDT"}),
            ("transaction.get_trade_details", "trades", {"orderId": "1", "commissionAsset": "USDT"}),
            ("spot.order.transaction_details", "trades", {"orderId": "2", "isBuyer": False}),
            ("transaction.get_current_order_status", "orders", {"orderId": "1", "status": "NEW"}),
            ("sim.transaction.get_order_history", "orders", {"orderId": "2", "status": "FILLED"}),
            ("spot.order.history_orders", "orders", {"orderId": "4", "cummulativeQuoteQty": "12"}),
            ("transaction.get_current_pending_orders", "conditional_orders", {"algoId": "1", "algoStatus": "NEW"}),
            ("spot.account.get_bill_records", "bills", {"billId": "1", "cTime": "12"}),
            ("spot.tax.get_spot_account_record", "bills", {"billId": "2", "cTime": "12"}),
        )
        for endpoint, container, row in fixtures:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.project(endpoint, {
                    container: [row], "raw": [{"unknown": "omit"}], "source": "weex_private_rest",
                }), [row])
                self.assertEqual(self.project(endpoint, {container: []}), [])
                self.assertIsNone(self.project(endpoint, {container: ["not an object"]}))

    def test_account_objects_and_order_variants_keep_the_legacy_shape(self) -> None:
        rate = {"symbol": "BTCUSDT", "makerCommissionRate": "0"}
        self.assertEqual(self.project("account.get_commission_rate", {
            "commission_rate": {**rate, "unknown": "omit"},
        }), rate)
        config = {"canTrade": True, "canDeposit": False, "canWithdraw": True, "dualSidePosition": False, "updateTime": 1}
        self.assertEqual(self.project("account.get_account_config", {
            "config": {**config, "unknown": "omit"}, "market": "futures",
        }), config)
        for endpoint in ("spot.order.order_details", "transaction.get_single_order_info"):
            with self.subTest(endpoint=endpoint):
                order = {"orderId": "1", "status": "NEW"}
                self.assertEqual(self.project(endpoint, {"orders": order, "status": "single"}), order)
                self.assertIsNone(self.project(endpoint, {"orders": [order], "status": "single"}))
        self.assertIsNone(self.project("account.get_account_balance", {"raw": []}))
        self.assertIsNone(self.project("transaction.get_current_order_status", {"orders": [], "status": "single"}))

    def test_futures_commission_keeps_documented_api_rate_fields(self) -> None:
        rates = {
            "symbol": "BTCUSDT",
            "makerCommissionRate": "0.001",
            "takerCommissionRate": "0.002",
            "apiMakerCommissionRate": "0.003",
            "apiTakerCommissionRate": "0",
        }
        self.assertEqual(self.project("account.get_commission_rate", {
            "commission_rate": {**rates, "apiMakerFeeRate": "0.9", "unknown": "omit"},
        }), rates)

    def test_futures_commission_projects_upstream_api_fee_rates_under_documented_names(self) -> None:
        manual_rates = {"symbol": "BTCUSDT", "makerCommissionRate": "0.0001", "takerCommissionRate": "0.0001"}
        for upstream, expected in (
            (
                {"apiMakerFeeRate": 0.0001, "apiTakerFeeRate": 0.0001},
                {"apiMakerCommissionRate": "0.0001", "apiTakerCommissionRate": "0.0001"},
            ),
            ({"apiMakerFeeRate": "0", "apiTakerFeeRate": 0}, {"apiMakerCommissionRate": "0", "apiTakerCommissionRate": "0"}),
            ({"apiMakerFeeRate": None, "apiTakerFeeRate": "0.0002"}, {"apiTakerCommissionRate": "0.0002"}),
        ):
            with self.subTest(upstream=upstream):
                self.assertEqual(self.project("account.get_commission_rate", {
                    "commission_rate": {**manual_rates, **upstream},
                }), {**manual_rates, **expected})

    def test_paged_account_variants_keep_only_their_confirmed_envelope(self) -> None:
        orders = [{"algoId": "1", "algoStatus": "FINISHED"}]
        self.assertEqual(self.project("transaction.get_historical_pending_orders", {
            "status": "history", "conditional_orders": orders, "has_more": False, "source": "weex_private_rest",
        }), {"orders": orders, "hasMore": False})
        self.assertIsNone(self.project("transaction.get_historical_pending_orders", {
            "conditional_orders": orders, "has_more": 0,
        }))

        items = [{"billId": "1", "asset": "USDT", "income": "1"}]
        income = {"items": items, "hasNextPage": True, "nextKey": {"nextKeyId": 2, "nextKeyTime": 100}}
        self.assertEqual(self.project("account.get_contract_bills", {
            "market": "futures", "bill_type": "income", "bills": {
                **income, "page": 2, "nextKey": {**income["nextKey"], "unknown": "omit"},
            },
        }), income)
        page = {"items": [], "hasNextPage": False, "page": None, "pageSize": None, "pages": None, "total": 0}
        self.assertEqual(self.project("spot.account.get_fund_bill_records", {
            "market": "spot", "bill_type": "funding", "bills": {**page, "nextKey": {"nextKeyId": 2}},
        }), page)
        self.assertIsNone(self.project("account.get_contract_bills", {"bills": items}))
        self.assertIsNone(self.project("spot.account.get_bill_records", {"bills": page}))


if __name__ == "__main__":
    unittest.main()
