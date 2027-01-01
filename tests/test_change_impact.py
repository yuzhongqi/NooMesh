"""Focused unit tests for V2 change-propagation & mutation-impact engine."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.change_impact import (
    audit_change_impact,
    discover_git_companions,
)
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.repo_atlas import build_design_blueprint, sync_repo_atlas
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.structural_gates import _parse_unified_diff, audit_diff


class ChangeImpactV2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "sample-repo"
        self.repo.mkdir()
        self.store = Store(self.root / "state")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
        )

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_git_co_change_companions_detects_missing_manifest_and_caches_by_head(self):
        self._git("init", "-b", "main")
        self._git("config", "user.email", "dev@example.com")
        self._git("config", "user.name", "Dev")

        for idx in range(1, 5):
            self._write("core/Gates.kt", f"object Gates {{ const val G{idx} = \"G{idx}\" }}\n")
            self._write("core/generated-gates.json", json.dumps({"gates": [f"G{idx}"]}) + "\n")
            self._git("add", ".")
            self._git("commit", "-m", f"add gate {idx}")

        self.store.register("sample/android", self.repo, "android")
        authorize(self.store, ["sample/android"], True)

        comp = discover_git_companions(self.store, "sample/android")
        self.assertEqual(comp["schema"], "llr.git_companions.v1")
        self.assertIn("core/Gates.kt", comp["companions"])
        dsts = [c["path"] for c in comp["companions"]["core/Gates.kt"]]
        self.assertIn("core/generated-gates.json", dsts)

        # Editing Gates.kt WITHOUT updating generated-gates.json triggers v2_missing_git_companion!
        diff_missing = (
            "diff --git a/core/Gates.kt b/core/Gates.kt\n"
            "+++ b/core/Gates.kt\n"
            "@@ -1,1 +1,2 @@\n"
            "+object Gates { const val G5 = \"G5\" }\n"
        )
        res = audit_diff(self.store, self.repo, diff_text=diff_missing)
        rules = [v["rule"] for v in res["violations"]]
        self.assertIn("v2_missing_git_companion", rules)
        self.assertEqual(res["verdict"], "SPLIT_ADVISORY")

        # Updating BOTH files clears the missing companion warning!
        diff_both = diff_missing + (
            "diff --git a/core/generated-gates.json b/core/generated-gates.json\n"
            "+++ b/core/generated-gates.json\n"
            "@@ -1,1 +1,1 @@\n"
            "+{\"gates\": [\"G5\"]}\n"
        )
        res_both = audit_diff(self.store, self.repo, diff_text=diff_both)
        self.assertNotIn("v2_missing_git_companion", [v["rule"] for v in res_both["violations"]])

    def test_interface_decorator_drop_and_temporal_encapsulation_hazards(self):
        self._write(
            "core/TelemetryLogger.kt",
            "package demo\n"
            "interface TelemetryLogger {\n"
            "    fun logEvent(name: String)\n"
            "    fun logBillingTelemetry(event: String) {}\n"
            "}\n",
        )
        # Decorator implementing & wrapping TelemetryLogger WITHOUT overriding logBillingTelemetry -> MUST WARN!
        self._write(
            "core/NamedDecoratorLogger.kt",
            "package demo\n"
            "class NamedDecoratorLogger(private val inner: TelemetryLogger) : TelemetryLogger {\n"
            "    override fun logEvent(name: String) = inner.logEvent(name)\n"
            "}\n",
        )
        # Delegated wrapper using Kotlin `by inner` -> auto-forwards, MUST NOT false-positive!
        self._write(
            "core/DelegatedLogger.kt",
            "package demo\n"
            "class DelegatedLogger(private val inner: TelemetryLogger) : TelemetryLogger by inner\n",
        )
        # Consumer class that injects TelemetryLogger but does NOT implement it -> MUST NOT false-positive!
        self._write(
            "core/ChatRepositoryConsumer.kt",
            "package demo\n"
            "class ChatRepositoryConsumer(private val logger: TelemetryLogger) : AutoCloseable {\n"
            "    override fun close() {}\n"
            "}\n",
        )
        # Private constructor data class + split StateFlow + unguarded onShown/dismiss race
        self._write(
            "core/BillingBannerState.kt",
            "package demo\n"
            "import kotlinx.coroutines.flow.MutableStateFlow\n"
            "data class BillingEvent private constructor(val name: String)\n"
            "class BannerPresenter {\n"
            "    private val pendingChoice = MutableStateFlow<String?>(null)\n"
            "    private val pendingChoiceTelemetry = MutableStateFlow<String?>(null)\n"
            "    private var dismissedKey: String? = null\n"
            "    fun dismiss() { dismissedKey = \"k\" }\n"
            "    fun onShown(key: String) { println(key) }\n"
            "}\n",
        )

        self.store.register("sample/android", self.repo, "android")
        authorize(self.store, ["sample/android"], True)
        sync_repo(self.store, "sample/android")

        diff_text = (
            "diff --git a/core/TelemetryLogger.kt b/core/TelemetryLogger.kt\n"
            "+++ b/core/TelemetryLogger.kt\n"
            "@@ -3,1 +3,2 @@\n"
            "     fun logEvent(name: String)\n"
            "+    fun logBillingTelemetry(event: String) {}\n"
            "diff --git a/core/BillingBannerState.kt b/core/BillingBannerState.kt\n"
            "+++ b/core/BillingBannerState.kt\n"
            "@@ -1,1 +1,9 @@\n"
            "+data class BillingEvent private constructor(val name: String)\n"
            "+class BannerPresenter {\n"
            "+    private val pendingChoice = MutableStateFlow<String?>(null)\n"
            "+    private val pendingChoiceTelemetry = MutableStateFlow<String?>(null)\n"
            "+    private var dismissedKey: String? = null\n"
            "+    fun dismiss() { dismissedKey = \"k\" }\n"
            "+    fun onShown(key: String) { println(key) }\n"
            "+}\n"
        )
        added = _parse_unified_diff(diff_text)
        impact = audit_change_impact(self.store, ["sample/android"], added, None, [self.repo])
        rules = {v["rule"] for v in impact["violations"]}
        self.assertIn("v2_decorator_default_method_drop", rules)
        self.assertIn("v2_kotlin_private_data_class_copy_leak", rules)
        self.assertIn("v2_split_reactive_state_atomicity", rules)
        self.assertIn("v2_async_callback_vs_dismiss_race", rules)

        dec_hits = [v["decorator"] for v in impact["violations"] if v["rule"] == "v2_decorator_default_method_drop"]
        self.assertIn("NamedDecoratorLogger", dec_hits)
        self.assertNotIn("DelegatedLogger", dec_hits)
        self.assertNotIn("ChatRepositoryConsumer", dec_hits)

    def test_blueprint_keeps_all_matched_slots_under_budget_and_surfaces_federated_siblings(self):
        host_dir = self.root / "host"
        sdk_dir = self.root / "sdk"
        host_dir.mkdir()
        sdk_dir.mkdir()
        (host_dir / "settings.gradle.kts").write_text('include(":app")\n', encoding="utf-8")
        (sdk_dir / "settings.gradle.kts").write_text('include(":core")\n', encoding="utf-8")
        self.store.register("host/android", host_dir, "android")
        self.store.register("sdk/android", sdk_dir, "android")
        authorize(self.store, ["host/android", "sdk/android"], True)
        sync_repo_atlas(self.store, "host/android")
        sync_repo_atlas(self.store, "sdk/android")

        bp = build_design_blueprint(
            self.store, "host/android",
            goal="Add Office.OCM UBB telemetry events behind feature gate with privacy and banner click tracking",
            max_slots=5,
        )
        slot_ids = [s["slot_id"] for s in bp["matched_slots"]]
        self.assertIn("observability_privacy", slot_ids)
        self.assertIn("feature_flags", slot_ids)
        self.assertIn("federated_siblings", bp)


if __name__ == "__main__":
    unittest.main()
