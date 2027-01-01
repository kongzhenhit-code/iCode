# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Replay a versioned, grouped top-K ledger. Only the diagnosis reads the draft.

ledger_v1 uses whitespace-separated rows in the stated column order. The two
actions mean credit/debit and the two statuses mean accepted/rejected. Both
explicit orders break ties from left to right. The last segment is the signed
sum of all approved latest records, including customers outside the ranking.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

LEDGER_INSTRUCTION_VERSION = 2

_COLUMNS = {
    "id": ("流水号", "单号", "订单号", "交易号", "编号"),
    "version": ("版本号", "版本", "版次"),
    "group": ("区域", "区", "地区", "分组", "组", "部门", "门店"),
    "customer": ("客户", "用户", "会员", "顾客"),
    "action": ("操作", "类型", "动作", "交易类型"),
    "amount": ("金额", "数额"),
    "status": ("审核", "审核状态", "状态", "审批"),
}
_ALIASES = {alias: key for key, names in _COLUMNS.items() for alias in names}
_NAME = r"[A-Za-z0-9_\u3400-\u9fff]{1,32}"
_COUNT = r"[0-9]{1,3}|[一二两三四五六七八九十]{1,3}"
_ORDER = r"[A-Za-z0-9_\u3400-\u9fff、>]{1,512}?"
_GROUP = "(?:" + "|".join(_COLUMNS["group"]) + ")"
_PERSON = "(?:" + "|".join(_COLUMNS["customer"]) + ")"
_DEFAULT = {"group": "{group}:{winners}={score}", "join": "+", "sep": "|", "total": "{total}"}


@dataclass(frozen=True, slots=True)
class _Layout:
    group: str
    join: str
    sep: str
    total: str


def _layout(value: object) -> _Layout:
    if not isinstance(value, dict) or value.keys() != _DEFAULT.keys():
        raise ValueError("Unknown output fields")
    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in value.values()):
        raise ValueError("Invalid output field")
    layout = _Layout(**value)
    if layout.sep not in ("|", ";", "/", ",") or layout.join not in ("+", "/", ",", "&", ">"):
        raise ValueError("Unsupported separator")
    if layout.sep == layout.join or any(c in layout.group + layout.total for c in (layout.sep, layout.join)):
        raise ValueError("Ambiguous separators")
    for template, fields in ((layout.group, ["group", "score", "winners"]), (layout.total, ["total"])):
        if sorted(re.findall(r"\{(\w+)\}", template)) != fields:
            raise ValueError("Missing or duplicate output token")
        rest = re.sub(r"\{\w+\}", "", template)
        if "}{" in template or not re.fullmatch(r"[A-Za-z\u3400-\u9fff:;=,|/]*", rest):
            raise ValueError("Invalid template")
    return layout


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Repeated field")
    return dict(pairs)


def _names(value: object, maximum: int) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError("Missing or oversized name list")
    if any(not isinstance(n, str) or not re.fullmatch(_NAME, n) for n in value) or len(set(value)) != len(value):
        raise ValueError("Invalid or duplicate identifier")
    return value


def _count(s: str) -> int:
    if s.isascii() and s.isdecimal():
        return int(s)
    numerals = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
    if s == "两":
        return 2
    if "十" not in s:
        return numerals.index(s)
    left, right = s.split("十")
    return (numerals.index(left) if left else 1) * 10 + (numerals.index(right) if right else 0)


def _order(text: str) -> list[str]:
    return re.split("[、>]", text) if "、" in text or ">" in text else list(text)


