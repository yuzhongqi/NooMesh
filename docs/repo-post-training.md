# Non-Parametric Repository Post-Training & Autonomous Learning Loop

Foundation models bring strong general engineering fundamentals, yet enter any long-lived repository as a day-one newcomer without project-specific architectural memory. NooMesh closes that gap **without modifying model weights**: it builds a local, incrementally fresh **5-layer repository graph**, distills completed PR reviews into **In-Context DPO preference pairs**, decays stale knowledge as code evolves, proposes **zero-false-positive structural gates**, and automatically retrospects your own PR rework.

All graph indexing, DPO slicing, metabolism, and gate synthesis run **locally with zero LLM calls (`model_calls = 0`)**.

```mermaid
flowchart TD
    SRC["Local Repository Checkout<br/>(Python, Kotlin/Java, Swift/ObjC, Gradle/SwiftPM/Tuist/Podspec/Cargo/npm/Go)"] --> SYNC["1. Incremental 5-Layer Graph & Norms<br/>llr repo-sync"]
    SYNC --> PRIORS["2. Module Architectural Priors<br/>(Boundaries, Hubs, Concurrency Contracts, Exemplars)"]

    TEAM["Merged Team PRs<br/>(GitHub gh / ADO az · opt-in --approve)"] --> COLLECT["3. Unattended Incremental PR Collector<br/>llr pr-collector"]
    SELF["Your Created PRs<br/>(chatPullRequest -> self_pr_watchlist)"] --> RETRO["4. Self-PR Rework Retrospective<br/>llr pr-retrospect (origin=self_pr_rework · x1.35)"]
    COLLECT & RETRO --> DPO[("repo_preference_pairs<br/>(rejected -> critique -> chosen)")]

    PRIORS & DPO --> BRIEF["5. Pre-Coding Design Brief (<= 12 KB)<br/>L4 postToolUse Hook / local_repo_brief"]
    BRIEF --> CODE["Agent Writes First-Draft PR<br/>Aligned with Repo Architecture & Style"]
    CODE --> GATE["6. Pre-PR Adversarial Checklist & Structural Gates<br/>local_review_checklist / local_learning_audit_diff"]

    SYNC & DPO --> META["7. Dream DPO Metabolism<br/>(stale -> evicted · reversal -> superseded)"]
    DPO --> PROMO["8. Zero-FP Rulepack Promotion Candidates<br/>(>=3 PRs, 0 FP on chosen -> human --approve)"]
    PROMO --> GATE
```

## 1. Multi-Language Repository Graph & Manifest Topology

`llr repo-sync --workspace <id>` builds and incrementally refreshes a materialized SQLite graph (`repo_graph_nodes`, `repo_graph_edges`, `repo_modules`, `repo_module_deps`, `repo_norms`, `repo_module_priors`) without compiling or executing repository code:

| Ecosystem | Source Parser | Manifest / Module DAG Support | Concurrency & Contract Signals |
| --- | --- | --- | --- |
| **Python** | Built-in `ast` | `pyproject.toml`, L1 directories | `async`, `try/finally`, class bases, calls |
| **Kotlin / Java (Android / JVM)** | `repo_jvm.py` | `settings.gradle(.kts)` + `build.gradle(.kts)` (`api`, `implementation`, `test`) | `@Singleton`, `@MainThread`, `@UiThread`, `@GuardedBy`, `synchronized`, `@Binds`/`@Provides` DI |
| **Swift / Objective-C (iOS / macOS)** | `repo_swift.py` | SwiftPM `Package.swift`, Tuist `Project.swift`, CocoaPods `*.podspec` | `protocol`, `actor`, `extension` conformances, `@MainActor`, `@Observable`, `OSAllocatedUnfairLock`, ObjC `@interface`/`@protocol`/`@implementation` full selectors |
| **Rust / Node / Go / Other** | Declaration summaries | `Cargo.toml`, `package.json` workspaces, `go.work`, L1 directories | Exports, class/interface inheritance, doc/config norms |

```sh
llr repo-sync --workspace demo/ios
llr repo-graph --workspace demo/ios --module CoreRuntime
llr repo-norms --workspace demo/ios --path Sources/Core/
```

## 2. Module Architectural Priors & In-Context DPO Pairs

Before an agent writes line 1 of a feature or fix, NooMesh assembles a bounded (`<= 12 KB`) `llr.pre_coding_brief.v1` packet containing:

1. **Module Architectural Priors (`repo_module_priors`)**: module layer, `api`/`implementation` dependencies, transitive dependent count, architectural hubs, stateful/concurrency contracts, canonical exemplars, scoped governing norms, and mandatory companions.
2. **In-Context DPO Preference Pairs (`repo_preference_pairs`)**: sanitized `(rejected_snippet -> critique -> chosen_snippet)` contrasts ranked by exact file, sub-domain path prefix, module, lexical salience, recency half-life, and `self_pr_rework` boost (`x1.35`).
3. **Automatic Hook Injection (L4)**: `postToolUse` automatically delivers the module's pre-coding brief once per `(session, epoch, module)` when an agent opens source files; `subagentStart` and `git commit`/`git push` inject a compact, trust-isolated review checklist.

