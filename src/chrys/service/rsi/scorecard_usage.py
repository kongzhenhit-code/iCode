# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Reconcile optional session counters on the single-attempt evidence accepted for replay."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from chrys.service.rsi.errors import RsiBadRequest

_COUNTERS = {"input_tokens", "output_tokens", "total_tokens", "cache_hit_tokens"}


@dataclass(frozen=True, slots=True)
class RoundUsage:
    """Round totals and positive input counts indexed by case ID."""

    totals: dict[str, int | None]
    inputs: dict[str, int]


@dataclass(frozen=True, slots=True)
class _Session:
    inputs: int
    outputs: int
    total: int
    cached: int | None


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise RsiBadRequest("Session usage counts must be non-negative integers")
    return value


def _session(attempts: object) -> _Session:
    # A missing observation on a single-attempt row omits the field entirely.
    if not isinstance(attempts, list) or len(attempts) != 1:
        raise RsiBadRequest("Expected exactly one session usage attempt")
    item = attempts[0]
    if not isinstance(item, dict) or item.keys() != _COUNTERS:
        raise RsiBadRequest("Invalid session usage attempt")
    cache = item["cache_hit_tokens"]
    return _Session(
        _count(item["input_tokens"]),
        _count(item["output_tokens"]),
        _count(item["total_tokens"]),
        None if cache is None else _count(cache),
    )


def _totals(samples: dict[str, _Session], cases: int) -> dict[str, int | None]:
    # Providers can report a total without the input/output breakdown.
    inputs = outputs = total = cached = cache_reports = 0
    for item in samples.values():
        inputs += item.inputs
        outputs += item.outputs
        total += item.total
        if item.cached is not None:
            cached += item.cached
            cache_reports += 1
    return {
        "observed_attempts": len(samples),
        "missing_attempts": cases - len(samples),
        "cache_reported_attempts": cache_reports,
        "input_tokens": inputs if samples else None,
        "output_tokens": outputs if samples else None,
        "total_tokens": total if samples else None,
        "cache_hit_tokens": cached if cache_reports else None,
    }


def _check_totals(card: dict[str, Any], expected: dict[str, int | None], *, bound: bool) -> None:
    if not expected["observed_attempts"]:
        if "session_usage" in card:
            raise RsiBadRequest("Session usage summary without observations")
        return
    if not bound:
        raise RsiBadRequest("Session usage requires dataset and case digests")
    actual = card.get("session_usage")
    if not isinstance(actual, dict) or actual.keys() != expected.keys():
        raise RsiBadRequest("Missing or invalid session usage summary")
    for key, value in expected.items():
        if type(actual[key]) is not type(value) or actual[key] != value:
            raise RsiBadRequest(f"Inconsistent session usage {key}")


def _samples(card: dict[str, Any], rows: dict[str, dict[str, Any]]) -> dict[str, _Session]:
    fields = {"session_usage", "session_usage_attempts"}
    if "session_usage_attempts" in card or any(not fields.isdisjoint(summary) for summary in card["cases"]):
        raise RsiBadRequest("Misplaced session usage evidence on scorecard")
    samples = {}
    for key, row in rows.items():
        if "session_usage" in row:
            raise RsiBadRequest("Unexpected session usage summary in case record")
        if "session_usage_attempts" in row:
            samples[key] = _session(row["session_usage_attempts"])
    return samples


def read_usage(card: dict[str, Any], rows: dict[str, dict[str, Any]], *, bound: bool) -> RoundUsage:
    """Validate each supplied field, even when the caller only needs policy rankings."""
    samples = _samples(card, rows)
    totals = _totals(samples, len(rows))
    _check_totals(card, totals, bound=bound)
    return RoundUsage(totals, {key: item.inputs for key, item in samples.items() if item.inputs > 0})


def _input_pairs(left: RoundUsage, right: RoundUsage, cases: int) -> dict[str, int]:
    matched = left.inputs.keys() & right.inputs.keys()
    return {
        "comparable": len(matched),
        "different": sum(left.inputs[key] != right.inputs[key] for key in matched),
        "unknown": cases - len(matched),
    }


def usage_report(baseline: list[RoundUsage], verified: list[RoundUsage], cases: int) -> dict[str, Any]:
    """Report observed sessions once. Verified runs and their drafts share the same session."""
    if not any(run.totals["observed_attempts"] for run in (*baseline, *verified)):
        return {}
    return {
        "session_usage": {
            "baseline": [run.totals for run in baseline],
            "verified": [run.totals for run in verified],
            "input_pairs_per_round": [_input_pairs(a, b, cases) for a, b in zip(baseline, verified, strict=True)],
        }
    }
