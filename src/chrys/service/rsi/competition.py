# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Replay fixed verification policies on paired live drafts without invoking agents or scripts."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chrys.service.rsi.dataset import RsiCase, RsiDataset, parse_dataset
from chrys.service.rsi.errors import RsiBadRequest, RsiDatasetInvalid
from chrys.service.rsi.route_check import solve_route, validate_route_source
from chrys.service.rsi.scorecard_usage import RoundUsage, http_budget_report, read_usage, usage_report
from chrys.service.rsi.script_judge import response_findings
from chrys.service.rsi.verified import OPERATIONS, route_candidate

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
    checked: bool
    changed: bool


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise RsiBadRequest(message)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    _require(len(data) == len(pairs), "Duplicate JSON key in competition input")
    return data


def _read(text: str) -> dict[str, Any]:
    data = json.loads(text, object_pairs_hook=_unique)
    _require(isinstance(data, dict), "Expected a JSON object")
    return data


def _claim(value: str, seen: set[str]) -> None:
    _require(isinstance(value, str) and bool(value.strip()) and value == value.strip(), "Missing run or session ID")
    _require(value not in seen, "Repeated run or session ID")
    seen.add(value)


def _execution(record: dict[str, Any]) -> str | None:
    if "execution_sha256" not in record:
        return None
    digest = record["execution_sha256"]
    _require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) is not None, "Invalid execution_sha256")
    return digest


def _revision(record: dict[str, Any]) -> int | None:
    if "verifier_revision" not in record:
        return None
    from chrys.service.rsi import case_runner

    value = record["verifier_revision"]
    # Earlier runners did not publish their revision. They predate the
    # parallel scheduler and cannot replay a later solver generation.
    latest = getattr(case_runner, "VERIFIER_REVISION", 1)
    _require(type(value) is int and value >= 1, "Unsupported verifier_revision")
    if value > latest:
        revision = str(value) if value <= 999_999 else "out of range"
        raise RsiBadRequest(
            f"Unsupported verifier_revision ({revision}). This build supports up to {latest}. "
            "Replay the unmodified evidence with the original verifier build."
        )
    return value


@dataclass(slots=True)
class _Batch:
    """All rounds, including an optional holdout, share one execution context."""

    verified: str
    runs: set[str] = field(default_factory=set)
    sessions: set[str] = field(default_factory=set)
    execution: str | None = None
    revision: int | None = None
    legacy_markers: dict[str, bool] = field(default_factory=dict)
    legacy_dispatch: dict[str, str] = field(default_factory=dict)
    baseline_usage: list[RoundUsage] = field(default_factory=list)
    verified_usage: list[RoundUsage] = field(default_factory=list)

    def claim_round(self, card: dict[str, Any], *, bound: bool) -> None:
        digest = _execution(card)
        _require(digest is None or bound, "execution_sha256 requires dataset and case digests")
        _require(not self.runs or digest == self.execution, "Inconsistent execution_sha256 across runs")
        revision = _revision(card)
        _require(not self.runs or revision == self.revision, "Inconsistent verifier_revision across runs")
        self.revision = revision
        _claim(card["run_id"], self.runs)
        self.execution = digest

    def check_trace(self, case: RsiCase, trace: dict[str, Any]) -> None:
        _require(_revision(trace) == self.revision, "Inconsistent verifier_revision in case evidence")
        if self.revision is not None:
            return

        # Historical records only identify a grammar when the solver accepted
        # the request. Blank and oversized drafts bypass dispatch entirely.
        draft = trace["draft"]
        if len(case.prompt) > 32_768 or not draft.strip() or len(draft) > 16_384:
            return
        solver = trace["solver"]
        previous = self.legacy_dispatch.setdefault(case.prompt, solver)
        _require(previous == solver, "Inconsistent legacy verifier dispatch for the same prompt")
        if solver in ("stock", "queue", "ledger"):
            self.note_marker("business_context_version", "business_context_version" in trace)
            if solver == "ledger":
                self.note_marker("ledger_instruction_version", "ledger_instruction_version" in trace)
        elif solver == "none":
            # An older grammar may have declined an otherwise valid prompt.
            # Check only recognition. Never substitute a newly computed answer.
            for name, solve in OPERATIONS:
                if name not in ("stock", "queue", "ledger"):
                    continue
                try:
                    solve(case.prompt, draft)
                except ValueError, OverflowError, RecursionError:
                    continue
                self.note_marker("business_context_version", False)
                break

    def note_marker(self, name: str, present: bool) -> None:
        _require(self.legacy_markers.setdefault(name, present) == present, f"Inconsistent legacy {name}")


