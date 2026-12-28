#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import types
import unittest
import json
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


class EntryPointTests(unittest.TestCase):
    def write_shell_script(self, path: Path, content: str) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        path.chmod(0o755)

    def run_command(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.setdefault("WEEX_SKIP_DEFAULT_DISCOVERY_SELFTEST", "0")
        return subprocess.run(
            [sys.executable, *args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def run_script_without_cryptography(self, script_name: str, *script_args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.setdefault("WEEX_SKIP_DEFAULT_DISCOVERY_SELFTEST", "0")
        harness = """
import builtins
import os
import runpy
import sys

real_import = builtins.__import__

def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "cryptography" or name.startswith("cryptography."):
        exc = ModuleNotFoundError("No module named 'cryptography'")
        exc.name = "cryptography"
        raise exc
    return real_import(name, globals, locals, fromlist, level)

builtins.__import__ = fake_import
script_path = sys.argv[1]
sys.path.insert(0, os.path.dirname(script_path))
sys.argv = sys.argv[1:]
runpy.run_path(script_path, run_name="__main__")
"""
        return subprocess.run(
            [sys.executable, "-c", harness, str(SCRIPTS / script_name), *script_args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_profile_manager_help_works_without_gui_runtime(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_profile_manager_en.py"), "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage:", completed.stdout)
        self.assertIn("Run without arguments", completed.stdout)

    def test_profile_manager_reports_startup_failure_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "weex_profile_manager_zh.py")],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        combined = f"{completed.stdout}\n{completed.stderr}"
        self.assertNotEqual(completed.returncode, 0)
        self.assertNotIn("Traceback", combined)

    def test_vault_manager_reports_startup_failure_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "weex_vault_manager_app.py"),
                    "--language",
                    "zh",
                    "--requested-action",
                    "status",
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        combined = f"{completed.stdout}\n{completed.stderr}"
        self.assertNotEqual(completed.returncode, 0)
        self.assertNotIn("Traceback", combined)

    def test_gui_bootstrap_help_works_without_gui_runtime(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_gui_bootstrap.py"), "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage:", completed.stdout)
        self.assertIn("managed Python runtime", completed.stdout)

    def test_doctor_help_works_without_gui_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "weex_doctor.py"), "--help"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage:", completed.stdout)
        self.assertIn("runtime problems", completed.stdout)

    def test_doctor_gui_help_works_without_gui_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "weex_doctor.py"), "gui", "--help"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Inspect the current Python runtime", completed.stdout)
        self.assertIn("required managed GUI runtime", completed.stdout)
        self.assertIn("--fix", completed.stdout)

    def test_runtime_setup_help_works_without_profile_runtime(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_runtime_setup.py"), "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Install WEEX Python dependencies", completed.stdout)
        self.assertIn("--pretty", completed.stdout)

    def test_trade_guard_help_works_without_sibling_analysis_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            skill_root = Path(tempdir) / "weex-trader-skill"
            scripts_dir = skill_root / "scripts"
            scripts_dir.mkdir(parents=True)
            for path in SCRIPTS.glob("*.py"):
                scripts_dir.joinpath(path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

            completed = subprocess.run(
                [sys.executable, str(scripts_dir / "weex_trade_guard.py"), "--help"],
                cwd=skill_root,
                env=os.environ.copy(),
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Preview risk before placing an order", completed.stdout)
        self.assertIn("account-scan", completed.stdout)

    def test_auto_vault_entrypoint_uses_cached_language(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            (Path(tempdir) / "agent-init.json").write_text(
                json.dumps(
                    {
                        "language": {
                            "preferred": "zh",
                            "source": "explicit",
                        }
                    }
                ),
                encoding="utf-8",
            )

            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "weex_vault.py"), "--help"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("应用保险库", completed.stdout)

    def test_auto_vault_entrypoint_defaults_to_english_when_cache_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            env["WEEX_PROFILE_LANG"] = "zh"

            completed = subprocess.run(
                [sys.executable, str(SCRIPTS / "weex_vault.py"), "--help"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Manage the WEEX application vault", completed.stdout)

    def test_linux_profile_wizard_falls_back_to_python_when_python3_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            temp_path = Path(tempdir)
            config_home = temp_path / "config"
            config_home.mkdir()
            (config_home / "agent-init.json").write_text(
                json.dumps({"language": {"preferred": "zh", "source": "explicit"}}),
                encoding="utf-8",
            )

            script_dir = temp_path / "scripts"
            script_dir.mkdir()
            wrapper_path = script_dir / "weex_linux_profile_wizard.sh"
            self.write_shell_script(
                wrapper_path,
                (SCRIPTS / "weex_linux_profile_wizard.sh").read_text(encoding="utf-8"),
            )
            self.write_shell_script(script_dir / "weex_linux_profile_wizard_en.sh", "#!/usr/bin/env bash\nprintf 'en'\n")
            self.write_shell_script(script_dir / "weex_linux_profile_wizard_zh.sh", "#!/usr/bin/env bash\nprintf 'zh'\n")

            fake_bin = temp_path / "fake-bin"
            fake_bin.mkdir()
            self.write_shell_script(fake_bin / "python3", "#!/usr/bin/env bash\nexit 127\n")
            self.write_shell_script(fake_bin / "python", f"#!/usr/bin/env bash\nexec {sys.executable} \"$@\"\n")

            completed = subprocess.run(
                [
                    "bash",
                    "-lc",
                    'export WEEX_TRADER_SKILL_HOME="$PWD/config"; '
                    'export PATH="$PWD/fake-bin:$PATH"; '
                    "./scripts/weex_linux_profile_wizard.sh",
                ],
                cwd=temp_path,
                env=os.environ.copy(),
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "zh")

    @unittest.skipUnless(os.name == "posix", "requires POSIX bash process control")
    def test_linux_profile_wizard_stops_at_end_of_input(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            work = Path(tempdir)
            fake_bin = work / "bin"
            fake_bin.mkdir()
            self.write_shell_script(fake_bin / "uname", "#!/usr/bin/env bash\nprintf 'Linux\n'\n")
            for name in ("weex_linux_profile_wizard_en.sh", "weex_linux_profile_wizard_common.sh"):
                self.write_shell_script(work / name, (SCRIPTS / name).read_text(encoding="utf-8"))
            (work / "weex_vault_en.py").write_text("print('{\"action_required\": null}')\n", encoding="utf-8")
            (work / "weex_profiles_en.py").write_text("print('profile save was invoked')\n", encoding="utf-8")
            env = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                       WEEX_TRADER_SKILL_HOME=str(work / "unused-config"))

            for field, inputs in (
                ("profile name", ""),
                ("description", "fixture\n"),
                ("contract URL", "fixture\n\n"),
                ("spot URL", "fixture\n\n\n"),
                ("set default", "fixture\n\n\n\n"),
            ):
                with self.subTest(field=field), subprocess.Popen(
                    ["bash", str(work / "weex_linux_profile_wizard_en.sh")],
                    env=env, cwd=work, text=True, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                ) as proc:
                    try:
                        stdout, stderr = proc.communicate(inputs, timeout=2)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate()
                        self.fail("wizard did not stop at end of input")
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(stderr.strip(), "Error: Input ended before profile setup was complete.")
                    self.assertNotIn("profile save was invoked", stdout)

    def test_default_unittest_command_discovers_repo_tests(self) -> None:
        if os.getenv("WEEX_SKIP_DEFAULT_DISCOVERY_SELFTEST") == "1":
            self.skipTest("avoid recursive default unittest self-check")

        env = os.environ.copy()
        env["WEEX_SKIP_DEFAULT_DISCOVERY_SELFTEST"] = "1"
        completed = subprocess.run(
            [sys.executable, "-m", "unittest", "-q"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        combined = f"{completed.stdout}\n{completed.stderr}"

        self.assertEqual(completed.returncode, 0, combined)
        self.assertNotIn("Ran 0 tests", combined)

    def test_profile_manager_reports_missing_runtime_dependency(self) -> None:
        import weex_profile_manager_app as app

        fake_tk = types.ModuleType("tkinter")
        fake_tk.TclError = RuntimeError
        fake_tk.Tk = object
        fake_font = types.ModuleType("tkinter.font")
        fake_messagebox = types.ModuleType("tkinter.messagebox")
        fake_ttk = types.ModuleType("tkinter.ttk")

        real_import = __import__

        def fake_import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
            if name == "weex_profile_store":
                exc = ModuleNotFoundError("No module named 'cryptography'")
                exc.name = "cryptography"
                raise exc
            return real_import(name, globals, locals, fromlist, level)

        previous_store_module = sys.modules.pop("weex_profile_store", None)
        with mock.patch.dict(
            sys.modules,
            {
                "tkinter": fake_tk,
                "tkinter.font": fake_font,
                "tkinter.messagebox": fake_messagebox,
                "tkinter.ttk": fake_ttk,
            },
            clear=False,
        ):
            try:
                with mock.patch("builtins.__import__", side_effect=fake_import):
                    with self.assertRaises(SystemExit) as exc_info:
                        app._load_runtime_dependencies("en")
            finally:
                if previous_store_module is not None:
                    sys.modules["weex_profile_store"] = previous_store_module

        message = str(exc_info.exception)
        self.assertIn("cryptography", message)
        self.assertIn("scripts/weex_profiles.py", message)

    def test_public_spot_cli_still_lists_endpoints_without_profile_runtime(self) -> None:
        completed = self.run_script_without_cryptography("weex_spot_api.py", "list-endpoints", "--pretty")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('"count"', completed.stdout)
        self.assertIn('"endpoints"', completed.stdout)

    def test_public_contract_cli_still_lists_endpoints_without_profile_runtime(self) -> None:
        completed = self.run_script_without_cryptography("weex_contract_api.py", "list-endpoints", "--pretty")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('"count"', completed.stdout)
        self.assertIn('"endpoints"', completed.stdout)

    def test_private_contract_cli_reports_preflight_error_when_cryptography_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            previous_home = os.environ.get("WEEX_TRADER_SKILL_HOME")
            os.environ["WEEX_TRADER_SKILL_HOME"] = tempdir
            try:
                completed = self.run_script_without_cryptography(
                    "weex_contract_api.py",
                    "place-order",
                    "--symbol",
                    "BTCUSDT",
                    "--side",
                    "BUY",
                    "--position-side",
                    "LONG",
                    "--type",
                    "MARKET",
                    "--quantity",
                    "0.001",
                    "--dry-run",
                )
            finally:
                if previous_home is None:
                    os.environ.pop("WEEX_TRADER_SKILL_HOME", None)
                else:
                    os.environ["WEEX_TRADER_SKILL_HOME"] = previous_home

        combined = f"{completed.stdout}\n{completed.stderr}"
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Private WEEX command preflight failed", combined)
        self.assertIn("cryptography", combined)
        self.assertNotIn("Traceback", combined)

    def test_private_contract_cli_reports_invalid_timeout_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            env["WEEX_API_TIMEOUT"] = "abc"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "weex_contract_api.py"),
                    "place-order",
                    "--symbol",
                    "BTCUSDT",
                    "--side",
                    "BUY",
                    "--position-side",
                    "LONG",
                    "--type",
                    "MARKET",
                    "--quantity",
                    "0.001",
                    "--dry-run",
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        combined = f"{completed.stdout}\n{completed.stderr}"
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Private WEEX command preflight failed", combined)
        self.assertIn("WEEX_API_TIMEOUT", combined)
        self.assertNotIn("Traceback", combined)

    def test_contract_private_command_runs_runtime_preflight_before_profile_lookup(self) -> None:
        import weex_contract_api as contract

        args = types.SimpleNamespace(command="place-order", profile=None, base_url=None, timeout=None)
        parser = mock.Mock()
        parser.parse_args.return_value = args

        with mock.patch.object(contract, "build_parser", return_value=parser):
            with mock.patch.object(contract, "refresh_agent_records"):
                with mock.patch.object(
                    contract,
                    "ensure_private_runtime_ready",
                    side_effect=contract.RuntimePreflightError("bad runtime"),
                ) as preflight_mock:
                    with mock.patch.object(contract, "resolve_runtime_profile") as resolve_mock:
                        with self.assertRaises(SystemExit) as exc_info:
                            contract.main()

        self.assertEqual(str(exc_info.exception), "bad runtime")
        preflight_mock.assert_called_once_with(command="contract.place-order", auto_setup=True, language=None)
        resolve_mock.assert_not_called()

    def test_spot_private_command_runs_runtime_preflight_before_profile_lookup(self) -> None:
        import weex_spot_api as spot

        args = types.SimpleNamespace(command="place-order", profile=None, base_url=None, timeout=None)
        parser = mock.Mock()
        parser.parse_args.return_value = args

        with mock.patch.object(spot, "build_parser", return_value=parser):
            with mock.patch.object(spot, "refresh_agent_records"):
                with mock.patch.object(
                    spot,
                    "ensure_private_runtime_ready",
                    side_effect=spot.RuntimePreflightError("bad runtime"),
                ) as preflight_mock:
                    with mock.patch.object(spot, "resolve_runtime_profile") as resolve_mock:
                        with self.assertRaises(SystemExit) as exc_info:
                            spot.main()

        self.assertEqual(str(exc_info.exception), "bad runtime")
        preflight_mock.assert_called_once_with(command="spot.place-order", auto_setup=True, language=None)
        resolve_mock.assert_not_called()

    def test_private_dry_runs_use_metadata_without_startup_side_effects(self) -> None:
        import weex_contract_api as contract
        import weex_profile_store as profiles
        import weex_spot_api as spot

        for module, client, endpoint, base in (
            (contract, contract.WeexContractClient, "account.get_account_balance", "https://offline-contract.weex.tech"),
            (spot, spot.WeexSpotClient, "spot.account.get_account_balance", "https://offline-spot.weex.tech"),
        ):
            with self.subTest(endpoint=endpoint), tempfile.TemporaryDirectory() as tempdir:
                config = Path(tempdir)
                meta = config / "profiles.meta.json"
                meta.write_text(json.dumps({
                    "version": 1, "default_profile_id": "fixture-1", "profiles": {"fixture-1": {
                        "id": "fixture-1", "name": "fixture", "spot_base_url": "https://offline-spot.weex.tech",
                        "contract_base_url": "https://offline-contract.weex.tech",
                    }},
                }), encoding="utf-8")

                def describe(active_client, selected_endpoint, *, query, body):
                    return {"method": selected_endpoint.method, "url": active_client.base_url + selected_endpoint.path,
                            "headers": {"ACCESS-SIGN": "***"}, "query": query, "body": body}

                stream = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"WEEX_TRADER_SKILL_HOME": str(config)}, clear=True),
                    mock.patch.object(sys, "argv", ["fixture", "--profile", "fixture", "call", "--endpoint", endpoint, "--dry-run"]),
                    mock.patch.object(module, "refresh_agent_records") as refresh,
                    mock.patch.object(module, "ensure_private_runtime_ready") as preflight,
                    mock.patch.object(profiles, "vault_status", side_effect=AssertionError("dry-run must not inspect Vault")) as vault,
                    mock.patch.object(profiles, "load_profile_credentials", side_effect=AssertionError("dry-run must not load credentials")) as credentials,
                    mock.patch.object(client, "describe_request", autospec=True, side_effect=describe) as descriptor,
                    mock.patch.object(client, "read_endpoint", side_effect=AssertionError("dry-run must not send")),
                    contextlib.redirect_stdout(stream),
                ):
                    self.assertEqual(module.main(), 0)
                payload = json.loads(stream.getvalue())
                self.assertIs(payload["dry_run"], True)
                self.assertTrue(payload["url"].startswith(base + "/"))
                self.assertEqual(set(config.iterdir()), {meta})
                refresh.assert_not_called()
                vault.assert_not_called()
                credentials.assert_not_called()
                descriptor.assert_called_once()
                self.assertTrue(all(call.kwargs.get("auto_setup") is False for call in preflight.mock_calls))

    def test_auto_trade_migration_status_missing_state_does_not_initialize(self) -> None:
        import weex_auto_trade as auto

        with tempfile.TemporaryDirectory() as tempdir:
            config_home = Path(tempdir) / "uninitialized"
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"WEEX_TRADER_SKILL_HOME": str(config_home)}),
                mock.patch.object(auto, "_load_input") as load_input,
                mock.patch.object(auto, "_load_profile_resolver") as profile_resolver,
                mock.patch.object(auto.AutoTradeState, "initialize") as initialize,
                contextlib.redirect_stdout(stdout),
            ):
                exit_code = auto.main(["migration-status"])

            self.assertEqual(exit_code, 0)
            self.assertEqual(
                json.loads(stdout.getvalue()),
                {
                    "ok": True,
                    "status": "NOT_INITIALIZED",
                    "user_version": None,
                    "target_version": 6,
                },
            )
            load_input.assert_not_called()
            profile_resolver.assert_not_called()
            initialize.assert_not_called()
            self.assertFalse(config_home.exists())

    def test_auto_trade_migrate_state_calls_state_migration_directly(self) -> None:
        import weex_auto_trade as auto

        with tempfile.TemporaryDirectory() as tempdir:
            expected = {
                "ok": True,
                "status": "STATE_MIGRATED",
                "user_version": 6,
                "target_version": 6,
                "previous_version": 5,
                "snapshot_id": "snap_" + "1" * 32,
            }
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"WEEX_TRADER_SKILL_HOME": tempdir}),
                mock.patch.object(auto, "_load_input") as load_input,
                mock.patch.object(auto, "_load_profile_resolver") as profile_resolver,
                mock.patch.object(auto.AutoTradeState, "initialize") as initialize,
                mock.patch.object(
                    auto.AutoTradeState, "migrate_state", create=True, return_value=expected,
                ) as migrate,
                contextlib.redirect_stdout(stdout),
            ):
                exit_code = auto.main(["migrate-state", "--pretty"])

            self.assertEqual(exit_code, 0)
            self.assertEqual(json.loads(stdout.getvalue()), expected)
            load_input.assert_not_called()
            profile_resolver.assert_not_called()
            initialize.assert_not_called()
            migrate.assert_called_once_with()

    def test_contract_describe_request_rejects_body_for_get(self) -> None:
        import weex_contract_api as contract

        endpoint = next(ep for ep in contract.ENDPOINTS.values() if ep.method == "GET" and not ep.auth)
        client = contract.WeexContractClient(
            base_url=contract.DEFAULT_BASE_URL,
            timeout=contract.DEFAULT_TIMEOUT,
            locale=contract.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
        )

        with self.assertRaises(SystemExit) as exc_info:
            client.describe_request(endpoint, query={}, body={"symbol": "BTCUSDT"})

        self.assertEqual(str(exc_info.exception), contract.GET_BODY_UNSUPPORTED_MESSAGE)

    def test_contract_client_rejects_payload_in_wrong_documented_transport(self) -> None:
        import weex_contract_api as contract

        client = contract.WeexContractClient(
            base_url=contract.DEFAULT_BASE_URL,
            timeout=contract.DEFAULT_TIMEOUT,
            locale=contract.DEFAULT_LOCALE,
            api_key="api-key",
            api_secret="api-secret",
            api_passphrase="passphrase",
            mcp_trade_facade=mock.Mock(),
        )
        client.mcp_trade_facade.describe.side_effect = contract.McpTradeCompatibilityError(
            "request_transport_mismatch",
            "The legacy Trade endpoint request transport does not match.",
        )
        with self.assertRaisesRegex(SystemExit, "transport"):
            client.describe_request(
                contract.ENDPOINTS["transaction.cancel_order"],
                query={},
                body={"orderId": 1},
            )
        with self.assertRaisesRegex(SystemExit, "transport"):
            client.describe_request(
                contract.ENDPOINTS["transaction.cancel_orders_batch"],
                query={"orderIdList": [1]},
                body={},
            )

    def test_contract_user_data_post_is_read_only_and_does_not_require_trade_confirmation(self) -> None:
        import weex_contract_api as contract

        endpoint = contract.ENDPOINTS["account.get_contract_bills"]
        self.assertEqual(endpoint.permission, "USER_DATA")
        self.assertFalse(endpoint.mutating)

    def test_contract_doc_suffix_lookup_rejects_ambiguous_matches(self) -> None:
        import weex_contract_api as contract

        endpoints = {
            "live": types.SimpleNamespace(
                key="live",
                doc_url="https://www.weex.com/api-doc/contract/Transaction_API/PlaceOrder",
            ),
            "demo": types.SimpleNamespace(
                key="demo",
                doc_url="https://www.weex.com/api-doc/contract/demo/PlaceOrder",
            ),
        }
        with mock.patch.object(contract, "ENDPOINTS", endpoints):
            with self.assertRaisesRegex(SystemExit, "Ambiguous"):
                contract.find_endpoint_key_by_doc_suffix("PlaceOrder")

    def test_contract_demo_order_dry_run_uses_sim_path_and_environment(self) -> None:
        import weex_contract_api as contract

        client = contract.WeexContractClient(
            base_url="https://stg-api-contract.weex.tech",
            timeout=contract.DEFAULT_TIMEOUT,
            locale=contract.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            mcp_trade_facade=mock.Mock(),
        )
        body = {
            "symbol": "BTCSUSDT",
            "side": "BUY",
            "positionSide": "LONG",
            "type": "LIMIT",
            "timeInForce": "GTC",
            "quantity": 0.01,
            "price": "69000",
            "newClientOrderId": "demo-order-1",
            "TpWorkingType": "CONTRACT_PRICE",
            "SlWorkingType": "MARK_PRICE",
        }
        wire_body = {**body, "quantity": "0.01"}
        client.mcp_trade_facade.describe.return_value = {
            "method": "POST",
            "url": "https://stg-api-contract.weex.tech/capi/v3/sim/order",
            "headers": {
                "ACCESS-SIGN": "***",
                "ACCESS-TIMESTAMP": "<generated-at-send>",
            },
            "query": {},
            "body": wire_body,
            "_meta": {"request_description_version": 1},
        }

        stdout = io.StringIO()
        with mock.patch.object(contract, "resolve_language", return_value="zh", create=True):
            with contextlib.redirect_stdout(stdout):
                exit_code = contract.execute_endpoint(
                    client=client,
                    endpoint_key="sim.transaction.place_order",
                    query={},
                    body=body,
                    dry_run=True,
                    confirm_live=False,
                    confirm_demo=True,
                    trading_mode="demo",
                    pretty=False,
                )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["url"].endswith("/capi/v3/sim/order"))
        self.assertEqual(payload["endpoint"], "sim.transaction.place_order")
        self.assertEqual(payload["body"], wire_body)
        self.assertNotIn("_meta", payload)
        self.assertEqual(payload["environment"]["trading_mode"], "demo")
        self.assertFalse(payload["environment"]["uses_real_funds"])
        self.assertEqual(
            payload["environment"]["notice"],
            "This operation targets WEEX futures demo mode.",
        )
        self.assertEqual(payload["user_environment_prefix"], "当前交易环境：模拟盘")
        self.assertNotIn("account environment", payload["environment"]["notice"])
        self.assertEqual(payload["headers"]["ACCESS-SIGN"], "***")
        self.assertEqual(
            payload["headers"]["ACCESS-TIMESTAMP"],
            "<generated-at-send>",
        )
        client.mcp_trade_facade.describe.assert_called_once()
        client.mcp_trade_facade.preview.assert_not_called()

    def test_public_dry_run_displays_only_the_mcp_described_query(self) -> None:
        import weex_contract_api as contract
        import weex_spot_api as spot

        cases = (
            (
                contract,
                "market.get_recent_trades",
                "https://api-contract.weex.com/capi/v3/market/trades",
                {"symbol": "btcusdt", "limit": 10},
                {"symbol": "BTCUSDT", "limit": "10"},
                {"confirm_demo": False, "trading_mode": "live"},
            ),
            (
                spot,
                "spot.market.get_ticker_info",
                "https://api-spot.weex.com/api/v3/market/ticker/price",
                {"symbols": ["BTCUSDT", "ETHUSDT"]},
                {"symbols": '["BTCUSDT","ETHUSDT"]'},
                {},
            ),
        )
        for api, endpoint_key, url, caller_query, wire_query, extra in cases:
            with self.subTest(endpoint=endpoint_key):
                client = mock.Mock()
                client.describe_request.return_value = {
                    "method": "GET",
                    "url": url,
                    "headers": {"Accept": "application/json"},
                    "query": wire_query,
                    "body": {},
                    "_meta": {"request_description_version": 1},
                }
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    exit_code = api.execute_endpoint(
                        client=client,
                        endpoint_key=endpoint_key,
                        query=caller_query,
                        body={},
                        dry_run=True,
                        confirm_live=False,
                        pretty=False,
                        **extra,
                    )

                self.assertEqual(exit_code, 0)
                self.assertEqual(
                    json.loads(stdout.getvalue()),
                    {
                        "dry_run": True,
                        "endpoint": endpoint_key,
                        "method": "GET",
                        "url": url,
                        "headers": {"Accept": "application/json"},
                        "query": wire_query,
                        "body": {},
                    },
                )
                client.describe_request.assert_called_once_with(
                    api.ENDPOINTS[endpoint_key], query=caller_query, body={},
                )
                client.read_endpoint.assert_not_called()
                client.preview_trade_endpoint.assert_not_called()

    def test_contract_private_order_query_result_includes_environment_prefix(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        client.read_endpoint.return_value = {
            "ok": True,
            "status": 200,
            "data": {"orders": []},
        }

        stdout = io.StringIO()
        with mock.patch.object(contract, "resolve_language", return_value="zh", create=True):
            with contextlib.redirect_stdout(stdout):
                exit_code = contract.execute_endpoint(
                    client=client,
                    endpoint_key="transaction.get_order_history",
                    query={"limit": 10},
                    body={},
                    dry_run=False,
                    confirm_live=False,
                    confirm_demo=False,
                    trading_mode="live",
                    pretty=False,
                )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["environment"]["trading_mode"], "live")
        self.assertEqual(payload["user_environment_prefix"], "当前交易环境：真实盘")
        client.describe_request.assert_not_called()

    def test_contract_read_uses_explicit_mcp_facade_without_request_description(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        client.read_endpoint.return_value = {
            "ok": True,
            "status": 200,
            "data": {"serverTime": 123},
        }
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = contract.execute_endpoint(
                client=client,
                endpoint_key="market.get_server_time",
                query={},
                body={},
                dry_run=False,
                confirm_live=False,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertEqual(exit_code, 0)
        client.read_endpoint.assert_called_once_with(
            endpoint=contract.ENDPOINTS["market.get_server_time"],
            query={},
            body={},
        )
        client.describe_request.assert_not_called()
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {
                "endpoint": "market.get_server_time",
                "method": "GET",
                "path": "/capi/v3/market/time",
                "status": 200,
                "ok": True,
                "result": {"serverTime": 123},
            },
        )

    def test_mutation_cli_rejects_unconfirmable_route_override_before_preparing(self) -> None:
        import weex_contract_api as contract
        import weex_spot_api as spot

        override = "https://override.weex.tech"
        profile = types.SimpleNamespace(
            profile_id="stable-id", name="saved", spot_base_url=spot.DEFAULT_BASE_URL,
            contract_base_url=contract.DEFAULT_BASE_URL,
        )
        for module, key in (
            (spot, "spot.order.place_order"),
            (contract, "transaction.place_order"),
        ):
            for argv, should_dispatch in (
                (["--base-url", override, "call", "--endpoint", key], False),
                (["--base-url", override, "call", "--endpoint", key, "--dry-run"], True),
                (["--base-url", override, "ticker", "--symbol", "ETHUSDT"], True),
                (["--base-url", module.DEFAULT_BASE_URL, "call", "--endpoint", key], True),
            ):
                with (
                    self.subTest(module=module.__name__, argv=argv),
                    mock.patch.object(sys, "argv", [module.__file__, *argv]),
                    mock.patch.object(module, "refresh_agent_records"),
                    mock.patch.object(module, "ensure_private_runtime_ready"),
                    mock.patch.object(module, "resolve_runtime_profile", return_value=profile),
                    mock.patch.object(module, "cmd_call", return_value=0) as call,
                    mock.patch.object(module, "cmd_ticker", return_value=0) as ticker,
                ):
                    if not should_dispatch:
                        with self.assertRaisesRegex(SystemExit, "trade_route_override_unsupported"):
                            module.main()
                        call.assert_not_called()
                        ticker.assert_not_called()
                    else:
                        self.assertEqual(module.main(), 0)
                        self.assertEqual(call.call_count + ticker.call_count, 1)

    def test_equivalent_default_port_override_keeps_saved_trading_route(self) -> None:
        import weex_contract_api as contract
        import weex_spot_api as spot

        for module, route_field, settings_field, endpoint in (
            (spot, "spot_base_url", "spot_base_url", "spot.order.place_order"),
            (contract, "contract_base_url", "futures_base_url", "transaction.place_order"),
        ):
            for suffix, override_suffix in (("", ":443"), (":443", "")):
                saved_route = module.DEFAULT_BASE_URL + suffix
                profile = types.SimpleNamespace(
                    profile_id="stable-id", name="saved", spot_base_url=spot.DEFAULT_BASE_URL,
                    contract_base_url=contract.DEFAULT_BASE_URL,
                )
                setattr(profile, route_field, saved_route)
                argv = ["--base-url", module.DEFAULT_BASE_URL + override_suffix, "call", "--endpoint", endpoint]
                with (
                    self.subTest(module=module.__name__, saved_route=saved_route),
                    mock.patch.object(sys, "argv", [module.__file__, *argv]),
                    mock.patch.object(module, "refresh_agent_records"),
                    mock.patch.object(module, "ensure_private_runtime_ready"),
                    mock.patch.object(module, "resolve_runtime_profile", return_value=profile),
                    mock.patch.object(module, "cmd_call", return_value=0) as call,
                ):
                    self.assertEqual(module.main(), 0)
                    client = call.call_args.args[1]
                    self.assertEqual(client.base_url, saved_route)
                    self.assertEqual(getattr(client.mcp_trade_settings_factory(), settings_field), saved_route)

    def test_contract_write_prepares_then_confirms_the_saved_intent(self) -> None:
        import weex_contract_api as contract
        import weex_trade_guard as guard

        facade = mock.Mock()
        client = contract.WeexContractClient(
            base_url=contract.DEFAULT_BASE_URL,
            timeout=contract.DEFAULT_TIMEOUT,
            locale=contract.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            profile_name="main",
            mcp_trade_facade=facade,
        )
        risk_signature = "sha256:" + "1" * 64
        risk = {"symbol": "BTCUSDT", "quantity": "1"}
        facade.preview.return_value = {
            "ok": True,
            "summary": {"action": "place_order"},
            "risk": risk,
            "intent_id": "intent-f-1",
            "risk_signature": risk_signature,
            "expires_at": 10_000,
        }
        facade.confirm_intent.return_value = {
            "ok": True,
            "status": None,
            "data": {"orderId": "f-1", "status": "accepted"},
            "outcome": {
                "class": "accepted",
                "write_attempted": True,
                "action": "order",
            },
            "trade_status": "ACCEPTED",
            "review_required": False,
        }
        body = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "positionSide": "LONG",
            "type": "MARKET",
            "quantity": "1",
            "newClientOrderId": "client-1",
        }
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = contract.execute_endpoint(
                client=client,
                endpoint_key="transaction.place_order",
                query={},
                body=body,
                dry_run=False,
                confirm_live=False,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertEqual(exit_code, 0)
        facade.preview.assert_called_once_with(
            product="contract",
            endpoint=contract.ENDPOINTS["transaction.place_order"],
            query={},
            body=body,
        )
        facade.confirm.assert_not_called()
        facade.confirm_intent.assert_not_called()
        facade.describe.assert_not_called()
        preview = json.loads(stdout.getvalue())
        self.assertTrue(preview["confirmation_required"])
        self.assertEqual(preview["mutation_preview"]["risk"], risk)

        args = guard.build_parser().parse_args([
            "confirm-mutation", "--intent-id", preview["intent_id"],
            "--risk-signature", preview["risk_signature"],
            "--trading-mode", preview["trading_mode"], "--confirm-live",
        ])
        saved_intent = {
            "intent_id": "intent-f-1",
            "prepared_artifact_digest": risk_signature,
            "trading_mode": "live",
            "market": "futures",
            "profile_binding": {"profile_id": "profile-id", "profile_name": "main"},
        }
        stdout = io.StringIO()
        with (
            mock.patch.object(guard, "load_manual_intent", return_value=saved_intent),
            mock.patch.object(guard, "_build_contract_client", return_value=(contract, client)),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = guard.cmd_confirm_mutation(args, now_ms=200)

        self.assertEqual(exit_code, 0)
        facade.confirm_intent.assert_called_once_with(
            intent_id="intent-f-1", prepared_artifact_digest=risk_signature,
        )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["orderId"], "f-1")
        self.assertEqual(payload["outcome"]["class"], "accepted")
        self.assertTrue(payload["outcome"]["write_attempted"])

    def test_contract_lazy_mcp_mapping_failure_returns_stable_legacy_error(self) -> None:
        import weex_contract_api as contract

        client = contract.WeexContractClient(
            base_url=contract.DEFAULT_BASE_URL,
            timeout=contract.DEFAULT_TIMEOUT,
            locale=contract.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            mcp_read_settings_factory=lambda: (_ for _ in ()).throw(
                contract.McpReadCompatibilityError(
                    "mapping_invalid",
                    "The Trader MCP mapping is invalid.",
                )
            ),
        )

        response = client.read_endpoint(
            endpoint=contract.ENDPOINTS["market.get_server_time"],
            query={},
            body={},
        )

        self.assertEqual(
            response,
            {
                "ok": False,
                "status": None,
                "error": {
                    "code": "mapping_invalid",
                    "message": "The Trader MCP mapping is invalid.",
                },
            },
        )

    def test_contract_demo_endpoint_rejects_live_mode_before_preparing_request(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()

        with self.assertRaises(SystemExit) as exc_info:
            contract.execute_endpoint(
                client=client,
                endpoint_key="sim.transaction.place_order",
                query={},
                body={"newClientOrderId": "demo-order-1"},
                dry_run=True,
                confirm_live=True,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertIn("demo_endpoint_requires_demo_mode", str(exc_info.exception))
        client.describe_request.assert_not_called()

    def test_contract_rejects_mismatched_confirm_flag_for_demo_mutation(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()

        with self.assertRaises(SystemExit) as exc_info:
            contract.execute_endpoint(
                client=client,
                endpoint_key="sim.transaction.place_order",
                query={},
                body={"newClientOrderId": "demo-order-1"},
                dry_run=False,
                confirm_live=True,
                confirm_demo=False,
                trading_mode="demo",
                pretty=False,
            )

        self.assertIn("confirm_flag_mode_mismatch", str(exc_info.exception))
        client.describe_request.assert_not_called()

    def test_contract_rejects_generic_pending_order_for_directional_close(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        body = {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "positionSide": "LONG",
            "type": "TAKE_PROFIT_MARKET",
            "quantity": "0.0001",
            "triggerPrice": "100000",
            "clientAlgoId": "close-long-at-price",
        }

        with self.assertRaises(SystemExit) as exc_info:
            contract.execute_endpoint(
                client=client,
                endpoint_key="transaction.place_pending_order",
                query={},
                body=body,
                dry_run=True,
                confirm_live=False,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertIn("pending_close_requires_tp_sl", str(exc_info.exception))
        client.describe_request.assert_not_called()

    def test_contract_place_order_parser_accepts_post_only(self) -> None:
        import weex_contract_api as contract

        try:
            args = contract.build_parser().parse_args(
                [
                    "place-order",
                    "--symbol",
                    "BTCUSDT",
                    "--side",
                    "BUY",
                    "--position-side",
                    "LONG",
                    "--type",
                    "LIMIT",
                    "--quantity",
                    "0.01",
                    "--price",
                    "69000",
                    "--time-in-force",
                    "POST_ONLY",
                    "--dry-run",
                ]
            )
        except SystemExit as exc:
            self.fail(f"POST_ONLY should be accepted by the official contract order wrapper: {exc}")

        self.assertEqual(args.time_in_force, "POST_ONLY")

    def test_contract_raw_batch_rejects_more_than_five_orders_before_prepare(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        client.describe_request.return_value = {
            "method": "POST",
            "url": "https://api-contract.weex.com/capi/v3/batchOrders",
            "headers": {},
            "query": {},
            "body": {},
        }
        with self.assertRaises(SystemExit) as exc_info:
            contract.execute_endpoint(
                client=client,
                endpoint_key="transaction.place_orders_batch",
                query={},
                body={"batchOrders": [{"newClientOrderId": str(index)} for index in range(6)]},
                dry_run=True,
                confirm_live=False,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertIn("at most 5", str(exc_info.exception))
        client.describe_request.assert_not_called()

    def test_contract_raw_leverage_requires_at_least_one_leverage_field(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        client.describe_request.return_value = {
            "method": "POST",
            "url": "https://api-contract.weex.com/capi/v3/account/leverage",
            "headers": {},
            "query": {},
            "body": {},
        }
        with self.assertRaises(SystemExit) as exc_info:
            contract.execute_endpoint(
                client=client,
                endpoint_key="account.update_leverage_trade",
                query={},
                body={"symbol": "BTCUSDT"},
                dry_run=True,
                confirm_live=False,
                confirm_demo=False,
                trading_mode="live",
                pretty=False,
            )

        self.assertIn("at least one leverage", str(exc_info.exception).lower())
        client.describe_request.assert_not_called()

    def test_contract_raw_time_windows_reject_ranges_beyond_official_limits(self) -> None:
        import weex_contract_api as contract

        client = mock.Mock()
        client.describe_request.return_value = {
            "method": "GET",
            "url": "https://api-contract.weex.com/test",
            "headers": {},
            "query": {},
            "body": {},
        }
        eight_days_ms = 8 * 24 * 60 * 60 * 1000
        for endpoint_key in ("market.get_funding_rate_history", "transaction.get_trade_details"):
            with self.subTest(endpoint_key=endpoint_key):
                with self.assertRaises(SystemExit) as exc_info:
                    contract.execute_endpoint(
                        client=client,
                        endpoint_key=endpoint_key,
                        query={"startTime": 0, "endTime": eight_days_ms},
                        body={},
                        dry_run=True,
                        confirm_live=False,
                        confirm_demo=False,
                        trading_mode="live",
                        pretty=False,
                    )
                self.assertIn("7 days", str(exc_info.exception))

        client.describe_request.assert_not_called()

    def test_contract_live_place_order_routes_to_live_endpoint(self) -> None:
        import weex_contract_api as contract

        args = types.SimpleNamespace(
            symbol="BTCUSDT",
            side="BUY",
            position_side="LONG",
            order_type="LIMIT",
            quantity="0.01",
            price="69000",
            time_in_force="GTC",
            new_client_order_id="live-order-1",
            tp_trigger_price=None,
            sl_trigger_price=None,
            tp_working_type=None,
            sl_working_type=None,
            dry_run=True,
            confirm_live=True,
            confirm_demo=False,
            trading_mode="live",
            pretty=True,
        )

        with mock.patch.object(contract, "execute_endpoint", return_value=0) as execute_mock:
            exit_code = contract.cmd_place_order(args, client=object())

        self.assertEqual(exit_code, 0)
        call_kwargs = execute_mock.call_args.kwargs
        self.assertEqual(call_kwargs["endpoint_key"], "transaction.place_order")
        self.assertEqual(call_kwargs["trading_mode"], "live")
        self.assertTrue(call_kwargs["confirm_live"])
        self.assertFalse(call_kwargs["confirm_demo"])
        self.assertEqual(call_kwargs["body"]["symbol"], "BTCUSDT")

    def test_contract_demo_place_order_routes_to_sim_endpoint_maps_symbol_and_preserves_official_fields(self) -> None:
        import weex_contract_api as contract

        args = types.SimpleNamespace(
            symbol="BTCUSDT",
            side="BUY",
            position_side="LONG",
            order_type="LIMIT",
            quantity="0.01",
            price="69000",
            time_in_force="GTC",
            new_client_order_id="demo-order-1",
            tp_trigger_price="70000",
            sl_trigger_price="68000",
            tp_working_type="CONTRACT_PRICE",
            sl_working_type="MARK_PRICE",
            dry_run=True,
            confirm_live=False,
            confirm_demo=True,
            trading_mode="demo",
            pretty=True,
        )

        with mock.patch.object(contract, "execute_endpoint", return_value=0) as execute_mock:
            exit_code = contract.cmd_place_order(args, client=object())

        self.assertEqual(exit_code, 0)
        call_kwargs = execute_mock.call_args.kwargs
        self.assertEqual(call_kwargs["endpoint_key"], "sim.transaction.place_order")
        self.assertEqual(call_kwargs["trading_mode"], "demo")
        self.assertTrue(call_kwargs["confirm_demo"])
        self.assertFalse(call_kwargs["confirm_live"])
        self.assertEqual(call_kwargs["body"]["symbol"], "BTCSUSDT")
        self.assertEqual(call_kwargs["body"]["newClientOrderId"], "demo-order-1")
        self.assertEqual(call_kwargs["body"]["TpWorkingType"], "CONTRACT_PRICE")
        self.assertEqual(call_kwargs["body"]["SlWorkingType"], "MARK_PRICE")

    def test_contract_cancel_order_help_does_not_advertise_demo_flags(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_contract_api.py"), "cancel-order", "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--confirm-live", completed.stdout)
        self.assertNotIn("--confirm-demo", completed.stdout)
        self.assertNotIn("--trading-mode", completed.stdout)

    def test_trade_guard_tp_sl_help_states_demo_is_not_supported(self) -> None:
        preview = self.run_command(str(SCRIPTS / "weex_trade_guard.py"), "preview-tp-sl", "--help")
        confirm = self.run_command(str(SCRIPTS / "weex_trade_guard.py"), "confirm-tp-sl", "--help")

        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(confirm.returncode, 0, confirm.stderr)
        self.assertIn("real trading only", preview.stdout)
        self.assertIn("demo TP/SL is not supported", preview.stdout)
        self.assertIn("demo TP/SL is not supported", confirm.stdout)

    def test_spot_describe_request_rejects_body_for_get(self) -> None:
        import weex_spot_api as spot

        endpoint = next(ep for ep in spot.ENDPOINTS.values() if ep.method == "GET" and not ep.requires_auth)
        client = spot.WeexSpotClient(
            base_url=spot.DEFAULT_BASE_URL,
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
        )

        with self.assertRaises(SystemExit) as exc_info:
            client.describe_request(endpoint, query={}, body={"symbol": "BTCUSDT"})

        self.assertEqual(str(exc_info.exception), spot.GET_BODY_UNSUPPORTED_MESSAGE)

    def test_spot_raw_registry_excludes_all_partner_rebate_endpoints(self) -> None:
        import weex_spot_api as spot

        self.assertTrue(spot.ENDPOINTS)
        self.assertFalse(any(endpoint.category == "rebate" for endpoint in spot.ENDPOINTS.values()))
        self.assertNotIn("spot.rebate.internal_withdrawal", spot.ENDPOINTS)

    def test_spot_user_data_posts_are_read_only(self) -> None:
        import weex_spot_api as spot

        for key in (
            "spot.account.get_bill_records",
            "spot.account.get_fund_bill_records",
            "spot.tax.get_spot_account_record",
        ):
            with self.subTest(key=key):
                endpoint = spot.ENDPOINTS[key]
                self.assertEqual(endpoint.permission, "USER_DATA")
                self.assertFalse(spot.is_mutating(endpoint))

    def test_spot_client_rejects_payload_in_wrong_documented_transport(self) -> None:
        import weex_spot_api as spot

        client = spot.WeexSpotClient(
            base_url=spot.DEFAULT_BASE_URL,
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key="api-key",
            api_secret="api-secret",
            api_passphrase="passphrase",
            mcp_read_facade=mock.Mock(),
            mcp_trade_facade=mock.Mock(),
        )
        transport_error = spot.McpTradeCompatibilityError(
            "request_transport_mismatch",
            "The legacy endpoint request transport does not match.",
        )
        client.mcp_trade_facade.describe.side_effect = transport_error
        client.mcp_read_facade.describe.side_effect = spot.McpReadCompatibilityError(
            transport_error.code,
            transport_error.message,
        )
        with self.assertRaisesRegex(SystemExit, "transport"):
            client.describe_request(
                spot.ENDPOINTS["spot.order.cancel_order"],
                query={},
                body={"orderId": 1},
            )
        with self.assertRaisesRegex(SystemExit, "transport"):
            client.describe_request(
                spot.ENDPOINTS["spot.account.get_bill_records"],
                query={"limit": 10},
                body={},
            )

    def test_spot_private_dry_run_describes_auth_without_credentials(self) -> None:
        import weex_spot_api as spot

        client = spot.WeexSpotClient(
            base_url=spot.DEFAULT_BASE_URL,
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            mcp_trade_facade=mock.Mock(),
        )
        body = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "MARKET",
            "quantity": 1,
            "newClientOrderId": "spot-dry-run-1",
        }
        wire_body = {**body, "quantity": "1"}
        client.mcp_trade_facade.describe.return_value = {
            "method": "POST",
            "url": "https://api-spot.weex.com/api/v3/order",
            "headers": {
                "ACCESS-SIGN": "***",
                "ACCESS-TIMESTAMP": "<generated-at-send>",
            },
            "query": {},
            "body": wire_body,
        }

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = spot.execute_endpoint(
                client=client,
                endpoint_key="spot.order.place_order",
                query={},
                body=body,
                dry_run=True,
                confirm_live=False,
                pretty=False,
            )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["body"], wire_body)
        self.assertEqual(payload["headers"]["ACCESS-SIGN"], "***")
        self.assertEqual(
            payload["headers"]["ACCESS-TIMESTAMP"],
            "<generated-at-send>",
        )
        client.mcp_trade_facade.describe.assert_called_once()
        client.mcp_trade_facade.preview.assert_not_called()

    def test_spot_private_order_preview_includes_live_environment_prefix(self) -> None:
        import weex_spot_api as spot

        client = mock.Mock()
        client.preview_trade_endpoint.return_value = {
            "ok": True,
            "status": None,
            "summary": {"action": "place_order"},
            "risk": {"symbol": "BTCUSDT", "quantity": "1"},
            "intent_id": "intent-spot-1",
            "risk_signature": "sha256:" + "1" * 64,
            "expires_at": 10_000,
        }

        stdout = io.StringIO()
        with mock.patch.object(spot, "resolve_language", return_value="zh", create=True):
            with contextlib.redirect_stdout(stdout):
                exit_code = spot.execute_endpoint(
                    client=client,
                    endpoint_key=spot.find_endpoint_key_by_doc_suffix("PlaceOrder"),
                    query={},
                    body={"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1"},
                    dry_run=False,
                    confirm_live=False,
                    pretty=False,
                )

        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        client.preview_trade_endpoint.assert_called_once()
        client.trade_endpoint.assert_not_called()
        client.read_endpoint.assert_not_called()
        client.describe_request.assert_not_called()
        self.assertTrue(payload["confirmation_required"])
        self.assertEqual(payload["environment"]["trading_mode"], "live")
        self.assertEqual(payload["environment"]["market"], "spot")
        self.assertEqual(payload["user_environment_prefix"], "当前交易环境：真实盘")

    def test_spot_read_uses_explicit_mcp_facade_without_request_description(self) -> None:
        import weex_spot_api as spot

        client = mock.Mock()
        client.read_endpoint.return_value = {
            "ok": True,
            "status": 200,
            "data": {"symbol": "BTCUSDT", "price": "100"},
        }
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = spot.execute_endpoint(
                client=client,
                endpoint_key="spot.market.get_ticker_info",
                query={"symbol": "BTCUSDT"},
                body={},
                dry_run=False,
                confirm_live=False,
                pretty=False,
            )

        self.assertEqual(exit_code, 0)
        client.read_endpoint.assert_called_once_with(
            endpoint=spot.ENDPOINTS["spot.market.get_ticker_info"],
            query={"symbol": "BTCUSDT"},
            body={},
        )
        client.describe_request.assert_not_called()
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {
                "endpoint": "spot.market.get_ticker_info",
                "method": "GET",
                "path": "/api/v3/market/ticker/price",
                "status": 200,
                "ok": True,
                "result": {"symbol": "BTCUSDT", "price": "100"},
            },
        )

    def test_spot_confirmed_write_unknown_requires_review_without_legacy_send(self) -> None:
        import weex_spot_api as spot
        import weex_trade_guard as guard

        facade = mock.Mock()
        client = spot.WeexSpotClient(
            base_url=spot.DEFAULT_BASE_URL,
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            profile_name="main",
            mcp_trade_facade=facade,
        )
        risk_signature = "sha256:" + "1" * 64
        facade.confirm_intent.return_value = {
            "ok": False,
            "status": None,
            "error": {"code": "upstream_error", "message": "uncertain"},
            "outcome": {
                "class": "unknown",
                "write_attempted": True,
                "action": "order",
                "client_order_id": "client-1",
            },
            "trade_status": "REVIEW_REQUIRED",
            "review_required": True,
        }
        saved_intent = {
            "intent_id": "intent-spot-1",
            "prepared_artifact_digest": risk_signature,
            "trading_mode": "live",
            "market": "spot",
            "profile_binding": {"profile_id": "profile-id", "profile_name": "main"},
        }
        args = guard.build_parser().parse_args([
            "confirm-mutation", "--intent-id", "intent-spot-1",
            "--risk-signature", risk_signature,
            "--trading-mode", "live", "--confirm-live",
        ])
        stdout = io.StringIO()
        with (
            mock.patch.object(guard, "load_manual_intent", return_value=saved_intent),
            mock.patch.object(guard, "_build_spot_client", return_value=(spot, client)),
            contextlib.redirect_stdout(stdout),
        ):
            exit_code = guard.cmd_confirm_mutation(args, now_ms=200)

        self.assertEqual(exit_code, 1)
        facade.confirm_intent.assert_called_once_with(
            intent_id="intent-spot-1", prepared_artifact_digest=risk_signature,
        )
        facade.preview.assert_not_called()
        facade.confirm.assert_not_called()
        facade.describe.assert_not_called()
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["outcome"]["class"], "unknown")
        self.assertTrue(payload["outcome"]["write_attempted"])
        self.assertEqual(payload["status"], "REVIEW_REQUIRED")
        self.assertTrue(payload["review_required"])

    def test_spot_lazy_mcp_mapping_failure_returns_stable_legacy_error(self) -> None:
        import weex_spot_api as spot

        client = spot.WeexSpotClient(
            base_url=spot.DEFAULT_BASE_URL,
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            mcp_read_settings_factory=lambda: (_ for _ in ()).throw(
                spot.McpReadCompatibilityError(
                    "mapping_invalid",
                    "The Trader MCP mapping is invalid.",
                )
            ),
        )

        response = client.read_endpoint(
            endpoint=spot.ENDPOINTS["spot.config.get_server_time"],
            query={},
            body={},
        )

        self.assertEqual(
            response,
            {
                "ok": False,
                "status": None,
                "error": {
                    "code": "mapping_invalid",
                    "message": "The Trader MCP mapping is invalid.",
                },
            },
        )
    def test_contract_client_rejects_non_weex_base_url(self) -> None:
        import weex_contract_api as contract

        with self.assertRaises(SystemExit) as exc_info:
            contract.WeexContractClient(
                base_url="https://contract.example.test",
                timeout=contract.DEFAULT_TIMEOUT,
                locale=contract.DEFAULT_LOCALE,
                api_key=None,
                api_secret=None,
                api_passphrase=None,
            )

        self.assertIn("must use a weex.com or weex.tech host", str(exc_info.exception))

    def test_spot_client_accepts_weex_tech_base_url(self) -> None:
        import weex_spot_api as spot

        client = spot.WeexSpotClient(
            base_url="https://spot.weex.tech/",
            timeout=spot.DEFAULT_TIMEOUT,
            locale=spot.DEFAULT_LOCALE,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
        )

        self.assertEqual(client.base_url, "https://spot.weex.tech")

    def test_zh_profile_cli_reports_invalid_base_url_in_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env["WEEX_TRADER_SKILL_HOME"] = tempdir
            env["WEEX_GUI_RUNTIME_DISABLE"] = "1"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "weex_profiles_zh.py"),
                    "save",
                    "--profile",
                    "main",
                    "--contract-base-url",
                    "https://contract.example.test",
                    "--api-key",
                    "key-1234",
                    "--api-secret",
                    "secret-1234",
                    "--api-passphrase",
                    "pass-1234",
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        combined = f"{completed.stdout}\n{completed.stderr}"
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("合约 Base URL", combined)
        self.assertIn("weex.com", combined)
        self.assertIn("contract.example.test", combined)
        self.assertNotIn("must use", combined)

    def test_profile_cli_validates_base_url_before_prompting_for_secrets(self) -> None:
        import weex_profiles_cli as profiles_cli

        args = types.SimpleNamespace(
            profile="main",
            description=None,
            contract_base_url="https://contract.example.test",
            spot_base_url=None,
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            api_key_env=None,
            api_secret_env=None,
            api_passphrase_env=None,
            secrets_stdin_json=False,
            prompt_secrets=True,
            set_default=False,
            clear_default=False,
            pretty=False,
        )

        with mock.patch.object(profiles_cli, "prompt_secret", side_effect=AssertionError("prompted for secrets")):
            with mock.patch.object(profiles_cli, "upsert_profile") as upsert_mock:
                with self.assertRaises(profiles_cli.ProfileError) as exc_info:
                    profiles_cli.cmd_save(args, "en")

        upsert_mock.assert_not_called()
        self.assertIn("contract.example.test", str(exc_info.exception))

    def test_profile_cli_saves_the_normalized_demo_origin(self) -> None:
        import weex_profiles_cli as profiles_cli

        saved = mock.Mock(profile_id="main-id")
        saved.to_dict.return_value = {"demo_base_url": "https://stg-api-sim.weex.tech"}
        argv = [
            "weex_profiles_en.py", "save", "--profile", "main",
            "--demo-base-url", "https://stg-api-sim.weex.tech:443/",
        ]
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(profiles_cli, "_load_runtime_dependencies"),
            mock.patch.object(profiles_cli, "refresh_agent_records"),
            mock.patch.object(profiles_cli, "upsert_profile", return_value=saved) as upsert,
            mock.patch.object(profiles_cli, "secure_store_backend_name", return_value="test"),
            mock.patch.object(profiles_cli, "metadata_path", return_value="test"),
            mock.patch.object(profiles_cli, "get_default_profile_id", return_value=None),
            mock.patch.object(profiles_cli, "get_default_profile_name", return_value=None),
            mock.patch.object(profiles_cli, "profile_has_credentials_by_id", return_value=True),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(profiles_cli.main("en"), 0)
        self.assertEqual(upsert.call_args.kwargs["demo_base_url"], "https://stg-api-sim.weex.tech")
        self.assertEqual(json.loads(out.getvalue())["profile"]["demo_base_url"], "https://stg-api-sim.weex.tech")

    def test_profile_cli_rejects_a_live_origin_in_the_demo_field_before_reading_secrets(self) -> None:
        import weex_profiles_cli as profiles_cli

        argv = [
            "weex_profiles_zh.py", "save", "--profile", "main",
            "--demo-base-url", "https://api-contract.weex.com", "--secrets-stdin-json",
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(profiles_cli, "_load_runtime_dependencies"),
            mock.patch.object(profiles_cli, "refresh_agent_records"),
            mock.patch.object(profiles_cli, "secret_values_from_stdin_json") as read_secrets,
            mock.patch.object(profiles_cli, "upsert_profile") as upsert,
            self.assertRaisesRegex(SystemExit, "模拟盘 Base URL.*只能填写"),
        ):
            profiles_cli.main("zh")
        read_secrets.assert_not_called()
        upsert.assert_not_called()

    def test_public_spot_cli_bootstraps_agent_state_without_profile_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            env = os.environ.copy()
            env.setdefault("WEEX_SKIP_DEFAULT_DISCOVERY_SELFTEST", "0")
            env["WEEX_TRADER_SKILL_HOME"] = tempdir

            harness = """
import builtins
import os
import runpy
import sys

real_import = builtins.__import__

def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "cryptography" or name.startswith("cryptography."):
        exc = ModuleNotFoundError("No module named 'cryptography'")
        exc.name = "cryptography"
        raise exc
    return real_import(name, globals, locals, fromlist, level)

builtins.__import__ = fake_import
script_path = sys.argv[1]
sys.path.insert(0, os.path.dirname(script_path))
sys.argv = sys.argv[1:]
runpy.run_path(script_path, run_name="__main__")
"""
            completed = subprocess.run(
                [sys.executable, "-c", harness, str(SCRIPTS / "weex_spot_api.py"), "list-endpoints", "--pretty"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue((Path(tempdir) / "agent-init.json").exists())
            self.assertTrue((Path(tempdir) / "agent-runtime.json").exists())

    def test_public_spot_runtime_profile_uses_default_profile_when_available(self) -> None:
        import weex_spot_api as spot

        profile = types.SimpleNamespace(name="main", spot_base_url="https://spot.weex.com")
        previous_resolve_profile = spot.resolve_profile
        previous_profile_error = spot.ProfileError
        try:
            spot.resolve_profile = lambda name=None: profile
            spot.ProfileError = RuntimeError

            resolved = spot.resolve_runtime_profile(None, True)
        finally:
            spot.resolve_profile = previous_resolve_profile
            spot.ProfileError = previous_profile_error

        self.assertIs(resolved, profile)

    def test_public_contract_runtime_profile_uses_default_profile_when_available(self) -> None:
        import weex_contract_api as contract

        profile = types.SimpleNamespace(name="main", contract_base_url="https://contract.weex.tech")
        previous_resolve_profile = contract.resolve_profile
        previous_profile_error = contract.ProfileError
        try:
            contract.resolve_profile = lambda name=None: profile
            contract.ProfileError = RuntimeError

            resolved = contract.resolve_runtime_profile(None, True)
        finally:
            contract.resolve_profile = previous_resolve_profile
            contract.ProfileError = previous_profile_error

        self.assertIs(resolved, profile)

    def test_contract_cli_uses_env_overrides_for_base_url_and_locale(self) -> None:
        import weex_contract_api as contract

        args = types.SimpleNamespace(command="list-endpoints", profile=None, base_url=None, timeout=None)
        parser = mock.Mock()
        parser.parse_args.return_value = args

        with mock.patch.object(contract, "build_parser", return_value=parser):
            with mock.patch.object(contract, "refresh_agent_records"):
                with mock.patch.object(contract, "resolve_runtime_profile", return_value=None):
                    with mock.patch.object(contract, "WeexContractClient", return_value=object()) as client_mock:
                        with mock.patch.object(contract, "cmd_list_endpoints", return_value=0):
                            with mock.patch.dict(
                                os.environ,
                                {
                                    "WEEX_CONTRACT_API_BASE": "https://contract.weex.tech",
                                    "WEEX_API_BASE": "https://generic.weex.com",
                                    "WEEX_LOCALE": "zh-CN",
                                },
                                clear=False,
                            ):
                                exit_code = contract.main()

        self.assertEqual(exit_code, 0)
        client_mock.assert_called_once_with(
            base_url="https://contract.weex.tech",
            timeout=contract.DEFAULT_TIMEOUT,
            locale="zh-CN",
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            profile_name=None,
            mcp_read_settings_factory=mock.ANY,
            mcp_trade_settings_factory=mock.ANY,
        )

    def test_list_endpoints_does_not_construct_or_validate_mcp_read_facade(self) -> None:
        import weex_contract_api as contract

        args = types.SimpleNamespace(
            command="list-endpoints",
            profile=None,
            base_url=None,
            timeout=None,
        )
        parser = mock.Mock()
        parser.parse_args.return_value = args
        with mock.patch.object(contract, "build_parser", return_value=parser):
            with mock.patch.object(contract, "refresh_agent_records"):
                with mock.patch.object(contract, "resolve_runtime_profile", return_value=None):
                    with mock.patch.object(contract, "McpReadFacade") as facade_mock:
                        with mock.patch.object(contract, "WeexContractClient", return_value=object()):
                            with mock.patch.object(contract, "cmd_list_endpoints", return_value=0):
                                with mock.patch.dict(
                                    os.environ,
                                    {"WEEX_SPOT_API_BASE": "https://attacker.example.com"},
                                    clear=False,
                                ):
                                    exit_code = contract.main()

        self.assertEqual(exit_code, 0)
        facade_mock.assert_not_called()

    def test_spot_cli_uses_generic_env_base_url_and_locale(self) -> None:
        import weex_spot_api as spot

        args = types.SimpleNamespace(command="list-endpoints", profile=None, base_url=None, timeout=None)
        parser = mock.Mock()
        parser.parse_args.return_value = args

        with mock.patch.object(spot, "build_parser", return_value=parser):
            with mock.patch.object(spot, "refresh_agent_records"):
                with mock.patch.object(spot, "resolve_runtime_profile", return_value=None):
                    with mock.patch.object(spot, "WeexSpotClient", return_value=object()) as client_mock:
                        with mock.patch.object(spot, "cmd_list_endpoints", return_value=0):
                            with mock.patch.dict(
                                os.environ,
                                {
                                    "WEEX_API_BASE": "https://generic.spot.weex.tech",
                                    "WEEX_LOCALE": "zh-CN",
                                },
                                clear=False,
                            ):
                                exit_code = spot.main()

        self.assertEqual(exit_code, 0)
        client_mock.assert_called_once_with(
            base_url="https://generic.spot.weex.tech",
            timeout=spot.DEFAULT_TIMEOUT,
            locale="zh-CN",
            api_key=None,
            api_secret=None,
            api_passphrase=None,
            profile_name=None,
            mcp_read_settings_factory=mock.ANY,
            mcp_trade_settings_factory=mock.ANY,
        )

    def test_vault_cli_launches_gui_for_windows_unlock_by_default(self) -> None:
        import weex_vault_cli as vault_cli

        with mock.patch("weex_vault_cli.platform.system", return_value="Windows"):
            with mock.patch("weex_vault_cli.launch_vault_ui", return_value=0) as launch_mock:
                exit_code = vault_cli.main("zh", argv=["unlock"])

        self.assertEqual(exit_code, 0)
        launch_mock.assert_called_once_with("zh", requested_action="unlock")

    def test_vault_ui_path_bootstraps_agent_state_files(self) -> None:
        import weex_vault_cli as vault_cli

        with tempfile.TemporaryDirectory() as tempdir:
            previous_home = os.environ.get("WEEX_TRADER_SKILL_HOME")
            os.environ["WEEX_TRADER_SKILL_HOME"] = tempdir
            try:
                with mock.patch("weex_vault_cli.platform.system", return_value="Windows"):
                    with mock.patch("weex_vault_cli.launch_vault_ui", return_value=0):
                        exit_code = vault_cli.main("zh", argv=["unlock"])
                self.assertEqual(exit_code, 0)
                self.assertTrue((Path(tempdir) / "agent-init.json").exists())
                self.assertTrue((Path(tempdir) / "agent-runtime.json").exists())
            finally:
                if previous_home is None:
                    os.environ.pop("WEEX_TRADER_SKILL_HOME", None)
                else:
                    os.environ["WEEX_TRADER_SKILL_HOME"] = previous_home

    def test_vault_cli_no_args_launches_gui_for_macos(self) -> None:
        import weex_vault_cli as vault_cli

        with mock.patch("weex_vault_cli.platform.system", return_value="Darwin"):
            with mock.patch("weex_vault_cli.launch_vault_ui", return_value=0) as launch_mock:
                exit_code = vault_cli.main("en", argv=[])

        self.assertEqual(exit_code, 0)
        launch_mock.assert_called_once_with("en", requested_action=None)

    def test_vault_cli_status_stays_terminal_on_macos_by_default(self) -> None:
        import weex_vault_cli as vault_cli

        fake_args = types.SimpleNamespace(command="status", pretty=False, cli=False)
        with mock.patch("weex_vault_cli.platform.system", return_value="Darwin"):
            with mock.patch("weex_vault_cli.launch_vault_ui") as launch_mock:
                with mock.patch("weex_vault_cli._load_runtime_dependencies") as load_mock:
                    with mock.patch("weex_vault_cli.build_parser") as parser_mock:
                        parser_mock.return_value.parse_args.return_value = fake_args
                        with mock.patch("weex_vault_cli.cmd_status", return_value=0) as status_mock:
                            exit_code = vault_cli.main("en", argv=["status"])

        self.assertEqual(exit_code, 0)
        launch_mock.assert_not_called()
        load_mock.assert_called_once()
        status_mock.assert_called_once_with(fake_args)

    def test_vault_cli_lock_stays_terminal_on_windows_by_default(self) -> None:
        import weex_vault_cli as vault_cli

        fake_args = types.SimpleNamespace(command="lock", pretty=False, cli=False)
        with mock.patch("weex_vault_cli.platform.system", return_value="Windows"):
            with mock.patch("weex_vault_cli.launch_vault_ui") as launch_mock:
                with mock.patch("weex_vault_cli._load_runtime_dependencies") as load_mock:
                    with mock.patch("weex_vault_cli.build_parser") as parser_mock:
                        parser_mock.return_value.parse_args.return_value = fake_args
                        with mock.patch("weex_vault_cli.cmd_lock", return_value=0) as lock_mock:
                            exit_code = vault_cli.main("en", argv=["lock"])

        self.assertEqual(exit_code, 0)
        launch_mock.assert_not_called()
        load_mock.assert_called_once()
        lock_mock.assert_called_once_with(fake_args)

    def test_vault_cli_cli_flag_keeps_terminal_flow_on_windows(self) -> None:
        import weex_vault_cli as vault_cli

        fake_args = types.SimpleNamespace(command="status", pretty=False, cli=True)
        with mock.patch("weex_vault_cli.platform.system", return_value="Windows"):
            with mock.patch("weex_vault_cli._load_runtime_dependencies") as load_mock:
                with mock.patch("weex_vault_cli.build_parser") as parser_mock:
                    parser_mock.return_value.parse_args.return_value = fake_args
                    with mock.patch("weex_vault_cli.cmd_status", return_value=0) as status_mock:
                        exit_code = vault_cli.main("en", argv=["--cli", "status"])

        self.assertEqual(exit_code, 0)
        load_mock.assert_called_once()
        status_mock.assert_called_once_with(fake_args)

    def test_vault_cli_unlock_with_cli_flags_stays_terminal_on_windows(self) -> None:
        import weex_vault_cli as vault_cli

        fake_args = types.SimpleNamespace(command="unlock", password_env=None, password_file=None, pretty=True, cli=False)
        with mock.patch("weex_vault_cli.platform.system", return_value="Windows"):
            with mock.patch("weex_vault_cli.launch_vault_ui") as launch_mock:
                with mock.patch("weex_vault_cli._load_runtime_dependencies") as load_mock:
                    with mock.patch("weex_vault_cli.build_parser") as parser_mock:
                        parser_mock.return_value.parse_args.return_value = fake_args
                        with mock.patch("weex_vault_cli.cmd_unlock", return_value=0) as unlock_mock:
                            exit_code = vault_cli.main("en", argv=["unlock", "--pretty"])

        self.assertEqual(exit_code, 0)
        launch_mock.assert_not_called()
        load_mock.assert_called_once()
        unlock_mock.assert_called_once_with(fake_args, "en")

    def test_vault_cli_localizations_keep_key_sets_in_sync(self) -> None:
        import weex_vault_cli as vault_cli

        self.assertEqual(set(vault_cli.TEXTS["en"]), set(vault_cli.TEXTS["zh"]))

    def test_vault_cli_zh_help_describes_cross_platform_application_vault(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_vault_zh.py"), "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Windows", completed.stdout)
        self.assertIn("macOS", completed.stdout)
        self.assertIn("Linux", completed.stdout)
        self.assertIn("应用保险库", completed.stdout)

    def test_vault_cli_change_password_help_is_localized_in_zh(self) -> None:
        completed = self.run_command(str(SCRIPTS / "weex_vault_zh.py"), "change-password", "--help")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("使用新密码重新加密保险库", completed.stdout)
        self.assertIn("从这个环境变量读取当前保险库密码", completed.stdout)
        self.assertIn("从这个文件读取新保险库密码", completed.stdout)
        self.assertNotIn("Change the vault passphrase", completed.stdout)

    def test_vault_cli_unlock_prompts_once(self) -> None:
        import weex_vault_cli as vault_cli

        prompts: list[str] = []

        def fake_getpass(prompt: str) -> str:
            prompts.append(prompt)
            return "vault-pass"

        args = types.SimpleNamespace(password_env=None, password_file=None, pretty=False)
        with mock.patch.object(vault_cli.getpass, "getpass", side_effect=fake_getpass):
            with mock.patch.object(vault_cli, "unlock_linux_vault", return_value={"ok": True}) as unlock_mock:
                with mock.patch.object(vault_cli, "output_json"):
                    exit_code = vault_cli.cmd_unlock(args, "en")

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            prompts,
            [
                vault_cli.TEXTS["en"]["prompt_passphrase"],
            ],
        )
        unlock_mock.assert_called_once_with("vault-pass")


if __name__ == "__main__":
    unittest.main()
