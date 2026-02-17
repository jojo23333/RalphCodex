from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .checkpoint import (
    PHASE_EXECUTING,
    PHASE_PAUSED,
    create_checkpoint,
    set_phase,
)
from .manifest import load_manifest, save_manifest
from .project import ProjectPaths
from .queue import (
    claim_next_task,
    get_task,
    has_runnable_or_running_tasks,
    replace_task,
    schedule_task_retry,
    set_task_state,
)
from .schema_utils import validate_payload
from .utils import append_jsonl, ensure_parent, estimate_tokens, now_iso, run_command, run_command_allow_timeout
from .verify import verify_completion


@dataclass(slots=True)
class LoopState:
    iterations: int = 0
    token_estimate: int = 0
    budget_spend: float = 0.0
    start_monotonic: float = time.monotonic()


@dataclass(slots=True)
class RunOptions:
    workers: int
    agent_mode: str
    agent_cmd: str
    drift_interval: int
    merge_mode: str
    commit_required: bool
    preserve_failed_worktrees: bool
    max_iterations: int
    max_tokens: int
    max_runtime_minutes: int
    max_budget: float


def emit_event(paths: ProjectPaths, payload: dict[str, Any], task_id: str | None = None) -> None:
    append_jsonl(paths.orchestrator_log, payload)
    if task_id:
        append_jsonl(paths.task_logs_dir / f"{task_id}.jsonl", payload)


def append_progress(paths: ProjectPaths, lines: list[str]) -> None:
    with paths.progress_file.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _worker_names(n: int) -> list[str]:
    return [f"worker-{idx}" for idx in range(1, max(1, n) + 1)]


def _default_subtasks(task: dict[str, Any]) -> list[dict[str, Any]]:
    parent = task["task_id"]
    raw = task.get("subtasks")
    if not raw:
        return [
            {
                "subtask_id": f"{parent}__main",
                "parent_task_id": parent,
                "objective": task.get("objective", ""),
                "depends_on": [],
                "scope_allowlist": ["."],
                "scope_denylist": [],
                "constraints": ["one bounded item"],
                "acceptance_tests": task.get("verify", {}).get("test_commands", []),
                "timeout_sec": int(task.get("timeout_sec", 1200)),
                "max_retries": int(task.get("max_retries", 2)),
                "retries": 0,
                "state": "pending",
                "worker_id": None,
                "context_pack_id": None,
                "context_pack_version": 1,
                "write_targets": ["."],
                "mock_actions": task.get("mock_actions", []),
            }
        ]

    normalized = []
    for sub in raw:
        payload = dict(sub)
        payload["parent_task_id"] = parent
        payload.setdefault("depends_on", [])
        payload.setdefault("scope_allowlist", ["."])
        payload.setdefault("scope_denylist", [])
        payload.setdefault("constraints", ["one bounded item"])
        payload.setdefault("acceptance_tests", [])
        payload.setdefault("timeout_sec", int(task.get("timeout_sec", 1200)))
        payload.setdefault("max_retries", int(task.get("max_retries", 2)))
        payload.setdefault("retries", 0)
        payload.setdefault("state", "pending")
        payload.setdefault("worker_id", None)
        payload.setdefault("context_pack_id", None)
        payload.setdefault("context_pack_version", 1)
        payload.setdefault("write_targets", payload.get("scope_allowlist", ["."]))
        payload.setdefault("mock_actions", [])
        normalized.append(payload)
    return normalized


