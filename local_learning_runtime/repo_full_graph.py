"""Full-repository incremental SQLite graph, nested module DAG, and fast subgraph queries.

Works on any registered repository workspace without vendor-specific hardcoding.
Repository code is never imported or executed.
"""

import json
import os
import re
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .activity import activity_cooccurrences
from .core import RuntimeErrorBase, Store, canonical, digest, now, require
from .discovery import _git_toplevel
from .history import _git
from .learning import load_policy, privacy_key
from .ranking import cooccurrence_score, merge_cooccurrence, term_doc_stats
from .repo_index import (FORMAT, IGNORED, MAX_FILE, PRIVATE, _collect_git_cochanges,
                         checked_path, extract_topology, goal_terms, permitted,
                         read_file, role, stamp, summarize, terms)


SYNC_BATCH_SIZE = 500
FULL_GRAPH_SQL_THRESHOLD = 1500


def _identity(*parts: Any) -> str:
    return digest(canonical(parts).encode())[:24]


def _current_file_fast(root: Path, path: str, fingerprint: str) -> bool:
    try:
        return stamp(checked_path(root, path).stat()) == fingerprint
    except (OSError, RuntimeErrorBase, RuntimeError, ValueError):
        return False


def has_materialized_graph(store: Store, workspace: str) -> bool:
    row = store.db.execute(
        "SELECT 1 FROM repo_graph_nodes WHERE workspace=? LIMIT 1",
        (workspace,),
    ).fetchone()
    if row is not None:
        return True
    mod_row = store.db.execute(
        "SELECT 1 FROM repo_modules WHERE workspace=? LIMIT 1",
        (workspace,),
    ).fetchone()
    return mod_row is not None


def _module_owner_fn(modules: Sequence[Dict[str, Any]]):
    root_mod: Optional[str] = None
    specific = []
    for m in modules:
        raw_path = m.get("path")
        if not raw_path:
            continue
        clean_p = raw_path.strip("/")
        if clean_p in ("", "."):
            if root_mod is None:
                root_mod = m["name"]
        else:
            specific.append((clean_p, m["name"]))
    ordered = sorted(specific, key=lambda item: (-len(item[0]), item[0]))

    def owner(rel_path: str) -> Optional[str]:
        norm = rel_path.strip("/")
        for mod_path, mod_name in ordered:
            if norm == mod_path or norm.startswith(mod_path + "/"):
                return mod_name
        return root_mod

    return owner


def materialize_graph(store: Store, workspace: str, *,
                      topology: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """Materialize indexed files and declared module DAG into indexed SQLite graph tables."""
    idx_row = store.db.execute(
        "SELECT body FROM repo_indexes WHERE workspace=?",
        (workspace,),
    ).fetchone()
    snapshot = json.loads(idx_row["body"]) if idx_row else {}
    snap_paths: Dict[str, str] = snapshot.get("paths") or {}
    if topology is None:
        topology = snapshot.get("topology") or {}

    files: Dict[str, Dict[str, Any]] = {}
    for row in store.db.execute(
        "SELECT path, sha256, body FROM repo_files WHERE workspace=?",
        (workspace,),
    ):
        path = row["path"]
        if snap_paths and snap_paths.get(path) != row["sha256"]:
            continue
        try:
            body = json.loads(row["body"])
        except ValueError:
            continue
        if body.get("format") != FORMAT:
            continue
        files[path] = body

    nodes: Dict[str, Tuple[Any, ...]] = {}
    names: Dict[str, List[str]] = defaultdict(list)
    short_types: Dict[str, List[str]] = defaultdict(list)
    objc_impl_nodes: Set[str] = set()
    file_node_ids: Dict[str, str] = {}
    topo_mods: List[Dict[str, Any]] = list(topology.get("modules") or ())
    owner_of = _module_owner_fn(topo_mods)

    def add_node(path: str, name: str, line: int, end: Optional[int],
                 node_role: str, parsed: str, flags: Dict[str, Any], module: str) -> str:
        key = _identity(workspace, path, name, line if name and parsed != "ast" else 0)
        qualified = ".".join(filter(None, (module, name)))
        if parsed in ("jvm", "swift", "objc") and not name:
            qualified = path
        while key in nodes:
            key = _identity(key, line)
        kind = "symbol" if name else "file"
        short_name = Path(path).name if not name else name.rsplit(".", 1)[-1]
        nodes[key] = (
            workspace, key, path, qualified, short_name,
            int(line), int(end) if end is not None else None,
            node_role, kind, parsed, canonical(flags),
        )
        names[qualified].append(key)
        if flags.get("objc_impl"):
            objc_impl_nodes.add(key)
        if (name and not flags.get("objc_impl")
                and (flags.get("class") or flags.get("declaration") in ("class", "interface", "protocol", "actor", "struct", "enum"))):
            short_types[short_name].append(key)
        return key

    edges: Dict[Tuple[str, str, str], Tuple[str, List[int]]] = {}

    def add_edge(src: Optional[str], dest: Optional[str], kind: str,
                 src_path: str, line: int) -> None:
        if not src or not dest or src == dest:
            return
        ekey = (src, dest, kind)
        rec = edges.get(ekey)
        if rec is None:
            edges[ekey] = (src_path, [int(line)])
        else:
            lines = rec[1]
            if len(lines) < 32 and int(line) not in lines:
                lines.append(int(line))

    def unique_name(qualified: str, src_path: Optional[str] = None, *, prefer_same_file: bool = False) -> Optional[str]:
        matches = names.get(qualified)
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]
        if prefer_same_file and src_path:
            same_file = [k for k in matches if nodes[k][2] == src_path]
            if len(same_file) == 1:
                return same_file[0]
        # Prefer Objective-C @interface header declarations over duplicate @implementation nodes.
        non_impl = [k for k in matches if k not in objc_impl_nodes]
        if len(non_impl) == 1:
            return non_impl[0]
        pool = non_impl or matches
        if src_path:
            same_file = [k for k in pool if nodes[k][2] == src_path]
            if len(same_file) == 1:
                return same_file[0]
            src_mod = owner_of(src_path)
            if src_mod:
                same_mod = [k for k in pool if owner_of(nodes[k][2]) == src_mod]
                if len(same_mod) == 1:
                    return same_mod[0]
        return None

    def resolve_swift_qualified(target: str, src_path: str) -> Optional[str]:
        """Resolve `Module.Type.method` against the named target module before falling back to unqualified `Type.method`."""
        direct = unique_name(target, src_path)
        if direct:
            return direct
        parts = target.split(".")
        if len(parts) >= 2:
            mod_hint = parts[0]
            remainder = ".".join(parts[1:])
            matches = names.get(remainder)
            if matches:
                non_impl = [k for k in matches if k not in objc_impl_nodes]
                pool = non_impl or matches
                norm_hint = re.sub(r"[^a-z0-9]", "", mod_hint.lower())
                mod_filtered = [
                    k for k in pool
                    if (m := owner_of(nodes[k][2])) and re.sub(r"[^a-z0-9]", "", m.split(":")[-1].lower()) == norm_hint
                ]
                if len(mod_filtered) == 1:
                    return mod_filtered[0]
                if len(pool) == 1:
                    return pool[0]
        return None

    for path, body in files.items():
        parsed = str(body.get("parsed") or "metadata")
        node_role = str(body.get("role") or "source")
        module = str(body.get("module") or "")
        file_id = add_node(path, "", 1, None, node_role, parsed, {}, module)
        file_node_ids[path] = file_id
        for name, line, end, flags in body.get("definitions", ()):
            add_node(path, name, line, end, node_role, parsed, flags or {}, module)

    # Link Objective-C @implementation nodes to their matching @interface header declarations
    # so caller -> header -> implementation -> callee chains remain connected in the graph.
    for impl_key in objc_impl_nodes:
        impl_node = nodes[impl_key]
        qualified = impl_node[3]
        hdr_cands = [k for k in names.get(qualified, ()) if k not in objc_impl_nodes]
        if len(hdr_cands) == 1:
            add_edge(impl_key, hdr_cands[0], "implements", impl_node[2], impl_node[5])

    for path, body in files.items():
        module = str(body.get("module") or "")
        prefix = module + "." if module else ""
        file_id = file_node_ids[path]
        parsed = str(body.get("parsed") or "metadata")
        node_role = str(body.get("role") or "source")
        jvm = parsed == "jvm"
        native_structured = parsed in ("jvm", "swift", "objc")

        if body.get("entry") and node_role == "source" and native_structured:
            for name, line, _, flags in body.get("definitions", ()):
                if (flags or {}).get("entry"):
                    entry_id = unique_name(prefix + name, path)
                    if entry_id:
                        add_edge(file_id, entry_id, "entry", path, line)
        for target, line in body.get("scripts", ()):
            dest = unique_name(target, path)
            if dest:
                add_edge(file_id, dest, "entry", path, line)
        for target, line in body.get("imports", ()):
            dest = unique_name(target, path)
            if not dest and not native_structured:
                dest = unique_name(target.rpartition(".")[0], path)
            if dest:
                add_edge(file_id, dest, "imports", path, line)
        for scope, target, line in body.get("bases", ()):
            src = unique_name(prefix + scope, path) if scope else None
            if not src and scope and parsed in ("swift", "objc") and "." in scope:
                src = unique_name(scope.rsplit(".", 1)[-1], path)
            if not src:
                continue
            dest = unique_name(target, path)
            if not dest and not native_structured and "." not in target:
                dest = unique_name(prefix + target, path)
            if not dest:
                short = target.rsplit(".", 1)[-1]
                cands = short_types.get(short, ())
                if len(cands) == 1:
                    dest = cands[0]
            if dest and dest != src:
                add_edge(src, dest, "implements", path, line)
        for scope, target, line in body.get("calls", ()):
            src = unique_name(prefix + scope, path, prefer_same_file=True) if scope else file_id
            if not src and scope and parsed in ("swift", "objc") and "." in scope:
                src = unique_name(scope.rsplit(".", 1)[-1], path, prefer_same_file=True)
            if parsed in ("swift", "objc"):
                dest = resolve_swift_qualified(target, path)
            elif jvm or ("." in target and target in names):
                dest = unique_name(target, path)
            else:
                dest = unique_name(prefix + target, path)
            if src and dest:
                add_edge(src, dest, "tests" if node_role == "test" else "calls", path, line)
        for src_t, dst_t, di_kind, line in body.get("di_bindings", ()):
            src = unique_name(src_t, path)
            if not src:
                s_short = src_t.rsplit(".", 1)[-1]
                s_cands = short_types.get(s_short, ())
                if len(s_cands) == 1:
                    src = s_cands[0]
            dest = unique_name(dst_t, path)
            if not dest:
                d_short = dst_t.rsplit(".", 1)[-1]
                d_cands = short_types.get(d_short, ())
                if len(d_cands) == 1:
                    dest = d_cands[0]
            if src and dest and src != dest:
                add_edge(src, dest, di_kind, path, line)

    # Compute module file/symbol counts & typed DAG rows
    mod_file_counts: Counter = Counter()
    mod_sym_counts: Counter = Counter()
    for path, body in files.items():
        mname = owner_of(path)
        if mname:
            mod_file_counts[mname] += 1
            mod_sym_counts[mname] += len(body.get("definitions", ()))

    known_mod_names = {m["name"] for m in topo_mods if m.get("name")}
    mod_rows = []
    dep_rows = []
    for m in topo_mods:
        mname = m.get("name")
        mpath = m.get("path")
        if not mname or not mpath:
            continue
        mod_rows.append((
            workspace, mname, mpath, str(m.get("manifest") or ""),
            str(m.get("layer") or "domain"),
            canonical(list(m.get("public_surface") or ())),
            int(mod_file_counts[mname]),
            int(mod_sym_counts[mname]),
        ))
        api_set = set(m.get("api_deps") or ())
        for dep in m.get("deps") or ():
            if dep in known_mod_names and dep != mname:
                dep_rows.append((workspace, mname, dep, "api" if dep in api_set else "implementation"))
        for dep in m.get("test_deps") or ():
            if dep in known_mod_names and dep != mname:
                dep_rows.append((workspace, mname, dep, "test"))

    edge_rows = [
        (workspace, src, dest, kind, src_path, canonical(lines))
        for (src, dest, kind), (src_path, lines) in edges.items()
    ]
    implements_count = sum(1 for (_, _, kind) in edges if kind == "implements")
    di_count = sum(1 for (_, _, kind) in edges if kind in ("binds", "provides"))

    with store.transaction():
        store.db.execute("DELETE FROM repo_graph_nodes WHERE workspace=?", (workspace,))
        store.db.execute("DELETE FROM repo_graph_edges WHERE workspace=?", (workspace,))
        store.db.execute("DELETE FROM repo_modules WHERE workspace=?", (workspace,))
        store.db.execute("DELETE FROM repo_module_deps WHERE workspace=?", (workspace,))
        if nodes:
            store.db.executemany(
                "INSERT INTO repo_graph_nodes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                nodes.values(),
            )
        if edge_rows:
            store.db.executemany(
                "INSERT INTO repo_graph_edges VALUES (?,?,?,?,?,?)",
                edge_rows,
            )
        if mod_rows:
            store.db.executemany(
                "INSERT OR REPLACE INTO repo_modules VALUES (?,?,?,?,?,?,?,?)",
                mod_rows,
            )
        if dep_rows:
            store.db.executemany(
                "INSERT OR IGNORE INTO repo_module_deps VALUES (?,?,?,?)",
                dep_rows,
            )

    return {
        "files": len(files),
        "nodes": len(nodes),
        "symbols": len(nodes) - len(files),
        "edges": len(edge_rows),
        "implements_edges": implements_count,
        "di_edges": di_count,
        "modules": len(mod_rows),
        "module_deps": len(dep_rows),
    }


