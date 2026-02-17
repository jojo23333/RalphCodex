from __future__ import annotations

import json
import shlex
from collections import Counter
from typing import Any, Callable

from .checkpoint import PHASE_IDLE, PHASE_PAUSED, set_phase
from .execution_service import execute_run, format_execution_summary
from .planner import approve_plan, create_and_launch_plan, list_plan_items, reopen_and_launch_plan
from .plan_store import get_active_plan
from .project import ProjectPaths
from .queue import load_queue
from .report import build_report, write_report
from .review import run_review
from .utils import now_iso

try:  # pragma: no cover - optional UX dependency
    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.formatted_text import ANSI as PromptANSI

    HAS_PROMPT_TOOLKIT = True
except Exception:  # pragma: no cover
    PromptSession = None
    AutoSuggestFromHistory = None
    Completer = object
    Completion = None
    PromptANSI = None
    HAS_PROMPT_TOOLKIT = False


PHASE_COMMANDS = {
    "IDLE": ["/plan", "/status", "/review", "/help", "/exit"],
    "PROMPT_CAPTURED": ["/plan", "/execute", "/status", "/review", "/help", "/exit"],
    "PLANNING": ["/status", "/review", "/help", "/exit"],
    "PLAN_REVIEW": ["/plan", "/execute", "/status", "/review", "/help", "/exit"],
    "READY_TO_EXECUTE": ["/plan", "/execute", "/status", "/review", "/help", "/exit"],
    "EXECUTING": ["/pause", "/status", "/report", "/review", "/help", "/exit"],
    "PAUSED": ["/plan", "/resume", "/status", "/report", "/review", "/help", "/exit"],
    "REVIEWING": ["/plan", "/status", "/report", "/review", "/help", "/exit"],
    "COMPLETED": ["/plan", "/report", "/status", "/review", "/help", "/exit"],
    "FAILED": ["/plan", "/resume", "/report", "/status", "/review", "/help", "/exit"],
}

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "white": "\033[37m",
    "bright_black": "\033[90m",
    "bright_green": "\033[92m",
}

PHASE_COLORS = {
    "IDLE": "bright_black",
    "PROMPT_CAPTURED": "cyan",
    "PLANNING": "blue",
    "PLAN_REVIEW": "yellow",
    "READY_TO_EXECUTE": "green",
    "EXECUTING": "green",
    "PAUSED": "magenta",
    "REVIEWING": "blue",
    "COMPLETED": "bright_green",
    "FAILED": "red",
}


def _ansi(text: str, *styles: str) -> str:
    prefix = "".join(ANSI[s] for s in styles if s in ANSI)
    return f"{prefix}{text}{ANSI['reset']}"


def _phase_color(phase: str) -> str:
    return PHASE_COLORS.get(phase, "white")


def _header(title: str, color: str) -> str:
    return _ansi(f"== {title} ==", "bold", color)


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


def _parse_slash_command(line: str) -> tuple[str, list[str]]:
    if not line.startswith("/"):
        return "", []
    tokens = shlex.split(line[1:])
    if not tokens:
        return "", []
    return tokens[0].lower(), tokens[1:]


def _available_commands(paths: ProjectPaths, phase: str) -> list[str]:
    commands = set(PHASE_COMMANDS.get(phase, ["/help"]))
    if "/plan" in commands:
        commands.add("/plan list")
        for plan in list_plan_items(paths)[:50]:
            plan_id = str(plan.get("plan_id", "")).strip()
            name = str(plan.get("name", "")).strip()
            if plan_id:
                commands.add(f"/plan {plan_id}")
            if name:
                commands.add(f"/plan {name}")
    return sorted(commands)


def _command_allowed(phase: str, command: str) -> bool:
    if command in {"help", "status", "exit", "quit"}:
        return True
    return f"/{command}" in PHASE_COMMANDS.get(phase, [])


def _build_prompt(paths: ProjectPaths, manifest: dict[str, Any]) -> str:
    phase = str(manifest.get("phase", PHASE_IDLE))
    active_plan = str(manifest.get("active_plan_id") or "-")
    parts = [
        _ansi("ralph", "bold", "white"),
        _ansi(paths.root.name, "dim"),
        _ansi(f"<{phase}>", _phase_color(phase)),
        _ansi(f"<plan:{active_plan}>", "cyan"),
    ]
    if manifest.get("active_task_id"):
        parts.append(_ansi(f"task={manifest['active_task_id']}", "yellow"))
    return " ".join(parts) + "\n" + _ansi("> ", "bold", "white")