def _deps_done(subtask: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> bool:
    return all(by_id[dep]["state"] == "done" for dep in subtask.get("depends_on", []))


def _write_conflict(a: list[str], b: list[str]) -> bool:
    return bool(set(a).intersection(set(b)))


def _select_ready_subtasks(subtasks: list[dict[str, Any]], running_subtasks: list[dict[str, Any]], max_n: int) -> list[dict[str, Any]]:
    by_id = {sub["subtask_id"]: sub for sub in subtasks}
    ready = [s for s in subtasks if s.get("state") == "pending" and _deps_done(s, by_id)]
    ready.sort(key=lambda s: s["subtask_id"])

    running_targets = [r.get("write_targets", ["."]) for r in running_subtasks]
    selected: list[dict[str, Any]] = []
    for sub in ready:
        targets = sub.get("write_targets", ["."])
        if any(_write_conflict(targets, rt) for rt in running_targets):
            continue
        if any(_write_conflict(targets, s.get("write_targets", ["."])) for s in selected):
            continue
        selected.append(sub)
        if len(selected) >= max_n:
            break
    return selected


def _check_clean_working_tree(root: Path) -> None:
    result = run_command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root)
    if result.returncode != 0:
        raise RuntimeError("Failed to inspect git status")
    if result.stdout.strip():
        raise RuntimeError("Working tree must be clean before `ralph start`.")


def _ensure_run_branch(paths: ProjectPaths, manifest: dict[str, Any]) -> tuple[str, str]:
    _check_clean_working_tree(paths.root)

    base = run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=paths.root, check=True).stdout.strip()
    run_id = manifest.get("run_id") or now_iso().replace(":", "").replace("-", "")
    run_branch = manifest.get("run_branch") or f"ralph/run/{run_id}"

    branch_exists = run_command(["git", "rev-parse", "--verify", run_branch], cwd=paths.root).returncode == 0
    if branch_exists:
        run_command(["git", "checkout", run_branch], cwd=paths.root, check=True)
    else:
        run_command(["git", "checkout", "-b", run_branch], cwd=paths.root, check=True)

    return run_branch, base


def _safe_name(value: str) -> str:
    return value.replace("/", "_").replace(" ", "_")


def _predicted_worktree_and_branch(
    paths: ProjectPaths,
    worker_id: str,
    task_id: str,
    subtask_id: str,
    attempt: int,
) -> tuple[Path, str]:
    branch = f"ralph/task/{task_id}/{subtask_id}/{attempt}"
    workdir = (
        paths.worktrees_dir
        / _safe_name(worker_id)
        / _safe_name(task_id)
        / _safe_name(subtask_id)
        / f"attempt_{attempt}"
    )
    return workdir, branch


def _prepare_worktree(
    paths: ProjectPaths,
    run_branch: str,
    worker_id: str,
    task_id: str,
    subtask_id: str,
    attempt: int,
) -> tuple[Path, str]:
    workdir, branch = _predicted_worktree_and_branch(paths, worker_id, task_id, subtask_id, attempt)
    workdir.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "git",
        "worktree",
        "add",
        "-B",
        branch,
        str(workdir),
        run_branch,
    ]
    result = run_command(cmd, cwd=paths.root)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to create worktree: {result.stderr}")

    return workdir, branch


def _create_context_pack(
    paths: ProjectPaths,
    task: dict[str, Any],
    subtask: dict[str, Any],
    worker_memory: dict[str, Any],
) -> tuple[dict[str, Any], Path]:
    context_pack_id = f"cp_{task['task_id']}_{subtask['subtask_id']}_v{subtask.get('context_pack_version', 1)}"
    payload = {
        "context_pack_id": context_pack_id,
        "version": int(subtask.get("context_pack_version", 1)),
        "objective": subtask.get("objective", task.get("objective", "")),
        "scope": {
            "allowlist": subtask.get("scope_allowlist", ["."]),
            "denylist": subtask.get("scope_denylist", []),
        },
        "constraints": subtask.get("constraints", []),
        "acceptance_tests": subtask.get("acceptance_tests", []),
        "relevant_code_summary": "Scoped to provided pointers only.",
        "recent_decisions": [
            "plan-approved",
            "one-bounded-item",
            "deterministic-state-machine",
        ],
        "output_schema_ref": str((paths.schemas_dir / "child_result.schema.json").relative_to(paths.root)),
        "file_pointers": subtask.get("scope_allowlist", ["."]),
        "created_at": now_iso(),
        "task_memory": {
            "objective": task.get("objective", ""),
            "constraints": task.get("metadata", {}).get("constraints", []),
            "acceptance_criteria": task.get("acceptance_criteria", []),
        },
        "worker_memory": worker_memory,
        "mock_actions": subtask.get("mock_actions", []),
    }
    path = paths.context_packs_dir / f"{context_pack_id}.json"
    ensure_parent(path)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return payload, path


