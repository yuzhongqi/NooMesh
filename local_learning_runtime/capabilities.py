"""Opt-in, workspace-scoped optional capability packs and low-noise discovery hints."""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .core import (RuntimeErrorBase, Store, canonical, identifier, now,
                   object_fields, require, require_private_location)
from .discovery import federated_workspaces
from .learning import privacy_key
from .privacy import sanitize

CAPABILITY_CATALOG: Dict[str, Dict[str, Any]] = {
    "cross-platform-porting": {
        "id": "cross-platform-porting",
        "name": "Cross-Platform Black-Box Porting",
        "title_zh": "跨端黑盒移植隔离",
        "summary": (
            "Isolates reference-platform source reading into a read-only subagent, maps local "
            "target-platform precedents, and enforces split prerequisite/feature stack plans."
        ),
        "summary_zh": (
            "用只读子代理提取参考端行为与协议表，隔离参考端源码避免架构污染，"
            "并强制先读目标端既有先例再拆栈落盘。"
        ),
        "mcp_tools": ["local_learning_porting_plan"],
        "pack_dir": "packs/cross-platform-porting",
    },
    "structural-diff-gates": {
        "id": "structural-diff-gates",
        "name": "Structural Diff Gates",
        "title_zh": "提交前结构门禁检查",
        "summary": (
            "Zero-model deterministic git-diff structural checks: PR scope budgets, state-reset "
            "completeness, and workspace-configured layer/gate/choke-point rules."
        ),
        "summary_zh": (
            "零模型确定性 git diff 检查：单 PR 体量预算、状态重置完备性，"
            "以及由工作区按需配置的自定义分层/门禁/收口规则。"
        ),
        "mcp_tools": ["local_learning_audit_diff"],
        "pack_dir": "packs/structural-diff-gates",
    },
}

CAPABILITY_IDS = tuple(CAPABILITY_CATALOG.keys())
_VALID_PLATFORMS = frozenset({"android", "ios", "web", "generic"})


def _capabilities_path(store: Store) -> Path:
    path = store.home / "capabilities.json"
    require_private_location(path)
    return path


def _load_registry(store: Store) -> Dict[str, Any]:
    path = _capabilities_path(store)
    if not path.is_file():
        return {"workspaces": {}, "hints": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"workspaces": {}, "hints": {}}
    if not isinstance(data, dict):
        return {"workspaces": {}, "hints": {}}
    workspaces = data.get("workspaces")
    hints = data.get("hints")
    return {
        "workspaces": workspaces if isinstance(workspaces, dict) else {},
        "hints": hints if isinstance(hints, dict) else {},
    }


def _save_registry(store: Store, registry: Dict[str, Any]) -> None:
    path = _capabilities_path(store)
    clean_ws = {
        ws: caps for ws, caps in sorted(registry.get("workspaces", {}).items())
        if isinstance(caps, dict) and caps
    }
    clean_hints = {
        ws: items for ws, items in sorted(registry.get("hints", {}).items())
        if isinstance(items, dict) and items
    }
    if not clean_ws and not clean_hints:
        if path.is_file():
            path.unlink()
        return
    payload = {"workspaces": clean_ws, "hints": clean_hints}
    path.write_text(canonical(payload), encoding="utf-8")
    path.chmod(0o600)


def validate_capability_id(capability: Any) -> str:
    require(isinstance(capability, str) and capability in CAPABILITY_CATALOG,
            f"Unknown capability '{capability}'; valid options: {', '.join(CAPABILITY_IDS)}")
    return capability


def _compile_regex(pattern: Any, label: str) -> None:
    require(isinstance(pattern, str) and 1 <= len(pattern) <= 400,
            f"{label} must be a regex string of 1-400 chars")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise RuntimeErrorBase(f"Invalid regex in {label}: {exc}") from exc


def _validate_str_list(value: Any, label: str, max_items: int = 32, max_len: int = 240) -> None:
    require(
        isinstance(value, list) and len(value) <= max_items
        and all(isinstance(x, str) and 1 <= len(x.strip()) <= max_len for x in value),
        f"{label} must be a list of at most {max_items} non-empty bounded strings",
    )


