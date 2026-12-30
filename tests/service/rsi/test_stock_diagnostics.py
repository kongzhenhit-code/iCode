# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Inventory attribution must distinguish balanced mistakes and replay old decisions."""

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
from chrys.service.rsi.operations_check import solve_stock
from chrys.service.rsi.verified import VerifiedRunner

_PROMPT = '{"schema":"stock_v1","customers":["A","B"],"rows":["1 C:1:4 X:4:10 Y:4:3 2 1","2 - 1 2"]}'
_ANSWER = "1|3|3|X:7,Y:3"
_SWAPPED = "1|4|2|X:7,Y:3"


@pytest.mark.parametrize(
    ("draft", "reason"),
    [
        (_ANSWER + "\r\n", "verified"),
        ("1|3|3|X:07,Y:3", "format"),
        ("1|3|3|X:7,Y:2", "stock_conservation"),
        ("9" * 5000 + "|3|3|X:7,Y:3", "stock_conservation"),
        ("1|3|3|X:" + "8" * 5000, "stock_conservation"),
        (_SWAPPED, "stock_allocation"),
        ("0|3|3|X:8,Y:3", "stock_allocation"),
        ("1|3|3|X:6,Y:4", "stock_batches"),
        ("1|3|3|Z:7,Y:3", "stock_batches"),
        ("1|3|3|Y:3,X:7", "stock_batch_order"),
        ("1|3|3|X:4,Y:3,X:3", "stock_duplicate_batch"),
    ],
    ids=[
        "crlf",
        "padding",
        "short",
        "huge-total",
        "huge-batch",
        "shares",
        "expiry",
        "balance",
        "id",
        "order",
        "repeat",
    ],
)
def test_inventory_errors_keep_the_same_correction(draft: str, reason: str) -> None:
    assert solve_stock(_PROMPT, draft) == (_ANSWER, reason)


class _Runner:
    def __init__(self, session: str) -> None:
        self.session = session

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        return CaseRunResult(case.case_id, _SWAPPED, workdir, session_id=self.session)


def _evidence(folder: Path) -> tuple[Path, list[Path]]:
    async def no_calls(prompt: str) -> str:
        pytest.fail("Local inventory verification must not contact the model")

    path = folder / "input.json"
    case = {
        "case_id": "stock",
        "prompt": _PROMPT,
        "evaluation": {"method": "script_based", "expect": {"response_contains": [_ANSWER]}},
    }
    path.write_text(json.dumps({"dataset_id": "inventory", "cases": [case]}), encoding="utf-8")
    cards = []
    for session in ("first", "second"):
        runner = VerifiedRunner(_Runner(session), no_calls, policy="all", timeout=30)
        result = asyncio.run(ScriptBasedEvaluator(runner).run_suite(load_dataset(path), output_dir=folder / "runs"))
        cards.append(result.scorecard_path)
    return path, cards


def _change(card: Path, *, version: object, reason: str) -> None:
    details = card.with_name("cases.jsonl")
    row = json.loads(details.read_bytes())
    trace = row["verification"]
    trace["reason"] = reason
    # Keep duplicate evidence consistent so these cases exercise the solver's
    # version-specific reason check even when attempt metadata is recorded.
    if "verification_attempts" in row:
        row["verification_attempts"][0]["reason"] = reason
    if version == "absent":
        trace.pop("stock_reason_version", None)
    else:
        trace["stock_reason_version"] = version
    details.write_bytes((json.dumps(row) + "\n").encode())
    data = json.loads(card.read_bytes())
    data["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
    card.write_text(json.dumps(data), encoding="utf-8")


def test_exact_legacy_replay_and_current_attribution(tmp_path: Path) -> None:
    path, cards = _evidence(tmp_path)
    for card in cards:
        trace = json.loads(card.with_name("cases.jsonl").read_bytes())["verification"]
        assert trace["stock_reason_version"] == 2
        assert trace["reason"] == "stock_allocation"
    current = compete(path, cards)
    assert current["diagnostics"]["stock.stock_allocation"]["corrected"] == 2
    for card in cards:
        _change(card, version="absent", reason="stock_conservation")
    legacy = compete(path, cards)
    assert legacy["diagnostics"]["stock.stock_conservation"]["corrected"] == 2
    assert legacy["policies"] == current["policies"]
    assert current["winner"] == legacy["winner"] == "operations"


@pytest.mark.parametrize(
    ("version", "reason"),
    [
        (2, "stock_conservation"),
        (2, "stock_batches"),
        ("absent", "stock_allocation"),
        ("absent", "verified"),
        (True, "stock_allocation"),
        (2.0, "stock_allocation"),
        (None, "stock_allocation"),
        (3, "stock_allocation"),
    ],
)
def test_inconsistent_reason_or_version_fails_after_rebinding(tmp_path: Path, version: object, reason: str) -> None:
    path, cards = _evidence(tmp_path)
    _change(cards[0], version=version, reason=reason)
    with pytest.raises(RsiBadRequest):
        compete(path, cards)