def _run_subtask_acceptance_tests(workdir: Path, subtask: dict[str, Any]) -> tuple[bool, str]:
    outputs: list[str] = []
    for cmd in subtask.get("acceptance_tests", []):
        result = run_command_allow_timeout(cmd, cwd=workdir, timeout_sec=int(subtask.get("timeout_sec", 1200)))
        outputs.append(f"$ {cmd}\nrc={result.returncode}\n{result.stdout}\n{result.stderr}")
        if result.returncode != 0:
            return False, "\n".join(outputs)
    return True, "\n".join(outputs) if outputs else "no acceptance tests"


def _commit_subtask_changes(
    workdir: Path,
    task_id: str,
    subtask_id: str,
    context_pack_id: str,
    attempt: int,
    commit_required: bool,
) -> tuple[bool, str, str]:
    status = run_command(["git", "status", "--porcelain"], cwd=workdir, check=True)
    has_changes = bool(status.stdout.strip())
    if not has_changes and commit_required:
        return False, "", "no local changes to commit"

    if has_changes:
        run_command(["git", "add", "-A"], cwd=workdir, check=True)
        message = (
            f"ralph subtask task={task_id} subtask={subtask_id} "
            f"attempt={attempt} context={context_pack_id}"
        )
        run_command(
            [
                "git",
                "-c",
                "user.name=ralph",
                "-c",
                "user.email=ralph@local",
                "commit",
                "-m",
                message,
            ],
            cwd=workdir,
            check=True,
        )

    sha = run_command(["git", "rev-parse", "HEAD"], cwd=workdir, check=True).stdout.strip()
    return True, sha, ""


def _integrate_subtask_commit(
    paths: ProjectPaths,
    *,
    run_branch: str,
    sub_branch: str,
    sub_sha: str,
    merge_mode: str,
    task_id: str,
    subtask_id: str,
) -> tuple[bool, str, str]:
    run_command(["git", "checkout", run_branch], cwd=paths.root, check=True)

    if merge_mode == "squash":
        merge = run_command(["git", "merge", "--squash", sub_branch], cwd=paths.root)
        if merge.returncode != 0:
            run_command(["git", "merge", "--abort"], cwd=paths.root)
            return False, "", f"squash merge failed: {merge.stderr}"

        status = run_command(["git", "status", "--porcelain"], cwd=paths.root, check=True)
        if status.stdout.strip():
            message = f"ralph integrate task={task_id} subtask={subtask_id} source={sub_sha}"
            commit = run_command(
                [
                    "git",
                    "-c",
                    "user.name=ralph",
                    "-c",
                    "user.email=ralph@local",
                    "commit",
                    "-m",
                    message,
                ],
                cwd=paths.root,
            )
            if commit.returncode != 0:
                return False, "", f"integration commit failed: {commit.stderr}"
        integration_sha = run_command(["git", "rev-parse", "HEAD"], cwd=paths.root, check=True).stdout.strip()
        return True, integration_sha, ""

    if merge_mode == "cherry-pick":
        cp = run_command(["git", "cherry-pick", sub_sha], cwd=paths.root)
        if cp.returncode != 0:
            run_command(["git", "cherry-pick", "--abort"], cwd=paths.root)
            return False, "", f"cherry-pick failed: {cp.stderr}"
        integration_sha = run_command(["git", "rev-parse", "HEAD"], cwd=paths.root, check=True).stdout.strip()
        return True, integration_sha, ""

    if merge_mode == "ff-only":
        ff = run_command(["git", "merge", "--ff-only", sub_branch], cwd=paths.root)
        if ff.returncode != 0:
            return False, "", f"ff-only merge failed: {ff.stderr}"
        integration_sha = run_command(["git", "rev-parse", "HEAD"], cwd=paths.root, check=True).stdout.strip()
        return True, integration_sha, ""

    return False, "", f"unsupported merge mode: {merge_mode}"


