# Ralph Loop

Ralph is a Codex meta-wrapper CLI for project-scoped autonomous development loops.
By default, running `ralph` launches an interactive shell with phase indicators and command hints.

Default shell flow:
1. `ralph init` in a project folder
2. `ralph`
3. `/plan` (creates a new plan item and launches native Codex planning with `--search`)
4. `/plan list` (optional: inspect plans)
5. `/execute` (auto-approves active plan if needed, then runs loop)
6. `/report`

`Ctrl+C` during planning/execution/review pauses and applies phase-local rollback, then returns you to shell.

## Install
From source:
```bash
cd /scratch/sandbox
uv sync
```

Run CLI via uv:
```bash
uv run ralph --help
```

Global tool install (recommended for multi-project use):
```bash
uv tool install --from /scratch/sandbox ralph-loop
```
Then in any project folder:
```bash
ralph init
ralph
```

Editable install while iterating on source:
```bash
cd /scratch/sandbox
uv venv
uv pip install -e .
ralph --help
```

## Per-project state
Ralph stores all project state in `.ralph/`:
- `.ralph/config.toml`
- `.ralph/TASKS.json`
- `.ralph/PROGRESS.md`
- `.ralph/plans/`
- `.ralph/context_packs/`
- `.ralph/logs/`
- `.ralph/reports/`
- `.ralph/runtime/`

Each folder is isolated.

## Core commands
Initialize project:
```bash
ralph init
```
Use a specific folder (creates/uses that folder as the git/project root):
```bash
ralph init --path /path/to/project
```

Launch interactive shell:
```bash
ralph
# or: ralph shell
```

Shell workflow (slash commands):
```text
/plan
/plan list
/plan <id|name>
/execute
/report
```

`/plan` runs in a dedicated workspace at `.ralph/plans/<plan_id>/` with:
- `plan.md` (the plan artifact)
- `AGENTS.md` (plan-mode instructions, including project layout hints like `../..` for repo root)

Notes:
- `/plan` creates a new plan immediately (no objective prompt required)
- `/plan <id|name>` reopens existing only; unresolved refs return an error

Create a new plan:
```bash
ralph plan
# optional seed objective:
ralph plan --objective "refactor auth flow and add tests"
```

List plans:
```bash
ralph plan list
```

Open/revise a plan:
```bash
ralph plan <plan_id_or_name>
```

Approve active (or selected) plan:
```bash
ralph approve
ralph approve <plan_id_or_name>
```

Plan + execute:
```bash
ralph run "build endpoint Y and test it"
```

Execute current planned run:
```bash
ralph start
```

Pause/resume:
```bash
ralph pause
ralph resume
```

Inside shell:
```text
/pause
/resume
```

Monitor:
```bash
ralph status --watch
ralph logs --follow
ralph logs --task <task_id> --follow
```

Report:
```bash
ralph report
ralph report --json
```

Retry dead/failed task for debug attempt:
```bash
ralph retry <task_id>
```

Health checks:
```bash
ralph doctor
```

Manual careful review:
```bash
ralph review
```

## Git/worktree defaults
- Git is required by default.
- Each plan uses branch: `ralph/plan/<plan_id>`.
- Each plan has helper worktree metadata/path under `.ralph/runtime/worktrees/plans/<plan_id>`.
- Each subtask runs in its own git worktree and branch:
  - `ralph/task/<task_id>/<subtask_id>/<attempt>`
- Child done result requires commit (default).
- Orchestrator integrates child branches into run branch (`squash` default).

## Review gate
After loop completion, Ralph runs a mandatory careful review pass over diff in this order:
1. `git diff --cached`
2. `git diff`
3. `git diff main..HEAD` or `git diff master..HEAD`

Artifacts are written under `.ralph/reports/`.

## Notes
- Start with `--agent-mode mock` for quick dry runs.
- Default agent mode is `codex`.
- For realtime `/` dropdown hints in shell, install `prompt-toolkit` (otherwise Ralph falls back to enter-time hints).
- `ralph seed --from ...` exists as a debug command to inject tasks directly.
