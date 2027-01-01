# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Identify the available verifier rules even when no solver accepted a prompt."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from chrys.service.rsi.case_runner import StubCaseRunner
from chrys.service.rsi.dataset import load_dataset
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from tests.service.rsi.test_competition import _runs


def test_revision_identifies_all_decisions_but_not_direct_answers(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    for card in cards:
        verified = json.loads(card.read_bytes())
        traces = [json.loads(line)["verification"] for line in card.with_name("cases.jsonl").read_bytes().splitlines()]
        assert {t["solver"] for t in traces} == {"stock", "queue", "route", "none"}
        assert type(verified["verifier_revision"]) is int and verified["verifier_revision"] == 5
        assert all(t["verifier_revision"] == verified["verifier_revision"] for t in traces)

    direct = ScriptBasedEvaluator(StubCaseRunner())
    result = asyncio.run(direct.run_suite(load_dataset(path), output_dir=tmp_path / "direct"))
    assert "verifier_revision" not in json.loads(result.scorecard_path.read_bytes())
    assert b"verifier_revision" not in result.cases_path.read_bytes()