def _walk_workspace_files(root: Path, start_rel: Optional[str], stop: float) -> Tuple[List[str], bool]:
    """Walk all permitted files under root (or start_rel) pruning IGNORED/private/symlinks."""
    discovered: List[str] = []
    if start_rel:
        anchor = root / start_rel
        if anchor.is_symlink() or not anchor.exists():
            return [], False
        if anchor.is_file():
            rel = Path(start_rel)
            return ([start_rel] if permitted(rel) and role(rel) else []), False
        queue: deque = deque([start_rel])
    else:
        queue = deque([""])

    timed_out = False
    while queue:
        if time.monotonic() >= stop:
            timed_out = True
            break
        rel_dir = queue.popleft()
        folder = root / rel_dir if rel_dir else root
        try:
            if folder.resolve() != folder:
                continue
            with os.scandir(folder) as listing:
                subdirs = []
                for entry in listing:
                    if entry.is_symlink():
                        continue
                    name = entry.name
                    if name.lower() in IGNORED or PRIVATE.search(name):
                        continue
                    rel_str = f"{rel_dir}/{name}" if rel_dir else name
                    rel_path = Path(rel_str)
                    if not permitted(rel_path):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(rel_str)
                    elif entry.is_file(follow_symlinks=False) and role(rel_path):
                        discovered.append(rel_str)
                subdirs.sort()
                queue.extend(subdirs)
        except (OSError, RuntimeError):
            continue
    return discovered, timed_out


def sync_repo(store: Store, workspace: str, *, scope: Optional[str] = None,
              max_files: Optional[int] = None, max_bytes: Optional[int] = None,
              max_seconds: int = 180, force: bool = False,
              materialize: bool = True, key: Optional[bytes] = None) -> Dict[str, Any]:
    """Incrementally index the full repository (or one subtree) and materialize SQLite graph tables."""
    load_policy(store, workspace)
    root = Path(store.workspace(workspace)["root"]).resolve()
    require(root.is_dir(), "Workspace root unavailable")
    clean_scope = None
    if scope is not None:
        clean_scope = scope.strip().strip("/").replace("\\", "/")
        require(0 < len(clean_scope) <= 400 and permitted(Path(clean_scope)),
                "Excluded or invalid sync scope")
        raw_anchor = root / clean_scope
        require(not raw_anchor.is_symlink() and raw_anchor.exists(), "Sync scope does not exist")
        require(raw_anchor.resolve() == raw_anchor and raw_anchor.resolve().is_relative_to(root),
                "Source links or out-of-workspace scopes are excluded")
    require(type(max_seconds) is int and 1 <= max_seconds <= 3600, "max_seconds must be 1-3600")
    if max_files is not None:
        require(type(max_files) is int and max_files >= 1, "max_files must be >= 1")
    if max_bytes is not None:
        require(type(max_bytes) is int and max_bytes >= 1, "max_bytes must be >= 1")

    t0 = time.monotonic()
    stop = t0 + max_seconds
    key = key or privacy_key(store)

    idx_row = store.db.execute(
        "SELECT body FROM repo_indexes WHERE workspace=?",
        (workspace,),
    ).fetchone()
    snapshot = json.loads(idx_row["body"]) if idx_row else {}
    cursor = dict(snapshot.get("cursor") or {}) if snapshot.get("format") == FORMAT else {}
    excluded: Dict[str, str] = dict(cursor.get("excluded") or {})
    known = {}
    needs_upgrade: Set[str] = set()
    for r in store.db.execute(
        "SELECT path, stamp, sha256, json_extract(body,'$.parsed') AS parsed FROM repo_files "
        "WHERE workspace=? AND json_extract(body,'$.format')=?",
        (workspace, FORMAT),
    ):
        p = r["path"]
        known[p] = (r["stamp"], r["sha256"])
        low_p = p.lower()
        # Mark cached Swift/ObjC files from legacy regex/metadata summaries for in-place re-parse
        # without dropping out-of-scope or over-budget entries from `selected`.
        if low_p.endswith(".swift") and Path(p).name.lower() not in ("package.swift", "project.swift", "workspace.swift") and r["parsed"] == "declarations":
            needs_upgrade.add(p)
        elif low_p.endswith((".m", ".mm", ".h")) and r["parsed"] == "metadata":
            needs_upgrade.add(p)
    selected: Dict[str, str] = {
        p: sha for p, sha in (snapshot.get("paths") or {}).items()
        if p in known and known[p][1] == sha
    }
    for p, (_, sha) in known.items():
        selected.setdefault(p, sha)

    discovered, walk_timed_out = _walk_workspace_files(root, clean_scope, stop)
    discovered_set = set(discovered)

    reused = 0
    parsed_new = 0
    excluded_new = 0
    unavailable = 0
    bytes_read = 0
    changed_paths: List[str] = []
    budget_hit = walk_timed_out
    pending_batch: List[Tuple[str, str, str, str, str, str]] = []
    saved_at = now()

    def flush_batch() -> None:
        nonlocal pending_batch
        if not pending_batch:
            return
        with store.transaction():
            store.db.executemany("INSERT OR REPLACE INTO repo_files VALUES (?,?,?,?,?,?)", pending_batch)
        pending_batch = []

    for rel in discovered:
        if time.monotonic() >= stop:
            budget_hit = True
            break
        if max_files is not None and parsed_new >= max_files:
            budget_hit = True
            break
        if max_bytes is not None and bytes_read >= max_bytes:
            budget_hit = True
            break
        try:
            full_path = checked_path(root, rel)
            st = full_path.stat()
            fp = stamp(st)
        except (OSError, RuntimeErrorBase, RuntimeError):
            unavailable += 1
            continue
        if not force and rel not in needs_upgrade:
            old = known.get(rel)
            if old is not None and old[0] == fp:
                selected[rel] = old[1]
                reused += 1
                continue
            if excluded.get(rel) == fp:
                continue
        remaining = min(MAX_FILE, (max_bytes - bytes_read) if max_bytes is not None else MAX_FILE)
        if st.st_size > MAX_FILE:
            excluded[rel] = fp
            excluded_new += 1
            continue
        if remaining < st.st_size:
            budget_hit = True
            break
        try:
            data, read_fp = read_file(root, rel, remaining)
        except (OSError, RuntimeErrorBase, RuntimeError):
            unavailable += 1
            continue
        bytes_read += len(data)
        sha = digest(data)
        summary = summarize(Path(rel), data, key)
        if summary is None:
            excluded[rel] = read_fp
            excluded_new += 1
            selected.pop(rel, None)
            continue
        excluded.pop(rel, None)
        if rel in known and known[rel][1] != sha:
            changed_paths.append(rel)
        selected[rel] = sha
        pending_batch.append((workspace, rel, sha, read_fp, canonical(summary), saved_at))
        parsed_new += 1
        if len(pending_batch) >= SYNC_BATCH_SIZE:
            flush_batch()

    flush_batch()

    removed_paths: List[str] = []
    if not walk_timed_out:
        for existing_path in list(selected):
            if clean_scope is not None:
                if existing_path != clean_scope and not existing_path.startswith(clean_scope + "/"):
                    continue
            if existing_path not in discovered_set:
                selected.pop(existing_path, None)
                removed_paths.append(existing_path)
        for ex_path in list(excluded):
            if clean_scope is not None:
                if ex_path != clean_scope and not ex_path.startswith(clean_scope + "/"):
                    continue
            if ex_path not in discovered_set:
                excluded.pop(ex_path, None)

    head = snapshot.get("commit")
    toplevel = _git_toplevel(root)
    if toplevel is not None and time.monotonic() < stop - 2:
        try:
            head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        except (RuntimeErrorBase, UnicodeError):
            pass
    co_changes = snapshot.get("co_changes") or {}
    co_commit = snapshot.get("co_changes_commit")
    if toplevel is not None and time.monotonic() < stop - 6:
        co_changes, co_done = _collect_git_cochanges(root, toplevel, head, snapshot, stop)
        if co_done:
            co_commit = head

    topology = extract_topology(root)
    revision = digest(canonical([workspace, FORMAT, selected]).encode())
    counts = {
        "files": parsed_new,
        "bytes": bytes_read,
        "reused": reused,
        "excluded": excluded_new,
        "unavailable": unavailable,
        "limited": 1 if budget_hit else 0,
        "discovered": len(discovered),
    }
    new_snapshot = {
        "format": FORMAT,
        "commit": head,
        "counts": counts,
        "paths": selected,
        "changed": changed_paths[:500],
        "cursor": {"excluded": excluded},
        "topology": topology,
        "co_changes": co_changes,
        "co_changes_commit": co_commit,
    }
    with store.transaction():
        if removed_paths:
            store.db.executemany(
                "DELETE FROM repo_files WHERE workspace=? AND path=?",
                ((workspace, p) for p in removed_paths),
            )
        store.db.execute(
            "INSERT OR REPLACE INTO repo_indexes VALUES (?,?,?,?)",
            (workspace, revision, canonical(new_snapshot), saved_at),
        )

    mat_stats: Dict[str, int] = {}
    if materialize and (parsed_new > 0 or removed_paths or force or not has_materialized_graph(store, workspace)):
        mat_stats = materialize_graph(store, workspace, topology=topology)
    elif materialize:
        # Refresh module table counts if topology changed even on zero file edits
        mat_stats = {
            "files": len(selected),
            "nodes": store.db.execute("SELECT count(*) FROM repo_graph_nodes WHERE workspace=?", (workspace,)).fetchone()[0],
            "edges": store.db.execute("SELECT count(*) FROM repo_graph_edges WHERE workspace=?", (workspace,)).fetchone()[0],
            "implements_edges": store.db.execute(
                "SELECT count(*) FROM repo_graph_edges WHERE workspace=? AND kind='implements'", (workspace,)
            ).fetchone()[0],
            "modules": store.db.execute("SELECT count(*) FROM repo_modules WHERE workspace=?", (workspace,)).fetchone()[0],
            "module_deps": store.db.execute("SELECT count(*) FROM repo_module_deps WHERE workspace=?", (workspace,)).fetchone()[0],
        }
        mat_stats["symbols"] = max(0, mat_stats["nodes"] - mat_stats["files"])

    from .repo_norms import sync_repo_norms
    norm_stats = sync_repo_norms(store, workspace, root=root, key=key)
    from .repo_post_training import synthesize_module_priors
    prior_stats = synthesize_module_priors(store, workspace, force=force) if materialize else {
        "synthesized": 0, "total_priors": 0,
    }

    return {
        "schema": "llr.repo_sync.v1",
        "workspace": workspace,
        "scope": clean_scope,
        "revision": revision,
        "commit": head,
        "discovered": len(discovered),
        "indexed": len(selected),
        "parsed_new": parsed_new,
        "reused": reused,
        "removed": len(removed_paths),
        "excluded": excluded_new,
        "partial": bool(budget_hit or unavailable),
        "materialized": bool(materialize),
        "norms": norm_stats["norms"],
        "norm_clauses": norm_stats["clauses"],
        "priors_synthesized": prior_stats["synthesized"],
        "total_priors": prior_stats["total_priors"],
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        **mat_stats,
    }


