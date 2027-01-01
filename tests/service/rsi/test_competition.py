# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise paired policy selection on actual evaluator artifacts from synthetic sessions."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.competition import compete
from chrys.service.rsi.dataset import RsiCase, load_dataset
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.rsi.test_ledger_check import _data as _ledger
from tests.service.rsi.test_operations_check import _QUEUE, _STOCK
from tests.service.rsi.test_route_check import _SOURCE, _YX, _spec

_PROMPTS = {"s": _STOCK, "q": _QUEUE, "r": _SOURCE, "x": "Repeat a word"}
_RESERVE = {
    "s": _STOCK.replace("2 - 8 1", "2 - 9 1"),
    "q": _QUEUE.replace("12:20", "12:25"),
    "r": _SOURCE.replace("06:31", "06:30"),
    "x": "Repeat a phrase",
}
_EXPECTED = {"s": "1|6|3|F:1,Y:5", "q": "XZY|03-04 08:35|03-04 08:42|03-04 08:47", "r": _YX, "t": _YX, "x": "ok"}
_PRIVATE = "private draft"


class _Drafts:
    def __init__(self, n: int, wrong: str, blank: str):
        self.n, self.wrong, self.blank = n, wrong, blank

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        draft = _PRIVATE if case.case_id in self.wrong else _EXPECTED[case.case_id] + "\n"
        if case.case_id in self.blank:
            draft = ""
        return CaseRunResult(case.case_id, draft, workdir, session_id=f"session-{self.n}-{case.case_id}")


def _runs(
    tmp_path: Path,
    wrong: tuple[str, ...] = ("sqr", "sr"),
    *,
    penalize: str = "",
    invalid_route: bool = False,
    holdout: bool = False,
    blank_routes: tuple[str, ...] = (),
    policy: str = "all",
) -> tuple[Path, list[Path]]:
    async def complete(_prompt: str) -> str:
        if policy == "operations":
            pytest.fail("Local operations must not invoke route extraction")
        return "{}" if invalid_route else json.dumps(_spec(deadline="06:30") if holdout else _spec())

    if holdout:
        tmp_path = tmp_path / "reserve"
        tmp_path.mkdir()
    path = tmp_path / "dataset.json"
    cases = []
    prompts = _RESERVE if holdout else _PROMPTS
    if blank_routes:
        # Two route cases. An empty draft skips extraction, so the cost can vary by round.
        prompts = {**prompts, "t": prompts["r"].replace("一辆车", "货车")}
    for key, prompt in prompts.items():
        # Deliberately let one rubric prefer the incorrect draft to expose judge-driven selection.
        expect = {"response_contains": [_PRIVATE if key in penalize else _EXPECTED[key]]}
        cases.append({"case_id": key, "prompt": prompt, "evaluation": {"method": "script_based", "expect": expect}})
    dataset_id = "reserve" if holdout else "suite"
    path.write_text(json.dumps({"dataset_id": dataset_id, "cases": cases}), encoding="utf-8")
    dataset = load_dataset(path)
    cards = []
    blanks = iter(blank_routes)
    for n, misses in enumerate(wrong, start=10 if holdout else 0):
        runner = VerifiedRunner(_Drafts(n, misses, next(blanks, "")), complete, policy=policy, timeout=60)
        result = asyncio.run(ScriptBasedEvaluator(runner).run_suite(dataset, output_dir=tmp_path / "runs"))
        cards.append(result.scorecard_path)
    return path, cards


def _stamp(path: Path, digest: object, *, change: str = "") -> None:
    card = json.loads(path.read_text(encoding="utf-8"))
    details = path.with_name("cases.jsonl")
    rows = [json.loads(line) for line in details.read_text(encoding="utf-8").splitlines()]
    if change != "missing_card":
        card["execution_sha256"] = digest
    for row in rows:
        row["verification"]["execution_sha256"] = digest
    last = rows[-1]["verification"]
    if change == "missing_row":
        del last["execution_sha256"]
    elif change == "null_row":
        last["execution_sha256"] = None
    elif change == "different_row":
        last["execution_sha256"] = "b" * 64
    details.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    card["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
    if change == "unbound":
        del card["cases_sha256"], card["dataset_sha256"]
    path.write_text(json.dumps(card), encoding="utf-8")


def test_execution_digest_is_optional_but_must_match_across_rounds_and_holdout(tmp_path: Path) -> None:
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)

    def confirm():
        return compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)

    legacy = confirm()
    assert "execution_sha256" not in legacy
    digest = "a" * 64
    _stamp(cards[0], digest)
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        compete(dev, cards)
    _stamp(cards[1], "b" * 64)
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        compete(dev, cards)
    _stamp(cards[1], digest)
    assert compete(dev, cards)["execution_sha256"] == digest
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        confirm()
    for path in runs:
        _stamp(path, "b" * 64)
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        confirm()
    for path in runs:
        _stamp(path, digest)
    assert confirm() == {**legacy, "execution_sha256": digest}


