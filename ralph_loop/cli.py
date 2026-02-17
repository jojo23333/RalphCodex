from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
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
from .planner import approve_plan_draft, run_interactive_plan
from .project import discover_project_paths, init_project, is_git_repo, load_config
from .queue import list_tasks, load_queue, retry_task, seed_tasks
from .report import build_report, write_report
from .review import run_review
from .shell import run_shell
from .utils import now_iso, run_command


def _require_project() -> tuple[Any, dict[str, Any]]:
    paths = discover_project_paths()
    config = load_config(paths)
    return paths, config


def cmd_init(args: argparse.Namespace) -> int:
    paths = init_project(
        Path(args.path).resolve() if args.path else None,
        git_required=args.git_required,
        force=args.force,
    )
    print(f"Initialized Ralph project at {paths.root}")
    print("Next steps:")
    print("  ralph plan \"your objective\"")
    print("  ralph start")
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    return run_shell(paths, config, agent_cmd_override=args.agent_cmd)


def _print_status(paths, queue: dict[str, Any]) -> None:
    tasks = queue.get("tasks", [])
    counts = Counter(task.get("state", "unknown") for task in tasks)

    print(f"Project: {paths.root}")
    print("Task counts:")
    for state in ["pending", "running", "done", "failed", "dead"]:
        print(f"  {state}: {counts.get(state, 0)}")

    print("\nTasks:")
    for task in sorted(tasks, key=lambda x: (-int(x.get("priority", 0)), x.get("task_id", ""))):
        subtasks = task.get("subtasks", [])
        sub_counts = Counter(sub.get("state", "pending") for sub in subtasks)
        print(
            f"- {task.get('task_id')} state={task.get('state')} retries={task.get('retries')}/{task.get('max_retries')}"
        )
        if subtasks:
            print(
                "  subtasks: "
                f"pending={sub_counts.get('pending', 0)} "
                f"running={sub_counts.get('running', 0)} "
                f"done={sub_counts.get('done', 0)} "
                f"dead={sub_counts.get('dead', 0)}"
            )


def cmd_status(args: argparse.Namespace) -> int:
    paths, _ = _require_project()

    if args.watch:
        try:
            while True:
                print("\033[2J\033[H", end="")
                _print_status(paths, load_queue(paths))
                print(f"\nRefreshed: {now_iso()} (Ctrl+C to stop)")
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0
    else:
        _print_status(paths, load_queue(paths))
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    paths, _ = _require_project()
    if args.task:
        log_path = paths.task_logs_dir / f"{args.task}.jsonl"
    else:
        log_path = paths.orchestrator_log

    if not log_path.exists():
        print(f"log file not found: {log_path}")
        return 1

    if not args.follow:
        lines = log_path.read_text(encoding="utf-8").splitlines()
        for line in lines[-args.lines :]:
            print(line)
        return 0

    with log_path.open("r", encoding="utf-8") as f:
        for line in f.readlines()[-args.lines :]:
            print(line.rstrip("\n"))
        while True:
            line = f.readline()
            if line:
                print(line.rstrip("\n"))
            else:
                time.sleep(0.3)


