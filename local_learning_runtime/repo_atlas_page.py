"""Private, offline, interactive HTML Knowledge & Architecture Atlas for human verification of NooMesh learning."""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

from .core import RuntimeErrorBase, Store, identifier, now, require, require_private_location, workspace_file
from .learning_page import _hash
from .platform_compat import open_path_in_os
from .repo_atlas import (
    MATURITY_LABELS_ZH,
    run_pr_backtest_convergence,
    show_repo_atlas,
    show_repo_slot,
    sync_repo_atlas,
)
from .repo_post_training import CATEGORY_LABELS_ZH, summarize_review_critique

_ATLAS_HEADER = '<!doctype html><html lang="zh-CN" data-view="noomesh-atlas-v1">'
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _vscode_file_url(path: Path, line: Optional[int] = None) -> str:
    posix = path.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    suffix = f":{int(line)}" if isinstance(line, int) and line >= 1 else ""
    return "vscode://file" + quote(posix, safe="/:") + suffix


def _collect_atlas_page_payload(store: Store, workspace: str) -> Dict[str, Any]:
    """Assemble a bounded, read-only JSON payload unifying Periodic Table slots, module DAG, and audit trail."""
    identifier(workspace, "Workspace")
    ws_rec = store.workspace(workspace)
    root = Path(ws_rec["root"]).expanduser().resolve()

    atlas = show_repo_atlas(store, workspace)
    if not atlas.get("synced"):
        atlas = sync_repo_atlas(store, workspace)

    # Full details for every Periodic Table slot.
    slots_full: List[Dict[str, Any]] = []
    candidate_editor_paths: Set[str] = set()
    for summary in atlas.get("slots") or ():
        sid = summary["slot_id"]
        full = show_repo_slot(store, workspace, sid)
        detail = full["detail"]
        for seam in detail.get("candidate_seams") or ():
            if seam.get("path"):
                candidate_editor_paths.add(str(seam["path"]))
        exp = detail.get("explored") if isinstance(detail.get("explored"), dict) else {}
        for seam in exp.get("authoritative_seams") or ():
            if isinstance(seam, dict) and seam.get("path"):
                candidate_editor_paths.add(str(seam["path"]))
        for ep in exp.get("canonical_exemplars") or ():
            if isinstance(ep, str) and ep:
                candidate_editor_paths.add(ep)
        for p in detail.get("pr_contrasts") or ():
            if p.get("path"):
                candidate_editor_paths.add(str(p["path"]))
        for n in detail.get("governing_norms") or ():
            if n.get("source_path"):
                candidate_editor_paths.add(str(n["source_path"]))
        slots_full.append({
            "slot_id": sid,
            "title": full["title"],
            "question": detail.get("question", ""),
            "maturity": full["maturity"],
            "maturity_label": full["maturity_label"],
            "confidence": full["confidence"],
            "has_explored_delta": bool(detail.get("has_explored_delta")),
            "explored": exp if exp else None,
            "drift_reasons": list(detail.get("drift_reasons") or ()),
            "candidate_modules": list(detail.get("candidate_modules") or ()),
            "candidate_seams": list(detail.get("candidate_seams") or ()),
            "governing_norms": list(detail.get("governing_norms") or ()),
            "semantic_findings": list(detail.get("semantic_findings") or ()),
            "pr_contrasts": list(detail.get("pr_contrasts") or ()),
            "legacy_do_not_copy": list(detail.get("legacy_do_not_copy") or ()),
            "verified_memos": list(detail.get("verified_memos") or ()),
            "runtime_claims": list(detail.get("runtime_claims") or ()),
            "verified_solutions": list(detail.get("verified_solutions") or ()),
            "verified_runtime_refs": list(detail.get("verified_runtime_refs") or ()),
            "observed_commands": list(detail.get("observed_commands") or ()),
            "build_test_hints": list(detail.get("build_test_hints") or ()),
            "counts": detail.get("counts") or {},
            "updated_at": full["updated_at"],
            "verified_at": full["verified_at"],
        })

    # Module architecture DAG + module priors + per-module PR pair counts.
    pair_count_by_mod: Dict[str, int] = {
        str(r["module_key"]): int(r["c"])
        for r in store.db.execute(
            "SELECT module_key, count(*) AS c FROM repo_preference_pairs "
            "WHERE workspace=? AND lifecycle='active' GROUP BY module_key",
            (workspace,),
        ).fetchall()
    }
    priors_by_mod: Dict[str, Dict[str, Any]] = {}
    for r in store.db.execute(
        "SELECT module_key, body FROM repo_module_priors WHERE workspace=?", (workspace,),
    ).fetchall():
        try:
            pb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            pb = {}
        priors_by_mod[str(r["module_key"])] = pb

    modules_raw = store.db.execute(
        "SELECT name, path, layer, file_count, symbol_count FROM repo_modules WHERE workspace=?",
        (workspace,),
    ).fetchall()
    deps_raw = store.db.execute(
        "SELECT source, target, kind FROM repo_module_deps WHERE workspace=?",
        (workspace,),
    ).fetchall()

    in_deg: Dict[str, int] = {}
    out_deg: Dict[str, int] = {}
    out_map: Dict[str, List[str]] = {}
    in_map: Dict[str, List[str]] = {}
    for d in deps_raw:
        s, t = str(d["source"]), str(d["target"])
        out_deg[s] = out_deg.get(s, 0) + 1
        in_deg[t] = in_deg.get(t, 0) + 1
        out_map.setdefault(s, []).append(t)
        in_map.setdefault(t, []).append(s)

    modules_out: List[Dict[str, Any]] = []
    for m in modules_raw:
        mkey = str(m["name"])
        pb = priors_by_mod.get(mkey) or {}
        apis = [
            {
                "symbol": str(a.get("short_name") or a.get("name") or ""),
                "path": str(a.get("path") or ""),
                "line": a.get("line"),
                "callers": int(a.get("external_caller_files") or 0),
            }
            for a in (pb.get("authoritative_internal_apis") or ())[:5]
            if isinstance(a, dict)
        ]
        for a in apis:
            if a["path"]:
                candidate_editor_paths.add(a["path"])
        exemplars = [
            str(e.get("path") or "")
            for e in (pb.get("canonical_exemplars") or ())[:4]
            if isinstance(e, dict) and e.get("path")
        ]
        for ep in exemplars:
            candidate_editor_paths.add(ep)
        contracts = [
            {
                "name": str(c.get("name") or "").split(".")[-1],
                "path": str(c.get("path") or ""),
                "markers": list(c.get("markers") or ())[:4],
            }
            for c in (pb.get("stateful_and_concurrency_contracts") or ())[:4]
            if isinstance(c, dict)
        ]
        companions = [
            str(c.get("path") or "")
            for c in (pb.get("mandatory_companions") or ())[:4]
            if isinstance(c, dict) and c.get("path")
        ]
        modules_out.append({
            "name": mkey,
            "path": str(m["path"] or ""),
            "layer": str(m["layer"] or "domain").lower(),
            "files": int(m["file_count"] or 0),
            "symbols": int(m["symbol_count"] or 0),
            "in_deg": in_deg.get(mkey, 0),
            "out_deg": out_deg.get(mkey, 0),
            "pr_pairs": pair_count_by_mod.get(mkey, 0),
            "deps": sorted(set(out_map.get(mkey, [])))[:16],
            "dependents": sorted(set(in_map.get(mkey, [])))[:16],
            "apis": apis,
            "exemplars": exemplars,
            "contracts": contracts,
            "companions": companions,
            "score": in_deg.get(mkey, 0) * 3 + out_deg.get(mkey, 0) + pair_count_by_mod.get(mkey, 0) * 4 + min(int(m["file_count"] or 0) / 50.0, 6.0),
        })

    # Fallback module cards for single-package repos without declared sub-modules (e.g. Python CLI repos).
    if not modules_out:
        dir_counts: Dict[str, int] = {}
        for r in store.db.execute("SELECT path FROM repo_files WHERE workspace=? LIMIT 2000", (workspace,)).fetchall():
            parts = Path(str(r["path"])).parts
            bucket = parts[0] if len(parts) > 1 else "(root)"
            dir_counts[bucket] = dir_counts.get(bucket, 0) + 1
        for bucket, cnt in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:16]:
            modules_out.append({
                "name": bucket,
                "path": "" if bucket == "(root)" else bucket,
                "layer": "test" if "test" in bucket.lower() else ("support" if bucket.lower() in ("docs", "schemas", "tools") else "core"),
                "files": cnt,
                "symbols": 0,
                "in_deg": 0,
                "out_deg": 0,
                "pr_pairs": pair_count_by_mod.get(bucket, 0),
                "deps": [],
                "dependents": [],
                "apis": [],
                "exemplars": [],
                "contracts": [],
                "companions": [],
                "score": float(cnt),
            })

    modules_out.sort(key=lambda m: (-m["score"], m["name"]))
    valid_mod_names = {m["name"] for m in modules_out}
    edges_out = [
        {"source": str(d["source"]), "target": str(d["target"]), "kind": str(d["kind"] or "impl")}
        for d in deps_raw
        if str(d["source"]) in valid_mod_names and str(d["target"]) in valid_mod_names
    ]

    # Recent PR contrast audit trail (top 60 newest active pairs).
    recent_pairs: List[Dict[str, Any]] = []
    for r in store.db.execute(
        "SELECT pair_id, source_review_id, module_key, path, category, origin, completed_at, created_at, symbol_anchor, body "
        "FROM repo_preference_pairs WHERE workspace=? AND lifecycle='active' "
        "ORDER BY created_at DESC, completed_at DESC LIMIT 60",
        (workspace,),
    ).fetchall():
        try:
            pb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            pb = {}
        cat = str(r["category"] or "general")
        raw_crit = str(pb.get("critique") or pb.get("principle") or "")
        rej = str(pb.get("rejected_snippet") or "")[:480]
        cho = str(pb.get("chosen_snippet") or "")[:480]
        rel = str(r["path"] or "")
        if rel:
            candidate_editor_paths.add(rel)
        recent_pairs.append({
            "pair_id": r["pair_id"],
            "source_review_id": r["source_review_id"],
            "module_key": r["module_key"] or "",
            "path": rel,
            "line": pb.get("line"),
            "symbol": str(r["symbol_anchor"] or pb.get("symbol") or ""),
            "category": cat,
            "category_label": CATEGORY_LABELS_ZH.get(cat, cat),
            "origin": str(r["origin"] or "team_pr"),
            "created_at": (r["created_at"] or "")[:19].replace("T", " "),
            "summary": summarize_review_critique(raw_crit, max_chars=120),
            "critique": raw_crit[:420],
            "author_reply": str(pb.get("author_reply") or "")[:200],
            "rejected_snippet": rej,
            "chosen_snippet": cho,
            "has_code_contrast": bool(rej and cho),
        })

    # Verified Memos & Runtime Claims summary for audit trail.
    memos_out: List[Dict[str, Any]] = []
    for r in store.db.execute(
        "SELECT id, version, updated_at, body FROM memos WHERE workspace=? AND lifecycle='active' "
        "ORDER BY updated_at DESC LIMIT 30",
        (workspace,),
    ).fetchall():
        try:
            mb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            mb = {}
        memos_out.append({
            "id": r["id"],
            "version": int(r["version"]),
            "title": str(mb.get("title") or r["id"])[:140],
            "when": str(mb.get("when") or "")[:200],
            "rule": str(mb.get("rule") or "")[:280],
            "trap": str(mb.get("trap") or "")[:200],
            "updated_at": (r["updated_at"] or "")[:19].replace("T", " "),
        })

    claims_out: List[Dict[str, Any]] = []
    for r in store.db.execute(
        "SELECT id, version, updated_at, body FROM claims "
        "WHERE json_extract(body, '$.spec.workspace')=? AND json_extract(body, '$.lifecycle')='active' "
        "ORDER BY updated_at DESC LIMIT 20",
        (workspace,),
    ).fetchall():
        try:
            cb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            cb = {}
        spec = cb.get("spec") or {}
        prov = spec.get("provenance") or {}
        claims_out.append({
            "id": r["id"],
            "title": str(prov.get("title") or r["id"])[:120],
            "statement": str(spec.get("statement") or "")[:240],
            "task_type": str(spec.get("task_type") or ""),
            "updated_at": (r["updated_at"] or "")[:19].replace("T", " "),
        })

    # Verified local editor links (strictly inside workspace root).
    editor_links: Dict[str, str] = {}
    if root.is_dir():
        for rel in sorted(candidate_editor_paths):
            try:
                abs_p = workspace_file(root, rel)
                if abs_p.is_file():
                    editor_links[rel] = _vscode_file_url(abs_p)
            except (RuntimeErrorBase, OSError, ValueError):
                continue

    stats = {
        "indexed_files": int(store.db.execute("SELECT count(*) FROM repo_files WHERE workspace=?", (workspace,)).fetchone()[0]),
        "modules_count": len(modules_out),
        "module_deps_count": len(edges_out),
        "priors_count": len(priors_by_mod),
        "norms_count": int(store.db.execute("SELECT count(*) FROM repo_norms WHERE workspace=?", (workspace,)).fetchone()[0]),
        "active_pairs": int(store.db.execute(
            "SELECT count(*) FROM repo_preference_pairs WHERE workspace=? AND lifecycle='active'", (workspace,),
        ).fetchone()[0]),
        "stale_pairs": int(store.db.execute(
            "SELECT count(*) FROM repo_preference_pairs WHERE workspace=? AND lifecycle='stale'", (workspace,),
        ).fetchone()[0]),
        "active_memos": int(store.db.execute(
            "SELECT count(*) FROM memos WHERE workspace=? AND lifecycle='active'", (workspace,),
        ).fetchone()[0]),
        "active_claims": int(store.db.execute(
            "SELECT count(DISTINCT id) FROM claims "
            "WHERE json_extract(body, '$.spec.workspace')=? AND json_extract(body, '$.lifecycle')='active'",
            (workspace,),
        ).fetchone()[0]),
    }

    convergence = run_pr_backtest_convergence(store, workspace)
    from .repo_reinforce import get_reinforcement_status
    reinforcement = get_reinforcement_status(store, workspace)

    return {
        "schema": "llr.repo_atlas_page.v1",
        "workspace": workspace,
        "generated_at": now()[:19].replace("T", " ") + " UTC",
        "archetype": atlas["archetype"],
        "completeness_pct": atlas["completeness_pct"],
        "maturity_counts": atlas["maturity_counts"],
        "maturity_labels": MATURITY_LABELS_ZH,
        "auto_learn": atlas.get("auto_learn") or {"enabled": False, "mode": "hybrid", "backend": "active_session_only"},
        "next_priority_slots": atlas.get("next_priority_slots") or [],
        "convergence": convergence,
        "reinforcement": reinforcement,
        "stats": stats,
        "slots": slots_full,
        "modules": modules_out,
        "edges": edges_out,
        "recent_pairs": recent_pairs,
        "memos": memos_out,
        "claims": claims_out,
        "editor": editor_links,
    }