@pytest.mark.parametrize("value", [None, 42, "", "a" * 63, "a" * 65, "G" * 64, "A" * 64, "f" * 64 + "\n"])
def test_invalid_execution_digest_is_not_legacy(tmp_path: Path, value: object) -> None:
    dev, cards = _runs(tmp_path)
    for path in cards:
        _stamp(path, value)
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        compete(dev, cards)


@pytest.mark.parametrize("change", ["missing_card", "missing_row", "null_row", "different_row", "unbound"])
def test_execution_digest_binds_every_verification_to_its_scorecard(tmp_path: Path, change: str) -> None:
    dev, cards = _runs(tmp_path)
    for path in cards:
        _stamp(path, "a" * 64, change=change)
    with pytest.raises(RsiBadRequest, match="execution_sha256"):
        compete(dev, cards)


def test_paired_results_and_costs(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    result = compete(path, cards)
    stats = result["policies"]
    assert result["winner"] == "all"
    assert "holdout" not in result and "development_winner" not in result
    assert "passed_all_rounds" not in stats["all"]
    assert "max_extra_calls_per_round" not in result
    assert all("extra_calls_per_round" not in policy for policy in stats.values())
    assert stats["direct"]["passed_per_round"] == [1, 2]
    assert stats["operations"]["passed_per_round"] == [3, 3]
    assert stats["routes"]["passed_per_round"] == [2, 3]
    assert stats["all"]["passed_per_round"] == [4, 4]
    assert stats["all"]["worst_gain"] == 2
    assert stats["all"]["total_gain"] == 5
    assert stats["all"]["extra_calls"] == stats["routes"]["extra_calls"] == 2
    assert stats["operations"]["extra_calls"] == stats["direct"]["extra_calls"] == 0
    assert result["diagnostics"]["stock.format"]["corrected"] == 2
    assert _PRIVATE not in json.dumps(result)
    assert compete(path, cards[::-1])["winner"] == "all"
    assert compete(path, cards, verified="all") == result


def test_operations_only_keeps_route_drafts_and_excludes_unobserved_policies(tmp_path: Path) -> None:
    dev = _runs(tmp_path, policy="operations")
    held, runs = _runs(tmp_path, policy="operations", holdout=True)
    result = compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=runs, max_extra_calls_per_round=0)
    assert result["verified"] == result["development_winner"] == result["winner"] == "operations"
    assert result["holdout"]["status"] == "confirmed"
    for group in (result, result["holdout"]):
        policies = group["policies"]
        assert set(policies) == {"direct", "operations"}
        assert policies["direct"]["passed_per_round"] == [1, 2]
        assert policies["operations"]["passed_per_round"] == [3, 3]
        assert policies["operations"]["extra_calls_per_round"] == [0, 0]
    assert result["diagnostics"]["none.unsupported"]["remaining"] == 2
    with pytest.raises(RsiBadRequest, match="policy"):
        compete(*dev, max_extra_calls_per_round=0)


@pytest.mark.parametrize(
    ("wrong", "penalize", "block"),
    [
        (("s", "r"), "", "no_strict_gain_each_round"),
        (("sq", "sq"), "q", "case_regression"),
    ],
)
def test_operations_only_holdout_still_checks_rounds_and_cases(tmp_path: Path, wrong, penalize, block) -> None:
    dev = _runs(tmp_path, policy="operations")
    held, runs = _runs(tmp_path, wrong, policy="operations", holdout=True, penalize=penalize)
    result = compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=runs)
    assert result["development_winner"] == "operations" and result["winner"] == "direct"
    assert block in result["holdout"]["blocked_by"]


