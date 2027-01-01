# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Public ledger replay contract for changing data, rules and output formats."""

from __future__ import annotations

import json

import pytest

from chrys.service.rsi.ledger_check import solve_ledger

_TABLE = """表头:用户 金额 单号 版本 状态 部门 类型。
按单号取最高版本;然后排除无效记录。按部门和用户汇总净额。收入记正、支出记负。
每部门按净额降序取前3名用户,上榜用户净额之和为部门得分。
同额按丙、乙、甲、丁优先,同分时按上海、杭城顺序,部门按得分从高到低。
总净额为所有最新且有效记录净额之和。
每部门格式为“部门=第1位用户/第2位用户/第3位用户:得分”,最后附总净额,各段用分号分隔。
乙 10 q1 2 有效 上海 收入
甲 10 q2 1 有效 上海 收入
丁 15 q3 1 有效 上海 支出
丙 12 q4 1 有效 上海 支出
乙 6 q1 1 有效 杭城 收入
丙 8 q5 1 有效 杭城 收入
甲 0 q6 1 有效 杭城 收入
乙 2 q7 1 有效 杭城 支出
乙 2 q8 1 有效 杭城 收入
丙 7 q9 1 有效 杭城 支出
丁 88 q9 2 无效 上海 收入"""

_SHORT = """列:编号 版次 组 会员 操作 数额 审核。每个编号保留最新版,再去掉拒绝项。
按组+会员统计净额,入账为正、冲减为负。各组取净额前一位会员,一位净额合计为组得分。
同净额按AB顺序优先,各组按得分降序,同分按XY顺序。
另算所有最新且批准的交易净额合计。各组写成“组:第一名会员=得分”,两个组后接总净额,三段用竖线连接。
a 2 Y B 冲减 3 批准
b 1 X A 冲减 7 批准
c 5 X B 冲减 1 批准
d 2 Y A 冲减 3 批准"""


def _data() -> dict[str, object]:
    return {
        "schema": "ledger_v1",
        "columns": ["amount", "action", "id", "group", "customer", "status", "version"],
        "actions": ["add", "void"],
        "statuses": ["posted", "cancelled"],
        "group_order": ["red", "blue"],
        "customer_order": ["bob", "amy", "jan"],
        "top_k": 2,
        "rows": [
            "80 add ref red amy posted 9",
            "4 add ref blue amy posted 10",
            "100 add stale blue jan posted 7",
            "1 void stale red amy cancelled 8",
            "6 add b1 blue bob posted 1",
            "10 add b2 blue jan posted 1",
            "6 void b3 blue jan posted 1",
            "6 add b1 blue bob posted 1",
            "5 add r1 red amy posted 1",
            "5 add r2 red bob posted 1",
            "8 void r3 red jan posted 1",
        ],
    }


def test_chinese_orders_columns_titles_and_distinct_counters() -> None:
    # Both groups score eight. Off-list debit reduces the grand total to one.
    answer = "上海=乙/甲/丙:8;杭城=丙/乙/甲:8;1"
    assert solve_ledger(_TABLE, answer) == (answer, "verified")
    assert solve_ledger(_TABLE.replace("上海、杭城", "杭城、上海"), answer) == (
        "杭城=丙/乙/甲:8;上海=乙/甲/丙:8;1",
        "group_ranking",
    )


def test_all_negative_single_winner_and_changed_amount() -> None:
    assert solve_ledger(_SHORT, "") == ("X:B=-1|Y:A=-3|-14", "format")
    assert solve_ledger(_SHORT.replace("冲减 1", "冲减 6"), "") == ("Y:A=-3|X:B=-6|-19", "format")


def test_template_literals_are_not_silently_normalized() -> None:
    fullwidth = _SHORT.replace("组:第一名会员=得分", "组\uff1a第一名会员\uff1d得分")
    with pytest.raises(ValueError, match="template"):
        solve_ledger(fullwidth, "X\uff1aB\uff1d-1|Y\uff1aA\uff1d-3|-14")
    with pytest.raises(ValueError, match="template"):
        solve_ledger(_SHORT.replace("组:第一名会员", "组: 第一名会员"), "X: B=-1|Y: A=-3|-14")
    expected = "X:B=-1|Y:A=-3|-14"
    assert solve_ledger("标点均为半角。" + fullwidth, expected) == (expected, "verified")
    assert solve_ledger(_SHORT.replace("列:", "列\uff1a"), expected) == (expected, "verified")


