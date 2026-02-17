from __future__ import annotations

import copy
import fcntl
from contextlib import contextmanager
from typing import Any, Callable

from .project import ProjectPaths
from .utils import atomic_write_json, now_iso, read_json

TASK_STATES = {"pending", "running", "done", "failed", "dead"}


@contextmanager
def _queue_lock(paths: ProjectPaths) -> Any:
    paths.tasks_lock_file.parent.mkdir(parents=True, exist_ok=True)
    paths.tasks_lock_file.touch(exist_ok=True)
    with paths.tasks_lock_file.open("r+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _load_queue_unlocked(paths: ProjectPaths) -> dict[str, Any]:
    queue = read_json(paths.tasks_file)
    queue.setdefault("meta", {})
    queue.setdefault("tasks", [])
    return queue


def _save_queue_unlocked(paths: ProjectPaths, queue: dict[str, Any]) -> None:
    queue["meta"]["updated_at"] = now_iso()
    atomic_write_json(paths.tasks_file, queue)


def load_queue(paths: ProjectPaths) -> dict[str, Any]:
    return read_json(paths.tasks_file)


def list_tasks(paths: ProjectPaths) -> list[dict[str, Any]]:
    return load_queue(paths).get("tasks", [])


def seed_tasks(paths: ProjectPaths, tasks: list[dict[str, Any]]) -> None:
    normalized = [_normalize_task(task) for task in tasks]

    with _queue_lock(paths):
        queue = {
            "meta": {"version": 1, "updated_at": now_iso()},
            "tasks": normalized,
        }
        _save_queue_unlocked(paths, queue)


def _normalize_task(task: dict[str, Any]) -> dict[str, Any]:
    payload = copy.deepcopy(task)
    payload.setdefault("state", "pending")
    payload.setdefault("max_retries", 1)
    payload.setdefault("retries", 0)
    payload.setdefault("timeout_sec", 1200)
    payload.setdefault("requires_plan", False)
    payload.setdefault("auto_approve_plan", True)
    payload.setdefault("priority", 0)
    payload.setdefault("depends_on", [])
    payload.setdefault("verify", {"required_files": [], "test_commands": [], "assertions": []})
    payload.setdefault("plan_artifact_path", None)
    payload.setdefault("last_error", None)
    payload.setdefault("claimed_by", None)
    payload.setdefault("claimed_at", None)
    payload.setdefault("debug_attempts", 0)
    payload.setdefault("updated_at", now_iso())
    return payload


def enqueue_tasks(paths: ProjectPaths, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [_normalize_task(task) for task in tasks]
    with _queue_lock(paths):
        queue = _load_queue_unlocked(paths)
        existing = {task.get("task_id"): task for task in queue.get("tasks", [])}
        for task in normalized:
            task_id = task.get("task_id")
            if task_id in existing:
                existing[task_id].clear()
                existing[task_id].update(copy.deepcopy(task))
            else:
                queue["tasks"].append(copy.deepcopy(task))
        _save_queue_unlocked(paths, queue)
    return normalized


def upsert_task(paths: ProjectPaths, task: dict[str, Any]) -> dict[str, Any]:
    return enqueue_tasks(paths, [task])[0]


def _is_runnable(task: dict[str, Any], state_map: dict[str, str]) -> bool:
    if task.get("state") != "pending":
        return False
    return all(state_map.get(dep) == "done" for dep in task.get("depends_on", []))


def claim_next_task(paths: ProjectPaths, worker_id: str) -> dict[str, Any] | None:
    with _queue_lock(paths):
        queue = _load_queue_unlocked(paths)
        tasks = queue.get("tasks", [])
        state_map = {task["task_id"]: task.get("state") for task in tasks}
        candidates = [task for task in tasks if _is_runnable(task, state_map)]
        if not candidates:
            return None

        candidates.sort(
            key=lambda task: (
                -int(task.get("priority", 0)),
                str(task.get("updated_at", "")),
                str(task.get("task_id", "")),
            )
        )
        selected = candidates[0]
        selected["state"] = "running"
        selected["claimed_by"] = worker_id
        selected["claimed_at"] = now_iso()
        selected["updated_at"] = now_iso()

        _save_queue_unlocked(paths, queue)
        return copy.deepcopy(selected)


def update_task(paths: ProjectPaths, task_id: str, updater: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with _queue_lock(paths):
        queue = _load_queue_unlocked(paths)
        for task in queue.get("tasks", []):
            if task.get("task_id") == task_id:
                updater(task)
                task["updated_at"] = now_iso()
                _save_queue_unlocked(paths, queue)
                return copy.deepcopy(task)
    raise KeyError(f"Task not found: {task_id}")


def replace_task(paths: ProjectPaths, payload: dict[str, Any]) -> dict[str, Any]:
    task_id = payload["task_id"]

    def _replace(task: dict[str, Any]) -> None:
        task.clear()
        task.update(copy.deepcopy(payload))

    return update_task(paths, task_id, _replace)


def get_task(paths: ProjectPaths, task_id: str) -> dict[str, Any] | None:
    for task in list_tasks(paths):
        if task.get("task_id") == task_id:
            return copy.deepcopy(task)
    return None


def set_task_state(
    paths: ProjectPaths,
    task_id: str,
    to_state: str,
    *,
    last_error: str | None = None,
    clear_claim: bool = False,
) -> dict[str, Any]:
    if to_state not in TASK_STATES:
        raise ValueError(f"Invalid state: {to_state}")

    def _update(task: dict[str, Any]) -> None:
        task["state"] = to_state
        task["last_error"] = last_error
        if clear_claim:
            task["claimed_by"] = None
            task["claimed_at"] = None

    return update_task(paths, task_id, _update)


def schedule_task_retry(paths: ProjectPaths, task_id: str, reason: str) -> dict[str, Any]:
    with _queue_lock(paths):
        queue = _load_queue_unlocked(paths)
        for task in queue.get("tasks", []):
            if task.get("task_id") != task_id:
                continue
            task["retries"] = int(task.get("retries", 0)) + 1
            task["last_error"] = reason
            if task["retries"] > int(task.get("max_retries", 0)):
                task["state"] = "dead"
            else:
                task["state"] = "pending"
            task["claimed_by"] = None
            task["claimed_at"] = None
            task["updated_at"] = now_iso()
            _save_queue_unlocked(paths, queue)
            return copy.deepcopy(task)

    raise KeyError(f"Task not found: {task_id}")


def retry_task(paths: ProjectPaths, task_id: str, max_debug_attempts: int) -> dict[str, Any]:
    def _retry(task: dict[str, Any]) -> None:
        task["debug_attempts"] = int(task.get("debug_attempts", 0)) + 1
        if task["debug_attempts"] > max_debug_attempts:
            raise RuntimeError(
                f"Task {task_id} exceeded debug attempt cap ({max_debug_attempts})"
            )
        task["state"] = "pending"
        task["retries"] = 0
        task["last_error"] = None
        task["claimed_by"] = None
        task["claimed_at"] = None
        for sub in task.get("subtasks", []):
            sub["state"] = "pending"
            sub["retries"] = 0
            sub["worker_id"] = None

    return update_task(paths, task_id, _retry)


def has_runnable_or_running_tasks(paths: ProjectPaths) -> bool:
    tasks = list_tasks(paths)
    state_map = {task["task_id"]: task.get("state") for task in tasks}
    for task in tasks:
        if task.get("state") == "running":
            return True
        if _is_runnable(task, state_map):
            return True
    return False