def _print_hints(paths: ProjectPaths, phase: str) -> None:
    print(_header(f"Phase {phase}", _phase_color(phase)))
    print("Available now: " + ", ".join(_available_commands(paths, phase)))


def _print_help(paths: ProjectPaths, phase: str) -> None:
    print(_header("Commands", "cyan"))
    rows = [
        ("/plan", "create a new plan and launch native codex planning (--search)"),
        ("/plan list", "list plans"),
        ("/plan <id|name>", "open existing plan and relaunch native planning"),
        ("/execute [k=v]", "approve active plan if needed and execute loop"),
        ("/pause", "request pause"),
        ("/resume [k=v]", "resume execution"),
        ("/status", "show queue/task/plan status"),
        ("/report [json]", "show run report"),
        ("/review [base=main]", "run careful diff review gate"),
        ("/help", "show help"),
        ("/exit", "leave shell"),
    ]
    for command, meaning in rows:
        print(f"  {_ansi(command, 'cyan'):<24} {meaning}")
    _print_hints(paths, phase)


def _print_plans(paths: ProjectPaths) -> None:
    active = get_active_plan(paths)
    active_id = active.get("plan_id") if active else None
    plans = list_plan_items(paths)
    print(_header("Plans", "cyan"))
    if not plans:
        print("(no plans)")
        return
    for plan in plans:
        mark = "*" if plan.get("plan_id") == active_id else " "
        print(
            f"{mark} {plan.get('plan_id')} name={plan.get('name')} status={plan.get('status')} "
            f"updated={plan.get('updated_at')} task={plan.get('task_id')}"
        )


def _print_status(paths: ProjectPaths) -> None:
    manifest = load_queue(paths)
    tasks = manifest.get("tasks", [])
    counts = Counter(task.get("state", "unknown") for task in tasks)
    active_plan = get_active_plan(paths)

    print(_header("Run Status", "cyan"))
    if active_plan:
        print(
            f"active_plan: {active_plan.get('plan_id')} name={active_plan.get('name')} "
            f"status={active_plan.get('status')}"
        )
    else:
        print("active_plan: None")

    print(_header("Task Counts", "cyan"))
    for state in ["pending", "running", "done", "failed", "dead"]:
        print(f"{state:>8}: {counts.get(state, 0)}")

    print(_header("Tasks", "cyan"))
    for task in sorted(tasks, key=lambda t: (-int(t.get("priority", 0)), t.get("task_id", ""))):
        retries = f"{task.get('retries', 0)}/{task.get('max_retries', 0)}"
        print(
            f"- {task.get('task_id')} state={task.get('state')} retries={retries} "
            f"plan={task.get('plan_id')}"
        )
    if not tasks:
        print("(no tasks queued)")


if HAS_PROMPT_TOOLKIT:  # pragma: no branch
    class _SlashCompleter(Completer):
        def __init__(self, callback: Callable[[], list[str]]) -> None:
            self._callback = callback

        def get_completions(self, document, complete_event):  # type: ignore[override]
            text = document.text_before_cursor
            if not text.startswith("/"):
                return
            lowered = text.lower()
            for candidate in self._callback():
                if candidate.lower().startswith(lowered):
                    yield Completion(candidate, start_position=-len(text))


def _read_input(
    *,
    prompt_text: str,
    fallback: Callable[[str], str],
    session,
    completer,
    toolbar,
) -> str:
    if session is None:
        return fallback(prompt_text)
    return session.prompt(
        PromptANSI(prompt_text),
        completer=completer,
        complete_while_typing=True,
        auto_suggest=AutoSuggestFromHistory(),
        bottom_toolbar=toolbar,
    )


