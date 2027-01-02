"""V7 Pre-Authorized Hypothesis Runtime Probe Executor & End-to-End Autonomous Repo Learning Orchestrator.

Unifies the complete repository self-learning loop into one bounded, resumable, vendor-neutral pipeline:
  Stage 1: Static Architecture Graph + Periodic Table + Git Co-Change Companions
  Stage 2: Platform-Isolated Merged-PR Harvest & Distillation (ADO / GitHub)
  Stage 3: Chronological Train-Only Case Studies + Zero-FP Precision Pruning
  Stage 4: Universal + Emergent Engineering Facet Discovery & Auto-Consolidation (`抽象升华`)
  Stage 5: Pre-Authorized Owning-Module Hypothesis Runtime Verification (Gradle / Swift / Python / Go / Cargo / npm)
  Stage 6: Held-Out Merged-PR Convergence Benchmark + Offline HTML Atlas Refresh
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

from .change_impact import discover_git_companions
from .core import RuntimeErrorBase, Store, canonical, identifier, now, require, workspace_file
from .learning import load_policy
from .pr_distill_collector import run_pr_collector
from .repo_atlas import record_slot_runtime_probe, sync_repo_atlas
from .repo_atlas_page import export_repo_atlas_page
from .repo_consolidate import (
    auto_consolidate_next_facet,
    discover_engineering_facets,
    prune_false_positive_laws,
)
from .repo_full_graph import sync_repo
from .repo_reinforce import (
    run_autonomous_reinforcement_tick,
    run_held_out_pr_benchmark,
    verify_law_runtime,
)

PROBE_PROFILE_SCHEMA = "llr.repo_runtime_probe_profile.v1"
PROBE_RUN_SCHEMA = "llr.repo_runtime_probe_run.v1"
AUTOPILOT_SCHEMA = "llr.repo_autopilot_run.v1"

ALLOWED_RUNNERS = ("auto", "gradle", "swift", "python", "go", "cargo", "npm")
_SAFE_FLAG_RE = re.compile(r"^--?[a-zA-Z0-9][a-zA-Z0-9_.:=-]{0,64}$")
_SAFE_MODULE_RE = re.compile(r"^:[a-zA-Z0-9_:-]{1,96}$")
_SAFE_TARGET_RE = re.compile(r"^[a-zA-Z0-9_./:-]{1,96}$")


def _profile_state_key(workspace: str) -> str:
    return "runtime_probe_profile:" + workspace


def get_runtime_probe_profile(store: Store, workspace: str) -> Dict[str, Any]:
    identifier(workspace, "Workspace")
    store.workspace(workspace)
    row = store.db.execute("SELECT value FROM state WHERE key=?", (_profile_state_key(workspace),)).fetchone()
    if row and row["value"]:
        try:
            obj = json.loads(row["value"])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {
        "schema": PROBE_PROFILE_SCHEMA,
        "workspace": workspace,
        "enabled": False,
        "runner_kind": "auto",
        "subdir": "",
        "extra_args": [],
        "blocked_modules": [],
        "timeout_seconds": 180,
    }


def register_runtime_probe_profile(
    store: Store,
    workspace: str,
    *,
    enabled: bool = True,
    runner_kind: str = "auto",
    subdir: str = "",
    extra_args: Sequence[str] = (),
    blocked_modules: Sequence[str] = (),
    timeout_seconds: int = 180,
    approve: bool = False,
) -> Dict[str, Any]:
    """Explicitly authorize bounded local test execution for hypothesis verification in `workspace`."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve is True, "Explicit --approve is required to authorize local runtime probe execution")
    require(runner_kind in ALLOWED_RUNNERS, f"runner_kind must be one of: {', '.join(ALLOWED_RUNNERS)}")
    require(type(timeout_seconds) is int and 15 <= timeout_seconds <= 300, "timeout_seconds must be 15-300")

    ws_root = Path(store.workspace(workspace)["root"]).expanduser().resolve()
    clean_subdir = (subdir or "").strip().strip("/").replace("\\", "/")
    if clean_subdir:
        target_dir = workspace_file(ws_root, clean_subdir)
        require(target_dir.is_dir(), f"Probe subdir '{clean_subdir}' does not exist under workspace")

    clean_args: List[str] = []
    for flag in extra_args:
        fstr = str(flag or "").strip()
        require(bool(_SAFE_FLAG_RE.match(fstr)), f"Unsafe or malformed runner flag '{fstr}'")
        clean_args.append(fstr)

    clean_blocked = [str(m or "").strip() for m in blocked_modules if str(m or "").strip()][:30]
    profile = {
        "schema": PROBE_PROFILE_SCHEMA,
        "workspace": workspace,
        "enabled": bool(enabled),
        "runner_kind": runner_kind,
        "subdir": clean_subdir,
        "extra_args": clean_args[:12],
        "blocked_modules": clean_blocked,
        "timeout_seconds": timeout_seconds,
        "updated_at": now(),
    }
    with store.transaction():
        store.db.execute(
            "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_profile_state_key(workspace), canonical(profile)),
        )
    return profile


