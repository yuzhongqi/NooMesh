"""L0/L1/L2/L3 derived memory views with pinned revisions and bounded packets."""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .core import Store, RuntimeErrorBase, canonical, digest, identifier, now, object_fields, require
from .discovery import discover, federated_workspaces, infer_platform
from .learning import is_empty_tool_milestone, matching_theme_members, relevance_score, tokenize
from .lifecycle import assess, reference as memory_reference, record as record_usage
from .ranking import extract_intent_facets, term_doc_stats

PLATFORM_ANCHORS = {
    "android": re.compile(
        r"(?<![a-z0-9_])(android|apk|adb|gradle|gradlew|kotlin|compose|logcat|espresso|jetpack)(?![a-z0-9_])|安卓",
        re.I,
    ),
    "ios": re.compile(
        r"(?<![a-z0-9_])(ios|xcode|swift|xcodeproj|xcworkspace|uitest|cocoapods)(?![a-z0-9_])|苹果",
        re.I,
    ),
}
DERIVED_THEME_IDS = {"claim", "solution", "memo", "reference", "legacy", "candidate"}


def kind_tier(card: Dict[str, Any]) -> int:
    kind = card["kind"]
    reuse = card.get("reuse")
    if reuse == "BLOCKED":
        return 4
    if kind == "solution":
        return 0
    if kind == "memo":
        return 1
    if kind == "claim":
        return 2 if reuse == "SOFT_DRIFT" else 1
    if kind == "reference":
        return 3
    if kind == "legacy":
        return 5
    return 6


def _theme_anchor_bytes(store: Store, workspace: str, members: List[str]) -> int:
    root = Path(store.workspace(workspace)["root"])
    paths = set()
    snapshot = store.snapshot()
    for member in members:
        if member.startswith("claim:"):
            claim = snapshot.get(member.split(":", 1)[1])
            if claim and claim["spec"]["workspace"] == workspace:
                paths.update(a["path"] for a in claim["spec"]["anchors"])
        elif member.startswith("memo:" + workspace + ":"):
            memo_id = member[len("memo:" + workspace + ":"):]
            row = store.db.execute("SELECT body FROM memos WHERE workspace=? AND id=?",
                                   (workspace, memo_id)).fetchone()
            if row:
                paths.update(a["path"] for a in json.loads(row[0])["verification"]["anchors"])
    total = 0
    for rel in paths:
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            total += candidate.stat().st_size
    return total


