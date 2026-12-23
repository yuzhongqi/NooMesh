import copy
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from local_learning_runtime.core import Store, RuntimeErrorBase, canonical, file_digest
from local_learning_runtime.context import packet, define_theme, refresh_context
from local_learning_runtime.host import AgentServer, raw_call
from local_learning_runtime.learning import authorize
from local_learning_runtime.missions import create_mission, control, tick, mission_status
from local_learning_runtime.solutions import (propose_solution, execute_solution, route,
                                            invalidate_solution, compile_pattern)
from local_learning_runtime.learning import register_runner, run_registered
from local_learning_runtime.clients import hook, setup_client
from local_learning_runtime.preferences import save_preference


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "data.json").write_text('{"ready":true}\n')
        (self.repo / "same.json").write_text('{"ready":true}\n')
        self.store = Store(self.root / "state")
        self.home = self.store.home
        self.store.register("sample/android", self.repo, "android")
        authorize(self.store, ["sample/android"], True)
        self.spec = {
            "schema": "llr.solution.v1", "id": "file-integrity", "workspace": "sample/android",
            "problem": {"intent": "file-integrity", "goal": "Verify the approved file identity",
                        "patterns": ["check file {path}", "检查文件 {path}"]},
            "parameters": {"path": {"type": "string", "enum": ["data.json", "same.json"]}},
            "preconditions": [{"kind": "file_sha256", "path": {"input": "path"},
                               "expected": file_digest(self.repo / "data.json")}],
            "steps": [{"id": "inspect", "op": "inspect_file", "path": {"input": "path"}}],
            "postconditions": [{"step": "inspect", "pointer": "/sha256",
                                "expected": file_digest(self.repo / "data.json")}],
            "result": {"path": {"input": "path"}, "sha256": {"step": "inspect", "pointer": "/sha256"}},
            "boundaries": ["Only the approved file identity, not business functionality"]}

    def tearDown(self):
        from local_learning_runtime.host import stop_host
        try:
            stop_host(self.home)
        except Exception:
            pass
        self.store.close()
        self.tmp.cleanup()

    def publish(self):
        propose_solution(self.store, self.spec, 0, True)
        result = execute_solution(self.store, "sample/android", "file-integrity", "training",
                                  "first", {"path": "data.json"}, {}, True, True)
        self.assertEqual(result["status"], "LOCAL_SOLVED")
        return result

    def mission(self, questions=None, permissions=None):
        return {
            "schema": "llr.mission.v1", "id": "learn-example", "workspace": "sample/android",
            "goal": "Inspect a small synthetic source tree",
            "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "permissions": permissions or {"read_source": True, "run_validators": False, "allow_model": False},
            "budgets": {"max_items": 4, "max_seconds": 30, "max_files": 10,
                        "max_model_calls": 0, "max_packet_bytes": 4000, "max_spend_micro": 0},
            "questions": questions or [{"kind": "inventory", "goal": "Inventory files", "glob": "*.json"}]}

    def test_known_problem_reuses_complete_contract_without_model(self):
        self.publish()
        decision = route(self.store, self.repo, "check file data.json", "new-session")
        self.assertEqual(decision["status"], "LOCAL_READY")
        result = execute_solution(self.store, "sample/android", decision["solution"], "new-session",
                                  "one", decision["parameters"], {})
        self.assertEqual(result["status"], "LOCAL_SOLVED")
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(result["result"]["path"], "data.json")
        self.assertTrue(result["assertions"][0]["passed"])

    def test_declared_parameter_not_automatically_verified(self):
        self.publish()
        self.assertEqual(route(self.store, self.repo, "check file same.json", "new")["status"],
                         "NEEDS_EXPLORATION")
        second = execute_solution(self.store, "sample/android", "file-integrity", "training",
                                  "second", {"path": "same.json"}, {}, True, True)
        self.assertEqual(second["status"], "LOCAL_SOLVED")
        self.assertEqual(route(self.store, self.repo, "check file same.json", "new")["status"], "LOCAL_READY")

    def test_parameter_outside_scope_is_blocked(self):
        self.publish()
        self.assertEqual(route(self.store, self.repo, "check file ../private", "new")["status"], "BLOCKED")

    def test_changed_source_blocks_route_and_execution(self):
        self.publish()
        (self.repo / "data.json").write_text("changed")
        self.assertEqual(route(self.store, self.repo, "check file data.json", "new")["status"], "BLOCKED")
        result = execute_solution(self.store, "sample/android", "file-integrity", "new",
                                  "one", {"path": "data.json"}, {})
        self.assertEqual(result["status"], "BLOCKED")

    def test_unknown_condition_does_not_pass(self):
        self.spec["preconditions"].append({"kind": "condition_equals", "name": "sdk", "expected": 35})
        propose_solution(self.store, self.spec, 0, True)
        result = execute_solution(self.store, "sample/android", "file-integrity", "test", "one",
                                  {"path": "data.json"}, {}, True, True)
        self.assertEqual(result["status"], "NEEDS_INPUT")

    def test_postcondition_failure_is_not_published(self):
        self.spec["postconditions"][0]["expected"] = "b" * 64
        propose_solution(self.store, self.spec, 0, True)
        result = execute_solution(self.store, "sample/android", "file-integrity", "test", "one",
                                  {"path": "data.json"}, {}, True, True)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.store.db.execute("SELECT lifecycle FROM solutions").fetchone()[0], "candidate")

    def test_no_arbitrary_step_or_unapproved_trial(self):
        self.spec["steps"][0]["op"] = "shell"
        with self.assertRaisesRegex(RuntimeErrorBase, "operation"):
            propose_solution(self.store, self.spec, 0, True)
        self.spec["steps"][0]["op"] = "inspect_file"
        propose_solution(self.store, self.spec, 0, True)
        with self.assertRaises(RuntimeErrorBase):
            execute_solution(self.store, "sample/android", "file-integrity", "test", "one",
                             {"path": "data.json"}, {}, True, False)

    def test_invocation_is_idempotent_and_interrupted_not_repeated(self):
        self.publish()
        first = execute_solution(self.store, "sample/android", "file-integrity", "new", "one",
                                 {"path": "data.json"}, {})
        second = execute_solution(self.store, "sample/android", "file-integrity", "new", "one",
                                  {"path": "data.json"}, {})
        self.assertEqual(first, second)
        self.store.db.execute("UPDATE solution_runs SET state='RUNNING' WHERE id=?", (first["run_id"],))
        self.store.db.commit()
        with self.assertRaisesRegex(RuntimeErrorBase, "Interrupted"):
            execute_solution(self.store, "sample/android", "file-integrity", "new", "one",
                             {"path": "data.json"}, {})

    def test_invalidation_prevents_reuse(self):
        self.publish()
        invalidate_solution(self.store, "sample/android", "file-integrity", 1, "conflicted", True)
        self.assertEqual(route(self.store, self.repo, "check file data.json", "new")["status"], "BLOCKED")

    def test_context_layers_pin_revision_and_expand_on_demand(self):
        self.publish()
        node = "solution:sample/android:file-integrity"
        define_theme(self.store, "sample/android", {
            "id": "integrity", "title": "File checks", "summary": "Approved source identity checks",
            "aliases": ["fingerprint", "文件校验"], "members": [node], "related": [],
            "gaps": ["No business operation claim"]}, True)
        l0 = packet(self.store, self.repo, "android", "new", 0)
        self.assertNotIn("steps", canonical(l0))
        l1 = packet(self.store, self.repo, "fingerprint", "new", 1)
        self.assertIn("integrity", canonical(l1))
        l2 = packet(self.store, self.repo, "fingerprint", "new", 2)
        self.assertEqual(l2["items"][0]["id"], node)
        detail = packet(self.store, self.repo, "android", "new", 3, node, l2["revision"])
        self.assertTrue(detail["items"])
        invalidate_solution(self.store, "sample/android", "file-integrity", 1, "stale", True)
        pinned = packet(self.store, self.repo, "fingerprint", "new", 2, revision=l2["revision"])
        self.assertEqual(pinned["revision"], l2["revision"])
        self.assertNotEqual(pinned["revision"], pinned["current_revision"])
        self.assertTrue(refresh_context(self.store, "new")["requires_reload"])

    def test_large_memory_is_bounded_and_reports_omissions(self):
        with self.store.transaction():
            for index in range(1000):
                spec = copy.deepcopy(self.spec)
                spec["id"] = "solution-" + str(index)
                spec["problem"]["goal"] = "Fingerprint check number " + str(index)
                body = canonical(spec)
                from local_learning_runtime.core import digest, now
                self.store.db.execute("INSERT INTO solutions VALUES (?,?,?,?,?,?,?)",
                                      (spec["id"], "sample/android", 1, "candidate",
                                       body, digest(body.encode()), now()))
        result = packet(self.store, self.repo, "Fingerprint check", "new", 2, budget=3000)
        self.assertLessEqual(len(canonical(result).encode()), 3000)
        self.assertGreater(result["omitted_count"], 0)
        self.assertIsNotNone(result["next_cursor"])

    def test_learning_requires_approval_and_can_pause_resume(self):
        created = create_mission(self.store, self.mission())
        self.assertEqual(created["state"], "DRAFT")
        with self.assertRaises(RuntimeErrorBase):
            control(self.store, "learn-example", "approve", False)
        control(self.store, "learn-example", "approve", True)
        control(self.store, "learn-example", "start")
        control(self.store, "learn-example", "pause")
        self.assertEqual(mission_status(self.store, "learn-example")["state"], "PAUSED")
        control(self.store, "learn-example", "resume", True)
        tick(self.store, "learn-example")
        final = tick(self.store, "learn-example")
        self.assertEqual(final["state"], "COMPLETED")
        self.assertEqual(final["items"][0]["result"]["kind"], "source_inventory")
        self.assertIsNone(self.store.revision())

    def test_model_without_verified_cost_gateway_is_blocked(self):
        spec = self.mission(questions=[{"kind": "model_explain", "goal": "Explain architecture", "input_from": []}],
                            permissions={"read_source": True, "run_validators": False, "allow_model": True})
        create_mission(self.store, spec)
        control(self.store, "learn-example", "approve", True)
        control(self.store, "learn-example", "start")
        result = tick(self.store, "learn-example")
        self.assertEqual(result["state"], "WAITING_USER")
        self.assertIn("gateway", result["items"][0]["result"]["reason"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM mission_model_calls").fetchone()[0], 0)

    def test_expired_mission_stops_before_work(self):
        create_mission(self.store, self.mission())
        control(self.store, "learn-example", "approve", True)
        control(self.store, "learn-example", "start")
        row = self.store.db.execute("SELECT body FROM missions").fetchone()[0]
        spec = json.loads(row)
        spec["deadline"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.store.db.execute("UPDATE missions SET body=?", (canonical(spec),))
        self.store.db.commit()
        self.assertEqual(tick(self.store, "learn-example")["state"], "BUDGET_EXHAUSTED")
        self.assertEqual(self.store.db.execute("SELECT state FROM mission_items").fetchone()[0], "PENDING")

    def test_host_shares_identity_across_clients(self):
        server = AgentServer(self.store.home, idle_seconds=60)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            a = raw_call(self.store.home, {"method": "health"})
            b = raw_call(self.store.home, {"method": "health"})
            self.assertEqual(a["pid"], b["pid"])
            result = raw_call(self.store.home, {"method": "mcp", "payload": {
                "method": "tools/list"}})
            self.assertTrue(any(tool["name"] == "local_experience_route" for tool in result["tools"]))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_new_process_uses_same_host_and_known_solution(self):
        self.publish()
        launcher = Path(__file__).resolve().parents[1] / "tools/llr.py"
        command = [sys.executable, str(launcher), "--home", str(self.store.home)]
        try:
            first = subprocess.run(command + ["host-status"], capture_output=True, text=True, timeout=20)
            self.assertEqual(first.returncode, 0, first.stderr)
            pid = json.loads(first.stdout)["pid"]
            second = subprocess.run(command + ["route", "--cwd", str(self.repo), "--query",
                                               "check file data.json", "--session", "other"],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(json.loads(second.stdout)["status"], "LOCAL_READY")
            health = raw_call(self.store.home, {"method": "health"})
            self.assertEqual(health["pid"], pid)
            stopped = subprocess.run(command + ["host-stop"], capture_output=True, text=True, timeout=10)
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            restarted = subprocess.run(command + ["host-status"], capture_output=True, text=True, timeout=20)
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            self.assertNotEqual(json.loads(restarted.stdout)["pid"], pid)
        finally:
            subprocess.run(command + ["host-stop"], capture_output=True, timeout=10)

    def test_native_readonly_gate_blocks_model_request_after_local_solution(self):
        self.publish()
        policy = json.loads((self.store.home / "automation.json").read_text())
        policy["local_first_readonly"] = True
        (self.store.home / "automation.json").write_text(canonical(policy))
        response = hook(self.store, "codex-hooks", "userPromptSubmitted", {
            "session_id": "desktop-fresh", "cwd": str(self.repo),
            "turn_id": "one", "prompt": "check file data.json"})
        self.assertEqual(response["decision"], "block")
        self.assertIn("Solved locally", response["reason"])
        row = self.store.db.execute("SELECT body FROM client_receipts WHERE event='localSolved'").fetchone()
        self.assertTrue(json.loads(row[0])["model_request_blocked"])

    def test_runner_goal_automatically_compiles_candidate_not_verified_solution(self):
        script = self.root / "probe.py"
        script.write_text('print(\'{"ready":true}\')')
        register_runner(self.store, "sample/android", "ready", {
            "argv": [sys.executable, str(script)], "conditions": {"artifact_sha256": "a" * 64},
            "checks": [{"pointer": "/ready", "expected": True}], "title": "Ready check", "anchors": [],
            "problem": {"intent": "ready", "goal": "Only the approved ready predicate",
                        "patterns": ["check readiness"]}}, True)
        result = run_registered(self.store, "sample/android", "ready", "task", "one", "first")
        self.assertEqual(result["solution_candidate"]["status"], "CANDIDATE")
        self.assertEqual(self.store.db.execute("SELECT lifecycle FROM solutions").fetchone()[0], "candidate")

    def test_installation_can_use_distributed_package_entry(self):
        profile = self.root / "codex"
        result = setup_client(self.store, "sample/android", self.repo, "android",
                              "codex", profile, True)
        self.assertEqual(result["host"], "on-demand shared service")
        self.assertTrue((profile / "config.toml").is_file())

    def test_inferred_preference_does_not_grant_permission(self):
        result = save_preference(self.store, "test-first", "Usually inspect tests first",
                                 "inferred", 0, False)
        self.assertEqual(result["state"], "candidate")
        self.assertFalse(result["grants_authorization"])
        with self.assertRaises(RuntimeErrorBase):
            save_preference(self.store, "test-first", "Always run tests",
                            "explicit", 1, False)

    def test_gateway_reserves_budget_before_one_bounded_request(self):
        spec = self.mission(questions=[{"kind": "model_explain", "goal": "Explain the metadata",
                                       "input_from": []}],
                            permissions={"read_source": True, "run_validators": False, "allow_model": True})
        spec["budgets"].update(max_model_calls=1, max_spend_micro=10000)
        create_mission(self.store, spec)
        control(self.store, "learn-example", "approve", True)
        control(self.store, "learn-example", "start")
        gateway = {"endpoint": "http://127.0.0.1:12345/model", "model": "synthetic",
                   "token_env": "LLR_TEST_TOKEN", "input_micro_per_million": 1_000_000,
                   "output_micro_per_million": 1_000_000, "max_output_tokens": 16,
                   "currency": "USD", "external_hard_cap_verified": True,
                   "allowed_workspaces": ["sample/android"]}
        (self.store.home / "model-gateway.json").write_text(canonical(gateway))
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, limit):
                return canonical({"cost_enforced": True, "usage": {
                    "prompt_tokens": 10, "completion_tokens": 5},
                    "choices": [{"message": {"content": "Unverified static inference"}}]}).encode()
        def send(endpoint, headers, body, timeout):
            self.assertEqual(self.store.db.execute(
                "SELECT state FROM mission_model_calls").fetchone()[0], "RESERVED")
            return json.loads(Response().read(32000))
        with patch.dict("os.environ", {"LLR_TEST_TOKEN": "synthetic-only"}), \
                patch("local_learning_runtime.missions.send_gateway", side_effect=send) as transport:
            result = tick(self.store, "learn-example")
        transport.assert_called_once()
        self.assertTrue(result["items"][0]["result"]["not_runtime_verified"])
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM mission_model_calls").fetchone()[0], "ACCOUNTED")

    def test_global_file_budget_not_reset_for_each_question(self):
        spec = self.mission(questions=[
            {"kind": "inspect_file", "goal": "first", "path": "data.json"},
            {"kind": "inspect_file", "goal": "second", "path": "same.json"}])
        spec["budgets"]["max_files"] = 1
        create_mission(self.store, spec)
        control(self.store, "learn-example", "approve", True)
        control(self.store, "learn-example", "start")
        tick(self.store, "learn-example")
        result = tick(self.store, "learn-example")
        self.assertEqual(result["state"], "WAITING_USER")
        self.assertIn("budget", result["items"][1]["result"]["reason"])

    def test_branch_selection_is_fixed_and_unverified_path_is_blocked(self):
        # A supplied condition is explicitly caller-attested; the branch uses a current file observation.
        self.spec["preconditions"] = [{"kind": "condition_equals", "name": "test_env", "expected": True}]
        self.spec["problem"]["goal"] = "Select the recorded file-size branch; no content-identity claim"
        self.spec["steps"] = [
            {"id": "inspect", "op": "inspect_file", "path": {"input": "path"}},
            {"id": "choose", "op": "branch", "step": "inspect", "pointer": "/bytes",
             "expected": (self.repo / "data.json").stat().st_size,
             "then": [{"id": "normal", "op": "select", "step": "inspect", "pointer": "/sha256"}],
             "else": [{"id": "other", "op": "select", "step": "inspect", "pointer": "/sha256"}]}]
        self.spec["postconditions"] = [{"step": "choose", "pointer": "/selected", "expected": "then"}]
        propose_solution(self.store, self.spec, 0, True)
        result = execute_solution(self.store, "sample/android", "file-integrity", "training", "one",
                                  {"path": "data.json"}, {"test_env": True}, True, True)
        self.assertEqual(result["status"], "LOCAL_SOLVED")
        repeat = execute_solution(self.store, "sample/android", "file-integrity", "new", "one",
                                  {"path": "data.json"}, {"test_env": True})
        self.assertEqual(repeat["outputs"]["choose"]["selected"], "then")
        (self.repo / "data.json").write_text("different size")
        blocked = execute_solution(self.store, "sample/android", "file-integrity", "new", "two",
                                   {"path": "data.json"}, {"test_env": True})
        self.assertEqual(blocked["status"], "FAILED")
        self.assertIn("not been verified", blocked["error"])

    def test_portal_includes_human_solution_not_only_machine_catalog(self):
        self.publish()
        from local_learning_runtime.knowledge import export_portal
        out = self.root / "portal"
        export_portal(self.store, "sample/android", out)
        page = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("可复用解决流程", page)
        self.assertIn("Verify the approved file identity", page)
        self.assertIn("完整经验已验证", page)

    def test_literal_pattern_keeps_unicode_offsets_and_no_regex_wildcards(self):
        definitions = {"file": {"type": "string", "enum": ["文件.txt"]}}
        pattern = compile_pattern("CHECK 文件 {file}.", definitions)
        self.assertEqual(pattern.fullmatch("check 文件 文件.txt.").groupdict(), {"file": "文件.txt"})
        self.assertIsNone(pattern.fullmatch("check 文件 文件.txtX"))
        self.assertIsNone(pattern.fullmatch("x" * 4000))

    def test_adjacent_parameters_are_rejected_not_guessed(self):
        definitions = {"a": {"type": "string", "enum": ["a"]},
                       "b": {"type": "string", "enum": ["b"]}}
        with self.assertRaisesRegex(RuntimeErrorBase, "delimiter"):
            compile_pattern("check {a}{b}", definitions)

    def test_l2_ranking_prioritizes_verified_kinds_over_candidates(self):
        from local_learning_runtime.learning import ingest
        self.publish()
        ingest(self.store, {
            "schema": "llr.milestone.v1", "workspace": "sample/android",
            "session": "s1", "task": "t1", "milestone": "m-claim",
            "title": "Verify approved file identity runtime check",
            "kind": "runtime_observation", "outcome": "PASS",
            "conditions": {"artifact_sha256": "a" * 64},
            "operations": [{"action": "probe"}], "observation": {"ok": True},
            "anchors": [], "checks": [{"pointer": "/ok", "expected": True}],
            "uncertainties": ["scoped"]}, trusted=True)
        ingest(self.store, {
            "schema": "llr.milestone.v1", "workspace": "sample/android",
            "session": "s2", "task": "t2", "milestone": "m-cand",
            "title": "Verify the approved file identity check file identity extra words",
            "kind": "user_evidence", "outcome": "INCONCLUSIVE",
            "conditions": {"historical": True},
            "operations": [{"action": "note"}], "observation": {"note": "file identity"},
            "anchors": [], "checks": [], "uncertainties": ["unverified"]})
        l2 = packet(self.store, self.repo, "Verify approved file identity", "reader", 2)
        kinds = [item["kind"] for item in l2["items"]]
        self.assertEqual(kinds[:3], ["solution", "claim", "candidate"])

    def test_setup_client_allows_workspace_free_install_and_preserves_existing(self):
        profile = self.root / "copilot-free"
        result = setup_client(self.store, None, None, None, "copilot", profile, True,
                              auto_dream_source=True)
        self.assertIsNone(result["workspace"])
        self.assertEqual(result["registered_workspaces"], [])
        self.assertIn("sample/android", result["authorized_workspaces"])
        self.assertTrue(result["auto_dream_source"])
        self.assertTrue((profile / "hooks" / "local-learning-runtime.json").is_file())
        self.assertTrue((profile / "mcp-config.json").is_file())
        with self.assertRaisesRegex(RuntimeErrorBase, "together"):
            setup_client(self.store, "only-name/generic", None, None, "copilot", profile, True)

    def test_discover_workspace_candidates_infers_platforms_without_mutating(self):
        from local_learning_runtime.discovery import discover_workspace_candidates
        dev_dir = self.root / "dev"
        android_repo = dev_dir / "MyAndroidApp"
        (android_repo / ".git").mkdir(parents=True)
        (android_repo / "app" / "src" / "main").mkdir(parents=True)
        (android_repo / "app" / "src" / "main" / "AndroidManifest.xml").write_text("<manifest/>")

        ios_repo = dev_dir / "MyIOSApp"
        (ios_repo / ".git").mkdir(parents=True)
        (ios_repo / "MyIOSApp.xcodeproj").mkdir()

        mixed_repo = dev_dir / "CrossPlatform"
        (mixed_repo / ".git").mkdir(parents=True)
        (mixed_repo / "AndroidManifest.xml").write_text("<manifest/>")
        (mixed_repo / "Podfile").write_text("platform :ios")

        before = [r[0] for r in self.store.db.execute("SELECT id FROM workspaces ORDER BY id")]
        found = discover_workspace_candidates(
            self.store, cwd=android_repo, search_roots=[dev_dir],
        )
        after = [r[0] for r in self.store.db.execute("SELECT id FROM workspaces ORDER BY id")]
        self.assertEqual(before, after)
        by_root = {item["root"]: item for item in found["candidates"]}
        self.assertEqual(by_root[str(android_repo.resolve())]["platform"], "android")
        self.assertTrue(by_root[str(android_repo.resolve())]["is_current_cwd"])
        self.assertEqual(by_root[str(android_repo.resolve())]["suggested_workspace"], "myandroidapp/android")
        self.assertEqual(by_root[str(ios_repo.resolve())]["platform"], "ios")
        self.assertEqual(by_root[str(mixed_repo.resolve())]["platform"], "generic")
        self.assertEqual(by_root[str(mixed_repo.resolve())]["platform_reason"], "mixed_mobile_markers")

    def test_prompt_workspace_selections_supports_skip_and_multi_select(self):
        import io
        from local_learning_runtime.clients import prompt_workspace_selections
        repo_a = self.root / "alpha"
        repo_b = self.root / "beta"
        repo_a.mkdir()
        repo_b.mkdir()
        discovery = {
            "registered_workspaces": [],
            "candidates": [
                {"root": str(repo_a), "suggested_workspace": "alpha/generic", "platform": "generic",
                 "already_registered": False, "is_current_cwd": True, "is_noomesh_self": False},
                {"root": str(repo_b), "suggested_workspace": "beta/ios", "platform": "ios",
                 "already_registered": False, "is_current_cwd": False, "is_noomesh_self": False},
            ],
        }
        skip_answers = iter(["skip", "n"])
        skipped = prompt_workspace_selections(discovery, input_fn=lambda _: next(skip_answers), out=io.StringIO())
        self.assertEqual(skipped["workspaces"], [])
        self.assertFalse(skipped["auto_dream_source"])

        multi_answers = iter(["1, 2", "", "custom-alpha/generic", "generic", "", "y"])
        chosen = prompt_workspace_selections(discovery, input_fn=lambda _: next(multi_answers), out=io.StringIO())
        self.assertEqual(len(chosen["workspaces"]), 2)
        self.assertEqual(chosen["workspaces"][0]["workspace"], "custom-alpha/generic")
        self.assertEqual(chosen["workspaces"][1]["workspace"], "beta/generic")
        self.assertTrue(chosen["auto_dream_source"])

    def test_setup_replace_existing_and_register_authorize(self):
        from local_learning_runtime.cli import dispatch, parser
        copilot_dir = self.root / "copilot-upgrade"
        (copilot_dir / "hooks").mkdir(parents=True)
        (copilot_dir / "hooks" / "local-learning-runtime.json").write_text('{"version":1,"hooks":{}}')
        (copilot_dir / "mcp-config.json").write_text(json.dumps({
            "mcpServers": {
                "local_learning": {"type": "local", "command": "/old/python", "args": ["/old/entry.py", "mcp"]},
                "other_server": {"type": "local", "command": "/bin/true"},
            }
        }))
        with self.assertRaises(RuntimeErrorBase):
            setup_client(self.store, None, None, None, "copilot", copilot_dir, True)
        setup_client(self.store, None, None, None, "copilot", copilot_dir, True, replace_existing=True)
        mcp_data = json.loads((copilot_dir / "mcp-config.json").read_text())
        self.assertIn("other_server", mcp_data["mcpServers"])
        self.assertEqual(mcp_data["mcpServers"]["local_learning"]["command"], sys.executable)

        codex_dir = self.root / "codex-upgrade"
        codex_dir.mkdir()
        (codex_dir / "config.toml").write_text(
            'notify = ["/old/venv/bin/python3", "/old/site-packages/local_learning_runtime/entry.py", "--home", "/tmp/h", "notify"]\n\n'
            '[mcp_servers.local_learning]\ncommand = "/old/venv/bin/python3"\nargs = ["/old/entry.py", "mcp"]\n\n'
            '[mcp_servers.other]\ncommand = "/bin/echo"\n'
        )
        setup_client(self.store, None, None, None, "codex", codex_dir, True, replace_existing=True)
        self.assertFalse((self.store.home / "codex-notify-chain.json").exists())
        updated_toml = (codex_dir / "config.toml").read_text()
        self.assertIn("[mcp_servers.other]", updated_toml)
        self.assertIn(json.dumps(sys.executable), updated_toml)

        extra_repo = self.root / "extra-app"
        extra_repo.mkdir()
        args = parser().parse_args([
            "register", "extra/generic", "--root", str(extra_repo),
            "--platform", "generic", "--authorize", "--auto-dream-source", "--approve",
        ])
        reg_out = dispatch(self.store, args)
        self.assertTrue(reg_out["authorized"])
        self.assertIn("extra/generic", reg_out["authorized_workspaces"])
        self.assertTrue(reg_out["auto_dream_source"])

    def test_vscode_copilot_client_alias_and_display_name(self):
        from local_learning_runtime.cli import dispatch, parser
        profile = self.root / "vscode-copilot-profile"
        args = parser().parse_args([
            "setup", "--client", "vscode-copilot", "--profile", str(profile),
            "--auto-dream-source", "--approve",
        ])
        out = dispatch(self.store, args)
        self.assertEqual(out["client"], "copilot")
        self.assertEqual(out["client_display_name"], "VS Code Copilot / Copilot CLI")
        self.assertTrue(out["restart_required"])
        self.assertIn("Reload Window", out["post_install_action"])
        self.assertTrue((profile / "hooks" / "local-learning-runtime.json").is_file())
        self.assertTrue((profile / "mcp-config.json").is_file())

    def test_setup_restart_guidance_and_doctor_client_mounted_state(self):
        from local_learning_runtime.cli import dispatch, parser
        from local_learning_runtime.clients import doctor, hook
        from local_learning_runtime.core import canonical, now

        for client_arg, expected_phrase in (
            ("vscode-copilot", "Fully quit and reopen all VS Code windows"),
            ("codex", "Restart any running Codex"),
            ("codex-hooks", "restart any running Codex"),
        ):
            profile = self.root / f"profile-{client_arg}"
            args = parser().parse_args([
                "setup", "--client", client_arg, "--profile", str(profile), "--approve",
            ])
            out = dispatch(self.store, args)
            self.assertTrue(out["restart_required"])
            self.assertIn(expected_phrase, out["post_install_action"])

        # Initially no live IDE handshake -> client_mounted is False with restart hint
        doc_before = doctor(self.store)
        self.assertFalse(doc_before["client_mounted"])
        self.assertIsNotNone(doc_before["client_mount_hint"])
        self.assertIn("Reload Window", doc_before["client_mount_hint"])

        # Background host-idle, CLI retrieval, and teams-webhook receipts must NOT count as IDE client mounted
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                ("r-idle-dream", "host-idle", "host-idle", "autoDreamPass",
                 "sample/android", canonical({"reanchored": 0}), now()),
            )
            self.store.db.execute(
                "INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                ("r-cli-search", "retrieval", "cli-sess", "search",
                 "sample/android", canonical({"query": "test"}), now()),
            )
            self.store.db.execute(
                "INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                ("r-teams-hook", "teams-webhook", "teams-webhook", "notificationSent",
                 "sample/android", canonical({"http_status": 200}), now()),
            )
        doc_non_ide = doctor(self.store)
        self.assertFalse(doc_non_ide["client_mounted"])
        self.assertIsNotNone(doc_non_ide["client_mount_hint"])

        # Even a workspace-free sessionStart hook (recorded in live_sessions) flips client_mounted to True
        unregistered_dir = self.root / "unregistered-repo"
        unregistered_dir.mkdir()
        hook(self.store, "copilot", "sessionStart", {
            "sessionId": "sess-mounted-check",
            "cwd": str(unregistered_dir),
            "timestamp": 1,
        })
        doc_after = doctor(self.store)
        self.assertTrue(doc_after["client_mounted"])
        self.assertIsNone(doc_after["client_mount_hint"])

    def test_ensure_host_never_unlinks_live_socket_on_timeout_and_recovers_orphan(self):
        import socket
        from unittest.mock import patch
        from local_learning_runtime import host as host_mod
        from local_learning_runtime.platform_compat import IS_POSIX, is_lock_held

        # 1) Start a live Shared Host and record its endpoint identity
        first = host_mod.ensure_host(self.home)
        self.assertEqual(first["status"], "READY")
        ep = host_mod.endpoint(self.home)
        self.assertTrue(ep.exists())
        orig_ino = ep.stat().st_ino
        orig_pid = first["pid"]

        # 2) Simulate transient health timeout while live Host still holds host-owner.lock:
        #    ensure_host MUST NOT unlink the live socket and must reuse the same Host PID!
        real_raw_call = host_mod.raw_call
        calls = {"n": 0}

        def flaky_raw_call(home_arg, req, timeout=120):
            calls["n"] += 1
            if calls["n"] == 1:
                raise socket.timeout("simulated transient stall")
            return real_raw_call(home_arg, req, timeout=timeout)

        with patch.object(host_mod, "raw_call", side_effect=flaky_raw_call):
            reused = host_mod.ensure_host(self.home)
        self.assertEqual(reused["pid"], orig_pid)
        self.assertTrue(ep.exists())
        self.assertEqual(ep.stat().st_ino, orig_ino)

        # 3) Simulate an orphaned Host (endpoint deleted while host-owner.lock is still held):
        #    stop_host must recover it cleanly via TERMINATED_ORPHAN and release the lock.
        ep.unlink()
        self.assertTrue(is_lock_held(self.home / "host-owner.lock"))
        recovered = host_mod.stop_host(self.home)
        self.assertEqual(recovered["status"], "TERMINATED_ORPHAN")
        self.assertEqual(recovered["pid"], orig_pid)
        self.assertFalse(is_lock_held(self.home / "host-owner.lock"))

        # 4) A stale dead socket with NO lock holder must still be cleaned and restarted cleanly.
        ep.write_text("stale-garbage", encoding="utf-8")
        restarted = host_mod.ensure_host(self.home)
        self.assertEqual(restarted["status"], "READY")
        host_mod.stop_host(self.home)

        # 5) On POSIX, stop_host must refuse to terminate a non-host PID even if host-owner.lock is held.
        if IS_POSIX:
            locker_code = (
                "import fcntl, sys, time\n"
                "f = open(sys.argv[1], 'a+b')\n"
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
                "print('LOCKED', flush=True)\n"
                "time.sleep(30)\n"
            )
            locker = subprocess.Popen(
                [sys.executable, "-c", locker_code, str(self.home / "host-owner.lock")],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
            try:
                self.assertEqual(locker.stdout.readline().strip(), "LOCKED")
                (self.home / "host.pid").write_text(str(locker.pid), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeErrorBase, "verifiable host-serve PID"):
                    host_mod.stop_host(self.home)
                # Confirm the unrelated process was NOT killed!
                self.assertIsNone(locker.poll())
            finally:
                locker.terminate()
                locker.wait(timeout=5)
                if locker.stdout is not None:
                    locker.stdout.close()

    def test_learning_worker_idle_backoff_and_instant_shutdown_wakeup(self):
        server = AgentServer(self.home, idle_seconds=60)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            # Stay completely idle for 1.6s: worker wakes once after initial 0.5s then backs off to 5s (<= 2 iterations).
            time.sleep(1.6)
            self.assertLessEqual(server.worker_iterations, 2)
            # Closing server must wake the sleeping worker immediately (< 0.8s) rather than waiting 5s.
            t0 = time.monotonic()
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.8)
        finally:
            if server.worker.is_alive():
                server.shutdown()
                thread.join(timeout=3)
                server.server_close()

    def test_install_codex_preserves_multiline_single_quoted_and_commented_toml_notify(self):
        from local_learning_runtime.clients import install_codex

        runtime_root = Path(__file__).resolve().parents[1]
        toml_cases = [
            # Multi-line double-quoted with comments & trailing comma + sibling section
            (
                'model = "o3"\n'
                "notify = [\n"
                '  "/usr/bin/env", # leading tool\n'
                '  "echo",\n'
                "]\n\n"
                "[mcp_servers.other]\n"
                'command = "other-tool"\n',
                ["/usr/bin/env", "echo"],
            ),
            # Single-quoted TOML strings
            (
                "notify = ['/bin/echo', 'done']\n\n"
                "[mcp_servers.other]\n"
                'command = "keep-me"\n',
                ["/bin/echo", "done"],
            ),
        ]
        for idx, (raw_toml, expected_chain) in enumerate(toml_cases):
            profile = self.root / f"codex-toml-{idx}"
            profile.mkdir()
            (profile / "config.toml").write_text(raw_toml, encoding="utf-8")
            res = install_codex(self.store, runtime_root, profile, approve=True, replace_existing=True)
            self.assertEqual(res["status"], "INSTALLED_NOT_YET_ATTESTED")
            chain = json.loads((self.store.home / "codex-notify-chain.json").read_text(encoding="utf-8"))
            self.assertEqual(chain, expected_chain)
            written = (profile / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other]", written)
            self.assertIn("[mcp_servers.local_learning]", written)
            if sys.version_info >= (3, 11):
                import tomllib
                parsed = tomllib.loads(written)
                self.assertIn("notify", parsed)
                self.assertIn("other", parsed["mcp_servers"])
                self.assertIn("local_learning", parsed["mcp_servers"])


if __name__ == "__main__":
    unittest.main()
