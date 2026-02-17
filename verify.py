from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path
from typing import Any


def _resolve_json_path(payload: Any, path: str) -> Any:
    if path == "$":
        return payload
    if not path.startswith("$."):
        raise ValueError(f"Unsupported JSON path: {path}")
    current = payload
    for part in path[2:].split("."):
        if not isinstance(current, dict) or part not in current:
            raise KeyError(f"JSON path not found: {path}")
        current = current[part]
    return current


def _run_command(cmd: str, cwd: Path, timeout_sec: int) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        timeout=timeout_sec,
    )
    return {
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "passed": proc.returncode == 0,
    }


def verify_completion(task: dict[str, Any], root: Path, timeout_sec: int | None = None) -> tuple[bool, dict[str, Any]]:
    timeout = timeout_sec or int(task.get("timeout_sec", 600))
    verify_block = task.get("verify", {})

    report: dict[str, Any] = {
        "required_files": [],
        "commands": [],
        "assertions": [],
    }

    passed = True

    required_files = verify_block.get("required_files", [])
    for rel_path in required_files:
        path = root / rel_path
        ok = path.exists()
        report["required_files"].append({"file": rel_path, "exists": ok})
        if not ok:
            passed = False

    for cmd in verify_block.get("test_commands", []):
        try:
            result = _run_command(cmd, root, timeout)
        except subprocess.TimeoutExpired:
            result = {
                "command": cmd,
                "returncode": -1,
                "stdout": "",
                "stderr": "timeout",
                "passed": False,
            }
        report["commands"].append(result)
        if not result["passed"]:
            passed = False

    for assertion in verify_block.get("assertions", []):
        a_type = assertion.get("type")
        rel_file = assertion.get("file")
        path = root / rel_file
        outcome = {"type": a_type, "file": rel_file, "passed": False, "detail": ""}

        try:
            if a_type == "file_contains":
                needle = assertion.get("text", "")
                content = path.read_text(encoding="utf-8")
                outcome["passed"] = needle in content
                outcome["detail"] = f"contains={needle!r}"
            elif a_type == "json_path_equals":
                payload = json.loads(path.read_text(encoding="utf-8"))
                actual = _resolve_json_path(payload, assertion["path"])
                expected = assertion.get("value")
                outcome["passed"] = actual == expected
                outcome["detail"] = f"actual={actual!r} expected={expected!r}"
            elif a_type == "json_path_gte":
                payload = json.loads(path.read_text(encoding="utf-8"))
                actual = _resolve_json_path(payload, assertion["path"])
                expected = assertion.get("value")
                outcome["passed"] = float(actual) >= float(expected)
                outcome["detail"] = f"actual={actual!r} expected_gte={expected!r}"
            elif a_type == "csv_columns_equal":
                expected_cols = assertion.get("value", [])
                with path.open("r", encoding="utf-8", newline="") as f:
                    reader = csv.reader(f)
                    actual_cols = next(reader)
                outcome["passed"] = actual_cols == expected_cols
                outcome["detail"] = f"actual={actual_cols!r} expected={expected_cols!r}"
            else:
                outcome["detail"] = f"unsupported assertion type: {a_type}"
        except Exception as exc:  # pragma: no cover - failure path
            outcome["detail"] = f"error: {exc}"

        report["assertions"].append(outcome)
        if not outcome["passed"]:
            passed = False

    report["passed"] = passed
    return passed, report
