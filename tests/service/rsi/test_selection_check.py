# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Black-box checks for constrained portfolio selection and draft replay."""

from __future__ import annotations

import json

import pytest

from chrys.service.rsi.selection_check import solve_selection


def _portfolio(**changes: object) -> str:
    return json.dumps(
        {
            "schema": "selection_v1",
            "capacity": [7, 5],
            "items": [["P", 3, 1, 7], ["Q", 5, 2, 9], ["R", 3, 3, 8], ["S", 1, 2, 5], ["T", 2, 2, 6]],
            "count": [2, 2],
            "excludes": [["P", "S"]],
            "requires": [["Q", "T"]],
            "groups": [["PQ", 1, 1]],
            "bonuses": [["PR", 3], ["PT", 2]],
            **changes,
        }
    )


@pytest.mark.parametrize(
    ("draft", "diagnosis"),
    [
        ("PR|6|4|18", "verified"),
        ("PR|6|4|18\r\n", "verified"),
        ("PT|5|3|15", "suboptimal"),
        ("QT|7|4|15", "suboptimal"),
        ("PR|6|4|15", "inconsistent"),
        ("PR|6|04|18", "format"),
        ("RP|6|4|18", "format"),
        ("PS|4|3|12", "infeasible"),
        ("QS|6|4|14", "infeasible"),
        ("RT|5|5|14", "infeasible"),
        ("PP|6|2|14", "infeasible"),
        ("TX|0|0|0", "infeasible"),
        ("P|3|1|7", "infeasible"),
    ],
)
def test_replay_diagnoses_submission(draft: str, diagnosis: str) -> None:
    assert solve_selection(_portfolio(), draft) == ("PR|6|4|18", diagnosis)


def test_explicit_resource_priority_and_lexicographic_order() -> None:
    items = [["Y", 1, 5, 10], ["X", 1, 5, 10], ["W", 3, 1, 10]]
    data = {"schema": "selection_v1", "items": items, "capacity": [3, 5], "count": [1, 1]}
    assert solve_selection(json.dumps(data), "")[0] == "X|1|5|10"
    data["tie_break"] = [1, 0]
    assert solve_selection(json.dumps(data), "")[0] == "W|3|1|10"


def test_dependency_chain_overlapping_bonuses_and_negative_score() -> None:
    data = {
        "schema": "selection_v1",
        "capacity": [10],
        "count": [2, 3],
        "items": [["U", 1, 14], ["V", 2, -3], ["W", 6, 3], ["Z", 2, 1]],
        "requires": [["U", "V", "W"]],
        "bonuses": [["UV", 3], ["VW", -2], ["UVW", 4]],
    }
    assert solve_selection(json.dumps(data), "") == ("UVW|9|19", "format")
    assert solve_selection(json.dumps({**data, "capacity": [8]}), "UVW|9|19") == ("WZ|8|4", "infeasible")


def test_one_resource_and_no_mandatory_selection() -> None:
    data = {"schema": "selection_v1", "capacity": [2], "items": [["P", 2, -1], ["Q", 3, 7]]}
    assert solve_selection(json.dumps(data), "|0|0") == ("|0|0", "verified")


def test_complete_chinese_clauses_and_unknown_condition() -> None:
    prompt = """容量为7工时。每项最多选一次。代号、工时、收益如下。
X与Y互斥。选Z须选Y。最大化总收益, 同收益优先总工时最少者, 仍同则选升序拼接后字典序最小者。
只输出“代号串|总工时|总收益”。按字母升序。
Z 2 13
Y 4 7
X 5 18"""
    assert solve_selection(prompt, "X|5|18") == ("YZ|6|20", "suboptimal")
    for extra in ("不得选择Y。", "容量为10工时。", "选择Z额外奖励5分。"):
        with pytest.raises(ValueError):
            solve_selection(extra + prompt, "")


def test_selection_heading_cannot_hide_a_limit() -> None:
    rules = """容量为3工时。每项最多选一次。代号、工时、收益如下。
最大化总收益, 同收益优先总工时最少者, 仍同则选升序拼接后字典序最小者。
只输出“代号串|总工时|总收益”。按字母升序。
A 1 1
B 1 2
C 1 3"""
    assert solve_selection("选择一组项目。" + rules, "ABC|3|6")[1] == "verified"
    assert solve_selection("选择一组展会展品。至多选二项。" + rules, "BC|2|5")[1] == "verified"
    for heading in ("选择一组至多两项的项目。", "选择一组恰好二项的项目。", "选择一组彼此互斥的项目。"):
        with pytest.raises(ValueError, match="unsupported selection clause"):
            solve_selection(heading + rules, "BC|2|5")


