from __future__ import annotations

import copy
import fcntl
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .manifest import load_manifest, save_manifest
from .project import ProjectPaths
from .schema_utils import validate_payload
from .utils import atomic_write_json, now_iso, read_json, run_command


PLAN_STATUSES = {
    "draft",
    "planning",
    "plan_review",
    "ready",
    "executing",
    "paused",
    "completed",
    "failed",
    "archived",
}


def _default_index() -> dict[str, Any]:
    return {
        "meta": {"version": 1, "updated_at": now_iso()},
        "active_plan_id": None,
        "plans": [],
    }


def _plan_id() -> str:
    return f"pln_{now_iso().replace(':', '').replace('-', '').replace('.', '')}"


def _slugify(text: str) -> str:
    lowered = text.lower().strip()
    lowered = re.sub(r"[^a-z0-9\s-]+", "", lowered)
    lowered = re.sub(r"\s+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered).strip("-")
    return lowered or "plan"


def _description(text: str) -> str:
    first = text.strip().splitlines()[0] if text.strip() else "New plan"
    first = first.split(".")[0].strip()
    if len(first) > 120:
        return first[:117] + "..."
    return first or "New plan"


def _ensure_item_defaults(item: dict[str, Any]) -> dict[str, Any]:
    item.setdefault("plan_id", "")
    item.setdefault("name", "")
    item.setdefault("description", "")
    item.setdefault("objective", "")
    item.setdefault("status", "draft")
    item.setdefault("plan_workspace", "")
    item.setdefault("plan_file", "")
    item.setdefault("run_id", None)
    item.setdefault("run_branch", "")
    item.setdefault("plan_worktree", "")
    item.setdefault("task_id", None)
    item.setdefault("created_at", now_iso())
    item.setdefault("updated_at", now_iso())
    item.setdefault("approved_at", None)
    item.setdefault("last_opened_at", None)
    item.setdefault("last_error", None)
    item.setdefault("tags", [])
    if not item.get("plan_workspace"):
        plan_file = str(item.get("plan_file") or "")
        if plan_file:
            item["plan_workspace"] = str(Path(plan_file).parent.as_posix())
    return item


def _normalize_index(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = _default_index()
    normalized["meta"].update(payload.get("meta", {}))
    normalized["active_plan_id"] = payload.get("active_plan_id")
    plans = payload.get("plans", [])
    normalized["plans"] = [_ensure_item_defaults(dict(plan)) for plan in plans]
    return normalized


@contextmanager
def _plans_lock(paths: ProjectPaths) -> Any:
    paths.plans_lock_file.parent.mkdir(parents=True, exist_ok=True)
    paths.plans_lock_file.touch(exist_ok=True)
    with paths.plans_lock_file.open("r+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _validate_item(paths: ProjectPaths, item: dict[str, Any]) -> None:
    local_schema = paths.schemas_dir / "plan_item.schema.json"
    bundled_schema = Path(__file__).resolve().parent / "schemas" / "plan_item.schema.json"
    if local_schema.exists():
        try:
            validate_payload(item, local_schema)
            return
        except Exception:
            # Existing projects may carry older schema copies.
            pass
    validate_payload(item, bundled_schema)


def _validate_index(paths: ProjectPaths, index: dict[str, Any]) -> None:
    schema_path = paths.schemas_dir / "plans_index.schema.json"
    if not schema_path.exists():
        schema_path = Path(__file__).resolve().parent / "schemas" / "plans_index.schema.json"
    validate_payload(index, schema_path)


def _sync_manifest_active(paths: ProjectPaths, item: dict[str, Any] | None) -> None:
    manifest = load_manifest(paths)
    manifest["active_plan_id"] = item.get("plan_id") if item else None
    manifest["active_plan_name"] = item.get("name") if item else None
    save_manifest(paths, manifest)


def load_plan_index(paths: ProjectPaths) -> dict[str, Any]:
    if not paths.plans_index_file.exists():
        payload = _default_index()
        atomic_write_json(paths.plans_index_file, payload)
        return payload
    loaded = read_json(paths.plans_index_file)
    return _normalize_index(loaded)


def save_plan_index(paths: ProjectPaths, payload: dict[str, Any]) -> None:
    normalized = _normalize_index(payload)
    normalized["meta"]["updated_at"] = now_iso()
    _validate_index(paths, normalized)
    atomic_write_json(paths.plans_index_file, normalized)


def list_plans(paths: ProjectPaths) -> list[dict[str, Any]]:
    index = load_plan_index(paths)
    return sorted(index.get("plans", []), key=lambda p: str(p.get("created_at", "")), reverse=True)


def resolve_plan(paths: ProjectPaths, plan_ref: str) -> dict[str, Any]:
    index = load_plan_index(paths)
    ref = plan_ref.strip()
    if not ref:
        raise RuntimeError("Plan reference is empty")
    plans = index.get("plans", [])

    by_id = [p for p in plans if p.get("plan_id") == ref]
    if by_id:
        return copy.deepcopy(by_id[0])

    lowered = ref.lower()
    by_name_exact = [p for p in plans if str(p.get("name", "")).lower() == lowered]
    if by_name_exact:
        return copy.deepcopy(by_name_exact[0])

    by_id_prefix = [p for p in plans if str(p.get("plan_id", "")).startswith(ref)]
    if len(by_id_prefix) == 1:
        return copy.deepcopy(by_id_prefix[0])
    if len(by_id_prefix) > 1:
        ids = ", ".join(p["plan_id"] for p in by_id_prefix)
        raise RuntimeError(f"Ambiguous plan id prefix `{ref}`: {ids}")

    raise RuntimeError(f"Plan not found: {plan_ref}")


def get_active_plan(paths: ProjectPaths) -> dict[str, Any] | None:
    index = load_plan_index(paths)
    active = index.get("active_plan_id")
    if not active:
        return None
    for plan in index.get("plans", []):
        if plan.get("plan_id") == active:
            return copy.deepcopy(plan)
    return None


def set_active_plan(paths: ProjectPaths, plan_id: str) -> dict[str, Any]:
    with _plans_lock(paths):
        index = load_plan_index(paths)
        target = None
        for plan in index.get("plans", []):
            if plan.get("plan_id") == plan_id:
                target = plan
                break
        if not target:
            raise RuntimeError(f"Plan not found: {plan_id}")
        index["active_plan_id"] = plan_id
        target["last_opened_at"] = now_iso()
        target["updated_at"] = now_iso()
        save_plan_index(paths, index)
        result = copy.deepcopy(target)

    _sync_manifest_active(paths, result)
    return result


def create_plan(paths: ProjectPaths, objective: str = "") -> dict[str, Any]:
    objective = objective.strip()

    with _plans_lock(paths):
        index = load_plan_index(paths)
        existing_ids = {p.get("plan_id") for p in index.get("plans", [])}
        existing_names = {p.get("name") for p in index.get("plans", [])}

        plan_id = _plan_id()
        while plan_id in existing_ids:
            plan_id = _plan_id()

        seed = _description(objective) if objective else f"plan-{plan_id[-8:].lower()}"
        name_base = _slugify(seed)
        name = name_base
        suffix = 2
        while name in existing_names:
            name = f"{name_base}-{suffix}"
            suffix += 1

        rel_workspace = str((paths.plans_dir / plan_id).relative_to(paths.root))
        rel_plan_file = str((Path(rel_workspace) / "plan.md").as_posix())
        rel_worktree = str((paths.plan_worktrees_dir / plan_id).relative_to(paths.root))
        now = now_iso()
        item = {
            "plan_id": plan_id,
            "name": name,
            "description": _description(objective) if objective else "Native Codex planning session",
            "objective": objective,
            "status": "draft",
            "plan_workspace": rel_workspace,
            "plan_file": rel_plan_file,
            "run_id": f"run_{plan_id}",
            "run_branch": f"ralph/plan/{plan_id}",
            "plan_worktree": rel_worktree,
            "task_id": None,
            "created_at": now,
            "updated_at": now,
            "approved_at": None,
            "last_opened_at": now,
            "last_error": None,
            "tags": [],
        }
        _validate_item(paths, item)
        index["plans"].append(item)
        index["active_plan_id"] = plan_id
        save_plan_index(paths, index)
        result = copy.deepcopy(item)

    _sync_manifest_active(paths, result)
    return result


def update_plan(paths: ProjectPaths, plan_id: str, **updates: Any) -> dict[str, Any]:
    with _plans_lock(paths):
        index = load_plan_index(paths)
        target = None
        for plan in index.get("plans", []):
            if plan.get("plan_id") == plan_id:
                target = plan
                break
        if not target:
            raise RuntimeError(f"Plan not found: {plan_id}")

        for key, value in updates.items():
            if key in {"plan_id", "created_at"}:
                continue
            target[key] = value
        target["updated_at"] = now_iso()

        if target.get("status") not in PLAN_STATUSES:
            raise RuntimeError(f"Invalid plan status: {target.get('status')}")
        _validate_item(paths, target)
        save_plan_index(paths, index)
        result = copy.deepcopy(target)

    if load_plan_index(paths).get("active_plan_id") == plan_id:
        _sync_manifest_active(paths, result)
    return result


def apply_plan_to_manifest(paths: ProjectPaths, plan: dict[str, Any]) -> dict[str, Any]:
    manifest = load_manifest(paths)
    manifest["active_plan_id"] = plan.get("plan_id")
    manifest["active_plan_name"] = plan.get("name")
    manifest["run_id"] = plan.get("run_id")
    manifest["prompt"] = plan.get("objective")
    manifest["plan_path"] = plan.get("plan_file")
    manifest["run_branch"] = plan.get("run_branch")
    manifest["approved_at"] = plan.get("approved_at")
    save_manifest(paths, manifest)
    return manifest


def ensure_plan_worktree(paths: ProjectPaths, plan: dict[str, Any]) -> str:
    rel = str(plan.get("plan_worktree") or "")
    if not rel:
        raise RuntimeError("Plan missing plan_worktree path")
    worktree = paths.root / rel
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if (worktree / ".git").exists():
        # Free any branch lock in this helper worktree so execution can checkout run_branch in root.
        run_command(["git", "checkout", "--detach"], cwd=worktree)
        return rel

    add = run_command(
        ["git", "worktree", "add", "--detach", str(worktree), "HEAD"],
        cwd=paths.root,
    )
    if add.returncode != 0:
        raise RuntimeError(f"Failed to create plan worktree `{rel}`: {add.stderr}")
    return rel
