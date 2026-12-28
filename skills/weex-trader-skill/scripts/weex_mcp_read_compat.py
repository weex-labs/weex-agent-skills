#!/usr/bin/env python3
"""Legacy Contract/Spot read facade backed by verified Local MCP tools."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from weex_mcp_gateway import (
    DEFAULT_FUTURES_BASE_URL,
    DEFAULT_SPOT_BASE_URL,
    LocalMcpGateway,
    McpGatewayError,
    describe_local_mcp_request,
)
from weex_url_policy import (
    BaseUrlPolicyError,
    FUTURES_DEMO_API_ORIGINS,
    resolve_futures_demo_base_url,
    validate_futures_demo_base_url,
    validate_weex_base_url,
)


MAPPING_PATH = Path(__file__).resolve().parent.parent / "references" / "mcp-capability-mapping.json"
EXPECTED_MAPPING_VERSION = "trader-mcp-capability-v2"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_LOCALE = "en-US"
_PRODUCTS = frozenset({"contract", "spot"})
_LEGACY_CONTAINERS = frozenset({"array", "object", "conditional_object_or_array"})
_OFFICIAL_FUTURES_DEMO_PATHS = {
    "sim.account.get_account_balance": "/capi/v3/account/balance",
    "sim.account.get_all_positions": "/capi/v3/account/position/allPosition",
    "sim.transaction.get_order_history": "/capi/v3/order/history",
    "sim.transaction.place_order": "/capi/v3/order",
}


class McpReadCompatibilityError(RuntimeError):
    """Stable failure raised before a typed read tool can be called."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LocalMcpReadSettings:
    profile_id: str | None
    spot_base_url: str
    futures_base_url: str
    timeout_seconds: float
    locale: str

    def __post_init__(self) -> None:
        if self.profile_id is not None and (
            not isinstance(self.profile_id, str) or not self.profile_id
        ):
            raise McpReadCompatibilityError(
                "profile_invalid",
                "The selected saved profile does not expose a stable profile ID.",
            )
        try:
            spot_base_url = validate_weex_base_url(
                self.spot_base_url,
                label="spot base URL",
            )
            futures_base_url = validate_weex_base_url(
                self.futures_base_url,
                label="contract base URL",
            )
        except BaseUrlPolicyError as exc:
            raise McpReadCompatibilityError(
                "origin_invalid",
                "The Local MCP read origin does not satisfy the Trader URL policy.",
            ) from exc
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise McpReadCompatibilityError(
                "timeout_invalid",
                "The Local MCP read timeout must be a positive finite number.",
            )
        if not isinstance(self.locale, str) or not self.locale:
            raise McpReadCompatibilityError(
                "locale_invalid",
                "The Local MCP read locale must be a non-empty string.",
            )
        object.__setattr__(self, "spot_base_url", spot_base_url)
        object.__setattr__(self, "futures_base_url", futures_base_url)
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))