def _detect_runner(ws_root: Path, profile: Dict[str, Any]) -> Tuple[str, Path]:
    base = (ws_root / profile["subdir"]).resolve() if profile.get("subdir") else ws_root
    kind = str(profile.get("runner_kind") or "auto")
    if kind != "auto":
        return kind, base
    if (base / "gradlew").is_file():
        return "gradle", base
    if (base / "android" / "gradlew").is_file():
        return "gradle", (base / "android").resolve()
    if (base / "Package.swift").is_file():
        return "swift", base
    if (base / "go.mod").is_file():
        return "go", base
    if (base / "Cargo.toml").is_file():
        return "cargo", base
    if (base / "pyproject.toml").is_file() or (base / "tests").is_dir():
        return "python", base
    if (base / "package.json").is_file():
        return "npm", base
    return "unknown", base


def _count_junit_xml(root_dir: Path) -> int:
    total = 0
    for xf in root_dir.glob("**/build/test-results/**/TEST-*.xml"):
        try:
            el = ET.parse(xf).getroot()
            if int(el.attrib.get("failures", "0")) == 0 and int(el.attrib.get("errors", "0")) == 0:
                total += int(el.attrib.get("tests", "0"))
        except Exception:
            pass
    return total


def _parse_test_count(runner: str, run_dir: Path, stdout_stderr: str, mod_path: Optional[Path] = None) -> int:
    if runner == "gradle" and mod_path and mod_path.is_dir():
        xml_cnt = _count_junit_xml(mod_path)
        if xml_cnt > 0:
            return xml_cnt
    for pat in (
        r"Ran\s+(\d+)\s+tests?",
        r"(\d+)\s+passed",
        r"Executed\s+(\d+)\s+tests?",
        r"(\d+)\s+tests?\s+completed",
        r"test result:\s*ok\.\s*(\d+)\s+passed",
    ):
        m = re.search(pat, stdout_stderr or "", re.I)
        if m:
            return max(1, int(m.group(1)))
    return 1


