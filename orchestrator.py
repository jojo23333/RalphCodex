from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from config import (
    CHILD_RESULT_SCHEMA,
    CONTEXT_PACK_DIR,
    DEFAULT_DRIFT_INTERVAL,
    LOGS_DIR,
    ORCHESTRATOR_LOG,
    PID_DIR,
    PLANS_DIR,
    PROGRESS_FILE,
    ROOT,
    RunConfig,
    StopLimits,
    TASK_LOG_DIR,
    WORKER_LOG_DIR,
    WORKTREES_DIR,
)
from queue_utils import (
    claim_next_task,
    get_task,
    has_runnable_or_running_tasks,
    replace_task,
    schedule_task_retry,
    seed_tasks,
    set_task_state,
)
from schema_utils import validate_payload
from utils import append_jsonl, ensure_parent, estimate_tokens_from_text, now_iso
from verify import verify_completion


@dataclass(slots=True)
class LoopMetrics:
    iterations: int = 0
    token_estimate: int = 0
    budget_spend: float = 0.0
    start_monotonic: float = time.monotonic()


def ensure_layout() -> None:
    for path in [LOGS_DIR, TASK_LOG_DIR, WORKER_LOG_DIR, PLANS_DIR, PID_DIR, WORKTREES_DIR, CONTEXT_PACK_DIR]:
        path.mkdir(parents=True, exist_ok=True)
    if not PROGRESS_FILE.exists():
        PROGRESS_FILE.write_text("# PROGRESS\n\n", encoding="utf-8")


def emit_event(event: dict[str, Any], task_id: str | None = None) -> None:
    append_jsonl(ORCHESTRATOR_LOG, event)
    if task_id:
        append_jsonl(TASK_LOG_DIR / f"{task_id}.jsonl", event)


def append_progress(entry: dict[str, Any]) -> None:
    lines = [
        f"## Iteration {entry['iteration']} ({entry['ts']})",
        f"- Task: `{entry['task_id']}`",
        f"- Result: `{entry['result_state']}`",
        f"- Reason: {entry['reason']}",
    ]
    if entry.get("verify_passed") is not None:
        lines.append(f"- Verify passed: `{entry['verify_passed']}`")
    if entry.get("notes"):
        lines.append(f"- Notes: {entry['notes']}")
    lines.append("")

    with PROGRESS_FILE.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def load_global_memory() -> dict[str, str]:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8") if (ROOT / "AGENTS.md").exists() else ""
    guardrails = (ROOT / "GUARDRAILS.md").read_text(encoding="utf-8") if (ROOT / "GUARDRAILS.md").exists() else ""
    return {
        "agents_summary": agents[:1500],
        "guardrails_summary": guardrails[:1500],
    }


def generate_plan_artifact(task: dict[str, Any]) -> str:
    plan_path = PLANS_DIR / f"{task['task_id']}.md"
    lines = [
        f"# Plan for {task['task_id']}",
        "",
        "## Objective",
        task.get("objective", ""),
        "",
        "## Steps",
        "1. Build context packs for subtasks.",
        "2. Execute subtasks with dependency-aware scheduler.",
        "3. Validate child schema output and run acceptance checks.",
        "4. Run verifyCompletion against parent task criteria.",
        "",
        "## Risks",
        "- Invalid child JSON output",
        "- Subtask dependency deadlock",
        "- Verification command failure",
        "",
        "## Acceptance Mapping",
    ]
    for criterion in task.get("acceptance_criteria", []):
        lines.append(f"- {criterion}")

    lines.extend([
        "",
        "## Gate",
        "- auto-approve" if task.get("auto_approve_plan", True) else "- manual-gate-required",
        "",
    ])
    plan_path.write_text("\n".join(lines), encoding="utf-8")
    return str(plan_path.relative_to(ROOT))