def test_multiple_dimensions_and_bonus_clauses() -> None:
    prompt = """每行依次为“代号 工时 面积 基础分”。每项最多选一次。恰好选二项。
总工时不超过7, 总面积不超过5。P、Q中恰好选一个。P与S互斥。选Q须选T。
协同分只计一次: 同时选P和R加3分, 同时选P与T加2分。
最大化总分, 同分优先总工时最少者, 再选总面积较低者, 仍同则选升序拼接后字典序最小者。
只输出“升序代号串|总工时|总面积|总分”。
P 3 1 7
Q 5 2 9
R 3 3 8
S 1 2 5
T 2 2 6"""
    assert solve_selection(prompt, "") == solve_selection(_portfolio(), "")
    with pytest.raises(ValueError):
        solve_selection(prompt.replace("总工时|总面积", "总面积|总工时"), "")


@pytest.mark.parametrize(
    "changes",
    [
        {"count": [4, 1]},
        {"capacity": [0, 0]},
        {"capacity": [True, 5]},
        {"capacity": [0] * 5},
        {"items": [["P", 3, 2, 4], ["P", 1, 2, 3]]},
        {"items": [[chr(i), 1, 1, 1] for i in range(ord("A"), ord("T"))]},
        {"groups": [["PZ", 0, 1]]},
        {"groups": [["PQ", 1, 1], ["QP", 0, 2]]},
        {"bonuses": [["PQ", 2], ["QP", -4]]},
        {"requires": [["Q", "Q"]]},
        {"excludes": [["X", "S"]]},
        {"tie_break": [0, 0]},
        {"tie_break": [2]},
        {"schema": "other"},
        {"free_text": "new rules"},
        {"groups": [["PQ", 1, 1]] * 33},
    ],
)
def test_invalid_infeasible_or_out_of_scope(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        solve_selection(_portfolio(**changes), "")


def test_duplicate_json_key_raises() -> None:
    with pytest.raises(ValueError, match="duplicate property"):
        solve_selection('{"schema":"selection_v1","schema":"selection_v1"}', "")


def test_impossible_extensions_do_not_enumerate_the_full_power_set(monkeypatch):
    from chrys.service.rsi import selection_check

    calls = 0
    evaluate = selection_check._evaluate

    def counted(problem, selected):
        nonlocal calls
        calls += 1
        assert calls < 500, "a capacity of one rules out every pair and larger set"
        return evaluate(problem, selected)

    monkeypatch.setattr(selection_check, "_evaluate", counted)
    data = {"schema": "selection_v1", "capacity": [1], "items": [[c, 1, 1] for c in "ABCDEFGHIJKLMNOPQR"]}
    assert solve_selection(json.dumps(data), "Q|1|1") == ("A|1|1", "suboptimal")


@pytest.mark.parametrize(
    ("changes", "best"),
    [
        ({"bonuses": [["AZ", 23]], "requires": [["A", "Z"]]}, "AZ|2|12"),
        ({"bonuses": [["AZ", -23]], "count": [2, 2]}, "FZ|2|5"),
        ({"groups": [["AZ", 2, 2]], "count": [2, 2]}, "AZ|2|-11"),
        ({"excludes": [["F", "Z"]], "tie_break": []}, "F|1|5"),
        ({"groups": [["AFZ", 0, 0]]}, "|0|0"),
    ],
)
def test_selection_bounds_with_forced_costs(changes, best):
    data = {
        "schema": "selection_v1",
        "capacity": [2],
        "items": [["Z", 1, 0], ["F", 1, 5], ["A", 1, -11]],
        **changes,
    }
    assert solve_selection(json.dumps(data), best) == (best, "verified")


def test_equal_score_can_improve_secondary_resources_late_in_search():
    data = {
        "schema": "selection_v1",
        "capacity": [10, 10],
        "count": [1, 1],
        "tie_break": [1],
        "items": [["A", 0, 3, 5], ["B", 0, 2, 5], ["Y", 9, 1, 5], ["Z", 0, 1, 5]],
    }
    assert solve_selection(json.dumps(data), "A|0|3|5") == ("Y|9|1|5", "suboptimal")