def test_operations_only_rejects_all_and_relabelled_route_evidence(tmp_path: Path) -> None:
    dev = _runs(tmp_path, policy="operations")
    held, runs = _runs(tmp_path, holdout=True)
    with pytest.raises(RsiBadRequest, match="policy"):
        compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=runs)
    with pytest.raises(RsiBadRequest):
        compete(*dev, verified="routes")
    for path in runs:
        card = json.loads(path.read_text(encoding="utf-8"))
        details = path.with_name("cases.jsonl")
        rows = [json.loads(line) for line in details.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            row["verification"]["policy"] = "operations"
            for attempt in row.get("verification_attempts", []):
                attempt["policy"] = "operations"
        details.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        card["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
        path.write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest):
        compete(held, runs, verified="operations")


def test_zero_budget_selects_the_best_free_policy_or_direct(tmp_path: Path) -> None:
    dev = _runs(tmp_path)
    assert compete(*dev)["winner"] == "all"
    result = compete(*dev, max_extra_calls_per_round=0)
    assert result["winner"] == "operations"
    assert result["max_extra_calls_per_round"] == 0
    for name, policy in result["policies"].items():
        paid = name in {"routes", "all"}
        assert policy["extra_calls_per_round"] == ([1, 1] if paid else [0, 0])
        assert policy["blocked_by"] == (["extra_call_budget_exceeded"] if paid else [])
    routes_only = _runs(tmp_path, ("r", "r"), holdout=True)
    assert compete(*routes_only, max_extra_calls_per_round=0)["winner"] == "direct"


def test_same_total_different_peaks_and_no_holdout_reselection(tmp_path: Path) -> None:
    dev = _runs(tmp_path, ("sqrt", "sqrt"), blank_routes=("t", "r"))
    held, runs = _runs(tmp_path, ("sqrt", "sqrt"), holdout=True, blank_routes=("", "rt"))
    assert compete(held, runs)["winner"] == "all"
    assert compete(held, runs, max_extra_calls_per_round=1)["winner"] == "operations"
    result = compete(*dev, holdout_dataset=held, holdout_runs=runs, max_extra_calls_per_round=1)
    assert result["development_winner"] == "all"
    assert result["winner"] == "direct"
    check = result["holdout"]
    assert check["status"] == "rejected" and check["blocked_by"] == ["extra_call_budget_exceeded"]
    assert set(check["policies"]) == {"direct", "all"}
    selected, confirmed = result["policies"]["all"], check["policies"]["all"]
    assert selected["extra_calls"] == confirmed["extra_calls"] == 2
    assert selected["extra_calls_per_round"] == [1, 1]
    assert confirmed["extra_calls_per_round"] == [2, 0]
    assert confirmed["worst_gain"] > 0
    assert compete(*dev, holdout_dataset=held, holdout_runs=runs, max_extra_calls_per_round=2)["winner"] == "all"


@pytest.mark.parametrize("limit", [-1, True, 1.5, "1"])
def test_invalid_call_budget_rejected_before_loading(limit) -> None:
    with pytest.raises(RsiBadRequest, match="non-negative integer"):
        compete(Path("unused"), [], max_extra_calls_per_round=limit)


def test_confirm_fixed_policy_with_rounds_costs_and_consistency(tmp_path: Path) -> None:
    dev = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, ("sqr", "sr", "q"), holdout=True)
    result = compete(*dev, holdout_dataset=reserve, holdout_runs=runs)
    assert result["winner"] == result["development_winner"] == "all"
    assert result["policies"]["direct"]["passed_all_rounds"] == 1
    assert result["policies"]["all"]["passed_all_rounds"] == 4
    held = result["holdout"]
    assert held["status"] == "confirmed" and not held["blocked_by"]
    assert "extra_calls_per_round" not in held["policies"]["all"]
    assert held["evidence_bound"] and held["rounds"] == 3
    assert set(held["policies"]) == {"direct", "all"}
    direct, selected = held["policies"]["direct"], held["policies"]["all"]
    assert direct["passed_per_round"] == [1, 2, 3] and selected["passed_per_round"] == [4, 4, 4]
    assert direct["extra_calls"] == 0 and selected["extra_calls"] == 3
    assert direct["passed_all_rounds"] == 1 and selected["passed_all_rounds"] == 4
    assert _PRIVATE not in json.dumps(result)


@pytest.mark.parametrize(
    ("dev_wrong", "selected", "held_wrong", "penalize", "reason"),
    [
        (("s", "q"), "operations", ("sr", "r"), "", "no_strict_gain_each_round"),
        (("sqr", "sr"), "all", ("sqr", "sqr"), "r", "case_regression"),
        (("", ""), "direct", ("sqr", "sr"), "", "no_eligible_development_policy"),
    ],
)
def test_never_replace_a_failed_choice_with_a_holdout_winner(
    tmp_path: Path, dev_wrong, selected, held_wrong, penalize, reason
) -> None:
    dev = _runs(tmp_path, dev_wrong)
    reserve, runs = _runs(tmp_path, held_wrong, holdout=True, penalize=penalize)
    assert compete(reserve, runs)["winner"] not in {"direct", selected}
    result = compete(*dev, holdout_dataset=reserve, holdout_runs=runs)
    assert result["winner"] == "direct" and result["development_winner"] == selected
    held = result["holdout"]
    assert held["status"] == ("no_candidate" if selected == "direct" else "rejected")
    assert held["blocked_by"] == [reason]
    assert set(held["policies"]) == {"direct", selected}
    if reason == "case_regression":
        assert held["policies"][selected]["regressed"] == ["r"]
        assert held["policies"][selected]["worst_gain"] > 0


