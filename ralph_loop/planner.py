from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from .checkpoint import (
    PHASE_PLAN_REVIEW,
    PHASE_PLANNING,
    PHASE_PROMPT_CAPTURED,
    PHASE_READY_TO_EXECUTE,
    create_checkpoint,
    set_phase,
)
from .manifest import load_manifest, save_manifest
from .project import ProjectPaths
from .queue import seed_tasks
from .utils import now_iso

REQUIRED_PLAN_HEADERS = [
    "objective",
    "scope",
    "acceptance criteria",
    "risks",
    "test plan",
    "decomposition",
]


def _run_id() -> str:
    return now_iso().replace(":", "").replace("-", "").replace(".", "")


def _extract_section(text: str, header_name: str) -> str:
    pattern = rf"(?ims)^##\s+{re.escape(header_name)}\s*$"
    match = re.search(pattern, text)
    if not match:
        return ""
    start = match.end()
    next_header = re.search(r"(?im)^##\s+", text[start:])
    if not next_header:
        return text[start:].strip()
    return text[start : start + next_header.start()].strip()


def _extract_bullets(section: str) -> list[str]:
    bullets: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            bullets.append(stripped[2:].strip())
    return bullets


def _extract_test_commands(section: str) -> list[str]:
    commands: list[str] = []
    for bullet in _extract_bullets(section):
        cleaned = bullet
        if cleaned.startswith("cmd:"):
            cleaned = cleaned[4:].strip()
        cleaned = cleaned.strip("`")
        if cleaned:
            commands.append(cleaned)
    return commands


def _extract_decomposition_json(text: str) -> dict[str, Any] | None:
    pattern = r"```json\s*(\{.*?\})\s*```"
    for match in re.finditer(pattern, text, flags=re.DOTALL):
        raw = match.group(1)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "subtasks" in payload:
            return payload
    return None


def _normalize_subtasks(task_id: str, parsed: dict[str, Any], timeout_sec: int, max_retries: int) -> list[dict[str, Any]]:
    subtasks_raw = parsed.get("subtasks", []) if parsed else []
    subtasks: list[dict[str, Any]] = []
    for idx, item in enumerate(subtasks_raw, start=1):
        if not isinstance(item, dict):
            continue
        sub_id = item.get("subtask_id") or f"{task_id}__subtask_{idx}"
        subtasks.append(
            {
                "subtask_id": sub_id,
                "parent_task_id": task_id,
                "objective": item.get("objective", sub_id),
                "depends_on": item.get("depends_on", []),
                "scope_allowlist": item.get("scope_allowlist", ["."]),
                "scope_denylist": item.get("scope_denylist", []),
                "constraints": item.get("constraints", ["one bounded item"]),
                "acceptance_tests": item.get("acceptance_tests", []),
                "timeout_sec": int(item.get("timeout_sec", timeout_sec)),
                "max_retries": int(item.get("max_retries", max_retries)),
                "retries": int(item.get("retries", 0)),
                "state": "pending",
                "worker_id": None,
                "context_pack_id": None,
                "context_pack_version": 1,
                "write_targets": item.get("write_targets", item.get("scope_allowlist", ["."])),
                "mock_actions": item.get("mock_actions", []),
            }
        )
    return subtasks


def _create_plan_template(plan_path: Path, prompt: str) -> None:
    template = f"""# Plan

## Objective
{prompt}

## Scope
- In scope:
- Out of scope:

## Acceptance Criteria
- 

## Risks
- 

## Test Plan
- cmd: 

## Decomposition
- Describe subtasks and dependencies.
- Optionally provide JSON:

```json
{{
  "subtasks": [
    {{
      "subtask_id": "example_subtask",
      "objective": "",
      "depends_on": [],
      "scope_allowlist": ["."],
      "write_targets": ["."],
      "acceptance_tests": []
    }}
  ]
}}
```
"""
    plan_path.write_text(template, encoding="utf-8")


def validate_plan_file(plan_text: str) -> None:
    headers = [line.strip().lower()[3:] for line in plan_text.splitlines() if line.lower().startswith("## ")]
    missing = [h for h in REQUIRED_PLAN_HEADERS if h not in headers]
    if missing:
        raise RuntimeError(f"Plan missing required sections: {', '.join(missing)}")