def _subtask_defaults(task: dict[str, Any]) -> list[dict[str, Any]]:
    parent_id = task["task_id"]
    raw_subtasks = task.get("subtasks")
    if not raw_subtasks:
        raw_subtasks = [
            {
                "subtask_id": f"{parent_id}__main",
                "objective": task.get("objective", ""),
                "depends_on": [],
                "scope_allowlist": ["."],
                "scope_denylist": [],
                "constraints": ["one bounded item"],
                "acceptance_tests": [],
                "timeout_sec": int(task.get("timeout_sec", 600)),
                "max_retries": int(task.get("max_retries", 1)),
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
    for sub in raw_subtasks:
        payload = dict(sub)
        payload["parent_task_id"] = parent_id
        payload.setdefault("depends_on", [])
        payload.setdefault("scope_allowlist", ["."])
        payload.setdefault("scope_denylist", [])
        payload.setdefault("constraints", ["one bounded item"])
        payload.setdefault("acceptance_tests", [])
        payload.setdefault("timeout_sec", int(task.get("timeout_sec", 600)))
        payload.setdefault("max_retries", int(task.get("max_retries", 1)))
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


def _write_conflict(write_targets_a: list[str], write_targets_b: list[str]) -> bool:
    return bool(set(write_targets_a).intersection(set(write_targets_b)))


def _select_ready_subtasks(
    subtasks: list[dict[str, Any]],
    running: dict[str, str],
    max_to_schedule: int,
) -> list[dict[str, Any]]:
    by_id = {sub["subtask_id"]: sub for sub in subtasks}
    ready = [
        sub
        for sub in subtasks
        if sub.get("state") == "pending" and _deps_done(sub, by_id)
    ]
    ready.sort(key=lambda sub: sub["subtask_id"])

    running_targets: list[list[str]] = [
        by_id[subtask_id].get("write_targets", ["."]) for subtask_id in running
    ]

    selected: list[dict[str, Any]] = []
    for sub in ready:
        targets = sub.get("write_targets", ["."])
        if any(_write_conflict(targets, current) for current in running_targets):
            continue
        if any(_write_conflict(targets, picked.get("write_targets", ["."])) for picked in selected):
            continue
        selected.append(sub)
        if len(selected) >= max_to_schedule:
            break
    return selected


def _worker_names(worker_count: int) -> list[str]:
    return [f"worker-{idx}" for idx in range(1, worker_count + 1)]


def _is_git_repo() -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
    )
    return proc.returncode == 0


def _ensure_worker_dir(worker_id: str) -> Path:
    worker_dir = WORKTREES_DIR / worker_id
    if not _is_git_repo():
        ROOT.mkdir(parents=True, exist_ok=True)
        return ROOT

    if worker_dir.exists():
        return worker_dir

    cmd = ["git", "worktree", "add", "--detach", str(worker_dir), "HEAD"]
    proc = subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True)
    if proc.returncode != 0:
        # Fallback to root when worktree creation fails.
        return ROOT
    return worker_dir


def _build_context_pack(
    task: dict[str, Any],
    subtask: dict[str, Any],
    global_memory: dict[str, str],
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
        "relevant_code_summary": "Local workspace summary only.",
        "recent_decisions": [
            "throughput-first",
            "deterministic-state-machine",
            "one-bounded-item",
        ],
        "output_schema_ref": "schemas/child_result.schema.json",
        "file_pointers": subtask.get("scope_allowlist", ["."]),
        "created_at": now_iso(),
        "task_memory": {
            "objective": task.get("objective", ""),
            "acceptance_criteria": task.get("acceptance_criteria", []),
            "constraints": task.get("metadata", {}).get("constraints", []),
        },
        "worker_memory": worker_memory,
        "mock_actions": subtask.get("mock_actions", []),
        "global_memory": global_memory,
    }

    context_path = CONTEXT_PACK_DIR / f"{context_pack_id}.json"
    ensure_parent(context_path)
    context_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    subtask["context_pack_id"] = context_pack_id
    return payload, context_path