def test_confirmation_needs_two_rounds_and_both_options(tmp_path: Path) -> None:
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    with pytest.raises(RsiBadRequest, match="together"):
        compete(dev, cards, holdout_dataset=reserve)
    with pytest.raises(RsiBadRequest, match="together"):
        compete(dev, cards, holdout_runs=runs)
    for left, right in ((cards[:1], runs), (cards, runs[:1])):
        with pytest.raises(RsiBadRequest, match="two rounds"):
            compete(dev, left, holdout_dataset=reserve, holdout_runs=right)


@pytest.mark.parametrize("legacy", ["development", "holdout"])
def test_both_datasets_require_digest_binding(tmp_path: Path, legacy: str) -> None:
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    for path in cards if legacy == "development" else runs:
        card = json.loads(path.read_text(encoding="utf-8"))
        del card["cases_sha256"], card["dataset_sha256"]
        path.write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match="digest-bound"):
        compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)


@pytest.mark.parametrize("field", ["dataset_id", "prompt", "run_id", "session_id"])
def test_disjoint_datasets_prompts_and_runs(tmp_path: Path, field: str) -> None:
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    if field in {"dataset_id", "prompt"}:
        dataset = json.loads(reserve.read_text(encoding="utf-8"))
        if field == "dataset_id":
            dataset["dataset_id"] = "suite"
        else:
            dataset["cases"][-1]["prompt"] = "  \uff32epeat  \n a   WORD  "
        reserve.write_text(json.dumps(dataset), encoding="utf-8")
    else:
        card = json.loads(runs[0].read_text(encoding="utf-8"))
        if field == "run_id":
            card["run_id"] = json.loads(cards[-1].read_text(encoding="utf-8"))["run_id"]
        else:
            details = runs[0].with_name("cases.jsonl")
            changed = details.read_text(encoding="utf-8").replace("session-10-s", "session-0-s")
            details.write_text(changed, encoding="utf-8")
            card["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
        runs[0].write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match=r"Overlapping holdout prompts|Repeated"):
        compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)