def _load_co_changes(store: Store, workspace: str) -> Dict[str, List[Dict[str, Any]]]:
    row = store.db.execute("SELECT body FROM repo_indexes WHERE workspace=?", (workspace,)).fetchone()
    git_co = (json.loads(row["body"]).get("co_changes") or {}) if row else {}
    act_co = activity_cooccurrences(store, workspace)
    return merge_cooccurrence(("git", git_co), ("activity", act_co)) if (git_co or act_co) else {}


def _resolve_module_row(store: Store, workspace: str, query: str) -> Optional[Dict[str, Any]]:
    clean = query.strip().strip("/").replace("\\", "/")
    rows = store.db.execute(
        "SELECT name, path, manifest, layer, public_surface, file_count, symbol_count "
        "FROM repo_modules WHERE workspace=?",
        (workspace,),
    ).fetchall()
    if not rows:
        return None
    # 1. Exact module name (with or without leading ':')
    for r in rows:
        if r["name"] == query.strip() or r["name"].lstrip(":") == clean.lstrip(":"):
            return dict(r)
    # 2. Exact module path
    for r in rows:
        if r["path"].strip("/") == clean:
            return dict(r)
    # 3. Deepest module owning a file/subpath
    owning = [
        dict(r) for r in rows
        if clean.startswith(r["path"].strip("/") + "/")
    ]
    if owning:
        owning.sort(key=lambda r: -len(r["path"]))
        return owning[0]
    # 4. Unique suffix match (e.g. "core" matching ":core")
    suffix = [dict(r) for r in rows if r["name"].split(":")[-1] == clean or r["path"].split("/")[-1] == clean]
    if len(suffix) == 1:
        return suffix[0]
    return None


def _transitive_dependents(dep_map_rev: Dict[str, Set[str]], start: str) -> Set[str]:
    visited: Set[str] = set()
    queue: deque = deque(dep_map_rev.get(start, ()))
    while queue:
        cur = queue.popleft()
        if cur in visited or cur == start:
            continue
        visited.add(cur)
        for nxt in dep_map_rev.get(cur, ()):
            if nxt not in visited:
                queue.append(nxt)
    return visited


def query_module_dag(store: Store, workspace: str, module_or_path: Optional[str] = None, *,
                     goal: str = "", limit: int = 16) -> Dict[str, Any]:
    """Query declared module DAG (dependencies, blast-radius dependents, layer, public surface)."""
    load_policy(store, workspace)
    mod_rows = store.db.execute(
        "SELECT name, path, manifest, layer, public_surface, file_count, symbol_count "
        "FROM repo_modules WHERE workspace=?",
        (workspace,),
    ).fetchall()
    dep_rows = store.db.execute(
        "SELECT source, target, kind FROM repo_module_deps WHERE workspace=?",
        (workspace,),
    ).fetchall()

    # Fallback: populate repo_modules on demand from repo_indexes.topology if not materialized yet
    if not mod_rows:
        idx = store.db.execute("SELECT body FROM repo_indexes WHERE workspace=?", (workspace,)).fetchone()
        topo = (json.loads(idx["body"]).get("topology") or {}) if idx else {}
        if topo.get("modules"):
            materialize_graph(store, workspace, topology=topo)
            mod_rows = store.db.execute(
                "SELECT name, path, manifest, layer, public_surface, file_count, symbol_count "
                "FROM repo_modules WHERE workspace=?",
                (workspace,),
            ).fetchall()
            dep_rows = store.db.execute(
                "SELECT source, target, kind FROM repo_module_deps WHERE workspace=?",
                (workspace,),
            ).fetchall()

    by_name = {r["name"]: dict(r) for r in mod_rows}
    out_edges: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    in_edges: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    rev_non_test: Dict[str, Set[str]] = defaultdict(set)
    api_dep_count = 0
    for r in dep_rows:
        src, dst, kind = r["source"], r["target"], r["kind"]
        out_edges[src].append((dst, kind))
        in_edges[dst].append((src, kind))
        if kind != "test":
            rev_non_test[dst].add(src)
        if kind == "api":
            api_dep_count += 1

    if module_or_path:
        found = _resolve_module_row(store, workspace, module_or_path)
        require(found is not None, "Unknown module in current topology: " + module_or_path)
        mname = found["name"]
        mpath = found["path"]
        pub = json.loads(found["public_surface"]) if found["public_surface"] else []
        deps_api = sorted(dst for dst, k in out_edges[mname] if k == "api")
        deps_impl = sorted(dst for dst, k in out_edges[mname] if k == "implementation")
        deps_test = sorted(dst for dst, k in out_edges[mname] if k == "test")
        direct_dependents = sorted({src for src, k in in_edges[mname] if k != "test"})
        transitive = _transitive_dependents(rev_non_test, mname)

        # Top hub symbols inside this module (ranked by incoming calls + implements)
        like_pat = mpath.strip("/") + "/%"
        sym_rows = store.db.execute(
            """SELECT n.id, n.name, n.path, n.line,
                      (SELECT count(*) FROM repo_graph_edges e
                        WHERE e.workspace=n.workspace AND e.target=n.id AND e.kind='calls') AS callers,
                      (SELECT count(*) FROM repo_graph_edges e
                        WHERE e.workspace=n.workspace AND e.target=n.id AND e.kind='implements') AS impls
               FROM repo_graph_nodes n
               WHERE n.workspace=? AND n.role='source' AND n.kind='symbol'
                 AND (n.path=? OR n.path LIKE ?)
               ORDER BY (impls * 4 + callers * 2) DESC, n.path ASC, n.line ASC
               LIMIT ?""",
            (workspace, mpath, like_pat, max(1, min(limit, 16))),
        ).fetchall()
        top_symbols = [
            {"name": r["name"], "path": r["path"], "line": r["line"],
             "callers": r["callers"], "implementations": r["impls"]}
            for r in sym_rows
        ]
        from .repo_norms import query_applicable_norms
        seams = query_seams_and_exemplars(store, workspace, mpath, goal=goal, limit=min(limit, 6))
        norms = query_applicable_norms(store, workspace, [mpath], goal=goal, limit=6, clauses_per_doc=3)
        return {
            "schema": "llr.module_dag.v1",
            "workspace": workspace,
            "module": {
                "name": mname, "path": mpath, "manifest": found["manifest"],
                "layer": found["layer"], "public_surface": pub,
                "file_count": found["file_count"], "symbol_count": found["symbol_count"],
            },
            "dependencies": {
                "api": deps_api,
                "implementation": deps_impl,
                "test": deps_test,
            },
            "dependents": {
                "direct_count": len(direct_dependents),
                "transitive_count": len(transitive),
                "direct": direct_dependents[:limit],
            },
            "top_symbols": top_symbols,
            "applicable_norms": norms,
            "architectural_hubs": seams["architectural_hubs"],
            "stateful_singletons": seams["stateful_singletons"],
            "canonical_exemplars": seams["canonical_exemplars"],
        }

    layer_counts = Counter(r["layer"] for r in mod_rows)
    target = goal_terms(goal)
    mod_list = list(by_name.values())
    if target and mod_list:
        mod_terms = [terms(m["name"] + " " + m["path"]) for m in mod_list]
        idf, ratios = term_doc_stats(target, mod_terms)
        scored = []
        for m, mt in zip(mod_list, mod_terms):
            sc = cooccurrence_score(
                target, mt, idf,
                header_terms=terms(m["name"].split(":")[-1].split("/")[-1]),
                df_ratios=ratios,
            )
            scored.append((sc, len(rev_non_test[m["name"]]), m))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2]["path"]))
        chosen = [m for _, _, m in scored[:limit]]
    else:
        mod_list.sort(key=lambda m: (
            -len(rev_non_test[m["name"]]),
            -len(out_edges[m["name"]]),
            -m["file_count"],
            m["path"],
        ))
        chosen = mod_list[:limit]

    formatted = []
    for m in chosen:
        mname = m["name"]
        formatted.append({
            "name": mname, "path": m["path"], "layer": m["layer"],
            "file_count": m["file_count"], "symbol_count": m["symbol_count"],
            "in_degree": len(rev_non_test[mname]),
            "out_degree": sum(1 for _, k in out_edges[mname] if k != "test"),
            "api_deps": sorted(dst for dst, k in out_edges[mname] if k == "api")[:8],
            "public_surface": json.loads(m["public_surface"]) if m["public_surface"] else [],
        })

    return {
        "schema": "llr.module_dag.v1",
        "workspace": workspace,
        "total_modules": len(mod_rows),
        "total_deps": len(dep_rows),
        "api_deps_count": api_dep_count,
        "layer_counts": dict(layer_counts),
        "modules": formatted,
    }


