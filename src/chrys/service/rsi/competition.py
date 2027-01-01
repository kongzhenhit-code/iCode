# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Replay fixed verification policies on paired live drafts without invoking agents or scripts."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chrys.service.rsi import ledger_check, operations_check, selection_check
from chrys.service.rsi.case_runner import VERIFIER_REVISION
from chrys.service.rsi.dataset import RsiCase, RsiDataset, parse_dataset
from chrys.service.rsi.errors import RsiBadRequest, RsiDatasetInvalid
from chrys.service.rsi.route_check import solve_route, validate_route_source
from chrys.service.rsi.script_judge import response_findings
from chrys.service.rsi.verified import BUSINESS_CONTEXT_VERSION, OPERATIONS, route_candidate

# Stable tie order prefers one family over both, then local computation over extraction.
_OPERATION_NAMES = tuple(name for name, _ in OPERATIONS)
_POLICIES = {
    "direct": (),
    "operations": _OPERATION_NAMES,
    "routes": ("route",),
    "all": (*_OPERATION_NAMES, "route"),
}
_TEXT_CHECKS = {"response_contains", "response_not_contains", "response_regex"}


@dataclass(frozen=True, slots=True)
class _Replay:
    solver: str
    reason: str
    calls: int
    passed: dict[str, bool]


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise RsiBadRequest(message)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    _require(len(data) == len(pairs), "Duplicate JSON key in competition input")
    return data


def _replay_rules(trace: dict[str, Any]) -> tuple[bool, bool]:
    """Validate revision markers before deciding which historical rules can apply."""
    context = "business_context_version" in trace
    if "verifier_revision" in trace:
        revision = trace["verifier_revision"]
        _require(type(revision) is int and 1 <= revision <= VERIFIER_REVISION, "Invalid verifier_revision")
        if trace["solver"] in ("stock", "queue", "ledger"):
            _require(context, "Missing business context for this verifier revision")
    if context:
        _require(trace["solver"] in ("stock", "queue", "ledger"), "Unexpected business context version")
        _match(trace, business_context_version=BUSINESS_CONTEXT_VERSION)
    legacy_ledger = "ledger_instruction_version" not in trace
    _require(not (context and trace["solver"] == "ledger" and legacy_ledger), "Missing ledger instruction version")
    if not legacy_ledger:
        _match(trace, solver="ledger", ledger_instruction_version=ledger_check.LEDGER_INSTRUCTION_VERSION)
    return context, legacy_ledger


def _read(text: str) -> dict[str, Any]:
    data = json.loads(text, object_pairs_hook=_unique)
    _require(isinstance(data, dict), "Expected a JSON object")
    return data


def _claim(value: str, seen: set[str]) -> None:
    _require(isinstance(value, str) and bool(value.strip()) and value == value.strip(), "Missing run or session ID")
    _require(value not in seen, "Repeated run or session ID")
    seen.add(value)


def _index(rows: list[dict[str, Any]], expected: set[str]) -> dict[str, dict[str, Any]]:
    by_id = {row["case_id"]: row for row in rows}
    _require(len(rows) == len(by_id) and by_id.keys() == expected, "Missing, duplicate or unexpected cases")
    return by_id


def _match(data: dict[str, Any], **fields: Any) -> None:
    for key, value in fields.items():
        actual = data[key]
        typed = type(actual) in (float, int) if isinstance(value, float) else type(actual) is type(value)
        _require(typed and actual == value, f"Incorrect or inconsistent {key} in competition input")


def _replay_versioned(name: str, prompt: str, draft: str, revision: int) -> tuple[str, str]:
    """Use the input grammar that was available when the draft was recorded."""
    if name == "parallel":
        return operations_check.solve_parallel(prompt, draft, revision=revision)
    if name == "selection":
        return selection_check.solve_selection(prompt, draft, legacy=revision < 5)
    raise ValueError("Unsupported versioned operation")


