from __future__ import annotations

import json
from typing import Any

from .checkpoint import (
    PHASE_COMPLETED,
    PHASE_FAILED,
    PHASE_PAUSED,
    PHASE_REVIEWING,
    rollback_current_phase,
    set_phase,
)
from .manifest import archive_manifest, load_manifest, save_manifest
from .orchestrator import build_options, run_loop
from .plan_store import apply_plan_to_manifest, ensure_plan_worktree, get_active_plan, update_plan
from .queue import get_task, list_tasks
from .report import build_report, write_report
from .review import run_review
from .utils import now_iso


def _ensure_manifest_seed(paths, active_plan: dict[str, Any] | None) -> dict[str, Any]:
    manifest = load_manifest(paths)
    if active_plan:
        ensure_plan_worktree(paths, active_plan)
        apply_plan_to_manifest(paths, active_plan)
        manifest = load_manifest(paths)

    if not manifest.get("run_id"):
        manifest["run_id"] = now_iso().replace(":", "").replace("-", "").replace(".", "")
        manifest["status"] = "planned"
        if not manifest.get("prompt"):
            manifest["prompt"] = "seeded task run"
        save_manifest(paths, manifest)
    return manifest


def _target_task_done(paths, active_plan: dict[str, Any] | None) -> bool:
    if not active_plan or not active_plan.get("task_id"):
        tasks = list_tasks(paths)
        return bool(tasks) and all(task.get("state") == "done" for task in tasks)
    task = get_task(paths, str(active_plan["task_id"]))
    return bool(task and task.get("state") == "done")


def execute_run(
    paths,
    config: dict[str, Any],
    overrides: dict[str, Any],
    *,
    review_base: str | None = None,
) -> dict[str, Any]:
    active_plan = get_active_plan(paths)
    manifest = _ensure_manifest_seed(paths, active_plan)

    tasks = list_tasks(paths)
    if not tasks:
        raise RuntimeError("No tasks queued. Create/approve a plan first.")

    if active_plan and active_plan.get("task_id"):
        target = get_task(paths, str(active_plan["task_id"]))
        if not target:
            raise RuntimeError(
                f"Active plan `{active_plan['plan_id']}` has no queued task. Run `/execute` to auto-approve first."
            )

    if manifest.get("status") == "plan_review" and not manifest.get("approved_at"):
        raise RuntimeError("Plan is not approved. Approve the active plan before execution.")

    if active_plan:
        update_plan(paths, str(active_plan["plan_id"]), status="executing", last_error=None)

    options = build_options(config, overrides)

    try:
        stop_reason = run_loop(paths, options)
    except KeyboardInterrupt:
        rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
        manifest = load_manifest(paths)
        manifest["status"] = "paused"
        manifest["stop_reason"] = "keyboard_interrupt"
        manifest["ended_at"] = now_iso()
        save_manifest(paths, manifest)
        set_phase(paths, PHASE_PAUSED, paused_reason="keyboard_interrupt")
        if active_plan:
            update_plan(paths, str(active_plan["plan_id"]), status="paused", last_error="keyboard_interrupt")
        return {
            "exit_code": 130,
            "status": "paused",
            "stop_reason": "keyboard_interrupt",
            "rollback": rollback,
            "review_status": None,
            "report_json": None,
            "report_md": None,
        }

    manifest = load_manifest(paths)
    review_payload = None
    if stop_reason != "paused" and bool(config.get("review_enabled", True)):
        set_phase(paths, PHASE_REVIEWING)
        review_payload = run_review(
            paths,
            agent_cmd=options.agent_cmd,
            base_branch=review_base,
            timeout_sec=int(config.get("review_timeout_sec", 300)),
        )
        manifest = load_manifest(paths)

    target_done = _target_task_done(paths, active_plan)
    review_ok = True
    if bool(config.get("review_required", True)):
        review_ok = bool(review_payload and review_payload.get("status") == "done")

    if stop_reason == "paused":
        final_status = "paused"
        set_phase(paths, PHASE_PAUSED, paused_reason="pause_requested")
    elif target_done and review_ok:
        final_status = "completed"
        set_phase(paths, PHASE_COMPLETED)
    else:
        final_status = "failed"
        set_phase(paths, PHASE_FAILED)

    # Reload after set_phase so phase/active pointers from checkpoint logic are preserved.
    manifest = load_manifest(paths)
    manifest["ended_at"] = now_iso()
    manifest["stop_reason"] = stop_reason
    manifest["status"] = final_status
    save_manifest(paths, manifest)

    if active_plan:
        if final_status == "completed":
            update_plan(paths, str(active_plan["plan_id"]), status="completed", last_error=None)
        elif final_status == "paused":
            update_plan(paths, str(active_plan["plan_id"]), status="paused")
        else:
            update_plan(paths, str(active_plan["plan_id"]), status="failed", last_error=stop_reason)

    report = build_report(paths)
    report_json, report_md = write_report(paths, report)
    archive_manifest(paths, manifest.get("run_id") or "unknown")

    exit_code = 0 if final_status in {"completed", "paused"} else 1
    return {
        "exit_code": exit_code,
        "status": final_status,
        "stop_reason": stop_reason,
        "rollback": None,
        "review_status": review_payload.get("status") if review_payload else None,
        "report_json": str(report_json.relative_to(paths.root)),
        "report_md": str(report_md.relative_to(paths.root)),
    }


def format_execution_summary(summary: dict[str, Any]) -> str:
    lines = [
        f"stop_reason={summary.get('stop_reason')}",
        f"status={summary.get('status')}",
    ]
    if summary.get("report_json"):
        lines.append(f"report_json={summary['report_json']}")
    if summary.get("report_md"):
        lines.append(f"report_md={summary['report_md']}")
    if summary.get("review_status"):
        lines.append(f"review_status={summary['review_status']}")
    if summary.get("rollback") is not None:
        lines.append("rollback=" + json.dumps(summary["rollback"], ensure_ascii=True))
    return "\n".join(lines)