# Each clause has a distinct role. Unknown, contradictory or repeated clauses
# invalidate the whole instruction block, even if the data itself looks familiar.
_RULES = {
    "latest": rf"(?:每个|按|每笔)(?:{'|'.join(_COLUMNS['id'])})(?:仅保留|保留|取)(?:版本号?最大的(?:一行|记录)|最高版本|最新版)",
    "filter": r"(?:再|然后|之后)(?:剔除|排除|去掉)(?P<reject>驳回|拒绝|无效)(?:行|记录|项)?",
    "net": rf"按{_GROUP}(?:与|和|\+){_PERSON}(?:的组合)?(?:分别)?(?:计算|汇总|统计)净额",
    "sign": rf"(?P<credit>{_NAME})(?:为|记)正、(?P<debit>{_NAME})(?:为|记)负",
    "top": rf"(?:每个?|各){_GROUP}(?:只)?(?:取净额(?:最高的|前)|按净额降序取前)(?P<k>{_COUNT})(?:位|名|个){_PERSON}",
    "score": rf"(?:(?P<sum_k>{_COUNT})(?:位|名)|上榜{_PERSON}?|入榜{_PERSON}?)净额(?:相加|合计|之和)为(?:该)?{_GROUP}?得分",
    "customers": rf"(?:同净额|同额|净额相同)(?:时)?按(?P<customers>{_ORDER})(?:顺序优先|顺序|优先)",
    "rank": rf"(?:各{_GROUP}|{_GROUP})按得分(?:降序|从高到低)(?:排列|排序)?",
    "groups": rf"同分(?:时)?按(?P<groups>{_ORDER})(?:顺序优先|顺序|优先)",
    "total": r"(?:另算|总净额为)(?:全部|所有)(?:保留且|最新且)(?P<accept>通过|批准|有效)的?(?:流水|记录|交易)的?净额(?:总和|之和|合计)",
    "template": rf"(?:每个?|各){_GROUP}(?:写成|格式为|格式:)[“\"](?P<group_template>[^”\"]+)[”\"]",
    "suffix": rf"(?:(?P<ng>{_COUNT})个{_GROUP}后接|最后附|末尾接)总净额",
    "separator": rf"(?P<segments>各|{_COUNT})段用(?P<sep>竖线|分号|逗号|[|/])(?:连接|分隔)",
}
_NOTES = (
    rf"核对(?:销售榜|台账|账本)|不回退(?:到旧版本|旧版)?|不跨{_GROUP}冲抵|包括负值和未上榜者|"
    r"只(?:写|输出)一行|标点(?:均)?为半角|数字为不补零的十进制整数|不加空格或解释|半角整数|不补零|无空格"
)
# A closing occasion describes when the review happens. Never infer a date
# filter from a heading: these ledgers have no transaction date column.
_TITLE = re.compile(
    r"(?:(?:一家|某家|某)?(?:连锁|社区|线上|本地)?"
    r"(?:书店|超市|便利店|百货商场|服装店|咖啡店|烘焙店|餐厅|餐饮企业|零售企业|零售商|电商平台))?"
    r"(?:在?(?:(?:日终|周末|月末|季末|季度末|年末|年终)(?:结账|结算|对账)?|[日周月季年]结)时?)?"
    rf"(?:核对|复核)({_GROUP})?({_PERSON})?(?:销售榜|销售台账|交易台账|台账|账本)"
)


def _group_template(text: str, k: int) -> tuple[str, str]:
    match = re.fullmatch(rf"{_GROUP}([:=/|])(.+?)([:=/|])(?:得分|分数)", text)
    if not match:
        raise ValueError("Unsupported ranking template")
    left, body, right = match.groups()
    ranks = re.split(r"([+,/&>])", body)
    if len(ranks) != 2 * k - 1 or len(set(ranks[1::2])) > 1:
        raise ValueError("Template does not match top K")
    for n, item in enumerate(ranks[::2], 1):
        pos = re.fullmatch(rf"第({_COUNT})(?:名|位){_PERSON}", item)
        if not pos or _count(pos[1]) != n:
            raise ValueError("Inconsistent output order")
    return "{group}" + left + "{winners}" + right + "{score}", ranks[1] if k > 1 else "+"


def _ledger_sections(prompt: str) -> tuple[list[str], list[str]]:
    lines = [line.strip() for line in prompt.splitlines() if line.strip()]
    end = len(lines)
    while end and re.fullmatch(rf"{_NAME}(?:\s+{_NAME}){{6}}", lines[end - 1]):
        end -= 1
    if not end or end == len(lines) or end > 32:
        raise ValueError("Expected instructions followed by a table")
    header = "".join(lines[:end])
    if len(header) > 3072:
        raise ValueError("Instruction block too large")
    return re.split(r"[。,;\uff0c\uff1b]", header.rstrip("。;\uff1b")), lines[end:]


def _literal_template(raw: str) -> str:
    # Normalizing prose must not rewrite literal delimiters or remove spaces
    # requested inside the quoted output.
    literal = re.search(r'[“"]([^”"]+)[”"]\s*$', raw)
    if not literal or any(c.isspace() for c in literal[1]):
        raise ValueError("Unsupported literal template")
    return literal[1]