def query_scope_sql(store: Store, workspace: str, scope: str, *,
                    goal: str = "", limit: int = 8) -> Dict[str, Any]:
    """Fast SQL-backed drilldown for one workspace-relative file or directory prefix."""
    load_policy(store, workspace)
    root = Path(store.workspace(workspace)["root"]).resolve()
    clean = scope.strip().strip("/").replace("\\", "/")
    like_pat = clean + "/%"

    file_rows = store.db.execute(
        "SELECT path, stamp FROM repo_files WHERE workspace=? AND (path=? OR path LIKE ?) ORDER BY path",
        (workspace, clean, like_pat),
    ).fetchall()
    stamps = {r["path"]: r["stamp"] for r in file_rows}
    in_scope_files = [r["path"] for r in file_rows]

    node_rows = store.db.execute(
        "SELECT id, path, name, short_name, line, role, kind, flags "
        "FROM repo_graph_nodes WHERE workspace=? AND role='source' AND (path=? OR path LIKE ?)",
        (workspace, clean, like_pat),
    ).fetchall()
    # Keep symbols, plus file nodes for files with no definitions
    has_sym_paths = {r["path"] for r in node_rows if r["kind"] == "symbol"}
    candidates = [
        dict(r) for r in node_rows
        if r["kind"] == "symbol" or r["path"] not in has_sym_paths
    ]

    # Fetch incoming & outgoing edge counts for candidate IDs in chunks
    cand_ids = [c["id"] for c in candidates]
    caller_cnt: Counter = Counter()
    test_cnt: Counter = Counter()
    impl_cnt: Counter = Counter()
    out_cnt: Counter = Counter()
    for start in range(0, len(cand_ids), 400):
        chunk = cand_ids[start:start + 400]
        ph = ",".join("?" for _ in chunk)
        for er in store.db.execute(
            f"SELECT target, kind, count(*) AS c FROM repo_graph_edges "
            f"WHERE workspace=? AND target IN ({ph}) AND kind IN ('calls','tests','implements') "
            f"GROUP BY target, kind",
            (workspace, *chunk),
        ):
            if er["kind"] == "calls":
                caller_cnt[er["target"]] = er["c"]
            elif er["kind"] == "tests":
                test_cnt[er["target"]] = er["c"]
            elif er["kind"] == "implements":
                impl_cnt[er["target"]] = er["c"]
        for er in store.db.execute(
            f"SELECT source, count(*) AS c FROM repo_graph_edges "
            f"WHERE workspace=? AND source IN ({ph}) AND kind IN ('calls','entry') "
            f"GROUP BY source",
            (workspace, *chunk),
        ):
            out_cnt[er["source"]] = er["c"]

    target = goal_terms(goal)
    cand_terms = {c["id"]: terms(c["name"] + " " + c["path"]) for c in candidates} if target else {}
    idf, ratios = term_doc_stats(target, list(cand_terms.values())) if target and cand_terms else ({}, {})

    ranked = []
    for c in candidates:
        cid = c["id"]
        gs = (
            24.0 * cooccurrence_score(
                target, cand_terms[cid], idf,
                header_terms=terms(c["short_name"]), df_ratios=ratios,
            ) if target else 0.0
        )
        score = (gs + 3 * min(4, caller_cnt[cid]) + 2 * min(3, test_cnt[cid])
                 + 4 * min(4, impl_cnt[cid]) + min(5, out_cnt[cid]))
        ranked.append((score, c))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["path"], pair[1]["line"]))

    verified_cache: Dict[str, bool] = {}

    def is_fresh(path: str) -> bool:
        if path not in verified_cache:
            fp = stamps.get(path)
            if fp is None:
                row = store.db.execute(
                    "SELECT stamp FROM repo_files WHERE workspace=? AND path=?",
                    (workspace, path),
                ).fetchone()
                fp = row["stamp"] if row else None
            verified_cache[path] = bool(fp and _current_file_fast(root, path, fp))
        return verified_cache[path]

    symbols = []
    seen_paths: Counter = Counter()
    for _, c in ranked:
        if not is_fresh(c["path"]):
            continue
        if seen_paths[c["path"]] >= 3 and len(ranked) > limit:
            continue
        seen_paths[c["path"]] += 1
        cid = c["id"]
        callers = [
            {"name": r["name"], "path": r["path"], "line": json.loads(r["lines"])[0]}
            for r in store.db.execute(
                "SELECT n.name, n.path, e.lines FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.source "
                "WHERE e.workspace=? AND e.target=? AND e.kind='calls' LIMIT 3",
                (workspace, cid),
            )
        ]
        deps = [
            {"name": r["name"], "path": r["path"], "line": json.loads(r["lines"])[0]}
            for r in store.db.execute(
                "SELECT n.name, n.path, e.lines FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.target "
                "WHERE e.workspace=? AND e.source=? AND e.kind IN ('calls','entry') LIMIT 3",
                (workspace, cid),
            )
        ]
        impls = [
            {"name": r["name"], "path": r["path"], "line": json.loads(r["lines"])[0]}
            for r in store.db.execute(
                "SELECT n.name, n.path, e.lines FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.source "
                "WHERE e.workspace=? AND e.target=? AND e.kind='implements' "
                "ORDER BY (n.role!='source'), (n.path=?), n.name LIMIT 4",
                (workspace, cid, c["path"]),
            )
        ]
        supers = [
            {"name": r["name"], "path": r["path"], "line": r["line"]}
            for r in store.db.execute(
                "SELECT n.name, n.path, n.line FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.target "
                "WHERE e.workspace=? AND e.source=? AND e.kind='implements' LIMIT 3",
                (workspace, cid),
            )
        ]
        tests = [
            {"name": r["name"], "path": r["path"], "line": json.loads(r["lines"])[0]}
            for r in store.db.execute(
                "SELECT n.name, n.path, e.lines FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.source "
                "WHERE e.workspace=? AND e.target=? AND e.kind='tests' LIMIT 3",
                (workspace, cid),
            )
        ]
        symbols.append({
            "name": c["name"], "path": c["path"], "line": c["line"],
            "callers": callers, "dependencies": deps,
            "implementations": impls, "supertypes": supers, "tests": tests,
        })
        if len(symbols) >= limit:
            break

    # Cross-file interfaces/base classes inside scope
    iface_rows = store.db.execute(
        """SELECT t.id, t.name, t.path, t.line, s.name AS impl_name, s.path AS impl_path, s.line AS impl_line
           FROM repo_graph_edges e
           JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target
           JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
           WHERE e.workspace=? AND e.kind='implements'
             AND t.role='source' AND s.role='source' AND s.path != t.path
             AND (t.path=? OR t.path LIKE ?)
           ORDER BY t.name, s.path""",
        (workspace, clean, like_pat),
    ).fetchall()
    iface_map: Dict[str, Dict[str, Any]] = {}
    for r in iface_rows:
        entry = iface_map.setdefault(
            r["id"],
            {"name": r["name"], "path": r["path"], "line": r["line"], "implementations": []},
        )
        if len(entry["implementations"]) < 6:
            entry["implementations"].append({
                "name": r["impl_name"], "path": r["impl_path"], "line": r["impl_line"],
            })
    interfaces = sorted(iface_map.values(), key=lambda x: (-len(x["implementations"]), x["name"]))[:8]

    co_map = _load_co_changes(store, workspace)
    companions, seen_comp = [], set()
    for p in in_scope_files:
        for comp in co_map.get(p, ())[:4]:
            pair = (p, comp["path"])
            if pair not in seen_comp:
                seen_comp.add(pair)
                companions.append({"source_path": p, **comp})
            if len(companions) >= 8:
                break
        if len(companions) >= 8:
            break

    matching_mods = [
        {"name": r["name"], "path": r["path"], "layer": r["layer"],
         "file_count": r["file_count"], "symbol_count": r["symbol_count"]}
        for r in store.db.execute(
            "SELECT name, path, layer, file_count, symbol_count FROM repo_modules WHERE workspace=?",
            (workspace,),
        )
        if r["path"] == clean or r["path"].startswith(clean + "/") or clean.startswith(r["path"] + "/")
    ][:8]

    from .repo_norms import query_applicable_norms
    seams = query_seams_and_exemplars(store, workspace, clean, goal=goal, limit=min(limit, 6))
    norms = query_applicable_norms(store, workspace, [clean], goal=goal, limit=6, clauses_per_doc=3)

    return {
        "scope": clean,
        "files_indexed": len(in_scope_files),
        "modules": matching_mods,
        "symbols": symbols,
        "interfaces": interfaces,
        "companions": companions,
        "applicable_norms": norms,
        "architectural_hubs": seams["architectural_hubs"],
        "stateful_singletons": seams["stateful_singletons"],
        "canonical_exemplars": seams["canonical_exemplars"],
    }