def _dispatch_subtask(
    paths: ProjectPaths,
    options: RunOptions,
    task: dict[str, Any],
    subtask: dict[str, Any],
    worker_id: str,
    run_branch: str,
    worker_memory: dict[str, Any],
) -> dict[str, Any]:
    attempt = int(subtask.get("retries", 0)) + 1
    workdir: Path | None = None
    branch = ""
    context_pack: dict[str, Any] = {}
    result_payload: dict[str, Any] = {}

    try:
        workdir, branch = _prepare_worktree(
            paths,
            run_branch,
            worker_id,
            task["task_id"],
            subtask["subtask_id"],
            attempt,
        )
        context_pack, context_path = _create_context_pack(paths, task, subtask, worker_memory)

        result_path = paths.worker_logs_dir / f"{task['task_id']}__{subtask['subtask_id']}__attempt_{attempt}.json"
        worker_log = paths.worker_logs_dir / f"{worker_id}.jsonl"

        cmd = [
            sys.executable,
            "-m",
            "ralph_loop.worker",
            "--context-pack",
            str(context_path),
            "--schema-path",
            str(paths.schemas_dir / "child_result.schema.json"),
            "--result-path",
            str(result_path),
            "--log-path",
            str(worker_log),
            "--workdir",
            str(workdir),
            "--agent-mode",
            options.agent_mode,
            "--agent-cmd",
            options.agent_cmd,
            "--timeout-sec",
            str(int(subtask.get("timeout_sec", 1200))),
            "--task-id",
            task["task_id"],
            "--subtask-id",
            subtask["subtask_id"],
            "--worker-id",
            worker_id,
        ]

        proc = subprocess.run(
            cmd,
            cwd=str(paths.root),
            text=True,
            capture_output=True,
            timeout=int(subtask.get("timeout_sec", 1200)) + 60,
        )

        raw = proc.stdout.strip()
        if not raw and result_path.exists():
            raw = result_path.read_text(encoding="utf-8")

        try:
            result_payload = json.loads(raw)
        except Exception:
            result_payload = {
                "status": "failed",
                "changed_files": [],
                "patch_summary": "invalid_worker_output",
                "test_commands": [],
                "test_results": f"stdout={proc.stdout}\nstderr={proc.stderr}",
                "risks": ["worker output parse error"],
                "next_actions": ["inspect worker logs"],
            }

        try:
            validate_payload(result_payload, paths.schemas_dir / "child_result.schema.json")
        except Exception as exc:
            result_payload = {
                "status": "failed",
                "changed_files": [],
                "patch_summary": "invalid_child_output_schema",
                "test_commands": [],
                "test_results": str(exc),
                "risks": ["schema validation failed"],
                "next_actions": ["fix child output schema compliance"],
            }

        if result_payload.get("status") == "done":
            ok, acceptance_log = _run_subtask_acceptance_tests(workdir, subtask)
            if not ok:
                result_payload["status"] = "failed"
                result_payload["test_results"] = acceptance_log
                result_payload.setdefault("risks", []).append("subtask acceptance checks failed")

        commit_sha = ""
        integration_sha = ""
        if result_payload.get("status") == "done":
            ok, commit_sha, commit_error = _commit_subtask_changes(
                workdir,
                task["task_id"],
                subtask["subtask_id"],
                context_pack.get("context_pack_id", ""),
                attempt,
                options.commit_required,
            )
            if not ok:
                result_payload["status"] = "failed"
                result_payload["patch_summary"] = "commit_required_but_missing"
                result_payload["test_results"] = commit_error

        if result_payload.get("status") == "done":
            ok, integration_sha, integration_error = _integrate_subtask_commit(
                paths,
                run_branch=run_branch,
                sub_branch=branch,
                sub_sha=commit_sha,
                merge_mode=options.merge_mode,
                task_id=task["task_id"],
                subtask_id=subtask["subtask_id"],
            )
            if not ok:
                result_payload["status"] = "failed"
                result_payload["patch_summary"] = "integration_failed"
                result_payload["test_results"] = integration_error

        result_payload["_meta"] = {
            "workdir": str(workdir),
            "branch": branch,
            "attempt": attempt,
            "commit_sha": commit_sha,
            "integration_sha": integration_sha,
            "context_pack_id": context_pack.get("context_pack_id"),
        }
        return result_payload

    except Exception as exc:
        return {
            "status": "failed",
            "changed_files": [],
            "patch_summary": "dispatch_exception",
            "test_commands": [],
            "test_results": str(exc),
            "risks": ["dispatch exception"],
            "next_actions": ["inspect orchestrator logs"],
            "_meta": {
                "workdir": str(workdir) if workdir else "",
                "branch": branch,
                "attempt": int(subtask.get("retries", 0)) + 1,
                "commit_sha": "",
                "integration_sha": "",
                "context_pack_id": context_pack.get("context_pack_id") if context_pack else None,
            },
        }