def resolve_local_mcp_read_settings(
    *,
    profile: Any | None,
    explicit_spot_base_url: str | None = None,
    explicit_futures_base_url: str | None = None,
    explicit_timeout: float | None = None,
    active_product: str | None = None,
    trading_mode: str = "live",
    signed_demo: bool = True,
    environ: Mapping[str, str] | None = None,
) -> LocalMcpReadSettings:
    """Resolve the legacy CLI/profile/environment/default precedence once."""

    source = os.environ if environ is None else environ
    if active_product not in {None, "contract", "spot"}:
        raise McpReadCompatibilityError(
            "unsupported_product",
            "The requested legacy read product is not supported.",
        )
    profile_id: str | None = None
    profile_spot = ""
    profile_futures = ""
    if profile is not None:
        profile_id = getattr(profile, "profile_id", None)
        if not isinstance(profile_id, str) or not profile_id:
            raise McpReadCompatibilityError(
                "profile_invalid",
                "The selected saved profile does not expose a stable profile ID.",
            )
        profile_spot = str(getattr(profile, "spot_base_url", "") or "")
        profile_futures = str(getattr(profile, "contract_base_url", "") or "")

    spot_value = DEFAULT_SPOT_BASE_URL if active_product == "contract" else (
        (explicit_spot_base_url or "")
        or profile_spot
        or source.get("WEEX_SPOT_API_BASE", "")
        or source.get("WEEX_API_BASE", "")
        or DEFAULT_SPOT_BASE_URL
    )
    futures_value = DEFAULT_FUTURES_BASE_URL if active_product == "spot" else (
        (explicit_futures_base_url or "")
        or profile_futures
        or source.get("WEEX_CONTRACT_API_BASE", "")
        or source.get("WEEX_API_BASE", "")
        or DEFAULT_FUTURES_BASE_URL
    )
    try:
        if trading_mode == "demo" and active_product != "spot":
            saved_demo = resolve_futures_demo_base_url(profile, signed=signed_demo, environ=source)
            futures_value = (
                validate_futures_demo_base_url(explicit_futures_base_url)
                if explicit_futures_base_url else saved_demo
            )
            if profile is not None and futures_value != saved_demo:
                raise SystemExit("demo_profile_origin_mismatch: Use the futures demo origin configured for the saved profile.")
        spot_base_url = validate_weex_base_url(spot_value, label="spot base URL")
        futures_base_url = validate_weex_base_url(futures_value, label="contract base URL")
    except BaseUrlPolicyError as exc:
        if exc.reason_key == "demo_profile_origin_required":
            raise McpReadCompatibilityError(exc.reason_key, str(exc)) from exc
        raise SystemExit(str(exc)) from exc

    timeout_value: Any = (
        explicit_timeout
        if explicit_timeout is not None
        else source.get("WEEX_API_TIMEOUT", DEFAULT_TIMEOUT_SECONDS)
    )
    try:
        timeout_seconds = float(timeout_value)
    except (TypeError, ValueError) as exc:
        raise SystemExit("WEEX API timeout must be a positive finite number.") from exc
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise SystemExit("WEEX API timeout must be a positive finite number.")

    locale = source.get("WEEX_LOCALE") or DEFAULT_LOCALE
    if not isinstance(locale, str) or not locale:
        locale = DEFAULT_LOCALE
    return LocalMcpReadSettings(
        profile_id=profile_id,
        spot_base_url=spot_base_url,
        futures_base_url=futures_base_url,
        timeout_seconds=timeout_seconds,
        locale=locale,
    )


