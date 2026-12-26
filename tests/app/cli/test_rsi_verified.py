# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verified evaluation and policy competition are explicit CLI actions."""

from __future__ import annotations

from pathlib import Path

from chrys.app.cli import rsi


def test_default_commands_keep_plain_evaluation() -> None:
    parser = rsi.build_parser()
    assert parser.parse_args(["eval", "--agent", "Code"]).verified is None
    assert parser.parse_args(["eval", "--agent", "Code", "--verified"]).verified == "all"
    assert parser.parse_args(["optimize", "rsi-sample", "--verified", "routes"]).verified == "routes"
    assert parser.parse_args(["install", "rsi-sample", "--verified", "operations"]).verified == "operations"
    args = parser.parse_args(["compete", "--dataset", "d", "--runs", "a", "b", "--json"])
    assert args.runs == [Path("a"), Path("b")] and args.dataset == Path("d")


def test_no_verified_stub_and_no_implicit_writes(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)
    assert rsi.main(["eval", "--dataset", "unused", "--stub", "--verified"]) == 2
    assert rsi.main(["optimize", "unknown", "--verified"]) == 2
    assert rsi.main(["install", "unknown", "--verified", "--candidate", "arbitrary"]) == 2