def _recompute(prompt: str, draft: str, trace: dict[str, Any]) -> str:
    """Verify dispatch and the original decision without seeing the expected answer."""
    spec = trace.get("spec")
    context, legacy_ledger = _replay_rules(trace)
    if len(prompt) <= 32_768 and len(draft) <= 16_384 and draft.strip():
        for name, solve in OPERATIONS:
            if name == "parallel" and trace.get("verifier_revision", 0) < 2:
                continue
            try:
                # Unmarked artifacts must not gain a correction from a more permissive grammar.
                if name == "ledger":
                    answer, reason = ledger_check.solve_ledger(
                        prompt,
                        draft,
                        legacy=legacy_ledger and "verifier_revision" not in trace,
                        context=context or "verifier_revision" in trace,
                    )
                elif name in ("parallel", "selection"):
                    answer, reason = _replay_versioned(name, prompt, draft, trace.get("verifier_revision", 0))
                elif not context and "verifier_revision" not in trace and name in ("stock", "queue"):
                    answer, reason = operations_check.legacy_operation(name, prompt, draft)
                else:
                    answer, reason = solve(prompt, draft)
            except ValueError, OverflowError, RecursionError:
                continue
            _match(trace, solver=name, reason=reason, extra_calls=0)
            _require(spec is None, "Unexpected route specification")
            return answer if reason != "verified" else draft
        if len(prompt) <= 16_384 and route_candidate(prompt):
            _match(trace, solver="route", extra_calls=1)
            if spec is None:
                _require(trace["reason"] in ("ungrounded", "invalid_spec"), "Incomplete route extraction")
                return draft
            _require(isinstance(spec, dict) and validate_route_source(prompt, spec), "Route does not match prompt")
            answer, reason = solve_route(spec, draft)
            _match(trace, reason=reason)
            return answer if reason != "verified" else draft
    _require(spec is None, "Unexpected route specification")
    _match(trace, solver="none", reason="unsupported", extra_calls=0)
    return draft


def _replay(case: RsiCase, row: dict[str, Any], summary: dict[str, Any]) -> _Replay:
    trace = row["verification"]
    _match(trace, policy="all")
    draft = trace["draft"]
    _require(isinstance(draft, str), "Missing original draft")
    final = _recompute(case.prompt, draft, trace)
    _match(trace, winner="computed" if final != draft else "direct")
    _match(row, prompt=case.prompt, response_text=final)

    # Fix the four replies before applying any check. A correction that makes a
    # previously passing draft fail is charged to every policy enabling it.
    solver = trace["solver"]
    replies = {name: final if solver in enabled else draft for name, enabled in _POLICIES.items()}
    results = {text: response_findings(case.expect, response_text=text) for text in set(replies.values())}
    passed = {name: not results[text] for name, text in replies.items()}
    for record in (row, summary):
        _match(
            record,
            passed=passed["all"],
            score=float(passed["all"]),
            attempts=1,
            errored=False,
            error=None,
            first_error=None,
        )
    findings = [{"code": f.code, "message": f.message} for f in results[final]]
    _match(row, findings=findings)
    return _Replay(solver, trace["reason"], trace["extra_calls"], passed)


def _round(
    dataset: RsiDataset, digest: str, path: Path, runs: set[str], sessions: set[str]
) -> tuple[bool, dict[str, _Replay]]:
    card = _read(path.read_text(encoding="utf-8"))
    _claim(card["run_id"], runs)
    _match(card, dataset_id=dataset.dataset_id, total=dataset.sample_count, errored=0, solved_threshold=1.0)
    ids = {case.case_id for case in dataset.cases}
    summaries = _index(card["cases"], ids)
    # Hash and parse the same bytes, preserving raw line endings on every platform.
    raw = path.with_name("cases.jsonl").read_bytes()
    bound = "cases_sha256" in card
    _require(bound == ("dataset_sha256" in card), "Both competition evidence digests are required together")
    if bound:
        _match(card, cases_sha256=hashlib.sha256(raw).hexdigest(), dataset_sha256=digest)
    rows = _index([_read(line.decode("utf-8")) for line in raw.splitlines()], ids)
    replayed = {}
    for case in dataset.cases:
        row = rows[case.case_id]
        _claim(row["session_id"], sessions)
        replayed[case.case_id] = _replay(case, row, summaries[case.case_id])
    passed = sum(item.passed["all"] for item in replayed.values())
    _match(card, passed=passed, score=passed / dataset.sample_count)
    return bound, replayed


