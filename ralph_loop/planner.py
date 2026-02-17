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
from .plan_store import (
    apply_plan_to_manifest,
    create_plan,
    ensure_plan_worktree,
    get_active_plan,
    list_plans,
    resolve_plan,
    set_active_plan,
    update_plan,
)
from .project import ProjectPaths
from .queue import upsert_task
from .utils import now_iso

REQUIRED_PLAN_HEADERS = [
    "objective",
    "scope",
    "acceptance criteria",
    "risks",
    "test plan",
    "decomposition",
]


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


def _create_plan_template(plan_path: Path, objective: str, plan_name: str, plan_id: str) -> None:
    template = f"""# {plan_name}

Plan ID: `{plan_id}`

## Objective
{objective}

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


def _plan_agents_template(paths: ProjectPaths, plan: dict[str, Any]) -> str:
    workspace_rel = str(plan["plan_workspace"])
    return f"""# AGENTS

You are operating in Ralph native planning mode for plan `{plan['plan_id']}`.

## Planning Directives
- Think deeply before making decisions.
- Search for as much information as possible whenever it is needed.
- Verify claims using repository inspection and web search before finalizing.
- Listen carefully to user input and refine the plan from that feedback.
- Ask the user targeted questions for preferences/tradeoffs that cannot be discovered.
- Keep planning iterative until the spec is decision-complete.
- Do not implement code from this workspace; produce a plan only.

## Output
- Maintain the plan document at `plan.md` in this directory.
- Keep sections concrete and executable by implementation agents.

## Workspace Layout
- Current directory: `{workspace_rel}`
- Ralph state root from here: `..`
- Project root from here: `../..`

