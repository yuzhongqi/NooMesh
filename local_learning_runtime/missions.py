"""Explicit bounded learning missions; no implicit resume or model loop."""

import json
import math
import os
import secrets
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict

from .core import (Store, RuntimeErrorBase, canonical, digest, file_digest, identifier,
                   now, object_fields, require, workspace_file)
from .learning import ingest, load_policy, privacy_key
from .privacy import sanitize
from .solutions import execute_solution
from .gateway_transport import send_gateway
from . import learning_capabilities


MAX_BYTES = 32 * 1024 * 1024
BUILTIN_QUESTIONS = ("inventory", "inspect_file", "verify_solution", "model_explain")


def _question_provider(store, workspace, kind, *, internal=False):
    if kind in BUILTIN_QUESTIONS:
        return None
    provider = learning_capabilities.for_question(store, workspace, kind, internal=internal)
    require(provider is not None, "Unknown learning task")
    return provider


def create_mission(store: Store, spec: Dict[str, Any]) -> Dict[str, Any]:
    object_fields(spec, {"schema", "id", "workspace", "goal", "deadline", "permissions",
                         "budgets", "questions"})
    require(spec["schema"] == "llr.mission.v1", "Unknown mission schema")
    identifier(spec["id"], "Mission")
    store.workspace(spec["workspace"])
    require(isinstance(spec["goal"], str) and len(spec["goal"]) <= 2000, "Invalid mission goal")
    deadline = datetime.fromisoformat(spec["deadline"].replace("Z", "+00:00"))
    require(deadline.tzinfo is not None and deadline.timestamp() > time.time(), "Deadline must be in future")
    object_fields(spec["permissions"], {"read_source", "run_validators", "allow_model"}, {"share"})
    require(all(type(value) is bool for value in spec["permissions"].values()), "Permissions must be bool")
    object_fields(spec["budgets"], {"max_items", "max_seconds", "max_files",
                                   "max_model_calls", "max_packet_bytes", "max_spend_micro"},
                  {"max_bytes", "max_validations"})
    limits = {"max_items": (1, 32), "max_seconds": (1, 21600), "max_files": (1, 1000),
              "max_model_calls": (0, 32), "max_packet_bytes": (1000, 12000),
              "max_spend_micro": (0, 100_000_000), "max_bytes": (1, MAX_BYTES),
              "max_validations": (0, 32)}
    for name, value in spec["budgets"].items():
        low, high = limits[name]
        require(type(value) is int and low <= value <= high, "Invalid budget: " + name)
    require(isinstance(spec["questions"], list) and 0 < len(spec["questions"])
            <= spec["budgets"]["max_items"], "Question count exceeds budget")
    for index, question in enumerate(spec["questions"]):
        require(isinstance(question, dict) and isinstance(question.get("kind"), str), "Unknown learning task")
        provider = _question_provider(store, spec["workspace"], question["kind"])
        if provider is not None:
            provider.validate_question(spec, question)
            continue
        require(spec["goal"] and isinstance(question.get("goal"), str) and bool(question["goal"]),
                "Question goal required")
        if question["kind"] == "inventory":
            object_fields(question, {"kind", "goal", "glob"})
            require(isinstance(question["glob"], str) and not Path(question["glob"]).is_absolute()
                    and ".." not in Path(question["glob"]).parts, "Inventory glob must stay in workspace")
        elif question["kind"] == "inspect_file":
            object_fields(question, {"kind", "goal", "path"})
        elif question["kind"] == "verify_solution":
            object_fields(question, {"kind", "goal", "solution", "parameters", "conditions"})
        else:
            object_fields(question, {"kind", "goal", "input_from"})
            require(isinstance(question["input_from"], list)
                    and all(type(item) is int and 0 <= item < index for item in question["input_from"]),
                    "Model questions can reference only prior checkpoints")
    safe, changed = sanitize(spec, privacy_key(store))
    require(not changed, "Mission contract contains sensitive literals; minimize before approval")
    body = dict(safe, created_at=now(), started_at=None, active_seconds=0.0)
    body["deadline"] = deadline.isoformat()
    with store.transaction():
        require(store.db.execute("SELECT 1 FROM missions WHERE id=?", (spec["id"],)).fetchone() is None,
                "Mission ID already exists")
        store.db.execute("INSERT INTO missions VALUES (?,?,?,?,?)",
                         (spec["id"], spec["workspace"], "DRAFT", canonical(body), now()))
        for index, question in enumerate(spec["questions"]):
            store.db.execute("INSERT INTO mission_items VALUES (?,?,?,?,?,?)",
                             (spec["id"], index, "PENDING", canonical(question), "{}", now()))
    return mission_status(store, spec["id"])