def _retry_or_dead_subtask(subtask: dict[str, Any]) -> str:
    subtask["retries"] = int(subtask.get("retries", 0)) + 1
    if subtask["retries"] > int(subtask.get("max_retries", 0)):
        subtask["state"] = "dead"
    else:
        subtask["state"] = "pending"
    return subtask["state"]


def _run_subtasks(
    paths: ProjectPaths,
    options: RunOptions,
    task: dict[str, Any],
    run_branch: str,
    metrics: LoopState,
) -> tuple[bool, str, list[dict[str, Any]], list[dict[str, Any]]]:
    task.setdefault("subtasks", _default_subtasks(task))
    subtasks = task["subtasks"]
    by_id = {sub["subtask_id"]: sub for sub in subtasks}

    workers = _worker_names(options.workers)
    running: dict[Any, tuple[str, str]] = {}
    worker_memory: dict[str, Any] = {}
    child_results: list[dict[str, Any]] = []
    commit_records: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max(1, options.workers)) as pool:
        while True:
            if all(sub.get("state") in {"done", "dead"} for sub in subtasks):
                break

            running_subtasks = [by_id[sub_id] for sub_id, _ in running.values()]
            occupied = {worker_id for _, worker_id in running.values()}
            available = [w for w in workers if w not in occupied]

            ready = _select_ready_subtasks(subtasks, running_subtasks, len(available))
            for sub in ready:
                if not available:
                    break
                worker_id = available.pop(0)
                attempt = int(sub.get("retries", 0)) + 1
                predicted_workdir, predicted_branch = _predicted_worktree_and_branch(
                    paths,
                    worker_id,
                    task["task_id"],
                    sub["subtask_id"],
                    attempt,
                )
                checkpoint_id = create_checkpoint(
                    paths,
                    PHASE_EXECUTING,
                    {
                        "task_id": task["task_id"],
                        "subtask_id": sub["subtask_id"],
                        "worker_id": worker_id,
                        "attempt": attempt,
                        "branch": predicted_branch,
                        "workdir": str(predicted_workdir),
                    },
                )
                set_phase(
                    paths,
                    PHASE_EXECUTING,
                    active_task_id=task["task_id"],
                    active_subtask_id=sub["subtask_id"],
                    checkpoint_id=checkpoint_id,
                )
                sub["state"] = "running"
                sub["worker_id"] = worker_id
                replace_task(paths, task)

                emit_event(
                    paths,
                    {
                        "ts": now_iso(),
                        "event": "subtask_dispatch",
                        "task_id": task["task_id"],
                        "subtask_id": sub["subtask_id"],
                        "deps": sub.get("depends_on", []),
                        "worker_id": worker_id,
                        "ready_set_size": len(ready),
                        "decision": "parallel" if options.workers > 1 else "sequential",
                    },
                    task_id=task["task_id"],
                )

                future = pool.submit(
                    _dispatch_subtask,
                    paths,
                    options,
                    task,
                    dict(sub),
                    worker_id,
                    run_branch,
                    dict(worker_memory),
                )
                running[future] = (sub["subtask_id"], worker_id)

            if not running:
                return False, "subtask_dependency_deadlock", child_results, commit_records

            done, _ = wait(running.keys(), return_when=FIRST_COMPLETED)
            for future in done:
                subtask_id, worker_id = running.pop(future)
                sub = by_id[subtask_id]
                result = future.result()

                child_results.append(
                    {
                        "subtask_id": subtask_id,
                        "status": result.get("status"),
                    }
                )

                worker_memory[subtask_id] = {
                    "status": result.get("status"),
                    "changed_files": result.get("changed_files", []),
                    "risks": result.get("risks", []),
                }

                metrics.token_estimate += estimate_tokens(json.dumps(result, ensure_ascii=True))

                meta = result.get("_meta", {})
                if result.get("status") == "done":
                    sub["state"] = "done"
                    commit_records.append(
                        {
                            "subtask_id": subtask_id,
                            "commit_sha": meta.get("commit_sha"),
                            "integration_sha": meta.get("integration_sha"),
                        }
                    )
                else:
                    next_state = _retry_or_dead_subtask(sub)
                    emit_event(
                        paths,
                        {
                            "ts": now_iso(),
                            "event": "subtask_retry_or_dead",
                            "task_id": task["task_id"],
                            "subtask_id": subtask_id,
                            "next_state": next_state,
                            "reason": result.get("patch_summary", "subtask failed"),
                        },
                        task_id=task["task_id"],
                    )

                replace_task(paths, task)
                set_phase(
                    paths,
                    PHASE_EXECUTING,
                    active_task_id=task["task_id"],
                    active_subtask_id=None,
                )
                emit_event(
                    paths,
                    {
                        "ts": now_iso(),
                        "event": "subtask_complete",
                        "task_id": task["task_id"],
                        "subtask_id": subtask_id,
                        "worker_id": worker_id,
                        "status": result.get("status"),
                        "state": sub.get("state"),
                        "commit_sha": meta.get("commit_sha"),
                        "integration_sha": meta.get("integration_sha"),
                    },
                    task_id=task["task_id"],
                )

    if any(sub.get("state") == "dead" for sub in subtasks):
        dead_ids = [sub["subtask_id"] for sub in subtasks if sub.get("state") == "dead"]
        return False, f"subtasks_dead:{','.join(dead_ids)}", child_results, commit_records

    return True, "subtasks_done", child_results, commit_records


