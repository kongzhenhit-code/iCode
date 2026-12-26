# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise the dispatch path without exposing a rubric to the verifier."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from chrys.service.rsi.case_runner import StubCaseRunner
from chrys.service.rsi.competition import _recompute
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.verified import VerifiedRunner

_DATA = {
    "schema": "parallel_v1",
    "stations": 3,
    "windows": ["10:00-10:05", "11:00-11:04"],
    "rows": [
        "30 10:00 1 5 10:05",
        "12 10:00 1 6 11:00",
        "8 10:00 0 20 11:04",
        "20 10:05 2 5 11:04",
        "21 10:35 1 3 11:03",
    ],
}
# Jobs 8, 12 and 30 start together. 21 runs on station 3 after the break.
# 20 starts at 11:01 on station 2. At close, 8 needs 11 minutes and 20 needs 2.
_REPORT = "0|1|2|8,12,20|8,20|13"


async def _never(_: str) -> str:
    pytest.fail("Local scheduling must not invoke an extractor")


async def choose(prompt: str, draft: str = "draft", policy: str = "operations"):
    return await VerifiedRunner(StubCaseRunner(), _never, policy=policy, timeout=5).choose(prompt, draft, 5)


@pytest.mark.parametrize("policy", ["all", "operations"])
async def test_parallel_replay_is_versioned_and_separate_from_preemption(policy: str):
    prompt = json.dumps(_DATA)
    answer, trace = await choose(prompt, policy=policy)
    assert answer == _REPORT
    assert trace.solver == "parallel" and trace.reason == "format" and trace.extra_calls == 0
    assert _recompute(prompt, "draft", asdict(trace)) == _REPORT
    unsupported = {"solver": "none", "policy": policy, "reason": "unsupported", "extra_calls": 0}
    assert _recompute(prompt, "draft", unsupported) == "draft"
    assert _recompute(prompt, "draft", dict(unsupported, verifier_revision=1)) == "draft"
    with pytest.raises(RsiBadRequest):
        _recompute(prompt, "draft", dict(unsupported, verifier_revision=2))
    with pytest.raises(RsiBadRequest):
        _recompute(prompt, "draft", dict(asdict(trace), verifier_revision=1))
    assert (await choose(prompt, policy="routes"))[0] == "draft"


@pytest.mark.parametrize(
    ("draft", "reason"),
    [
        (_REPORT, "verified"),
        ("2|0|1|8,12,20|8,20|13", "station_totals"),
        ("0|1|2|8,20|8,20|13", "late_jobs"),
        ("0|1|2|8,12,20|8|13", "unfinished_jobs"),
        ("0|1|2|8,12,20|8,20|9", "remaining_work"),
    ],
)
async def test_parallel_diagnosis(draft: str, reason: str):
    result, trace = await choose(json.dumps(_DATA), draft)
    assert (result, trace.reason) == (_REPORT, reason)
    assert trace.draft == draft


@pytest.mark.parametrize(
    "bad",
    [
        {"stations": True},
        {"stations": 9},
        {"preempt": True},
        {"unfinished_late": True},
        {"rows": ["1 11:00 加急 1 11:04"]},
        {"windows": ["08:00-12:15", "12:00-13:15"]},
        {"rows": ["2 09:00 1 8 10:03", "2 09:00 0 6 10:02"]},
        {"rows": ["2 09:00 1 0 10:00"]},
        {"rows": ["1 11:00 1 1 25:00"]},
        {"rows": ["1 11:00 1 29 11:04 extra"]},
        {"rows": ["1 11:00 1 29 11:04", False]},
        {"rows": ["01 10:00 1 10 11:04"]},
    ],
)
async def test_invalid_contract_keeps_the_draft(bad):
    assert (await choose(json.dumps({**_DATA, **bad})))[0] == "draft"


async def test_duplicate_fields_do_not_override_capacity():
    raw = json.dumps(_DATA)
    assert (await choose('{"stations":2,' + raw[1:]))[0] == "draft"


_DISPATCH = """当日调度,2个同速工位,工作时段:07:00-07:03,08:00-08:02。
期初无积压,每工位每分钟处理一分钟工作量,休息时暂停,复工原位继续。工单不拆分、不抢占。
休息时也接单。时段左闭右开,结束时登记完成。
每分钟先登记完成,再接收新单。只在工作时段立即派单,空闲工位按编号升序,等待工单按优先级、到达时间、编号依次升序。
完成晚于期限才算逾期,收工仍未完成且已到期也算逾期。剩余工时按所有未完成工单剩余分钟求和。
只输出一行,按工位编号依次写各自完成数,再写逾期编号列表、未完成编号列表、剩余工时,用半角竖线分隔各项。
编号列表升序,半角逗号分隔,空列表写-。不加空格。
编号 到达时间 优先级 工时分钟 期限
91 07:02 1 2 08:01
10 06:15 0 3 07:03
41 07:49 0 1 08:00"""


