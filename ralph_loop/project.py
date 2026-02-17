from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .utils import atomic_write_json, now_iso, run_command


DEFAULT_CONFIG = {
    "workers": 1,
    "agent_mode": "codex",
    "agent_cmd": "codex",
    "drift_interval": 5,
    "merge_mode": "squash",
    "commit_required": True,
    "preserve_failed_worktrees": True,
    "max_iterations": 100,
    "max_tokens": 0,
    "max_runtime_minutes": 60,
    "max_budget": 0.0,
    "review_enabled": True,
    "review_required": True,
    "review_timeout_sec": 300,
    "max_debug_attempts": 2,
    "max_retries": 2,
    "monitor_refresh_sec": 1.0,
}


DEFAULT_AGENTS = """# AGENTS

- Throughput first, deterministic transitions.
- State lives in .ralph files and git history.
- Child sessions are fresh each iteration with minimal context packs.
- Task is done only if objective verification passes.
- Child result must match child_result schema exactly.
"""

DEFAULT_GUARDRAILS = """# GUARDRAILS

- Never mark done from model self-claims alone.
- Retry with explicit reason only.
- Move to dead when retries exhausted.
- Preserve deterministic state transitions in logs.
"""

DEFAULT_PROGRESS = "# PROGRESS\n\n"
STATE_GITIGNORE = """# Ralph runtime state
context_packs/
logs/
reports/
runtime/worktrees/
runtime/last_stop_reason.json
runtime/checkpoints/
"""


@dataclass(slots=True)
class ProjectPaths:
    root: Path

    @property
    def state_dir(self) -> Path:
        return self.root / ".ralph"

    @property
    def config_file(self) -> Path:
        return self.state_dir / "config.toml"

    @property
    def agents_file(self) -> Path:
        return self.state_dir / "AGENTS.md"

    @property
    def guardrails_file(self) -> Path:
        return self.state_dir / "GUARDRAILS.md"

    @property
    def progress_file(self) -> Path:
        return self.state_dir / "PROGRESS.md"

    @property
    def tasks_file(self) -> Path:
        return self.state_dir / "TASKS.json"

    @property
    def tasks_lock_file(self) -> Path:
        return self.state_dir / "TASKS.lock"

    @property
    def schemas_dir(self) -> Path:
        return self.state_dir / "schemas"

    @property
    def plans_dir(self) -> Path:
        return self.state_dir / "plans"

    @property
    def plans_index_file(self) -> Path:
        return self.plans_dir / "plans.json"

    @property
    def plans_lock_file(self) -> Path:
        return self.plans_dir / "plans.lock"

    @property
    def context_packs_dir(self) -> Path:
        return self.state_dir / "context_packs"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def task_logs_dir(self) -> Path:
        return self.logs_dir / "tasks"

    @property
    def worker_logs_dir(self) -> Path:
        return self.logs_dir / "workers"

    @property
    def verify_logs_dir(self) -> Path:
        return self.logs_dir / "verify"

    @property
    def orchestrator_log(self) -> Path:
        return self.logs_dir / "orchestrator.jsonl"

    @property
    def reports_dir(self) -> Path:
        return self.state_dir / "reports"

    @property
    def runtime_dir(self) -> Path:
        return self.state_dir / "runtime"

    @property
    def worktrees_dir(self) -> Path:
        return self.runtime_dir / "worktrees"

    @property
    def plan_worktrees_dir(self) -> Path:
        return self.worktrees_dir / "plans"

    @property
    def pids_dir(self) -> Path:
        return self.runtime_dir / "pids"

    @property
    def checkpoints_dir(self) -> Path:
        return self.runtime_dir / "checkpoints"

    @property
    def run_manifest(self) -> Path:
        return self.runtime_dir / "run_manifest.json"

    @property
    def stop_reason_file(self) -> Path:
        return self.runtime_dir / "last_stop_reason.json"

    @property
    def pause_request_file(self) -> Path:
        return self.runtime_dir / "pause.request"


def discover_project_paths(start: Path | None = None) -> ProjectPaths:
    current = (start or Path.cwd()).resolve()
    for path in [current, *current.parents]:
        if (path / ".ralph").exists():
            return ProjectPaths(path)
    raise FileNotFoundError("No .ralph directory found. Run `ralph init` in your project.")


