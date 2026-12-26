# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Route certification tests with hand-calculated trips and asymmetric legs."""

from __future__ import annotations

import json

import pytest

from chrys.service.rsi.case_runner import StubCaseRunner
from chrys.service.rsi.route_check import solve_route, validate_route_source
from chrys.service.rsi.verified import VerifiedRunner


def _spec(**overrides: object) -> dict[str, object]:
    return {
        "depot": "R",
        "start": "06:10",
        "deadline": "06:31",
        "window": "start",
        "stops": [["X", "06:16", "06:30", 3], ["Y", "06:17", "06:25", 2]],
        "matrix": [[0, 3, 6], [2, 0, 5], [4, 4, 0]],
        "peak": ["06:19", "06:22", 1],
        "drive": 3,
        "wait": 2,
        "tolls": [["X", "Y", 7]],
        "objective": "cost",
        "fields": [["顺序", "route"], ["开工", "starts"], ["回库", "return"], ["总费", "cost"]],
        **overrides,
    }


_SOURCE = """一辆车06:10出发, 最晚06:31回库。早到等到开窗, 其余时间立刻出发。
站点 开工时间窗 耗时
X 06:16-06:30 3
Y 06:17-06:25 2
车程矩阵行列按R、X、Y排列
0 3 6
2 0 5
4 4 0
发车高峰06:19至06:22 (不含06:22) 增加1分钟。行车每分钟3元, 等待每分钟2元, X-Y双向另付7元。
总费最低优先, 同价则最早回库。输出“顺序=站名串|开工=时间串|回库=时刻|总费=金额”。"""
_YX = "顺序=YX|开工=06:17,06:24|回库=06:29|总费=48"
_XY = "顺序=XY|开工=06:16,06:25|回库=06:31|总费=52"


def test_enumeration_replays_inclusive_start_window_and_costs() -> None:
    assert solve_route(_spec(), _YX) == (_YX, "verified")
    assert solve_route(_spec(), _XY) == (_YX, "suboptimal")
    assert solve_route(_spec(window="finish"), _XY) == (_YX, "time_window")
    assert solve_route(_spec(deadline="06:30"), _XY) == (_YX, "deadline")
    constrained = _spec(precedence=[["X", "Y"]])
    assert solve_route(constrained, _YX) == (_XY, "precedence")
    assert solve_route(constrained, _XY) == (_XY, "verified")


def test_policies_choose_different_routes_and_lexicographic_ties() -> None:
    # Different amounts of waiting make the cheaper route slower.
    spec = _spec(peak=None, wait=0, matrix=[[0, 3, 6], [2, 0, 4], [4, 4, 0]])
    # X then Y drives 11 minutes but must wait three, returning at 06:29.
    # Y then X drives 12 and waits only one, returning at 06:28.
    assert solve_route(spec, "")[0] == "顺序=XY|开工=06:16,06:23|回库=06:29|总费=40"
    assert solve_route({**spec, "objective": "return"}, "")[0] == "顺序=YX|开工=06:17,06:23|回库=06:28|总费=43"
    # Equal fares: break the tie by earlier return.
    assert solve_route({**spec, "drive": 2, "wait": 1}, "")[0].startswith("顺序=YX|")


def test_depot_return_includes_peak_and_toll_in_both_directions() -> None:
    spec = _spec(
        stops=[["X", "06:13", "06:16", 3]],
        matrix=[[0, 3], [2, 0]],
        window="finish",
        tolls=[["R", "X", 2]],
        peak=["06:16", "06:17", 4],
        fields=[["顺序", "route"], ["等待", "wait"], ["车程", "drive"], ["通行费", "toll"], ["总费", "cost"]],
        sep=";",
    )
    assert solve_route(spec, "") == ("顺序=X;等待=0;车程=9;通行费=4;总费=31", "format")
    spec["peak"] = ["06:14", "06:16", 4]
    assert solve_route(spec, "")[0] == "顺序=X;等待=0;车程=5;通行费=4;总费=19"


def test_separators_and_alternative_equal_optima() -> None:
    spec = _spec(
        stops=[["X", "06:10", "06:45", 1], ["Y", "06:10", "06:45", 1]],
        matrix=[[0, 3, 3], [3, 0, 3], [3, 3, 0]],
        peak=None,
        route_sep="-",
        time_sep="/",
    )
    for order in ("X-Y", "Y-X"):
        draft = f"顺序={order}|开工=06:13/06:17|回库=06:21|总费=34"
        assert solve_route(spec, draft) == (draft, "verified")


@pytest.mark.parametrize(
    ("draft", "code"),
    [
        (_YX + "\n", "verified"),
        (_YX.replace("48", "49"), "cost"),
        (_YX.replace("06:24", "06:23"), "inconsistent"),
        (_YX.replace("YX", "XX"), "inconsistent"),
        (_YX.replace("|", "/"), "format"),
        ("", "format"),
    ],
)
def test_draft_diagnostics(draft: str, code: str) -> None:
    assert solve_route(_spec(), draft) == (_YX, code)


