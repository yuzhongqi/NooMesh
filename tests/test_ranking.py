import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.activity import activity_cooccurrences, record_artifacts
from local_learning_runtime.context import packet
from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.learning import authorize, forget_workspace, search
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.ranking import (compute_cooccurrence, cooccurrence_score, extract_intent_facets,
                                            merge_cooccurrence, select_balanced_by_bucket, term_doc_stats)


class RankingAndCooccurrenceTests(unittest.TestCase):
    def test_idf_and_cooccurrence_suppress_broad_umbrella_term_noise(self):
        # 18 documents mention generic "policy"; only 1 mentions both "policy" and "reimbursement".
        corpus = [{"policy", f"topic_{i}"} for i in range(18)]
        corpus.append({"policy", "reimbursement", "hotel"})
        corpus.append({"policy", "travel", "flight"})
        query = {"policy", "reimbursement", "hotel"}
        idf, ratios = term_doc_stats(query, corpus)
        self.assertGreater(idf["reimbursement"], idf["policy"])
        self.assertGreater(ratios["policy"], 0.8)

        broad_only = cooccurrence_score(query, {"policy", "topic_1"}, idf, df_ratios=ratios)
        multi_specific = cooccurrence_score(query, {"policy", "reimbursement", "hotel"}, idf, df_ratios=ratios)
        self.assertGreater(multi_specific, broad_only * 8)

    def test_compute_cooccurrence_is_domain_agnostic_and_skips_bulk_batches(self):
        groups = [
            ["prd.md", "metrics.csv", "faq.md"],
            ["prd.md", "metrics.csv"],
            ["prd.md", "metrics.csv", "deck.pptx"],
            # Bulk migration touching 50 artifacts must be ignored.
            [f"bulk_{i}.md" for i in range(50)],
            # Single-item edit cannot produce pairs.
            ["solo.md"],
        ]
        graph = compute_cooccurrence(groups, min_count=2, min_confidence=0.5, max_group_size=35)
        self.assertEqual([e["target"] for e in graph["prd.md"]], ["metrics.csv"])
        self.assertEqual(graph["prd.md"][0]["count"], 3)
        self.assertEqual(graph["prd.md"][0]["confidence"], 1.0)
        self.assertNotIn("bulk_0.md", graph)
        self.assertNotIn("solo.md", graph)

    def test_core_search_and_context_rank_specific_cooccurring_memos_above_broad_term_noise_in_non_code_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            docs = base / "finance_notes"
            docs.mkdir()
            for i in range(8):
                (docs / f"policy_{i}.md").write_text(f"# Corporate Policy {i}\nGeneral rules.\n", encoding="utf-8")
            (docs / "travel_reimbursement.md").write_text(
                "# Travel Reimbursement\nHotel receipt and mileage rules.\n", encoding="utf-8"
            )
            store = Store(base / "state")
            try:
                ws = "finance_notes/generic"
                reg = store.register(ws, docs, "generic")
                self.assertEqual(reg["learning_capabilities"], [])  # Non-code workspace!
                authorize(store, [ws], True)

                for i in range(8):
                    p = docs / f"policy_{i}.md"
                    propose_memo(store, {
                        "schema": "llr.memo.v2", "id": f"memo-policy-{i}", "workspace": ws,
                        "kind": "rule", "title": f"Corporate policy section {i}",
                        "when": "Reviewing general corporate policy handbook",
                        "rule": f"Follow corporate policy handbook section {i}",
                        "trap": "Ignoring corporate policy handbook updates",
                        "lesson": {"basis": "observed", "why": "Standard handbook clause",
                                   "transfer": "Review section before sign-off"},
                        "verification": {"method": "source_symbol_contract", "summary": "Handbook checked",
                                         "anchors": [{"path": p.name, "sha256": file_digest(p),
                                                      "symbols": [f"Corporate Policy {i}"]}]},
                    }, 0, True)

                target_file = docs / "travel_reimbursement.md"
                propose_memo(store, {
                    "schema": "llr.memo.v2", "id": "memo-travel-reimburse", "workspace": ws,
                    "kind": "rule", "title": "Travel hotel reimbursement policy",
                    "when": "Submitting hotel reimbursement receipts under corporate policy",
                    "rule": "Attach itemized hotel receipt for travel reimbursement approval",
                    "trap": "Missing itemized hotel receipt rejects reimbursement",
                    "lesson": {"basis": "observed", "why": "Finance rejects lump-sum hotel charges",
                               "transfer": "Always attach itemized hotel folio"},
                    "verification": {"method": "source_symbol_contract", "summary": "Finance SOP checked",
                                     "anchors": [{"path": target_file.name, "sha256": file_digest(target_file),
                                                  "symbols": ["Travel Reimbursement"]}]},
                }, 0, True)

                query = "corporate policy handbook hotel reimbursement receipt"
                sr = search(store, docs, query, "s-noncode")
                self.assertEqual(sr["status"], "FOUND")
                self.assertEqual(sr["matches"][0]["id"], "memo-travel-reimburse")

                l2 = packet(store, docs, query, "s-noncode-l2", level=2)
                self.assertEqual(l2["items"][0]["id"], f"memo:{ws}:memo-travel-reimburse")
            finally:
                store.close()

    def test_select_balanced_by_bucket_prevents_single_directory_monopoly(self):
        # 50 high-scoring noise items in bucket "big", followed by items in "small_a" and "small_b".
        items = [("big", i) for i in range(50)] + [("small_a", i) for i in range(6)] + [("small_b", i) for i in range(6)]
        selected = select_balanced_by_bucket(items, lambda x: x[0], limit=30, soft_cap_ratio=0.2, min_bucket_cap=10)
        self.assertEqual(len(selected), 30)
        buckets = [b for b, _ in selected]
        self.assertEqual(buckets.count("small_a"), 6)
        self.assertEqual(buckets.count("small_b"), 6)
        self.assertEqual(buckets.count("big"), 18)

    def test_merge_cooccurrence_fuses_sources_and_ranks_dual_confirmed_pairs_first(self):
        git_g = {"a.py": [{"path": "b.py", "count": 2, "confidence": 0.5},
                          {"path": "c.py", "count": 3, "confidence": 0.75}]}
        act_g = {"a.py": [{"path": "b.py", "count": 2, "confidence": 0.67},
                          {"path": "d.md", "count": 2, "confidence": 0.8}]}
        merged = merge_cooccurrence(("git", git_g), ("activity", act_g))
        self.assertEqual(merged["a.py"][0]["path"], "b.py")
        self.assertEqual(merged["a.py"][0]["source"], "git+activity")
        self.assertEqual(merged["a.py"][0]["count"], 4)
        self.assertIn("d.md", [e["path"] for e in merged["a.py"]])

    def test_core_activity_artifacts_builds_cooccurrence_in_non_code_workspace_and_filters_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            docs = base / "product_docs"
            docs.mkdir()
            (docs / "prd.md").write_text("# PRD\n", encoding="utf-8")
            (docs / "metrics.md").write_text("# Metrics\n", encoding="utf-8")
            (docs / "secret.env").write_text("TOKEN=abc\n", encoding="utf-8")
            store = Store(base / "state")
            try:
                ws = "product_docs/generic"
                reg = store.register(ws, docs, "generic")
                self.assertEqual(reg["learning_capabilities"], [])  # Non-code workspace!
                authorize(store, [ws], True)

                for sess in ("sess-1", "sess-2", "sess-3"):
                    added = record_artifacts(store, ws, sess, [docs / "prd.md", docs / "metrics.md", docs / "secret.env"])
                    self.assertEqual(added, 2)  # secret.env excluded

                graph = activity_cooccurrences(store, ws)
                self.assertEqual([e["path"] for e in graph["prd.md"]], ["metrics.md"])
                self.assertEqual(graph["prd.md"][0]["source"], "activity")
                self.assertNotIn("secret.env", graph)

                forget_workspace(store, ws, True)
                self.assertEqual(activity_cooccurrences(store, ws), {})
            finally:
                store.close()

    def test_bilingual_intent_facets_bridge_english_query_to_chinese_memo_in_non_code_workspace(self):
        facets_en = extract_intent_facets("Keep readable contrast without alpha fade for accessibility focus")
        facets_zh = extract_intent_facets("无障碍与对比度规范：保底热区与焦点播报")
        self.assertIn("a11y_and_ux_contrast", facets_en)
        self.assertIn("a11y_and_ux_contrast", facets_zh)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            docs = base / "design_guidelines"
            docs.mkdir()
            guide = docs / "guidelines.md"
            guide.write_text("# Design Checklist\nContrast and telemetry rules.\n", encoding="utf-8")
            store = Store(base / "state")
            try:
                ws = "design_guidelines/generic"
                self.assertEqual(store.register(ws, docs, "generic")["learning_capabilities"], [])
                authorize(store, [ws], True)
                propose_memo(store, {
                    "schema": "llr.memo.v2", "id": "memo-zh-a11y-privacy", "workspace": ws,
                    "kind": "rule", "title": "无障碍对比度与隐私脱敏红线：保底大字号热区且禁打日志原文",
                    "when": "评审页面对比度或埋点日志时",
                    "rule": "保底对比度并做好隐私脱敏",
                    "trap": "透明叠加会破坏对比度，原文日志会泄露隐私",
                    "lesson": {"basis": "observed", "why": "两次设计评审均指出该问题", "transfer": "上线前逐项核对"},
                    "verification": {"method": "source_symbol_contract", "summary": "Checked",
                                     "anchors": [{"path": "guidelines.md", "sha256": file_digest(guide),
                                                  "symbols": ["Design Checklist"]}]},
                }, 0, True)
                # Pure English query with zero Chinese characters recalls the Chinese Verified Memo via dual facets!
                sr = search(store, docs, "accessibility contrast alpha fade privacy redact logging", "s-bilingual")
                self.assertEqual(sr["status"], "FOUND")
                self.assertEqual(sr["matches"][0]["id"], "memo-zh-a11y-privacy")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