def _task_fail_retry(paths: ProjectPaths, task: dict[str, Any], reason: str, iteration: int) -> tuple[str, dict[str, Any]]:
    set_task_state(paths, task["task_id"], "failed", last_error=reason)
    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task["task_id"],
            "from": "running",
            "to": "failed",
            "reason": reason,
            "iteration": iteration,
        },
        task_id=task["task_id"],
    )
    updated = schedule_task_retry(paths, task["task_id"], reason)
    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task["task_id"],
            "from": "failed",
            "to": updated["state"],
            "reason": "retry_scheduled",
            "iteration": iteration,
            "retries": updated.get("retries"),
            "max_retries": updated.get("max_retries"),
        },
        task_id=task["task_id"],
    )
    return updated["state"], updated


def _check_stop(options: RunOptions, metrics: LoopState) -> str | None:
    if options.max_iterations > 0 and metrics.iterations >= options.max_iterations:
        return "max_iterations"
    if options.max_tokens > 0 and metrics.token_estimate >= options.max_tokens:
        return "max_tokens"
    runtime_minutes = (time.monotonic() - metrics.start_monotonic) / 60.0
    if options.max_runtime_minutes > 0 and runtime_minutes >= options.max_runtime_minutes:
        return "max_runtime_minutes"
    if options.max_budget > 0 and metrics.budget_spend >= options.max_budget:
        return "max_budget"
    return None


