import re
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Set

from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.inbox import register_live_session
from local_learning_runtime.investigation import record_time, time_report
from local_learning_runtime.learning import authorize, search
from local_learning_runtime.menubar import (menubar_hits_detail, menubar_item_detail,
                                            menubar_list, menubar_remove_workspace,
                                            menubar_snapshot)
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.solutions import execute_solution, propose_solution


def _extract_swift_required_fields(swift_src: str, struct_name: str) -> Set[str]:
    """Extract non-optional stored `let`/`var` property names of a Swift Decodable struct."""
    pattern = re.compile(rf"\bstruct\s+{re.escape(struct_name)}\b[^{{]*\{{")
    match = pattern.search(swift_src)
    if not match:
        raise AssertionError(f"Swift struct {struct_name} not found")
    depth = 0
    start = match.end() - 1
    end = len(swift_src)
    for idx in range(start, len(swift_src)):
        ch = swift_src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx
                break
    body = swift_src[start + 1:end]
    # Walk line-by-line tracking nested brace depth so nested structs / computed vars are skipped.
    fields: Set[str] = set()
    nested = 0
    for raw_line in body.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if nested == 0 and (line.startswith("let ") or line.startswith("var ")):
            # Skip computed properties (`var id: String { ... }`)
            if "{" not in line and ":" in line:
                decl_part, type_part = line[4:].split(":", 1)
                type_clean = type_part.split("=", 1)[0].strip()
                if not type_clean.endswith("?"):
                    for name in decl_part.split(","):
                        clean_name = name.strip()
                        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean_name):
                            fields.add(clean_name)
        nested += line.count("{") - line.count("}")
    return fields


def _extract_csharp_primary_keys(cs_src: str, var_name: str) -> Set[str]:
    """Extract top-level keys read from `var_name` via JsonHelpers.<Method>(var_name, \"key\", ...)."""
    rx = re.compile(
        rf'JsonHelpers\.(?:Str|Bool|Int|Long|Double|Dict|DictList|StrList)\(\s*{re.escape(var_name)}\s*,\s*"([^"]+)"'
    )
    keys: Set[str] = set()
    for m in rx.finditer(cs_src):
        # Ignore keys that only appear inside a nested fallback argument of another JsonHelpers call.
        prefix = cs_src[max(0, m.start() - 60):m.start()]
        if re.search(rf'JsonHelpers\.[A-Za-z]+\(\s*{re.escape(var_name)}\s*,\s*"[^"]+"\s*,\s*$', prefix):
            continue
        keys.add(m.group(1))
    return keys


class HudSchemaContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.anchor_file = self.repo / "AppConfig.kt"
        self.anchor_file.write_text("object AppConfig { const val READY = true }\n", encoding="utf-8")
        self.cfg_file = self.repo / "buildconfig.json"
        self.cfg_file.write_text('{"strict": true}\n', encoding="utf-8")

        self.store = Store(self.root / "state")
        self.store.register("demo/android", self.repo, "android")
        authorize(self.store, ["demo/android"], True)

        # Seed Memo + Claim + Verified Solution + Hit + Live Session + Time Record
        propose_memo(self.store, {
            "schema": "llr.memo.v1",
            "id": "app-config-rule",
            "workspace": "demo/android",
            "kind": "rule",
            "title": "AppConfig startup order: read READY before init",
            "when": "Touching AppConfig initialization",
            "rule": "1. Check AppConfig.READY first. 2. Avoid static caching.",
            "trap": "Reading before READY throws.",
            "tags": ["config"],
            "acquisition_tokens": 6000,
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified AppConfig.kt",
                "anchors": [{
                    "path": "AppConfig.kt",
                    "sha256": file_digest(self.anchor_file),
                    "symbols": ["object AppConfig"],
                }],
            },
        }, expected_version=0, approve=True)

        conds = {"platform": "android", "artifact_sha256": file_digest(self.anchor_file)}
        ev = self.store.observe("ev-1", "demo/android", conds, b'{"ready": true}', "application/json")
        cand = self.store.propose({
            "id": "app-config-claim",
            "workspace": "demo/android",
            "task_type": "startup",
            "statement": "AppConfig.READY is true at boot.",
            "conditions": conds,
            "anchors": [{
                "path": "AppConfig.kt",
                "sha256": file_digest(self.anchor_file),
                "symbols": ["object AppConfig"],
            }],
            "checks": [{"kind": "json_equals", "evidence_id": ev["evidence_id"], "pointer": "/ready", "expected": True}],
            "dependencies": [],
            "provenance": {"title": "AppConfig READY verified", "kind": "source_audit"},
        })
        self.store.accept(cand["candidate_id"], 0, None, True)

        cfg_sha = file_digest(self.cfg_file)
        propose_solution(self.store, {
            "schema": "llr.solution.v1",
            "id": "check-buildconfig",
            "workspace": "demo/android",
            "problem": {"intent": "cfg", "goal": "Check buildconfig.json digest", "patterns": ["check {f}"]},
            "parameters": {"f": {"type": "string", "enum": ["buildconfig.json"]}},
            "preconditions": [{"kind": "file_sha256", "path": {"input": "f"}, "expected": cfg_sha}],
            "steps": [{"id": "s1", "op": "inspect_file", "path": {"input": "f"}}],
            "postconditions": [{"step": "s1", "pointer": "/sha256", "expected": cfg_sha}],
            "result": {"sha256": {"step": "s1", "pointer": "/sha256"}},
            "boundaries": ["buildconfig only"],
        }, expected_version=0, approve=True)
        execute_solution(self.store, "demo/android", "check-buildconfig", "train", "c1",
                         {"f": "buildconfig.json"}, {}, verify_candidate=True, approve=True)

        register_live_session(self.store, "sess-contract-1234", "copilot", str(self.repo), "Check AppConfig", state="active")
        search(self.store, self.repo, "AppConfig startup order READY", "sess-contract-1234", actual=conds)
        search(self.store, self.repo, "AppConfig startup order READY", "sess-contract-5678", actual=conds)
        search(self.store, self.repo, "AppConfig startup order READY", "sess-contract-9012", actual=conds)
        record_time(self.store, "demo/android", "ep-base", "baseline", "memo", "app-config-rule", 1,
                    "diagnosis", {}, 300, True)
        record_time(self.store, "demo/android", "ep-reuse", "reuse", "memo", "app-config-rule", 1,
                    "diagnosis", {}, 60, True)

        self.repo_root = Path(__file__).resolve().parents[1]
        self.swift_src = (self.repo_root / "adapters" / "macos_menubar" / "NooMeshMenuBar.swift").read_text(encoding="utf-8")
        self.cs_src = (self.repo_root / "adapters" / "windows_tray" / "NooMeshTray.cs").read_text(encoding="utf-8")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_macos_swift_decodable_structs_match_live_python_payloads(self):
        snap = menubar_snapshot(self.store)
        detail = menubar_item_detail(self.store, "memo", "app-config-rule", workspace="demo/android")
        hits = menubar_hits_detail(self.store, hours=24)
        trep = time_report(self.store)
        cat = menubar_list(self.store, "memo")

        checks: List[tuple] = [
            ("MenuBarSnapshot", snap),
            ("HostStatusSnapshot", snap["host"]),
            ("FeishuStatus", snap["host"]["feishu"]),
            ("TotalsSnapshot", snap["totals"]),
            ("WorkspaceSummaryItem", snap["workspaces"][0]),
            ("GasGaugeSnapshot", snap["gas_gauge"]),
            ("TimeGaugeSnapshot", snap["time_gauge"]),
            ("InvestigationSummary", snap["investigation_time"]),
            ("LiveSessionItem", snap["live_sessions"][0]),
            ("SessionKnowledgeItem", snap["live_sessions"][0]["knowledge_used"][0]),
            ("ActivityFeedItem", snap["recent_activity"][0]),
            ("FrequentKnowledgeItem", snap["frequent_knowledge"][0]),
            ("KnowledgeItemDetail", detail),
            ("KnowledgeReadingGuide", detail["reading"]),
            ("KnowledgeDetailSection", detail["sections"][0]),
            ("KnowledgeAnchorDetail", detail["anchors"][0]),
            ("KnowledgeUsageSummary", detail["usage"]),
            ("KnowledgeTokenSummary", detail["tokens"]),
            ("KnowledgeCatalog", cat),
            ("HitsByKind", hits["by_kind"]),
            ("HitsChannelStat", hits["channels"][0]),
            ("HitsTopItem", hits["top_items"][0]),
            ("HitsEventItem", hits["events"][0]),
            ("InvestigationReport", trep),
            ("WorkspaceRemoveResponse", menubar_remove_workspace(self.store, "missing/generic", approve=True)),
        ]
        for struct_name, payload in checks:
            required = _extract_swift_required_fields(self.swift_src, struct_name)
            self.assertTrue(required, f"Expected non-empty fields for {struct_name}")
            missing = required - set(payload.keys())
            self.assertEqual(missing, set(), f"Swift {struct_name} expects missing Python keys: {missing}")

    def test_windows_csharp_tray_json_keys_match_live_python_payloads(self):
        snap = menubar_snapshot(self.store)
        detail = menubar_item_detail(self.store, "memo", "app-config-rule", workspace="demo/android")
        hits = menubar_hits_detail(self.store, hours=24)
        trep = time_report(self.store)
        cat = menubar_list(self.store, "memo")

        cs_var_payloads: Dict[str, dict] = {
            "_snapshot": snap,
            "host": snap["host"],
            "totals": snap["totals"],
            "gas": snap["gas_gauge"],
            "timeGas": snap["time_gauge"],
            "fk": snap["frequent_knowledge"][0],
            "sess": snap["live_sessions"][0],
            "act": snap["recent_activity"][0],
            "_detailData": detail,
            "reading": detail["reading"],
            "tok": detail["tokens"],
            "usage": detail["usage"],
            "a": detail["anchors"][0],
            "_hitsReport": hits,
            "ev": hits["events"][0],
            "ti": hits["top_items"][0],
            "_timeReport": trep,
            "rec": trep["records"][0],
            "_catalogData": cat,
            "ws": snap["workspaces"][0],
        }
        for var_name, payload in cs_var_payloads.items():
            accessed = _extract_csharp_primary_keys(self.cs_src, var_name)
            self.assertTrue(accessed, f"Expected accessed keys for C# variable '{var_name}'")
            missing = accessed - set(payload.keys())
            self.assertEqual(missing, set(), f"NooMeshTray.cs '{var_name}' accesses missing Python keys: {missing}")


if __name__ == "__main__":
    unittest.main()