def test_binding_requires_a_complete_pair_for_every_round_or_none(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    assert compete(path, cards)["evidence_bound"] is True
    for i, card in enumerate(cards):
        payload = json.loads(card.read_text(encoding="utf-8"))
        for field in ("cases_sha256", "dataset_sha256"):
            partial = {k: v for k, v in payload.items() if k != field}
            card.write_text(json.dumps(partial), encoding="utf-8")
            with pytest.raises(RsiBadRequest, match="together"):
                compete(path, cards)
        del payload["cases_sha256"], payload["dataset_sha256"]
        card.write_text(json.dumps(payload), encoding="utf-8")
        if i == 0:
            with pytest.raises(RsiBadRequest, match="mix"):
                compete(path, cards)
    result = compete(path, cards)
    assert result["evidence_bound"] is False
    assert result["winner"] == "all"


def test_binding_covers_raw_case_bytes_and_canonical_rubric(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    formatted = json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True)
    path.write_text(formatted, encoding="utf-8")
    assert compete(path, cards)["evidence_bound"] is True
    # A weaker check can give exactly the same scores but changes the evaluation.
    raw["cases"][0]["evaluation"]["expect"]["response_contains"] = ["F:1"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match="dataset_sha256"):
        compete(path, cards)
    path.write_text(formatted, encoding="utf-8")
    details = cards[0].with_name("cases.jsonl")
    details.write_text(" " + details.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match="cases_sha256"):
        compete(path, cards)


@pytest.mark.parametrize(
    ("wrong", "winner"), [(("s", "q"), "operations"), (("r", "r"), "routes"), (("sqr", ""), "direct")]
)
def test_ties_and_weak_round(tmp_path: Path, wrong: tuple[str, ...], winner: str) -> None:
    assert compete(*_runs(tmp_path, wrong))["winner"] == winner


def test_declined_route_still_costs_one_call(tmp_path: Path) -> None:
    dev = _runs(tmp_path, invalid_route=True)
    result = compete(*dev)
    assert result["winner"] == "operations"
    assert result["policies"]["all"]["extra_calls"] == 2
    assert result["diagnostics"]["route.ungrounded"]["remaining"] == 2
    budgeted = compete(*dev, max_extra_calls_per_round=0)
    assert budgeted["policies"]["routes"]["blocked_by"] == ["no_strict_gain_each_round", "extra_call_budget_exceeded"]


def test_net_gain_cannot_hide_per_case_regression(tmp_path: Path) -> None:
    result = compete(*_runs(tmp_path, ("sqr", "sqr"), penalize="r"))
    stats = result["policies"]["all"]
    assert stats["worst_gain"] == 1
    assert stats["regressed"] == ["r"]
    assert stats["blocked_by"] == ["case_regression"]
    assert result["winner"] == "operations"
    assert result["diagnostics"]["route.format"]["introduced"] == 2


def test_unpaired_or_non_text_inputs_refused(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    for invalid in (cards[:1], [cards[0]] * 2):
        with pytest.raises(RsiBadRequest):
            compete(path, invalid)
    original = json.loads(path.read_text(encoding="utf-8"))
    script = tmp_path / "check.py"
    script.write_text("from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()", encoding="utf-8")
    for field in ({"script": script.name}, {"expect": {"files_exist": ["a"]}}):
        original["cases"][0]["evaluation"] = {"method": "script_based", **field}
        path.write_text(json.dumps(original), encoding="utf-8")
        with pytest.raises(RsiBadRequest, match="declarative"):
            compete(path, cards)
        assert not script.with_suffix(".ran").exists()


@pytest.mark.parametrize(
    ("part", "field", "value"),
    [
        ("card", "dataset_id", "different"),
        ("card", "score", 0.125),
        ("card", "passed", 1),
        ("card", "total", 0),
        ("card", "errored", True),
        ("card", "cases", []),
        ("summary", "passed", False),
        ("summary", "case_id", "q"),
        ("summary", "attempts", 2),
        ("row", "session_id", "session-0-s"),
        ("row", "session_id", None),
        ("row", "case_id", "x"),
        ("row", "attempts", True),
        ("row", "error", "failure"),
        ("row", "first_error", "retry"),
        ("row", "response_text", "changed"),
        ("row", "prompt", "changed"),
        ("row", "findings", [{"code": "agent_error"}]),
        ("row", "verification", None),
        ("trace", "policy", "operations"),
        ("trace", "solver", "none"),
        ("trace", "winner", "direct"),
        ("trace", "draft", _YX),
        ("trace", "extra_calls", True),
        ("trace", "spec", None),
        ("trace", "spec", _spec(start="07:35")),
        ("trace", "reason", "extract_timeout"),
    ],
)
def test_reject_inconsistent_artifacts(tmp_path: Path, part: str, field: str, value: object) -> None:
    path, cards = _runs(tmp_path)
    card = cards[1]
    details = card.with_name("cases.jsonl")
    payload = json.loads(card.read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in details.read_text(encoding="utf-8").splitlines()]
    targets = {"card": payload, "summary": payload["cases"][0], "row": rows[0], "trace": rows[2]["verification"]}
    targets[part][field] = value
    details.write_text("".join(json.dumps(row) + "\n" for row in reversed(rows)), encoding="utf-8")
    # Preserve the binding so these cases exercise semantic checks after the digest check.
    if "cases_sha256" in payload:
        payload["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
    card.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RsiBadRequest) as caught:
        compete(path, cards)
    assert _PRIVATE not in str(caught.value)


@pytest.mark.parametrize("style", ["spaces", "keys", "escape"])
def test_same_protocol_object_is_not_an_independent_holdout(tmp_path, monkeypatch, style):
    record = {"schema": "stock_v1", "customers": ["A", "B"], "rows": ["1 K:1:10 3 4"]}
    original = json.dumps(record, separators=(",", ":"))
    copies = {
        "spaces": json.dumps(record),
        "keys": json.dumps(record, sort_keys=True, separators=(",", ":")),
        "escape": original.replace("K", r"\u004b"),
    }
    assert json.loads(copies[style]) == record
    monkeypatch.setitem(_PROMPTS, "x", original)
    monkeypatch.setitem(_RESERVE, "x", copies[style])
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
        compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)


@pytest.mark.parametrize("change", ["value", "literal", "duplicate_key", "prose"])
def test_structural_check_preserves_distinct_inputs(tmp_path, monkeypatch, change):
    record = {"schema": "stock_v1", "customers": ["A", "B"], "rows": ["1 K:1:10 3 4", "2 - 4 3"]}
    original = json.dumps(record)
    copies = {
        "value": json.dumps({**record, "customers": ["B", "A"]}, sort_keys=True),
        "literal": json.dumps(record, sort_keys=True).replace("K:", "k:"),
        "duplicate_key": original.replace("{", '{"rows":[],'),
        "prose": original + " describe the table",
    }
    monkeypatch.setitem(_PROMPTS, "x", original)
    monkeypatch.setitem(_RESERVE, "x", copies[change])
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    assert "holdout" in compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)


