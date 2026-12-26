# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Independent direct runs can record a reference policy without running verification."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chrys.app.cli import rsi
from chrys.foundation.config.settings_store import load_settings
from chrys.service.profiles.models.registry import ModelProfileRegistry
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.competition import compete
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.execution import execution_fingerprint


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    loaded = load_settings(workdir=tmp_path, env={})
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=loaded))
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)


@pytest.mark.usefixtures("runtime")
@pytest.mark.parametrize("conflict", [["--stub"], ["--agent", "Code", "--verified"]])
def test_baseline_requires_live_direct_run(conflict, capsys):
    assert rsi.main(["eval", "--dataset", "unused", "--baseline-for", "all", *conflict]) == 2
    assert "--baseline-for" in capsys.readouterr().err


@pytest.mark.usefixtures("runtime")
@pytest.mark.parametrize("policy", ["operations", "all"])
def test_reference_matches_live_policy_without_correcting_the_draft(tmp_path, monkeypatch, capsys, policy):
    bound = ModelProfile(id="bound", name="bound", provider="mock", model_id="target")
    sessions = itertools.count()

    class Models(ModelProfileRegistry):
        def load_all(self, user_dir=None):
            self.register(ModelProfile(id="fallback", name="fallback", provider="mock", model_id="other"))
            self.register(bound)
            return 2

    class Drafts:
        async def run_case(self, case, workdir):
            return CaseRunResult(case.case_id, "0|3|4|X:3", workdir, session_id=f"session-{next(sessions)}")

    monkeypatch.setattr(rsi, "ModelProfileRegistry", Models)
    monkeypatch.setattr(rsi, "build_candidate_runner_factory", lambda **kwargs: lambda profile: Drafts())
    profile = tmp_path / "agent.yaml"
    profile.write_text("name: Subject\nmodel:\n  profile_id: bound\ninstructions: Verify.\n")
    dataset = tmp_path / "dataset.json"
    case = {
        "case_id": "stock",
        "prompt": json.dumps({"schema": "stock_v1", "customers": ["A", "B"], "rows": ["1 X:3:10 4 3"]}),
        "evaluation": {"method": "script_based", "expect": {"response_contains": ["0|4|3|X:3"]}},
    }
    dataset.write_text(json.dumps({"dataset_id": "stock", "cases": [case]}))

    monkeypatch.setattr(rsi, "build_case_runner", lambda **kwargs: Drafts())
    monkeypatch.setattr(rsi, "_load_agent_profile", lambda name: rsi.load_profile_from_yaml(profile))

    def run(*flags, timeout="60", named=False):
        subject = ["--agent", "Subject"] if named else ["--profile", str(profile)]
        args = ["eval", *subject, "--dataset", str(dataset), "-m", "fallback"]
        args += ["--out", str(tmp_path / "runs"), "--json", "--timeout", timeout, *flags]
        assert rsi.main(args) == (0 if "--verified" in flags else 1)
        result = json.loads(capsys.readouterr().out)
        path = Path(result["scorecard"])
        return path, json.loads(path.read_text()), Path(result["cases"]).read_bytes()

    _, verified, _ = run("--verified", policy)
    expected = execution_fingerprint(
        rsi.load_profile_from_yaml(profile), bound, policy=policy, timeout=60, strict=False
    )
    assert verified["execution_sha256"] == expected
    assert "baseline_for" not in verified and "reference_execution_sha256" not in verified
    _, plain, plain_raw = run()
    assert (
        not {"dataset_sha256", "cases_sha256", "execution_sha256", "baseline_for", "reference_execution_sha256"}
        & plain.keys()
    )
    assert "baseline_for" not in json.loads(plain_raw)
    first, card, raw = run("--baseline-for", policy)
    row = json.loads(raw)
    assert row["response_text"] == json.loads(plain_raw)["response_text"] == "0|3|4|X:3"
    assert card["passed"] == 0 and verified["passed"] == 1
    assert card["baseline_for"] == row["baseline_for"] == policy
    assert card["reference_execution_sha256"] == row["reference_execution_sha256"] == expected
    assert card["dataset_sha256"] == verified["dataset_sha256"]
    assert card["cases_sha256"] == hashlib.sha256(raw).hexdigest()
    for obj in (card, row):
        assert (
            not {"verification", "verification_attempts", "verification_extra_calls", "execution_sha256"} & obj.keys()
        )
    second, named, _ = run("--baseline-for", policy, named=True)
    assert named["reference_execution_sha256"] == expected
    with pytest.raises(RsiBadRequest):
        compete(dataset, [first, second])
    _, changed, _ = run("--baseline-for", policy, timeout="90")
    assert changed["reference_execution_sha256"] != expected
