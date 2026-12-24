"""Stage a private lesson for one confirmed task run without inferring an outcome."""

from . import episodes, growth, host_dream
from .chat_match import eligible_workspaces
from .core import identifier, require
from .learning import HISTORY, note_session


def stage_lesson(store, workspace, run_id, summary=None):
    """Keep end-of-turn retries and delayed summaries tied to the supplied run."""
    identifier(run_id, "Task run")
    require(workspace in eligible_workspaces(store), "Task workspace is unavailable or unauthorized")
    run = store.db.execute("SELECT task,session,state FROM task_runs WHERE id=? AND workspace=?",
                           (run_id, workspace)).fetchone()
    require(run is not None, "Task run not found in this workspace")
    task = run["task"]
    if summary is not None:
        require(isinstance(summary, dict) and summary.get("task", task) == task,
                "Summary must belong to this task")
        summary = dict(summary, task=task)
        if "claim_id" in summary:
            identifier(summary["claim_id"], "Claim")
            require(store.db.execute("SELECT 1 FROM milestones WHERE task_run=? AND claim_id=? AND state='PUBLISHED'",
                                     (run_id, summary["claim_id"])).fetchone(), "Claim belongs to another task run")
    if run["state"] == HISTORY or run["session"] == note_session(workspace):
        return {"status": "INSUFFICIENT", "model_calls": 0}

    episode_id = episodes._identity(workspace, task)
    old = episodes._get(store, workspace, episode_id)
    if old:
        # Only a pristine, generated check question may yield to a later explicit account.
        # capture_episode rechecks the revision atomically if the reader edits concurrently.
        if (summary is None or old["status"] != "PENDING" or old["version"] != 1
                or episodes._summary(old) != episodes.check_summary(store, run_id, task)):
            return {"status": "NOOP", "id": episode_id, "version": old["version"], "model_calls": 0}
    if summary is None:
        summary = episodes.check_summary(store, run_id, task)
        if summary is None:
            return {"status": "INSUFFICIENT", "model_calls": 0}

    result = episodes.capture_episode(store, workspace, summary, expected_version=old["version"] if old else 0)
    receipt = {key: result[key] for key in ("status", "id", "version")}
    receipt["model_calls"] = 0
    if receipt["status"] == "CAPTURED":
        receipt["dream"] = (growth.queue_turn(store, workspace) if host_dream.status(store, workspace)["host"]
                            else "DISABLED")
    return receipt