_STOCK_TABLE = {"schema": "stock_v1", "customers": ["A", "B"], "rows": ["1 K:3:30 3 4", "2 - 4 3"]}
_QUEUE_TABLE = {
    "schema": "queue_v1",
    "year": 2028,
    "weekdays": [1, 5],
    "windows": ["08:00-12:00"],
    "report": ["X", "Y"],
    "rows": ["Y 01-03 08:20 1 10", "X 01-03 08:10 2 30"],
}
# Simultaneous equal-priority arrivals still have a numeric tie-break in parallel_v1.
_PARALLEL_TABLE = {
    "schema": "parallel_v1",
    "stations": 2,
    "windows": ["09:00-09:04", "09:10-09:14"],
    "rows": ["17 09:00 3 4 09:04", "6 09:00 3 9 09:14", "10 09:06 2 4 09:14"],
}
_SELECTION = {
    "schema": "selection_v1",
    "capacity": [3, 5],
    "items": [["W", 2, 1, 10], ["X", 1, 2, 10]],
    "count": [1, 1],
    "tie_break": [0, 1],
}


def _compare_tables(tmp_path, monkeypatch, record, other):
    monkeypatch.setitem(_PROMPTS, "x", json.dumps(record))
    monkeypatch.setitem(_RESERVE, "x", json.dumps(other, sort_keys=True))
    dev, cards = _runs(tmp_path)
    reserve, runs = _runs(tmp_path, holdout=True)
    return compete(dev, cards, holdout_dataset=reserve, holdout_runs=runs)


@pytest.mark.parametrize(
    "record",
    [
        _STOCK_TABLE,
        {**_STOCK_TABLE, "rows": ["1 K:1:10 3 4", "2 - 4 3"]},
        _QUEUE_TABLE,
        _PARALLEL_TABLE,
        _ledger(),
        _SELECTION,
    ],
)
def test_unordered_records_are_not_a_fresh_holdout(tmp_path, monkeypatch, record):
    field = "items" if "items" in record else "rows"
    reordered = {**record, field: record[field][::-1]}
    with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
        _compare_tables(tmp_path, monkeypatch, record, reordered)


@pytest.mark.parametrize("record", [_STOCK_TABLE, _QUEUE_TABLE, _PARALLEL_TABLE, _ledger()])
def test_row_token_spacing_follows_protocol_split(tmp_path, monkeypatch, record):
    rows = [row.replace(" ", "\t\u3000") for row in record["rows"]]
    with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
        _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": rows})


@pytest.mark.parametrize(
    ("record", "field"),
    [
        (_STOCK_TABLE, "customers"),
        (_QUEUE_TABLE, "report"),
        (_PARALLEL_TABLE, "windows"),
        (_ledger(), "customer_order"),
        (_ledger(), "actions"),
        (_SELECTION, "tie_break"),
        (_SELECTION, "capacity"),
        ({**_STOCK_TABLE, "schema": "unrecognized"}, "rows"),
        ({**_STOCK_TABLE, "sort": "chronological"}, "rows"),
        ({**_STOCK_TABLE, "rows": ["1 K:3:30 3 4", "2 - 4\u200b3"]}, "rows"),
        ({**_QUEUE_TABLE, "rows": ["Y 01-03 08:20 1 10", "X 01-03 08:20 1 30"]}, "rows"),
        ({**_SELECTION, "items": [["X", True, 2, 10], ["Y", 1, 2, 10]]}, "items"),
        ({"schema": "route_v1", "matrix": [[0, 2], [1, 0]]}, "matrix"),
    ],
)
def test_ordered_fields_and_unknown_shapes_keep_array_order(tmp_path, monkeypatch, record, field):
    other = {**record, field: record[field][::-1]}
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, other)


