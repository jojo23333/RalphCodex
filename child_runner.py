from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from schema_utils import SchemaValidationError, validate_payload
from utils import append_jsonl, ensure_parent, now_iso, read_json


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3:
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _run_shell(cmd: str, cwd: Path, timeout_sec: int) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        timeout=timeout_sec,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_mock(context_pack: dict[str, Any], workdir: Path, timeout_sec: int) -> dict[str, Any]:
    changed_files: list[str] = []
    logs: list[str] = []

    for action in context_pack.get("mock_actions", []):
        action_type = action.get("type")
        rel_path = action.get("path")
        if action_type == "write_file":
            if not rel_path:
                raise ValueError("mock action write_file requires path")
            path = workdir / rel_path
            ensure_parent(path)
            mode = "a" if action.get("append", False) else "w"
            with path.open(mode, encoding="utf-8") as f:
                f.write(action.get("content", ""))
            changed_files.append(rel_path)
            logs.append(f"write_file:{rel_path}")
        elif action_type == "touch":
            if not rel_path:
                raise ValueError("mock action touch requires path")
            path = workdir / rel_path
            ensure_parent(path)
            path.touch(exist_ok=True)
            changed_files.append(rel_path)
            logs.append(f"touch:{rel_path}")
        elif action_type == "run_command":
            cmd = action.get("command", "")
            rc, out, err = _run_shell(cmd, workdir, timeout_sec)
            logs.append(f"run_command:{cmd} rc={rc}")
            if rc != 0:
                return {
                    "status": "failed",
                    "changed_files": sorted(set(changed_files)),
                    "patch_summary": "; ".join(logs),
                    "test_commands": [cmd],
                    "test_results": f"stdout={out}\nstderr={err}",
                    "risks": ["mock command failed"],
                    "next_actions": ["inspect failing command"],
                }
        elif action_type == "sleep":
            seconds = float(action.get("seconds", 0))
            time.sleep(max(0.0, seconds))
            logs.append(f"sleep:{seconds}")
        else:
            raise ValueError(f"Unsupported mock action: {action_type}")

    return {
        "status": "done",
        "changed_files": sorted(set(changed_files)),
        "patch_summary": "; ".join(logs) if logs else "no-op",
        "test_commands": context_pack.get("acceptance_tests", []),
        "test_results": "mock actions completed",
        "risks": [],
        "next_actions": [],
    }


def run_codex(
    context_pack: dict[str, Any],
    workdir: Path,
    timeout_sec: int,
    schema_path: Path,
    agent_cmd: str,
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", dir=str(workdir)) as tmp:
        output_path = Path(tmp.name)
    try:
        prompt = (
            "You are a child coding agent.\n"
            "Use only the provided context pack and file pointers.\n"
            "Apply bounded changes inside the current working directory only.\n"
            "Return only JSON matching the provided output schema.\n\n"
            f"Context pack:\n{json.dumps(context_pack, indent=2, ensure_ascii=True)}\n"
        )

        cmd = [
            *shlex.split(agent_cmd),
            "exec",
            "--skip-git-repo-check",
            "-C",
            str(workdir),
            "--output-schema",
            str(schema_path),
            "-o",
            str(output_path),
            prompt,
        ]

        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )

        if proc.returncode != 0:
            return {
                "status": "failed",
                "changed_files": [],
                "patch_summary": "codex exec failed",
                "test_commands": [],
                "test_results": f"stdout={proc.stdout}\nstderr={proc.stderr}",
                "risks": ["subagent execution failed"],
                "next_actions": ["inspect codex output"],
            }

        if not output_path.exists():
            return {
                "status": "failed",
                "changed_files": [],
                "patch_summary": "codex output missing",
                "test_commands": [],
                "test_results": "no output file",
                "risks": ["missing child JSON"],
                "next_actions": ["check codex flags"],
            }

        raw = output_path.read_text(encoding="utf-8")
        cleaned = _strip_code_fences(raw)
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            return {
                "status": "failed",
                "changed_files": [],
                "patch_summary": "invalid json from codex",
                "test_commands": [],
                "test_results": raw[:2000],
                "risks": ["schema mismatch"],
                "next_actions": ["tighten prompt/output schema"],
            }

        return payload
    finally:
        output_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one child subtask")
    parser.add_argument("--context-pack", required=True)
    parser.add_argument("--schema-path", required=True)
    parser.add_argument("--result-path", required=True)
    parser.add_argument("--log-path", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--agent-mode", choices=["mock", "codex"], default="mock")
    parser.add_argument("--agent-cmd", default="codex")
    parser.add_argument("--timeout-sec", type=int, default=600)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--subtask-id", required=True)
    parser.add_argument("--worker-id", required=True)
    args = parser.parse_args()

    context_pack_path = Path(args.context_pack)
    schema_path = Path(args.schema_path)
    result_path = Path(args.result_path)
    log_path = Path(args.log_path)
    workdir = Path(args.workdir)

    try:
        context_pack = read_json(context_pack_path)
        if args.agent_mode == "mock":
            payload = run_mock(context_pack, workdir, args.timeout_sec)
        else:
            payload = run_codex(context_pack, workdir, args.timeout_sec, schema_path, args.agent_cmd)

        validate_payload(payload, schema_path)
    except (SchemaValidationError, Exception) as exc:
        payload = {
            "status": "failed",
            "changed_files": [],
            "patch_summary": "child_runner_exception",
            "test_commands": [],
            "test_results": str(exc),
            "risks": ["child runner exception"],
            "next_actions": ["inspect context pack and runner logs"],
        }

    ensure_parent(result_path)
    result_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    append_jsonl(
        log_path,
        {
            "ts": now_iso(),
            "event": "child_result",
            "task_id": args.task_id,
            "subtask_id": args.subtask_id,
            "worker_id": args.worker_id,
            "status": payload.get("status"),
        },
    )

    sys.stdout.write(json.dumps(payload, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