def _measure(name: str, rounds: list[dict[str, _Replay]]) -> dict[str, Any]:
    counts, gains = [], []
    by_case: Counter[str] = Counter()
    calls = 0
    for run in rounds:
        counts.append(sum(item.passed[name] for item in run.values()))
        gains.append(counts[-1] - sum(item.passed["direct"] for item in run.values()))
        for key, item in run.items():
            by_case[key] += item.passed[name] - item.passed["direct"]
            if item.solver in _POLICIES[name]:
                calls += item.calls
    regressed = sorted(key for key, gain in by_case.items() if gain < 0)
    blocked = []
    if name != "direct" and min(gains) <= 0:
        blocked.append("no_strict_gain_each_round")
    if regressed:
        blocked.append("case_regression")
    total = len(rounds) * len(by_case)
    return {
        "passed_per_round": counts,
        "passed": sum(counts),
        "total": total,
        "score": sum(counts) / total,
        "worst_gain": min(gains),
        "total_gain": sum(gains),
        "extra_calls": calls,
        "regressed": regressed,
        "blocked_by": blocked,
    }


def compete(dataset_path: Path, scorecards: list[Path]) -> dict[str, Any]:
    """Audit complete, independent --verified all runs and choose a single global policy."""
    _require(len(scorecards) >= 2, "Competition requires at least two rounds")
    runs: set[str] = set()
    sessions: set[str] = set()
    try:
        dataset = parse_dataset(_read(dataset_path.read_text(encoding="utf-8")), source_path=dataset_path.resolve())
        for case in dataset.cases:
            allowed = not case.script and case.raw["evaluation"]["expect"].keys() <= _TEXT_CHECKS
            _require(allowed, "Competition supports only declarative response checks")
        canonical = json.dumps(
            [case.raw for case in dataset.cases], sort_keys=True, ensure_ascii=True, separators=(",", ":")
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        evidence = [_round(dataset, digest, path, runs, sessions) for path in scorecards]
    except OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, RsiDatasetInvalid, re.error:
        raise RsiBadRequest("Invalid competition dataset, scorecard or case record") from None

    _require(len({bound for bound, _ in evidence}) == 1, "Cannot mix legacy and digest-bound competition runs")
    rounds = [run for _, run in evidence]
    policies = {name: _measure(name, rounds) for name in _POLICIES}
    eligible = [name for name in policies if not policies[name]["blocked_by"]]

    def rank(name: str) -> tuple[int, int, int]:
        stats = policies[name]
        return stats["worst_gain"], stats["total_gain"], -stats["extra_calls"]

    diagnostics: dict[str, Counter[str]] = {}
    for run in rounds:
        for item in run.values():
            before, after = item.passed["direct"], item.passed["all"]
            group = diagnostics.setdefault(f"{item.solver}.{item.reason}", Counter())
            group.update(
                draft_failures=int(not before),
                corrected=int(not before and after),
                introduced=int(before and not after),
                remaining=int(not after),
            )
    return {
        "dataset_id": dataset.dataset_id,
        "evidence_bound": evidence[0][0],
        "rounds": len(rounds),
        "cases_per_round": dataset.sample_count,
        "winner": max(eligible, key=rank),
        "policies": policies,
        "diagnostics": {k: dict(v) for k, v in sorted(diagnostics.items())},
    }
