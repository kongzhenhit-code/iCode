# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verified evaluation and policy competition are explicit CLI actions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from chrys.app.cli import rsi
from tests.service.rsi.test_competition import _runs


def test_default_commands_keep_plain_evaluation() -> None:
    parser = rsi.build_parser()
    assert parser.parse_args(["eval", "--agent", "Code"]).verified is None
    assert parser.parse_args(["eval", "--agent", "Code", "--verified"]).verified == "all"
    assert parser.parse_args(["optimize", "rsi-sample", "--verified", "routes"]).verified == "routes"
    assert parser.parse_args(["install", "rsi-sample", "--verified", "operations"]).verified == "operations"
    args = parser.parse_args(["compete", "--dataset", "d", "--runs", "a", "b", "--json"])
    assert args.runs == [Path("a"), Path("b")] and args.dataset == Path("d")


def test_compete_requires_a_pair_and_reports_the_locked_policy(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)
    dev, cards = _runs(tmp_path, ("s", "s"))
    held, runs = _runs(tmp_path, ("r", "r"), holdout=True)
    base = ["compete", "--dataset", str(dev), "--runs", *map(str, cards)]
    dataset = ["--holdout-dataset", str(held)]
    scores = ["--holdout-runs", *map(str, runs)]
    for option in (dataset, scores):
        assert rsi.main(base + option) == 2
        assert "--holdout-dataset and --holdout-runs together" in capsys.readouterr().err
    assert rsi.main(base + dataset + scores + ["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["winner"] == "direct" and report["development_winner"] == "operations"
    assert report["holdout"]["status"] == "rejected"
    assert rsi.main(base + dataset + scores) == 0
    assert "blocked_by=no_strict_gain_each_round" in capsys.readouterr().out


def test_no_verified_stub_and_no_implicit_writes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)
    assert rsi.main(["eval", "--dataset", "unused", "--stub", "--verified"]) == 2
    assert rsi.main(["optimize", "unknown", "--verified"]) == 2
    assert rsi.main(["install", "unknown", "--verified", "--candidate", "arbitrary"]) == 2
