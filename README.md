# Ralph Loop

Ralph is a Codex meta-wrapper CLI for project-scoped autonomous development loops.
By default, running `ralph` launches an interactive shell with phase indicators and command hints.

Default shell flow:
1. `ralph init` in a project folder
2. `ralph`
3. `prompt "<goal>"`
4. `plan` (interactive Codex planning phase)
5. `approve`
6. `start`
7. `report`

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

Launch interactive shell:
```bash
ralph
# or: ralph shell
```

Plan only:
```bash
ralph plan "refactor auth flow and add tests"
```

Approve draft plan:
```bash
ralph approve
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
- Each run uses branch: `ralph/run/<run_id>`.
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
- `ralph seed --from ...` exists as a debug command to inject tasks directly.