def _run_acceptance_tests(subtask: dict[str, Any], workdir: Path) -> tuple[bool, str]:
    checks = subtask.get("acceptance_tests", [])
    if not checks:
        return True, "no acceptance tests"

    outputs: list[str] = []
    for cmd in checks:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(workdir),
                text=True,
                capture_output=True,
                timeout=int(subtask.get("timeout_sec", 600)),
            )
            outputs.append(f"$ {cmd}\nrc={proc.returncode}\n{proc.stdout}\n{proc.stderr}")
            if proc.returncode != 0:
                return False, "\n".join(outputs)
        except subprocess.TimeoutExpired:
            outputs.append(f"$ {cmd}\nrc=-1\ntimeout")
            return False, "\n".join(outputs)
    return True, "\n".join(outputs)


def _dispatch_child(
    task: dict[str, Any],
    subtask: dict[str, Any],
    worker_id: str,
    config: RunConfig,
    global_memory: dict[str, str],
    worker_memory: dict[str, Any],
) -> tuple[dict[str, Any], Path]:
    workdir = _ensure_worker_dir(worker_id)
    _, context_path = _build_context_pack(task, subtask, global_memory, worker_memory)

    result_path = WORKER_LOG_DIR / f"{task['task_id']}__{subtask['subtask_id']}.json"
    worker_log_path = WORKER_LOG_DIR / f"{worker_id}.jsonl"

    cmd = [
        sys.executable,
        str(ROOT / "child_runner.py"),
        "--context-pack",
        str(context_path),
        "--schema-path",
        str(CHILD_RESULT_SCHEMA),
        "--result-path",
        str(result_path),
        "--log-path",
        str(worker_log_path),
        "--workdir",
        str(workdir),
        "--agent-mode",
        config.agent_mode,
        "--agent-cmd",
        config.agent_cmd,
        "--timeout-sec",
        str(int(subtask.get("timeout_sec", task.get("timeout_sec", 600)))),
        "--task-id",
        task["task_id"],
        "--subtask-id",
        subtask["subtask_id"],
        "--worker-id",
        worker_id,
    ]

    timeout_sec = int(subtask.get("timeout_sec", task.get("timeout_sec", 600))) + 30
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
            cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "failed",
            "changed_files": [],
            "patch_summary": "subtask timeout",
            "test_commands": [],
            "test_results": "timeout",
            "risks": ["subtask timeout"],
            "next_actions": ["increase timeout or reduce scope"],
        }, workdir

    raw_payload = proc.stdout.strip()
    if not raw_payload and result_path.exists():
        raw_payload = result_path.read_text(encoding="utf-8")

    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError:
        payload = {
            "status": "failed",
            "changed_files": [],
            "patch_summary": "invalid child stdout",
            "test_commands": [],
            "test_results": f"stdout={proc.stdout}\nstderr={proc.stderr}",
            "risks": ["invalid child output"],
            "next_actions": ["inspect child_runner stderr"],
        }

    try:
        validate_payload(payload, CHILD_RESULT_SCHEMA)
    except Exception as exc:
        payload = {
            "status": "failed",
            "changed_files": [],
            "patch_summary": "invalid_child_output_schema",
            "test_commands": [],
            "test_results": str(exc),
            "risks": ["schema validation failed"],
            "next_actions": ["tighten child output contract"],
        }

    ok, acceptance_log = _run_acceptance_tests(subtask, workdir)
    if not ok:
        payload["status"] = "failed"
        payload["test_results"] = acceptance_log
        payload.setdefault("risks", []).append("subtask acceptance test failure")

    return payload, workdir


def _sync_changed_files(changed_files: list[str], worker_dir: Path) -> None:
    if worker_dir == ROOT:
        return
    for rel_path in changed_files:
        src = worker_dir / rel_path
        dst = ROOT / rel_path
        if not src.exists() or src.is_dir():
            continue
        ensure_parent(dst)
        shutil.copy2(src, dst)


def _mark_subtask(
    task: dict[str, Any],
    subtask_id: str,
    state: str,
    worker_id: str | None = None,
) -> None:
    for sub in task.get("subtasks", []):
        if sub.get("subtask_id") == subtask_id:
            sub["state"] = state
            sub["worker_id"] = worker_id
            return