def _index(rows: list[dict[str, Any]], expected: set[str]) -> dict[str, dict[str, Any]]:
    by_id = {row["case_id"]: row for row in rows}
    _require(len(rows) == len(by_id) and by_id.keys() == expected, "Missing, duplicate or unexpected cases")
    return by_id


def _match(data: dict[str, Any], **fields: Any) -> None:
    for key, value in fields.items():
        actual = data[key]
        typed = type(actual) in (float, int) if isinstance(value, float) else type(actual) is type(value)
        if key == "solver" and not (typed and actual == value):
            raise RsiBadRequest(
                "Incorrect or inconsistent solver in competition input. "
                "Check the original verifier build and the recorded dispatch."
            )
        _require(typed and actual == value, f"Incorrect or inconsistent {key} in competition input")


def _recompute(prompt: str, draft: str, trace: dict[str, Any]) -> str:
    """Verify dispatch and the original decision without seeing the expected answer."""
    spec = trace.get("spec")
    if len(prompt) <= 32_768 and len(draft) <= 16_384 and draft.strip():
        for name, solve in OPERATIONS:
            try:
                answer, reason = solve(prompt, draft)
            except ValueError, OverflowError, RecursionError:
                continue
            _match(trace, solver=name, reason=reason, extra_calls=0)
            _require(spec is None, "Unexpected route specification")
            return answer if reason != "verified" else draft
        if trace["policy"] == "all" and len(prompt) <= 16_384 and route_candidate(prompt):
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


def _check_verification_costs(card: dict[str, Any], rows: dict[str, dict[str, Any]]) -> None:
    """Only single-attempt rows can enter a competition. Older runs have neither cost field."""
    if "verification_extra_calls" not in card and all("verification_attempts" not in row for row in rows.values()):
        return
    calls = 0
    for row in rows.values():
        attempts = row["verification_attempts"]
        _require(isinstance(attempts, list) and len(attempts) == 1, "Expected exactly one verification attempt")
        trace = row["verification"]
        _require(isinstance(attempts[0], dict), "Missing verification attempt")
        _match(
            attempts[0],
            policy=trace["policy"],
            solver=trace["solver"],
            reason=trace["reason"],
            extra_calls=trace["extra_calls"],
        )
        calls += trace["extra_calls"]
    _match(card, verification_extra_calls=calls)


def _replay(case: RsiCase, row: dict[str, Any], summary: dict[str, Any]) -> _Replay:
    trace = row["verification"]
    verified = trace["policy"]
    draft = trace["draft"]
    _require(isinstance(draft, str), "Missing original draft")
    final = _recompute(case.prompt, draft, trace)
    _match(trace, winner="computed" if final != draft else "direct")
    _match(row, prompt=case.prompt, response_text=final)

    # Fix replies before applying any check. Local-only runs have no evidence
    # for extraction, even when every route draft happened to pass.
    solver = trace["solver"]
    replies = {name: final if solver in _POLICIES[name] else draft for name in _available(verified)}
    results = {text: response_findings(case.expect, response_text=text) for text in set(replies.values())}
    passed = {name: not results[text] for name, text in replies.items()}
    _check_score(row, summary, passed[verified])
    findings = [{"code": f.code, "message": f.message} for f in results[final]]
    _match(row, findings=findings)
    checked = solver != "none" and (solver != "route" or trace.get("spec") is not None)
    return _Replay(solver, trace["reason"], trace["extra_calls"], passed, checked, final != draft)


