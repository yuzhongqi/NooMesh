# Learning from a work episode

An episode is a private draft of one task. Two clients can contribute to the same task when they use the same workspace and stable task ID. Replaying a summary creates no extra evidence. A dismissed or published version stays closed.

## Local capture reminders

In **What We Learned**, select an authorized workspace with no Dream host. Choose **开启本地收尾提醒** to add a brief reminder to future supported Codex or Copilot prompts. The agent can then propose a local episode when a decision or a correction is worth keeping. The prompt hook preserves room for pending jobs and reader questions before filling the remaining context with recalled knowledge.

```sh
llr dream-status --workspace example/generic
llr capture-hints enable --workspace example/generic --approve
llr capture-hints disable --workspace example/generic --approve
```

The local reminder creates no separate model request and grants no background access. Your active chat still uses its configured provider. An agent may decide there is no useful episode. Changing this preference does not disable existing capture tools. Selecting a [Dream host](host-dream.md) gives its own settings precedence. A previously enabled local preference becomes active again if the selected host is later disabled.

The overview counts new or revised records separately from all pending episode drafts, teaching drafts and replies for the selected workspace. The queue can contain earlier work. The status view also distinguishes questions awaiting a response, submitted jobs and uncertain results. It reads local state without sending the draft text. Use the review cards to check the material before keeping it.

## Capture

An active agent can use `local_episode_capture` with `workspace` and `summary`. On supported completion hooks it can also supply a structured `noomesh_episode` object or a final fenced `noomesh-episode` JSON block. The hook can infer the latest recorded task in that session when the task field is missing. Use the same explicit task ID across clients for reliable deduplication.

Only use this path for consequential corrections, review findings, design choices and checks. Here is a synthetic summary for a workspace containing `class Core` in `core.py`.

```json
{
  "task": "export-format",
  "signal": "review",
  "title": "Keep format-specific state inside each exporter",
  "when": "Adding another output format",
  "decision": "Expose a common interface to callers.",
  "why": "Export options may evolve independently.",
  "trap": "A new format can force unrelated changes in the core.",
  "transfer": "Add a second exporter and check which callers change.",
  "module": "core",
  "mechanism": "reverse-dependency",
  "counterexample": "A caller may need to choose a policy explicitly.",
  "unknown": "Behavior in older clients still needs checking.",
  "path": "core.py",
  "symbols": ["class Core"]
}
```

The five required fields are `task`, `signal` (`correction`, `review`, `decision` or `check`), `title`, `when` and `decision`. Optional context includes `goal`, `task_type`, `complexity`, `model` and the reported integer counts `rework` and `corrections`. A `claim_id` must refer to a current, locally attested observation from the same task and workspace. This supports only its recorded checks. An explanation remains an inference.

A task without a structured summary can produce a local question if a named test or build tool first fails and later returns success. No raw command output is copied. A matching tool name leaves the inputs, cause and outcome unresolved. Generic terminal activity alone is insufficient.

## Compare and review

```sh
llr episode --workspace example/generic capture --spec "$HOME/episode.json"
llr episode --workspace example/generic list
llr episode --workspace example/generic patterns
llr episode --workspace example/generic show --id <episode-id>
llr episode --workspace example/generic edit --id <episode-id> --expected-version 1 --spec "$HOME/correction.json" --approve
llr episode --workspace example/generic publish --id <episode-id> --expected-version 2 --approve
```

The pattern view groups two or more independent task IDs by a shared module and mechanism. It folds case and treats hyphens and underscores alike. Review the listed conditions, differences and counterexamples. Edit the labels to split a mistaken group or combine equivalent labels. A shared symptom alone cannot establish a common cause.

Use `ignore` with the reviewed ID, version and `--approve` to dismiss a candidate. An edit file contains the changed fields only. To explicitly renew a changed source, inspect it and submit `path` and `symbols` together in an edit before publishing. Revising ordinary text leaves the previous source hash in place.

Publication requires an exact source anchor, rationale, trap, transferable action and a current version. It creates a reviewed v2 Memo and records the link in one transaction. Only that review can make a rule available for automatic recall. A complete pending candidate can supply a minimized teaching suggestion when the host is separately authorized. The raw source path, symbols, task ID and counters stay local.
