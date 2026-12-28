#!/usr/bin/env python3
from __future__ import annotations

import sqlite3
import importlib.util
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from weex_auto_trade_state import AutoTradeState, build_verified_usage_evidence  # noqa: E402


NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
FINGERPRINT = "a" * 64
SCOPE_CREDENTIAL = "credential-fingerprint"


def prepared_state(
    tempdir: str, *, batch: bool = False, conditional: bool = False, credential_fingerprint: str | None = SCOPE_CREDENTIAL,
):
    state = AutoTradeState(Path(tempdir) / "state" / "auto.sqlite3")
    state.initialize()
    strategy = state.register_strategy(
        profile_id="profile-id",
        strategy_name="delegated-state",
    )
    request = state.ensure_authorization(
        strategy_id=strategy["strategy_id"],
        scope={
            "trade_types": ["FUTURES" if conditional else "SPOT"],
            "symbols": ["BTCUSDT"],
            "all_symbols": False,
            "max_single_amount": "100",
            "max_total_amount": "1000",
            "valid_hours": "24",
        },
        credential_fingerprint=credential_fingerprint,
        now=NOW,
    )
    authorization = state.grant_authorization(
        strategy_id=strategy["strategy_id"],
        request_id=request["request_id"],
        scope_signature=request["scope_signature"],
        confirm_live=True,
        credential_fingerprint=credential_fingerprint,
        now=NOW,
    )
    group = state.prepare_submission_group(
        strategy_id=strategy["strategy_id"],
        authorization_id=authorization["authorization_id"],
        idempotency_key="delegated-idempotency",
        request_fingerprint=FINGERPRINT,
        legs=[
            {
                "leg_id": f"leg-{index}",
                "leg_index": index,
                "leg_type": "CONDITIONAL" if conditional else ("BATCH_CHILD" if batch else "PRIMARY"),
                "module": "FUTURES" if conditional else "SPOT",
                "symbol": "BTCUSDT",
                "estimated_amount_u": "10",
                "valuation_source": "unit-test",
                "side": "BUY",
                "order_type": "STOP" if conditional else "MARKET",
                "quantity": "1",
                "price": "10" if conditional else None,
                "advisory_alerts": [],
                "risk_rule_version": "v1",
                "risk_input_timestamp": None,
            }
            for index in range(2 if batch else 1)
        ],
        now=NOW,
    )
    return state, strategy, authorization, group


