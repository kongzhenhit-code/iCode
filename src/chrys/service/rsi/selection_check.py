# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bounded, exact portfolio selection from typed JSON or fully consumed Chinese clauses.

selection_v1 requires capacity (integer vector) and items (rows of one ASCII
capital, resource amounts, score). Optional count is [min,max], excludes is
a list of pairs, and requires is a list of [item, dependency, ...] rows.
groups holds [letters,min,max] and bonuses holds [letters,signed points].
Maximize score, minimize totals by tie_break (zero-based resource indices,
default all in column order), then minimize the sorted code string. Render
letters|total...|score. No candidate response is used to build the search space.
"""

from __future__ import annotations

import csv
import json
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from itertools import accumulate

_MAX_ITEMS = 18
_MAX_RESOURCES = 4
_MAX_RULES = 32
_CODE = r"[A-Z]"
_SET = rf"{_CODE}(?:[、和与及]{_CODE})+"
_AMOUNT = r"[0-9]{1,8}|[一二三四五六七八九十]"
_RESOURCE = r"重量|重|体积|人日|工时|成本|预算|时间|空间|资金|面积|人力"
_SCORE = r"收益|分|得分|价值|利润"
_COLUMNS = re.compile(rf"(?:{_RESOURCE})")
_SCHEMA_KEYS = {"schema", "capacity", "items", "count", "excludes", "requires", "groups", "bonuses", "tie_break"}


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate property")
    return result


def _array(value: object, lo: int = 0, hi: int = _MAX_RULES) -> list[object]:
    if not isinstance(value, list) or not lo <= len(value) <= hi:
        raise ValueError("invalid array size")
    return value


def _integer(value: object, lo: int = 0, hi: int = 99_999_999) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError("invalid integer")
    return value


def _code(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(_CODE, value):
        raise ValueError("invalid identifier")
    return value


def _bounds(value: object, limit: int) -> tuple[int, int]:
    low, high = _array(value, 2, 2)
    lo = _integer(low, 0, limit)
    return lo, _integer(high, lo, limit)


@dataclass(frozen=True, slots=True)
class _Problem:
    capacity: tuple[int, ...]
    items: dict[str, tuple[int, ...]]
    count: tuple[int, int]
    excludes: list[int]
    requires: list[tuple[int, int]]
    groups: list[tuple[int, int, int]]
    bonuses: list[tuple[int, int]]
    tie_break: tuple[int, ...]


def _bit(code: str) -> int:
    return 1 << (ord(code) - ord("A"))


def _validate(data: object) -> _Problem:
    if not isinstance(data, dict) or data.get("schema") != "selection_v1" or not data.keys() <= _SCHEMA_KEYS:
        raise ValueError("unsupported selection protocol")
    capacity = tuple(_integer(n) for n in _array(data.get("capacity"), 1, _MAX_RESOURCES))
    width = len(capacity) + 2
    items = {}
    for row in _array(data.get("items"), 1, _MAX_ITEMS):
        name, *usage, score = _array(row, width, width)
        code = _code(name)
        if code in items:
            raise ValueError("duplicate item")
        items[code] = (*(_integer(x) for x in usage), _integer(score, -99_999_999))
    count = _bounds(data.get("count", [0, len(items)]), len(items))

    def mask(letters: object, minimum: int = 1) -> int:
        if not isinstance(letters, str) or not minimum <= len(letters) <= len(items):
            raise ValueError("invalid group")
        if len(set(letters)) != len(letters) or not set(letters) <= items.keys():
            raise ValueError("nonexistent or repeated item")
        return sum(map(_bit, letters))

    excludes = [mask("".join(map(_code, _array(row, 2, 2))), 2) for row in _array(data.get("excludes", []))]
    requires = []
    for condition in _array(data.get("requires", [])):
        letters = "".join(map(_code, _array(condition, 2, _MAX_ITEMS)))
        selected = _bit(letters[0])
        requires.append((selected, mask(letters) ^ selected))
    groups = []
    for group in _array(data.get("groups", [])):
        codes, low, high = _array(group, 3, 3)
        members = mask(codes)
        groups.append((members, *_bounds([low, high], members.bit_count())))
    bonuses = []
    for bonus in _array(data.get("bonuses", [])):
        codes, adjustment = _array(bonus, 2, 2)
        bonuses.append((mask(codes, 2), _integer(adjustment, -99_999_999)))
    tie_break = tuple(
        _integer(i, 0, len(capacity) - 1)
        for i in _array(data.get("tie_break", list(range(len(capacity)))), 0, len(capacity))
    )
    for keys in (excludes, requires, [x[0] for x in groups], [x[0] for x in bonuses], tie_break):
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate rule or priority")
    return _Problem(capacity, items, count, excludes, requires, groups, bonuses, tie_break)


def _resource(label: str) -> str:
    return "重量" if label == "重" else label


def _amount(word: str) -> int:
    return int(word) if word.isascii() else "零一二三四五六七八九十".index(word)


def _quantifier(mode: str, number: str, upper: int) -> list[int]:
    n = _amount(number)
    return [0 if mode == "至多" else n, upper if mode == "至少" else n]


def _cells(line: str, separator: str) -> list[str]:
    if separator == ",":
        try:
            fields = next(csv.reader([line], strict=True, skipinitialspace=True))
        except csv.Error as exc:
            raise ValueError("invalid selection CSV") from exc
    else:
        fields = line.removeprefix("|").removesuffix("|").split("|")
    values = [field.strip(" ") for field in fields]
    if any(not value or re.search(r"\s", value) for value in values):
        raise ValueError("expected nonempty single-token selection cells")
    return values


def _check_markdown(lines: list[str], width: int) -> None:
    framed = lines[0].startswith("|")
    if any((line.startswith("|"), line.endswith("|")) != (framed, framed) for line in lines):
        raise ValueError("inconsistent selection Markdown borders")
    alignment = _cells(lines[1], "|") if len(lines) > 1 else []
    if len(alignment) != width or not all(re.fullmatch(":?-{3,}:?", cell) for cell in alignment):
        raise ValueError("invalid selection Markdown alignment")


def _explicit_rows(lines: list[str], separator: str) -> tuple[list[str], list[str]]:
    names = _cells(lines[0], separator)
    if not 3 <= len(names) <= _MAX_RESOURCES + 2:
        raise ValueError("invalid selection header width")
    start = 1
    if separator == "|":
        _check_markdown(lines, len(names))
        start += 1
    rows = []
    for line in lines[start:]:
        cells = _cells(line, separator)
        if len(cells) != len(names):
            raise ValueError("inconsistent selection width")
        rows.append(" ".join(cells))
    return names, rows


def _table_lines(prompt: str, *, legacy: bool) -> tuple[str, list[str], list[str]]:
    # Only normalize the prose. Explicit cells keep their original delimiters and contents.
    if not legacy:
        raw = [line.strip(" ") for line in prompt.splitlines() if line.strip()]
        for i, line in enumerate(raw[:33]):
            if match := re.match(r'\|? *"?(?:项目)?代号"? *([,|])', line):
                names, rows = _explicit_rows(raw[i:], match[1])
                rules = unicodedata.normalize("NFKC", " ".join(raw[:i]))
                if re.search(r"\d\s+\d", rules):
                    raise ValueError("split number in selection rules")
                return rules, names, rows
    return _plain_lines(prompt)


def _plain_lines(prompt: str) -> tuple[str, list[str], list[str]]:
    lines = [line.strip() for line in unicodedata.normalize("NFKC", prompt).splitlines() if line.strip()]
    split = next((i for i, line in enumerate(lines) if re.match(r"[A-Z]\s+[0-9]", line)), 0)
    if not 1 <= split <= 32:
        raise ValueError("expected selection rules and table")
    return "".join(lines[:split]), [], lines[split:]


def _item_rows(rows: list[str]) -> list[list[str | int]]:
    if not 1 <= len(rows) <= _MAX_ITEMS:
        raise ValueError("expected bounded selection table")
    items = []
    for line in rows:
        if not re.fullmatch(r"[A-Z](?:\s+[0-9]{1,8}){1,4}\s+-?[0-9]{1,8}", line):
            raise ValueError("invalid table row")
        name, *values = line.split()
        items.append([name, *map(int, values)])
    return items


def _declared_resources(declaration: re.Match[str], names: list[str]) -> list[str]:
    """Match headings literally before canonicalizing resource aliases for constraints."""
    resources = _COLUMNS.findall(declaration[2])
    score = (declaration[3] or "") + declaration[4]
    if names and names != [declaration[1], *resources, score]:
        raise ValueError("selection header disagrees with declared columns")
    return [_resource(x) for x in resources]


def _validate_layout(
    columns: list[str], output: list[str], capacities: dict[str, int], scores: set[str], *, explicit: bool
) -> None:
    if not columns or columns != output or len(set(columns)) != len(columns) or set(columns) != capacities.keys():
        raise ValueError("inconsistent resource columns")
    if explicit and len(scores) != 1:
        raise ValueError("conflicting selection score names")


def _prose(prompt: str, *, legacy: bool = False) -> dict[str, object]:
    instructions, names, rows = _table_lines(prompt, legacy=legacy)
    items = _item_rows(rows)
    header = "".join(instructions.split())
    if len(header) > 2048:
        raise ValueError("rules too long")
    data: dict[str, object] = {"schema": "selection_v1", "items": items}
    capacities: dict[str, int] = {}
    columns: list[str] = []
    scores: set[str] = set()
    output: list[str] = []
    priorities: list[str] = []
    groups = []
    excludes = []
    requires = []
    bonuses = []
    seen: set[str] = set()

    def once(key: str) -> None:
        if key in seen:
            raise ValueError("duplicate statement")
        seen.add(key)

    # Parse all clauses, including the requested report layout. Unknown
    # restrictions must never degrade to a less constrained optimization.
    for rule in re.split(r"[。,:;]", header.rstrip("。")):
        # Only a plain noun phrase is decorative. A free-form heading can
        # itself specify a count, exclusion or other eligibility condition.
        if re.fullmatch(r"选择一组(?:候选|投资|研发|采购|展会)?(?:项目|方案|展品|物品|商品|任务|产品|设备)", rule):
            once("heading")
        elif re.fullmatch(r"每(?:件|个项目|项)(?:最多|至多)选一次", rule):
            once("binary")
        elif re.fullmatch(r"不可拆分|不能拆分|不允许拆分", rule):
            once("indivisible")
        elif m := re.fullmatch(
            rf'(?:每行(?:依次)?为)?[“"]?((?:项目)?代号)、?(?:所需)?((?:(?:{_RESOURCE})、?){{1,4}})(基础)?({_SCORE})[”"]?(?:如下)?',
            rule,
        ):
            once("columns")
            columns = _declared_resources(m, names)
            scores.add(m[4])
        elif m := re.fullmatch(rf"(?:本期)?容量(?:共|为)?({_AMOUNT})({_RESOURCE})", rule):
            key = _resource(m[2])
            once("cap:" + key)
            capacities[key] = _amount(m[1])
        elif m := re.fullmatch(rf"总?({_RESOURCE})(?:不超过|上限为|至多)({_AMOUNT})", rule):
            key = _resource(m[1])
            once("cap:" + key)
            capacities[key] = _amount(m[2])
        elif m := re.fullmatch(rf"(?:({_SET})(?:中|必须)?)?(恰好|至少|至多)选({_AMOUNT})(?:件|个|项)", rule):
            if m[1]:
                codes = m[1][::2]
                groups.append([codes, *_quantifier(m[2], m[3], len(codes))])
            else:
                once("count")
                data["count"] = _quantifier(m[2], m[3], len(items))
        elif m := re.fullmatch(r"([A-Z])[和与、]([A-Z])(?:互斥|不能同时选|不可同时选)", rule):
            excludes.append([m[1], m[2]])
        elif m := re.fullmatch(rf"选([A-Z])(?:必须|须)(?:同时)?选({_SET}|{_CODE})", rule):
            requires.append([m[1], *m[2][::2]])
        elif re.fullmatch(r"(?:以下)?(?:加减分|协同分)(?:分别)?只计一次(?:且可叠加)?", rule):
            once("adjustments")
        elif m := re.fullmatch(rf"同时选({_SET})(加|扣|减)({_AMOUNT})分", rule):
            bonuses.append([m[1][::2], _amount(m[3]) * (1 if m[2] == "加" else -1)])
        elif m := re.fullmatch(rf"最大化总({_SCORE})(?:\(含加减分\))?", rule):
            once("maximize")
            scores.add(m[1])
        elif m := re.fullmatch(
            rf"(?:(?:若)?同({_SCORE})(?:则)?(?:先选|优先)|再选)总?({_RESOURCE})(?:较低者|更少的组合|最少者)", rule
        ):
            if m[1]:
                scores.add(m[1])
            priorities.append(_resource(m[2]))
        elif re.fullmatch(
            r"(?:仍相同|再同|仍同)则选(?:项目)?(?:字母)?升序拼接(?:的代号串中|后)?字典序最小(?:者|的组合)", rule
        ):
            once("lexical")
        elif m := re.fullmatch(
            rf'只输出[“"](?:升序)?(?:项目)?(?:字母|代号)串((?:\|总?(?:{_RESOURCE})){{1,4}})\|总({_SCORE})[”"]', rule
        ):
            once("output")
            scores.add(m[2])
            output = [_resource(x) for x in _COLUMNS.findall(m[1])]
        elif not re.fullmatch(
            r"(?:项目)?按字母升序|代号间不分隔|(?:其他)?分隔符为半角竖线|半角分隔|数字用不补零的十进制整数|无空格或解释",
            rule,
        ):
            raise ValueError("unsupported selection clause")
    if not {"columns", "binary", "maximize", "lexical", "output"} <= seen:
        raise ValueError("incomplete selection rules")
    _validate_layout(columns, output, capacities, scores, explicit=bool(names))
    if not priorities or (bonuses and "adjustments" not in seen):
        raise ValueError("ambiguous score policy")
    data.update(
        capacity=[capacities[key] for key in columns],
        tie_break=[columns.index(key) for key in priorities],
        groups=groups,
        excludes=excludes,
        requires=requires,
        bonuses=bonuses,
    )
    return data


def _evaluate(p: _Problem, selected: tuple[str, ...]) -> tuple[tuple[int, ...], int] | None:
    mask = sum(map(_bit, selected))
    if any(mask & pair == pair for pair in p.excludes):
        return None
    if any(mask & item and mask & need != need for item, need in p.requires):
        return None
    if any(not lo <= (mask & group).bit_count() <= hi for group, lo, hi in p.groups):
        return None
    usage = [0] * len(p.capacity)
    score = 0
    for code in selected:
        row = p.items[code]
        for index, limit in enumerate(p.capacity):
            usage[index] += row[index]
            if usage[index] > limit:
                return None
        score += row[-1]
    score += sum(delta for group, delta in p.bonuses if mask & group == group)
    return tuple(usage), score


def _render(names: str, usage: tuple[int, ...], score: int) -> str:
    return "|".join((names, *map(str, usage), str(score)))


def _can_finish(p: _Problem, mask: int, available: int) -> bool:
    """A required item may still appear later, even for cyclic dependencies."""
    if any(mask & pair == pair for pair in p.excludes):
        return False
    if any(mask & trigger and available & need != need for trigger, need in p.requires):
        return False
    return all((mask & group).bit_count() <= hi and (available & group).bit_count() >= lo for group, lo, hi in p.groups)


type _Rank = tuple[int, tuple[int, ...], str]


def _suffix_ranks(p: _Problem, codes: str) -> list[list[_Rank]]:
    """Best unconstrained base rank for every suffix and exact number of additions."""
    empty: _Rank = (0, (0,) * len(p.tie_break), "")
    ranks = [[empty] for _ in range(len(codes) + 1)]
    for index in reversed(range(len(codes))):
        code = codes[index]
        row = p.items[code]
        tail = ranks[index + 1]
        for k in range(1, min(len(tail), p.count[1]) + 1):
            score, usage, names = tail[k - 1]
            totals = tuple(used + row[j] for used, j in zip(usage, p.tie_break, strict=True))
            take = (score - row[-1], totals, code + names)
            ranks[index].append(min(take, tail[k]) if k < len(tail) else take)
    return ranks


def _minimum_usage(p: _Problem, codes: str) -> list[list[int]]:
    """For each resource independently, price the k cheapest rows in this suffix."""
    return [list(accumulate(sorted(p.items[code][j] for code in codes), initial=0)) for j in range(len(p.capacity))]


def _room(p: _Problem, usage: tuple[int, ...], prices: list[list[int]]) -> int:
    # Rows may differ across resources. The smallest of their count limits
    # is still an upper bound on the number that can fit simultaneously.
    return min(
        bisect_right(costs, limit - used) - 1 for costs, limit, used in zip(prices, p.capacity, usage, strict=True)
    )


def _add_item(p: _Problem, usage: tuple[int, ...], row: tuple[int, ...]) -> tuple[int, ...] | None:
    totals = tuple(used + row[j] for j, used in enumerate(usage))
    return totals if all(amount <= cap for amount, cap in zip(totals, p.capacity, strict=True)) else None


def _bonus_limit(p: _Problem, mask: int, available: int) -> int:
    # Apply penalties already incurred, but only count possible future rewards.
    return sum(
        points for group, points in p.bonuses if mask & group == group or (points > 0 and available & group == group)
    )


def solve_selection(prompt: str, draft: str, *, legacy: bool = False) -> tuple[str, str]:
    """Select a bounded optimum, then diagnose the submitted text independently."""
    if not isinstance(prompt, str) or len(prompt) > 16_384 or not isinstance(draft, str) or len(draft) > 8192:
        raise ValueError("invalid selection input")
    try:
        raw = (
            json.loads(prompt, object_pairs_hook=_unique)
            if prompt.lstrip().startswith("{")
            else _prose(prompt, legacy=legacy)
        )
    except RecursionError as exc:
        raise ValueError("excessive nesting") from exc
    p = _validate(raw)
    best = None
    answer = ""
    codes = "".join(sorted(p.items))
    limits = _suffix_ranks(p, codes)
    prices = [_minimum_usage(p, codes[i:]) for i in range(len(codes) + 1)]
    suffix = [0] * (len(codes) + 1)
    for i in reversed(range(len(codes))):
        suffix[i] = suffix[i + 1] | _bit(codes[i])

    def visit(index: int, names: str, mask: int, usage: tuple[int, ...], score: int) -> None:
        nonlocal answer, best
        slots = min(p.count[1] - len(names), _room(p, usage, prices[index]))
        if len(names) + slots < p.count[0]:
            return
        available = mask | (suffix[index] if slots else 0)
        if not _can_finish(p, mask, available):
            return
        # Relax resource and eligibility constraints, but keep the count and
        # every tie-break. A fixed prefix preserves the suffix rank order.
        required = max(0, p.count[0] - len(names))
        cost, extra, letters = min(limits[index][required : slots + 1])
        ceiling = score - cost + _bonus_limit(p, mask, available)
        priority = tuple(usage[j] + v for j, v in zip(p.tie_break, extra, strict=True))
        bound = (-ceiling, priority, names + letters)
        if best is not None and bound >= best:
            return
        if not slots:
            # At a leaf the empty suffix and the realized bonuses are exact.
            best = bound
            answer = _render(names, usage, ceiling)
            return
        code = codes[index]
        row = p.items[code]
        if (more := _add_item(p, usage, row)) is not None:
            visit(index + 1, names + code, mask | _bit(code), more, score + row[-1])
        visit(index + 1, names, mask, usage, score)

    visit(0, "", 0, (0,) * len(p.capacity), 0)
    if best is None:
        raise ValueError("no feasible selection")
    return _diagnose(p, answer, draft)


def _diagnose(p: _Problem, answer: str, draft: str) -> tuple[str, str]:
    line = draft.removesuffix("\r\n") if draft.endswith("\r\n") else draft.removesuffix("\n")
    if line == answer:
        return answer, "verified"
    selected, *values = line.split("|")
    if (
        len(values) != len(p.capacity) + 1
        or not re.fullmatch(r"[A-Z]*", selected)
        or selected != "".join(sorted(selected))
    ):
        return answer, "format"
    if any(not re.fullmatch(r"0|-?[1-9][0-9]*", x) for x in values):
        return answer, "format"
    if (
        not p.count[0] <= len(selected) <= p.count[1]
        or len(set(selected)) != len(selected)
        or not set(selected) <= p.items.keys()
    ):
        return answer, "infeasible"
    replay = _evaluate(p, tuple(selected))
    if replay is None:
        return answer, "infeasible"
    if _render(selected, *replay) != line:
        return answer, "inconsistent"
    return answer, "suboptimal"
