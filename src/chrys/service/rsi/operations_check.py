# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Replay bounded inventory and scheduling tables from JSON records or Chinese rule clauses.

Each grammar consumes the complete instruction block. Unknown clauses must not
silently become defaults. A draft affects the diagnosis only, never the replay.
"""

from __future__ import annotations

import csv
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from chrys.service.rsi.case_runner import VERIFIER_REVISION
from chrys.service.rsi.parallel_schedule import Job, Result, schedule

_NUMBER = r"[0-9]{1,9}"
_CLOCK = r"[0-9]{2}:[0-9]{2}"
_WEEKDAYS = "一二三四五六日"
_DAY = 24 * 60


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate protocol fields")
    return dict(pairs)


def _strings(value: object, limit: int) -> list[str]:
    if not isinstance(value, list) or not 0 < len(value) <= limit or any(not isinstance(s, str) for s in value):
        raise ValueError("Expected a bounded string array")
    return value


def _pair(value: object) -> tuple[str, str]:
    first, second = _strings(value, 2)
    if first == second or not re.fullmatch(r"[A-Z甲乙丙丁]{2}", first + second) or len(first) != 1:
        raise ValueError("Expected two different identifiers")
    return first, second


def _protocol(prompt: str, schema: str) -> tuple[dict[str, str], list[str]]:
    """Read a complete JSON object with fixed semantics and no undeclared overrides."""
    try:
        obj = json.loads(prompt, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("Excessive nesting") from exc
    if not isinstance(obj, dict) or obj.get("schema") != schema:
        raise ValueError("Unknown table protocol")
    rows = _strings(obj.get("rows"), 366)
    if schema == "stock_v1":
        if set(obj) != {"schema", "customers", "rows"}:
            raise ValueError("Invalid stock fields")
        a, b = _pair(obj["customers"])
        return {
            "first": a,
            "second": b,
            "left": a,
            "right": b,
            "one": a,
            "two": b,
            "day": str(len(rows)),
            "tie": "小",
            "sort": "升",
        }, rows

    if set(obj) != {"schema", "year", "weekdays", "windows", "report", "rows"}:
        raise ValueError("Invalid queue fields")
    a, b = _pair(obj["report"])
    year, weekdays = obj["year"], obj["weekdays"]
    if type(year) is not int or not 1000 <= year <= 9999:
        raise ValueError("Invalid calendar year")
    if (
        not isinstance(weekdays, list)
        or len(weekdays) != 2
        or any(type(n) is not int or not 1 <= n <= 7 for n in weekdays)
    ):
        raise ValueError("Expected inclusive ISO weekday range")
    windows = _strings(obj["windows"], 12)
    if any(not re.fullmatch(rf"{_CLOCK}-{_CLOCK}", w) for w in windows):
        raise ValueError("Expected HH:MM-HH:MM windows")
    return {
        "year": str(year),
        "first": _WEEKDAYS[weekdays[0] - 1],
        "last": _WEEKDAYS[weekdays[1] - 1],
        "windows": "和".join(w.replace("-", "至") for w in windows),
        "rank": "小",
        "one": a,
        "two": b,
    }, rows


def _parse_clauses(header: str, grammar: tuple[str, ...]) -> dict[str, str]:
    # Clause order is free. Consume every rule once, including output ordering.
    normalized = unicodedata.normalize("NFKC", header).rstrip("。;")
    # A full stop or comma can separate a table preamble and its column
    # declaration, and the daily disposal rule from the receipt rule.
    normalized = re.sub(r"。(?=每行是“代号|再收货,)", ",", normalized)
    clauses = re.split(r"[。;]", normalized)
    if len(clauses) != len(grammar):
        raise ValueError("Missing or extra rule")
    result = {}
    for rule in grammar:
        for i, clause in enumerate(clauses):
            if match := re.fullmatch(rule, clause):
                result.update(match.groupdict(default=""))
                clauses.pop(i)
                break
        else:
            raise ValueError("Unsupported or conflicting operating rule")
    return result


def _table(
    prompt: str, draft: str, schema: str, start: str, grammar: tuple[str, ...]
) -> tuple[dict[str, str], list[str]]:
    if len(prompt) > 32_768 or len(draft) > 16_384:
        raise ValueError("Operations input too large")
    if prompt.lstrip().startswith("{"):
        return _protocol(prompt, schema)
    lines = [line.strip() for line in prompt.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if re.match(start, line):
            if index == 0 or index > 20 or len(lines) - index > 366:
                break
            header = "".join("".join(lines[:index]).split())
            if len(header) > 2048:
                break
            return _parse_clauses(header, grammar), lines[index:]
    raise ValueError("Missing or oversized instruction block or table")


# Recognize whole noun phrases. An arbitrary prefix could contain an extra
# dispatch rule, a second worker or a restriction on which goods can ship.
_SECTOR = r"(?:零售|电商|生鲜|食品|餐饮|团餐|医药|物流|物业|市政|设备|网络|技术|售后|维修|客服)"
_SUPPLY = (
    rf"(?:{_SECTOR}(?:中心|公司|集团)?)?(?:仓库|冷库|冷藏库|冷冻库|配送仓|周转仓|分拨仓|配送中心)"
    r"连续(?P<duration>[1-9][0-9]{0,2}|两|[一二三四五六七八九]|[二三四五六七八九]?十[一二三四五六七八九]?)天"
    r"(?:为|给)(?P<buyer_a>[甲乙丙丁A-Z])[、和与](?P<buyer_b>[甲乙丙丁A-Z])"
    r"(?:两(?:家|位|个)(?:客户|门店|分店|食堂|餐厅|超市|商户))?(?:供货|备货|发货)"
)
_SINGLE_WORKER = (
    rf"(?P<worker>{_SECTOR}(?:服务|支持|维修|报修|运维|调度|受理)?(?:中心|部门|站|部|服务台)"
    r"(?:只有|仅有)[一1][名位](?:客服|客服专员|客服人员|接线员|调度员|坐席|工程师|技术员|值班员)),?"
)


def _duration(text: str) -> int:
    """Read a positive Arabic or Chinese day count matched by the supply grammar."""
    if text.isascii():
        return int(text)
    digits = "零一二三四五六七八九"
    if "十" not in text:
        return 2 if text == "两" else digits.index(text)
    tens, _, units = text.partition("十")
    return 10 * digits.index(tens or "一") + digits.index(units or "零")


_STOCK = (
    rf"(?:仓库|库存)日结|批次库存|{_SUPPLY}",
    r"开仓库存为0|期初为空",
    (
        r"(?:每天(?:严格)?按以下顺序处理:先报废所有到期日早于当天的剩余批次\(到期日当天可用\),再收货,再处理|"
        r"每[日天]先报废到期日早于当天的(?:全部|所有)余货,到期日当天(?:仍)?可用,再收货,(?:之后)?先处理|"
        r"每日先报废过期批次,到期日可用,再入库,最后依次发给)"
        r"(?P<first>[甲乙丙丁A-Z])(?:、|的需求,再处理)(?P<second>[甲乙丙丁A-Z])(?:两个客户的需求|的需求)?"
    ),
    r"(?:两客户|(?P<shared>[甲乙丙丁A-Z]{2}))共用库存|共享库存",
    r"每笔需求必须整笔满足,库存不足(?:则|时)整笔拒绝且不(?:动|扣)库存,不欠发,仍?继续处理下一笔|不足则整单跳过,不补发",
    (
        r"(?:(?:出库可跨批次|允许跨批次出库),先取到期日较?早[者的],同日先取批号字母较|可跨批次,先到期先出,同日批号取)"
        r"(?P<tie>小|大)[者的]"
    ),
    r"第(?P<day>[0-9]{1,3})天(?:发货后立即盘点,不再提前报废|发货后立即结算)",
    (
        r"(?:(?:表中)?每行是“|列:)日号收货批次(?P<left>.)需求(?P<right>.)需求"
        r"(?:”,收货按“批号:到期日号:件数”记录,多个批次以空格隔开,-表示无收货|,空格分批号:到期日号:件数,-无收货)"
    ),
    r"(?:只输出(?P<single_line>一行)?“|输出:)累计报废件数\|(?P<one>.)累计实发件数\|(?P<two>.)累计实发件数\|正库存批次清单”?",
    r"(?:清单按批号字母|批号)(?P<sort>升|降)序(?:写成批号:件数并用逗号连接|,逗号分隔批号:件数)",
    r"所有数字用十进制整数,不补零,所有分隔符用半角,无空格或解释|半角整数,不补零,无空格或解释",
)
_BATCH = re.compile(rf"([A-Z]{{1,8}}):({_NUMBER}):({_NUMBER})")


def _quantity(s: str) -> int:
    if not re.fullmatch(_NUMBER, s):
        raise ValueError("Invalid unsigned quantity")
    return int(s)


def _stock_rows(rows: list[str], days: int) -> dict[int, tuple[list[str], int, int]]:
    result = {}
    for row in rows:
        day, *incoming, left, right = row.split()
        d = _quantity(day)
        if not incoming or d in result or not 1 <= d <= days:
            raise ValueError("Invalid inventory day")
        result[d] = ([] if incoming == ["-"] else incoming, _quantity(left), _quantity(right))
    if len(result) != days:
        raise ValueError("Missing daily record")
    return result


def solve_stock(prompt: str, draft: str) -> tuple[str, str]:
    """Replay daily receipts, expiration and ordered, all-or-nothing shipments."""
    return _solve_stock(prompt, draft, legacy=False)


def _solve_stock(prompt: str, draft: str, *, legacy: bool) -> tuple[str, str]:
    spec, rows = _table(prompt, draft, "stock_v1", r"[0-9]+\s", _STOCK)
    if legacy and (spec.get("duration") or spec.get("single_line")):
        raise ValueError("Unsupported legacy inventory instructions")
    priority = (spec["first"], spec["second"])
    if spec.get("duration"):
        if _duration(spec["duration"]) != int(spec["day"]):
            raise ValueError("Conflicting inventory duration")
        # Listing the buyers does not set the dispatch, input or report order.
        if {spec["buyer_a"], spec["buyer_b"]} != set(priority):
            raise ValueError("Conflicting inventory buyers")
    if spec.get("shared") and set(spec["shared"]) != set(priority):
        raise ValueError("Inconsistent shared customers")
    columns = (spec["left"], spec["right"])
    output = (spec["one"], spec["two"])
    if len(set(priority)) != 2 or set(priority) != set(columns) or set(priority) != set(output):
        raise ValueError("Inconsistent inventory customers")

    stock: dict[str, int] = {}
    expiry: dict[str, int] = {}
    shipped = dict.fromkeys(priority, 0)
    waste = 0
    for day, (items, left, right) in sorted(_stock_rows(rows, int(spec["day"])).items()):
        for batch in list(stock):
            if expiry[batch] < day:
                waste += stock.pop(batch)
        for entry in items:
            match = _BATCH.fullmatch(entry)
            if not match:
                raise ValueError("Invalid receipt")
            name, due, amount = match.groups()
            if name in expiry or int(due) < day or not int(amount) or len(expiry) >= 512:
                raise ValueError("Duplicate, invalid or excessive batches")
            stock[name], expiry[name] = int(amount), int(due)
        # Stable sorting preserves the specified batch tie-break within each expiry.
        batches = sorted(stock, reverse=spec["tie"] == "大")
        batches.sort(key=expiry.__getitem__)
        for customer in priority:
            need = left if customer == columns[0] else right
            if need > sum(stock.values()):
                continue
            shipped[customer] += need
            for batch in batches:
                take = min(need, stock[batch])
                stock[batch] -= take
                need -= take
                if not need:
                    break

    listing = ",".join(f"{k}:{stock[k]}" for k in sorted(stock, reverse=spec["sort"] == "降") if stock[k])
    if not listing:
        raise ValueError("No specified representation for an empty stock list")
    answer = f"{waste}|{shipped[output[0]]}|{shipped[output[1]]}|{listing}"
    text = draft.removesuffix("\n").removesuffix("\r")
    if text == answer:
        return answer, "verified"
    if not re.fullmatch(r"(?:(?:0|[1-9][0-9]*)\|){3}[A-Z]+:[1-9][0-9]*(?:,[A-Z]+:[1-9][0-9]*)*", text):
        return answer, "format"
    return answer, "stock_conservation"


_QUEUE = (
    rf"(?:单客服|{_SINGLE_WORKER})处理(?:下列|以下)工单(?:,行的顺序与到达顺序无关)?,每行是“代号到达日期到达时刻优先级所需工时分钟”|单客服:代号日期时间优先级分钟数",
    r"(?:均在)?(?P<year>[0-9]{4})年同一时区(?:,(?P<m>[0-9]{1,2})月(?P<d>[0-9]{1,2})日为周(?P<weekday>[一二三四五六日]))?",
    (
        r"(?:只在|工作日:)周(?P<first>[一二三四五六日])至周(?P<last>[一二三四五六日])"
        rf"(?P<windows>{_CLOCK}至{_CLOCK}(?:和{_CLOCK}至{_CLOCK}){{0,11}})(?:工作)?,无节假日"
    ),
    r"停工时暂停处理,仍接收工单|休息时只收单",
    r"优先级(?:数字越|越)(?P<rank>小|大)越优先,(?:同级以最初到达时刻较早者为先|同级按首次到达先后)",
    r"每个工作分钟开始前,先纳入该时刻的新工单,再从所有已到达且未完成的工单中按上述规则取一件,处理一分钟|每分钟先收单再择优处理一分钟",
    r"可(?:以|随时)?抢占,保留(?:已做的)?进度,切换无耗时|抢占后续做,切换免费",
    r"完成时刻取最后一个工作分钟的结束时刻|完成记分钟末",
    r"(?:只写一行“按完成先后拼接的全部代号|输出:完工顺序)\|(?P<one>[A-Z])的完成时刻\|(?P<two>[A-Z])的完成时刻\|全部完成时刻”?",
    r"代号之间不分隔|代号连写",
    r"三个时刻均写成MM-DDHH:MM,月日时分各两位,日期和时间间有一个半角空格,标点全用半角字符,不加其他空格或说明|半角MM-DDHH:MM,仅日期时间间留一空格",
)


def _minute(clock: str) -> int:
    if not re.fullmatch(_CLOCK, clock):
        raise ValueError("Invalid clock format")
    hour, minute = map(int, clock.split(":"))
    if hour >= 24 or minute >= 60:
        raise ValueError("Invalid clock value")
    return hour * 60 + minute


@dataclass(frozen=True)
class _Calendar:
    weekdays: range
    windows: list[tuple[int, int]]

    def next_window(self, now: int) -> tuple[int, int]:
        day = now // _DAY
        for ordinal in range(day, day + 8):
            if date.fromordinal(ordinal).weekday() in self.weekdays:
                for start, end in self.windows:
                    opening = ordinal * _DAY
                    if now < opening + end:
                        return max(now, opening + start), opening + end
        raise ValueError("No available working interval")


def _calendar(spec: dict[str, str]) -> _Calendar:
    if spec.get("weekday"):
        anchor = date(int(spec["year"]), int(spec["m"]), int(spec["d"]))
        if _WEEKDAYS[anchor.weekday()] != spec["weekday"]:
            raise ValueError("Conflicting weekday")
    weekdays = range(_WEEKDAYS.index(spec["first"]), _WEEKDAYS.index(spec["last"]) + 1)
    windows = []
    for window in spec["windows"].split("和"):
        start, end = map(_minute, window.split("至"))
        if not weekdays or start >= end or (windows and start < windows[-1][1]):
            raise ValueError("Invalid working intervals")
        windows.append((start, end))
    return _Calendar(weekdays, windows)


def _stamp(absolute: int) -> str:
    ordinal, minute = divmod(absolute, _DAY)
    day = date.fromordinal(ordinal)
    return f"{day.month:02}-{day.day:02} {minute // 60:02}:{minute % 60:02}"


def _schedule(spec: dict[str, str], rows: list[str]) -> dict[str, str]:
    calendar = _calendar(spec)
    priority: dict[str, tuple[int, int]] = {}
    remaining: dict[str, int] = {}
    for row in rows:
        label, day, clock, rank, minutes = row.split()
        if not re.fullmatch("[A-Z]", label) or label in priority or not re.fullmatch(r"[0-9]{2}-[0-9]{2}", day):
            raise ValueError("Invalid order or arrival date")
        arrival = date.fromisoformat(f"{spec['year']}-{day}").toordinal() * _DAY + _minute(clock)
        order = (_quantity(rank) * (1 if spec["rank"] == "小" else -1), arrival)
        if order in priority.values() or not _quantity(minutes):
            raise ValueError("Unresolved priority tie or zero duration")
        priority[label] = order
        remaining[label] = int(minutes)
    if spec["one"] not in remaining or spec["two"] not in remaining or sum(remaining.values()) > 250_000:
        raise ValueError("Missing requested orders or excessive work")

    # Integer local minutes. Reconsider priority at arrivals, shift ends and completions.
    now = min(t for _, t in priority.values())
    done: dict[str, str] = {}
    for _ in range(4096):
        now, closing = calendar.next_window(now)
        available = [k for k in remaining if priority[k][1] <= now]
        if not available:
            now = min(priority[k][1] for k in remaining)
            continue
        chosen = min(available, key=priority.__getitem__)
        boundary = min((t for _, t in priority.values() if t > now), default=closing)
        work = min(remaining[chosen], closing - now, boundary - now)
        remaining[chosen] -= work
        now += work
        if not remaining[chosen]:
            del remaining[chosen]
            done[chosen] = _stamp(now)
            if not remaining:
                return done
    raise ValueError("Working calendar too sparse for bounded replay")


def solve_queue(prompt: str, draft: str) -> tuple[str, str]:
    """Recompute a single-server preemptive schedule and diagnose the first mismatch."""
    return _solve_queue(prompt, draft, legacy=False)


def _solve_queue(prompt: str, draft: str, *, legacy: bool) -> tuple[str, str]:
    spec, rows = _table(prompt, draft, "queue_v1", r"[A-Z]\s", _QUEUE)
    if legacy and spec.get("worker"):
        raise ValueError("Unsupported legacy queue instructions")
    done = _schedule(spec, rows)
    sequence = "".join(done)
    answer = "|".join([sequence, done[spec["one"]], done[spec["two"]], done[sequence[-1]]])
    text = draft.removesuffix("\n").removesuffix("\r")
    if text == answer:
        return answer, "verified"
    if not re.fullmatch(r"[A-Z]+(?:\|[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}){3}", text):
        return answer, "format"
    return answer, "completion_time" if text.partition("|")[0] == sequence else "dispatch_order"


def legacy_operation(name: str, prompt: str, draft: str) -> tuple[str, str]:
    """Replay an inventory or queue trace recorded before contextual headings."""
    if name == "stock":
        return _solve_stock(prompt, draft, legacy=True)
    if name == "queue":
        return _solve_queue(prompt, draft, legacy=True)
    raise ValueError("No legacy operating grammar for this solver")


# The table contract is intentionally separate from the preemptive queue.
# All rule groups must be present exactly once. Never infer a missing tie-break.
_PARALLEL = (
    rf"(?:单日排班|当日调度),(?P<stations>[1-8])个同速工位,工作时段:(?P<windows>{_CLOCK}-{_CLOCK}(?:,{_CLOCK}-{_CLOCK}){{0,11}})",
    r"(?:没有积压|期初无积压),每工位每分钟处理一分钟工作量,休息时暂停,复工原位继续",
    r"工单不拆分、不抢占",
    r"每分钟先登记完成,再接收新单",
    r"只在工作时段立即派单,空闲工位按编号升序,等待工单按优先级、到达时间、编号依次升序",
    r"时段左闭右开,结束时登记完成",
    r"休息时也接单",
    r"剩余工时按所有未完成工单剩余分钟求和",
    r"只输出一行,按工位编号依次写各自完成数,再写逾期编号列表、未完成编号列表、剩余工时,用半角竖线分隔各项",
    r"编号列表升序,半角逗号分隔,空列表写-",
    r"不加空格",
)
_DUE_ONLY = "完成晚于期限才算逾期,收工仍未完成且已到期也算逾期"
_CLOSING = r"完成晚于期限才算逾期,收工仍未完成(?:且已到期也|(?P<all_late>的一律))算逾期"
_LEVELS = r"优先级从高到低为(?P<levels>[一-鿿]{1,4}(?:、[一-鿿]{1,4}){1,7})"
# Short clauses in a list must not silently become new priority levels.
_RULE_WORD = re.compile(
    r"先|后|序|抢|占|拆|插队|加塞|加班|暂停|休息|并行|顺延|忽略|取消|覆盖|逆转|跳过|反向|截止|延迟|逾期|期限|工位|工单|"
    r"编号|完成|派单|接单|分钟|工时|到达|到期|工作|收工|按|允许|必须|禁止|一律|不|可|无效|例外|规则|合并|中断|算作|为准|从|到|则|越|均|超过|优于"
)
_JOB_COLUMNS = ("编号", "到达时间", "优先级", "工时分钟", "期限")
_UNSIGNED = r"(?:0|[1-9][0-9]{0,8})"


def _job_cells(line: str, separator: str) -> list[str]:
    if separator == ",":
        try:
            cells = next(csv.reader([line], skipinitialspace=True, strict=True))
        except csv.Error as exc:
            raise ValueError("Invalid schedule CSV") from exc
    elif separator == "|":
        cells = line.removeprefix("|").removesuffix("|").split("|")
    elif separator == "\t":
        cells = line.split("\t")
    else:
        cells = re.split(" +", line)
    cells = [value.strip(" ") for value in cells]
    if len(cells) != len(_JOB_COLUMNS) or any(not value or re.search(r"\s", value) for value in cells):
        raise ValueError("Expected five nonempty schedule cells")
    return cells


def _table_body(lines: list[str], separator: str) -> list[str]:
    if separator != "|":
        return lines[1:]
    if len(lines) < 2 or not all(re.fullmatch(":?-{3,}:?", v) for v in _job_cells(lines[1], separator)):
        raise ValueError("Invalid Markdown alignment row")
    return lines[2:]


def _job_table(lines: list[str]) -> list[str]:
    """Bind every row to the same declared columns before validating the individual jobs."""
    separator = next((sep for sep in ("|", ",", "\t") if sep in lines[0]), " ")
    header = _job_cells(lines[0], separator)
    if set(header) != set(_JOB_COLUMNS):
        raise ValueError("Expected each schedule column exactly once")
    order = [header.index(name) for name in _JOB_COLUMNS]
    body = _table_body(lines, separator)
    if not body:
        raise ValueError("Missing schedule rows")
    rows = []
    for line in body:
        cells = _job_cells(line, separator)
        rows.append(" ".join(cells[index] for index in order))
    return rows


@dataclass(frozen=True, slots=True)
class _DispatchTable:
    stations: int
    windows: list[str]
    rows: list[str]
    levels: tuple[str, ...] = ()
    unfinished_late: bool = False


def _parallel_json(prompt: str) -> _DispatchTable:
    data = json.loads(prompt, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict)
        or data.get("schema") != "parallel_v1"
        or data.keys() != {"schema", "stations", "windows", "rows"}
        or type(data["stations"]) is not int
    ):
        raise ValueError("Invalid parallel schedule specification")
    return _DispatchTable(data["stations"], _strings(data["windows"], 12), _strings(data["rows"], 4096))


def _dispatch_rules(raw: str, revision: int) -> dict[str, str]:
    if len(raw) > 2048 or re.search(r"\d\s+\d", raw):
        raise ValueError("Invalid schedule header")
    header = "".join(raw.split())
    # Never normalize the empty-list literal, schedule digits or priority labels.
    if unicodedata.normalize("NFKC", header) != header.translate(str.maketrans("\uff0c\uff1a\uff1b", ",:;")):
        raise ValueError("Unsupported schedule punctuation")
    grammar: tuple[str, ...] = (*_PARALLEL, _CLOSING if revision >= 4 else _DUE_ONLY)
    if revision == 2:
        grammar += ("编号到达时间优先级工时分钟期限",)
    if revision >= 4 and "优先级从高到低为" in header:
        grammar += (_LEVELS,)
    return _parse_clauses(header, grammar)


def _priority_order(text: str, raw: str) -> tuple[str, ...]:
    if not text:
        return ()
    levels = tuple(text.split("、"))
    if len(set(levels)) != len(levels) or _RULE_WORD.search(text):
        raise ValueError("Duplicate or ambiguous priority labels")
    if text not in re.sub(r"\s*、\s*", "、", raw):
        raise ValueError("Split priority label")
    return levels


def _parallel_input(prompt: str, revision: int) -> _DispatchTable:
    if prompt.lstrip().startswith("{"):
        return _parallel_json(prompt)
    # Preserve empty TSV cells. Revision 2 stripped all whitespace and found the first numeric row.
    legacy = revision == 2
    trim = None if legacy else " "
    lines = [line.strip(trim) for line in prompt.splitlines() if line.strip(trim)]
    for i, line in enumerate(lines[:21]):
        start = re.match(r"[0-9]+\s", line) if legacy else all(label in line for label in _JOB_COLUMNS)
        if not start:
            continue
        raw = " ".join(lines[:i])
        spec = _dispatch_rules(raw, revision)
        rows = lines[i:] if legacy else _job_table(lines[i:])
        levels = _priority_order(spec.get("levels", ""), raw)
        return _DispatchTable(
            int(spec["stations"]), spec["windows"].split(","), rows, levels, bool(spec.get("all_late"))
        )
    raise ValueError("Missing parallel schedule table")


def _job(row: str, levels: tuple[str, ...]) -> Job:
    number, arrival, priority, duration, due = row.split()
    if levels:
        # The first declared label has rank zero. tuple.index rejects every undeclared value.
        priority = str(levels.index(priority))
    if not all(re.fullmatch(_UNSIGNED, item) for item in (number, priority, duration)):
        raise ValueError("Expected unsigned integers without padding")
    return Job(int(number), _minute(arrival), int(priority), int(duration), _minute(due))


def _job_numbers(numbers: tuple[int, ...]) -> str:
    return ",".join(map(str, numbers)) or "-"


def _dispatch_report(result: Result, draft: str) -> tuple[str, str]:
    output = (
        *map(str, result.completed),
        _job_numbers(result.late),
        _job_numbers(result.unfinished),
        str(result.remaining),
    )
    answer = "|".join(output)
    parts = draft.split("|")
    if len(parts) != len(output) or any(char.isspace() for char in draft):
        return answer, "format"
    if parts[:-3] != list(output[:-3]):
        return answer, "station_totals"
    for index, reason in ((-3, "late_jobs"), (-2, "unfinished_jobs"), (-1, "remaining_work")):
        if parts[index] != output[index]:
            return answer, reason
    return answer, "verified"


def solve_parallel(
    prompt: str, draft: str, *, legacy: bool = False, revision: int = VERIFIER_REVISION
) -> tuple[str, str]:
    """Report closed, overdue and unfinished work across a shared daily calendar."""
    if len(prompt) > 32_768 or len(draft) > 16_384:
        raise ValueError("Schedule input too large")
    if type(revision) is not int or not 2 <= revision <= VERIFIER_REVISION:
        raise ValueError("Unsupported schedule revision")
    table = _parallel_input(prompt, 2 if legacy else revision)
    shifts: list[tuple[int, int]] = []
    for window in table.windows:
        start, end = window.split("-")
        shifts.append((_minute(start), _minute(end)))
    jobs = tuple(_job(row, table.levels) for row in table.rows)
    result = schedule(table.stations, tuple(shifts), jobs, unfinished_late=table.unfinished_late)
    return _dispatch_report(result, draft)
