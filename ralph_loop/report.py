from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .manifest import load_manifest
from .project import ProjectPaths
from .queue import list_tasks
from .utils import now_iso


def build_report(paths: ProjectPaths) -> dict[str, Any]:
    manifest = load_manifest(paths)
    tasks = list_tasks(paths)
    counts = Counter(task.get("state", "unknown") for task in tasks)

    result = {
        "run_id": manifest.get("run_id"),
        "active_plan_id": manifest.get("active_plan_id"),
        "active_plan_name": manifest.get("active_plan_name"),
        "generated_at": now_iso(),
        "status": manifest.get("status"),
        "stop_reason": manifest.get("stop_reason"),
        "prompt": manifest.get("prompt"),
        "plan_path": manifest.get("plan_path"),
        "run_branch": manifest.get("run_branch"),
        "review": manifest.get("review"),
        "summary": {
            "pending": counts.get("pending", 0),
            "running": counts.get("running", 0),
            "done": counts.get("done", 0),
            "failed": counts.get("failed", 0),
            "dead": counts.get("dead", 0),
            "total": len(tasks),
        },
        "task_results": [
            {
                "task_id": task.get("task_id"),
                "state": task.get("state"),
                "retries": task.get("retries"),
                "max_retries": task.get("max_retries"),
                "last_error": task.get("last_error"),
            }
            for task in tasks
        ],
    }
    return result


def write_report(paths: ProjectPaths, payload: dict[str, Any]) -> tuple[Path, Path]:
    run_id = payload.get("run_id") or "unknown"
    json_path = paths.reports_dir / f"run_{run_id}.json"
    md_path = paths.reports_dir / f"run_{run_id}.md"

    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    lines = [
        f"# Run Report: {run_id}",
        "",
        f"- Status: `{payload.get('status')}`",
        f"- Stop reason: `{payload.get('stop_reason')}`",
        f"- Active plan id: `{payload.get('active_plan_id')}`",
        f"- Active plan name: `{payload.get('active_plan_name')}`",
        f"- Prompt: {payload.get('prompt')}",
        f"- Plan: `{payload.get('plan_path')}`",
        f"- Run branch: `{payload.get('run_branch')}`",
        "",
        "## Summary",
    ]
    summary = payload.get("summary", {})
    for key in ["total", "done", "dead", "failed", "pending", "running"]:
        lines.append(f"- {key}: {summary.get(key, 0)}")

    lines.extend(["", "## Tasks"])
    for task in payload.get("task_results", []):
        lines.append(
            f"- `{task['task_id']}` state=`{task['state']}` retries={task['retries']}/{task['max_retries']} error={task['last_error']}"
        )

    review = payload.get("review")
    if review:
        lines.extend(["", "## Review"])
        lines.append(f"- status: `{review.get('status')}`")
        lines.append(f"- source: `{review.get('diff_source')}`")
        lines.append(f"- artifact: `{review.get('artifact')}`")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path
