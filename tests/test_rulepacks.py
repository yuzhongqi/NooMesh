import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.discovery import register_alias
from local_learning_runtime.learning import authorize, forget_workspace, tokenize
from local_learning_runtime.porting import (build_porting_directive,
                                            is_foreign_reference_source,
                                            is_target_production_source)
from local_learning_runtime.rulepacks import (disable_rulepack, get_rulepack,
                                              list_rulepacks,
                                              load_effective_rulepack,
                                              set_rulepack)
from local_learning_runtime.structural_gates import audit_diff


class RulepacksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono = self.root / "repo"
        self.mono.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.mono), check=True)
        self.app_root = self.mono / "app"
        self.sdk_root = self.mono / "sdk"
        self.app_root.mkdir()
        self.sdk_root.mkdir()

        self.store = Store(self.root / "state")
        self.store.register("demo-app/android", self.app_root, "android")
        self.store.register("demo-sdk/android", self.sdk_root, "android")
        authorize(self.store, ["demo-app/android", "demo-sdk/android"], True)
        register_alias(self.store, "demo-app/android", self.mono, True, True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_no_rulepack_defaults_degrade_gracefully_and_enforce_scope_limits(self):
        small_diff = (
            "diff --git a/sdk/core/src/main/java/Foo.kt b/sdk/core/src/main/java/Foo.kt\n"
            "+++ b/sdk/core/src/main/java/Foo.kt\n"
            "@@ -1,0 +1,1 @@\n"
            "+val a = 1\n"
        )
        res = audit_diff(self.store, self.sdk_root, diff_text=small_diff)
        self.assertEqual(res["verdict"], "PASS")
        self.assertEqual(res["rulepacks"], [])
        self.assertEqual(res["violations"], [])

        # >35 production files triggers baseline diff_limits warning even without any rulepack.
        big_diff = "\n".join(
            f"diff --git a/sdk/core/src/main/java/F{i}.kt b/sdk/core/src/main/java/F{i}.kt\n"
            f"+++ b/sdk/core/src/main/java/F{i}.kt\n@@ -1,0 +1,1 @@\n+val x{i} = {i}"
            for i in range(38)
        )
        big_res = audit_diff(self.store, self.sdk_root, diff_text=big_diff)
        self.assertEqual(big_res["verdict"], "SPLIT_ADVISORY")
        self.assertEqual(big_res["warn_count"], 1)
        self.assertEqual(big_res["violations"][0]["rule"], "pr_scope_and_stack_split")

        # Porting defaults use neutral wording & generic extension checks.
        directive = build_porting_directive(self.store, "demo-app/android", ["ios"], epoch=1)
        self.assertIn("ChangeGate", directive["mandatory_workflow"][2])
        self.assertTrue(is_foreign_reference_source("/repo/ios/Foo.swift", "android", ["ios"]))
        self.assertTrue(is_foreign_reference_source("/repo/web/App.tsx", "android", ["web"]))
        self.assertFalse(is_foreign_reference_source("/repo/sdk/Foo.kt", "android", ["ios", "web"]))
        self.assertTrue(is_target_production_source(str(self.app_root / "Foo.kt"), [self.app_root]))

    def test_validation_is_fail_closed_for_approval_redos_schema_and_secrets(self):
        base = {
            "schema": "llr.rulepack.v1",
            "id": "demo-pack",
            "workspace": "demo-sdk/android",
        }
        # Missing approval rejected
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            set_rulepack(self.store, base, approve=False)

        # Unknown rule kind rejected
        with self.assertRaisesRegex(RuntimeErrorBase, "kind"):
            set_rulepack(self.store, dict(base, rules=[{"id": "r1", "kind": "exec_shell"}]), approve=True)

        # Unknown top-level field rejected
        with self.assertRaisesRegex(RuntimeErrorBase, "Unexpected object fields"):
            set_rulepack(self.store, dict(base, unexpected=True), approve=True)

        # Invalid regex rejected
        with self.assertRaisesRegex(RuntimeErrorBase, "regular expression"):
            set_rulepack(self.store, dict(base, rules=[{
                "id": "bad-rx", "kind": "stateless_path_rule",
                "path_all_contains": ["a/"], "forbidden_regex": "[unterminated",
            }]), approve=True)

        # Nested quantifier ReDoS regex rejected
        with self.assertRaisesRegex(RuntimeErrorBase, "ReDoS"):
            set_rulepack(self.store, dict(base, rules=[{
                "id": "redos-rx", "kind": "stateless_path_rule",
                "path_all_contains": ["a/"], "forbidden_regex": "(a+)+$",
            }]), approve=True)

        # Secret/email literal inside rulepack rejected by privacy gate
        with self.assertRaisesRegex(RuntimeErrorBase, "sensitive"):
            set_rulepack(self.store, dict(base, title="Contact alice@example.com for rules"), approve=True)

    def test_federated_merge_priority_disable_cli_and_forget_workspace(self):
        sdk_pack = {
            "schema": "llr.rulepack.v1",
            "id": "shared-pack",
            "workspace": "demo-sdk/android",
            "extra_stopwords": ["customstop"],
            "diff_limits": {"max_prod_files": 20},
            "layers": [{"name": "core", "path_any_contains": ["core/src/main/"]}],
            "rules": [
                {
                    "id": "shared-rule",
                    "kind": "forbidden_pattern_in_layer",
                    "severity": "ERROR",
                    "layer": "core",
                    "forbidden_regex": r'"(SdkToken_[A-Z]+)"',
                },
                {
                    "id": "spread-rule",
                    "kind": "max_call_spread",
                    "severity": "ERROR",
                    "target_file_suffixes": ["UseCase.kt"],
                    "call_regex": r"\b(guardCall)\s*\(",
                    "def_prefix": "fun ",
                    "max_files": 1,
                },
            ],
        }
        app_pack = {
            "schema": "llr.rulepack.v1",
            "id": "app-override",
            "workspace": "demo-app/android",
            "diff_limits": {"max_prod_files": 10},
            "rules": [
                {
                    "id": "shared-rule",
                    "kind": "forbidden_pattern_in_layer",
                    "severity": "WARN",
                    "layer": "core",
                    "forbidden_regex": r'"(AppToken_[A-Z]+)"',
                }
            ],
        }

        # Install via CLI dispatch
        spec_a = self.root / "sdk_pack.json"
        spec_b = self.root / "app_pack.json"
        spec_a.write_text(json.dumps(sdk_pack), encoding="utf-8")
        spec_b.write_text(json.dumps(app_pack), encoding="utf-8")

        args_a = parser().parse_args(["--home", str(self.store.home), "rulepack-set", str(spec_a), "--approve"])
        out_a = dispatch(self.store, args_a)
        self.assertEqual(out_a["status"], "INSTALLED")
        self.assertEqual(out_a["version"], 1)

        # Identical reinstall is NOOP
        out_noop = dispatch(self.store, args_a)
        self.assertEqual(out_noop["status"], "NOOP")

        # Version conflict is rejected on stale expected_version
        with self.assertRaisesRegex(RuntimeErrorBase, "version conflict"):
            set_rulepack(self.store, dict(sdk_pack, title="v2"), approve=True, expected_version=0)

        args_b = parser().parse_args(["--home", str(self.store.home), "rulepack-set", str(spec_b), "--approve"])
        dispatch(self.store, args_b)

        # Effective rulepack for demo-app/android merges federated demo-sdk/android, with primary winning on collision!
        eff = load_effective_rulepack(self.store, "demo-app/android")
        self.assertEqual(eff["diff_limits"]["max_prod_files"], 10)
        self.assertIn("customstop", eff["extra_stopwords"])
        self.assertNotIn("customstop", tokenize("customstop widget", eff["extra_stopwords"]))
        self.assertIn("widget", tokenize("customstop widget", eff["extra_stopwords"]))
        shared = next(r for r in eff["rules"] if r["id"] == "shared-rule")
        self.assertEqual(shared["severity"], "WARN")
        self.assertEqual(shared["forbidden_regex"], r'"(AppToken_[A-Z]+)"')

        # CLI rulepack-show --effective works cleanly
        show_args = parser().parse_args([
            "--home", str(self.store.home), "rulepack-show", "--workspace", "demo-app/android", "--effective"
        ])
        shown = dispatch(self.store, show_args)
        self.assertIn("customstop", shown["extra_stopwords"])

        # max_call_spread skips `fun guardCall(` definitions while catching >=2 call files
        spread_diff = (
            "diff --git a/sdk/core/src/main/java/DefUseCase.kt b/sdk/core/src/main/java/DefUseCase.kt\n"
            "+++ b/sdk/core/src/main/java/DefUseCase.kt\n@@ -1,0 +1,1 @@\n+fun guardCall() {}\n"
            "diff --git a/sdk/core/src/main/java/AUseCase.kt b/sdk/core/src/main/java/AUseCase.kt\n"
            "+++ b/sdk/core/src/main/java/AUseCase.kt\n@@ -1,0 +1,1 @@\n+guardCall()\n"
            "diff --git a/sdk/core/src/main/java/BUseCase.kt b/sdk/core/src/main/java/BUseCase.kt\n"
            "+++ b/sdk/core/src/main/java/BUseCase.kt\n@@ -1,0 +1,1 @@\n+guardCall()\n"
        )
        spread_res = audit_diff(self.store, self.sdk_root, diff_text=spread_diff)
        self.assertEqual(spread_res["verdict"], "FAIL")
        self.assertEqual(spread_res["violations"][0]["symbols"], [
            "sdk/core/src/main/java/AUseCase.kt",
            "sdk/core/src/main/java/BUseCase.kt",
        ])

        # Monorepo alias checkout: wrapper file lives under git_root subpath (not app_root),
        # discovered via explicit wrapper_search_roots without scanning bare monorepo root.
        elig_path = self.mono / "shared-sdk" / "core" / "src" / "main" / "DemoEligibility.kt"
        elig_path.parent.mkdir(parents=True, exist_ok=True)
        elig_path.write_text(
            "val AppConfig.isSpecialModeActive: Boolean get() = flags.enableSpecialMode\n",
            encoding="utf-8",
        )
        alias_pack = {
            "schema": "llr.rulepack.v1",
            "id": "alias-wrapper-pack",
            "workspace": "demo-app/android",
            "rules": [{
                "id": "alias_wrapper",
                "kind": "wrapper_bypass",
                "severity": "ERROR",
                "wrapper_search_roots": ["shared-sdk/core/src/main"],
                "wrapper_file_globs": ["*Eligibility*.kt"],
                "wrapper_decl_regex": r"\bval\s+AppConfig\.is([A-Za-z0-9_]+)Active\s*:\s*Boolean\b",
                "raw_read_regex": r"\bflags\.enable([A-Za-z0-9_]+)\b",
                "target_file_suffixes": ["UseCase.kt"],
                "skip_name_substrings": ["Eligibility"],
                "replacement_template": "appConfig.is{stem}Active",
            }],
        }
        set_rulepack(self.store, alias_pack, approve=True)
        alias_diff = (
            "diff --git a/shared-sdk/core/src/main/RunUseCase.kt b/shared-sdk/core/src/main/RunUseCase.kt\n"
            "+++ b/shared-sdk/core/src/main/RunUseCase.kt\n@@ -1,0 +1,1 @@\n+if (flags.enableSpecialMode) {}\n"
        )
        alias_res = audit_diff(self.store, self.app_root, diff_text=alias_diff)
        self.assertEqual(alias_res["verdict"], "FAIL")
        self.assertEqual(alias_res["violations"][0]["replacement"], "appConfig.isSpecialModeActive")
        disable_rulepack(self.store, "demo-app/android", "alias-wrapper-pack", approve=True)

        # Disable removes rulepack from effective set
        dis_args = parser().parse_args([
            "--home", str(self.store.home), "rulepack-disable", "app-override",
            "--workspace", "demo-app/android", "--approve",
        ])
        self.assertEqual(dispatch(self.store, dis_args)["status"], "DISABLED")
        self.assertEqual(get_rulepack(self.store, "demo-app/android", "app-override")["lifecycle"], "disabled")
        self.assertEqual(list_rulepacks(self.store, "demo-app/android")["count"], 0)
        eff_after = load_effective_rulepack(self.store, "demo-app/android")
        self.assertEqual(eff_after["diff_limits"]["max_prod_files"], 20)

        # forget_workspace cleans up rulepacks & rulepack_versions without FK constraint failure
        forget_workspace(self.store, "demo-sdk/android", approve=True)
        self.assertEqual(list_rulepacks(self.store, "demo-sdk/android", include_disabled=True)["count"], 0)

    def test_rulepack_templates_preserve_literal_braces_and_block_format_traversal(self):
        from local_learning_runtime.context import knowledge_revision

        rev_before = knowledge_revision(self.store)
        pack = {
            "schema": "llr.rulepack.v1",
            "id": "safe-template-pack",
            "workspace": "demo-sdk/android",
            "layers": [{"name": "core", "path_any_contains": ["core/src/main/"]}],
            "rules": [{
                "id": "safe_tmpl_rule",
                "kind": "forbidden_pattern_in_layer",
                "severity": "ERROR",
                "layer": "core",
                "forbidden_regex": r'"(Bad_[A-Z]+)"',
                "message": "Avoid {symbol} in {file}; literal { map } and {file.__class__} and {unknown} must stay inert",
            }],
        }
        set_rulepack(self.store, pack, approve=True)
        rev_after = knowledge_revision(self.store)
        self.assertNotEqual(rev_before, rev_after)

        diff_txt = (
            "diff --git a/sdk/core/src/main/java/Demo.kt b/sdk/core/src/main/java/Demo.kt\n"
            "+++ b/sdk/core/src/main/java/Demo.kt\n@@ -1,0 +1,1 @@\n+val x = \"Bad_TOKEN\"\n"
        )
        res = audit_diff(self.store, self.sdk_root, diff_text=diff_txt)
        self.assertEqual(res["verdict"], "FAIL")
        msg = res["violations"][0]["message"]
        self.assertIn("Avoid Bad_TOKEN in Demo.kt", msg)
        self.assertIn("{ map }", msg)
        self.assertIn("{file.__class__}", msg)
        self.assertIn("{unknown}", msg)
        self.assertNotIn("<class 'str'>", msg)

    def test_repo_contains_no_private_paths_or_proprietary_identifiers(self):
        repo_root = Path(__file__).resolve().parents[1]
        forbidden = [
            "/Volumes" + "/Office/",
            "Ocm" + "ChangeGates",
            "CopilotHost" + "ConfigProvider",
            "feature" + "Gator",
            "Stream" + "HubChatService",
            "streamhub" + "-chat-service",
            "office" + "mobile",
            "ocm" + "/ios/",
            "CopilotChat" + "ViewModel+",
            "bxl" + "config.json",
            "SealSource" + "Directory",
            "8123" + "6196",
            "8123" + "0999",
            "8123" + "1034",
        ]
        scan_dirs = [
            repo_root / "local_learning_runtime",
            repo_root / "schemas",
            repo_root / "adapters",
            repo_root / "tests",
            repo_root / "tools",
            repo_root / "docs",
        ]
        extra_files = [repo_root / "README.md"]
        hits = []
        scan_paths = list(extra_files)
        for directory in scan_dirs:
            if directory.is_dir():
                scan_paths.extend(sorted(directory.rglob("*")))
        for path in scan_paths:
            if not path.is_file() or path.suffix in (".pyc", ".png", ".ico", ".exe"):
                continue
            if "__pycache__" in path.parts:
                continue
            content = path.read_text(encoding="utf-8", errors="ignore")
            lower_content = content.lower()
            for token in forbidden:
                if token.lower() in lower_content:
                    hits.append(f"{path.relative_to(repo_root)} -> {token}")
        self.assertEqual(hits, [], "Repository hygiene violation(s) found:\n" + "\n".join(hits))

    def test_mcp_platform_enums_and_default_source_extensions_support_generic_workspaces(self):
        from local_learning_runtime.mcp import TOOLS

        checked = 0
        for tool in TOOLS:
            plat_prop = tool["inputSchema"]["properties"].get("platform")
            if plat_prop and "enum" in plat_prop:
                self.assertIn("generic", plat_prop["enum"], msg=tool["name"])
                self.assertIn("android", plat_prop["enum"], msg=tool["name"])
                self.assertIn("ios", plat_prop["enum"], msg=tool["name"])
                checked += 1
        self.assertEqual(checked, 4)

        py_root = self.mono / "py-service"
        py_root.mkdir()
        self.store.register("py-service/generic", py_root, "generic")
        ios_root = self.mono / "ios-app"
        ios_root.mkdir()
        self.store.register("ios-app/ios", ios_root, "ios")

        py_exts = load_effective_rulepack(self.store, "py-service/generic")["porting"]["target_source_extensions"]
        ios_exts = load_effective_rulepack(self.store, "ios-app/ios")["porting"]["target_source_extensions"]
        and_exts = load_effective_rulepack(self.store, "demo-sdk/android")["porting"]["target_source_extensions"]
        self.assertIn(".py", py_exts)
        self.assertIn(".ts", py_exts)
        self.assertIn(".go", py_exts)
        self.assertIn(".swift", ios_exts)
        self.assertNotIn(".kt", ios_exts)
        self.assertIn(".kt", and_exts)


if __name__ == "__main__":
    unittest.main()
