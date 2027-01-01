# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bounded, deterministic replay for one-vehicle, same-day route specifications."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import permutations

ROUTE_SCHEMA: str = """只提取题面给出的单车直达路线约束, 不求解, 不放入答案。仅返回 JSON 对象, 不支持或不确定则返回 {}。
示例结构:
{"depot":"库","start":"08:00","deadline":null,"window":"start","stops":[["A","08:00","09:00",10],["B","08:30","10:00",7]],"matrix":[[0,5,4],[5,0,3],[4,3,0]],"precedence":[],"peak":null,"drive":1,"wait":0,"tolls":[],"objective":"cost","fields":[["路线","route"],["回仓","return"],["费用","cost"]],"sep":"|","route_sep":"","time_sep":","}
节点代号一律字符串, depot 是矩阵首行起点代号, 不加“号站”等后缀。start 准时出发, deadline 最晚返场或 null。
stops 依矩阵顺序逐行照抄 [站名,开窗,关窗,服务分钟], 不含起点; matrix 为含起点全部车程矩阵。
window 为 start (开工不晚于关窗) 或 finish (必须在窗内完成)。所有时刻 HH:MM, 早到等开窗, 不主动等待。
precedence 是 [前站,后站] 列表。peak 是 [发车时段起点,不含的终点,额外分钟] 或 null。
drive 和 wait 分别为行车和等待每分钟整数元, 免费填0。tolls 是双向收费边 [站名,站名,金额] 列表, 每对只列一次。
objective 为主目标 cost (最低总费用) 或 return (最早返场), 另一项作次目标。
fields 按题面输出顺序列 [原样标签,字段名], 字段名只用 route 路线不含起点、starts 开工时刻串、return 返场时刻、wait 等待总分钟、toll 通行费合计、cost 总费用、drive 行车总分钟。
sep 是各标签=值之间的分隔符, route_sep 是站名之间的分隔符 (直接拼接用空串), time_sep 是各时刻之间的分隔符。"""

_KEYS = frozenset(
    [
        "depot",
        "start",
        "deadline",
        "window",
        "stops",
        "matrix",
        "precedence",
        "peak",
        "drive",
        "wait",
        "tolls",
        "objective",
        "fields",
        "sep",
        "route_sep",
        "time_sep",
    ]
)
_FIELDS = frozenset(["route", "starts", "return", "wait", "toll", "cost", "drive"])
_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
_CHARGE = re.compile(
    r"(?:(?:(?P<drive>行车|行驶|车程)|(?P<wait>等待|等候))(?:时间)?\s*每分钟|另加|另付|加收|附加费|收费)"
    r"\s*(?P<amount>[0-9]{1,7})\s*元"
)
# The executable tariff only supports whole yuan. An unmatched currency or
# unparsed rate must not be treated as evidence for a zero rate.
_UNACCOUNTED_CHARGE = re.compile(
    r"[$\u00a5\uffe5]|人民币|CNY|RMB|USD|HKD"
    r"|[\d零\u3007一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]\s*(?:[元圆块角毛]|[美港澳欧加]元|分(?!钟))"
    r"|(?:每分钟|另加|另付|加收|收费|费|费用)\s*(?:为|[:\uff1a])?\s*\d",
    re.IGNORECASE,
)