def mission_status(store: Store, mission: str) -> Dict[str, Any]:
    row = store.db.execute("SELECT * FROM missions WHERE id=?", (mission,)).fetchone()
    require(row is not None, "Mission not found")
    return {"id": mission, "workspace": row["workspace"], "state": row["state"],
            "completion_meaning": "Queue checkpoints completed; semantic claims retain their own verification level",
            "contract": json.loads(row["body"]), "updated_at": row["updated_at"],
            "items": [dict(item, body=json.loads(item["body"]), result=json.loads(item["result"]))
                      for item in store.db.execute("SELECT * FROM mission_items WHERE mission=? "
                                                   "ORDER BY ordinal", (mission,))]}


def _transition(store: Store, current: Dict[str, Any], target: str) -> None:
    """Charge a suspended worker once, even when another process takes over."""
    spec = current["contract"]
    if current["state"] == "WAITING_AGENT":
        # Keep collected evidence (especially a completed validator run) on pause,
        # but a lease granted under an earlier approval must never survive it.
        for item in current["items"]:
            if item["state"] == "WAITING_AGENT":
                item["result"].pop("lease_hash", None)
                item["result"].pop("expires_at", None)
                _save_pending(store, item)
    if current["state"] == "RUNNING":
        active = next((i for i in current["items"] if i["state"] == "RUNNING"), None)
        if active:
            # updated_at is set atomically with the claim and survives host restarts.
            elapsed = time.time() - datetime.fromisoformat(active["updated_at"]).timestamp()
            spec["active_seconds"] += max(0.0, elapsed)
    store.db.execute("UPDATE missions SET state=?,body=?,updated_at=? WHERE id=?",
                     (target, canonical(spec), now(), current["id"]))


def interrupt(store: Store, mission: str) -> None:
    with store.transaction():
        if store.db.execute("SELECT 1 FROM missions WHERE id=? AND state='RUNNING'", (mission,)).fetchone():
            _transition(store, mission_status(store, mission), "WAITING_USER")


def control(store: Store, mission: str, action: str, approve: bool = False) -> Dict[str, Any]:
    require(action in ("approve", "start", "pause", "resume", "cancel"), "Unknown mission action")
    transitions = {
        "approve": ({"DRAFT"}, "APPROVED"), "start": ({"APPROVED"}, "RUNNING"),
        "pause": ({"RUNNING", "WAITING_AGENT"}, "PAUSED"),
        "resume": ({"PAUSED", "WAITING_USER"}, "RUNNING"),
        "cancel": ({"DRAFT", "APPROVED", "RUNNING", "PAUSED", "WAITING_USER", "WAITING_AGENT"}, "CANCELLED")}
    allowed, target = transitions[action]
    with store.transaction():
        current = mission_status(store, mission)
        spec = current["contract"]
        require(current["state"] in allowed, "Invalid mission transition")
        if action in ("approve", "resume"):
            require(approve, "Explicit approval needed for learning or resume")
            load_policy(store, current["workspace"])
            require(datetime.fromisoformat(spec["deadline"]).timestamp() > time.time(), "Deadline expired")
        if action in ("approve", "start", "resume"):
            for question in spec["questions"]:
                provider = _question_provider(store, spec["workspace"], question["kind"])
                if action == "approve" and provider is not None and question["kind"] in provider.STEPS:
                    provider.bind_checks(store, spec)
        if action == "start":
            spec["started_at"] = now()
        if action == "resume" and any(i["state"] == "WAITING_AGENT" for i in current["items"]):
            target = "WAITING_AGENT"
        _transition(store, current, target)
        if action == "resume":
            for item in current["items"]:
                if item["state"] not in ("BLOCKED", "RUNNING"):
                    continue
                kind = item["body"]["kind"]
                provider = _question_provider(store, spec["workspace"], kind, internal=True)
                require(kind != "verify_solution" and not (provider and kind in provider.RUNTIME_STEPS),
                        "Review interrupted runtime outcome; do not rerun implicitly")
                if kind == "model_explain" or (provider and kind in provider.STEPS):
                    request_id = digest(canonical([mission, item["body"]]).encode())
                    require(store.db.execute("SELECT 1 FROM mission_model_calls WHERE id=?",
                                             (request_id,)).fetchone() is None,
                            "Model request was already attempted; audit billing before a new mission")
                store.db.execute("UPDATE mission_items SET state='PENDING',result='{}',updated_at=? WHERE mission=? "
                                 "AND ordinal=?", (now(), mission, item["ordinal"]))
    return mission_status(store, mission)


