#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import weex_runtime_setup as runtime_setup  # noqa: E402


class RuntimeSetupTests(unittest.TestCase):
    def test_source_only_full_setup_requires_the_verified_mcp_even_without_a_bundle(self) -> None:
        command_ok = {"returncode": 0, "stdout": "", "stderr": ""}
        for package_ok, manifest_ok in ((False, False), (True, False), (True, True)):
            with self.subTest(package_ok=package_ok, manifest_ok=manifest_ok), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                runtime = {
                    "host": {"requirements_ready": True}, "env_validation": {"ok": True},
                    "mcp": {"package_ok": package_ok, "manifest_ok": manifest_ok,
                            "action_required": None if manifest_ok else "install_verified_mcp_candidate"},
                }
                stream = io.StringIO()
                with (
                    mock.patch.object(runtime_setup, "requirements_lock_path", return_value=root / "requirements.lock"),
                    mock.patch.object(runtime_setup, "_read_mcp_wheel_pin", return_value=("0.3.20", "a" * 64)),
                    mock.patch.object(runtime_setup, "run_command", return_value=command_ok) as run,
                    mock.patch.object(runtime_setup, "_install_mcp_wheel") as install_wheel,
                    mock.patch.object(runtime_setup, "refresh_agent_records", return_value={"runtime": runtime}),
                    mock.patch.object(sys, "stdout", stream),
                ):
                    exit_code = runtime_setup.main([])
                report = json.loads(stream.getvalue())
                self.assertEqual(exit_code, 0 if package_ok and manifest_ok else 1)
                self.assertEqual(report["runtime"]["mcp"], runtime["mcp"])
                self.assertEqual(run.call_count, 2)
                install_wheel.assert_not_called()

    def test_build_setup_report_installs_locked_requirements_with_current_interpreter(self) -> None:
        completed = [
            mock.Mock(returncode=0, stdout="pip 24.0", stderr=""),
            mock.Mock(returncode=0, stdout="installed", stderr=""),
        ]
        runtime_state = {
            "host": {
                "requirements_ready": True,
                "missing_modules": [],
            },
            "env_validation": {
                "ok": True,
                "issues": [],
            },
            "mcp": {
                "installed": True,
                "version": "0.3.20",
                "expected_version": "0.3.20",
                "package_ok": True,
                "manifest_ok": True,
                "runtime_profile": "embedded",
                "trade_enabled": False,
                "manifest_version": 2,
                "tool_contract_version": "2",
                "manifest_digest": f"sha256:{'a' * 64}",
                "boundary_manifest_digest": f"sha256:{'b' * 64}",
                "boundary_contract_digest": f"sha256:{'c' * 64}",
                "private_read_ready": False,
                "mutation_ready": False,
                "runtime_action_required": [],
                "action_required": None,
            },
        }

        with mock.patch.object(runtime_setup.subprocess, "run", side_effect=completed) as run_mock:
            with mock.patch.object(
                runtime_setup,
                "refresh_agent_records",
                return_value={"runtime": runtime_state},
            ) as refresh_mock:
                report = runtime_setup.build_setup_report(language="zh")

        self.assertTrue(report["ok"])
        self.assertFalse(report["pip"]["ensurepip_attempted"])
        self.assertEqual(report["pip"]["install"]["returncode"], 0)
        self.assertEqual(report["runtime"]["mcp"], runtime_state["mcp"])
        refresh_mock.assert_called_once_with(preferred_language="zh", command="env.setup")

        commands = [call.args[0] for call in run_mock.call_args_list]
        self.assertEqual(commands[0], [sys.executable, "-m", "pip", "--version"])
        self.assertEqual(
            commands[1],
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--require-hashes",
                "-r",
                str(runtime_setup.requirements_lock_path()),
            ],
        )
        serialized_commands = json.dumps(commands)
        self.assertNotIn("weex-mcp", serialized_commands)
        self.assertNotIn("artifact", serialized_commands)

    def test_build_setup_report_bootstraps_ensurepip_when_pip_is_missing(self) -> None:
        completed = [
            mock.Mock(returncode=1, stdout="", stderr="missing pip"),
            mock.Mock(returncode=0, stdout="ensurepip ok", stderr=""),
            mock.Mock(returncode=0, stdout="pip 24.0", stderr=""),
            mock.Mock(returncode=0, stdout="installed", stderr=""),
        ]
        runtime_state = {
            "host": {
                "requirements_ready": True,
                "missing_modules": [],
            },
            "env_validation": {
                "ok": True,
                "issues": [],
            },
            "mcp": {"package_ok": True, "manifest_ok": True},
        }

        with mock.patch.object(runtime_setup.subprocess, "run", side_effect=completed) as run_mock:
            with mock.patch.object(
                runtime_setup,
                "refresh_agent_records",
                return_value={"runtime": runtime_state},
            ):
                report = runtime_setup.build_setup_report(language=None)

        self.assertTrue(report["ok"])
        self.assertTrue(report["pip"]["ensurepip_attempted"])
        self.assertEqual(report["pip"]["ensurepip"]["returncode"], 0)

        commands = [call.args[0] for call in run_mock.call_args_list]
        self.assertEqual(commands[0], [sys.executable, "-m", "pip", "--version"])
        self.assertEqual(commands[1], [sys.executable, "-m", "ensurepip", "--upgrade"])
        self.assertEqual(commands[2], [sys.executable, "-m", "pip", "--version"])

    def test_build_setup_report_fails_when_runtime_validation_stays_invalid(self) -> None:
        completed = [
            mock.Mock(returncode=0, stdout="pip 24.0", stderr=""),
            mock.Mock(returncode=0, stdout="installed", stderr=""),
        ]
        runtime_state = {
            "host": {
                "requirements_ready": True,
                "missing_modules": [],
            },
            "env_validation": {
                "ok": False,
                "issues": ["WEEX_API_TIMEOUT must be a positive number of seconds; got 'abc'."],
            },
            "mcp": {"package_ok": True, "manifest_ok": True},
        }

        with mock.patch.object(runtime_setup.subprocess, "run", side_effect=completed):
            with mock.patch.object(
                runtime_setup,
                "refresh_agent_records",
                return_value={"runtime": runtime_state},
            ):
                report = runtime_setup.build_setup_report(language="en")

        self.assertFalse(report["ok"])
        self.assertEqual(report["runtime"]["env_validation"]["issues"], runtime_state["env_validation"]["issues"])

    def test_local_mcp_wheel_installs_only_if_its_hash_matches_the_skill_pin(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            wheel = directory / "weex_mcp-0.3.4-py3-none-any.whl"
            mapping = directory / "mapping.json"
            approved = b"synthetic local candidate"
            digest = hashlib.sha256(approved).hexdigest()
            mapping.write_text(json.dumps({"verified_mcp_candidate": {
                "package_version": "0.3.4", "distribution_sha256": {"wheel": digest},
            }}), encoding="utf-8")
            for data, expected in ((b"wrong wheel", 1), (approved, 0)):
                with self.subTest(expected=expected):
                    wheel.write_bytes(data)
                    stream = io.StringIO()
                    installed = {"returncode": 0, "stdout": "installed", "stderr": ""}
                    with (mock.patch.object(runtime_setup, "_MCP_MAPPING_PATH", mapping, create=True),
                          mock.patch.object(runtime_setup, "run_command", return_value=installed) as run,
                          mock.patch.object(sys, "stdout", stream)):
                        self.assertEqual(runtime_setup.main(["--mcp-wheel", str(wheel)]), expected)
                    self.assertEqual(json.loads(stream.getvalue())["ok"], expected == 0)
                    if expected:
                        run.assert_not_called()
                    else:
                        argv = run.call_args.args[0]
                        self.assertEqual(argv[:5], [sys.executable, "-E", "-P", "-m", "pip"])
                        self.assertIn("--no-index", argv)
                        self.assertIn("--no-deps", argv)
                        self.assertIn("--force-reinstall", argv)
                        self.assertEqual(run.call_args.kwargs["env"]["PIP_CONFIG_FILE"], os.devnull)
                        self.assertIn("--require-hashes", argv)
                        self.assertEqual(argv[-1], wheel.resolve().as_uri() + "#sha256=" + digest)

    def test_default_setup_installs_only_the_pinned_bundled_wheel_before_refresh(self) -> None:
        base_state = {"host": {"requirements_ready": True}, "env_validation": {"ok": True}}
        ok = {"returncode": 0, "stdout": "", "stderr": ""}
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            lock = directory / "requirements.lock"
            mapping = directory / "mapping.json"
            approved = b"synthetic local candidate"
            digest = hashlib.sha256(approved).hexdigest()
            mapping.write_text(json.dumps({"verified_mcp_candidate": {
                "package_version": "0.3.4", "distribution_sha256": {"wheel": digest},
            }}), encoding="utf-8")
            wheel = directory / "weex_mcp-0.3.4-py3-none-any.whl"
            for data, manifest_ok, expected_installs in ((approved, True, 3), (b"wrong", False, 2), (approved, False, 3)):
                with self.subTest(expected_installs=expected_installs, manifest_ok=manifest_ok):
                    state = {**base_state, "mcp": {"package_ok": True, "manifest_ok": manifest_ok}}
                    wheel.write_bytes(data)
                    with (mock.patch.object(runtime_setup, "_MCP_MAPPING_PATH", mapping),
                          mock.patch.object(runtime_setup, "requirements_lock_path", return_value=lock),
                          mock.patch.object(runtime_setup, "run_command", return_value=ok) as run,
                          mock.patch.object(runtime_setup, "refresh_agent_records",
                                            side_effect=lambda **_: self._refreshed_after_commands(
                                                run, expected_installs, state
                                            ))):
                        report = runtime_setup.build_setup_report()
                    self.assertEqual(run.call_count, expected_installs)
                    self.assertEqual(report["ok"], manifest_ok)
                    if data == approved:
                        self.assertEqual(run.call_args.args[0][-1], wheel.resolve().as_uri() + "#sha256=" + digest)
                    else:
                        self.assertEqual(report["mcp_wheel"]["error"], "mcp_wheel_hash_mismatch")

    def _refreshed_after_commands(self, run, expected_installs, state):
        self.assertEqual(run.call_count, expected_installs)
        return {"runtime": state}

    def test_main_pretty_prints_json(self) -> None:
        payload = {
            "ok": True,
            "python_executable": "/tmp/python",
            "requirements_path": "/tmp/requirements.txt",
            "pip": {
                "available_before": True,
                "ensurepip_attempted": False,
                "version_check": {"returncode": 0},
                "ensurepip": None,
                "install": {"returncode": 0},
            },
            "runtime": {
                "host": {
                    "requirements_ready": True,
                    "missing_modules": [],
                },
                "env_validation": {
                    "ok": True,
                    "issues": [],
                },
            },
        }

        with mock.patch.object(runtime_setup, "build_setup_report", return_value=payload):
            stream = io.StringIO()
            with mock.patch.object(sys, "stdout", stream):
                exit_code = runtime_setup.main(["--pretty"])

        self.assertEqual(exit_code, 0)
        rendered = json.loads(stream.getvalue())
        self.assertTrue(rendered["ok"])
        self.assertEqual(rendered["python_executable"], "/tmp/python")


if __name__ == "__main__":
    unittest.main()
