# How NooMesh and its developer learn together

A developer who missed a session should be able to read one sentence, understand a decision and challenge the reasoning. A different agent should be able to retrieve the same decision next month, check its scope and inspect its evidence. Both readers should see the same correction.

## Design and implementation plan

Work in priority order. Test each stage in an isolated local workspace.

| Priority | Deliverable | Acceptance check |
| --- | --- | --- |
| P0 | A readable title, reasoning, evidence boundary and reusable takeaway on one versioned Memo. | A reader learns from the title alone. An inference remains visibly qualified in search, the HUD and the portal. Older records still open. |
| P0 | A local way to revise an explanation or rule. | A stale editor cannot overwrite a newer version or silently renew an outdated anchor. The previous version remains available. |
| P1 | Daily and weekly reading lists, related experiences and Dream reflection. | A correction appears once, an anchor refresh never looks like a new lesson, and relationships stay within the workspace. |
| P2 | Link an optional workspace check to its lesson. Separate maintenance from outcomes. | A source check cannot count as successful application. A failed diff check points back to the lesson and keeps its original verdict. |

## Architecture

1. **Observe.** Local tools collect bounded observations. A host agent or developer distills the relevant decision. Keep raw logs, private identifiers and transcripts out of the lesson.
2. **Explain.** Pair a circumstance with what a reader can learn from it. For example, “Changing accounts can leave cached settings stale. Refresh settings on each switch.” Include what happened, why, what transfers, the limits and the source of the conclusion. Label inferences explicitly.
3. **Publish.** The Memo owns the rule, explanation, anchors and revision. Existing approval, privacy, source checks and optimistic version checks apply to the entire record. A source match only confirms the anchor.
4. **Read.** The menu bar, tray, Markdown and offline portal present the lesson. Search returns compact guidance with its basis. Full details stay behind the existing pinned context read. Corrections follow the publication path. Older pinned versions lose eligibility for reuse.
5. **Reflect.** Derive reading lists from local publications and amendments. Group comparable experiences within a workspace. Dream can surface connections and gaps for review. Similarity and retrieval counts provide no independent proof. Reflection needs no model, external message or validator run.
6. **Apply.** A workspace adapter can link a rule to its explanation. Only the adapter interprets a diff. A Memo stays useful in workspaces with no Git, CI or code review. Actual task success requires separate evidence.

## Boundaries and rollout

Keep the existing store and version history. Use an explicit schema for richer records so older Memos remain valid and older clients can reject unsupported records cleanly. Upgrade readers before sharing new records in bundles. Keep drafts out of automatic context. No checkout registration, background schedule or model permission changes are required.

Test two workspaces sharing an identifier, an unrelated edit, a removed symbol, conflicting edits and a correction after publication. Exercise CLI dispatch, HTML escaping, HUD reading and copy, search, pinned detail, bundle round trips and a failing adapter check. Run the repository suite and examples before publishing.
