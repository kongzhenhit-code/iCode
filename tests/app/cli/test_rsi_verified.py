# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verified evaluation and policy competition are explicit CLI actions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    assert args.max_extra_calls_per_round is None
    assert args.verified == "all"


def test_operations_only_competition_requires_explicit_evidence_mode(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)
    dev, cards = _runs(tmp_path, policy="operations")
    held, runs = _runs(tmp_path, holdout=True, policy="operations")
    base = [
        "compete",
        "--dataset",
        str(dev),
        "--runs",
        *map(str, cards),
        "--holdout-dataset",
        str(held),
        "--holdout-runs",
        *map(str, runs),
        "--json",
    ]
    assert rsi.main(base) == 1
    assert "policy" in capsys.readouterr().err
    assert rsi.main([*base, "--verified", "operations"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["winner"] == "operations" and report["holdout"]["status"] == "confirmed"
    assert set(report["policies"]) == {"direct", "operations"}


@pytest.mark.parametrize("value", ["-1", "1.5", "invalid"])
def test_compete_rejects_invalid_call_budgets(value: str, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        rsi.main(["compete", "--dataset", "d", "--runs", "a", "b", "--max-extra-calls-per-round", value])
    assert exc.value.code == 2
    assert "non-negative integer" in capsys.readouterr().err


def test_compete_call_budget_is_opt_in_and_applies_to_holdout(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)
    dev, cards = _runs(tmp_path)
    base = ["compete", "--dataset", str(dev), "--runs", *map(str, cards)]
    assert rsi.main(base) == 0
    assert capsys.readouterr().out.strip() == "winner=all"
    assert rsi.main([*base, "--max-extra-calls-per-round", "0", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["winner"] == "operations" and report["max_extra_calls_per_round"] == 0
    assert report["policies"]["all"]["extra_calls_per_round"] == [1, 1]
    held, runs = _runs(tmp_path, ("sqrt", "sqrt"), holdout=True, blank_routes=("", "rt"))
    assert (
        rsi.main(
            [
                *base,
                "--max-extra-calls-per-round",
                "1",
                "--holdout-dataset",
                str(held),
                "--holdout-runs",
                *map(str, runs),
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert text.startswith("winner=direct\n") and "development_winner=all" in text
    assert "holdout.all.extra_calls_per_round=2,0" in text
    assert "blocked_by=extra_call_budget_exceeded" in text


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