def process_task(
    paths: ProjectPaths,
    options: RunOptions,
    task: dict[str, Any],
    run_branch: str,
    iteration: int,
    metrics: LoopState,
) -> tuple[str, str, bool | None]:
    task_id = task["task_id"]
    set_phase(paths, PHASE_EXECUTING, active_task_id=task_id, active_subtask_id=None)
    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task_id,
            "from": "pending",
            "to": "running",
            "reason": "claim",
            "iteration": iteration,
        },
        task_id=task_id,
    )

    current = get_task(paths, task_id)
    if not current:
        return "dead", "task_missing_after_claim", None

    current["subtasks"] = _default_subtasks(current)
    replace_task(paths, current)

    ok, reason, child_results, commit_records = _run_subtasks(paths, options, current, run_branch, metrics)
    if not ok:
        state, _ = _task_fail_retry(paths, current, reason, iteration)
        return state, reason, None

    timeout = int(current.get("timeout_sec", 1200))
    verified, report = verify_completion(
        current,
        paths.root,
        child_results=child_results,
        commit_records=commit_records,
        timeout_sec=timeout,
    )
    verify_path = paths.verify_logs_dir / f"{task_id}.json"
    ensure_parent(verify_path)
    verify_path.write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")

    if not verified:
        state, _ = _task_fail_retry(paths, current, "verify_completion_failed", iteration)
        emit_event(
            paths,
            {
                "ts": now_iso(),
                "event": "verify_failed",
                "task_id": task_id,
                "verify_report": str(verify_path.relative_to(paths.root)),
                "iteration": iteration,
            },
            task_id=task_id,
        )
        return state, "verify_completion_failed", False

    set_task_state(paths, task_id, "done", clear_claim=True, last_error=None)
    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task_id,
            "from": "running",
            "to": "done",
            "reason": "verify_completion_passed",
            "iteration": iteration,
            "verify_report": str(verify_path.relative_to(paths.root)),
        },
        task_id=task_id,
    )

    return "done", "verify_completion_passed", True


def _emit_drift_check(paths: ProjectPaths, task_id: str, iteration: int) -> None:
    task = get_task(paths, task_id)
    if not task:
        return
    subtasks = task.get("subtasks", [])
    done_subtasks = len([s for s in subtasks if s.get("state") == "done"])
    total_subtasks = len(subtasks)
    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "drift_check",
            "task_id": task_id,
            "iteration": iteration,
            "done_subtasks": done_subtasks,
            "total_subtasks": total_subtasks,
            "task_state": task.get("state"),
            "retries": task.get("retries"),
        },
        task_id=task_id,
    )


