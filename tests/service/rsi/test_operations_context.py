# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Context may identify actors and duration, but never override operational rules."""

from __future__ import annotations

import pytest

from chrys.service.rsi import operations_check as ops

_SUPPLY = "零售公司配送仓连续两天为丙、丁两家门店供货"
_STOCK = f"""{_SUPPLY}。期初为空。每日先报废过期批次,到期日可用,再入库,最后依次发给丁、丙。
丙丁共用库存。不足则整单跳过,不补发。可跨批次,先到期先出,同日批号取小者。第2天发货后立即结算。
列:日号收货批次丙需求丁需求,空格分批号:到期日号:件数,-无收货。
只输出一行“累计报废件数|丙累计实发件数|丁累计实发件数|正库存批次清单”。
批号升序,逗号分隔批号:件数。半角整数,不补零,无空格或解释。
1 L:1:12 10 7
2 S:3:19 4 8"""

_OPERATOR = "售后服务中心仅有一位客服专员"
_QUEUE = f"""{_OPERATOR}\uff0c处理以下工单。每行是“代号 到达日期 到达时刻 优先级 所需工时分钟”。
2028年同一时区。工作日:周一至周五09:00至17:00,无节假日。休息时只收单。
优先级越大越优先,同级按首次到达先后。每分钟先收单再择优处理一分钟。抢占后续做,切换免费。完成记分钟末。
输出:完工顺序|W的完成时刻|Y的完成时刻|全部完成时刻。代号连写。半角MM-DD HH:MM,仅日期时间间留一空格。
W 01-03 16:40 1 30
Y 01-03 16:53 2 15
N 01-04 09:04 2 6"""


@pytest.mark.parametrize("intro", [_SUPPLY, "食品仓库连续2天给丁和丙备货", "冷库连续二天为丙与丁两位客户发货"])
def test_customer_list_does_not_fix_dispatch_order(intro: str) -> None:
    prompt = _STOCK.replace(_SUPPLY, intro)
    assert ops.solve_stock(prompt, "")[0] == "5|4|15|S:7"
    assert ops.solve_stock(prompt.replace("发给丁、丙", "发给丙、丁"), "")[0] == "2|14|8|S:7"
    reverse = prompt.replace("丙需求丁需求", "丁需求丙需求")
    assert ops.solve_stock(reverse, "")[0] == "2|8|14|S:7"
    report = prompt.replace("丙累计实发件数|丁累计实发件数", "丁累计实发件数|丙累计实发件数")
    assert ops.solve_stock(report, "")[0] == "5|15|4|S:7"
    with pytest.raises(ValueError):
        ops.legacy_operation("stock", prompt, "")


@pytest.mark.parametrize(("duration", "days"), [("十", 10), ("十二", 12), ("二十", 20), ("二十一", 21), ("103", 103)])
def test_inventory_duration_requires_all_declared_days(duration: str, days: int) -> None:
    prompt = _STOCK.replace("连续两天", f"连续{duration}天").replace("第2天", f"第{days}天")
    prompt = prompt.replace("S:3:", f"S:{days}:")
    prompt += "".join(f"\n{n} - 0 0" for n in range(3, days + 1))
    assert ops.solve_stock(prompt, "")[0] == "5|4|15|S:7"
    with pytest.raises(ValueError):
        ops.solve_stock(prompt.rsplit("\n", 1)[0], "")


@pytest.mark.parametrize(
    "change",
    [
        ("丙丁共用", "甲丁共用"),
        ("发给丁、丙", "发给乙、丙"),
        ("丙需求丁需求", "丙需求丙需求"),
        ("丙累计实发件数", "乙累计实发件数"),
        ("只输出一行", "只输出两行"),
    ],
)
def test_stock_checks_all_customer_references_and_literal_output(change: tuple[str, str]) -> None:
    with pytest.raises(ValueError):
        ops.solve_stock(_STOCK.replace(*change), "")


@pytest.mark.parametrize(
    "intro",
    [
        "连续两天",
        "零售公司配送仓连续三天为丙、丁两家门店供货",
        "库存为零且" + _SUPPLY,
        _SUPPLY.replace("丙、丁", "丙、甲"),
        _SUPPLY.replace("丙、丁", "丙、丙"),
        _SUPPLY.replace("两天", "十十天"),
        _SUPPLY.replace("两天", "02天"),
        _SUPPLY.replace("为", "依次为"),
        _SUPPLY + ",丙优先",
        _SUPPLY + "。不允许拒单",
    ],
)
def test_reject_inconsistent_or_unparsed_stock_context(intro: str) -> None:
    with pytest.raises(ValueError):
        ops.solve_stock(_STOCK.replace(_SUPPLY, intro), "")


@pytest.mark.parametrize("operator", [_OPERATOR, "维修中心只有1名工程师", "客服中心只有一名客服"])
def test_explicit_single_worker_preserves_preemption(operator: str) -> None:
    prompt = _QUEUE.replace(_OPERATOR, operator)
    expected = "YNW|01-04 09:31|01-04 09:08|01-04 09:31"
    assert ops.solve_queue(prompt, expected) == (expected, "verified")
    with pytest.raises(ValueError):
        ops.legacy_operation("queue", prompt, "")


@pytest.mark.parametrize(
    "operator",
    [
        "客服中心有客服",
        "客服中心仅有两名客服",
        "维修中心至少一名工程师",
        "维修中心仅有一组工程师",
        "维修中心每班只有一名工程师",
        "维修中心只有一名工程师和一名助理",
        "维修中心只有一名工程师,可同时接两单",
        "暂停抢占的维修中心只有一名工程师",
        "维修中心只有一名工程师。临时工协助",
    ],
)
def test_reject_ambiguous_staff_or_extra_rules(operator: str) -> None:
    with pytest.raises(ValueError):
        ops.solve_queue(_QUEUE.replace(_OPERATOR, operator), "")


def test_legacy_replay_requires_original_context_and_output() -> None:
    stock = _STOCK.replace(_SUPPLY, "仓库日结")
    queue = _QUEUE.replace(_OPERATOR + "\uff0c", "单客服")
    assert ops.solve_stock(stock, "")[0] == "5|4|15|S:7"
    with pytest.raises(ValueError):
        ops.legacy_operation("stock", stock, "")
    with pytest.raises(ValueError):
        ops.legacy_operation("stock", _STOCK.replace("只输出一行", "只输出"), "")
    stock = stock.replace("只输出一行", "只输出")
    assert ops.legacy_operation("stock", stock, "") == ops.solve_stock(stock, "")
    assert ops.legacy_operation("queue", queue, "") == ops.solve_queue(queue, "")
    with pytest.raises(ValueError):
        ops.legacy_operation("other", queue, "")