def export_repo_atlas_page(
    store: Store,
    workspace: str,
    output: Optional[Path] = None,
    *,
    open_browser: bool = False,
) -> Dict[str, Any]:
    """Generate and optionally open the offline interactive Repository Knowledge & Architecture Atlas HTML."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)

    if output is None:
        slug = _SAFE_SLUG_RE.sub("-", workspace).strip("-") or "workspace"
        target = (store.home / "reports" / "atlas" / f"{slug}-atlas.html").resolve()
    else:
        target = Path(output).expanduser().absolute()
    require(target.suffix.lower() == ".html" and not target.is_symlink(), "Choose a local .html output path")
    require_private_location(target)
    if target.exists():
        with target.open("rb") as old:
            head = old.read(len(_ATLAS_HEADER))
            require(head == _ATLAS_HEADER.encode() or head.startswith(b"<!doctype html>"),
                    "Refusing to overwrite non-HTML file")

    payload = _collect_atlas_page_payload(store, workspace)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_json = data_json.replace("&", r"\u0026").replace("<", r"\u003c").replace(">", r"\u003e")
    csp = (
        "default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"script-src 'sha256-{_hash(_ATLAS_JS)}'; style-src 'sha256-{_hash(_ATLAS_CSS)}'"
    )
    html = (
        _ATLAS_HEADER
        + '<head><meta charset="utf-8">'
        + f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
        + '<meta name="viewport" content="width=device-width, initial-scale=1">'
        + f'<title>{workspace} · 仓库知识架构图谱 · NooMesh</title>'
        + f'<style>{_ATLAS_CSS}</style></head>'
        + _ATLAS_BODY
        + f'<script id="atlas-data" type="application/json">{data_json}</script>'
        + f'<script>{_ATLAS_JS}</script></body></html>'
    )
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        try:
            tmp.write(html.encode("utf-8"))
            tmp.close()
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    opened = False
    if open_browser:
        try:
            open_path_in_os(target)
            opened = True
        except (RuntimeErrorBase, OSError):
            opened = False

    return {
        "schema": "llr.repo_atlas_open.v1",
        "workspace": workspace,
        "output": str(target),
        "opened": opened,
        "archetype": payload["archetype"],
        "completeness_pct": payload["completeness_pct"],
        "total_slots": len(payload["slots"]),
        "modules_count": payload["stats"]["modules_count"],
        "active_pairs": payload["stats"]["active_pairs"],
        "model_calls": 0,
    }


_ATLAS_BODY = """<body>
<header>
  <div class="bar">
    <div class="brand">
      <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden="true">
        <path d="M5 21L15 6L27 18L16 26Z M5 21L27 18M15 6L16 26" stroke="currentColor" stroke-width="1.8" fill="none"/>
        <g fill="currentColor"><circle cx="5" cy="21" r="3.6"/><circle cx="15" cy="6" r="3.6"/>
        <circle cx="27" cy="18" r="3.6"/><circle cx="16" cy="26" r="3.6"/></g>
      </svg>
      <b>NooMesh</b>
      <span id="hdr-ws" class="ws-chip"></span>
    </div>
    <div class="hdr-right">
      <span id="hdr-autolearn" class="status-pill"></span>
      <span id="hdr-time" class="hdr-meta"></span>
    </div>
  </div>
