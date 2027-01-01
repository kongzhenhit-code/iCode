# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise explicit Chinese selection tables through live dispatch and replay."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from chrys.service.rsi.case_runner import StubCaseRunner
from chrys.service.rsi.competition import _recompute
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.verified import VerifiedRunner

_RULES = """每行依次为“代号 工时 面积 基础分”。每项最多选一次。恰好选二项。
总面积不超过5, 总工时不超过7。P与S互斥。选Q须选T。
协同分只计一次: 同时选P和R加3分。
最大化总分, 同分优先总工时最少者, 再选总面积较低者, 仍同则选升序拼接后字典序最小者。
只输出“升序代号串|总工时|总面积|总分”。
"""
_CSV = """代号,工时,面积,基础分
P,3,1,7
Q,5,2,9
R,3,3,8
S,1,2,-5
T,2,2,6"""
_DRAFT = "QT|7|4|15"
_BEST = "PR|6|4|18"


async def _choose(prompt: str, draft: str = _DRAFT, policy: str = "operations"):
    async def never(_: str) -> str:
        pytest.fail("Selection does not need an extractor")

    return await VerifiedRunner(StubCaseRunner(), never, policy=policy, timeout=5).choose(prompt, draft, 5)


def _markdown() -> str:
    rows = _CSV.replace(",", " | ").splitlines()
    rows.insert(1, ":--- | ---: | :---: | ---")
    return "\n".join(f"| {line} |" for line in rows)


@pytest.mark.parametrize("policy", ["operations", "all"])
@pytest.mark.parametrize(
    "table", [_CSV, _CSV.replace("Q,5", '"Q", "5"'), _markdown(), _markdown().replace("\n", "\r\n")]
)
async def test_selection_table_revision_and_replay(policy, table):
    prompt = _RULES + table
    answer, trace = await _choose(prompt, policy=policy)
    assert (answer, trace.solver, trace.verifier_revision, trace.extra_calls) == (_BEST, "selection", 5, 0)
    assert _recompute(prompt, _DRAFT, asdict(trace)) == _BEST
    assert (await _choose(prompt, _BEST))[1].reason == "verified"
    old = {"policy": policy, "solver": "none", "reason": "unsupported", "extra_calls": 0}
    assert _recompute(prompt, _DRAFT, old) == _DRAFT
    for revision in (1, 2, 3, 4):
        assert _recompute(prompt, _DRAFT, dict(old, verifier_revision=revision)) == _DRAFT
        with pytest.raises(RsiBadRequest):
            _recompute(prompt, _DRAFT, dict(asdict(trace), verifier_revision=revision))


async def test_plain_selection_replays_all_revisions():
    prompt = _RULES + _CSV.split("\n", 1)[1].replace(",", "\t")
    answer, trace = await _choose(prompt)
    assert answer == _BEST
    for revision in range(1, 6):
        assert _recompute(prompt, _DRAFT, dict(asdict(trace), verifier_revision=revision)) == _BEST


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("代号,工时", "代号,成本"),
        ("工时,面积", "面积,工时"),
        ("面积,基础分", "面积,基础利润"),
        ("代号,工时", "代号,代号"),
        ("基础分\nP", "基础分,备注\nP"),
        ("P,3", "P,,3"),
        ("P,3", "P,  "),
        ("P,3", 'P,"3'),
        ("P,3", "PP,3"),
        ("P,3,1", "P,3 1"),
        ("P,3,1", "P, 3 1,1"),
        ("T,2,2,6", "T 2 2 6"),
        ("T,2,2,6", "T,2,2,6,"),
        ("Q,5", "P,5"),
        ("P,3", "P,-3"),
        ("总工时不超过7。", "禁止选P。"),
        ("最大化总分", "最大化总利润"),
        ("同分优先", "同收益优先"),
        ("总面积|总分", "总面积|总收益"),
        ("总面积不超过5, ", ""),
        ("总面积不超过5", "总面积不超过5 0"),
        ("每项最多选一次。", ""),
        ("工时 面积", "面积 工时"),
        ("代号,工时,面积,基础分\n", ""),
        ("代号,工时", "代号,工 时"),
    ],
)
async def test_ambiguous_selection_tables_keep_original(old, new):
    prompt = _RULES + _CSV
    assert old in prompt
    answer, trace = await _choose(prompt.replace(old, new))
    assert (answer, trace.solver) == (_DRAFT, "none")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (":--- | ---:", "-- | ---:"),
        (":--- | ---:", "---"),
        ("P | 3", "P || 3"),
        ("| P | 3", "P | 3"),
        ("T | 2", "T , 2"),
        ("P | 3", "P | 3.5"),
    ],
)
async def test_invalid_markdown_keeps_original(old, new):
    assert old in _markdown()
    assert (await _choose(_RULES + _markdown().replace(old, new)))[0] == _DRAFT


@pytest.mark.parametrize("table", [_CSV, _markdown()])
def test_selection_input_parser_defaults_to_current_rules_without_changing_replay(table):
    from chrys.service.rsi import selection_check

    prompt = _RULES + table
    assert selection_check._prose(prompt) == selection_check._prose(prompt, legacy=False)
    with pytest.raises(ValueError):
        selection_check._prose(prompt, legacy=True)