def infer_init_root(start: Path | None = None) -> Path:
    cwd = (start or Path.cwd()).resolve()
    if start is not None:
        return cwd
    probe = run_command(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
    if probe.returncode == 0:
        return Path(probe.stdout.strip()).resolve()
    return cwd


def is_git_repo(root: Path) -> bool:
    probe = run_command(["git", "rev-parse", "--show-toplevel"], cwd=root)
    if probe.returncode != 0:
        return False
    try:
        top = Path(probe.stdout.strip()).resolve()
    except Exception:
        return False
    return top == root.resolve()


def ensure_git_repo(root: Path) -> None:
    if is_git_repo(root):
        return
    run_command(["git", "init"], cwd=root, check=True)


def ensure_initial_commit(root: Path) -> None:
    has_head = run_command(["git", "rev-parse", "--verify", "HEAD"], cwd=root).returncode == 0
    if has_head:
        return
    run_command(["git", "add", "-A"], cwd=root, check=True)
    run_command(
        [
            "git",
            "-c",
            "user.name=ralph",
            "-c",
            "user.email=ralph@local",
            "commit",
            "--allow-empty",
            "-m",
            "ralph: bootstrap initial commit",
        ],
        cwd=root,
        check=True,
    )


def _write_default_config(path: Path) -> None:
    lines = [
        "# Ralph project config",
        f"workers = {DEFAULT_CONFIG['workers']}",
        f"agent_mode = \"{DEFAULT_CONFIG['agent_mode']}\"",
        f"agent_cmd = \"{DEFAULT_CONFIG['agent_cmd']}\"",
        f"drift_interval = {DEFAULT_CONFIG['drift_interval']}",
        f"merge_mode = \"{DEFAULT_CONFIG['merge_mode']}\"",
        f"commit_required = {str(DEFAULT_CONFIG['commit_required']).lower()}",
        f"preserve_failed_worktrees = {str(DEFAULT_CONFIG['preserve_failed_worktrees']).lower()}",
        f"max_iterations = {DEFAULT_CONFIG['max_iterations']}",
        f"max_tokens = {DEFAULT_CONFIG['max_tokens']}",
        f"max_runtime_minutes = {DEFAULT_CONFIG['max_runtime_minutes']}",
        f"max_budget = {DEFAULT_CONFIG['max_budget']}",
        f"review_enabled = {str(DEFAULT_CONFIG['review_enabled']).lower()}",
        f"review_required = {str(DEFAULT_CONFIG['review_required']).lower()}",
        f"review_timeout_sec = {DEFAULT_CONFIG['review_timeout_sec']}",
        f"max_debug_attempts = {DEFAULT_CONFIG['max_debug_attempts']}",
        f"max_retries = {DEFAULT_CONFIG['max_retries']}",
        f"monitor_refresh_sec = {DEFAULT_CONFIG['monitor_refresh_sec']}",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def init_project(start: Path | None = None, *, git_required: bool = True, force: bool = False) -> ProjectPaths:
    root = infer_init_root(start)
    paths = ProjectPaths(root)

    if git_required:
        ensure_git_repo(root)

    dirs = [
        paths.state_dir,
        paths.schemas_dir,
        paths.plans_dir,
        paths.context_packs_dir,
        paths.logs_dir,
        paths.task_logs_dir,
        paths.worker_logs_dir,
        paths.verify_logs_dir,
        paths.reports_dir,
        paths.runtime_dir,
        paths.worktrees_dir,
        paths.plan_worktrees_dir,
        paths.pids_dir,
        paths.checkpoints_dir,
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)

    if force or not paths.config_file.exists():
        _write_default_config(paths.config_file)
    if force or not paths.agents_file.exists():
        paths.agents_file.write_text(DEFAULT_AGENTS, encoding="utf-8")
    if force or not paths.guardrails_file.exists():
        paths.guardrails_file.write_text(DEFAULT_GUARDRAILS, encoding="utf-8")
    if force or not paths.progress_file.exists():
        paths.progress_file.write_text(DEFAULT_PROGRESS, encoding="utf-8")
    state_gitignore = paths.state_dir / ".gitignore"
    if force or not state_gitignore.exists():
        state_gitignore.write_text(STATE_GITIGNORE, encoding="utf-8")

    if force or not paths.tasks_file.exists():
        atomic_write_json(
            paths.tasks_file,
            {
                "meta": {"version": 1, "updated_at": now_iso()},
                "tasks": [],
            },
        )

    if force or not paths.plans_index_file.exists():
        atomic_write_json(
            paths.plans_index_file,
            {
                "meta": {"version": 1, "updated_at": now_iso()},
                "active_plan_id": None,
                "plans": [],
            },
        )

    schema_src_dir = Path(__file__).resolve().parent / "schemas"
    for src in schema_src_dir.glob("*.json"):
        dst = paths.schemas_dir / src.name
        if force or not dst.exists():
            shutil.copy2(src, dst)

    if force or not paths.run_manifest.exists():
        atomic_write_json(
            paths.run_manifest,
            {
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
            },
        )

    root_gitignore = root / ".gitignore"
    if root_gitignore.exists():
        content = root_gitignore.read_text(encoding="utf-8")
        if ".ralph/" not in content:
            with root_gitignore.open("a", encoding="utf-8") as f:
                if not content.endswith("\n"):
                    f.write("\n")
                f.write(".ralph/\n")
    else:
        root_gitignore.write_text(".ralph/\n", encoding="utf-8")

    if git_required:
        ensure_initial_commit(root)

    return paths


def load_config(paths: ProjectPaths) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if not paths.config_file.exists():
        return config
    parsed = tomllib.loads(paths.config_file.read_text(encoding="utf-8"))
    for key, value in parsed.items():
        config[key] = value
    return config
