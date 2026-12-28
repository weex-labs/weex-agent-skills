#!/usr/bin/env python3
"""Profile-bound embedded MCP gateway for WEEX Trader internals.

The module has no import-time dependency on ``weex-mcp``. The fixed package is
loaded and contract-checked only when a Gateway or request description is used.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.util
import json
import math
import re
import sys
import time
from dataclasses import dataclass
from importlib import metadata
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from weex_url_policy import (
    BaseUrlPolicyError,
    FUTURES_DEMO_API_ORIGINS,
    resolve_futures_demo_base_url,
    uses_futures_demo_hostname,
    uses_futures_production_hostname,
)


SKILL_ROOT = Path(__file__).resolve().parent.parent
MAPPING_PATH = SKILL_ROOT / "references" / "mcp-capability-mapping.json"
BOUNDARY_CONTRACT_PATH = SKILL_ROOT / "references" / "mcp-boundary-contract-v2.json"
EXPECTED_MAPPING_VERSION = "trader-mcp-capability-v2"
EMBEDDED_RUNTIME_PROFILE = "embedded"
_WALLET_TRANSFER_TOOL = "wallet_transfer_self"
PUBLIC_RUNTIME_PROFILE = "default"
_OFFICIAL_DEMO_TOOL_PATHS = {
    "account_get_balance": "/capi/v3/account/balance",
    "account_get_positions": "/capi/v3/account/position/allPosition",
    "account_get_orders": "/capi/v3/order/history",
    "trade_place_order": "/capi/v3/order",
}
DEFAULT_SPOT_BASE_URL = "https://api-spot.weex.com"
DEFAULT_FUTURES_BASE_URL = "https://api-contract.weex.com"
_PACKAGE_VERSION_PATTERN = re.compile(
    r"^(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})"
    r"(?:(?:a|b|rc)(?:0|[1-9][0-9]{0,8}))?"
    r"(?:\.post(?:0|[1-9][0-9]{0,8}))?"
    r"(?:\.dev(?:0|[1-9][0-9]{0,8}))?$"
)
_CONTRACT_VERSION_PATTERN = re.compile(r"^(?:0|[1-9][0-9]{0,8})$")
_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_64_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_PROBE_ACTIONS = frozenset(
    {
        "install_verified_mcp_candidate",
        "repair_mcp_mapping",
        "repair_mcp_runtime",
        "repair_mcp_contract",
        "repair_mcp_gateway",
    }
)
_RUNTIME_ACTIONS = frozenset({"configure_trade_adapter", "configure_execution_grant_consumer"})
_CALLER_FORBIDDEN_ARGUMENTS = frozenset(
    {
        "credential",
        "permissions",
        "confirmation",
        "preview_id",
        "approval_token",
        "delegated_authorization",
        "expected_environment",
        "acknowledge",
        "endpoint",
        "path",
        "method",
    }
)
_UPSTREAM_PERMISSIONS = frozenset({"spotTrading", "futuresTrading", "accountDetails", "transfer"})
_ACCOUNT_BINDING_DOMAIN = b"weex-trader-local-mcp-account-binding-v1\0"
_CREDENTIAL_BINDING_DOMAIN = b"weex-trader-local-mcp-credential-binding-v1\0"
_CREDENTIAL_FINGERPRINT_DOMAIN = b"weex-trader-local-mcp-credential-v2\0"


class McpGatewayError(RuntimeError):
    """Stable, non-sensitive failure raised at the Trader/MCP boundary."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class _McpRuntime:
    package_version: str
    build_embedded_service: Any
    describe_request: Any
    Settings: Any
    VerifiedPrincipal: Any
    AccountBinding: Any
    CredentialBinding: Any
    CorrelationContext: Any
    AuthenticatedInvocationContext: Any
    ResolvedWeexCredential: Any
    SecretProviderError: Any
    ExecutionGrant: Any
    PreparedMutationError: Any
    WeexRestBusinessError: Any
    build_default_service: Any = None


class _VerifiedMcpSourceLoader(SourceFileLoader):
    def __init__(self, name: str, path: Path, digest: str) -> None:
        super().__init__(name, str(path))
        self._verified_mcp_source_digest = digest

    def get_code(self, fullname: str) -> Any:
        source = self.get_data(self.path)
        if hashlib.sha256(source).hexdigest() != self._verified_mcp_source_digest:
            raise ImportError("WEEX MCP source changed after verification.")
        return self.source_to_code(source, self.path)


class _VerifiedMcpSourceFinder:
    def __init__(self, site: Path, manifest: dict[str, str]) -> None:
        self._verified_mcp_sources = (site, dict(manifest))

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname != "weex_mcp" and not fullname.startswith("weex_mcp."):
            return None
        site, manifest = self._verified_mcp_sources
        stem = fullname.replace(".", "/")
        for relative in (f"{stem}/__init__.py", f"{stem}.py"):
            digest = manifest.get(relative)
            if digest is not None:
                source = site / relative
                loader = _VerifiedMcpSourceLoader(fullname, source, digest)
                return importlib.util.spec_from_file_location(fullname, source, loader=loader)
        raise ModuleNotFoundError("WEEX MCP module is not in the verified wheel.", name=fullname)


def _verify_installed_artifact(site: Path, expected_version: str) -> dict[str, str]:
    candidate = _load_default_mapping().get("verified_mcp_candidate")
    manifest = candidate.get("installed_files_sha256") if isinstance(candidate, dict) else None
    dist_info = f"weex_mcp-{expected_version}.dist-info/"
    metadata_files = {dist_info + name for name in ("METADATA", "WHEEL", "entry_points.txt")}
    if (
        not isinstance(candidate, dict)
        or candidate.get("package_version") != expected_version
        or not isinstance(manifest, dict)
        or not {"weex_mcp/__init__.py", dist_info + "METADATA"} <= manifest.keys()
        or any(
            not isinstance(name, str)
            or not (
                re.fullmatch(r"weex_mcp/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", name)
                or name in metadata_files
            )
            or not isinstance(digest, str)
            or _HEX_64_PATTERN.fullmatch(digest) is None
            for name, digest in manifest.items()
        )
    ):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP file manifest is invalid.")
    try:
        package_files = {
            file.relative_to(site).as_posix()
            for file in (site / "weex_mcp").rglob("*")
            if (file.is_file() or file.is_symlink())
            and not (file.suffix == ".pyc" and file.parent.name == "__pycache__")
        }
        if package_files != {name for name in manifest if name.startswith("weex_mcp/")}:
            raise ValueError("installed file inventory differs")
        for name, digest in manifest.items():
            path = site / name
            if path.resolve(strict=True) != path or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("installed file digest differs")
    except (OSError, RuntimeError, ValueError) as exc:
        raise McpGatewayError(
            "mcp_artifact_mismatch",
            "The installed WEEX MCP files do not match the verified wheel. Reinstall the pinned wheel.",
        ) from exc
    return manifest


def _require_origin_only_routes(*urls: str) -> None:
    if any(urlsplit(url).path not in {"", "/"} for url in urls):
        raise McpGatewayError(
            "mcp_route_prefix_unsupported",
            "The verified MCP requires an HTTPS origin without a path prefix. "
            "Review the API route on the saved profile; no request was sent.",
        )


def _require_runtime_package(expected_version: str) -> Path:
    try:
        try:
            distribution = metadata.distribution("weex-mcp")
        except metadata.PackageNotFoundError as exc:
            raise McpGatewayError(
                "mcp_package_missing",
                "The required WEEX MCP package is not installed for this interpreter.",
            ) from exc
        installed_version = distribution.version
        if _safe_package_version(installed_version) is None:
            raise ValueError("missing or invalid installed package version")
        if installed_version != expected_version:
            raise McpGatewayError(
                "mcp_version_mismatch",
                "The installed WEEX MCP package version does not match the verified contract.",
            )

        init_file = "weex_mcp/__init__.py"
        if not any(str(file) == init_file for file in distribution.files or ()):
            raise ValueError("missing installed package record")
        package = Path(distribution.locate_file("")).resolve() / "weex_mcp"
        spec = importlib.util.find_spec("weex_mcp")
        if (
            spec is None
            or spec.origin is None
            or Path(spec.origin).resolve(strict=True) != package / "__init__.py"
            or [Path(entry).resolve(strict=True) for entry in spec.submodule_search_locations or ()] != [package]
        ):
            raise ValueError("unexpected package import origin")

        manifest = _verify_installed_artifact(package.parent, expected_version)
        # Python can retain modules imported before this verified runtime started.
        for name, module in tuple(sys.modules.items()):
            if name != "weex_mcp" and not name.startswith("weex_mcp."):
                continue
            fields = vars(module) if module is not None else {}
            module_path = fields.get("__file__")
            if not isinstance(module_path, str):
                raise ValueError("unexpected cached module origin")
            loaded = Path(module_path).resolve(strict=True)
            if not loaded.is_relative_to(package):
                raise ValueError("unexpected cached module origin")
            expected = manifest.get(loaded.relative_to(package.parent).as_posix())
            if expected is None or getattr(fields.get("__loader__"), "_verified_mcp_source_digest", None) != expected:
                raise McpGatewayError(
                    "mcp_artifact_mismatch",
                    "WEEX MCP was already loaded outside the verified runtime. Restart Trader in the pinned environment.",
                )
        if not any(
            getattr(finder, "_verified_mcp_sources", None) == (package.parent, manifest)
            for finder in sys.meta_path
        ):
            # The package-scoped loader also covers lazy imports and never reads bytecode caches.
            sys.meta_path.insert(0, _VerifiedMcpSourceFinder(package.parent, manifest))
        return package
    except McpGatewayError:
        raise
    except Exception as exc:
        raise McpGatewayError(
            "mcp_runtime_incompatible",
            "Python is not loading the installed WEEX MCP package.",
        ) from exc


def _import_runtime_module(package: Path, name: str) -> Any:
    spec = importlib.util.find_spec(name)
    expected = package.joinpath(*name.removeprefix("weex_mcp.").split(".")).with_suffix(".py")
    if spec is None or spec.origin is None or Path(spec.origin).resolve(strict=True) != expected:
        raise ValueError("unexpected module import origin")
    return importlib.import_module(name)


def _load_default_runtime(expected_version: str) -> _McpRuntime:
    package = _require_runtime_package(expected_version)
    try:
        local_module = _import_runtime_module(package, "weex_mcp.local")
        settings_module = _import_runtime_module(package, "weex_mcp.settings")
        context_module = _import_runtime_module(package, "weex_mcp.invocation_context")
        secret_module = _import_runtime_module(package, "weex_mcp.secret_provider")
        grant_module = _import_runtime_module(package, "weex_mcp.execution_authorization")
        trade_module = _import_runtime_module(package, "weex_mcp.trade_execution")
        error_module = _import_runtime_module(package, "weex_mcp.adapters.rest_errors")
        public_service = _import_runtime_module(package, "weex_mcp.service").build_default_service
        return _McpRuntime(
            package_version=expected_version,
            build_embedded_service=local_module.build_embedded_service,
            describe_request=local_module.describe_request,
            Settings=settings_module.Settings,
            VerifiedPrincipal=context_module.VerifiedPrincipal,
            AccountBinding=context_module.AccountBinding,
            CredentialBinding=context_module.CredentialBinding,
            CorrelationContext=context_module.CorrelationContext,
            AuthenticatedInvocationContext=context_module.AuthenticatedInvocationContext,
            ResolvedWeexCredential=secret_module.ResolvedWeexCredential,
            SecretProviderError=secret_module.SecretProviderError,
            ExecutionGrant=grant_module.ExecutionGrant,
            PreparedMutationError=trade_module.PreparedMutationError,
            WeexRestBusinessError=error_module.WeexRestBusinessError,
            build_default_service=public_service,
        )
    except Exception as exc:
        raise McpGatewayError(
            "mcp_runtime_incompatible",
            "The installed WEEX MCP package does not expose the required embedded runtime API.",
        ) from exc