```sh
llr repo-prior sync --workspace demo/ios
llr repo-prior show --workspace demo/ios --module CoreRuntime
llr repo-prior brief --workspace demo/ios --goal "Update quota caching" --files Sources/Core/QuotaStore.swift
```

Agents can also call the read-only `local_repo_brief` and `local_review_checklist` MCP tools directly.

## 3. Unattended Incremental PR Collector (`llr pr-collector`)

NooMesh's core engine stays strictly offline by default. When you explicitly approve unattended read-only collection for a workspace, NooMesh registers `python -m local_learning_runtime.pr_distill_collector` as a bounded workspace Dream collector:

- **Zero stored credentials**: delegates read-only queries to your existing authenticated local CLI (`gh` for GitHub, `az` for Azure DevOps), auto-detecting the remote host and monorepo `path_prefix`.
- **Exact reviewed-vs-fixed contrast**: compares each review comment's reviewed commit (`original_commit_id` on GitHub or thread `iterationContext` commit on ADO) against the merged revision using `GIT_NO_LAZY_FETCH=1` (safe on `blob:none` partial clones). Incomplete blob reads stay retryable instead of advancing cursors.
- **Durable cursors & graceful offline skips**: tracks processed PR IDs and watermarks in `repo_pr_cursors`; skips cleanly with `SKIPPED_OFFLINE` or `SKIPPED_AUTH_REQUIRED` without disrupting `dream-pass`.

```sh
# Enable unattended collection (runs automatically during idle dream-pass)
llr pr-collector enable --workspace demo/ios --max-prs 15 --approve

# Inspect status or trigger one bounded incremental pull manually
llr pr-collector status --workspace demo/ios
llr pr-collector run --workspace demo/ios --max-prs 10 [--dry-run]
llr pr-collector disable --workspace demo/ios --approve
```

You can also toggle `自动采集 PR` and trigger `立即拉取` directly from any workspace card in the macOS Menu Bar HUD.

## 4. Self-PR Rework Auto-Retrospective (`llr pr-retrospect`)

Lessons from your own PRs that triggered human review edits carry the highest signal for preventing repeat mistakes:

- **Automatic enrollment**: every PR linked via `local_chat_pull_request` / `chatPullRequest` is automatically added to `self_pr_watchlist` along with your local first-draft `initial_head_sha` (capped at 32 open PRs with 30-day automatic expiry).
- **Dual triggers**: run `llr pr-retrospect run --workspace <ws> --pr <num>` immediately after addressing review feedback, or let `run_pr_collector` sweep merged PRs automatically with priority over general team PRs.
- **Higher retrieval priority & convergence metrics**: distilled lessons are tagged `origin='self_pr_rework'` (`x1.35` retrieval boost), and `llr growth-report` + the macOS Menu Bar **自主项目经验** panel track weekly `avg_rework_per_pr` and `repeat_category_hits` bucketed by immutable PR completion timestamps.

```sh
llr pr-retrospect list --workspace demo/ios
llr pr-retrospect run --workspace demo/ios --pr 42
llr growth-report --workspace demo/ios --days 7
```

## 5. DPO Metabolism & Zero-False-Positive Rulepack Promotion

To keep project memory fresh as codebases refactor, `dream-pass --apply` (and `llr repo-prior reconcile`) automatically runs two deterministic maintenance passes:

1. **Lifecycle reconciliation (`reconcile_dpo_lifecycle`)**:
   - Verifies each DPO pair's `path` and normalized `symbol_anchor` (including parameterized Swift signatures) against live workspace files on disk.
   - Missing paths/symbols transition to `stale` (weight `x0.4`, grace period starting at first confirmed absence) and after 90 days to `evicted` (excluded from briefs and priors); returning files/symbols auto-heal back to `active`.
   - Newer PRs that directly contradict an older PR's `chosen_snippet` mark the older pair `superseded` so refactored patterns never cause negative transfer. Agreeing recurring PRs never supersede one another.
2. **Rulepack promotion candidates (`synthesize_rulepack_candidates`)**:
   - Clusters recurring code-contrast anti-patterns appearing in **at least 3 distinct PRs** (collapsing multi-review IDs per PR) and backtests candidate rules against historical `rejected_snippet` vs `chosen_snippet` over the effective anchored layer scope, requiring **zero false positives on `chosen_snippet`**.
   - Surfaces valid `llr.rulepack.v1` drafts as `pending` candidates in the CLI and macOS Menu Bar HUD (displaying rule kind, path scope, and regex pattern). Human approval (`--approve` + `spec_sha256` match) is always required before a candidate becomes an active `WARN` or `ERROR` structural gate.

```sh
llr repo-prior reconcile --workspace demo/ios
llr repo-prior reconcile --workspace demo/ios --apply --approve
llr rulepack-candidates list --workspace demo/ios --status pending
llr rulepack-candidates approve <candidate_id> --workspace demo/ios --severity WARN --expected-spec-sha256 <sha256> --approve
llr rulepack-candidates dismiss <candidate_id> --workspace demo/ios --approve
```
