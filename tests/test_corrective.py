import tests._isolation  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agy_toolkit import universal_session_start as start, hook_telemetry, discover


class Corrective(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / "hidden-vault"
        self.enterContext(patch.object(start, "ROOT_DIR", str(self.root)))
        self.enterContext(patch.object(start, "PERSONAL_DIR", str(self.private)))
        self.enterContext(
            patch.object(start, "trigger_incremental_mining", return_value=(1, False))
        )

    def test_private_descendants_and_alias(self):
        for path in (self.private / "child", self.root / "hidden-vault-public"):
            file = path / ".agents/staging/candidates.jsonl"
            file.parent.mkdir(parents=True)
            file.write_text(
                json.dumps(dict(status="pending_human_review", raw=path.name))
            )
        (self.root / "alias").symlink_to(self.private / "child")
        text = start.build_briefing_for_workspace(str(self.root))
        self.assertNotIn("child", text)
        self.assertIn("hidden-vault-public", text)
        self.assertNotIn("DO NOT modify", text)

    def test_empty_and_failed(self):
        text, stats = start.build_briefing_with_telemetry(str(self.root))
        self.assertNotIn("MANDATORY", text)
        self.assertEqual(stats["scan_status"], "empty")
        path = self.root / ".agents/staging/candidates.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{")
        self.assertEqual(
            start.build_briefing_with_telemetry(str(self.root))[1]["scan_status"],
            "failed",
        )

    def test_sensitive_reasons(self):
        marker = "correction-marker"
        event = hook_telemetry.build_sanitized_record(
            "Stop", dict(decision_reason=marker, escalation_reason=marker)
        )
        self.assertNotIn(marker, str(event))
        discover.record_pending_discovery_trigger(
            str(self.root), trigger_type="supervisor_redirect", evidence_ref=marker
        )
        self.assertNotIn(marker, str(discover.load_pending_trigger(str(self.root))))

    def test_terminal_outcomes(self):
        from agy_toolkit.post_tool_use import build_post_tool_record

        for status in (
            "canceled",
            "cancelled",
            "denied",
            "timeout",
            "failed",
            "running",
            "incomplete",
        ):
            for name in ("edit_file", "run_command"):
                record = build_post_tool_record(
                    dict(
                        status=status, toolCall=dict(name=name), exitCode=0, result="ok"
                    ),
                    str(self.root),
                )
                self.assertNotEqual(record["outcome"], "succeeded", status)
        self.assertEqual(
            build_post_tool_record(
                dict(toolCall=dict(name="edit_file")), str(self.root)
            )["outcome"],
            "unknown",
        )

    def test_roundtrip(self):
        from agy_eval.schema import validate_record

        events = []
        for ws in ("a/project", "b/project"):
            for hook in ("SessionStart", "PreToolUse", "PostToolUse", "Stop"):
                record = hook_telemetry.build_sanitized_record(
                    hook,
                    {
                        "workspace": str(self.root / ws),
                        "duration_ms": 2,
                        "_host_payload": {
                            "conversationId": "private-id",
                            "sessionId": "s",
                            "toolCall": {"name": "edit_file", "id": "a"},
                        },
                    },
                )
                self.assertNotIn("private-id", str(record))
                events.append(validate_record(record))
        self.assertEqual(events[1].session, events[2].session)
        self.assertNotEqual(events[0].session, events[4].session)
        self.assertEqual(events[2].get("tool"), "edit_file")
        self.assertEqual(events[2].get("permission_outcome"), "unknown")

    def test_delayed_delivery_and_revision(self):
        from agy_toolkit.objective_guard import resolve_or_create_session_contract
        from agy_toolkit.post_tool_use import (
            build_post_tool_record,
            append_post_tool_record,
        )
        from agy_toolkit.universal_stop_miner import _correlate_post_tool_records
        from agy_toolkit.outcome_store import OutcomeStore

        ws = str(self.root)
        payload = dict(
            conversationId="one",
            cwd=ws,
            lastUserInput="Fix failure in a.py",
            toolCall=dict(id="a", name="edit_file"),
            status="DONE",
        )
        first, _, _ = resolve_or_create_session_contract(payload, ws)
        store = OutcomeStore(ws)
        rec = build_post_tool_record(payload, ws)
        append_post_tool_record(ws, "one", rec)
        obj = store.get_objective(first["objective_id"])
        self.assertEqual(len(_correlate_post_tool_records(ws, "one", obj)[0]), 1)
        revised = store.update_criteria_set(
            first["objective_id"], [], verification_plan={"steps": ["rerun"]}
        )
        self.assertFalse(_correlate_post_tool_records(ws, "one", revised)[0])
        payload["lastUserInput"] = "New task: Implement b.py"
        second, _, _ = resolve_or_create_session_contract(payload, ws)
        self.assertNotEqual(first["objective_id"], second["objective_id"])
        self.assertEqual(
            build_post_tool_record(payload, ws)["objective_id"], first["objective_id"]
        )
        self.assertFalse(
            _correlate_post_tool_records(
                ws, "one", store.get_objective(second["objective_id"])
            )[0]
        )

    def test_criteria_and_plan_invalidation(self):
        from agy_toolkit.outcome_store import OutcomeStore
        from agy_toolkit.evidence_ledger import EvidenceLedger, TestProvenance

        store = OutcomeStore(str(self.root))
        ledger = EvidenceLedger(store)
        for i, change in enumerate(
            (
                {"description": "new"},
                {"watched_paths": ["b"]},
                {"expected_behavior_spec": {"oracle_id": "changed"}},
                {},
            )
        ):
            key = str(i)
            criterion = dict(
                criterion_id="check",
                criterion_type="command_exit_code",
                required_level=2,
            )
            store.create_objective(
                objective_id=key,
                title="check",
                original_requirements="check",
                criteria=[criterion],
            )
            ledger.record_verification(
                objective_id=key,
                criterion_id="check",
                method_id="m",
                method_kind="command_execution",
                evidence_ref="a",
                exit_status=0,
                command="true",
                provenance=TestProvenance.EXISTING_PROJECT_TEST.value,
            )
            self.assertEqual(
                store.get_objective(key)["criteria"][0]["state"], "VERIFIED"
            )
            obj = store.update_criteria_set(
                key,
                [criterion | change] if change else [],
                verification_plan=None if change else {"steps": ["fresh"]},
            )
            self.assertNotEqual(obj["criteria"][0]["state"], "VERIFIED")
            self.assertEqual(obj["criteria"][0]["evidence_refs"], [])
            self.assertEqual(
                ledger.list_verifications(key)[0]["evidence_status"], "STALE"
            )

    def test_recovery(self):
        from agy_toolkit.env_platform_intel import classify_observations_for_env

        failure = dict(
            command="pip install thing",
            outcome="failed",
            exit_code=1,
            output_excerpt="HTTP 429 Too Many Requests",
        )
        success = dict(
            command="pip install thing",
            outcome="succeeded",
            exit_code=0,
            source="host_transcript",
            trusted_host_verified=True,
        )
        self.assertTrue(
            classify_observations_for_env([failure, success | {"command": "ls"}])[0]
        )
        self.assertFalse(classify_observations_for_env([failure, success])[0])

    def test_aba(self):
        from agy_toolkit.outcome_store import OutcomeStore
        from agy_toolkit.universal_stop_miner import ingest_runtime_evidence_for_stop

        store = OutcomeStore(str(self.root))
        store.create_objective(
            objective_id="o",
            title="edit",
            original_requirements="edit",
            criteria=[dict(criterion_id="c", watched_paths=["a.py"])],
        )
        fingerprints = []
        for content in "ABAA":
            (self.root / "a.py").write_text(content)
            ingest_runtime_evidence_for_stop(
                ostore=store,
                objective_id="o",
                workspace=str(self.root),
                session_id="s",
                durable_obj=store.get_objective("o"),
                trusted_evidence=[],
                tp_stats={},
            )
            obj = store.get_objective("o")
            fingerprints.append(obj["current_change_fingerprint"])
        self.assertNotEqual(fingerprints[0], fingerprints[1])
        self.assertEqual(fingerprints[0], fingerprints[2])
        self.assertEqual(
            sum(e["event_type"] == "CHANGE_SET_RECORDED" for e in obj["events"]), 3
        )

    def test_intents(self):
        from agy_toolkit.objective_guard import resolve_or_create_session_contract

        for i, request in enumerate(
            (
                "Hello",
                "How should I fix a bug?",
                "Review the new security config",
                "Research support for SQLite",
                "Explain how to build the project",
            )
        ):
            self.assertIsNone(
                resolve_or_create_session_contract(
                    {"conversationId": str(i), "lastUserInput": request}, str(self.root)
                )[0]
            )
        for i, request in enumerate(
            ("Implement filtering", "Diagnose the broken import", "Update parser.py")
        ):
            contract, _, _ = resolve_or_create_session_contract(
                {
                    "conversationId": "action" + str(i),
                    "lastUserInput": request + "\nDo not change public interfaces.",
                },
                str(self.root),
            )
            self.assertTrue(contract["derived_criteria"])
            self.assertTrue(contract["explicit_constraints"])
            self.assertTrue(contract["verification_plan"]["required_methods"])

    def test_checkpoint(self):
        from agy_toolkit.continuity import checkpoint, restore
        from agy_toolkit.objective_guard import resolve_or_create_session_contract
        from agy_toolkit.outcome_store import OutcomeStore

        ws = str(self.root)
        contract, _, _ = resolve_or_create_session_contract(
            {"conversationId": "s", "lastUserInput": "Fix a.py"}, ws
        )
        obj = OutcomeStore(ws).get_objective(contract["objective_id"])
        path = checkpoint(ws, "s", obj)
        self.assertTrue(restore(ws, "s", contract))
        self.assertFalse(restore(ws, "s", contract))
        self.assertFalse(restore(ws, "other", contract))
        path.write_text("{")
        self.assertFalse(restore(ws, "s", contract))
        checkpoint(ws, "s", obj)
        (self.root / "a.py").write_text("changed")
        self.assertFalse(restore(ws, "s", contract))
        checkpoint(ws, "s", obj)
        OutcomeStore(ws).update_criteria_set(
            obj["objective_id"], [], verification_plan={"steps": ["new"]}
        )
        self.assertFalse(restore(ws, "s", contract))

    def test_discovery_queue(self):
        from concurrent.futures import ThreadPoolExecutor

        ws = str(self.root)
        with ThreadPoolExecutor(max_workers=4) as pool:
            result = list(
                pool.map(
                    lambda t: discover.record_pending_discovery_trigger(
                        ws, trigger_type=t
                    ),
                    ["supervisor_redirect", "advisor_friction", "env_recovery_pattern"]
                    * 2,
                )
            )
        self.assertEqual(sum(result), 3)
        with (
            patch.object(discover, "append_deduped_candidates", side_effect=OSError),
            patch.object(discover, "get_workspace_model", return_value={}),
        ):
            with self.assertRaises(OSError):
                discover.run_discovery(ws)
        self.assertEqual(len(discover.pending_triggers(ws)), 3)
        with patch.object(discover, "get_workspace_model", return_value={}):
            discover.run_discovery(ws)
        self.assertEqual(len(discover.pending_triggers(ws)), 2)

    def test_distinct_proposals(self):
        from agy_toolkit.miner_core import append_deduped_candidates

        proposals = [
            dict(candidate_type="discovery_proposal", tip_key=k) for k in ("a", "b")
        ]
        self.assertEqual(append_deduped_candidates(str(self.root), proposals), 2)
        self.assertEqual(append_deduped_candidates(str(self.root), proposals), 0)

    def test_model_unavailable_and_format_parity(self):
        from contextlib import redirect_stdout, redirect_stderr
        import io

        with patch.object(
            discover, "check_quota_preflight", return_value={"allowed": True}
        ) as quota:
            for flags in ([], ["--json"]):
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(io.StringIO()):
                    args = ["--workspace", str(self.root), "--no-stage"] + flags
                    self.assertEqual(discover.main(args + ["--use-model"]), 2)
                    if flags:
                        self.assertEqual(
                            json.loads(output.getvalue())["reason"],
                            "model_research_unimplemented",
                        )
                    self.assertEqual(discover.main(args), 0)
            quota.assert_not_called()

    def test_provider_limits(self):
        from agy_toolkit.quota_guard import evaluate_quota_snapshot

        def check(*limits):
            return evaluate_quota_snapshot(
                {"command": {"data": {"groups": [{"buckets": list(limits)}]}}},
                bucket_id="gemini-5h",
            )

        fast = dict(id="gemini-5h", remaining_fraction=1)
        week = dict(id="gemini-weekly", remaining_fraction=0)
        self.assertFalse(check(fast, week)["allowed"])
        self.assertFalse(check(fast)["allowed"])
        self.assertFalse(
            check(fast | {"disabled": True}, week | {"remaining_fraction": 1})[
                "allowed"
            ]
        )
        self.assertTrue(
            check(
                fast,
                week | {"remaining_fraction": 1},
                dict(id="claude-weekly", remaining_fraction=0),
            )["allowed"]
        )

    def test_cancelled_native_transcript(self):
        from agy_toolkit.universal_stop_miner import (
            extract_trusted_evidence_from_transcript,
        )

        file = self.root / "synthetic.jsonl"
        for status in ("CANCELLED", "DENIED", "TIMED_OUT", "ERROR", None, "DONE"):
            file.write_text(
                json.dumps(
                    dict(
                        type="PLANNER_RESPONSE",
                        tool_calls=[dict(name="write_file", args=dict(Path="a.py"))],
                    )
                )
                + "\n"
                + json.dumps(dict(type="GENERIC", status=status))
                + "\n"
            )
            evidence = extract_trusted_evidence_from_transcript(
                str(file), allowed_root=str(self.root)
            )
            self.assertEqual(evidence[0]["outcome"] == "succeeded", status == "DONE")

    def test_legacy_and_ambiguous_results(self):
        from agy_eval.schema import validate_record
        from agy_toolkit.post_tool_use import build_post_tool_record

        event = validate_record(
            dict(ts=1, hook="PostToolUse", duration_ms=4, tool_name="edit_file")
        )
        self.assertEqual(event.get("tool"), "edit_file")
        for extra in (
            dict(permissionOutcome="canceled"),
            dict(result={"status": "DENIED"}),
            dict(result="cancelled"),
            dict(result="Command exited with code 1"),
            dict(result="Command exited with code 1\nCommand exited with code 0"),
            dict(permissionOutcome="blocked"),
            dict(toolCall={"name": "run_command", "exitCode": 1}),
        ):
            payload = dict(toolCall={"name": "run_command"}, exitCode=0) | extra
            self.assertNotEqual(
                build_post_tool_record(payload, str(self.root))["outcome"], "succeeded"
            )

    def test_mismatched_and_denied_calls(self):
        from agy_toolkit.host_events import call_binding
        from agy_toolkit.objective_guard import resolve_or_create_session_contract
        from agy_toolkit.post_tool_use import build_post_tool_record

        ws = str(self.root)
        payload = dict(
            cwd=ws,
            conversationId="s",
            lastUserInput="Fix file.py",
            toolCall=dict(name="run_command", id="one", args={"CommandLine": "true"}),
            exitCode=0,
        )
        contract, _, _ = resolve_or_create_session_contract(payload, ws)
        call_binding(ws, payload, contract, register=True)
        self.assertIn("objective_id", build_post_tool_record(payload, ws))
        payload["toolCall"]["args"]["CommandLine"] = "other"
        self.assertNotIn("objective_id", build_post_tool_record(payload, ws))
        payload["toolCall"]["id"] = "denied"
        call_binding(ws, payload, contract, register=True, denied=True)
        self.assertNotIn("objective_id", build_post_tool_record(payload, ws))

    def test_conflicting_stats(self):
        from agy_eval.cli import cmd_stats
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        import io

        trace = self.root / "trace"
        event = dict(
            ts=1,
            hook="PostToolUse",
            duration_ms=1,
            session="s",
            tool_call_id="a",
            execution_outcome="canceled",
            permission_outcome="denied",
        )
        rows = [
            event,
            event,
            event | dict(execution_outcome="succeeded", permission_outcome="approved"),
        ]
        trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cmd_stats(SimpleNamespace(trace=str(trace), json=True)), 0)
        stats = json.loads(output.getvalue())["observations"]
        self.assertEqual(stats["execution_outcomes"], {"unknown": 1})
        self.assertEqual(stats["permission_outcomes"], {"unknown": 1})

    def test_resumption_boundary(self):
        import concurrent.futures
        from agy_toolkit.objective_guard import resolve_or_create_session_contract
        from agy_toolkit.continuity import checkpoint, restore
        from agy_toolkit.outcome_store import OutcomeStore

        ws = str(self.root)
        payload = dict(cwd=ws, conversationId="resume", lastUserInput="Fix a.py")
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            results = list(
                pool.map(
                    lambda _: resolve_or_create_session_contract(payload, ws)[0],
                    range(4),
                )
            )
        self.assertEqual(len({r["objective_id"] for r in results}), 1)
        contract = results[0]
        obj = OutcomeStore(ws).get_objective(contract["objective_id"])
        checkpoint(ws, "resume", obj)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(
                sum(
                    bool(v)
                    for v in pool.map(
                        lambda _: restore(ws, "resume", contract), range(4)
                    )
                ),
                1,
            )
        checkpoint(ws, "resume", obj)
        self.assertFalse(restore(ws, "resume", contract))

    def test_one_clarification_is_not_completion(self):
        from agy_toolkit.objective_supervisor import (
            evaluate_outcome,
            to_stop_hook_response,
        )
        from agy_toolkit.outcome_store import OutcomeStore

        store = OutcomeStore(str(self.root))
        store.create_objective(
            objective_id="clarify",
            title="Intent",
            original_requirements="Fix it",
            task_type="bug_fix",
            criteria_readiness="NEEDS_CRITERIA",
        )
        responses = []
        for _ in range(2):
            decision = evaluate_outcome(
                objective_id="clarify",
                workspace=str(self.root),
                session_id="s",
                outcome_store=store,
            )
            responses.append(to_stop_hook_response(decision))
            self.assertNotEqual(decision.internal_decision.value, "ALLOW_COMPLETION")
        self.assertEqual(responses[0]["decision"], "continue")
        self.assertNotEqual(responses[1].get("decision"), "continue")
