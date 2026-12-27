# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Model HTTP observations follow case attempts independently of usage and judging."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from chrys.service.llm import clients
from chrys.service.llm.request_tracking import (
    ModelHttpCounts,
    RequestTracking,
    build_request_tracking_hooks,
    observe_model_http,
)
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.rsi.case_runner import CaseRunResult
from chrys.service.rsi.dataset import RsiCase, RsiDataset, load_dataset
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from chrys.service.rsi.llm_optimizer import complete_with_model_profile
from chrys.service.rsi.verified import VerifiedRunner
from tests.service.llm.test_route_extension_wire import _OPENAI_REPLY
from tests.support.mock_provider_turns import mock_provider_profile
from tests.support.waiting import wait_for


def _dataset(tmp_path: Path) -> RsiDataset:
    path = tmp_path / "dataset.json"
    check = {"method": "script_based", "expect": {"response_contains": ["ok"]}}
    case = {"case_id": "one", "prompt": "车程 窗口\n0 1\n2 0", "evaluation": check}
    path.write_text(json.dumps({"dataset_id": "local", "cases": [case]}), encoding="utf-8")
    return load_dataset(path)


class _Attempts:
    def __init__(self, *outcomes: str) -> None:
        self.outcomes = iter(outcomes)

    async def run_case(self, case: RsiCase, workdir: Path) -> CaseRunResult:
        outcome = next(self.outcomes)

        def handle(request: httpx.Request) -> httpx.Response:
            if outcome == "timeout":
                raise httpx.ReadTimeout("offline", request=request)
            return httpx.Response(200, headers={"x-request-id": "private-id"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), event_hooks=build_request_tracking_hooks()
        ) as client:
            # HTTP outside a model acquisition must not enter the counts, even with these hooks.
            if outcome == "missing":
                await client.get("https://other.example")
                return CaseRunResult(case.case_id, "", workdir, error="unavailable")
            try:
                with RequestTracking().scope():
                    await client.post("https://model.example")
            except httpx.ReadTimeout:
                return CaseRunResult(case.case_id, "", workdir, error="timed out", error_cause="timeout")
        return CaseRunResult(case.case_id, "ok", workdir)


_TIMEOUT = {"prepared": 1, "headers_received": 0}
_OK = {"prepared": 1, "headers_received": 1}


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        (("timeout", "ok"), [_TIMEOUT, _OK]),
        (("timeout", "timeout"), [_TIMEOUT, _TIMEOUT]),
        (("missing", "ok"), [None, _OK]),
        (("timeout", "missing"), [_TIMEOUT, None]),
        (("missing", "missing"), []),
    ],
)
async def test_case_retries_keep_missing_positions(tmp_path: Path, outcomes: tuple[str, str], expected: list) -> None:
    result = await ScriptBasedEvaluator(_Attempts(*outcomes)).run_suite(_dataset(tmp_path), output_dir=tmp_path)
    raw = result.cases_path.read_bytes()
    row = json.loads(raw)
    card = json.loads(result.scorecard_path.read_bytes())
    assert row["attempts"] == 2
    assert row["passed"] is (outcomes[-1] == "ok")
    assert "session_usage" not in card
    assert b"private-id" not in raw and b"model.example" not in raw
    if not expected:
        assert "model_http_attempts" not in row
        assert "model_http" not in card
        assert "cases_sha256" not in card
        return
    assert row["model_http_attempts"] == expected
    assert card["model_http"] == {
        "observed_attempts": 2 - outcomes.count("missing"),
        "missing_attempts": outcomes.count("missing"),
        "prepared": 2 - outcomes.count("missing"),
        "headers_received": outcomes.count("ok"),
    }
    assert card["cases_sha256"] == hashlib.sha256(raw).hexdigest()
    assert "dataset_sha256" in card


