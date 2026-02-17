# GUARDRAILS

## Anti-Repeat Failure Signs
- Child output is not valid JSON or violates schema.
- Task marked done without objective verification evidence.
- Retry reason missing or generic.
- Context packs include unrelated full history.
- Parallel subtasks write to overlapping targets.

## Hard Rules
- Log every state transition to JSONL with explicit reason.
- Retry only with incremented counters and clear failure cause.
- Move to `dead` when retries are exhausted.
- Run drift check every N iterations (`N=5` default).