@dataclass(slots=True)
class _Instructions:
    """Accumulate clauses in order, retaining the distinction between no heading and an unlabelled heading."""

    parsed: dict[str, str] = field(default_factory=dict)
    seen: list[str] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    labels: set[str] | None = None
    halfwidth: bool = False
    total_format: str | None = None

    def read(self, raw: str, *, legacy: bool, allow_title: bool) -> None:
        part = unicodedata.normalize("NFKC", raw)
        columns = re.fullmatch(r'(?:每行字段为|每行是|列:|表头:)(?:“([^”]+)”|"([^"]+)"|(.+))', part.strip())
        if columns and not self.fields:
            self.fields = next(s for s in columns.groups() if s).split()
            return
        clause = "".join(part.split())
        if not legacy and self._extension(raw, clause):
            return
        if self._note_or_title(clause, allow_title=allow_title):
            return
        self._rule(raw, clause)

    def _extension(self, raw: str, clause: str) -> bool:
        if clause in ("不回退到旧版", "不回退旧版本"):
            return True
        if self.total_format is not None:
            return False
        if clause == "总净额只写数字":
            self.total_format = "数值"
            return True
        if match := re.fullmatch(r'总净额(?:写成|格式为)(?:“([^”]+)”|"([^"]+)")', raw.strip()):
            self.total_format = match[1] or match[2]
            return True
        return False

    def _note_or_title(self, clause: str, *, allow_title: bool) -> bool:
        # Short notes such as 核对台账 predate headings and keep their original interpretation.
        if re.fullmatch(_NOTES, clause):
            if self.labels is not None:
                if clause.startswith("核对"):
                    raise ValueError("Repeated ledger heading")
                if clause.startswith("不跨"):
                    self.labels.add(clause.removeprefix("不跨").removesuffix("冲抵"))
            self.halfwidth |= clause in ("标点为半角", "标点均为半角")
            return True
        if allow_title and (heading := _TITLE.fullmatch(clause)):
            self.labels = {label for label in heading.groups() if label}
            return True
        return False

    def _rule(self, raw: str, clause: str) -> None:
        for key, rule in _RULES.items():
            if key not in self.seen and (matched := re.fullmatch(rule, clause)):
                self.parsed.update(matched.groupdict(default=""))
                break
        else:
            raise ValueError("Unsupported instruction")
        if self.labels is not None and key in ("net", "top", "score", "rank", "template", "suffix"):
            # Inspect only validated field references, never customer names or action labels.
            self.labels.update(re.findall(rf"{_GROUP}|{_PERSON}", clause.replace("的组合", "")))
        if key == "template":
            self.parsed["group_template"] = _literal_template(raw)
        self.seen.append(key)

    def validate(self) -> int:
        if self.labels is not None and not self.labels.issubset(self.fields):
            raise ValueError("Heading or grouping rules do not match the ledger columns")
        if len(self.seen) != len(_RULES) or self.seen.index("latest") > self.seen.index("filter"):
            raise ValueError("Incomplete or conflicting ledger rules")
        k = _count(self.parsed["k"])
        if self.parsed["sum_k"] and _count(self.parsed["sum_k"]) != k:
            raise ValueError("Top K differs from the score definition")
        return k

    def output(self, k: int) -> dict[str, str]:
        template = self.parsed["group_template"]
        group, join = _group_template(unicodedata.normalize("NFKC", template) if self.halfwidth else template, k)
        total = "{total}"
        if self.total_format is not None:
            literal = unicodedata.normalize("NFKC", self.total_format) if self.halfwidth else self.total_format
            if not re.fullmatch(r"(?:(?:合计|总净额)[:=])?数值", literal):
                raise ValueError("Unsupported total template")
            total = literal.removesuffix("数值") + "{total}"
        separator = self.parsed["sep"]
        sep = {"竖线": "|", "分号": ";", "逗号": ","}.get(separator, separator)
        return {"group": group, "join": join, "sep": sep, "total": total}


def _chinese(prompt: str, *, legacy: bool, context: bool) -> dict[str, object]:
    clauses, rows = _ledger_sections(prompt)
    instructions = _Instructions()
    for index, raw in enumerate(clauses):
        instructions.read(raw, legacy=legacy, allow_title=index == 0 and context and not legacy)
    k = instructions.validate()
    output = instructions.output(k)
    parsed = instructions.parsed
    return {
        "schema": "ledger_v1",
        "columns": [_ALIASES.get(c, "") for c in instructions.fields],
        "rows": rows,
        "actions": [parsed["credit"], parsed["debit"]],
        "statuses": [parsed["accept"], parsed["reject"]],
        "group_order": _order(parsed["groups"]),
        "customer_order": _order(parsed["customers"]),
        "top_k": k,
        "output": output,
        "group_count": _count(parsed["ng"]) if parsed["ng"] else None,
        "segments": _count(parsed["segments"]) if parsed["segments"] != "各" else None,
    }


