---
name: structural-diff-gates
description: "Optional NooMesh capability pack for zero-model deterministic git-diff structural checks (PR scope budgets, stateful reset completeness, and workspace-configured architecture rules)."
---

# Structural Diff Gates (Optional Capability Pack)

Enable this capability **only** on workspaces that want automated zero-model structural checks before `git commit`, `git push`, PR creation, or review subagent runs. All domain-specific rules live in private workspace configuration (`~/.local-learning-runtime/capabilities.json`), never in NooMesh core.

## Enable for a Workspace

```bash
# Built-in generic checks (PR size budget + state-reset completeness)
llr capability-enable structural-diff-gates --workspace <workspace_id> --approve

# With team-specific declarative rules (see examples/mobile-sdk-monorepo.json)
llr capability-enable structural-diff-gates --workspace <workspace_id> --config /path/to/rules.json --approve
```

## Supported Generic & Config-Driven Rules

- **PR Scope & Layer Split (`pr_scope_and_stack_split`)**: Warns when a single diff exceeds production/total file budgets or modifies too many architectural layers together on a non-stacked base branch.
- **State Reset Completeness (`state_reset_completeness`)**: Ensures newly added mutable fields on classes defining reset methods (`resetForContextChange`, `softReset`, etc.) are cleared inside the reset body unless annotated with `// @IntentionalResetSurvivor`.
- **Single Owner (`single_owner_rules`)**: Prevents rollback/policy gate symbols from being evaluated inside lower transport layers or scattered across multiple modules.
- **Composite Eligibility (`composite_eligibility_rules`)**: Catches raw feature-flag reads when a composite eligibility property exists.
- **Layer Purity & Choke Point (`forbidden_pattern_rules`, `scattered_guard_rules`)**: Enforces stateless pipelines, vendor-agnostic core modules, and centralized submission guards.
- **Optional External Checker (`external_checker`)**: Runs a pre-approved local executable (`argv`, `timeout_seconds`) returning JSON `{"violations": [...]}`.