def cmd_plan(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    try:
        result = run_interactive_plan(
            paths,
            prompt=args.prompt,
            agent_cmd=args.agent_cmd or str(config.get("agent_cmd", "codex")),
            config=config,
            auto_approve=args.yes,
            skip_interactive=args.skip_interactive,
        )
    except KeyboardInterrupt:
        rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
        print("planning interrupted; phase-local rollback applied")
        print(json.dumps(rollback, indent=2, ensure_ascii=True))
        return 130
    print(f"Planned run_id={result['run_id']} plan={result['plan_rel_path']} task_id={result['task_id']}")
    return 0


def cmd_approve(_: argparse.Namespace) -> int:
    paths, config = _require_project()
    approved = approve_plan_draft(paths, config)
    print(
        f"Approved run_id={approved['run_id']} task_id={approved['task_id']} plan={approved['plan_rel_path']}"
    )
    return 0


def cmd_pause(_: argparse.Namespace) -> int:
    paths, _ = _require_project()
    paths.pause_request_file.parent.mkdir(parents=True, exist_ok=True)
    paths.pause_request_file.write_text(now_iso(), encoding="utf-8")
    set_phase(paths, PHASE_PAUSED, paused_reason="manual_pause_request", keep_active=True)
    print("pause requested")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    return _execute_start(paths, config, args)


def _execute_start(paths, config: dict[str, Any], args: argparse.Namespace) -> int:
    manifest = load_manifest(paths)
    if not manifest.get("run_id"):
        manifest["run_id"] = now_iso().replace(":", "").replace("-", "").replace(".", "")
        manifest["status"] = "planned"
        if not manifest.get("prompt"):
            manifest["prompt"] = "seeded task run"
        save_manifest(paths, manifest)

    tasks = list_tasks(paths)
    if not tasks:
        raise RuntimeError("No tasks queued. Run `plan` + `approve`, or `seed` first.")

    if manifest.get("status") == "plan_review" and not manifest.get("approved_at"):
        raise RuntimeError("Plan is not approved. Run `approve` before `start`.")

    options = build_options(
        config,
        {
            "workers": args.workers,
            "agent_mode": args.agent_mode,
            "agent_cmd": args.agent_cmd,
            "drift_interval": args.drift_interval,
            "merge_mode": args.merge_mode,
            "max_iterations": args.max_iterations,
            "max_tokens": args.max_tokens,
            "max_runtime_minutes": args.max_runtime_minutes,
            "max_budget": args.max_budget,
        },
    )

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
        set_phase(paths, PHASE_REVIEWING)
        review_payload = run_review(
            paths,
            agent_cmd=options.agent_cmd,
            base_branch=args.review_base,
            timeout_sec=int(config.get("review_timeout_sec", 300)),
        )
        manifest = load_manifest(paths)

    tasks = list_tasks(paths)
    all_done = tasks and all(task.get("state") == "done" for task in tasks)
    review_ok = True
    if bool(config.get("review_required", True)):
        review_ok = bool(review_payload and review_payload.get("status") == "done")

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

    if manifest["status"] in {"completed", "paused"}:
        return 0
    return 1


def cmd_start(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    return _execute_start(paths, config, args)


def cmd_run(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    try:
        run_interactive_plan(
            paths,
            prompt=args.prompt,
            agent_cmd=args.agent_cmd or str(config.get("agent_cmd", "codex")),
            config=config,
            auto_approve=args.yes,
            skip_interactive=args.skip_interactive,
        )
    except KeyboardInterrupt:
        rollback = rollback_current_phase(paths, reason="keyboard_interrupt")
        print("planning interrupted; phase-local rollback applied")
        print(json.dumps(rollback, indent=2, ensure_ascii=True))
        return 130
    return _execute_start(paths, config, args)


def cmd_report(args: argparse.Namespace) -> int:
    paths, _ = _require_project()
    payload = build_report(paths)
    if args.task:
        payload["task_results"] = [t for t in payload.get("task_results", []) if t.get("task_id") == args.task]

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        return 0

    _, md_path = write_report(paths, payload)
    print(md_path.relative_to(paths.root))
    print(md_path.read_text(encoding="utf-8"))
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    updated = retry_task(paths, args.task_id, int(config.get("max_debug_attempts", 2)))
    print(
        f"task={updated['task_id']} state={updated['state']} debug_attempts={updated.get('debug_attempts')} retries={updated.get('retries')}"
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    paths, config = _require_project()
    agent_cmd = args.agent_cmd or str(config.get("agent_cmd", "codex"))
    payload = run_review(
        paths,
        agent_cmd=agent_cmd,
        base_branch=args.base,
        timeout_sec=int(config.get("review_timeout_sec", 300)),
    )
    print(json.dumps(payload, indent=2, ensure_ascii=True))
    return 0 if payload.get("status") == "done" else 1


def cmd_doctor(_: argparse.Namespace) -> int:
    ok = True
    checks: list[tuple[str, bool, str]] = []

    for binary in ["git", "codex", "uv"]:
        found = shutil.which(binary) is not None
        checks.append((f"binary:{binary}", found, shutil.which(binary) or "not found"))
        ok = ok and found

    try:
        paths = discover_project_paths()
        checks.append(("project:.ralph", True, str(paths.state_dir)))
    except FileNotFoundError:
        checks.append(("project:.ralph", False, "run `ralph init`"))
        ok = False
        paths = None

    if paths:
        in_git = is_git_repo(paths.root)
        checks.append(("git:repo", in_git, str(paths.root)))
        ok = ok and in_git

        for rel in ["schemas/child_result.schema.json", "TASKS.json", "config.toml"]:
            path = paths.state_dir / rel
            exists = path.exists()
            checks.append((f"file:{rel}", exists, str(path)))
            ok = ok and exists

        status = run_command(["git", "status", "--porcelain"], cwd=paths.root)
        if status.returncode == 0:
            clean = not bool(status.stdout.strip())
            checks.append(("git:clean_worktree", clean, "clean" if clean else "has changes"))
            ok = ok and clean

    for name, passed, detail in checks:
        mark = "OK" if passed else "FAIL"
        print(f"[{mark}] {name}: {detail}")

    return 0 if ok else 1


def cmd_seed(args: argparse.Namespace) -> int:
    paths, _ = _require_project()
    payload = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
    tasks = payload.get("tasks", payload)
    if isinstance(tasks, dict):
        tasks = [tasks]
    if not isinstance(tasks, list):
        raise ValueError("seed payload must be list, task object, or {'tasks': [...]} format")
    seed_tasks(paths, tasks)
    print(f"Seeded {len(tasks)} tasks")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ralph: Codex meta-wrapper orchestrator")
    sub = parser.add_subparsers(dest="command", required=False)

    p_init = sub.add_parser("init", help="initialize .ralph state in current project")
    p_init.add_argument("--path", default=".")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--git-required", action=argparse.BooleanOptionalAction, default=True)
    p_init.set_defaults(func=cmd_init)

    p_plan = sub.add_parser("plan", help="run interactive planning session and create queued task")
    p_plan.add_argument("prompt")
    p_plan.add_argument("--agent-cmd")
    p_plan.add_argument("-y", "--yes", action="store_true", help="auto approve generated plan")
    p_plan.add_argument("--skip-interactive", action="store_true", help="skip launching codex interactive session")
    p_plan.set_defaults(func=cmd_plan)

    p_approve = sub.add_parser("approve", help="approve latest plan draft and seed queue")
    p_approve.set_defaults(func=cmd_approve)

    p_common = {
        "workers": ("--workers", {"type": int}),
        "agent_mode": ("--agent-mode", {"choices": ["codex", "mock"]}),
        "agent_cmd": ("--agent-cmd", {}),
        "drift_interval": ("--drift-interval", {"type": int}),
        "merge_mode": ("--merge-mode", {"choices": ["squash", "cherry-pick", "ff-only"]}),
        "max_iterations": ("--max-iterations", {"type": int}),
        "max_tokens": ("--max-tokens", {"type": int}),
        "max_runtime_minutes": ("--max-runtime-minutes", {"type": int}),
        "max_budget": ("--max-budget", {"type": float}),
        "review_base": ("--review-base", {}),
    }

    p_start = sub.add_parser("start", help="start loop execution for current planned run")
    for _, (flag, kwargs) in p_common.items():
        p_start.add_argument(flag, **kwargs)
    p_start.set_defaults(func=cmd_start)

    p_run = sub.add_parser("run", help="plan interactively then start loop")
    p_run.add_argument("prompt")
    p_run.add_argument("-y", "--yes", action="store_true", help="auto approve generated plan")
    p_run.add_argument("--skip-interactive", action="store_true")
    for _, (flag, kwargs) in p_common.items():
        p_run.add_argument(flag, **kwargs)
    p_run.set_defaults(func=cmd_run)

    p_resume = sub.add_parser("resume", help="resume execution from paused state")
    for _, (flag, kwargs) in p_common.items():
        p_resume.add_argument(flag, **kwargs)
    p_resume.set_defaults(func=cmd_resume)

    p_pause = sub.add_parser("pause", help="request pause for current execution")
    p_pause.set_defaults(func=cmd_pause)

    p_shell = sub.add_parser("shell", help="launch interactive Ralph shell")
    p_shell.add_argument("--agent-cmd")
    p_shell.set_defaults(func=cmd_shell)

    p_status = sub.add_parser("status", help="show queue and subagent status")
    p_status.add_argument("--watch", action="store_true")
    p_status.add_argument("--interval", type=float, default=1.0)
    p_status.set_defaults(func=cmd_status)

    p_logs = sub.add_parser("logs", help="view orchestrator/task logs")
    p_logs.add_argument("--task", help="task id for task-specific log")
    p_logs.add_argument("--lines", type=int, default=100)
    p_logs.add_argument("--follow", action="store_true")
    p_logs.set_defaults(func=cmd_logs)

    p_report = sub.add_parser("report", help="generate or show run report")
    p_report.add_argument("--task")
    p_report.add_argument("--json", action="store_true")
    p_report.set_defaults(func=cmd_report)

    p_retry = sub.add_parser("retry", help="reset a failed/dead task for debug retry")
    p_retry.add_argument("task_id")
    p_retry.set_defaults(func=cmd_retry)

    p_review = sub.add_parser("review", help="run careful review gate manually")
    p_review.add_argument("--base")
    p_review.add_argument("--agent-cmd")
    p_review.set_defaults(func=cmd_review)

    p_doctor = sub.add_parser("doctor", help="check project/tooling health")
    p_doctor.set_defaults(func=cmd_doctor)

    p_seed = sub.add_parser("seed", help="seed tasks directly (debug)")
    p_seed.add_argument("--from", dest="from_file", required=True)
    p_seed.set_defaults(func=cmd_seed)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if getattr(args, "command", None) is None:
            args = argparse.Namespace(agent_cmd=None)
            return cmd_shell(args)
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
