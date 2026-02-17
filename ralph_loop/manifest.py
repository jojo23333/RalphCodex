from __future__ import annotations

from pathlib import Path
from typing import Any

from .project import ProjectPaths
from .utils import atomic_write_json, now_iso, read_json


def _default_manifest() -> dict[str, Any]:
    return {
        "run_id": None,
        "status": "idle",
        "prompt": None,
        "plan_path": None,
        "approved_at": None,
        "run_branch": None,
        "base_branch": None,
        "started_at": None,
        "ended_at": None,
        "stop_reason": None,
        "review": None,
        "phase": "IDLE",
        "active_task_id": None,
        "active_subtask_id": None,
        "phase_started_at": None,
        "checkpoint_id": None,
        "paused_reason": None,
        "last_safe_phase": "IDLE",
        "rollback_log": [],
        "active_plan_id": None,
        "active_plan_name": None,
    }


def _ensure_manifest_fields(payload: dict[str, Any]) -> dict[str, Any]:
    defaults = _default_manifest()
    for key, value in defaults.items():
        payload.setdefault(key, value)
    return payload


def load_manifest(paths: ProjectPaths) -> dict[str, Any]:
    if not paths.run_manifest.exists():
        payload = _default_manifest()
        atomic_write_json(paths.run_manifest, payload)
        return payload
    loaded = read_json(paths.run_manifest)
    return _ensure_manifest_fields(loaded)


def save_manifest(paths: ProjectPaths, payload: dict[str, Any]) -> None:
    _ensure_manifest_fields(payload)
    payload["updated_at"] = now_iso()
    atomic_write_json(paths.run_manifest, payload)


def archive_manifest(paths: ProjectPaths, run_id: str) -> Path:
    payload = load_manifest(paths)
    out = paths.reports_dir / f"manifest_{run_id}.json"
    atomic_write_json(out, payload)
    return out
