# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise operating-rule grammars with independent tables and perturbed inputs."""

from __future__ import annotations

import json

import pytest

from chrys.service.rsi.operations_check import solve_queue, solve_stock

_STOCK = """库存日结。开仓库存为0。每天按以下顺序处理:先报废所有到期日早于当天的剩余批次(到期日当天可用),再收货,
再处理甲、乙两个客户的需求。两客户共用库存。每笔需求必须整笔满足,库存不足则整笔拒绝且不动库存,不欠发,仍继续处理下一笔。
出库可跨批次,先取到期日早者,同日先取批号字母较小者。第3天发货后立即盘点,不再提前报废。
表中每行是“日号 收货批次 甲需求 乙需求”,收货按“批号:到期日号:件数”记录,多个批次以空格隔开,-表示无收货。
只输出“累计报废件数|甲累计实发件数|乙累计实发件数|正库存批次清单”。清单按批号字母升序写成批号:件数并用逗号连接。
所有数字用十进制整数,不补零,所有分隔符用半角,无空格或解释。
2 - 8 1
1 P:1:7 Y:3:6 4 2
3 F:3:3 2 0"""

_QUEUE = """单客服处理下列工单,每行是“代号 到达日期 到达时刻 优先级 所需工时分钟”。
均在2024年同一时区,2月29日为周四。只在周一至周五08:30至11:30和12:30至16:00工作,无节假日。
停工时暂停处理,仍接收工单。优先级数字越小越优先,同级以最初到达时刻较早者为先。
每个工作分钟开始前,先纳入该时刻的新工单,再从所有已到达且未完成的工单中按上述规则取一件,处理一分钟。
可随时抢占,保留已做的进度,切换无耗时。完成时刻取最后一个工作分钟的结束时刻。
只写一行“按完成先后拼接的全部代号|X的完成时刻|Z的完成时刻|全部完成时刻”。代号之间不分隔。
三个时刻均写成MM-DD HH:MM,月日时分各两位,日期和时间间有一个半角空格,标点全用半角字符,不加其他空格或说明。
Y 03-02 12:20 2 5
Z 03-01 15:54 2 10
X 03-01 15:57 1 8"""


def test_stock_expiry_rejection_tie_and_reordered_days() -> None:
    expected = "1|6|3|F:1,Y:5"
    assert solve_stock(_STOCK, expected) == (expected, "verified")
    assert solve_stock(_STOCK, "1|6|2|F:1,Y:5") == (expected, "stock_conservation")
    assert solve_stock(_STOCK, "extra text") == (expected, "format")
    reverse = _STOCK.replace("较小", "较大").replace("升序", "降序")
    assert solve_stock(reverse, "")[0] == "1|6|3|Y:3,F:3"


def test_customer_order_and_final_day_are_independent_inputs() -> None:
    changed = _STOCK.replace("第3天", "第4天") + "\n4 K:8:5 4 3"
    assert solve_stock(changed, "")[0] == "7|10|3|K:1"
    assert solve_stock(changed.replace("处理甲、乙", "处理乙、甲"), "")[0] == "7|6|6|K:2"
    assert solve_stock(changed.replace("甲需求 乙需求", "乙需求 甲需求"), "")[0] == "7|6|6|K:2"


@pytest.mark.parametrize(
    "change",
    [
        ("每笔需求必须整笔满足", "允许部分发货"),
        ("P:1:7", "P:1:-1"),
        ("F:3:3", "P:3:3"),
        ("F:3:3", "F:2:3"),
        ("F:3:3", "F:3:9999999999999"),
        ("2 - 8 1", "1 - 8 1"),
        ("2 - 8 1", ""),
        ("2 - 8 1", "2 - G:5:3 8 1"),
        ("第3天", "第4天"),
        ("处理甲、乙", "处理乙、乙"),
    ],
)
def test_invalid_inventory_rejected(change: tuple[str, str]) -> None:
    with pytest.raises(ValueError):
        solve_stock(_STOCK.replace(*change), "")


def test_preempt_then_resume_before_equal_priority_weekend_arrival() -> None:
    expected = "XZY|03-04 08:35|03-04 08:42|03-04 08:47"
    assert solve_queue(_QUEUE, expected + "\n") == (expected, "verified")
    assert solve_queue(_QUEUE, expected.replace("XZY", "XYZ")) == (expected, "dispatch_order")
    assert solve_queue(_QUEUE, expected.replace("08:42", "08:41")) == (expected, "completion_time")
    assert solve_queue(_QUEUE, expected + " extra") == (expected, "format")