def _check_score(row: dict[str, Any], summary: dict[str, Any], ok: bool) -> None:
    for record in (row, summary):
        _match(
            record,
            passed=ok,
            score=float(ok),
            attempts=1,
            errored=False,
            error=None,
            first_error=None,
        )


def _available(verified: str) -> tuple[str, ...]:
    _require(verified in ("all", "operations"), "Expected all or operations as the verification policy")
    return tuple(_POLICIES) if verified == "all" else ("direct", "operations")


def _records(
    dataset: RsiDataset, digest: str, path: Path, *, usage: list[RoundUsage]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]], bool]:
    card = _read(path.read_text(encoding="utf-8"))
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
    usage.append(read_usage(card, rows, bound=bound))
    return card, rows, summaries, bound


def _round(dataset: RsiDataset, digest: str, path: Path, batch: _Batch) -> tuple[bool, dict[str, _Replay]]:
    card, rows, summaries, bound = _records(dataset, digest, path, usage=batch.verified_usage)
    for record in (card, *rows.values()):
        _require(
            {"baseline_for", "reference_execution_sha256"}.isdisjoint(record), "Mixed verified and baseline evidence"
        )
    batch.claim_round(card, bound=bound)
    replayed = {}
    for case in dataset.cases:
        row = rows[case.case_id]
        _claim(row["session_id"], batch.sessions)
        _match(row["verification"], policy=batch.verified)
        _require(_execution(row["verification"]) == batch.execution, "Inconsistent execution_sha256 in verification")
        replayed[case.case_id] = _replay(case, row, summaries[case.case_id])
        batch.check_trace(case, row["verification"])
    passed = sum(item.passed[batch.verified] for item in replayed.values())
    _match(card, passed=passed, score=passed / dataset.sample_count)
    _check_verification_costs(card, rows)
    return bound, replayed


def _measure(name: str, rounds: list[dict[str, _Replay]], *, consistency: bool, budget: int | None) -> dict[str, Any]:
    counts, gains = [], []
    by_case: Counter[str] = Counter()
    calls: list[int] = []
    for run in rounds:
        counts.append(sum(item.passed[name] for item in run.values()))
        gains.append(counts[-1] - sum(item.passed["direct"] for item in run.values()))
        calls.append(sum(item.calls for item in run.values() if item.solver in _POLICIES[name]))
        for key, item in run.items():
            by_case[key] += item.passed[name] - item.passed["direct"]
    regressed = sorted(key for key, gain in by_case.items() if gain < 0)
    blocked = []
    if name != "direct" and min(gains) <= 0:
        blocked.append("no_strict_gain_each_round")
    if regressed:
        blocked.append("case_regression")
    if budget is not None and max(calls) > budget:
        blocked.append("extra_call_budget_exceeded")
    total = len(rounds) * len(by_case)
    stats: dict[str, Any] = {
        "passed_per_round": counts,
        "passed": sum(counts),
        "total": total,
        "score": sum(counts) / total,
        "worst_gain": min(gains),
        "total_gain": sum(gains),
        "extra_calls": sum(calls),
        "regressed": regressed,
        "blocked_by": blocked,
    }
    if consistency:
        stats["passed_all_rounds"] = sum(all(run[key].passed[name] for run in rounds) for key in by_case)
    if budget is not None:
        stats["extra_calls_per_round"] = calls
    return stats


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _reject_fraction(_: str) -> None:
    # The table protocols use integers or strings. Never round a literal
    # through a binary float when deciding whether two inputs are identical.
    raise ValueError("Expected an integer in the protocol object")


def _ledger_table(data: dict[str, Any]) -> dict[str, Any]:
    """Reorder validated columns and their cells together, retaining every original token."""
    columns = sorted(data["columns"])
    rows = []
    for row in data["rows"]:
        fields = dict(zip(data["columns"], row.split(), strict=True))
        rows.append([fields[column] for column in columns])
    return {**data, "columns": columns, "rows": sorted(rows)}


