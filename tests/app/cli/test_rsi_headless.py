# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Headless RSI case runs: where their sessions go, how a failed run is reported and who caused it."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

import chrys.orchestration.engine.build.builder as builder_module
from chrys.app.cli import rsi_headless
from chrys.foundation.config.settings import Settings
from chrys.foundation.errors import ErrorKind
from chrys.foundation.events.types import Error
from chrys.foundation.models.failures import FailureFacts
from chrys.foundation.platform import get_platform
from chrys.foundation.util.git_env import isolated_git_env
from chrys.orchestration.session_host import HeadlessRunError, HeadlessRunResult
from chrys.service.llm.mock import MockChatClient, MockResponse
from chrys.service.profiles.agents.registry import AgentProfileRegistry
from chrys.service.profiles.agents.schema import AgentProfile, CompactionConfig, ToolsConfig
from chrys.service.profiles.models.registry import ModelProfileRegistry
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.case_runner import case_sessions_dir
from chrys.service.rsi.dataset import RsiCase, ScriptExpect, load_dataset
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from chrys.service.rsi.verified import VerifiedRunner
from chrys.service.session.runtime_metadata import SessionRuntimeMetadata
from tests.support.waiting import ENGINE_TURN_TIMEOUT


class _FakeEngine:
    def __init__(self) -> None:
        self.session = SimpleNamespace(runtime_meta=SessionRuntimeMetadata())

    def pin_model_profile(self) -> None:
        return None


class _FakeHost:
    created: ClassVar[list[_FakeHost]] = []
    outcome: ClassVar[HeadlessRunResult | BaseException] = HeadlessRunResult(text="done", session_id="s-1")

    def __init__(
        self,
        *,
        profile_name: str,
        settings: Any,
        loaded_settings: Any,
        model_registry: Any,
        agent_registry: Any,
        state_store: Any,
        approval_mode: Any,
        cwd: str,
        allow_user_interaction: bool,
        surface: Any,
        auto_memory_host: bool,
    ) -> None:
        del profile_name, settings, loaded_settings, model_registry, agent_registry, state_store
        del approval_mode, allow_user_interaction, surface
        self.cwd = cwd
        self.auto_memory_host = auto_memory_host
        self.engine = _FakeEngine()
        self.shut_down = False
        _FakeHost.created.append(self)

    async def run_until_final(self, message: str, *, timeout: float | None = None) -> HeadlessRunResult:
        del message, timeout
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def shutdown(self) -> None:
        self.shut_down = True
        # The runner must capture an immutable snapshot before shutdown.
        self.engine.session.runtime_meta.total_session_tokens = 999999


def _case() -> RsiCase:
    return RsiCase(case_id="c1", prompt="Do it", expect=ScriptExpect(response_contains=("ok",)), script=None)


def test_candidate_runner_uses_experimental_prompt_with_independent_identity():
    registry = AgentProfileRegistry()
    registry.load_builtins()
    candidate = registry.get_builtin_template("Code")
    candidate.instructions = "experimental instructions"
    candidate.compaction.last_words_template = "experimental compaction"
    runner = rsi_headless.build_candidate_runner_factory()(candidate)
    effective = runner.agent_registry.get(runner.agent)
    assert effective.name != candidate.name and effective.id != candidate.id
    assert effective.instructions == candidate.instructions
    assert effective.compaction.last_words_template == candidate.compaction.last_words_template
    assert runner.agent_registry.get("Code").instructions == registry.get_builtin_template("Code").instructions


@pytest.fixture
def fake_host(monkeypatch: pytest.MonkeyPatch) -> type[_FakeHost]:
    monkeypatch.setattr(_FakeHost, "created", [])
    monkeypatch.setattr(rsi_headless, "ChrysSessionHost", _FakeHost)
    return _FakeHost


@pytest.mark.asyncio
async def test_case_sessions_are_kept_beside_the_agent_folder(tmp_path: Path, fake_host: type[_FakeHost]) -> None:
    workdir = tmp_path / "case_workspaces" / "c1"
    result = await rsi_headless.HeadlessCaseRunner(agent="Code").run_case(_case(), workdir)
    assert result.ok
    assert result.response_text == "done"
    (host,) = fake_host.created
    assert host.auto_memory_host is False
    assert host.cwd == str(workdir.resolve())
    assert host.shut_down is True
    sessions = case_sessions_dir(workdir)
    assert sessions.is_dir()
    assert sessions.parent == workdir.parent
    assert list(workdir.iterdir()) == []