def query_seams_and_exemplars(store: Store, workspace: str, scope_prefix: str, *,
                              goal: str = "", limit: int = 6) -> Dict[str, Any]:
    """Compute Architectural Hubs (seams/DI), stateful/threading contracts, and Canonical Exemplars in scope."""
    clean = scope_prefix.strip().strip("/").replace("\\", "/")
    if clean in ("", "."):
        rows = store.db.execute(
            "SELECT id, path, name, short_name, line, flags FROM repo_graph_nodes "
            "WHERE workspace=? AND role='source' AND kind='symbol'",
            (workspace,),
        ).fetchall()
    else:
        lo_pat, hi_pat = clean + "/", clean + "0"
        rows = store.db.execute(
            "SELECT id, path, name, short_name, line, flags FROM repo_graph_nodes "
            "WHERE workspace=? AND (path=? OR (path >= ? AND path < ?)) "
            "AND role='source' AND kind='symbol'",
            (workspace, clean, lo_pat, hi_pat),
        ).fetchall()
    if not rows:
        return {"architectural_hubs": [], "stateful_singletons": [], "canonical_exemplars": []}

    parsed_nodes = []
    node_ids = []
    stateful_singletons = []
    for r in rows:
        flags = json.loads(r["flags"]) if r["flags"] else {}
        anns = list(flags.get("annotations") or ())
        struct = flags.get("structure") or {}
        rec = {
            "id": r["id"], "path": r["path"], "name": r["name"],
            "short_name": r["short_name"], "line": r["line"],
            "is_class": bool(flags.get("class") or flags.get("declaration") in ("class", "interface", "protocol", "actor", "struct", "enum")),
            "annotations": anns, "has_lock": "lock" in struct, "is_actor": "actor" in struct or "Actor" in anns,
        }
        parsed_nodes.append(rec)
        node_ids.append(r["id"])
        markers = [a for a in anns if a in (
            "Singleton", "MainThread", "UiThread", "WorkerThread", "GuardedBy",
            "MainActor", "globalActor", "Actor", "Observable", "StateObject", "Published",
        )]
        if rec["has_lock"]:
            markers.append("synchronized")
        if rec["is_actor"] and "Actor" not in markers:
            markers.append("actor")
        if markers and len(stateful_singletons) < 12:
            stateful_singletons.append({
                "name": rec["name"], "path": rec["path"], "line": rec["line"], "markers": markers,
            })

    # Aggregate incoming cross-file calls, implements, and DI bindings for symbols in scope
    in_calls: Counter = Counter()
    in_caller_files: Counter = Counter()
    in_impls: Counter = Counter()
    in_di: Counter = Counter()
    out_impls_by_path: Dict[str, Set[str]] = defaultdict(set)
    out_calls_by_path: Counter = Counter()
    di_targets_by_src: Dict[str, List[str]] = defaultdict(list)

    for start in range(0, len(node_ids), 400):
        chunk = node_ids[start:start + 400]
        ph = ",".join("?" for _ in chunk)
        for er in store.db.execute(
            f"SELECT e.target, e.kind, count(*) AS c, "
            f"count(DISTINCT CASE WHEN e.path != t.path THEN e.path END) AS xfiles "
            f"FROM repo_graph_edges e "
            f"JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target "
            f"WHERE e.workspace=? AND e.target IN ({ph}) AND e.kind IN ('calls','implements','binds','provides') "
            f"GROUP BY e.target, e.kind",
            (workspace, *chunk),
        ):
            if er["kind"] == "calls":
                in_calls[er["target"]] = er["c"]
                in_caller_files[er["target"]] = er["xfiles"]
            elif er["kind"] == "implements":
                in_impls[er["target"]] = er["c"]
            else:
                in_di[er["target"]] += er["c"]
        for er in store.db.execute(
            f"SELECT e.source, e.kind, s.path AS src_path, t.short_name AS tgt_short "
            f"FROM repo_graph_edges e "
            f"JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source "
            f"JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target "
            f"WHERE e.workspace=? AND e.source IN ({ph}) AND e.kind IN ('implements','calls','binds','provides')",
            (workspace, *chunk),
        ):
            if er["kind"] == "implements":
                out_impls_by_path[er["src_path"]].add(er["tgt_short"])
            elif er["kind"] == "calls":
                out_calls_by_path[er["src_path"]] += 1
            else:
                if len(di_targets_by_src[er["source"]]) < 6:
                    di_targets_by_src[er["source"]].append(f"{er['kind']}:{er['tgt_short']}")

    generic_leaf_names = frozenset((
        "success", "failure", "error", "loading", "empty", "none", "unknown", "idle", "ready",
        "send", "call", "invoke", "run", "get", "set", "apply", "build", "create", "copy",
        "equals", "hashcode", "tostring", "close", "dispose", "start", "stop", "reset",
    ))
    target = goal_terms(goal)
    # 1. Architectural Hubs (type-first: interfaces, DI modules, singletons, cross-file coordinators)
    hub_scored = []
    for rec in parsed_nodes:
        nid = rec["id"]
        anns = set(rec["annotations"])
        short_low = rec["short_name"].lower()
        di_cnt = in_di[nid] + len(di_targets_by_src.get(nid, ()))
        xfiles = in_caller_files[nid]
        has_structural_role = (
            in_impls[nid] >= 1 or di_cnt >= 1
            or "Module" in anns or "Singleton" in anns
            or rec["is_actor"] or "MainActor" in anns
        )
        if not has_structural_role:
            if short_low in generic_leaf_names:
                continue
            if not rec["is_class"] and xfiles < 3:
                continue
            if rec["is_class"] and xfiles < 2:
                continue
        goal_hit = len(target & terms(rec["name"] + " " + rec["path"])) if target else 0
        score = (
            in_impls[nid] * 5.0 + di_cnt * 4.0 + min(xfiles, 15) * 2.5
            + (5.0 if "Module" in anns else 0.0)
            + (4.0 if "Singleton" in anns else 0.0)
            + (3.0 if rec["is_class"] else 0.0)
            + goal_hit * 5.0
        )
        hub_scored.append((score, rec, di_cnt))
    hub_scored.sort(key=lambda item: (-item[0], item[1]["path"], item[1]["line"]))
    architectural_hubs = []
    seen_hub_names: Set[str] = set()
    for _, rec, di_cnt in hub_scored:
        if rec["name"] in seen_hub_names:
            continue
        seen_hub_names.add(rec["name"])
        entry = {
            "name": rec["name"], "path": rec["path"], "line": rec["line"],
            "implementations": in_impls[rec["id"]],
            "callers": in_calls[rec["id"]],
            "di_bindings": di_cnt,
        }
        if rec["annotations"]:
            entry["annotations"] = rec["annotations"]
        if di_targets_by_src.get(rec["id"]):
            entry["di_targets"] = di_targets_by_src[rec["id"]][:4]
        architectural_hubs.append(entry)
        if len(architectural_hubs) >= limit:
            break

    # 2. Canonical Exemplars (source files implementing the module's seams with strong connectivity)
    by_path_classes: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in parsed_nodes:
        if rec["is_class"]:
            by_path_classes[rec["path"]].append(rec)
    exemplar_scored = []
    for p, classes in by_path_classes.items():
        impls_here = sorted(out_impls_by_path.get(p, ()))
        calls_here = out_calls_by_path[p]
        anns_here = sorted({a for c in classes for a in c["annotations"]})
        if not impls_here and calls_here < 2 and "Inject" not in anns_here:
            continue
        goal_hit = len(target & terms(p + " " + " ".join(c["short_name"] for c in classes))) if target else 0
        sc = (
            len(impls_here) * 4.0 + min(calls_here, 10) * 1.0
            + (3.0 if "Inject" in anns_here else 0.0)
            + (2.0 if "Module" in anns_here else 0.0)
            + goal_hit * 5.0
        )
        exemplar_scored.append((sc, p, impls_here, anns_here, classes[0]["short_name"]))
    exemplar_scored.sort(key=lambda item: (-item[0], item[1]))
    canonical_exemplars = [
        {
            "path": p, "primary_symbol": primary,
            "implements": impls_here[:4],
            "annotations": anns_here[:4],
        }
        for _, p, impls_here, anns_here, primary in exemplar_scored[:min(limit, 4)]
    ]

    return {
        "architectural_hubs": architectural_hubs,
        "stateful_singletons": stateful_singletons[:8],
        "canonical_exemplars": canonical_exemplars,
    }


