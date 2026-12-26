# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verify full-suite adoption, reporting and export through the RSI commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chrys.app.cli import rsi as rsi_cli
from chrys.service.profiles.agents.loader import load_profile_from_yaml
from chrys.service.profiles.agents.schema import AgentProfile
from chrys.service.profiles.agents.serializer import save_profile
from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.dataset import RsiCase
from chrys.service.rsi.llm_optimizer import LlmOptimizer
from chrys.service.rsi.verified import VerifiedRunner
from tests.app.cli.test_rsi_optimize import _drive_cli


class _Answers:
    def __init__(self, passing: str):
        self.passing = passing

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        return CaseRunResult(case.case_id, "yes" if case.case_id in self.passing else "no", workdir)


def _optimize_and_install(tmp_path, monkeypatch, capsys, policy: str | None, passes: tuple[str, ...]):
    _drive_cli(tmp_path, monkeypatch)
    cases = [
        {
            "case_id": key,
            "prompt": f"Answer {key}",
            "evaluation": {"method": "script_based", "expect": {"response_contains": ["yes"]}},
        }
        for key in "abcde"
    ]
    source = tmp_path / "data.json"
    source.write_text(json.dumps({"dataset_id": "adoption", "cases": cases}), encoding="utf-8")
    assert rsi_cli.main(["create", "--name", "adoption", "--dataset", str(source), "--json"]) == 0
    task_id = json.loads(capsys.readouterr().out)["task_id"]
    profile = save_profile(AgentProfile(name="Test", instructions="base"), target_dir=tmp_path / "profile")
    proposals = iter(passes[1:])

    async def propose(prompt: str) -> str:
        return json.dumps({"mutations": [{"kind": "append_instructions", "text": next(proposals)}]})

    async def unexpected(prompt: str) -> str:
        pytest.fail("No route extraction expected")

    def bind(args, prepared, ctx):
        def runner(candidate: AgentProfile):
            latest = candidate.instructions.strip().splitlines()[-1]
            answers = _Answers(passes[0] if latest == "base" else latest)
            if not args.verified:
                return answers
            return VerifiedRunner(answers, unexpected, policy=args.verified, timeout=10, strict=True)

        return LlmOptimizer(propose), runner

    monkeypatch.setattr(rsi_cli, "_bind_live_optimizer", bind)
    options = ["--verified", policy] if policy else []
    command = ["optimize", task_id, "--agent", "Test", "--profile", str(profile), "--epochs", str(len(passes) - 1)]
    status = rsi_cli.main([*command, *options, "--json"])
    result = json.loads(capsys.readouterr().out)
    assert rsi_cli.main(["install", task_id, *options, "--json"]) == 0
    export = json.loads(capsys.readouterr().out)
    assert export["candidate_id"] == result["best_candidate_id"]
    assert export["score"] == result["best_score"]
    installed = load_profile_from_yaml(Path(export["export_path"]))
    return status, result, installed.instructions.strip().split()


@pytest.mark.parametrize("policy", ["all", "operations", "routes"])
def test_verified_rejects_higher_total_when_prior_passes_fail(tmp_path, monkeypatch, capsys, policy):
    status, result, exported = _optimize_and_install(tmp_path, monkeypatch, capsys, policy, ("ab", "cde"))
    assert status == 1
    assert result["best_score"] == result["baseline_score"] == 2 / 5
    (epoch,) = result["epochs"]
    assert epoch["passed"] == 3 and not epoch["adopted"] and not epoch["inconclusive"]
    assert epoch["regressed_case_ids"] == ["a", "b"]
    assert exported == ["base"]


def test_verified_protects_latest_adoption_and_continues_after_rejection(tmp_path, monkeypatch, capsys):
    status, result, exported = _optimize_and_install(tmp_path, monkeypatch, capsys, "all", ("a", "ab", "acde", "abcde"))
    assert status == 0 and result["perfect"]
    epochs = result["epochs"]
    assert [e["adopted"] for e in epochs] == [True, False, True]
    assert [e["regressed_case_ids"] for e in epochs] == [[], ["b"], []]
    assert exported == ["base", "ab", "abcde"]


def test_verified_fast_rejection_does_not_claim_prior_passes_were_checked(tmp_path, monkeypatch, capsys):
    status, result, exported = _optimize_and_install(tmp_path, monkeypatch, capsys, "all", ("ab", "a"))
    assert status == 1
    (epoch,) = result["epochs"]
    assert not epoch["adopted"] and "regressed_case_ids" not in epoch
    assert exported == ["base"]


def test_unverified_live_optimization_keeps_score_only_rule(tmp_path, monkeypatch, capsys):
    status, result, exported = _optimize_and_install(tmp_path, monkeypatch, capsys, None, ("ab", "cde"))
    assert status == 0
    (epoch,) = result["epochs"]
    assert epoch["adopted"] and "regressed_case_ids" not in epoch
    assert exported == ["base", "cde"]
