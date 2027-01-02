"""Client-neutral JSON command interface."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional, Sequence

from .bundle import export_bundle, import_bundle, inspect_bundle, list_conflicts, resolve_conflict
from .core import (MAX_EVIDENCE_BYTES, RuntimeErrorBase, Store, file_digest,
                   object_fields, require, verify_anchor, workspace_file)
from .devices import android_capture, ios_capture, run_android_recipe
from .dream import (dream_pass, list_dream_collectors, register_dream_collector,
                    remove_dream_collector)
from .knowledge import catalog, export_portal, import_graph
from .acceptance import android_acceptance
from .discovery import discover, discover_workspace_candidates, register_alias
from .learning import (authorize, ingest, status, graph, search, register_runner, run_registered,
                       import_debugger_log, forget_workspace, prune_noise)
from .learning import retry_milestone
from .clients import (CLIENT_DISPLAY_NAMES, hook, install_copilot, install_codex,
                      install_codex_hooks, codex_notify, normalize_installer_client,
                      setup_client, doctor, prompt_workspace_selections)
from .mcp import serve
from . import growth, learning_capabilities
from .inbox import (claim_proactive_message, configure_inbox, inbox_status,
                    poll_proactive_inbox, register_live_session, set_session_display_title)
from .menubar import (menubar_add_workspaces, menubar_hits_detail, menubar_item_detail,
                      menubar_list, menubar_remove_workspace, menubar_snapshot, open_live_portal,
                      probe_menubar_running, start_menubar, stop_menubar, update_noomesh)
from .memos import invalidate_memo, propose_memo, revise_memo
from .investigation import ENDPOINTS, mark_time, record_time, sync_hook_investigation_time, time_report
from .tokens import record_token_baseline
from .notifier import (configure_notifier, configure_teams_network,
                       notifier_status, send_test_notification)
from .probes import android_node
from .relay import (cancel_interactive_run, configure_relay, poll_interactive_run,
                    relay_status, send_interactive_relay, set_codex_remote_turn)
from .solutions import propose_solution, execute_solution, route, invalidate_solution
from .context import packet, define_theme, refresh_context
from .missions import claim_repo, create_mission, mission_status, control, submit_repo, tick
from .porting import submit_porting_plan
from .preferences import save_preference
from .reflection import learning_digest
from .feedback import RATINGS, record_feedback
from .rulepacks import (disable_rulepack, list_rulepacks, load_effective_rulepack,
                        set_rulepack)
from .structural_gates import audit_diff
from .lifecycle import configure as configure_memory, assess as memory_health, maintenance


def read_json(path: str) -> Any:
    file = Path(path)
    require(file.stat().st_size <= 256_000, "JSON input exceeds 256000 bytes")
    return json.loads(file.read_text(encoding="utf-8"))


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Offline evidence-backed learning runtime")
    result.add_argument("--home", type=Path,
                        default=Path(os.environ.get("LLR_HOME", "~/.local-learning-runtime")).expanduser())
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    growth.add_commands(commands)
    memory_policy = commands.add_parser("memory-policy")
    memory_policy.add_argument("spec")
    memory_policy.add_argument("--workspace", required=True)
    memory_policy.add_argument("--kind", choices=["claim", "solution", "memo"], required=True)
    memory_policy.add_argument("--id", required=True)
    memory_policy.add_argument("--approve", action="store_true")
    memory = commands.add_parser("memory-health")
    memory.add_argument("--workspace", required=True)
    memory.add_argument("--kind", choices=["claim", "solution", "memo"], required=True)
    memory.add_argument("--id", required=True)
    memory.add_argument("--case-key")
    maintenance_parser = commands.add_parser("maintenance")
    maintenance_parser.add_argument("--workspace", required=True)
    maintenance_parser.add_argument("--limit", type=int, default=50)
    maintenance_parser.add_argument("--cursor", type=int, default=0)
    dream_parser = commands.add_parser("dream-pass")
    dream_parser.add_argument("--workspace", required=True)
    dream_parser.add_argument("--apply", action="store_true")
    dream_parser.add_argument("--approve", action="store_true")
    dc_reg = commands.add_parser("dream-collector-register")
    dc_reg.add_argument("--workspace", required=True)
    dc_reg.add_argument("--name", required=True)
    dc_reg.add_argument("--arg", action="append", required=True)
    dc_reg.add_argument("--timeout-seconds", type=int, default=60)
    dc_reg.add_argument("--approve", action="store_true")
    dc_rm = commands.add_parser("dream-collector-remove")
    dc_rm.add_argument("--workspace", required=True)
    dc_rm.add_argument("--name", required=True)
    dc_rm.add_argument("--approve", action="store_true")
    dc_ls = commands.add_parser("dream-collector-list")
    dc_ls.add_argument("--workspace")
    setup = commands.add_parser("setup")
    setup.add_argument("workspace", nargs="?", default=None)
    setup.add_argument("--root", type=Path, default=None)
    setup.add_argument("--platform", choices=["android", "ios", "generic"], default=None)
    setup.add_argument(
        "--client",
        choices=["copilot", "vscode-copilot", "codex", "codex-hooks"],
        required=True,
        help="Target client: vscode-copilot / copilot (VS Code Copilot & Copilot CLI), codex, or codex-hooks",
    )
    setup.add_argument("--profile", type=Path)
    setup.add_argument("--local-first-readonly", action="store_true")
    setup.add_argument("--auto-dream-source", "--auto-dream", dest="auto_dream_source",
                       action="store_true", default=None)
    setup.add_argument("--no-auto-dream-source", dest="auto_dream_source",
                       action="store_false")
    setup.add_argument("--replace-existing", action="store_true")
    setup.add_argument("--interactive", action="store_true")
    setup.add_argument("--search-root", type=Path, action="append", default=None)
    setup.add_argument("--approve", action="store_true")
    ws_candidates = commands.add_parser("workspace-candidates")
    ws_candidates.add_argument("--cwd", type=Path, default=Path.cwd())
    ws_candidates.add_argument("--search-root", type=Path, action="append", default=None)
    ws_candidates.add_argument("--max-candidates", type=int, default=24)
    commands.add_parser("host-serve")
    commands.add_parser("host-status")
    commands.add_parser("host-stop")
    commands.add_parser("doctor")
    notify_cfg = commands.add_parser("notify-config")
    notify_cfg.add_argument("--webhook-file", type=Path)
    notify_cfg.add_argument("--webhook-stdin", action="store_true")
    notify_cfg.add_argument("--min-duration", type=int)
    notify_cfg.add_argument("--enable", dest="enabled", action="store_true", default=None)
    notify_cfg.add_argument("--disable", dest="enabled", action="store_false")
    notify_cfg.add_argument("--include-unregistered", dest="include_unregistered",
                            action="store_true", default=None)
    notify_cfg.add_argument("--registered-only", dest="include_unregistered",
                            action="store_false")
    notify_cfg.add_argument("--away-only", dest="away_only", action="store_true", default=None)
    notify_cfg.add_argument("--always-send", dest="away_only", action="store_false")
    notify_cfg.add_argument("--away-idle", type=int)
    notify_cfg.add_argument("--machine-name")
    notify_cfg.add_argument("--approve", action="store_true")
    commands.add_parser("notify-status")
    notify_test = commands.add_parser("notify-test")
    notify_test.add_argument("--approve", action="store_true")
    relay_cfg = commands.add_parser("relay-config")
    relay_cfg.add_argument("--webhook-stdin", action="store_true")
    relay_cfg.add_argument("--env-id")
    relay_cfg.add_argument("--flow-id")
    relay_cfg.add_argument("--min-duration", type=int)
    relay_cfg.add_argument("--poll-timeout", type=int)
    relay_cfg.add_argument("--away-only", dest="away_only", action="store_true", default=None)
    relay_cfg.add_argument("--always-send", dest="away_only", action="store_false")
    relay_cfg.add_argument("--away-idle", type=int)
    relay_cfg.add_argument("--machine-name")
    relay_cfg.add_argument("--enable", dest="enabled", action="store_true", default=None)
    relay_cfg.add_argument("--disable", dest="enabled", action="store_false")
    relay_cfg.add_argument("--auto-on-stop", dest="auto_on_stop", action="store_true", default=None)
    relay_cfg.add_argument("--manual-only", dest="auto_on_stop", action="store_false")
    relay_cfg.add_argument("--approve", action="store_true")
    commands.add_parser("relay-status")
    relay_reg = commands.add_parser("relay-register")
    relay_reg.add_argument("--session", required=True)
    relay_mark = commands.add_parser("relay-mark-codex")
    relay_mark.add_argument("--session", required=True)
    relay_mark.add_argument("--active", action="store_true")
    relay_send_cmd = commands.add_parser("relay-send")
    relay_send_cmd.add_argument("--session", required=True)
    relay_poll_cmd = commands.add_parser("relay-poll")
    relay_poll_cmd.add_argument("--run-id", required=True)
    relay_cancel_cmd = commands.add_parser("relay-cancel")
    relay_cancel_cmd.add_argument("--session")
    relay_cancel_cmd.add_argument("--run-id")
    inbox_cfg = commands.add_parser("inbox-config")
    inbox_cfg.add_argument("--reader-stdin", action="store_true")
    inbox_cfg.add_argument("--poll-seconds", type=int)
    inbox_cfg.add_argument("--default-cwd")
    inbox_cfg.add_argument("--machine-name")
    inbox_cfg.add_argument("--new-session-client", choices=["copilot", "codex"])
    inbox_cfg.add_argument("--allow-new-sessions", dest="allow_new_sessions",
                           action="store_true", default=None)
    inbox_cfg.add_argument("--no-new-sessions", dest="allow_new_sessions",
                           action="store_false")
    inbox_cfg.add_argument("--require-machine-tag", dest="require_machine_tag",
                           action="store_true", default=None)
    inbox_cfg.add_argument("--no-require-machine-tag", dest="require_machine_tag",
                           action="store_false")
    inbox_cfg.add_argument("--enable", dest="enabled", action="store_true", default=None)
    inbox_cfg.add_argument("--disable", dest="enabled", action="store_false")
    inbox_cfg.add_argument("--approve", action="store_true")
    commands.add_parser("inbox-status")
    commands.add_parser("inbox-poll")
    feishu_cfg = commands.add_parser("feishu-config")
    feishu_cfg.add_argument("--app-id")
    feishu_cfg.add_argument("--secret-stdin", action="store_true")
    enabled = feishu_cfg.add_mutually_exclusive_group()
    enabled.add_argument("--enable", dest="enabled", action="store_true", default=None)
    enabled.add_argument("--disable", dest="enabled", action="store_false")
    review = feishu_cfg.add_mutually_exclusive_group()
    review.add_argument("--auto-review", dest="approval_mode", action="store_const", const="auto_review")
    review.add_argument("--manual-review", dest="approval_mode", action="store_const", const="manual")
    feishu_cfg.add_argument("--approve", action="store_true")
    for action in ("feishu-pair", "feishu-unpair"):
        commands.add_parser(action).add_argument("--approve", action="store_true")
    commands.add_parser("feishu-status")
    commands.add_parser("feishu-start-if-enabled")
    for action in ("feishu-connect", "feishu-install-sdk"):
        commands.add_parser(action).add_argument("--approve", action="store_true")
    feishu_reply = commands.add_parser("feishu-reply")
    feishu_reply.add_argument("--session", required=True)
    feishu_reply.add_argument("--message-id", required=True)
    teams_net = commands.add_parser("teams-network")
    teams_net.add_argument("--allow-private-ip", dest="allow_private_network",
                           action="store_true", default=None)
    teams_net.add_argument("--auto-pause-private-ip", dest="allow_private_network",
                           action="store_false")
    teams_net.add_argument("--approve", action="store_true")
    inbox_claim_cmd = commands.add_parser("inbox-claim")
    inbox_claim_cmd.add_argument("--session", required=True)
    inbox_hb = commands.add_parser("inbox-heartbeat")
    inbox_hb.add_argument("--session", required=True)
    inbox_hb.add_argument("--client", default="copilot")
    inbox_hb.add_argument("--cwd", default="")
    inbox_hb.add_argument("--title", default="")
    inbox_hb.add_argument("--state", default="idle")
    inbox_hb.add_argument("--heartbeat-only", action="store_true")
    inbox_hb.add_argument("--feishu-capable", action="store_true")
    inbox_hb.add_argument("--unregister", action="store_true")
    preference = commands.add_parser("preference")
    preference.add_argument("id")
    preference.add_argument("--text", required=True)
    preference.add_argument("--kind", choices=["explicit", "inferred"], required=True)
    preference.add_argument("--expected-version", type=int, required=True)
    preference.add_argument("--workspace")
    preference.add_argument("--approve", action="store_true")
    context = commands.add_parser("context")
    context.add_argument("--cwd", type=Path, default=Path.cwd())
    context.add_argument("--query", default="")
    context.add_argument("--session", required=True)
    context.add_argument("--level", type=int, choices=[0, 1, 2, 3], default=2)
    context.add_argument("--node")
    context.add_argument("--revision")
    context.add_argument("--cursor", type=int, default=0)
    context.add_argument("--budget", type=int, default=6000)
    context_refresh = commands.add_parser("context-refresh")
    context_refresh.add_argument("--session", required=True)
    theme = commands.add_parser("define-theme")
    theme.add_argument("spec")
    theme.add_argument("--workspace", required=True)
    theme.add_argument("--expected-version", type=int)
    theme.add_argument("--strict-links", action="store_true")
    theme.add_argument("--approve", action="store_true")
    draft = commands.add_parser("lesson-draft", help="Prepare a private Memo draft without publication")
    draft.add_argument("--workspace", required=True)
    source = draft.add_mutually_exclusive_group(required=True)
    source.add_argument("--claim", help="ID of a published local runtime observation")
    source.add_argument("--review", help="Workspace-relative path to a summarized review JSON file")
    draft.add_argument("--output", type=Path, help="Write only the draft Memo to a new file outside Git")
    feedback = commands.add_parser("memo-feedback", help="Rate the version of a lesson you read locally")
    feedback.add_argument("memo")
    feedback.add_argument("--workspace", required=True)
    feedback.add_argument("--expected-version", type=int, required=True)
    feedback.add_argument("--rating", choices=RATINGS, required=True)
    feedback.add_argument("--approve", action="store_true")
    revise = commands.add_parser("memo-revise", help="Correct a lesson or enrich an existing memo")
    revise.add_argument("memo")
    revise.add_argument("--workspace", required=True)
    revise.add_argument("--expected-version", type=int, required=True)
    revise.add_argument("--basis", choices=["observed", "inferred"])
    for field in ("title", "when", "rule", "trap", "summary", "why", "transfer"):
        revise.add_argument("--" + field)
    revise.add_argument("--approve", action="store_true")
    memo_prop = commands.add_parser("memo-propose")
    memo_prop.add_argument("spec")
    memo_prop.add_argument("--expected-version", type=int, required=True)
    memo_prop.add_argument("--session", default="author")
    memo_prop.add_argument("--acquisition-tokens", type=int)
    memo_prop.add_argument("--approve", action="store_true")
    tok_rec = commands.add_parser("token-record")
    tok_rec.add_argument("--workspace", required=True)
    tok_rec.add_argument("--kind", choices=["memo", "claim", "solution"], required=True)
    tok_rec.add_argument("--subject", required=True)
    tok_rec.add_argument("--acquisition-tokens", type=int, required=True)
    tok_rec.add_argument("--injected-tokens", type=int)
    tok_rec.add_argument("--approve", action="store_true")
    for name in ("time-start", "time-pause"):
        timer = commands.add_parser(name)
        timer.add_argument("--workspace", required=True)
        timer.add_argument("--episode", required=True, help="One stable ID per issue, shared by cooperating agents")
        timer.add_argument("--lane", default="main")
    timing = commands.add_parser("time-record")
    timing.add_argument("role", choices=["baseline", "reuse"])
    timing.add_argument("--workspace", required=True)
    timing.add_argument("--episode", required=True)
    timing.add_argument("--kind", choices=["memo", "claim", "solution"], required=True)
    timing.add_argument("--subject", required=True)
    timing.add_argument("--version", required=True, type=int)
    timing.add_argument("--endpoint", choices=ENDPOINTS, required=True)
    timing.add_argument("--case", help="JSON file describing comparable conditions (parameters for contracts)")
    timing.add_argument("--estimate-seconds", type=int, help="Explicit estimate, never labeled measured")
    timing.add_argument("--run", help="Use this local successful production contract run as proof")
    timing.add_argument("--approve", action="store_true", help="Attest to the same outcome and complete active time")
    tsync = commands.add_parser("time-sync")
    tsync.add_argument("--workspace")
    memo_inv = commands.add_parser("memo-invalidate")
    memo_inv.add_argument("memo")
    memo_inv.add_argument("--workspace", required=True)
    memo_inv.add_argument("--version", type=int, required=True)
    memo_inv.add_argument("--state", choices=["stale", "conflicted", "superseded"], required=True)
    memo_inv.add_argument("--reason", required=True)
    memo_inv.add_argument("--approve", action="store_true")
    proposal = commands.add_parser("solution-propose")
    proposal.add_argument("spec")
    proposal.add_argument("--expected-version", type=int, required=True)
    proposal.add_argument("--approve", action="store_true")
    router = commands.add_parser("route")
    router.add_argument("--cwd", type=Path, default=Path.cwd())
    router.add_argument("--query", required=True)
    router.add_argument("--session", required=True)
    router.add_argument("--parameters")
    router.add_argument("--conditions")
    for name in ("solution-verify", "solution-execute"):
        execution = commands.add_parser(name)
        execution.add_argument("solution")
        execution.add_argument("--workspace", required=True)
        execution.add_argument("--session", required=True)
        execution.add_argument("--invocation", required=True)
        execution.add_argument("--parameters", required=True)
        execution.add_argument("--conditions", required=True)
        execution.add_argument("--approve", action="store_true")
        if name == "solution-execute":
            execution.add_argument("--time-episode", help="Settle this issue's time only on verified success")
    invalidation = commands.add_parser("solution-invalidate")
    invalidation.add_argument("solution")
    invalidation.add_argument("--workspace", required=True)
    invalidation.add_argument("--version", type=int, required=True)
    invalidation.add_argument("--state", choices=["stale", "conflicted", "superseded"], required=True)
    invalidation.add_argument("--approve", action="store_true")
    learn = commands.add_parser("repo-learn", help="Draft or start a bounded repository learning mission")
    learn.add_argument("mission")
    learn.add_argument("--workspace", required=True)
    learn.add_argument("--mode", choices=("agent", "background", "static", "gateway"),
                       help="Use the active agent by default, a dedicated CLI in background mode, "
                            "local rules in static mode, or a model gateway")
    learn.add_argument("--host", choices=("codex", "copilot"), default="codex",
                       help="Agent host for interactive or background learning (default codex)")
    learn.add_argument("--profile", help="Dedicated CLI login directory for --mode background")
    learn.add_argument("--model", help="Optional background CLI model name (default auto)")
    learn.add_argument("--goal", default="", help="Omit to explore architecture and open questions")
    learn.add_argument("--slot", help="Target one Periodic Table slot ID or 'next' to explore the highest-priority gap")
    learn.add_argument("--max-items", type=int, default=8)
    learn.add_argument("--max-seconds", type=int, default=120)
    learn.add_argument("--max-files", type=int, default=250)
    learn.add_argument("--max-bytes", type=int, default=16 * 1024 * 1024)
    learn.add_argument("--max-model-calls", type=int, default=0,
                       help="Required for background and gateway modes. Selects gateway if --mode is omitted")
    learn.add_argument("--max-spend-micro", type=int, default=0, help="Spending limit for gateway mode only")
    learn.add_argument("--checks", help="JSON array of predictions for registered validators")
    learn.add_argument("--share", action="store_true", help="Allow scoped reuse in future local sessions")
    learn.add_argument("--approve", action="store_true")
    learn.add_argument("--run", action="store_true", help="Start on the shared host after approval")
    learn.add_argument("--wait", action="store_true", help="Wait for the host to finish or pause")
    for name, help_text in (
        ("repo-claim", "Claim one approved step for the active agent. Keep the returned lease private"),
        ("repo-submit", "Submit a JSON object containing lease and report on standard input"),
    ):
        step = commands.add_parser(name, help=help_text, description=help_text)
        step.add_argument("mission")
        step.add_argument("--workspace", required=True)
        step.add_argument("--host", choices=("codex", "copilot"), default="codex")
    graph = commands.add_parser("repo-graph", help="Browse repository evidence or export an offline graph")
    graph.add_argument("--workspace", required=True)
    graph.add_argument("--goal", default="")
    graph.add_argument("--subject", help="Indexed symbol name or ID")
    graph.add_argument("--scope", help="Workspace-relative file or directory prefix for on-demand drilldown")
    graph.add_argument("--module", help="Declared module name or path to inspect its full dependency DAG")
    graph.add_argument("--limit", type=int, default=8)
    graph.add_argument("--html", type=Path)
    rsync = commands.add_parser("repo-sync", help="Incrementally index the full repository and materialize SQLite graph tables")
    rsync.add_argument("--workspace", required=True)
    rsync.add_argument("--scope", help="Optional workspace-relative subtree to sync")
    rsync.add_argument("--max-files", type=int, help="Optional cap on newly parsed files per pass")
    rsync.add_argument("--max-seconds", type=int, default=180)
    rsync.add_argument("--force", action="store_true", help="Force re-parse and graph materialization")
    rnorms = commands.add_parser("repo-norms", help="Query inherited repository architecture norms for target paths")
    rnorms.add_argument("--workspace", required=True)
    rnorms.add_argument("--path", nargs="*", default=[], help="Workspace-relative file or directory paths")
    rnorms.add_argument("--goal", default="")
    rnorms.add_argument("--limit", type=int, default=8)
    rprior = commands.add_parser("repo-prior", help="Non-parametric repo post-training: Module Priors & DPO Preference Pairs")
    rprior_sub = rprior.add_subparsers(dest="prior_action", required=True)
    rp_sync = rprior_sub.add_parser("sync", help="Incrementally synthesize module architectural priors")
    rp_sync.add_argument("--workspace", required=True)
    rp_sync.add_argument("--module")
    rp_sync.add_argument("--backfill-reviews", action="store_true")
    rp_sync.add_argument("--force", action="store_true")
    rp_show = rprior_sub.add_parser("show", help="Inspect one module's synthesized architectural prior card")
    rp_show.add_argument("--workspace", required=True)
    rp_show.add_argument("--module", required=True)
    rp_ing = rprior_sub.add_parser("ingest-pairs", help="Ingest llr.preference_pair_batch.v1 DPO contrast pairs")
    rp_ing.add_argument("--workspace", required=True)
    rp_ing.add_argument("--file", required=True, type=Path)
    rp_ing.add_argument("--approve", action="store_true", help="Mark explicitly human-approved preference pairs")
    rp_brief = rprior_sub.add_parser("brief", help="Build pre-coding Module Prior + In-Context DPO design brief")
    rp_brief.add_argument("--workspace", required=True)
    rp_brief.add_argument("--goal", default="")
    rp_brief.add_argument("--module")
    rp_brief.add_argument("--files", nargs="*", default=[])
    rp_brief.add_argument("--max-pairs", type=int, default=4)
    rp_brief.add_argument("--max-modules", type=int, default=2)
    rp_rec = rprior_sub.add_parser("reconcile", help="Verify DPO liveness, decay stale pairs, and scan rulepack promotion candidates")
    rp_rec.add_argument("--workspace", required=True)
    rp_rec.add_argument("--apply", action="store_true")
    rp_rec.add_argument("--approve", action="store_true")
    rp_rec.add_argument("--stale-evict-days", type=int, default=90)
    rp_rec.add_argument("--min-support-prs", type=int, default=3)
    rev_in = commands.add_parser("review-ingest", help="Ingest local completed review batch into companions & actionable feedback")
    rev_in.add_argument("--workspace", required=True)
    rev_in.add_argument("--file", required=True, type=Path)
    rev_in.add_argument("--format", choices=("canonical", "ado", "github"), default="canonical")
    rev_in.add_argument("--prefix", default="")
    rev_dist = commands.add_parser("review-distill", help="Cluster recurring actionable review lessons into Memo candidates")
    rev_dist.add_argument("--workspace", required=True)
    rev_dist.add_argument("--min-recurrence", type=int, default=1)
    rev_dist.add_argument("--limit", type=int, default=24)
    rev_eval = commands.add_parser("review-eval", help="Run temporal walk-forward convergence benchmark over completed reviews")
    rev_eval.add_argument("--workspace", required=True)
    rev_eval.add_argument("--file", required=True, type=Path)
    rev_eval.add_argument("--format", choices=("canonical", "ado", "github"), default="canonical")
    rev_eval.add_argument("--prefix", default="")
    rev_eval.add_argument("--split", type=int)
    rev_eval.add_argument("--cutoff")
    rev_aud = commands.add_parser("review-audit", help="Run zero-model pre-review readiness check on changed files")
    rev_aud.add_argument("--workspace", required=True)
    rev_aud.add_argument("--files", nargs="+", required=True)
    rev_aud.add_argument("--diff-file", type=Path)
    rev_prom = commands.add_parser("review-promote", help="Suggest Memo/review rules eligible for structural gate rulepacks")
    rev_prom.add_argument("--workspace", required=True)
    rev_prom.add_argument("--min-recurrence", type=int, default=1)
    rev_chk = commands.add_parser("review-checklist", help="Build unified falsifiable pre-submission adversarial checklist")
    rev_chk.add_argument("--workspace", required=True)
    rev_chk.add_argument("--files", nargs="+", required=True)
    rev_chk.add_argument("--diff-file", type=Path)
    rev_chk.add_argument("--cwd", type=Path)
    rev_chk.add_argument("--max-items", type=int, default=12)
    rev_ver = commands.add_parser("review-verify", help="Verify evidence-backed verdicts against a review checklist")
    rev_ver.add_argument("--checklist", required=True, type=Path)
    rev_ver.add_argument("--attestation", required=True, type=Path)
    rev_ver.add_argument("--diff-file", type=Path, help="Optional current diff file to reject stale post-edit attestations")
    review = commands.add_parser("repo-feedback")
    review.add_argument("finding")
    review.add_argument("--workspace", required=True)
    review.add_argument("--kind", required=True, choices=("correct", "exception", "adopted", "helpful"))
    review.add_argument("--note", required=True)
    review.add_argument("--path")
    review.add_argument("--line", type=int)
    mission = commands.add_parser("mission-create")
    mission.add_argument("spec")
    for name in ("mission-control", "mission-status", "mission-tick"):
        job = commands.add_parser(name)
        job.add_argument("mission")
        if name == "mission-control":
            job.add_argument("action", choices=["approve", "start", "pause", "resume", "cancel"])
            job.add_argument("--approve", action="store_true")
    retry = commands.add_parser("retry-milestone")
    retry.add_argument("event_id")
    probe = commands.add_parser("probe-android-node")
    probe.add_argument("--device", required=True)
    probe.add_argument("--app", required=True)
    probe.add_argument("--resource-id", required=True)
    probe.add_argument("--adb", default="adb")
    probe.add_argument("--approve", action="store_true")
    alias = commands.add_parser("register-alias")
    alias.add_argument("--workspace", required=True)
    alias.add_argument("--root", type=Path, required=True)
    alias.add_argument("--require-platform", action="store_true")
    alias.add_argument("--approve", action="store_true")
    debugger = commands.add_parser("import-debugger")
    debugger.add_argument("source", type=Path)
    debugger.add_argument("--workspace", required=True)
    debugger.add_argument("--session", required=True)
    debugger.add_argument("--task", required=True)
    debugger.add_argument("--title", required=True)
    debugger.add_argument("--approve", action="store_true")
    forgotten = commands.add_parser("forget-workspace")
    forgotten.add_argument("--workspace", required=True)
    forgotten.add_argument("--approve", action="store_true")
    pruned = commands.add_parser("prune-noise")
    pruned.add_argument("--approve", action="store_true")
    pruned.add_argument("--vacuum", action="store_true")
    policy = commands.add_parser("authorize-local")
    policy.add_argument("--workspace", action="append", default=[])
    policy.add_argument("--auto-dream-source", dest="auto_dream_source",
                        action="store_true", default=None)
    policy.add_argument("--no-auto-dream-source", dest="auto_dream_source",
                        action="store_false")
    policy.add_argument("--dream-interval", type=int)
    policy.add_argument("--approve", action="store_true")
    incoming = commands.add_parser("ingest")
    incoming.add_argument("event")
    states = commands.add_parser("task-status")
    states.add_argument("--task-run")
    states.add_argument("--workspace")
    projection = commands.add_parser("graph")
    projection.add_argument("--workspace", required=True)
    lookup = commands.add_parser("search")
    lookup.add_argument("--cwd", type=Path, default=Path.cwd())
    lookup.add_argument("--query", required=True)
    lookup.add_argument("--session", required=True)
    lookup.add_argument("--conditions")
    registration = commands.add_parser("register-runner")
    registration.add_argument("name")
    registration.add_argument("spec")
    registration.add_argument("--workspace", required=True)
    registration.add_argument("--approve", action="store_true")
    runner = commands.add_parser("run-validator")
    runner.add_argument("name")
    runner.add_argument("--workspace", required=True)
    runner.add_argument("--session", required=True)
    runner.add_argument("--task", required=True)
    runner.add_argument("--milestone", required=True)
    lifecycle = commands.add_parser("hook")
    lifecycle.add_argument("--client", choices=["copilot", "vscode-local", "codex-hooks"], required=True)
    lifecycle.add_argument("--event", required=True)
    installation = commands.add_parser("install-client")
    installation.add_argument(
        "client",
        choices=["copilot", "vscode-copilot", "codex", "codex-hooks"],
        help="Target client: vscode-copilot / copilot (VS Code Copilot & Copilot CLI), codex, or codex-hooks",
    )
    installation.add_argument("--runtime-root", type=Path, required=True)
    installation.add_argument("--profile", type=Path, required=True)
    installation.add_argument("--approve", action="store_true")
    commands.add_parser("mcp")
    notify = commands.add_parser("notify")
    notify.add_argument("payload")
    discovery = commands.add_parser("discover")
    discovery.add_argument("--cwd", type=Path, default=Path.cwd())
    discovery.add_argument("--session", required=True)
    discovery.add_argument("--platform", choices=["android", "ios", "generic"])
    register = commands.add_parser("register")
    register.add_argument("workspace")
    register.add_argument("--root", type=Path, required=True)
    register.add_argument("--platform", choices=["android", "ios", "generic"], required=True)
    register.add_argument("--authorize", action="store_true")
    register.add_argument("--auto-dream-source", "--auto-dream", dest="auto_dream_source",
                          action="store_true", default=None)
    register.add_argument("--no-auto-dream-source", dest="auto_dream_source",
                          action="store_false")
    register.add_argument("--approve", action="store_true")
    anchor = commands.add_parser("anchor")
    anchor.add_argument("workspace")
    anchor.add_argument("path")
    anchor.add_argument("--symbol", action="append")
    observe = commands.add_parser("observe")
    observe.add_argument("--workspace", required=True)
    observe.add_argument("--event", required=True)
    observe.add_argument("--conditions", required=True)
    observe.add_argument("--file", type=Path, required=True)
    observe.add_argument("--type", choices=["application/json", "application/xml", "image/png"],
                         required=True)
    propose = commands.add_parser("propose")
    propose.add_argument("spec")
    for name in ("verify", "accept"):
        command = commands.add_parser(name)
        command.add_argument("candidate")
        if name == "accept":
            command.add_argument("--expected-version", type=int, required=True)
            command.add_argument("--expected-revision", required=True,
                                 help="Use 'none' only for initial publication")
            command.add_argument("--approve", action="store_true")
    recall = commands.add_parser("recall")
    recall.add_argument("task")
    recall.add_argument("--session", required=True)
    refresh = commands.add_parser("refresh")
    refresh.add_argument("--session", required=True)
    commands.add_parser("questions")
    intake = commands.add_parser("import-graph")
    intake.add_argument("source", type=Path)
    intake.add_argument("--workspace", required=True)
    intake.add_argument("--node", action="append", required=True)
    intake.add_argument("--approve", action="store_true")
    cards = commands.add_parser("catalog")
    cards.add_argument("--workspace", required=True)
    portal = commands.add_parser("export-portal")
    portal.add_argument("--workspace", required=True)
    portal.add_argument("--output", type=Path, required=True)
    commands.add_parser("menubar-snapshot")
    commands.add_parser("menubar-time")
    mb_hits = commands.add_parser("menubar-hits")
    mb_hits.add_argument("--hours", type=int, default=24)
    for name in ("learning-home", "learning-open", "learning-explore", "learning-generate"):
        section = commands.add_parser(name)
        section.add_argument("--workspace", required=True)
        section.add_argument("--days", type=int, choices=(1, 7), default=1)
        if name == "learning-open":
            section.add_argument("--no-open", action="store_true")
        elif name == "learning-explore":
            section.add_argument("--subject")
        elif name == "learning-generate":
            section.add_argument("--approve", action="store_true")
    saved = commands.add_parser("learning-save", help="Save a reviewed host explanation to the local learning home")
    saved.add_argument("spec")
    saved.add_argument("--workspace", required=True)
    saved.add_argument("--approve", action="store_true")
    teacher = commands.add_parser("learning-model", help="Set a workspace's local Ollama model or disable it")
    teacher.add_argument("--workspace", required=True)
    group = teacher.add_mutually_exclusive_group(required=True)
    group.add_argument("--model")
    group.add_argument("--disable", action="store_true")
    teacher.add_argument("--port", type=int, default=11434)
    teacher.add_argument("--approve", action="store_true")
    digest_parser = commands.add_parser("learning-digest", help="Read lessons from the last 24 hours or 7 days")
    digest_parser.add_argument("--workspace", required=True)
    digest_parser.add_argument("--days", type=int, choices=(1, 7), default=1)
    mb_list = commands.add_parser("menubar-list")
    mb_list.add_argument("--days", type=int, choices=(1, 7))
    mb_list.add_argument("--kind", choices=["memo", "claim", "solution"], required=True)
    mb_item = commands.add_parser("menubar-item")
    mb_item.add_argument("--kind", choices=["memo", "claim", "solution", "candidate", "legacy"], required=True)
    mb_item.add_argument("--subject", required=True)
    mb_item.add_argument("--workspace")
    commands.add_parser("menubar-status")
    mb_start = commands.add_parser("menubar-start")
    mb_start.add_argument("--install-login-agent", action="store_true")
    mb_start.add_argument("--approve", action="store_true")
    mb_stop = commands.add_parser("menubar-stop")
    mb_stop.add_argument("--keep-autostart", action="store_true")
    mb_stop.add_argument("--uninstall-login-agent", action="store_true")
    mb_update = commands.add_parser("menubar-update")
    mb_update.add_argument("--repo", type=Path, default=None)
    mb_update.add_argument("--no-rebuild-menubar", action="store_true")
    mb_update.add_argument("--approve", action="store_true")
    mb_portal = commands.add_parser("menubar-open-portal")
    mb_portal.add_argument("--workspace")
    mb_portal.add_argument("--no-open", action="store_true")
    mb_ws_add = commands.add_parser("menubar-workspace-add")
    mb_ws_add.add_argument("--root", type=Path, action="append", required=True)
    mb_ws_add.add_argument("--approve", action="store_true")
    mb_ws_rm = commands.add_parser("menubar-workspace-remove")
    mb_ws_rm.add_argument("--workspace", required=True)
    mb_ws_rm.add_argument("--no-ignore-auto", action="store_true")
    mb_ws_rm.add_argument("--approve", action="store_true")
    sess_title = commands.add_parser("session-title")
    sess_title.add_argument("--session", required=True)
    sess_title.add_argument("--title", required=True)
    b_exp = commands.add_parser("bundle-export")
    b_exp.add_argument("--workspace")
    b_exp.add_argument("--output", type=Path)
    b_exp.add_argument("--include-runtime-claims", action="store_true")
    b_exp.add_argument("--machine-name")
    b_exp.add_argument("--approve", action="store_true")
    b_insp = commands.add_parser("bundle-inspect")
    b_insp.add_argument("bundle", type=Path)
    b_imp = commands.add_parser("bundle-import")
    b_imp.add_argument("bundle", type=Path)
    b_imp.add_argument("--workspace")
    b_imp.add_argument("--approve", action="store_true")
    b_conf = commands.add_parser("bundle-conflicts")
    b_conf.add_argument("--workspace")
    b_res = commands.add_parser("bundle-resolve")
    b_res.add_argument("conflict_id")
    b_res.add_argument("--choose", choices=["keep-local", "accept-remote"], required=True)
    b_res.add_argument("--approve", action="store_true")
    acceptance = commands.add_parser("acceptance-android")
    acceptance.add_argument("--workspace", required=True)
    acceptance.add_argument("--device", required=True)
    acceptance.add_argument("--app", required=True)
    acceptance.add_argument("--resource-id", required=True)
    acceptance.add_argument("--context", required=True)
    acceptance.add_argument("--output", type=Path, required=True)
    acceptance.add_argument("--approve", action="store_true")
    invalidate = commands.add_parser("invalidate")
    invalidate.add_argument("claim")
    invalidate.add_argument("--reason", required=True)
    invalidate.add_argument("--lifecycle", choices=["stale", "conflicted"], required=True)
    invalidate.add_argument("--expected-version", type=int, required=True)
    invalidate.add_argument("--expected-revision", required=True)
    invalidate.add_argument("--approve", action="store_true")
    recipe = commands.add_parser("run-android")
    recipe.add_argument("recipe")
    recipe.add_argument("--approve", action="store_true")
    recipe.add_argument("--session")
    recipe.add_argument("--task")
    packet = commands.add_parser("learning-packet")
    packet.add_argument("task")
    packet.add_argument("--question", required=True)
    for name in ("capture-android", "capture-ios"):
        capture = commands.add_parser(name)
        capture.add_argument("--workspace", required=True)
        capture.add_argument("--device", required=True)
        capture.add_argument("--app", required=True)
        capture.add_argument("--context", required=True)
        capture.add_argument("--approve", action="store_true")
    unlock = commands.add_parser("unlock-device")
    unlock.add_argument("device")
    unlock.add_argument("--approve", action="store_true")
    pplan = commands.add_parser("porting-plan")
    pplan.add_argument("spec")
    pplan.add_argument("--cwd", type=Path, default=Path.cwd())
    pplan.add_argument("--session", required=True)
    pplan.add_argument("--platform", choices=["android", "ios"])
    adiff = commands.add_parser("audit-diff")
    adiff.add_argument("--cwd", type=Path, default=Path.cwd())
    adiff.add_argument("--session", default="audit")
    adiff.add_argument("--base-ref")
    adiff.add_argument("--platform", choices=["android", "ios", "generic"])
    iaudit = commands.add_parser("impact-audit", help="V2 change-propagation audit (git co-change companions, interface decorators, temporal state hazards)")
    iaudit.add_argument("--cwd", type=Path, default=Path.cwd())
    iaudit.add_argument("--base-ref")
    iaudit.add_argument("--platform", choices=["android", "ios", "generic"])
    iaudit.add_argument("--refresh-companions", action="store_true")
    rp_set = commands.add_parser("rulepack-set")
    rp_set.add_argument("spec")
    rp_set.add_argument("--expected-version", type=int)
    rp_set.add_argument("--approve", action="store_true")
    rp_show = commands.add_parser("rulepack-show")
    rp_show.add_argument("--workspace")
    rp_show.add_argument("--effective", action="store_true")
    rp_show.add_argument("--include-disabled", action="store_true")
    rp_dis = commands.add_parser("rulepack-disable")
    rp_dis.add_argument("id")
    rp_dis.add_argument("--workspace", required=True)
    rp_dis.add_argument("--expected-version", type=int)
    rp_dis.add_argument("--approve", action="store_true")
    rp_cand = commands.add_parser("rulepack-candidates", help="Review, approve, or dismiss auto-proposed rulepack gate candidates")
    rp_cand_sub = rp_cand.add_subparsers(dest="cand_action", required=True)
    rpc_list = rp_cand_sub.add_parser("list")
    rpc_list.add_argument("--workspace", required=True)
    rpc_list.add_argument("--status", choices=["pending", "approved", "dismissed"])
    rpc_app = rp_cand_sub.add_parser("approve")
    rpc_app.add_argument("candidate_id")
    rpc_app.add_argument("--workspace", required=True)
    rpc_app.add_argument("--severity", choices=["WARN", "ERROR"])
    rpc_app.add_argument("--expected-spec-sha256")
    rpc_app.add_argument("--approve", action="store_true")
    rpc_dis = rp_cand_sub.add_parser("dismiss")
    rpc_dis.add_argument("candidate_id")
    rpc_dis.add_argument("--workspace", required=True)
    rpc_dis.add_argument("--approve", action="store_true")
    prc = commands.add_parser("pr-collector", help="Unattended incremental GitHub/ADO PR review -> DPO collector")
    prc_sub = prc.add_subparsers(dest="prc_action", required=True)
    prc_en = prc_sub.add_parser("enable")
    prc_en.add_argument("--workspace", required=True)
    prc_en.add_argument("--provider", choices=["github", "ado"])
    prc_en.add_argument("--path-prefix")
    prc_en.add_argument("--max-prs", type=int, default=15)
    prc_en.add_argument("--approve", action="store_true")
    prc_dis = prc_sub.add_parser("disable")
    prc_dis.add_argument("--workspace", required=True)
    prc_dis.add_argument("--provider", choices=["github", "ado"])
    prc_dis.add_argument("--approve", action="store_true")
    prc_st = prc_sub.add_parser("status")
    prc_st.add_argument("--workspace", required=True)
    prc_run = prc_sub.add_parser("run")
    prc_run.add_argument("--workspace", required=True)
    prc_run.add_argument("--provider", choices=["github", "ado"])
    prc_run.add_argument("--path-prefix")
    prc_run.add_argument("--max-prs", type=int, default=15)
    prc_run.add_argument("--max-seconds", type=int, default=65)
    prc_run.add_argument("--dry-run", action="store_true")
    prr = commands.add_parser("pr-retrospect", help="Self-PR rework watchlist & automatic retrospective loop")
    prr_sub = prr.add_subparsers(dest="prr_action", required=True)
    prr_w = prr_sub.add_parser("watch")
    prr_w.add_argument("--workspace", required=True)
    prr_w.add_argument("--pr", required=True, type=int)
    prr_w.add_argument("--repository", default="")
    prr_w.add_argument("--initial-sha", default="")
    prr_l = prr_sub.add_parser("list")
    prr_l.add_argument("--workspace", required=True)
    prr_l.add_argument("--status", choices=["OPEN_WATCHING", "MERGED_DISTILLED", "ABANDONED_CLOSED", "EXPIRED"])
    prr_r = prr_sub.add_parser("run")
    prr_r.add_argument("--workspace", required=True)
    prr_r.add_argument("--pr", type=int)
    prr_r.add_argument("--repository")
    prr_r.add_argument("--provider", choices=["github", "ado"])
    prr_r.add_argument("--path-prefix")
    prr_r.add_argument("--after-sha")
    prr_r.add_argument("--dry-run", action="store_true")
    atlas = commands.add_parser("repo-atlas", help="Repository Knowledge Periodic Table (slots, Repo Deltas & design blueprints)")
    atlas_sub = atlas.add_subparsers(dest="atlas_action", required=True)
    atlas_sync = atlas_sub.add_parser("sync")
    atlas_sync.add_argument("--workspace", required=True)
    atlas_sync.add_argument("--archetype", choices=["mobile_app_sdk", "backend_service", "web_frontend", "runtime_cli_library"])
    atlas_show = atlas_sub.add_parser("show")
    atlas_show.add_argument("--workspace", required=True)
    atlas_slot = atlas_sub.add_parser("slot")
    atlas_slot.add_argument("--workspace", required=True)
    atlas_slot.add_argument("--slot", required=True)
    atlas_bp = atlas_sub.add_parser("blueprint")
    atlas_bp.add_argument("--workspace", required=True)
    atlas_bp.add_argument("--goal", default="")
    atlas_bp.add_argument("--file", dest="files", action="append", default=[])
    atlas_bp.add_argument("--max-slots", type=int, default=5)
    atlas_next = atlas_sub.add_parser("next")
    atlas_next.add_argument("--workspace", required=True)
    atlas_next.add_argument("--slot", default="next")
    atlas_save = atlas_sub.add_parser("save")
    atlas_save.add_argument("--workspace", required=True)
    atlas_save.add_argument("--slot", required=True)
    atlas_save.add_argument("--file", required=True, type=Path)
    atlas_save.add_argument("--custom", action="store_true")
    atlas_verify = atlas_sub.add_parser("verify")
    atlas_verify.add_argument("--workspace", required=True)
    atlas_verify.add_argument("--slot", required=True)
    atlas_verify.add_argument("--claim")
    atlas_verify.add_argument("--solution")
    atlas_verify.add_argument("--runner")
    atlas_verify.add_argument("--session", default="atlas-verify")
    atlas_verify.add_argument("--task", default="slot-runtime-verify")
    atlas_verify.add_argument("--approve", action="store_true")
    atlas_attest = atlas_sub.add_parser("attest-runtime")
    atlas_attest.add_argument("--workspace", required=True)
    atlas_attest.add_argument("--slot", required=True)
    atlas_attest.add_argument("--kind", choices=[
        "gradle_unit_test", "robolectric_test", "android_app_runtime",
        "adb_probe", "cli_test", "ios_simulator_probe",
    ])
    atlas_attest.add_argument("--command", dest="probe_command")
    atlas_attest.add_argument("--summary")
    atlas_attest.add_argument("--exit-code", type=int, default=0)
    atlas_attest.add_argument("--passed", type=int, default=0)
    atlas_attest.add_argument("--duration-s", type=float, default=0.0)
    atlas_attest.add_argument("--git-head", default="")
    atlas_attest.add_argument("--env", default="")
    atlas_attest.add_argument("--excerpt", default="")
    atlas_attest.add_argument("--file", type=Path)
    atlas_attest.add_argument("--approve", action="store_true")
    atlas_bt = atlas_sub.add_parser("backtest")
    atlas_bt.add_argument("--workspace", required=True)
    atlas_al = atlas_sub.add_parser("auto-learn")
    atlas_al.add_argument("al_action", choices=["enable", "disable", "status"])
    atlas_al.add_argument("--workspace")
    atlas_al.add_argument("--all", dest="all_workspaces", action="store_true")
    atlas_al.add_argument("--mode", choices=["hybrid", "session_only", "background_only"], default="hybrid")
    atlas_al.add_argument("--slots-per-dream", type=int, default=1)
    atlas_al.add_argument("--approve", action="store_true")
    atlas_learn = atlas_sub.add_parser("learn")
    atlas_learn.add_argument("--workspace", required=True)
    atlas_learn.add_argument("--slot")
    atlas_learn.add_argument("--approve", action="store_true")
    atlas_open = atlas_sub.add_parser("open")
    atlas_open.add_argument("--workspace", required=True)
    atlas_open.add_argument("--output", type=Path)
    atlas_open.add_argument("--no-open", action="store_true")
    rloop = commands.add_parser("repo-loop", help="V3 autonomous progressive PR reinforcement loop & held-out merged-PR convergence benchmark")
    rloop_sub = rloop.add_subparsers(dest="loop_action", required=True)
    rl_st = rloop_sub.add_parser("status")
    rl_st.add_argument("--workspace", required=True)
    rl_tk = rloop_sub.add_parser("tick")
    rl_tk.add_argument("--workspace", required=True)
    rl_tk.add_argument("--max-studies", type=int, default=3)
    rl_tk.add_argument("--no-benchmark", action="store_true")
    rl_ss = rloop_sub.add_parser("study-save")
    rl_ss.add_argument("--workspace", required=True)
    rl_ss.add_argument("--pr", required=True)
    rl_ss.add_argument("--file", required=True, type=Path)
    rl_vl = rloop_sub.add_parser("verify-law")
    rl_vl.add_argument("--workspace", required=True)
    rl_vl.add_argument("--law", required=True)
    rl_vl.add_argument("--kind", choices=[
        "gradle_unit_test", "robolectric_test", "android_app_runtime",
        "adb_probe", "cli_test", "ios_simulator_probe", "audit_diff_gate",
    ], required=True)
    rl_vl.add_argument("--command", dest="probe_command", required=True)
    rl_vl.add_argument("--summary", required=True)
    rl_vl.add_argument("--passed", type=int, default=0)
    rl_vl.add_argument("--env", default="")
    rl_vl.add_argument("--git-head", default="")
    rl_vl.add_argument("--excerpt", default="")
    rl_vl.add_argument("--approve", action="store_true")
    rl_lw = rloop_sub.add_parser("laws")
    rl_lw.add_argument("--workspace", required=True)
    rl_lw.add_argument("--limit", type=int, default=50)
    rl_bm = rloop_sub.add_parser("benchmark")
    rl_bm.add_argument("--workspace", required=True)
    rl_bm.add_argument("--no-record", action="store_true")
    rl_fc = rloop_sub.add_parser("facets")
    rl_fc.add_argument("--workspace", required=True)
    rl_pf = rloop_sub.add_parser("prune-fp")
    rl_pf.add_argument("--workspace", required=True)
    rl_pf.add_argument("--dry-run", action="store_true")
    rl_pf.add_argument("--approve", action="store_true")
    rl_br = rloop_sub.add_parser("brief")
    rl_br.add_argument("--workspace", required=True)
    rl_br.add_argument("--facet", required=True)
    rl_br.add_argument("--max-laws", type=int, default=80)
    rl_cs = rloop_sub.add_parser("consolidate")
    rl_cs.add_argument("--workspace", required=True)
    rl_cs.add_argument("--facet", required=True)
    rl_cs.add_argument("--file", required=True, type=Path)
    rl_cs.add_argument("--no-memo", action="store_true")
    rl_cs.add_argument("--approve", action="store_true")
    rl_ev = rloop_sub.add_parser("evolve")
    rl_ev.add_argument("--workspace", required=True)
    rl_ev.add_argument("--max-studies", type=int, default=8)
    rl_ev.add_argument("--fetch-prs", action="store_true")
    rl_ev.add_argument("--max-prs", type=int, default=8)
    rl_ev.add_argument("--approve", action="store_true")
    rl_ac = rloop_sub.add_parser("auto-consolidate")
    rl_ac.add_argument("--workspace", required=True)
    rl_ac.add_argument("--facet", default=None)
    rl_ac.add_argument("--min-raw-laws", type=int, default=3)
    rl_ac.add_argument("--approve", action="store_true")
    rl_pc = rloop_sub.add_parser("probe-config")
    rl_pc.add_argument("--workspace", required=True)
    rl_pc.add_argument("--runner", choices=["auto", "gradle", "swift", "python", "go", "cargo", "npm"], default="auto")
    rl_pc.add_argument("--subdir", default="")
    rl_pc.add_argument("--extra-arg", action="append", default=[])
    rl_pc.add_argument("--block-module", action="append", default=[])
    rl_pc.add_argument("--timeout", type=int, default=180)
    rl_pc.add_argument("--disable", action="store_true")
    rl_pc.add_argument("--approve", action="store_true")
    rl_va = rloop_sub.add_parser("verify-auto")
    rl_va.add_argument("--workspace", required=True)
    rl_va.add_argument("--law", default=None)
    rl_va.add_argument("--approve", action="store_true")
    rl_ap = rloop_sub.add_parser("autopilot")
    rl_ap.add_argument("--workspace", required=True)
    rl_ap.add_argument("--max-prs", type=int, default=15)
    rl_ap.add_argument("--max-studies", type=int, default=15)
    rl_ap.add_argument("--max-consolidations", type=int, default=2)
    rl_ap.add_argument("--run-tests", action="store_true")
    rl_ap.add_argument("--max-runtime-probes", type=int, default=2)
    rl_ap.add_argument("--skip-static-sync", action="store_true")
    rl_ap.add_argument("--approve", action="store_true")
    return result


def dispatch(store: Store, args: argparse.Namespace) -> Any:
    if args.command in growth.COMMANDS:
        return growth.dispatch(store, args, read_json)
    if args.command == "init":
        return {"status": "ok", "home": str(store.home), "model_calls": 0}
    if args.command == "memory-policy":
        return configure_memory(store, args.workspace, args.kind, args.id, read_json(args.spec), args.approve)
    if args.command == "memory-health":
        return memory_health(store, args.workspace, args.kind, args.id, args.case_key)
    if args.command == "maintenance":
        return maintenance(store, args.workspace, args.limit, args.cursor)
    if args.command == "dream-pass":
        return dream_pass(store, args.workspace, args.apply, args.approve)
    if args.command == "dream-collector-register":
        return register_dream_collector(store, args.workspace, args.name,
                                        args.arg, args.timeout_seconds, args.approve)
    if args.command == "dream-collector-remove":
        return remove_dream_collector(store, args.workspace, args.name, args.approve)
    if args.command == "dream-collector-list":
        return list_dream_collectors(store, args.workspace)
    if args.command == "setup":
        return setup_client(store, args.workspace, args.root, args.platform, args.client,
                            args.profile, args.approve, args.local_first_readonly,
                            auto_dream_source=args.auto_dream_source,
                            replace_existing=args.replace_existing)
    if args.command == "workspace-candidates":
        return discover_workspace_candidates(
            store, cwd=args.cwd, search_roots=args.search_root,
            max_candidates=args.max_candidates,
        )
    if args.command == "doctor":
        return doctor(store)
    if args.command == "notify-config":
        url = getattr(args, "webhook_value", None)
        if url is None and args.webhook_file is not None:
            require(args.webhook_file.stat().st_size <= 8000, "Webhook file too large")
            url = args.webhook_file.read_text(encoding="utf-8").strip()
        if url is None:
            url = os.environ.get("LLR_TEAMS_WEBHOOK_URL")
        return configure_notifier(store, args.approve, url, args.min_duration,
                                  args.enabled, args.include_unregistered,
                                  args.away_only, args.away_idle, args.machine_name)
    if args.command == "notify-status":
        return notifier_status(store)
    if args.command == "notify-test":
        return send_test_notification(store, args.approve)
    if args.command == "relay-config":
        url = getattr(args, "webhook_value", None) or os.environ.get("LLR_TEAMS_RELAY_URL")
        return configure_relay(store, args.approve, url, args.env_id, args.flow_id,
                               args.enabled, args.auto_on_stop, args.min_duration,
                               args.poll_timeout, args.away_only, args.away_idle,
                               args.machine_name)
    if args.command == "relay-status":
        return relay_status(store)
    if args.command == "relay-mark-codex":
        return set_codex_remote_turn(store, args.session, args.active)
    if args.command == "relay-register":
        from .core import now
        with store.transaction():
            store.db.execute(
                "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("relay_session:" + args.session[:64], now()))
        return relay_status(store)
    if args.command == "relay-send":
        body = getattr(args, "relay_payload", None)
        if body is None:
            raw = sys.stdin.buffer.read(64_001)
            require(len(raw) <= 64_000, "Relay input too large")
            body = json.loads(raw)
        return send_interactive_relay(
            store, args.session, str(body.get("heading", "")),
            str(body.get("summary", "")), body.get("choices"),
            str(body.get("update_message", "✅ 已发回电脑当前 Session！")),
            turn_source=str(body.get("turn_source", "local")),
            elapsed_seconds=body.get("elapsed_seconds"),
            force=bool(body.get("force", False)))
    if args.command == "relay-poll":
        return poll_interactive_run(store, args.run_id)
    if args.command == "relay-cancel":
        return cancel_interactive_run(store, args.session, args.run_id)
    if args.command == "inbox-config":
        url = getattr(args, "reader_value", None) or os.environ.get("LLR_TEAMS_READER_URL")
        return configure_inbox(
            store, args.approve, url, args.enabled, args.poll_seconds,
            args.allow_new_sessions, args.new_session_client, args.default_cwd,
            args.machine_name, args.require_machine_tag,
        )
    if args.command == "inbox-status":
        return inbox_status(store)
    if args.command == "inbox-poll":
        return poll_proactive_inbox(store)
    if args.command == "feishu-config":
        from .feishu import configure_feishu
        return configure_feishu(store, args.approve, args.app_id, getattr(args, "secret", None),
                                args.enabled, args.approval_mode)
    if args.command == "feishu-pair":
        from .feishu import pair_feishu
        return pair_feishu(store, args.approve)
    if args.command == "feishu-unpair":
        from .feishu import unpair_feishu
        return unpair_feishu(store, args.approve)
    if args.command == "feishu-status":
        from .feishu import feishu_status
        return feishu_status(store)
    if args.command == "feishu-reply":
        from .feishu_sessions import reply
        body = getattr(args, "reply_payload", None)
        require(isinstance(body, dict) and isinstance(body.get("text"), str), "Expected Feishu reply text")
        return reply(store, args.session, args.message_id, body["text"])
    if args.command == "teams-network":
        return configure_teams_network(store, args.allow_private_network, args.approve)
    if args.command == "inbox-claim":
        return claim_proactive_message(store, args.session)
    if args.command == "inbox-heartbeat":
        if args.unregister:
            with store.transaction():
                store.db.execute("DELETE FROM live_sessions WHERE session=?", (args.session,))
            return {"session": args.session, "unregistered": True}
        register_live_session(store, args.session, args.client, args.cwd, args.title, args.state)
        if args.feishu_capable:
            from .feishu_sessions import heartbeat
            claimed = heartbeat(store, args.session, args.state == "idle" and not args.heartbeat_only)
            if claimed:
                return claimed
        if args.heartbeat_only:
            return {"status": "HEARTBEAT_OK"}
        return claim_proactive_message(store, args.session)
    if args.command == "context":
        return packet(store, args.cwd, args.query, args.session, args.level,
                      args.node, args.revision, args.cursor, args.budget)
    if args.command == "preference":
        return save_preference(store, args.id, args.text, args.kind,
                               args.expected_version, args.approve, args.workspace)
    if args.command == "context-refresh":
        return refresh_context(store, args.session)
    if args.command == "define-theme":
        return define_theme(store, args.workspace, read_json(args.spec), args.approve,
                            args.expected_version, args.strict_links)
    if args.command == "lesson-draft":
        from .core import require_private_location
        from .drafts import draft_from_claim, draft_from_review
        if args.claim is not None:
            preview = draft_from_claim(store, args.workspace, args.claim)
        else:
            root = Path(store.workspace(args.workspace)["root"])
            require(".." not in Path(args.review).parts, "Use a workspace-relative review path")
            review_path = workspace_file(root, args.review)
            preview = draft_from_review(store, args.workspace, read_json(str(review_path)))
        if args.output is not None:
            output = args.output.expanduser().absolute()
            require_private_location(output)
            with open(output, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
                json.dump(preview["memo"], handle, indent=2, ensure_ascii=False)
            preview["output"] = str(output)
        return preview
    if args.command == "memo-feedback":
        return record_feedback(store, args.workspace, args.memo, args.expected_version, args.rating, args.approve)
    if args.command == "memo-revise":
        edits = {key: getattr(args, key) for key in ("title", "when", "rule", "trap", "summary",
                                                     "why", "transfer", "basis") if getattr(args, key) is not None}
        return revise_memo(store, args.workspace, args.memo, args.expected_version, edits, args.approve)
    if args.command == "memo-propose":
        return propose_memo(store, read_json(args.spec), args.expected_version,
                            args.approve, args.session, args.acquisition_tokens)
    if args.command == "token-record":
        require(args.approve, "Explicit approval required to record token baseline")
        return record_token_baseline(
            store, args.workspace, args.kind, args.subject,
            args.acquisition_tokens, injected_tokens=args.injected_tokens, basis="measured",
        )
    if args.command in ("time-start", "time-pause"):
        return mark_time(store, args.workspace, args.episode, args.lane, args.command == "time-start")
    if args.command == "time-record":
        return record_time(store, args.workspace, args.episode, args.role, args.kind, args.subject, args.version,
                           args.endpoint, read_json(args.case) if args.case else {}, args.estimate_seconds,
                           args.approve, args.run)
    if args.command == "time-sync":
        return sync_hook_investigation_time(store, workspace=args.workspace)
    if args.command == "memo-invalidate":
        return invalidate_memo(store, args.workspace, args.memo, args.version,
                               args.state, args.reason, args.approve)
    if args.command == "solution-propose":
        return propose_solution(store, read_json(args.spec), args.expected_version, args.approve)
    if args.command == "route":
        return route(store, args.cwd, args.query, args.session,
                     read_json(args.parameters) if args.parameters else None,
                     read_json(args.conditions) if args.conditions else None)
    if args.command in ("solution-verify", "solution-execute"):
        return execute_solution(store, args.workspace, args.solution, args.session,
                                args.invocation, read_json(args.parameters), read_json(args.conditions),
                                args.command == "solution-verify", args.approve, getattr(args, "time_episode", None))
    if args.command == "solution-invalidate":
        return invalidate_solution(store, args.workspace, args.solution, args.version, args.state, args.approve)
    if args.command == "review-ingest":
        from .repo_reviews import normalize_pr_bundle
        from .review_distill import ingest_review_batch
        raw = read_json(args.file)
        batch = normalize_pr_bundle(raw, fmt=args.format, path_prefix=args.prefix)
        return ingest_review_batch(store, args.workspace, batch)
    if args.command == "review-distill":
        from .review_distill import distill_review_lessons
        return distill_review_lessons(store, args.workspace, min_recurrence=args.min_recurrence, limit=args.limit)
    if args.command == "review-eval":
        from .repo_reviews import normalize_pr_bundle
        from .review_distill import evaluate_walk_forward
        raw = read_json(args.file)
        batch = normalize_pr_bundle(raw, fmt=args.format, path_prefix=args.prefix)
        return evaluate_walk_forward(store, args.workspace, batch, split_index=args.split, cutoff=args.cutoff)
    if args.command == "review-audit":
        from .review_distill import audit_change_readiness
        diff_text = args.diff_file.read_text(encoding="utf-8", errors="replace") if args.diff_file else ""
        return audit_change_readiness(store, args.workspace, args.files, diff_text=diff_text)
    if args.command == "review-promote":
        from .review_distill import suggest_rulepack_promotions
        return suggest_rulepack_promotions(store, args.workspace, min_recurrence=args.min_recurrence)
    if args.command == "review-checklist":
        from .review_distill import build_review_checklist
        diff_text = args.diff_file.read_text(encoding="utf-8", errors="replace") if args.diff_file else ""
        return build_review_checklist(
            store, args.workspace, args.files, diff_text=diff_text,
            cwd=args.cwd, max_items=args.max_items,
        )
    if args.command == "review-verify":
        from .review_distill import verify_checklist_attestation
        current_diff = args.diff_file.read_text(encoding="utf-8", errors="replace") if args.diff_file else None
        return verify_checklist_attestation(
            read_json(args.checklist), read_json(args.attestation),
            current_diff_text=current_diff,
        )
    if args.command == "repo-prior":
        from .repo_post_training import (build_pre_coding_brief, ingest_preference_pairs,
                                         show_module_prior, synthesize_module_priors)
        if args.prior_action == "sync":
            return synthesize_module_priors(
                store, args.workspace, module=args.module,
                backfill_reviews=args.backfill_reviews, force=args.force,
            )
        if args.prior_action == "show":
            return show_module_prior(store, args.workspace, args.module)
        if args.prior_action == "ingest-pairs":
            return ingest_preference_pairs(store, args.workspace, read_json(args.file), approve=args.approve)
        if args.prior_action == "reconcile":
            from .dpo_metabolism import reconcile_dpo_lifecycle, synthesize_rulepack_candidates
            if args.apply:
                require(args.approve, "Applying DPO reconciliation requires explicit --approve")
            meta = reconcile_dpo_lifecycle(
                store, args.workspace, apply=args.apply, stale_evict_days=args.stale_evict_days,
            )
            promo = synthesize_rulepack_candidates(
                store, args.workspace, min_support_prs=args.min_support_prs, apply=args.apply,
            )
            return {
                "schema": "llr.dpo_reconcile.v1",
                "workspace": args.workspace,
                "metabolism": meta,
                "rulepack_promotion": promo,
                "model_calls": 0,
            }
        return build_pre_coding_brief(
            store, args.workspace, goal=args.goal, module=args.module,
            target_files=args.files, max_pairs=args.max_pairs, max_modules=args.max_modules,
        )
    if args.command in ("repo-learn", "repo-graph", "repo-sync", "repo-norms", "repo-feedback"):
        provider = learning_capabilities.require_capability(store, args.workspace, "repository")
        if args.command == "repo-norms":
            from .repo_norms import query_applicable_norms, sync_repo_norms
            if not store.db.execute("SELECT 1 FROM repo_norms WHERE workspace=? LIMIT 1", (args.workspace,)).fetchone():
                sync_repo_norms(store, args.workspace)
            norms = query_applicable_norms(store, args.workspace, args.path, goal=args.goal, limit=args.limit)
            return {"schema": "llr.repo_norms.v1", "workspace": args.workspace, "paths": args.path, "norms": norms}
        if args.command == "repo-sync":
            from .repo_full_graph import sync_repo
            return sync_repo(
                store, args.workspace, scope=args.scope, max_files=args.max_files,
                max_seconds=args.max_seconds, force=args.force,
            )
        if args.command == "repo-graph":
            extra = {}
            if args.scope:
                extra["scope"] = args.scope
            if getattr(args, "module", None):
                extra["module"] = args.module
            return provider.graph_view(store, args.workspace, args.goal, args.limit, args.subject,
                                       html=args.html, **extra)
        if args.command == "repo-feedback":
            return provider.feedback(store, args.workspace, args.finding, args.kind, args.note, args.path, args.line)
        require(not args.run or args.approve, "--run requires --approve")
        require(not args.wait or args.run, "--wait requires --run")
        checks = read_json(args.checks) if args.checks else []
        require(isinstance(checks, list), "--checks requires a JSON array")
        mission_goal = args.goal
        slot_packet = None
        if getattr(args, "slot", None):
            from .repo_atlas import pick_next_curriculum_slot
            slot_packet = pick_next_curriculum_slot(store, args.workspace, slot_id=args.slot)
            if slot_packet.get("status") == "READY" and not mission_goal:
                mission_goal = slot_packet["mission_goal"]
        spec = provider.mission_spec(
            args.workspace, args.mission, mission_goal, max_items=args.max_items,
            max_seconds=args.max_seconds, max_files=args.max_files, max_bytes=args.max_bytes,
            max_model_calls=args.max_model_calls, max_spend_micro=args.max_spend_micro,
            checks=checks, share=args.share, mode=args.mode, host=args.host,
            profile=args.profile, model=args.model)
        result = create_mission(store, spec)
        if args.approve:
            result = control(store, args.mission, "approve", True)
        if args.run:
            result = control(store, args.mission, "start")
        return result
    if args.command == "repo-claim":
        return claim_repo(store, args.workspace, args.host, args.mission)
    if args.command == "repo-submit":
        body = getattr(args, "repo_input", None)
        object_fields(body, {"lease", "report"})
        return submit_repo(store, args.workspace, args.host, args.mission, body["lease"], body["report"])
    if args.command == "mission-create":
        return create_mission(store, read_json(args.spec))
    if args.command == "mission-control":
        return control(store, args.mission, args.action, args.approve)
    if args.command == "mission-status":
        return mission_status(store, args.mission)
    if args.command == "mission-tick":
        return tick(store, args.mission)
    if args.command == "retry-milestone":
        return retry_milestone(store, args.event_id)
    if args.command == "probe-android-node":
        return android_node(args.device, args.app, args.resource_id, args.adb, args.approve)
    if args.command == "register-alias":
        return register_alias(store, args.workspace, args.root, args.require_platform, args.approve)
    if args.command == "import-debugger":
        return import_debugger_log(store, args.workspace, args.source, args.session, args.task,
                                   args.title, args.approve)
    if args.command == "forget-workspace":
        return forget_workspace(store, args.workspace, args.approve)
    if args.command == "prune-noise":
        return prune_noise(store, args.approve, args.vacuum)
    if args.command == "authorize-local":
        return authorize(store, args.workspace, args.approve,
                         args.auto_dream_source, args.dream_interval)
    if args.command == "ingest":
        return ingest(store, read_json(args.event))
    if args.command == "task-status":
        return status(store, args.task_run, args.workspace)
    if args.command == "graph":
        return graph(store, args.workspace)
    if args.command == "search":
        return search(store, args.cwd, args.query, args.session,
                      read_json(args.conditions) if args.conditions else None)
    if args.command == "register-runner":
        return register_runner(store, args.workspace, args.name, read_json(args.spec), args.approve)
    if args.command == "run-validator":
        return run_registered(store, args.workspace, args.name, args.session, args.task, args.milestone)
    if args.command == "hook":
        raw = sys.stdin.buffer.read(256_001)
        require(len(raw) <= 256_000, "Hook input too large")
        return hook(store, args.client, args.event, json.loads(raw))
    if args.command == "install-client":
        canonical_client = normalize_installer_client(args.client)
        installer = {"copilot": install_copilot, "codex": install_codex,
                     "codex-hooks": install_codex_hooks}[canonical_client]
        return installer(store, args.runtime_root, args.profile, args.approve)
    if args.command == "notify":
        return codex_notify(store, json.loads(args.payload))
    if args.command == "discover":
        return discover(store, args.cwd, args.session, args.platform)
    if args.command == "register":
        registered = store.register(args.workspace, args.root, args.platform)
        if args.authorize:
            auth = authorize(store, [args.workspace], args.approve,
                             auto_dream_source=args.auto_dream_source)
            registered = dict(registered, authorized=True,
                              authorized_workspaces=auth["workspaces"],
                              auto_dream_source=auth["auto_dream_source"])
        return registered
    if args.command == "anchor":
        scope = store.workspace(args.workspace)
        root = Path(scope["root"])
        path = workspace_file(root, args.path)
        item = {"path": args.path, "sha256": file_digest(path)}
        if args.symbol:
            item["symbols"] = list(dict.fromkeys(args.symbol))
            verify_anchor(root, item, require_exact=True)
        return item
    if args.command == "observe":
        require(args.file.stat().st_size <= MAX_EVIDENCE_BYTES, "Evidence too large")
        return store.observe(args.event, args.workspace, read_json(args.conditions),
                             args.file.read_bytes(), args.type)
    if args.command == "propose":
        return store.propose(read_json(args.spec))
    if args.command == "verify":
        return store.verify(store.candidate(args.candidate))
    if args.command == "porting-plan":
        doc = read_json(args.spec)
        return submit_porting_plan(
            store, args.cwd, args.session,
            doc["black_box_behaviors"], doc["local_precedents"], doc["stack_plan"],
            args.platform,
        )
    if args.command == "audit-diff":
        return audit_diff(store, args.cwd, session=args.session,
                          base_ref=args.base_ref, platform=args.platform)
    if args.command == "impact-audit":
        from .change_impact import audit_change_impact
        from .discovery import _git_toplevel, federated_workspaces
        from .structural_gates import _collect_git_diff, _parse_unified_diff
        resolved_cwd = args.cwd.expanduser().resolve()
        found = discover(store, resolved_cwd, "impact-audit", args.platform)
        ws = found["workspace"] if found.get("status") == "DISCOVERED" else None
        scope_ws = list(federated_workspaces(store, ws)) if ws else []
        ws_roots = [Path(store.workspace(w)["root"]).expanduser().resolve() for w in scope_ws] or [resolved_cwd]
        git_root = _git_toplevel(resolved_cwd)
        diff_text, used_ref = _collect_git_diff(git_root or resolved_cwd, args.base_ref)
        added_by_file = _parse_unified_diff(diff_text or "")
        out = audit_change_impact(
            store, scope_ws, added_by_file, git_root, ws_roots,
            refresh_companions=bool(args.refresh_companions),
        )
        out["base_ref"] = used_ref
        out["changed_files"] = len(added_by_file)
        return out
    if args.command == "rulepack-set":
        return set_rulepack(store, read_json(args.spec), args.approve,
                            expected_version=args.expected_version)
    if args.command == "rulepack-show":
        if args.effective:
            eff = load_effective_rulepack(store, args.workspace)
            return dict(eff, extra_stopwords=sorted(eff["extra_stopwords"]))
        return list_rulepacks(store, workspace=args.workspace,
                              include_disabled=args.include_disabled)
    if args.command == "rulepack-disable":
        return disable_rulepack(store, args.workspace, args.id, args.approve,
                                expected_version=args.expected_version)
    if args.command == "rulepack-candidates":
        from .dpo_metabolism import (approve_rulepack_candidate, dismiss_rulepack_candidate,
                                     list_rulepack_candidates)
        if args.cand_action == "list":
            return list_rulepack_candidates(store, args.workspace, status=args.status)
        if args.cand_action == "approve":
            return approve_rulepack_candidate(
                store, args.workspace, args.candidate_id, approve=args.approve,
                severity=args.severity, expected_spec_sha256=args.expected_spec_sha256,
            )
        return dismiss_rulepack_candidate(store, args.workspace, args.candidate_id, approve=args.approve)
    if args.command == "pr-collector":
        from .pr_distill_collector import (disable_pr_collector, enable_pr_collector,
                                           pr_collector_status, run_pr_collector)
        if args.prc_action == "enable":
            return enable_pr_collector(
                store, args.workspace, provider=args.provider, path_prefix=args.path_prefix,
                max_prs=args.max_prs, approve=args.approve,
            )
        if args.prc_action == "disable":
            return disable_pr_collector(store, args.workspace, provider=args.provider, approve=args.approve)
        if args.prc_action == "status":
            return pr_collector_status(store, args.workspace)
        return run_pr_collector(
            store, args.workspace, provider=args.provider, path_prefix=args.path_prefix,
            max_prs=args.max_prs, max_seconds=args.max_seconds, dry_run=args.dry_run,
        )
    if args.command == "pr-retrospect":
        from .pr_distill_collector import detect_pr_provider
        from .self_pr_retrospect import (list_self_pr_watchlist, retrospect_self_pr,
                                         sweep_self_pr_watchlist, watch_self_pull_request)
        if args.prr_action == "watch":
            ws_root = Path(store.workspace(args.workspace)["root"]).expanduser().resolve()
            meta = detect_pr_provider(ws_root)
            repo_key = args.repository or meta.get("repository_key") or meta.get("repo_slug") or args.workspace
            return watch_self_pull_request(
                store, args.workspace, repo_key, args.pr, initial_head_sha=args.initial_sha,
            )
        if args.prr_action == "list":
            return list_self_pr_watchlist(store, args.workspace, status=args.status)
        if args.pr is not None:
            return retrospect_self_pr(
                store, args.workspace, args.pr, repository=args.repository,
                provider=args.provider, path_prefix=args.path_prefix,
                after_sha=args.after_sha, dry_run=args.dry_run,
            )
        return sweep_self_pr_watchlist(store, args.workspace, dry_run=args.dry_run)
    if args.command == "repo-atlas":
        from .repo_atlas import (
            build_design_blueprint,
            pick_next_curriculum_slot,
            record_slot_exploration,
            record_slot_runtime_probe,
            run_pr_backtest_convergence,
            show_repo_atlas,
            show_repo_slot,
            sync_repo_atlas,
            verify_atlas_slot_runtime,
        )
        if args.atlas_action == "sync":
            return sync_repo_atlas(store, args.workspace, archetype=args.archetype)
        if args.atlas_action == "show":
            return show_repo_atlas(store, args.workspace)
        if args.atlas_action == "slot":
            return show_repo_slot(store, args.workspace, args.slot)
        if args.atlas_action == "next":
            return pick_next_curriculum_slot(store, args.workspace, slot_id=args.slot)
        if args.atlas_action == "blueprint":
            return build_design_blueprint(
                store, args.workspace, goal=args.goal, target_files=args.files, max_slots=args.max_slots,
            )
        if args.atlas_action == "verify":
            return verify_atlas_slot_runtime(
                store, args.workspace, args.slot,
                claim_id=args.claim, solution_id=args.solution, runner_name=args.runner,
                session=args.session, task=args.task, approve=args.approve,
            )
        if args.atlas_action == "attest-runtime":
            spec = read_json(args.file) if args.file else {}
            return record_slot_runtime_probe(
                store, args.workspace, args.slot,
                kind=str(args.kind or spec.get("kind") or ""),
                command=str(args.probe_command or spec.get("command") or ""),
                summary=str(args.summary or spec.get("summary") or ""),
                exit_code=int(spec.get("exit_code", args.exit_code)),
                passed_count=int(args.passed or spec.get("passed_count") or 0),
                duration_s=float(args.duration_s or spec.get("duration_s") or 0.0),
                git_head=str(args.git_head or spec.get("git_head") or ""),
                environment=str(args.env or spec.get("environment") or ""),
                evidence_excerpt=str(args.excerpt or spec.get("evidence_excerpt") or ""),
                approve=args.approve,
            )
        if args.atlas_action == "backtest":
            return run_pr_backtest_convergence(store, args.workspace)
        if args.atlas_action == "auto-learn":
            from .repo_atlas_learner import (
                atlas_auto_learn_status,
                configure_all_atlas_auto_learn,
                configure_atlas_auto_learn,
            )
            if args.all_workspaces or not args.workspace:
                require(args.all_workspaces, "Provide --workspace <id> or --all")
                if args.al_action == "status":
                    ws_ids = [r["id"] for r in store.db.execute("SELECT id FROM workspaces ORDER BY id").fetchall()]
                    items = [atlas_auto_learn_status(store, ws) for ws in ws_ids]
                    return {
                        "schema": "llr.repo_atlas_auto_learn_all.v1",
                        "enabled": any(i["enabled"] for i in items),
                        "enabled_count": sum(1 for i in items if i["enabled"]),
                        "total_workspaces": len(items),
                        "items": items,
                        "model_calls": 0,
                    }
                return configure_all_atlas_auto_learn(
                    store,
                    enabled=(args.al_action == "enable"),
                    mode=args.mode,
                    slots_per_dream=args.slots_per_dream,
                    approve=args.approve,
                )
            if args.al_action == "status":
                return atlas_auto_learn_status(store, args.workspace)
            return configure_atlas_auto_learn(
                store, args.workspace,
                enabled=(args.al_action == "enable"),
                mode=args.mode,
                slots_per_dream=args.slots_per_dream,
                approve=args.approve,
            )
        if args.atlas_action == "learn":
            from .repo_atlas_learner import auto_study_next_slot
            return auto_study_next_slot(
                store, args.workspace, slot_id=args.slot, approve=args.approve,
            )
        if args.atlas_action == "open":
            from .repo_atlas_page import export_repo_atlas_page
            return export_repo_atlas_page(
                store, args.workspace, output=args.output, open_browser=not args.no_open,
            )
        spec = read_json(args.file)
        return record_slot_exploration(
            store,
            args.workspace,
            args.slot,
            repo_delta=str(spec.get("repo_delta") or ""),
            why_special=str(spec.get("why_special") or ""),
            authoritative_seams=spec.get("authoritative_seams") or (),
            canonical_exemplars=spec.get("canonical_exemplars") or (),
            legacy_do_not_copy=spec.get("legacy_do_not_copy") or (),
            anchors=spec.get("anchors") or (),
            build_test_commands=spec.get("build_test_commands") or (),
            title=spec.get("title"),
            question=spec.get("question"),
            keywords=spec.get("keywords") or (),
            custom=bool(args.custom or spec.get("custom")),
        )
    if args.command == "repo-loop":
        from .repo_reinforce import (
            get_reinforcement_status,
            list_repo_laws,
            record_pr_case_study,
            run_autonomous_reinforcement_tick,
            run_held_out_pr_benchmark,
            verify_law_runtime,
        )
        if args.loop_action == "status":
            return get_reinforcement_status(store, args.workspace)
        if args.loop_action == "tick":
            return run_autonomous_reinforcement_tick(
                store, args.workspace,
                max_studies=args.max_studies,
                run_benchmark=not args.no_benchmark,
            )
        if args.loop_action == "laws":
            return list_repo_laws(store, args.workspace, limit=args.limit)
        if args.loop_action == "benchmark":
            return run_held_out_pr_benchmark(
                store, args.workspace, record_checkpoint=not args.no_record,
            )
        if args.loop_action in ("facets", "prune-fp", "brief", "consolidate", "evolve"):
            from .repo_consolidate import (
                commit_abstracted_principles,
                discover_engineering_facets,
                prepare_facet_consolidation_brief,
                prune_false_positive_laws,
                run_incremental_evolution_tick,
            )
            if args.loop_action == "facets":
                return discover_engineering_facets(store, args.workspace)
            if args.loop_action == "prune-fp":
                return prune_false_positive_laws(
                    store, args.workspace, apply=not args.dry_run, approve=args.approve,
                )
            if args.loop_action == "brief":
                return prepare_facet_consolidation_brief(
                    store, args.workspace, args.facet, max_raw_laws=args.max_laws,
                )
            if args.loop_action == "consolidate":
                payload = read_json(args.file)
                principles = payload.get("principles") if isinstance(payload, dict) else payload
                return commit_abstracted_principles(
                    store, args.workspace, args.facet, principles or (),
                    publish_memo=not args.no_memo, approve=args.approve,
                )
            return run_incremental_evolution_tick(
                store, args.workspace,
                max_studies=args.max_studies,
                fetch_prs=args.fetch_prs,
                max_prs=args.max_prs,
                approve=args.approve,
            )
        if args.loop_action == "auto-consolidate":
            from .repo_consolidate import auto_consolidate_next_facet
            return auto_consolidate_next_facet(
                store, args.workspace, facet_id=args.facet,
                min_raw_laws=args.min_raw_laws, approve=args.approve,
            )
        if args.loop_action in ("probe-config", "verify-auto", "autopilot"):
            from .repo_autopilot import (
                register_runtime_probe_profile,
                run_autonomous_repo_learn,
                run_hypothesis_runtime_probe,
            )
            if args.loop_action == "probe-config":
                return register_runtime_probe_profile(
                    store, args.workspace, enabled=not args.disable,
                    runner_kind=args.runner, subdir=args.subdir,
                    extra_args=args.extra_arg, blocked_modules=args.block_module,
                    timeout_seconds=args.timeout, approve=args.approve,
                )
            if args.loop_action == "verify-auto":
                return run_hypothesis_runtime_probe(
                    store, args.workspace, law_id=args.law, approve=args.approve,
                )
            return run_autonomous_repo_learn(
                store, args.workspace,
                max_prs=args.max_prs,
                max_studies=args.max_studies,
                max_consolidations=args.max_consolidations,
                run_tests=args.run_tests,
                max_runtime_probes=args.max_runtime_probes,
                skip_static_sync=args.skip_static_sync,
                approve=args.approve,
            )
        if args.loop_action == "verify-law":
            return verify_law_runtime(
                store, args.workspace, args.law,
                kind=args.kind, command=args.probe_command, summary=args.summary,
                passed_count=args.passed, environment=args.env, git_head=args.git_head,
                excerpt=args.excerpt, approve=args.approve,
            )
        spec = read_json(args.file)
        return record_pr_case_study(
            store, args.workspace, args.pr,
            what=str(spec.get("what") or ""),
            why_architecture=str(spec.get("why_architecture") or ""),
            valuable_comments=spec.get("valuable_comments") or (),
            candidate_laws=spec.get("candidate_laws") or (),
            title=str(spec.get("title") or ""),
            completed_at=str(spec.get("completed_at") or ""),
            touched_modules=spec.get("touched_modules") or (),
            touched_files=spec.get("touched_files") or (),
            source=str(spec.get("source") or "deep_study"),
        )
    if args.command == "accept":
        revision = None if args.expected_revision == "none" else args.expected_revision
        return store.accept(args.candidate, args.expected_version, revision, args.approve)
    if args.command == "recall":
        return store.recall(read_json(args.task), args.session)
    if args.command == "refresh":
        return store.refresh(args.session)
    if args.command == "questions":
        return store.questions()
    if args.command == "import-graph":
        return import_graph(store, args.workspace, args.source, args.node, args.approve)
    if args.command == "catalog":
        return catalog(store, args.workspace)
    if args.command == "export-portal":
        return export_portal(store, args.workspace, args.output)
    if args.command == "menubar-snapshot":
        return menubar_snapshot(store)
    if args.command == "menubar-time":
        return time_report(store)
    if args.command == "menubar-hits":
        return menubar_hits_detail(store, hours=args.hours)
    if args.command == "learning-save":
        from .teaching import save_explanation
        return save_explanation(store, args.workspace, read_json(args.spec), args.approve)
    if args.command == "learning-model":
        from .semantic import configure
        return configure(store, args.workspace, args.model, args.port, args.approve)
    if args.command == "learning-home":
        from .teaching import learning_home
        from .review import review_cards
        from .readiness import dream_status, reader_headline
        from .repo_post_training import repo_learning_digest
        view = learning_home(store, args.workspace, args.days)
        view["dream_status"] = dream_status(store, args.workspace)
        view["headline"] = reader_headline(view, view["dream_status"])
        view["review_cards"] = review_cards(store, args.workspace, view.get("review_queue", ()))
        repo_digest = repo_learning_digest(store, args.workspace, args.days)
        view["repo_learning"] = repo_digest
        recent_pairs_n = int(repo_digest["pillars"]["recent_pairs_count"])
        recent_prs_n = int(repo_digest["pillars"]["recent_prs_count"])
        if view["count"] == 0 and recent_pairs_n > 0:
            span = "今天" if args.days == 1 else "近 7 天"
            view["headline"] = f"{span}自动学到 {recent_pairs_n} 条 PR 评审对照（来自 {recent_prs_n} 个 PR）。"
        if args.days == 7:
            from .progress import growth_report, weekly_lines
            view["weekly_changes"].extend(weekly_lines(growth_report(store, args.workspace)))
        return view
    if args.command == "learning-open":
        from .teaching import open_learning
        return open_learning(store, args.workspace, args.days, not args.no_open)
    if args.command == "learning-explore":
        from .teaching import explore
        return explore(store, args.workspace, args.days, args.subject)
    if args.command == "learning-generate":
        from .teaching import generate
        return generate(store, args.workspace, args.days, args.approve)
    if args.command == "learning-digest":
        return learning_digest(store, args.workspace, args.days)
    if args.command == "menubar-list":
        return menubar_list(store, args.kind, days=args.days)
    if args.command == "menubar-item":
        return menubar_item_detail(store, args.kind, args.subject, workspace=args.workspace)
    if args.command == "menubar-status":
        return probe_menubar_running(store.home)
    if args.command == "menubar-start":
        return start_menubar(store.home, args.approve, install_login=args.install_login_agent)
    if args.command == "menubar-stop":
        return stop_menubar(store.home, disable_autostart=not args.keep_autostart,
                            uninstall_login=args.uninstall_login_agent)
    if args.command == "menubar-update":
        return update_noomesh(store.home, args.approve, repo_root=args.repo,
                              rebuild_menubar=not args.no_rebuild_menubar)
    if args.command == "menubar-open-portal":
        return open_live_portal(store, workspace=args.workspace, open_browser=not args.no_open)
    if args.command == "menubar-workspace-add":
        return menubar_add_workspaces(store, args.root, args.approve)
    if args.command == "menubar-workspace-remove":
        return menubar_remove_workspace(store, args.workspace, args.approve,
                                        ignore_auto=not args.no_ignore_auto)
    if args.command == "session-title":
        return set_session_display_title(store, args.session, args.title)
    if args.command == "bundle-export":
        return export_bundle(
            store, workspace=args.workspace, output=args.output,
            include_runtime_claims=args.include_runtime_claims,
            machine_name=args.machine_name, approve=args.approve,
        )
    if args.command == "bundle-inspect":
        return inspect_bundle(args.bundle)
    if args.command == "bundle-import":
        return import_bundle(store, args.bundle, target_workspace=args.workspace, approve=args.approve)
    if args.command == "bundle-conflicts":
        return list_conflicts(store, workspace=args.workspace)
    if args.command == "bundle-resolve":
        return resolve_conflict(store, args.conflict_id, args.choose, approve=args.approve)
    if args.command == "acceptance-android":
        return android_acceptance(store, args.workspace, args.device, args.app, args.resource_id,
                                  read_json(args.context), args.output, args.approve)
    if args.command == "invalidate":
        return store.invalidate(args.claim, args.reason, args.lifecycle, args.expected_version,
                                args.expected_revision, args.approve)
    if args.command == "run-android":
        if args.session:
            os.environ["LLR_SESSION"] = args.session
        if args.task:
            os.environ["LLR_TASK"] = args.task
        return run_android_recipe(store, read_json(args.recipe), args.approve)
    if args.command == "learning-packet":
        return store.learning_packet(read_json(args.task), args.question)
    if args.command == "capture-android":
        return android_capture(store, args.workspace, args.device, args.app,
                               read_json(args.context), args.approve)
    if args.command == "capture-ios":
        return ios_capture(store, args.workspace, args.device, args.app,
                           read_json(args.context), args.approve)
    if args.command == "unlock-device":
        return store.unlock_device(args.device, args.approve)
    raise RuntimeErrorBase("Unknown command")


def _await_codex_relay_via_ipc(home: Path, wait_spec: dict, base_output: dict) -> dict:
    from .host import call
    run_id = wait_spec["run_id"]
    session = wait_spec["session"]
    deadline = time.monotonic() + min(max(int(wait_spec.get("timeout_seconds", 1800)), 5), 3600)
    interrupted = False

    def _on_term(*_args):
        nonlocal interrupted
        interrupted = True

    old_term = signal.signal(signal.SIGTERM, _on_term)
    try:
        while time.monotonic() < deadline and not interrupted:
            polled = call(home, "command", {
                "argv": ["--home", str(home), "relay-poll", "--run-id", run_id]
            })
            if polled.get("status") != "RUNNING":
                if polled.get("status") == "REPLIED" and polled.get("should_continue") and polled.get("prompt"):
                    call(home, "command", {
                        "argv": ["--home", str(home), "relay-mark-codex", "--session", session, "--active"]
                    })
                    return {
                        "decision": "block",
                        "reason": polled["prompt"],
                        "systemMessage": "📱 Continuing Codex session from Teams reply",
                    }
                call(home, "command", {
                    "argv": ["--home", str(home), "relay-mark-codex", "--session", session]
                })
                return base_output
            time.sleep(min(2.0, max(0.2, deadline - time.monotonic())))
    except KeyboardInterrupt:
        interrupted = True
    finally:
        signal.signal(signal.SIGTERM, old_term)
    call(home, "command", {"argv": ["--home", str(home), "relay-cancel", "--run-id", run_id]})
    call(home, "command", {"argv": ["--home", str(home), "relay-mark-codex", "--session", session]})
    return base_output


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    arguments = list(argv) if argv is not None else sys.argv[1:]
    args = parser().parse_args(arguments)
    if os.environ.get("NOOMESH_DREAM_CHILD"):
        if args.command in ("hook", "notify"):
            print("{}")
            return 0
        return 1  # Teaching children have no runtime control plane.
    try:
        from .host import call, serve_host, ensure_host, stop_host
        if args.command == "host-serve":
            serve_host(args.home)
            return 0
        if args.command == "host-status":
            output = ensure_host(args.home)
        elif args.command == "host-stop":
            output = stop_host(args.home)
        elif args.command == "feishu-connect":
            from .feishu_connect import connect
            return connect(args.home, args.approve)
        elif args.command == "feishu-install-sdk":
            from .feishu_connect import install
            output = install(args.home, args.approve)
        elif args.command == "feishu-start-if-enabled":
            from .feishu import read_config
            output = (ensure_host(args.home) if read_config(args.home.expanduser()).get("enabled")
                      else {"status": "disabled"})
        elif args.command == "mcp":
            from .mcp import serve_bridge
            serve_bridge(args.home)
            return 0
        elif args.command == "bundle-inspect":
            output = inspect_bundle(args.bundle)
        elif args.command == "setup" and args.interactive:
            require(args.approve, "Explicit approval required to register a project and install client adapter")
            require(args.workspace is None and args.root is None and args.platform is None,
                    "Do not combine --interactive with explicit workspace/--root/--platform arguments")
            store = Store(args.home)
            try:
                discovery = discover_workspace_candidates(
                    store, cwd=Path.cwd(), search_roots=args.search_root,
                )
            finally:
                store.close()
            canonical_client = normalize_installer_client(args.client)
            selection = prompt_workspace_selections(
                discovery,
                default_auto_dream=args.auto_dream_source,
                client_label=CLIENT_DISPLAY_NAMES[canonical_client],
            )
            chosen = selection["workspaces"]
            setup_argv = ["--home", str(args.home), "setup"]
            if chosen:
                first = chosen[0]
                setup_argv.extend([
                    first["workspace"], "--root", first["root"], "--platform", first["platform"],
                ])
            setup_argv.extend(["--client", args.client, "--approve"])
            if args.profile is not None:
                setup_argv.extend(["--profile", str(args.profile)])
            if args.local_first_readonly:
                setup_argv.append("--local-first-readonly")
            if args.replace_existing:
                setup_argv.append("--replace-existing")
            if selection["auto_dream_source"] is True:
                setup_argv.append("--auto-dream-source")
            elif selection["auto_dream_source"] is False:
                setup_argv.append("--no-auto-dream-source")
            output = call(args.home, "command", {"argv": setup_argv})
            if isinstance(output, dict) and not output.get("error") and len(chosen) > 1:
                reg_list = list(output.get("registered_workspaces", []))
                auth_list = list(output.get("authorized_workspaces", []))
                for extra in chosen[1:]:
                    reg_argv = [
                        "--home", str(args.home), "register", extra["workspace"],
                        "--root", extra["root"], "--platform", extra["platform"],
                        "--authorize", "--approve",
                    ]
                    if selection["auto_dream_source"] is True:
                        reg_argv.append("--auto-dream-source")
                    elif selection["auto_dream_source"] is False:
                        reg_argv.append("--no-auto-dream-source")
                    reg_out = call(args.home, "command", {"argv": reg_argv})
                    if isinstance(reg_out, dict) and reg_out.get("error"):
                        output = reg_out
                        break
                    reg_list.append({
                        "workspace": reg_out["workspace"],
                        "root": reg_out["root"],
                        "platform": reg_out["platform"],
                    })
                    auth_list = list(reg_out.get("authorized_workspaces", auth_list))
                if not output.get("error"):
                    output["workspace"] = None
                    output["registered_workspaces"] = reg_list
                    output["authorized_workspaces"] = auth_list
            if isinstance(output, dict) and not output.get("error"):
                action_hint = output.get("post_install_action")
                if action_hint:
                    sys.stderr.write(f"\n[NooMesh] Next step: {action_hint}\n")
                    sys.stderr.flush()
        elif args.command in ("menubar-workspace-add", "menubar-workspace-remove"):
            from .menubar import probe_host_running
            if probe_host_running(args.home).get("online"):
                output = call(args.home, "command", {"argv": ["--home", str(args.home)] + arguments})
            else:
                store = Store(args.home)
                try:
                    output = dispatch(store, args)
                finally:
                    store.close()
        elif args.command in growth.COMMANDS or args.command in ("workspace-candidates", "teams-network",
                              "menubar-snapshot", "menubar-hits", "menubar-list", "menubar-item", "menubar-status",
                              "learning-digest", "memo-feedback", "lesson-draft", "learning-home",
                              "repo-graph", "repo-sync", "repo-norms", "repo-prior", "repo-feedback", "repo-atlas",
                              "review-ingest", "review-distill", "review-eval", "review-audit", "review-promote",
                              "review-checklist", "review-verify",
                              "learning-open", "learning-explore", "learning-generate", "learning-model", "learning-save",
                              "menubar-time", "time-start", "time-pause", "time-record",
                              "menubar-start", "menubar-stop", "menubar-update", "menubar-open-portal",
                              "session-title",
                              "bundle-export", "bundle-import", "bundle-conflicts", "bundle-resolve",
                              "rulepack-set", "rulepack-show", "rulepack-disable", "rulepack-candidates",
                              "pr-collector", "pr-retrospect"):
            store = Store(args.home)
            need_wake_host = False
            try:
                output = dispatch(store, args)
                if args.command == "teams-network" and args.allow_private_network is True:
                    from .inbox import load_inbox_config
                    icfg = load_inbox_config(store)
                    need_wake_host = bool(icfg and icfg.get("enabled", True))
            finally:
                store.close()
            if need_wake_host:
                ensure_host(args.home)
        else:
            if args.command == "repo-learn" and args.checks:
                # The shared host may have started in a different working directory.
                arguments = ["--checks=" + str(Path(args.checks).absolute()) if arg.startswith("--checks=")
                             else str(Path(args.checks).absolute()) if i and arguments[i-1] == "--checks"
                             else arg for i, arg in enumerate(arguments)]
            payload = {"argv": ["--home", str(args.home)] + arguments}
            if args.command == "hook":
                raw = sys.stdin.buffer.read(256_001)
                require(len(raw) <= 256_000, "Hook input too large")
                payload["hook_input"] = json.loads(raw)
            elif args.command in ("notify-config", "relay-config") and args.webhook_stdin:
                raw_url = sys.stdin.buffer.read(8001)
                require(len(raw_url) <= 8000, "Webhook URL input too large")
                payload["webhook_stdin"] = raw_url.decode("utf-8").strip()
            elif args.command == "inbox-config" and args.reader_stdin:
                raw_url = sys.stdin.buffer.read(8001)
                require(len(raw_url) <= 8000, "Reader URL input too large")
                payload["reader_stdin"] = raw_url.decode("utf-8").strip()
            elif args.command == "feishu-config" and args.secret_stdin:
                raw_secret = sys.stdin.buffer.read(515)
                require(len(raw_secret) <= 514 and raw_secret.isascii(), "Invalid Feishu App Secret")
                payload["feishu_secret"] = raw_secret.decode("ascii").strip()
            elif args.command == "feishu-reply":
                raw_body = sys.stdin.buffer.read(64_001)
                require(len(raw_body) <= 64_000, "Feishu reply too large")
                payload["feishu_reply"] = json.loads(raw_body)
            elif args.command == "relay-send":
                raw_body = sys.stdin.buffer.read(64_001)
                require(len(raw_body) <= 64_000, "Relay input too large")
                payload["relay_input"] = json.loads(raw_body)
            elif args.command == "repo-submit":
                raw_body = sys.stdin.buffer.read(32_001)
                require(len(raw_body) <= 32_000, "Repository submission too large")
                payload["repo_input"] = json.loads(raw_body)
            output = call(args.home, "command", payload)
            if args.command == "repo-learn" and args.wait:
                # Only the host ticks the queue. Polling the status keeps pause and cancel responsive.
                while output.get("state") == "RUNNING":
                    time.sleep(0.25)
                    output = call(args.home, "command", {"argv": ["--home", str(args.home),
                                                                  "mission-status", args.mission]})
                if output.get("state") not in ("COMPLETED", "WAITING_AGENT"):
                    output["status"] = "BLOCKED"
            if args.command == "hook" and isinstance(output, dict) and "_await_relay" in output:
                wait_spec = output.pop("_await_relay")
                output = _await_codex_relay_via_ipc(args.home, wait_spec, output)
        print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
        if isinstance(output, dict) and output.get("error"):
            return 1
        if isinstance(output, dict) and output.get("status") in (
                "BLOCKED", "NEEDS_INVESTIGATION", "NEEDS_INPUT", "NEEDS_EXPLORATION", "FAILED", "ITEM_TOO_LARGE"):
            return 2
        if isinstance(output, dict) and output.get("status") in ("AMBIGUOUS", "UNKNOWN_WORKSPACE"):
            return 2
        if isinstance(output, dict) and output.get("verdict") == "FAIL":
            return 2
        if isinstance(output, dict) and output.get("verdict") in ("INCONCLUSIVE", "PARTIAL"):
            return 2
        return 0
    except (RuntimeErrorBase, OSError, ValueError, sqlite3.Error, ET.ParseError,
            subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