class DelegatedSubmissionStateTests(unittest.TestCase):
    def test_unknown_legacy_usage_without_account_binding_cannot_release_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir, credential_fingerprint=None)
            leg = group["legs"][0]
            state.settle_usage(usage_id=leg["usage_id"], outcome="REVIEW_REQUIRED")
            evidence = build_verified_usage_evidence({
                "outcome": "RELEASED", "evidence_source": "WEEX_SPOT_ORDER_NOT_FOUND", "weex_order_id": None,
                "usage_id": leg["usage_id"], "strategy_id": strategy["strategy_id"],
                "authorization_id": authorization["authorization_id"], "submission_group_id": group["submission_group_id"],
                "leg_id": leg["leg_id"], "client_order_id": leg["client_order_id"], "module": "SPOT", "symbol": "BTCUSDT",
                "side": "BUY", "order_type": "MARKET", "quantity": "1", "price": None,
            })
            with self.assertRaisesRegex(ValueError, "AUTHORIZATION_CREDENTIAL_REAUTHORIZATION_REQUIRED"):
                state.resolve_uncertain_usage(verified_evidence=evidence, confirm_live=True, now=NOW)
            self.assertEqual(state.get_order_for_usage(usage_id=leg["usage_id"])["usage_status"], "REVIEW_REQUIRED")
            self.assertEqual(state.get_usage(usage_id=leg["usage_id"])["reserved_amount_u"], "10")

    def test_pending_request_cannot_be_granted_after_credential_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state = AutoTradeState(Path(tempdir) / "state" / "auto.sqlite3")
            state.initialize()
            strategy = state.register_strategy(profile_id="profile-id", strategy_name="rotated")
            scope = {
                "trade_types": ["SPOT"], "symbols": ["BTCUSDT"], "all_symbols": False,
                "max_single_amount": "100", "max_total_amount": "1000", "valid_hours": "24",
            }
            request = state.ensure_authorization(
                strategy_id=strategy["strategy_id"], scope=scope, credential_fingerprint=SCOPE_CREDENTIAL, now=NOW,
            )
            with self.assertRaisesRegex(ValueError, "AUTHORIZATION_CREDENTIAL_REAUTHORIZATION_REQUIRED"):
                state.grant_authorization(
                    strategy_id=strategy["strategy_id"], request_id=request["request_id"],
                    scope_signature=request["scope_signature"], confirm_live=True,
                    credential_fingerprint="replacement-credential-fingerprint", now=NOW,
                )
            historical = state.get_authorization_request(
                strategy_id=strategy["strategy_id"], request_id=request["request_id"], now=NOW,
            )
            self.assertEqual(historical["request_status"], "PENDING")
            replacement = state.ensure_authorization(
                strategy_id=strategy["strategy_id"], scope=scope,
                credential_fingerprint="replacement-credential-fingerprint", now=NOW,
            )
            self.assertNotEqual(request["request_id"], replacement["request_id"])
            self.assertNotEqual(request["scope_signature"], replacement["scope_signature"])

    def test_snapshot_is_pure_select_and_returns_safe_reserved_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            leg = group["legs"][0]
            statements: list[str] = []
            real_connect = state._connect

            def tracked_connect():
                connection = real_connect()
                connection.set_trace_callback(statements.append)
                return connection

            with mock.patch.object(state, "_connect", side_effect=tracked_connect):
                snapshot = state.read_delegated_submission_group(
                    authorization_id=authorization["authorization_id"],
                    submission_group_id=group["submission_group_id"],
                    request_fingerprint=FINGERPRINT,
                    usage_ids=[leg["usage_id"]],
                    client_order_ids=[leg["client_order_id"]],
                    now=NOW + timedelta(seconds=1),
                )

        self.assertEqual(snapshot["authorization_id"], authorization["authorization_id"])
        self.assertEqual(snapshot["strategy_id"], strategy["strategy_id"])
        self.assertEqual(snapshot["profile_id"], "profile-id")
        self.assertEqual(snapshot["scope_signature"], authorization["scope_signature"])
        self.assertEqual(snapshot["submission_group_id"], group["submission_group_id"])
        self.assertEqual(snapshot["usage_count"], 1)
        self.assertEqual(snapshot["usage_ids"], [leg["usage_id"]])
        self.assertEqual(snapshot["client_order_ids"], [leg["client_order_id"]])
        self.assertGreater(snapshot["expires_at"], int(NOW.timestamp()))
        forbidden = ("BEGIN", "UPDATE", "INSERT", "DELETE", "COMMIT", "ROLLBACK")
        self.assertFalse(
            any(statement.lstrip().upper().startswith(forbidden) for statement in statements),
            statements,
        )

    def test_snapshot_rejects_binding_status_expiry_and_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, _strategy, authorization, group = prepared_state(tempdir)
            leg = group["legs"][0]
            common = {
                "authorization_id": authorization["authorization_id"],
                "submission_group_id": group["submission_group_id"],
                "request_fingerprint": FINGERPRINT,
                "usage_ids": [leg["usage_id"]],
                "client_order_ids": [leg["client_order_id"]],
                "now": NOW + timedelta(seconds=1),
            }
            for field, value in (
                ("request_fingerprint", "b" * 64),
                ("usage_ids", ["use_wrong"]),
                ("client_order_ids", ["client-wrong"]),
                ("submission_group_id", "grp_wrong"),
            ):
                with self.subTest(field=field):
                    with self.assertRaises((ValueError, RuntimeError)):
                        state.read_delegated_submission_group(**(common | {field: value}))

            with self.assertRaises((ValueError, RuntimeError)):
                state.read_delegated_submission_group(
                    **(common | {"now": NOW + timedelta(hours=25)})
                )

            state.disable_automatic_trading(
                reason="SUBMISSION_STATE_UNCERTAIN",
                now=NOW,
            )
            with self.assertRaisesRegex(ValueError, "AUTO_TRADE_DISABLED"):
                state.read_delegated_submission_group(**common)

    def test_snapshot_rejects_usage_that_is_no_longer_reserved(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, _strategy, authorization, group = prepared_state(tempdir)
            leg = group["legs"][0]
            state.settle_usage(
                usage_id=leg["usage_id"],
                outcome="REVIEW_REQUIRED",
                now=NOW + timedelta(seconds=1),
            )
            with self.assertRaises((ValueError, RuntimeError)):
                state.read_delegated_submission_group(
                    authorization_id=authorization["authorization_id"],
                    submission_group_id=group["submission_group_id"],
                    request_fingerprint=FINGERPRINT,
                    usage_ids=[leg["usage_id"]],
                    client_order_ids=[leg["client_order_id"]],
                    now=NOW + timedelta(seconds=2),
                )


class DurableAutoGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        from weex_mcp_gateway import _require_runtime_package

        if importlib.util.find_spec("weex_mcp") is None:
            self.skipTest("fixed MCP 0.1.0 runtime is required")
        _require_runtime_package("0.1.0")
        from weex_mcp import execution_authorization, trade_execution

        self.authorization_model = execution_authorization
        self.execution_model = trade_execution

    def _issue(
        self, state, strategy, authorization, group, *, issued_at=None,
        duration=300_000, conditional_type=None, credential_fingerprint=SCOPE_CREDENTIAL,
    ):
        client_order_ids = [leg["client_order_id"] for leg in group["legs"]]
        grant, prepared = self._build_grant(
            client_order_ids, issued_at=issued_at, duration=duration,
            conditional_type=conditional_type, credential_fingerprint=credential_fingerprint,
        )
        issued = state.issue_execution_grant(
            submission_group_id=group["submission_group_id"], authorization_id=authorization["authorization_id"],
            strategy_id=strategy["strategy_id"], profile_id="profile-id", request_fingerprint=FINGERPRINT,
            client_order_ids=client_order_ids, grant=grant, prepared=prepared.to_dict(),
        )
        return issued, prepared

    def _build_grant(
        self, client_order_ids, *, grant_id="grant-1", issued_at=None, duration=300_000,
        conditional_type=None, credential_fingerprint=SCOPE_CREDENTIAL,
    ):
        issued_at = issued_at if issued_at is not None else int(NOW.timestamp() * 1_000) + 100
        expires_at = issued_at + duration
        orders = [
            {"symbol": "BTCUSDT", "side": "BUY", "order_type": "MARKET", "quantity": "1", "client_order_id": client_id}
            for client_id in client_order_ids
        ]
        batch = len(orders) > 1
        action = "place_batch_orders" if batch else "place_order"
        market = "spot"
        arguments = {"orders": orders} if batch else orders[0]
        if conditional_type is not None:
            market = "futures"
            action = "place_conditional_order"
            arguments = {
                "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG",
                "conditional_type": conditional_type, "quantity": "1", "price": "10",
                "trigger_price": "11", "client_algo_id": client_order_ids[0],
            }
        prepared = self.execution_model.build_prepared_mutation(
            tool_name="trade_" + action, action=action, market=market, trading_mode="live",
            canonical_arguments={"market": market, "trading_mode": "live", **arguments},
            route_fingerprint="sha256:" + "b" * 64, credential_fingerprint=credential_fingerprint,
            precondition=self.execution_model.Precondition("STATIC", "sha256:" + "c" * 64, issued_at, expires_at, {}),
            risk_facts={}, reconciliation_template={}, binding_valid_until=None, resolved_valid_until=None,
            prepare_expires_at=expires_at,
        )
        grant = self.authorization_model.ExecutionGrant(
            grant_id=grant_id, state="ISSUED", principal_id="profile-id", account_binding_id="account-id",
            credential_fingerprint=prepared.credential_fingerprint, tool_name=prepared.tool_name,
            prepared_artifact_digest=prepared.prepared_artifact_digest,
            execution_binding_digest=prepared.execution_binding_digest, issued_at=issued_at, expires_at=expires_at,
        )
        return grant, prepared

    def _atomic_request(self, strategy, authorization, *, suffix="1", now_epoch=None, issued_at=NOW, duration=300_000):
        submission_group_id = f"grp_atomic{suffix}"
        client_order_ids = [f"wxa_atomic{suffix}-{index}" for index in range(2)]
        grant, prepared = self._build_grant(
            client_order_ids, grant_id=f"auto_{submission_group_id}",
            issued_at=int(issued_at.timestamp() * 1_000), duration=duration,
        )
        return {
            "submission_group_id": submission_group_id,
            "strategy_id": strategy["strategy_id"],
            "authorization_id": authorization["authorization_id"],
            "profile_id": "profile-id", "idempotency_key": "atomic-key",
            "request_fingerprint": FINGERPRINT, "client_order_ids": client_order_ids,
            "legs": [{
                "leg_id": f"leg-{index}", "leg_index": index, "leg_type": "BATCH_CHILD",
                "module": "SPOT", "symbol": "BTCUSDT", "estimated_amount_u": "10",
                "valuation_source": "unit-test", "side": "BUY", "order_type": "MARKET", "quantity": "1",
            } for index in range(2)],
            "grant": grant, "prepared": prepared.to_dict(),
            "now_epoch": now_epoch if now_epoch is not None else NOW.timestamp,
        }

    def test_atomic_group_rolls_back_reservations_events_and_quota_when_grant_insert_fails(self) -> None:
        from weex_auto_trade_state import StateConflictError

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _older_group = prepared_state(tempdir)
            request = self._atomic_request(strategy, authorization)
            existing_events = state.list_events(strategy_id=strategy["strategy_id"])
            with closing(sqlite3.connect(state.db_path)) as connection, connection:
                connection.execute(
                    "CREATE TRIGGER stop_grant BEFORE INSERT ON auto_execution_grants "
                    "BEGIN SELECT RAISE(ABORT, 'test interrupted grant insertion'); END"
                )
            with self.assertRaises(StateConflictError):
                state._reserve_and_issue_execution_grant(**request)
            with closing(sqlite3.connect(state.db_path)) as connection, connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM authorization_usage").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_trade_orders").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_execution_grants").fetchone()[0], 0)
                self.assertEqual(connection.execute("SELECT reserved_amount_u FROM authorizations").fetchone()[0], "10")
                connection.execute("DROP TRIGGER stop_grant")
            self.assertEqual(state.list_events(strategy_id=strategy["strategy_id"]), existing_events)

            group = state._reserve_and_issue_execution_grant(**request)
            self.assertEqual([leg["client_order_id"] for leg in group["legs"]], request["client_order_ids"])
            self.assertEqual(state.load(**self._binding(group["execution_grant"])).grant.state, "ISSUED")
            restarted = AutoTradeState(state.db_path)
            restarted.recover_interrupted_grants()
            restarted.recover_interrupted_grants()
            self.assertEqual(
                [restarted.get_usage(usage_id=leg["usage_id"])["status"] for leg in group["legs"]],
                ["RELEASED", "RELEASED"],
            )
            with closing(sqlite3.connect(state.db_path)) as connection:
                self.assertEqual(connection.execute("SELECT reserved_amount_u FROM authorizations").fetchone()[0], "10")

    def test_atomic_group_rechecks_prepared_and_authorization_expiry_before_grant_commit(self) -> None:
        for issued_at, duration, expected_error in (
            (NOW, 1_000, "DELEGATED_EXECUTION_GRANT_EXPIRED"),
            (NOW + timedelta(hours=24, seconds=-1), 300_000, "AUTHORIZATION_NOT_ACTIVE"),
        ):
            with self.subTest(expected_error=expected_error), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, _older_group = prepared_state(tempdir)
                clock = iter((issued_at.timestamp(), issued_at.timestamp() + 1))
                request = self._atomic_request(
                    strategy, authorization, now_epoch=lambda: next(clock), issued_at=issued_at, duration=duration,
                )
                with self.assertRaisesRegex(ValueError, expected_error):
                    state._reserve_and_issue_execution_grant(**request)
                with closing(sqlite3.connect(state.db_path)) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM authorization_usage").fetchone()[0], 1)
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_execution_grants").fetchone()[0], 0)
                    self.assertEqual(connection.execute("SELECT reserved_amount_u FROM authorizations").fetchone()[0], "10")

    def test_atomic_concurrent_same_key_persists_one_group_and_one_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _older_group = prepared_state(tempdir)

            def reserve(suffix):
                store = AutoTradeState(state.db_path)
                return store._reserve_and_issue_execution_grant(**self._atomic_request(strategy, authorization, suffix=suffix))

            with ThreadPoolExecutor(max_workers=2) as pool:
                groups = list(pool.map(reserve, ("1", "2")))
            self.assertCountEqual([group["replayed"] for group in groups], [False, True])
            self.assertEqual(groups[0]["submission_group_id"], groups[1]["submission_group_id"])
            self.assertEqual(groups[0]["legs"], groups[1]["legs"])
            with closing(sqlite3.connect(state.db_path)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_execution_grants").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT reserved_amount_u FROM authorizations").fetchone()[0], "30")

    @staticmethod
    def _binding(grant):
        return {field: getattr(grant, field) for field in ("grant_id", "principal_id", "account_binding_id", "tool_name")}

    def _claim(self, state, grant, *, now=None):
        return state.claim(
            **self._binding(grant), prepared_artifact_digest=grant.prepared_artifact_digest,
            execution_binding_digest=grant.execution_binding_digest,
            now=now if now is not None else grant.issued_at + 1,
        )

    def test_installed_mcp_denial_hook_settles_a_real_sqlite_batch_without_replay(self) -> None:
        from io import BytesIO
        from urllib.error import HTTPError

        from weex_mcp.adapters.trade_rest import SPOT_BATCH_ORDER_PATH, WeexTradeRestAdapter
        from weex_mcp.invocation_context import (
            AccountBinding, AuthenticatedInvocationContext, CorrelationContext, CredentialBinding, VerifiedPrincipal,
        )
        from weex_mcp.secret_provider import ResolvedWeexCredential, UnconfiguredSecretProvider
        from weex_mcp.trade_execution import execute_granted_mutation

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _ = prepared_state(tempdir)
            request = self._atomic_request(strategy, authorization)
            group = state._reserve_and_issue_execution_grant(**request)
            grant = group["execution_grant"]
            issued = state.load(**self._binding(grant))
            prepared = issued.prepared_mutation
            clock = grant.issued_at + 1
            context = AuthenticatedInvocationContext(
                principal=VerifiedPrincipal(grant.principal_id, "fixture", "local_profile_vault", clock, "local_process"),
                account_binding=AccountBinding(
                    grant.account_binding_id, grant.principal_id, frozenset({"spot"}), prepared.route_fingerprint,
                ),
                credential_binding=CredentialBinding(
                    "fixture-binding", grant.credential_fingerprint, frozenset(), {}, grant.expires_at,
                ),
                execution_grant=grant, correlation=CorrelationContext("fixture-rejection"),
            )
            credential = ResolvedWeexCredential(
                "fixture-key", "fixture-ak", "fixture-sk", "fixture-pp", frozenset(), grant.credential_fingerprint,
            )
            posts = []

            def deny(request, timeout):
                posts.append((request.get_method(), request.full_url))
                raise HTTPError(
                    request.full_url, 403, "fixture", None, BytesIO(b'{"code":-1056,"msg":"Denied before dispatch."}'),
                )

            adapter = WeexTradeRestAdapter(secret_provider=UnconfiguredSecretProvider())

            def write(artifact):
                return adapter._request(
                    market="spot", method="POST", path=SPOT_BATCH_ORDER_PATH, query={},
                    body={"symbol": "BTCUSDT", "orderList": [
                        {"newClientOrderId": row["client_order_id"]} for row in artifact.canonical_arguments["orders"]
                    ]},
                    credential=credential, mutation_action="batch_order",
                )

            def execute():
                return execute_granted_mutation(
                    tool_name=prepared.tool_name, arguments=prepared.canonical_arguments,
                    invocation_context=context, grant_consumer=state,
                    final_prepare=lambda: prepared, write=write, now=lambda: clock,
                )

            with mock.patch("weex_mcp.adapters.trade_rest._NO_REDIRECT_OPENER.open", side_effect=deny):
                self.assertEqual(execute()["class"], "definitive_rejection")
                self.assertEqual(state._proven_rejection_code(submission_group_id=group["submission_group_id"], grant=grant), "-1056")
                state.recover_interrupted_grants()
                self.assertEqual(execute()["class"], "invocation_rejected")
            self.assertEqual(posts, [("POST", f"https://api-spot.weex.com{SPOT_BATCH_ORDER_PATH}")])
            for leg in group["legs"]:
                usage = state.get_usage(usage_id=leg["usage_id"])
                self.assertEqual((usage["status"], usage["reserved_amount_u"]), ("RELEASED", "10"))

    def test_proven_rejection_atomically_releases_the_entire_bound_cohort_once(self) -> None:
        from weex_auto_trade_state import _auto_grant_digest
        from weex_order_intent_state import _default_runtime_models

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _older_group = prepared_state(tempdir)
            group = state._reserve_and_issue_execution_grant(**self._atomic_request(strategy, authorization))
            grant = group["execution_grant"]
            claim = self._claim(state, grant)
            outcome = {"class": "definitive_rejection", "write_attempted": True, "grant_disposition": "definitive_rejection"}
            fields = dict(self._binding(grant), claim_id=claim.claim_id,
                          terminal_state="DEFINITIVE_REJECTION", outcome_digest=_auto_grant_digest(outcome))
            proof = {"version": "1", "kind": "upstream_prewrite_denial", "upstream_code": "-1044"}
            runtime = _default_runtime_models()
            callback = getattr(state, "finalize_proven_rejection", None)
            if callback is None:
                state.finalize(**fields)
            else:
                with mock.patch("weex_mcp_gateway.load_persisted_grant_models", return_value=runtime) as loader:
                    callback(**fields, rejection_proof=proof)
                    restored = AutoTradeState(state.db_path)
                    restored.finalize_proven_rejection(**fields, rejection_proof=proof)
                self.assertEqual(loader.call_args.kwargs, {"expected_version": "0.1.0"})

            restored = AutoTradeState(state.db_path)
            restored.recover_interrupted_grants()
            self.assertTrue(restored.execution_grant_outcome_matches(
                submission_group_id=group["submission_group_id"], grant=grant, outcome=outcome,
            ))
            self.assertEqual(
                [(usage["status"], usage["reserved_amount_u"], usage["accepted_amount_u"])
                 for leg in group["legs"] for usage in [restored.get_usage(usage_id=leg["usage_id"])]],
                [("RELEASED", "10", "0"), ("RELEASED", "10", "0")],
            )
            self.assertEqual(restored._proven_rejection_code(submission_group_id=group["submission_group_id"], grant=grant), "-1044")
            events = [event for event in restored.list_events(strategy_id=strategy["strategy_id"])
                      if event["event_type"] == "USAGE_RELEASED"]
            self.assertCountEqual([event["usage_id"] for event in events], [leg["usage_id"] for leg in group["legs"]])
            self.assertEqual({event["payload"]["error_code"] for event in events}, {"-1044"})

    def test_proven_rejection_requires_exact_proof_and_cannot_upgrade_an_old_terminal(self) -> None:
        from weex_auto_trade_state import _auto_grant_digest
        from weex_order_intent_state import _default_runtime_models

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _older_group = prepared_state(tempdir)
            group = state._reserve_and_issue_execution_grant(**self._atomic_request(strategy, authorization))
            grant = group["execution_grant"]
            claim = self._claim(state, grant)
            outcome = {"class": "definitive_rejection", "write_attempted": True, "grant_disposition": "definitive_rejection"}
            fields = dict(self._binding(grant), claim_id=claim.claim_id,
                          terminal_state="DEFINITIVE_REJECTION", outcome_digest=_auto_grant_digest(outcome))
            proof = {"version": "1", "kind": "upstream_prewrite_denial", "upstream_code": "-1044"}
            runtime = _default_runtime_models()
            with mock.patch("weex_mcp_gateway.load_persisted_grant_models", return_value=runtime):
                callback = getattr(state, "finalize_proven_rejection", lambda **_: None)
                for invalid in ({**proof, "upstream_code": "-1047"}, {**proof, "upstream_code": []}, {**proof, "extra": True}):
                    with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                        callback(**fields, rejection_proof=invalid)
                with self.assertRaises(ValueError):
                    callback(**{**fields, "claim_id": "wrong-claim"}, rejection_proof=proof)
                state.finalize(**fields)
                with self.assertRaises(ValueError):
                    callback(**fields, rejection_proof=proof)
            state.recover_interrupted_grants()
            self.assertTrue(all(state.get_usage(usage_id=leg["usage_id"])["status"] == "REVIEW_REQUIRED" for leg in group["legs"]))
            self.assertIsNone(state._proven_rejection_code(submission_group_id=group["submission_group_id"], grant=grant))
            self.assertFalse(any(event["event_type"] == "USAGE_RELEASED" for event in state.list_events()))

    def test_proven_rejection_rolls_back_all_changes_if_release_event_cannot_persist(self) -> None:
        from weex_auto_trade_state import StateConflictError, _auto_grant_digest
        from weex_order_intent_state import _default_runtime_models

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _older_group = prepared_state(tempdir)
            group = state._reserve_and_issue_execution_grant(**self._atomic_request(strategy, authorization))
            grant = group["execution_grant"]
            claim = self._claim(state, grant)
            outcome = {"class": "definitive_rejection", "write_attempted": True, "grant_disposition": "definitive_rejection"}
            runtime = _default_runtime_models()
            with closing(sqlite3.connect(state.db_path)) as connection, connection:
                connection.execute(
                    "CREATE TRIGGER stop_release_event BEFORE INSERT ON authorization_events "
                    "WHEN NEW.event_type = 'USAGE_RELEASED' AND EXISTS (SELECT 1 FROM authorization_events "
                    "WHERE event_type = 'USAGE_RELEASED') BEGIN SELECT RAISE(ABORT, 'test release event failure'); END"
                )
            with (mock.patch("weex_mcp_gateway.load_persisted_grant_models", return_value=runtime),
                  self.assertRaises(StateConflictError)):
                state.finalize_proven_rejection(
                    **self._binding(grant), claim_id=claim.claim_id, terminal_state="DEFINITIVE_REJECTION",
                    outcome_digest=_auto_grant_digest(outcome),
                    rejection_proof={"version": "1", "kind": "upstream_prewrite_denial", "upstream_code": "-1044"},
                )
            self.assertFalse(state.execution_grant_outcome_matches(
                submission_group_id=group["submission_group_id"], grant=grant, outcome=outcome,
            ))
            for leg in group["legs"]:
                usage = state.get_usage(usage_id=leg["usage_id"])
                self.assertEqual((usage["status"], usage["reserved_amount_u"]), ("RESERVED", "30"))
            self.assertFalse(any(event["event_type"] == "USAGE_RELEASED" for event in state.list_events()))

    def test_legacy_authorization_without_credential_binding_cannot_issue_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir, credential_fingerprint=None)
            with self.assertRaisesRegex(ValueError, "AUTHORIZATION_CREDENTIAL_REAUTHORIZATION_REQUIRED"):
                self._issue(state, strategy, authorization, group)

    def test_grant_issue_rejects_prepared_artifact_from_replacement_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            with self.assertRaisesRegex(ValueError, "AUTHORIZATION_CREDENTIAL_REAUTHORIZATION_REQUIRED"):
                self._issue(state, strategy, authorization, group, credential_fingerprint="replacement-credential-fingerprint")
            issued, _prepared = self._issue(state, strategy, authorization, group)
            self.assertEqual(issued.credential_fingerprint, SCOPE_CREDENTIAL)

    def test_local_prepare_failure_cannot_release_a_group_with_a_claimed_grant(self) -> None:
        for claimed, expected, balance in ((False, "RELEASED", "0"), (True, "REVIEW_REQUIRED", "10")):
            with self.subTest(claimed=claimed), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir)
                if claimed:
                    grant, _prepared = self._issue(state, strategy, authorization, group)
                    self.assertIsInstance(self._claim(state, grant), self.authorization_model.GrantClaim)
                result = state.settle_usage(
                    usage_id=group["legs"][0]["usage_id"], outcome="RELEASED", error_code="not_sent",
                    require_unissued=True, now=NOW + timedelta(seconds=1),
                )
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["reserved_amount_u"], balance)

    def test_conditional_grant_binds_the_reserved_stop_type(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir, conditional=True)
            with self.assertRaisesRegex(ValueError, "DELEGATED_SUBMISSION_GROUP_MISMATCH"):
                self._issue(state, strategy, authorization, group, conditional_type="TAKE_PROFIT")

            grant, prepared = self._issue(
                state, strategy, authorization, group, conditional_type="STOP"
            )
            self.assertEqual(prepared.tool_name, "trade_place_conditional_order")
            self.assertEqual(prepared.canonical_arguments["conditional_type"], "STOP")
            self.assertIsInstance(self._claim(state, grant), self.authorization_model.GrantClaim)

    def test_concurrent_claim_is_durable_once_and_wrong_binding_cannot_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            grant, prepared = self._issue(state, strategy, authorization, group)
            restored = AutoTradeState(state.db_path)
            issued = restored.load(**self._binding(grant))
            self.assertEqual(issued.grant, grant)
            self.assertEqual(issued.prepared_mutation.to_dict(), prepared.to_dict())
            with self.assertRaises((ValueError, RuntimeError)):
                restored.claim(
                    **(self._binding(grant) | {"principal_id": "wrong-profile"}),
                    prepared_artifact_digest=grant.prepared_artifact_digest,
                    execution_binding_digest=grant.execution_binding_digest, now=grant.issued_at + 1,
                )

            def attempt(store):
                try:
                    return self._claim(store, grant)
                except (ValueError, RuntimeError):
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                claims = list(pool.map(attempt, (state, restored)))
            self.assertEqual(sum(isinstance(claim, self.authorization_model.GrantClaim) for claim in claims), 1)
            with self.assertRaises((ValueError, RuntimeError)):
                restored.load(**self._binding(grant))

    def test_expired_or_revoked_grant_returns_terminal_receipt_without_releasing_quota(self) -> None:
        for reason in ("grant_expired", "revoked"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir)
                authorization_expiry = int((NOW + timedelta(hours=24)).timestamp() * 1_000)
                issue_time = authorization_expiry - 100 if reason == "grant_expired" else int(NOW.timestamp() * 1_000)
                grant, prepared = self._issue(state, strategy, authorization, group, issued_at=issue_time)
                if reason == "revoked":
                    state.revoke_authorization(
                        strategy_id=strategy["strategy_id"], authorization_id=authorization["authorization_id"],
                        now=NOW + timedelta(milliseconds=1),
                    )
                    claim_time = issue_time + 2
                else:
                    self.assertEqual(grant.expires_at, authorization_expiry)
                    self.assertGreater(prepared.expires_at, grant.expires_at)
                    claim_time = grant.expires_at
                receipt = self._claim(state, grant, now=claim_time)
                self.assertIsInstance(receipt, self.authorization_model.GrantTerminalReceipt)
                self.assertEqual(receipt.reason, reason)
                self.assertEqual(receipt.outcome_digest, self.authorization_model.NOT_SENT_TERMINAL_OUTCOME_DIGEST)
                self.assertEqual(state.get_usage(usage_id=group["legs"][0]["usage_id"])["reserved_amount_u"], "10")
                with self.assertRaises((ValueError, RuntimeError)):
                    self._claim(state, grant, now=claim_time)

    def test_recover_not_sent_releases_each_leg_once_after_restart(self) -> None:
        for terminal in ("never_claimed", "expired_claim", "finalized"):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir, batch=True)
                grant, _prepared = self._issue(state, strategy, authorization, group)
                digest = self.authorization_model.NOT_SENT_TERMINAL_OUTCOME_DIGEST
                if terminal == "expired_claim":
                    receipt = self._claim(state, grant, now=grant.expires_at)
                    self.assertIsInstance(receipt, self.authorization_model.GrantTerminalReceipt)
                    self.assertEqual(receipt.outcome_digest, digest)
                elif terminal == "finalized":
                    claim = self._claim(state, grant)
                    state.finalize(
                        **self._binding(grant), claim_id=claim.claim_id,
                        terminal_state="NOT_SENT_TERMINAL", outcome_digest=digest,
                    )
                    state.settle_usage(usage_id=group["legs"][0]["usage_id"], outcome="REVIEW_REQUIRED", now=NOW)

                restored = AutoTradeState(state.db_path)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(lambda store: store.recover_interrupted_grants(), (restored, AutoTradeState(state.db_path))))
                for leg in group["legs"]:
                    usage = restored.get_usage(usage_id=leg["usage_id"])
                    self.assertEqual(usage["status"], "RELEASED")
                    self.assertEqual(usage["reserved_amount_u"], "0")
                    self.assertEqual(usage["accepted_amount_u"], "0")
                events = restored.list_events(strategy_id=strategy["strategy_id"])
                self.assertCountEqual(
                    [event["usage_id"] for event in events if event["event_type"] == "USAGE_RELEASED"],
                    [leg["usage_id"] for leg in group["legs"]],
                )
                replay = restored.get_submission_group_by_idempotency(
                    authorization_id=authorization["authorization_id"],
                    idempotency_key="delegated-idempotency", request_fingerprint=FINGERPRINT,
                )
                self.assertTrue(replay["replayed"])
                self.assertEqual([leg["status"] for leg in replay["legs"]], ["RELEASED", "RELEASED"])
                with self.assertRaises((ValueError, RuntimeError)):
                    self._claim(restored, grant)

    def test_reconciliation_binding_requires_a_verified_claimed_order_artifact(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            usage_id = group["legs"][0]["usage_id"]
            self.assertIsNone(state.get_order_reconciliation_binding(usage_id=usage_id))

            grant, prepared = self._issue(state, strategy, authorization, group)
            self.assertIsNone(state.get_order_reconciliation_binding(usage_id=usage_id))
            claim = self._claim(state, grant)
            expected = {
                "credential_fingerprint": prepared.credential_fingerprint,
                "route_fingerprint": prepared.route_fingerprint,
            }
            self.assertEqual(state.get_order_reconciliation_binding(usage_id=usage_id), expected)
            state.finalize(
                **self._binding(grant), claim_id=claim.claim_id,
                terminal_state="ACCEPTED", outcome_digest="sha256:" + "9" * 64,
            )
            state.record_order(
                usage_id=usage_id, weex_order_id="123", side="BUY", order_type="MARKET",
                quantity="1", price=None, now=NOW,
            )
            state.settle_usage(usage_id=usage_id, outcome="ACCEPTED", now=NOW)
            self.assertEqual(state.get_order_reconciliation_binding(usage_id=usage_id), expected)
            altered = prepared.to_dict()
            altered["route_fingerprint"] = "sha256:" + "7" * 64
            with closing(sqlite3.connect(state.db_path)) as connection, connection:
                connection.execute(
                    "UPDATE auto_execution_grants SET prepared_json = ? WHERE grant_id = ?",
                    (json.dumps(altered), grant.grant_id),
                )
            self.assertIsNone(state.get_order_reconciliation_binding(usage_id=usage_id))

    def test_restore_retains_native_claimed_binding_and_known_zero_send(self) -> None:
        for terminal in ("claimed", "not_sent", "rejection"):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir)
                usage_id = group["legs"][0]["usage_id"]
                grant, prepared = self._issue(state, strategy, authorization, group)
                if terminal != "issued":
                    claim = self._claim(state, grant)
                    if terminal == "not_sent":
                        state.finalize(
                            **self._binding(grant), claim_id=claim.claim_id, terminal_state="NOT_SENT_TERMINAL",
                            outcome_digest=self.authorization_model.NOT_SENT_TERMINAL_OUTCOME_DIGEST,
                        )
                    elif terminal == "rejection":
                        state.finalize(
                            **self._binding(grant), claim_id=claim.claim_id, terminal_state="DEFINITIVE_REJECTION",
                            outcome_digest=self.execution_model.canonical_object_digest({
                                "class": "definitive_rejection", "write_attempted": True,
                                "grant_disposition": "definitive_rejection",
                            }),
                        )
                snapshot = state.snapshot_state(now=NOW + timedelta(seconds=10))
                restored = state.restore_state(snapshot_id=snapshot["snapshot_id"], now=NOW + timedelta(seconds=20))
                self.assertEqual(restored["status"], "STATE_RESTORED_DISABLED")
                self.assertEqual(state.get_usage(usage_id=usage_id)["status"], "RESERVED")
                state.recover_interrupted_grants()
                if terminal in ("claimed", "rejection"):
                    self.assertEqual(state.get_usage(usage_id=usage_id)["status"], "REVIEW_REQUIRED")
                    self.assertEqual(state.get_usage(usage_id=usage_id)["reserved_amount_u"], "10")
                    self.assertEqual(state.get_order_reconciliation_binding(usage_id=usage_id), {
                        "credential_fingerprint": prepared.credential_fingerprint,
                        "route_fingerprint": prepared.route_fingerprint,
                    })
                else:
                    self.assertEqual(state.get_usage(usage_id=usage_id)["status"], "RELEASED")

    def test_restore_cannot_prove_no_send_from_a_snapshot_taken_before_a_later_claim(self) -> None:
        from weex_auto_trade_state import StateRestoreAccountBindingError

        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            usage_id = group["legs"][0]["usage_id"]
            grant, prepared = self._issue(state, strategy, authorization, group)
            snapshot = state.snapshot_state(now=NOW + timedelta(seconds=10))
            claim = self._claim(state, grant, now=grant.issued_at + 20_000)
            self.assertIsInstance(claim, self.authorization_model.GrantClaim)
            with self.assertRaises(StateRestoreAccountBindingError):
                state.restore_state(snapshot_id=snapshot["snapshot_id"], now=NOW + timedelta(seconds=30))
            state.recover_interrupted_grants()
            self.assertEqual(state.get_usage(usage_id=usage_id)["status"], "REVIEW_REQUIRED")
            self.assertEqual(state.get_usage(usage_id=usage_id)["reserved_amount_u"], "10")
            self.assertEqual(state.get_order_reconciliation_binding(usage_id=usage_id), {
                "credential_fingerprint": prepared.credential_fingerprint,
                "route_fingerprint": prepared.route_fingerprint,
            })

    def test_scoped_replay_filters_other_strategies_before_matching_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, _group = prepared_state(tempdir)
            params = {"authorization_id": authorization["authorization_id"],
                      "idempotency_key": "delegated-idempotency"}
            self.assertIsNone(state.get_submission_group_by_idempotency(
                **params, request_fingerprint="b" * 64, strategy_id="not-owner",
            ))
            self.assertTrue(state.get_submission_group_by_idempotency(
                **params, request_fingerprint=FINGERPRINT, strategy_id=strategy["strategy_id"],
            )["replayed"])

    def test_recover_not_sent_keeps_group_held_if_digest_or_order_evidence_conflicts(self) -> None:
        for conflict in ("digest", "order"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir, batch=True)
                grant, _prepared = self._issue(state, strategy, authorization, group)
                receipt = self._claim(state, grant, now=grant.expires_at)
                self.assertIsInstance(receipt, self.authorization_model.GrantTerminalReceipt)
                if conflict == "digest":
                    with closing(sqlite3.connect(state.db_path)) as connection, connection:
                        connection.execute(
                            "UPDATE auto_execution_grants SET outcome_digest = ? WHERE grant_id = ?",
                            ("sha256:" + "1" * 64, grant.grant_id),
                        )
                else:
                    state.record_order(
                        usage_id=group["legs"][0]["usage_id"], weex_order_id="123",
                        side="BUY", order_type="MARKET", quantity="1", price=None, now=NOW,
                    )

                restored = AutoTradeState(state.db_path)
                restored.recover_interrupted_grants()
                for leg in group["legs"]:
                    usage = restored.get_usage(usage_id=leg["usage_id"])
                    self.assertEqual(usage["status"], "REVIEW_REQUIRED")
                    self.assertEqual(usage["reserved_amount_u"], "20")
                self.assertFalse(any(
                    event["event_type"] == "USAGE_RELEASED"
                    for event in restored.list_events(strategy_id=strategy["strategy_id"])
                ))

    def test_interrupted_native_claim_and_unprojected_partial_hold_reserved_quota(self) -> None:
        for terminal in (False, True):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as tempdir:
                state, strategy, authorization, group = prepared_state(tempdir, batch=True)
                grant, _prepared = self._issue(state, strategy, authorization, group)
                claim = self._claim(state, grant)
                outcome = {"class": "partial", "grant_disposition": "review_required", "write_attempted": True}
                binding = {"submission_group_id": group["submission_group_id"], "grant": grant}
                if terminal:
                    state.finalize(
                        **self._binding(grant), claim_id=claim.claim_id, terminal_state="REVIEW_REQUIRED",
                        outcome_digest=self.execution_model.canonical_object_digest(outcome),
                    )
                    self.assertTrue(state.execution_grant_outcome_matches(**binding, outcome=outcome))
                    self.assertFalse(state.execution_grant_outcome_matches(
                        **binding, outcome={**outcome, "class": "unknown"},
                    ))
                    self.assertFalse(state.execution_grant_outcome_matches(
                        **{**binding, "submission_group_id": "wrong-group"}, outcome=outcome,
                    ))
                    state.settle_usage(usage_id=group["legs"][0]["usage_id"], outcome="ACCEPTED", now=NOW)

                restored = AutoTradeState(state.db_path)
                restored.recover_interrupted_grants()
                restored.recover_interrupted_grants()
                first, second = [restored.get_usage(usage_id=item["usage_id"]) for item in group["legs"]]
                self.assertEqual(second["status"], "REVIEW_REQUIRED")
                self.assertEqual(second["reserved_amount_u"], "10" if terminal else "20")
                self.assertEqual(first["status"], "ACCEPTED" if terminal else "REVIEW_REQUIRED")
                with self.assertRaises((ValueError, RuntimeError)):
                    self._claim(restored, grant)

    def test_native_group_cannot_release_usage_from_absence(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            state, strategy, authorization, group = prepared_state(tempdir)
            grant, _prepared = self._issue(state, strategy, authorization, group)
            self._claim(state, grant)
            state.recover_interrupted_grants()
            leg = group["legs"][0]
            evidence = build_verified_usage_evidence({
                "outcome": "RELEASED", "evidence_source": "WEEX_SPOT_ORDER_NOT_FOUND", "weex_order_id": None,
                "usage_id": leg["usage_id"], "strategy_id": strategy["strategy_id"],
                "authorization_id": authorization["authorization_id"], "submission_group_id": group["submission_group_id"],
                "leg_id": leg["leg_id"], "client_order_id": leg["client_order_id"], "module": "SPOT", "symbol": "BTCUSDT",
                "side": "BUY", "order_type": "MARKET", "quantity": "1", "price": None,
            })
            with self.assertRaises((ValueError, RuntimeError)):
                state.resolve_uncertain_usage(verified_evidence=evidence, confirm_live=True, now=NOW)
            self.assertEqual(state.get_usage(usage_id=leg["usage_id"])["reserved_amount_u"], "10")


if __name__ == "__main__":
    unittest.main()