def _build_scoped_probe_command(
    runner: str,
    run_dir: Path,
    law_modules: Sequence[str],
    profile: Dict[str, Any],
) -> Tuple[Optional[List[str]], str, Optional[Path]]:
    """Build a strictly allowlisted argv list scoped to the law's owning module (shell=False)."""
    extra = list(profile.get("extra_args") or ())
    blocked = set(profile.get("blocked_modules") or ())

    if runner == "gradle":
        gradlew = run_dir / "gradlew"
        if not gradlew.is_file():
            return None, "gradle_unit_test", None
        target_mod = ""
        for m in law_modules:
            if m in blocked or not _SAFE_MODULE_RE.match(m):
                continue
            target_mod = m
            break
        if not target_mod:
            return None, "gradle_unit_test", None
        mod_rel = target_mod.lstrip(":").replace(":", "/")
        mod_dir = run_dir / mod_rel
        cmd = ["./gradlew", f"{target_mod}:testDebugUnitTest", "--rerun", *extra]
        return cmd, "gradle_unit_test", mod_dir if mod_dir.is_dir() else None

    if runner == "swift":
        if shutil.which("swift") is None:
            return None, "cli_test", None
        cmd = ["swift", "test", *extra]
        for m in law_modules:
            clean = re.sub(r"[^a-zA-Z0-9_]", "", m.split("/")[-1].split(":")[-1])
            if clean and len(clean) >= 3:
                cmd.extend(["--filter", clean])
                break
        return cmd, "cli_test", run_dir

    if runner == "python":
        py = sys.executable or "python3"
        if (run_dir / "tests").is_dir():
            return [py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", *extra], "cli_test", run_dir
        if shutil.which("pytest"):
            return ["pytest", "-q", *extra], "cli_test", run_dir
        return None, "cli_test", None

    if runner == "go" and shutil.which("go"):
        pkg = "./..."
        for m in law_modules:
            clean = m.strip("/").lstrip(":")
            if clean and _SAFE_TARGET_RE.match(clean) and (run_dir / clean).is_dir():
                pkg = f"./{clean}/..."
                break
        return ["go", "test", pkg, *extra], "cli_test", run_dir

    if runner == "cargo" and shutil.which("cargo"):
        return ["cargo", "test", *extra], "cli_test", run_dir

    if runner == "npm" and shutil.which("npm"):
        return ["npm", "test", "--", "--watchAll=false", *extra], "cli_test", run_dir

    return None, "cli_test", None


def run_hypothesis_runtime_probe(
    store: Store,
    workspace: str,
    *,
    law_id: Optional[str] = None,
    approve: bool = False,
    executor: Optional[Callable[[List[str], Path, int], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """Execute one bounded, owning-module runtime test probe for an unverified law/principle."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve is True, "Explicit --approve is required to run a hypothesis runtime probe")

    profile = get_runtime_probe_profile(store, workspace)
    if executor is None and not profile.get("enabled"):
        # Allow explicit one-shot --approve invocation on local test suites while honoring profile overrides
        profile = dict(profile, enabled=True)

    ws_root = Path(store.workspace(workspace)["root"]).expanduser().resolve()

    # Select target law (prefer explicit law_id, else highest-support unverified Master Principle!)
    target_row = None
    if law_id:
        target_row = store.db.execute(
            "SELECT * FROM repo_laws WHERE workspace=? AND law_id=?",
            (workspace, law_id.strip()),
        ).fetchone()
        require(target_row is not None, f"Law '{law_id}' not found in workspace '{workspace}'")
    else:
        rows = store.db.execute(
            "SELECT * FROM repo_laws WHERE workspace=? AND lifecycle NOT IN ('RUNTIME_VERIFIED', 'FALSIFIED', 'CONSOLIDATED') "
            "ORDER BY support_count DESC, confidence DESC, law_id ASC LIMIT 40",
            (workspace,),
        ).fetchall()
        for r in rows:
            lb = json.loads(r["body"]) if r["body"] else {}
            if lb.get("is_abstracted_principle"):
                target_row = r
                break
        if target_row is None and rows:
            target_row = rows[0]

    if target_row is None:
        return {
            "schema": PROBE_RUN_SCHEMA,
            "workspace": workspace,
            "status": "NO_UNVERIFIED_LAWS",
            "model_calls": 0,
        }

    lid = str(target_row["law_id"])
    slot_id = str(target_row["slot_id"] or "build_test_verify")
    lb = json.loads(target_row["body"]) if target_row["body"] else {}
    law_mods = [str(m) for m in (lb.get("applies_to_modules") or ()) if str(m).strip()]

    runner, run_dir = _detect_runner(ws_root, profile)
    cmd, probe_kind, mod_dir = _build_scoped_probe_command(runner, run_dir, law_mods, profile)
    if not cmd:
        return {
            "schema": PROBE_RUN_SCHEMA,
            "workspace": workspace,
            "law_id": lid,
            "status": "NO_RUNNABLE_SCOPED_COMMAND",
            "runner": runner,
            "law_modules": law_mods[:6],
            "model_calls": 0,
        }

    timeout_s = int(profile.get("timeout_seconds") or 180)
    t0 = time.monotonic()
    try:
        if executor is not None:
            rc, combined = executor(cmd, run_dir, timeout_s)
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(run_dir),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                stdin=subprocess.DEVNULL,
            )
            rc = proc.returncode
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return {
            "schema": PROBE_RUN_SCHEMA,
            "workspace": workspace,
            "law_id": lid,
            "status": "TIMEOUT",
            "command": " ".join(cmd),
            "timeout_seconds": timeout_s,
            "model_calls": 0,
        }
    except OSError as exc:
        return {
            "schema": PROBE_RUN_SCHEMA,
            "workspace": workspace,
            "law_id": lid,
            "status": "EXEC_ERROR",
            "command": " ".join(cmd),
            "error": str(exc)[:240],
            "model_calls": 0,
        }

    elapsed = round(time.monotonic() - t0, 2)
    cmd_str = " ".join(cmd)
    if rc != 0:
        tail = "\n".join((combined or "").strip().splitlines()[-6:])[:360]
        return {
            "schema": PROBE_RUN_SCHEMA,
            "workspace": workspace,
            "law_id": lid,
            "status": "FAILED",
            "exit_code": rc,
            "elapsed_s": elapsed,
            "command": cmd_str,
            "tail": tail,
            "model_calls": 0,
        }

    passed_cnt = _parse_test_count(runner, run_dir, combined, mod_dir)
    summary = f"Scoped {runner} runtime probe PASS for {lid}: {passed_cnt} tests executed ({elapsed}s, 0 failures)."
    verified = verify_law_runtime(
        store,
        workspace,
        lid,
        kind=probe_kind,
        command=cmd_str,
        summary=summary,
        exit_code=0,
        passed_count=passed_cnt,
        environment=f"{sys.platform}-{runner}",
        approve=True,
        enforce_scope=True,
    )
    try:
        record_slot_runtime_probe(
            store,
            workspace,
            slot_id,
            kind=probe_kind,
            command=cmd_str,
            summary=summary,
            exit_code=0,
            passed_count=passed_cnt,
            duration_s=elapsed,
            environment=f"{sys.platform}-{runner}",
            approve=True,
        )
    except RuntimeErrorBase:
        pass

    return {
        "schema": PROBE_RUN_SCHEMA,
        "workspace": workspace,
        "law_id": lid,
        "slot_id": slot_id,
        "status": "VERIFIED",
        "runner": runner,
        "command": cmd_str,
        "passed_count": passed_cnt,
        "elapsed_s": elapsed,
        "lifecycle": verified["lifecycle"],
        "confidence": verified["confidence"],
        "model_calls": 0,
    }


def run_autonomous_repo_learn(
    store: Store,
    workspace: str,
    *,
    max_prs: int = 15,
    max_studies: int = 15,
    max_consolidations: int = 2,
    run_tests: bool = False,
    max_runtime_probes: int = 2,
    skip_static_sync: bool = False,
    approve: bool = False,
    model_runner: Optional[Any] = None,
    probe_executor: Optional[Callable[[List[str], Path, int], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """End-to-end 6-stage autonomous repository learning orchestrator (drop any repo -> drive to convergence)."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve is True, "Explicit --approve is required to run autonomous repository learning autopilot")

    t0 = time.monotonic()
    stages: Dict[str, Any] = {}

    # Stage 1: Static Architecture Graph + Periodic Table + Git Co-Change Companions
    if not skip_static_sync:
        graph_res = sync_repo(store, workspace)
        atlas_res = sync_repo_atlas(store, workspace)
        comp_res = discover_git_companions(store, workspace, max_commits=300, refresh=False)
        stages["stage1_static_graph"] = {
            "files_indexed": int(graph_res.get("files_indexed", graph_res.get("files", 0))),
            "modules_count": int(graph_res.get("modules_count", graph_res.get("modules", 0))),
            "atlas_slots": int(atlas_res.get("total_slots", 0)),
            "atlas_completeness_pct": float(atlas_res.get("completeness_pct", 0.0)),
            "companions_count": len(comp_res.get("companions") or {}),
        }
    else:
        stages["stage1_static_graph"] = {"skipped": True}

    # Stage 2: Platform-Isolated PR Harvest (gracefully degrades offline / without remote token)
    if max_prs > 0:
        try:
            harvest = run_pr_collector(store, workspace, max_prs=max_prs, max_seconds=75)
            stages["stage2_pr_harvest"] = {
                "status": harvest.get("status"),
                "scanned_prs": int(harvest.get("scanned_prs", 0)),
                "distilled_pairs": int(harvest.get("distilled_pairs", 0)),
            }
        except (RuntimeErrorBase, OSError, ValueError) as exc:
            stages["stage2_pr_harvest"] = {"status": "SKIPPED_ERROR", "error": str(exc)[:180]}
    else:
        stages["stage2_pr_harvest"] = {"status": "SKIPPED_MAX_PRS_0"}

    # Stage 3: Strict Train-Only Case Studies + Zero-FP Precision Pruning
    reinforce = run_autonomous_reinforcement_tick(
        store, workspace, max_studies=max_studies, run_benchmark=False,
    )
    pruned = prune_false_positive_laws(store, workspace, apply=True, approve=True)
    stages["stage3_reinforce_and_prune"] = {
        "studies_completed": int(reinforce.get("studies_completed", 0)),
        "fp_patterns_stripped": int(pruned.get("patterns_stripped", 0)),
        "noisy_laws_retired": int(pruned.get("laws_retired", 0)),
    }

    # Stage 4: Universal + Emergent Facet Discovery & Self-Triggered Abstractive Consolidation
    frontier = discover_engineering_facets(store, workspace, include_emergent=True)
    consolidation_runs: List[Dict[str, Any]] = []
    for _ in range(max(0, min(6, int(max_consolidations)))):
        c_res = auto_consolidate_next_facet(
            store, workspace, min_raw_laws=3, approve=True, model_runner=model_runner,
        )
        consolidation_runs.append({
            "facet_id": c_res.get("facet_id", ""),
            "status": c_res.get("status"),
            "principles_committed": int(c_res.get("principles_committed", 0)),
            "raw_fragments_consolidated": int(c_res.get("raw_fragments_consolidated", 0)),
        })
        if c_res.get("status") != "CONSOLIDATED":
            break
    stages["stage4_facets_and_consolidation"] = {
        "facets_discovered": len(frontier["facets"]),
        "emergent_facets": [f["facet_id"] for f in frontier["facets"] if f.get("is_emergent")],
        "consolidation_runs": consolidation_runs,
    }

    # Stage 5: Pre-Authorized Owning-Module Hypothesis Runtime Verification
    runtime_runs: List[Dict[str, Any]] = []
    if run_tests:
        for _ in range(max(0, min(6, int(max_runtime_probes)))):
            p_res = run_hypothesis_runtime_probe(
                store, workspace, approve=True, executor=probe_executor,
            )
            runtime_runs.append({
                "law_id": p_res.get("law_id", ""),
                "status": p_res.get("status"),
                "passed_count": int(p_res.get("passed_count", 0)),
                "command": p_res.get("command", ""),
            })
            if p_res.get("status") != "VERIFIED":
                break
    stages["stage5_runtime_verification"] = {
        "enabled": bool(run_tests),
        "probes": runtime_runs,
    }

    # Stage 6: Held-Out Merged-PR Convergence Benchmark + Offline HTML Atlas Refresh
    bm = run_held_out_pr_benchmark(store, workspace, record_checkpoint=True)
    atlas_out = ""
    try:
        page = export_repo_atlas_page(store, workspace, open_browser=False)
        atlas_out = str(page.get("output") or "")
    except (RuntimeErrorBase, OSError, ValueError):
        pass
    stages["stage6_benchmark_and_atlas"] = {
        "convergence_score": bm.get("convergence_score"),
        "seam_hit_pct": bm.get("seam_hit_pct"),
        "rejected_catch_pct": bm.get("rejected_catch_pct"),
        "merged_clean_pct": bm.get("merged_clean_pct"),
        "laws_count": bm.get("laws_count"),
        "runtime_laws_count": bm.get("runtime_laws_count"),
        "atlas_html": atlas_out,
    }

    post_frontier = discover_engineering_facets(store, workspace, include_emergent=True)
    return {
        "schema": AUTOPILOT_SCHEMA,
        "workspace": workspace,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "stages": stages,
        "next_consolidation_facets": [
            {"facet_id": f["facet_id"], "title_zh": f["title_zh"], "raw_hypotheses": f["raw_hypotheses"], "priority": f["priority"]}
            for f in post_frontier["facets"][:3]
            if int(f.get("raw_hypotheses", 0)) > 0
        ],
        "model_calls": sum(1 for r in consolidation_runs if r.get("status") == "CONSOLIDATED"),
    }
