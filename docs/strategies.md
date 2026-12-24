# Trial and measure local changes in behavior

A development strategy is a set of stages at which to consider one published Memo version. Recommendations draw on that Memo. Strategies never change a file, run an external validator, grant permission, or alter a rulepack verdict. A new workspace starts with no strategy. The existing Memo retrieval path is independent of these trials.

## Run a trial

Select an approved Memo with current source anchors. Replace the example workspace, ID and version with yours. The initial revision is zero. Each change checks the last configuration revision and appends a new one.

```sh
llr strategy configure --workspace demo/android --memo feature-owner --version 1 --mode shadow --expected-revision 0 --approve
llr strategy consider --workspace demo/android --task task-a --stage plan --prompt "Extend shared feature settings"
llr strategy report --workspace demo/android
llr strategy configure --workspace demo/android --memo feature-owner --version 1 --mode suggest --expected-revision 1 --approve
llr strategy consider --workspace demo/android --task task-b --stage plan --prompt "Extend shared feature settings"
```

Shadow mode records a match without showing a strategy tip. Suggestion mode returns a tip, its rationale and a receipt ID when applicable. Specify `--stage` one or more times to limit advice to `plan`, `edit` or `review`. Prompt submission considers the planning stage. A tool touching an exact anchor can trigger an editing hint. An observed Git or review operation can trigger the review stage. For an earlier check, request `strategy consider` before running the operation. No more than one strategy suggestion per stage and task is recorded. A generic prompt or an unrelated edit can return no suggestion.

Record the reader's actual decision using the receipt ID. An adoption is an explicit report, separate from any independently verified checks.

```sh
llr strategy respond --workspace demo/android --suggestion <receipt> --response adopted --approve
llr strategy configure --workspace demo/android --memo feature-owner --version 1 --mode paused --expected-revision 2 --approve
llr strategy configure --workspace demo/android --memo feature-owner --version 1 --mode rollback --restore 1 --expected-revision 3 --approve
```

Other responses are `dismissed` and `not_applicable`. Three consecutive explicit mismatches on one revision mute that revision. A reader can re-enable it with a new approved configuration. Withdrawing a Memo, requesting correction, source drift, or changing the Memo version pauses that strategy. The old configuration cannot authorize a new Memo version.

## Verify a repair

The first measurable outcome is a workspace's linked `forbidden_pattern_in_layer` rule. It has a deterministic applicability check over actual added lines. No outcome is inferred from other rules, a successful shell invocation or a general lack of violations. The following command inspects tracked changes relative to the current commit. It uses the registered Git checkout and records fingerprints and labels locally.

```sh
llr strategy measure --workspace demo/android --task task-b --memo feature-owner --version 1 --rule reverse --task-type feature --complexity small --model model-a --approve
```

Run once on the initial change, then again after fixing the same task. Keep the same base, set of relevant files, rule, version, model, task type and complexity. Different scopes require separate tasks. Empty changes or changes with no applicable additions cannot count as a pass. A repeated measurement of the same change is deduplicated. Standalone inputs and ordinary diff audits do not add these measurements.

Run `llr growth-report --workspace demo/android --days 7` for the weekly reader, adoption, repair and coverage counts, including work reported by model, task type and complexity. Reported corrections are separate from measured checks.

Compare `checked_tasks`, `first_pass`, `found_violation`, `resolved` and `final_fail` within a comparable cohort. A task can pass initially, fail on a later change, and require a repair. The counts can overlap. Keep track of coverage and unmeasured tasks. First-pass success does not tell us how many errors a suggestion prevented. The report makes no claim that a model, a user, or a particular lesson caused the result.
