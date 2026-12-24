# How NooMesh and its developer learn together

A developer who missed a session should be able to read one sentence, understand a decision and challenge the reasoning. A different agent should be able to retrieve the same decision next month, check its scope and inspect its evidence. Both readers should see the same correction.

For daily and weekly teaching, topic filters, guided exercises and optional local synthesis, open [What We Learned](what-we-learned.md).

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

## Try it

Run the [synthetic example](../examples/lesson_demo.py) from the repository root. Choose a new output directory outside a Git checkout. Open the printed HTML path to compare an observation with an inference, then follow each title to its source details. The example discards its temporary store on exit.

```sh
python3 -m examples.lesson_demo --output "$HOME/noomesh-lesson-example"
```

### Read and correct a lesson

In the macOS menu bar or Windows tray, open the knowledge catalog and choose 经验. Select 近 24 小时 or 近 7 天 for the latest local publications and revisions. Open a lesson to check its evidence. The copy action prepares a review request for your agent and leaves sending it to you. The offline portal includes the weekly list and comparisons.

The CLI exposes the same reading list for a single workspace. The read-only MCP tool `local_learning_digest` accepts `workspace`, `days` and an optional `cursor`. Continue with `next_cursor` until it is null. Each page reflects the current store. The time window rolls from the time of the request.

```sh
llr learning-digest --workspace example/generic --days 7
llr menubar-item --kind memo --workspace example/generic --subject language
```

For a real workspace, substitute your IDs and current version. Review the wording and evidence before approving the change. The following example also upgrades a v1 record by supplying the three required lesson fields. Later corrections may update individual fields. Changing an anchor requires a full reviewed proposal.

```sh
llr memo-revise language --workspace example/generic --expected-version 1 \
  --title "Refresh the selected language when accounts change" \
  --why "The startup path reads the language once. Check whether switching reloads it." \
  --basis inferred \
  --transfer "Switch between accounts with different language settings in one session." \
  --approve
```

### Author a new lesson

Use the [v2 schema](../schemas/memo.v2.schema.json) and publish the reviewed JSON through `llr memo-propose`. The developer or host agent supplies the title and prose. Keep the title in the reader's language and explain what a future reader should remember. The runtime rejects some common task labels, links and machine output. Human review remains essential.

| Memo field | What to write |
| --- | --- |
| `title` | One sentence with a consequence or a useful action, 6–120 characters |
| `when`, `rule`, `trap` | Scope, recommended action and the pitfall |
| `lesson.why` | Explain the decision or likely cause in up to 600 characters |
| `lesson.basis` | Use `observed` for direct observations and `inferred` for hypotheses |
| `lesson.transfer` | A concrete step the reader could try in another task, up to 600 characters |
| `verification` | The actual check, what it established and its workspace-relative source anchors |

The reading lists include two distinct kinds of knowledge. A Memo shows the author's explanation and verification summary. A local observation shows the original task title and how many checks passed in the recorded environment. Open the observation to inspect its evidence or copy a request for the agent to draft a lesson. Only locally attested, published runtime observations qualify. Unverified tool output is excluded. Observations never become rules on their own and have a separate count.

Existing v1 Memos keep their original fields. Their digest uses the rule and marks the basis as unspecified. Bundle transfers preserve the lesson, including its wording. Check it for private details before exporting. Imports, repeated reads and Dream refreshes do not count as new local lessons. Publication, source maintenance and import have separate event types and are excluded from task success rates. Historical Memo receipts are classified at read time.

### Compare experiences and explain a check

Dream groups distinct active Memos by shared tags and offers up to eight groups for comparison. If a group spans different sets of source paths and every entry has the same takeaway, it can suggest that wording as a candidate. Review the individual examples before generalizing. This deterministic pass neither invents a cause nor publishes a rule.

Optionally add `"memo_id": "language"` to a workspace rule in a [rulepack](../schemas/rulepack.v1.schema.json). A matching diff violation can point to the current lesson from the owning workspace. Check its `source_status` separately from the diff verdict. Missing or stale knowledge leaves the finding intact. This link does not run checks on its own, change CI, or grant permission to execute a validator.

## Complete the learning loop

### P0 · Rate, correct and teach a lesson

Open an active Memo in the macOS menu bar or Windows tray to rate the version you actually read. Each version keeps one local reaction. Repeated clicks have no effect. A later choice replaces that reaction. Feedback stays on the machine and cannot renew source evidence or count as successful execution.

| Rating | Effect |
| --- | --- |
| 有帮助 / `helpful` | Record that this explanation helped. |
| 不适用 / `not_applicable` | Record a mismatch without disabling a rule that may fit another situation. |
| 需修正 / `needs_correction` | Pause automated use, homepage recommendation, Dream refresh and bundle export for this version. The original remains readable. |

The same actions are available through the CLI. A version conflict means the lesson changed while open. Read the new version before rating it. To remove a correction hold, choose a different rating or publish a corrected version with `memo-revise`. Revision details identify changed fields and up to three related Memos that still match the same file, source digest and symbol in this workspace.

```sh
llr memo-feedback language --workspace example/generic --expected-version 2 --rating needs_correction --approve
```

### P1 · Draft from real work

A host agent can request a draft with the read-only `local_learning_draft` MCP tool and the `workspace` and `claim` from a reading list. The CLI also accepts a locally summarized review. Both return a preview. The optional `--output` creates a new private file outside Git containing just the Memo for editing. No automatic publication or network call occurs.

```sh
llr lesson-draft --workspace example/generic --claim <claim-id> --output "$HOME/observation-draft.json"
llr lesson-draft --workspace example/generic --review review.json --output "$HOME/review-draft.json"
```

A checked observation supplies the recorded fact and available source anchors. The runtime checks the local producer, evidence, scope and current file digests. Use the `missing` list to complete the rationale, scope and practical advice with the developer. Do not assign a cause to a passing check alone.

For `--review`, supply a workspace-relative JSON path. The following synthetic example assumes that `settings.py` declares `class Settings`. Keep summaries private and exclude raw conversations, links and account data. The optional `review_id` is a short local reference. The default basis is `inferred`.

```json
{
  "workspace": "example/generic",
  "review_id": "PR-42",
  "id": "account-preferences",
  "title": "Reload preferences when switching accounts",
  "when": "The active user changes in a running app.",
  "decision": "Reload preferences for the selected account.",
  "why": "A shared settings object can outlive a session.",
  "trap": "A cold launch test misses account changes.",
  "transfer": "Switch between accounts with different preferences and compare the result.",
  "path": "settings.py",
  "symbols": ["class Settings"],
  "tags": ["preferences"]
}
```

Read the draft before using `llr memo-propose "$HOME/review-draft.json" --expected-version 0 --approve`. This is a separate, explicit write. An outdated source requires another review.

### P2 · Measure what happened

In a workspace digest, `review.feedback` counts the latest rating for each version in the selected period. `review.solution_runs` separates verified local reuses, failed executions, incomplete evidence and verification trials. Reading a lesson does not imply adoption. The execution count requires matching local receipts, parameters, a versioned contract and evidence. It makes no claim that a particular Memo caused the outcome.

Dream and `review.recovery_candidates` surface at most three repeated signals when the same tool reports failure and then success in at least two distinct tasks. The bounded scan covers up to 4,096 recent trace entries. It reports neither raw tool output nor task success. The seven-day portal presents these signals as questions for the reader to investigate.
