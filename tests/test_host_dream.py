"""All host traffic in this suite goes to test doubles; no account or network is used."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import host_dream as jobs
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical
from local_learning_runtime.episodes import capture_episode, review_episode
from local_learning_runtime.learning import authorize, forget_workspace


class HostDreamTests(unittest.TestCase):
    ws = "sample/generic"
    other = "other/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "sample"
        self.repo.mkdir()
        self.source = self.repo / "core.py"
        self.source.write_text("class Core: pass", encoding="utf-8")
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "generic")
        other = self.root / "other"
        other.mkdir()
        self.store.register(self.other, other, "generic")
        authorize(self.store, [self.ws, self.other], True)
        self.spec = {"task": "private-task", "title": "Let features own their settings", "signal": "review",
                     "when": "Adding another option", "decision": "Use a generic contract.",
                     "why": "Settings may differ between features.", "trap": "Core references a specific feature.",
                     "transfer": "Add a second feature.", "path": "core.py", "symbols": ["class Core"]}
        self.source_id = capture_episode(self.store, self.ws, self.spec)["id"]
        self.insight = {"title": "Choose the owner", "why": "Settings may have a shorter lifetime.",
                        "principle": "Keep options within the owning feature.", "try_next": "Switch the feature.",
                        "question": "When should the caller choose?", "sources": [1]}
        self.report = {"headline": "Why ownership matters", "insights": [self.insight]}
        self.profile = self.root / "profile"
        self.profile.mkdir()

    def enable(self, host="codex", background=False):
        return jobs.configure(self.store, self.ws, host, None, True, background=background,
                              profile=self.profile if background else None)

    def reserve(self):
        self.enable()
        queued = jobs.enqueue(self.store, self.ws)
        self.assertEqual(queued["status"], "QUEUED")
        self.assertEqual(jobs.enqueue(self.store, self.ws), queued)
        return jobs.claim(self.store, self.ws, "codex")

    def submit(self, grant, report=None):
        return jobs.submit(self.store, self.ws, "codex", grant["job_id"], grant["lease"], report or self.report)

    def test_disabled_by_default_and_no_raw_data_in_one_based_brief(self):
        self.assertEqual(jobs.enqueue(self.store, self.ws)["status"], "DISABLED")
        self.assertEqual(jobs.run_background(self.store, self.ws)["status"], "DISABLED")
        with self.assertRaises(RuntimeErrorBase):
            jobs.configure(self.store, self.ws, "codex", "auto", False)
        self.assertEqual(jobs.preview(self.store, self.ws)["model_calls"], 0)
        grant = self.reserve()
        self.assertEqual(grant["sources"][0]["number"], 1)
        self.assertEqual(grant["sources"], jobs.preview(self.store, self.ws)["sources"])
        for text in (self.ws, self.source_id, "core.py", "private-task", "class Core", str(self.root)):
            self.assertNotIn(text, canonical(grant))
        self.assertNotIn(grant["lease"], canonical(jobs.status(self.store, self.ws)))
        with self.assertRaises(RuntimeErrorBase):
            jobs.claim(self.store, self.other, "codex")
        with self.assertRaises(RuntimeErrorBase):
            jobs.claim(self.store, self.ws, "copilot")

    def test_lease_restart_and_duplicate_reply_cannot_publish(self):
        grant = self.reserve()
        client = Store(self.store.home)
        self.addCleanup(client.close)
        self.assertEqual(jobs.claim(client, self.ws, "codex")["status"], "BUSY")
        with self.assertRaisesRegex(RuntimeErrorBase, "lease"):
            self.submit(dict(grant, lease="wrong"))
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant, dict(self.report, insights=[dict(self.insight, sources=[2])]))
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant, dict(self.report, insights=[dict(self.insight, why="A proven cause.")]))
        receipt = self.submit(grant)
        self.assertEqual(receipt["status"], "DRAFT")
        self.assertEqual(receipt["references"][0]["id"], self.source_id)
        self.assertEqual(receipt["report"], self.report)
        self.assertEqual(jobs.reviewable(client, self.ws, grant["job_id"]), receipt)
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 0)
        self.assertEqual(jobs.enqueue(client, self.ws)["status"], "DRAFT")

    def test_stale_and_revoked_grants_fail_closed(self):
        grant = self.reserve()
        self.source.write_text("class Core: pass # changed", encoding="utf-8")
        self.assertEqual(self.submit(grant)["status"], "STALE")
        self.source.write_text("class Core: pass", encoding="utf-8")
        capture_episode(self.store, self.ws, dict(self.spec, why="A corrected explanation."), 1)
        grant = self.reserve()
        jobs.configure(self.store, self.ws, None, None, True)
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant)
        self.assertEqual(jobs.status(self.store, self.ws)["status"], "DISABLED")
        forget_workspace(self.store, self.ws, True)
        self.assertEqual(jobs.status(self.store, self.ws)["status"], "DISABLED")

    def test_active_lease_can_expire_but_old_holder_cannot_return(self):
        grant = self.reserve()
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with patch.object(jobs, "now", return_value=later):
            claim = jobs.claim(self.store, self.ws, "codex")
            self.assertNotEqual(claim["lease"], grant["lease"])
            self.assertEqual(claim["job_id"], grant["job_id"])
            with self.assertRaises(RuntimeErrorBase):
                self.submit(grant)
            self.submit(claim)

    def test_multiple_unreviewed_drafts_survive_publication_and_cancellation(self):
        first = self.submit(self.reserve())
        capture_episode(self.store, self.ws, dict(self.spec, task="another", title="Scope settings by feature"))
        grant = self.reserve()
        self.assertEqual(len(grant["sources"]), 2)
        second = self.submit(grant, dict(self.report, insights=[dict(self.insight, sources=[1, 2])]))
        review_episode(self.store, self.ws, self.source_id, 1, "publish", True)
        self.assertEqual(jobs.reviewable(self.store, self.ws, first["job_id"]), first)
        with self.assertRaises(RuntimeErrorBase):
            jobs.cancel(self.store, self.ws, second["job_id"], False)
        self.assertEqual(jobs.cancel(self.store, self.ws, second["job_id"], True)["status"], "CANCELLED")
        jobs.mark_reviewed(self.store, self.ws, first["job_id"])
        for item in (first, second):
            with self.assertRaises(RuntimeErrorBase):
                jobs.reviewable(self.store, self.ws, item["job_id"])

    def fixture_cli(self, host, answer):
        path = self.root / (host + (".exe" if os.name == "nt" else ""))
        (self.profile / ("auth.json" if host == "codex" else "config.json")).write_text("{}")
        switches = " ".join(jobs._arguments({"host": host, "model": "auto"}))
        script = f'''#!/usr/bin/env python3
import os,sys,json
if '--help' in sys.argv:
    print({switches!r})
elif 'features' in sys.argv:
    print(*{switches!r}.split(), sep=chr(10))
elif 'login' in sys.argv:
    print('Logged in using ChatGPT')
else:
    assert os.environ.get('NOOMESH_DREAM_CHILD') == '1'
    assert 'GH_TOKEN' not in os.environ and 'OPENAI_API_KEY' not in os.environ
    assert not os.path.isfile('core.py')
    req=json.load(sys.stdin)
    assert set(req)=={{'instruction','sources'}}
    assert req['sources'][0]['number']==1
    assert 'core.py' not in str(req)
    print({answer!r})
'''
        path.write_text(script, encoding="utf-8")
        path.chmod(0o700)
        return path

    @unittest.skipIf(os.name == "nt", "Synthetic executable uses a POSIX shebang")
    def test_isolated_noninteractive_adapters_and_profile_pin(self):
        for host in ("codex", "copilot"):
            with self.subTest(host=host):
                fake = self.fixture_cli(host, canonical(self.report))
                with patch.object(jobs.shutil, "which", return_value=str(fake)), \
                        patch.dict(os.environ, {"GH_TOKEN": "no", "OPENAI_API_KEY": "never"}):
                    self.enable(host, True)
                    jobs.enqueue(self.store, self.ws)
                    self.assertEqual(jobs.run_background(self.store, self.ws)["status"], "DRAFT")
                    capture_episode(self.store, self.ws, dict(self.spec, task=host, title=f"Review {host} adapter behavior"))
                    jobs.enqueue(self.store, self.ws)
                    fake.write_text("changed")
                    self.assertEqual(jobs.run_background(self.store, self.ws)["status"], "PENDING")

    def test_unknown_background_outcome_cannot_automatically_retry(self):
        fake = self.fixture_cli("codex", "INVALID")
        with patch.object(jobs.shutil, "which", return_value=str(fake)), \
                patch.object(jobs, "_preflight"), patch.object(jobs, "_invoke", side_effect=OSError("private")) as call:
            self.enable(background=True)
            job = jobs.enqueue(self.store, self.ws)
            self.assertEqual(jobs.run_background(self.store, self.ws)["status"], "UNCERTAIN")
            jobs.enqueue(self.store, self.ws)
            jobs.run_background(self.store, self.ws)
            call.assert_called_once()
            self.assertNotIn("private", canonical(jobs.status(self.store, self.ws)))
            self.assertEqual(jobs.retry(self.store, self.ws, job["job_id"], True)["status"], "QUEUED")

    def test_reconfiguration_revokes_only_old_grants_and_lease_races(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        grant = self.reserve()
        jobs.configure(self.store, self.ws, None, None, True)
        self.enable()
        queued = jobs.enqueue(self.store, self.ws)
        self.assertNotEqual(queued["job_id"], grant["job_id"])
        barrier = threading.Barrier(2, timeout=5)

        def competing_claim(_):
            other = Store(self.store.home)
            try:
                barrier.wait()
                return jobs.claim(other, self.ws, "codex")["status"]
            finally:
                other.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(competing_claim, [1, 2])), ["CLAIMED", "BUSY"])
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant)

    def test_mcp_only_returns_an_unverified_receipt(self):
        from local_learning_runtime.mcp import respond
        self.enable()
        jobs.enqueue(self.store, self.ws)

        def invoke(name, **kwargs):
            request = {"method": "tools/call", "params": {"name": name,
                       "arguments": dict(kwargs, workspace=self.ws, host="codex")}}
            return json.loads(respond(self.store, request)["content"][0]["text"])

        claim = invoke("local_dream_claim")
        receipt = invoke("local_dream_submit", job_id=claim["job_id"], lease=claim["lease"], report=self.report)
        self.assertEqual(receipt["status"], "DRAFT")
        self.assertNotIn("report", receipt)
        self.assertNotIn(self.source_id, canonical(receipt))
        self.assertNotIn(claim["lease"], canonical(receipt))

    def test_background_crash_expires_into_manual_review_and_does_not_resend(self):
        fake = self.fixture_cli("codex", "ignored")
        with patch.object(jobs.shutil, "which", return_value=str(fake)):
            self.enable(background=True)
        job = jobs.enqueue(self.store, self.ws)
        cfg = jobs._load(self.store, self.ws)["config"]
        jobs._reserve(self.store, self.ws, "codex", cfg["client"])
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with patch.object(jobs, "now", return_value=later), patch.object(jobs, "_invoke") as invoke:
            self.assertEqual(jobs.run_background(self.store, self.ws)["status"], "UNCERTAIN")
            invoke.assert_not_called()
            self.assertEqual(jobs.retry(self.store, self.ws, job["job_id"], True)["status"], "QUEUED")

    def test_cancelled_jobs_require_explicit_retry_in_the_original_scope(self):
        grant = self.reserve()
        job_id = grant["job_id"]
        self.assertEqual(jobs.cancel(self.store, self.ws, job_id, True)["status"], "CANCELLED")
        self.assertEqual(jobs.enqueue(self.store, self.ws)["status"], "CANCELLED")
        self.assertEqual(jobs.claim(self.store, self.ws, "codex")["status"], "EMPTY")
        with self.assertRaises(RuntimeErrorBase):
            jobs.retry(self.store, self.ws, job_id, False)
        jobs.retry(self.store, self.ws, job_id, True)
        replacement = jobs.claim(self.store, self.ws, "codex")
        with self.assertRaises(RuntimeErrorBase):
            self.submit(grant)
        self.assertNotEqual(replacement["lease"], grant["lease"])
        self.enable("copilot")
        with self.assertRaises(RuntimeErrorBase):
            jobs.retry(self.store, self.ws, job_id, True)

    def test_empty_window_retires_only_unclaimed_jobs(self):
        self.enable()
        self.assertEqual(jobs.enqueue(self.store, self.ws)["status"], "QUEUED")
        review_episode(self.store, self.ws, self.source_id, 1, "ignore", True)
        self.assertEqual(jobs.enqueue(self.store, self.ws)["status"], "NO_SOURCES")
        self.assertEqual(jobs.status(self.store, self.ws)["status"], "STALE")
        self.assertEqual(jobs.claim(self.store, self.ws, "codex")["status"], "EMPTY")

    def test_approved_queued_sources_stay_eligible_without_historical_backfill(self):
        from local_learning_runtime import growth, study
        old = capture_episode(self.store, self.ws, dict(self.spec, task="historical", title="Keep this historical item local"))
        review_episode(self.store, self.ws, old["id"], 1, "publish", True)
        self.enable()
        first = jobs.enqueue(self.store, self.ws)
        review_episode(self.store, self.ws, self.source_id, 1, "publish", True)
        self.assertEqual(jobs.enqueue(self.store, self.ws), first)
        self.assertEqual([r["title"] for r in jobs.preview(self.store, self.ws)["sources"]], [self.spec["title"]])
        grant = jobs.claim(self.store, self.ws, "codex")
        self.assertEqual([row["title"] for row in grant["sources"]], [self.spec["title"]])
        receipt = self.submit(grant)
        self.assertEqual(receipt["status"], "DRAFT")
        saved = growth.accept_job(self.store, self.ws, grant["job_id"], True)
        self.assertEqual(saved["status"], "SAVED")
        entry = study.detail(self.store, self.ws, saved["explanation_ids"][0])
        self.assertEqual([c["subject"] for c in entry["citations"]], [self.source_id])
        self.assertEqual(jobs.enqueue(self.store, self.ws)["status"], "NO_SOURCES")
        self.assertEqual(jobs.preview(self.store, self.ws)["sources"], [])

    def test_newer_records_do_not_change_a_pinned_request_at_claim_or_submit(self):
        self.enable()
        first = jobs.enqueue(self.store, self.ws)
        for i in range(9):
            capture_episode(self.store, self.ws, dict(self.spec, task=f"task-{i}", title=f"Compare another feature {i}"))
        jobs.enqueue(self.store, self.ws)
        grant = jobs.claim(self.store, self.ws, "codex")
        self.assertEqual(grant["job_id"], first["job_id"])
        self.assertEqual([r["title"] for r in grant["sources"]], [self.spec["title"]])
        review_episode(self.store, self.ws, self.source_id, 1, "publish", True)
        self.assertEqual(self.submit(grant)["status"], "DRAFT")
        self.assertEqual(len(jobs.claim(self.store, self.ws, "codex")["sources"]), 8)

    def test_publication_with_edits_or_a_held_memo_cannot_validate_a_lease(self):
        grant = self.reserve()
        review_episode(self.store, self.ws, self.source_id, 1, "publish", True,
                       edits={"why": "The owner may change after a switch."})
        self.assertEqual(self.submit(grant)["status"], "STALE")
        other = capture_episode(self.store, self.ws, dict(self.spec, task="other"))
        grant = self.reserve()
        approved = review_episode(self.store, self.ws, other["id"], 1, "publish", True)
        from local_learning_runtime.feedback import record_feedback
        record_feedback(self.store, self.ws, approved["memo_id"], 1, "needs_correction", True)
        self.assertEqual(self.submit(grant)["status"], "STALE")

    def test_unsafe_entries_are_filtered_before_the_eight_source_window(self):
        for i in range(9):
            unsafe = dict(self.spec, task=f"unsafe-{i}", title=f"Keep UI/UX decisions local number {i}")
            capture_episode(self.store, self.ws, unsafe)
        new = capture_episode(self.store, self.ws, dict(self.spec, task="clean", title="Compare the second case"))
        grant = self.reserve()
        self.assertEqual([row["number"] for row in grant["sources"]], [1, 2])
        self.assertNotIn("UI/UX", canonical(grant))
        receipt = self.submit(grant, dict(self.report, insights=[dict(self.insight, sources=[1, 2])]))
        self.assertEqual([r["id"] for r in receipt["references"]], [new["id"], self.source_id])

    def test_no_tool_or_auth_inheritance(self):
        fake = self.fixture_cli("codex", "ignored")
        with patch.object(jobs.shutil, "which", return_value=str(fake)):
            (self.profile / "hooks").mkdir()
            with self.assertRaises(RuntimeErrorBase):
                self.enable(background=True)
        codex = jobs._arguments({"host": "codex", "model": "demo"})
        self.assertIn("--ignore-user-config", codex)
        self.assertIn("read-only", codex)
        self.assertIn("shell_tool", codex)
        copilot = jobs._arguments({"host": "copilot", "model": "demo"})
        self.assertIn("--disable-builtin-mcps", copilot)
        self.assertIn("--no-custom-instructions", copilot)
        self.assertIn("--no-ask-user", copilot)
        self.assertIn("--available-tools=ask_user", copilot)
        with patch.dict(os.environ, {"GH_TOKEN": "private", "APPROVAL": "1"}):
            env = jobs._env({"host": "copilot", "client": {"profile": str(self.profile)}}, str(self.root))
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(env["COPILOT_ALLOW_PROCESS_SPAWN"], "0")