def _retry_or_dead_subtask(subtask: dict[str, Any]) -> str:
    subtask["retries"] = int(subtask.get("retries", 0)) + 1
    if subtask["retries"] > int(subtask.get("max_retries", 0)):
        subtask["state"] = "dead"
    else:
        subtask["state"] = "pending"
    return subtask["state"]


def _run_subtasks(task: dict[str, Any], config: RunConfig, iteration: int, metrics: LoopMetrics) -> tuple[bool, str, dict[str, Any]]:
    task.setdefault("subtasks", _subtask_defaults(task))
    subtasks: list[dict[str, Any]] = task["subtasks"]
    subtask_by_id = {sub["subtask_id"]: sub for sub in subtasks}

    worker_pool = _worker_names(max(1, config.workers))
    running: dict[Any, tuple[str, str]] = {}
    worker_memory: dict[str, Any] = {}
    global_memory = load_global_memory()

    with ThreadPoolExecutor(max_workers=max(1, config.workers)) as executor:
        while True:
            terminal = {"done", "dead"}
            if all(sub.get("state") in terminal for sub in subtasks):
                break

            occupied_workers = {worker_id for _, worker_id in running.values()}
            available_workers = [w for w in worker_pool if w not in occupied_workers]

            ready = _select_ready_subtasks(subtasks, {sid: wid for sid, wid in running.values()}, len(available_workers))

            for sub in ready:
                if not available_workers:
                    break
                worker_id = available_workers.pop(0)
                sub["state"] = "running"
                sub["worker_id"] = worker_id
                task["updated_at"] = now_iso()
                replace_task(task)
                emit_event(
                    {
                        "ts": now_iso(),
                        "event": "subtask_dispatch",
                        "task_id": task["task_id"],
                        "subtask_id": sub["subtask_id"],
                        "deps": sub.get("depends_on", []),
                        "ready_set_size": len(ready),
                        "worker_id": worker_id,
                        "decision": "parallel" if config.workers > 1 else "sequential",
                    },
                    task_id=task["task_id"],
                )
                future = executor.submit(
                    _dispatch_child,
                    task,
                    dict(sub),
                    worker_id,
                    config,
                    global_memory,
                    worker_memory,
                )
                running[future] = (sub["subtask_id"], worker_id)

            if not running:
                # No runnable subtasks and none in flight => dependency deadlock.
                return False, "subtask_dependency_deadlock", {}

            done, _ = wait(running.keys(), return_when=FIRST_COMPLETED)
            for future in done:
                subtask_id, worker_id = running.pop(future)
                subtask = subtask_by_id[subtask_id]
                child_result, worker_dir = future.result()
                worker_memory[subtask_id] = {
                    "last_status": child_result.get("status"),
                    "changed_files": child_result.get("changed_files", []),
                    "risks": child_result.get("risks", []),
                }

                _sync_changed_files(child_result.get("changed_files", []), worker_dir)

                metrics.token_estimate += estimate_tokens_from_text(json.dumps(child_result, ensure_ascii=True))

                if child_result.get("status") == "done":
                    subtask["state"] = "done"
                else:
                    next_state = _retry_or_dead_subtask(subtask)
                    emit_event(
                        {
                            "ts": now_iso(),
                            "event": "subtask_retry_or_dead",
                            "task_id": task["task_id"],
                            "subtask_id": subtask_id,
                            "reason": child_result.get("patch_summary", "child failure"),
                            "next_state": next_state,
                        },
                        task_id=task["task_id"],
                    )

                replace_task(task)
                emit_event(
                    {
                        "ts": now_iso(),
                        "event": "subtask_complete",
                        "task_id": task["task_id"],
                        "subtask_id": subtask_id,
                        "worker_id": worker_id,
                        "status": child_result.get("status"),
                        "state": subtask.get("state"),
                    },
                    task_id=task["task_id"],
                )

    if any(sub.get("state") == "dead" for sub in subtasks):
        dead_ids = [sub["subtask_id"] for sub in subtasks if sub.get("state") == "dead"]
        return False, f"subtasks_dead:{','.join(dead_ids)}", worker_memory

    if not all(sub.get("state") == "done" for sub in subtasks):
        return False, "subtasks_not_done", worker_memory

    return True, "subtasks_done", worker_memory