def model_explain(store: Store, mission: str, spec: Dict[str, Any],
                  question: Dict[str, Any], stop: float, guard: Callable[[], None]) -> Dict[str, Any]:
    evidence = []
    for index in question["input_from"]:
        row = store.db.execute("SELECT state,result FROM mission_items WHERE mission=? AND ordinal=?",
                               (mission, index)).fetchone()
        require(row is not None and row["state"] == "DONE", "Required learning checkpoint unavailable")
        evidence.append({"checkpoint": index, "result": json.loads(row["result"])})
    packet = {"question": question["goal"], "evidence": evidence,
              "instruction": "Return scoped code inferences and unknowns. No tools, no runtime success claim."}
    return model_request(store, mission, spec, question, packet, stop, guard)


def _reserve_model_call(store, spec, request_id, worst, metadata, stop, guard):
    """Commit before invoking a provider so interrupted requests cannot be replayed."""
    mission = spec["id"]
    with store.transaction():
        row = store.db.execute("SELECT count(*),COALESCE(sum(reserved_micro),0) FROM mission_model_calls "
                               "WHERE mission=?", (mission,)).fetchone()
        require(row[0] < spec["budgets"]["max_model_calls"], "Model call budget exhausted")
        require(row[1] + worst <= spec["budgets"]["max_spend_micro"], "Spend budget exhausted")
        require(store.db.execute("SELECT 1 FROM mission_model_calls WHERE id=?", (request_id,)).fetchone()
                is None, "Model request already attempted; do not repeat an unknown billed request")
        require(time.monotonic() < stop, "Model request outside time budget")
        guard()
        store.db.execute("INSERT INTO mission_model_calls VALUES (?,?,?,?,?,?)",
                         (request_id, mission, worst, None, "RESERVED",
                          canonical(metadata)))


def _account_model_call(store, request_id, actual):
    with store.transaction():
        store.db.execute("UPDATE mission_model_calls SET state='ACCOUNTED',actual_micro=? WHERE id=?",
                         (actual, request_id))


def _parse_planner_json(raw: bytes) -> Any:
    text = raw.decode("utf-8").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[0].strip() in ("```", "```json", "```JSON") and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    return json.loads(text)