def define_theme(store: Store, workspace: str, spec: Dict[str, Any], approve: bool,
                 expected_version: Optional[int] = None,
                 strict_links: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit approval required to change a theme router")
    store.workspace(workspace)
    object_fields(spec, {"id", "title", "summary", "aliases", "members", "related", "gaps"}, {"version"})
    identifier(spec["id"], "Theme")
    require(spec["id"] not in DERIVED_THEME_IDS, "Theme ID collides with a reserved derived bucket")
    for field in ("aliases", "members", "related", "gaps"):
        require(isinstance(spec[field], list) and len(spec[field]) <= 32, "Theme field exceeds limit")
    if strict_links and spec["members"]:
        view = build_view(store)
        valid_nodes = {k for k, v in view["nodes"].items() if v["workspace"] == workspace}
        missing = [m for m in spec["members"] if m not in valid_nodes]
        require(not missing, "Theme references missing workspace nodes: " + ", ".join(missing[:4]))
    require(len(canonical(spec).encode()) <= 12_000, "Theme exceeds 12000 bytes")
    from .learning import privacy_key
    from .privacy import sanitize
    safe, redactions = sanitize(spec, privacy_key(store))
    require(not redactions, "Theme contains private literals; minimize before routing")
    with store.transaction():
        old = store.db.execute("SELECT body FROM themes WHERE workspace=? AND id=?",
                               (workspace, spec["id"])).fetchone()
        old_version = (json.loads(old[0]).get("version", 1) if old else 0)
        if expected_version is not None:
            require(type(expected_version) is int and expected_version >= 0, "Invalid expected theme version")
            require(old_version == expected_version, "Theme version conflict; reload before editing shard")
            safe = dict(safe, version=expected_version + 1)
        elif old_version > 0 and "version" not in safe:
            safe = dict(safe, version=old_version + 1)
        store.db.execute("INSERT INTO themes VALUES (?,?,?) ON CONFLICT(workspace,id) "
                         "DO UPDATE SET body=excluded.body", (workspace, spec["id"], canonical(safe)))
    source_bytes = _theme_anchor_bytes(store, workspace, safe["members"])
    theme_bytes = len(canonical(safe).encode())
    return {"status": "THEME_REGISTERED", "theme": spec["id"],
            "version": safe.get("version", 1),
            "bloat_warning": bool(source_bytes > 0 and theme_bytes > source_bytes)}


def knowledge_revision(store: Store) -> str:
    solutions = [list(row) for row in store.db.execute(
        "SELECT workspace,id,version,lifecycle,fingerprint FROM solutions ORDER BY workspace,id")]
    memos = [list(row) for row in store.db.execute(
        "SELECT workspace,id,version,lifecycle,fingerprint FROM memos ORDER BY workspace,id")]
    themes = [list(row) for row in store.db.execute("SELECT * FROM themes ORDER BY workspace,id")]
    legacy = [list(row) for row in store.db.execute(
        "SELECT id,workspace,source_sha256 FROM legacy_intake ORDER BY id")]
    milestones = []
    for row in store.db.execute("SELECT id,state,input_sha,body FROM milestones ORDER BY id"):
        if row["state"] != "PUBLISHED" and is_empty_tool_milestone(json.loads(row["body"])):
            continue
        milestones.append([row["id"], row["state"], row["input_sha"]])
    preferences = [list(row) for row in store.db.execute("SELECT * FROM preferences ORDER BY id")]
    cases = [list(row) for row in store.db.execute(
        "SELECT workspace,solution,version,parameters_sha FROM solution_cases "
        "ORDER BY workspace,solution,version,parameters_sha")]
    policies = [list(row) for row in store.db.execute(
        "SELECT * FROM memory_policies ORDER BY workspace,kind,subject")]
    rulepacks = [list(row) for row in store.db.execute(
        "SELECT workspace,id,version,lifecycle,fingerprint FROM rulepacks ORDER BY workspace,id")]
    repo_refs = [list(row) for row in store.db.execute(
        "SELECT workspace,id,kind,created_at FROM repo_findings "
        "WHERE kind IN ('lesson','narrative') AND json_extract(body,'$.share')=1 ORDER BY workspace,id")]
    repo_idx = [list(row) for row in store.db.execute(
        "SELECT workspace,revision,updated_at FROM repo_indexes ORDER BY workspace")]
    repo_fb = [list(row) for row in store.db.execute(
        "SELECT workspace,finding,id,kind FROM repo_feedback ORDER BY workspace,finding,id")]
    return digest(canonical([store.revision(), solutions, memos, themes, legacy,
                             milestones, preferences, cases, policies, rulepacks,
                             repo_refs, repo_idx, repo_fb]).encode())


def build_view(store: Store) -> Dict[str, Any]:
    revision = knowledge_revision(store)
    existing = store.db.execute("SELECT body FROM context_views WHERE revision=?",
                                (revision,)).fetchone()
    if existing:
        return json.loads(existing["body"])
    nodes = {}
    for claim_id, claim in store.snapshot().items():
        spec = claim["spec"]
        node_id = "claim:" + claim_id
        nodes[node_id] = {"id": node_id, "workspace": spec["workspace"], "kind": "claim",
                          "title": spec.get("provenance", {}).get("title", spec["task_type"]),
                          "summary": spec["statement"], "conditions": spec["conditions"],
                          "status": claim["lifecycle"], "detail": claim}
    for row in store.db.execute("SELECT * FROM solutions ORDER BY id"):
        spec = json.loads(row["body"])
        cases = [json.loads(case["body"]).get("parameters", {}) for case in store.db.execute(
            "SELECT r.body FROM solution_cases c JOIN solution_runs r ON r.id=c.run_id "
            "WHERE c.workspace=? AND c.solution=? AND c.version=?",
            (row["workspace"], row["id"], row["version"]))]
        node_id = "solution:" + row["workspace"] + ":" + row["id"]
        nodes[node_id] = {
            "id": node_id, "workspace": row["workspace"], "kind": "solution",
            "title": spec["problem"]["goal"], "summary": spec["problem"]["intent"],
            "conditions": spec["preconditions"], "verified_cases": cases, "status": row["lifecycle"],
            "detail": {"spec": spec, "version": row["version"], "lifecycle": row["lifecycle"],
                       "fingerprint": row["fingerprint"]}}
    for row in store.db.execute("SELECT * FROM memos ORDER BY workspace,id"):
        spec = json.loads(row["body"])
        node_id = "memo:" + row["workspace"] + ":" + row["id"]
        nodes[node_id] = {
            "id": node_id, "workspace": row["workspace"], "kind": "memo",
            "memo_kind": spec["kind"], "title": spec["title"],
            **({"basis": spec["lesson"]["basis"]} if "lesson" in spec else {}),
            "summary": spec["rule"] + " | Trap: " + spec["trap"],
            "when": spec["when"], "rule": spec["rule"], "trap": spec["trap"],
            "conditions": {"when": spec["when"], "method": spec["verification"]["method"]},
            "status": row["lifecycle"],
            "detail": {"spec": spec, "version": row["version"], "lifecycle": row["lifecycle"],
                       "fingerprint": row["fingerprint"]}}
    for row in store.db.execute("SELECT * FROM legacy_intake ORDER BY id"):
        record = json.loads(row["body"])
        source = record["source_node"]
        node_id = "legacy:" + row["id"]
        nodes[node_id] = {"id": node_id, "workspace": row["workspace"], "kind": "legacy",
                          "title": source.get("title", source["id"]),
                          "summary": source.get("summary", ""),
                          "conditions": {"freshness": "unknown"}, "status": "UNVERIFIED_LEGACY",
                          "detail": record}
    for row in store.db.execute("SELECT m.*,t.workspace FROM milestones m JOIN task_runs t "
                               "ON t.id=m.task_run WHERE m.state!='PUBLISHED'"):
        event = json.loads(row["body"])
        if is_empty_tool_milestone(event):
            continue
        node_id = "milestone:" + row["id"]
        preview = canonical(event["observation"])
        nodes[node_id] = {"id": node_id, "workspace": row["workspace"], "kind": "candidate",
                          "title": event["title"], "summary": preview[:2000],
                          "summary_truncated": len(preview) > 2000,
                          "conditions": event["conditions"], "status": row["state"], "detail": event}
    from .repo_graph import shared_references
    for ws_row in store.db.execute("SELECT id FROM workspaces ORDER BY id"):
        ws_id = ws_row["id"]
        try:
            ref_items = shared_references(store, ws_id)
        except (RuntimeErrorBase, OSError, ValueError):
            ref_items = []
        for ref in ref_items:
            node_id = "reference:" + ws_id + ":" + ref["id"]
            nodes[node_id] = {
                "id": node_id, "workspace": ws_id, "kind": "reference",
                "ref_kind": ref["ref_kind"], "title": ref["title"], "summary": ref["summary"],
                "conditions": {"verification": "static_only", "revision": ref["revision"],
                               "anchors": ref["anchors"]},
                "status": "UNVERIFIED_REFERENCE", "not_runtime_verified": True,
                "detail": ref["detail"],
            }
    themes = {}
    for row in store.db.execute("SELECT * FROM themes"):
        themes[row["workspace"] + ":" + row["id"]] = dict(
            json.loads(row["body"]), workspace=row["workspace"])
    for workspace in [row["id"] for row in store.db.execute("SELECT id FROM workspaces")]:
        for kind, title in (("claim", "运行观察"), ("solution", "解决流程"),
                            ("memo", "规则与避坑"), ("reference", "参考待验证"),
                            ("legacy", "历史线索"), ("candidate", "待验证记录")):
            members = [node_id for node_id, node in nodes.items()
                       if node["workspace"] == workspace and node["kind"] == kind]
            themes.setdefault(workspace + ":" + kind, {
                "id": kind, "workspace": workspace, "title": title,
                "summary": "Derived entry point; membership is not proof of applicability.",
                "aliases": [], "members": members, "related": [], "gaps": []})
    body = {"revision": revision, "claim_revision": store.revision(),
            "nodes": nodes, "themes": themes,
            "preferences": [dict(row, body=json.loads(row["body"]))
                            for row in store.db.execute("SELECT * FROM preferences")]}
    serialized = canonical(body)
    with store.transaction():
        store.db.execute("INSERT OR IGNORE INTO context_views VALUES (?,?,?)",
                         (revision, serialized, now()))
        store.db.execute(
            "DELETE FROM context_views WHERE revision!=? "
            "AND revision NOT IN (SELECT DISTINCT revision FROM context_reads) "
            "AND revision NOT IN (SELECT revision FROM context_views ORDER BY created_at DESC LIMIT 8)",
            (revision,))
    return body


def view_at(store: Store, revision: Optional[str]) -> Dict[str, Any]:
    if revision is None:
        return build_view(store)
    row = store.db.execute("SELECT body FROM context_views WHERE revision=?", (revision,)).fetchone()
    require(row is not None, "Context revision unavailable or revoked")
    body = json.loads(row["body"])
    require(body["revision"] == revision, "Context revision mismatch")
    return body


def packet(store: Store, cwd: Path, query: str, session: str, level: int = 2,
           node: Optional[str] = None, revision: Optional[str] = None,
           cursor: int = 0, budget: int = 6000) -> Dict[str, Any]:
    identifier(session, "Session")
    require(level in (0, 1, 2, 3), "Invalid memory layer")
    require(type(cursor) is int and cursor >= 0, "Invalid cursor")
    require(type(budget) is int and 1000 <= budget <= 12_000, "Budget must be 1000-12000 UTF-8 bytes")
    require(isinstance(query, str) and len(query.encode()) <= 4000, "Query too large")
    found = discover(store, cwd, session, infer_platform(query))
    if found["status"] != "DISCOVERED":
        return found
    workspace = found["workspace"]
    scope_workspaces = set(federated_workspaces(store, workspace))
    view = view_at(store, revision)
    workspace_nodes = {key: value for key, value in view["nodes"].items()
                       if value["workspace"] in scope_workspaces}
    themes = [value for value in view["themes"].values()
              if value["workspace"] in scope_workspaces
              and (value["workspace"] == workspace or value["id"] not in DERIVED_THEME_IDS)]
    terms = tokenize(query)
    candidates = []
    if level == 0:
        candidates = [{"id": theme["id"], "title": theme["title"],
                       "count": sum(item in workspace_nodes for item in theme["members"])}
                      for theme in themes]
        candidates.extend({"id": "preference:" + item["id"], "kind": "preference",
                           "status": item["state"], "summary": item["body"]["text"],
                           "notice": item["body"]["notice"]}
                          for item in view["preferences"]
                          if item["workspace"] in (None, workspace))
    elif level == 1:
        selected = [theme for theme in themes if (theme["id"] == node if node else
                    terms & tokenize(theme["title"] + " " + " ".join(theme["aliases"])))]
        for theme in selected:
            candidates.append({"id": theme["id"], "title": theme["title"],
                               "summary": theme["summary"], "gaps": theme["gaps"],
                               "status": "ROUTER_ONLY_NOT_A_VERIFIED_CLAIM",
                               "related": theme["related"],
                               "members": [item for item in theme["members"] if item in workspace_nodes][:16],
                               "members_omitted": max(0, sum(item in workspace_nodes
                                                           for item in theme["members"]) - 16),
                               "unavailable_members": [item for item in theme["members"]
                                                       if item not in workspace_nodes]})
    elif level == 2:
        selected_ids = set()
        for theme in themes:
            if theme["id"] == node or terms & tokenize(" ".join(theme["aliases"])):
                selected_ids.update(theme["members"])
                for relative in theme["related"][:8]:
                    neighbor = view["themes"].get(workspace + ":" + relative)
                    if neighbor:
                        selected_ids.update(neighbor["members"])
        ranked = []
        query_facets = extract_intent_facets(query)
        node_tokens = {
            node_id: (tokenize(node_id + " " + item["title"] + " " + item["summary"]),
                      tokenize(node_id + " " + item["title"]),
                      extract_intent_facets(item["title"]))
            for node_id, item in workspace_nodes.items()
        }
        idf, df_ratios = term_doc_stats(terms, [triple[0] for triple in node_tokens.values()])
        for node_id, item in workspace_nodes.items():
            doc_t, hdr_t, doc_f = node_tokens[node_id]
            score = relevance_score(terms, doc_t, hdr_t, idf=idf, df_ratios=df_ratios)
            shared_facets = query_facets & doc_f
            if score > 0 and shared_facets:
                score += 2.0 * len(shared_facets)
            elif score == 0 and len(shared_facets) >= 2 and item["kind"] in ("memo", "claim", "solution"):
                score = 2.5 * len(shared_facets)
            if node_id in selected_ids:
                score += 3.0
            if score:
                node_ws = item["workspace"]
                card = {
                    key: value for key, value in item.items()
                    if key not in ("detail", "rule", "trap", "when")
                }
                card["reuse"] = ("CONDITIONS_UNKNOWN" if item["kind"] == "claim"
                                 else "PRECONDITIONS_REQUIRED" if item["kind"] == "solution"
                                 else "APPLICABLE" if item["kind"] == "memo"
                                 else item["status"])
                if item["kind"] == "claim":
                    try:
                        store.current_valid(item["detail"], store.snapshot(),
                                            item["detail"]["spec"]["conditions"])
                        drift = store.verify(item["detail"]["spec"]).get("anchor_drift", [])
                        if drift:
                            card["reuse"] = "SOFT_DRIFT"
                            card["anchor_drift"] = drift
                    except (RuntimeErrorBase, OSError, ValueError) as exc:
                        card["reuse"], card["reason"] = "BLOCKED", str(exc)
                elif item["kind"] == "memo":
                    from .memos import verify_memo_live
                    try:
                        ver = verify_memo_live(store, node_ws, item["detail"]["spec"]["id"])
                        if ver["anchor_drift"]:
                            card["reuse"] = "SOFT_DRIFT"
                            card["anchor_drift"] = ver["anchor_drift"]
                    except (RuntimeErrorBase, OSError, ValueError) as exc:
                        card["reuse"], card["reason"] = "BLOCKED", str(exc)
                elif item["kind"] == "reference":
                    from .repo_graph import verify_reference_live
                    try:
                        verify_reference_live(store, node_ws, item["detail"]["id"])
                        card["reuse"] = "UNVERIFIED_REFERENCE"
                        card["not_runtime_verified"] = True
                        card["reason"] = ("Static source-bound reference; not runtime-verified. "
                                          "Prefer verified Memos/Claims if conflicting.")
                    except (RuntimeErrorBase, OSError, ValueError) as exc:
                        card["reuse"], card["reason"] = "BLOCKED", str(exc)
                if item["kind"] in ("claim", "solution", "memo"):
                    detail = item["detail"]
                    subject = detail["spec"]["id"]
                    health = assess(store, node_ws, item["kind"], subject)
                    if detail["version"] != memory_reference(store, node_ws, item["kind"], subject)["version"]:
                        health["status"] = "BLOCKED"
                        health["reasons"] = ["Pinned knowledge version is no longer current"]
                    card["memory"] = {"status": health["status"],
                                      "last_verified_at": health["last_verified_at"],
                                      "revalidate_by": health["revalidate_by"],
                                      "review_due": health["review_due"], "reasons": health["reasons"]}
                    if health["status"] not in ("FRESH", "CONDITIONS_UNKNOWN"):
                        card["reuse"] = "BLOCKED"
                ranked.append((score, node_id, card))
        def priority(item):
            node_entry = workspace_nodes[item[1]]
            node_detail = node_entry["detail"]
            kind = node_entry["kind"]
            node_ws = node_entry["workspace"]
            if kind in ("claim", "solution", "memo"):
                from .lifecycle import usage
                successes = usage(store, node_ws, kind, node_detail["spec"]["id"],
                                  node_detail["version"])["counts"]["verified_success"]
            else:
                successes = 0
            return kind_tier(item[2]), -item[0], -min(3, successes), item[1]
        ranked.sort(key=priority)
        candidates = [item[2] for item in ranked]
    else:
        require(node in workspace_nodes, "Unknown or wrong-workspace detail node")
        item = workspace_nodes[node]
        node_ws = item["workspace"]
        # Full conditions and scope remain together. Only evidence references are returned here.
        detail = item["detail"]
        if item["kind"] in ("solution", "claim", "memo"):
            parts = [{"section": name, "value": value} for name, value in detail["spec"].items()]
        else:
            parts = [{"section": name, "value": value} for name, value in detail.items()]
        candidates = [{"id": node, "title": item["title"], "status": item["status"],
                       "conditions": item["conditions"], "detail": part} for part in parts]
        if item["kind"] in ("claim", "solution", "memo"):
            health = assess(store, node_ws, item["kind"], detail["spec"]["id"])
            reuse = "BLOCKED"
            if detail["version"] != memory_reference(store, node_ws, item["kind"], detail["spec"]["id"])["version"]:
                health["status"], health["reasons"] = "BLOCKED", ["Pinned version is no longer current"]
            elif item["kind"] == "memo" and health["status"] == "FRESH":
                # A pinned knowledge revision does not pin the files on disk.
                from .memos import verify_memo_live
                try:
                    ver = verify_memo_live(store, node_ws, detail["spec"]["id"])
                    reuse = "SOFT_DRIFT" if ver["anchor_drift"] else "APPLICABLE"
                except (RuntimeErrorBase, OSError, ValueError) as exc:
                    health["status"], health["reasons"] = "BLOCKED", [str(exc)]
            for candidate in candidates:
                if item["kind"] == "memo":
                    candidate["reuse"] = reuse
                candidate["memory"] = {"status": health["status"], "last_verified_at": health["last_verified_at"],
                                       "revalidate_by": health["revalidate_by"], "reasons": health["reasons"]}
        elif item["kind"] == "reference":
            from .repo_graph import verify_reference_live
            try:
                verify_reference_live(store, node_ws, detail["id"])
                ref_reuse = "UNVERIFIED_REFERENCE"
                ref_reason = ("Static source-bound reference; not runtime-verified. "
                              "Prefer verified Memos/Claims if conflicting.")
            except (RuntimeErrorBase, OSError, ValueError) as exc:
                ref_reuse, ref_reason = "BLOCKED", str(exc)
            for candidate in candidates:
                candidate["reuse"] = ref_reuse
                candidate["not_runtime_verified"] = True
                candidate["reason"] = ref_reason
    result = {"schema": "llr.context.v1", "workspace": workspace,
              "execution_pid": os.getpid(),
              "revision": view["revision"], "current_revision": knowledge_revision(store),
              "layer": level, "items": [], "omitted_count": 0, "next_cursor": None,
              "budget": {"utf8_bytes": budget, "unit": "bytes, not tokens"},
              "notice": "Pinned historical view. Conditions/status are not current runtime attestation. "
                        "Execution requires the complete contract, not this summary."}
    for candidate in candidates[cursor:]:
        result["items"].append(candidate)
        if len(canonical(result).encode()) + 100 > budget:
            result["items"].pop()
            break
    remaining = max(0, len(candidates) - cursor - len(result["items"]))
    result["omitted_count"] = remaining
    result["next_cursor"] = cursor + len(result["items"]) if remaining and result["items"] else None
    result["status"] = ("ITEM_TOO_LARGE" if remaining and not result["items"] else
                        "PARTIAL" if remaining else "OK")
    with store.transaction():
        for item in result["items"]:
            source_node = workspace_nodes.get(item["id"])
            node_ws = source_node["workspace"] if source_node else workspace
            store.db.execute("INSERT OR IGNORE INTO context_reads VALUES (?,?,?,?)",
                             (session, node_ws, view["revision"], item["id"]))
            if source_node and source_node["kind"] in ("claim", "solution", "memo"):
                detail = source_node["detail"]
                record_usage(store, node_ws, source_node["kind"], detail["spec"]["id"],
                             detail["version"], "expanded" if level == 3 else "retrieved", session,
                             "context:" + digest(canonical([view["revision"], level, item["id"],
                                                           item.get("detail", {}).get("section")]).encode()))
    require(len(canonical(result).encode()) <= budget, "Context envelope exceeds declared budget")
    return result


def is_workspace_relevant(store: Store, workspace: str, platform: str, prompt: str) -> bool:
    if not isinstance(prompt, str) or not prompt.strip():
        return False
    inferred = infer_platform(prompt)
    if inferred is not None:
        return inferred == platform
    anchor = PLATFORM_ANCHORS.get(platform)
    if anchor and anchor.search(prompt):
        return True
    if platform == "android" and re.search(r"\b\w+\.kt\b", prompt, re.I):
        return True
    if platform == "ios" and re.search(r"\b\w+\.swift\b", prompt, re.I):
        return True
    slugs = {part.lower() for part in re.split(r"[^A-Za-z0-9]+", workspace)
             if len(part) >= 3 and part.lower() not in ("android", "ios", "generic", "src")}
    words = {word.lower() for word in re.findall(r"[A-Za-z0-9_]+", prompt)}
    if slugs & words:
        return True
    # On parent/monorepo aliases without an explicit platform or workspace name, require a
    # specific ASCII technical identifier (>=4 chars, non-generic) from registered themes or
    # published claims/solutions rather than generic Chinese bigrams like "客户端" or "上下文".
    generic_ascii = {"test", "check", "file", "data", "code", "json", "http", "https",
                     "true", "false", "null", "none", "session", "context", "memory",
                     "agent", "model", "tool", "task", "user", "init", "main", "list"}
    specific_words = {w for w in words if len(w) >= 4 and not w.isdigit() and w not in generic_ascii
                      and not w.startswith("llr")}
    if not specific_words:
        return False
    view = build_view(store)
    known_identifiers = set()
    for theme in view["themes"].values():
        if theme["workspace"] == workspace and theme["id"] not in DERIVED_THEME_IDS:
            known_identifiers.update(
                w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}",
                                              theme["title"] + " " + " ".join(theme["aliases"])))
    for item in view["nodes"].values():
        if item["workspace"] == workspace and item["kind"] in ("solution", "claim", "memo"):
            known_identifiers.update(
                w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", item["title"]))
            if item["kind"] == "memo":
                for anchor_item in item["detail"]["spec"]["verification"]["anchors"]:
                    for sym in anchor_item.get("symbols", []):
                        known_identifiers.update(
                            w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", sym))
    return bool(specific_words & known_identifiers)


def session_index(store: Store, cwd: Path, query: str, session: str,
                  budget: int = 1024) -> Dict[str, Any]:
    identifier(session, "Session")
    require(type(budget) is int and 512 <= budget <= 2048, "Session index budget must be 512-2048 bytes")
    found = discover(store, cwd, session, infer_platform(query) if query.strip() else None)
    if found["status"] != "DISCOVERED":
        return found
    workspace = found["workspace"]
    scope_workspaces = set(federated_workspaces(store, workspace))
    view = build_view(store)
    workspace_nodes = {key: value for key, value in view["nodes"].items()
                       if value["workspace"] in scope_workspaces}
    custom_themes = [
        {"id": theme["id"], "title": theme["title"][:60],
         "count": sum(item in workspace_nodes for item in theme["members"])}
        for theme in view["themes"].values()
        if theme["workspace"] in scope_workspaces and theme["id"] not in DERIVED_THEME_IDS
    ]
    prefs = [
        {"id": item["id"], "summary": item["body"]["text"][:60]}
        for item in view["preferences"]
        if item["workspace"] in ({None} | scope_workspaces) and item["state"] != "candidate"
    ]
    top_hits: List[Dict[str, Any]] = []
    if query.strip():
        terms = tokenize(query[:2000])
        if terms:
            theme_members = matching_theme_members(store, scope_workspaces, terms)
            matched: List[Tuple[Tuple[Any, ...], Dict[str, Any], Dict[str, Any]]] = []
            for node_id, item in workspace_nodes.items():
                score = relevance_score(
                    terms,
                    tokenize(node_id + " " + item["title"] + " " + item["summary"]),
                    tokenize(node_id + " " + item["title"]),
                )
                if node_id in theme_members:
                    score += 4
                if not score:
                    continue
                reuse = ("CONDITIONS_UNKNOWN" if item["kind"] == "claim"
                         else "PRECONDITIONS_REQUIRED" if item["kind"] == "solution"
                         else "APPLICABLE" if item["kind"] == "memo"
                         else item["status"])
                if item["kind"] == "claim":
                    try:
                        store.current_valid(item["detail"], store.snapshot(),
                                            item["detail"]["spec"]["conditions"])
                        if store.verify(item["detail"]["spec"]).get("anchor_drift"):
                            reuse = "SOFT_DRIFT"
                    except (RuntimeErrorBase, OSError, ValueError):
                        reuse = "BLOCKED"
                elif item["kind"] == "memo":
                    from .memos import verify_memo_live
                    try:
                        if verify_memo_live(store, item["workspace"], item["detail"]["spec"]["id"])["anchor_drift"]:
                            reuse = "SOFT_DRIFT"
                    except (RuntimeErrorBase, OSError, ValueError):
                        reuse = "BLOCKED"
                if item["kind"] in ("claim", "solution", "memo"):
                    node_ws = item["workspace"]
                    detail = item["detail"]
                    health = assess(store, node_ws, item["kind"], detail["spec"]["id"])
                    if (detail["version"] != memory_reference(
                            store, node_ws, item["kind"], detail["spec"]["id"])["version"]
                            or health["status"] not in ("FRESH", "CONDITIONS_UNKNOWN")):
                        reuse = "BLOCKED"
                probe = {"id": node_id, "kind": item["kind"],
                         "title": item["title"][:72], "reuse": reuse}
                if "basis" in item:
                    probe["basis"] = item["basis"]
                matched.append(((kind_tier(probe), -score, node_id), probe, item))
            matched.sort(key=lambda entry: entry[0])
            top_hits = [entry[1] for entry in matched[:2]]
    counts = {
        "solutions": sum(1 for item in workspace_nodes.values() if item["kind"] == "solution"),
        "memos": sum(1 for item in workspace_nodes.values() if item["kind"] == "memo"),
        "claims": sum(1 for item in workspace_nodes.values() if item["kind"] == "claim"),
        "themes": len(custom_themes),
        "legacy": sum(1 for item in workspace_nodes.values() if item["kind"] == "legacy"),
    }
    result: Dict[str, Any] = {
        "schema": "llr.session_index.v1",
        "layer": 0,
        "workspace": workspace,
        "revision": view["revision"],
        "counts": counts,
        "themes": custom_themes[:3],
        "preferences": prefs[:2],
        "top_hits": top_hits,
        "next": "L0 index only. Call local_learning_search or local_experience_context(level=1/2) if relevant.",
    }
    while len(canonical(result).encode()) > budget and result["preferences"]:
        result["preferences"].pop()
    while len(canonical(result).encode()) > budget and len(result["themes"]) > 1:
        result["themes"].pop()
    while len(canonical(result).encode()) > budget and len(result["top_hits"]) > 1:
        result["top_hits"].pop()
    if len(canonical(result).encode()) > budget:
        result["themes"] = []
    if len(canonical(result).encode()) > budget and result["top_hits"]:
        result["top_hits"][0]["title"] = result["top_hits"][0]["title"][:24]
    require(len(canonical(result).encode()) <= budget, "Session index exceeds declared byte budget")
    with store.transaction():
        for hit in result["top_hits"]:
            source_node = workspace_nodes.get(hit["id"])
            node_ws = source_node["workspace"] if source_node else workspace
            store.db.execute("INSERT OR IGNORE INTO context_reads VALUES (?,?,?,?)",
                             (session, node_ws, view["revision"], hit["id"]))
            if source_node and source_node["kind"] in ("claim", "solution", "memo"):
                detail = source_node["detail"]
                record_usage(store, node_ws, source_node["kind"], detail["spec"]["id"],
                             detail["version"], "retrieved", session,
                             "session_index:" + digest(canonical([view["revision"], hit["id"]]).encode()))
    return result


def refresh_context(store: Store, session: str) -> Dict[str, Any]:
    rows = store.db.execute("SELECT * FROM context_reads WHERE session=?", (session,)).fetchall()
    current = build_view(store)
    changed = set()
    invalidated = []
    for row in rows:
        try:
            previous = view_at(store, row["revision"])
        except RuntimeErrorBase:
            changed.add(row["node"])
            continue
        old_node = previous["nodes"].get(row["node"]) or previous["themes"].get(
            row["workspace"] + ":" + row["node"])
        new_node = current["nodes"].get(row["node"]) or current["themes"].get(
            row["workspace"] + ":" + row["node"])
        if old_node != new_node:
            changed.add(row["node"])
        if new_node and new_node.get("kind") in ("claim", "solution", "memo"):
            health = assess(store, row["workspace"], new_node["kind"],
                            new_node["detail"]["spec"]["id"])
            if health["status"] not in ("FRESH", "CONDITIONS_UNKNOWN"):
                invalidated.append({"id": row["node"], "reason": "Memory " + health["status"]})
        if new_node and new_node.get("kind") == "memo":
            from .memos import verify_memo_live
            try:
                verify_memo_live(store, row["workspace"], new_node["detail"]["spec"]["id"])
            except (RuntimeErrorBase, OSError, ValueError) as exc:
                invalidated.append({"id": row["node"], "reason": str(exc)})
        if new_node and new_node.get("kind") == "solution":
            from .solutions import get_solution, check_preconditions
            try:
                record = get_solution(store, row["workspace"], new_node["detail"]["spec"]["id"])
                for parameters in new_node.get("verified_cases", []):
                    checks = check_preconditions(store, record, parameters, {})
                    if any(check["verdict"] == "FAIL" for check in checks):
                        invalidated.append({"id": row["node"], "reason": "Live precondition drift"})
                        break
            except (RuntimeErrorBase, OSError, ValueError) as exc:
                invalidated.append({"id": row["node"], "reason": str(exc)})
    return {"revision": current["revision"], "changed": sorted(changed),
            "invalidated": invalidated, "requires_reload": bool(changed or invalidated), "model_calls": 0}