def _turn_failed(message: str, kind: ErrorKind) -> HeadlessRunError:
    facts = FailureFacts(kind=kind, retryable=False)
    return HeadlessRunError(Error(code="executor_error", message=message, facts=facts))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout", "raised", "error", "cause"),
    [
        (0.0, TimeoutError(), "case run timed out after 0s", "timeout"),
        (300.0, TimeoutError("lock wait timed out"), "lock wait timed out", "environment"),
        (300.0, RuntimeError("profile not found"), "profile not found", "environment"),
        (300.0, _turn_failed("upstream 503", ErrorKind.SERVER_ERROR), "upstream 503", "environment"),
        (300.0, _turn_failed("rate limited", ErrorKind.RATE_LIMITED), "rate limited", "environment"),
        (300.0, _turn_failed("bad", ErrorKind.UNKNOWN), "bad", "environment"),
        (300.0, _turn_failed("too long", ErrorKind.CONTEXT_OVERFLOW), "too long", "agent"),
        (300.0, _turn_failed("413", ErrorKind.PAYLOAD_TOO_LARGE), "413", "agent"),
        (300.0, _turn_failed("blocked", ErrorKind.CONTENT_FILTERED), "blocked", "agent"),
        (
            300.0,
            HeadlessRunError(Error(code="headless_interaction_required", message="asked: Which?")),
            "asked: Which?",
            "agent",
        ),
        (
            300.0,
            HeadlessRunError(Error(code="hook_blocked", message="blocked by hook", refused_input="prompt")),
            "blocked by hook",
            "environment",
        ),
    ],
    ids=[
        "case-timeout",
        "other-timeout",
        "host-error",
        "server-error",
        "rate-limited",
        "unknown-kind",
        "context-overflow",
        "payload-too-large",
        "content-filtered",
        "headless-question",
        "hook-blocked",
    ],
)
async def test_failed_case_run_reports_what_failed_and_who_caused_it(
    tmp_path: Path,
    fake_host: type[_FakeHost],
    monkeypatch: pytest.MonkeyPatch,
    timeout: float,
    raised: BaseException,
    error: str,
    cause: str,
) -> None:
    monkeypatch.setattr(fake_host, "outcome", raised)
    runner = rsi_headless.HeadlessCaseRunner(agent="Code", timeout=timeout)
    result = await runner.run_case(_case(), tmp_path / "case_workspaces" / "c1")
    assert (result.error, result.error_cause) == (error, cause)
    assert fake_host.created[0].shut_down is True


# What an agent's shell command does with git in the folder argv[2] names, relative to its case folder.
_AGENT_GIT = """\
import json, os, subprocess, sys
from pathlib import Path

def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)

os.chdir(sys.argv[2])
found = git("rev-parse", "--show-toplevel")
Path("agent.txt").write_text("agent", encoding="utf-8")
git("add", "-A")
git("commit", "-q", "-m", "agent")
git("reset", "-q", "--hard")
Path(sys.argv[1]).write_text(json.dumps({"found": found.returncode == 0, "toplevel": found.stdout.strip()}))
"""