def model_request(store: Store, mission: str, spec: Dict[str, Any], question: Dict[str, Any],
                  packet: Dict[str, Any], stop: float, guard: Callable[[], None]) -> Dict[str, Any]:
    require(spec["permissions"]["allow_model"], "Mission does not authorize a model call")
    require(mission == spec["id"], "Model request outside mission")
    size = len(canonical(packet).encode())
    require(size <= spec["budgets"]["max_packet_bytes"],
            "Learning packet exceeds bound; reduce scope, never inherit conversation history")
    request_id = digest(canonical([mission, question]).encode())
    first = spec["questions"][0]
    if first.get("mode") == "background":
        from .host_dream import invoke_planner
        provider = _question_provider(store, spec["workspace"], first["kind"])
        require(provider and spec.get("started_at") and question["kind"] in provider.STEPS,
                "Background planner was not approved")
        cfg = provider.background_config(spec)

        def reserve():
            metadata = {"mode": "background", "host": cfg["host"], "model": cfg["model"], "bytes": size}
            _reserve_model_call(store, spec, request_id, 0, metadata, stop, guard)

        raw = invoke_planner(store, spec["workspace"], cfg, packet, stop, guard, reserve)
        # The invocation completed even if its answer cannot be applied. Never
        # store provider output or propagate JSON fragments in an error message.
        _account_model_call(store, request_id, 0)
        try:
            report = _parse_planner_json(raw)
        except (ValueError, TypeError, RecursionError):
            raise RuntimeErrorBase("Invalid background planner JSON") from None
        return provider.validate_plan(store, report, packet, agent=True)

    config_path = store.home / "model-gateway.json"
    require(config_path.is_file(), "No verified model cost gateway; unattended model work blocked")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    object_fields(config, {"endpoint", "model", "token_env", "input_micro_per_million",
                          "output_micro_per_million", "max_output_tokens", "currency",
                          "external_hard_cap_verified", "allowed_workspaces"})
    require(config["external_hard_cap_verified"] is True
            and spec["workspace"] in config["allowed_workspaces"], "Gateway/workspace not authorized")
    endpoint = urllib.parse.urlparse(config["endpoint"])
    require(endpoint.hostname and not endpoint.username and not endpoint.password and not endpoint.query,
            "Gateway endpoint cannot contain credentials or query parameters")
    require(endpoint.scheme == "https" or (endpoint.scheme == "http"
            and endpoint.hostname in ("127.0.0.1", "localhost")), "Gateway must use TLS or loopback")
    require(config["currency"] in ("USD", "CREDITS"), "Unknown spend unit")
    for name in ("input_micro_per_million", "output_micro_per_million", "max_output_tokens"):
        require(type(config[name]) is int and config[name] > 0, "Unknown gateway rates/limits")
    body = {"model": config["model"], "messages": [{"role": "user", "content": canonical(packet)}],
            "max_tokens": config["max_output_tokens"]}
    raw = canonical(body).encode()
    worst = math.ceil(((len(raw) + 256) * config["input_micro_per_million"]
                       + config["max_output_tokens"] * config["output_micro_per_million"]) / 1_000_000)
    token = os.environ.get(config["token_env"])
    require(token, "Gateway credential unavailable; request not sent")
    _reserve_model_call(store, spec, request_id, worst,
                        {"currency": config["currency"], "bytes": len(raw)}, stop, guard)
    headers = {
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "X-LLR-Request-ID": request_id, "X-LLR-Max-Cost-Micro": str(worst)}
    remaining = min(30, stop - time.monotonic(),
                    datetime.fromisoformat(spec["deadline"]).timestamp() - time.time())
    answer = send_gateway(config["endpoint"], headers, raw, remaining)
    require(isinstance(answer, dict) and answer.get("cost_enforced") is True,
            "Gateway did not attest the required hard cap")
    usage = answer.get("usage", {})
    require(isinstance(usage, dict) and type(usage.get("prompt_tokens")) is int and usage["prompt_tokens"] >= 0
            and type(usage.get("completion_tokens")) is int and usage["completion_tokens"] >= 0,
            "Gateway usage unknown; block unattended continuation")
    actual = (usage["prompt_tokens"] * config["input_micro_per_million"]
              + usage["completion_tokens"] * config["output_micro_per_million"] + 999_999) // 1_000_000
    require(0 <= actual <= worst, "Gateway exceeded reserved cap; stop and audit")
    _account_model_call(store, request_id, actual)
    content = answer["choices"][0]["message"]["content"]
    require(isinstance(content, str) and len(content.encode()) <= 12_000, "Invalid model answer")
    safe, _ = sanitize(content, privacy_key(store))
    return {"kind": "code_inference", "answer": safe, "usage": usage, "cost_micro": actual,
            "currency": config["currency"], "not_runtime_verified": True}


def _exhausted(spec):
    return (datetime.fromisoformat(spec["deadline"]).timestamp() <= time.time()
            or spec["active_seconds"] >= spec["budgets"]["max_seconds"])


def _agent_scope(store, current, workspace, host, capability):
    spec = current["contract"]
    first = spec["questions"][0]
    require(current["workspace"] == spec["workspace"] == workspace and spec["started_at"]
            and first.get("mode") == "agent"
            and first.get("host") == host and spec["permissions"]["read_source"]
            and spec["permissions"]["allow_model"] and len(current["items"]) <= spec["budgets"]["max_items"],
            "Mission is not approved for this workspace and host")
    load_policy(store, workspace)
    provider = _question_provider(store, workspace, first["kind"])
    require(provider and provider.NAME == capability and first["kind"] in provider.STEPS,
            "Mission is not approved for this learning capability")
    return provider


_STEP_ERRORS = (RuntimeErrorBase, OSError, ValueError, KeyError, TypeError, IndexError, urllib.error.URLError)