def run_shell(paths: ProjectPaths, config: dict[str, Any], *, agent_cmd_override: str | None = None) -> int:
    print(_header("Ralph Interactive Shell", "cyan"))
    print(f"project: {paths.root}")
    print("Type `/` to see command hints. Use /help for details.")
    if not HAS_PROMPT_TOOLKIT:
        print(_ansi("prompt-toolkit not installed; using enter-time command hints.", "yellow"))

    if agent_cmd_override:
        config = dict(config)
        config["agent_cmd"] = agent_cmd_override

    session = PromptSession() if HAS_PROMPT_TOOLKIT else None
    completer = _SlashCompleter(lambda: _available_commands(paths, phase)) if HAS_PROMPT_TOOLKIT else None

    while True:
        from .manifest import load_manifest  # local import to avoid cycles

        manifest = load_manifest(paths)
        phase = str(manifest.get("phase", PHASE_IDLE))
        prompt = _build_prompt(paths, manifest)

        def _toolbar() -> str:
            cmds = ", ".join(_available_commands(paths, phase)[:8])
            return f"phase={phase} | {cmds}"

        try:
            line = _read_input(
                prompt_text=prompt,
                fallback=input,
                session=session,
                completer=completer,
                toolbar=_toolbar if HAS_PROMPT_TOOLKIT else None,
            ).strip()
        except KeyboardInterrupt:
            print(_ansi("Input interrupted. Shell state unchanged.", "yellow"))
            continue
        except EOFError:
            print()
            return 0

        if not line:
            _print_hints(paths, phase)
            continue

        if not line.startswith("/"):
            print(_ansi("Slash commands only. Try `/plan` or `/help`.", "yellow"))
            continue

        try:
            command, args = _parse_slash_command(line)
        except ValueError as exc:
            print(_ansi(f"Command parse error: {exc}", "red"))
            continue

        if not command:
            _print_hints(paths, phase)
            continue
        if not _command_allowed(phase, command):
            print(_ansi(f"/{command} is not available in phase {phase}.", "red"))
            _print_hints(paths, phase)
            continue

        try:
            if command in {"exit", "quit"}:
                return 0

            if command == "help":
                _print_help(paths, phase)
                continue

            if command == "status":
                _print_status(paths)
                continue

            if command == "plan":
                skip_interactive = any(token in {"--skip-interactive", "skip=true", "skip=1"} for token in args)
                filtered = [token for token in args if token not in {"--skip-interactive", "skip=true", "skip=1"}]
                if filtered and filtered[0] == "list":
                    _print_plans(paths)
                    continue

                agent_cmd = str(config.get("agent_cmd", "codex"))
                if filtered:
                    plan_ref = " ".join(filtered)
                    opened = reopen_and_launch_plan(
                        paths,
                        plan_ref=plan_ref,
                        agent_cmd=agent_cmd,
                        skip_interactive=skip_interactive,
                    )
                    print(_ansi(f"Opened plan: {opened['plan_id']} ({opened['name']})", "yellow"))
                    continue

                created = create_and_launch_plan(
                    paths,
                    objective="",
                    agent_cmd=agent_cmd,
                    skip_interactive=skip_interactive,
                )
                print(_ansi(f"Created plan: {created['plan_id']} ({created['name']})", "green"))
                continue

            if command == "execute":
                active_plan = get_active_plan(paths)
                if active_plan and active_plan.get("status") in {"draft", "planning", "plan_review", "failed", "paused"}:
                    approved = approve_plan(paths, config, str(active_plan["plan_id"]))
                    print(_ansi(f"Plan approved: {approved['plan_id']} task={approved['task_id']}", "green"))
                overrides = _parse_overrides(args)
                summary = execute_run(paths, config, overrides)
                print(format_execution_summary(summary))
                if summary.get("rollback") is not None:
                    print(json.dumps(summary["rollback"], indent=2, ensure_ascii=True))
                continue

            if command == "pause":
                paths.pause_request_file.parent.mkdir(parents=True, exist_ok=True)
                paths.pause_request_file.write_text(now_iso(), encoding="utf-8")
                set_phase(paths, PHASE_PAUSED, paused_reason="manual_pause_request", keep_active=True)
                print(_ansi("Pause requested.", "magenta"))
                continue

            if command == "resume":
                overrides = _parse_overrides(args)
                summary = execute_run(paths, config, overrides)
                print(format_execution_summary(summary))
                if summary.get("rollback") is not None:
                    print(json.dumps(summary["rollback"], indent=2, ensure_ascii=True))
                continue

            if command == "review":
                base = None
                for token in args:
                    if token.startswith("base="):
                        base = token.split("=", 1)[1]
                payload = run_review(
                    paths,
                    agent_cmd=str(config.get("agent_cmd", "codex")),
                    base_branch=base,
                    timeout_sec=int(config.get("review_timeout_sec", 300)),
                )
                print(json.dumps(payload, indent=2, ensure_ascii=True))
                continue

            if command == "report":
                as_json = any(token in {"json", "json=true"} for token in args)
                payload = build_report(paths)
                if as_json:
                    print(json.dumps(payload, indent=2, ensure_ascii=True))
                else:
                    _, md_path = write_report(paths, payload)
                    print(_ansi(f"report: {md_path.relative_to(paths.root)}", "green"))
                    print(md_path.read_text(encoding="utf-8"))
                continue

            print(_ansi(f"Unknown command: /{command}", "red"))
            _print_hints(paths, phase)
        except KeyboardInterrupt:
            print(_ansi("Interrupted active command.", "yellow"))
        except Exception as exc:
            print(_ansi(f"error: {exc}", "red"))