</header>
<main>
  <section class="hero">
    <div class="hero-row">
      <div>
        <h1>仓库知识架构图谱</h1>
        <p id="hero-sub" class="sub"></p>
      </div>
      <div class="progress-box">
        <div class="progress-top"><span>周期表认知完整度</span><b id="pct-num">0%</b></div>
        <div class="progress-track"><div id="pct-bar" class="progress-fill"></div></div>
        <div id="maturity-legend" class="legend-row"></div>
      </div>
    </div>
    <div id="conv-wrap" class="conv-wrap"></div>
    <div id="stat-grid" class="stat-grid"></div>
  </section>

  <section class="card">
    <div class="sec-head">
      <div>
        <span class="sec-num">01</span>
        <h2>工程知识周期表（点击任意槽位验收学习成果）</h2>
        <p>覆盖本仓核心工程学科槽位：先定骨架、再由代码精读 / PR 评审对照 / 本地运行实证逐格填充与证伪旧债。</p>
      </div>
      <div id="slot-filters" class="pill-row"></div>
    </div>
    <div class="sec-body">
      <div id="slot-grid" class="slot-grid"></div>
      <div id="slot-detail" class="slot-detail"></div>
    </div>
  </section>

  <section class="card">
    <div class="sec-head">
      <div>
        <span class="sec-num">02</span>
        <h2>分层模块架构依赖图谱（真实代码拓扑）</h2>
        <p>按模块层级自上而下排布。悬停模块高亮上下游依赖方向，点击模块在右侧查看权威 API、并发契约与 PR 热点。</p>
      </div>
      <div class="controls">
        <input id="mod-search" type="search" placeholder="搜索模块名或路径…">
        <button id="mod-toggle-all" class="btn-outline" type="button">显示全部模块</button>
      </div>
    </div>
    <div class="arch-layout">
      <div class="arch-canvas-wrap">
        <div id="arch-legend" class="legend-row"></div>
        <div id="arch-svg" class="svg-stage"></div>
      </div>
      <aside id="mod-detail" class="mod-detail"></aside>
    </div>
  </section>

  <section class="card">
    <div class="sec-head">
      <div>
        <span class="sec-num">03</span>
        <h2>自动学习成果验收流水（PR 红黑代码对照 &amp; 实证经验）</h2>
        <p>逐条核对 NooMesh 从团队/个人 PR Review 与本地实证中学到的具体规则，支持按关键词和类型筛选。</p>
      </div>
      <div class="controls">
        <input id="audit-search" type="search" placeholder="筛选 PR / 模块 / 关键词…">
        <div id="audit-tabs" class="seg"></div>
      </div>
    </div>
    <div id="audit-list" class="audit-list"></div>
  </section>

  <section class="card">
    <div class="sec-head">
      <div>
        <span class="sec-num">04</span>
        <h2>自主循环强化曲线与工程定律库（Held-Out Merged PR 收敛验证）</h2>
        <p>采用严格 80/20 时序留出集（最新未参与训练的 Merged PR）持续评测架构命中率、改前代码拦截率与最终合并代码零误报率，追踪规律随 PR 精读轮次的真实收敛。</p>
      </div>
      <div id="loop-tabs" class="seg"></div>
    </div>
    <div class="sec-body">
      <div id="loop-curve-wrap"></div>
      <div id="loop-list" class="audit-list" style="padding:14px 0 0"></div>
    </div>
  </section>

  <footer id="footer-meta"></footer>
