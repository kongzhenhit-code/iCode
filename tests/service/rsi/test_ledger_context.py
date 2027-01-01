# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A business heading cannot supply missing rules, scope filters or field names."""

from __future__ import annotations

import pytest

from chrys.service.rsi.ledger_check import solve_ledger
from tests.service.rsi.test_ledger_check import _SHORT

_TABLE = """表头:地区 订单号 客户 金额 操作 版本 状态。
每个订单号保留最高版本,然后排除无效记录。按地区与客户的组合统计净额。收款记正、退货记负。
各地区按净额降序取前一名客户。同额按木兰、青竹顺序。上榜客户净额之和为地区得分。
地区按得分降序排列,同分时按北城、南城顺序。另算全部最新且有效的交易净额之和。
每地区写成“地区:第一名客户=得分”。最后附总净额,各段用竖线连接。总净额只写数字。
北城 x1 木兰 44 收款 2 有效
北城 x2 青竹 60 收款 1 有效
北城 x2 青竹 60 收款 2 无效
南城 x3 青竹 45 收款 1 有效
南城 x4 木兰 12 退货 1 有效
北城 x1 木兰 85 收款 1 有效"""

_ANSWER = "南城:青竹=45|北城:木兰=44|77"


@pytest.mark.parametrize(
    "title",
    [
        "电商平台季末核对地区客户交易台账",
        "连锁餐饮企业年终结账时复核客户销售榜",
        "一家社区超市日终核对销售榜",
        "周末核对地区销售台账",
        "核对地区客户台账",
        "某零售商在月结时复核地区客户账本",
    ],
)
def test_context_preserves_latest_versions_and_total(title: str) -> None:
    prompt = title + "。" + _TABLE
    assert solve_ledger(prompt, _ANSWER) == (_ANSWER, "verified")
    assert solve_ledger(prompt, _ANSWER[:-2] + "89") == (_ANSWER, "ledger_total")


@pytest.mark.parametrize(
    "title",
    [
        "社区超市月末只核对本月客户销售榜",
        "服装店截至周末核对地区台账",
        "电商平台2026年第一季度核对销售榜",
        "上月核对客户销售榜",
        "本周末核对地区销售榜",
        "社区超市月末核对北城客户销售榜",
        "排除退款后核对客户台账",
        "电商平台季末核对门店客户交易台账",
        "电商平台季末核对地区会员交易台账",
        "虚构场景月末核对客户销售榜",
        "核对客户销售榜。核对销售榜",
        "核对客户销售榜。先排除无效记录",
        "核对客户销售榜。按地区与客户汇总净额",
        "核对客户销售榜。不跨门店冲抵",
        "核对客户销售榜。只保留正数",
        "核对客户销售榜。忽略退货",
    ],
)
def test_context_must_not_filter_rows_or_change_rules(title: str) -> None:
    with pytest.raises(ValueError):
        solve_ledger(title + "。" + _TABLE, "keep draft")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("地区与客户", "部门与客户"),
        ("前一名客户", "前一名会员"),
        ("地区按得分", "区域按得分"),
        ("地区:第一名客户", "门店:第一名客户"),
        ("地区 订单号", "门店 订单号"),
        ("收款记正、退货记负。", ""),
    ],
)
def test_context_needs_consistent_grouping_and_complete_rules(old: str, new: str) -> None:
    assert old in _TABLE
    with pytest.raises(ValueError):
        solve_ledger("连锁咖啡店月末核对地区客户台账。" + _TABLE.replace(old, new), "keep draft")


def test_store_names_do_not_introduce_new_grouping_rules() -> None:
    source = _TABLE.replace("地区", "门店").replace("北城", "北区").replace("客户", "顾客")
    prompt = "连锁便利店在月末核对门店顾客销售榜。" + source.replace("收款记正", "不跨门店冲抵。收款记正")
    expected = _ANSWER.replace("北城", "北区")
    assert solve_ledger(prompt, expected) == (expected, "verified")


def test_context_is_first_only_and_replay_modes_are_distinct() -> None:
    title = "社区超市日终核对会员销售榜。"
    assert solve_ledger(title + _SHORT, "")[0] == "X:B=-1|Y:A=-3|-14"
    for options in ({"legacy": True}, {"context": False}, {"legacy": True, "context": False}):
        with pytest.raises(ValueError):
            solve_ledger(title + _SHORT, "", **options)
    with pytest.raises(ValueError):
        solve_ledger(_SHORT.replace("再去掉", title + "再去掉"), "")
    assert solve_ledger(_TABLE, _ANSWER, context=False) == (_ANSWER, "verified")
    with pytest.raises(ValueError):
        solve_ledger(_TABLE, _ANSWER, legacy=True)
    assert solve_ledger(_SHORT, "", legacy=True) == solve_ledger(_SHORT, "", context=False)