def _fail_task_with_retry(task: dict[str, Any], reason: str, iteration: int) -> tuple[str, dict[str, Any]]:
    set_task_state(task["task_id"], "failed", last_error=reason, clear_claim=False)
    emit_event(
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

    updated = schedule_task_retry(task["task_id"], reason)
    emit_event(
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


def _drift_check(task: dict[str, Any], iteration: int, interval: int) -> None:
    if interval <= 0 or iteration % interval != 0:
        return

    subtasks = task.get("subtasks", [])
    done_count = len([s for s in subtasks if s.get("state") == "done"])
    total = len(subtasks)
    drift = total > 0 and done_count < total and int(task.get("retries", 0)) > 0

    event = {
        "ts": now_iso(),
        "event": "drift_check",
        "task_id": task["task_id"],
        "iteration": iteration,
        "done_subtasks": done_count,
        "total_subtasks": total,
        "drift_detected": drift,
    }
    emit_event(event, task_id=task["task_id"])

    if drift and task.get("plan_artifact_path"):
        plan_path = ROOT / task["plan_artifact_path"]
        if plan_path.exists():
            with plan_path.open("a", encoding="utf-8") as f:
                f.write(f"\n- Drift note ({now_iso()}): retries observed, plan remains active.\n")


def process_task(task: dict[str, Any], config: RunConfig, iteration: int, metrics: LoopMetrics) -> tuple[str, str, bool | None]:
    task_id = task["task_id"]

    emit_event(
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task_id,
            "from": "pending",
            "to": "running",
            "reason": "claim",
            "iteration": iteration,
            "worker": "orchestrator",
        },
        task_id=task_id,
    )

    current = get_task(task_id)
    if not current:
        return "dead", "task_missing_after_claim", None

    if current.get("requires_plan"):
        if not current.get("plan_artifact_path"):
            plan_path = generate_plan_artifact(current)
            current["plan_artifact_path"] = plan_path
            current["updated_at"] = now_iso()
            replace_task(current)
            emit_event(
                {
                    "ts": now_iso(),
                    "event": "plan_generated",
                    "task_id": task_id,
                    "plan_artifact_path": plan_path,
                    "auto_approve": current.get("auto_approve_plan", True),
                    "iteration": iteration,
                },
                task_id=task_id,
            )

        if not current.get("auto_approve_plan", True):
            state, _ = _fail_task_with_retry(current, "manual_gate_required", iteration)
            return state, "manual_gate_required", None

    current["subtasks"] = _subtask_defaults(current)
    replace_task(current)

    subtask_ok, subtask_reason, _ = _run_subtasks(current, config, iteration, metrics)
    if not subtask_ok:
        state, _ = _fail_task_with_retry(current, subtask_reason, iteration)
        return state, subtask_reason, None

    verified, report = verify_completion(current, ROOT, timeout_sec=int(current.get("timeout_sec", 600)))
    verify_path = LOGS_DIR / "verify" / f"{task_id}.json"
    ensure_parent(verify_path)
    verify_path.write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")

    if not verified:
        state, _ = _fail_task_with_retry(current, "verify_completion_failed", iteration)
        emit_event(
            {
                "ts": now_iso(),
                "event": "verify_failed",
                "task_id": task_id,
                "verify_report": str(verify_path.relative_to(ROOT)),
                "iteration": iteration,
            },
            task_id=task_id,
        )
        return state, "verify_completion_failed", False

    set_task_state(task_id, "done", last_error=None, clear_claim=True)
    emit_event(
        {
            "ts": now_iso(),
            "event": "state_transition",
            "task_id": task_id,
            "from": "running",
            "to": "done",
            "reason": "verify_completion_passed",
            "iteration": iteration,
            "verify_report": str(verify_path.relative_to(ROOT)),
        },
        task_id=task_id,
    )

    done_task = get_task(task_id) or current
    _drift_check(done_task, iteration, config.drift_interval)
    return "done", "verify_completion_passed", True


def _check_stop(metrics: LoopMetrics, limits: StopLimits) -> str | None:
    if limits.max_iterations > 0 and metrics.iterations >= limits.max_iterations:
        return "max_iterations"
    if limits.max_tokens > 0 and metrics.token_estimate >= limits.max_tokens:
        return "max_tokens"
    runtime_minutes = (time.monotonic() - metrics.start_monotonic) / 60.0
    if limits.max_runtime_minutes > 0 and runtime_minutes >= limits.max_runtime_minutes:
        return "max_runtime_minutes"
    if limits.max_budget > 0 and metrics.budget_spend >= limits.max_budget:
        return "max_budget"
    return None


def run_loop(config: RunConfig) -> str:
    ensure_layout()

    metrics = LoopMetrics(start_monotonic=time.monotonic())
    emit_event({"ts": now_iso(), "event": "orchestrator_start", "config": asdict(config)})

    while True:
        stop_reason = _check_stop(metrics, config.stop)
        if stop_reason:
            emit_event({"ts": now_iso(), "event": "stop", "reason": stop_reason, "iterations": metrics.iterations})
            (ROOT / "runtime" / "last_stop_reason.json").write_text(
                json.dumps({"reason": stop_reason, "ts": now_iso(), "iterations": metrics.iterations}, indent=2),
                encoding="utf-8",
            )
            return stop_reason

        task = claim_next_task("orchestrator")
        if not task:
            # Nothing runnable and nothing running means queue complete.
            if not has_runnable_or_running_tasks():
                stop_reason = "queue_empty"
                emit_event({"ts": now_iso(), "event": "stop", "reason": stop_reason, "iterations": metrics.iterations})
                (ROOT / "runtime" / "last_stop_reason.json").write_text(
                    json.dumps({"reason": stop_reason, "ts": now_iso(), "iterations": metrics.iterations}, indent=2),
                    encoding="utf-8",
                )
                return stop_reason
            time.sleep(0.2)
            continue

        metrics.iterations += 1
        task_state, reason, verify_passed = process_task(task, config, metrics.iterations, metrics)
        append_progress(
            {
                "iteration": metrics.iterations,
                "ts": now_iso(),
                "task_id": task["task_id"],
                "result_state": task_state,
                "reason": reason,
                "verify_passed": verify_passed,
                "notes": f"token_estimate={metrics.token_estimate}",
            }
        )


def seed_from_file(seed_path: Path) -> None:
    payload = json.loads(seed_path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "tasks" in payload:
        tasks = payload["tasks"]
    elif isinstance(payload, list):
        tasks = payload
    elif isinstance(payload, dict):
        tasks = [payload]
    else:
        raise ValueError("seed file must contain a task object, task array, or {\"tasks\": [...]} payload")
    seed_tasks(tasks)
    emit_event(
        {
            "ts": now_iso(),
            "event": "seed",
            "source": str(seed_path),
            "count": len(tasks),
        }
    )


def default_config(
    workers: int,
    max_iterations: int,
    max_tokens: int,
    max_runtime_minutes: int,
    max_budget: float,
    agent_mode: str,
    agent_cmd: str,
    drift_interval: int = DEFAULT_DRIFT_INTERVAL,
) -> RunConfig:
    return RunConfig(
        workers=workers,
        agent_mode=agent_mode,
        agent_cmd=agent_cmd,
        drift_interval=drift_interval,
        stop=StopLimits(
            max_iterations=max_iterations,
            max_tokens=max_tokens,
            max_runtime_minutes=max_runtime_minutes,
            max_budget=max_budget,
        ),
    )
