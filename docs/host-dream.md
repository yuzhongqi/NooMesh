# Dream with the host agent

Use the same private queue with either Codex or GitHub Copilot. Each workspace has one explicitly chosen host. Dispatch starts disabled. The active session and unattended execution are separate capabilities. Both return review drafts. NooMesh does not grant a host permission to publish a rule or run a validator.

## When Dream runs

The moon in the desktop app shows whether **idle consolidation** is on. Host selection and permission to run a background CLI are separate workspace settings. Check all three with `llr dream-status --workspace example/generic`.

```mermaid
flowchart TD
    inspect["dream-pass without --apply<br/>or local_learning_dream"] --> report["Preview findings only"]
    manual["dream-pass --apply --approve<br/>or the desktop action"] --> maintain["Run approved collectors (incl. pr-collector & self-PR sweep),<br/>refresh repo graph & DPO lifecycle, scan rulepack candidates,<br/>re-anchor symbols, repair links and sync time records"]
    idle["Local service idle for 10 minutes<br/>by default"] --> ready{"Auto-Dream enabled and<br/>workspace eligible?"}
    ready -->|No| skip["Skip this workspace"]
    ready -->|Yes| maintain
    report --> findings["Report drift, broken links<br/>and patterns to compare"]
    maintain --> findings
    maintain -->|Idle pass only| route{"Selected teaching provider?"}
    route -->|Codex or Copilot| queue["Queue eligible episodes<br/>for the selected host"]
    route -->|Local model only| local["Try local synthesis at most<br/>once per local day"]
    route -->|None| offline["Keep local reading<br/>and practice available"]
```

