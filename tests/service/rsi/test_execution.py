# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verified evaluation settings, case evidence and model changes between optimization runs."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from chrys.service.profiles.agents.schema import AgentProfile, MCPServerConfig, ToolsConfig
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.context import build_rsi_service_context
from chrys.service.rsi.dataset import RsiCase
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.execution import execution_fingerprint
from chrys.service.rsi.snapshot import read_best_pointer
from chrys.service.rsi.verified import VerifiedRunner

_AGENT = AgentProfile(name="Bench", instructions="Answer concisely")
_MODEL = ModelProfile(id="a", name="Preview", model_id="model-A", chat_options='{"reasoning_effort":"low"}')


def _digest(model: ModelProfile = _MODEL, agent: AgentProfile = _AGENT, timeout: float = 60) -> str:
    return execution_fingerprint(agent, model, policy="all", timeout=timeout, strict=True)


def test_settings_ignore_display_names_connection_and_private_data() -> None:
    tools = ToolsConfig(mcp=[MCPServerConfig(name="docs", transport="http", url="https://a.example")])
    subject = replace(_AGENT, tools=tools)
    changed = replace(
        _MODEL,
        id="b",
        name="renamed",
        base_url="https://b.example",
        api_key="not-a-real-key",
        http_headers='{"Label":"different"}',
        chat_options='{"extra_headers":{"Label":"different"}, "reasoning_effort": "low"}',
    )
    different_server = replace(tools.mcp[0], url="https://other.example", headers={"Label": "secret"})
    renamed = replace(subject, id="clone", name="Clone", tools=ToolsConfig(mcp=[different_server]))
    assert _digest(changed, renamed, 60.0) == _digest(_MODEL, subject, 60)
    assert _digest(changed, renamed) != _digest()


@pytest.mark.parametrize(
    "model",
    [
        replace(_MODEL, model_id="model-B"),
        replace(_MODEL, chat_options='{"reasoning_effort":"high"}'),
        replace(_MODEL, chat_options='{"reasoning_effort":"low","temperature":0.4}'),
        replace(_MODEL, chat_options='{"reasoning_effort":"low","extra_body":{"thinking":{"budget_tokens":500}}}'),
        replace(_MODEL, max_output_tokens=73),
    ],
)
def test_generation_settings_separate_runs(model: ModelProfile) -> None:
    assert _digest(model) != _digest()


def test_agent_and_run_controls_separate_runs() -> None:
    assert _digest(agent=replace(_AGENT, instructions="Answer in detail")) != _digest()
    assert _digest(agent=replace(_AGENT, tools=ToolsConfig(builtins=["search"]))) != _digest()
    assert _digest(timeout=61) != _digest()
    assert execution_fingerprint(_AGENT, _MODEL, policy="routes", timeout=60, strict=True) != _digest()
    assert execution_fingerprint(_AGENT, _MODEL, policy="all", timeout=60, strict=False) != _digest()


@pytest.mark.parametrize("raw", ["{", "[]", "null", '{"temperature":NaN}'])
def test_invalid_model_options_are_not_a_shared_default(raw: str) -> None:
    with pytest.raises(RsiBadRequest):
        _digest(replace(_MODEL, chat_options=raw))


@pytest.mark.parametrize("timeout", [float("inf"), float("nan"), -1, 0])
def test_invalid_timeout(timeout: float) -> None:
    with pytest.raises(RsiBadRequest):
        _digest(timeout=timeout)


class _Runner:
    def __init__(self, answer: str):
        self.answer = answer

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        return CaseRunResult(case.case_id, self.answer, workdir, session_id="live-session")


async def test_best_pointer_keeps_only_comparable_scores_and_exports_the_current_run(tmp_path: Path) -> None:
    source = tmp_path / "cases.json"
    case = {
        "case_id": "reply",
        "prompt": "Answer in a word",
        "evaluation": {"method": "script_based", "expect": {"response_contains": ["yes"]}},
    }
    source.write_text(json.dumps({"dataset_id": "one", "cases": [case]}), encoding="utf-8")
    ctx = build_rsi_service_context(tasks_root=tmp_path / "tasks")
    task = ctx.create_task(name="model-switch", max_iterations=1, dataset_path=source)["task_id"]

    async def extract(prompt: str) -> str:
        pytest.fail("No route extraction expected")

    async def run(model: ModelProfile, answer: str):
        def factory(agent: AgentProfile):
            return VerifiedRunner(
                _Runner(answer), extract, policy="all", timeout=60, strict=True, execution_sha256=_digest(model, agent)
            )

        return await ctx.optimize_task(
            task, base_profile=_AGENT, max_epochs=0, runner_factory=factory, verification_policy="all"
        )

    first = await run(_MODEL, "yes")
    assert first.best_score == 1
    repeat = await run(_MODEL, "no")
    assert not repeat.best_json_updated and repeat.installed_candidate_id == first.best_candidate_id
    changed = replace(_MODEL, model_id="model-B")
    last = await run(changed, "no")
    assert last.best_json_updated and last.installed_candidate_id == last.best_candidate_id
    assert ctx.install_best(task, verification_policy="all")["score"] == 0
    pointer = read_best_pointer(ctx.store, task, policy="all")
    folder = Path(ctx.store.get(task).run_dir) / "evaluations" / last.best_candidate_id
    (card,) = folder.glob("*/scorecard.json")
    metadata = json.loads(card.read_text(encoding="utf-8"))
    row = json.loads(card.with_name("cases.jsonl").read_text(encoding="utf-8"))
    digest = _digest(changed)
    assert (
        pointer["execution_sha256"] == metadata["execution_sha256"] == row["verification"]["execution_sha256"] == digest
    )
    assert "model-B" not in json.dumps([metadata, row, pointer])
