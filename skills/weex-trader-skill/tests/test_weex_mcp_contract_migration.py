#!/usr/bin/env python3
from __future__ import annotations

import importlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def matrix_cases(*, same_version: bool = False) -> list[dict[str, object]]:
    pins = {
        "old": ("0.1.0" if same_version else "0.3.2", "a" * 40, "1" * 64, "sha256:" + "b" * 64),
        "candidate": ("0.1.0" if same_version else "0.3.3", "c" * 40, "2" * 64, "sha256:" + "d" * 64),
    }
    cases = []
    for skill in pins:
        for wheel in pins:
            expected_version, commit, _, mapping_digest = pins[skill]
            version, _, wheel_digest, _ = pins[wheel]
            match = skill == wheel
            for trade_enabled in (False, True):
                profile_index = (0 if skill == "old" else 2) + int(trade_enabled)
                cases.append({
                    "skill": skill,
                    "wheel": wheel,
                    "trade_enabled": trade_enabled,
                    "skill_commit": commit,
                    "wheel_sha256": wheel_digest,
                    "package_version": version,
                    "expected_package_version": expected_version,
                    "manifest_digest": "sha256:" + "1234"[profile_index] * 64 if match else None,
                    "boundary_static_manifest_digest": "sha256:" + "5678"[profile_index] * 64 if match else None,
                    "mapping_digest": mapping_digest,
                    "inventory_digest": "sha256:" + "5" * 64,
                    "matrix_digest": "sha256:" + "6" * 64,
                    "process_exit": 0,
                    "result": "ready" if match else "contract_mismatch",
                    "package_ok": match,
                    "manifest_ok": match,
                    "private_read_ready": False,
                    "mutation_ready": False,
                    "action_required": None if match else "install_verified_mcp_candidate",
                })
    return cases


