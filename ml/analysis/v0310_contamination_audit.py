"""Проверка границ в упорядоченном журнале переходов одного потока."""
from __future__ import annotations

import json
from pathlib import Path


def audit(output: Path, transitions=()) -> dict:
    previous = None
    episodes = gaps = runs = 0
    violations = {"episodes": 0, "gaps": 0, "runs": 0}
    for row in transitions:
        if previous is not None:
            same_run = previous["run_id"] == row["run_id"]
            same_episode = same_run and previous["episode_id"] == row["episode_id"]
            before = row["state_before"]
            if not same_run:
                runs += 1
                violations["runs"] += int(before != "observing")
            elif not same_episode:
                episodes += 1
                violations["episodes"] += int(before != "observing")
            elif row["sequence"] <= previous["sequence"]:
                raise ValueError("non_increasing_sequence")
            elif row["sequence"] - previous["sequence"] > 3:
                gaps += 1
                violations["gaps"] += int(before.startswith("pending"))
        previous = row
    failed = any(violations.values())
    result = {
        "status": "FAILED" if failed else "PASSED" if episodes and gaps and runs else "NOT_ASSESSED",
        "contamination_audit_passed": bool(episodes and gaps and runs) and not failed,
        "cross_episode_contamination_count": violations["episodes"] if episodes else None,
        "pending_cross_gap_count": violations["gaps"] if gaps else None,
        "run_boundary_reset_valid": violations["runs"] == 0 if runs else None,
        "future_episode_invariant": None,
        "state_ttl_windows": 3,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    return result