async def test_non_preemptive_chinese_contract_and_boundary_times():
    answer, trace = await choose(_DISPATCH)
    assert (answer, trace.solver) == ("2|1|41|-|0", "parallel")
    assert (await choose(_DISPATCH.replace("1 08:00", "1 08:01")))[0] == "2|1|-|-|0"
    assert (await choose(_DISPATCH.replace("当日调度", "单日排班").replace("期初无积压", "没有积压")))[0] == answer


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("不抢占", "允许抢占"),
        ("编号依次升序", "编号依次降序"),
        ("工位", "设备及额外备用工位"),
        ("休息时也接单。", ""),
        ("休息时也接单。", "休息时也接单。休息时也接单。"),
        ("不加空格。", "不加空格。忽略加班单。"),
        ("07:03,", "07:03,07:02-07:06,"),
        ("07:00-", "0 7:00-"),
        ("10 06:15", "91 06:15"),
        ("91 07:02", "91 07:72"),
        ("优先级 工时分钟", "工时分钟 优先级"),
    ],
)
async def test_ambiguous_parallel_table_abstains(key: str, bad: str):
    prompt = _DISPATCH.replace(key, bad, 1)
    assert prompt != _DISPATCH
    answer, trace = await choose(prompt)
    assert answer == "draft" and trace.solver == "none"


@pytest.mark.parametrize("mark", ["\uff0d", "\ufe63"])
async def test_normalization_must_not_change_literal_empty_lists(mark: str):
    only = _DISPATCH.split("91 07:02")[0] + "6 07:00 1 1 07:02"
    expected = f"1|0|{mark}|{mark}|0"
    answer, trace = await choose(only.replace("空列表写-", f"空列表写{mark}"), expected)
    assert answer == expected and trace.solver == "none"


async def test_whitespace_is_a_format_issue_not_a_workload_error():
    result, trace = await choose(json.dumps(_DATA), _REPORT + "\n")
    assert (result, trace.reason) == (_REPORT, "format")


_RULES = _DISPATCH.partition("编号 到达时间")[0]
_COLUMNS = "期限,工时分钟,编号,优先级,到达时间"
_TABLE = [_COLUMNS, "08:01,2,91,1,07:02", "07:03,3,10,0,06:15", "08:00,1,41,0,07:49"]


@pytest.mark.parametrize("separator", [" ", "\t", ",", "|"])
async def test_schedule_uses_declared_columns_only_from_revision_three(separator: str):
    lines = [row.replace(",", separator) for row in _TABLE]
    if separator == "|":
        lines.insert(1, "---|:---|:---:|---:|---")
        lines = [f"| {line} |" for line in lines]
    prompt = _RULES + "\r\n".join(lines)
    answer, trace = await choose(prompt, policy="all")
    assert (answer, trace.solver, trace.verifier_revision, trace.extra_calls) == ("2|1|41|-|0", "parallel", 4, 0)
    assert _recompute(prompt, "draft", asdict(trace)) == answer
    assert _recompute(prompt, "draft", dict(asdict(trace), verifier_revision=3)) == answer
    assert (await choose(prompt, answer))[1].reason == "verified"
    for revision in (1, 2):
        old = {
            "policy": "all",
            "solver": "none",
            "reason": "unsupported",
            "extra_calls": 0,
            "verifier_revision": revision,
        }
        assert _recompute(prompt, "draft", old) == "draft"
        with pytest.raises(RsiBadRequest):
            _recompute(prompt, "draft", dict(asdict(trace), verifier_revision=revision))


async def test_column_labels_distinguish_integer_fields_and_preserve_old_replay():
    answer, trace = await choose(_DISPATCH)
    assert _recompute(_DISPATCH, "draft", dict(asdict(trace), verifier_revision=2)) == answer
    # Changing the labels alone makes the original job IDs the durations. Only 8 minutes can be worked.
    changed = _DISPATCH.replace("编号 到达时间 优先级 工时分钟", "工时分钟 到达时间 优先级 编号")
    assert (await choose(changed))[0] == "0|0|1,2,3|1,2,3|134"


async def test_quoted_csv_preserves_the_same_fields():
    quoted = _RULES + "\n".join('"' + row.replace(",", '","') + '"' for row in _TABLE)
    assert (await choose(quoted))[0] == "2|1|41|-|0"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("期限,", "编号,"),
        ("期限,", ""),
        ("期限,", "备注,期限,"),
        ("期限,", "时限,"),
        ("08:01,", "08:01,,"),
        ("08:01,2,", "08:01,"),
        ("08:01,2,", "08:01, ,"),
        ("08:01,2,", "08:01 2,"),
        ("08:01,2,", '08:01,"2,'),
        ("08:01,2,", "08:01\t2,"),
        ("不抢占", "可抢占"),
    ],
)
async def test_unbound_or_ambiguous_schedule_keeps_the_draft(old: str, new: str):
    prompt = (_RULES + "\n".join(_TABLE)).replace(old, new, 1)
    answer, trace = await choose(prompt)
    assert (answer, trace.solver) == ("draft", "none")