class MatrixDriverTests(unittest.TestCase):
    def validate(self, cases: list[dict[str, object]]) -> bool:
        self.assertTrue((SCRIPTS / "verify_mcp_contract_matrix.py").is_file(), "matrix driver is missing")
        driver = importlib.import_module("verify_mcp_contract_matrix")
        self.assertTrue(callable(getattr(driver, "_validate_matrix_cases", None)), "matrix evidence validator is missing")
        return driver._validate_matrix_cases(cases)

    def test_matrix_requires_each_pair_and_profile_exactly_once(self) -> None:
        cases = matrix_cases()
        self.assertTrue(self.validate(cases))
        self.assertFalse(self.validate(cases[:-1]))
        self.assertFalse(self.validate([*cases[:-1], cases[0]]))

    def test_matrix_can_distinguish_two_exact_wheels_with_the_same_version(self) -> None:
        self.assertTrue(self.validate(matrix_cases(same_version=True)))

    def test_matrix_pins_accept_old_and_embedded_profiles_with_optional_public_composition(self) -> None:
        driver = importlib.import_module("verify_mcp_contract_matrix")
        original = SCRIPTS.parent / "references"
        with tempfile.TemporaryDirectory() as directory:
            trader = Path(directory)
            refs = trader / "references"
            refs.mkdir()
            for name in ("mcp-compat-field-inventory-v1.json", "mcp-compat-field-source-matrix-v1.json"):
                shutil.copyfile(original / name, refs / name)
            mapping_path = refs / "mcp-capability-mapping.json"
            mapping = json.loads((original / mapping_path.name).read_text(encoding="utf-8"))
            profiles = mapping["verified_mcp_candidate"]["compatibility_profiles"]
            profiles[:] = [
                profile for profile in profiles
                if profile["runtime_profile"] != "default" and not profile.get("wallet_enabled", False)
            ]
            public = dict(profiles[0], runtime_profile="default", trade_enabled=False, tool_count=13)
            profiles.append(public)
            for kind in ("local_user", "embedded"):
                with self.subTest(kind=kind):
                    for profile in profiles[:-1]:
                        profile["runtime_profile"] = kind
                    mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
                    local = driver._read_pin(trader)["profiles"]
                    self.assertEqual(set(local), {False, True})
                    self.assertEqual({profile["runtime_profile"] for profile in local.values()}, {kind})
            profiles[0]["runtime_profile"] = "local_user"
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "compatibility profile"):
                driver._read_pin(trader)
            profiles[0]["runtime_profile"] = "embedded"
            profiles.append(public)
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "compatibility profile"):
                driver._read_pin(trader)

    def test_wallet_extensions_do_not_change_the_read_trade_rollback_profiles(self) -> None:
        driver = importlib.import_module("verify_mcp_contract_matrix")
        original = SCRIPTS.parent / "references"
        with tempfile.TemporaryDirectory() as directory:
            trader = Path(directory)
            refs = trader / "references"
            refs.mkdir()
            for name in ("mcp-compat-field-inventory-v1.json", "mcp-compat-field-source-matrix-v1.json"):
                shutil.copyfile(original / name, refs / name)
            mapping_path = refs / "mcp-capability-mapping.json"
            mapping = json.loads((original / mapping_path.name).read_text(encoding="utf-8"))
            off = [
                profile for profile in mapping["verified_mcp_candidate"]["compatibility_profiles"]
                if profile["runtime_profile"] == "embedded" and not profile.get("wallet_enabled", False)
            ]
            on = [dict(profile, wallet_enabled=True, tool_count=profile["tool_count"] + 1) for profile in off]
            mapping["verified_mcp_candidate"]["compatibility_profiles"] = off + on
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            try:
                profiles = driver._read_pin(trader)["profiles"]
            except ValueError as exc:
                self.fail(str(exc))
            self.assertEqual(profiles, {profile["trade_enabled"]: profile for profile in off})
            mapping["verified_mcp_candidate"]["compatibility_profiles"].pop()
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "compatibility profile"):
                driver._read_pin(trader)

    def test_matrix_requires_the_runtime_probe_to_select_the_pinned_profile(self) -> None:
        driver = importlib.import_module("verify_mcp_contract_matrix")
        profile = {
            "runtime_profile": "embedded",
            "manifest_digest": "sha256:" + "1" * 64,
            "boundary_static_manifest_digest": "sha256:" + "2" * 64,
        }
        pin = {
            "version": "0.1.0",
            "profiles": {False: profile},
            "wheel_sha256": "1" * 64,
            "mapping_digest": "sha256:" + "3" * 64,
            "inventory_digest": "sha256:" + "4" * 64,
            "matrix_digest": "sha256:" + "5" * 64,
        }
        status = {
            "version": "0.1.0",
            "expected_version": "0.1.0",
            "runtime_profile": "embedded",
            "trade_enabled": False,
            "package_ok": True,
            "manifest_ok": True,
            "action_required": None,
            "manifest_digest": profile["manifest_digest"],
            "boundary_manifest_digest": profile["boundary_static_manifest_digest"],
        }
        for kind, expected in (("embedded", "ready"), ("local_user", "failed")):
            with self.subTest(kind=kind), mock.patch.object(
                driver, "_probe_case", return_value=(0, dict(status, runtime_profile=kind)),
            ):
                case = driver._matrix_case(
                    "candidate", "candidate", Path("trader"), Path("python"), "a" * 40,
                    pin, pin, trade_enabled=False,
                )
            self.assertEqual(case["result"], expected)

    def test_current_pair_requires_the_named_embedded_profile(self) -> None:
        pair = importlib.import_module("verify_mcp_boundary_pair")
        root = SCRIPTS.parent
        mapping = json.loads((root / pair.MAPPING_REL).read_text(encoding="utf-8"))
        contract = pair.load_contract(root)
        profiles = mapping["verified_mcp_candidate"]["compatibility_profiles"]
        profiles[:] = [profile for profile in profiles if profile["runtime_profile"] != "default"]
        for profile in profiles:
            profile["runtime_profile"] = "embedded"
        pair.validate_artifact_pin_candidate(contract=contract, mapping=mapping)
        for profile in profiles:
            profile["runtime_profile"] = "local_user"
        with self.assertRaisesRegex(ValueError, "compatibility profile"):
            pair.validate_artifact_pin_candidate(contract=contract, mapping=mapping)

    def test_crossed_readiness_and_unverified_failures_cannot_pass(self) -> None:
        for override in (
            {"result": "ready", "package_ok": True, "manifest_ok": True, "action_required": None},
            {"result": "failed", "action_required": "repair_mcp_runtime"},
            {"process_exit": 9},
            {"private_read_ready": True},
            {"mutation_ready": True},
            {"manifest_digest": "sha256:" + "7" * 64},
            {"package_version": "0.3.2"},
        ):
            with self.subTest(override=override):
                cases = matrix_cases()
                crossed = next(case for case in cases if case["skill"] == "old" and case["wheel"] == "candidate")
                crossed.update(override)
                self.assertFalse(self.validate(cases))

    def test_matching_release_requires_verified_manifest_and_process_success(self) -> None:
        for override in ({"manifest_digest": None}, {"manifest_ok": False}, {"process_exit": 1}):
            with self.subTest(override=override):
                cases = matrix_cases()
                cases[0].update(override)
                self.assertFalse(self.validate(cases))

    def test_revision_and_wheel_evidence_cannot_drift_between_profiles(self) -> None:
        for override in (
            {"skill_commit": "e" * 40},
            {"wheel_sha256": "0" * 64},
            {"mapping_digest": "sha256:" + "e" * 64},
            {"inventory_digest": "sha256:" + "e" * 64},
            {"matrix_digest": "sha256:" + "e" * 64},
        ):
            with self.subTest(override=override):
                cases = matrix_cases()
                cases[0].update(override)
                self.assertFalse(self.validate(cases))


if __name__ == "__main__":
    unittest.main()
