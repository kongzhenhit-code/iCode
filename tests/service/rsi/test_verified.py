# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The judge must stay downstream of candidate selection and independent of it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.context import build_rsi_service_context
from chrys.service.rsi.dataset import RsiCase, ScriptExpect
from chrys.service.rsi.errors import RsiBadRequest, RsiNotFound
from chrys.service.rsi.evaluator import CaseEvalRecord
from chrys.service.rsi.failure_summary import summarize_failures
from chrys.service.rsi.snapshot import best_pointer_path, read_best_pointer
from chrys.service.rsi.verified import VerifiedRunner

_STOCK = '{"schema":"stock_v1","customers":["P","Q"],"rows":["1 K:7:10 2 1","2 - 3 1"]}'
_ANSWER = "0|5|2|K:3"
_ROUTE = "车程和窗口\n0 1\n1 0"


class _Draft:
    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        return CaseRunResult(case.case_id, "wrong", workdir)


async def _unreachable(prompt: str) -> str:
    pytest.fail("This case requires no model extraction")


async def test_draft_selection_ignores_judge_and_identifier(tmp_path: Path) -> None:
    runner = VerifiedRunner(_Draft(), _unreachable, policy="all", timeout=15)
    for label, should_match in (("hard", _ANSWER), ("different", "wrong")):
        item = RsiCase(label, _STOCK, ScriptExpect(response_contains=(should_match,)))
        result = await runner.run_case(item, tmp_path)
        assert result.response_text == _ANSWER
        assert result.verification and result.verification.winner == "computed"
        assert result.verification.draft == "wrong" and result.verification.extra_calls == 0
    kept, trace = await runner.choose(_STOCK, _ANSWER, 5)
    assert kept == _ANSWER and trace.winner == "direct" and trace.reason == "verified"
    kept, trace = await runner.choose("unrecognized", "wrong", 10)
    assert kept == "wrong" and trace.reason == "unsupported"
    assert (await VerifiedRunner(_Draft(), _unreachable, policy="routes", timeout=30).choose(_STOCK, "wrong", 3))[
        0
    ] == "wrong"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("{}", "ungrounded"),
        ("X" * 16_385, "invalid_spec"),
        ("[]", "invalid_spec"),
        ('{"a":1,"a":2}', "invalid_spec"),
        ("broken", "invalid_spec"),
    ],
)
async def test_extraction_is_only_the_prompt(raw: str, code: str) -> None:
    requests = []

    async def complete(prompt: str) -> str:
        requests.append(prompt)
        return raw

    result, trace = await VerifiedRunner(_Draft(), complete, policy="routes", timeout=5).choose(
        _ROUTE, "PRIVATE_DRAFT", 2
    )
    assert result == "PRIVATE_DRAFT" and trace.reason == code and trace.extra_calls == 1
    assert len(requests) == 1 and "PRIVATE_DRAFT" not in requests[0] and "RSI_ROUTE_V1" in requests[0]


async def test_cancellation_is_not_a_verifier_fallback() -> None:
    async def abort(prompt: str) -> str:
        raise asyncio.CancelledError()

    runner = VerifiedRunner(_Draft(), abort, policy="all", timeout=15)
    with pytest.raises(asyncio.CancelledError):
        await runner.choose(_ROUTE, "draft", 5)
    assert (await runner.choose(_ROUTE, "draft", 0))[1].extra_calls == 0


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("model unavailable")])
async def test_extraction_failures_do_not_fabricate_answers(error: Exception) -> None:
    async def complete(prompt: str) -> str:
        raise error

    runner = VerifiedRunner(_Draft(), complete, policy="routes", timeout=10)
    text, trace = await runner.choose(_ROUTE, "draft", 3)
    assert text == "draft" and trace.reason in ("extract_timeout", "extract_error")


async def test_no_literal_answer_in_verified_failure_summary() -> None:
    _, trace = await VerifiedRunner(_Draft(), _unreachable, policy="all", timeout=1).choose(_STOCK, "draft", 1)
    record = CaseEvalRecord(
        "demo",
        False,
        0.0,
        _ANSWER,
        ({"code": "response_regex", "message": "EXPECTED_LITERAL"},),
        None,
        "",
        None,
        verification=trace,
    )
    (result,) = summarize_failures([record])
    assert "EXPECTED_LITERAL" not in str(result.to_dict())
    assert result.findings[0]["code"] == "verification"


async def test_verified_optimization_does_not_replace_standalone_profile(tmp_path: Path) -> None:
    source = tmp_path / "data.json"
    source.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dataset_id": "stock",
                "cases": [
                    {
                        "case_id": "a",
                        "prompt": _STOCK,
                        "evaluation": {"method": "script_based", "expect": {"response_contains": [_ANSWER]}},
                    }
                ],
            }
        )
    )
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="independent", max_iterations=1, dataset_path=source)["task_id"]
    result = await ctx.optimize_task(
        task,
        runner_factory=lambda _: VerifiedRunner(_Draft(), _unreachable, policy="all", timeout=15),
        verification_policy="all",
    )
    assert result.perfect
    assert read_best_pointer(ctx.store, task, policy="all")["candidate_id"] == result.best_candidate_id
    assert ctx.install_best(task, verification_policy="all")["candidate_id"] == result.best_candidate_id
    with pytest.raises(RsiNotFound):
        read_best_pointer(ctx.store, task)
    with pytest.raises(RsiBadRequest):
        best_pointer_path(ctx.store, task, policy="../unknown")


async def test_policy_cannot_be_faked_by_a_stub_or_omitted_by_a_checked_runner(tmp_path: Path) -> None:
    source = tmp_path / "stock.json"
    source.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dataset_id": "check",
                "cases": [
                    {
                        "case_id": "a",
                        "prompt": _STOCK,
                        "evaluation": {"method": "script_based", "expect": {"response_contains": [_ANSWER]}},
                    }
                ],
            }
        )
    )
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="mismatch", max_iterations=1, dataset_path=source)["task_id"]
    with pytest.raises(RsiBadRequest, match="live"):
        await ctx.optimize_task(task, verification_policy="all")
    with pytest.raises(RsiBadRequest, match="match"):
        await ctx.optimize_task(
            task, runner_factory=lambda _: VerifiedRunner(_Draft(), _unreachable, policy="all", timeout=5)
        )
    for policy in ("operations", "all"):
        res = await ctx.optimize_task(
            task,
            runner_factory=lambda _, policy=policy: VerifiedRunner(_Draft(), _unreachable, policy=policy, timeout=5),
            verification_policy=policy,
        )
        (card,) = Path(ctx.store.get(task).run_dir, "evaluations", res.best_candidate_id).glob("*/scorecard.json")
        metadata = json.loads(card.read_text())
        assert len(metadata["dataset_sha256"]) == len(metadata["cases_sha256"]) == 64
    assert (
        ctx.install_best(task, verification_policy="operations")["export_path"]
        != ctx.install_best(task, verification_policy="all")["export_path"]
    )


async def test_extractor_outage_is_not_an_optimization_gain(tmp_path: Path) -> None:
    async def unavailable(prompt: str) -> str:
        raise TimeoutError

    runner = VerifiedRunner(_Draft(), unavailable, policy="all", timeout=10, strict=True)
    result = await runner.run_case(RsiCase("offline", _ROUTE, ScriptExpect(response_contains=("wrong",))), tmp_path)
    assert not result.ok and result.error_cause == "environment" and result.response_text == "wrong"
