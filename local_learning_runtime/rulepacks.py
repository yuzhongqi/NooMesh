"""Workspace-scoped declarative rulepacks for structural gates, porting boundaries, and stopwords."""

import json
import re
from typing import Any, Dict, List, Optional, Sequence

from .core import (RuntimeErrorBase, Store, canonical, digest, identifier, now,
                   object_fields, require)
from .discovery import federated_workspaces
from .learning import privacy_key
from .privacy import sanitize

RULEPACK_SCHEMA = "llr.rulepack.v1"
MAX_RULEPACK_BYTES = 32_000
MAX_REGEX_LEN = 300
RULE_KINDS = (
    "single_symbol_owner",
    "wrapper_bypass",
    "reset_method_completeness",
    "stateless_path_rule",
    "forbidden_pattern_in_layer",
    "max_call_spread",
    "max_layers_touched",
)
SEVERITIES = ("ERROR", "WARN")
PORTING_PLATFORMS = ("ios", "web", "android")

DEFAULT_DIFF_LIMITS = {
    "max_prod_files": 35,
    "max_total_files": 65,
    "stacked_base_prefix": "user/",
}
DEFAULT_TARGET_SOURCE_EXTENSIONS = [".kt", ".java", ".xml", ".gradle.kts"]
PLATFORM_DEFAULT_SOURCE_EXTENSIONS = {
    "android": [".kt", ".java", ".xml", ".gradle.kts"],
    "ios": [".swift", ".m", ".mm", ".h"],
    "generic": [".py", ".ts", ".tsx", ".js", ".go", ".rs", ".cs", ".cpp", ".c", ".h", ".java", ".kt", ".swift"],
}
DEFAULT_STATE_COLLECTION_REGEX = (
    r"^\s*private\s+(?:val|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?=\s*"
    r"(?:MutableStateFlow|mutableMapOf|mutableSetOf|mutableListOf|HashMap|HashSet|"
    r"LinkedHashMap|LinkedHashSet|ConcurrentHashMap|AtomicReference|AtomicBoolean)\b"
)
DEFAULT_PRIVATE_VAR_REGEX = r"^\s*private\s+var\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?="
DEFAULT_SWIFT_STATE_COLLECTION_REGEX = (
    r"^\s*(?:@[A-Za-z_][A-Za-z0-9_]*\s+)*(?:private(?:\(set\))?|fileprivate)\s+(?:let|var)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?::\s*(?:CurrentValueSubject|PassthroughSubject|OSAllocatedUnfairLock|NSCache|Set|Dictionary|Array|\[[^\]\n]+\])"
    r"|(?::[^=\n]+)?=\s*(?:CurrentValueSubject|PassthroughSubject|OSAllocatedUnfairLock|NSCache|Set|Dictionary|Array|\[:\]|\[\]))"
)
DEFAULT_SWIFT_PRIVATE_VAR_REGEX = (
    r"^\s*(?:@[A-Za-z_][A-Za-z0-9_]*\s+)*(?:private(?:\(set\))?|fileprivate)\s+var\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\b"
)
DEFAULT_SURVIVOR_ANNOTATION = "@IntentionalResetSurvivor"