def test_duplicate_ledger_row_count_is_preserved(tmp_path, monkeypatch):
    record = _ledger()
    rows = record["rows"]
    assert isinstance(rows, list)
    unique = list(dict.fromkeys(rows))
    assert len(unique) < len(rows)
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": unique})


def test_conflicting_ledger_versions_are_not_an_unordered_table(tmp_path, monkeypatch):
    record = _ledger()
    rows = record["rows"]
    assert isinstance(rows, list)
    rows.append("81 add ref red amy posted 9")
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": rows[::-1]})


def test_selection_dependency_direction_is_preserved(tmp_path, monkeypatch):
    record = {**_SELECTION, "requires": [["W", "X"]]}
    other = {**_SELECTION, "requires": [["X", "W"]]}
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, other)


@pytest.mark.parametrize("change", ["aligned", "header_only", "values_only"])
def test_ledger_column_names_stay_bound_to_cells(tmp_path, monkeypatch, change):
    record = _ledger()
    columns = record["columns"]
    rows = record["rows"]
    assert isinstance(columns, list) and isinstance(rows, list)
    # Both amount and version contain valid integers. Swapping only one side changes the task.
    assert columns[0] == "amount" and columns[-1] == "version"
    order = [6, 1, 2, 3, 4, 5, 0]
    other = dict(record)
    if change != "values_only":
        other["columns"] = [columns[i] for i in order]
    if change != "header_only":
        other["rows"] = ["\t".join(values[i] for i in order) for values in map(str.split, reversed(rows))]
    if change == "aligned":
        with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
            _compare_tables(tmp_path, monkeypatch, record, other)
    else:
        assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, other)


def test_preemptive_queue_uses_numeric_rank_and_minutes(tmp_path, monkeypatch):
    other = {**_QUEUE_TABLE, "rows": ["X 01-03 08:10 0002 030", "Y 01-03 08:20 01 00010"]}
    with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
        _compare_tables(tmp_path, monkeypatch, _QUEUE_TABLE, other)


@pytest.mark.parametrize("value", ["2 31", "1 30", "002 0000000030", "2.0 30", "\uff12 30"])
def test_preemptive_queue_keeps_different_or_invalid_numbers(tmp_path, monkeypatch, value):
    other = {**_QUEUE_TABLE, "rows": [f"X 01-03 08:10 {value}", "Y 01-03 08:20 1 10"]}
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, _QUEUE_TABLE, other)


def test_parallel_jobs_at_numeric_and_time_limits_still_have_a_fixed_order(tmp_path, monkeypatch):
    record = {
        "schema": "parallel_v1",
        "stations": 8,
        "windows": ["00:00-00:01", "00:01-00:02"],
        "rows": ["0 00:00 999999999 1 00:00", "999999999 00:02 0 999999999 23:59"],
    }
    with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
        _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": record["rows"][::-1]})


@pytest.mark.parametrize(
    "change",
    [
        {"stations": True},
        {"stations": 0},
        {"stations": 9},
        {"windows": ["09:00-09:05", "09:04-09:14"]},
        {"windows": ["09:00-09:00", "09:01-09:14"]},
        {"windows": ["09:00-24:00"]},
        {"windows": [f"09:{i:02}-09:{i + 1:02}" for i in range(13)]},
        {"tie_break": "input_order"},
        {"unfinished_late": True},
        {"levels": ["rush", "normal"]},
    ],
)
def test_custom_or_invalid_parallel_rules_do_not_authorize_reordering(tmp_path, monkeypatch, change):
    record = {**_PARALLEL_TABLE, **change}
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": record["rows"][::-1]})


@pytest.mark.parametrize(
    "row",
    [
        "17 09:06 2 4 09:14",
        "01 09:06 2 4 09:14",
        "10 09:06 02 4 09:14",
        "10 09:06 2 04 09:14",
        "10 09:06 2 0 09:14",
        "10 09:06 2 1000000000 09:14",
        "10 09:06 普通 4 09:14",
        "10 09:06 2 4 09:05",
        "10 09:15 2 4 09:16",
        "10 09:06 2 4 09:60",
        "10 09:06 2 4 09:14 extra",
        "10 09:06 2\u200b4 09:14",
        False,
    ],
)
def test_invalid_parallel_jobs_do_not_authorize_reordering(tmp_path, monkeypatch, row):
    rows = [*_PARALLEL_TABLE["rows"][:2], row]
    record = {**_PARALLEL_TABLE, "rows": rows}
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, record, {**record, "rows": rows[::-1]})