def _build_task_from_plan(
    run_id: str,
    prompt: str,
    plan_rel_path: str,
    plan_text: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    task_id = f"task_{run_id}"
    acceptance_section = _extract_section(plan_text, "Acceptance Criteria")
    test_section = _extract_section(plan_text, "Test Plan")

    acceptance = _extract_bullets(acceptance_section)
    test_commands = _extract_test_commands(test_section)

    decomposition = _extract_decomposition_json(plan_text)
    subtasks = _normalize_subtasks(
        task_id,
        decomposition or {},
        timeout_sec=1200,
        max_retries=int(config.get("max_retries", 2)),
    )

    task = {
        "task_id": task_id,
        "title": prompt[:120],
        "state": "pending",
        "objective": prompt,
        "acceptance_criteria": acceptance,
        "max_retries": int(config.get("max_retries", 2)),
        "retries": 0,
        "timeout_sec": 1800,
        "requires_plan": False,
        "auto_approve_plan": True,
        "priority": 100,
        "depends_on": [],
        "verify": {
            "required_files": [],
            "test_commands": test_commands,
            "assertions": [],
            "require_commits": True,
        },
        "plan_artifact_path": plan_rel_path,
        "last_error": None,
        "claimed_by": None,
        "claimed_at": None,
        "updated_at": now_iso(),
        "source_prompt": prompt,
        "decomposition_version": 1,
        "debug_attempts": 0,
        "subtasks": subtasks,
    }
    return task


def create_plan_draft(
    paths: ProjectPaths,
    *,
    prompt: str,
    agent_cmd: str,
    skip_interactive: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    run_id = run_id or _run_id()
    plan_path = paths.plans_dir / f"plan_{run_id}.md"
    plan_rel_path = str(plan_path.relative_to(paths.root))

    _create_plan_template(plan_path, prompt)

    manifest = load_manifest(paths)
    manifest.update(
        {
            "run_id": run_id,
            "status": "planning",
            "prompt": prompt,
            "plan_path": plan_rel_path,
            "approved_at": None,
            "run_branch": None,
            "base_branch": None,
            "started_at": None,
            "ended_at": None,
            "stop_reason": None,
            "review": None,
        }
    )
    save_manifest(paths, manifest)

    checkpoint_id = create_checkpoint(
        paths,
        PHASE_PLANNING,
        {
            "plan_path": plan_rel_path,
            "run_id": run_id,
        },
    )
    set_phase(paths, PHASE_PLANNING, checkpoint_id=checkpoint_id)

    if not skip_interactive:
        plan_prompt = (
            "You are preparing the implementation plan for Ralph orchestrator execution.\n"
            "Edit the plan file in-place with complete and concrete content.\n"
            "Required sections: Objective, Scope, Acceptance Criteria, Risks, Test Plan, Decomposition.\n"
            "Optionally include JSON decomposition in a ```json fenced block.\n"
            f"Plan file path: {plan_rel_path}\n"
            f"User prompt: {prompt}\n"
        )
        cmd = [*shlex.split(agent_cmd), "-C", str(paths.root), plan_prompt]
        proc = subprocess.run(cmd, cwd=str(paths.root), text=True)
        if proc.returncode != 0:
            raise RuntimeError("Interactive planning session failed")

    plan_text = plan_path.read_text(encoding="utf-8")
    validate_plan_file(plan_text)

    set_phase(paths, PHASE_PLAN_REVIEW, checkpoint_id=checkpoint_id)
    manifest = load_manifest(paths)
    manifest["status"] = "plan_review"
    save_manifest(paths, manifest)

    return {
        "run_id": run_id,
        "plan_path": plan_path,
        "plan_rel_path": plan_rel_path,
    }


def approve_plan_draft(paths: ProjectPaths, config: dict[str, Any]) -> dict[str, Any]:
    manifest = load_manifest(paths)
    run_id = manifest.get("run_id")
    prompt = manifest.get("prompt")
    plan_rel_path = manifest.get("plan_path")

    if not run_id or not prompt or not plan_rel_path:
        raise RuntimeError("No plan draft found. Run `plan` first.")

    plan_path = paths.root / plan_rel_path
    if not plan_path.exists():
        raise RuntimeError(f"Plan file missing: {plan_rel_path}")

    plan_text = plan_path.read_text(encoding="utf-8")
    validate_plan_file(plan_text)

    cfg = dict(config)
    cfg.setdefault("max_retries", 2)

    task = _build_task_from_plan(run_id, prompt, plan_rel_path, plan_text, cfg)
    seed_tasks(paths, [task])

    manifest = load_manifest(paths)
    manifest.update(
        {
            "status": "planned",
            "approved_at": now_iso(),
            "stop_reason": None,
            "ended_at": None,
        }
    )
    save_manifest(paths, manifest)
    set_phase(paths, PHASE_READY_TO_EXECUTE)

    return {
        "run_id": run_id,
        "task_id": task["task_id"],
        "plan_rel_path": plan_rel_path,
    }


def set_prompt(paths: ProjectPaths, prompt: str) -> None:
    manifest = load_manifest(paths)
    manifest["prompt"] = prompt
    save_manifest(paths, manifest)
    set_phase(paths, PHASE_PROMPT_CAPTURED)


def run_interactive_plan(
    paths: ProjectPaths,
    *,
    prompt: str,
    agent_cmd: str,
    config: dict[str, Any],
    auto_approve: bool = False,
    skip_interactive: bool = False,
) -> dict[str, Any]:
    draft = create_plan_draft(
        paths,
        prompt=prompt,
        agent_cmd=agent_cmd,
        skip_interactive=skip_interactive,
    )

    if not auto_approve:
        answer = input(f"Approve plan at {draft['plan_rel_path']}? [y/N]: ").strip().lower()
        if answer not in {"y", "yes"}:
            raise RuntimeError("Plan not approved")

    approved = approve_plan_draft(paths, config)
    return {
        "run_id": approved["run_id"],
        "plan_path": paths.root / approved["plan_rel_path"],
        "plan_rel_path": approved["plan_rel_path"],
        "task_id": approved["task_id"],
    }