def tick(store: Store, mission: str, *, agent=None) -> Dict[str, Any]:
    # Read and claim together. A pause followed by a resume can replace the
    # worker while it is outside SQLite reading files or waiting for a model.
    with store.transaction():
        current = mission_status(store, mission)
        if agent is not None:
            _agent_scope(store, current, *agent)
            # An MCP poll must never interrupt an in-flight scan or validator.
            if current["state"] != "RUNNING" or any(i["state"] == "RUNNING" for i in current["items"]):
                return current
        require(current["state"] == "RUNNING", "Mission is not running")
        spec = current["contract"]
        item = next((i for i in current["items"] if i["state"] == "PENDING"), None)
        if _exhausted(spec):
            state = "BUDGET_EXHAUSTED"
        elif any(i["state"] == "RUNNING" for i in current["items"]):
            state = "WAITING_USER"
        elif item is None:
            state = "PARTIAL" if any(i["state"] != "DONE" for i in current["items"]) else "COMPLETED"
        else:
            state = "RUNNING"
        if state != "RUNNING":
            _transition(store, current, state)
            return mission_status(store, mission)
        claim = canonical({"claim": os.urandom(16).hex()})
        store.db.execute("UPDATE mission_items SET state='RUNNING',result=?,updated_at=? WHERE mission=? AND ordinal=?",
                         (claim, now(), mission, item["ordinal"]))

    def owns_item():
        return store.db.execute(
            "SELECT 1 FROM missions m JOIN mission_items i ON m.id=i.mission WHERE m.id=? AND i.ordinal=? "
            "AND m.state='RUNNING' AND i.state='RUNNING' AND i.result=?",
            (mission, item["ordinal"], claim)).fetchone() is not None

    def guard():
        require(owns_item(), "Learning checkpoint suspended or replaced")
        load_policy(store, spec["workspace"])

    question = item["body"]
    started = time.monotonic()
    stop = started + min(spec["budgets"]["max_seconds"] - spec["active_seconds"],
                         datetime.fromisoformat(spec["deadline"]).timestamp() - time.time())
    planned = False
    next_item = None
    result, item_state, state = {}, "DONE", "RUNNING"
    try:
        guard()
        root = Path(store.workspace(spec["workspace"])["root"])
        kind = question["kind"]
        provider = _question_provider(store, spec["workspace"], kind, internal=True)
        planned = provider is not None and kind in provider.STEPS
        if planned:
            result, next_item = provider.step(store, current, question, stop, model_request, guard)
            if isinstance(result, dict) and "packet" in result:
                item_state = state = "WAITING_AGENT"
        elif kind in ("inventory", "inspect_file") or (provider and kind in provider.INSPECTIONS):
            require(spec["permissions"]["read_source"], "Source inspection not permitted")
            used_files = sum(len(row["result"].get("files", []))
                             + int(row["result"].get("kind") in ("source_metadata", "source_symbol"))
                             for row in current["items"])
            used_bytes = sum(row["result"].get("bytes", 0)
                             + sum(f["bytes"] for f in row["result"].get("files", []))
                             for row in current["items"])
            remaining = spec["budgets"].get("max_bytes", 1024 * 1024 * spec["budgets"]["max_files"]) - used_bytes
            remaining_files = spec["budgets"]["max_files"] - used_files
            require(remaining_files > 0, "File budget exhausted")
            if provider is not None:
                result = provider.inspect(root, question, remaining, privacy_key(store))
                if result["partial"]:
                    item_state = "PARTIAL"
            elif question["kind"] == "inspect_file":
                path = workspace_file(root, question["path"])
                require(path.stat().st_size <= 1024 * 1024, "Source file exceeds inspection limit")
                require(path.stat().st_size <= remaining, "Source byte budget exhausted")
                result = {"path": question["path"], "sha256": file_digest(path),
                          "bytes": path.stat().st_size, "kind": "source_metadata",
                          "meaning": "File identity, not architecture understanding or runtime proof"}
            else:
                files, omitted = [], False
                for path in root.glob(question["glob"]):
                    if len(files) >= min(64, remaining_files) or time.monotonic() >= min(started + 5, stop):
                        omitted = True
                        break
                    if not path.is_file():
                        continue
                    relative = path.relative_to(root).as_posix()
                    path = workspace_file(root, relative)
                    require(path.stat().st_size <= 1024 * 1024, "Inventory includes oversized file")
                    if path.stat().st_size > remaining:
                        omitted = True
                        break
                    files.append({"path": relative, "sha256": file_digest(path),
                                  "bytes": path.stat().st_size})
                    remaining -= files[-1]["bytes"]
                result = {"kind": "source_inventory", "files": files,
                          "partial": omitted, "meaning": "Structural inventory, not runtime verification"}
                if omitted:
                    item_state = "PARTIAL"
        elif question["kind"] == "verify_solution":
            require(spec["permissions"]["run_validators"], "Mission does not authorize runtime operations")
            result = execute_solution(store, spec["workspace"], question["solution"],
                                      "mission-" + mission, "item-" + str(item["ordinal"]),
                                      question["parameters"], question["conditions"])
            require(result["status"] == "LOCAL_SOLVED", "Solution revalidation failed")
        elif kind == "model_explain":
            result = model_explain(store, mission, spec, question, stop, guard)
        else:
            raise RuntimeErrorBase("Unknown learning task")
        if kind != "verify_solution" and not planned:
            event = {"schema": "llr.milestone.v1", "workspace": spec["workspace"],
                     "session": "mission-" + mission, "task": "learning",
                     "milestone": "item-" + str(item["ordinal"]), "title": question["goal"],
                     "kind": "code_inference", "outcome": "PARTIAL" if item_state == "PARTIAL" else "INCONCLUSIVE",
                     "conditions": {"source_scope": "recorded file identities; no runtime attestation"},
                     "operations": [{"kind": question["kind"]}], "observation": result,
                     "checks": [], "anchors": [], "uncertainties": [
                         "Static inventory/model interpretation must not be promoted to runtime proof."]}
            guard()
            ingest(store, event)
    except _STEP_ERRORS as exc:
        result = {"reason": sanitize(str(exc), privacy_key(store))[0]}
        item_state, state = "BLOCKED", "WAITING_USER"
    with store.transaction():
        if not owns_item():
            return mission_status(store, mission)
        if isinstance(result, learning_capabilities.BackgroundSubmission):
            # Commit the interpretation and successor together. An earlier check
            # observation remains valid even if the model answer is now stale.
            submission = result
            store.db.execute("SAVEPOINT agent_submit")
            try:
                guard()
                result, next_item = provider.submit(store, current, question, submission.pending,
                                                    submission.plan, guard, stop=stop, limited=submission.limited)
                guard()
                require(time.monotonic() < stop, "Model submission outside time budget")
            except _STEP_ERRORS as exc:
                store.db.execute("ROLLBACK TO agent_submit")
                result = {"reason": sanitize(str(exc), privacy_key(store))[0]}
                next_item, item_state, state = None, "BLOCKED", "WAITING_USER"
            finally:
                store.db.execute("RELEASE agent_submit")
        spec["active_seconds"] += time.monotonic() - started
        _checkpoint(store, current, item, result, item_state, state, next_item, planned=planned)
    return mission_status(store, mission)


