from __future__ import annotations

import argparse
import json
from collections import Counter, deque
from pathlib import Path

from config import DEFAULT_DRIFT_INTERVAL, ORCHESTRATOR_LOG, ROOT
from orchestrator import default_config, run_loop, seed_from_file
from queue_utils import load_queue


def cmd_seed(args: argparse.Namespace) -> int:
    seed_from_file(Path(args.from_file))
    print(f"seeded tasks from {args.from_file}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = default_config(
        workers=args.workers,
        max_iterations=args.max_iterations,
        max_tokens=args.max_tokens,
        max_runtime_minutes=args.max_runtime_minutes,
        max_budget=args.max_budget,
        agent_mode=args.agent_mode,
        agent_cmd=args.agent_cmd,
        drift_interval=args.drift_interval,
    )
    reason = run_loop(config)
    print(f"stop_reason={reason}")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    queue = load_queue()
    tasks = queue.get("tasks", [])
    counts = Counter(task.get("state", "unknown") for task in tasks)

    print("Task counts:")
    for state in ["pending", "running", "done", "failed", "dead"]:
        print(f"  {state}: {counts.get(state, 0)}")

    print("\nTasks:")
    ordered = sorted(
        tasks,
        key=lambda task: (
            -int(task.get("priority", 0)),
            str(task.get("updated_at", "")),
            str(task.get("task_id", "")),
        ),
    )
    for task in ordered:
        print(
            f"- {task.get('task_id')} state={task.get('state')} "
            f"retries={task.get('retries')}/{task.get('max_retries')} "
            f"claimed_by={task.get('claimed_by')}"
        )
    return 0


def cmd_tail_logs(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"log file not found: {path}")
        return 1

    lines = deque(maxlen=args.lines)
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            lines.append(line.rstrip("\n"))

    for line in lines:
        print(line)
    return 0


def cmd_stop_reason(_: argparse.Namespace) -> int:
    cached = ROOT / "runtime" / "last_stop_reason.json"
    if cached.exists():
        payload = json.loads(cached.read_text(encoding="utf-8"))
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        return 0

    if ORCHESTRATOR_LOG.exists():
        with ORCHESTRATOR_LOG.open("r", encoding="utf-8") as f:
            for line in reversed(f.readlines()):
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if payload.get("event") == "stop":
                    print(json.dumps(payload, indent=2, ensure_ascii=True))
                    return 0

    print("no stop reason recorded")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ralph loop orchestrator MVP")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="seed TASKS.json")
    p_seed.add_argument("--from", dest="from_file", required=True)
    p_seed.set_defaults(func=cmd_seed)

    p_run = sub.add_parser("run", help="start orchestrator loop")
    p_run.add_argument("--workers", type=int, default=1)
    p_run.add_argument("--max-iterations", type=int, default=20)
    p_run.add_argument("--max-tokens", type=int, default=0)
    p_run.add_argument("--max-runtime-minutes", type=int, default=30)
    p_run.add_argument("--max-budget", type=float, default=0.0)
    p_run.add_argument("--agent-mode", choices=["mock", "codex"], default="mock")
    p_run.add_argument("--agent-cmd", default="codex")
    p_run.add_argument("--drift-interval", type=int, default=DEFAULT_DRIFT_INTERVAL)
    p_run.set_defaults(func=cmd_run)

    p_status = sub.add_parser("status", help="print task status")
    p_status.set_defaults(func=cmd_status)

    p_tail = sub.add_parser("tail-logs", help="tail a log file")
    p_tail.add_argument("--file", required=True)
    p_tail.add_argument("--lines", type=int, default=50)
    p_tail.set_defaults(func=cmd_tail_logs)

    p_stop = sub.add_parser("stop-reason", help="show latest stop reason")
    p_stop.set_defaults(func=cmd_stop_reason)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
