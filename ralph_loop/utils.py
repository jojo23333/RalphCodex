from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CommandResult:
    command: str
    returncode: int
    stdout: str
    stderr: str


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    ensure_parent(path)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=True) + "\n")


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def atomic_write_json(path: Path, payload: Any) -> None:
    ensure_parent(path)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=str(path.parent)) as tmp:
        json.dump(payload, tmp, indent=2, ensure_ascii=True)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def run_command(
    cmd: str | list[str],
    *,
    cwd: Path,
    timeout_sec: int | None = None,
    check: bool = False,
) -> CommandResult:
    if isinstance(cmd, list):
        display = " ".join(shlex.quote(part) for part in cmd)
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
    else:
        display = cmd
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            shell=True,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )

    result = CommandResult(
        command=display,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {result.command}\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )
    return result


def run_command_allow_timeout(
    cmd: str | list[str],
    *,
    cwd: Path,
    timeout_sec: int,
) -> CommandResult:
    try:
        return run_command(cmd, cwd=cwd, timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired:
        display = cmd if isinstance(cmd, str) else " ".join(cmd)
        return CommandResult(command=display, returncode=-1, stdout="", stderr="timeout")