def _checkpoint(store, current, item, result, item_state, state, next_item, *, planned):
    mission = current["id"]
    store.db.execute("UPDATE mission_items SET state=?,result=?,updated_at=? WHERE mission=? AND ordinal=?",
                     (item_state, canonical(result), now(), mission, item["ordinal"]))
    if next_item:
        store.db.execute("INSERT INTO mission_items VALUES (?,?,?,?,?,?)",
                         (mission, len(current["items"]), "PENDING", canonical(next_item), "{}", now()))
    elif state == "RUNNING" and planned:
        complete = item_state == "DONE" and all(i["state"] == "DONE" for i in current["items"]
                                                if i["ordinal"] != item["ordinal"])
        state = "COMPLETED" if complete else "PARTIAL"
    store.db.execute("UPDATE missions SET state=?,body=?,updated_at=? WHERE id=?",
                     (state, canonical(current["contract"]), now(), mission))


def _save_pending(store, item):
    store.db.execute("UPDATE mission_items SET result=?,updated_at=? WHERE mission=? AND ordinal=?",
                     (canonical(item["result"]), now(), item["mission"], item["ordinal"]))


def _waiting_item(current):
    item = next((i for i in current["items"] if i["state"] == "WAITING_AGENT"), None)
    require(current["state"] == "WAITING_AGENT" and item, "No pending learning evidence")
    return item


def _lease_hash(workspace, host, item, lease):
    return digest(canonical([workspace, host, item["mission"], item["ordinal"],
                             item["result"]["revision"], lease]).encode())


def claim_repo(store, workspace, host, mission):
    return claim_agent(store, workspace, host, mission, capability="repository")


