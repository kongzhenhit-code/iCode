# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""New business descriptions must not change recorded decisions from earlier runs."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from chrys.service.rsi.competition import _recompute
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.rsi.test_ledger_check import _SHORT
from tests.service.rsi.test_ledger_layout import _Draft
from tests.service.rsi.test_operations_check import _QUEUE, _STOCK


async def _unexpected(prompt: str) -> str:
    pytest.fail("Business descriptions must not trigger extraction")


@pytest.mark.parametrize(
    ("solver", "plain", "expanded"),
    [
        ("stock", _STOCK, _STOCK.replace("库存日结", "食品仓库连续三天为甲和乙两家门店供货")),
        ("queue", _QUEUE, _QUEUE.replace("单客服处理", "维修中心只有一名工程师,处理")),
        ("ledger", _SHORT, "社区超市日终核对会员销售榜。" + _SHORT),
    ],
)
async def test_context_is_required_to_replay_new_headings(solver, plain, expanded):
    runner = VerifiedRunner(_Draft(), _unexpected, policy="all", timeout=10)
    expected, old_style = await runner.choose(plain, "draft", 10)
    answer, trace = await runner.choose(expanded, "draft", 10)
    assert answer == expected != "draft"
    assert trace.solver == solver and trace.extra_calls == 0
    record = asdict(trace)
    assert record["business_context_version"] == 1
    assert _recompute(expanded, "draft", record) == answer

    previous = asdict(old_style)
    with pytest.raises(RsiBadRequest):
        _recompute(expanded, "draft", dict(previous, verifier_revision=True))
    del previous["business_context_version"], previous["verifier_revision"]
    assert _recompute(plain, "draft", previous) == expected
    with pytest.raises(RsiBadRequest):
        _recompute(expanded, "draft", previous)
    for invalid in (True, 1.0, "1", None, 2):
        with pytest.raises(RsiBadRequest):
            _recompute(expanded, "draft", dict(record, business_context_version=invalid))

    unsupported = {"policy": "all", "solver": "none", "reason": "unsupported", "extra_calls": 0}
    assert _recompute(expanded, "draft", unsupported) == "draft"
    with pytest.raises(RsiBadRequest):
        _recompute(expanded, "draft", dict(unsupported, verifier_revision=1))
    with pytest.raises(RsiBadRequest):
        _recompute(expanded, "draft", dict(unsupported, business_context_version=1))
