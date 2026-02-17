from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

from .checkpoint import PHASE_REVIEWING, create_checkpoint, set_phase
from .manifest import load_manifest, save_manifest
from .project import ProjectPaths
from .utils import now_iso, run_command


REVIEW_PROMPT_TEXT = """Check the diff against main, and review this change carefully.

The diff against main is one of, in this order:
- git diff --cached
- git diff
- git diff main..HEAD or git diff master..HEAD

Careful review means:
- First, try to understand what the change is about. What its underlying goal really is.
- Think about how the change achieves this goal, and what are the clear benefits and improvements of it.
- Then, think about the potential issues or pitfalls with this change. (Don't bother about backwards-compatibility though.)
- Is there something obvious that the change might be missing?
- What are potential improvements we could make to this change?
- Then, see whether we could make simplifications on the high-level design side of things.
- Finally, try to see if there's simplifications we can make on the implementation.
"""


def _branch_exists(root: Path, name: str) -> bool:
    probe = run_command(["git", "rev-parse", "--verify", name], cwd=root)
    return probe.returncode == 0


def resolve_review_diff(root: Path, base_branch: str | None = None) -> dict[str, str]:
    candidates: list[tuple[str, list[str]]] = [
        ("git diff --cached", ["git", "diff", "--cached"]),
        ("git diff", ["git", "diff"]),
    ]

    if base_branch and _branch_exists(root, base_branch):
        candidates.append((f"git diff {base_branch}..HEAD", ["git", "diff", f"{base_branch}..HEAD"]))
    else:
        for branch in ["main", "master"]:
            if _branch_exists(root, branch):
                candidates.append((f"git diff {branch}..HEAD", ["git", "diff", f"{branch}..HEAD"]))

    for label, cmd in candidates:
        result = run_command(cmd, cwd=root)
        if result.returncode != 0:
            continue
        if result.stdout.strip():
            return {"diff_source": label, "diff": result.stdout}

    return {"diff_source": "none", "diff": ""}


def run_review(
    paths: ProjectPaths,
    *,
    agent_cmd: str,
    base_branch: str | None = None,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    manifest = load_manifest(paths)
    run_id = manifest.get("run_id") or "unknown"

    diff_info = resolve_review_diff(paths.root, base_branch=base_branch)
    diff_file = paths.reports_dir / f"review_{run_id}.diff"
    review_file = paths.reports_dir / f"review_{run_id}.md"
    summary_file = paths.reports_dir / f"review_{run_id}.json"

    diff_file.write_text(diff_info["diff"], encoding="utf-8")
    checkpoint_id = create_checkpoint(
        paths,
        PHASE_REVIEWING,
        {
            "run_id": run_id,
            "review_artifact": str(review_file.relative_to(paths.root)),
        },
    )
    set_phase(paths, PHASE_REVIEWING, checkpoint_id=checkpoint_id)

    if diff_info["diff_source"] == "none":
        review_file.write_text(
            "# Review\n\nNo diff was detected from cached/working/base branch comparisons.\n",
            encoding="utf-8",
        )
        payload = {
            "status": "done",
            "run_id": run_id,
            "diff_source": "none",
            "artifact": str(review_file.relative_to(paths.root)),
            "generated_at": now_iso(),
        }
        summary_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        manifest["review"] = payload
        save_manifest(paths, manifest)
        return payload

    prompt = (
        f"{REVIEW_PROMPT_TEXT}\n"
        f"Use this diff source: {diff_info['diff_source']}\n"
        f"Diff file path: {diff_file.relative_to(paths.root)}\n"
        "Write a concise but thorough review in markdown to the output file."
    )

    cmd = [
        *shlex.split(agent_cmd),
        "exec",
        "--skip-git-repo-check",
        "-C",
        str(paths.root),
        "-o",
        str(review_file),
        prompt,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(paths.root),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        payload = {
            "status": "failed",
            "run_id": run_id,
            "diff_source": diff_info["diff_source"],
            "artifact": str(review_file.relative_to(paths.root)),
            "generated_at": now_iso(),
            "error": f"review command timeout after {timeout_sec}s",
        }
        summary_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        manifest["review"] = payload
        save_manifest(paths, manifest)
        return payload

    if proc.returncode != 0 or not review_file.exists() or not review_file.read_text(encoding="utf-8").strip():
        payload = {
            "status": "failed",
            "run_id": run_id,
            "diff_source": diff_info["diff_source"],
            "artifact": str(review_file.relative_to(paths.root)),
            "generated_at": now_iso(),
            "error": f"review command failed rc={proc.returncode}",
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
        summary_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        manifest["review"] = payload
        save_manifest(paths, manifest)
        return payload

    payload = {
        "status": "done",
        "run_id": run_id,
        "diff_source": diff_info["diff_source"],
        "artifact": str(review_file.relative_to(paths.root)),
        "generated_at": now_iso(),
    }
    summary_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    manifest["review"] = payload
    save_manifest(paths, manifest)
    return payload
