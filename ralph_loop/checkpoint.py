from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .manifest import load_manifest, save_manifest
from .project import ProjectPaths
from .queue import get_task, replace_task
from .utils import now_iso, run_command

PHASE_IDLE = "IDLE"
PHASE_PROMPT_CAPTURED = "PROMPT_CAPTURED"
PHASE_PLANNING = "PLANNING"
PHASE_PLAN_REVIEW = "PLAN_REVIEW"
PHASE_READY_TO_EXECUTE = "READY_TO_EXECUTE"
PHASE_EXECUTING = "EXECUTING"
PHASE_PAUSED = "PAUSED"
PHASE_REVIEWING = "REVIEWING"
PHASE_COMPLETED = "COMPLETED"
PHASE_FAILED = "FAILED"


def _checkpoint_id(phase: str) -> str:
    return f"cp_{phase.lower()}_{now_iso().replace(':', '').replace('-', '').replace('.', '')}"


def _ensure_manifest_fields(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest.setdefault("phase", PHASE_IDLE)
    manifest.setdefault("active_task_id", None)
    manifest.setdefault("active_subtask_id", None)
    manifest.setdefault("phase_started_at", None)
    manifest.setdefault("checkpoint_id", None)
    manifest.setdefault("paused_reason", None)
    manifest.setdefault("last_safe_phase", PHASE_IDLE)
    manifest.setdefault("rollback_log", [])
    return manifest


def set_phase(
    paths: ProjectPaths,
    phase: str,
    *,
    active_task_id: str | None = None,
    active_subtask_id: str | None = None,
    paused_reason: str | None = None,
    checkpoint_id: str | None = None,
    keep_active: bool = False,
) -> dict[str, Any]:
    manifest = _ensure_manifest_fields(load_manifest(paths))
    manifest["phase"] = phase
    manifest["phase_started_at"] = now_iso()
    manifest["paused_reason"] = paused_reason

    if checkpoint_id is not None:
        manifest["checkpoint_id"] = checkpoint_id

    if keep_active:
        if active_task_id is not None:
            manifest["active_task_id"] = active_task_id
        if active_subtask_id is not None:
            manifest["active_subtask_id"] = active_subtask_id
    else:
        manifest["active_task_id"] = active_task_id
        manifest["active_subtask_id"] = active_subtask_id

    if phase in {PHASE_PROMPT_CAPTURED, PHASE_PLAN_REVIEW, PHASE_READY_TO_EXECUTE, PHASE_COMPLETED}:
        manifest["last_safe_phase"] = phase

    save_manifest(paths, manifest)
    return manifest


def create_checkpoint(paths: ProjectPaths, phase: str, payload: dict[str, Any]) -> str:
    checkpoint_id = _checkpoint_id(phase)
    checkpoint = {
        "checkpoint_id": checkpoint_id,
        "phase": phase,
        "created_at": now_iso(),
        "payload": payload,
    }
    path = paths.checkpoints_dir / f"{checkpoint_id}.json"
    path.write_text(json.dumps(checkpoint, indent=2, ensure_ascii=True), encoding="utf-8")

    manifest = _ensure_manifest_fields(load_manifest(paths))
    manifest["checkpoint_id"] = checkpoint_id
    save_manifest(paths, manifest)
    return checkpoint_id


def load_checkpoint(paths: ProjectPaths, checkpoint_id: str | None) -> dict[str, Any] | None:
    if not checkpoint_id:
        return None
    path = paths.checkpoints_dir / f"{checkpoint_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def append_rollback_log(paths: ProjectPaths, action: str, outcome: str, detail: str) -> None:
    manifest = _ensure_manifest_fields(load_manifest(paths))
    entries = manifest.setdefault("rollback_log", [])
    entries.append(
        {
            "ts": now_iso(),
            "phase": manifest.get("phase"),
            "action": action,
            "outcome": outcome,
            "detail": detail,
        }
    )
    save_manifest(paths, manifest)


def _rollback_planning(paths: ProjectPaths, checkpoint: dict[str, Any]) -> str:
    payload = checkpoint.get("payload", {})
    plan_rel = payload.get("plan_path")
    if not plan_rel:
        return "no planning checkpoint data"

    plan_path = paths.root / plan_rel
    if plan_path.exists():
        aborted_dir = paths.plans_dir / "aborted"
        aborted_dir.mkdir(parents=True, exist_ok=True)
        destination = aborted_dir / f"{plan_path.stem}.aborted.md"
        shutil.move(str(plan_path), str(destination))
        return f"moved draft plan to {destination.relative_to(paths.root)}"
    return "plan draft missing; nothing to rollback"


def _rollback_execution(paths: ProjectPaths, checkpoint: dict[str, Any]) -> str:
    payload = checkpoint.get("payload", {})
    task_id = payload.get("task_id")
    subtask_id = payload.get("subtask_id")
    branch = payload.get("branch")
    workdir = payload.get("workdir")

    details: list[str] = []

    if workdir:
        workdir_path = Path(workdir)
        if workdir_path.exists():
            remove = run_command(["git", "worktree", "remove", "--force", str(workdir_path)], cwd=paths.root)
            details.append(f"worktree_remove_rc={remove.returncode}")
        else:
            details.append("workdir_missing")

    if branch:
        drop = run_command(["git", "branch", "-D", branch], cwd=paths.root)
        details.append(f"branch_delete_rc={drop.returncode}")

    if task_id and subtask_id:
        task = get_task(paths, task_id)
        if task:
            for sub in task.get("subtasks", []):
                if sub.get("subtask_id") == subtask_id and sub.get("state") == "running":
                    sub["state"] = "pending"
                    sub["worker_id"] = None
                    sub["context_pack_id"] = None
            if task.get("state") == "running":
                task["state"] = "pending"
                task["claimed_by"] = None
                task["claimed_at"] = None
            replace_task(paths, task)
            details.append("task_state_restored")
        else:
            details.append("task_missing")

    return "; ".join(details) if details else "no execution checkpoint data"


def _rollback_review(paths: ProjectPaths, checkpoint: dict[str, Any]) -> str:
    payload = checkpoint.get("payload", {})
    review_artifact = payload.get("review_artifact")
    if not review_artifact:
        return "no review checkpoint data"

    artifact_path = paths.root / review_artifact
    if artifact_path.exists():
        artifact_path.unlink(missing_ok=True)
        return f"deleted review artifact {review_artifact}"
    return "review artifact missing; nothing to rollback"


def rollback_current_phase(paths: ProjectPaths, reason: str = "interrupt") -> dict[str, Any]:
    manifest = _ensure_manifest_fields(load_manifest(paths))
    phase = manifest.get("phase", PHASE_IDLE)
    checkpoint = load_checkpoint(paths, manifest.get("checkpoint_id"))
    rollback_phase = phase
    if phase == PHASE_PAUSED and checkpoint:
        rollback_phase = checkpoint.get("phase", phase)

    result = {
        "phase": rollback_phase,
        "checkpoint_id": manifest.get("checkpoint_id"),
        "status": "no-op",
        "detail": "",
    }

    try:
        if rollback_phase == PHASE_PLANNING and checkpoint:
            detail = _rollback_planning(paths, checkpoint)
            result.update({"status": "rolled_back", "detail": detail})
        elif rollback_phase == PHASE_EXECUTING and checkpoint:
            detail = _rollback_execution(paths, checkpoint)
            result.update({"status": "rolled_back", "detail": detail})
        elif rollback_phase == PHASE_REVIEWING and checkpoint:
            detail = _rollback_review(paths, checkpoint)
            result.update({"status": "rolled_back", "detail": detail})
        else:
            result.update({"status": "no-op", "detail": "no phase-local rollback action"})

        manifest = _ensure_manifest_fields(load_manifest(paths))
        manifest["phase"] = PHASE_PAUSED
        manifest["paused_reason"] = reason
        manifest["active_task_id"] = None
        manifest["active_subtask_id"] = None
        save_manifest(paths, manifest)

        append_rollback_log(paths, action="rollback_current_phase", outcome=result["status"], detail=result["detail"])
        return result
    except Exception as exc:  # pragma: no cover
        append_rollback_log(paths, action="rollback_current_phase", outcome="failed", detail=str(exc))
        raise