- **Preview and manual apply.** Run `llr dream-pass --workspace example/generic` for a preview. The MCP report is read-only. Use `llr dream-pass --workspace example/generic --apply --approve` to apply local maintenance: running approved workspace collectors (including any opted-in `pr-collector` & self-PR rework sweep), incrementally refreshing materialized repo graphs (`sync_repo`) and module priors, reconciling DPO liveness (`stale`/`superseded`/`evicted`), scanning for zero-FP rulepack promotion candidates, re-anchoring eligible symbols, repairing topic links, and syncing time records. Neither manual path starts teaching. Verify behavioral changes separately.
- **Idle pass.** The workspace must be authorized, available and free of running missions and Solution runs. The default **12-hour cooldown** is a minimum interval between automatic passes for that workspace. It does not schedule two runs per day.
- **Patterns.** Dream compares [episodes](episodes.md#compare-and-review) from distinct tasks by module and mechanism, groups related Memos and flags repeated tool failures followed by success. A matching tool name alone cannot establish a common cause or a fix.
- **Teaching.** A selected host takes priority over an [optional local model](what-we-learned.md#optional-local-model-for-dream). If the host is unavailable, NooMesh keeps the work local and does not switch providers. A separately scheduled [wake](#a-scheduled-wake-outside-the-ide) can process a background job without waiting for an idle pass.

## Active session

Use a registered, authorized workspace. Replace `example/generic` with its ID. Start with the [episode capture guide](episodes.md). A source needs a current anchor, a rationale, a pitfall and a practical next step. Incomplete or unverified tool traces alone cannot populate a teaching brief.

```sh
llr dream-job --workspace example/generic preview
llr dream-host --workspace example/generic --host codex --approve
llr dream-job --workspace example/generic enqueue
llr dream-job --workspace example/generic status
```

Before enabling a workspace, review the short text that its provider may receive. The preview describes the current eligible records. New work may change the next brief. Paths, episode IDs, hashes, raw tool outputs and source code are excluded from the provider payload. Summaries can still contain private information. Use only a provider permitted to receive the workspace's material. NooMesh keeps the reference mapping local.

An active agent can call `local_dream_claim` with `workspace` and `host`, then `local_dream_submit` with these fields plus `job_id`, `lease` and `report`. Only connect trusted local clients. The host name selects a route and does not authenticate the client. The lease is a short-lived, one-use capability for this job. Keep it out of logs and the generated explanation. The host should follow the returned format, cite **one-based** source numbers, and explicitly qualify proposed causes. Claims do not switch the current chat to a different account or model.

For manual testing the CLI exposes the same two operations. Keep command history private if using lease arguments. The returned report for two hypothetical English sources might look like this.

```json
{
  "headline": "Choosing which component owns a setting",
  "insights": [{
    "title": "Separate feature choices from shared behavior",
    "why": "The shared layer may change too often when it stores optional settings.",
    "principle": "Keep implementation choices local unless the caller decides the policy.",
    "try_next": "Add another option and list which callers must change.",
    "question": "Which decisions must the caller control?",
    "sources": [1, 2]
  }]
}
```

```sh
llr dream-job --workspace example/generic claim --host codex
llr dream-job --workspace example/generic submit --host codex --job <job-id> --lease <lease> --report <private-report-file>
llr dream-job --workspace example/generic show --job <job-id>
```

Inspect the draft against each referenced episode. Approve the corresponding source Memos only after checking the evidence. A correction to the source invalidates the earlier explanation. Submit a fresh task if the underlying source changed.

```sh
llr dream-job --workspace example/generic review --job <job-id> --approve
llr dream-job --workspace example/generic cancel --job <job-id> --approve
```

Choose review or cancellation for a given draft. Reviewing stores teaching with the source versions. Cancellation discards the proposed text.

## Optional background execution

Background mode is opt-in for a single workspace, provider and dedicated CLI profile. Use a trusted native executable on PATH. Prepare a separate state directory outside every Git checkout. Use the provider's own login flow for that directory (`CODEX_HOME` for Codex, `COPILOT_HOME` for Copilot). Use ChatGPT sign-in with Codex and the managed Copilot account for Copilot. Verify the account, organization policies, model availability and usage costs in that client before enabling automation. Do not copy credentials. The shared default CLI profile, project folders, profile tool settings and extensions are refused. On Windows select a native executable, not a command wrapper.

```sh
llr dream-host --workspace example/generic --host codex --background --profile <dedicated-absolute-cli-state-directory> --model <permitted-model> --approve
llr dream-job --workspace example/generic wake --approve
```

Substitute `copilot` and its own dedicated profile for Copilot. Omit `--model` to allow the selected CLI's default. The command pins the selected executable and login marker metadata. It never reads the login file's contents. If the binary, sign-in state or profile changes, confirm the intended identity and reconfigure. Metadata checks cannot establish account ownership or guarantee subscription billing. The selected CLI is responsible for authentication, model availability, retention and usage accounting. An approved run can consume quota. NooMesh does not supply an API key, redirect to a different provider or automatically install a model.

Use `wake` for a single user-scheduled invocation while the IDE is closed. It queues current work and runs at most one job. `run` consumes an already queued job. Installing a periodic OS task is separate. A run uses a clean temporary directory and restricted environment, excluding inherited API and provider overrides. Codex uses ephemeral read-only execution, disables web search, shell tools, hooks, plugins, apps and subagents, and requires a ChatGPT login preflight. Copilot is limited to the disabled question tool, denies shell, writes, file reads, URLs and memory, and disables built-in MCP servers, custom instructions and automatic updates. The CLI receives the teaching brief through stdin. Never grant blanket tool approval to make a failing adapter run.

### A scheduled wake outside the IDE

These examples are optional and run under your own login. Replace the executable, home directory and workspace placeholders with values for the account that approved the profile. Start with a one-shot wake from a terminal and use `status` to check its outcome. The scheduler needs no project checkout or tokens in its arguments. It reuses the executable pinned at configuration, even when the scheduler has a smaller PATH. One wake runs at most one pending job. Choose an interval consistent with the quota for this account.

**macOS** · Put the following example in a per-user LaunchAgent such as `$HOME/Library/LaunchAgents/local.noomesh.dream.plist`. Use absolute paths because `launchd` does not expand shell variables in arguments. This example requests one wake daily at 19:00 local time. Run `plutil -lint` on the file and load it with `launchctl bootstrap` into the user's GUI domain. Unload it with `launchctl bootout` when no longer needed.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>Label</key><string>local.noomesh.dream</string>
  <key>ProgramArguments</key>
  <array>
    <string>/absolute/path/to/llr</string>
    <string>--home</string><string>/absolute/path/to/private-runtime</string>
    <string>dream-job</string><string>wake</string>
    <string>--workspace</string><string>example/generic</string>
    <string>--approve</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>19</integer><key>Minute</key><integer>0</integer></dict>
</dict>
</plist>
```

**Windows** · In Task Scheduler create a task for the same user with “Run only when user is logged on”. Choose a daily trigger and “Start a program”. Set the program to the absolute path of `llr.exe`. Use these arguments, changing the path and workspace.

```text
--home "C:\path\to\private-runtime" dream-job wake --workspace example/generic --approve
```

Select “Run task as soon as possible after a scheduled start is missed” for sleep recovery and “Do not start a new instance” for overlap. Run the task on demand once with the IDE closed. Review the queue with `llr dream-job --workspace example/generic status`. Disable the task to stop scheduled wakes. NooMesh does not install either scheduler as part of enabling a host.

## How a job reaches review

Capture, editing or an explicit enqueue can prepare a job before the next idle pass. New briefs include up to eight eligible pending episodes from one workspace. NooMesh checks the source, screens the text and keeps the mapping from numbered excerpts to local records on this machine.

```mermaid
flowchart TD
    queued["QUEUED<br/>Pinned episode versions"] -->|Active host claims| lease["LEASED<br/>Five-minute claim"]
    queued -->|Approved background run| send["SENDING<br/>One CLI invocation"]
    lease -->|Lease expires| queued
    send -->|Outcome unclear| uncertain["UNCERTAIN<br/>Check usage before retrying"]
    uncertain -->|Explicit retry| queued
    uncertain -->|Cancel| cancelled["CANCELLED"]
    lease -->|Submit| check{"Sources still current?"}
    send -->|Submit| check
    check -->|No| stale["STALE<br/>Recheck the changed sources"]
    check -->|Yes, valid report| draft["DRAFT<br/>Review the proposed explanation"]
    draft -->|Discard| cancelled
    draft -->|Approve with published sources| saved["REVIEWED<br/>Save to study history"]
```

The reader can publish an unchanged episode while a job is in flight. To save the resulting explanation, every cited episode must have been published at the cited revision and its Memo must still be current. Editing a cited source calls for a fresh draft. Saving the explanation does not publish a rule or verify a task outcome.

Use [study history](study.md) for follow-up questions and delayed practice. [Strategy trials](strategies.md) require separate approval before a Memo can drive a new reminder policy.

## Recovery and limits

| State | Behavior |
| --- | --- |
| `DISABLED` | No automated handoff. |
| `NO_SOURCES` | Complete or verify a pending episode locally first. |
| `QUEUED` | A host can claim the brief. Repeated inputs are deduplicated. |
| `LEASED` | An active host has five minutes to return a draft. An expired lease can be reassigned. |
| `PENDING` | Check the configured profile and CLI compatibility. No teaching brief was dispatched. |
| `SENDING` | The background CLI owns the job. The wall-clock limit for generation is 90 seconds. |
| `UNCERTAIN` | A response was missing, invalid or interrupted. Check provider usage before explicitly retrying or cancelling. |
| `STALE` | The source revision changed. Generate an updated brief. |
| `DRAFT` | Awaiting human review. Other drafts remain available by job ID. |
| `REVIEWED` | The reader accepted the explanation and its source versions are recorded in study history. |
| `CANCELLED` | The job cannot run again without an explicit retry under the same grant and with unchanged sources. |
| `REVIEW_REQUIRED` | Review or cancel accumulated drafts. The local queue retains up to 24 records. |

```sh
llr dream-job --workspace example/generic retry --job <job-id> --approve
llr dream-host --workspace example/generic --disable --approve
```

A confirmed retry can consume additional quota. A cancelled job stays cancelled for repeated input unless you explicitly retry under the same consent with unchanged sources. Disabling a host cancels pending grants and rejects in-flight results. Data already transmitted cannot be recalled. Forgetting the workspace removes its local queue and authorization. Development tests use isolated fixtures and never verify real account eligibility or cloud billing.

## Ask a follow-up from the active session

A reader may select a saved, current explanation and type a question of up to 600 characters. The request goes into a private queue for the selected active host. Background wakes never consume questions. One request at a time is allowed for each lesson. A repeated request returns the existing receipt. Up to 24 questions or replies can await a decision in one workspace.

1. The selected client reads `local_study_pending` with the workspace and host. It receives an opaque request ID, the question, and the lesson's title, hypothesis and principle. Source locations, account identifiers, other study history and the raw transcript stay local. The question itself may be sent to the selected provider, so omit private details.
2. The agent answers in the reader's language with the possible mechanism and an exception. It calls `local_study_reply` with the workspace, host, request ID and a single line of plain text up to 800 characters. The response is a draft, separate from verified facts and assessment results.
3. The reader can keep both entries together or dismiss the exchange. A correction hold blocks delivery and acceptance. Revoking or changing host consent clears outstanding questions and drafts. Forgetting the workspace also removes its reviewed study history.
