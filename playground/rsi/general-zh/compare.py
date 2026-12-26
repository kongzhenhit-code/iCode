# SPDX-License-Identifier: Apache-2.0

"""Compare two full iCode RSI runs on a fixed holdout for manual review.

Matching IDs cannot verify the prompts or checks. Keep the dataset frozen.
Attempts count case runs, including retries, and do not measure token usage.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_INPUT_ERRORS = (OSError, KeyError, TypeError, ValueError, RecursionError)


@dataclass
class Scorecard:
    dataset: str
    run: str
    ids: set[str]
    passed: set[str]
    attempts: int


class InvalidCard(ValueError):
    """Safe diagnostic without raw scorecard contents."""


def check_score(value: object, expected: float) -> None:
    if type(value) not in (int, float) or value != expected:
        raise InvalidCard("Inconsistent score or threshold")


def load(path: Path) -> Scorecard:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not all(isinstance(data[k], str) and data[k].strip() for k in ("dataset_id", "run_id")):
        raise InvalidCard("Missing dataset or run ID")
    if not isinstance(data["cases"], list) or not data["cases"]:
        raise InvalidCard("Expected a nonempty case list")
    check_score(data["solved_threshold"], 1.0)
    card = Scorecard(data["dataset_id"], data["run_id"].strip(), set(), set(), 0)
    seen = set()
    for row in data["cases"]:
        key = row["case_id"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", key) or key.casefold() in seen:
            raise InvalidCard("Invalid or duplicate case ID")
        seen.add(key.casefold())
        if row["errored"] is not False or row["error"] is not None:
            raise InvalidCard("Unresolved execution error")
        attempts = row["attempts"]
        first_error = row["first_error"]
        initial = attempts == 1 and first_error is None
        retry = attempts == 2 and isinstance(first_error, str)
        if type(attempts) is not int or not (initial or retry):
            raise InvalidCard("Inconsistent retry history")
        if not isinstance(row["passed"], bool):
            raise InvalidCard("Expected a boolean case outcome")
        check_score(row["score"], float(row["passed"]))
        card.ids.add(key)
        if row["passed"]:
            card.passed.add(key)
        card.attempts += attempts
    total, passed = len(card.ids), len(card.passed)
    for field, count in (("total", total), ("passed", passed), ("errored", 0)):
        if type(data[field]) is not int or data[field] != count:
            raise InvalidCard("Inconsistent summary counts")
    check_score(data["score"], passed / total)
    return card


def edit_budget(snapshot: Path, epochs: int) -> dict[str, int | bool]:
    """Check a materialized candidate against a shrinking per-round edit cap."""
    meta = json.loads((snapshot / "meta.json").read_text(encoding="utf-8"))
    edits = json.loads((snapshot / "mutations.json").read_text(encoding="utf-8"))["mutations"]
    epoch = meta["epoch"]
    if type(epoch) is not int or not 1 <= epoch <= epochs:
        raise InvalidCard("Expected a candidate epoch within the planned run")
    if not isinstance(edits, list) or not edits or type(meta["mutation_count"]) is not int:
        raise InvalidCard("Expected a nonempty candidate snapshot")
    allowed = {"append_instructions", "upsert_inline_skill", "remove_inline_skill"}
    if len(edits) != meta["mutation_count"] or any(e["kind"] not in allowed for e in edits):
        raise InvalidCard("Inconsistent or unsupported candidate edits")
    # Start at iCode's four-edit limit. Reserve the last round for a single change.
    limit = 1 if epochs == 1 else 4 - 3 * (epoch - 1) // (epochs - 1)
    return {"epoch": epoch, "edits": len(edits), "limit": limit, "within_limit": len(edits) <= limit}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--snapshot", type=Path, help="Candidate directory with meta.json and mutations.json")
    parser.add_argument("--epochs", type=int, help="Total planned optimization rounds, required with --snapshot")
    parser.add_argument("--min-gain", type=int, default=1, help="Minimum newly passed cases (default 1)")
    parser.add_argument(
        "--max-extra-attempts", type=int, default=0, help="Allowed increase in total attempts (default 0)"
    )
    args = parser.parse_args(argv)
    if args.min_gain < 1 or args.max_extra_attempts < 0:
        parser.error("Require --min-gain >= 1 and --max-extra-attempts >= 0")
    if (args.snapshot is None) != (args.epochs is None):
        parser.error("Provide --snapshot and --epochs together")
    try:
        base, new = load(args.baseline), load(args.candidate)
        edits = edit_budget(args.snapshot, args.epochs) if args.snapshot is not None else None
    except InvalidCard as exc:
        parser.error(str(exc))
    except _INPUT_ERRORS:
        parser.error("Cannot read a complete iCode scorecard or candidate snapshot")
    if base.dataset != new.dataset or base.ids != new.ids:
        parser.error("Dataset or case IDs differ")
    gained = new.passed - base.passed
    regressed = base.passed - new.passed
    within_budget = new.attempts - base.attempts <= args.max_extra_attempts
    review = (
        not regressed and len(gained) >= args.min_gain and within_budget and (edits is None or edits["within_limit"])
    )
    report = {
        "decision": "review" if review else "keep_baseline",
        "total": len(base.ids),
        "baseline_passed": len(base.passed),
        "candidate_passed": len(new.passed),
        "baseline_attempts": base.attempts,
        "candidate_attempts": new.attempts,
        "edit_budget": edits,
        "gained": sorted(gained),
        "regressed": sorted(regressed),
    }
    sys.stdout.write(json.dumps(report) + "\n")
    return 0 if review else 1


if __name__ == "__main__":
    raise SystemExit(main())
