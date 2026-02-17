from __future__ import annotations

import json
import shlex
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

from .checkpoint import (
    PHASE_COMPLETED,
    PHASE_EXECUTING,
    PHASE_FAILED,
    PHASE_IDLE,
    PHASE_PAUSED,
    rollback_current_phase,
    set_phase,
)
from .manifest import archive_manifest, load_manifest, save_manifest
from .orchestrator import build_options, run_loop
from .planner import approve_plan_draft, create_plan_draft, set_prompt
from .project import ProjectPaths
from .queue import list_tasks, load_queue, retry_task
from .report import build_report, write_report
from .review import run_review
from .utils import now_iso, run_command

PHASE_COMMANDS = {
    "IDLE": ["prompt <text>", "plan [text]", "status", "doctor", "exit"],
    "PROMPT_CAPTURED": ["plan", "state", "status", "exit"],
    "PLANNING": ["state", "status", "exit"],
    "PLAN_REVIEW": ["approve", "plan", "state", "exit"],
    "READY_TO_EXECUTE": ["start", "status", "exit"],
    "EXECUTING": ["status", "logs", "pause", "exit"],
    "PAUSED": ["resume", "status", "report", "exit"],
    "REVIEWING": ["state", "status", "exit"],
    "COMPLETED": ["report", "status", "prompt", "plan", "exit"],
    "FAILED": ["report", "retry <task_id>", "resume", "exit"],
}


def _prompt_string(paths: ProjectPaths, manifest: dict[str, Any]) -> str:
    phase = manifest.get("phase", PHASE_IDLE)
    parts = [paths.root.name, f"PHASE:{phase}"]
    if manifest.get("run_id"):
        parts.append(f"run:{manifest['run_id']}")
    if manifest.get("active_task_id"):
        parts.append(f"task:{manifest['active_task_id']}")
    if manifest.get("active_subtask_id"):
        parts.append(f"sub:{manifest['active_subtask_id']}")
    return "ralph[" + "][".join(parts) + "]> "


def _print_state(paths: ProjectPaths) -> None:
    manifest = load_manifest(paths)
    queue = load_queue(paths)
    tasks = queue.get("tasks", [])
    counts = Counter(task.get("state", "unknown") for task in tasks)

    print(f"project: {paths.root}")
    print(f"phase: {manifest.get('phase')}")
    print(f"run_id: {manifest.get('run_id')}")
    print(f"status: {manifest.get('status')}")
    print(f"prompt: {manifest.get('prompt')}")
    print(f"plan_path: {manifest.get('plan_path')}")
    print(f"active_task: {manifest.get('active_task_id')}")
    print(f"active_subtask: {manifest.get('active_subtask_id')}")
    print(f"paused_reason: {manifest.get('paused_reason')}")
    print("tasks:")
    for state in ["pending", "running", "done", "failed", "dead"]:
        print(f"  {state}: {counts.get(state, 0)}")


def _print_status(paths: ProjectPaths) -> None:
    queue = load_queue(paths)
    tasks = queue.get("tasks", [])
    counts = Counter(task.get("state", "unknown") for task in tasks)
    print("Task counts:")
    for state in ["pending", "running", "done", "failed", "dead"]:
        print(f"  {state}: {counts.get(state, 0)}")
    print("Tasks:")
    for task in sorted(tasks, key=lambda t: (-int(t.get("priority", 0)), t.get("task_id", ""))):
        print(
            f"- {task.get('task_id')} state={task.get('state')} retries={task.get('retries')}/{task.get('max_retries')}"
        )


def _print_help(phase: str) -> None:
    print("commands:")
    print("  help")
    print("  state")
    print("  prompt <text>")
    print("  plan [text]")
    print("  approve")
    print("  start [workers=2 agent_mode=mock]")
    print("  pause")
    print("  resume")
    print("  status")
    print("  logs [task_id] [lines=100]")
    print("  review [base=main]")
    print("  report [json=true]")
    print("  retry <task_id>")
    print("  doctor")
    print("  exit")
    print()
    print(f"phase={phase} suggested: {', '.join(PHASE_COMMANDS.get(phase, []))}")