def detect_stateful_contracts(store: Store, workspace: str,
                              changed_files: Sequence[str]) -> List[Dict[str, Any]]:
    """Identify @Singleton / @MainThread / @MainActor / actor / lock-guarded declarations inside changed files."""
    clean = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    if not clean:
        return []
    found = []
    for start in range(0, len(clean), 200):
        chunk = clean[start:start + 200]
        ph = ",".join("?" for _ in chunk)
        for r in store.db.execute(
            f"SELECT path, name, line, flags FROM repo_graph_nodes "
            f"WHERE workspace=? AND kind='symbol' AND role='source' AND path IN ({ph})",
            (workspace, *chunk),
        ):
            flags = json.loads(r["flags"]) if r["flags"] else {}
            anns = set(flags.get("annotations") or ())
            struct = flags.get("structure") or {}
            markers = sorted(anns & {
                "Singleton", "MainThread", "UiThread", "WorkerThread", "GuardedBy",
                "MainActor", "globalActor", "Actor", "Observable", "StateObject", "Published",
            })
            if "lock" in struct:
                markers.append("synchronized")
            if "actor" in struct and "Actor" not in markers:
                markers.append("actor")
            if markers:
                found.append({"path": r["path"], "name": r["name"], "line": r["line"], "markers": markers})
    return found[:8]


def find_cross_module_callees(store: Store, workspace: str, changed_files: Sequence[str], *,
                              limit: int = 4) -> List[Dict[str, Any]]:
    """Find direct cross-module callees/implementations invoked by changed source files."""
    clean = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    if not clean:
        return []
    mod_rows = store.db.execute(
        "SELECT name, path FROM repo_modules WHERE workspace=?", (workspace,),
    ).fetchall()
    if not mod_rows:
        return []
    owner_of = _module_owner_fn([dict(r) for r in mod_rows])
    results: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for p in clean:
        src_mod = owner_of(p)
        if not src_mod:
            continue
        rows = store.db.execute(
            """SELECT e.kind, e.lines, t.name AS target_symbol, t.path AS target_path, t.line AS target_line
               FROM repo_graph_edges e
               JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
               JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target
               WHERE e.workspace=? AND s.path=? AND s.role='source' AND t.role='source'
                 AND e.kind IN ('calls', 'implements') AND t.path != s.path
               LIMIT 40""",
            (workspace, p),
        ).fetchall()
        for r in rows:
            dst_mod = owner_of(r["target_path"])
            if not dst_mod or dst_mod == src_mod:
                continue
            key = (p, r["target_path"])
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "source_path": p,
                "source_module": src_mod,
                "target_symbol": r["target_symbol"],
                "target_path": r["target_path"],
                "target_line": r["target_line"],
                "target_module": dst_mod,
                "edge_kind": r["kind"],
            })
            if len(results) >= limit:
                return results
    return results


_CONTRACT_CALLEE_RE = re.compile(
    r"(?i)(?:UseCase|Repository|Store|Manager|Provider|Controller|Client|Handler|Coordinator|"
    r"Registry|Module|Service|Adapter|Dispatcher|StateFlow|Cache|Policy|Validator|Renderer|"
    r"Protocol|ViewModel|Interactor|Router|Presenter|DataSource|Factory|Engine|Bridge|Delegate)"
)


def find_one_hop_callee_and_impl_contracts(
    store: Store,
    workspace: str,
    changed_files: Sequence[str],
    *,
    limit: int = 4,
) -> Dict[str, List[Dict[str, Any]]]:
    """Find 1-hop same-module stateful/coordinator callees and multi-implementation interfaces touched by changed files."""
    clean = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    if not clean:
        return {"same_module_callees": [], "referenced_interface_impls": []}
    changed_set = set(clean)
    mod_rows = store.db.execute(
        "SELECT name, path FROM repo_modules WHERE workspace=?", (workspace,),
    ).fetchall()
    owner_of = _module_owner_fn([dict(r) for r in mod_rows]) if mod_rows else (lambda _p: None)

    same_mod_callees: List[Dict[str, Any]] = []
    seen_callee: Set[str] = set()
    iface_targets: Dict[str, Dict[str, Any]] = {}
    parent_type_lookups: Set[Tuple[str, str]] = set()

    for p in clean[:20]:
        src_mod = owner_of(p)
        rows = store.db.execute(
            """SELECT e.kind, t.id AS target_id, t.name AS target_symbol, t.short_name,
                      t.path AS target_path, t.line AS target_line, t.flags
               FROM repo_graph_edges e
               JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
               JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target
               WHERE e.workspace=? AND s.path=? AND s.role='source' AND t.role='source'
                 AND e.kind IN ('calls', 'implements') AND t.path != s.path
               LIMIT 60""",
            (workspace, p),
        ).fetchall()
        for r in rows:
            tpath = r["target_path"]
            tid = r["target_id"]
            if tpath not in changed_set and len(same_mod_callees) < limit and tpath not in seen_callee:
                dst_mod = owner_of(tpath)
                if src_mod and dst_mod == src_mod:
                    flags = json.loads(r["flags"]) if r["flags"] else {}
                    anns = set(flags.get("annotations") or ())
                    struct = flags.get("structure") or {}
                    is_contract = bool(
                        _CONTRACT_CALLEE_RE.search(r["short_name"])
                        or _CONTRACT_CALLEE_RE.search(Path(tpath).stem)
                        or ("lock" in struct)
                        or ("actor" in struct)
                        or (anns & {"Singleton", "MainThread", "UiThread", "GuardedBy", "MainActor", "globalActor", "Actor"})
                    )
                    if is_contract:
                        seen_callee.add(tpath)
                        same_mod_callees.append({
                            "source_path": p,
                            "module": src_mod,
                            "target_symbol": r["target_symbol"],
                            "target_path": tpath,
                            "target_line": r["target_line"],
                        })
            if tid not in iface_targets:
                iface_targets[tid] = {
                    "interface": r["target_symbol"],
                    "short_name": r["short_name"],
                    "path": tpath,
                    "line": r["target_line"],
                }
            if "." in r["target_symbol"]:
                parent_type_lookups.add((tpath, r["target_symbol"].rsplit(".", 1)[0]))

    # Resolve enclosing interface/type nodes when changed files call a method on an interface (e.g. Foo.bar -> Foo).
    for tpath, parent_qname in list(parent_type_lookups)[:60]:
        prow = store.db.execute(
            "SELECT id, name, short_name, path, line FROM repo_graph_nodes "
            "WHERE workspace=? AND path=? AND name=? AND kind='symbol' AND role='source' LIMIT 1",
            (workspace, tpath, parent_qname),
        ).fetchone()
        if prow is not None and prow["id"] not in iface_targets:
            iface_targets[prow["id"]] = {
                "interface": prow["name"],
                "short_name": prow["short_name"],
                "path": prow["path"],
                "line": prow["line"],
            }

    # Check which referenced target types have 2..40 concrete implementations (skips ultra-generic framework base classes)
    referenced_impls: List[Dict[str, Any]] = []
    target_ids = list(iface_targets.keys())[:80]
    for start in range(0, len(target_ids), 200):
        chunk = target_ids[start:start + 200]
        ph = ",".join("?" for _ in chunk)
        for er in store.db.execute(
            f"""SELECT e.target, count(DISTINCT s.path) AS impl_cnt
                FROM repo_graph_edges e
                JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
                WHERE e.workspace=? AND e.target IN ({ph}) AND e.kind='implements' AND s.role='source'
                GROUP BY e.target
                HAVING impl_cnt BETWEEN 2 AND 40
                ORDER BY impl_cnt DESC
                LIMIT ?""",
            (workspace, *chunk, limit),
        ):
            meta = iface_targets[er["target"]]
            sample_rows = store.db.execute(
                """SELECT DISTINCT s.name, s.path, s.line
                   FROM repo_graph_edges e
                   JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
                   WHERE e.workspace=? AND e.target=? AND e.kind='implements' AND s.role='source'
                   ORDER BY s.path ASC LIMIT 4""",
                (workspace, er["target"]),
            ).fetchall()
            referenced_impls.append({
                "interface": meta["interface"],
                "short_name": meta["short_name"],
                "path": meta["path"],
                "line": meta["line"],
                "impl_count": er["impl_cnt"],
                "sample_impls": [f"{sr['path']}:{sr['line']}" for sr in sample_rows],
            })
            if len(referenced_impls) >= limit:
                break
        if len(referenced_impls) >= limit:
            break

    return {
        "same_module_callees": same_mod_callees[:limit],
        "referenced_interface_impls": referenced_impls[:limit],
    }


