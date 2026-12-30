# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Account for each verifier invocation, even if no answer survives for judging."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.competition import compete
from chrys.service.rsi.dataset import RsiCase, load_dataset
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.rsi.test_competition import _runs
from tests.service.rsi.test_route_check import _SOURCE, _YX, _spec


def _dataset(tmp_path: Path) -> Path:
    path = tmp_path / "dataset.json"
    check = {"method": "script_based", "expect": {"response_contains": [_YX]}}
    case = {"case_id": "route", "prompt": _SOURCE, "evaluation": check}
    path.write_text(json.dumps({"dataset_id": "test", "cases": [case]}), encoding="utf-8")
    return path


class _Drafts:
    def __init__(self, failures: tuple[int, ...] = ()):
        self.failures = failures
        self.count = 0

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        self.count += 1
        if self.count in self.failures:
            return CaseRunResult(case.case_id, "", workdir, error="no draft")
        return CaseRunResult(case.case_id, f"private draft {self.count}", workdir)


def _route(reason: str) -> dict[str, str | int]:
    return {"policy": "all", "solver": "route", "reason": reason, "extra_calls": 1}


@pytest.mark.parametrize(
    ("failures", "timeouts", "expected"),
    [
        ((), 1, [_route("extract_timeout"), _route("format")]),
        ((), 2, [_route("extract_timeout"), _route("extract_timeout")]),
        ((1,), 0, [None, _route("format")]),
        ((2,), 1, [_route("extract_timeout"), None]),
    ],
)
async def test_retry_costs_include_both_attempts(
    tmp_path: Path, failures: tuple[int, ...], timeouts: int, expected: list
) -> None:
    calls = 0

    async def extract(prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls <= timeouts:
            raise TimeoutError
        return json.dumps(_spec())

    runner = VerifiedRunner(_Drafts(failures), extract, policy="all", timeout=30, strict=True)
    suite = await ScriptBasedEvaluator(runner).run_suite(load_dataset(_dataset(tmp_path)), output_dir=tmp_path)
    row = json.loads(suite.cases_path.read_bytes())
    card = json.loads(suite.scorecard_path.read_bytes())
    assert row["attempts"] == 2
    assert row["verification_attempts"] == expected
    assert card["verification_extra_calls"] == calls == (1 if failures else 2)
    assert card["cases_sha256"] == hashlib.sha256(suite.cases_path.read_bytes()).hexdigest()
    assert row["errored"] is (timeouts == 2 or 2 in failures)
    if row["errored"]:
        assert "verification" not in row
    else:
        assert row["passed"] is True
        assert row["verification"]["extra_calls"] == 1
        assert "private draft 1" not in json.dumps(row)


async def test_discarded_decision_keeps_only_attempt_metadata(tmp_path: Path) -> None:
    path = _dataset(tmp_path)

    async def extract(prompt: str) -> str:
        path.write_text("changed", encoding="utf-8")
        return json.dumps(_spec())

    runner = VerifiedRunner(_Drafts(), extract, policy="all", timeout=30)
    suite = await ScriptBasedEvaluator(runner).run_suite(
        load_dataset(path), output_dir=tmp_path / "out", guard_inputs=True
    )
    row = json.loads(suite.cases_path.read_bytes())
    assert row["findings"][0]["code"] == "judge_tampered"
    assert "verification" not in row
    assert row["verification_attempts"] == [_route("format")]
    assert json.loads(suite.scorecard_path.read_bytes())["verification_extra_calls"] == 1


async def test_zero_calls_are_distinct_from_absent_traces(tmp_path: Path) -> None:
    async def unexpected(prompt: str) -> str:
        pytest.fail("No extraction expected")

    dataset = load_dataset(_dataset(tmp_path))
    for runner in (_Drafts(), VerifiedRunner(_Drafts(), unexpected, policy="all", timeout=0, strict=True)):
        suite = await ScriptBasedEvaluator(runner).run_suite(dataset, output_dir=tmp_path)
        row = json.loads(suite.cases_path.read_bytes())
        card = json.loads(suite.scorecard_path.read_bytes())
        if isinstance(runner, VerifiedRunner):
            assert card["verification_extra_calls"] == 0
            assert (
                row["verification_attempts"]
                == [{"policy": "all", "solver": "none", "reason": "budget_exhausted", "extra_calls": 0}] * 2
            )
        else:
            assert "verification_extra_calls" not in card
            assert "verification_attempts" not in row


@pytest.mark.parametrize("change", ["sum", "bool", "first_only", "missing", "duplicate", "count", "reason", "legacy"])
def test_compete_checks_costs_without_requiring_legacy_traces(tmp_path: Path, change: str) -> None:
    path, cards = _runs(tmp_path)
    original = compete(path, cards)
    card = json.loads(cards[0].read_bytes())
    cases = cards[0].with_name("cases.jsonl")
    rows = [json.loads(line) for line in cases.read_bytes().splitlines()]
    assert card["verification_extra_calls"] == 1
    route = next(row for row in rows if row["case_id"] == "r")
    if change == "sum":
        card["verification_extra_calls"] = 2
    elif change == "bool":
        card["verification_extra_calls"] = True
    elif change == "first_only":
        del card["verification_extra_calls"]
    elif change == "missing":
        del route["verification_attempts"]
    elif change == "duplicate":
        route["verification_attempts"] *= 2
    elif change == "count":
        route["verification_attempts"][0]["extra_calls"] = True
    elif change == "reason":
        route["verification_attempts"][0]["reason"] = "extract_error"
    elif change == "legacy":
        del card["verification_extra_calls"]
        for row in rows:
            del row["verification_attempts"]
    cases.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    card["cases_sha256"] = hashlib.sha256(cases.read_bytes()).hexdigest()
    cards[0].write_text(json.dumps(card), encoding="utf-8")
    if change == "legacy":
        assert compete(path, cards) == original
    else:
        with pytest.raises(RsiBadRequest):
            compete(path, cards)