def _word(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 16 or not value.isalnum():
        raise ValueError("invalid label")
    return value


def _number(value: object, maximum: int = 1_000_000) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid integer")
    return value


def _minutes(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(_TIME, value):
        raise ValueError("invalid time")
    return int(value[:2]) * 60 + int(value[3:])


def _hm(value: int) -> str:
    return f"{value // 60:02}:{value % 60:02}"


def _rows(value: object, width: int, maximum: int) -> list[list[object]]:
    if (
        not isinstance(value, list)
        or len(value) > maximum
        or any(not isinstance(row, list) or len(row) != width for row in value)
    ):
        raise ValueError("invalid table")
    return value


def _separator(value: object, allowed: str) -> str:
    if not isinstance(value, str) or len(value) != 1 or value not in allowed:
        raise ValueError("invalid separator")
    return value


@dataclass(frozen=True, slots=True)
class _Problem:
    names: list[str]
    start: int
    deadline: int | None
    finish_window: bool
    windows: list[tuple[int, int, int]]
    matrix: list[list[int]]
    precedence: list[tuple[int, int]]
    peak: tuple[int, int, int] | None
    drive: int
    wait: int
    tolls: dict[tuple[int, int], int]
    by_cost: bool
    fields: list[tuple[str, str]]
    sep: str
    route_sep: str
    time_sep: str


def _parse(spec: dict[str, object]) -> _Problem:
    if not isinstance(spec, dict) or not spec.keys() <= _KEYS:
        raise ValueError("invalid route specification")
    names = [_word(spec.get("depot"))]
    windows = [(0, 0, 0)]
    for name, opening, closing, duration in _rows(spec.get("stops"), 4, 8):
        names.append(_word(name))
        lo, hi = _minutes(opening), _minutes(closing)
        if hi < lo:
            raise ValueError("overnight windows not supported")
        windows.append((lo, hi, _number(duration, 1439)))
    n = len(names)
    if n < 2 or len(set(names)) != n:
        raise ValueError("expected one to eight distinct stops")
    matrix = [[_number(x, 1439) for x in row] for row in _rows(spec.get("matrix"), n, n)]
    if len(matrix) != n or any(row[i] for i, row in enumerate(matrix)):
        raise ValueError("invalid travel matrix")
    before = [(names.index(_word(a)), names.index(_word(b))) for a, b in _rows(spec.get("precedence", []), 2, 28)]
    if any(not a or not b or a == b for a, b in before) or len(set(before)) != len(before):
        raise ValueError("invalid precedence")
    tolls = {}
    for origin, target, charge in _rows(spec.get("tolls", []), 3, 36):
        x, y = names.index(_word(origin)), names.index(_word(target))
        if x == y or (x, y) in tolls:
            raise ValueError("invalid toll edge")
        tolls[x, y] = tolls[y, x] = _number(charge)
    peak = None
    if spec.get("peak") is not None:
        a, b, extra = _rows([spec.get("peak")], 3, 1)[0]
        peak = _minutes(a), _minutes(b), _number(extra, 1439)
        if peak[0] >= peak[1]:
            raise ValueError("invalid peak interval")
    if spec.get("window") not in ("start", "finish") or spec.get("objective") not in ("cost", "return"):
        raise ValueError("unsupported route policy")
    fields = [(_word(label), _word(key)) for label, key in _rows(spec.get("fields"), 2, len(_FIELDS))]
    keys = {key for _, key in fields}
    if (
        "route" not in keys
        or not keys <= _FIELDS
        or len(fields) != len(keys)
        or len({x for x, _ in fields}) != len(fields)
    ):
        raise ValueError("invalid output fields")
    sep = _separator(spec.get("sep", "|"), "|;,/\uff1b\uff0c")
    route_sep = "" if spec.get("route_sep", "") == "" else _separator(spec.get("route_sep"), ",->/\uff0c、")
    time_sep = _separator(spec.get("time_sep", ","), ",;/\uff0c、")
    if sep == route_sep or (sep == time_sep and "starts" in keys):
        raise ValueError("ambiguous output separators")
    if not route_sep and len({len(x) for x in names[1:]}) != 1:
        raise ValueError("variable-width stops require a separator")
    return _Problem(
        names,
        _minutes(spec.get("start")),
        _minutes(spec.get("deadline")) if spec.get("deadline") is not None else None,
        spec.get("window") == "finish",
        windows,
        matrix,
        before,
        peak,
        _number(spec.get("drive")),
        _number(spec.get("wait", 0)),
        tolls,
        spec.get("objective") == "cost",
        fields,
        sep,
        route_sep,
        time_sep,
    )


@dataclass(frozen=True, slots=True)
class _Trip:
    route: tuple[int, ...]
    starts: list[int]
    returned: int
    drive: int
    wait: int
    toll: int
    cost: int

    def rank(self, p: _Problem) -> tuple[int, int]:
        return (self.cost, self.returned) if p.by_cost else (self.returned, self.cost)

    def values(self, p: _Problem) -> dict[str, str]:
        return {
            "route": p.route_sep.join(p.names[i] for i in self.route),
            "starts": p.time_sep.join(map(_hm, self.starts)),
            "return": _hm(self.returned),
            "drive": str(self.drive),
            "wait": str(self.wait),
            "toll": str(self.toll),
            "cost": str(self.cost),
        }

    def render(self, p: _Problem) -> str:
        values = self.values(p)
        return p.sep.join(f"{label}={values[key]}" for label, key in p.fields)


def _replay(p: _Problem, route: tuple[int, ...]) -> _Trip | str:
    if any(route.index(a) > route.index(b) for a, b in p.precedence):
        return "precedence"
    t = p.start
    drive = wait = toll = x = 0
    starts = []
    for y in (*route, 0):
        leg = p.matrix[x][y]
        if p.peak and p.peak[0] <= t < p.peak[1]:
            leg += p.peak[2]
        drive += leg
        toll += p.tolls.get((x, y), 0)
        t += leg
        if not y:
            break
        lo, hi, duration = p.windows[y]
        wait += max(0, lo - t)
        t = max(t, lo)
        starts.append(t)
        if t + (duration if p.finish_window else 0) > hi:
            return "time_window"
        t += duration
        x = y
    if t >= 1440 or (p.deadline is not None and t > p.deadline):
        return "deadline"
    return _Trip(route, starts, t, drive, wait, toll, drive * p.drive + wait * p.wait + toll)


def _classify(p: _Problem, draft: str, best: _Trip) -> tuple[str, str]:
    answer = best.render(p)
    line = draft.removesuffix("\r\n") if draft.endswith("\r\n") else draft.removesuffix("\n")
    if not line or not line.isprintable() or any(x.isspace() for x in line):
        return answer, "format"
    parts = line.split(p.sep)
    if len(parts) != len(p.fields):
        return answer, "format"
    observed = {}
    for (label, key), part in zip(p.fields, parts, strict=True):
        if not part.startswith(label + "="):
            return answer, "format"
        observed[key] = part[len(label) + 1 :]
        if key in {"cost", "toll", "drive", "wait"} and not re.fullmatch(r"0|[1-9][0-9]*", observed[key]):
            return answer, "format"
        if key in {"return", "starts"} and not all(re.fullmatch(_TIME, x) for x in observed[key].split(p.time_sep)):
            return answer, "format"
    text = observed["route"]
    width = len(p.names[1])
    names = text.split(p.route_sep) if p.route_sep else [text[i : i + width] for i in range(0, len(text), width)]
    if len(names) != len(p.names) - 1 or set(names) != set(p.names[1:]):
        return answer, "inconsistent"
    trip = _replay(p, tuple(p.names.index(name) for name in names))
    if isinstance(trip, str):
        return answer, trip
    if trip.rank(p) != best.rank(p):
        return answer, "suboptimal"
    expected = trip.values(p)
    errors = {key for key, value in observed.items() if expected[key] != value}
    if not errors:
        return trip.render(p), "verified"
    if errors <= {"toll", "cost"}:
        return trip.render(p), "cost"
    return trip.render(p), "inconsistent"


def solve_route(spec: dict[str, object], draft: str) -> tuple[str, str]:
    """Enumerate feasible tours, then replay a draft against the same constraints."""
    if not isinstance(draft, str) or len(draft) > 8192:
        raise ValueError("invalid route draft")
    p = _parse(spec)
    best = None
    for route in permutations(range(1, len(p.names))):
        trip = _replay(p, route)
        if isinstance(trip, _Trip) and (best is None or trip.rank(p) < best.rank(p)):
            best = trip
    if best is None:
        raise ValueError("no feasible route")
    return _classify(p, draft, best)


def _source_tables(prompt: str, p: _Problem) -> str:
    """Check both tables exactly, preserving order. Return the surrounding prose."""
    matrix = []
    stops = []
    prose = []
    for raw in prompt.splitlines():
        line = raw.strip()
        if re.fullmatch(r"[0-9]+(?:\s+[0-9]+)+", line):
            matrix.append([int(x) for x in line.split()])
        elif match := re.fullmatch(rf"(\w+)\s+({_TIME})\s*[-~至]\s*({_TIME})\s+([0-9]+)", line):
            name, lo, hi, duration = match.groups()
            stops.append((name, _minutes(lo), _minutes(hi), int(duration)))
        else:
            prose.append(line)
    if matrix != p.matrix or stops != [(name, *p.windows[i]) for i, name in enumerate(p.names) if i]:
        raise ValueError("source tables differ")
    return "\n".join(prose)


def _source_timing(text: str, p: _Problem) -> bool:
    clocks = re.findall(_TIME, text)
    expected = {_hm(p.start)}
    if p.deadline is not None:
        expected.add(_hm(p.deadline))
    if p.peak:
        start, end, extra = p.peak
        expected.update((_hm(start), _hm(end)))
        if not re.search(rf"{_hm(start)}\s*[-~至到]\s*{_hm(end)}", text):
            return False
        if not re.search(rf"(?:增加|多用|加时|多耗时)\s*{extra}分钟", text):
            return False
        if not re.search(rf"(?:不含|不包括)\s*{_hm(end)}", text):
            return False
    if not clocks or clocks[0] != _hm(p.start) or set(clocks) != expected:
        return False
    cutoff = re.search(rf"(?:最迟|最晚|不得晚于|须在|截止)\s*({_TIME})", text)
    if (cutoff[1] if cutoff else None) != (_hm(p.deadline) if p.deadline is not None else None):
        return False
    complete = re.search(r"完整进行|完整完成|必须在.{0,12}内完成|完工时间窗|完成时限", text)
    opening = re.search(r"开工时间窗|限制开始|允许开始|开工窗口|开始服务的时间窗|开始时间窗|开工时限", text)
    if not (complete if p.finish_window else opening) or bool(complete) == bool(opening):
        return False
    objective = re.search(r"最低|最小|最早(?:回|返|到达)", text)
    return bool(objective and (not objective[0].startswith("最早")) == p.by_cost)


def _source_charges(text: str, p: _Problem) -> bool:
    rates: dict[str, list[int]] = {"drive": [], "wait": [], "toll": []}

    def capture(match: re.Match[str]) -> str:
        kind = "drive" if match["drive"] else "wait" if match["wait"] else "toll"
        rates[kind].append(int(match["amount"]))
        return " "

    remainder = _CHARGE.sub(capture, text)
    if _UNACCOUNTED_CHARGE.search(remainder):
        return False
    for kind, rate in (("drive", p.drive), ("wait", p.wait)):
        if (not rates[kind] and rate) or any(value != rate for value in rates[kind]):
            return False
    # A single flat fee may cover multiple listed undirected edges. More
    # complicated tariffs need an independent verifier and are declined here.
    fees = rates["toll"]
    if not p.tolls:
        return not fees
    if len(fees) != 1 or set(p.tolls.values()) != {fees[0]}:
        return False
    if not re.search(r"双向|两个方向|任一方向|任意方向|往返均", text):
        return False
    # Source labels have already passed the alphanumeric, length and count limits.
    labels = "|".join(re.escape(x) for x in sorted(p.names, key=len, reverse=True))
    edges = re.findall(rf"({labels})\s*[-与]\s*({labels})", re.sub(_TIME, "", text))
    actual = {frozenset(pair) for pair in edges}
    wanted = {frozenset((p.names[a], p.names[b])) for a, b in p.tolls}
    return actual == wanted


def _source_fields(text: str, p: _Problem) -> bool:
    # Cross-check the meaning as well as the order of the requested fields.
    meanings = {
        "route": r"顺序|路线|路径|站点|站号|站名|门店|配送|展厅|访问|行程",
        "starts": r"开工|开始|起始|服务时刻",
        "return": r"回|返",
        "wait": r"等候|等待",
        "cost": r"总费|总价|总成本|车费|^费用$|^成本$",
        "toll": r"通行|过路|附加",
        "drive": r"行驶|行车|车程",
    }
    if text.count("=") != len(p.fields):
        return False
    if not all(re.search(meanings[key], label) for label, key in p.fields):
        return False
    if p.route_sep:
        token = {",": "半角逗号", "-": "连字符", "/": "斜杠", "、": "顿号", "\uff0c": "全角逗号"}.get(p.route_sep)
        marks = re.escape(p.route_sep) + (f"|{token}" if token else "")
        if "直接拼接" in text or not re.search(
            rf"(?:路线|顺序|站名|站号|站点|门店|代号)\s*(?:之间|间|串)?\s*(?:用|以)\s*“?({marks})”?\s*(?:分隔|隔开|连接|拼接)",
            text,
        ):
            return False
    if "半角逗号" in text and any(key == "starts" for _, key in p.fields) and p.time_sep != ",":
        return False
    template = re.escape(p.sep).join(re.escape(label) + r"=\w+" for label, _ in p.fields)
    return bool(re.search(template, text))


def _source_layout(text: str, p: _Problem) -> bool:
    heading = re.search(r"(?:行列|行和列)[^\n。]{1,100}", text)
    if not heading:
        return False
    order = re.sub(r"[、,\s\uFF0C]", "", heading[0])
    sequence = "".join(p.names)
    numeric = p.names == [str(i) for i in range(len(p.names))]
    if sequence not in order and not (numeric and f"0至{len(p.names) - 1}" in order):
        return False
    if not _source_fields(text, p):
        return False
    # A forbidden edge is not representable. Never silently relax it to a
    # precedence constraint. Generic bans on voluntary waiting are different.
    compact = re.sub(r"\s+", "", text)
    if re.search(
        r"(?:禁止|不得|不允许|不可|严禁|不能|只准|仅允许|不可以)[^。;\uFF1B,\uFF0C]{0,36}"
        r"(?:前往|到达|驶往|直达|直连|经过|相邻|紧邻|访问|通行|直行|直去|从[^。;\uFF1B,\uFF0C]{1,24}到)|封路|封闭|禁行",
        compact,
    ):
        return False
    labels = "|".join(re.escape(x) for x in sorted(p.names[1:], key=len, reverse=True))
    stop = rf"({labels})(?:号站|站)?"
    relation = rf"{stop}(?:须|必须|要|应|必须要)?(?:先于|在){stop}(之前|之后)?"
    links = []
    for match in re.finditer(relation, compact):
        a, b, direction = match.groups()
        if not direction and "先于" not in match[0]:
            continue
        links.append((b, a) if direction == "之后" else (a, b))
    # Unrecognized order wording means the extractor could have omitted a rule.
    ordering = re.findall(rf"先于|之前|之后|后于|优先于|(?:早于|晚于)(?:{labels})|先访问|先到访|首站|末站", compact)
    required = {(p.names[a], p.names[b]) for a, b in p.precedence}
    return len(links) == len(ordering) and set(links) == required


def validate_route_source(prompt: str, spec: dict[str, object]) -> bool:
    """Fail closed outside supported Chinese table layouts; do not consult a judge."""
    if not isinstance(prompt, str) or len(prompt) > 16_384:
        return False
    try:
        p = _parse(spec)
        text = _source_tables(prompt, p)
        return _source_timing(text, p) and _source_charges(text, p) and _source_layout(text, p)
    except ValueError:
        return False