def find_shared_surface_callers(store: Store, workspace: str, changed_files: Sequence[str], *,
                                min_caller_files: int = 2, limit: int = 4) -> List[Dict[str, Any]]:
    """Find symbols in changed files that act as shared surfaces invoked by multiple external source files."""
    clean = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    if not clean:
        return []
    mod_rows = store.db.execute(
        "SELECT name, path FROM repo_modules WHERE workspace=?", (workspace,),
    ).fetchall()
    owner_of = _module_owner_fn([dict(r) for r in mod_rows]) if mod_rows else (lambda _p: None)
    generic_names = frozenset((
        "get", "set", "run", "call", "apply", "build", "create", "copy", "close", "dispose",
        "start", "stop", "reset", "clear", "init", "equals", "hashcode", "tostring", "invoke",
    ))

    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    seen_sym: Set[str] = set()
    for start in range(0, len(clean), 200):
        chunk = clean[start:start + 200]
        ph = ",".join("?" for _ in chunk)
        rows = store.db.execute(
            f"""SELECT t.id, t.name, t.short_name, t.path, t.line,
                       count(DISTINCT s.path) AS caller_files
                FROM repo_graph_nodes t
                JOIN repo_graph_edges e ON e.workspace=t.workspace AND e.target=t.id
                JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
                WHERE t.workspace=? AND t.kind='symbol' AND t.role='source'
                  AND t.path IN ({ph})
                  AND e.kind IN ('calls', 'implements')
                  AND s.role='source' AND s.path != t.path
                GROUP BY t.id
                HAVING caller_files >= ?
                ORDER BY caller_files DESC, t.path ASC, t.line ASC
                LIMIT 32""",
            (workspace, *chunk, max(1, min_caller_files)),
        ).fetchall()
        for r in rows:
            if r["short_name"].lower() in generic_names or r["id"] in seen_sym:
                continue
            seen_sym.add(r["id"])
            caller_rows = store.db.execute(
                """SELECT DISTINCT s.path, e.lines
                   FROM repo_graph_edges e
                   JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
                   WHERE e.workspace=? AND e.target=? AND e.kind IN ('calls', 'implements')
                     AND s.role='source' AND s.path != ?
                   ORDER BY s.path ASC LIMIT 12""",
                (workspace, r["id"], r["path"]),
            ).fetchall()
            caller_mods = sorted({m for cr in caller_rows for m in (owner_of(cr["path"]),) if m})
            sample_callers = [
                f"{cr['path']}:{json.loads(cr['lines'])[0]}"
                for cr in caller_rows[:4]
            ]
            entry = {
                "symbol": r["name"],
                "short_name": r["short_name"],
                "path": r["path"],
                "line": r["line"],
                "caller_files_count": r["caller_files"],
                "caller_modules": caller_mods[:6],
                "sample_callers": sample_callers,
            }
            candidates.append((len(caller_mods), r["caller_files"], entry))
    candidates.sort(key=lambda item: (-item[0], -item[1], item[2]["path"], item[2]["line"]))
    return [entry for _, _, entry in candidates[:limit]]


_SEMANTIC_PASCAL_RE = re.compile(r"\b([A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)\b")
_SEMANTIC_SNAKE_RE = re.compile(r"\b([A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]+)+)\b")
_SEMANTIC_QUOTED_RE = re.compile(r"""["']([A-Z][A-Za-z0-9_.-]{7,96})["']""")
_SEMANTIC_GENERIC_TOKENS = frozenset((
    "IllegalArgumentException", "IllegalStateException", "NullPointerException",
    "UnsupportedOperationException", "IndexOutOfBoundsException", "RuntimeException",
    "CancellationException", "CoroutineDispatcher", "CoroutineScope", "SupervisorJob",
    "MutableStateFlow", "StateFlow", "MutableSharedFlow", "SharedFlow",
    "ConcurrentHashMap", "LinkedHashMap", "LinkedHashSet", "ArrayDeque", "CopyOnWriteArrayList",
    "ExperimentalCoroutinesApi", "UnconfinedTestDispatcher", "StandardTestDispatcher",
    "SavedStateHandle", "ViewModelProvider", "ComponentActivity", "ApplicationContext",
    "LaunchedEffect", "DisposableEffect", "SideEffect", "RememberSaveable", "LiveRegionMode",
    "SemanticsProperties", "ContentDescription", "AnimatedVisibility", "LazyColumn",
    "SharedPreferences", "DataStore", "OkHttpClient", "JsonObject", "JsonElement", "JsonPrimitive",
    "NonCancellable", "CompletableDeferred", "DeprecationLevel", "SerializedName",
    "StringBuilder", "AtomicBoolean", "AtomicInteger", "AtomicReference", "AtomicLong",
    "ObservableObject", "ViewController", "UIViewController", "DispatchQueue", "UserDefaults",
    "NotificationCenter", "AnyCancellable", "CurrentValueSubject", "PassthroughSubject",
    "TaskGroup", "CheckedContinuation", "UnsafeContinuation", "OSAllocatedUnfairLock",
    "CodingKeys", "LocalizedError", "NSObject", "XCTestCase",
))
_GATE_SIGNAL_RE = re.compile(r"(?i)(?:FeatureGate|ChangeGate|KillSwitch|FeatureFlag|PlatFG|ExperimentFlag|\b[A-Z][A-Za-z0-9]+CG\b)")
_TELEMETRY_SIGNAL_RE = re.compile(r"(?i)(?:Telemetry|Metrics|Analytics|AppBoot|Performance|Checkpoint|LandingView|DataBag|LogEvent)")
_COMPANION_DOC_EXTS = frozenset((".md", ".kql", ".sql"))
_COMPANION_MAX_FILES = 300
_COMPANION_MAX_DIRS = 128
_COMPANION_MAX_EXAMINED = 2000
_COMPANION_MAX_BYTES = 1_048_576
_COMPANION_MAX_DIFF_SCAN = 262_144
_COMPANION_MAX_DIFF_CHARS = 32_000


def find_semantic_doc_and_query_companions(
    store: Store,
    workspace: str,
    changed_files: Sequence[str],
    diff_text: str = "",
    *,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """Find docs (*.md) and analytics queries (*.kql/*.sql) referencing symbols/gates/telemetry touched in a diff."""
    clean = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    if not clean:
        return []
    ws_root = Path(store.workspace(workspace)["root"]).resolve()
    if not ws_root.is_dir():
        return []
    git_root = _git_toplevel(ws_root)
    boundary = git_root.resolve() if git_root and git_root.is_dir() else ws_root

    def _is_test_path(p: str) -> bool:
        norm = p.replace("\\", "/")
        parts = [seg for seg in norm.split("/") if seg]
        if any(seg.lower() in ("test", "tests", "androidtest", "uitests", "unittests", "__tests__")
               or seg.lower().endswith(("tests", "uitests", "unittests")) for seg in parts[:-1]):
            return True
        stem = Path(norm).stem
        return bool(re.search(r"(?:^test_|_tests?$|\.test$|\.spec$|(?<=[a-z0-9])Tests?$|^Tests?$)", stem))

    prod_files = [p for p in clean if not _is_test_path(p)] or clean
    changed_norm = set(clean)

    # 1. Extract high-salience identifiers from changed production stems and diff +/- lines
    stems: Set[str] = set()
    tokens: Set[str] = set()
    for p in prod_files:
        stem = Path(p).stem
        if len(stem) >= 6 and stem not in _SEMANTIC_GENERIC_TOKENS and _SEMANTIC_PASCAL_RE.fullmatch(stem):
            stems.add(stem)
            tokens.add(stem)
    diff_lines = []
    collected_chars = 0
    for raw in (diff_text or "")[:_COMPANION_MAX_DIFF_SCAN].splitlines():
        if raw.startswith(("+++", "---", "@@", "diff --git")):
            continue
        if raw.startswith(("+", "-")):
            line_body = raw[1:]
            diff_lines.append(line_body)
            collected_chars += len(line_body) + 1
            if collected_chars >= _COMPANION_MAX_DIFF_CHARS:
                break
    diff_body = "\n".join(diff_lines)[:_COMPANION_MAX_DIFF_CHARS]
    for rx in (_SEMANTIC_PASCAL_RE, _SEMANTIC_SNAKE_RE, _SEMANTIC_QUOTED_RE):
        for m in rx.finditer(diff_body):
            tok = m.group(1)
            if len(tok) >= 8 and tok not in _SEMANTIC_GENERIC_TOKENS:
                tokens.add(tok)
                if "." in tok:
                    tail = tok.rsplit(".", 1)[-1]
                    if len(tail) >= 8 and tail not in _SEMANTIC_GENERIC_TOKENS:
                        tokens.add(tail)

    signal_corpus = " ".join(prod_files) + "\n" + diff_body
    is_gate_change = bool(_GATE_SIGNAL_RE.search(signal_corpus))
    is_telemetry_change = bool(_TELEMETRY_SIGNAL_RE.search(signal_corpus))
    if not tokens and not is_gate_change:
        return []

    # 2. Gather bounded candidate doc/query paths (indexed norms + docs/ under ws_root, parent, & touched modules)
    cand_paths: List[Path] = []
    seen_real: Set[Path] = set()

    def _add_candidate(path_obj: Path) -> None:
        if len(cand_paths) >= _COMPANION_MAX_FILES:
            return
        try:
            if path_obj.is_symlink():
                return
            resolved = path_obj.resolve()
            resolved.relative_to(boundary)
            if resolved in seen_real or not resolved.is_file():
                return
            if resolved.suffix.lower() not in _COMPANION_DOC_EXTS:
                return
            if resolved.stat().st_size > _COMPANION_MAX_BYTES:
                return
        except (OSError, ValueError):
            return
        seen_real.add(resolved)
        cand_paths.append(resolved)

    # Source A: already-indexed workspace norm docs (excluding generic instruction/copilot guides)
    for row in store.db.execute("SELECT path FROM repo_norms WHERE workspace=? LIMIT 200", (workspace,)):
        rel = row["path"]
        low = rel.lower()
        if ".github/" in low or low.endswith(("agents.md", "claude.md")):
            continue
        p = (ws_root / rel) if not rel.startswith("../") else (ws_root / rel)
        _add_candidate(p)

    # Source B: bounded walk of docs/ directories near workspace & touched modules (strictly symlink-safe)
    doc_dirs: List[Path] = []
    seen_doc_dirs: Set[Path] = set()

    def _add_doc_dir(dir_obj: Path) -> None:
        try:
            if dir_obj.is_symlink() or not dir_obj.is_dir():
                return
            resolved = dir_obj.resolve()
            resolved.relative_to(boundary)
            if resolved not in seen_doc_dirs:
                seen_doc_dirs.add(resolved)
                doc_dirs.append(resolved)
        except (OSError, ValueError):
            return

    for base in (ws_root, ws_root.parent):
        _add_doc_dir(base / "docs")
    for pf in prod_files[:10]:
        parts = Path(pf).parts
        if len(parts) >= 2:
            for depth in (1, 2):
                _add_doc_dir(ws_root / Path(*parts[:depth]) / "docs")

    skip_dirs = {".git", "node_modules", "build", "target", ".gradle", "__pycache__"}
    visited_dirs = 0
    examined_entries = 0
    for droot in doc_dirs:
        if len(cand_paths) >= _COMPANION_MAX_FILES or visited_dirs >= _COMPANION_MAX_DIRS or examined_entries >= _COMPANION_MAX_EXAMINED:
            break
        for r, dirs, files in os.walk(droot, followlinks=False):
            visited_dirs += 1
            if visited_dirs > _COMPANION_MAX_DIRS or len(cand_paths) >= _COMPANION_MAX_FILES or examined_entries >= _COMPANION_MAX_EXAMINED:
                dirs[:] = []
                break
            r_path = Path(r)
            dirs[:] = sorted(
                d for d in dirs
                if d not in skip_dirs and not d.startswith(".") and not (r_path / d).is_symlink()
            )
            for fn in sorted(files[:_COMPANION_MAX_EXAMINED]):
                examined_entries += 1
                if len(cand_paths) >= _COMPANION_MAX_FILES or examined_entries >= _COMPANION_MAX_EXAMINED:
                    break
                if Path(fn).suffix.lower() in _COMPANION_DOC_EXTS:
                    _add_candidate(r_path / fn)

    # 3. Match candidate docs/queries against extracted tokens & gate/telemetry semantics
    def _display_rel(resolved: Path) -> str:
        try:
            return resolved.relative_to(ws_root).as_posix()
        except ValueError:
            try:
                return resolved.relative_to(boundary).as_posix()
            except ValueError:
                return resolved.name

    def _already_changed(rel_path: str) -> bool:
        if rel_path in changed_norm:
            return True
        return any(cf.endswith("/" + rel_path) or rel_path.endswith("/" + cf) for cf in changed_norm)

    ranked: List[Tuple[int, Dict[str, Any]]] = []
    top_tokens = sorted(tokens, key=lambda t: (-len(t), t))[:60]
    for cand in cand_paths:
        rel = _display_rel(cand)
        if _already_changed(rel):
            continue
        name_low = cand.name.lower()
        ext = cand.suffix.lower()
        is_query = ext in (".kql", ".sql")
        try:
            content = cand.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        matched = [
            t for t in top_tokens
            if t in content and re.search(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", content)
        ]
        stem_hits = [t for t in matched if t in stems]
        gate_doc_hit = is_gate_change and not is_query and ("gate" in name_low or "flag" in name_low)
        if name_low in ("readme.md", "changelog.md", "license.md") and len(matched) < 2:
            continue
        if is_query:
            if not matched or (not is_telemetry_change and len(matched) < 2):
                continue
        elif not matched and not gate_doc_hit:
            continue
        score = len(matched) * 3 + len(stem_hits) * 4 + (3 if is_query else 0) + (5 if gate_doc_hit else 0)
        reason = (
            f"references {', '.join(matched[:4])}"
            if matched
            else "workspace gate/flag documentation while diff modifies feature/change gates"
        )
        ranked.append((
            score,
            {
                "path": rel,
                "kind": "query" if is_query else "doc",
                "matched_tokens": matched[:6],
                "reason": reason,
            },
        ))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["path"]))
    return [item for _, item in ranked[:limit]]


