# Learning from a work episode

An episode is a private draft of one task. Two clients can contribute to the same task when they use the same workspace and stable task ID. Replaying a summary creates no extra evidence. A dismissed or published version stays closed.

## Check an empty task history

Registration starts local capture. It does not replay earlier chats. Dream can organize captured episodes and tool signals, but a search receipt, a Git commit or a completed turn alone cannot prove an outcome.

```sh
llr dream-status --workspace example/generic
llr task-status --workspace example/generic
```

The status report separates recorded tasks, the number of those added as notes, and unverified Git commits. The workspace filter runs before the 50-row limit. Without a workspace or task ID, the client feed excludes Git history.

If the task count is zero, check the directory the client sends with each event. Open the registered checkout or a linked Git worktree. NooMesh checks both Git pointers against the registered primary repository. Direct workspace registrations and aliases have priority. Validators and locally routed solutions still require the registered checkout. A Codex completion notification with a stable turn ID and a user prompt can fill in a missing prompt event in an unambiguous workspace. Redelivery reuses the same task. The task awaits evidence.

### Classify a chat by topic

The **Workspaces** list defines the scope. Add a folder to make it eligible. Chat matching never adds a folder, grants permissions or creates a directory alias. Automatic registration of active repositories is a separate opt-in preference (`auto_discover_workspaces` in the local automation policy). It defaults to off.

When a supported tool creates a pull request, NooMesh checks the structured success result against the Git origin of each eligible folder. The host, owner or organization, project and repository must agree. A subfolder in a monorepo needs a changed file inside that folder. An unresolved or ambiguous match creates no association. Replaying a result keeps one link per conversation and PR without generating tasks, lessons or success claims.

If the client does not deliver tool events, the active agent can pass the actual URL returned by creation to `local_chat_pull_request`. The local check verifies the repository and scope. The reporting client supplies the creation evidence. NooMesh does not query the hosting service. A URL in chat, a suggested workspace or similar words alone cannot link a PR.

`local_chat_workspaces` returns the links for the current conversation. The session card shows the active topic first. A neutral message ends topic-based recall, but the card still shows confirmed PR and work links. If there is one linked workspace, it gets the session badge. When several remain and no topic is active, the card lists the associations without choosing one for recall. The launcher directory stays unchanged. Removing a workspace clears its associations.

```sh
llr chat-pr --session "$SESSION_ID" --url "$CREATED_PR_URL" --path "$CHANGED_FILE"
llr chat-workspaces --session "$SESSION_ID"
```

For other work, the client can identify a project through an actual tool target or the user’s explicit workspace ID. A short follow-up can retain a confirmed topic without creating a new task. Catalog labels, folder names, similar project descriptions and source terms are discovery hints only. The active agent can read filtered labels through `local_chat_catalog`. The catalog excludes file content, raw paths, task history and prompts.

### Work across projects in one chat

A terminal can start in project A while a tool works in project B. NooMesh uses the tool’s declared working directory, file arguments or patch headers to identify B. A verified linked worktree can resolve to its primary checkout. Existing porting checks still apply to related modules in the same repository.

When the target resolves to one authorized project, NooMesh records a separate activity for that project and turn. A single tool call spanning several projects is skipped. Separate calls to different projects can create independent activities in the same turn. The launcher keeps its original directory. This creates no workspace alias or session-wide preference.

The activity keeps a short action title, tool type and result category. Commands, output, full paths and prompts from A stay out of B’s record. Tool success alone leaves the activity awaiting evidence. Tool attribution uses structured paths independently of chat topic matching.

Completion-only clients may supply no tool locations. In that case the agent can call `local_work_activity` or the equivalent CLI with a path it actually used. Use a stable turn ID and a short title describing this project’s work. The response includes relevant Memo cards for the target project. Repeating the same session and turn for a project reuses its record and can replace a generic tool title.

```sh
llr work-activity --path /projects/example/src/core.py --session chat-123 --turn turn-7 --title "Check source drift before publishing a lesson"
```

### Follow confirmed work through Dream

After linking a PR, ask a follow-up such as “How should PR #72 flush pending writes?” A PR number must resolve uniquely in this conversation and its origin must still match the registered checkout. A new chat cannot reuse another chat’s PR links. A distinctive theme, symbol or topic can continue recent confirmed work for 30 minutes. It cannot establish a project on its own. Changing the subject clears that continuity while preserving the original links.

Prompt hooks and supported tool hooks can return relevant Memo cards. Each card must belong to the confirmed project and pass the current source and lifecycle checks. Retrieval records do not attest successful reuse. A completion notification alone cannot inject guidance into the completed turn.

For clients without those hooks, the active agent can use `local_chat_activity` with the linked PR reference or `local_work_activity` with the actual work path. Use the original chat session, turn and returned `task_run` for `local_chat_finish`. The optional summary uses the episode fields below. The runtime derives the task ID and checks the workspace. A hook can include `noomesh_task_run` with its `noomesh_episode`. An unscoped summary is never copied across projects.

```sh
llr chat-activity --session "$SESSION_ID" --turn "$TURN_ID" --title "Review PR #72 buffer handling"
llr chat-finish --session "$SESSION_ID" --turn "$TURN_ID" --task-run "$RUN_ID" --spec "$SUMMARY_FILE"
llr task-status --task-run "$RUN_ID"
```

At completion, a named test or build that failed and later returned success within one task can produce a review question. Ordinary shell success produces no lesson. A valid summary can supply the decision and reasoning. Repeated notifications preserve a single candidate and respect reader edits and dismissals. The task status reports completion separately from the outcome. What We Learned shows the pending candidate. Dream can group comparable episodes. Only an explicitly configured host can receive a queued teaching request, and only review can publish a Memo.

For earlier work without tool events, an explicit note records its own creation time.

```sh
llr task-note --workspace example/generic --task source-check --title "Check source drift before publishing a lesson" --approve
```

### Recover local Git activity

Preview up to five sample titles and the number of eligible commits before importing. The default scan covers the latest 100 non-merge commits reachable from the registered repository’s local HEAD. The limit can range from 1 to 500. Only commits matching the configured Git author email are eligible. A registered subdirectory cannot import its parent repository.

```sh
llr git-history preview --workspace example/generic --limit 200
llr git-history import --workspace example/generic --limit 200 --approve
```

Each entry keeps the commit ID, original commit time and a short title. Detected sensitive titles are replaced by a commit reference. NooMesh stores these entries as `HISTORICAL_UNVERIFIED`. It does not fetch remotes, save diffs or message bodies, reconstruct chats, or publish lessons from commit titles. Repeated scans skip existing IDs. A rewritten commit with a new ID is a new entry.

For an authorized workspace, `enable` imports once and repeats that bounded scan during applied Dream passes, including scheduled idle runs. A changed author setting pauses imports until you review and enable again. Status checks and Dream previews never scan Git. Disabling the scan preserves existing history. Forgetting the workspace clears history and the preference.

```sh
llr git-history enable --workspace example/generic --limit 200 --approve
llr git-history disable --workspace example/generic --approve
```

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
