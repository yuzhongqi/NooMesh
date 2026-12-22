---
name: cross-platform-porting
description: "Optional NooMesh capability pack for porting or aligning features across platforms (e.g. iOS/Web -> Android or Android/Web -> iOS) using Black-Box Subagent Isolation, target-platform precedent mapping, and split prerequisite/feature stack plans."
---

# Cross-Platform Black-Box Porting (Optional Capability Pack)

Enable this capability **only** on workspaces that port behavior from a reference platform (iOS, Web, or Android) into a target platform while preserving idiomatic target-platform architecture. Workspaces without this capability enabled experience zero hooks, zero tool schemas, and zero prompts.

## Enable for a Workspace

```bash
llr capability-enable cross-platform-porting --workspace <workspace_id> --approve
# Optional: attach workspace-specific patterns or gate naming (kept private outside Git)
llr capability-enable cross-platform-porting --workspace <workspace_id> --config /path/to/porting.json --approve
```

## 3-Step Workflow

1. **Black-Box Subagent Isolation**: Never read reference-platform source files directly in the main coding agent. Delegate reference inspection to a read-only subagent that returns **only** a code-free Black-Box Behavior & Protocol Table (triggers, network call counts, wire DTO fields, UI state transitions, and edge cases; zero foreign class, method, or file names).
   - Note: True hard isolation requires host-level file/subagent boundaries. NooMesh's post-tool hook warns if reference source inside the workspace repo boundary is read directly, and rejects foreign symbol leaks at plan registration time.
2. **1:1 Target-Platform Precedent Mapping**: Read the matching existing target-platform precedent files listed in NooMesh's `precedent_catalog` (or retrieved via `local_learning_search`) before designing new classes or coordinators.
3. **Baseline-Gap vs. Feature Stack Split**: Call `local_learning_porting_plan` (or `llr porting-plan`) before editing target production code, registering:
   - `black_box_behaviors`: code-free behavioral specification,
   - `local_precedents`: target-platform precedent files already verified with `view`, and
   - `stack_plan`: separate `prerequisite` (baseline/transport/catalog fixes behind a rollback gate) and `feature` (gated UX) PR branches.
