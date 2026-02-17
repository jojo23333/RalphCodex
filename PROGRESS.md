# PROGRESS

## Status Snapshot (2026-02-17)
- Ralph now uses native Codex planning for `/plan` with `--search` enabled.
- `/plan` (no args) creates a new plan and immediately enters plan mode.
- `/plan <id|name>` reopens existing plans only; unresolved refs return an explicit error.
- Plan metadata (name/objective/description) is synced from `.ralph/plans/<plan_id>/plan.md`.

## Completed
- Added per-plan workspace model:
  - `.ralph/plans/<plan_id>/plan.md`
  - `.ralph/plans/<plan_id>/AGENTS.md`
- Added plan-mode `AGENTS.md` guidance:
  - think deeply
  - search for missing information aggressively
  - listen to user input and refine plan
  - repo root hint via `../..`
- Updated plan schemas with `plan_workspace`.
- Updated shell/CLI UX to remove objective prompt dependency for plan creation.
- Updated docs for native planning workflow and command semantics.

## Validation Done
- `uv run python -m py_compile ralph_loop/*.py` passes.
- Fresh-project smoke tests passed for:
  - `ralph init --path <dir>`
  - `ralph plan --skip-interactive`
  - `ralph plan <existing> --skip-interactive`
  - `ralph plan <undefined>` -> `Plan not found`
  - `ralph approve` -> queued task from workspace `plan.md`
- Verified planner launch args include:
  - `--search`
  - `-C <plan_workspace>`
  - no injected planning prompt text

## Current Notes
- `prompt-toolkit` is optional; shell falls back gracefully without it.
- Workspace currently contains test/demo directories from smoke runs (`tmp_*`, `demo*`).
- Git worktree is intentionally left dirty (no unrelated rollback/revert performed).

## Immediate Next Focus
1. Keep hardening around plan file parsing edge cases (missing/partial sections).
2. Add small automated regression tests for plan create/reopen/error semantics.
3. Continue loop execution QA with both `mock` and real `codex` agents.
