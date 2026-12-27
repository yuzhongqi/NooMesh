import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.context import packet
from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.learning import authorize, search
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.ranking import compute_cooccurrence, cooccurrence_score, term_doc_stats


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


if __name__ == "__main__":
    unittest.main()