def _unordered_table(data: dict[str, Any], size: int) -> dict[str, Any] | None:
    """Canonicalize only the outer records whose protocol defines an independent ordering."""
    from chrys.service.rsi import ledger_check, operations_check, selection_check

    schema = data["schema"]
    if schema == "selection_v1" and size <= 16_384:
        selection_check.parse_selection(data)
        return {**data, "items": sorted(data["items"])}
    if size > 32_768:
        return None
    if schema == "ledger_v1":
        ledger_check.validate_ledger_table(data)
        return _ledger_table(data)
    if schema not in ("stock_v1", "queue_v1", "parallel_v1"):
        return None
    return {**data, "rows": operations_check.validate_operation_table(data)}


def _protocol_keys(prompt: str, *, include_object: bool) -> tuple[str | None, str | None]:
    """Keep the broad holdout object key separate from the validated table key."""
    if not prompt.lstrip().startswith("{"):
        from chrys.service.rsi.selection_check import selection_prompt_key

        return None, selection_prompt_key(prompt)
    raw = None
    try:
        data = json.loads(
            prompt, object_pairs_hook=_unique, parse_float=_reject_fraction, parse_constant=_reject_fraction
        )
        if isinstance(data, dict) and isinstance(data.get("schema"), str):
            if include_object:
                raw = json.dumps(data, sort_keys=True, ensure_ascii=True)
            if table := _unordered_table(data, len(prompt)):
                return raw, json.dumps(table, sort_keys=True, ensure_ascii=True)
    except ValueError, RsiBadRequest, RecursionError:
        # An unsupported table keeps the original text and any parsed object key.
        pass
    return raw, None


def _prompt_keys(dataset: RsiDataset) -> set[tuple[str, str]]:
    """Keep the text check and also recognize reserialized protocol objects."""
    keys = set()
    for case in dataset.cases:
        keys.add(("text", _normalize(case.prompt)))
        raw, table = _protocol_keys(case.prompt, include_object=True)
        if raw is not None:
            keys.add(("protocol", raw))
        if table is not None:
            keys.add(("table", table))
    return keys