def validate_capability_config(capability: str, config: Any) -> Dict[str, Any]:
    validate_capability_id(capability)
    if config is None:
        return {}
    require(isinstance(config, dict), "Capability config must be a JSON object")
    require(len(canonical(config).encode("utf-8")) <= 64_000,
            "Capability config exceeds 64000 bytes")

    if capability == "cross-platform-porting":
        object_fields(
            config,
            set(),
            {
                "reference_platforms",
                "foreign_roots",
                "foreign_path_patterns",
                "foreign_leak_patterns",
                "target_extensions",
                "gate_label",
                "require_explicit_porting_intent",
                "extra_step_notes",
            },
        )
        if "reference_platforms" in config:
            refs = config["reference_platforms"]
            _validate_str_list(refs, "reference_platforms", max_items=8, max_len=32)
            require(all(p in _VALID_PLATFORMS for p in refs),
                    "reference_platforms items must be in android, ios, web, generic")
        if "foreign_roots" in config:
            _validate_str_list(config["foreign_roots"], "foreign_roots", max_items=16, max_len=500)
        if "foreign_path_patterns" in config:
            _validate_str_list(config["foreign_path_patterns"], "foreign_path_patterns", max_items=24, max_len=200)
        if "foreign_leak_patterns" in config:
            _validate_str_list(config["foreign_leak_patterns"], "foreign_leak_patterns", max_items=24, max_len=300)
            for idx, pat in enumerate(config["foreign_leak_patterns"]):
                _compile_regex(pat, f"foreign_leak_patterns[{idx}]")
        if "target_extensions" in config:
            _validate_str_list(config["target_extensions"], "target_extensions", max_items=16, max_len=32)
        if "gate_label" in config:
            require(isinstance(config["gate_label"], str) and 1 <= len(config["gate_label"].strip()) <= 120,
                    "gate_label must be 1-120 chars")
        if "require_explicit_porting_intent" in config:
            require(type(config["require_explicit_porting_intent"]) is bool,
                    "require_explicit_porting_intent must be boolean")
        if "extra_step_notes" in config:
            _validate_str_list(config["extra_step_notes"], "extra_step_notes", max_items=6, max_len=400)
        return dict(config)

    if capability == "structural-diff-gates":
        object_fields(
            config,
            set(),
            {
                "max_prod_files",
                "max_total_files",
                "stacked_base_markers",
                "min_layers_for_split",
                "layer_rules",
                "reset_methods",
                "survivor_tag",
                "default_survivors",
                "state_reset_extensions",
                "single_owner_rules",
                "composite_eligibility_rules",
                "forbidden_pattern_rules",
                "scattered_guard_rules",
                "external_checker",
            },
        )
        if "max_prod_files" in config:
            require(type(config["max_prod_files"]) is int and 1 <= config["max_prod_files"] <= 500,
                    "max_prod_files must be an int between 1 and 500")
        if "max_total_files" in config:
            require(type(config["max_total_files"]) is int and 1 <= config["max_total_files"] <= 1000,
                    "max_total_files must be an int between 1 and 1000")
        if "min_layers_for_split" in config:
            require(type(config["min_layers_for_split"]) is int and 2 <= config["min_layers_for_split"] <= 10,
                    "min_layers_for_split must be an int between 2 and 10")
        if "stacked_base_markers" in config:
            _validate_str_list(config["stacked_base_markers"], "stacked_base_markers", max_items=16, max_len=80)
        if "layer_rules" in config:
            lrules = config["layer_rules"]
            require(isinstance(lrules, dict) and len(lrules) <= 16,
                    "layer_rules must be a mapping of up to 16 layer names")
            for lname, patterns in lrules.items():
                identifier(lname, "layer_rules key")
                _validate_str_list(patterns, f"layer_rules[{lname}]", max_items=16, max_len=200)
        if "reset_methods" in config:
            _validate_str_list(config["reset_methods"], "reset_methods", max_items=16, max_len=100)
        if "survivor_tag" in config:
            require(isinstance(config["survivor_tag"], str) and 1 <= len(config["survivor_tag"].strip()) <= 80,
                    "survivor_tag must be 1-80 chars")
        if "default_survivors" in config:
            _validate_str_list(config["default_survivors"], "default_survivors", max_items=32, max_len=100)
        if "state_reset_extensions" in config:
            _validate_str_list(config["state_reset_extensions"], "state_reset_extensions", max_items=12, max_len=20)
        if "single_owner_rules" in config:
            rules = config["single_owner_rules"]
            require(isinstance(rules, list) and len(rules) <= 16, "single_owner_rules max 16 entries")
            for idx, r in enumerate(rules):
                object_fields(
                    r,
                    {"symbol_regex"},
                    {"symbol_prefix", "exempt_files", "forbidden_path_substrings",
                     "forbidden_message", "multi_module_message"},
                )
                _compile_regex(r["symbol_regex"], f"single_owner_rules[{idx}].symbol_regex")
                if "exempt_files" in r:
                    _validate_str_list(r["exempt_files"], f"single_owner_rules[{idx}].exempt_files")
                if "forbidden_path_substrings" in r:
                    _validate_str_list(r["forbidden_path_substrings"],
                                       f"single_owner_rules[{idx}].forbidden_path_substrings")
        if "composite_eligibility_rules" in config:
            rules = config["composite_eligibility_rules"]
            require(isinstance(rules, list) and len(rules) <= 16, "composite_eligibility_rules max 16 entries")
            for idx, r in enumerate(rules):
                object_fields(
                    r,
                    {"declaration_globs", "declaration_regex", "raw_read_regex", "replacement_template"},
                    {"target_file_suffixes", "exempt_name_contains", "search_subdirs"},
                )
                _validate_str_list(r["declaration_globs"], f"composite_eligibility_rules[{idx}].declaration_globs")
                _compile_regex(r["declaration_regex"], f"composite_eligibility_rules[{idx}].declaration_regex")
                _compile_regex(r["raw_read_regex"], f"composite_eligibility_rules[{idx}].raw_read_regex")
                require(isinstance(r["replacement_template"], str) and 1 <= len(r["replacement_template"]) <= 200,
                        f"composite_eligibility_rules[{idx}].replacement_template must be 1-200 chars")
                if "target_file_suffixes" in r:
                    _validate_str_list(r["target_file_suffixes"],
                                       f"composite_eligibility_rules[{idx}].target_file_suffixes")
                if "exempt_name_contains" in r:
                    _validate_str_list(r["exempt_name_contains"],
                                       f"composite_eligibility_rules[{idx}].exempt_name_contains")
                if "search_subdirs" in r:
                    _validate_str_list(r["search_subdirs"],
                                       f"composite_eligibility_rules[{idx}].search_subdirs")
        if "forbidden_pattern_rules" in config:
            rules = config["forbidden_pattern_rules"]
            require(isinstance(rules, list) and len(rules) <= 32, "forbidden_pattern_rules max 32 entries")
            for idx, r in enumerate(rules):
                object_fields(
                    r,
                    {"subrule", "path_includes", "regex", "message"},
                    {"severity", "extensions"},
                )
                identifier(r["subrule"], f"forbidden_pattern_rules[{idx}].subrule")
                _validate_str_list(r["path_includes"], f"forbidden_pattern_rules[{idx}].path_includes")
                _compile_regex(r["regex"], f"forbidden_pattern_rules[{idx}].regex")
                require(isinstance(r["message"], str) and 1 <= len(r["message"]) <= 500,
                        f"forbidden_pattern_rules[{idx}].message must be 1-500 chars")
                if "severity" in r:
                    require(r["severity"] in ("ERROR", "WARN"), "severity must be ERROR or WARN")
                if "extensions" in r:
                    _validate_str_list(r["extensions"], f"forbidden_pattern_rules[{idx}].extensions")
        if "scattered_guard_rules" in config:
            rules = config["scattered_guard_rules"]
            require(isinstance(rules, list) and len(rules) <= 16, "scattered_guard_rules max 16 entries")
            for idx, r in enumerate(rules):
                object_fields(
                    r,
                    {"caller_file_suffixes", "guard_call_regex"},
                    {"subrule", "min_files", "severity", "message"},
                )
                _validate_str_list(r["caller_file_suffixes"],
                                   f"scattered_guard_rules[{idx}].caller_file_suffixes")
                _compile_regex(r["guard_call_regex"], f"scattered_guard_rules[{idx}].guard_call_regex")
                if "min_files" in r:
                    require(type(r["min_files"]) is int and 2 <= r["min_files"] <= 20,
                            "min_files must be int 2..20")
                if "severity" in r:
                    require(r["severity"] in ("ERROR", "WARN"), "severity must be ERROR or WARN")
        if "external_checker" in config:
            ext = config["external_checker"]
            object_fields(ext, {"argv"}, {"timeout_seconds"})
            argv = ext["argv"]
            require(
                isinstance(argv, list) and 1 <= len(argv) <= 24
                and all(isinstance(x, str) and 0 < len(x) <= 512 for x in argv),
                "external_checker.argv must be 1-24 non-empty bounded strings",
            )
            exe = Path(argv[0])
            require(exe.is_absolute() and exe.is_file(),
                    "external_checker executable must be an existing absolute file path")
            tsec = ext.get("timeout_seconds", 30)
            require(type(tsec) is int and 5 <= tsec <= 90,
                    "external_checker.timeout_seconds must be an integer between 5 and 90")
        return dict(config)

    raise RuntimeErrorBase("Unhandled capability ID")