def _git_out(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=isolated_git_env(None),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [".", ".."], ids=["in its case folder", "from the folder above"])
@pytest.mark.parametrize("caller", ["exports GIT_DIR and GIT_WORK_TREE", "runs inside a repository"])
async def test_agent_git_reaches_no_repository_of_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_repo_factory: Callable[[Path], Path], caller: str, where: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    user_repo = git_repo_factory(tmp_path / "user-repo")
    (user_repo / "README.md").write_text("unsaved work", encoding="utf-8")
    if caller == "runs inside a repository":
        workdir = user_repo / "rsi-out" / "case_workspaces" / "c1"
    else:
        workdir = tmp_path / "rsi-out" / "case_workspaces" / "c1"
        monkeypatch.setenv("GIT_DIR", str(user_repo / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(user_repo))
    exported = {key: os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES")}
    head = _git_out(user_repo, "rev-parse", "HEAD")

    script, report = tmp_path / "agent_git.py", tmp_path / "agent_git.json"
    script.write_text(_AGENT_GIT, encoding="utf-8")
    prefix = "& " if sys.platform == "win32" else ""
    command = f'{prefix}"{sys.executable}" "{script}" "{report}" "{where}"'
    client = MockChatClient(
        responses=[
            MockResponse(tool_calls=[(get_platform().shell.name, "c1", {"command": command, "reason": "git"})]),
            MockResponse(text="ok"),
        ]
    )

    async def create_client(_profile: Any = None, **_kwargs: Any) -> MockChatClient:
        return client

    monkeypatch.setattr(builder_module, "create_client", create_client)
    models = ModelProfileRegistry()
    models.register(ModelProfile(id="mock", name="mock", provider="mock", model_id="mock", stream=False))
    agents = AgentProfileRegistry()
    agents.register(
        AgentProfile(
            name="Probe",
            instructions="Use git.",
            tools=ToolsConfig(builtins=["shell"]),
            compaction=CompactionConfig(enabled=False),
        )
    )
    runner = rsi_headless.HeadlessCaseRunner(
        agent="Probe",
        settings=Settings(model_profile="mock"),
        model_registry=models,
        agent_registry=agents,
        timeout=ENGINE_TURN_TIMEOUT,
    )

    result = await runner.run_case(_case(), workdir)

    assert result.ok, result.error
    assert json.loads(report.read_text(encoding="utf-8")) == {"found": False, "toplevel": ""}
    assert (workdir / where / "agent.txt").is_file()
    assert _git_out(user_repo, "rev-parse", "HEAD") == head
    assert (user_repo / "README.md").read_text(encoding="utf-8") == "unsaved work"
    assert {key: os.environ.get(key) for key in exported} == exported


def _supply_usage(monkeypatch, host_type, attempts):
    remaining = iter(attempts)

    async def run(host, message, *, timeout):
        meta, outcome = next(remaining)
        host.engine.session.runtime_meta = meta
        if isinstance(outcome, BaseException):
            raise outcome
        return HeadlessRunResult(text=outcome, session_id="session")

    monkeypatch.setattr(host_type, "run_until_final", run)


@pytest.mark.parametrize(
    "outcome",
    ["ok", TimeoutError("late"), RuntimeError("failed"), _turn_failed("upstream", ErrorKind.SERVER_ERROR)],
)
async def test_snapshot_uses_session_counters_before_shutdown(tmp_path, monkeypatch, fake_host, outcome):
    meta = SessionRuntimeMetadata()
    meta.record_usage(15, input_tokens=12, output_tokens=3, cache_hit_tokens=5)
    meta.record_usage(9, input_tokens=8, output_tokens=1, local_tokens=900, use_local_context_estimate=True)
    meta.accumulate_invocation_usage(10, input_tokens=6, output_tokens=4, authoritative_total=11)
    _supply_usage(monkeypatch, fake_host, [(meta, outcome)])
    result = await rsi_headless.HeadlessCaseRunner(agent="Code", timeout=0).run_case(_case(), tmp_path / "case")
    assert result.ok is (outcome == "ok")
    assert fake_host.created[0].shut_down
    assert asdict(result.session_usage) == {
        "input_tokens": 26,
        "output_tokens": 8,
        "total_tokens": 35,
        "cache_hit_tokens": 5,
    }


async def _usage_suite(tmp_path, runner, count=1):
    path = tmp_path / "usage.json"
    cases = [
        {
            "case_id": f"job{i}",
            "prompt": "Reply in one word",
            "evaluation": {"method": "script_based", "expect": {"response_contains": ["ok"]}},
        }
        for i in range(count)
    ]
    path.write_text(json.dumps({"dataset_id": "usage", "cases": cases}), encoding="utf-8")
    suite = await ScriptBasedEvaluator(runner).run_suite(load_dataset(path), output_dir=tmp_path / "out")
    raw = suite.cases_path.read_bytes()
    card = json.loads(suite.scorecard_path.read_bytes())
    if "session_usage" in card:
        assert card["cases_sha256"] == hashlib.sha256(raw).hexdigest()
        canonical = json.dumps(cases, sort_keys=True, separators=(",", ":")).encode()
        assert card["dataset_sha256"] == hashlib.sha256(canonical).hexdigest()
    return card, list(map(json.loads, raw.splitlines()))


@pytest.mark.parametrize("observed_first", [False, True])
async def test_session_usage_keeps_missing_retry_slot_and_cache_zero(tmp_path, monkeypatch, fake_host, observed_first):
    metas = [SessionRuntimeMetadata(), SessionRuntimeMetadata()]
    metas[0 if observed_first else 1].record_usage(7, input_tokens=5, output_tokens=2, cache_hit_tokens=0)
    _supply_usage(
        monkeypatch, fake_host, [(metas[0], TimeoutError()), (metas[1], "ok"), (SessionRuntimeMetadata(), "ok")]
    )
    card, rows = await _usage_suite(tmp_path, rsi_headless.HeadlessCaseRunner(agent="Code", timeout=0), 2)
    observed = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7, "cache_hit_tokens": 0}
    assert rows[0]["session_usage_attempts"] == ([observed, None] if observed_first else [None, observed])
    assert rows[0]["attempts"] == card["passed"] == 2
    assert "verification_extra_calls" not in card
    assert card["session_usage"] == {
        **observed,
        "observed_attempts": 1,
        "missing_attempts": 2,
        "cache_reported_attempts": 1,
    }


async def test_both_failed_attempts_count_once_even_without_verification(tmp_path, monkeypatch, fake_host):
    attempts = []
    for tokens in (12, 7):
        meta = SessionRuntimeMetadata()
        meta.record_usage(tokens, input_tokens=tokens)
        attempts.append((meta, TimeoutError()))
    _supply_usage(monkeypatch, fake_host, attempts)

    async def forbidden(_: str) -> str:
        pytest.fail("No extraction on a failed draft")

    runner = VerifiedRunner(
        rsi_headless.HeadlessCaseRunner(agent="Code", timeout=0), forbidden, policy="all", timeout=5
    )
    card, [row] = await _usage_suite(tmp_path, runner)
    assert not row["passed"] and row["findings"][0]["code"] == "case_timeout"
    assert "verification_attempts" not in row
    assert [u["input_tokens"] for u in row["session_usage_attempts"]] == [12, 7]
    assert card["session_usage"] == {
        "input_tokens": 19,
        "output_tokens": 0,
        "total_tokens": 19,
        "cache_hit_tokens": None,
        "observed_attempts": 2,
        "missing_attempts": 0,
        "cache_reported_attempts": 0,
    }


async def test_no_session_observation_preserves_legacy_output(tmp_path, fake_host):
    card, [row] = await _usage_suite(tmp_path, rsi_headless.HeadlessCaseRunner(agent="Code"))
    assert "session_usage" not in card and "session_usage_attempts" not in row
    assert "cases_sha256" not in card and "dataset_sha256" not in card


@pytest.mark.parametrize("stream", [True, False])
async def test_live_session_reports_mock_provider_usage(tmp_path, monkeypatch, stream):
    # Chat Completions supplies both normalized and provider-specific cache counters.
    usage = {
        "input_token_count": 20,
        "output_token_count": 6,
        "cache_read_input_token_count": 4,
        "prompt/cached_tokens": 4,
    }
    client = MockChatClient(responses=[MockResponse(text="ok", usage_details=usage)])

    async def create_client(_profile=None, **_kwargs):
        return client

    monkeypatch.setattr(builder_module, "create_client", create_client)
    models = ModelProfileRegistry()
    models.register(ModelProfile(id="mock", name="mock", provider="mock", model_id="mock", stream=stream))
    agents = AgentProfileRegistry()
    agents.register(AgentProfile(name="Probe", instructions="Reply briefly", tools=ToolsConfig(builtins=[])))
    runner = rsi_headless.HeadlessCaseRunner(
        agent="Probe",
        settings=Settings(model_profile="mock"),
        model_registry=models,
        agent_registry=agents,
        timeout=ENGINE_TURN_TIMEOUT,
    )
    card, [row] = await _usage_suite(tmp_path, runner)
    assert row["passed"], row["error"]
    assert row["session_usage_attempts"] == [
        {"input_tokens": 20, "output_tokens": 6, "total_tokens": 26, "cache_hit_tokens": 4}
    ]
    assert card["session_usage"]["total_tokens"] == 26