def load_persisted_grant_models(*, expected_version: str) -> Any:
    """Load the DTOs used by the pinned local grant-store protocol."""
    package = _require_runtime_package(expected_version)
    try:
        authorization = _import_runtime_module(package, "weex_mcp.execution_authorization")
        execution = _import_runtime_module(package, "weex_mcp.trade_execution")
        return SimpleNamespace(
            Precondition=execution.Precondition,
            PreparedMutation=execution.PreparedMutation,
            ExecutionGrant=authorization.ExecutionGrant,
            IssuedGrant=authorization.IssuedGrant,
            GrantClaim=authorization.GrantClaim,
            GrantTerminalReceipt=authorization.GrantTerminalReceipt,
            GrantRecovery=authorization.GrantRecovery,
            NOT_SENT_TERMINAL_OUTCOME_DIGEST=authorization.NOT_SENT_TERMINAL_OUTCOME_DIGEST,
            verify_prepared_mutation=execution.verify_prepared_mutation,
        )
    except Exception as exc:
        raise McpGatewayError(
            "mcp_runtime_incompatible", "The verified WEEX MCP grant models are unavailable."
        ) from exc


def _read_json(path: Path, *, code: str, message: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise McpGatewayError(code, message) from exc
    if not isinstance(value, dict):
        raise McpGatewayError(code, message)
    return value


def _load_default_mapping() -> dict[str, Any]:
    return _read_json(
        MAPPING_PATH,
        code="mcp_mapping_invalid",
        message="The Trader MCP capability mapping is unavailable or invalid.",
    )


def _load_default_boundary_contract() -> dict[str, Any]:
    return _read_json(
        BOUNDARY_CONTRACT_PATH,
        code="mcp_mapping_invalid",
        message="The Trader MCP boundary contract is unavailable or invalid.",
    )


def _profile_store_function(name: str) -> Any:
    try:
        module = importlib.import_module("weex_profile_store")
        return getattr(module, name)
    except (AttributeError, ImportError, ModuleNotFoundError) as exc:
        raise McpGatewayError(
            "profile_runtime_unavailable",
            "The Trader profile and Vault runtime is unavailable.",
        ) from exc


def _default_profile_loader(profile_id: str) -> Any:
    return _profile_store_function("get_profile_by_id")(profile_id)


def _default_credential_loader(profile_id: str) -> Any:
    return _profile_store_function("load_profile_credentials")(profile_id)


def _default_binding_key_loader() -> str:
    return _profile_store_function("get_or_create_local_mcp_binding_key")()


def _default_binding_key_status_loader() -> dict[str, Any]:
    return _profile_store_function("local_mcp_binding_key_status")()


def _canonical_digest(value: Any) -> str:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise McpGatewayError(
            "mcp_contract_mismatch",
            "The WEEX MCP compatibility contract is not canonical JSON.",
        ) from exc
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def local_account_binding_digest(
    *, profile_id: str, route_fingerprint: str, credential_fingerprint: str,
) -> str:
    return _canonical_digest({
        "kind": "weex-local-account-binding-v1",
        "profile_id": profile_id,
        "route_fingerprint": route_fingerprint,
        "credential_fingerprint": credential_fingerprint,
    })


def _safe_hmac(key: bytes, domain: bytes, value: str) -> bytes:
    return hmac.new(key, domain + value.encode("utf-8"), hashlib.sha256).digest()


def _key_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _profile_id_from_value(value: Any) -> str | None:
    raw = (
        value.get("profile_id") or value.get("id") if isinstance(value, Mapping) else getattr(value, "profile_id", None)
    )
    return raw if isinstance(raw, str) and raw else None


def _require_demo_profile_origin(profile: Any, effective_futures_base_url: str) -> None:
    saved_futures = (
        profile.get("contract_base_url") if isinstance(profile, Mapping)
        else getattr(profile, "contract_base_url", "")
    )
    if not (uses_futures_demo_hostname(effective_futures_base_url) or uses_futures_demo_hostname(saved_futures)):
        return
    try:
        if effective_futures_base_url == resolve_futures_demo_base_url(profile):
            return
    except BaseUrlPolicyError as exc:
        if exc.reason_key == "demo_profile_origin_required":
            raise McpGatewayError(exc.reason_key, str(exc)) from exc
    raise McpGatewayError(
        "demo_profile_origin_mismatch",
        "Use the futures demo origin configured for the saved profile.",
    )


def _safe_package_version(value: Any) -> str | None:
    return value if isinstance(value, str) and _PACKAGE_VERSION_PATTERN.fullmatch(value) else None


def _safe_contract_version(value: Any) -> str | None:
    return value if isinstance(value, str) and _CONTRACT_VERSION_PATTERN.fullmatch(value) else None


def _safe_digest(value: Any) -> str | None:
    return value if isinstance(value, str) and _DIGEST_PATTERN.fullmatch(value) else None


def _runtime_symbols_are_valid(runtime: Any) -> bool:
    required = (
        "package_version",
        "build_embedded_service",
        "describe_request",
        "Settings",
        "VerifiedPrincipal",
        "AccountBinding",
        "CredentialBinding",
        "CorrelationContext",
        "AuthenticatedInvocationContext",
        "ResolvedWeexCredential",
        "SecretProviderError",
        "ExecutionGrant",
        "PreparedMutationError",
        "WeexRestBusinessError",
    )
    return all(getattr(runtime, name, None) is not None for name in required)


def _select_verified_candidate(
    mapping: Any,
    *,
    trade_enabled: bool,
    runtime_profile: str = EMBEDDED_RUNTIME_PROFILE,
    wallet_enabled: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(mapping, dict) or mapping.get("mapping_version") != EXPECTED_MAPPING_VERSION:
        raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP capability mapping version is not supported.")
    candidate = mapping.get("verified_mcp_candidate")
    if not isinstance(candidate, dict):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP candidate is missing.")
    versions = candidate.get("versions")
    required_versions = {
        "package",
        "tool_contract",
        "manifest",
        "output",
        "prepare",
        "request_description",
        "transport_meta",
        "grant",
    }
    if (
        _safe_package_version(candidate.get("package_version")) is None
        or candidate.get("package_version") != (versions or {}).get("package")
        or candidate.get("tool_contract_version") != (versions or {}).get("tool_contract")
        or candidate.get("manifest_version") != 2
        or not isinstance(versions, dict)
        or set(versions) != required_versions
        or versions.get("manifest") != "2"
        or not isinstance(candidate.get("source_commit"), str)
        or _COMMIT_PATTERN.fullmatch(candidate["source_commit"]) is None
        or candidate.get("publication_status") not in ("unpublished", "published")
    ):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP candidate contract is invalid.")
    distributions = candidate.get("distribution_sha256")
    if (
        not isinstance(distributions, dict)
        or set(distributions) != {"wheel", "sdist"}
        or any(
            not isinstance(value, str) or _HEX_64_PATTERN.fullmatch(value) is None for value in distributions.values()
        )
    ):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP artifacts are invalid.")
    for field in (
        "boundary_contract_digest",
        "direct_tools_digest",
        "legacy_mapping_digest",
        "inventory_digest",
        "matrix_digest",
    ):
        if _safe_digest(candidate.get(field)) is None:
            raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP candidate digest is invalid.")
    source_catalogs = candidate.get("source_catalog_digests")
    if (
        not isinstance(source_catalogs, dict)
        or set(source_catalogs) != {"contract", "spot", "partner"}
        or any(_safe_digest(value) is None for value in source_catalogs.values())
    ):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP source catalog digests are invalid.")
    profiles = candidate.get("compatibility_profiles")
    if not isinstance(profiles, list):
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile matrix is invalid.")
    seen: set[tuple[str, bool, bool]] = set()
    selected: list[dict[str, Any]] = []
    for item in profiles:
        if (
            not isinstance(item, dict)
            or item.get("runtime_profile") not in (EMBEDDED_RUNTIME_PROFILE, PUBLIC_RUNTIME_PROFILE)
            or not isinstance(item.get("trade_enabled"), bool)
            or not isinstance(item.get("wallet_enabled", False), bool)
        ):
            raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile matrix is invalid.")
        key = (item["runtime_profile"], item["trade_enabled"], item.get("wallet_enabled", False))
        if key in seen or (key[0] == PUBLIC_RUNTIME_PROFILE and any(key[1:])):
            raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile matrix is invalid.")
        seen.add(key)
        if (
            isinstance(item.get("tool_count"), bool)
            or not isinstance(item.get("tool_count"), int)
            or item["tool_count"] <= 0
        ):
            raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile contract is invalid.")
        for field in (
            "tool_set_digest",
            "schema_digest",
            "manifest_digest",
            "boundary_static_manifest_digest",
        ):
            if _safe_digest(item.get(field)) is None:
                raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile digest is invalid.")
        if key == (runtime_profile, trade_enabled, wallet_enabled):
            selected.append(dict(item))
    embedded_profiles = {(EMBEDDED_RUNTIME_PROFILE, enabled, False) for enabled in (False, True)}
    wallet_profiles = {(EMBEDDED_RUNTIME_PROFILE, enabled, True) for enabled in (False, True)}
    embedded = seen - {(PUBLIC_RUNTIME_PROFILE, False, False)}
    if embedded not in (embedded_profiles, embedded_profiles | wallet_profiles) or len(selected) != 1:
        raise McpGatewayError("mcp_mapping_invalid", "The verified WEEX MCP profile matrix is incomplete.")
    return dict(candidate), selected[0]


def _has_public_composition(candidate: Mapping[str, Any]) -> bool:
    return any(
        profile["runtime_profile"] == PUBLIC_RUNTIME_PROFILE
        for profile in candidate["compatibility_profiles"]
    )


def _select_boundary_contract(
    value: Any,
    *,
    candidate: Mapping[str, Any],
) -> tuple[frozenset[str], dict[str, str]]:
    if not isinstance(value, dict):
        raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP boundary contract does not match the candidate.")
    contract_body = dict(value)
    stored_digest = contract_body.pop("boundary_contract_digest", None)
    if stored_digest != candidate["boundary_contract_digest"] or stored_digest != _canonical_digest(contract_body):
        raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP boundary contract does not match the candidate.")
    contract_versions = value.get("candidate_versions")
    if not isinstance(contract_versions, dict) or any(
        contract_versions.get(field) != item for field, item in candidate["versions"].items()
    ):
        raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP boundary versions do not match the candidate.")
    permissions = value.get("permissions")
    if not isinstance(permissions, dict):
        raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP permission contract is missing.")
    compatibility = value.get("compatibility")
    if (
        value.get("direct_tools_digest") != candidate["direct_tools_digest"]
        or not isinstance(compatibility, dict)
        or compatibility.get("legacy_mapping_digest") != candidate["legacy_mapping_digest"]
        or compatibility.get("inventory_digest") != candidate["inventory_digest"]
        or compatibility.get("matrix_digest") != candidate["matrix_digest"]
        or compatibility.get("source_catalog_digests") != candidate["source_catalog_digests"]
    ):
        raise McpGatewayError(
            "mcp_mapping_invalid",
            "The Trader MCP compatibility evidence does not match the candidate.",
        )
    capabilities: set[str] = set()
    upstream: set[str] = set()
    for group in ("account", "market", "partner", "trade"):
        entries = permissions.get(group)
        if not isinstance(entries, dict):
            raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP permission contract is invalid.")
        for entry in entries.values():
            if not isinstance(entry, dict):
                raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP permission contract is invalid.")
            capability = entry.get("host_policy_capability")
            if not isinstance(capability, str) or not capability:
                raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP permission capability is invalid.")
            capabilities.add(capability)
            truth = entry.get("openapi_truth")
            if isinstance(truth, str) and truth in _UPSTREAM_PERMISSIONS:
                upstream.add(truth)
            required = entry.get("required_upstream_evidence", [])
            if not isinstance(required, list) or any(item not in _UPSTREAM_PERMISSIONS for item in required):
                raise McpGatewayError("mcp_mapping_invalid", "The Trader MCP upstream permission evidence is invalid.")
            upstream.update(required)
    return frozenset(capabilities), {name: "unverified" for name in sorted(upstream)}


def _validate_active_manifest(
    manifest: dict[str, Any],
    *,
    candidate: Mapping[str, Any],
    expected_profile: Mapping[str, Any],
    trade_enabled: bool,
    names: list[str],
    schemas: list[dict[str, Any]],
) -> None:
    payload = dict(manifest)
    stored = payload.pop("manifest_digest", None)
    expected = {
        "manifest_version": 2,
        "package_version": candidate["package_version"],
        "tool_contract_version": candidate["tool_contract_version"],
        "runtime_profile": expected_profile["runtime_profile"],
        "trade_enabled": trade_enabled,
        "tools": names,
        "credential_modes": [],
        "delegated_authorization": False,
        "modules": (
            ["market"]
            if expected_profile["runtime_profile"] == PUBLIC_RUNTIME_PROFILE
            else [
                "account", "market", "partner",
                *(["trade"] if trade_enabled else []),
                *(["wallet"] if expected_profile.get("wallet_enabled", False) else []),
            ]
        ),
        "tool_set_digest": _canonical_digest(names),
        "schema_digest": _canonical_digest(schemas),
    }
    if stored != _canonical_digest(payload) or any(manifest.get(field) != value for field, value in expected.items()):
        raise McpGatewayError(
            "mcp_contract_mismatch", "The WEEX MCP active compatibility contract does not match Trader."
        )
    if len(names) != expected_profile["tool_count"] or any(
        manifest.get(field) != expected_profile[field]
        for field in ("tool_set_digest", "schema_digest", "manifest_digest")
    ):
        raise McpGatewayError(
            "mcp_contract_mismatch", "The WEEX MCP active compatibility digest does not match Trader."
        )


def _validate_static_manifest(
    manifest: dict[str, Any],
    *,
    candidate: Mapping[str, Any],
    expected_profile: Mapping[str, Any],
    names: list[str],
    projections: list[dict[str, Any]],
) -> None:
    payload = dict(manifest)
    stored = payload.pop("manifest_digest", None)
    computed = {
        "input_schema_digest": _canonical_digest(
            [{"name": item["name"], "schema": item["inputSchema"]} for item in projections]
        ),
        "output_schema_digest": _canonical_digest(
            [{"name": item["name"], "schema": item["outputSchema"]} for item in projections]
        ),
        "annotations_digest": _canonical_digest(
            [{"name": item["name"], "annotations": item["annotations"]} for item in projections]
        ),
        "tool_meta_digest": _canonical_digest([{"name": item["name"], "_meta": item["_meta"]} for item in projections]),
    }
    expected = {
        "status": "CANDIDATE_NEEDS_RELEASE_OWNER",
        "versions": candidate["versions"],
        "package_version": candidate["package_version"],
        "composition_kind": expected_profile["runtime_profile"],
        "tools": names,
        **computed,
        "boundary_contract_digest": candidate["boundary_contract_digest"],
        "direct_tools_digest": candidate["direct_tools_digest"],
        "legacy_mapping_digest": candidate["legacy_mapping_digest"],
        "inventory_digest": candidate["inventory_digest"],
        "matrix_digest": candidate["matrix_digest"],
        "source_catalog_digests": candidate["source_catalog_digests"],
        "credential_binding_version": 1,
        "grant_consumer_version": 2,
    }
    if stored != _canonical_digest(payload) or any(manifest.get(field) != value for field, value in expected.items()):
        raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP static boundary contract does not match Trader.")
    if stored != expected_profile["boundary_static_manifest_digest"]:
        raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP static manifest digest does not match Trader.")


def _validate_runtime_availability(
    value: Any, *, names: list[str], trade_enabled: bool, wallet_enabled: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "effective_tools",
        "private_read_ready",
        "mutation_ready",
        "action_required",
    }:
        raise McpGatewayError("mcp_protocol_error", "The WEEX MCP runtime availability is invalid.")
    actions = value.get("action_required")
    mutation_enabled = trade_enabled or wallet_enabled
    if (
        value.get("effective_tools") != names
        or not isinstance(value.get("private_read_ready"), bool)
        or not isinstance(value.get("mutation_ready"), bool)
        or not isinstance(actions, list)
        or not all(isinstance(item, str) and item in _RUNTIME_ACTIONS for item in actions)
        or len(actions) != len(set(actions))
        or (
            value["mutation_ready"] and (
                not mutation_enabled or not value["private_read_ready"]
                or (actions and not (trade_enabled and wallet_enabled))
            )
        )
        or (not mutation_enabled and (value["mutation_ready"] or actions))
    ):
        raise McpGatewayError("mcp_protocol_error", "The WEEX MCP runtime availability is invalid.")
    return {
        "effective_tools": list(names),
        "private_read_ready": value["private_read_ready"],
        "mutation_ready": value["mutation_ready"],
        "action_required": list(actions),
    }


def _validate_transport_meta(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or not {"version", "request_id", "attempt_count"}.issubset(value)
        or not set(value).issubset(
            {"version", "request_id", "attempt_count", "http_status", "upstream_request_id", "rate_limit"}
        )
    ):
        raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
    if (
        value.get("version") != 1
        or not isinstance(value.get("request_id"), str)
        or not value["request_id"]
        or isinstance(value.get("attempt_count"), bool)
        or not isinstance(value.get("attempt_count"), int)
        or value["attempt_count"] < 1
    ):
        raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
    status = value.get("http_status")
    if status is not None and (isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599):
        raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
    upstream_id = value.get("upstream_request_id")
    if upstream_id is not None and (not isinstance(upstream_id, str) or not upstream_id):
        raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
    rate_limit = value.get("rate_limit")
    if rate_limit is not None:
        if not isinstance(rate_limit, dict) or not set(rate_limit).issubset({"used", "remaining"}):
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
        for bucket in rate_limit.values():
            if not isinstance(bucket, dict) or any(
                not isinstance(name, str)
                or not name
                or isinstance(amount, bool)
                or not isinstance(amount, (int, float))
                or not math.isfinite(float(amount))
                or amount < 0
                for name, amount in bucket.items()
            ):
                raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
    return _copy_json_object(value)


def _copy_json_object(value: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(dict(value), ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise McpGatewayError(
            "mcp_protocol_error",
            "WEEX MCP returned a non-JSON result.",
        ) from exc


def _validate_request_description(
    value: Any,
    *,
    name: str,
    arguments: Mapping[str, Any],
    candidate: Mapping[str, Any],
    expected_manifest: Mapping[str, Any],
    trade_enabled: bool,
    effective_spot_base_url: str,
    effective_futures_base_url: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP request description is invalid.")
    method, url = value.get("method"), value.get("url")
    headers, query, body = value.get("headers"), value.get("query"), value.get("body")
    metadata_value = value.get("_meta")
    weex_metadata = metadata_value.get("com.weex/mcp") if isinstance(metadata_value, dict) else None
    manifest = weex_metadata.get("compatibility") if isinstance(weex_metadata, dict) else None
    if (
        method not in {"GET", "POST", "DELETE"}
        or not isinstance(url, str)
        or not url.startswith("https://")
        or not isinstance(headers, dict)
        or not all(isinstance(key, str) and isinstance(item, str) for key, item in headers.items())
        or not isinstance(query, dict)
        or not isinstance(body, dict)
        or not isinstance(manifest, dict)
    ):
        raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP request description is invalid.")
    parsed_url = urlsplit(url)
    market = str(arguments.get("market") or "").strip().lower()
    expected_origin = (
        effective_spot_base_url.rstrip("/")
        if market == "spot"
        else effective_futures_base_url.rstrip("/")
        if market in {"contract", "futures"}
        else None
    )
    described_origin = f"{parsed_url.scheme}://{parsed_url.netloc}"
    private_request = name.startswith(("account_", "partner_", "trade_"))
    auth_headers = {
        "access-key": "***",
        "access-passphrase": "[REDACTED]" if name.startswith("account_") else "***",
        "access-timestamp": "<generated-at-send>",
        "access-sign": "***",
    }
    normalized: dict[str, str] = {}
    duplicate = False
    for key, item in headers.items():
        folded = key.casefold()
        duplicate = duplicate or folded in normalized
        normalized[folded] = item
    expected_headers = {"accept", "content-type", "locale", "user-agent", *(auth_headers if private_request else ())}
    if (
        expected_origin is None
        or described_origin != expected_origin
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.fragment
        or duplicate
        or set(normalized) != expected_headers
        or (private_request and any(normalized.get(key) != item for key, item in auth_headers.items()))
    ):
        raise McpGatewayError(
            "mcp_contract_mismatch", "The WEEX MCP request description violates the embedded route contract."
        )
    manifest_payload = dict(manifest)
    stored = manifest_payload.pop("manifest_digest", None)
    expected_values = {
        "manifest_version": 2,
        "package_version": candidate["package_version"],
        "tool_contract_version": candidate["tool_contract_version"],
        "runtime_profile": EMBEDDED_RUNTIME_PROFILE,
        "trade_enabled": trade_enabled,
        "credential_modes": [],
        "delegated_authorization": False,
        "modules": ["account", "market", "partner", *(["trade"] if trade_enabled else [])],
    }
    if (
        stored != _canonical_digest(manifest_payload)
        or any(manifest.get(field) != item for field, item in expected_values.items())
        or any(
            manifest.get(field) != expected_manifest[field]
            for field in ("tool_set_digest", "schema_digest", "manifest_digest")
        )
    ):
        raise McpGatewayError(
            "mcp_contract_mismatch", "The WEEX MCP request-description contract does not match Trader."
        )
    return {"method": method, "url": url, "headers": dict(headers), "query": dict(query), "body": dict(body)}


def describe_local_mcp_request(
    *,
    name: str,
    arguments: Mapping[str, Any],
    effective_spot_base_url: str,
    effective_futures_base_url: str,
    trade_enabled: bool,
    timeout_seconds: float,
    request_locale: str = "en-US",
    runtime_loader: Callable[[str], Any] | None = None,
    mapping_loader: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
        raise ValueError("name and arguments are required.")
    if (
        not isinstance(trade_enabled, bool)
        or isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("trade_enabled and timeout_seconds are invalid.")
    _require_origin_only_routes(effective_spot_base_url, effective_futures_base_url)
    try:
        mapping = (mapping_loader or _load_default_mapping)()
        candidate, expected = _select_verified_candidate(
            mapping,
            trade_enabled=trade_enabled,
        )
    except McpGatewayError:
        raise
    except Exception as exc:
        raise McpGatewayError(
            "mcp_mapping_invalid",
            "The Trader MCP capability mapping is unavailable or invalid.",
        ) from exc
    try:
        runtime = (runtime_loader or _load_default_runtime)(str(candidate["package_version"]))
    except McpGatewayError:
        raise
    except Exception as exc:
        raise McpGatewayError(
            "mcp_runtime_incompatible",
            "The installed WEEX MCP request-description API is unavailable.",
        ) from exc
    if not _runtime_symbols_are_valid(runtime) or runtime.package_version != candidate["package_version"]:
        raise McpGatewayError(
            "mcp_runtime_incompatible", "The installed WEEX MCP request-description API is unavailable."
        )
    try:
        settings = runtime.Settings(
            trade_enabled=trade_enabled,
            spot_base_url=effective_spot_base_url,
            futures_base_url=effective_futures_base_url,
            market_timeout_seconds=float(timeout_seconds),
            market_max_attempts=1,
            market_retry_base_delay_seconds=0.0,
            account_timeout_seconds=float(timeout_seconds),
            partner_timeout_seconds=float(timeout_seconds),
            request_locale=request_locale,
        )
        description = runtime.describe_request(
            settings=settings,
            name=name,
            arguments=dict(arguments),
            runtime_profile=EMBEDDED_RUNTIME_PROFILE,
        )
    except Exception as exc:
        code, message = getattr(exc, "code", None), getattr(exc, "message", None)
        if isinstance(code, str) and code and isinstance(message, str) and message:
            raise McpGatewayError(code, message) from exc
        raise McpGatewayError(
            "mcp_request_description_failed", "The verified WEEX MCP request-description API failed."
        ) from exc
    request = _validate_request_description(
        description,
        name=name,
        arguments=arguments,
        candidate=candidate,
        expected_manifest=expected,
        trade_enabled=trade_enabled,
        effective_spot_base_url=effective_spot_base_url,
        effective_futures_base_url=effective_futures_base_url,
    )
    return {
        "structured_content": {"ok": True, "result": {"request": request}},
        "is_error": False,
        "transport_meta": None,
    }


def _local_archive_candidate(
    prepared: Mapping[str, Any], evidence: Mapping[str, Any],
) -> dict[str, str] | None:
    observation = evidence.get("observation")
    arguments = prepared.get("canonical_arguments")
    if (
        evidence.get("kind") != "query"
        or evidence.get("strategy") != "query_exact_identity"
        or evidence.get("read_tool") != "account_get_orders"
        or evidence.get("matched") is not True
        or evidence.get("search_complete") is not True
        or evidence.get("error_code") != "identity_ambiguous"
        or not isinstance(observation, dict)
        or not isinstance(arguments, dict)
    ):
        return None
    if any(observation.get(key) != arguments.get(key) for key in (
        "market", "trading_mode", "symbol", "client_order_id",
    )):
        return None
    candidate = {key: observation.get(key) for key in ("order_id", "client_order_id", "symbol", "status")}
    if not all(isinstance(value, str) and value for value in candidate.values()):
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", candidate["order_id"]) or candidate["status"] not in {
        "ACTIVE", "NEW", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "CANCELLED", "EXPIRED",
    }:
        return None
    return candidate


def _usable_archive_query(
    prepared: Mapping[str, Any], template: Any, evidence: Any,
) -> bool:
    bound_fields = ("strategy", "read_tool", "completeness", "identity")
    if (
        not isinstance(template, dict) or not isinstance(evidence, dict)
        or set(evidence) != {*bound_fields, "kind", "matched", "search_complete", "observation", "error_code"}
        or evidence["kind"] != "query"
        or template.get("strategy") not in ("query_exact_identity", "query_state")
        or any(evidence[field] != template.get(field) for field in bound_fields)
        or evidence["search_complete"] is not True
        or type(evidence["matched"]) is not bool
        or evidence["error_code"] not in (None, "identity_not_found", "identity_ambiguous", "state_mismatch")
    ):
        return False
    observation = evidence["observation"]
    if observation is None:
        return not evidence["matched"] and evidence["error_code"] in ("identity_not_found", "identity_ambiguous")
    return (
        isinstance(observation, dict)
        and observation.get("market") == prepared.get("market")
        and observation.get("trading_mode") == prepared.get("trading_mode")
        and set(observation) <= {
            "market", "trading_mode", "symbol", "order_id", "client_order_id", "client_algo_id", "position_id",
            "scope", "order_kind", "status", "margin_mode", "position_side", "plan_type", "quantity_mode",
            "enabled", "amount", "trigger_price", "target",
        }
        and evidence["error_code"] != "identity_not_found"
    )


def _local_archive_evidence(
    prepared: Mapping[str, Any], *, status: str, evidence: Mapping[str, Any],
) -> dict[str, str] | None:
    template = prepared.get("reconciliation_template")
    if not isinstance(template, dict):
        return None
    kind = evidence.get("kind")
    if kind == "manual" and status == "MANUAL_REVIEW_REQUIRED":
        fields = ("reason", "selector", "identity", "completeness")
        if (
            template.get("strategy") != "manual_review"
            or set(evidence) != {*fields, "kind"}
            or any(evidence[field] != template.get(field) for field in fields)
            or evidence["completeness"] != "unprovable"
            or evidence["reason"] not in (
                "dynamic_execution_set", "concurrent_delta_causality", "missing_unique_operation_identity",
                "partial_unknown_items", "post_send_state_ambiguous",
            )
            or not isinstance(evidence["selector"], dict)
            or not isinstance(evidence["identity"], dict)
        ):
            return None
    elif kind == "query" and status == "UNRESOLVED":
        if not _usable_archive_query(prepared, template, evidence):
            return None
    elif kind == "per_item" and status == "UNRESOLVED":
        expected_items = template.get("items")
        items = evidence.get("items")
        if (
            template.get("strategy") != "per_item"
            or set(evidence) != {"kind", "completeness", "items"}
            or evidence["completeness"] != "partial"
            or not isinstance(items, list) or not isinstance(expected_items, list)
            or not items or len(items) != len(expected_items)
        ):
            return None
        for item, expected in zip(items, expected_items):
            if (
                not isinstance(item, dict) or not isinstance(expected, dict)
                or set(item) != {"index", "identity", "query"}
                or type(item["index"]) is not int or item["index"] != expected.get("index")
                or item["identity"] != expected.get("identity")
                or not _usable_archive_query(prepared, expected.get("reconciliation"), item["query"])
            ):
                return None
    else:
        return None
    # MCP validates and normalizes the evidence. Its result digest includes the read time;
    # this local digest only tracks changes to the evidence itself.
    return {"kind": kind, "digest": _canonical_digest(evidence)}


class VaultSecretProvider:
    """Resolve a profile-bound credential only from trusted invocation context."""

    def __init__(
        self,
        *,
        profile_id: str,
        account_binding_id: str,
        binding_id: str,
        fingerprint_key: bytes,
        credential_loader: Callable[[str], Any],
        runtime: Any,
    ) -> None:
        if (
            not all(isinstance(value, str) and value for value in (profile_id, account_binding_id, binding_id))
            or not isinstance(fingerprint_key, bytes)
            or len(fingerprint_key) < 32
        ):
            raise ValueError("VaultSecretProvider requires complete binding values.")
        self._profile_id = profile_id
        self._account_binding_id = account_binding_id
        self._binding_id = binding_id
        self._fingerprint_key = fingerprint_key
        self._credential_loader = credential_loader
        self._runtime = runtime

    def _error(self, code: str, message: str) -> Exception:
        return self._runtime.SecretProviderError(code, message)

    def _load_values(self) -> tuple[str, str, str]:
        try:
            credentials = self._credential_loader(self._profile_id)
            values = (
                getattr(credentials, "api_key"),
                getattr(credentials, "api_secret"),
                getattr(credentials, "api_passphrase"),
            )
        except Exception as exc:
            raise self._error(
                "secret_provider_unconfigured", "Secret provider is not configured for private WEEX API calls."
            ) from exc
        if not all(isinstance(value, str) and value for value in values):
            raise self._error("credential_invalid", "Credential provider rejected the credential binding.")
        return values

    def _fingerprint(self, values: tuple[str, str, str]) -> str:
        canonical = json.dumps(
            {
                "profile_id": self._profile_id,
                "api_key": values[0],
                "api_secret": values[1],
                "api_passphrase": values[2],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return (
            "fp_"
            + hmac.new(
                self._fingerprint_key, _CREDENTIAL_FINGERPRINT_DOMAIN + canonical.encode("utf-8"), hashlib.sha256
            ).hexdigest()
        )

    def _current_credential_fingerprint(self) -> str:
        return self._fingerprint(self._load_values())

    def resolve(self, *, invocation_context: Any, required_capabilities: frozenset[str]) -> Any:
        account = getattr(invocation_context, "account_binding", None)
        binding = getattr(invocation_context, "credential_binding", None)
        if (
            account is None
            or binding is None
            or getattr(account, "profile_id", None) != self._profile_id
            or getattr(account, "account_binding_id", None) != self._account_binding_id
            or getattr(binding, "binding_id", None) != self._binding_id
        ):
            raise self._error("credential_invalid", "Credential provider rejected the credential binding.")
        host_capabilities = frozenset(required_capabilities) - _UPSTREAM_PERMISSIONS
        if not host_capabilities.issubset(getattr(binding, "host_policy_capabilities", frozenset())):
            raise self._error("permission_denied", "Credential binding does not allow the required capability.")
        evidence = getattr(binding, "upstream_permission_evidence", {})
        if any(
            evidence.get(permission) in {None, "denied"}
            for permission in frozenset(required_capabilities) & _UPSTREAM_PERMISSIONS
        ):
            raise self._error(
                "permission_denied", "Credential binding does not allow the required upstream permission."
            )
        values = self._load_values()
        fingerprint = self._fingerprint(values)
        bound_fingerprint = getattr(binding, "credential_fingerprint", None)
        if not isinstance(bound_fingerprint, str) or not hmac.compare_digest(
            fingerprint,
            bound_fingerprint,
        ):
            raise self._error("credential_invalid", "Credential rotation invalidated the active binding.")
        verified_permissions = frozenset(
            permission
            for permission in frozenset(required_capabilities) & _UPSTREAM_PERMISSIONS
            if evidence.get(permission) == "verified"
        )
        return self._runtime.ResolvedWeexCredential(
            key_id=self._profile_id,
            api_key=values[0],
            api_secret=values[1],
            api_passphrase=values[2],
            permissions=verified_permissions,
            fingerprint=fingerprint,
            valid_until=getattr(binding, "valid_until", None),
        )


class _PublicOnlySecretProvider:
    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def resolve(self, **_kwargs: Any) -> Any:
        raise self._runtime.SecretProviderError(
            "secret_provider_unconfigured",
            "Secret provider is not configured for private WEEX API calls.",
        )


class LocalMcpGateway:
    """Immutable embedded composition bound to one profile and route pair."""

    def __init__(
        self,
        *,
        profile_id: str | None,
        effective_spot_base_url: str,
        effective_futures_base_url: str,
        trade_enabled: bool,
        timeout_seconds: float,
        request_locale: str = "en-US",
        runtime_loader: Callable[[str], Any] | None = None,
        mapping_loader: Callable[[], dict[str, Any]] | None = None,
        boundary_contract_loader: Callable[[], dict[str, Any]] | None = None,
        profile_loader: Callable[[str], Any] | None = None,
        credential_loader: Callable[[str], Any] | None = None,
        binding_key_loader: Callable[[], str] | None = None,
        binding_key_status_loader: Callable[[], dict[str, Any]] | None = None,
        grant_consumer: Any = None,
        wallet_enabled: bool = False,
    ) -> None:
        if profile_id is not None and (not isinstance(profile_id, str) or not profile_id):
            raise ValueError("profile_id must be a non-empty string or None.")
        if not all(
            isinstance(value, str) and value
            for value in (effective_spot_base_url, effective_futures_base_url, request_locale)
        ):
            raise ValueError("Gateway routes and locale must be non-empty strings.")
        if (
            not isinstance(trade_enabled, bool)
            or not isinstance(wallet_enabled, bool)
            or isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("Gateway trade mode and timeout are invalid.")
        _require_origin_only_routes(effective_spot_base_url, effective_futures_base_url)
        if (trade_enabled or wallet_enabled) and profile_id is None:
            raise McpGatewayError(
                "profile_required",
                "A saved profile is required for private MCP tools.",
            )
        try:
            self._mapping = (mapping_loader or _load_default_mapping)()
            candidate, expected = _select_verified_candidate(
                self._mapping,
                trade_enabled=trade_enabled,
                wallet_enabled=wallet_enabled,
            )
            if profile_id is None and _has_public_composition(candidate):
                candidate, expected = _select_verified_candidate(
                    self._mapping,
                    trade_enabled=False,
                    runtime_profile=PUBLIC_RUNTIME_PROFILE,
                )
            boundary = (boundary_contract_loader or _load_default_boundary_contract)()
            host_capabilities, upstream_evidence = _select_boundary_contract(
                boundary,
                candidate=candidate,
            )
        except McpGatewayError:
            raise
        except Exception as exc:
            raise McpGatewayError(
                "mcp_mapping_invalid",
                "The Trader MCP capability mapping is unavailable or invalid.",
            ) from exc
        try:
            runtime = (runtime_loader or _load_default_runtime)(str(candidate["package_version"]))
        except McpGatewayError:
            raise
        except Exception as exc:
            raise McpGatewayError(
                "mcp_runtime_incompatible",
                "The installed WEEX MCP package could not be loaded.",
            ) from exc
        if not _runtime_symbols_are_valid(runtime):
            raise McpGatewayError(
                "mcp_runtime_incompatible",
                "The installed WEEX MCP package does not expose the required embedded runtime API.",
            )
        if runtime.package_version != candidate["package_version"]:
            raise McpGatewayError(
                "mcp_version_mismatch", "The installed WEEX MCP package version does not match the verified contract."
            )
        active_profile_loader = profile_loader or _default_profile_loader
        active_credential_loader = credential_loader or _default_credential_loader
        if profile_id is not None:
            try:
                profile = active_profile_loader(profile_id)
            except Exception as exc:
                raise McpGatewayError("profile_required", "A saved profile is required for private MCP tools.") from exc
            if _profile_id_from_value(profile) != profile_id:
                raise McpGatewayError("profile_required", "A saved profile is required for private MCP tools.")
            _require_demo_profile_origin(profile, effective_futures_base_url)

        self._profile_loader = active_profile_loader
        self.profile_id = profile_id
        self.trade_enabled = trade_enabled
        self.wallet_enabled = wallet_enabled
        self.effective_spot_base_url = effective_spot_base_url
        self.effective_futures_base_url = effective_futures_base_url
        self.timeout_seconds = float(timeout_seconds)
        self._runtime = runtime
        self._expected_candidate = candidate
        self._expected_manifest = expected
        # These native tools are bound by the artifact and manifest pin, outside the legacy catalog.
        self._host_capabilities = host_capabilities | {"account.spot.get_funding_balances"}
        self._upstream_evidence = dict(upstream_evidence)
        self._upstream_evidence.setdefault("accountDetails", "unverified")
        if wallet_enabled:
            self._host_capabilities |= {"wallet.spot.transfer_self"}
            self._upstream_evidence.setdefault("transfer", "unverified")
        self._binding_key_status_loader = binding_key_status_loader or _default_binding_key_status_loader
        self._binding_key_fingerprint: str | None = None
        self._secret_provider: Any = _PublicOnlySecretProvider(runtime)
        self._account_binding_id: str | None = None
        self._credential_binding_id: str | None = None
        if profile_id is not None:
            try:
                binding_key = (binding_key_loader or _default_binding_key_loader)()
            except Exception as exc:
                raise McpGatewayError(
                    "binding_key_required", "A valid unlocked local MCP binding key is required."
                ) from exc
            if not isinstance(binding_key, str) or len(binding_key.encode("utf-8")) < 32:
                raise McpGatewayError("binding_key_required", "A valid unlocked local MCP binding key is required.")
            self._binding_key_fingerprint = _key_fingerprint(binding_key)
            self._require_current_binding_key()
            binding_bytes = binding_key.encode("utf-8")
            self._account_binding_id = "acct_" + _safe_hmac(binding_bytes, _ACCOUNT_BINDING_DOMAIN, profile_id).hex()
            self._credential_binding_id = (
                "cred_" + _safe_hmac(binding_bytes, _CREDENTIAL_BINDING_DOMAIN, profile_id).hex()
            )
            fingerprint_key = _safe_hmac(
                binding_bytes, _CREDENTIAL_FINGERPRINT_DOMAIN, candidate["boundary_contract_digest"]
            )
            self._secret_provider = VaultSecretProvider(
                profile_id=profile_id,
                account_binding_id=self._account_binding_id,
                binding_id=self._credential_binding_id,
                fingerprint_key=fingerprint_key,
                credential_loader=active_credential_loader,
                runtime=runtime,
            )
        self._service_settings = {
            "spot_base_url": effective_spot_base_url,
            "futures_base_url": effective_futures_base_url,
            "market_timeout_seconds": self.timeout_seconds,
            "market_max_attempts": 1,
            "market_retry_base_delay_seconds": 0.0,
            "account_timeout_seconds": self.timeout_seconds,
            "partner_timeout_seconds": self.timeout_seconds,
            "request_locale": request_locale,
        }
        settings = runtime.Settings(
            trade_enabled=trade_enabled,
            **({"wallet_enabled": True} if wallet_enabled else {}),
            **self._service_settings,
        )
        service_arguments: dict[str, Any] = {"settings": settings, "secret_provider": self._secret_provider}
        if grant_consumer is not None:
            service_arguments["grant_consumer"] = grant_consumer
        try:
            if expected["runtime_profile"] == PUBLIC_RUNTIME_PROFILE:
                self._service = runtime.build_default_service(settings=settings)
            else:
                self._service = runtime.build_embedded_service(**service_arguments)
        except Exception as exc:
            raise McpGatewayError(
                "mcp_runtime_incompatible", "The WEEX MCP runtime could not be constructed."
            ) from exc
        self._request_counter = 0
        self._session_id = (
            "gateway_"
            + hashlib.sha256(
                json.dumps(
                    {
                        "profile_id": profile_id,
                        "spot": effective_spot_base_url,
                        "futures": effective_futures_base_url,
                        "trade": trade_enabled,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:16]
        )
        self._latest_availability: dict[str, Any] = {}
        self._latest_manifests: dict[str, dict[str, Any]] = {}
        self._tools = self._fresh_preflight()

    def _next_id(self, label: str) -> str:
        self._request_counter += 1
        return f"gateway-{label}-{self._request_counter}"

    def _jsonrpc_result(self, response: Any, *, operation: str, expected_id: str) -> dict[str, Any]:
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != expected_id
            or "error" in response
            or not isinstance(response.get("result"), dict)
        ):
            raise McpGatewayError("mcp_protocol_error", f"WEEX MCP {operation} failed.")
        return response["result"]

    def _fresh_preflight(self) -> dict[str, dict[str, Any]]:
        discover_id, list_id = self._next_id("discover"), self._next_id("list")
        try:
            discover = self._jsonrpc_result(
                self._service.handle_jsonrpc(
                    {"jsonrpc": "2.0", "id": discover_id, "method": "server/discover", "params": {}}
                ),
                operation="discovery",
                expected_id=discover_id,
            )
            listed = self._jsonrpc_result(
                self._service.handle_jsonrpc({"jsonrpc": "2.0", "id": list_id, "method": "tools/list", "params": {}}),
                operation="tool listing",
                expected_id=list_id,
            )
        except McpGatewayError:
            raise
        except Exception as exc:
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP compatibility preflight failed.") from exc
        metadata_value = discover.get("_meta")
        weex_metadata = metadata_value.get("com.weex/mcp") if isinstance(metadata_value, dict) else None
        active = weex_metadata.get("compatibility") if isinstance(weex_metadata, dict) else None
        static = weex_metadata.get("boundaryStaticManifest") if isinstance(weex_metadata, dict) else None
        dynamic = weex_metadata.get("runtimeAvailability") if isinstance(weex_metadata, dict) else None
        tools = listed.get("tools")
        if not all(isinstance(value, expected) for value, expected in ((active, dict), (static, dict), (tools, list))):
            raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP compatibility contract is missing.")
        tools_by_name: dict[str, dict[str, Any]] = {}
        schemas: list[dict[str, Any]] = []
        projections: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP tool catalog is invalid.")
            name = tool.get("name")
            input_schema, output_schema = tool.get("inputSchema"), tool.get("outputSchema")
            annotations, tool_meta = tool.get("annotations"), tool.get("_meta")
            if (
                not isinstance(name, str)
                or not name
                or name in tools_by_name
                or not all(isinstance(value, dict) for value in (input_schema, output_schema, annotations, tool_meta))
            ):
                raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP tool catalog is invalid.")
            tools_by_name[name] = tool
            schemas.append({"name": name, "inputSchema": input_schema, "outputSchema": output_schema})
            projections.append(
                {
                    "name": name,
                    "inputSchema": input_schema,
                    "outputSchema": output_schema,
                    "annotations": annotations,
                    "_meta": tool_meta,
                }
            )
        names = sorted(tools_by_name)
        schemas.sort(key=lambda item: item["name"])
        projections.sort(key=lambda item: item["name"])
        _validate_active_manifest(
            active,
            candidate=self._expected_candidate,
            expected_profile=self._expected_manifest,
            trade_enabled=self.trade_enabled,
            names=names,
            schemas=schemas,
        )
        _validate_static_manifest(
            static,
            candidate=self._expected_candidate,
            expected_profile=self._expected_manifest,
            names=names,
            projections=projections,
        )
        if (_WALLET_TRANSFER_TOOL in tools_by_name) != self.wallet_enabled:
            raise McpGatewayError("mcp_contract_mismatch", "The verified Local Wallet catalog does not match Trader.")
        availability = _validate_runtime_availability(
            dynamic, names=names, trade_enabled=self.trade_enabled, wallet_enabled=self.wallet_enabled,
        )
        self._latest_availability = availability
        self._latest_manifests = {"active": dict(active), "static": dict(static)}
        return tools_by_name

    def _require_current_binding_key(self) -> None:
        if self.profile_id is None:
            return
        try:
            status = self._binding_key_status_loader()
        except Exception as exc:
            raise McpGatewayError(
                "binding_key_required", "A valid unlocked local MCP binding key is required."
            ) from exc
        fingerprint = status.get("fp_sha256") if isinstance(status, dict) else None
        if (
            not isinstance(status, dict)
            or status.get("present") is not True
            or status.get("valid") is not True
            or isinstance(status.get("length"), bool)
            or not isinstance(status.get("length"), int)
            or status["length"] < 32
            or not isinstance(fingerprint, str)
            or len(fingerprint) != 16
            or any(character not in "0123456789abcdef" for character in fingerprint)
        ):
            raise McpGatewayError("binding_key_required", "A valid unlocked local MCP binding key is required.")
        if not hmac.compare_digest(fingerprint, self._binding_key_fingerprint or ""):
            raise McpGatewayError("binding_key_changed", "The local MCP binding key changed; rebuild the Gateway.")

    def _context(
        self,
        *,
        execution_grant: Any,
        request_id: str,
        credential_valid_until: int | None = None,
    ) -> Any:
        provider = self._secret_provider
        if self.profile_id is None or not isinstance(provider, VaultSecretProvider):
            raise McpGatewayError("profile_required", "A saved profile is required for private MCP tools.")
        try:
            profile = self._profile_loader(self.profile_id)
        except Exception as exc:
            raise McpGatewayError("profile_required", "A saved profile is required for private MCP tools.") from exc
        if _profile_id_from_value(profile) != self.profile_id:
            raise McpGatewayError("profile_required", "A saved profile is required for private MCP tools.")
        _require_demo_profile_origin(profile, self.effective_futures_base_url)
        self._require_current_binding_key()
        try:
            fingerprint = provider._current_credential_fingerprint()
        except self._runtime.SecretProviderError:
            raise McpGatewayError(
                "credential_resolution_failed", "Saved profile credentials could not be loaded from the Application Vault."
            ) from None
        route_fingerprint = _canonical_digest(
            {"spot": self.effective_spot_base_url, "futures": self.effective_futures_base_url}
        )
        return self._runtime.AuthenticatedInvocationContext(
            principal=self._runtime.VerifiedPrincipal(
                principal_id=self.profile_id,
                tenant_id="weex-trader-local",
                authn_method="local_profile_vault",
                authenticated_at=int(time.time() * 1000),
                trust_level="local_process",
            ),
            account_binding=self._runtime.AccountBinding(
                account_binding_id=self._account_binding_id,
                profile_id=self.profile_id,
                allowed_markets=frozenset({"spot", "futures"}),
                route_fingerprint=route_fingerprint,
            ),
            credential_binding=self._runtime.CredentialBinding(
                binding_id=self._credential_binding_id,
                credential_fingerprint=fingerprint,
                host_policy_capabilities=self._host_capabilities,
                upstream_permission_evidence=dict(self._upstream_evidence),
                valid_until=execution_grant.expires_at if execution_grant is not None else credential_valid_until,
            ),
            execution_grant=execution_grant,
            correlation=self._runtime.CorrelationContext(request_id=request_id, session_id=self._session_id),
        )

    @staticmethod
    def _tool_module(tool: Mapping[str, Any]) -> str:
        metadata_value = tool.get("_meta")
        weex_metadata = metadata_value.get("com.weex/mcp") if isinstance(metadata_value, dict) else None
        module = weex_metadata.get("module") if isinstance(weex_metadata, dict) else None
        if module not in {"market", "account", "partner", "trade"} and (
            module != "wallet" or tool.get("name") != _WALLET_TRANSFER_TOOL
        ):
            raise McpGatewayError("mcp_contract_mismatch", "The WEEX MCP tool module is invalid.")
        return module

    def runtime_status(self) -> dict[str, Any]:
        expected_version = str(self._expected_candidate["package_version"])
        version = self._runtime.package_version
        package_ok = version == expected_version
        manifest_ok = False
        action_required: str | None = None
        if not package_ok:
            action_required = "install_verified_mcp_candidate"
        else:
            try:
                self._fresh_preflight()
            except McpGatewayError as exc:
                action_required = "repair_mcp_contract" if exc.code == "mcp_contract_mismatch" else "repair_mcp_runtime"
            except Exception:
                action_required = "repair_mcp_runtime"
            else:
                manifest_ok = True
        active = self._latest_manifests.get("active", {})
        static = self._latest_manifests.get("static", {})
        availability = self._latest_availability
        return {
            "installed": True,
            "version": version,
            "expected_version": expected_version,
            "package_ok": package_ok,
            "manifest_ok": manifest_ok,
            "runtime_profile": self._expected_manifest["runtime_profile"],
            "trade_enabled": self.trade_enabled,
            "manifest_version": self._expected_candidate["manifest_version"],
            "tool_contract_version": self._expected_candidate["tool_contract_version"],
            "manifest_digest": active.get("manifest_digest") or self._expected_manifest["manifest_digest"],
            "boundary_manifest_digest": static.get("manifest_digest")
            or self._expected_manifest["boundary_static_manifest_digest"],
            "boundary_contract_digest": self._expected_candidate["boundary_contract_digest"],
            "private_read_ready": availability.get("private_read_ready") is True,
            "mutation_ready": availability.get("mutation_ready") is True,
            "runtime_action_required": list(availability.get("action_required", [])),
            "action_required": action_required,
        }

    def current_credential_fingerprint(self) -> str:
        """Read the same credential identity used by a PreparedMutation, without an exchange request."""
        context = self._context(execution_grant=None, request_id=self._next_id("authorize"))
        return context.credential_binding.credential_fingerprint

    def bind_read_account(self, expected: str | None) -> str:
        if self.trade_enabled:
            raise McpGatewayError("invalid_arguments", "An account binding is only supported on a read Gateway.")
        context = self._context(execution_grant=None, request_id=self._next_id("bind-account"))
        receipt = local_account_binding_digest(
            profile_id=context.account_binding.profile_id,
            route_fingerprint=context.account_binding.route_fingerprint,
            credential_fingerprint=context.credential_binding.credential_fingerprint,
        )
        pinned = getattr(self, "_bound_read_account", None)
        if (expected is not None and expected != receipt) or (pinned is not None and pinned != receipt):
            raise McpGatewayError("reconciliation_binding_mismatch", "The current local account binding does not match.")
        self._bound_read_account = receipt
        return receipt

    def _require_official_demo_operation(
        self, name: str, arguments: Mapping[str, Any], *, prove_route: bool = False,
    ) -> None:
        if name.startswith("market_"):
            return
        if (
            uses_futures_production_hostname(self.effective_futures_base_url)
            and arguments.get("market") in ("futures", "contract")
            and arguments.get("trading_mode") == "demo"
        ):
            raise McpGatewayError(
                "legacy_demo_route_removed",
                "The old production simulation endpoints were retired. Use a saved profile bound to https://api-sim.weex.com.",
            )
        if self.effective_futures_base_url not in FUTURES_DEMO_API_ORIGINS:
            return
        path = _OFFICIAL_DEMO_TOOL_PATHS.get(name)
        if (
            path is None
            or arguments.get("market") not in ("futures", "contract")
            or arguments.get("trading_mode") != "demo"
            or (name == "account_get_orders" and arguments.get("status") != "history")
        ):
            raise McpGatewayError(
                "demo_route_operation_unsupported",
                "This saved profile supports only the enabled futures demo operations.",
            )
        if not prove_route:
            return
        wrapped = describe_local_mcp_request(
            name=name,
            arguments=arguments,
            effective_spot_base_url=self.effective_spot_base_url,
            effective_futures_base_url=self.effective_futures_base_url,
            trade_enabled=self.trade_enabled,
            timeout_seconds=self.timeout_seconds,
            request_locale=self._service_settings["request_locale"],
        )
        request = wrapped["structured_content"]["result"]["request"]
        expected_method = "POST" if name == "trade_place_order" else "GET"
        if request["method"] != expected_method or urlsplit(request["url"]).path != path:
            raise McpGatewayError(
                "demo_route_contract_mismatch",
                "The installed MCP does not prove the standard futures demo route. No request was sent.",
            )

    def prepare_mutation(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        expected_account_binding: str | None = None,
        monitor_deadline_ms: int | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
            raise McpGatewayError("invalid_arguments", "A typed mutation tool and arguments are required.")
        if monitor_deadline_ms is not None and (
            type(monitor_deadline_ms) is not int
            or monitor_deadline_ms <= 0
            or _safe_digest(expected_account_binding) is None
            or arguments.get("market") != "futures"
            or name not in {"trade_place_order", "trade_close_positions"}
        ):
            raise McpGatewayError("invalid_arguments", "A monitor deadline requires a bound futures order or close.")
        unsafe = _CALLER_FORBIDDEN_ARGUMENTS.intersection(arguments)
        if unsafe:
            raise McpGatewayError(
                "invalid_arguments", "Caller-controlled credential or authorization fields are forbidden."
            )

        def require_current_deadline(deadline: int | None) -> None:
            if deadline is not None and int(time.time() * 1000) >= deadline:
                raise McpGatewayError(
                    "monitor_deadline_expired", "The monitor deadline expired during preview. No trade request was sent."
                ) from None

        require_current_deadline(monitor_deadline_ms)
        tools = self._fresh_preflight()
        tool = tools.get(name)
        if tool is None or self._tool_module(tool) not in {"trade", "wallet"}:
            raise McpGatewayError("unsupported_tool", "The typed mutation tool is not in the verified Local catalog.")
        self._require_official_demo_operation(name, arguments, prove_route=True)
        request_id = self._next_id("prepare")
        context = self._context(
            execution_grant=None, request_id=request_id, credential_valid_until=monitor_deadline_ms,
        )
        if expected_account_binding is not None and expected_account_binding != local_account_binding_digest(
            profile_id=context.account_binding.profile_id,
            route_fingerprint=context.account_binding.route_fingerprint,
            credential_fingerprint=context.credential_binding.credential_fingerprint,
        ):
            raise McpGatewayError("reconciliation_binding_mismatch", "The pinned account changed before mutation preparation.")
        require_current_deadline(monitor_deadline_ms)
        try:
            prepared = self._service.prepare_mutation(
                tool_name=name,
                arguments=dict(arguments),
                invocation_context=context,
            )
        except McpGatewayError:
            raise
        except Exception as exc:
            if (
                name == "trade_place_order"
                and isinstance(exc, self._runtime.PreparedMutationError)
                and exc.args == ("limit order requires price and time_in_force",)
            ):
                missing = [field for field in ("price", "time_in_force") if field not in arguments]
                if missing:
                    require_current_deadline(monitor_deadline_ms)
                    raise McpGatewayError("invalid_arguments", f"Limit order requires {' and '.join(missing)}.") from None
            if monitor_deadline_ms is not None:
                if isinstance(exc, self._runtime.PreparedMutationError) and exc.args == ("credential_invalid",):
                    # This MCP code can also mean other binding failures. Only report expiry when the clock proves it.
                    require_current_deadline(monitor_deadline_ms)
                read_failure = self._monitor_prepare_read_failure(exc)
                if read_failure is not None:
                    raise read_failure from None
                raise McpGatewayError("mcp_protocol_error", "WEEX MCP mutation preparation failed.") from None
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP mutation preparation failed.") from exc
        require_current_deadline(monitor_deadline_ms)
        try:
            payload = prepared.to_dict()
        except McpGatewayError:
            raise
        except Exception as exc:
            if monitor_deadline_ms is not None:
                raise McpGatewayError("mcp_protocol_error", "WEEX MCP could not serialize the monitor preview.") from None
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP mutation preparation failed.") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("tool_name") != name
            or _safe_digest(payload.get("prepared_artifact_digest")) is None
            or _safe_digest(payload.get("execution_binding_digest")) is None
        ):
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned an invalid prepared mutation.")
        if monitor_deadline_ms is not None:
            expires_at = payload.get("expires_at")
            if type(expires_at) is not int or not 0 < expires_at <= monitor_deadline_ms:
                raise McpGatewayError("mcp_protocol_error", "WEEX MCP did not bind the prepared mutation to the monitor deadline.")
        result = _copy_json_object(payload)
        if monitor_deadline_ms is not None:
            require_current_deadline(expires_at)
        return result

    def _monitor_prepare_read_failure(self, exc: Exception) -> McpGatewayError | None:
        detail: list[str] = []
        if isinstance(exc, TimeoutError):
            detail.append("timeout")
        elif isinstance(exc, self._runtime.PreparedMutationError) and exc.args == ("upstream_error",):
            detail.append("upstream_error")
        elif isinstance(exc, self._runtime.WeexRestBusinessError):
            upstream_code = exc.code
            if isinstance(upstream_code, str) and (
                re.fullmatch(r"-?[0-9]{1,10}", upstream_code)
                or upstream_code in {"invalid_response", "invalid_json", "missing_price", "upstream_error"}
            ):
                detail.append(f"upstream_code={upstream_code}")
            http_status = exc.http_status
            if type(http_status) is int and 100 <= http_status <= 599:
                detail.append(f"http_status={http_status}")
        else:
            return None
        suffix = f" ({', '.join(detail)})" if detail else ""
        return McpGatewayError(
            "mcp_prepare_read_failed", f"WEEX MCP upstream read failed during monitor preparation{suffix}. No trade request was sent."
        )

    def build_execution_grant(
        self,
        prepared_mutation: Mapping[str, Any],
        *,
        grant_id: str,
        issued_at: int,
    ) -> Any:
        if (
            not isinstance(prepared_mutation, Mapping)
            or not isinstance(grant_id, str)
            or not grant_id
            or isinstance(issued_at, bool)
            or not isinstance(issued_at, int)
            or issued_at < 0
        ):
            raise McpGatewayError(
                "invalid_arguments",
                "A verified prepared mutation, grant ID, and issue time are required.",
            )
        tool_name = prepared_mutation.get("tool_name")
        prepared_artifact_digest = _safe_digest(
            prepared_mutation.get("prepared_artifact_digest")
        )
        execution_binding_digest = _safe_digest(
            prepared_mutation.get("execution_binding_digest")
        )
        route_fingerprint = _safe_digest(
            prepared_mutation.get("route_fingerprint")
        )
        credential_fingerprint = prepared_mutation.get(
            "credential_fingerprint"
        )
        expires_at = prepared_mutation.get("expires_at")
        if (
            not isinstance(tool_name, str)
            or not tool_name
            or prepared_artifact_digest is None
            or execution_binding_digest is None
            or route_fingerprint is None
            or not isinstance(credential_fingerprint, str)
            or not credential_fingerprint
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
            or expires_at < 0
        ):
            raise McpGatewayError(
                "mcp_protocol_error",
                "WEEX MCP returned an invalid prepared mutation.",
            )
        tool = self._tools.get(tool_name)
        if tool is None or self._tool_module(tool) not in {"trade", "wallet"}:
            raise McpGatewayError(
                "unsupported_tool",
                "The prepared mutation tool is not in the verified Local Trade catalog.",
            )
        if issued_at >= expires_at:
            raise McpGatewayError(
                "invalid_arguments",
                "The prepared mutation is expired at the requested issue time.",
            )
        self._require_official_demo_operation(tool_name, prepared_mutation)
        context = self._context(
            execution_grant=None,
            request_id=self._next_id("grant"),
        )
        account = context.account_binding
        credential = context.credential_binding
        if (
            account is None
            or credential is None
            or not hmac.compare_digest(
                route_fingerprint,
                account.route_fingerprint,
            )
            or not hmac.compare_digest(
                credential_fingerprint,
                credential.credential_fingerprint,
            )
        ):
            raise McpGatewayError(
                "invalid_arguments",
                "The prepared mutation is not bound to the current trusted Gateway context.",
            )
        try:
            return self._runtime.ExecutionGrant(
                grant_id=grant_id,
                state="ISSUED",
                principal_id=context.principal.principal_id,
                account_binding_id=account.account_binding_id,
                credential_fingerprint=credential.credential_fingerprint,
                tool_name=tool_name,
                prepared_artifact_digest=prepared_artifact_digest,
                execution_binding_digest=execution_binding_digest,
                issued_at=issued_at,
                expires_at=expires_at,
            )
        except Exception as exc:
            raise McpGatewayError(
                "mcp_protocol_error",
                "WEEX MCP rejected the verified execution grant.",
            ) from exc

    def recover_mutation(
        self,
        *,
        tool_name: str,
        execution_grant: Any,
        now_ms: int | None = None,
    ) -> Any:
        if (
            not isinstance(tool_name, str)
            or not tool_name
            or not isinstance(execution_grant, self._runtime.ExecutionGrant)
            or getattr(execution_grant, "state", None) != "CLAIMED"
            or getattr(execution_grant, "tool_name", None) != tool_name
            or (
                now_ms is not None
                and (
                    isinstance(now_ms, bool)
                    or not isinstance(now_ms, int)
                    or now_ms < 0
                )
            )
        ):
            raise McpGatewayError(
                "invalid_arguments",
                "A matching claimed execution grant is required for recovery.",
            )
        active_now = int(time.time() * 1000) if now_ms is None else now_ms
        route_fingerprint = _canonical_digest(
            {
                "spot": self.effective_spot_base_url,
                "futures": self.effective_futures_base_url,
            }
        )
        context = self._runtime.AuthenticatedInvocationContext(
            principal=self._runtime.VerifiedPrincipal(
                principal_id=execution_grant.principal_id,
                tenant_id="weex-trader-local",
                authn_method="local_profile_vault",
                authenticated_at=active_now,
                trust_level="local_process",
            ),
            account_binding=self._runtime.AccountBinding(
                account_binding_id=execution_grant.account_binding_id,
                profile_id=self.profile_id,
                allowed_markets=frozenset({"spot", "futures"}),
                route_fingerprint=route_fingerprint,
            ),
            credential_binding=self._runtime.CredentialBinding(
                binding_id=self._credential_binding_id,
                credential_fingerprint=execution_grant.credential_fingerprint,
                host_policy_capabilities=self._host_capabilities,
                upstream_permission_evidence=dict(self._upstream_evidence),
                valid_until=None,
            ),
            execution_grant=execution_grant,
            correlation=self._runtime.CorrelationContext(
                request_id=self._next_id("recover"),
                session_id=self._session_id,
            ),
        )
        try:
            return self._service.recover_mutation(
                tool_name=tool_name,
                invocation_context=context,
                now_ms=now_ms,
            )
        except McpGatewayError:
            raise
        except Exception as exc:
            raise McpGatewayError(
                "mcp_protocol_error",
                "WEEX MCP mutation recovery failed.",
            ) from exc

    def reconcile_mutation(
        self,
        prepared_mutation: Mapping[str, Any],
        *,
        now_ms: int,
        boundary_contract_digest: str | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(prepared_mutation, Mapping)
            or not isinstance(prepared_mutation.get("tool_name"), str)
            or _safe_digest(prepared_mutation.get("prepared_artifact_digest")) is None
            or isinstance(now_ms, bool)
            or not isinstance(now_ms, int)
            or now_ms < 0
        ):
            raise McpGatewayError("invalid_arguments", "A saved prepared mutation and reconciliation time are required.")
        if boundary_contract_digest not in (None, self._expected_candidate["boundary_contract_digest"]):
            raise McpGatewayError("invalid_arguments", "The saved mutation contract does not support reconciliation.")
        tool_name = prepared_mutation["tool_name"]
        tool = self._fresh_preflight().get(tool_name)
        if tool is None or self._tool_module(tool) not in {"trade", "wallet"}:
            raise McpGatewayError("unsupported_tool", "The prepared mutation tool is not in the verified Local Trade catalog.")
        self._require_official_demo_operation(tool_name, prepared_mutation)
        context = self._context(
            execution_grant=None,
            request_id=self._next_id("reconcile"),
        )
        if tool_name != "trade_place_order" and (
            prepared_mutation.get("route_fingerprint") != context.account_binding.route_fingerprint
            or prepared_mutation.get("credential_fingerprint") != context.credential_binding.credential_fingerprint
        ):
            raise McpGatewayError(
                "reconciliation_binding_mismatch", "The saved mutation no longer matches the current profile binding.",
            )
        try:
            reconciled = self._service.reconcile_mutation(
                prepared_mutation=dict(prepared_mutation),
                invocation_context=context,
                now_ms=now_ms,
            ).to_dict()
        except Exception as exc:
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP mutation reconciliation failed.") from exc
        if (
            not isinstance(reconciled, dict)
            or set(reconciled) != {
                "tool_name", "prepared_artifact_digest", "status", "result",
                "observed_at", "evidence", "evidence_digest",
            }
            or reconciled["tool_name"] != tool_name
            or reconciled["prepared_artifact_digest"] != prepared_mutation["prepared_artifact_digest"]
            or type(reconciled["observed_at"]) is not int
            or reconciled["observed_at"] != now_ms
            or _safe_digest(reconciled["evidence_digest"]) is None
            or not isinstance(reconciled["evidence"], dict)
        ):
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid reconciliation evidence.")
        status = reconciled["status"]
        if (
            status not in ("RESOLVED_ACCEPTED", "UNRESOLVED", "MANUAL_REVIEW_REQUIRED")
            or reconciled["result"] != ("ACCEPTED" if status == "RESOLVED_ACCEPTED" else None)
        ):
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned an invalid reconciliation result.")
        projected = {
            "status": status,
            "observed_at": now_ms,
            "evidence_digest": reconciled["evidence_digest"],
        }
        if tool_name == "trade_place_order" and status == "UNRESOLVED":
            candidate = _local_archive_candidate(prepared_mutation, reconciled["evidence"])
            if candidate is not None:
                projected["archive_candidate"] = candidate
        elif tool_name != "trade_place_order":
            evidence = _local_archive_evidence(prepared_mutation, status=status, evidence=reconciled["evidence"])
            if evidence is not None:
                projected["archive_evidence"] = evidence
        return projected

    @staticmethod
    def _require_account_reconciliation_binding(*, binding: Mapping[str, str], context: Any) -> None:
        if (
            isinstance(binding, Mapping)
            and set(binding) == {"route_fingerprint", "credential_fingerprint"}
            and binding["route_fingerprint"] == context.account_binding.route_fingerprint
            and binding["credential_fingerprint"] == context.credential_binding.credential_fingerprint
        ):
            return
        raise McpGatewayError(
            "reconciliation_binding_mismatch", "The saved order no longer matches the current account binding.",
        )

    def call_typed_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        execution_grant: Any = None,
        reconciliation_binding: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name or not isinstance(arguments, Mapping):
            raise McpGatewayError("invalid_arguments", "A typed MCP tool and arguments are required.")
        if _CALLER_FORBIDDEN_ARGUMENTS.intersection(arguments):
            raise McpGatewayError(
                "invalid_arguments", "Caller-controlled credential or authorization fields are forbidden."
            )
        tools = self._fresh_preflight()
        tool = tools.get(name)
        if tool is None:
            raise McpGatewayError("unsupported_tool", "The typed MCP tool is not in the verified Local catalog.")
        module = self._tool_module(tool)
        if module in {"trade", "wallet"}:
            if not isinstance(execution_grant, self._runtime.ExecutionGrant):
                raise McpGatewayError(
                    "execution_grant_required", "A verified execution grant is required for Direct mutation."
                )
        elif execution_grant is not None:
            raise McpGatewayError("invalid_arguments", "Execution grants are valid only for Direct mutation tools.")
        if reconciliation_binding is not None and module != "account":
            raise McpGatewayError("invalid_arguments", "An original account binding is valid only for account reads.")
        self._require_official_demo_operation(name, arguments, prove_route=True)
        if name == "account_get_config" and arguments == {"market": "spot", "trading_mode": "live"}:
            raise McpGatewayError(
                "unsupported_tool",
                "Trader's account_get_config is Futures-only. Use spot.account.get_account_balance for Spot account information.",
            )
        call_id = self._next_id("call")
        context = self._context(execution_grant=execution_grant, request_id=call_id) if module != "market" else None
        if reconciliation_binding is not None:
            self._require_account_reconciliation_binding(binding=reconciliation_binding, context=context)
        pinned_account = getattr(self, "_bound_read_account", None)
        if module in {"account", "partner"} and pinned_account is not None and pinned_account != local_account_binding_digest(
            profile_id=context.account_binding.profile_id,
            route_fingerprint=context.account_binding.route_fingerprint,
            credential_fingerprint=context.credential_binding.credential_fingerprint,
        ):
            raise McpGatewayError("reconciliation_binding_mismatch", "The pinned account changed before the private read.")
        try:
            response = self._service.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": dict(arguments)},
                },
                context=context,
            )
        except Exception as exc:
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP tool call failed.") from exc
        result = self._jsonrpc_result(response, operation="tool call", expected_id=call_id)
        payload, is_error = result.get("structuredContent"), result.get("isError")
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("ok"), bool)
            or not isinstance(is_error, bool)
            or is_error is payload["ok"]
        ):
            raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned an invalid tool envelope.")
        metadata_value = result.get("_meta")
        if metadata_value is None:
            transport_meta = None
        else:
            if not isinstance(metadata_value, dict) or set(metadata_value) != {"com.weex/transport"}:
                raise McpGatewayError("mcp_protocol_error", "WEEX MCP returned invalid transport metadata.")
            transport_meta = _validate_transport_meta(metadata_value["com.weex/transport"])
        return {
            "structured_content": _copy_json_object(payload),
            "is_error": is_error,
            "transport_meta": transport_meta,
        }


def _probe_status(
    *,
    installed: bool | None = None,
    version: str | None,
    expected_version: str | None,
    package_ok: bool,
    manifest_ok: bool,
    trade_enabled: bool,
    manifest_version: int | None,
    tool_contract_version: str | None,
    manifest_digest: str | None,
    boundary_manifest_digest: str | None,
    boundary_contract_digest: str | None,
    private_read_ready: bool,
    mutation_ready: bool,
    runtime_action_required: list[str],
    action_required: str | None,
) -> dict[str, Any]:
    safe_version = _safe_package_version(version)
    safe_expected = _safe_package_version(expected_version)
    safe_tool = _safe_contract_version(tool_contract_version)
    safe_manifest = _safe_digest(manifest_digest)
    safe_boundary_manifest = _safe_digest(boundary_manifest_digest)
    safe_boundary = _safe_digest(boundary_contract_digest)
    safe_action = action_required if action_required in _PROBE_ACTIONS else "repair_mcp_runtime"
    actions_ok = (
        isinstance(runtime_action_required, list)
        and all(isinstance(item, str) and item in _RUNTIME_ACTIONS for item in runtime_action_required)
        and len(runtime_action_required) == len(set(runtime_action_required))
    )
    safe_package_ok = bool(package_ok and safe_version and safe_version == safe_expected)
    safe_manifest_ok = bool(
        manifest_ok
        and safe_package_ok
        and manifest_version == 2
        and safe_tool == "2"
        and safe_manifest
        and safe_boundary_manifest
        and safe_boundary
        and actions_ok
        and action_required is None
    )
    if safe_manifest_ok:
        safe_action = None
    elif action_required is None:
        safe_action = "repair_mcp_runtime"
    return {
        "installed": installed if isinstance(installed, bool) else safe_version is not None,
        "version": safe_version,
        "expected_version": safe_expected,
        "package_ok": safe_package_ok,
        "manifest_ok": safe_manifest_ok,
        "runtime_profile": EMBEDDED_RUNTIME_PROFILE,
        "trade_enabled": trade_enabled if isinstance(trade_enabled, bool) else False,
        "manifest_version": manifest_version if manifest_version == 2 else None,
        "tool_contract_version": safe_tool,
        "manifest_digest": safe_manifest,
        "boundary_manifest_digest": safe_boundary_manifest,
        "boundary_contract_digest": safe_boundary,
        "private_read_ready": private_read_ready is True,
        "mutation_ready": mutation_ready is True,
        "runtime_action_required": list(runtime_action_required) if actions_ok else [],
        "action_required": safe_action,
    }


def _installed_package_version() -> str | None:
    try:
        return _safe_package_version(metadata.version("weex-mcp"))
    except Exception:
        return None


def probe_local_mcp_runtime(
    *,
    profile_id: str | None = None,
    trade_enabled: bool = False,
    runtime_loader: Callable[[str], Any] | None = None,
    mapping_loader: Callable[[], dict[str, Any]] | None = None,
    boundary_contract_loader: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    mapping_loader = mapping_loader or _load_default_mapping
    expected_version: str | None = None
    candidate: dict[str, Any] | None = None
    expected: dict[str, Any] | None = None
    try:
        mapping = mapping_loader()
        candidate, expected = _select_verified_candidate(mapping, trade_enabled=trade_enabled)
        expected_version = candidate["package_version"]
        boundary = (boundary_contract_loader or _load_default_boundary_contract)()
        _select_boundary_contract(boundary, candidate=candidate)
    except Exception:
        return _probe_status(
            version=_installed_package_version() if runtime_loader is None else None,
            expected_version=None,
            package_ok=False,
            manifest_ok=False,
            trade_enabled=trade_enabled,
            manifest_version=None,
            tool_contract_version=None,
            manifest_digest=None,
            boundary_manifest_digest=None,
            boundary_contract_digest=None,
            private_read_ready=False,
            mutation_ready=False,
            runtime_action_required=[],
            action_required="repair_mcp_mapping",
        )
    try:
        runtime = (runtime_loader or _load_default_runtime)(expected_version)
    except McpGatewayError as exc:
        action = (
            "install_verified_mcp_candidate"
            if exc.code in {"mcp_package_missing", "mcp_version_mismatch", "mcp_artifact_mismatch"}
            else "repair_mcp_runtime"
        )
        return _probe_status(
            version=_installed_package_version() if runtime_loader is None else None,
            expected_version=expected_version,
            package_ok=False,
            manifest_ok=False,
            trade_enabled=trade_enabled,
            manifest_version=candidate["manifest_version"],
            tool_contract_version=candidate["tool_contract_version"],
            manifest_digest=expected["manifest_digest"],
            boundary_manifest_digest=expected["boundary_static_manifest_digest"],
            boundary_contract_digest=candidate["boundary_contract_digest"],
            private_read_ready=False,
            mutation_ready=False,
            runtime_action_required=[],
            action_required=action,
        )
    except Exception:
        return _probe_status(
            version=None,
            expected_version=expected_version,
            package_ok=False,
            manifest_ok=False,
            trade_enabled=trade_enabled,
            manifest_version=candidate["manifest_version"],
            tool_contract_version=candidate["tool_contract_version"],
            manifest_digest=expected["manifest_digest"],
            boundary_manifest_digest=expected["boundary_static_manifest_digest"],
            boundary_contract_digest=candidate["boundary_contract_digest"],
            private_read_ready=False,
            mutation_ready=False,
            runtime_action_required=[],
            action_required="repair_mcp_runtime",
        )
    requires_configured_shape = _has_public_composition(candidate)
    probe_profile = profile_id or (
        "mcp-runtime-probe" if trade_enabled or requires_configured_shape else None
    )
    probe_key = "mcp-runtime-probe-binding-key-00000000000000000000000000000000"
    probe_status = {"present": True, "valid": True, "length": len(probe_key), "fp_sha256": _key_fingerprint(probe_key)}
    try:
        grant_consumer = None
        if requires_configured_shape and trade_enabled:
            from weex_order_intent_state import FileManualIntentStore

            grant_consumer = FileManualIntentStore()
        gateway = LocalMcpGateway(
            profile_id=probe_profile,
            effective_spot_base_url=DEFAULT_SPOT_BASE_URL,
            effective_futures_base_url=DEFAULT_FUTURES_BASE_URL,
            trade_enabled=trade_enabled,
            timeout_seconds=15.0,
            runtime_loader=lambda _expected: runtime,
            mapping_loader=lambda: mapping,
            boundary_contract_loader=lambda: boundary,
            profile_loader=lambda value: {"profile_id": value},
            credential_loader=lambda _value: (_ for _ in ()).throw(
                RuntimeError("Runtime probe does not resolve credentials.")
            ),
            binding_key_loader=lambda: probe_key,
            binding_key_status_loader=lambda: dict(probe_status),
            grant_consumer=grant_consumer,
        )
        status = gateway.runtime_status()
        if requires_configured_shape:
            # This probe proves only the catalog; the Host checks its actual Vault.
            status["private_read_ready"] = False
            status["mutation_ready"] = False
            status["catalog_only"] = True
        return status
    except McpGatewayError as exc:
        if exc.code == "mcp_contract_mismatch":
            action = "repair_mcp_contract"
        elif exc.code in {"mcp_package_missing", "mcp_version_mismatch"}:
            action = "install_verified_mcp_candidate"
        else:
            action = "repair_mcp_runtime"
    except Exception:
        action = "repair_mcp_runtime"
    return _probe_status(
        version=getattr(runtime, "package_version", None),
        expected_version=expected_version,
        package_ok=getattr(runtime, "package_version", None) == expected_version,
        manifest_ok=False,
        trade_enabled=trade_enabled,
        manifest_version=candidate["manifest_version"],
        tool_contract_version=candidate["tool_contract_version"],
        manifest_digest=expected["manifest_digest"],
        boundary_manifest_digest=expected["boundary_static_manifest_digest"],
        boundary_contract_digest=candidate["boundary_contract_digest"],
        private_read_ready=False,
        mutation_ready=False,
        runtime_action_required=[],
        action_required=action,
    )


__all__ = [
    "LocalMcpGateway",
    "McpGatewayError",
    "VaultSecretProvider",
    "describe_local_mcp_request",
    "load_persisted_grant_models",
    "probe_local_mcp_runtime",
]
