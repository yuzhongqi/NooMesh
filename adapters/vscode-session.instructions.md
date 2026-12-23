---
description: "Use when a new local VS Code session needs project knowledge, verified workspace observations, or legacy background for a registered workspace."
---

# Shared local runtime knowledge

Template: install as a personal instruction in the active VS Code profile.
Replace `/ABSOLUTE/PATH/NooMesh/tools/llr.py` with the checkout
path. Do not install this template unchanged. Keep private state outside Git.

For unrelated repositories or general questions, no memory action is required.

When a local private coding task targets a registered workspace (including after context recovery):

1. Check the `llr.session_index.v1` L0 header injected at `sessionStart` when present. Before implementation planning, call the `local_learning_search` or `local_experience_context` MCP tool with the actual `cwd`, actual business task, and a unique session ID (fallback CLI: `python3 /ABSOLUTE/PATH/NooMesh/tools/llr.py search --cwd "<actual checkout directory>" --query "<actual business task>" --session "<unique session ID>"`).
2. `DISCOVERED` locates the workspace; check `reuse` (`APPLICABLE`, `CONDITIONS_UNKNOWN`, `PRECONDITIONS_REQUIRED`, `BLOCKED`) and current source anchors before relying on a claim or solution. Report `UNKNOWN_WORKSPACE` or `AMBIGUOUS` rather than guessing another project's knowledge.
3. Runtime is the authority for published observations and verified solutions. Only fall back to legacy `Userbot` recall when runtime search returns `NO_MATCH` and historical architectural notes are needed; never run both startup procedures upfront by default, and never treat `UNVERIFIED_LEGACY` as verified fact.
4. For cross-platform alignment tasks on workspaces with porting rulepacks enabled, never read foreign platform source files directly in the main agent: delegate black-box behavior extraction to a read-only `explore` subagent, `view` target-platform `precedents` first, and call `local_learning_porting_plan` before editing production code. Before committing, pushing, or opening/updating a PR, run `local_learning_audit_diff` and resolve all structural violations.
5. When asked for runtime verification, discover `local_learning_validators` and invoke `local_learning_validate` within its preapproved scope (it persists and publishes passing predicates automatically). Never register or widen a validator or upload private knowledge without explicit user approval.
6. Lifecycle hooks (`userPromptSubmitted` -> `postToolUse` -> `agentStop`) automatically measure active investigation time on completed turns. Use explicit `llr time-start` / `time-pause` / `time-record` only when manually timing an external multi-session baseline or override.

## Share a useful lesson

When a developer asks for a recap, use `local_learning_digest` for the selected workspace and day or week. Explain what changed, why it matters and what to try next in the developer's language. Keep hypotheses visibly tentative. Use `local_learning_draft` to turn a selected verified observation into an editable starting point. Preserve the evidence boundary and explain what is still missing. Treat recurring tool signals as questions for review. If the developer asks to correct an experience, read the current version first and propose a concise title, rationale and transferable lesson. Use the existing approval flow for publication. A repeated task, a tool success or a matching source symbol alone cannot establish a cause.
