from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .utils import run_command_allow_timeout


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


def verify_completion(
    task: dict[str, Any],
    project_root: Path,
    *,
    child_results: list[dict[str, Any]],
    commit_records: list[dict[str, Any]],
    timeout_sec: int,
) -> tuple[bool, dict[str, Any]]:
    verify_block = task.get("verify", {})
    report: dict[str, Any] = {
        "required_files": [],
        "commands": [],
        "assertions": [],
        "child_results": [],
        "commit_checks": [],
    }
    passed = True

    for rel in verify_block.get("required_files", []):
        path = project_root / rel
        ok = path.exists()
        report["required_files"].append({"file": rel, "exists": ok})
        if not ok:
            passed = False

    for cmd in verify_block.get("test_commands", []):
        result = run_command_allow_timeout(cmd, cwd=project_root, timeout_sec=timeout_sec)
        item = {
            "command": result.command,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "passed": result.returncode == 0,
        }
        report["commands"].append(item)
        if not item["passed"]:
            passed = False

    for assertion in verify_block.get("assertions", []):
        a_type = assertion.get("type")
        rel_file = assertion.get("file")
        file_path = project_root / rel_file
        outcome = {
            "type": a_type,
            "file": rel_file,
            "passed": False,
            "detail": "",
        }
        try:
            if a_type == "file_contains":
                text = assertion.get("text", "")
                content = file_path.read_text(encoding="utf-8")
                outcome["passed"] = text in content
                outcome["detail"] = f"contains={text!r}"
            elif a_type == "json_path_equals":
                payload = json.loads(file_path.read_text(encoding="utf-8"))
                actual = _resolve_json_path(payload, assertion["path"])
                expected = assertion.get("value")
                outcome["passed"] = actual == expected
                outcome["detail"] = f"actual={actual!r} expected={expected!r}"
            elif a_type == "json_path_gte":
                payload = json.loads(file_path.read_text(encoding="utf-8"))
                actual = _resolve_json_path(payload, assertion["path"])
                expected = assertion.get("value")
                outcome["passed"] = float(actual) >= float(expected)
                outcome["detail"] = f"actual={actual!r} expected_gte={expected!r}"
            elif a_type == "csv_columns_equal":
                expected = assertion.get("value", [])
                with file_path.open("r", encoding="utf-8", newline="") as f:
                    reader = csv.reader(f)
                    actual = next(reader)
                outcome["passed"] = actual == expected
                outcome["detail"] = f"actual={actual!r} expected={expected!r}"
            else:
                outcome["detail"] = f"unsupported assertion type: {a_type}"
        except Exception as exc:  # pragma: no cover
            outcome["detail"] = f"error: {exc}"
        report["assertions"].append(outcome)
        if not outcome["passed"]:
            passed = False

    for child in child_results:
        ok = child.get("status") == "done"
        report["child_results"].append(
            {
                "subtask_id": child.get("subtask_id"),
                "status": child.get("status"),
                "passed": ok,
            }
        )
        if not ok:
            passed = False

    require_commits = bool(verify_block.get("require_commits", True))
    if require_commits:
        if not commit_records:
            passed = False
            report["commit_checks"].append(
                {
                    "passed": False,
                    "detail": "no commits recorded for task",
                }
            )
        for record in commit_records:
            sha = record.get("commit_sha")
            if not sha:
                report["commit_checks"].append(
                    {
                        "subtask_id": record.get("subtask_id"),
                        "passed": False,
                        "detail": "missing commit sha",
                    }
                )
                passed = False
                continue
            check = run_command_allow_timeout(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=project_root, timeout_sec=30)
            ok = check.returncode == 0
            report["commit_checks"].append(
                {
                    "subtask_id": record.get("subtask_id"),
                    "commit_sha": sha,
                    "passed": ok,
                }
            )
            if not ok:
                passed = False

    report["passed"] = passed
    return passed, report
