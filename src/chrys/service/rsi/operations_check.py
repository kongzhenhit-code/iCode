# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Replay bounded inventory and queue tables from JSON records or Chinese rule clauses.

Each grammar consumes the complete instruction block. Unknown clauses must not
silently become defaults. A draft affects the diagnosis only, never the replay.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date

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
    return _protocol_fields(obj, schema)


def _protocol_fields(obj: object, schema: str) -> tuple[dict[str, str], list[str]]:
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
    return {**_queue_calendar_fields(obj), "rank": "小", "one": a, "two": b}, rows


def _queue_calendar_fields(obj: dict[str, object]) -> dict[str, str]:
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
    }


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


_STOCK = (
    r"(?:仓库|库存)日结|批次库存",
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
    r"(?:只输出“|输出:)累计报废件数\|(?P<one>.)累计实发件数\|(?P<two>.)累计实发件数\|正库存批次清单”?",
    r"(?:清单按批号字母|批号)(?P<sort>升|降)序(?:写成批号:件数并用逗号连接|,逗号分隔批号:件数)",
    r"所有数字用十进制整数,不补零,所有分隔符用半角,无空格或解释|半角整数,不补零,无空格或解释",
)
_BATCH = re.compile(rf"([A-Z]{{1,8}}):({_NUMBER}):({_NUMBER})")


def _quantity(s: str) -> int:
    if not re.fullmatch(_NUMBER, s):
        raise ValueError("Invalid unsigned quantity")
    return int(s)


def _receipt(entry: str, day: int, seen: set[str]) -> tuple[str, int, int]:
    match = _BATCH.fullmatch(entry)
    if not match:
        raise ValueError("Invalid receipt")
    name, due, amount = match.groups()
    if name in seen or int(due) < day or not int(amount) or len(seen) >= 512:
        raise ValueError("Duplicate, invalid or excessive batches")
    seen.add(name)
    return name, int(due), int(amount)


def _stock_rows(rows: list[str], days: int) -> dict[int, tuple[list[tuple[str, int, int]], int, int]]:
    result = {}
    seen: set[str] = set()
    for row in rows:
        day, *incoming, left, right = row.split()
        d = _quantity(day)
        if not incoming or d in result or not 1 <= d <= days:
            raise ValueError("Invalid inventory day")
        receipts = [] if incoming == ["-"] else [_receipt(entry, d, seen) for entry in incoming]
        result[d] = (receipts, _quantity(left), _quantity(right))
    if len(result) != days:
        raise ValueError("Missing daily record")
    return result


def solve_stock(prompt: str, draft: str) -> tuple[str, str]:
    """Replay daily receipts, expiration and ordered, all-or-nothing shipments."""
    spec, rows = _table(prompt, draft, "stock_v1", r"[0-9]+\s", _STOCK)
    priority = (spec["first"], spec["second"])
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
        for name, due, amount in items:
            stock[name], expiry[name] = amount, due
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
    r"单客服处理(?:下列|以下)工单(?:,行的顺序与到达顺序无关)?,每行是“代号到达日期到达时刻优先级所需工时分钟”|单客服:代号日期时间优先级分钟数",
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


def _orders(spec: dict[str, str], rows: list[str]) -> tuple[_Calendar, dict[str, tuple[int, int]], dict[str, int]]:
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

    return calendar, priority, remaining


def _parallel_cutoff(data: dict[str, object]) -> int:
    if data.keys() != {"schema", "stations", "windows", "rows"}:
        raise ValueError("Unexpected parallel schedule fields")
    stations = data["stations"]
    if type(stations) is not int or not 1 <= stations <= 8:
        raise ValueError("Invalid station count")
    closing = 0
    for window in _strings(data["windows"], 12):
        start, end = map(_minute, window.split("-"))
        if not closing <= start < end:
            raise ValueError("Invalid parallel working intervals")
        closing = end
    return closing


def _parallel_rows(data: dict[str, object]) -> list[list[str]]:
    """In parallel_v1, equal priority and arrival times are resolved by numeric job ID."""
    closing = _parallel_cutoff(data)
    jobs: dict[str, list[str]] = {}
    for row in _strings(data["rows"], 4096):
        cells = row.split()
        number, arrival, priority, duration, due = cells
        if any(str(_quantity(value)) != value for value in (number, priority, duration)):
            raise ValueError("Expected unpadded job numbers, priorities and durations")
        if number in jobs or duration == "0":
            raise ValueError("Repeated job number or zero duration")
        start = _minute(arrival)
        if start > closing or start > _minute(due):
            raise ValueError("Invalid job arrival or deadline")
        jobs[number] = cells
    return sorted(jobs.values())


def validate_operation_table(data: dict[str, object]) -> list[list[str]]:
    """Return comparable records only after validating the protocol's ordering keys."""
    schema = data.get("schema")
    if schema == "parallel_v1":
        return _parallel_rows(data)
    if not isinstance(schema, str) or schema not in ("stock_v1", "queue_v1"):
        raise ValueError("Unknown operating table")
    spec, rows = _protocol_fields(data, schema)
    if schema == "stock_v1":
        _stock_rows(rows, len(rows))
        return sorted(row.split() for row in rows)
    # Unlike parallel_v1, the preemptive queue accepts padded priorities and durations.
    _, priority, minutes = _orders(spec, rows)
    return [[key, str(rank), str(arrival), str(minutes[key])] for key, (rank, arrival) in sorted(priority.items())]


def _schedule(spec: dict[str, str], rows: list[str]) -> dict[str, str]:
    calendar, priority, remaining = _orders(spec, rows)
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
    spec, rows = _table(prompt, draft, "queue_v1", r"[A-Z]\s", _QUEUE)
    done = _schedule(spec, rows)
    sequence = "".join(done)
    answer = "|".join([sequence, done[spec["one"]], done[spec["two"]], done[sequence[-1]]])
    text = draft.removesuffix("\n").removesuffix("\r")
    if text == answer:
        return answer, "verified"
    if not re.fullmatch(r"[A-Z]+(?:\|[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}){3}", text):
        return answer, "format"
    return answer, "completion_time" if text.partition("|")[0] == sequence else "dispatch_order"
