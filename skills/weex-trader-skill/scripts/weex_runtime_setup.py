#!/usr/bin/env python3
"""Cross-platform runtime setup helper for WEEX private CLI flows."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from weex_agent_state import refresh_agent_records, requirements_path
from weex_gui_bootstrap import _sha256_file, requirements_lock_path


_MCP_MAPPING_PATH = Path(__file__).resolve().parents[1] / "references" / "mcp-capability-mapping.json"


def output_json(payload: dict[str, Any], pretty: bool) -> None:
    if pretty:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False))
        return
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False))


def run_command(command: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    completed = subprocess.run(
        command,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    return {
        "command": command,
        "returncode": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


def build_setup_report(language: Optional[str] = None) -> dict[str, Any]:
    lock_path = requirements_lock_path()
    pip_version = run_command([sys.executable, "-m", "pip", "--version"])
    available_before = pip_version["returncode"] == 0

    ensurepip_attempted = False
    ensurepip_result: Optional[dict[str, Any]] = None
    if not available_before:
        ensurepip_attempted = True
        ensurepip_result = run_command([sys.executable, "-m", "ensurepip", "--upgrade"])
        if ensurepip_result["returncode"] == 0:
            pip_version = run_command([sys.executable, "-m", "pip", "--version"])

    install_result: dict[str, Any]
    if pip_version["returncode"] == 0:
        install_result = run_command(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--require-hashes",
                "-r",
                str(lock_path),
            ]
        )
    else:
        install_result = {
            "command": [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--require-hashes",
                "-r",
                str(lock_path),
            ],
            "returncode": 1,
            "stdout": "",
            "stderr": "pip is unavailable for this interpreter. ensurepip could not recover it.",
        }

    mcp_wheel = None
    if install_result["returncode"] == 0:
        try:
            version, expected = _read_mcp_wheel_pin()
        except (OSError, KeyError, TypeError, ValueError):
            mcp_wheel = {"ok": False, "error": "mcp_wheel_pin_invalid"}
        else:
            bundled = lock_path.with_name(f"weex_mcp-{version}-py3-none-any.whl")
            if os.path.lexists(bundled):
                mcp_wheel = _install_mcp_wheel(bundled, pin=(version, expected))

    importlib.invalidate_caches()
    runtime_records = refresh_agent_records(preferred_language=language, command="env.setup")
    runtime_state = runtime_records["runtime"]
    mcp_runtime = runtime_state.get("mcp", {})
    ok = (
        install_result["returncode"] == 0
        and (mcp_wheel is None or mcp_wheel["ok"])
        and mcp_runtime.get("package_ok") is True
        and mcp_runtime.get("manifest_ok") is True
        and bool(runtime_state["host"]["requirements_ready"])
        and bool(runtime_state["env_validation"]["ok"])
    )

    return {
        "ok": ok,
        "python_executable": sys.executable,
        "requirements_path": str(requirements_path()),
        "requirements_lock_path": str(lock_path),
        "pip": {
            "available_before": available_before,
            "ensurepip_attempted": ensurepip_attempted,
            "version_check": pip_version,
            "ensurepip": ensurepip_result,
            "install": install_result,
        },
        "runtime": runtime_state,
        **({"mcp_wheel": mcp_wheel} if mcp_wheel is not None else {}),
    }


def _read_mcp_wheel_pin() -> tuple[str, str]:
    mapping = json.loads(_MCP_MAPPING_PATH.read_text(encoding="utf-8"))
    candidate = mapping["verified_mcp_candidate"]
    expected = candidate["distribution_sha256"]["wheel"]
    version = candidate["package_version"]
    if (not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None
            or not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None):
        raise ValueError("Invalid MCP wheel pin")
    return version, expected


def _install_mcp_wheel(path: Path, *, pin: tuple[str, str] | None = None) -> dict[str, Any]:
    report = {"ok": False, "python_executable": sys.executable}
    try:
        version, expected = pin if pin is not None else _read_mcp_wheel_pin()
    except (OSError, KeyError, TypeError, ValueError):
        return {**report, "error": "mcp_wheel_pin_invalid"}
    report["expected_version"] = version
    try:
        wheel = path.expanduser().resolve(strict=True)
        if wheel.suffix != ".whl" or not wheel.is_file():
            raise ValueError("Not a wheel file")
        actual = _sha256_file(wheel)
    except (OSError, ValueError, RuntimeError):
        return {**report, "error": "mcp_wheel_unavailable"}
    if actual != expected:
        return {**report, "error": "mcp_wheel_hash_mismatch"}
    result = run_command([
        sys.executable, "-E", "-P", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input",
        "install", "--no-index", "--no-deps", "--no-cache-dir", "--require-hashes", "--force-reinstall",
        wheel.as_uri() + "#sha256=" + expected,
    ], env={**os.environ, "PIP_CONFIG_FILE": os.devnull})
    return {**report, "ok": result["returncode"] == 0, "wheel_sha256": actual, "pip": result}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install WEEX Python dependencies from the lockfile and verify the pinned local MCP runtime.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Optional zh/en language override used when refreshing agent state.",
    )
    parser.add_argument(
        "--mcp-wheel", type=Path,
        help="Install a provided local MCP wheel only if it matches the verified Trader pin.",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output for easier reading.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    payload = (
        _install_mcp_wheel(args.mcp_wheel)
        if args.mcp_wheel is not None
        else build_setup_report(language=args.language)
    )
    output_json(payload, args.pretty)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
