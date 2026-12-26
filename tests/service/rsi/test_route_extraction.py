# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A transient extraction outage cannot make a fixed draft look like an improvement."""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path

import pytest

from chrys.foundation.util.chrys_headers import RequestRole
from chrys.service.llm.mock import MockChatClient, MockResponse
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.competition import compete
from chrys.service.rsi.context import build_rsi_service_context
from chrys.service.rsi.dataset import RsiCase, load_dataset
from chrys.service.rsi.errors import RsiBadRequest, RsiNotFound
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from chrys.service.rsi.llm_optimizer import LlmOptimizer, complete_with_model_profile
from chrys.service.rsi.snapshot import read_best_pointer
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.rsi.test_route_check import _SOURCE, _XY, _YX, _spec

_VALID = MockResponse(text=json.dumps(_spec()))
_MODEL = ModelProfile(id="mock", name="Mock", model_id="mock-only")


class _FixedDraft:
    calls = 0

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        self.calls += 1
        return CaseRunResult(case.case_id, _XY, workdir, session_id=f"case-{self.calls}")


def _script(monkeypatch: pytest.MonkeyPatch, *replies: MockResponse | TimeoutError) -> VerifiedRunner:
    # All subsequent model requests succeed, including any candidate gate and confirmation.
    responses = iter(replies)

    async def create_client(profile: ModelProfile, *, request_role: RequestRole) -> MockChatClient:
        reply = next(responses, _VALID)
        if isinstance(reply, TimeoutError):
            raise reply
        return MockChatClient(responses=[reply])

    monkeypatch.setattr("chrys.service.llm.clients.create_client", create_client)
    return VerifiedRunner(
        _FixedDraft(), partial(complete_with_model_profile, _MODEL), policy="all", timeout=5, strict=True
    )


async def _propose(prompt: str) -> str:
    return json.dumps({"mutations": [{"kind": "append_instructions", "text": "Plan a trip."}]})


@pytest.fixture
def routes(tmp_path: Path) -> Path:
    source = tmp_path / "routes.json"
    rubric = {"method": "script_based", "expect": {"response_contains": [_YX]}}
    case = {"case_id": "route", "prompt": _SOURCE, "evaluation": rubric}
    source.write_text(json.dumps({"dataset_id": "routes", "cases": [case]}), encoding="utf-8")
    return source


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        (_VALID, None),
        (MockResponse(), "extract_error"),
        (MockResponse(text=" \t\n"), "extract_error"),
        (MockResponse(reasoning_text="No visible answer"), "extract_error"),
        (TimeoutError(), "extract_timeout"),
    ],
    ids=["valid", "empty", "whitespace", "reasoning-only", "timeout"],
)
async def test_recovery_cannot_promote_a_candidate(
    tmp_path: Path,
    routes: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: MockResponse | TimeoutError,
    reason: str | None,
) -> None:
    runner = _script(monkeypatch, first)
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="recovery", max_iterations=1, dataset_path=routes)["task_id"]
    result = await ctx.optimize_task(
        task, runner_factory=lambda _: runner, optimizer=LlmOptimizer(_propose), verification_policy="all"
    )
    assert result.baseline_score == result.best_score == 1
    assert not result.epochs and read_best_pointer(ctx.store, task, policy="all")["candidate_id"].endswith("-baseline")
    (details,) = Path(ctx.store.get(task).run_dir, "evaluations").glob("*/*/cases.jsonl")
    row = json.loads(details.read_text(encoding="utf-8"))
    assert row["attempts"] == (2 if reason else 1)
    assert row["first_error"] == (f"Incomplete verification: {reason}" if reason else None)
    assert row["response_text"] == _YX and row["verification"]["draft"] == _XY


async def test_persistent_blank_blocks_baseline(tmp_path: Path, routes: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _script(monkeypatch, MockResponse(), MockResponse())
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="outage", max_iterations=1, dataset_path=routes)["task_id"]
    with pytest.raises(RsiBadRequest, match="baseline could not run"):
        await ctx.optimize_task(
            task, runner_factory=lambda _: runner, optimizer=LlmOptimizer(_propose), verification_policy="all"
        )
    with pytest.raises(RsiNotFound):
        read_best_pointer(ctx.store, task, policy="all")


async def test_abstention_scores_but_candidate_outage_is_inconclusive(
    tmp_path: Path, routes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _script(monkeypatch, MockResponse(text="{}"), MockResponse(), MockResponse())
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="abstain", max_iterations=1, dataset_path=routes)["task_id"]
    result = await ctx.optimize_task(
        task, runner_factory=lambda _: runner, optimizer=LlmOptimizer(_propose), verification_policy="all"
    )
    (epoch,) = result.epochs
    assert epoch.inconclusive and not epoch.adopted
    assert result.baseline_score == result.best_score == 0
    assert read_best_pointer(ctx.store, task, policy="all")["candidate_id"].endswith("-baseline")


@pytest.mark.parametrize(("raw", "reason"), [("", "extract_error"), ("{}", "ungrounded"), ("broken", "invalid_spec")])
async def test_eval_keeps_draft_and_only_completed_extractions_replay(
    tmp_path: Path, routes: Path, monkeypatch: pytest.MonkeyPatch, raw: str, reason: str
) -> None:
    runner = _script(monkeypatch, MockResponse(text=raw), MockResponse(text=raw))
    runner.strict = False
    cards = []
    for _ in range(2):
        suite = await ScriptBasedEvaluator(runner).run_suite(load_dataset(routes), output_dir=tmp_path / "evals")
        (row,) = suite.records
        assert row.response_text == _XY and row.attempts == 1 and not row.errored
        assert row.verification and row.verification.reason == reason and row.verification.extra_calls == 1
        cards.append(suite.scorecard_path)
    if raw:
        assert compete(routes, cards)["policies"]["all"]["extra_calls"] == 2
    else:
        with pytest.raises(RsiBadRequest, match="Incomplete route extraction"):
            compete(routes, cards)
