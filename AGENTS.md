# AGENTS

## Stable Conventions
- Throughput first, deterministic transitions always.
- State lives in files (`TASKS.json`, `PROGRESS.md`, `logs/*.jsonl`) and git history, not chat memory.
- One parent task per outer-loop iteration by default.
- Child sessions are fresh each iteration and receive minimal context packs only.

## Worker Contract
- Child agents run in isolated worker directories/worktrees.
- Child receives only context-pack content and explicit file pointers.
- Child final output must be strict JSON matching `schemas/child_result.schema.json`.

## Done Criteria
- `verify_completion` must pass objective checks before task can transition to `done`.
- Model self-claims are never sufficient.

## Plan/Exec
- If `requires_plan=true`, generate `plans/<task_id>.md` first.
- If `auto_approve_plan=false`, mark manual gate required and stop execution for that task in MVP.

## Review
Description: Careful and thorough change review argument-hint: ────

Check the diff against main, and review this change carefully.

The diff against main is one of, in this order:

git diff --cached
git diff
git diff main..HEAD or git diff master..HEAD
Careful review means:

First, try to understand what the change is about. What its underlying goal really is.
Think about how the change achieves this goal, and what are the clear benefits and improvements of it.
Then, think about the potential issues or pitfalls with this change. (Don't bother about backwards-compatibility though.)
Is there something obvious that the change might be missing?
What are potential improvements we could make to this change?
Then, see whether we could make simplifications on the high-level design side of things.
Finally, try to see if there's simplifications we can make on the implementation.