def _load_default_mapping() -> dict[str, Any]:
    try:
        value = json.loads(MAPPING_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise McpReadCompatibilityError(
            "mapping_invalid",
            "The Trader MCP capability mapping is unavailable or invalid.",
        ) from exc
    if not isinstance(value, dict):
        raise McpReadCompatibilityError(
            "mapping_invalid",
            "The Trader MCP capability mapping is unavailable or invalid.",
        )
    return value


class McpReadFacade:
    """Map allowlisted legacy read endpoints to typed Local MCP tools."""

    def __init__(
        self,
        *,
        settings: LocalMcpReadSettings,
        gateway_factory: Callable[..., Any] = LocalMcpGateway,
        request_describer: Callable[..., dict[str, Any]] = describe_local_mcp_request,
        mapping_loader: Callable[[], dict[str, Any]] = _load_default_mapping,
    ) -> None:
        self.settings = settings
        self._gateway_factory = gateway_factory
        self._request_describer = request_describer
        self._gateways: dict[str | None, Any] = {}
        try:
            mapping = mapping_loader()
        except McpReadCompatibilityError:
            raise
        except Exception as exc:
            raise McpReadCompatibilityError(
                "mapping_invalid",
                "The Trader MCP capability mapping is unavailable or invalid.",
            ) from exc
        self._operations = _build_read_operations(mapping)

    def _get_gateway(self, *, profile_id: str | None) -> Any:
        if profile_id not in self._gateways:
            self._gateways[profile_id] = self._gateway_factory(
                profile_id=profile_id,
                effective_spot_base_url=self.settings.spot_base_url,
                effective_futures_base_url=self.settings.futures_base_url,
                trade_enabled=False,
                timeout_seconds=self.settings.timeout_seconds,
                request_locale=self.settings.locale,
            )
        return self._gateways[profile_id]

    def execute(
        self,
        *,
        product: str,
        endpoint: Any,
        query: Mapping[str, Any],
        body: Mapping[str, Any],
        reconciliation_binding: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        if product not in _PRODUCTS:
            raise McpReadCompatibilityError(
                "unsupported_product",
                "The requested legacy read product is not supported.",
            )
        if not isinstance(query, Mapping) or not isinstance(body, Mapping):
            raise McpReadCompatibilityError(
                "invalid_arguments",
                "Legacy read query and body values must be objects.",
            )
        legacy_key = getattr(endpoint, "key", None)
        operation = self._operations.get((product, legacy_key))
        if operation is None:
            raise McpReadCompatibilityError(
                "unsupported_read_endpoint",
                "The requested endpoint is not an allowlisted MCP read operation.",
            )
        _validate_endpoint_contract(endpoint, operation)
        arguments = _map_arguments(operation, query=dict(query), body=dict(body))
        if product == "contract" and effective_futures_path(
            legacy_key, operation["path"], self.settings.futures_base_url,
        ) != operation["path"]:
            self.describe(product=product, endpoint=endpoint, query=query, body=body)
        profile_id = None if operation["auth"] == "NONE" else self.settings.profile_id
        try:
            wrapped = self._get_gateway(profile_id=profile_id).call_typed_tool(
                str(operation["target"]["tool"]),
                arguments,
                **({"reconciliation_binding": reconciliation_binding} if reconciliation_binding is not None else {}),
            )
        except McpGatewayError as exc:
            return {
                "ok": False,
                "status": None,
                "error": {"code": exc.code, "message": exc.message},
            }
        unwrapped = _unwrap_gateway_result(wrapped)
        if unwrapped is None:
            return _compat_error("The WEEX MCP read result wrapper is invalid.")
        payload, transport_meta = unwrapped
        return _serialize_legacy_response(
            operation,
            payload,
            transport_meta=transport_meta,
            single_symbol=arguments.get("symbol") is not None,
        )

    def funding_balances(self, *, coin: str | None = None) -> dict[str, Any]:
        if self.settings.profile_id is None:
            raise McpReadCompatibilityError("profile_required", "A saved profile is required for Funding balances.")
        arguments = {"coin": coin} if coin is not None else {}
        try:
            wrapped = self._get_gateway(profile_id=self.settings.profile_id).call_typed_tool(
                "account_get_funding_balances", arguments,
            )
        except McpGatewayError as exc:
            return {"ok": False, "status": None, "error": {"code": exc.code, "message": exc.message}}
        unwrapped = _unwrap_gateway_result(wrapped)
        if unwrapped is None:
            return _compat_error("The WEEX MCP Funding result wrapper is invalid.")
        payload, transport_meta = unwrapped
        field = "data" if payload["ok"] else "error"
        if not isinstance(payload.get(field), dict):
            return _compat_error("The WEEX MCP Funding result is invalid.")
        return {"ok": payload["ok"], "status": _http_status(transport_meta), field: payload[field]}

    def describe(
        self,
        *,
        product: str,
        endpoint: Any,
        query: Mapping[str, Any],
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        if product not in _PRODUCTS:
            raise McpReadCompatibilityError(
                "unsupported_product",
                "The requested legacy read product is not supported.",
            )
        if not isinstance(query, Mapping) or not isinstance(body, Mapping):
            raise McpReadCompatibilityError(
                "invalid_arguments",
                "Legacy read query and body values must be objects.",
            )
        legacy_key = getattr(endpoint, "key", None)
        operation = self._operations.get((product, legacy_key))
        if operation is None:
            raise McpReadCompatibilityError(
                "unsupported_read_endpoint",
                "The requested endpoint is not an allowlisted MCP read operation.",
            )
        _validate_endpoint_contract(endpoint, operation)
        arguments = _map_arguments(operation, query=dict(query), body=dict(body))
        try:
            wrapped = self._request_describer(
                name=str(operation["target"]["tool"]),
                arguments=arguments,
                effective_spot_base_url=self.settings.spot_base_url,
                effective_futures_base_url=self.settings.futures_base_url,
                trade_enabled=False,
                timeout_seconds=self.settings.timeout_seconds,
                request_locale=self.settings.locale,
            )
        except McpGatewayError as exc:
            raise McpReadCompatibilityError(exc.code, exc.message) from exc
        description = _unwrap_request_description(wrapped)
        if _request_description_contract_error(
            operation,
            description,
            spot_base_url=self.settings.spot_base_url,
            futures_base_url=self.settings.futures_base_url,
        ):
            raise McpReadCompatibilityError(
                "request_description_mismatch",
                "The MCP request description does not match the verified legacy mapping.",
            )
        return description


def _unwrap_gateway_result(
    value: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    if not isinstance(value, dict) or set(value) != {
        "structured_content",
        "is_error",
        "transport_meta",
    }:
        return None
    payload = value.get("structured_content")
    is_error = value.get("is_error")
    transport_meta = value.get("transport_meta")
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("ok"), bool)
        or not isinstance(is_error, bool)
        or is_error is payload["ok"]
        or (transport_meta is not None and not isinstance(transport_meta, dict))
    ):
        return None
    return dict(payload), dict(transport_meta) if transport_meta is not None else None


def _unwrap_request_description(value: Any) -> dict[str, Any] | None:
    unwrapped = _unwrap_gateway_result(value)
    if unwrapped is None:
        return None
    payload, transport_meta = unwrapped
    result = payload.get("result")
    request = result.get("request") if isinstance(result, dict) else None
    if (
        payload.get("ok") is not True
        or transport_meta is not None
        or not isinstance(request, dict)
    ):
        return None
    return dict(request)


def effective_futures_path(key: str, legacy_path: str, origin: str) -> str:
    if origin.rstrip("/") in FUTURES_DEMO_API_ORIGINS:
        return _OFFICIAL_FUTURES_DEMO_PATHS.get(key, legacy_path)
    return legacy_path


def _request_description_contract_error(
    operation: Mapping[str, Any],
    description: Any,
    *,
    spot_base_url: str,
    futures_base_url: str,
) -> str | None:
    if not isinstance(description, dict):
        return "shape"
    url = description.get("url")
    if (
        description.get("method") != operation.get("method")
        or not isinstance(url, str)
        or not isinstance(description.get("headers"), dict)
        or not isinstance(description.get("query"), dict)
        or not isinstance(description.get("body"), dict)
    ):
        return "shape"
    parsed = urlsplit(url)
    expected_origin = (
        spot_base_url.rstrip("/")
        if operation.get("product") == "spot"
        else futures_base_url.rstrip("/")
    )
    if (
        f"{parsed.scheme}://{parsed.netloc}" != expected_origin
        or parsed.path != (
            effective_futures_path(operation["legacy_key"], operation["path"], futures_base_url)
            if operation.get("product") == "contract" else operation.get("path")
        )
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return "route"
    return None


def _build_read_operations(mapping: Any) -> dict[tuple[str, str], dict[str, Any]]:
    if (
        not isinstance(mapping, dict)
        or mapping.get("mapping_version") != EXPECTED_MAPPING_VERSION
        or not isinstance(mapping.get("capabilities"), list)
    ):
        raise McpReadCompatibilityError(
            "mapping_invalid",
            "The Trader MCP capability mapping version is not supported.",
        )
    request_policy = mapping.get("shared_policies", {}).get("request_fields", {})
    if request_policy.get("scalar_encoding") != "finite_json_number_to_canonical_string_v1":
        raise McpReadCompatibilityError(
            "mapping_invalid",
            "The Trader MCP scalar encoding policy is not supported.",
        )

    operations: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in mapping["capabilities"]:
        if not isinstance(raw, dict):
            raise McpReadCompatibilityError("mapping_invalid", "The Trader MCP mapping contains an invalid entry.")
        target = raw.get("target")
        if not isinstance(target, dict) or target.get("variant") != "read":
            continue
        product = raw.get("product")
        if product not in _PRODUCTS:
            continue
        legacy_key = raw.get("legacy_key")
        key = (product, legacy_key)
        if (
            not isinstance(legacy_key, str)
            or not legacy_key
            or key in operations
        ):
            raise McpReadCompatibilityError("mapping_invalid", "The Trader MCP read mapping is not unique.")
        fields = raw.get("catalog_request_fields")
        decisions = raw.get("field_decisions")
        response = raw.get("response")
        if (
            raw.get("request_transport") not in {"query", "body"}
            or raw.get("auth") not in ("NONE", "USER_DATA")
            or not isinstance(fields, list)
            or not all(isinstance(field, str) and field for field in fields)
            or not isinstance(decisions, dict)
            or set(decisions) != set(fields)
            or not isinstance(target.get("tool"), str)
            or not isinstance(target.get("fixed_arguments"), dict)
            or not isinstance(response, dict)
            or response.get("legacy_container") not in _LEGACY_CONTAINERS
        ):
            raise McpReadCompatibilityError("mapping_invalid", "The Trader MCP read mapping is incomplete.")
        for decision in decisions.values():
            if (
                not isinstance(decision, dict)
                or decision.get("decision") != "map"
                or not isinstance(decision.get("target"), str)
                or not decision["target"]
            ):
                raise McpReadCompatibilityError("mapping_invalid", "The Trader MCP read field mapping is invalid.")
        operations[key] = raw
    return operations


def _validate_endpoint_contract(endpoint: Any, operation: dict[str, Any]) -> None:
    expected = {
        "key": operation.get("legacy_key"),
        "method": operation.get("method"),
        "path": operation.get("path"),
        "request_transport": operation.get("request_transport"),
    }
    actual = {
        "key": getattr(endpoint, "key", None),
        "method": getattr(endpoint, "method", None),
        "path": getattr(endpoint, "path", None),
        "request_transport": getattr(endpoint, "request_transport", None),
    }
    if actual != expected:
        raise McpReadCompatibilityError(
            "mapping_contract_mismatch",
            "The legacy endpoint catalog does not match the verified MCP mapping.",
        )


def _map_arguments(
    operation: dict[str, Any],
    *,
    query: dict[str, Any],
    body: dict[str, Any],
) -> dict[str, Any]:
    transport = operation["request_transport"]
    if transport == "query" and body:
        raise McpReadCompatibilityError(
            "request_transport_mismatch",
            "The legacy read endpoint accepts query fields only.",
        )
    if transport == "body" and query:
        raise McpReadCompatibilityError(
            "request_transport_mismatch",
            "The legacy read endpoint accepts body fields only.",
        )
    supplied = query if transport == "query" else body
    allowed = set(operation["catalog_request_fields"])
    unknown = sorted(set(supplied) - allowed)
    if unknown:
        raise McpReadCompatibilityError(
            "unsupported_fields",
            "The legacy read request contains fields not present in the verified mapping.",
        )
    arguments = dict(operation["target"]["fixed_arguments"])
    decisions = operation["field_decisions"]
    for source, value in supplied.items():
        target = decisions[source]["target"]
        if target in arguments:
            raise McpReadCompatibilityError(
                "mapping_invalid",
                "The Trader MCP field mapping conflicts with fixed arguments.",
            )
        if operation["product"] == "spot" and source == target == "symbols" and isinstance(value, str):
            value = value.strip()
            if value.startswith("["):
                try:
                    symbols = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise McpReadCompatibilityError("invalid_arguments", "symbols must contain a valid JSON array.") from exc
                if not isinstance(symbols, list) or not symbols or any(
                    not isinstance(symbol, str) or not symbol.strip() for symbol in symbols
                ):
                    raise McpReadCompatibilityError("invalid_arguments", "symbols must contain nonempty symbol strings.")
                value = [symbol.strip() for symbol in symbols]
            else:
                value = [symbol.strip() for symbol in value.split(",")]
        arguments[target] = _encode_legacy_value(value)
    return arguments


def _encode_legacy_value(value: Any) -> Any:
    if isinstance(value, bool):
        raise McpReadCompatibilityError(
            "invalid_arguments",
            "Boolean values are not valid legacy read scalars.",
        )
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise McpReadCompatibilityError(
                "invalid_arguments",
                "Non-finite values are not valid legacy read scalars.",
            )
        return json.dumps(value, allow_nan=False, separators=(",", ":"))
    if isinstance(value, list):
        return [_encode_legacy_collection_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _encode_legacy_collection_value(item) for key, item in value.items()}
    return value


def _encode_legacy_collection_value(value: Any) -> Any:
    if isinstance(value, bool) or (isinstance(value, float) and not math.isfinite(value)):
        raise McpReadCompatibilityError(
            "invalid_arguments",
            "The legacy read request contains an invalid structured value.",
        )
    return value


def _serialize_legacy_response(
    operation: dict[str, Any],
    payload: Any,
    *,
    transport_meta: dict[str, Any] | None,
    single_symbol: bool = False,
) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return _compat_error("The WEEX MCP read result envelope is invalid.")
    if payload["ok"]:
        data = payload.get("data")
        if not isinstance(data, dict):
            return _compat_error("The WEEX MCP read result is missing typed data.")
        tool = operation["target"]["tool"]
        container = operation["response"]["legacy_container"]
        if tool.startswith("account_"):
            projected = _project_typed_account_data(operation, data)
        else:
            projected = _project_typed_market_data(
                tool, data, single_symbol=single_symbol and container == "conditional_object_or_array",
            )
        if not _matches_container(projected, container):
            return _compat_error("The WEEX MCP read result does not match the legacy container.")
        return {
            "ok": True,
            "status": _http_status(transport_meta),
            "data": projected,
        }

    error = payload.get("error")
    if not isinstance(error, dict):
        return _compat_error("The WEEX MCP read error envelope is invalid.")
    typed_error = dict(error)
    if isinstance(error.get("details"), dict):
        typed_error["details"] = {
            key: value for key, value in error["details"].items() if key != "upstream_payload"
        }
    return {"ok": False, "status": _http_status(transport_meta), "error": typed_error}


_MARKET_LIST_FIELDS = {
    "market_get_klines": "klines",
    "market_get_advanced_klines": "klines",
    "market_get_recent_trades": "trades",
    "market_get_funding_rate": "funding_rates",
    "market_get_catalog": "items",
    "market_get_ticker_24h": "tickers",
    "market_get_book_ticker": "book_tickers",
}


def _project_typed_market_data(tool: str, data: dict[str, Any], *, single_symbol: bool) -> Any:
    list_field = _MARKET_LIST_FIELDS.get(tool)
    if list_field is not None:
        items = data.get(list_field)
        if not isinstance(items, list):
            return None
        if single_symbol:
            return items[0] if len(items) == 1 and isinstance(items[0], dict) else None
        return items
    if tool == "market_get_symbol_price":
        if isinstance(data.get("prices"), list) and not single_symbol:
            return data["prices"]
        if {"symbol", "price"} <= data.keys():
            return {key: data[key] for key in ("symbol", "price", "time") if key in data}
    if tool == "market_get_exchange_info" and isinstance(data.get("symbols"), list):
        return {
            key: data[key] for key in ("timezone", "serverTime", "rateLimits", "assets", "symbols")
            if key in data
        }
    if tool == "market_get_depth" and all(isinstance(data.get(key), list) for key in ("bids", "asks")):
        return {key: data[key] for key in ("lastUpdateId", "bids", "asks") if key in data}
    if tool == "market_get_open_interest" and isinstance(data.get("open_interest"), dict):
        return data["open_interest"]
    if tool == "market_get_server_time" and type(data.get("server_time")) is int:
        return {"serverTime": data["server_time"]}
    if tool == "market_ping" and data.get("reachable") is True:
        return {}
    return None


def _compat_error(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": None,
        "error": {"code": "compat_response_invalid", "message": message},
    }


def _matches_container(value: Any, container: str) -> bool:
    if container == "array":
        return isinstance(value, list)
    if container == "object":
        return isinstance(value, dict)
    return isinstance(value, (dict, list))


def _http_status(value: Any) -> int | None:
    if not isinstance(value, Mapping):
        return None
    status = value.get("http_status")
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        return None
    return status


__all__ = [
    "LocalMcpReadSettings",
    "McpReadCompatibilityError",
    "McpReadFacade",
    "resolve_local_mcp_read_settings",
]


def _project_typed_account_data(
    operation: dict[str, Any], data: Any,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Restore the legacy data container from the selected Account result."""
    if not isinstance(data, dict):
        return None
    target = operation["target"]
    tool = target["tool"]
    fixed = target["fixed_arguments"]
    for field in ("market", "trading_mode", "status", "bill_type"):
        if field in fixed and field in data and data[field] != fixed[field]:
            return None

    def rows(value: Any) -> list[dict[str, Any]] | None:
        if isinstance(value, list) and all(isinstance(item, dict) for item in value):
            return value
        return None

    if tool == "account_get_balance":
        balances = rows(data.get("balances"))
        if balances is None or fixed.get("market") == "futures":
            return balances
        return {
            "balances": balances,
            **{
                field: data[field]
                for field in (
                    "accountType", "canDeposit", "canTrade", "canWithdraw",
                    "commissionRates", "makerCommission", "permissions",
                    "symbolCommissions", "takerCommission", "uid", "updateTime",
                )
                if field in data
            },
        }

    list_containers = {
        "account_get_positions": "positions",
        "account_get_position": "positions",
        "account_get_trades": "trades",
        "account_get_symbol_config": "symbol_configs",
        "account_get_transfer_records": "transfer_records",
    }
    if tool in list_containers:
        return rows(data.get(list_containers[tool]))

    if tool == "account_get_config":
        config = data.get("config")
        required = ("canDeposit", "canTrade", "canWithdraw")
        if not isinstance(config, dict) or not all(isinstance(config.get(field), bool) for field in required):
            return None
        return {field: config[field] for field in (*required, "dualSidePosition", "updateTime") if field in config}

    if tool == "account_get_commission_rate":
        commission_rate = data.get("commission_rate")
        if not isinstance(commission_rate, dict) or not isinstance(commission_rate.get("symbol"), str):
            return None
        projected = {
            field: commission_rate[field]
            for field in (
                "symbol",
                "makerCommissionRate",
                "takerCommissionRate",
                "apiMakerCommissionRate",
                "apiTakerCommissionRate",
            )
            if field in commission_rate
        }
        # The Futures REST response can use FeeRate names for the two API rates.
        for legacy_field, wire_field in (
            ("apiMakerCommissionRate", "apiMakerFeeRate"),
            ("apiTakerCommissionRate", "apiTakerFeeRate"),
        ):
            if projected.get(legacy_field) not in (None, ""):
                continue
            value = commission_rate.get(wire_field)
            if type(value) not in (int, float, str):
                continue
            try:
                rate = Decimal(str(value))
            except InvalidOperation:
                continue
            if rate.is_finite():
                projected[legacy_field] = str(rate)
        return projected

    if tool == "account_get_orders":
        orders = data.get("orders")
        if fixed.get("status") == "single":
            return orders if isinstance(orders, dict) else None
        return rows(orders)

    if tool == "account_get_conditional_orders":
        orders = rows(data.get("conditional_orders"))
        if orders is None or fixed.get("status") == "open":
            return orders
        has_more = data.get("has_more")
        return {"orders": orders, "hasMore": has_more} if isinstance(has_more, bool) else None

    if tool == "account_get_bills":
        bills = data.get("bills")
        bill_type = fixed.get("bill_type")
        if bill_type in {"account", "tax"}:
            return rows(bills)
        if bill_type not in {"funding", "income"} or not isinstance(bills, dict):
            return None
        items = rows(bills.get("items"))
        if items is None:
            return None
        page: dict[str, Any] = {"items": items}
        if "hasNextPage" in bills:
            if not isinstance(bills["hasNextPage"], bool):
                return None
            page["hasNextPage"] = bills["hasNextPage"]
        if bill_type == "funding":
            for field in ("page", "pageSize", "pages", "total"):
                if field in bills:
                    value = bills[field]
                    if value is not None and type(value) is not int:
                        return None
                    page[field] = value
        elif "nextKey" in bills:
            next_key = bills["nextKey"]
            if next_key is not None and not isinstance(next_key, dict):
                return None
            page["nextKey"] = (
                None if next_key is None else
                {field: next_key[field] for field in ("nextKeyId", "nextKeyTime") if field in next_key}
            )
        return page

    return None
