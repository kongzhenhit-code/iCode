# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Explicit total formats and replay across versions of Chinese ledger instructions."""

from __future__ import annotations

import dataclasses
import itertools
from pathlib import Path

import pytest

from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.competition import _recompute
from chrys.service.rsi.dataset import RsiCase
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.ledger_check import solve_ledger
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.rsi.test_ledger_check import _SHORT


def _request(*clauses: str) -> str:
    return _SHORT.replace("。\na 2", "。" + "。".join(clauses) + "。\na 2")


_PLAIN = "X:B=-1|Y:A=-3|-14"


@pytest.mark.parametrize("note", ["不回退到旧版", "不回退旧版本", "不回退到旧版本", "不回退旧版"])
def test_revoked_latest_version_does_not_reinstate_a_large_credit(note: str) -> None:
    source = _request(note) + "\ne 7 X A 入账 900 批准\ne 8 X A 入账 900 拒绝"
    assert solve_ledger(source, _PLAIN) == (_PLAIN, "verified")


@pytest.mark.parametrize(
    ("clause", "tail"),
    [
        ("总净额只写数字", "-14"),
        ("总净额格式为“总净额=数值”", "总净额=-14"),
        ('总净额写成"合计:数值"', "合计:-14"),
        ("总净额写成“总净额\uff1a数值”。标点均为半角", "总净额:-14"),
    ],
)
def test_explicit_total_format(clause: str, tail: str) -> None:
    expected = _PLAIN.rsplit("|", 1)[0] + "|" + tail
    assert solve_ledger(_request(clause), expected) == (expected, "verified")
    assert solve_ledger(_request(clause), "wrong") == (expected, "format")


@pytest.mark.parametrize(
    "clause",
    [
        "总净额格式为“合计:=数值”",
        "总净额格式为“合计= 数值”",
        "总净额格式为“合计=数值”还要写单位",
        "总净额写成“总净额\uff1a数值”",
        "总净额只写数字。总净额格式为“合计=数值”",
        "总净额格式为“总额|数值”",
        "总净额只写数字。总净额只写数字",
        "无效时回退到旧版",
    ],
)
def test_ambiguous_or_unrecognized_layout_refuses_to_override_the_draft(clause: str) -> None:
    with pytest.raises(ValueError):
        solve_ledger(_request(clause), "draft")


class _Draft:
    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        return CaseRunResult(case.case_id, "draft", workdir)


async def test_legacy_unsupported_and_new_decision_are_both_replayable() -> None:
    async def unexpected(prompt: str) -> str:
        pytest.fail("No extraction for ledger tasks")

    runner = VerifiedRunner(_Draft(), unexpected, policy="all", timeout=10)
    for note, layout in itertools.product(
        ("不回退到旧版", "不回退旧版本"), ("总净额只写数字", "总净额写成“合计:数值”")
    ):
        prompt = _request(note, layout)
        answer, decision = await runner.choose(prompt, "draft", 10)
        trace = dataclasses.asdict(decision)
        assert trace["solver"] == "ledger"
        assert trace["ledger_instruction_version"] == 2
        assert _recompute(prompt, "draft", trace) == answer
        legacy = {"policy": "all", "solver": "none", "reason": "unsupported", "extra_calls": 0}
        assert _recompute(prompt, "draft", legacy) == "draft"
        for bad in (None, True, 2.0, 3):
            with pytest.raises(RsiBadRequest):
                _recompute(prompt, "draft", dict(trace, ledger_instruction_version=bad))
        with pytest.raises(RsiBadRequest):
            _recompute(prompt, "draft", dict(legacy, ledger_instruction_version=2))
        del trace["ledger_instruction_version"]
        with pytest.raises(RsiBadRequest):
            _recompute(prompt, "draft", trace)
    answer, decision = await runner.choose(_SHORT, "draft", 10)
    original = dataclasses.asdict(decision)
    del original["ledger_instruction_version"], original["business_context_version"], original["verifier_revision"]
    assert _recompute(_SHORT, "draft", original) == answer == _PLAIN
