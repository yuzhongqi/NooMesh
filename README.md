# NooMesh

**NooMesh is a local-first AI companion that learns from your work, grows with you, and shares what it learns, so you both get better over time.**

A long debugging session can leave behind a short, useful lesson. When you return to the project, you can read why the decision was made, see what supported it and correct it. Your next agent can use the same experience, even if you switch tools. Your knowledge stays in a private local workspace until you choose to share it.

[Read the shared learning design and implementation plan](docs/shared-learning.md)

NooMesh runs on macOS, Windows 10/11 and Linux with no third-party runtime dependencies. A single versioned record serves two readers.

- **Developers** can browse a day or week of lessons, see how someone reached a conclusion, compare related experiences and correct a record from the CLI. The macOS menu bar and Windows tray accept local feedback. Mark a lesson for correction to pause its automatic reuse. [See how to rate a lesson and draft one from work](docs/shared-learning.md#complete-the-learning-loop).
- **Agents** can look up a rule, its scope and its source. An explanation carries the author's assessment of whether it was observed or inferred. Only a separate check can establish a task outcome.

## From a work session to better decisions

NooMesh can stage a short account of a design decision or a correction. Compare two related cases, ask your chosen host agent for a teaching draft and review its sources before keeping the lesson. A reader can reopen the original evidence, ask a question and attempt an exercise before revealing the reference. Try a later reminder in shadow mode before showing it during development.

| Capability | Start here |
| --- | --- |
| L3 · Capture a decision, find repeated mechanisms and review exceptions | [Local episode drafts](docs/episodes.md) |
| L4 · Hand a bounded brief to Codex or Copilot and recover interrupted work | [Host Dream](docs/host-dream.md) |
| L5 · Keep explanations, practice and review what changed | [Study history](docs/study.md) |
| L6 · Compare a reminder with actual checks, adjust it or roll back | [Local strategy trials](docs/strategies.md) |
| Repo Post-Training · Multi-language code graph, In-Context DPO, unattended PR collection & self-PR rework loop | [Repo post-training & autonomous learning](docs/repo-post-training.md) |

A workspace starts with host dispatch and coaching disabled. For a first session, [turn on local capture reminders](docs/episodes.md#local-capture-reminders) without selecting a provider. The dashboard counts pending reviews separately from published work and shows whether offline consolidation, a host and background dispatch are enabled. Configuring a Dream host authorizes that provider to receive eligible excerpts. Always check the provider and account before enabling unattended execution. Host drafts and ratings do not count as evidence. Ordinary use, local checks and existing Ollama settings continue to work without configuring a cloud host.

## How Dream works

Dream checks the knowledge in one workspace and surfaces patterns worth reviewing. **You decide which experiences become reusable Memos and which explanations to keep.**

```mermaid
flowchart TD
    work["A decision, correction or check"] --> draft["Capture a local episode draft"]
    draft --> review{"Reader decision"}
    draft -->|Same module and mechanism| compare["Dream compares distinct tasks<br/>and flags a possible pattern"]
    compare -->|Review the evidence| review
    review -->|Edit| draft
    review -->|Ignore| closed["Keep it out of recall"]
    review -->|Confirm sources and publish| memo["Reusable Memo with source anchors"]

    draft -.->|Eligible and authorized| host["Codex or Copilot drafts a lesson"]
    host --> gate{"Reader approves and<br/>cited Memos are current?"}
    memo -.->|Check cited versions| gate
    gate -->|Yes| study["What We Learned<br/>Study, ask and practice"]
    gate -->|No| hold["Leave pending or discard"]

    memo --> check["Check source and scope<br/>before reuse in a new task"]
    check -->|Applicable| use["Guide the next agent<br/>Optional strategy trial"]
    check -->|Needs correction| pause["Pause reuse for review"]
```

The **offline pass** checks source anchors, reports recurring patterns and can repair topic links without a model. A pattern is a lead for the reader to investigate. The dashed links show optional host teaching. You can review Memos and practice with local prompts even when no provider is configured.

[See when Dream runs](docs/host-dream.md#when-dream-runs) · [Follow a teaching job](docs/host-dream.md#how-a-job-reaches-review) · [Try the offline learning page](docs/what-we-learned.md#try-the-offline-page)

## What We Learned

Open the new **What We Learned** home from the macOS menu bar or Windows tray. See today's lessons, compare the last seven days by topic, inspect the evidence and practice with a follow-up question. The offline page also works on Linux. [Try the synthetic walkthrough](docs/what-we-learned.md#try-the-offline-page) without changing your personal history.

Local teaching prompts work immediately. Ask your [current agent](docs/what-we-learned.md#teach-with-your-current-agent) for a deeper explanation or [enable a local model](docs/what-we-learned.md#optional-local-model-for-dream) for a workspace. NooMesh keeps proposed causes separate from verified observations.

---

## Current Capabilities

- **Dual-Layer Experience Doctrine (`Memo`, `Claim`, `Solution`)**
  - **Rule and trap Memos (`llr.memo.v1` and `llr.memo.v2`)**: Capture architectural boundaries and debugging pitfalls as `When + Rule + Trap + Verification`, anchored to repo-relative file `SHA-256` digests and symbol invariants (`class`, `fun`, `object`, etc.).
  - **Evidence-Backed Claims**: Publish observations only when registered local predicates (`json_equals`, unique UI node selectors) pass against immutable, content-addressed evidence blobs.
  - **Zero-Model `P/R/Q` Solution Contracts (`llr.solution.v1`)**: Compile repeatable read-only checks and pre-authorized validator workflows into typed-enum parameterized procedures that execute locally with `model_calls = 0`.
  - **Shared lessons** add a reason, its basis and a practical takeaway. A title should teach one thing on its own. Authors review meaning and the runtime checks for common task labels and raw machine output.
- **4-Layer Progressive Memory & Salience Gating (`L0 → L1 → L2 → L3`)**
  - **Compact `L0` Session Index (`<= 1024 B`)**: `sessionStart` injects only workspace counts, sharded theme pointers, explicit preferences, and up to two top title pointers—automatically silenced on unrelated prompts inside monorepo parent roots.
  - **Epistemic `L2` Ranking**: Ranks candidates by verification strength (`verified solution > active claim/memo > SOFT_DRIFT > BLOCKED warning > unverified legacy > candidate`) within strict UTF-8 byte budgets (`6 KB` default, `12 KB` max).
  - **Lexical Salience Gate (`relevance_score`)**: Blocks single-stopword and generic-filler false positives (`no`, `PR`, `debug`, `fix`, `UI`) so unrelated rules never pollute context or inflate hit metrics.
  - **Noise Stop-Bleeding (`tool_traces`)**: Isolates routine `postToolUse` receipts in a lightweight trace table instead of polluting candidate memory, with `llr prune-noise --approve --vacuum` for instant storage compaction.
- **Resilient Symbol Anchors & Portable `.noomesh` Cross-Machine Sharing (`llr bundle-*`)**
  - Separates repo-relative source paths and declared symbols from machine-local checkout paths, packaging `Memos`, source-anchored `Claims` (+ immutable evidence blobs), `P/R/Q Solutions`, `L1 Themes`, workspace `Rulepacks`, and `acquisition_tokens` baselines into a single deterministic `.noomesh` archive with zero absolute-path or secret leakage.
  - One-click **AirDrop** share on macOS (`NSSharingService(.sendViaAirDrop)`) or **Export to Explorer** on Windows, plus drag-and-drop `.noomesh` import directly in the desktop HUD: the receiving machine verifies `manifest.json` `SHA-256` digests, merges content-hash lineages (`NOOP` / `FAST_FORWARDED` / non-destructive `CONFLICT_PENDING`, resolvable via `llr bundle-resolve`), re-attests anchors against its own local branch (`APPLICABLE` / `SOFT_DRIFT` / `BRANCH_MISMATCH`), and downgrades external-runner contracts until locally re-approved.
- **Non-Parametric Repository Post-Training & Autonomous PR Learning ([guide](docs/repo-post-training.md))**
  - **First-Class Multi-Language Graph & Manifest DAG (`llr repo-sync`)**: Incrementally indexes Python (`ast`), Kotlin/Java (`repo_jvm.py`), and Swift/Objective-C (`repo_swift.py` — `protocol`, `actor`, `extension` conformances, `@MainActor`/`@Observable`/locks, ObjC `@interface`/`@protocol`/`@implementation` full selectors) alongside Gradle, SwiftPM (`Package.swift`), Tuist (`Project.swift`), CocoaPods (`*.podspec`), Cargo, npm, and Go module DAGs with zero builds or code execution.
  - **Module Architectural Priors & In-Context DPO (`llr repo-prior`, `local_repo_brief`)**: Synthesizes per-module architectural textbooks (boundaries, hubs, stateful/concurrency contracts, canonical exemplars, scoped norms) and sanitized `(rejected -> critique -> chosen)` preference pairs distilled from completed PR reviews, automatically injected via `postToolUse` hooks before line 1 is written.
  - **Unattended Incremental PR Collector & Self-PR Rework Loop (`llr pr-collector`, `llr pr-retrospect`)**: Opt-in (`--approve`), read-only GitHub (`gh`) and Azure DevOps (`az`) collectors run inside idle `dream-pass` with durable cursors and non-lazy local git slicing (`GIT_NO_LAZY_FETCH=1`); PRs created in chat auto-enroll in `self_pr_watchlist` for real-time and post-merge rework retrospective (`origin='self_pr_rework'`, `x1.35` retrieval boost) and weekly convergence tracking in `growth-report`.
  - **DPO Metabolism & Zero-False-Positive Rulepack Promotion (`llr repo-prior reconcile`, `llr rulepack-candidates`)**: Automatically verifies DPO liveness against live workspace files and normalized symbols (`stale -> evicted`, architectural reversals -> `superseded`), and clusters recurring `>= 3`-PR anti-patterns backtested for `0` false positives into human-approved `llr.rulepack.v1` structural gates.
- **Workspace-Scoped Private Rulepacks & Deterministic Structural Diff Gates (`llr.rulepack.v1`)**
  - Keep project-specific architecture rules, cross-platform porting invariants, and git-diff structural checks cleanly decoupled from the open-source engine in private workspace rulepacks (`llr rulepack-set / show / disable`), stored outside Git in SQLite and synced via `.noomesh` bundles.
  - Runs 7 closed, deterministic zero-model check primitives (`single_symbol_owner`, `wrapper_bypass`, `reset_method_completeness`, `stateless_path_rule`, `forbidden_pattern_in_layer`, `max_call_spread`, `max_layers_touched`) plus baseline PR-scope limits over git diffs (`local_learning_audit_diff`) and a pre-edit porting gate (`local_learning_porting_plan`) that enforces black-box separation and target-precedent reading before editing production code.
- **Language-Agnostic Active Workspace Auto-Discovery & Management**
  - Automatically identifies project stacks (`Python`, `TypeScript`, `Node.js`, `Go`, `Rust`, `Swift`, `JVM`, `.NET`, `C/C++`, `Android`, `iOS`, or generic) and dynamically lights up real Git repositories you actively work on—triggering on file edits (`postToolUse`) or multi-turn sessions (`>= 2` turns) while filtering out temporary, cache, download, and already-covered monorepo paths.
  - Manage workspaces directly inside the macOS Menu Bar or Windows System Tray HUD: drag-and-drop any repository folder to add immediately, or remove unwanted workspaces with two-step inline confirmation (`llr menubar-workspace-remove`, which cleans its runtime records without touching source files on disk and prevents automatic re-addition unless manually re-added later).
- **Offline consolidation and optional teaching**
  - [Dream](#how-dream-works) reports anchor drift, broken theme links and recurring patterns. The offline pass and optional teaching step have [separate triggers and permissions](docs/host-dream.md#when-dream-runs).
  - Supports optional, pre-approved **workspace-scoped Dream collectors** (`llr dream-collector-register`, stored privately in `~/.local-learning-runtime/dream-collectors.json` outside Git): a workspace can attach its own zero-model external evidence collector during `APPLIED` dream passes while leaving unrelated workspaces and the core engine completely generic.
- **Native Desktop HUD — macOS Menu Bar & Windows 10/11 System Tray (`llr menubar-*`)**
  - **macOS**: Standalone zero-Dock-icon AppKit + SwiftUI floating glass panel (`NSGlassEffectView` on macOS 26+ with `NSVisualEffectView` fallback), self-compiled via `xcrun swiftc` with `LaunchAgents` login auto-start.
  - **Windows 10/11**: Standalone zero-console WPF + `NotifyIcon` system tray floating panel (light/dark theme, Win11 borderless drop shadow, drag-and-drop workspace & `.noomesh` onboarding, `HKCU\...\Run` login auto-start, and versioned `.exe` zero-lock-conflict one-click self-update), self-compiled with Windows built-in `.NET Framework 4.x csc.exe`—zero Visual Studio or .NET SDK download required. Both platforms share the exact same **Throne-Crown, Doctrine-Tome & Contract-Cog** emblem.
  - Displays stable, anti-jitter **Active Session Tasks** (auto-extracting clean titles from Copilot/Codex metadata and compacting PR/Bug/IcM URLs), exact local doctrine invoked per session, chronological learning/hit feeds, **click-to-inspect full doctrine detail** with one-click Markdown copy and *Open in VS Code* source links, plus one-click offline HTML portal export and `dream-pass` triggers.
  - Home shows up to three plain-language shortcuts, not category counts. An active memo or verified task needs a short scenario-and-rule or action title
    and active use of its current version by at least three distinct sessions in the past 30 days. Explicit lookups, detail requests and non-training
    executions count; repeated calls in one session, automatic context injection, imports and HUD browsing do not. If none qualify, there are no shortcuts.
  - **All knowledge** still lists guidance, verified tasks and evidence, including rarely used records. Opening a task previews it; it never runs the contract.
  - **View evidence** expands the item's supporting material. A separate searchable **Evidence library** keeps standalone Claims accessible.
    Same-title records in one workspace can be expanded individually. A shared file revision and symbol identify related observations, not proof of a rule.
    Browsing any of these views does not count as a knowledge hit.
    - Session cards show every distinct recalled item, including unpublished candidates from retrieval receipts and Userbot's revision-pinned session reads.
      Candidates and legacy experience remain labeled as unverified, with read-only details; they are not promoted to verified knowledge or credited as token savings.
      Historical session hits are not hidden by newer activity in other sessions or a four-item display limit.
  - Queries SQLite read-only and checks `host-owner.lock` via non-blocking `flock` so UI refreshes never wake a sleeping Host or reset its idle timer.
- **Token Savings Gas Gauge & Per-Item Ledger**
  - Tracks acquisition token cost (automatically captured from incremental non-cached Copilot turn telemetry, or computed conservatively from bounded source anchors and evidence blobs) against injected payload overhead.
  - The 240° **Gas Gauge** stays visible on the home screen even when there are no frequent items. Click it for the 24-hour hit breakdown.
    It shows cumulative net savings, the 24-hour delta, acquisition cost, ROI, and the next milestone. Shared anchors count once per retrieval batch;
    each doctrine item also has a four-cell Token Ledger.
- **Investigation Time Gas Gauge (Hook-Automatic + Manual Precision)**: Renders a twin 240° radial **Time Gas Gauge** side-by-side with the Token Gas Gauge (cumulative net saved time, 24-hour delta, baseline duration without doctrine, speedup multiple, and next time milestone target); click it to inspect per-session comparisons.
  Lifecycle hooks (`userPromptSubmitted` -> `postToolUse` -> `agentStop` / `localSolved`) automatically settle completed turns that genuinely apply recalled knowledge, stripping idle gaps and stopping the diagnosis clock at the first execution/edit step (`hook:` proof), paired against either the original interactive discovery session's measured active span (`auto:session`, `timed`) or a conservative source-anchor baseline (`auto:anchors`, `estimated`). Manual `llr time-start` / `time-record` stopwatches remain available for explicit overrides; slower outcomes remain negative and uncompleted/incidental lookups are never fabricated.
- **[Feishu mobile chat on macOS · 飞书远程接力](docs/feishu.md)**
  - On another Mac, click **更新** in NooMesh, then choose **飞书 → 扫码连接飞书**. Scan with the Feishu mobile app and confirm. NooMesh prepares the optional SDK and creates a separate bot for that Mac. Reply to the welcome DM to start chatting with Codex. Use `/sessions` to switch to a project conversation and `/codex` to return.
- **Single-Session Command & Mobile Relay (`Teams Workflows` + Multi-Machine)**
  - **Presence-Aware Continuation (`--away-only`)**: Queries macOS `IOConsoleUsers` / `HIDIdleTime` or Windows Win32 `GetLastInputInfo` / `OpenInputDesktop` so local turns stay silent while you are actively typing at your computer, and seamlessly switch to Microsoft Teams Adaptive Cards (`PostCardAndWaitForResponse` with Entra ID `az` Bearer auth) when your screen locks or goes idle.
  - **Mid-Turn Mobile Decisions**: Send radio-button + free-text Adaptive Cards mid-turn from VS Code (`ask_teams_choice`) or any MCP client (`local_learning_ask_choice`) and resume execution immediately upon mobile reply.
  - **Proactive Chat Router & Multi-Machine Isolation (`llr inbox-*`)**: Type plain messages directly into your private Teams `Workflows` chat (`@MachineName`, `#sessionPrefix`, `/sessions`, `/new`) to steer matching idle sessions or spawn bounded sessions across multiple Macs and Windows PCs sharing one Teams account.
  - **Private-LAN / VPN Tunnel Guard (`llr teams-network`)**: Automatically pauses cloud Teams channels when the Mac sits behind router NAT without a public IP (preventing continuous Power Platform short-connection polling from saturating Global Secure Access `Private` tunnels), with a clear explanation and one-click temporary override in the Menu Bar HUD.
- **Zero-Dependency, Private-by-Default Core & Bounded Missions**
  - Pure Python 3.9+ standard library (`dependencies = []`), `0700` private state home (`~/.local-learning-runtime`), deterministic HMAC secret/PII redaction, and approval-gated active-learning missions with hard-capped model budget reservations.

---

## One-Click Agent Install Prompt

Copy the prompt below and paste it directly into **VS Code Copilot Chat**, **Codex**, or **Claude Code** on any **Mac, Windows 10/11, or Linux** machine to install NooMesh (auto-installing Python 3.12 on Windows if missing), interactively choose which workspace(s) to register, wire your local client hooks and MCP server, and launch the native menu bar / system tray HUD:

```text
Install and configure NooMesh (https://github.com/yuzhongqi/NooMesh.git) on this machine by executing these exact steps:

1. Ensure Python 3.9+ is available before creating the venv:
   - On macOS/Linux, locate `python3` (>= 3.9).
   - On Windows (PowerShell), verify a real Python 3.9+ interpreter (not the Windows Store stub that exits with code 9009) by checking `py -3 --version`, `python --version`, and `"$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe"`. If no real Python 3.9+ is installed, automatically install official Python 3.12 for the current user without requiring administrator privileges:
     `winget install --id Python.Python.3.12 -e --scope user --silent --accept-package-agreements --accept-source-agreements`
     (If `winget` is unavailable, download the official Python 3.12 amd64 installer from python.org and run it silently with `/quiet InstallAllUsers=0 PrependPath=1 Include_pip=1`.) Then resolve the installed interpreter directly from `"$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"` (or the newest `Python3*` folder) so no terminal restart is needed.
2. Clone https://github.com/yuzhongqi/NooMesh.git into "$HOME/Developer/NooMesh" (or run `git -C "$HOME/Developer/NooMesh" pull --ff-only` if it already exists).
3. Create an isolated Python 3.9+ virtual environment at "$HOME/.local/share/noomesh/venv", upgrade `pip setuptools wheel`, and install "$HOME/Developer/NooMesh" in editable mode (`pip install -e "$HOME/Developer/NooMesh"`, so `adapters/` and instant one-click self-updates work seamlessly). Let `LLR` be `"$HOME/.local/share/noomesh/venv/bin/llr"` on macOS/Linux or `"$HOME\.local\share\noomesh\venv\Scripts\llr.exe"` on Windows. If an older host daemon is running, stop it cleanly with `LLR host-stop` (ignore error if not running).
4. Discover candidate workspaces without registering anything yet:
   `LLR workspace-candidates --cwd "<current_working_directory>"`
   Then ALWAYS ask me which client(s) and workspace(s) I want to configure before running `LLR setup` (never silently auto-register an unconfirmed directory or assume a previously registered workspace):
   - Label client choices clearly as **VS Code Copilot / Copilot CLI** (`--client vscode-copilot`, alias of `--client copilot`) and **Codex** (`--client codex` / `--client codex-hooks`), rather than bare "Copilot".
   - Show any already-registered workspaces and detected candidate repositories (excluding NooMesh itself unless I choose it).
   - Let me pick one or more detected repositories (confirming each `<project>/<platform>` ID and `platform` in `generic`, `android`, or `ios`), enter custom repository path(s), keep existing workspaces only, or skip workspace registration for now and add workspaces later.
5. Wire the local client adapters and register ONLY the workspace(s) I confirmed using `LLR`:
   - If I chose to skip adding new workspaces (or keep existing ones only), wire each chosen/detected client without a workspace:
     `LLR setup --client <vscode-copilot|codex|codex-hooks> --auto-dream-source --approve`
   - If I selected one or more workspaces, pass the first via `LLR setup "<workspace_id>" --root "<repo_root>" --platform "<platform>" --client <client> --auto-dream-source --approve` and register any additional chosen workspaces with:
     `LLR register "<workspace_id>" --root "<repo_root>" --platform "<platform>" --authorize --auto-dream-source --approve`
   - Wire `--client vscode-copilot` (equivalent to `--client copilot`) for **VS Code Copilot / Copilot CLI** (`~/.copilot`), and `--client codex` (plus `--client codex-hooks` if `~/.codex/hooks.json` has no conflicting custom hooks) for **Codex** (`~/.codex`). Use `--replace-existing` only if upgrading an existing `local_learning` / NooMesh entry from a previous venv path.
6. Launch the native desktop HUD with login auto-start:
   - On macOS (with `xcrun swiftc`) or Windows 10/11 (using built-in `.NET Framework 4.x csc.exe`):
     `LLR menubar-start --install-login-agent --approve`
7. Run `LLR host-status` and `LLR doctor`, report the registered workspace(s) (or note how to register one later via `LLR register ... --authorize --auto-dream-source --approve` or by dragging a folder onto the HUD), state home, MCP config path, and menu bar / tray PID, and explicitly instruct me to **fully quit and reopen all VS Code windows** (macOS: `Cmd+Q`; Windows/Linux: `File -> Exit` — `Developer: Reload Window` alone does NOT restart the shared Agent Host / copilot-runtime daemon) or restart any running **Codex / Copilot CLI** process so the newly registered `local_learning` MCP server, lifecycle hooks, and live session heartbeats mount cleanly.
```

### Manual CLI Quickstart

If you prefer running the setup directly in your terminal:

```sh
mkdir -p "$HOME/Developer"
git clone https://github.com/yuzhongqi/NooMesh.git "$HOME/Developer/NooMesh"
cd "$HOME/Developer/NooMesh"

python3 -m venv "$HOME/.local/share/noomesh/venv"
"$HOME/.local/share/noomesh/venv/bin/python" -m pip install --upgrade pip setuptools wheel
"$HOME/.local/share/noomesh/venv/bin/python" -m pip install -e "$HOME/Developer/NooMesh"

# Interactive setup for VS Code Copilot / Copilot CLI (or --client codex / codex-hooks)
"$HOME/.local/share/noomesh/venv/bin/llr" setup --client vscode-copilot --interactive --approve

# Or install globally first without registering any workspace yet (register projects later):
# "$HOME/.local/share/noomesh/venv/bin/llr" setup --client vscode-copilot --auto-dream-source --approve
# "$HOME/.local/share/noomesh/venv/bin/llr" register my-app/generic --root /abs/path/to/repo --platform generic --authorize --auto-dream-source --approve

# On macOS: compile & launch the top-right Liquid Glass Menu Bar HUD + login LaunchAgent
"$HOME/.local/share/noomesh/venv/bin/llr" menubar-start --install-login-agent --approve

# Verify daemon health and adapter handoffs
"$HOME/.local/share/noomesh/venv/bin/llr" host-status
"$HOME/.local/share/noomesh/venv/bin/llr" doctor
```

> **First-time activation note:** Fully quit and reopen all VS Code windows (`Cmd+Q` on macOS / `File -> Exit` on Linux) or restart any running Codex / Copilot CLI process so the shared background `Agent Host` / `copilot-runtime` daemon loads the newly installed hooks and MCP server (`Developer: Reload Window` alone does not restart the background daemon).

### Windows 10 / 11 Quickstart (PowerShell)

NooMesh ships full native parity on Windows with zero third-party dependencies: an authenticated `127.0.0.1` loopback Shared Host (`ipc/host.endpoint.json` with per-host 256-bit token), Win32 lock-screen & HID idle presence detection (`GetLastInputInfo` + `OpenInputDesktop`), and a native WPF + System Tray HUD (`adapters/windows_tray/NooMeshTray.cs`) self-compiled with the built-in `.NET Framework 4.x` `csc.exe` (no Visual Studio or .NET SDK download required) and `HKCU\...\Run` login autostart.

```powershell
New-Item -ItemType Directory -Force "$HOME\Developer" | Out-Null
git clone https://github.com/yuzhongqi/NooMesh.git "$HOME\Developer\NooMesh"

python -m venv "$HOME\.local\share\noomesh\venv"
& "$HOME\.local\share\noomesh\venv\Scripts\python.exe" -m pip install --upgrade pip setuptools wheel
& "$HOME\.local\share\noomesh\venv\Scripts\python.exe" -m pip install -e "$HOME\Developer\NooMesh"

# Interactive setup for VS Code Copilot / Copilot CLI (or --client codex / codex-hooks)
& "$HOME\.local\share\noomesh\venv\Scripts\llr.exe" setup --client vscode-copilot --interactive --approve

# Compile & launch the native Windows System Tray HUD + login autostart (HKCU\...\Run)
& "$HOME\.local\share\noomesh\venv\Scripts\llr.exe" menubar-start --install-login-agent --approve

# Verify daemon health and adapter handoffs
& "$HOME\.local\share\noomesh\venv\Scripts\llr.exe" host-status
& "$HOME\.local\share\noomesh\venv\Scripts\llr.exe" doctor
```

> **First-time activation note:** Fully quit and reopen all VS Code windows (`File -> Exit`) or restart any running Codex / Copilot CLI process so the shared background `Agent Host` / `copilot-runtime` daemon mounts the newly installed hooks and MCP server (`Developer: Reload Window` alone does not restart the background daemon).

---

## Implementation Principles & Architecture

### 1. System Topology: Shared Local Host & Multi-Agent / Multi-Machine Mesh

NooMesh runs an **on-demand, user-private local daemon** (`~/.local-learning-runtime/ipc/agent.sock` with `0700` permissions on macOS/Linux, or an ephemeral `127.0.0.1` loopback socket authenticated by a 256-bit random token in `ipc/host.endpoint.json` on Windows). Every IDE hook, MCP stdio bridge, CLI call, and Teams relay talks to the same serialized authority—while the macOS Menu Bar / Windows System Tray HUD observes SQLite read-only without disturbing the Host's 10-minute idle lifecycle.

```mermaid
flowchart TD
    subgraph Clients["Unified Session & Agent Plane"]
        VSC["VS Code Copilot<br/>Lifecycle Hooks + MCP + SDK Extension"]
        CDX["Codex Desktop & CLI<br/>UserPromptSubmit / PostToolUse / Stop + MCP"]
        SHL["Terminal / CI / Custom Agents<br/>llr JSON CLI"]
        MOB["Mobile Single-Session Control<br/>Microsoft Teams Workflows<br/>(@Machine #session / Adaptive Cards)"]
    end

    subgraph HostPlane["On-Demand Local Authority (~/.local-learning-runtime)"]
        SOCK["Local AgentServer<br/>(macOS/Linux: ipc/agent.sock 0700 · Windows: 127.0.0.1 + 256-bit token)"]
        DISC["Active Repo Auto-Discovery & Alias Resolution<br/>(Repo Boundary + Stack Detection + Ignore List)"]
        GATE["4-Layer Context, Salience & Rulepack Gates<br/>(L0 <=1KB -> L1 Themes -> L2 Ranked -> L3 Full + Diff Audit)"]
        PRQ["Deterministic P/R/Q Engine<br/>(Zero-Model Preconditions / Steps / Postconditions)"]
        DRM["Dream worker<br/>Offline checks and optional teaching handoff"]
    end

    subgraph Storage["Private Verifiable Store (Outside Git)"]
        DB[("runtime.sqlite<br/>memos · claims · solutions · themes · rulepacks<br/>live_sessions · token_baselines · doctrine_conflicts · tool_traces")]
        BLOB[("evidence/<br/>Immutable SHA-256 Content-Addressed Blobs")]
    end

    subgraph HumanHUD["Human Visibility Plane (Zero Idle Interference)"]
        MB["Native Desktop HUD (macOS Menu Bar / Windows System Tray)<br/>(Direct Read-Only SQLite + Non-Blocking Lock Probe)"]
        PORTAL["Offline HTML Knowledge Portal<br/>(Pinned Revision Cards + Provenance)"]
    end

    VSC <-->|stdio MCP / Hooks| SOCK
    CDX <-->|stdio MCP / Hooks| SOCK
    SHL <-->|JSON IPC| SOCK
    MOB <-->|Entra Bearer HTTPS<br/>Presence-Gated Relay & Inbox| SOCK

    SOCK --> DISC --> GATE
    GATE -->|Exact Verified Contract| PRQ
    SOCK --> DRM
    DRM <--> DB
    GATE <--> DB
    PRQ <--> DB
    DB <--> BLOB

    DB -.->|Read-Only Snapshot & Token Gas Gauge| MB
    DB -.->|export-portal| PORTAL
```

### 2. Dual-Layer Doctrine Lifecycle: From Debugging Turn to Zero-Model Reuse

Instead of dumping raw chat transcripts into a vector store, NooMesh enforces **strict salience separation at ingestion** and **cryptographic anchor verification at retrieval**:

```mermaid
flowchart LR
    A["Debugging / Verification Turn"] --> B{"Salience & Attestation Gate"}
    B -->|"Routine Tool Output<br/>(No Assertions)"| T["tool_traces<br/>(Bounded Diagnostic Log · Never Injected)"]
    B -->|"Reviewed Source Contract<br/>(When + Rule + Trap + Symbols)"| M["Rule / Trap Memo<br/>(v1 or v2)"]
    B -->|"Trusted Validator Pass<br/>(JSON / UI Predicates)"| C["Published Claim<br/>+ Immutable Evidence Blob"]
    B -->|"Verified Parameterized Workflow<br/>(Preconditions P · Steps R · Checks Q)"| S["Zero-Model Solution<br/>(llr.solution.v1)"]

    M & C & S --> STORE[("Canonical Dual-Layer Store<br/>Human Summary Title + Machine Contract")]

    STORE --> NEXT["Next Session / Another Agent / Another Mac"]
    NEXT --> VER{"Live Local Anchor &<br/>Freshness Check"}
    VER -->|"Exact SHA-256 + Fresh"| PASS["APPLICABLE / LOCAL_SOLVED<br/>(0 Model Calls for P/R/Q)"]
    VER -->|"File Edited, Declared Symbols Intact"| SOFT["SOFT_DRIFT<br/>(Reusable with Drift Notice)"]
    VER -->|"Symbol Deleted / Expired / Missing Env"| BLK["BLOCKED<br/>(Fail-Closed · Prevents Hallucination)"]

    PASS & SOFT --> LEDGER["Token Savings Gas Gauge<br/>(Net Saved = Avoided Exploration - Injected Overhead)"]
```

### 3. Presence-Aware Mobile Continuation & Multi-Machine Routing

When you step away from your desk, NooMesh lets a single mobile Teams `Workflows` chat act as a remote command console across all your Macs and Windows PCs—while automatically staying silent whenever you are actively using the keyboard/mouse at that machine:

```mermaid
sequenceDiagram
    actor User as Developer (Desktop or Phone)
    participant IDE as VS Code / Codex Session
    participant Host as NooMesh Local Host
    participant OS as OS Presence (macOS IOKit / Win32)
    participant Teams as Microsoft Teams Workflows

    IDE->>Host: Turn completed / ask_teams_choice
    Host->>OS: Check lock & HID idle (IOConsoleUsers / GetLastInputInfo)
    alt Active at desktop (< away_idle threshold)
        OS-->>Host: User present at keyboard
        Host-->>IDE: Suppress mobile push (zero duplicate noise)
    else Screen locked or away (or mid-turn choice forced)
        OS-->>Host: User away
        Host->>Teams: Post Adaptive Card ([MachineName · Client #session])
        User->>Teams: Submit choice or follow-up instruction on phone
        Teams-->>Host: Poll run output (REPLIED + prompt)
        Host-->>IDE: Resume exact session (SDK session.send / Stop decision:block)
    end
    opt Proactive plain-text command from phone (no prior card)
        User->>Teams: "@MacStudio #45e0c88c run tests and summarize"
        Host->>Teams: Poll Workflows chat reader (ignore bot messages)
        Host-->>IDE: Claim message on next idle heartbeat & execute immediately
    end
```

---

### 4. Core Architectural Mechanisms

#### A. One Record, Two Synchronized Layers
Human explanations and machine execution steps never drift apart because both are projected from the exact same versioned JSON/SQLite record:

| Dimension | Human Layer (Menu Bar HUD & HTML Portal) | Machine Layer (MCP / Hooks / Local Executor) |
|---|---|---|
| **Identity & Intent** | `<Phenomenon / Scenario>: <Root Cause or Rule>` summary title | `workspace`, `platform`, `tags`, lexical salience tokens, `problem.patterns` |
| **Applicability** | Clear scope chips & environment labels | Typed `conditions`, `file_sha256` preconditions, pinned dependency versions |
| **Action / Guidance** | Scannable `When / Rule / Trap` cards | Bounded `inspect_file` / `run_validator` / `select` / `branch` steps (no arbitrary `eval`) |
| **Trust & Integrity** | Live green/amber/red status dot (`Consistent` / `Soft Drift` / `Blocked`) + source links | `SHA-256` file digest + declared symbol survival check + immutable evidence check |
| **Economic Proof** | 240° **Token Savings Gas Gauge** + 4-cell per-item Token Ledger | Measured turn telemetry (`input - cacheRead + output`) minus injected token overhead |

#### B. Resilient Symbol Anchors (`PASS` vs `SOFT_DRIFT` vs `BLOCKED`)
Pure `SHA-256` file pinning breaks the moment someone adds an unrelated method or comment to a 1,500-line file, whereas unanchored prose silently rots when an API is refactored. NooMesh solves both with `llr anchor <workspace> <file> --symbol <identifier>`:
- **`PASS`**: File `SHA-256` matches the verified baseline and freshness policy (`memory_policies`) is valid.
- **`SOFT_DRIFT`**: The file changed and the declared symbol strings remain present. Dream can refresh source anchors offline. Check the actual behavior separately.
- **`BLOCKED`**: Any declared symbol was removed/renamed, evidence failed integrity checks, or the freshness window expired—NooMesh fails closed and warns the agent instead of feeding stale advice.

#### C. Honest Token Savings Accounting
NooMesh never fabricates arbitrary "tokens saved" numbers:
1. **Acquisition Baseline**: Recorded from explicit `--acquisition-tokens` / `llr token-record`, incremental non-cached Copilot turn telemetry (`events.jsonl` bounded step deltas), or conservative workspace anchor file inspection windows (capped at `32 KB` per file + tool roundtrip overhead).
2. **Net Marginal Reuse**: `saved_tokens = max(0, acquisition_tokens - injected_tokens)` (`injected_tokens = 0` for zero-model `P/R/Q` executions).
3. **Shared-Anchor Deduplication**: If a single turn retrieves both a `Memo` and a `Claim` anchored to the same `.kt` / `.py` / `.ts` source files, overlapping source files are counted **once** per turn batch—never double-counted.

#### Investigation time: compare outcomes, not lookups
Start one episode at the **first relevant investigative action**, before looking for reusable knowledge. Pause when switching tasks or waiting on a
person; resume with `time-start`. Include work on the issue and necessary blocking checks. Agents working on the same issue on this Mac share the
episode ID and use separate `--lane` IDs. Overlapping active intervals count once, not as person-hours. The clock does not infer idle time.

```bash
# Original discovery. Pause at the verified endpoint if the item is published later.
llr time-start --workspace demo/android --episode first-dns
llr time-pause --workspace demo/android --episode first-dns
llr time-record baseline --workspace demo/android --episode first-dns --kind memo --subject dns-fix --version 1 --endpoint diagnosis --approve

# Later occurrence. Confirm only if this knowledge actually helped verify the same cause.
llr time-start --workspace demo/android --episode wifi-switch-2
llr time-record reuse --workspace demo/android --episode wifi-switch-2 --kind memo --subject dns-fix --version 1 --endpoint diagnosis --approve
llr menubar-time
```

- Choose `diagnosis` for confirming a cause, `resolution` for verifying a result. `--case <json-file>` distinguishes conditions;
  for contracts it is the full parameter object. Attribute each issue to one primary item even if several were consulted.
- `--approve` on a manual receipt attests to the outcome, use of that item, and complete active periods. If a timer was missed or left running,
  use `--estimate-seconds N` only for an explicitly sourced estimate. An untimed reuse stays unknown; there is no token-to-time conversion.
- A production `solution-execute --time-episode <id>` (MCP: `time_episode`) can settle the comparison using its verified local run.
  Alternatively pass `--run <run_id>` to `time-record reuse`. Failed runs, training, import verification, retrieval and HUD browsing earn nothing.
- The difference **first minus repeat** is an estimate, even when both durations were timed. The ledger separates timed comparisons from those
  containing an estimate and freezes the comparison at confirmation. AirDrop carries only acquisition duration, basis, endpoint and case digest;
  activity spans, episode IDs and reuse receipts stay on the originating Mac.

#### D. Portable `.noomesh` Doctrine Bundles & Cross-Machine Lineage Merge
Sharing raw `runtime.sqlite` files across machines leaks absolute paths, overwrites peer discoveries, and bypasses branch verification. Instead, `llr bundle-export` compiles a deterministic, single-file `.noomesh` archive (`manifest.json` + `doctrine/*.json` + `evidence/*.blob`) stripped of machine-local paths, session heartbeats, and runner trust grants:

```mermaid
flowchart TD
    EXP["Machine A: llr bundle-export / HUD AirDrop or Export<br/>Packs Memos + Source Claims + P/R/Q + Rulepacks + Token Baselines"] --> VER["Machine B: Verify manifest SHA-256,<br/>reject '../' paths & re-sanitize"]
    VER --> LIN{"Content-Hash Lineage Merge<br/>(content_sha256 + ancestors)"}
    LIN -->|"Identical digest"| NOOP["NOOP (Idempotent Skip)"]
    LIN -->|"New item or Local SHA in Remote Ancestors"| FF["IMPORTED / FAST_FORWARDED<br/>Inherit acquisition_tokens baseline"]
    LIN -->|"Divergent edits on both machines"| CONF["CONFLICT_PENDING<br/>Preserve local version + resolve via llr bundle-resolve"]
    FF --> ATT{"Re-Attest Against Machine B's<br/>Current Git Checkout"}
    ATT -->|"Exact SHA-256"| OK["APPLICABLE (+ zero-model P/R/Q active)"]
    ATT -->|"Edited file, symbols intact"| DRIFT["SOFT_DRIFT (Reusable across branches)"]
    ATT -->|"Missing file/symbol on local branch"| DORM["BRANCH_MISMATCH (Dormant until branch pulled)"]
```

---

## Learn a repository and prepare a PR

Workspace registration and discovery report the available providers in `learning_capabilities`. The built-in `repository` provider recognizes Git checkouts and their subdirectories, common project markers, and supported source files in the workspace root. It interprets PR goals, plans exploration, selects approved checks, and builds the knowledge graph. NooMesh handles approval, budgets, scheduling and checkpoints. Workspaces without a matching provider can still run general learning tasks.

Use a registered, authorized workspace and a new mission ID for each run. By default, NooMesh indexes the checkout locally and asks the **active Codex session** to choose what to study and explain the evidence. Use `--host copilot` for a Copilot session. Omit the goal to let the agent explore the architecture, or describe the feature and PR you have in mind. Learning saves workspace lessons and leaves the code and model weights unchanged.

```sh
llr repo-learn overview --workspace demo/generic --approve --run --wait
llr repo-learn search-pr --workspace demo/generic --mode agent --host codex \
  --goal "Learn the search architecture and conventions for a PR" --approve --run --wait
llr repo-graph --workspace demo/generic --goal search --limit 8 --html "$HOME/search-graph.html"
```

In agent mode, `--wait` returns at `WAITING_AGENT`. Continue the mission in the selected agent session with the updated `local_learning` MCP server loaded. Each `local_repo_claim` returns a bounded evidence packet, candidate actions and a private lease. The agent submits its choice, tentative explanation, prediction and counterexample through `local_repo_submit`. On the final `finish` step, the agent can also submit a structured `narrative` (`repo_summary`, `capabilities`, `flows`, `architecture_notes`) grounded in indexed workspace files so the exported HTML report presents main features, concrete workflows, and the code architecture in human terms. While the result is `RUNNING`, it claims the next step. The runtime checks each choice and controls source reads and approved checks.

| Mode | How planning works |
|---|---|
| `agent` (default) | The active Codex or Copilot session uses its own model and usage limits. NooMesh needs no model endpoint or gateway budget. Progress waits for a session to respond. |
| `background` | The host calls a separately signed-in Codex or Copilot CLI. A dedicated profile and a positive call limit are required. The host indexes locally, sends bounded evidence for each lesson, then finishes any approved checks for lessons already studied. |
| `static` | Local rules select topics and assemble source evidence with no model calls. Use `--mode static` for an offline run. |
| `gateway` | For unattended model planning, authorize this workspace in `model-gateway.json` and set `--mode gateway`, `--max-model-calls` and `--max-spend-micro`. A positive call budget also selects this mode when mode is omitted. Local rules take over when the budget runs out. Uncertain billing pauses the mission for review. |

For unattended CLI learning, use an absolute path to a clean profile outside the checkout. Optionally select a model with `--model`. Only `gateway` accepts a spending limit. Background calls use the signed-in account. If the CLI lacks required isolation controls, the mission pauses before sending evidence. Check the last item's reason in `llr mission-status`.

```sh
llr repo-learn nightly --workspace demo/generic --mode background --host codex \
  --profile "$HOME/.noomesh-codex" --max-model-calls 4 --approve --run --wait
```

Agent integrations can also use the CLI. Keep the claim private. For each `CLAIMED` step, copy the single-use `lease` and choose a `next` key from `packet.actions`. Submit the following JSON shape through standard input. Repeat only while submission returns `RUNNING`.

```sh
llr repo-claim search-pr --workspace demo/generic --host codex
llr repo-submit search-pr --workspace demo/generic --host codex < submission.json
```

```json
{
  "lease": "<lease from this claim>",
  "report": {
    "next": "<one offered action key>",
    "inference": "Both search entry points appear to call the same normalizer.",
    "expected": "Changing case preserves the matches for either entry point.",
    "falsifier": "One entry point bypasses normalization for cached results."
  }
}
```

After learning, open the private HTML snapshot outside Git to explore callers, dependencies, nearby examples, tests, design hypotheses and checks. Source links open the cited lines in VS Code. Omit `--html` for JSON, or pass `--subject` with a symbol ID or unique name. Export again after learning to refresh the snapshot.

* **Control a run.** Omit `--approve --run --wait` to draft a mission. Inspect it with `llr mission-status overview`, then use `llr mission-control overview approve --approve` and `llr mission-control overview start`. The host also supports `pause`, `resume --approve` and `cancel`. Completion describes the queue. Check the last step for its stop reason and any unchecked subjects.
* **Check coverage.** Defaults allow 8 steps including indexing, 120 seconds, 250 file reads and 16 MiB of new reads. Use `--max-items`, `--max-seconds`, `--max-files` and `--max-bytes` to adjust them. Later runs resume unfinished directories, read declarative workspace manifests first (Gradle, SwiftPM `Package.swift`, Tuist `Project.swift`, CocoaPods `*.podspec`, Cargo, npm, Go, or L1 directory layout) with balanced per-module quotas so no single large directory starves secondary modules, prioritize pending files for the new goal using IDF + multi-term co-occurrence scoring, and reuse unchanged summaries. Use `llr repo-sync --workspace demo/generic` for full incremental SQLite graph & prior materialization and `llr repo-graph --workspace demo/generic --scope path/to/subdir` (or `local_repo_graph` with `scope`/`module`) for bounded on-demand incremental drilldown into any module. Check `coverage.pending`, `coverage.remaining_dirs`, `coverage.partial` and `coverage.formats` before generalizing. Python uses the AST, Kotlin/Java use `repo_jvm.py`, Swift/Objective-C use `repo_swift.py`, and other recognized languages have declaration or file summaries; supported languages also populate a cross-language `implements` reverse index, and co-change companions fuse offline `--first-parent -m` Git history with Core cross-session edited-artifact co-occurrence (so non-Git and partial-clone workspaces still build companion graphs). Dynamic dispatch and unresolved references can leave gaps.
* **Reuse a lesson.** Add `--share` at mission creation to make current lessons and repository narratives available to future local agent sessions in this workspace. Shared repository findings enter NooMesh's unified retrieval (`local_learning_search` and `local_experience_context`) as first-class `reference` knowledge (`status: UNVERIFIED_REFERENCE`, theme `参考待验证`), ranked strictly below runtime-verified `Solution`/`Memo`/`Claim` records so verified engineering facts always take precedence on conflict. `STATIC` describes the source evidence, even when a model explained it. New evidence can invalidate a lesson (`STALE`), and a correction, exception or counterexample can hold it for review (`REVIEW`). Record feedback with `llr repo-feedback <finding-id> --workspace demo/generic --kind correct --note "Explain the exception"`. Optionally cite a workspace-relative `--path` and `--line` together. Other kinds are `exception`, `adopted` and `helpful`.
* **Distill completed reviews & benchmark convergence.** Use `llr review-ingest --workspace demo/generic --file batch.json [--format canonical|ado|github] [--prefix subdir]` to ingest locally exported completed reviews (code PRs, doc reviews, or design reviews) without outbound network calls: co-edited artifacts cold-start Core's companion co-occurrence graph (including partial-clone and non-Git workspaces), while only confirmed edit-requiring comments are retained (filtering bots, boilerplate, and rejected/by-design threads). Run `llr review-distill --workspace demo/generic` (or MCP `local_review_distill`) to inspect recurring clusters and Memo candidates for human approval, `llr review-audit --workspace demo/generic --files ...` (or MCP `local_review_audit`) for zero-model pre-review readiness checks, `llr review-checklist --workspace demo/generic --files ...` (or MCP `local_review_checklist`) + `llr review-verify` for a unified falsifiable pre-submission adversarial checklist (Rulepack hard gates + companions + federated bilingual Memos + diff invariants requiring exact `path:line` proofs), `llr review-promote` to suggest Memo-to-rulepack structural gate promotions, and `llr review-eval --workspace demo/generic --file batch.json` to run a leak-proof chronological walk-forward convergence benchmark.

### Check a prediction against a running app

When the workspace already has an approved validator, pass `--checks /path/to/checks.json` to `repo-learn`. Supply one prediction per runner. Replace these sample values with the indexed symbol, registered observation pointer and actual build conditions.

```json
[
  {
    "subject": "search.find_results",
    "runner": "check-results",
    "pointer": "/ready",
    "expected": true,
    "conditions": {"artifact_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
  }
]
```

Approval binds the runner configuration. The mission studies the subject first, then checks the prediction against a signed observation under matching conditions. A result of `SUPPORTED` or `REFUTED` applies only to that prediction. A counterexample prioritizes related code for further study within the remaining budget. Missing evidence or mismatched conditions yield `INCONCLUSIVE`. Without checks the mission performs source analysis only.

## Essential CLI & MCP Reference

### Everyday CLI Commands

[Chat topics](docs/episodes.md#classify-a-chat-by-topic) can follow different projects in a single conversation, even without file operations. If a new workspace has no tasks, [check client capture and preview local Git activity](docs/episodes.md#check-an-empty-task-history).

```sh
# Workspace & client lifecycle (vscode-copilot / copilot for VS Code Copilot & Copilot CLI)
llr workspace-candidates --cwd <path>
llr setup --client <vscode-copilot|copilot|codex|codex-hooks> --interactive --approve
llr setup --client <vscode-copilot|copilot|codex|codex-hooks> --auto-dream-source --approve
llr setup <workspace> --root <path> --platform <android|ios|generic> --client <vscode-copilot|copilot|codex|codex-hooks> --auto-dream-source --approve
llr register <workspace> --root <path> --platform <android|ios|generic> --authorize --auto-dream-source --approve
llr register-alias --workspace <workspace> --root <monorepo_parent> --require-platform --approve
llr menubar-workspace-add --root <path> --approve
llr menubar-workspace-remove --workspace <workspace> --approve
llr host-status
llr doctor
llr host-stop

# Workspace-scoped private rulepacks, structural diff gates & zero-FP promotion candidates (llr.rulepack.v1)
llr rulepack-set /private/path/rulepack.json --expected-version 0 --approve
llr rulepack-show --workspace <workspace> [--effective]
llr rulepack-disable <rulepack_id> --workspace <workspace> --approve
llr rulepack-candidates list --workspace <workspace> [--status pending|approved|dismissed]
llr rulepack-candidates approve <candidate_id> --workspace <workspace> [--severity WARN|ERROR] [--expected-spec-sha256 <sha256>] --approve
llr rulepack-candidates dismiss <candidate_id> --workspace <workspace> --approve
llr audit-diff --cwd <path> --base-ref HEAD

# Full repository graph, Module Priors, In-Context DPO, unattended PR collection & self-PR rework
llr repo-sync --workspace <workspace> [--scope <subdir>]
llr repo-norms --workspace <workspace> [--path <subdir>]
llr repo-prior sync --workspace <workspace> [--module <module>] [--force]
llr repo-prior show --workspace <workspace> --module <module>
llr repo-prior ingest-pairs --workspace <workspace> --file <dpo_batch.json> [--approve]
llr repo-prior brief --workspace <workspace> --goal "<task>" --files <path...>
llr repo-prior reconcile --workspace <workspace> [--apply --approve]
llr pr-collector enable --workspace <workspace> [--provider github|ado] [--path-prefix <prefix>] [--max-prs 15] --approve
llr pr-collector status --workspace <workspace>
llr pr-collector run --workspace <workspace> [--max-prs 15] [--dry-run]
llr pr-collector disable --workspace <workspace> --approve
llr pr-retrospect list --workspace <workspace> [--status OPEN_WATCHING|MERGED_DISTILLED]
llr pr-retrospect run --workspace <workspace> [--pr <number>] [--dry-run]
llr growth-report --workspace <workspace> --days 7

# Authoring & consolidating dual-layer doctrine
llr anchor <workspace> <relative_file_path> --symbol "<symbol_declaration>"
llr memo-propose /private/path/memo.json --expected-version 0 --approve
llr learning-digest --workspace <workspace> --days 7
llr dream-status --workspace <workspace>
llr task-status --workspace <workspace>
llr chat-catalog
llr chat-workspaces --session <session_id>
llr chat-pr --session <session_id> --url <created_pr_url> [--path <changed_file>]
llr chat-activity --session <session_id> --turn <turn_id> --title "<linked PR and topic>"
llr chat-finish --session <session_id> --turn <turn_id> --task-run <run_id> [--spec <summary.json>]
llr work-activity --path <actual_work_path> --session <session_id> --turn <turn_id> --title "<project task>"
llr git-history preview --workspace <workspace>
llr capture-hints enable --workspace <workspace> --approve
llr learning-home --workspace <workspace> --days 1
llr learning-open --workspace <workspace> --days 7
llr learning-explore --workspace <workspace> --days 7 --subject <id>
llr lesson-draft --workspace <workspace> --claim <claim-id>
llr memo-feedback <id> --workspace <workspace> --expected-version <version> --rating helpful --approve
llr memo-revise <id> --workspace <workspace> --expected-version <version> --why "<corrected explanation>" --basis inferred --approve
llr solution-propose /private/path/solution.json --expected-version 0 --approve
llr dream-pass --workspace <workspace> --apply --approve
llr prune-noise --approve --vacuum

# Progressive retrieval & zero-model routing
llr search --cwd <path> --query "<task>" --session <session_id>
llr context --cwd <path> --query "<task>" --session <session_id> --level <0|1|2|3>
llr route --cwd <path> --query "<exact_task>" --session <session_id>

# Cross-machine portable .noomesh export, inspection, import & conflict resolution
llr bundle-export --workspace <workspace> --output ~/Desktop/team-doctrine.noomesh --approve
llr bundle-inspect ~/Downloads/team-doctrine.noomesh
llr bundle-import ~/Downloads/team-doctrine.noomesh --workspace <workspace> --approve
llr bundle-conflicts --workspace <workspace>
llr bundle-resolve <conflict_id> --choose <keep-local|accept-remote> --approve

# Native Desktop HUD (macOS Menu Bar / Windows 10-11 System Tray) & offline HTML portal
llr menubar-start --install-login-agent --approve
llr menubar-update --approve
llr menubar-status
llr menubar-hits --hours 24
llr menubar-list --kind memo  # or claim / solution
llr menubar-item --kind memo --workspace <workspace> --subject <id>
llr menubar-open-portal --workspace <workspace>
llr menubar-stop
llr session-title --session <session_id> --title "<Phenomenon>: <Root cause / task summary>"

# Optional Feishu private chat. See docs/feishu.md for setup and pairing.
llr feishu-status
llr feishu-pair --approve
llr feishu-unpair --approve
llr feishu-config --disable --approve

# Optional Microsoft Teams mobile relay & proactive router
pbpaste | llr relay-config --webhook-stdin --env-id "<ENV_ID>" --flow-id "<FLOW_ID>" \
  --machine-name "MacStudio" --away-only --away-idle 60 --auto-on-stop --approve
pbpaste | llr inbox-config --reader-stdin --poll-seconds 6 --default-cwd "<path>" --allow-new-sessions --approve
llr teams-network --allow-private-ip --approve       # Temporarily force-enable while behind router NAT
llr teams-network --auto-pause-private-ip --approve  # Restore default private-IP auto-pause
```

### Exposed MCP Tools (`local_learning` server)

| MCP Tool | Purpose |
|---|---|
| `local_repo_learn` | Draft a repository mission with an optional goal for human approval. |
| `local_repo_claim` | Claim one evidence packet for an approved, started mission on the selected host. |
| `local_repo_submit` | Submit a single-use lease and a report with `next`, `inference`, `expected` and `falsifier`. |
| `local_repo_graph` | Read current lessons, module DAG dependencies, callers, and 1-hop contracts for a workspace, filtered by goal, symbol, scope, or module. |
| `local_repo_brief` | Retrieve pre-coding Module Architectural Priors + ranked In-Context DPO preference pairs (`rejected -> critique -> chosen`) before writing code. |
| `local_review_distill` | Inspect recurring confirmed edit-requiring review clusters and candidate Memos distilled from ingested reviews. |
| `local_review_audit` | Zero-model pre-review readiness check surfacing missing companions, Verified Memos, and review signals for changed files. |
| `local_review_checklist` | Build a unified falsifiable pre-submission adversarial review checklist (Rulepack gates + companions + 1-hop contracts + DPO + diff invariants). |
| `local_learning_search` | Salience-gated search across `Memo`, `Claim`, and candidate milestones for the discovered workspace. |
| `local_experience_context` | Progressive `L0 / L1 / L2 / L3` memory packets with pinned knowledge revisions and byte-bounded pagination. |
| `local_experience_route` | Deterministic check whether an approved `P/R/Q` contract covers the exact request and parameter enum. |
| `local_experience_execute` | Execute a verified `P/R/Q` contract locally (`model_calls = 0`) with full pre/postcondition proof recording. |
| `local_chat_catalog` | Compare the conversation with current project labels even in a new chat. |
| `local_chat_activity` | Recall relevant Memos for confirmed work or a linked PR. |
| `local_chat_finish` | [Stage an experience for review](docs/episodes.md#follow-confirmed-work-through-dream) for one exact task. |
| `local_chat_workspaces` | Read project associations and linked PRs for a conversation. |
| `local_chat_pull_request` | Match a created PR against existing workspace Git origins. |
| `local_work_activity` | [Associate work with its actual project](docs/episodes.md#work-across-projects-in-one-chat) using a local path. |
| `local_episode_capture` | Stage a private task summary for review in one authorized workspace. |
| `local_dream_claim` / `local_dream_submit` | Claim one minimized brief on the authorized host and return a proposed explanation. |
| `local_study_ask` | Request a focused explanation, counterexample or quiz from one reviewed lesson. |
| `local_study_pending` / `local_study_reply` | Read an explicit reader question on the selected host and propose an answer. |
| `local_learning_explore` | Read a numbered teaching brief from one workspace, with an optional subject and one-day or seven-day view. |
| `local_learning_draft` | Prepare a read-only lesson draft from a local verified observation and list missing fields. |
| `local_learning_digest` | Read local lessons and recorded checks from the past day or week, with separate counts and bounded pages. |
| `local_learning_dream` | Read-only offline consolidation report (symbol-anchor drift, theme link/bloat checks, `fail -> pass` episodes). |
| `local_learning_maintenance` | Inspect aging items, freshness windows, and observed reuse priorities. |
| `local_learning_validators` / `local_learning_validate` | Discover and execute pre-authorized app/workspace validators with automatic evidence & claim publication. |
| `local_learning_status` | Inspect task-run milestone capture and publication state. |
| `local_learning_porting_plan` | Pre-edit gate for cross-platform alignment tasks: verifies black-box separation, read target precedents, and stack-split plans. |
| `local_learning_audit_diff` | Run zero-model deterministic structural gates from workspace rulepacks over local git diffs before committing or opening a PR. |
| `local_learning_ask_choice` | Dispatch an interactive Adaptive Card to Teams Workflows and await a mobile decision across Macs & IDEs. |

---

## Explicit Trust & Safety Boundaries

- **Ships generic engine code, never personal memories**: `runtime.sqlite`, `evidence/`, `portal-live/`, webhook configurations, and logs live strictly under private `0700` `~/.local-learning-runtime` outside Git. Attempting to initialize a state directory inside a Git repository is rejected.
- **Local storage vs. cloud prompt injection**: `P/R/Q` contract execution (`llr solution-execute` and Codex `--local-first-readonly` gates) performs zero model calls; when an IDE injects retrieved `L0/L2` summaries into a cloud-hosted model, those sanitized summaries are sent to your configured model provider.
- **Similarity never authorizes execution**: Fuzzy search surfaces context for human/agent judgment; automated `P/R/Q` execution requires an exact pattern match, approved enum parameters, and passing live preconditions.
- **Multi-Mac portability requires local re-attestation**: Never copy a live running SQLite file across machines while active. Exported or synced doctrine carries repo-relative anchors and must pass local checkout verification (`PASS` / `SOFT_DRIFT`) on the receiving Mac before reuse.

---

## Development & Verification

Pure Python 3.9+ with zero third-party runtime dependencies. CI runs on Ubuntu (Python 3.9 & 3.12) and Windows (`Tests` workflow) with strict `ResourceWarning` checks, plus native macOS Swift compilation and HUD tests (`macOS HUD & Tests` workflow) whenever macOS HUD or runtime files change:

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -v
python3 -m examples.demo
python3 -m examples.agent_demo
python3 -m examples.lifecycle_demo --output /tmp/noomesh-lifecycle
```