def submit_repo(store, workspace, host, mission, lease, report):
    return submit_agent(store, workspace, host, mission, lease, report, capability="repository")


def claim_agent(store, workspace, host, mission, *, capability):
    """Prepare at most one step and expose only its bounded packet to the approved agent."""
    tick(store, mission, agent=(workspace, host, capability))
    with store.transaction():
        current = mission_status(store, mission)
        provider = _agent_scope(store, current, workspace, host, capability)
        state = current["state"]
        if state == "RUNNING":
            return {"status": "BUSY", "mission": mission}
        if state != "WAITING_AGENT":
            return provider.response(current)
        spec = current["contract"]
        if _exhausted(spec):
            _transition(store, current, "BUDGET_EXHAUSTED")
            return provider.response(mission_status(store, mission))
        item = _waiting_item(current)
        pending = item["result"]
        if pending.get("expires_at", 0) > time.time():
            return {"status": "BUSY", "mission": mission}
        require(len(canonical(pending["packet"]).encode()) <= spec["budgets"]["max_packet_bytes"],
                "Agent packet exceeds budget")
        provider.validate_pending(store, workspace, pending)
        load_policy(store, workspace)
        lease = secrets.token_hex(24)
        expires_at = min(time.time() + 600, datetime.fromisoformat(spec["deadline"]).timestamp())
        require(expires_at > time.time(), "Mission deadline expired")
        pending.update(lease_hash=_lease_hash(workspace, host, item, lease), expires_at=expires_at)
        _save_pending(store, item)
        return provider.response(current, "CLAIMED", lease=lease, expires_at=expires_at, packet=pending["packet"])


def submit_agent(store, workspace, host, mission, lease, report, *, capability):
    """Commit the interpretation, single-use lease and successor as one unit."""
    with store.transaction():
        current = mission_status(store, mission)
        provider = _agent_scope(store, current, workspace, host, capability)
        item = _waiting_item(current)
        pending = item["result"]
        spec = current["contract"]
        if _exhausted(spec):
            _transition(store, current, "BUDGET_EXHAUSTED")
            return provider.response(mission_status(store, mission))
        require(isinstance(lease, str) and len(lease) == 48 and secrets.compare_digest(
            _lease_hash(workspace, host, item, lease), pending.get("lease_hash", "")), "Invalid agent lease")

        started = time.monotonic()
        prior_seconds = spec["active_seconds"]

        def guard():
            load_policy(store, workspace)
            spec["active_seconds"] = prior_seconds + (time.monotonic() - started)
            require(not _exhausted(spec) and time.time() < pending["expires_at"], "Agent lease expired")

        # Roll back the interpretation alone. The time spent and any observation
        # recorded before the host was asked to interpret it must survive timeout.
        store.db.execute("SAVEPOINT agent_submit")
        try:
            guard()
            plan = provider.validate_plan(store, report, pending["packet"], agent=True)
            result, next_item = provider.submit(store, current, item["body"], pending, plan, guard)
            guard()
        except RuntimeErrorBase:
            spec["active_seconds"] = prior_seconds + (time.monotonic() - started)
            if not _exhausted(spec):
                raise
            store.db.execute("ROLLBACK TO agent_submit")
            store.db.execute("RELEASE agent_submit")
            _transition(store, current, "BUDGET_EXHAUSTED")
            return provider.response(mission_status(store, mission))
        store.db.execute("RELEASE agent_submit")
        _checkpoint(store, current, item, result, "DONE", "RUNNING", next_item, planned=True)
        extra = {"narrative": result["narrative"]} if result.get("narrative") else {}
        return provider.response(mission_status(store, mission), next=result["next"],
                                 finding=result.get("finding"), **extra)


def expire_waiting(store):
    """Waiting for the host counts toward the deadline, not active execution time."""
    rows = store.db.execute("SELECT id FROM missions WHERE state='WAITING_AGENT' AND "
                            "(julianday(json_extract(body,'$.deadline')) <= julianday('now') OR "
                            "json_extract(body,'$.active_seconds') >= json_extract(body,'$.budgets.max_seconds'))")
    for row in rows.fetchall():
        with store.transaction():
            current = mission_status(store, row["id"])
            if current["state"] == "WAITING_AGENT" and _exhausted(current["contract"]):
                _transition(store, current, "BUDGET_EXHAUSTED")