def _read(prompt: str, *, legacy: bool, context: bool) -> dict[str, object]:
    if not prompt.lstrip().startswith("{"):
        return _chinese(prompt, legacy=legacy, context=context)
    try:
        obj = json.loads(prompt, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("Excessive nesting") from exc
    keys = {"schema", "columns", "rows", "actions", "statuses", "group_order", "customer_order", "top_k"}
    if not isinstance(obj, dict) or obj.get("schema") != "ledger_v1" or obj.keys() - {"output"} != keys:
        raise ValueError("Unknown ledger protocol")
    return obj


def _number(s: str) -> int:
    if not re.fullmatch(r"[0-9]{1,15}", s):
        raise ValueError("Expected a bounded unsigned integer")
    return int(s)


def _totals(spec: dict[str, object]) -> dict[str, dict[str, int]]:
    columns = _names(spec["columns"], len(_COLUMNS))
    if set(columns) != set(_COLUMNS):
        raise ValueError("Unsupported columns")
    credit, debit = _names(spec["actions"], 2)
    accepted, rejected = _names(spec["statuses"], 2)
    rows = spec["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1024:
        raise ValueError("Missing or oversized ledger")
    versions = {}
    latest: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, str):
            raise ValueError("Expected one whitespace-separated record")
        fields = dict(zip(columns, row.split(), strict=True))
        key, group, name = fields["id"], fields["group"], fields["customer"]
        if not all(re.fullmatch(_NAME, value) for value in (key, group, name)):
            raise ValueError("Invalid identifier")
        action, status = fields["action"], fields["status"]
        if action not in (credit, debit) or status not in (accepted, rejected):
            raise ValueError("Unrecognized action or status")
        version = _number(fields["version"])
        entry = (group, name, action, _number(fields["amount"]), status)
        if versions.setdefault((key, version), entry) != entry:
            raise ValueError("Conflicting rows for one version")
        latest[key] = max(version, latest.get(key, version))
    totals: dict[str, dict[str, int]] = {}
    for pair in latest.items():
        group, name, action, amount, status = versions[pair]
        if status == accepted:
            net = totals.setdefault(group, {})
            net[name] = net.get(name, 0) + (amount if action == credit else -amount)
    return totals


def solve_ledger(prompt: str, draft: str, *, legacy: bool = False, context: bool = True) -> tuple[str, str]:
    """Validate inputs and rank independently. Refuse unknown rules or underfilled groups."""
    if not isinstance(prompt, str) or not isinstance(draft, str) or len(prompt) > 32768 or len(draft) > 16384:
        raise ValueError("Invalid or oversized input")
    spec = _read(prompt, legacy=legacy, context=context)
    layout = _layout(spec.get("output", _DEFAULT))
    groups = {name: i for i, name in enumerate(_names(spec["group_order"], 128))}
    customers = {name: i for i, name in enumerate(_names(spec["customer_order"], 512))}
    k = spec["top_k"]
    if type(k) is not int or not 1 <= k <= len(customers):
        raise ValueError("Invalid top K")
    totals = _totals(spec)
    if not totals or totals.keys() != groups.keys():
        raise ValueError("Missing or unexpected group")
    if spec.get("group_count") not in (None, len(groups)) or spec.get("segments") not in (None, len(groups) + 1):
        raise ValueError("Inconsistent output length")
    scores = {}
    winners = {}
    for group, net in totals.items():
        if not net.keys() <= customers.keys() or len(net) < k:
            raise ValueError("Missing customer order or too few customers")
        top = sorted(net, key=lambda c: (-net[c], customers[c]))[:k]
        scores[group] = sum(net[c] for c in top)
        winners[group] = layout.join.join(top)
    ranking = sorted(groups, key=lambda g: (-scores[g], groups[g]))
    parts = [layout.group.format(group=g, winners=winners[g], score=scores[g]) for g in ranking]
    total = sum(sum(net.values()) for net in totals.values())
    parts.append(layout.total.format(total=total))
    answer = layout.sep.join(parts)
    observed = draft.removesuffix("\n").removesuffix("\r").split(layout.sep)
    if observed == parts:
        return answer, "verified"
    if len(observed) != len(parts) or any(not s or s.split() != [s] for s in observed):
        return answer, "format"
    if observed[:-1] == parts[:-1]:
        return answer, "ledger_total"
    score_pattern = re.escape(layout.group).replace(re.escape("{score}"), r"-?[0-9]+")
    for group, row in zip(ranking, observed[:-1], strict=True):
        pattern = score_pattern.replace(re.escape("{group}"), group).replace(
            re.escape("{winners}"), re.escape(winners[group])
        )
        if not re.fullmatch(pattern, row):
            return answer, "group_ranking"
    return answer, "ledger_score"
