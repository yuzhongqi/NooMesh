# Keep and revisit a lesson

NooMesh keeps each reviewed explanation under its own ID. Two explanations can share a topic or a day. Reviewing an identical copy again keeps the same ID. Saving a lesson has no effect on Memo verification, code review or automated task success.

## Find an earlier decision

The learning home still covers today or seven local dates. Its `highlights` point to up to three lessons, favoring corrected material, recurring topics and transferable guidance. The weekly view includes `weekly_changes`. The `review_queue` can bring back a requested explanation even after its sources leave the home window.

Use the history to search beyond the 100 visible source records. Substitute the workspace and explanation ID reported by your own installation.

```sh
llr study history --workspace example/generic --query Preferences --limit 10
llr study history --workspace example/generic --category '架构设计' --cursor 0
llr study history --workspace example/generic --subject language --since 2026-01-01T00:00:00Z
llr study detail --workspace example/generic --id EXPLANATION_ID
```

`--query` includes the saved title, wording, source paths and symbols. The optional `--since` and `--until` filters accept timestamps with UTC offsets. Continue with `next_cursor` until it is null. Results are local snapshots. Reopen a detail before relying on its sources.

Each citation includes the original subject and version. A revision, held Memo, missing file, drifted anchor or expired evidence pauses teaching from that source. Other lessons remain available. Historical wording is still readable under `NEEDS_REVIEW`. A correction to the explanation itself is independent of a correction to a Memo.

Existing host saves remain accessible through the prior slot until the archive is used. Run `llr study migrate --workspace example/generic --approve` to preserve both old slots. The migration checks their original source fingerprints. If it cannot reconstruct the original references, it retains the wording for historical review with no live citations. Repeating migration is safe.

## Ask and practice

The read-only question brief supports `why`, `counterexample` and `quiz`. The quiz omits the reference explanation. In the desktop learning home the counterexample and transfer exercise buttons prepare prompts for you to use. They do not send a question. After you have submitted an answer and revealed the reference, the explanation button shows the stored hypothesis, principle and cited records. An active host can use `local_study_ask` with the workspace, explanation ID and intent. A developer can also ask the authorized agent from the review screen and review its draft before keeping it.

```sh
llr study ask --workspace example/generic --id EXPLANATION_ID --intent quiz
llr study record --workspace example/generic --id EXPLANATION_ID --event answer --value 'My proposed answer' --request-id exercise-1 --approve
llr study record --workspace example/generic --id EXPLANATION_ID --event reveal --value show --request-id reveal-1 --approve
llr study record --workspace example/generic --id EXPLANATION_ID --event result --value partial --request-id result-1 --approve
```

Use a distinct request ID for each action. Retrying an identical action with the same ID leaves counts unchanged. The answer is recorded before revealing the reference. Only then may the reader self-assess the answer.

| Action | Values |
| --- | --- |
| `feedback` | `helpful`, `unclear` or `needs_correction` for this explanation |
| `self_rating` | `review_later`, `understood` or `question` |
| `answer`, `follow_up`, `response` | Short private text without paths or sensitive identifiers |
| `reveal` | `show` after submitting an answer |
| `result` | `correct`, `partial` or `incorrect` after reveal |

A question is due immediately. A deferred review or a missed exercise returns after 24 hours. A delayed attempt starts at least 24 hours after saving or the last reveal. Scores are self-reports, including delayed results. They cannot establish independent mastery or task success. Forgetting the workspace deletes its explanations and local study actions.