def _dataset_digest(dataset: RsiDataset) -> str:
    raw = json.dumps([case.raw for case in dataset.cases], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _read_rounds[T](group: str, paths: list[Path], read: Callable[[Path], T]) -> list[T]:
    """Locate a rejected round in CLI order without printing file names or case contents."""
    results = []
    for position, path in enumerate(paths, start=1):
        try:
            results.append(read(path))
        except RsiBadRequest as exc:
            raise RsiBadRequest(f"{group} round {position}: {exc.message}") from None
    return results


def _load(
    dataset_path: Path,
    scorecards: list[Path],
    batch: _Batch,
    *,
    require_bound: bool,
    development: RsiDataset | None = None,
) -> tuple[RsiDataset, list[dict[str, _Replay]], bool]:
    _require(len(scorecards) >= 2, "Competition requires at least two rounds per dataset")
    try:
        dataset = parse_dataset(_read(dataset_path.read_text(encoding="utf-8")), source_path=dataset_path.resolve())
        if development is not None:
            _require(_normalize(dataset.dataset_id) != _normalize(development.dataset_id), "Repeated dataset ID")
            _require(_prompt_keys(development).isdisjoint(_prompt_keys(dataset)), "Overlapping holdout prompts")
        for case in dataset.cases:
            _require(case.workdir is None, "Cannot compare workdir inputs without a content digest")
            allowed = not case.script and case.raw["evaluation"]["expect"].keys() <= _TEXT_CHECKS
            _require(allowed, "Competition supports only declarative response checks")
        digest = _dataset_digest(dataset)
        group = "verified" if development is None else "holdout"
        evidence = _read_rounds(group, scorecards, lambda path: _round(dataset, digest, path, batch))
    except OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, RsiDatasetInvalid, re.error:
        raise RsiBadRequest("Invalid competition dataset, scorecard or case record") from None

    _require(len({bound for bound, _ in evidence}) == 1, "Cannot mix legacy and digest-bound competition runs")
    bound = evidence[0][0]
    _require(not require_bound or bound, "Holdout confirmation requires digest-bound runs for both datasets")
    return dataset, [run for _, run in evidence], bound


def compete(
    dataset_path: Path,
    scorecards: list[Path],
    *,
    holdout_dataset: Path | None = None,
    holdout_runs: list[Path] | None = None,
    max_extra_calls_per_round: int | None = None,
    max_model_http_per_case: int | None = None,
    verified: str = "all",
) -> dict[str, Any]:
    """Select on development drafts, then optionally confirm that one policy on fresh drafts."""
    _require((holdout_dataset is None) == (holdout_runs is None), "Pass --holdout-dataset and --holdout-runs together")
    budget = max_extra_calls_per_round
    _require(budget is None or (type(budget) is int and budget >= 0), "Call budget must be a non-negative integer")
    available = _available(verified)
    batch = _Batch(verified=verified)
    confirm = holdout_dataset is not None
    dataset, rounds, bound = _load(dataset_path, scorecards, batch, require_bound=confirm)
    policies = {name: _measure(name, rounds, consistency=confirm, budget=budget) for name in available}
    eligible = [name for name in policies if not policies[name]["blocked_by"]]

    def rank(name: str) -> tuple[int, int, int]:
        stats = policies[name]
        return stats["worst_gain"], stats["total_gain"], -stats["extra_calls"]

    diagnostics: dict[str, Counter[str]] = {}
    for run in rounds:
        for item in run.values():
            before, after = item.passed["direct"], item.passed[verified]
            group = diagnostics.setdefault(f"{item.solver}.{item.reason}", Counter())
            group.update(
                draft_failures=int(not before),
                corrected=int(not before and after),
                introduced=int(before and not after),
                remaining=int(not after),
            )
    selected = max(eligible, key=rank)
    result: dict[str, Any] = {
        "dataset_id": dataset.dataset_id,
        "evidence_bound": bound,
        "rounds": len(rounds),
        "cases_per_round": dataset.sample_count,
        "winner": selected,
        "policies": policies,
        "diagnostics": {k: dict(v) for k, v in sorted(diagnostics.items())},
    }
    if batch.execution is not None:
        result["execution_sha256"] = batch.execution
    if batch.revision is not None:
        result["verifier_revision"] = batch.revision
    if verified != "all":
        result["verified"] = verified
    if budget is not None:
        result["max_extra_calls_per_round"] = budget
    if holdout_dataset is None or holdout_runs is None:
        result.update(http_budget_report(max_model_http_per_case, development=batch.verified_usage))
        return result

    # Never rank the holdout. Only the development choice can displace direct.
    held, checks, held_bound = _load(holdout_dataset, holdout_runs, batch, require_bound=True, development=dataset)
    # Both datasets share the same batch so run and session IDs cannot be reused.
    result.update(
        http_budget_report(
            max_model_http_per_case,
            development=batch.verified_usage[: len(rounds)],
            holdout=batch.verified_usage[len(rounds) :],
        )
    )
    compared = {"direct": _measure("direct", checks, consistency=True, budget=budget)}
    if selected == "direct":
        status, reasons = "no_candidate", ["no_eligible_development_policy"]
    else:
        compared[selected] = _measure(selected, checks, consistency=True, budget=budget)
        reasons = compared[selected]["blocked_by"]
        status = "rejected" if reasons else "confirmed"
    result["development_winner"] = selected
    result["winner"] = "direct" if reasons else selected
    result["holdout"] = {
        "dataset_id": held.dataset_id,
        "evidence_bound": held_bound,
        "rounds": len(checks),
        "cases_per_round": held.sample_count,
        "status": status,
        "blocked_by": reasons,
        "policies": compared,
    }
    return result


def _baseline(dataset: RsiDataset, digest: str, path: Path, batch: _Batch) -> dict[str, bool]:
    card, rows, summaries, bound = _records(dataset, digest, path, usage=batch.baseline_usage)
    _require(bound, "Direct comparisons require digest-bound baseline runs")
    _claim(card["run_id"], batch.runs)
    verified_fields = {
        "verifier_revision",
        "verification",
        "verification_attempts",
        "verification_extra_calls",
        "execution_sha256",
    }
    for record in (card, *rows.values()):
        _require(verified_fields.isdisjoint(record), "Mixed baseline and verified evidence")
        _match(record, baseline_for=batch.verified, reference_execution_sha256=batch.execution)

    results = {}
    for case in dataset.cases:
        row = rows[case.case_id]
        _claim(row["session_id"], batch.sessions)
        reply = row["response_text"]
        _require(isinstance(reply, str), "Missing direct response")
        findings = response_findings(case.expect, response_text=reply)
        _match(row, prompt=case.prompt, findings=[{"code": f.code, "message": f.message} for f in findings])
        _check_score(row, summaries[case.case_id], not findings)
        results[case.case_id] = not findings
    passed = sum(results.values())
    _match(card, passed=passed, score=passed / dataset.sample_count)
    return results


def _totals(rounds: list[dict[str, bool]]) -> dict[str, Any]:
    counts = [sum(run.values()) for run in rounds]
    cases = rounds[0].keys()
    return {
        "passed_per_round": counts,
        "passed": sum(counts),
        "total": len(counts) * len(cases),
        "passed_all_rounds": sum(all(run[key] for run in rounds) for key in cases),
        "perfect_rounds": [i for i, count in enumerate(counts, 1) if count == len(cases)],
    }


def _pass_frequency(passes: int, rounds: int) -> str:
    """Describe observed results only, without extrapolating a success probability."""
    if not passes:
        return "never"
    return "always" if passes == rounds else "sometimes"


def _difference(before: list[dict[str, bool]], after: list[dict[str, bool]]) -> dict[str, Any]:
    pairs = list(zip(before, after, strict=True))
    gains = [sum(b.values()) - sum(a.values()) for a, b in pairs]
    changes = {}
    reliability: dict[str, list[str]] = {}
    for key in sorted(before[0]):
        old = sum(run[key] for run in before)
        new = sum(run[key] for run in after)
        changes[key] = new - old
        transition = f"{_pass_frequency(old, len(pairs))}_to_{_pass_frequency(new, len(pairs))}"
        reliability.setdefault(transition, []).append(key)
    regressed = sorted(key for key, gain in changes.items() if gain < 0)
    return {
        "gain_per_round": gains,
        "total_gain": sum(gains),
        "improved": sorted(key for key, gain in changes.items() if gain > 0),
        "regressed": regressed,
        "reliability": dict(sorted(reliability.items())),
        "strict_gain": min(gains) > 0 and not regressed,
    }


def _omission_groups(dataset: RsiDataset) -> dict[str, list[str]]:
    """Keep exact duplicates together and require at least one prompt to remain."""
    groups: dict[str, list[str]] = {}
    for case in dataset.cases:
        groups.setdefault(case.prompt, []).append(case.case_id)
    return groups if len(groups) > 1 else {}


def _protocol_groups(exact: dict[str, list[str]]) -> dict[str, list[str]]:
    """Parse each distinct prompt once. Keep arbitrary text and unknown schemas exact."""
    representatives: dict[str, str] = {}
    aliases = {}
    for prompt in exact:
        if len(prompt) > 32_768:
            continue
        try:
            _, table = _protocol_keys(prompt, include_object=False)
        except KeyError, TypeError, OverflowError:
            # Optional grouping must not invalidate a scored free-text case.
            continue
        if table is not None:
            first = representatives.setdefault(table, prompt)
            if first != prompt:
                aliases[prompt] = first
    if not aliases:
        return {}
    merged: dict[str, list[str]] = {}
    for prompt, ids in exact.items():
        merged.setdefault(aliases.get(prompt, prompt), []).extend(ids)
    return merged


def _leave_one_out(
    before: list[dict[str, bool]],
    after: list[dict[str, bool]],
    difference: dict[str, Any],
    groups: dict[str, list[str]],
) -> dict[str, int | bool] | None:
    """Omit each group across all rounds, keeping the original pairing."""
    if len(groups) < 2:
        return None
    rounds = list(zip(difference["gain_per_round"], before, after, strict=True))
    regressed = set(difference["regressed"])
    positive_count = stable_count = strict_count = 0
    for ids in groups.values():
        # Subtract the omitted rows' contribution. Every remaining ID keeps its own cumulative change.
        positive = all(gain > sum(b[key] - a[key] for key in ids) for gain, a, b in rounds)
        stable = not regressed or sum(key in regressed for key in ids) == len(regressed)
        positive_count += positive
        stable_count += stable
        strict_count += positive and stable
    return {
        "all_rounds_positive_count": positive_count,
        "no_regression_count": stable_count,
        "strict_gain_count": strict_count,
        "strict_gain_for_all_omissions": strict_count == len(groups),
        "strict_gain_lost": difference["strict_gain"] and strict_count < len(groups),
    }


def _strict_pairing_omissions(
    baseline: list[dict[str, bool]],
    verified: list[dict[str, bool]],
    groups: dict[str, list[str]],
    regressed: set[str],
) -> int:
    """Count omissions where even the weakest verified round beats the strongest direct round."""

    def remaining(rounds: list[tuple[dict[str, bool], int]], ids: list[str]) -> list[int]:
        return [total - sum(row[key] for key in ids) for row, total in rounds]

    direct = [(row, sum(row.values())) for row in baseline]
    checked = [(row, sum(row.values())) for row in verified]
    # A regression disappears only if its ID belongs to the omitted prompt.
    return sum(
        regressed.issubset(ids) and min(remaining(checked, ids)) > max(remaining(direct, ids))
        for ids in groups.values()
    )


def _omission_reports(
    dataset: RsiDataset,
    baseline: list[dict[str, bool]],
    drafts: list[dict[str, bool]],
    verified: list[dict[str, bool]],
    independent: dict[str, Any],
    paired: dict[str, Any],
) -> dict[str, Any]:
    def evaluate(groups: dict[str, list[str]]) -> dict[str, Any]:
        return {
            "omissions": len(groups) if len(groups) > 1 else 0,
            "independent": _leave_one_out(baseline, verified, independent, groups),
            "paired": _leave_one_out(drafts, verified, paired, groups),
        }

    exact = _omission_groups(dataset)
    reports = {"leave_one_out": evaluate(exact)}
    if (summary := reports["leave_one_out"]["independent"]) is not None:
        summary["strict_gain_for_all_pairings_count"] = _strict_pairing_omissions(
            baseline, verified, exact, set(independent["regressed"])
        )
    if merged := _protocol_groups(exact):
        reports["protocol_leave_one_out"] = {
            "exact_prompts": len(exact),
            "groups": len(merged),
            **evaluate(merged),
        }
    return reports


def _pairing_sensitivity(direct: list[int], verified: list[int], *, has_regression: bool) -> dict[str, int | bool]:
    """Bound the smallest round gain over one-to-one matchings of independent runs."""
    lower = min(verified) - max(direct)
    # Matching in sorted order maximizes the minimum difference. Swapping a crossed pair
    # gives the larger baseline the larger verified score without worsening the smaller gain.
    upper = min(b - a for a, b in zip(sorted(direct), sorted(verified), strict=True))
    depends = lower <= 0 < upper
    return {
        "worst_gain_lower_bound": lower,
        "worst_gain_upper_bound": upper,
        "round_gain_depends_on_order": depends,
        "strict_gain_for_all_pairings": lower > 0 and not has_regression,
        "strict_gain_depends_on_order": depends and not has_regression,
    }


def _verification_summary(
    runs: list[dict[str, _Replay]], baseline: list[dict[str, bool]], policy: str
) -> tuple[dict[str, Any], dict[str, list[int]]]:
    """Decompose each independent gain by check status and by same-draft transitions."""
    skipped: Counter[str] = Counter()
    attribution: dict[str, list[int]] = {
        "draft_gain_per_round": [],
        "checked_gain_per_round": [],
        "unchecked_gain_per_round": [],
        "corrected_per_round": [],
        "introduced_per_round": [],
        "unchecked_decisive_rounds": [],
        "gain_without_net_correction_rounds": [],
    }
    for number, (run, reference) in enumerate(zip(runs, baseline, strict=True), 1):
        draft_gain = checked_gain = unchecked_gain = corrected = introduced = 0
        for key, row in run.items():
            before, after = row.passed["direct"], row.passed[policy]
            draft_gain += before - reference[key]
            if row.checked:
                checked_gain += after - reference[key]
            else:
                unchecked_gain += after - reference[key]
                skipped[f"{row.solver}.{row.reason}"] += 1
            corrected += int(not before and after)
            introduced += int(before and not after)
        attribution["draft_gain_per_round"].append(draft_gain)
        attribution["checked_gain_per_round"].append(checked_gain)
        attribution["unchecked_gain_per_round"].append(unchecked_gain)
        attribution["corrected_per_round"].append(corrected)
        attribution["introduced_per_round"].append(introduced)
        if checked_gain + unchecked_gain > 0:
            if checked_gain <= 0:
                attribution["unchecked_decisive_rounds"].append(number)
            if corrected <= introduced:
                attribution["gain_without_net_correction_rounds"].append(number)
    coverage = {
        "checked_per_round": [sum(row.checked for row in run.values()) for run in runs],
        "changed_per_round": [sum(row.changed for row in run.values()) for run in runs],
        "unchecked_by_reason": dict(sorted(skipped.items())),
        "corrected": sum(attribution["corrected_per_round"]),
        "introduced": sum(attribution["introduced_per_round"]),
    }
    return coverage, attribution


def compare_runs(
    dataset_path: Path,
    baseline_runs: list[Path],
    verified_runs: list[Path],
    *,
    max_model_http_per_case: int | None = None,
) -> dict[str, Any]:
    """Report independent and same-draft results in caller-specified order without ranking policies."""
    _require(
        len(baseline_runs) == len(verified_runs) >= 2,
        "Expected equally many baseline and verified runs, at least two each",
    )
    try:
        policy = _read(baseline_runs[0].read_text(encoding="utf-8"))["baseline_for"]
        _available(policy)
        batch = _Batch(verified=policy)
        dataset, runs, bound = _load(dataset_path, verified_runs, batch, require_bound=False)
        _require(bound and batch.execution is not None, "Comparison requires execution-bound verified runs")
        digest = _dataset_digest(dataset)
        baseline = _read_rounds("baseline", baseline_runs, lambda path: _baseline(dataset, digest, path, batch))
    except OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, re.error:
        raise RsiBadRequest("Invalid comparison dataset, scorecard or case record") from None

    http = http_budget_report(max_model_http_per_case, baseline=batch.baseline_usage, verified=batch.verified_usage)
    drafts = [{key: row.passed["direct"] for key, row in run.items()} for run in runs]
    verified = [{key: row.passed[policy] for key, row in run.items()} for run in runs]
    coverage, attribution = _verification_summary(runs, baseline, policy)
    direct_totals, verified_totals = _totals(baseline), _totals(verified)
    independent = _difference(baseline, verified)
    paired = _difference(drafts, verified)
    return {
        "dataset_id": dataset.dataset_id,
        "policy": policy,
        "execution_sha256": batch.execution,
        **({"verifier_revision": batch.revision} if batch.revision is not None else {}),
        "rounds": len(runs),
        "cases_per_round": dataset.sample_count,
        **http,
        **usage_report(batch.baseline_usage, batch.verified_usage, dataset.sample_count),
        "baseline": direct_totals,
        "draft": _totals(drafts),
        "verified": verified_totals,
        "independent": independent,
        "pairing_sensitivity": _pairing_sensitivity(
            direct_totals["passed_per_round"],
            verified_totals["passed_per_round"],
            has_regression=bool(independent["regressed"]),
        ),
        "paired": paired,
        **_omission_reports(dataset, baseline, drafts, verified, independent, paired),
        "verification": coverage,
        "attribution": attribution,
        "extra_calls_per_round": [sum(row.calls for row in run.values()) for run in runs],
    }
