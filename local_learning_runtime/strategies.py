"""Opt-in, version-bound coaching. Suggestions never execute a fix or alter a gate."""

import json
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from .core import RuntimeErrorBase, canonical, digest, identifier, now, require
from .learning import LOW_SALIENCE_TERMS, tokenize
from .memos import get_memo, verify_memo_live

STAGES = ("plan", "edit", "review")
MODES = ("shadow", "suggest", "paused", "rollback")
RESPONSES = ("adopted", "dismissed", "not_applicable")


def _active(store, ws, memo, version):
    row = store.db.execute("SELECT revision,body FROM strategies WHERE workspace=? AND memo=? AND version=? "
                           "ORDER BY revision DESC LIMIT 1", (ws, memo, version)).fetchone()
    return dict(json.loads(row[1]), revision=row[0]) if row else None


def _source(store, ws, memo, version):
    row = get_memo(store, ws, memo)
    require(row["version"] == version, "Reauthorize after a Memo revision")
    require(not verify_memo_live(store, ws, memo)["anchor_drift"], "Recheck changed sources first")
    return row["spec"]


def configure(store, ws, memo, version, mode, expected, approve, stages=STAGES, restore=None):
    require(approve is True and mode in MODES, "Choose and approve a strategy mode")
    require(type(version) is int and version > 0 and type(expected) is int and expected >= 0,
            "Provide current Memo version and strategy revision")
    require(isinstance(stages, (tuple, list)) and stages and all(s in STAGES for s in stages), "Invalid stages")
    with store.transaction():
        old = _active(store, ws, memo, version)
        require((old["revision"] if old else 0) == expected, "Strategy revision conflict")
        if mode == "rollback":
            row = store.db.execute("SELECT body FROM strategies WHERE workspace=? AND memo=? AND version=? "
                                   "AND revision=?", (ws, memo, version, restore)).fetchone()
            require(type(restore) is int and row is not None, "Choose an earlier strategy revision")
            previous = json.loads(row[0])
            mode, stages = previous["mode"], previous["stages"]
        elif mode == "paused":
            require(old is not None, "No strategy to pause")
            stages = old["stages"]
        if mode != "paused":
            _source(store, ws, memo, version)
        data = {"mode": mode, "stages": sorted(set(stages)), "created_at": now(), "restored_from": restore}
        store.db.execute("INSERT INTO strategies VALUES (?,?,?,?,?)",
                         (ws, memo, version, expected + 1, canonical(data)))
    return dict(data, status="CONFIGURED", workspace=ws, memo=memo, version=version, revision=expected+1)


def _event(store, ws, memo, version, revision, task, event, body, key):
    eid = digest(canonical([ws, memo, version, revision, task, key]).encode())
    store.db.execute("INSERT OR IGNORE INTO strategy_events VALUES (?,?,?,?,?,?,?,?,?)",
                     (ws, eid, memo, version, revision, task, event, canonical(body), now()))
    return eid


def _muted(store, ws, memo, version, rev):
    recent = store.db.execute("SELECT event FROM strategy_events WHERE rowid IN ("
                              "SELECT max(rowid) FROM strategy_events WHERE workspace=? AND memo=? AND version=? "
                              "AND revision=? AND event IN ('adopted','dismissed','not_applicable') GROUP BY task) "
                              "ORDER BY rowid DESC LIMIT 3", (ws, memo, version, rev))
    return [row[0] for row in recent] == ["not_applicable"] * 3


