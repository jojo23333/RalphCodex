from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TASKS_FILE = ROOT / "TASKS.json"
TASKS_LOCK = ROOT / "TASKS.lock"
PROGRESS_FILE = ROOT / "PROGRESS.md"
LOGS_DIR = ROOT / "logs"
ORCHESTRATOR_LOG = LOGS_DIR / "orchestrator.jsonl"
TASK_LOG_DIR = LOGS_DIR / "tasks"
WORKER_LOG_DIR = LOGS_DIR / "workers"
PLANS_DIR = ROOT / "plans"
RUNTIME_DIR = ROOT / "runtime"
WORKTREES_DIR = RUNTIME_DIR / "worktrees"
PID_DIR = RUNTIME_DIR / "pids"
CONTEXT_PACK_DIR = RUNTIME_DIR / "context_packs"
SCHEMAS_DIR = ROOT / "schemas"
CHILD_RESULT_SCHEMA = SCHEMAS_DIR / "child_result.schema.json"

DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT_SEC = 600
DEFAULT_DRIFT_INTERVAL = 5


@dataclass(slots=True)
class StopLimits:
    max_iterations: int = 100
    max_tokens: int = 0
    max_runtime_minutes: int = 60
    max_budget: float = 0.0


@dataclass(slots=True)
class RunConfig:
    workers: int = DEFAULT_WORKERS
    agent_mode: str = "mock"
    agent_cmd: str = "codex"
    drift_interval: int = DEFAULT_DRIFT_INTERVAL
    stop: StopLimits = field(default_factory=StopLimits)
