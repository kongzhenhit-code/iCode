# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Reconcile optional session and model HTTP counters on the single-attempt evidence accepted for replay."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from chrys.service.rsi.errors import RsiBadRequest

if TYPE_CHECKING:
    from collections.abc import Callable

_COUNTERS = {"input_tokens", "output_tokens", "total_tokens", "cache_hit_tokens"}


@dataclass(frozen=True, slots=True)
class _Http:
    prepared: int
    headers_received: int


@dataclass(frozen=True, slots=True)
class RoundUsage:
    """Round totals and comparable observations indexed by case ID."""

    totals: dict[str, int | None]
    inputs: dict[str, int]
    http_totals: dict[str, int | None]
    http: dict[str, _Http]


@dataclass(frozen=True, slots=True)
class _Session:
    inputs: int
    outputs: int
    total: int
    cached: int | None


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise RsiBadRequest("Usage counts must be non-negative integers")
    return value


def _attempt(attempts: object, fields: set[str], name: str) -> dict[str, Any]:
    # A missing observation on a single-attempt row omits the field entirely.
    if not isinstance(attempts, list) or len(attempts) != 1:
        raise RsiBadRequest(f"Expected exactly one {name} attempt")
    item = attempts[0]
    if not isinstance(item, dict) or item.keys() != fields:
        raise RsiBadRequest(f"Invalid {name} attempt")
    return item


def _http(attempts: object) -> _Http:
    item = _attempt(attempts, {"prepared", "headers_received"}, "model_http")
    prepared = _count(item["prepared"])
    headers = _count(item["headers_received"])
    # The exporter omits an attempt that observed no model request preparation.
    if not prepared or headers > prepared:
        raise RsiBadRequest("Invalid model HTTP event counts")
    return _Http(prepared, headers)


def _session(attempts: object) -> _Session:
    item = _attempt(attempts, _COUNTERS, "session_usage")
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


def _check_totals(card: dict[str, Any], name: str, expected: dict[str, int | None], *, bound: bool) -> None:
    if not expected["observed_attempts"]:
        if name in card:
            raise RsiBadRequest(f"{name} summary without observations")
        return
    if not bound:
        raise RsiBadRequest(f"{name} requires dataset and case digests")
    actual = card.get(name)
    if not isinstance(actual, dict) or actual.keys() != expected.keys():
        raise RsiBadRequest(f"Missing or invalid {name} summary")
    for key, value in expected.items():
        if type(actual[key]) is not type(value) or actual[key] != value:
            raise RsiBadRequest(f"Inconsistent {name} {key}")


def _samples[T](
    card: dict[str, Any], rows: dict[str, dict[str, Any]], name: str, parse: Callable[[object], T]
) -> dict[str, T]:
    attempts = f"{name}_attempts"
    fields = {name, attempts}
    if attempts in card or any(not fields.isdisjoint(summary) for summary in card["cases"]):
        raise RsiBadRequest(f"Misplaced {name} evidence on scorecard")
    samples = {}
    for key, row in rows.items():
        if name in row:
            raise RsiBadRequest(f"Unexpected {name} summary in case record")
        if attempts in row:
            samples[key] = parse(row[attempts])
    return samples


def read_usage(card: dict[str, Any], rows: dict[str, dict[str, Any]], *, bound: bool) -> RoundUsage:
    """Validate each supplied field, even when the caller only needs policy rankings."""
    samples = _samples(card, rows, "session_usage", _session)
    totals = _totals(samples, len(rows))
    _check_totals(card, "session_usage", totals, bound=bound)
    inputs = {key: item.inputs for key, item in samples.items() if item.inputs > 0}

    http = _samples(card, rows, "model_http", _http)
    http_totals = {
        "observed_attempts": len(http),
        "missing_attempts": len(rows) - len(http),
        "prepared": sum(item.prepared for item in http.values()) if http else None,
        "headers_received": sum(item.headers_received for item in http.values()) if http else None,
    }
    _check_totals(card, "model_http", http_totals, bound=bound)
    return RoundUsage(totals, inputs, http_totals, http)


def _input_pairs(left: RoundUsage, right: RoundUsage, cases: int) -> dict[str, int]:
    matched = left.inputs.keys() & right.inputs.keys()
    return {
        "comparable": len(matched),
        "different": sum(left.inputs[key] != right.inputs[key] for key in matched),
        "unknown": cases - len(matched),
    }


def _http_pairs(left: RoundUsage, right: RoundUsage, cases: int) -> dict[str, int]:
    matched = left.http.keys() & right.http.keys()
    return {
        "comparable": len(matched),
        "unknown": cases - len(matched),
        "different_prepared": sum(left.http[key].prepared != right.http[key].prepared for key in matched),
        "different_headers_received": sum(
            left.http[key].headers_received != right.http[key].headers_received for key in matched
        ),
    }


def _session_report(baseline: list[RoundUsage], verified: list[RoundUsage], cases: int) -> dict[str, Any]:
    if not any(run.totals["observed_attempts"] for run in (*baseline, *verified)):
        return {}
    return {
        "session_usage": {
            "baseline": [run.totals for run in baseline],
            "verified": [run.totals for run in verified],
            "input_pairs_per_round": [_input_pairs(a, b, cases) for a, b in zip(baseline, verified, strict=True)],
        }
    }


def _http_report(baseline: list[RoundUsage], verified: list[RoundUsage], cases: int) -> dict[str, Any]:
    if not any(run.http for run in (*baseline, *verified)):
        return {}
    return {
        "model_http": {
            "baseline": [run.http_totals for run in baseline],
            "verified": [run.http_totals for run in verified],
            "pairs_per_round": [_http_pairs(a, b, cases) for a, b in zip(baseline, verified, strict=True)],
        }
    }


def usage_report(baseline: list[RoundUsage], verified: list[RoundUsage], cases: int) -> dict[str, Any]:
    """Report observed sessions once. Verified runs and their drafts share the same session."""
    return {**_session_report(baseline, verified, cases), **_http_report(baseline, verified, cases)}


def _http_peak(groups: dict[str, list[RoundUsage]]) -> tuple[int, str]:
    # Require complete coverage before using even a known overrun to reject the report.
    peak, source = 0, ""
    for group, rounds in groups.items():
        for number, run in enumerate(rounds, start=1):
            missing = run.http_totals["missing_attempts"]
            if missing:
                raise RsiBadRequest(f"{group} round {number}: missing model_http observations: {missing}")
            prepared = max(item.prepared for item in run.http.values())
            if prepared > peak:
                peak, source = prepared, f"{group} round {number}"
    return peak, source


def http_budget_report(limit: int | None, **groups: list[RoundUsage]) -> dict[str, int]:
    """Audit recorded requests only after every participating run has passed replay checks."""
    if limit is None:
        return {}
    if type(limit) is not int or limit <= 0:
        raise RsiBadRequest("--max-model-http-per-case requires a positive integer")
    peak, source = _http_peak(groups)
    if peak > limit:
        raise RsiBadRequest(f"{source}: prepared={peak} exceeds --max-model-http-per-case {limit}")
    return {"max_model_http_per_case": limit, "peak_model_http_per_case": peak}