## Helpful Paths (relative to current directory)
- Plan artifact: `./plan.md`
- Project-level AGENTS (if present): `../../AGENTS.md`
- Project source tree: `../../`
- Ralph state files: `../TASKS.json`, `../PROGRESS.md`, `../GUARDRAILS.md`
"""


def _slugify(text: str) -> str:
    lowered = text.lower().strip()
    lowered = re.sub(r"[^a-z0-9\s-]+", "", lowered)
    lowered = re.sub(r"\s+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered).strip("-")
    return lowered


def _short_description(text: str) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "Native Codex planning session"
    if len(cleaned) > 120:
        return cleaned[:117] + "..."
    return cleaned


def _first_paragraph(section: str) -> str:
    lines: list[str] = []
    for raw in section.splitlines():
        line = raw.strip()
        if not line:
            if lines:
                break
            continue
        lines.append(line)
    return " ".join(lines).strip()


def _extract_h1(plan_text: str) -> str:
    for line in plan_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            title = re.sub(r"(?i)^plan:\s*", "", title).strip()
            return title
    return ""


def _unique_plan_name(paths: ProjectPaths, plan_id: str, seed: str, fallback: str) -> str:
    base = _slugify(seed) or _slugify(fallback) or f"plan-{plan_id[-8:].lower()}"
    existing = {
        str(item.get("name", "")).strip()
        for item in list_plans(paths)
        if str(item.get("plan_id", "")) != plan_id
    }
    name = base
    suffix = 2
    while name in existing:
        name = f"{base}-{suffix}"
        suffix += 1
    return name


def _sync_plan_metadata_from_text(paths: ProjectPaths, plan: dict[str, Any], plan_text: str) -> dict[str, Any]:
    title = _extract_h1(plan_text)
    objective_section = _extract_section(plan_text, "Objective")
    objective_text = _first_paragraph(objective_section)
    scope_section = _extract_section(plan_text, "Scope")
    description_seed = objective_text or title or _first_paragraph(scope_section) or plan.get("description", "")

    fallback_name_seed = str(plan.get("name") or str(plan.get("plan_id", "plan")))
    next_name = _unique_plan_name(paths, str(plan["plan_id"]), title or objective_text, fallback_name_seed)

    updates: dict[str, Any] = {}
    if next_name and next_name != str(plan.get("name", "")):
        updates["name"] = next_name
    if objective_text and objective_text != str(plan.get("objective", "")):
        updates["objective"] = objective_text

    next_description = _short_description(description_seed)
    if next_description != str(plan.get("description", "")):
        updates["description"] = next_description

    if not updates:
        return plan
    return update_plan(paths, str(plan["plan_id"]), **updates)


def _ensure_plan_workspace(paths: ProjectPaths, plan: dict[str, Any]) -> dict[str, Any]:
    plan_id = str(plan["plan_id"])
    workspace_rel = str(plan.get("plan_workspace") or "").strip()
    default_workspace_rel = str((paths.plans_dir / plan_id).relative_to(paths.root).as_posix())
    if not workspace_rel or Path(workspace_rel).name != plan_id:
        workspace_rel = default_workspace_rel

    workspace_abs = paths.root / workspace_rel
    workspace_abs.mkdir(parents=True, exist_ok=True)

    canonical_plan_rel = str((Path(workspace_rel) / "plan.md").as_posix())
    canonical_plan_abs = paths.root / canonical_plan_rel

    current_plan_rel = str(plan.get("plan_file") or "").strip()
    current_plan_abs = (paths.root / current_plan_rel) if current_plan_rel else None

    if (
        current_plan_abs
        and current_plan_abs.exists()
        and current_plan_abs.resolve() != canonical_plan_abs.resolve()
        and not canonical_plan_abs.exists()
    ):
        canonical_plan_abs.parent.mkdir(parents=True, exist_ok=True)
        current_plan_abs.replace(canonical_plan_abs)

    if not canonical_plan_abs.exists():
        _create_plan_template(
            canonical_plan_abs,
            objective=str(plan.get("objective", "")),
            plan_name=str(plan.get("name", f"plan-{plan_id[-8:].lower()}")),
            plan_id=plan_id,
        )

    agents_path = workspace_abs / "AGENTS.md"
    if not agents_path.exists():
        agents_path.write_text(_plan_agents_template(paths, {**plan, "plan_workspace": workspace_rel}), encoding="utf-8")

    updates: dict[str, Any] = {}
    if workspace_rel != str(plan.get("plan_workspace", "")):
        updates["plan_workspace"] = workspace_rel
    if canonical_plan_rel != str(plan.get("plan_file", "")):
        updates["plan_file"] = canonical_plan_rel

    if updates:
        plan = update_plan(paths, plan_id, **updates)
    return plan


def validate_plan_file(plan_text: str) -> None:
    headers = [line.strip().lower()[3:] for line in plan_text.splitlines() if line.lower().startswith("## ")]
    missing = [h for h in REQUIRED_PLAN_HEADERS if h not in headers]
    if missing:
        raise RuntimeError(f"Plan missing required sections: {', '.join(missing)}")


def _task_id(plan_id: str) -> str:
    return f"task_{plan_id}"


def _build_task_from_plan(plan: dict[str, Any], plan_text: str, config: dict[str, Any]) -> dict[str, Any]:
    plan_id = str(plan["plan_id"])
    objective = str(plan.get("objective", "")).strip()
    plan_rel_path = str(plan["plan_file"])
    task_id = _task_id(plan_id)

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

    return {
        "task_id": task_id,
        "title": objective[:120] or str(plan.get("name", task_id)),
        "state": "pending",
        "objective": objective,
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
        "source_prompt": objective,
        "decomposition_version": 1,
        "debug_attempts": 0,
        "plan_id": plan_id,
        "plan_name": plan.get("name"),
        "subtasks": subtasks,
    }


def _run_planner_subagent(
    paths: ProjectPaths,
    *,
    agent_cmd: str,
    plan: dict[str, Any],
    skip_interactive: bool,
) -> None:
    if skip_interactive:
        return

    workspace = paths.root / str(plan["plan_workspace"])
    cmd = [*shlex.split(agent_cmd)]
    if "--search" not in cmd:
        cmd.append("--search")
    cmd.extend(["-C", str(workspace)])
    proc = subprocess.run(cmd, cwd=str(workspace), text=True)
    if proc.returncode != 0:
        raise RuntimeError("Interactive planning session failed")


def create_and_launch_plan(
    paths: ProjectPaths,
    *,
    objective: str = "",
    agent_cmd: str,
    skip_interactive: bool = False,
) -> dict[str, Any]:
    plan = create_plan(paths, objective)
    plan = _ensure_plan_workspace(paths, plan)

    checkpoint_id = create_checkpoint(
        paths,
        PHASE_PLANNING,
        {
            "plan_path": str(plan["plan_file"]),
            "plan_id": plan["plan_id"],
            "run_id": plan["run_id"],
        },
    )
    set_phase(paths, PHASE_PLANNING, checkpoint_id=checkpoint_id)
    update_plan(paths, str(plan["plan_id"]), status="planning", last_error=None)
    apply_plan_to_manifest(paths, plan)
    manifest = load_manifest(paths)
    manifest["status"] = "planning"
    save_manifest(paths, manifest)

    try:
        _run_planner_subagent(
            paths,
            agent_cmd=agent_cmd,
            plan=plan,
            skip_interactive=skip_interactive,
        )
        plan_path = paths.root / str(plan["plan_file"])
        plan_text = plan_path.read_text(encoding="utf-8")
        plan = _sync_plan_metadata_from_text(paths, plan, plan_text)
        validate_plan_file(plan_text)
        apply_plan_to_manifest(paths, plan)
    except Exception as exc:
        update_plan(paths, str(plan["plan_id"]), status="failed", last_error=str(exc))
        raise

    updated = update_plan(paths, str(plan["plan_id"]), status="plan_review", last_error=None)
    set_phase(paths, PHASE_PLAN_REVIEW, checkpoint_id=checkpoint_id)
    manifest = load_manifest(paths)
    manifest["status"] = "plan_review"
    save_manifest(paths, manifest)
    return updated


def reopen_and_launch_plan(
    paths: ProjectPaths,
    *,
    plan_ref: str,
    agent_cmd: str,
    skip_interactive: bool = False,
) -> dict[str, Any]:
    plan = resolve_plan(paths, plan_ref)
    plan = set_active_plan(paths, str(plan["plan_id"]))
    plan = _ensure_plan_workspace(paths, plan)

    checkpoint_id = create_checkpoint(
        paths,
        PHASE_PLANNING,
        {
            "plan_path": str(plan["plan_file"]),
            "plan_id": plan["plan_id"],
            "run_id": plan["run_id"],
        },
    )
    set_phase(paths, PHASE_PLANNING, checkpoint_id=checkpoint_id)
    update_plan(paths, str(plan["plan_id"]), status="planning", last_error=None)
    apply_plan_to_manifest(paths, plan)
    manifest = load_manifest(paths)
    manifest["status"] = "planning"
    save_manifest(paths, manifest)

    try:
        _run_planner_subagent(
            paths,
            agent_cmd=agent_cmd,
            plan=plan,
            skip_interactive=skip_interactive,
        )
        plan_path = paths.root / str(plan["plan_file"])
        plan_text = plan_path.read_text(encoding="utf-8")
        plan = _sync_plan_metadata_from_text(paths, plan, plan_text)
        validate_plan_file(plan_text)
        apply_plan_to_manifest(paths, plan)
    except Exception as exc:
        update_plan(paths, str(plan["plan_id"]), status="failed", last_error=str(exc))
        raise

    updated = update_plan(paths, str(plan["plan_id"]), status="plan_review", last_error=None)
    set_phase(paths, PHASE_PLAN_REVIEW, checkpoint_id=checkpoint_id)
    manifest = load_manifest(paths)
    manifest["status"] = "plan_review"
    save_manifest(paths, manifest)
    return updated


def approve_plan(paths: ProjectPaths, config: dict[str, Any], plan_ref: str | None = None) -> dict[str, Any]:
    plan = resolve_plan(paths, plan_ref) if plan_ref else get_active_plan(paths)
    if not plan:
        raise RuntimeError("No active plan. Run `plan` first.")
    plan = set_active_plan(paths, str(plan["plan_id"]))
    plan = _ensure_plan_workspace(paths, plan)

    plan_path = paths.root / str(plan["plan_file"])
    plan_text = plan_path.read_text(encoding="utf-8")
    plan = _sync_plan_metadata_from_text(paths, plan, plan_text)
    validate_plan_file(plan_text)

    cfg = dict(config)
    cfg.setdefault("max_retries", 2)
    task = _build_task_from_plan(plan, plan_text, cfg)
    upsert_task(paths, task)

    ensure_plan_worktree(paths, plan)
    approved = update_plan(
        paths,
        str(plan["plan_id"]),
        status="ready",
        approved_at=now_iso(),
        task_id=task["task_id"],
        last_error=None,
    )

    apply_plan_to_manifest(paths, approved)
    manifest = load_manifest(paths)
    manifest.update(
        {
            "status": "planned",
            "stop_reason": None,
            "ended_at": None,
            "approved_at": approved.get("approved_at"),
        }
    )
    save_manifest(paths, manifest)
    set_phase(paths, PHASE_READY_TO_EXECUTE)

    return {
        "plan_id": approved["plan_id"],
        "plan_name": approved["name"],
        "run_id": approved["run_id"],
        "task_id": task["task_id"],
        "plan_rel_path": approved["plan_file"],
    }


def list_plan_items(paths: ProjectPaths) -> list[dict[str, Any]]:
    return list_plans(paths)


def set_prompt(paths: ProjectPaths, prompt: str) -> None:
    manifest = load_manifest(paths)
    manifest["prompt"] = prompt
    save_manifest(paths, manifest)
    set_phase(paths, PHASE_PROMPT_CAPTURED)


# Compatibility wrappers (legacy callers)
def create_plan_draft(
    paths: ProjectPaths,
    *,
    prompt: str,
    agent_cmd: str,
    skip_interactive: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    _ = run_id
    created = create_and_launch_plan(
        paths,
        objective=prompt,
        agent_cmd=agent_cmd,
        skip_interactive=skip_interactive,
    )
    return {
        "run_id": created["run_id"],
        "plan_path": paths.root / created["plan_file"],
        "plan_rel_path": created["plan_file"],
        "plan_id": created["plan_id"],
    }


def approve_plan_draft(paths: ProjectPaths, config: dict[str, Any]) -> dict[str, Any]:
    return approve_plan(paths, config, plan_ref=None)


def run_interactive_plan(
    paths: ProjectPaths,
    *,
    prompt: str,
    agent_cmd: str,
    config: dict[str, Any],
    auto_approve: bool = False,
    skip_interactive: bool = False,
) -> dict[str, Any]:
    created = create_and_launch_plan(
        paths,
        objective=prompt,
        agent_cmd=agent_cmd,
        skip_interactive=skip_interactive,
    )
    if auto_approve:
        approved = approve_plan(paths, config, created["plan_id"])
        return {
            "run_id": approved["run_id"],
            "plan_path": paths.root / approved["plan_rel_path"],
            "plan_rel_path": approved["plan_rel_path"],
            "task_id": approved["task_id"],
            "plan_id": approved["plan_id"],
        }
    return {
        "run_id": created["run_id"],
        "plan_path": paths.root / created["plan_file"],
        "plan_rel_path": created["plan_file"],
        "task_id": created.get("task_id"),
        "plan_id": created["plan_id"],
    }