def enable_capability(
    store: Store,
    workspace: str,
    capability: str,
    config: Optional[Dict[str, Any]] = None,
    source: str = "manual",
    approve: bool = False,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to enable an optional workspace capability")
    store.workspace(workspace)
    validate_capability_id(capability)
    require(source in ("manual", "setup", "bundle", "hud"), "Invalid capability activation source")
    validated_cfg = validate_capability_config(capability, config)
    safe_cfg, redactions = sanitize(validated_cfg, privacy_key(store))
    require(not redactions, "Capability config cannot embed secrets or private credentials")

    registry = _load_registry(store)
    ws_caps = registry["workspaces"].setdefault(workspace, {})
    existing = ws_caps.get(capability)
    if config is None and isinstance(existing, dict) and isinstance(existing.get("config"), dict):
        safe_cfg = existing["config"]
    ts = now()
    record = {
        "enabled": True,
        "config": safe_cfg,
        "source": source,
        "updated_at": ts,
    }
    ws_caps[capability] = record

    ws_hints = registry["hints"].get(workspace)
    if isinstance(ws_hints, dict) and capability in ws_hints:
        ws_hints[capability]["status"] = "ACCEPTED"
        ws_hints[capability]["updated_at"] = ts

    _save_registry(store, registry)
    return {
        "status": "CAPABILITY_ENABLED",
        "workspace": workspace,
        "capability": capability,
        "meta": CAPABILITY_CATALOG[capability],
        "entry": record,
    }


def disable_capability(
    store: Store,
    workspace: str,
    capability: str,
    approve: bool = False,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to disable a workspace capability")
    store.workspace(workspace)
    validate_capability_id(capability)
    registry = _load_registry(store)
    ws_caps = registry["workspaces"].get(workspace, {})
    existed = capability in ws_caps and bool(ws_caps[capability].get("enabled"))

    sibling_enabled = False
    for sib in federated_workspaces(store, workspace):
        if sib == workspace:
            continue
        sib_entry = registry["workspaces"].get(sib, {}).get(capability)
        if isinstance(sib_entry, dict) and sib_entry.get("enabled") is True:
            sibling_enabled = True
            break

    if sibling_enabled:
        registry["workspaces"].setdefault(workspace, {})[capability] = {
            "enabled": False,
            "config": {},
            "source": "manual",
            "updated_at": now(),
        }
    elif workspace in registry["workspaces"]:
        registry["workspaces"][workspace].pop(capability, None)

    _save_registry(store, registry)
    return {
        "status": "CAPABILITY_DISABLED" if (existed or sibling_enabled) else "NOT_ENABLED",
        "workspace": workspace,
        "capability": capability,
    }


def get_capability_config(
    store: Store,
    workspace: str,
    capability: str,
    check_federated: bool = True,
) -> Optional[Dict[str, Any]]:
    validate_capability_id(capability)
    registry = _load_registry(store)
    ws_entry = registry["workspaces"].get(workspace, {}).get(capability)
    if isinstance(ws_entry, dict):
        if ws_entry.get("enabled") is False:
            return None
        if ws_entry.get("enabled") is True:
            cfg = ws_entry.get("config")
            return dict(cfg) if isinstance(cfg, dict) else {}
    if not check_federated:
        return None
    try:
        scope = federated_workspaces(store, workspace)
    except RuntimeErrorBase:
        return None
    for sib in scope:
        if sib == workspace:
            continue
        sib_entry = registry["workspaces"].get(sib, {}).get(capability)
        if isinstance(sib_entry, dict) and sib_entry.get("enabled") is True:
            cfg = sib_entry.get("config")
            return dict(cfg) if isinstance(cfg, dict) else {}
    return None


def is_capability_enabled(
    store: Store,
    workspace: str,
    capability: str,
    check_federated: bool = True,
) -> bool:
    return get_capability_config(store, workspace, capability, check_federated=check_federated) is not None


def any_workspace_has_capability(store: Store, capability: str) -> bool:
    validate_capability_id(capability)
    registry = _load_registry(store)
    registered = {row["id"] for row in store.db.execute("SELECT id FROM workspaces")}
    for ws_id, caps in registry["workspaces"].items():
        if ws_id not in registered or not isinstance(caps, dict):
            continue
        entry = caps.get(capability)
        if isinstance(entry, dict) and entry.get("enabled") is True:
            return True
    return False


def enabled_capability_ids(
    store: Store,
    workspace: str,
    check_federated: bool = False,
) -> List[str]:
    return [
        cap_id for cap_id in CAPABILITY_IDS
        if is_capability_enabled(store, workspace, cap_id, check_federated=check_federated)
    ]


def record_capability_hint(
    store: Store,
    workspace: str,
    capability: str,
    source: str,
    reason: str,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    store.workspace(workspace)
    validate_capability_id(capability)
    require(source in ("behavior", "bundle", "setup"), "Invalid hint source")
    require(isinstance(reason, str) and 1 <= len(reason.strip()) <= 400, "Hint reason must be 1-400 chars")
    if is_capability_enabled(store, workspace, capability, check_federated=True):
        return {"recorded": False, "status": "ALREADY_ENABLED", "workspace": workspace, "capability": capability}

    registry = _load_registry(store)
    ws_hints = registry["hints"].setdefault(workspace, {})
    existing = ws_hints.get(capability)
    if isinstance(existing, dict) and existing.get("status") in ("DISMISSED", "ACCEPTED"):
        return {
            "recorded": False,
            "status": str(existing["status"]),
            "workspace": workspace,
            "capability": capability,
        }
    ts = now()
    if isinstance(existing, dict) and existing.get("status") == "PENDING":
        existing["updated_at"] = ts
        _save_registry(store, registry)
        return {"recorded": False, "status": "ALREADY_PENDING", "workspace": workspace, "capability": capability}

    safe_evidence, _ = sanitize(evidence or {}, privacy_key(store))
    hint_record = {
        "status": "PENDING",
        "source": source,
        "reason": reason.strip(),
        "evidence": safe_evidence if isinstance(safe_evidence, dict) else {},
        "created_at": ts,
        "updated_at": ts,
    }
    ws_hints[capability] = hint_record
    _save_registry(store, registry)
    return {"recorded": True, "status": "PENDING", "workspace": workspace, "capability": capability, "hint": hint_record}


def dismiss_capability_hint(
    store: Store,
    workspace: str,
    capability: str,
    approve: bool = False,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to dismiss a capability recommendation")
    store.workspace(workspace)
    validate_capability_id(capability)
    registry = _load_registry(store)
    ws_hints = registry["hints"].setdefault(workspace, {})
    existing = ws_hints.get(capability)
    ts = now()
    if isinstance(existing, dict):
        existing["status"] = "DISMISSED"
        existing["updated_at"] = ts
    else:
        ws_hints[capability] = {
            "status": "DISMISSED",
            "source": "manual",
            "reason": "Dismissed by user",
            "evidence": {},
            "created_at": ts,
            "updated_at": ts,
        }
    _save_registry(store, registry)
    return {"status": "HINT_DISMISSED", "workspace": workspace, "capability": capability}


def pending_capability_hints(store: Store, workspace: Optional[str] = None) -> List[Dict[str, Any]]:
    registry = _load_registry(store)
    registered = {row["id"] for row in store.db.execute("SELECT id FROM workspaces")}
    out: List[Dict[str, Any]] = []
    targets = [workspace] if workspace is not None else sorted(registry["hints"].keys())
    for ws_id in targets:
        if ws_id not in registered:
            continue
        ws_hints = registry["hints"].get(ws_id, {})
        if not isinstance(ws_hints, dict):
            continue
        for cap_id, item in sorted(ws_hints.items()):
            if cap_id not in CAPABILITY_CATALOG or not isinstance(item, dict):
                continue
            if item.get("status") != "PENDING":
                continue
            if is_capability_enabled(store, ws_id, cap_id, check_federated=True):
                continue
            meta = CAPABILITY_CATALOG[cap_id]
            out.append({
                "workspace": ws_id,
                "capability": cap_id,
                "name": meta["name"],
                "title_zh": meta["title_zh"],
                "summary": meta["summary"],
                "summary_zh": meta["summary_zh"],
                "source": str(item.get("source", "behavior")),
                "reason": str(item.get("reason", "")),
                "created_at": str(item.get("created_at", "")),
            })
    return out


def list_capabilities(store: Store, workspace: Optional[str] = None) -> Dict[str, Any]:
    registry = _load_registry(store)
    registered = [row["id"] for row in store.db.execute("SELECT id FROM workspaces ORDER BY id")]
    if workspace is not None:
        store.workspace(workspace)
        target_ws = [workspace]
    else:
        target_ws = registered

    by_workspace: Dict[str, List[Dict[str, Any]]] = {}
    for ws_id in target_ws:
        items: List[Dict[str, Any]] = []
        raw_ws = registry["workspaces"].get(ws_id, {})
        for cap_id in CAPABILITY_IDS:
            meta = CAPABILITY_CATALOG[cap_id]
            direct = raw_ws.get(cap_id) if isinstance(raw_ws, dict) else None
            effective_cfg = get_capability_config(store, ws_id, cap_id, check_federated=True)
            enabled = effective_cfg is not None
            inherited = enabled and not (isinstance(direct, dict) and direct.get("enabled") is True)
            items.append({
                "id": cap_id,
                "name": meta["name"],
                "title_zh": meta["title_zh"],
                "summary": meta["summary"],
                "summary_zh": meta["summary_zh"],
                "enabled": enabled,
                "inherited_from_federated": inherited,
                "has_custom_config": bool(effective_cfg),
                "source": str(direct.get("source", "")) if isinstance(direct, dict) else "",
                "pack_dir": meta["pack_dir"],
            })
        by_workspace[ws_id] = items

    return {
        "schema": "llr.capabilities.v1",
        "catalog": [CAPABILITY_CATALOG[cid] for cid in CAPABILITY_IDS],
        "workspaces": by_workspace,
        "pending_hints": pending_capability_hints(store, workspace=workspace),
    }


def purge_workspace_capabilities(store: Store, workspace: str) -> None:
    registry = _load_registry(store)
    changed = False
    if workspace in registry["workspaces"]:
        registry["workspaces"].pop(workspace, None)
        changed = True
    if workspace in registry["hints"]:
        registry["hints"].pop(workspace, None)
        changed = True
    if changed:
        _save_registry(store, registry)