def query_symbol_sql(store: Store, workspace: str, subject: str) -> Optional[Dict[str, Any]]:
    """Fast SQL lookup for one symbol by id, qualified name, or unique short name."""
    load_policy(store, workspace)
    row = store.db.execute(
        "SELECT id, path, name, short_name, line, role, kind, flags "
        "FROM repo_graph_nodes WHERE workspace=? AND (id=? OR name=?) LIMIT 2",
        (workspace, subject, subject),
    ).fetchall()
    if len(row) != 1:
        row = store.db.execute(
            "SELECT id, path, name, short_name, line, role, kind, flags "
            "FROM repo_graph_nodes WHERE workspace=? AND short_name=? AND role='source' LIMIT 2",
            (workspace, subject),
        ).fetchall()
        if len(row) != 1:
            return None
    node = dict(row[0])
    nid = node["id"]

    def fetch_rel(direction: str, kinds: Tuple[str, ...], lim: int) -> List[Dict[str, Any]]:
        ph = ",".join("?" for _ in kinds)
        if direction == "in":
            sql = (f"SELECT n.name, n.path, n.line, e.kind, e.lines FROM repo_graph_edges e "
                   f"JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.source "
                   f"WHERE e.workspace=? AND e.target=? AND e.kind IN ({ph}) LIMIT ?")
        else:
            sql = (f"SELECT n.name, n.path, n.line, e.kind, e.lines FROM repo_graph_edges e "
                   f"JOIN repo_graph_nodes n ON n.workspace=e.workspace AND n.id=e.target "
                   f"WHERE e.workspace=? AND e.source=? AND e.kind IN ({ph}) LIMIT ?")
        return [
            {"name": r["name"], "path": r["path"], "line": json.loads(r["lines"])[0], "relation": r["kind"]}
            for r in store.db.execute(sql, (workspace, nid, *kinds, lim))
        ]

    mod = _resolve_module_row(store, workspace, node["path"])
    co_map = _load_co_changes(store, workspace)
    return {
        "schema": "llr.symbol_sql.v1",
        "workspace": workspace,
        "symbol": {"id": nid, "name": node["name"], "path": node["path"], "line": node["line"], "role": node["role"]},
        "module": {"name": mod["name"], "path": mod["path"], "layer": mod["layer"]} if mod else None,
        "callers": fetch_rel("in", ("calls", "entry"), 8),
        "dependencies": fetch_rel("out", ("calls", "entry"), 8),
        "implementations": fetch_rel("in", ("implements",), 12),
        "supertypes": fetch_rel("out", ("implements",), 6),
        "tests": fetch_rel("in", ("tests",), 8),
        "companions": co_map.get(node["path"], ())[:6],
    }


def audit_module_boundaries(store: Store, workspace: str,
                            changed_files: Sequence[str]) -> Dict[str, Any]:
    """Deterministic module-boundary and blast-radius audit over SQLite module & edge tables."""
    mod_rows = store.db.execute(
        "SELECT name, path, manifest, layer, public_surface, file_count, symbol_count "
        "FROM repo_modules WHERE workspace=?",
        (workspace,),
    ).fetchall()
    if not mod_rows:
        return {"touched_modules": [], "high_blast_radius": [], "undeclared_cross_module_edges": []}

    mods_by_name = {r["name"]: dict(r) for r in mod_rows}
    owner_of = _module_owner_fn(list(mods_by_name.values()))
    dep_rows = store.db.execute(
        "SELECT source, target, kind FROM repo_module_deps WHERE workspace=?",
        (workspace,),
    ).fetchall()
    direct_deps: Dict[str, Set[str]] = defaultdict(set)
    api_deps: Dict[str, Set[str]] = defaultdict(set)
    rev_non_test: Dict[str, Set[str]] = defaultdict(set)
    for r in dep_rows:
        src, dst, kind = r["source"], r["target"], r["kind"]
        direct_deps[src].add(dst)
        if kind == "api":
            api_deps[src].add(dst)
        if kind != "test":
            rev_non_test[dst].add(src)

    def allowed_targets(mod_name: str) -> Set[str]:
        """Direct declared dependencies plus transitive `api` re-exports."""
        allowed: Set[str] = {mod_name}
        queue: deque = deque(direct_deps.get(mod_name, ()))
        while queue:
            cur = queue.popleft()
            if cur in allowed:
                continue
            allowed.add(cur)
            for reexp in api_deps.get(cur, ()):
                if reexp not in allowed:
                    queue.append(reexp)
        return allowed

    touched_map: Dict[str, List[str]] = defaultdict(list)
    clean_files = [p.strip().strip("/").replace("\\", "/") for p in changed_files if isinstance(p, str) and p.strip()]
    for p in clean_files:
        m = owner_of(p)
        if m:
            touched_map[m].append(p)

    touched_modules = []
    high_blast_radius = []
    for mname in sorted(touched_map):
        rec = mods_by_name[mname]
        pub = json.loads(rec["public_surface"]) if rec["public_surface"] else []
        direct_dep_list = sorted(rev_non_test.get(mname, ()))
        trans_count = len(_transitive_dependents(rev_non_test, mname))
        entry = {
            "name": mname, "path": rec["path"], "layer": rec["layer"],
            "public_surface": pub,
            "changed_files": touched_map[mname][:8],
            "direct_dependents": len(direct_dep_list),
            "transitive_dependents": trans_count,
            "dependent_samples": direct_dep_list[:6],
        }
        touched_modules.append(entry)
        if rec["layer"] in ("contract", "core") and (len(direct_dep_list) >= 3 or pub):
            high_blast_radius.append(entry)
        elif len(direct_dep_list) >= 8:
            high_blast_radius.append(entry)

    # Check undeclared cross-module symbol/import edges for changed source files
    undeclared: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, str, str]] = set()
    allowed_cache: Dict[str, Set[str]] = {}
    for p in clean_files:
        src_mod = owner_of(p)
        if not src_mod or not mods_by_name[src_mod].get("manifest"):
            continue
        if src_mod not in allowed_cache:
            allowed_cache[src_mod] = allowed_targets(src_mod)
        allowed = allowed_cache[src_mod]
        src_manifest = mods_by_name[src_mod]["manifest"]
        edge_rows = store.db.execute(
            """SELECT e.kind, e.lines, t.path AS target_path, t.name AS target_name
               FROM repo_graph_edges e
               JOIN repo_graph_nodes s ON s.workspace=e.workspace AND s.id=e.source
               JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target
               WHERE e.workspace=? AND s.path=? AND s.role='source' AND t.role='source'
                 AND e.kind IN ('imports','calls','implements')""",
            (workspace, p),
        ).fetchall()
        for er in edge_rows:
            dst_mod = owner_of(er["target_path"])
            if not dst_mod or dst_mod == src_mod:
                continue
            if mods_by_name[dst_mod].get("manifest") != src_manifest:
                continue
            if dst_mod not in allowed:
                sig = (p, src_mod, dst_mod)
                if sig in seen_pairs:
                    continue
                seen_pairs.add(sig)
                undeclared.append({
                    "source_path": p,
                    "source_module": src_mod,
                    "target_module": dst_mod,
                    "target_symbol": er["target_name"],
                    "edge_kind": er["kind"],
                    "line": json.loads(er["lines"])[0],
                })
                if len(undeclared) >= 12:
                    break
        if len(undeclared) >= 12:
            break

    return {
        "touched_modules": touched_modules,
        "high_blast_radius": high_blast_radius,
        "undeclared_cross_module_edges": undeclared,
    }