@pytest.mark.parametrize(
    "changes",
    [
        {"deadline": "06:28"},
        {"start": "24:00"},
        {"drive": True},
        {"wait": -1},
        {"peak": ["12:10", "12:10", 1]},
        {"matrix": [[0, 2], [2, 0]]},
        {"stops": [["X", "06:10", "06:15", 1]] * 9},
        {"stops": [["X", "06:10", "06:15", 1]] * 2},
        {"tolls": [["A", "B", 4]]},
        {"tolls": [["X", "Y", 1], ["Y", "X", 1]]},
        {"precedence": [["X", "Y"], ["Y", "X"]]},
        {"fields": [["{value}", "route"]]},
        {"fields": [["顺序", "route"], ["总费", "__dict__"]]},
        {"sep": "\n"},
        {"template": "{route.__class__}"},
        {"objective": "profit"},
    ],
)
def test_invalid_or_infeasible(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        solve_route(_spec(**changes), "")


def test_source_matching_cross_checks_primary_facts() -> None:
    assert validate_route_source(_SOURCE, _spec())
    assert validate_route_source(_SOURCE + "X须先于Y", _spec(precedence=[["X", "Y"]]))
    for original, edit in (
        ("X 06:16", "X 06:17"),
        ("0 3 6", "0 3 9"),
        ("06:31", "06:30"),
        ("行车每分钟3元", "行车每分钟2元"),
        ("X-Y", "R-Y"),
        ("另付7元", "另付8元"),
        ("等待每分钟2元", "等待每分钟6元"),
        ("不含06:22", "含06:22"),
        ("增加1分钟", "增加3分钟"),
        ("开工时间窗", "完工时间窗"),
        ("R、X、Y", "R、Y、X"),
        ("总费最低优先", "最早回库优先"),
        ("顺序=", "路线="),
        ("一辆车", "X须先于Y。一辆车"),
    ):
        assert not validate_route_source(_SOURCE.replace(original, edit), _spec()), original
    assert not validate_route_source(_SOURCE, _spec(tolls=[]))
    assert not validate_route_source(_SOURCE + "另有基本费12元", _spec())
    assert not validate_route_source(_SOURCE, _spec(fields=[["顺序", "route"]]))
    swapped = [["顺序", "route"], ["开工", "return"], ["回库", "starts"], ["总费", "cost"]]
    assert not validate_route_source(_SOURCE, _spec(fields=swapped))
    assert not validate_route_source(_SOURCE, {})
    assert not validate_route_source("no source tables", _spec())


@pytest.mark.parametrize("space", [" ", "\t", "\u00a0", "\u3000"])
def test_spaced_charges_must_all_be_grounded(space: str) -> None:
    prompt = _SOURCE.replace("每分钟", "每分钟 ").replace("另付", "另付 ").replace("元", space + "元")
    assert validate_route_source(prompt, _spec())
    for omitted in ({"drive": 0}, {"wait": 0}, {"tolls": []}):
        assert not validate_route_source(prompt, _spec(**omitted))
    assert not validate_route_source(prompt + f"另有基本费12{space}元。", _spec())


@pytest.mark.parametrize("fee", ["十二元", "3.5 元", "2 块", "8 角", "\uffe512", "人民币 20", "6 CNY", "2元5角", "2"])
def test_unsupported_waiting_charge_is_not_free(fee: str) -> None:
    prompt = _SOURCE.replace("等待每分钟2元", "等待每分钟 " + fee)
    assert not validate_route_source(prompt, _spec(wait=0))
    assert not validate_route_source(prompt, _spec())


async def test_missing_wait_rate_cannot_overwrite_the_cheaper_route() -> None:
    prompt = _SOURCE.replace("发车高峰06:19至06:22 (不含06:22) 增加1分钟。", "")
    prompt = prompt.replace("2 0 5", "2 0 4").replace("等待每分钟2元", "等待每分钟 2 元")
    spec = _spec(peak=None, matrix=[[0, 3, 6], [2, 0, 4], [4, 4, 0]])
    # YX costs 12*3 + 1*2 + 7 = 45. XY costs 11*3 + 3*2 + 7 = 46.
    # Omitting the waiting charge reverses the ranking and underquotes XY at 40.
    draft = "顺序=YX|开工=06:17,06:23|回库=06:28|总费=45"
    wrong = "顺序=XY|开工=06:16,06:23|回库=06:29|总费=40"
    omitted = {**spec, "wait": 0}
    assert solve_route(omitted, draft) == (wrong, "suboptimal")

    async def extract(_: str) -> str:
        return json.dumps(omitted)

    async def correct(_: str) -> str:
        return json.dumps(spec)

    incomplete = VerifiedRunner(StubCaseRunner(), extract, policy="routes", timeout=5)
    text, trace = await incomplete.choose(prompt, draft, 5)
    assert (text, trace.winner, trace.reason) == (draft, "direct", "ungrounded")
    grounded = VerifiedRunner(StubCaseRunner(), correct, policy="routes", timeout=5)
    text, trace = await grounded.choose(prompt, wrong, 5)
    assert (text, trace.winner, trace.reason) == (draft, "computed", "suboptimal")


@pytest.mark.parametrize(
    "rule",
    [
        "Y 必须在 X 之前访问。",
        "X 只能在 Y 之后访问。",
        "禁止从 X 直接前往 Y。",
        "不得从Y直接到X。",
        "X 与 Y 不得相邻。",
        "首站必须为 X。",
        "R-X 路段临时封闭。",
    ],
)
def test_source_rejects_unrepresented_order_and_edge_constraints(rule: str) -> None:
    assert not validate_route_source(_SOURCE + rule, _spec())


def test_source_checks_reversed_order_and_explicit_separator() -> None:
    ordered = _spec(precedence=[["Y", "X"]])
    assert validate_route_source(_SOURCE + "完工可以晚于窗口结束。", _spec())
    assert validate_route_source(_SOURCE + "Y 必须在 X 之前访问。", ordered)
    assert validate_route_source(_SOURCE + "X 应在 Y 之后访问。", ordered)
    assert not validate_route_source(_SOURCE + "X 必须在 Y 之前访问。", ordered)
    assert not validate_route_source(_SOURCE, _spec(route_sep="-"))
    assert not validate_route_source(_SOURCE + "时刻串用半角逗号分隔。", _spec(route_sep=","))
    assert validate_route_source(_SOURCE + "站名之间用连字符连接。", _spec(route_sep="-"))