def consider(store, ws, task, stage, prompt="", paths=(), budget=12000):
    """At most one targeted tip per stage and task. No prompt or path enters the ledger."""
    identifier(task, "Task")
    require(stage in STAGES, "Unknown strategy stage")
    rows = store.db.execute("SELECT memo,version,max(revision) AS rev FROM strategies WHERE workspace=? "
                            "GROUP BY memo,version ORDER BY memo", (ws,)).fetchall()
    if not rows:
        return None
    terms = tokenize(prompt) - LOW_SALIENCE_TERMS
    options = []
    for memo, version, rev in rows:
        policy = _active(store, ws, memo, version)
        if (not policy or policy["revision"] != rev or policy["mode"] == "paused"
                or stage not in policy["stages"]):
            continue
        try:
            spec = _source(store, ws, memo, version)
        except (RuntimeErrorBase, ValueError, OSError):
            continue
        matches = terms & tokenize(" ".join([spec["title"], spec["when"], *spec.get("tags", [])]))
        anchors = spec["verification"]["anchors"] + spec.get("precedents", [])
        root = Path(store.workspace(ws)["root"]).resolve()
        paths_hit = any((root / anchor["path"]).resolve() == (root / path).resolve()
                        for anchor in anchors for path in paths if path)
        if not paths_hit and (stage == "edit" or len(matches) < 2):
            continue
        reason = "触及经验引用的源码" if paths_hit else "任务与已确认经验的适用条件相符"
        if store.db.execute("SELECT 1 FROM strategy_events WHERE workspace=? AND memo=? AND version=? "
                            "AND revision=? AND task=? AND event IN ('not_applicable','dismissed')",
                            (ws, memo, version, rev, task)).fetchone():
            continue
        live = policy["mode"] == "suggest" and not _muted(store, ws, memo, version, rev)
        options.append((int(live), int(paths_hit), len(matches), memo, version, rev, policy, spec, reason))
    if not options:
        return None
    _, _, _, memo, version, rev, policy, spec, reason = max(options, key=lambda t: t[:4])
    with store.transaction():
        if _active(store, ws, memo, version) != policy:
            return None
        _source(store, ws, memo, version)
        sent = store.db.execute("SELECT body FROM strategy_events WHERE workspace=? AND task=? "
                                "AND event IN ('shadow','suggested','muted')", (ws, task))
        if any(json.loads(row[0])["stage"] == stage for row in sent):
            return None
        event = "shadow" if policy["mode"] == "shadow" else (
            "muted" if _muted(store, ws, memo, version, rev) else "suggested")
        tip = {"id": "0" * 64, "task": task, "memo": memo, "version": version, "stage": stage,
               "reason": reason, "title": spec["title"], "when": spec["when"], "action": spec["rule"],
               "basis": spec.get("lesson", {}).get("basis", "unspecified")}
        if event == "suggested" and len(canonical(tip).encode()) > budget:
            return None
        tip["id"] = _event(store, ws, memo, version, rev, task, event, {"stage": stage}, stage)
    return tip if event == "suggested" else None


def respond(store, ws, suggestion, response, approve):
    require(approve is True and response in RESPONSES, "Confirm feedback on a displayed suggestion")
    with store.transaction():
        row = store.db.execute("SELECT * FROM strategy_events WHERE workspace=? AND id=? AND event='suggested'",
                               (ws, suggestion)).fetchone()
        require(row, "Unknown suggestion")
        memo, version, rev = row["memo"], row["version"], row["revision"]
        _source(store, ws, memo, version)
        require(_active(store, ws, memo, version)["revision"] == rev, "Stale suggestion")
        eid = _event(store, ws, memo, version, rev, row["task"], response,
                     {"suggestion": suggestion}, "response:" + suggestion)
        require(store.db.execute("SELECT event FROM strategy_events WHERE id=?", (eid,)).fetchone()[0] == response,
                "Suggestion already rated")
    return {"status": "RECORDED", "muted": _muted(store, ws, memo, version, rev)}