# Reject catastrophic nested-quantifier groups such as (.+)+, (a*)*, ([a-z]+)+.
_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)[+*?{]")


def _validate_str_list(value: Any, label: str, max_items: int, max_len: int,
                       min_items: int = 0) -> None:
    require(isinstance(value, list) and min_items <= len(value) <= max_items,
            f"{label} must be a list of {min_items}-{max_items} strings")
    for item in value:
        require(isinstance(item, str) and 0 < len(item.strip()) <= max_len and "\x00" not in item,
                f"{label} entries must be 1-{max_len} non-whitespace characters")


def _validate_regex(pattern: Any, label: str, require_group: bool = False) -> re.Pattern:
    require(isinstance(pattern, str) and 0 < len(pattern) <= MAX_REGEX_LEN and "\x00" not in pattern,
            f"{label} must be a regex of 1-{MAX_REGEX_LEN} characters")
    require(_NESTED_QUANTIFIER_RE.search(pattern) is None,
            f"{label} contains nested quantifiers disallowed for ReDoS safety")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise RuntimeErrorBase(f"{label} is not a valid regular expression: {exc}") from exc
    if require_group:
        require(compiled.groups >= 1, f"{label} must declare at least one capture group")
    return compiled


def _validate_rule(rule: Any, index: int) -> None:
    require(isinstance(rule, dict), f"rules[{index}] must be an object")
    kind = rule.get("kind")
    require(kind in RULE_KINDS, f"rules[{index}].kind must be one of: {', '.join(RULE_KINDS)}")
    identifier(rule.get("id"), f"rules[{index}].id")
    if "rule_name" in rule:
        identifier(rule["rule_name"], f"rules[{index}].rule_name")
    if "subrule" in rule:
        identifier(rule["subrule"], f"rules[{index}].subrule")
    if "severity" in rule:
        require(rule["severity"] in SEVERITIES, f"rules[{index}].severity must be ERROR or WARN")

    if "memo_id" in rule:
        identifier(rule["memo_id"], f"rules[{index}].memo_id")
    common_opt = {"rule_name", "subrule", "severity", "memo_id"}

    if kind == "single_symbol_owner":
        object_fields(
            rule,
            {"id", "kind", "symbol_regex"},
            common_opt | {
                "symbol_prefix", "ignore_file_suffixes", "forbidden_layers",
                "max_modules", "forbidden_layer_message", "spread_message",
            },
        )
        _validate_regex(rule["symbol_regex"], f"rules[{index}].symbol_regex", require_group=True)
        if "symbol_prefix" in rule:
            require(isinstance(rule["symbol_prefix"], str) and len(rule["symbol_prefix"]) <= 80,
                    f"rules[{index}].symbol_prefix must be <= 80 chars")
        if "ignore_file_suffixes" in rule:
            _validate_str_list(rule["ignore_file_suffixes"], f"rules[{index}].ignore_file_suffixes", 16, 120)
        if "forbidden_layers" in rule:
            _validate_str_list(rule["forbidden_layers"], f"rules[{index}].forbidden_layers", 16, 100)
            for lname in rule["forbidden_layers"]:
                identifier(lname, f"rules[{index}].forbidden_layers")
        if "max_modules" in rule:
            require(type(rule["max_modules"]) is int and 1 <= rule["max_modules"] <= 32,
                    f"rules[{index}].max_modules must be an integer 1-32")
        for msg_key in ("forbidden_layer_message", "spread_message"):
            if msg_key in rule:
                require(isinstance(rule[msg_key], str) and 0 < len(rule[msg_key].strip()) <= 500,
                        f"rules[{index}].{msg_key} must be 1-500 chars")

    elif kind == "wrapper_bypass":
        object_fields(
            rule,
            {"id", "kind", "wrapper_file_globs", "wrapper_decl_regex", "raw_read_regex"},
            common_opt | {
                "wrapper_search_roots", "target_file_suffixes", "skip_name_substrings",
                "replacement_template", "message_template",
            },
        )
        _validate_str_list(rule["wrapper_file_globs"], f"rules[{index}].wrapper_file_globs", 16, 120, min_items=1)
        _validate_regex(rule["wrapper_decl_regex"], f"rules[{index}].wrapper_decl_regex", require_group=True)
        _validate_regex(rule["raw_read_regex"], f"rules[{index}].raw_read_regex", require_group=True)
        if "wrapper_search_roots" in rule:
            _validate_str_list(rule["wrapper_search_roots"], f"rules[{index}].wrapper_search_roots", 16, 160)
        if "target_file_suffixes" in rule:
            _validate_str_list(rule["target_file_suffixes"], f"rules[{index}].target_file_suffixes", 16, 80)
        if "skip_name_substrings" in rule:
            _validate_str_list(rule["skip_name_substrings"], f"rules[{index}].skip_name_substrings", 16, 80)
        for tkey in ("replacement_template", "message_template"):
            if tkey in rule:
                require(isinstance(rule[tkey], str) and 0 < len(rule[tkey].strip()) <= 500,
                        f"rules[{index}].{tkey} must be 1-500 chars")

    elif kind == "reset_method_completeness":
        object_fields(
            rule,
            {"id", "kind", "reset_method_regex"},
            common_opt | {
                "file_extensions", "state_collection_regex", "private_var_regex",
                "survivor_annotation", "default_survivors", "message_template",
            },
        )
        _validate_regex(rule["reset_method_regex"], f"rules[{index}].reset_method_regex", require_group=True)
        if "file_extensions" in rule:
            _validate_str_list(rule["file_extensions"], f"rules[{index}].file_extensions", 16, 24, min_items=1)
        if "state_collection_regex" in rule:
            _validate_regex(rule["state_collection_regex"], f"rules[{index}].state_collection_regex", require_group=True)
        if "private_var_regex" in rule:
            _validate_regex(rule["private_var_regex"], f"rules[{index}].private_var_regex", require_group=True)
        if "survivor_annotation" in rule:
            require(isinstance(rule["survivor_annotation"], str) and 1 <= len(rule["survivor_annotation"].strip()) <= 80,
                    f"rules[{index}].survivor_annotation must be 1-80 chars")
        if "default_survivors" in rule:
            _validate_str_list(rule["default_survivors"], f"rules[{index}].default_survivors", 32, 120)
        if "message_template" in rule:
            require(isinstance(rule["message_template"], str) and 0 < len(rule["message_template"].strip()) <= 500,
                    f"rules[{index}].message_template must be 1-500 chars")

    elif kind == "stateless_path_rule":
        object_fields(
            rule,
            {"id", "kind", "path_all_contains", "forbidden_regex"},
            common_opt | {"file_extensions", "message"},
        )
        _validate_str_list(rule["path_all_contains"], f"rules[{index}].path_all_contains", 8, 160, min_items=1)
        _validate_regex(rule["forbidden_regex"], f"rules[{index}].forbidden_regex")
        if "file_extensions" in rule:
            _validate_str_list(rule["file_extensions"], f"rules[{index}].file_extensions", 16, 24, min_items=1)
        if "message" in rule:
            require(isinstance(rule["message"], str) and 0 < len(rule["message"].strip()) <= 500,
                    f"rules[{index}].message must be 1-500 chars")

    elif kind == "forbidden_pattern_in_layer":
        object_fields(
            rule,
            {"id", "kind", "layer", "forbidden_regex"},
            common_opt | {"file_extensions", "ignore_file_suffixes", "message"},
        )
        identifier(rule["layer"], f"rules[{index}].layer")
        _validate_regex(rule["forbidden_regex"], f"rules[{index}].forbidden_regex")
        if "file_extensions" in rule:
            _validate_str_list(rule["file_extensions"], f"rules[{index}].file_extensions", 16, 24, min_items=1)
        if "ignore_file_suffixes" in rule:
            _validate_str_list(rule["ignore_file_suffixes"], f"rules[{index}].ignore_file_suffixes", 16, 120)
        if "message" in rule:
            require(isinstance(rule["message"], str) and 0 < len(rule["message"].strip()) <= 500,
                    f"rules[{index}].message must be 1-500 chars")

    elif kind == "max_call_spread":
        object_fields(
            rule,
            {"id", "kind", "call_regex", "max_files"},
            common_opt | {"file_extensions", "target_file_suffixes", "def_prefix", "message_template"},
        )
        _validate_regex(rule["call_regex"], f"rules[{index}].call_regex", require_group=True)
        require(type(rule["max_files"]) is int and 1 <= rule["max_files"] <= 32,
                f"rules[{index}].max_files must be an integer 1-32")
        if "file_extensions" in rule:
            _validate_str_list(rule["file_extensions"], f"rules[{index}].file_extensions", 16, 24, min_items=1)
        if "target_file_suffixes" in rule:
            _validate_str_list(rule["target_file_suffixes"], f"rules[{index}].target_file_suffixes", 16, 80)
        if "def_prefix" in rule:
            require(isinstance(rule["def_prefix"], str) and len(rule["def_prefix"]) <= 32,
                    f"rules[{index}].def_prefix must be <= 32 chars")
        if "message_template" in rule:
            require(isinstance(rule["message_template"], str) and 0 < len(rule["message_template"].strip()) <= 500,
                    f"rules[{index}].message_template must be 1-500 chars")

    elif kind == "max_layers_touched":
        object_fields(
            rule,
            {"id", "kind", "max_layers"},
            common_opt | {"skip_on_stacked_base", "message"},
        )
        require(type(rule["max_layers"]) is int and 1 <= rule["max_layers"] <= 16,
                f"rules[{index}].max_layers must be an integer 1-16")
        if "skip_on_stacked_base" in rule:
            require(isinstance(rule["skip_on_stacked_base"], bool),
                    f"rules[{index}].skip_on_stacked_base must be a boolean")
        if "message" in rule:
            require(isinstance(rule["message"], str) and 0 < len(rule["message"].strip()) <= 500,
                    f"rules[{index}].message must be 1-500 chars")


def validate_rulepack(store: Store, spec: Dict[str, Any], check_workspace: bool = True) -> None:
    object_fields(
        spec,
        {"schema", "id", "workspace"},
        {"title", "extra_stopwords", "porting", "diff_limits", "layers", "rules"},
    )
    require(spec["schema"] == RULEPACK_SCHEMA, "Unknown rulepack schema")
    identifier(spec["id"], "Rulepack ID")
    identifier(spec["workspace"], "Workspace")
    if check_workspace:
        store.workspace(spec["workspace"])
    if "title" in spec:
        require(isinstance(spec["title"], str) and 0 < len(spec["title"].strip()) <= 240,
                "Rulepack title must be 1-240 non-whitespace characters")
    if "extra_stopwords" in spec:
        _validate_str_list(spec["extra_stopwords"], "extra_stopwords", 64, 40)
    if "porting" in spec:
        porting = spec["porting"]
        object_fields(
            porting,
            set(),
            {"target_source_extensions", "foreign_path_prefixes", "foreign_leak_regexes", "prerequisite_gate_term"},
        )
        if "target_source_extensions" in porting:
            _validate_str_list(porting["target_source_extensions"], "porting.target_source_extensions", 24, 24, min_items=1)
            for ext in porting["target_source_extensions"]:
                require(ext.startswith("."), f"Extension must start with '.': {ext}")
        if "foreign_path_prefixes" in porting:
            fpp = porting["foreign_path_prefixes"]
            object_fields(fpp, set(), set(PORTING_PLATFORMS))
            for plat, prefixes in fpp.items():
                _validate_str_list(prefixes, f"porting.foreign_path_prefixes.{plat}", 16, 120)
        if "foreign_leak_regexes" in porting:
            _validate_str_list(porting["foreign_leak_regexes"], "porting.foreign_leak_regexes", 24, MAX_REGEX_LEN)
            for idx, rx in enumerate(porting["foreign_leak_regexes"]):
                _validate_regex(rx, f"porting.foreign_leak_regexes[{idx}]")
        if "prerequisite_gate_term" in porting:
            require(isinstance(porting["prerequisite_gate_term"], str)
                    and 0 < len(porting["prerequisite_gate_term"].strip()) <= 80,
                    "porting.prerequisite_gate_term must be 1-80 characters")
    if "diff_limits" in spec:
        dl = spec["diff_limits"]
        object_fields(dl, set(), {"max_prod_files", "max_total_files", "stacked_base_prefix"})
        if "max_prod_files" in dl:
            require(type(dl["max_prod_files"]) is int and 1 <= dl["max_prod_files"] <= 1000,
                    "diff_limits.max_prod_files must be an integer 1-1000")
        if "max_total_files" in dl:
            require(type(dl["max_total_files"]) is int and 1 <= dl["max_total_files"] <= 2000,
                    "diff_limits.max_total_files must be an integer 1-2000")
        if "stacked_base_prefix" in dl:
            require(isinstance(dl["stacked_base_prefix"], str) and 1 <= len(dl["stacked_base_prefix"].strip()) <= 80,
                    "diff_limits.stacked_base_prefix must be 1-80 characters")
    if "layers" in spec:
        layers = spec["layers"]
        require(isinstance(layers, list) and len(layers) <= 16, "layers must contain up to 16 layer definitions")
        seen_layers = set()
        for idx, layer in enumerate(layers):
            object_fields(layer, {"name", "path_any_contains"})
            identifier(layer["name"], f"layers[{idx}].name")
            require(layer["name"] not in seen_layers, f"Duplicate layer name: {layer['name']}")
            seen_layers.add(layer["name"])
            _validate_str_list(layer["path_any_contains"], f"layers[{idx}].path_any_contains", 16, 160, min_items=1)
    if "rules" in spec:
        rules = spec["rules"]
        require(isinstance(rules, list) and len(rules) <= 32, "rules must contain up to 32 rules")
        seen_ids = set()
        for idx, rule in enumerate(rules):
            _validate_rule(rule, idx)
            require(rule["id"] not in seen_ids, f"Duplicate rule id: {rule['id']}")
            seen_ids.add(rule["id"])
    require(len(canonical(spec).encode("utf-8")) <= MAX_RULEPACK_BYTES,
            f"Rulepack exceeds {MAX_RULEPACK_BYTES} UTF-8 bytes")


def set_rulepack(store: Store, spec: Dict[str, Any], approve: bool,
                 expected_version: Optional[int] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to install or update a workspace rulepack")
    if expected_version is not None:
        require(type(expected_version) is int and expected_version >= 0, "Invalid expected version")
    validate_rulepack(store, spec)
    safe, redactions = sanitize(spec, privacy_key(store))
    require(not redactions, "Rulepack contains sensitive literals; sanitize before installing")
    body = canonical(safe)
    fp = digest(body.encode("utf-8"))
    ts = now()
    ws = safe["workspace"]
    rid = safe["id"]
    with store.transaction():
        old = store.db.execute(
            "SELECT version, lifecycle, fingerprint FROM rulepacks WHERE workspace=? AND id=?",
            (ws, rid),
        ).fetchone()
        current_ver = int(old["version"]) if old is not None else 0
        if expected_version is not None:
            require(current_ver == expected_version, "Rulepack version conflict")
        if old is not None and old["lifecycle"] == "active" and old["fingerprint"] == fp:
            return {
                "status": "NOOP",
                "workspace": ws,
                "id": rid,
                "version": current_ver,
                "fingerprint": fp,
            }
        new_ver = current_ver + 1
        store.db.execute(
            "INSERT INTO rulepacks VALUES (?,?,?,?,?,?,?) ON CONFLICT(workspace,id) DO UPDATE SET "
            "version=excluded.version, lifecycle=excluded.lifecycle, body=excluded.body, "
            "fingerprint=excluded.fingerprint, updated_at=excluded.updated_at",
            (rid, ws, new_ver, "active", body, fp, ts),
        )
        store.db.execute(
            "INSERT INTO rulepack_versions VALUES (?,?,?,?,?)",
            (ws, rid, new_ver, body, fp),
        )
        store.db.execute("DELETE FROM context_views")
    return {
        "status": "INSTALLED",
        "workspace": ws,
        "id": rid,
        "version": new_ver,
        "fingerprint": fp,
    }


def disable_rulepack(store: Store, workspace: str, rulepack_id: str,
                     approve: bool, expected_version: Optional[int] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to disable a workspace rulepack")
    identifier(workspace, "Workspace")
    identifier(rulepack_id, "Rulepack ID")
    with store.transaction():
        row = store.db.execute(
            "SELECT * FROM rulepacks WHERE workspace=? AND id=?",
            (workspace, rulepack_id),
        ).fetchone()
        require(row is not None, f"Rulepack not found: {workspace}:{rulepack_id}")
        current_ver = int(row["version"])
        if expected_version is not None:
            require(current_ver == expected_version, "Rulepack version conflict")
        if row["lifecycle"] == "disabled":
            return {
                "status": "NOOP",
                "workspace": workspace,
                "id": rulepack_id,
                "version": current_ver,
                "lifecycle": "disabled",
            }
        new_ver = current_ver + 1
        store.db.execute(
            "UPDATE rulepacks SET version=?, lifecycle='disabled', updated_at=? WHERE workspace=? AND id=?",
            (new_ver, now(), workspace, rulepack_id),
        )
        store.db.execute(
            "INSERT INTO rulepack_versions VALUES (?,?,?,?,?)",
            (workspace, rulepack_id, new_ver, row["body"], row["fingerprint"]),
        )
        store.db.execute("DELETE FROM context_views")
    return {
        "status": "DISABLED",
        "workspace": workspace,
        "id": rulepack_id,
        "version": new_ver,
        "lifecycle": "disabled",
    }


def get_rulepack(store: Store, workspace: str, rulepack_id: str) -> Dict[str, Any]:
    row = store.db.execute(
        "SELECT * FROM rulepacks WHERE workspace=? AND id=?",
        (workspace, rulepack_id),
    ).fetchone()
    require(row is not None, f"Rulepack not found: {workspace}:{rulepack_id}")
    body = json.loads(row["body"])
    require(digest(row["body"].encode("utf-8")) == row["fingerprint"], "Rulepack fingerprint mismatch")
    return {
        "id": row["id"],
        "workspace": row["workspace"],
        "version": int(row["version"]),
        "lifecycle": row["lifecycle"],
        "fingerprint": row["fingerprint"],
        "updated_at": row["updated_at"],
        "spec": body,
    }


def list_rulepacks(store: Store, workspace: Optional[str] = None,
                   include_disabled: bool = False) -> Dict[str, Any]:
    if workspace:
        sql = "SELECT * FROM rulepacks WHERE workspace=?"
        params: tuple = (workspace,)
    else:
        sql = "SELECT * FROM rulepacks WHERE 1=1"
        params = ()
    if not include_disabled:
        sql += " AND lifecycle='active'"
    sql += " ORDER BY workspace, id"
    items = []
    for row in store.db.execute(sql, params):
        spec = json.loads(row["body"])
        items.append({
            "id": row["id"],
            "workspace": row["workspace"],
            "title": spec.get("title", row["id"]),
            "version": int(row["version"]),
            "lifecycle": row["lifecycle"],
            "fingerprint": row["fingerprint"],
            "rule_count": len(spec.get("rules", [])),
            "layer_count": len(spec.get("layers", [])),
            "updated_at": row["updated_at"],
            "spec": spec,
        })
    return {"status": "OK", "count": len(items), "rulepacks": items}


def merge_rulepack_specs(specs: Sequence[Dict[str, Any]],
                         workspaces: Optional[Sequence[str]] = None,
                         default_platform: Optional[str] = None) -> Dict[str, Any]:
    """Deterministically merge rulepacks in priority order (earlier specs override later specs on scalars/ids)."""
    extra_stopwords: List[str] = []
    seen_sw = set()
    target_exts: Optional[List[str]] = None
    foreign_prefixes: Dict[str, List[str]] = {p: [] for p in PORTING_PLATFORMS}
    foreign_leak_regexes: List[str] = []
    gate_term: Optional[str] = None
    diff_limits = dict(DEFAULT_DIFF_LIMITS)
    diff_limits_set: Dict[str, bool] = {}

    layers_by_name: Dict[str, List[str]] = {}
    layer_order: List[str] = []
    rules_out: List[Dict[str, Any]] = []
    seen_rule_ids = set()
    pack_ids: List[str] = []

    for spec in specs:
        pack_ids.append(f"{spec['workspace']}:{spec['id']}")
        for word in spec.get("extra_stopwords", []):
            low = word.strip().lower()
            if low and low not in seen_sw:
                seen_sw.add(low)
                extra_stopwords.append(low)

        porting = spec.get("porting") or {}
        if target_exts is None and porting.get("target_source_extensions"):
            target_exts = [ext.lower() for ext in porting["target_source_extensions"]]
        elif target_exts is not None and porting.get("target_source_extensions"):
            for ext in porting["target_source_extensions"]:
                low_ext = ext.lower()
                if low_ext not in target_exts:
                    target_exts.append(low_ext)
        for plat, pref_list in (porting.get("foreign_path_prefixes") or {}).items():
            for pref in pref_list:
                norm_pref = pref.strip().replace("\\", "/").lower()
                if norm_pref and norm_pref not in foreign_prefixes[plat]:
                    foreign_prefixes[plat].append(norm_pref)
        for rx in porting.get("foreign_leak_regexes") or []:
            if rx not in foreign_leak_regexes:
                foreign_leak_regexes.append(rx)
        if gate_term is None and porting.get("prerequisite_gate_term"):
            gate_term = str(porting["prerequisite_gate_term"]).strip()

        dl = spec.get("diff_limits") or {}
        for k in ("max_prod_files", "max_total_files", "stacked_base_prefix"):
            if k in dl and not diff_limits_set.get(k):
                diff_limits[k] = dl[k]
                diff_limits_set[k] = True

        for layer in spec.get("layers") or []:
            lname = layer["name"]
            if lname not in layers_by_name:
                layers_by_name[lname] = []
                layer_order.append(lname)
            for frag in layer["path_any_contains"]:
                norm_frag = frag.replace("\\", "/")
                if norm_frag not in layers_by_name[lname]:
                    layers_by_name[lname].append(norm_frag)

        for rule in spec.get("rules") or []:
            rid = rule["id"]
            if rid not in seen_rule_ids:
                seen_rule_ids.add(rid)
                # The selected rule owns its reference, even in federated workspaces.
                rules_out.append(dict(rule, memo_workspace=spec["workspace"]) if "memo_id" in rule else rule)

    default_exts = PLATFORM_DEFAULT_SOURCE_EXTENSIONS.get(
        default_platform or "generic", DEFAULT_TARGET_SOURCE_EXTENSIONS
    )
    return {
        "workspaces": list(workspaces or []),
        "rulepack_ids": pack_ids,
        "extra_stopwords": frozenset(extra_stopwords),
        "porting": {
            "target_source_extensions": target_exts or list(default_exts),
            "foreign_path_prefixes": foreign_prefixes,
            "foreign_leak_regexes": foreign_leak_regexes,
            "prerequisite_gate_term": gate_term or "ChangeGate",
        },
        "diff_limits": diff_limits,
        "layers": [
            {"name": lname, "path_any_contains": layers_by_name[lname]}
            for lname in layer_order
        ],
        "rules": rules_out,
    }


def load_effective_rulepack(store: Store, workspace: Optional[str]) -> Dict[str, Any]:
    if not workspace:
        return merge_rulepack_specs([], [])
    ws_row = store.db.execute("SELECT platform FROM workspaces WHERE id=?", (workspace,)).fetchone()
    ws_plat = str(ws_row["platform"]) if ws_row is not None else "generic"
    scope = federated_workspaces(store, workspace)
    specs: List[Dict[str, Any]] = []
    for ws_id in scope:
        for row in store.db.execute(
            "SELECT body, fingerprint FROM rulepacks WHERE workspace=? AND lifecycle='active' ORDER BY id",
            (ws_id,),
        ):
            require(digest(row["body"].encode("utf-8")) == row["fingerprint"],
                    f"Rulepack fingerprint mismatch in workspace {ws_id}")
            specs.append(json.loads(row["body"]))
    return merge_rulepack_specs(specs, scope, default_platform=ws_plat)