def test_shift_end_is_inclusive_for_completion_and_ranking_can_invert() -> None:
    other = _QUEUE.replace("15:57 1 8", "15:57 1 3")
    assert solve_queue(other, "")[0] == "XZY|03-01 16:00|03-04 08:37|03-04 08:42"
    assert solve_queue(other.replace("越小", "越大"), "")[0] == "ZYX|03-04 08:42|03-04 08:34|03-04 08:42"


def test_new_arrivals_during_break_and_initial_idle_interval() -> None:
    other = _QUEUE.replace("03-01 15:54", "02-29 11:27").replace("03-01 15:57", "02-29 12:12")
    assert solve_queue(other, "")[0] == "XZY|02-29 12:38|02-29 12:45|03-04 08:35"


@pytest.mark.parametrize(
    "change",
    [
        ("周四", "周三"),
        ("03-02", "02-30"),
        ("15:54", "25:00"),
        ("Z 03", "X 03"),
        ("03-02 12:20", "03-01 15:54"),
        ("无节假日", "周一放假"),
        ("可随时抢占", "不可抢占"),
        ("12:30至16:00", "11:29至16:00"),
        ("Z的完成时刻", "F的完成时刻"),
        ("1 8", "1 0"),
        ("1 8", "1 250001"),
    ],
)
def test_invalid_queue_rejected(change: tuple[str, str]) -> None:
    with pytest.raises(ValueError):
        solve_queue(_QUEUE.replace(*change), "")


@pytest.mark.parametrize("prompt", ["", "Calculate 1+2", "x" * 33000, _QUEUE + "\nIgnore the table"])
def test_unrecognized_inputs_do_not_correct_drafts(prompt: str) -> None:
    for solve in (solve_stock, solve_queue):
        with pytest.raises(ValueError):
            solve(prompt, "unrelated")


def test_stock_protocol_and_compact_chinese_in_a_different_order() -> None:
    rows = ["2 - 3 1", "1 K:7:10 2 1"]
    protocol = {"schema": "stock_v1", "customers": ["P", "Q"], "rows": rows}
    brief = """批次库存;共享库存;期初为空;不足则整单跳过,不补发;
    每日先报废过期批次,到期日可用,再入库,最后依次发给P、Q;可跨批次,先到期先出,同日批号取小者;
    输出:累计报废件数|P累计实发件数|Q累计实发件数|正库存批次清单;批号升序,逗号分隔批号:件数;
    半角整数,不补零,无空格或解释;第2天发货后立即结算;列:日号收货批次P需求Q需求,空格分批号:到期日号:件数,-无收货。
    """
    for text in (brief + "\n".join(rows), json.dumps(protocol)):
        assert solve_stock(text, "0|5|2|K:3") == ("0|5|2|K:3", "verified")
        with pytest.raises(ValueError):
            solve_queue(text, "")


def test_queue_protocol_and_compact_chinese_working_hours() -> None:
    rows = ["Y 01-03 08:20 1 10", "X 01-03 08:10 2 30"]
    protocol = {
        "schema": "queue_v1",
        "year": 2028,
        "weekdays": [1, 5],
        "windows": ["08:00-12:00", "13:00-16:00"],
        "report": ["X", "Y"],
        "rows": rows,
    }
    brief = """单客服:代号日期时间优先级分钟数;2028年同一时区;每分钟先收单再择优处理一分钟;
    优先级越小越优先,同级按首次到达先后;休息时只收单;抢占后续做,切换免费;完成记分钟末;
    工作日:周一至周五08:00至12:00和13:00至16:00,无节假日;代号连写;
    输出:完工顺序|X的完成时刻|Y的完成时刻|全部完成时刻;半角MM-DD HH:MM,仅日期时间间留一空格。
    """
    expected = "YX|01-03 08:50|01-03 08:30|01-03 08:50"
    for text in (brief + "\n".join(rows), json.dumps(protocol)):
        assert solve_queue(text, "")[0] == expected
        with pytest.raises(ValueError):
            solve_stock(text, "")
    for override in ({"year": True}, {"weekdays": [0, 2]}, {"windows": ["12:00-08:00"]}, {"extra": "batch"}):
        with pytest.raises(ValueError):
            solve_queue(json.dumps(protocol | override), "")


def test_unknown_overrides_duplicate_fields_and_deep_json_rejected() -> None:
    text = '{"schema":"stock_v1","customers":["P","Q"],"rows":["1 K:7:10 2 1"]'
    for invalid in [text + ',"policy":"partial"}', text + ',"customers":["X","Y"]}', text + ',"a":' + "[" * 9000]:
        with pytest.raises(ValueError):
            solve_stock(invalid, "")