def run_loop(paths: ProjectPaths, options: RunOptions) -> str:
    metrics = LoopState(start_monotonic=time.monotonic())

    manifest = load_manifest(paths)
    run_branch, base_branch = _ensure_run_branch(paths, manifest)
    manifest["status"] = "running"
    manifest["run_branch"] = run_branch
    manifest["base_branch"] = base_branch
    manifest["started_at"] = now_iso()
    save_manifest(paths, manifest)
    set_phase(paths, PHASE_EXECUTING, active_task_id=None, active_subtask_id=None)

    emit_event(
        paths,
        {
            "ts": now_iso(),
            "event": "orchestrator_start",
            "run_id": manifest.get("run_id"),
            "run_branch": run_branch,
            "base_branch": base_branch,
            "config": {
                "workers": options.workers,
                "agent_mode": options.agent_mode,
                "merge_mode": options.merge_mode,
                "commit_required": options.commit_required,
            },
        },
    )

    try:
        while True:
            stop_reason = _check_stop(options, metrics)
            if paths.pause_request_file.exists():
                paths.pause_request_file.unlink(missing_ok=True)
                stop_reason = "paused"

            if stop_reason:
                emit_event(
                    paths,
                    {
                        "ts": now_iso(),
                        "event": "stop",
                        "reason": stop_reason,
                        "iterations": metrics.iterations,
                    },
                )
                paths.stop_reason_file.write_text(
                    json.dumps({"reason": stop_reason, "iterations": metrics.iterations, "ts": now_iso()}, indent=2),
                    encoding="utf-8",
                )
                manifest = load_manifest(paths)
                manifest["status"] = "paused" if stop_reason == "paused" else "stopped"
                manifest["stop_reason"] = stop_reason
                manifest["ended_at"] = now_iso()
                save_manifest(paths, manifest)
                if stop_reason == "paused":
                    set_phase(paths, PHASE_PAUSED, paused_reason="pause_request")
                return stop_reason

            task = claim_next_task(paths, "orchestrator")
            if not task:
                if not has_runnable_or_running_tasks(paths):
                    stop_reason = "queue_empty"
                    emit_event(
                        paths,
                        {
                            "ts": now_iso(),
                            "event": "stop",
                            "reason": stop_reason,
                            "iterations": metrics.iterations,
                        },
                    )
                    paths.stop_reason_file.write_text(
                        json.dumps({"reason": stop_reason, "iterations": metrics.iterations, "ts": now_iso()}, indent=2),
                        encoding="utf-8",
                    )
                    manifest = load_manifest(paths)
                    manifest["status"] = "stopped"
                    manifest["stop_reason"] = stop_reason
                    manifest["ended_at"] = now_iso()
                    save_manifest(paths, manifest)
                    return stop_reason
                time.sleep(0.2)
                continue

            metrics.iterations += 1
            task_state, reason, verify_passed = process_task(paths, options, task, run_branch, metrics.iterations, metrics)
            if options.drift_interval > 0 and metrics.iterations % options.drift_interval == 0:
                _emit_drift_check(paths, task["task_id"], metrics.iterations)

            append_progress(
                paths,
                [
                    f"## Iteration {metrics.iterations} ({now_iso()})",
                    f"- Task: `{task['task_id']}`",
                    f"- Result: `{task_state}`",
                    f"- Reason: {reason}",
                    f"- Verify passed: `{verify_passed}`",
                    f"- Token estimate: `{metrics.token_estimate}`",
                    "",
                ],
            )
    except KeyboardInterrupt:
        emit_event(
            paths,
            {
                "ts": now_iso(),
                "event": "phase_interrupt",
                "phase": PHASE_EXECUTING,
                "reason": "keyboard_interrupt",
                "iterations": metrics.iterations,
            },
        )
        set_phase(paths, PHASE_PAUSED, paused_reason="keyboard_interrupt")
        raise


def build_options(config: dict[str, Any], overrides: dict[str, Any]) -> RunOptions:
    merged = dict(config)
    merged.update({k: v for k, v in overrides.items() if v is not None})
    return RunOptions(
        workers=int(merged.get("workers", 1)),
        agent_mode=str(merged.get("agent_mode", "codex")),
        agent_cmd=str(merged.get("agent_cmd", "codex")),
        drift_interval=int(merged.get("drift_interval", 5)),
        merge_mode=str(merged.get("merge_mode", "squash")),
        commit_required=bool(merged.get("commit_required", True)),
        preserve_failed_worktrees=bool(merged.get("preserve_failed_worktrees", True)),
        max_iterations=int(merged.get("max_iterations", 100)),
        max_tokens=int(merged.get("max_tokens", 0)),
        max_runtime_minutes=int(merged.get("max_runtime_minutes", 60)),
        max_budget=float(merged.get("max_budget", 0.0)),
    )