def measure(store, ws, memo, version, task, rule_id, approve, *, model, task_type, complexity):
    """Compare only actual worktree diffs against the same base, rule, files and cohort."""
    from .rulepacks import load_effective_rulepack
    from .structural_gates import (_eval_forbidden_pattern_in_layer, _is_main_source,
                                   _matches_extensions, _matching_layers, _parse_unified_diff)
    require(approve is True, "Approve local measurement")
    for key in (task, model, task_type, complexity, rule_id):
        identifier(key, "Measurement label")
    _source(store, ws, memo, version)
    policy = _active(store, ws, memo, version)
    require(policy and policy["mode"] != "paused", "Choose shadow or suggestion mode first")
    pack = load_effective_rulepack(store, ws)
    rule = next((r for r in pack["rules"] if r["id"] == rule_id and r.get("memo_id") == memo
                 and r.get("memo_workspace") == ws and r["kind"] == "forbidden_pattern_in_layer"), None)
    require(rule, "Choose a linked local layer check")
    root = Path(store.workspace(ws)["root"]).resolve()

    def git(*args):
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, timeout=15)
        require(result.returncode == 0 and len(result.stdout) <= 4_000_000, "Local diff unavailable or too large")
        return result.stdout.decode("utf-8")

    def relevant(path):
        return (_is_main_source(path) and _matches_extensions(path, rule.get("file_extensions", [".kt"]))
                and rule["layer"] in _matching_layers(path, pack["layers"]))

    require(Path(git("rev-parse", "--show-toplevel").strip()).resolve() == root,
            "Measure from a workspace whose root is the Git checkout")
    base = git("rev-parse", "HEAD").strip()
    untracked = git("ls-files", "--others", "--exclude-standard", "-z", "--", ".").split("\0")
    require(not any(relevant(path) for path in untracked if path), "Untracked files prevent a complete check")
    flags = ("--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    diff = git("diff", *flags, base, "--", ".")
    paths = git("diff", *flags, "--name-only", "--diff-filter=AMT", "-z", base, "--", ".").split("\0")
    expected = {path for path in paths if path and relevant(path)}
    require(git("rev-parse", "HEAD").strip() == base, "Checkout changed while checking")
    files = {path: lines for path, lines in _parse_unified_diff(diff).items() if relevant(path)
             and any(text.strip() and not text.strip().startswith(("//", "/*", "*")) for _, text in lines)}
    require(set(files) == expected, "Incomplete or unsupported diff. Cannot report a pass.")
    require(files, "No applicable additions. Absence of coverage is not a pass.")
    failures = _eval_forbidden_pattern_in_layer(rule, files, pack["layers"])
    cohort = {"model": model, "task_type": task_type, "complexity": complexity,
              "check": digest(canonical([rule, pack["layers"]]).encode()), "rule_id": rule_id}
    scope = digest(canonical([base, sorted(files), cohort]).encode())
    check = {"scope": scope, "cohort": cohort, "diff": digest(canonical(files).encode()),
             "result": "FAIL" if failures else "PASS", "mode": policy["mode"]}
    rev = policy["revision"]
    with store.transaction():
        require(_active(store, ws, memo, version) == policy, "Strategy changed while checking")
        _source(store, ws, memo, version)
        rows = store.db.execute("SELECT body FROM strategy_events WHERE workspace=? AND memo=? AND version=? "
                                "AND revision=? AND task=? AND event='check' ORDER BY rowid DESC",
                                (ws, memo, version, rev, task)).fetchall()
        if rows:
            prior = json.loads(rows[0][0])
            require(prior["scope"] == scope, "Check scope changed. Use a separate task.")
        if not rows or prior["diff"] != check["diff"]:
            _event(store, ws, memo, version, rev, task, "check", check, ["check", len(rows)])
    return dict(check, status="MEASURED", violations=len(failures))


def report(store, ws):
    store.workspace(ws)
    policies = []
    for memo, version in store.db.execute("SELECT DISTINCT memo,version FROM strategies WHERE workspace=? "
                                          "ORDER BY memo,version", (ws,)):
        policy = _active(store, ws, memo, version)
        try:
            _source(store, ws, memo, version)
            state = "muted" if (policy["mode"] == "suggest" and
                                _muted(store, ws, memo, version, policy["revision"])) else policy["mode"]
        except (RuntimeErrorBase, ValueError, OSError):
            state = "held"
        policies.append(dict(policy, memo=memo, version=version, effective=state))
    history = defaultdict(list)
    counts = Counter()
    for row in store.db.execute("SELECT * FROM strategy_events WHERE workspace=? ORDER BY rowid", (ws,)):
        counts[row["event"]] += 1
        if row["event"] == "check":
            data = json.loads(row["body"])
            history[row["memo"], row["version"], row["revision"], row["task"]].append(data)
    cohorts = {}
    for (memo, version, rev, _), checks in history.items():
        first, last = checks[0], checks[-1]
        cohort = dict(first["cohort"], memo=memo, version=version, revision=rev, mode=first["mode"])
        totals = cohorts.setdefault(canonical(cohort), dict(cohort, checked_tasks=0, first_pass=0,
                                                            found_violation=0, resolved=0, final_fail=0))
        totals["checked_tasks"] += 1
        totals["first_pass"] += int(first["result"] == "PASS")
        totals["found_violation"] += int(any(c["result"] == "FAIL" for c in checks))
        totals["resolved"] += int(any(c["result"] == "FAIL" for c in checks) and last["result"] == "PASS")
        totals["final_fail"] += int(last["result"] == "FAIL")
    return {"workspace": ws, "policies": policies, "events": dict(counts), "cohorts": list(cohorts.values()),
            "notice": "Only measured tasks are compared. No avoided-error or causal claim."}