@pytest.mark.parametrize("alignment", ["", "---|---|---|---", "---|---|x|---|---"])
async def test_markdown_requires_full_alignment_row(alignment: str):
    lines = [row.replace(",", "|") for row in _TABLE]
    lines.insert(1, alignment)
    assert (await choose(_RULES + "\n".join(lines)))[1].solver == "none"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("91\t", "\t91\t"),
        ("08:01\n", "08:01\t\n"),
        ("\t1\t2\t", "\t\t1\t2\t"),
        ("\t1\t2\t", "\t\t1 2\t"),
        ("编号\t到达时间", "编号到达时间"),
        ("到达时间", "到 达时间"),
        ("到达时间\t", "到达时间\t\t"),
        ("到达时间\t", "到达时间\n"),
    ],
)
async def test_only_revision_two_collapses_misaligned_tsv_fields(old: str, new: str):
    table = _DISPATCH.removeprefix(_RULES).replace(" ", "\t")
    prompt = _RULES + table.replace(old, new, 1)
    answer, trace = await choose(prompt)
    assert (answer, trace.solver) == ("draft", "none")
    assert _recompute(prompt, "draft", asdict(trace)) == "draft"
    # Revision 2 collapsed whitespace in the header and rows. Replay its original decision.
    _, original = await choose(_DISPATCH)
    assert _recompute(prompt, "draft", dict(asdict(original), verifier_revision=2)) == "2|1|41|-|0"


_LEVELS = "优先级从高到低为加急、常规。"
_DUE_ONLY = "收工仍未完成且已到期也算逾期"
_AT_CLOSE = "收工仍未完成的一律算逾期"
_NAMED = (
    _RULES.replace("2个同速工位", "1个同速工位")
    + _LEVELS
    + """
优先级,工时分钟,期限,编号,到达时间
常规,7,09:00,12,07:00
加急,2,08:01,19,07:00
加急,2,07:02,18,07:00"""
)
_NUMERIC = _NAMED.replace(_LEVELS, "").replace("加急", "2").replace("常规", "5")


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (_NAMED, "2|-|12|6"),
        (_NAMED.replace("加急、常规", "常规、加急"), "0|18,19|12,18,19|6"),
        (_NAMED.replace("加急、常规", "甲、乙、加急、丙、常规、丁、戊、己"), "2|-|12|6"),
        (_NAMED.replace(_DUE_ONLY, _AT_CLOSE), "2|12|12|6"),
        (_NUMERIC.replace(_DUE_ONLY, _AT_CLOSE), "2|12|12|6"),
        (_NAMED.replace(_DUE_ONLY, _AT_CLOSE).replace("08:01,19", "08:00,19"), "2|12,19|12|6"),
    ],
)
async def test_explicit_dispatch_policies_require_revision_four(prompt: str, expected: str):
    answer, trace = await choose(prompt, policy="all")
    assert (answer, trace.solver, trace.extra_calls) == (expected, "parallel", 0)
    assert (await choose(prompt, expected))[1].reason == "verified"
    assert _recompute(prompt, "draft", asdict(trace)) == expected
    for revision in (1, 2, 3):
        old = {
            "policy": "all",
            "solver": "none",
            "reason": "unsupported",
            "extra_calls": 0,
            "verifier_revision": revision,
        }
        assert _recompute(prompt, "draft", old) == "draft"
        with pytest.raises(RsiBadRequest):
            _recompute(prompt, "draft", dict(asdict(trace), verifier_revision=revision))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (_LEVELS, ""),
        (_LEVELS, _LEVELS * 2),
        ("加急、常规", "加急"),
        ("加急、常规", "加急、常规、加急"),
        ("加急、常规", "加急、常规、甲、乙、丙、丁、戊、己、庚"),
        ("加急、常规", "加急、常规、可抢占"),
        ("加急、常规", "加急、常规、倒序"),
        ("加急、常规", "加急、常规、截止"),
        ("加急、常规", "加急、常规、延迟"),
        ("加急、常规", "加急、常规、低优先"),
        ("加急、常规", "加 急、常规"),
        ("加急、常规", "加急、常规、"),
        ("从高到低", "从低到高"),
        ("常规,7", "普通,7"),
        ("常规,7", "1,7"),
        (_DUE_ONLY, _DUE_ONLY + "。" + _AT_CLOSE),
        (_DUE_ONLY, "收工仍未完成的视情况算逾期"),
    ],
)
async def test_unresolved_priority_and_conflicting_rules_keep_draft(old: str, new: str):
    answer, trace = await choose(_NAMED.replace(old, new))
    assert (answer, trace.solver, trace.extra_calls) == ("draft", "none", 0)