</main>
<noscript>请在支持本地 JavaScript 的浏览器中打开此离线图谱。</noscript>
"""

_ATLAS_CSS = """
:root{
  --ink:#0f242c;--muted:#526975;--line:#dce5ea;--bg:#f2f6f8;--card:#ffffff;
  --teal:#0d9488;--green:#059669;--indigo:#4f46e5;--amber:#d97706;--red:#dc2626;--slate:#64748b;
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;
  color:var(--ink);background:var(--bg);
}
*{box-sizing:border-box}
body{margin:0}
h1,h2,h3,h4,p{margin:0}
button,input{font:inherit;color:inherit}
a{color:var(--indigo);text-decoration:none}
a:hover{text-decoration:underline}
header{background:#0c222b;color:#fff;position:sticky;top:0;z-index:20;box-shadow:0 2px 10px #0000001a}
.bar,main{width:min(1260px,95%);margin:auto}
.bar{height:54px;display:flex;align-items:center;justify-content:space-between;gap:12px}
.brand{display:flex;align-items:center;gap:10px;min-width:0}
.brand svg{color:#5eead4;flex-shrink:0}
.brand b{font-size:17px;letter-spacing:-.3px}
.ws-chip{padding:3px 10px;border-radius:99px;background:#1a3b47;color:#ccfbf1;font-size:12.5px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hdr-right{display:flex;align-items:center;gap:10px}
.hdr-meta{font-size:12px;color:#9cc0cc;white-space:nowrap}
.status-pill{display:inline-flex;align-items:center;gap:6px;padding:4px 11px;border-radius:99px;font-size:12px;font-weight:600;background:#173540;color:#cbd5e1}
.status-pill.on{background:#064e3b;color:#a7f3d0}
.status-pill:before{content:"";width:7px;height:7px;border-radius:9px;background:currentColor}
main{padding:22px 0 48px;display:flex;flex-direction:column;gap:20px}
.hero{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px 24px;box-shadow:0 4px 16px #0f242c08}
.hero-row{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;flex-wrap:wrap}
h1{font-size:26px;letter-spacing:-.5px;line-height:1.2}
.sub{color:var(--muted);font-size:13.5px;margin-top:5px}
.progress-box{min-width:300px;flex:0 1 420px;background:#f7fafb;border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.progress-top{display:flex;justify-content:space-between;font-size:12.5px;color:var(--muted);margin-bottom:6px}
.progress-top b{color:var(--ink);font-size:15px}
.progress-track{height:9px;border-radius:99px;background:#e2e8f0;overflow:hidden}
.progress-fill{height:100%;border-radius:99px;background:linear-gradient(90deg,#0d9488,#4f46e5,#059669);transition:width .3s}
.legend-row{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;font-size:11.5px;color:var(--muted)}
.leg-dot{display:inline-flex;align-items:center;gap:4px}
.leg-dot i{display:inline-block;width:8px;height:8px;border-radius:9px}
.stat-grid{margin-top:14px;display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:10px}
.conv-wrap{margin-top:16px;padding:14px 16px;border-radius:13px;border:1px solid var(--line);background:#f8fbfc}
.conv-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.conv-head h3{font-size:14px;color:var(--ink)}
.conv-verdict{padding:3px 10px;border-radius:99px;font-size:11.5px;font-weight:700}
.conv-CONVERGED{background:#d1fae5;color:#065f46}
.conv-RUNTIME_VERIFYING{background:#e0e7ff;color:#3730a3}
.conv-PR_CONVERGING{background:#fef3c7;color:#92400e}
.conv-EXPLORING{background:#f1f5f9;color:#475569}
.conv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}
.conv-axis{padding:11px 13px;border-radius:11px;border:1px solid var(--line);background:#fff}
.conv-axis.pass{border-color:#a7f3d0;background:#f0fdf9}
.conv-axis .ax-top{display:flex;justify-content:space-between;align-items:center;font-size:12px;font-weight:700;margin-bottom:4px}
.conv-axis .ax-val{font-size:18px;font-weight:700;color:var(--ink)}
.conv-axis .ax-sub{font-size:11.5px;color:var(--muted);margin-top:3px}
.conv-blockers{margin-top:10px;padding:8px 11px;border-radius:9px;background:#fffbeb;border:1px solid #fde68a;font-size:12px;color:#92400e}
.sub-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#ede9fe;color:#5b21b6;font-size:10px;font-weight:700;margin-right:4px}
.tier-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#d1fae5;color:#065f46;font-size:10.5px;font-weight:700;margin-right:6px}
.tier2-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#dbeafe;color:#1e40af;font-size:10.5px;font-weight:700;margin-right:6px}
.stat-box{padding:11px 14px;border-radius:12px;border:1px solid var(--line);background:#fbfdfd}
.stat-box .k{font-size:11.5px;color:var(--muted)}
.stat-box .v{font-size:20px;font-weight:700;color:var(--ink);margin-top:2px;font-variant-numeric:tabular-nums}
.stat-box .s{font-size:11.5px;color:var(--muted);margin-top:1px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;box-shadow:0 4px 16px #0f242c08;overflow:hidden}
.sec-head{padding:16px 22px;border-bottom:1px solid var(--line);background:#fafcfd;display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap}
.sec-head h2{font-size:17px;display:inline;vertical-align:middle}
.sec-head p{font-size:12.5px;color:var(--muted);margin-top:4px}
.sec-num{display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;border-radius:7px;background:#0c222b;color:#5eead4;font-size:11.5px;font-weight:700;margin-right:8px;vertical-align:middle}
.sec-body{padding:18px 22px}
.pill-row,.controls,.seg{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.filter-btn,.btn-outline{padding:5px 11px;border-radius:99px;border:1px solid var(--line);background:#fff;font-size:12px;cursor:pointer;color:var(--muted)}
.filter-btn.active,.seg button.active{background:#0c222b;color:#fff;border-color:#0c222b}
.seg{background:#edf2f5;padding:3px;border-radius:99px}
.seg button{padding:4px 11px;border:none;border-radius:99px;background:transparent;font-size:12px;cursor:pointer;color:var(--muted)}
input[type=search]{padding:6px 12px;border-radius:99px;border:1px solid var(--line);background:#fff;font-size:12.5px;min-width:210px}
.slot-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(225px,1fr));gap:10px}
.slot-cell{text-align:left;padding:12px 13px;border-radius:12px;border:1.5px solid var(--line);border-left-width:4px;background:#fcfefe;cursor:pointer;transition:transform .12s,box-shadow .12s,border-color .12s}
.slot-cell:hover{transform:translateY(-1px);box-shadow:0 6px 14px #0f242c10}
.slot-cell.selected{border-color:#0c222b;box-shadow:0 0 0 2px #0c222b22;background:#f4fbfa}
.slot-top{display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:5px}
.mat-badge{padding:2px 8px;border-radius:99px;font-size:10.5px;font-weight:700}
.mat-RUNTIME_VERIFIED{background:#d1fae5;color:#065f46;border-left-color:#059669}
.mat-PR_CORROBORATED{background:#e0e7ff;color:#3730a3;border-left-color:#4f46e5}
.mat-EXPLORED{background:#ccfbf1;color:#115e59;border-left-color:#0d9488}
.mat-STATIC_MAPPED{background:#e2e8f0;color:#334155;border-left-color:#64748b}
.mat-DRIFTED{background:#fef3c7;color:#92400e;border-left-color:#d97706}
.mat-EMPTY{background:#f1f5f9;color:#94a3b8;border-left-color:#cbd5e1}
.slot-title{font-size:13.5px;font-weight:700;color:var(--ink)}
.slot-id{font-size:10.5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted)}
.slot-metrics{margin-top:7px;font-size:11px;color:var(--muted);display:flex;flex-wrap:wrap;gap:6px}
.slot-detail{margin-top:16px;border-top:1px solid var(--line);padding-top:16px}
.detail-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.detail-head h3{font-size:17px}
.delta-box{padding:13px 16px;border-radius:12px;border:1px solid #99f6e4;background:#f0fdfa;margin-bottom:12px}
.delta-box.unexplored{border-color:#fde68a;background:#fffbeb}
.delta-box b{display:block;font-size:12px;color:#0f766e;margin-bottom:4px}
.delta-box.unexplored b{color:#b45309}
.detail-cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
.panel-box{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:#fafcfd}
.panel-box h4{font-size:12.5px;color:var(--muted);margin-bottom:8px;text-transform:uppercase;letter-spacing:.3px}
.item-row{padding:7px 0;border-top:1px solid #edf2f5;font-size:12.5px}
.item-row:first-of-type{border-top:none;padding-top:0}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px}
.warn-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#fee2e2;color:#b91c1c;font-size:10.5px;font-weight:700;margin-right:6px}
.ok-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:#dcfce7;color:#166534;font-size:10.5px;font-weight:700;margin-right:6px}
.code-pair{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px}
@media(max-width:760px){.code-pair{grid-template-columns:1fr}}
.code-block{border-radius:8px;padding:8px 10px;font:11.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-word;overflow-x:auto}
.code-bad{background:#fef2f2;border:1px solid #fecaca;color:#7f1d1d}
.code-good{background:#f0fdf4;border:1px solid #bbf7d0;color:#14532d}
.arch-layout{display:grid;grid-template-columns:1fr 340px;min-height:420px}
@media(max-width:960px){.arch-layout{grid-template-columns:1fr}}
.arch-canvas-wrap{padding:14px 18px;border-right:1px solid var(--line);overflow:auto}
.svg-stage{margin-top:10px;overflow:auto}
.mod-detail{padding:16px 18px;background:#fafcfd;max-height:620px;overflow:auto}
.mod-badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;font-weight:600;background:#e2e8f0;color:#334155;margin:2px 4px 2px 0;cursor:pointer}
.mod-badge:hover{background:#0c222b;color:#fff}
.audit-list{padding:14px 22px 20px;display:flex;flex-direction:column;gap:10px}
.audit-card{border:1px solid var(--line);border-radius:12px;padding:12px 15px;background:#fcfefe}
.audit-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:var(--muted);margin-bottom:5px}
.audit-title{font-size:13.5px;font-weight:600;color:var(--ink)}
.audit-crit{font-size:12.5px;color:#334155;margin-top:5px}
footer{text-align:center;font-size:12px;color:var(--muted);padding:10px 0}
"""

_ATLAS_JS = r"""
(function(){
  const D = JSON.parse(document.getElementById("atlas-data").textContent);
  const el = (tag, cls, txt) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt !== undefined && txt !== null) n.textContent = String(txt);
    return n;
  };
  const editorLink = (rel, line) => {
    const base = D.editor && D.editor[rel];
    if (!base) return null;
    const a = el("a", "mono", rel + (line ? ":" + line : ""));
    a.href = base + (line ? ":" + line : "");
    a.title = "在 VS Code 中打开源码";
    return a;
  };
  const matColor = {
    RUNTIME_VERIFIED: "#059669",
    PR_CORROBORATED: "#4f46e5",
    EXPLORED: "#0d9488",
    STATIC_MAPPED: "#64748b",
    DRIFTED: "#d97706",
    EMPTY: "#cbd5e1"
  };

  // Header & Hero
  document.getElementById("hdr-ws").textContent = D.workspace;
  document.getElementById("hdr-time").textContent = "生成于 " + D.generated_at;
  const al = D.auto_learn || {};
  const alPill = document.getElementById("hdr-autolearn");
  alPill.textContent = al.enabled ? ("自动学习: 开 · " + (al.backend === "active_session_only" ? "活跃会话补课" : al.backend)) : "自动学习: 关";
  if (al.enabled) alPill.classList.add("on");
  document.getElementById("hero-sub").textContent =
    "工程原型：" + D.archetype + " · 面向人类验收的完整仓库知识与架构视图（纯本地离线 · 0 模型调用）";
  document.getElementById("pct-num").textContent = D.completeness_pct.toFixed(1) + "%";
  document.getElementById("pct-bar").style.width = Math.min(100, Math.max(2, D.completeness_pct)) + "%";

  const leg = document.getElementById("maturity-legend");
  Object.keys(matColor).forEach(k => {
    const cnt = (D.maturity_counts && D.maturity_counts[k]) || 0;
    const sp = el("span", "leg-dot");
    const dot = el("i"); dot.style.background = matColor[k];
    sp.append(dot, document.createTextNode((D.maturity_labels[k] || k) + " " + cnt));
    leg.appendChild(sp);
  });

  const S = D.stats || {};
  const statDefs = [
    ["已索引源码文件", S.indexed_files, "静态代码骨架覆盖"],
    ["代码模块与依赖", S.modules_count + " / " + S.module_deps_count, "架构先验 " + S.priors_count + " · 规范 " + S.norms_count],
    ["周期表槽位", D.slots.length + " 格", "已深度精读 " + D.slots.filter(s => s.has_explored_delta).length + " 格"],
    ["有效 PR 评审对照", S.active_pairs, "已代谢过期 " + S.stale_pairs + " 条"],
    ["运行实证与经验", S.active_memos + " / " + S.active_claims, "排障 Memo / 运行 Claim"]
  ];
  const sg = document.getElementById("stat-grid");
  statDefs.forEach(([k, v, s]) => {
    const b = el("div", "stat-box");
    b.append(el("div", "k", k), el("div", "v", v), el("div", "s", s));
    sg.appendChild(b);
  });

  // 3-Axis Honest Convergence Dashboard
  const C = D.convergence || {};
  const cw = document.getElementById("conv-wrap");
  if (C && C.verdict) {
    const verdictLabel = {
      CONVERGED: "✅ 三轴已收敛 (CONVERGED)",
      RUNTIME_VERIFYING: "🧪 架构与 PR 达标 · 待 App Runtime 实证收敛",
      PR_CONVERGING: "🔁 架构已覆盖 · 待大批量 PR 回测收敛",
      EXPLORING: "🔍 正在构建全仓架构图谱"
    }[C.verdict] || C.verdict;
    const ch = el("div", "conv-head");
    ch.append(
      el("h3", "", "诚实三轴收敛验收（全仓架构图谱 · 大批量 PR 回测 · 真实 App Runtime 实证）"),
      el("span", "conv-verdict conv-" + C.verdict, verdictLabel)
    );
    cw.appendChild(ch);
    const cg = el("div", "conv-grid");
    const a1 = C.axis_1_architecture || {};
    const a2 = C.axis_2_pr_verification || {};
    const a3 = C.axis_3_app_runtime || {};
    [
      [
        "① 全仓架构图谱", a1.passed,
        (a1.horizontal_explored || 0) + "/" + (a1.horizontal_total || 0) + " 周期表 · " + (a1.subsystem_explored || 0) + " 子系统",
        (a1.modules_count || 0) + " 模块 / " + (a1.module_deps_count || 0) + " 依赖 · 先验覆盖 " + (a1.priors_coverage_pct || 0) + "%"
      ],
      [
        "② 大批量 PR 回测验证", a2.passed,
        (a2.distinct_prs || 0) + " 个真实 PR · 回测覆盖 " + (a2.critique_alignment_pct || 0) + "%",
        "有效对照 " + (a2.total_active_pairs || 0) + " 条 · 矛盾 " + (a2.contradiction_count || 0) + " · 盲区簇 " + ((a2.blind_spot_clusters || []).length)
      ],
      [
        "③ 真实 App Runtime 实证", a3.passed,
        (a3.runtime_verified_slots || 0) + "/" + (a3.total_slots || 0) + " 槽位实证 (" + (a3.runtime_verified_pct || 0) + "%)",
        "Tier R1 构建/单测 " + (a3.tier1_test_probes || 0) + " 项 · Tier R2 App 运行探针 " + (a3.tier2_app_runtime_probes || 0) + " 项"
      ]
    ].forEach(([title, ok, val, sub]) => {
      const box = el("div", "conv-axis" + (ok ? " pass" : ""));
      const top = el("div", "ax-top");
      top.append(el("span", "", title), el("span", "", ok ? "✅ 达标" : "⏳ 未收敛"));
      box.append(top, el("div", "ax-val", val), el("div", "ax-sub", sub));
      cg.appendChild(box);
    });
    cw.appendChild(cg);
    if (C.blocking_reasons && C.blocking_reasons.length) {
      cw.appendChild(el("div", "conv-blockers", "距离完全收敛还差：" + C.blocking_reasons.join("；")));
    }
  }

  // 01 Periodic Table Slots + Vertical Subsystem Nodes
  let slotFilter = "ALL";
  let selectedSlotId = (D.slots[0] && D.slots[0].slot_id) || "";
  const filterWrap = document.getElementById("slot-filters");
  [["ALL", "全部"], ["HORIZONTAL", "12 格周期表"], ["SUBSYSTEM", "垂直子系统"], ["EXPLORED_PLUS", "已精读/实证"], ["NEEDS_WORK", "待精读/漂移"]].forEach(([code, label]) => {
    const b = el("button", "filter-btn" + (code === "ALL" ? " active" : ""), label);
    b.type = "button";
    b.onclick = () => {
      slotFilter = code;
      Array.from(filterWrap.children).forEach(c => c.classList.toggle("active", c === b));
      renderSlots();
    };
    filterWrap.appendChild(b);
  });

  function renderSlots() {
    const grid = document.getElementById("slot-grid");
    grid.innerHTML = "";
    const list = D.slots.filter(s => {
      if (slotFilter === "HORIZONTAL") return !s.slot_id.startsWith("custom:");
      if (slotFilter === "SUBSYSTEM") return s.slot_id.startsWith("custom:");
      if (slotFilter === "EXPLORED_PLUS") return s.has_explored_delta || s.maturity === "RUNTIME_VERIFIED";
      if (slotFilter === "NEEDS_WORK") return !s.has_explored_delta || s.maturity === "DRIFTED" || s.maturity === "EMPTY";
      return true;
    });
    if (!list.some(s => s.slot_id === selectedSlotId) && list.length) selectedSlotId = list[0].slot_id;
    list.forEach(s => {
      const cell = el("button", "slot-cell mat-" + s.maturity + (s.slot_id === selectedSlotId ? " selected" : ""));
      cell.type = "button";
      cell.style.borderLeftColor = matColor[s.maturity] || "#64748b";
      const top = el("div", "slot-top");
      const badge = el("span", "mat-badge mat-" + s.maturity, s.maturity_label);
      top.append(badge, el("span", "slot-id", Math.round(s.confidence * 100) + "%"));
      const c = s.counts || {};
      const metrics = el("div", "slot-metrics");
      metrics.append(
        el("span", "", "入口 " + (c.seams || 0)),
        el("span", "", "PR " + (c.pr_contrasts || 0)),
        el("span", "", "旧债 " + (c.legacy_warnings || 0)),
        el("span", "", "实证 " + ((s.verified_runtime_refs || []).length))
      );
      const titleEl = el("div", "slot-title");
      if (s.slot_id.startsWith("custom:")) titleEl.append(el("span", "sub-tag", "子系统"));
      titleEl.append(document.createTextNode(s.title));
      cell.append(top, titleEl, el("div", "slot-id", s.slot_id), metrics);
      cell.onclick = () => { selectedSlotId = s.slot_id; renderSlots(); };
      grid.appendChild(cell);
    });
    renderSlotDetail();
  }

  function renderSlotDetail() {
    const box = document.getElementById("slot-detail");
    box.innerHTML = "";
    const s = D.slots.find(x => x.slot_id === selectedSlotId);
    if (!s) return;

    const head = el("div", "detail-head");
    const left = el("div");
    left.append(el("h3", "", s.title + " (" + s.slot_id + ")"), el("p", "sub", "核心追问：" + s.question));
    const badge = el("span", "mat-badge mat-" + s.maturity, s.maturity_label + " · 置信度 " + Math.round(s.confidence * 100) + "%");
    head.append(left, badge);
    box.appendChild(head);

    const dbox = el("div", "delta-box" + (s.has_explored_delta ? "" : " unexplored"));
    if (s.has_explored_delta && s.explored) {
      dbox.append(el("b", "", "✨ 本仓特别之处（已源码锚定 Repo Delta）"), el("p", "", s.explored.repo_delta));
      if (s.explored.why_special) dbox.append(el("p", "sub", "为何特别：" + s.explored.why_special));
    } else {
      dbox.append(
        el("b", "", "⏳ 尚未完成深度精读（当前为骨架与线索映射）"),
        el("p", "", "已自动收集下方权威入口、规范与 PR 评审对照；开启「自动学习」后会在活跃会话或空闲后台自动读取候选源码并填写本仓 Repo Delta。")
      );
    }
    if (s.drift_reasons && s.drift_reasons.length) {
      dbox.append(el("p", "sub", "⚠️ 锚点漂移原因：" + s.drift_reasons.join("；")));
    }
    box.appendChild(dbox);

    const cols = el("div", "detail-cols");

    // Seams & Exemplars
    const seamBox = el("div", "panel-box");
    seamBox.append(el("h4", "", "权威入口与黄金范例"));
    const seams = (s.explored && s.explored.authoritative_seams && s.explored.authoritative_seams.length)
      ? s.explored.authoritative_seams : (s.candidate_seams || []);
    if (!seams.length) {
      seamBox.append(el("p", "sub", "暂未映射到静态入口符号。"));
    } else {
      seams.forEach(item => {
        const row = el("div", "item-row");
        const title = el("div");
        title.append(el("b", "mono", item.symbol || ""));
        if (item.external_callers) title.append(el("span", "sub", "  (" + item.external_callers + " 处跨文件调用)"));
        if (item.role) title.append(el("span", "sub", " · " + item.role));
        row.appendChild(title);
        if (item.path) {
          const lnk = editorLink(item.path, item.line);
          row.appendChild(lnk || el("div", "mono", item.path + (item.line ? ":" + item.line : "")));
        }
        seamBox.appendChild(row);
      });
    }
    cols.appendChild(seamBox);

    // Legacy Warnings + Norms + Commands
    const guardBox = el("div", "panel-box");
    guardBox.append(el("h4", "", "历史旧债禁令 · 规范 · 验证命令"));
    if (s.legacy_do_not_copy && s.legacy_do_not_copy.length) {
      s.legacy_do_not_copy.forEach(w => {
        const row = el("div", "item-row");
        row.append(el("span", "warn-tag", "禁止效仿"), el("b", "mono", w.symbol || ""), el("div", "sub", w.reason || ""));
        guardBox.appendChild(row);
      });
    }
    if (s.governing_norms && s.governing_norms.length) {
      s.governing_norms.forEach(n => {
        const row = el("div", "item-row");
        row.append(el("span", "ok-tag", "规范"), el("b", "", n.section || n.source_path), el("div", "sub", n.text || ""));
        guardBox.appendChild(row);
      });
    }
    const cmds = [].concat(
      (s.observed_commands || []).map(c => ({cmd: c.command, src: "会话实测通过 x" + (c.pass_count || 1)})),
      (s.build_test_hints || []).map(h => ({cmd: h.command, src: h.source}))
    );
    cmds.slice(0, 5).forEach(c => {
      const row = el("div", "item-row");
      row.append(el("span", "ok-tag", "验证"), el("span", "mono", c.cmd), el("div", "sub", c.src));
      guardBox.appendChild(row);
    });
    if (guardBox.children.length === 1) guardBox.append(el("p", "sub", "暂无旧债禁令或额外规范。"));
    cols.appendChild(guardBox);

    // PR Review Contrasts inside this slot
    if (s.pr_contrasts && s.pr_contrasts.length) {
      const prBox = el("div", "panel-box");
      prBox.style.gridColumn = "1 / -1";
      prBox.append(el("h4", "", "PR 评审代码对照（" + s.pr_contrasts.length + " 条）"));
      s.pr_contrasts.slice(0, 4).forEach(p => {
        const row = el("div", "item-row");
        const top = el("div", "audit-meta");
        top.append(el("b", "", (p.source_review_id || "").replace(/^(ado|gh)-pr-/, "PR #")), el("span", "mono", p.module_key || ""));
        if (p.path) top.append(editorLink(p.path) || el("span", "mono", p.path));
        row.append(top, el("div", "", p.critique || ""));
        if (p.rejected_snippet || p.chosen_snippet) {
          const cp = el("div", "code-pair");
          cp.append(
            el("pre", "code-block code-bad", "❌ 改前：\n" + (p.rejected_snippet || "(无)")),
            el("pre", "code-block code-good", "✅ 改后：\n" + (p.chosen_snippet || "(无)"))
          );
          row.appendChild(cp);
        }
        prBox.appendChild(row);
      });
      cols.appendChild(prBox);
    }

    // Verified Runtime Execution Proofs + Memos inside this slot
    const rtRefs = s.verified_runtime_refs || [];
    if (rtRefs.length || (s.verified_memos && s.verified_memos.length) || (s.runtime_claims && s.runtime_claims.length)) {
      const rtBox = el("div", "panel-box");
      rtBox.style.gridColumn = "1 / -1";
      rtBox.append(el("h4", "", "真实运行时实证（Tier R1 单测 / Tier R2 App Runtime）与关联经验"));
      rtRefs.forEach(ref => {
        const row = el("div", "item-row");
        const isT2 = ref.tier === "tier2_app_runtime" || ref.kind === "android_app_runtime" || ref.kind === "adb_probe";
        row.append(
          el("span", isT2 ? "tier2-tag" : "tier-tag", isT2 ? "Tier R2 · App Runtime" : "Tier R1 · 构建/单测"),
          el("b", "mono", ref.command || ref.claim_id || ref.runner || ref.kind),
          el("span", "sub", " · " + (ref.passed_count ? ("通过 " + ref.passed_count + " 项 · ") : "") + (ref.environment || ref.kind) + (ref.git_head ? (" · @" + ref.git_head.slice(0, 8)) : "")),
          el("div", "", ref.summary || "")
        );
        if (ref.evidence_excerpt) row.append(el("pre", "code-block code-good", ref.evidence_excerpt));
        rtBox.appendChild(row);
      });
      (s.verified_memos || []).forEach(m => {
        const row = el("div", "item-row");
        row.append(el("span", "ok-tag", "Memo"), el("b", "", m.title), el("div", "sub", m.rule || ""));
        rtBox.appendChild(row);
      });
      (s.runtime_claims || []).forEach(c => {
        const row = el("div", "item-row");
        row.append(el("span", "ok-tag", "运行 Claim"), el("b", "", c.title), el("div", "sub", c.statement || ""));
        rtBox.appendChild(row);
      });
      cols.appendChild(rtBox);
    }

    box.appendChild(cols);
  }
  renderSlots();

  // 02 Layered Module Architecture SVG DAG
  const layerOrder = ["app", "feature", "domain", "contract", "core", "service", "support", "test"];
  const layerLabels = {
    app: "App / 壳层入口", feature: "Feature / 业务功能", domain: "Domain / 领域层",
    contract: "Contract / 契约接口", core: "Core / 核心基础", service: "Service / 服务通道",
    support: "Support / 工具支撑", test: "Test / 测试支撑"
  };
  const layerColors = {
    app: "#0d9488", feature: "#4f46e5", domain: "#0284c7", contract: "#7c3aed",
    core: "#059669", service: "#ea580c", support: "#64748b", test: "#94a3b8"
  };
  let showAllModules = false;
  let selectedModName = (D.modules[0] && D.modules[0].name) || "";
  let modQuery = "";

  const modSearch = document.getElementById("mod-search");
  const modToggle = document.getElementById("mod-toggle-all");
  if (D.modules.length <= 36) modToggle.style.display = "none";
  modSearch.oninput = () => { modQuery = modSearch.value.trim().toLowerCase(); renderArchGraph(); };
  modToggle.onclick = () => {
    showAllModules = !showAllModules;
    modToggle.textContent = showAllModules ? "仅显示 Top 36 核心模块" : ("显示全部 " + D.modules.length + " 个模块");
    renderArchGraph();
  };

  function renderArchGraph() {
    const stage = document.getElementById("arch-svg");
    const legEl = document.getElementById("arch-legend");
    stage.innerHTML = "";
    legEl.innerHTML = "";
    let mods = D.modules.filter(m => !modQuery || m.name.toLowerCase().includes(modQuery) || m.path.toLowerCase().includes(modQuery));
    if (!showAllModules && !modQuery) mods = mods.slice(0, 36);
    if (!mods.length) {
      stage.append(el("p", "sub", "无匹配模块。"));
      return;
    }

    const groups = {};
    mods.forEach(m => {
      const l = layerOrder.includes(m.layer) ? m.layer : "domain";
      (groups[l] = groups[l] || []).push(m);
    });
    const presentLayers = layerOrder.filter(l => groups[l] && groups[l].length);
    presentLayers.forEach(l => {
      const sp = el("span", "leg-dot");
      const dot = el("i"); dot.style.background = layerColors[l];
      sp.append(dot, document.createTextNode((layerLabels[l] || l) + " (" + groups[l].length + ")"));
      legEl.appendChild(sp);
    });

    const nodeW = 166, nodeH = 44, gapX = 16, gapY = 38, padX = 24, padY = 24, maxPerRow = 5;
    const pos = {};
    let curY = padY;
    let maxW = 680;
    presentLayers.forEach(l => {
      const arr = groups[l];
      curY += 20;
      arr.forEach((m, idx) => {
        const row = Math.floor(idx / maxPerRow);
        const col = idx % maxPerRow;
        const x = padX + col * (nodeW + gapX);
        const y = curY + row * (nodeH + 14);
        pos[m.name] = {x, y, cx: x + nodeW / 2, cy: y + nodeH / 2, layer: l, m};
        maxW = Math.max(maxW, x + nodeW + padX);
      });
      const rowsUsed = Math.ceil(arr.length / maxPerRow);
      curY += rowsUsed * (nodeH + 14) + gapY;
    });
    const totalH = curY + 12;

    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("width", String(maxW));
    svg.setAttribute("height", String(totalH));
    svg.setAttribute("viewBox", "0 0 " + maxW + " " + totalH);

    // Layer labels
    let ly = padY;
    presentLayers.forEach(l => {
      const txt = document.createElementNS(NS, "text");
      txt.setAttribute("x", String(padX));
      txt.setAttribute("y", String(ly + 12));
      txt.setAttribute("fill", layerColors[l]);
      txt.setAttribute("font-size", "11.5");
      txt.setAttribute("font-weight", "700");
      txt.textContent = layerLabels[l] || l;
      svg.appendChild(txt);
      const rowsUsed = Math.ceil(groups[l].length / maxPerRow);
      ly += 20 + rowsUsed * (nodeH + 14) + gapY;
    });

    const edgeEls = [];
    const visibleEdges = D.edges.filter(e => pos[e.source] && pos[e.target] && e.source !== e.target).slice(0, 220);
    visibleEdges.forEach(e => {
      const a = pos[e.source], b = pos[e.target];
      const path = document.createElementNS(NS, "path");
      const midY = (a.cy + b.cy) / 2;
      path.setAttribute("d", "M" + a.cx + "," + (a.y + nodeH) + " C" + a.cx + "," + midY + " " + b.cx + "," + midY + " " + b.cx + "," + b.y);
      path.setAttribute("fill", "none");
      path.setAttribute("stroke", "#cbd5e1");
      path.setAttribute("stroke-width", "1.1");
      path.setAttribute("opacity", "0.55");
      svg.appendChild(path);
      edgeEls.push({e, path});
    });

    const nodeEls = {};
    Object.values(pos).forEach(({x, y, layer, m}) => {
      const g = document.createElementNS(NS, "g");
      g.style.cursor = "pointer";
      const rect = document.createElementNS(NS, "rect");
      rect.setAttribute("x", String(x));
      rect.setAttribute("y", String(y));
      rect.setAttribute("width", String(nodeW));
      rect.setAttribute("height", String(nodeH));
      rect.setAttribute("rx", "9");
      rect.setAttribute("fill", m.name === selectedModName ? "#ecfdf5" : "#ffffff");
      rect.setAttribute("stroke", m.name === selectedModName ? "#0c222b" : layerColors[layer]);
      rect.setAttribute("stroke-width", m.name === selectedModName ? "2.2" : "1.3");
      const t1 = document.createElementNS(NS, "text");
      t1.setAttribute("x", String(x + 9));
      t1.setAttribute("y", String(y + 18));
      t1.setAttribute("font-size", "11");
      t1.setAttribute("font-weight", "700");
      t1.setAttribute("fill", "#0f242c");
      const shortName = m.name.length > 22 ? "…" + m.name.slice(-20) : m.name;
      t1.textContent = shortName;
      const t2 = document.createElementNS(NS, "text");
      t2.setAttribute("x", String(x + 9));
      t2.setAttribute("y", String(y + 34));
      t2.setAttribute("font-size", "9.5");
      t2.setAttribute("fill", "#526975");
      t2.textContent = m.files + " 文件 · PR " + m.pr_pairs + " · 依赖 " + m.out_deg;
      g.append(rect, t1, t2);
      g.onmouseenter = () => highlightModule(m.name);
      g.onmouseleave = () => highlightModule(null);
      g.onclick = () => { selectedModName = m.name; renderArchGraph(); renderModuleDetail(); };
      svg.appendChild(g);
      nodeEls[m.name] = {g, rect, m, layer};
    });

    function highlightModule(name) {
      if (!name) {
        edgeEls.forEach(({path}) => { path.setAttribute("stroke", "#cbd5e1"); path.setAttribute("stroke-width", "1.1"); path.setAttribute("opacity", "0.55"); });
        Object.values(nodeEls).forEach(({g}) => { g.style.opacity = "1"; });
        return;
      }
      const linked = new Set([name]);
      edgeEls.forEach(({e, path}) => {
        if (e.source === name) {
          linked.add(e.target);
          path.setAttribute("stroke", "#4f46e5");
          path.setAttribute("stroke-width", "2.1");
          path.setAttribute("opacity", "0.95");
        } else if (e.target === name) {
          linked.add(e.source);
          path.setAttribute("stroke", "#059669");
          path.setAttribute("stroke-width", "2.1");
          path.setAttribute("opacity", "0.95");
        } else {
          path.setAttribute("opacity", "0.12");
        }
      });
      Object.entries(nodeEls).forEach(([k, {g}]) => { g.style.opacity = linked.has(k) ? "1" : "0.35"; });
    }

    stage.appendChild(svg);
    renderModuleDetail();
  }

  function renderModuleDetail() {
    const aside = document.getElementById("mod-detail");
    aside.innerHTML = "";
    const m = D.modules.find(x => x.name === selectedModName) || D.modules[0];
    if (!m) { aside.append(el("p", "sub", "点击左侧模块查看架构先验。")); return; }
    aside.append(
      el("h3", "mono", m.name),
      el("p", "sub", (layerLabels[m.layer] || m.layer) + " · " + m.files + " 文件 · " + m.symbols + " 符号 · PR 对照 " + m.pr_pairs + " 条")
    );
    if (m.path) aside.append(el("p", "mono", "路径：" + m.path));

    const addGroup = (title, items, renderItem) => {
      if (!items || !items.length) return;
      const sec = el("div");
      sec.style.marginTop = "12px";
      sec.append(el("h4", "", title));
      items.forEach(it => sec.appendChild(renderItem(it)));
      aside.appendChild(sec);
    };
    addGroup("直接依赖（下游 " + m.deps.length + "）", m.deps.slice(0, 10), dep => {
      const b = el("button", "mod-badge", dep); b.type = "button";
      b.onclick = () => { selectedModName = dep; renderArchGraph(); };
      return b;
    });
    addGroup("被依赖方（上游 " + m.dependents.length + "）", m.dependents.slice(0, 10), dep => {
      const b = el("button", "mod-badge", dep); b.type = "button";
      b.onclick = () => { selectedModName = dep; renderArchGraph(); };
      return b;
    });
    addGroup("权威内部 API", m.apis, a => {
      const r = el("div", "item-row");
      r.append(el("b", "mono", a.symbol), el("span", "sub", " (" + a.callers + " 处调用)"));
      if (a.path) r.append(el("div", "", ""), editorLink(a.path, a.line) || el("div", "mono", a.path));
      return r;
    });
    addGroup("黄金范例文件", m.exemplars, p => {
      const r = el("div", "item-row");
      r.appendChild(editorLink(p) || el("span", "mono", p));
      return r;
    });
    addGroup("状态与并发契约", m.contracts, c => {
      const r = el("div", "item-row");
      r.append(el("b", "mono", c.name), el("span", "sub", " [" + (c.markers || []).join(", ") + "]"));
      return r;
    });
    addGroup("必改伴生文件", m.companions, p => el("div", "item-row mono", p));
  }
  renderArchGraph();

  // 03 Verification Audit Trail (Runtime Ledger + PR Backtest + PR Contrasts + Memos)
  const runtimeLedger = ((D.convergence || {}).axis_3_app_runtime || {}).probe_ledger || [];
  const blindSpots = ((D.convergence || {}).axis_2_pr_verification || {}).blind_spot_clusters || [];
  const contradictions = ((D.convergence || {}).axis_2_pr_verification || {}).contradictions || [];
  let auditTab = runtimeLedger.length ? "runtime" : "pairs";
  let auditQuery = "";
  const tabsWrap = document.getElementById("audit-tabs");
  [
    ["runtime", "真实运行实证 (" + runtimeLedger.length + ")"],
    ["backtest", "PR 回测盲区 (" + blindSpots.length + ")"],
    ["pairs", "PR 评审对照 (" + D.recent_pairs.length + ")"],
    ["memos", "实证 Memo (" + D.memos.length + ")"],
    ["claims", "运行 Claim (" + D.claims.length + ")"]
  ].forEach(([k, label]) => {
    const b = el("button", k === auditTab ? "active" : "", label);
    b.type = "button";
    b.onclick = () => {
      auditTab = k;
      Array.from(tabsWrap.children).forEach(c => c.classList.toggle("active", c === b));
      renderAudit();
    };
    tabsWrap.appendChild(b);
  });
  document.getElementById("audit-search").oninput = e => {
    auditQuery = e.target.value.trim().toLowerCase();
    renderAudit();
  };

  function renderAudit() {
    const list = document.getElementById("audit-list");
    list.innerHTML = "";
    if (auditTab === "runtime") {
      const items = runtimeLedger.filter(r => !auditQuery ||
        (r.slot_id + " " + r.slot_title + " " + r.command + " " + r.summary + " " + r.environment).toLowerCase().includes(auditQuery));
      if (!items.length) { list.append(el("p", "sub", "暂无已执行的 Tier R1/R2 真实运行实证记录（静态文档不会冒充运行实证）。")); return; }
      items.forEach(r => {
        const card = el("div", "audit-card");
        const isT2 = r.tier === "tier2_app_runtime";
        const meta = el("div", "audit-meta");
        meta.append(
          el("span", isT2 ? "tier2-tag" : "tier-tag", isT2 ? "Tier R2 · App Runtime" : "Tier R1 · 构建/单测"),
          el("b", "", r.slot_title + " (" + r.slot_id + ")"),
          el("span", "mono", r.environment || r.kind),
          el("span", "", (r.passed_count ? ("通过 " + r.passed_count + " 项 · ") : "") + (r.duration_s ? (r.duration_s + "s · ") : "") + (r.verified_at || "").slice(0, 19).replace("T", " "))
        );
        card.append(meta, el("div", "audit-title mono", r.command), el("div", "audit-crit", r.summary));
        list.appendChild(card);
      });
      return;
    }
    if (auditTab === "backtest") {
      const a2 = (D.convergence || {}).axis_2_pr_verification || {};
      const sumCard = el("div", "audit-card");
      sumCard.append(
        el("div", "audit-title", "PR 回测覆盖率：" + (a2.critique_alignment_pct || 0) + "%（" + (a2.distinct_prs || 0) + " 个真实 PR · " + (a2.total_active_pairs || 0) + " 条评审对照）"),
        el("div", "audit-crit", "时间窗口收敛曲线：早期窗口 " + (a2.earliest_window_pct || 0) + "% → 最新窗口 " + (a2.latest_window_pct || 0) + "% · 模块先验命中 " + (a2.module_coverage_pct || 0) + "% · 矛盾条目 " + (a2.contradiction_count || 0))
      );
      list.appendChild(sumCard);
      contradictions.forEach(ct => {
        const card = el("div", "audit-card");
        card.append(
          el("div", "audit-meta", "⚠️ 发现权威入口与新 PR 矛盾 · 槽位 " + ct.slot_id + " · PR #" + ct.pr_id),
          el("div", "audit-title mono", ct.symbol),
          el("div", "audit-crit", ct.critique)
        );
        list.appendChild(card);
      });
      if (!blindSpots.length) { list.append(el("p", "sub", "🎉 当前无剩余高优 PR 盲区簇。")); return; }
      blindSpots.forEach(b => {
        const card = el("div", "audit-card");
        card.append(
          el("div", "audit-meta", "未收敛盲区簇 · 频次 " + b.count + " · PR: " + (b.pr_ids || []).join(", ")),
          el("div", "audit-title mono", b.module_key + " [" + b.category + "]"),
          el("div", "audit-crit", b.sample_critique || "")
        );
        list.appendChild(card);
      });
      return;
    }
    if (auditTab === "pairs") {
      const items = D.recent_pairs.filter(p => !auditQuery ||
        (p.summary + " " + p.critique + " " + p.module_key + " " + p.path + " " + p.source_review_id).toLowerCase().includes(auditQuery));
      if (!items.length) { list.append(el("p", "sub", "暂无匹配的 PR 评审对照记录。")); return; }
      items.forEach(p => {
        const card = el("div", "audit-card");
        const meta = el("div", "audit-meta");
        meta.append(
          el("b", "", (p.source_review_id || "").replace(/^(ado|gh)-pr-/, "PR #")),
          el("span", "ok-tag", p.category_label),
          el("span", "mono", p.module_key || "")
        );
        if (p.origin === "self_pr_rework") meta.append(el("span", "warn-tag", "自提返工"));
        if (p.has_code_contrast) meta.append(el("span", "ok-tag", "含改前/改后代码对照"));
        meta.append(el("span", "", p.created_at));
        card.append(meta, el("div", "audit-title", p.summary));
        if (p.path) {
          const loc = el("div", "sub");
          loc.append(editorLink(p.path, p.line) || el("span", "mono", p.path));
          card.appendChild(loc);
        }
        if (p.critique) card.append(el("div", "audit-crit", p.critique));
        if (p.rejected_snippet || p.chosen_snippet) {
          const cp = el("div", "code-pair");
          cp.append(
            el("pre", "code-block code-bad", "❌ 改前写法：\n" + (p.rejected_snippet || "(无)")),
            el("pre", "code-block code-good", "✅ 改后写法：\n" + (p.chosen_snippet || "(无)"))
          );
          card.appendChild(cp);
        }
        list.appendChild(card);
      });
    } else if (auditTab === "memos") {
      const items = D.memos.filter(m => !auditQuery || (m.title + " " + m.rule + " " + m.trap).toLowerCase().includes(auditQuery));
      if (!items.length) { list.append(el("p", "sub", "暂无匹配的实证 Memo。")); return; }
      items.forEach(m => {
        const card = el("div", "audit-card");
        card.append(
          el("div", "audit-meta", "Memo v" + m.version + " · " + m.updated_at),
          el("div", "audit-title", m.title),
          el("div", "audit-crit", "适用：" + m.when),
          el("div", "audit-crit", "✅ 做法：" + m.rule),
          el("div", "audit-crit", "🚫 避坑：" + m.trap)
        );
        list.appendChild(card);
      });
    } else {
      const items = D.claims.filter(c => !auditQuery || (c.title + " " + c.statement).toLowerCase().includes(auditQuery));
      if (!items.length) { list.append(el("p", "sub", "暂无匹配的运行实证 Claim。")); return; }
      items.forEach(c => {
        const card = el("div", "audit-card");
        card.append(
          el("div", "audit-meta", "运行实证 · " + c.task_type + " · " + c.updated_at),
          el("div", "audit-title", c.title),
          el("div", "audit-crit", c.statement)
        );
        list.appendChild(card);
      });
    }
  }
  renderAudit();

  // 04 V3 Autonomous Reinforcement Curve, Reinforced Laws & PR Case Studies
  const R = D.reinforcement || {};
  const curve = R.convergence_curve || [];
  const curveWrap = document.getElementById("loop-curve-wrap");
  if (curveWrap) {
    const kpi = el("div", "stat-grid");
    [
      ["已精读 PR 案例", R.total_pr_studies || 0, "训练池 " + (R.train_pr_pool || 0) + " · 留出评测集 " + (R.held_out_eval_prs || 0) + " PR"],
      ["抽象升华主法则", (R.principles_count || 0) + " / " + (R.total_laws || 0),
       "已归并碎片 " + (R.consolidated_fragments_count || 0) + " 条 · 运行实证 " + ((R.law_lifecycle_counts || {}).RUNTIME_VERIFIED || 0) + " 条"],
      ["最新留出集收敛分", curve.length ? (curve[curve.length - 1].convergence_score.toFixed(1) + "%") : "未评测",
       curve.length ? ("架构命中 " + curve[curve.length - 1].seam_hit_pct + "% · 改前拦截 " + curve[curve.length - 1].rejected_catch_pct + "% · 合并零误报 " + curve[curve.length - 1].merged_clean_pct + "%") : "运行 llr repo-loop tick 生成收敛曲线"]
    ].forEach(([k, v, s]) => {
      const b = el("div", "stat-box");
      b.append(el("div", "k", k), el("div", "v", v), el("div", "s", s));
      kpi.appendChild(b);
    });
    curveWrap.appendChild(kpi);

    if (curve.length >= 2) {
      const NS = "http://www.w3.org/2000/svg";
      const W = 820, H = 175, px = 42, py = 18, pw = W - px * 2, ph = H - py * 2 - 14;
      const svg = document.createElementNS(NS, "svg");
      svg.setAttribute("viewBox", "0 0 " + W + " " + H);
      svg.style.width = "100%"; svg.style.maxWidth = "860px"; svg.style.marginTop = "12px";
      [0, 50, 100].forEach(val => {
        const y = py + ph - (val / 100) * ph;
        const ln = document.createElementNS(NS, "line");
        ln.setAttribute("x1", String(px)); ln.setAttribute("x2", String(W - px));
        ln.setAttribute("y1", String(y)); ln.setAttribute("y2", String(y));
        ln.setAttribute("stroke", "#e2e8f0"); ln.setAttribute("stroke-dasharray", "3,3");
        svg.appendChild(ln);
        const lb = document.createElementNS(NS, "text");
        lb.setAttribute("x", "6"); lb.setAttribute("y", String(y + 4));
        lb.setAttribute("font-size", "10"); lb.setAttribute("fill", "#64748b");
        lb.textContent = val + "%";
        svg.appendChild(lb);
      });
      const drawSeries = (key, color, width) => {
        const pts = curve.map((pt, i) => {
          const x = px + (curve.length === 1 ? pw / 2 : (i / (curve.length - 1)) * pw);
          const y = py + ph - (Math.min(100, Math.max(0, pt[key] || 0)) / 100) * ph;
          return [x, y, pt];
        });
        const pl = document.createElementNS(NS, "polyline");
        pl.setAttribute("fill", "none"); pl.setAttribute("stroke", color); pl.setAttribute("stroke-width", String(width));
        pl.setAttribute("points", pts.map(p => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" "));
        svg.appendChild(pl);
        pts.forEach(([x, y, pt]) => {
          const c = document.createElementNS(NS, "circle");
          c.setAttribute("cx", String(x)); c.setAttribute("cy", String(y)); c.setAttribute("r", "3.2");
          c.setAttribute("fill", color);
          svg.appendChild(c);
        });
      };
      drawSeries("convergence_score", "#0d9488", 2.5);
      drawSeries("rejected_catch_pct", "#4f46e5", 1.7);
      drawSeries("merged_clean_pct", "#059669", 1.5);
      curve.forEach((pt, i) => {
        const x = px + (i / (curve.length - 1)) * pw;
        const t = document.createElementNS(NS, "text");
        t.setAttribute("x", String(x)); t.setAttribute("y", String(H - 4));
        t.setAttribute("text-anchor", "middle"); t.setAttribute("font-size", "10"); t.setAttribute("fill", "#64748b");
        t.textContent = "E" + pt.epoch + " (" + pt.studies_count + "PR)";
        svg.appendChild(t);
      });
      curveWrap.appendChild(svg);
      const leg2 = el("div", "legend-row");
      [["#0d9488", "综合收敛分"], ["#4f46e5", "改前代码拦截率 (Recall)"], ["#059669", "最终合并零误报率 (Precision)"]].forEach(([col, txt]) => {
        const sp = el("span", "leg-dot"); const dot = el("i"); dot.style.background = col;
        sp.append(dot, document.createTextNode(txt)); leg2.appendChild(sp);
      });
      curveWrap.appendChild(leg2);
    }

    let loopTab = "laws";
    const ltWrap = document.getElementById("loop-tabs");
    [["laws", "强化规律库 (" + (R.laws || []).length + ")"], ["studies", "PR 精读案例 (" + (R.recent_studies || []).length + ")"]].forEach(([k, label]) => {
      const b = el("button", k === "laws" ? "active" : "", label);
      b.type = "button";
      b.onclick = () => {
        loopTab = k;
        Array.from(ltWrap.children).forEach(c => c.classList.toggle("active", c === b));
        renderLoopList();
      };
      ltWrap.appendChild(b);
    });
    function renderLoopList() {
      const box = document.getElementById("loop-list");
      box.innerHTML = "";
      if (loopTab === "laws") {
        const items = R.laws || [];
        if (!items.length) { box.append(el("p", "sub", "运行 llr repo-loop tick 开始循序精读 PR 并沉淀规律。")); return; }
        items.slice(0, 20).forEach(lw => {
          const card = el("div", "audit-card");
          const meta = el("div", "audit-meta");
          if (lw.is_abstracted_principle) {
            meta.append(el("span", "tier-tag", "🧠 抽象升华主法则"));
          }
          meta.append(
            el("span", lw.lifecycle === "RUNTIME_VERIFIED" ? "tier-tag" : "ok-tag", lw.lifecycle_label + " · v" + lw.version),
            el("b", "mono", lw.facet_id || lw.slot_id),
            el("span", "", "支撑 PR x" + lw.support_count + " · 置信度 " + Math.round(lw.confidence * 100) + "% · " + (lw.supporting_prs || []).slice(0, 4).join(", "))
          );
          card.append(meta, el("div", "audit-title", lw.title), el("div", "audit-crit", lw.statement));
          if (lw.mechanism_why) {
            card.append(el("div", "sub", "⚙️ 因果机理：" + lw.mechanism_why));
          }
          if (lw.scope_variants && lw.scope_variants.length) {
            card.append(el("div", "sub", "🧭 分场景边界：" + lw.scope_variants.join(" ｜ ")));
          }
          if (lw.falsifiable_hypothesis) {
            card.append(el("div", "sub", "🧪 待证伪假设：" + lw.falsifiable_hypothesis));
          }
          if (lw.forbidden_patterns && lw.forbidden_patterns.length) {
            card.append(el("div", "sub mono", "🚫 零误报拦截特征：" + lw.forbidden_patterns.slice(0, 8).join(", ") + (lw.forbidden_patterns.length > 8 ? " …(共" + lw.forbidden_patterns.length + "项)" : "")));
          }
          if (lw.preferred_seams && lw.preferred_seams.length) {
            card.append(el("div", "sub mono", "✅ 推荐范式：" + lw.preferred_seams.slice(0, 8).join(", ") + (lw.preferred_seams.length > 8 ? " …(共" + lw.preferred_seams.length + "项)" : "")));
          }
          box.appendChild(card);
        });
      } else {
        const items = R.recent_studies || [];
        if (!items.length) { box.append(el("p", "sub", "暂无 PR 精读案例记录。")); return; }
        items.forEach(st => {
          const card = el("div", "audit-card");
          card.append(
            el("div", "audit-meta", st.pr_id + " · " + st.source + " · " + st.studied_at + " · 提炼规律 " + (st.law_ids || []).length + " 条"),
            el("div", "audit-title", st.title),
            el("div", "audit-crit", "【实现了什么】" + st.what),
            el("div", "audit-crit", "【为何如此架构】" + st.why_architecture)
          );
          box.appendChild(card);
        });
      }
    }
    renderLoopList();
  }

  document.getElementById("footer-meta").textContent =
    "NooMesh 本地知识架构图谱 · 严格本地私有 · 源码锚点可回溯 · " + D.workspace;
})();
"""
