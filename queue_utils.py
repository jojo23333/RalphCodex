from __future__ import annotations

import copy
import fcntl
from contextlib import contextmanager
from typing import Any, Callable

from config import TASKS_FILE, TASKS_LOCK
from utils import atomic_write_json, now_iso, read_json


TASK_STATES = {"pending", "running", "done", "failed", "dead"}
TERMINAL_STATES = {"done", "dead"}


def ensure_queue_file() -> None:
    if TASKS_FILE.exists():
        return
    atomic_write_json(
        TASKS_FILE,
        {
            "meta": {"version": 1, "updated_at": now_iso()},
            "tasks": [],
        },
    )


@contextmanager
def _queue_lock() -> Any:
    TASKS_LOCK.touch(exist_ok=True)
    with TASKS_LOCK.open("r+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _load_queue_unlocked() -> dict[str, Any]:
    ensure_queue_file()
    queue = read_json(TASKS_FILE)
    queue.setdefault("meta", {})
    queue.setdefault("tasks", [])
    return queue


def _save_queue_unlocked(queue: dict[str, Any]) -> None:
    queue["meta"]["updated_at"] = now_iso()
    atomic_write_json(TASKS_FILE, queue)


def load_queue() -> dict[str, Any]:
    ensure_queue_file()
    return read_json(TASKS_FILE)


def list_tasks() -> list[dict[str, Any]]:
    return load_queue().get("tasks", [])


def _is_task_runnable(task: dict[str, Any], state_map: dict[str, str]) -> bool:
    if task.get("state") != "pending":
        return False
    deps = task.get("depends_on", [])
    return all(state_map.get(dep) == "done" for dep in deps)


def claim_next_task(worker_id: str) -> dict[str, Any] | None:
    with _queue_lock():
        queue = _load_queue_unlocked()
        tasks = queue.get("tasks", [])
        state_map = {task["task_id"]: task.get("state") for task in tasks}

        candidates = [task for task in tasks if _is_task_runnable(task, state_map)]
        if not candidates:
            return None

        # Deterministic ordering: highest priority first, then oldest update, then task_id.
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

        _save_queue_unlocked(queue)
        return copy.deepcopy(selected)


def _update_task_unlocked(task_id: str, updater: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    queue = _load_queue_unlocked()
    for task in queue.get("tasks", []):
        if task.get("task_id") == task_id:
            updater(task)
            task["updated_at"] = now_iso()
            _save_queue_unlocked(queue)
            return copy.deepcopy(task)
    raise KeyError(f"Task not found: {task_id}")


def update_task(task_id: str, updater: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with _queue_lock():
        return _update_task_unlocked(task_id, updater)


def replace_task(task_payload: dict[str, Any]) -> dict[str, Any]:
    task_id = task_payload["task_id"]

    def _replace(task: dict[str, Any]) -> None:
        task.clear()
        task.update(copy.deepcopy(task_payload))

    return update_task(task_id, _replace)


def get_task(task_id: str) -> dict[str, Any] | None:
    queue = load_queue()
    for task in queue.get("tasks", []):
        if task.get("task_id") == task_id:
            return copy.deepcopy(task)
    return None


def set_task_state(
    task_id: str,
    to_state: str,
    *,
    last_error: str | None = None,
    clear_claim: bool = False,
) -> dict[str, Any]:
    if to_state not in TASK_STATES:
        raise ValueError(f"Invalid task state: {to_state}")

    def _set(task: dict[str, Any]) -> None:
        task["state"] = to_state
        task["last_error"] = last_error
        if clear_claim:
            task["claimed_by"] = None
            task["claimed_at"] = None

    return update_task(task_id, _set)


def schedule_task_retry(task_id: str, reason: str) -> dict[str, Any]:
    with _queue_lock():
        queue = _load_queue_unlocked()
        for task in queue.get("tasks", []):
            if task.get("task_id") != task_id:
                continue

            task["retries"] = int(task.get("retries", 0)) + 1
            task["last_error"] = reason
            if task["retries"] > int(task.get("max_retries", 0)):
                task["state"] = "dead"
                task["claimed_by"] = None
                task["claimed_at"] = None
            else:
                task["state"] = "pending"
                task["claimed_by"] = None
                task["claimed_at"] = None
            task["updated_at"] = now_iso()

            _save_queue_unlocked(queue)
            return copy.deepcopy(task)

    raise KeyError(f"Task not found: {task_id}")


def has_runnable_or_running_tasks() -> bool:
    queue = load_queue()
    tasks = queue.get("tasks", [])
    state_map = {task["task_id"]: task.get("state") for task in tasks}
    for task in tasks:
        if task.get("state") == "running":
            return True
        if _is_task_runnable(task, state_map):
            return True
    return False


def seed_tasks(tasks: list[dict[str, Any]]) -> None:
    normalized: list[dict[str, Any]] = []
    for task in tasks:
        payload = copy.deepcopy(task)
        payload.setdefault("state", "pending")
        payload.setdefault("max_retries", 1)
        payload.setdefault("retries", 0)
        payload.setdefault("timeout_sec", 600)
        payload.setdefault("requires_plan", False)
        payload.setdefault("auto_approve_plan", True)
        payload.setdefault("priority", 0)
        payload.setdefault("depends_on", [])
        payload.setdefault("verify", {"required_files": [], "test_commands": [], "assertions": []})
        payload.setdefault("plan_artifact_path", None)
        payload.setdefault("last_error", None)
        payload.setdefault("claimed_by", None)
        payload.setdefault("claimed_at", None)
        payload.setdefault("updated_at", now_iso())
        normalized.append(payload)

    with _queue_lock():
        queue = {
            "meta": {"version": 1, "updated_at": now_iso()},
            "tasks": normalized,
        }
        _save_queue_unlocked(queue)