def test_parallel_job_numbers_stay_bound_to_durations(tmp_path, monkeypatch):
    rows = ["6 09:00 3 4 09:04", "17 09:00 3 9 09:14", "10 09:06 2 4 09:14"]
    assert "holdout" in _compare_tables(tmp_path, monkeypatch, _PARALLEL_TABLE, {**_PARALLEL_TABLE, "rows": rows})


_SELECTION_RULES = """总工时不超过6。总面积不超过5。每项最多选一次。每行依次为“代号 工时 面积 分”。
A与C互斥。选D须选B。最大化总分, 同分优先总工时最少者, 再选总面积较低者, 仍同则选升序拼接后字典序最小者。
只输出“升序代号串|总工时|总面积|总分”。
"""
_SELECTION_ROWS = ["A 3 3 6", "B 2 2 5", "C 4 2 6", "D 4 3 8"]
_SELECTION_PLAIN = _SELECTION_RULES + "\n".join(_SELECTION_ROWS)
_SELECTION_COPY = _SELECTION_RULES + "\n".join(reversed(_SELECTION_ROWS)).replace(" ", "\t")


def _selection_holdout(tmp_path, monkeypatch, first, second):
    monkeypatch.setattr(f"{__name__}._PROMPTS", {"s": first})
    monkeypatch.setattr(f"{__name__}._RESERVE", {"s": second})
    monkeypatch.setitem(_EXPECTED, "s", "BD|6|5|13")
    dev = _runs(tmp_path, ("s", "s"), policy="operations")
    held, cards = _runs(tmp_path, ("s", "s"), holdout=True, policy="operations")
    return dev, held, cards


@pytest.mark.parametrize("style", ["plain", "csv", "quoted", "markdown"])
def test_reordered_chinese_selection_uses_available_table_grammar(tmp_path, monkeypatch, style):
    lines = ["代号 工时 面积 分", *reversed(_SELECTION_ROWS)]
    if style == "markdown":
        lines.insert(1, "--- :--- ---: ---")
        body = "\n".join("| " + row.replace(" ", " | ") + " |" for row in lines)
    elif style == "plain":
        body = "\n".join(lines[1:]).replace(" ", "\t")
    elif style == "quoted":
        body = "\n".join(",".join(f'"{v}"' for v in row.split()) for row in lines)
    else:
        body = "\n".join(lines).replace(" ", ",")
    dev, held, cards = _selection_holdout(tmp_path, monkeypatch, _SELECTION_PLAIN, _SELECTION_RULES + body)
    # The original parser only recognizes whitespace tables. A newer parser
    # can also bind explicit column headers, without a second grammar here.
    trace = json.loads(cards[0].with_name("cases.jsonl").read_bytes())["verification"]
    if style == "plain" or trace["solver"] == "selection":
        with pytest.raises(RsiBadRequest, match="Overlapping holdout prompts"):
            compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=cards)
    else:
        assert trace["solver"] == "none"
        assert "holdout" in compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=cards)


@pytest.mark.parametrize(
    "other",
    [
        _SELECTION_COPY.replace("工时", "人日"),
        _SELECTION_COPY.replace("分", "收益"),
        _SELECTION_COPY.replace("A与C互斥。", ""),
        _SELECTION_COPY.replace("D须选B", "B须选D"),
        _SELECTION_COPY.replace("总面积不超过5", "总面积不超过6"),
        _SELECTION_COPY.replace("A\t3\t3", "A\t2\t3"),
        _SELECTION_COPY.replace("工时 面积", "面积 工时").replace("总工时|总面积", "总面积|总工时"),
        _SELECTION_COPY.replace("B\t2", "A\t2"),
        _SELECTION_COPY + "\n必须选第一项。",
        " " * 16_384 + _SELECTION_COPY,
    ],
)
def test_chinese_selection_preserves_units_constraints_and_numbers(tmp_path, monkeypatch, other):
    dev, held, cards = _selection_holdout(tmp_path, monkeypatch, _SELECTION_PLAIN, other)
    assert "holdout" in compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=cards)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("总工时不超过6", "总工时不超过6 0"),
        ("总工时不超过6", "选择一组首行优先项目。总工时不超过6"),
        ("A与C互斥。", "优先选择第一行。"),
    ],
)
def test_ambiguous_selection_rules_keep_their_row_order(tmp_path, monkeypatch, old, new):
    first, second = (text.replace(old, new) for text in (_SELECTION_PLAIN, _SELECTION_COPY))
    dev, held, cards = _selection_holdout(tmp_path, monkeypatch, first, second)
    assert "holdout" in compete(*dev, verified="operations", holdout_dataset=held, holdout_runs=cards)
