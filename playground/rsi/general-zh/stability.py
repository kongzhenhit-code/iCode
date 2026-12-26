# SPDX-License-Identifier: Apache-2.0

"""Check repeated iCode RSI evaluations before reviewing a candidate.

Use a fresh run ID per scorecard. Optionally include a second dataset with the
same case IDs and changed inputs. No prompts or model responses are printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from compare import InvalidCard, Scorecard, load


def summarize(cards: list[Scorecard]) -> dict:
    counts = Counter(key for card in cards for key in card.passed)
    totals = [len(card.passed) for card in cards]
    return {
        "all_runs": sorted(key for key, n in counts.items() if n == len(cards)),
        "inconsistent": sorted(key for key, n in counts.items() if n < len(cards)),
        "never": sorted(cards[0].ids - counts.keys()),
        "passes": {key: counts[key] for key in sorted(cards[0].ids)},
        "total_passes": sum(totals),
        "pass_range": max(totals) - min(totals),
        "attempts": sum(card.attempts for card in cards),
    }


def compare_group(base: list[Scorecard], candidate: list[Scorecard]) -> dict:
    before, after = summarize(base), summarize(candidate)
    regressed = sorted(key for key, count in before["passes"].items() if after["passes"][key] < count)
    stable_gain = sorted(set(after["all_runs"]) - set(before["all_runs"]))
    lost_stability = sorted(set(before["all_runs"]) - set(after["all_runs"]))
    gain = after["total_passes"] - before["total_passes"]
    # A conservative screen, not a confidence interval. Compare in integer units.
    exceeds_spread = gain > len(base) * before["pass_range"]
    return {
        "baseline": before,
        "candidate": after,
        "regressed": regressed,
        "lost_stability": lost_stability,
        "newly_stable": stable_gain,
        "gain_exceeds_baseline_range": exceeds_spread,
    }


def evaluate(groups: dict[str, tuple[list[Scorecard], list[Scorecard]]], extra: int) -> dict:
    first = groups["original"][0][0]
    rounds = len(groups["original"][0])
    runs: set[str] = set()
    report = {}
    blockers = []
    useful_gain = False
    for label, (base, candidate) in groups.items():
        if rounds < 2 or len(base) != rounds or len(candidate) != rounds:
            raise InvalidCard("Use the same number of complete runs per group, at least two")
        if label == "shifted" and first.dataset == base[0].dataset:
            raise InvalidCard("Use a distinct dataset ID for changed inputs")
        for card in base + candidate:
            if card.dataset != base[0].dataset or card.ids != first.ids:
                raise InvalidCard("Dataset or case IDs differ within a group, or cases are not paired")
            if card.run in runs:
                raise InvalidCard("Duplicate run ID. Supply independent runs")
            runs.add(card.run)
        result = compare_group(base, candidate)
        report[label] = result
        if result["regressed"]:
            blockers.append(f"{label}:regression")
        if result["candidate"]["attempts"] - result["baseline"]["attempts"] > extra:
            blockers.append(f"{label}:retry_budget")
        if result["newly_stable"] and result["gain_exceeds_baseline_range"]:
            useful_gain = True
    if not useful_gain:
        blockers.append("no_stable_gain_above_baseline_range")
    if "shifted" in report:
        for version in ("baseline", "candidate"):
            normal = set(report["original"][version]["all_runs"])
            changed = set(report["shifted"][version]["all_runs"])
            report["shifted"][version]["stable_only_on_original"] = sorted(normal - changed)
    return {
        "decision": "keep_baseline" if blockers else "review",
        "runs_per_version": rounds,
        "blockers": blockers,
        "groups": report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "candidate", "shifted-baseline", "shifted-candidate"):
        parser.add_argument(f"--{name}", nargs="+", required=not name.startswith("shifted"), type=Path, metavar="JSON")
    parser.add_argument("--max-extra-attempts", type=int, default=0, help="Extra attempts allowed per dataset")
    args = parser.parse_args(argv)
    if args.max_extra_attempts < 0:
        parser.error("Require a nonnegative retry budget")
    if bool(args.shifted_baseline) != bool(args.shifted_candidate):
        parser.error("Supply both shifted groups or neither")
    try:
        groups = {"original": ([load(p) for p in args.baseline], [load(p) for p in args.candidate])}
        if args.shifted_baseline:
            groups["shifted"] = ([load(p) for p in args.shifted_baseline], [load(p) for p in args.shifted_candidate])
        report = evaluate(groups, args.max_extra_attempts)
    except InvalidCard as exc:
        parser.error(str(exc))
    except OSError, KeyError, TypeError, ValueError, RecursionError:
        parser.error("Cannot read a complete iCode scorecard")
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
    return 0 if report["decision"] == "review" else 1


if __name__ == "__main__":
    raise SystemExit(main())