def _parse_overrides(tokens: list[str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {
        "workers": None,
        "agent_mode": None,
        "agent_cmd": None,
        "drift_interval": None,
        "merge_mode": None,
        "max_iterations": None,
        "max_tokens": None,
        "max_runtime_minutes": None,
        "max_budget": None,
    }
    for token in tokens:
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key in {"workers", "drift_interval", "max_iterations", "max_tokens", "max_runtime_minutes"}:
            overrides[key] = int(value)
        elif key in {"max_budget"}:
            overrides[key] = float(value)
        elif key in {"agent_mode", "agent_cmd", "merge_mode"}:
            overrides[key] = value
    return overrides


def _execute_loop(paths: ProjectPaths, config: dict[str, Any], overrides: dict[str, Any]) -> int:
    manifest = load_manifest(paths)
    if not manifest.get("run_id"):
        manifest["run_id"] = now_iso().replace(":", "").replace("-", "").replace(".", "")
        manifest["status"] = "planned"
        if not manifest.get("prompt"):
            manifest["prompt"] = "shell seeded run"
        save_manifest(paths, manifest)

    tasks = list_tasks(paths)
    if not tasks:
        print("no tasks queued; run `plan` + `approve` first")
        return 1

    if manifest.get("status") == "plan_review" and not manifest.get("approved_at"):
        print("plan not approved; run `approve` first")
        return 1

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
        print("execution interrupted; phase-local rollback applied")
        print(json.dumps(rollback, indent=2, ensure_ascii=True))
        return 130

    manifest = load_manifest(paths)
    review_payload = None
    if stop_reason != "paused" and bool(config.get("review_enabled", True)):
        try:
            review_payload = run_review(
                paths,
                agent_cmd=options.agent_cmd,
                timeout_sec=int(config.get("review_timeout_sec", 300)),
            )
        except KeyboardInterrupt:
            rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
            manifest = load_manifest(paths)
            manifest["status"] = "paused"
            manifest["stop_reason"] = "keyboard_interrupt"
            manifest["ended_at"] = now_iso()
            save_manifest(paths, manifest)
            set_phase(paths, PHASE_PAUSED, paused_reason="keyboard_interrupt")
            print("review interrupted; phase-local rollback applied")
            print(json.dumps(rollback, indent=2, ensure_ascii=True))
            return 130

    tasks = list_tasks(paths)
    all_done = tasks and all(task.get("state") == "done" for task in tasks)
    review_ok = True
    if bool(config.get("review_required", True)):
        review_ok = bool(review_payload and review_payload.get("status") == "done")

    manifest = load_manifest(paths)
    manifest["ended_at"] = now_iso()
    manifest["stop_reason"] = stop_reason
    if stop_reason == "paused":
        manifest["status"] = "paused"
        set_phase(paths, PHASE_PAUSED, paused_reason="pause_requested")
    elif all_done and review_ok:
        manifest["status"] = "completed"
        set_phase(paths, PHASE_COMPLETED)
    else:
        manifest["status"] = "failed"
        set_phase(paths, PHASE_FAILED)
    save_manifest(paths, manifest)

    report = build_report(paths)
    report_json, report_md = write_report(paths, report)
    archive_manifest(paths, manifest.get("run_id") or "unknown")

    print(f"stop_reason={stop_reason}")
    print(f"status={manifest['status']}")
    print(f"report_json={report_json.relative_to(paths.root)}")
    print(f"report_md={report_md.relative_to(paths.root)}")
    if review_payload:
        print(f"review_status={review_payload.get('status')}")

    return 0 if manifest["status"] in {"completed", "paused"} else 1


def _doctor(paths: ProjectPaths) -> int:
    ok = True
    for binary in ["git", "codex", "uv"]:
        found = shutil.which(binary) is not None
        mark = "OK" if found else "FAIL"
        print(f"[{mark}] binary:{binary}: {shutil.which(binary) or 'not found'}")
        ok = ok and found

    in_git = run_command(["git", "rev-parse", "--is-inside-work-tree"], cwd=paths.root).returncode == 0
    print(f"[{'OK' if in_git else 'FAIL'}] git:repo: {paths.root}")
    ok = ok and in_git

    return 0 if ok else 1


def run_shell(paths: ProjectPaths, config: dict[str, Any], *, agent_cmd_override: str | None = None) -> int:
    print("Ralph Interactive Shell")
    print(f"project: {paths.root}")
    print("Type `help` for commands. Ctrl+C interrupts active phase and pauses with rollback.")

    if agent_cmd_override:
        config = dict(config)
        config["agent_cmd"] = agent_cmd_override

    while True:
        manifest = load_manifest(paths)
        phase = manifest.get("phase", PHASE_IDLE)

        try:
            line = input(_prompt_string(paths, manifest)).strip()
        except KeyboardInterrupt:
            print("\n(interrupt) current phase remains; type `exit` to leave shell")
            continue
        except EOFError:
            print()
            return 0

        if not line:
            print(f"suggested: {', '.join(PHASE_COMMANDS.get(phase, []))}")
            continue

        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            print(f"parse error: {exc}")
            continue

        command = tokens[0].lower()
        args = tokens[1:]

        try:
            if command in {"exit", "quit"}:
                return 0
            if command == "help":
                _print_help(phase)
                continue
            if command == "state":
                _print_state(paths)
                continue
            if command == "status":
                _print_status(paths)
                continue
            if command == "prompt":
                if not args:
                    print("usage: prompt <text>")
                    continue
                prompt_text = " ".join(args)
                set_prompt(paths, prompt_text)
                print("prompt updated")
                continue
            if command == "plan":
                skip_interactive = False
                filtered: list[str] = []
                for token in args:
                    if token in {"--skip-interactive", "skip=true", "skip=1"}:
                        skip_interactive = True
                    else:
                        filtered.append(token)
                prompt_text = " ".join(filtered).strip() if filtered else (manifest.get("prompt") or "")
                if not prompt_text:
                    print("no prompt set; use `prompt <text>` or `plan <text>`")
                    continue
                try:
                    draft = create_plan_draft(
                        paths,
                        prompt=prompt_text,
                        agent_cmd=str(config.get("agent_cmd", "codex")),
                        skip_interactive=skip_interactive,
                    )
                    print(f"plan draft ready: {draft['plan_rel_path']}")
                    print("review/edit plan file then run `approve`")
                except KeyboardInterrupt:
                    rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
                    print("planning interrupted; phase-local rollback applied")
                    print(json.dumps(rollback, indent=2, ensure_ascii=True))
                continue
            if command == "approve":
                approved = approve_plan_draft(paths, config)
                print(
                    f"approved run_id={approved['run_id']} task_id={approved['task_id']} plan={approved['plan_rel_path']}"
                )
                continue
            if command == "start":
                overrides = _parse_overrides(args)
                _execute_loop(paths, config, overrides)
                continue
            if command == "pause":
                paths.pause_request_file.parent.mkdir(parents=True, exist_ok=True)
                paths.pause_request_file.write_text(now_iso(), encoding="utf-8")
                set_phase(paths, PHASE_PAUSED, paused_reason="manual_pause_request", keep_active=True)
                print("pause requested")
                continue
            if command == "resume":
                overrides = _parse_overrides(args)
                _execute_loop(paths, config, overrides)
                continue
            if command == "logs":
                task_id = None
                lines = 80
                for token in args:
                    if token.startswith("lines="):
                        lines = int(token.split("=", 1)[1])
                    else:
                        task_id = token
                path = paths.orchestrator_log if not task_id else paths.task_logs_dir / f"{task_id}.jsonl"
                if not path.exists():
                    print(f"log file missing: {path}")
                    continue
                data = path.read_text(encoding="utf-8").splitlines()
                for row in data[-lines:]:
                    print(row)
                continue
            if command == "review":
                base = None
                for token in args:
                    if token.startswith("base="):
                        base = token.split("=", 1)[1]
                try:
                    payload = run_review(
                        paths,
                        agent_cmd=str(config.get("agent_cmd", "codex")),
                        base_branch=base,
                        timeout_sec=int(config.get("review_timeout_sec", 300)),
                    )
                except KeyboardInterrupt:
                    rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
                    print("review interrupted; phase-local rollback applied")
                    print(json.dumps(rollback, indent=2, ensure_ascii=True))
                    continue
                print(json.dumps(payload, indent=2, ensure_ascii=True))
                continue
            if command == "report":
                as_json = any(token in {"json", "json=true"} for token in args)
                report_payload = build_report(paths)
                if as_json:
                    print(json.dumps(report_payload, indent=2, ensure_ascii=True))
                else:
                    _, md_path = write_report(paths, report_payload)
                    print(md_path.relative_to(paths.root))
                    print(md_path.read_text(encoding="utf-8"))
                continue
            if command == "retry":
                if not args:
                    print("usage: retry <task_id>")
                    continue
                updated = retry_task(paths, args[0], int(config.get("max_debug_attempts", 2)))
                print(
                    f"task={updated['task_id']} state={updated['state']} debug_attempts={updated.get('debug_attempts')}"
                )
                continue
            if command == "doctor":
                _doctor(paths)
                continue

            print(f"unknown command: {command}")
            print(f"suggested: {', '.join(PHASE_COMMANDS.get(phase, []))}")
        except Exception as exc:
            print(f"error: {exc}")