async def test_sdk_retry_inside_extraction_shares_the_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests = 0
    original = clients._build_profile_http_client

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(503, headers={"retry-after-ms": "1"}, json={"error": {"message": "busy"}})
        return httpx.Response(200, json=_OPENAI_REPLY)

    def build(
        profile: ModelProfile,
        timeout: httpx.Timeout,
        *,
        raw_http_log_path: Path | None = None,
        session_id: str | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return original(
            profile,
            timeout,
            raw_http_log_path=raw_http_log_path,
            session_id=session_id,
            auth=auth,
            transport=httpx.MockTransport(handle),
        )

    monkeypatch.setattr(clients, "_build_profile_http_client", build)
    profile = mock_provider_profile("openai", stream=False, http_max_retries=1)

    async def extract(prompt: str) -> str:
        return await complete_with_model_profile(profile, prompt)

    runner = VerifiedRunner(_Attempts("ok"), extract, policy="routes", timeout=30)
    result = await ScriptBasedEvaluator(runner).run_suite(_dataset(tmp_path), output_dir=tmp_path)
    row = json.loads(result.cases_path.read_bytes())
    assert requests == 2
    assert row["attempts"] == 1
    assert row["model_http_attempts"] == [{"prepared": 3, "headers_received": 3}]
    assert result.to_scorecard()["verification_extra_calls"] == 1


async def test_cancelled_request_does_not_contaminate_other_scopes() -> None:
    arrived = asyncio.Event()
    release = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/block":
            arrived.set()
            await release.wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(
        event_hooks=build_request_tracking_hooks(),
        transport=httpx.MockTransport(handle),
        base_url="https://model.example",
    ) as client:

        async def request(path: str) -> None:
            with RequestTracking().scope():
                await client.post(path)

        async def cancelled() -> None:
            with observe_model_http() as counter:
                try:
                    await request("/block")
                finally:
                    assert counter.snapshot() == ModelHttpCounts(1, 0)

        with observe_model_http() as outer:
            task = asyncio.create_task(cancelled())
            try:
                await wait_for(lambda: arrived.is_set() or task.done(), description="request reached transport")
                assert arrived.is_set()
                await asyncio.gather(request("/one"), request("/two"))
            finally:
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert outer.snapshot() == ModelHttpCounts(2, 2)
        await request("/outside")
        assert outer.snapshot() == ModelHttpCounts(2, 2)


@pytest.mark.parametrize("timeout", [False, True])
async def test_late_headers_count_without_overwriting_the_latest_provider_id(timeout: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    hooks = build_request_tracking_hooks()
    tracking = RequestTracking()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/first":
            started.set()
            await release.wait()
            return httpx.Response(200, headers={"x-request-id": "first"})
        if request.url.path == "/second":
            return httpx.Response(307, headers={"location": "/target"})
        if timeout:
            raise httpx.ReadTimeout("offline", request=request)
        return httpx.Response(200, headers={"x-request-id": "target"})

    async with httpx.AsyncClient(
        event_hooks=hooks,
        transport=httpx.MockTransport(respond),
        base_url="https://model.example",
        follow_redirects=True,
    ) as client:
        with observe_model_http() as counts, tracking.scope():
            task = asyncio.create_task(client.post("/first"))
            try:
                await wait_for(lambda: started.is_set() or task.done(), description="first request reached transport")
                assert started.is_set()
                if timeout:
                    with pytest.raises(httpx.ReadTimeout):
                        await client.post("/second")
                else:
                    await client.post("/second")
            finally:
                release.set()
                first = await task
            assert counts.snapshot() == ModelHttpCounts(3, 2 if timeout else 3)
            assert tracking.provider_request_id == (None if timeout else "target")
            # Reobserving the same response must not increment either scope.
            with observe_model_http() as other:
                await hooks["response"][0](first)
            assert other.snapshot() is None
            assert counts.snapshot() == ModelHttpCounts(3, 2 if timeout else 3)


async def test_copied_extensions_do_not_carry_counts_to_an_untracked_request() -> None:
    hooks = build_request_tracking_hooks()
    original = httpx.Request("POST", "https://model.example")
    with observe_model_http() as counts:
        with RequestTracking().scope():
            await hooks["request"][0](original)
        followup = httpx.Request("GET", "https://other.example", extensions=original.extensions.copy())
        await hooks["request"][0](followup)
        await hooks["response"][0](httpx.Response(200, request=followup))
        assert counts.snapshot() == ModelHttpCounts(1, 0)