def test_protocol_reordered_rows_numeric_version_and_ties_at_cutoff() -> None:
    obj = _data()
    expected = "red:bob+amy=10|blue:bob+amy=10|16"
    rows = obj["rows"]
    assert isinstance(rows, list)
    for order in (rows, rows[::-1], rows[1::2] + rows[::2]):
        assert solve_ledger(json.dumps({**obj, "rows": order}), expected + "\r\n") == (expected, "verified")
    changed = {**obj, "customer_order": ["jan", "amy", "bob"]}
    assert solve_ledger(json.dumps(changed), expected) == ("red:amy+bob=10|blue:bob+jan=10|16", "group_ranking")


def test_output_tokens_and_negative_net() -> None:
    data = _data()
    data["output"] = {"group": "{score}:{group}={winners}", "join": "&", "sep": ";", "total": "sum={total}"}
    data["top_k"] = 3
    assert solve_ledger(json.dumps(data), "") == ("14:blue=bob&amy&jan;2:red=bob&amy&jan;sum=16", "format")


@pytest.mark.parametrize(
    ("draft", "reason"),
    [
        ("red:bob+amy=10|blue:bob+amy=10|20", "ledger_total"),
        ("red:bob+amy=10|blue:bob+amy=12|16", "ledger_score"),
        ("red:bob+amy=10|blue:bob+jan=10|16", "group_ranking"),
        ("red:bob+amy=10| blue:bob+amy=10|16", "format"),
    ],
)
def test_draft_is_only_a_diagnostic_input(draft: str, reason: str) -> None:
    assert solve_ledger(json.dumps(_data()), draft) == ("red:bob+amy=10|blue:bob+amy=10|16", reason)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("再去掉", "先去掉"),
        ("一位净额", "两位净额"),
        ("两个组", "十个组"),
        ("三段", "四段"),
        ("第一名", "第二名"),
        ("按XY", "按YX,另加五分"),
        ("降序", "升序"),
        ("每个编号", "忽略负数。每个编号"),
        ("操作 数额", "操作 操作"),
        ("Y A 冲减", "Y A 其他"),
    ],
)
def test_partial_or_inconsistent_chinese_rules_refused(old: str, new: str) -> None:
    assert old in _SHORT
    with pytest.raises(ValueError):
        solve_ledger(_SHORT.replace(old, new), "")


@pytest.mark.parametrize(
    "row",
    [
        "2 add ref red amy posted 9",  # conflicting old version, even though a newer one exists
        "4 add ref blue amy cancelled 10",
        "1 add b1 red bob posted 1",
        "2 add b3 red amy posted true",
        "-2 add b4 red amy posted 1",
        "10.5 add b4 red amy posted 1",
        "1 add b4 red amy posted 1 extra",
        "1 add b4 red amy maybe 1",
        "1 add b4 red wan posted 1",
    ],
)
def test_ambiguous_or_malformed_rows_refused(row: str) -> None:
    data = _data()
    rows = data["rows"]
    assert isinstance(rows, list)
    rows.append(row)
    with pytest.raises(ValueError):
        solve_ledger(json.dumps(data), "")


@pytest.mark.parametrize(
    "change",
    [
        {"top_k": True},
        {"top_k": 0},
        {"top_k": 4},
        {"group_order": ["blue", "blue"]},
        {"customer_order": ["jan"]},
        {"actions": ["add", "add"]},
        {"statuses": [None, "posted"]},
        {"schema": "ledger_v2"},
        {"ignore_debits": True},
        {"rows": []},
        {"output": {"group": "{score!r}", "join": "+", "sep": "|", "total": "{total}"}},
        {"output": {"group": "{group}:{winners}={score}", "join": "/", "sep": "/", "total": "{total}"}},
        {"output": {"group": "{group}:{winners}={score}", "join": "+", "sep": "|", "total": "{score}"}},
    ],
)
def test_unknown_or_invalid_options_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        solve_ledger(json.dumps({**_data(), **change}), "")


def test_unknown_input_and_limits() -> None:
    data = json.dumps(_data())
    for prompt in ("安排一张排班表", data.replace('"top_k": 2', '"top_k": 2,"top_k": 3'), " " * 32768 + data):
        with pytest.raises(ValueError):
            solve_ledger(prompt, "")
    with pytest.raises(ValueError):
        solve_ledger(data, "X" * 16385)
