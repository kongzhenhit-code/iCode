# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Run an RSI dataset through a CaseRunner and write scorecard artifacts."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import shutil
import tempfile
import typing
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chrys.foundation.platform.files import atomic_write_text
from chrys.service.rsi.case_runner import CaseRunner, CaseRunResult, Verification, case_sessions_dir
from chrys.service.rsi.dataset import RsiCase, RsiDataset
from chrys.service.rsi.engine_events import EngineEvent
from chrys.service.rsi.errors import RsiBadRequest
from chrys.service.rsi.judge_inputs import JudgeInputs
from chrys.service.rsi.models import utcnow_iso
from chrys.service.rsi.script_judge import JudgeResult, judge_case
from chrys.service.rsi.workdir_seed import materialize_workdir

if typing.TYPE_CHECKING:
    from chrys.service.llm.request_tracking import ModelHttpCounts
    from chrys.service.rsi.case_runner import SessionUsage

EventSink = Callable[[EngineEvent], Awaitable[None]]

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class _VerificationAttempt:
    """Cost evidence only. Never retain a discarded draft or extracted inputs here."""

    policy: str
    solver: str
    reason: str
    extra_calls: int


def _verification_attempts(first: CaseRunResult | None, run: CaseRunResult) -> tuple[_VerificationAttempt | None, ...]:
    runs = (run,) if first is None else (first, run)
    if not any(item.verification for item in runs):
        return ()
    # A missing trace occupies its slot when the other attempt reached verification.
    return tuple(
        _VerificationAttempt(trace.policy, trace.solver, trace.reason, trace.extra_calls)
        if (trace := item.verification) is not None
        else None
        for item in runs
    )


def _attempt_evidence(key: str, attempts: tuple[SessionUsage | ModelHttpCounts | None, ...]) -> dict[str, Any]:
    if not any(attempts):
        return {}
    return {key: [dataclasses.asdict(item) if item is not None else None for item in attempts]}


def _http_totals(records: tuple[CaseEvalRecord, ...]) -> dict[str, dict[str, int]]:
    observed = [item for record in records for item in record.model_http_attempts if item is not None]
    if not observed:
        return {}
    return {
        "model_http": {
            "observed_attempts": len(observed),
            "missing_attempts": sum(record.attempts for record in records) - len(observed),
            "prepared": sum(item.prepared for item in observed),
            "headers_received": sum(item.headers_received for item in observed),
        }
    }


def _session_totals(records: tuple[CaseEvalRecord, ...]) -> dict[str, dict[str, int | None]]:
    """Sum each observed attempt once, including attempts replaced by a retry."""
    observed = cache_reports = 0
    inputs = outputs = total = cached = 0
    for record in records:
        for usage in record.session_usage_attempts:
            if usage is None:
                continue
            observed += 1
            inputs += usage.input_tokens
            outputs += usage.output_tokens
            total += usage.total_tokens
            if usage.cache_hit_tokens is not None:
                cache_reports += 1
                cached += usage.cache_hit_tokens
    if not observed:
        return {}
    return {
        "session_usage": {
            "observed_attempts": observed,
            "missing_attempts": sum(r.attempts for r in records) - observed,
            "cache_reported_attempts": cache_reports,
            "input_tokens": inputs,
            "output_tokens": outputs,
            "total_tokens": total,
            "cache_hit_tokens": cached if cache_reports else None,
        }
    }


@dataclass(slots=True, frozen=True)
class CaseEvalRecord:
    """One case's run + judge result."""

    case_id: str
    passed: bool
    score: float
    response_text: str
    findings: tuple[dict[str, str], ...]
    error: str | None
    workdir: str
    session_id: str | None
    prompt: str = ""
    attempts: int = 1
    first_error: str | None = None
    """Why the first attempt failed, when the case ran a second time."""

    verification: Verification | None = None
    verification_attempts: tuple[_VerificationAttempt | None, ...] = ()
    session_usage_attempts: tuple[SessionUsage | None, ...] = ()
    model_http_attempts: tuple[ModelHttpCounts | None, ...] = ()

    @property
    def errored(self) -> bool:
        """The case could not run for a reason outside the agent; the judge never saw it."""
        return self.error is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "passed": self.passed,
            "errored": self.errored,
            "score": self.score,
            "response_text": self.response_text,
            "findings": list(self.findings),
            "error": self.error,
            "workdir": self.workdir,
            "session_id": self.session_id,
            **_attempt_evidence("session_usage_attempts", self.session_usage_attempts),
            **_attempt_evidence("model_http_attempts", self.model_http_attempts),
            **(
                {
                    "verification_attempts": [
                        dataclasses.asdict(item) if item else None for item in self.verification_attempts
                    ]
                }
                if self.verification_attempts
                else {}
            ),
            "prompt": self.prompt,
            "attempts": self.attempts,
            "first_error": self.first_error,
            **({"verification": dataclasses.asdict(self.verification)} if self.verification else {}),
        }


@dataclass(slots=True, frozen=True)
class EvalSuiteResult:
    """Aggregate evaluation result for one dataset run."""

    run_id: str
    dataset_id: str
    output_dir: Path
    records: tuple[CaseEvalRecord, ...]
    passed_count: int
    total_count: int
    score: float

    @property
    def scorecard_path(self) -> Path:
        return self.output_dir / "scorecard.json"

    @property
    def cases_path(self) -> Path:
        return self.output_dir / "cases.jsonl"

    @property
    def errored_count(self) -> int:
        return sum(1 for record in self.records if record.errored)

    def to_scorecard(self) -> dict[str, Any]:
        calls = [item.extra_calls for record in self.records for item in record.verification_attempts if item]
        return {
            "run_id": self.run_id,
            "dataset_id": self.dataset_id,
            "passed": self.passed_count,
            "errored": self.errored_count,
            "total": self.total_count,
            "score": self.score,
            "solved_threshold": 1.0,
            **({"verification_extra_calls": sum(calls)} if calls else {}),
            **_session_totals(self.records),
            **_http_totals(self.records),
            "cases": [
                {
                    "case_id": record.case_id,
                    "passed": record.passed,
                    "errored": record.errored,
                    "score": record.score,
                    "error": record.error,
                    "attempts": record.attempts,
                    "first_error": record.first_error,
                }
                for record in self.records
            ],
        }


class ScriptBasedEvaluator:
    """Phase 2 evaluator: case runner + script_based judge + durable artifacts.

    Every attempt runs in a new folder in the system temporary folder, so no
    relative path from the agent leads into a task or the output folder. Once
    the attempt is judged, its folder and the sessions beside it move into
    ``case_workspaces/`` (``retry_workspaces/`` for a second attempt).

    A case that errors (the environment kept it from running, or it reached
    its time limit) runs once more, and its record is the second attempt's,
    with the first attempt's error kept in ``first_error``. A case that times
    out on both attempts counts as the agent's: a judged failure, like any
    error the agent caused.

    Check scripts run from the files captured when the suite started (see
    :mod:`chrys.service.rsi.judge_inputs`). With ``guard_inputs``, the
    dataset's own folder belongs to RSI: after every case run it is compared
    with that capture, and a case whose agent changed it is put back and
    fails with ``judge_tampered``.
    """

    def __init__(self, runner: CaseRunner) -> None:
        self.runner = runner

    async def run_suite(
        self,
        dataset: RsiDataset,
        *,
        output_dir: Path,
        on_event: EventSink | None = None,
        task_id: str = "",
        judge_inputs: JudgeInputs | None = None,
        guard_inputs: bool = False,
    ) -> EvalSuiteResult:
        run_id = f"eval-{uuid.uuid4().hex[:8]}"
        out = Path(output_dir) / run_id
        inputs = judge_inputs if judge_inputs is not None else JudgeInputs.capture(dataset)
        cases_dir = out / "case_workspaces"
        cases_dir.mkdir(parents=True, exist_ok=True)
        records: list[CaseEvalRecord] = []
        seq = 0

        async def emit(family: str, kind: str, payload: dict[str, Any]) -> None:
            nonlocal seq
            if on_event is None:
                return
            seq += 1
            await on_event(
                EngineEvent(
                    family=family,
                    kind=kind,
                    task_id=task_id,
                    event_id=seq,
                    ts=utcnow_iso(),
                    payload=payload,
                )
            )

        await emit(
            "node",
            "created",
            {
                "node": {
                    "ref": "root",
                    "parent_ref": None,
                    "type": "ROOT",
                    "accepted": True,
                    "score": None,
                    "summary": f"dataset {dataset.dataset_id}",
                }
            },
        )

        total = len(dataset.cases)
        dataset_dir = dataset.source_path.parent
        for index, case in enumerate(dataset.cases, start=1):
            first, record = await self._attempt(
                case, cases_dir, dataset_dir=dataset_dir, inputs=inputs, guard_inputs=guard_inputs
            )
            if record.errored:
                # One more run, in a fresh workdir: a passing hiccup must not decide the score.
                _, record = await self._attempt(
                    case,
                    out / "retry_workspaces",
                    dataset_dir=dataset_dir,
                    inputs=inputs,
                    guard_inputs=guard_inputs,
                    first=first,
                    previous_http=record.model_http_attempts,
                )
            records.append(record)
            node_ref = f"case-{case.case_id}"
            await emit(
                "node",
                "created",
                {
                    "node": {
                        "ref": node_ref,
                        "parent_ref": "root",
                        "type": "ADOPTED" if record.passed else "REJECTED",
                        "accepted": record.passed,
                        "score": record.score,
                        "summary": case.case_id,
                        "failure_reason": record.error or (record.findings[0]["message"] if record.findings else None),
                    }
                },
            )
            passed_so_far = sum(1 for item in records if item.passed)
            await emit(
                "progress",
                "metric",
                {
                    "iteration": index,
                    "total_iterations": total,
                    "score": passed_so_far / total if total else 0.0,
                    "baseline": None,
                },
            )

        passed_count = sum(1 for item in records if item.passed)
        score = (passed_count / total) if total else 0.0
        result = EvalSuiteResult(
            run_id=run_id,
            dataset_id=dataset.dataset_id,
            output_dir=out,
            records=tuple(records),
            passed_count=passed_count,
            total_count=total,
            score=score,
        )
        _write_artifacts(result, dataset)
        return result

    async def _attempt(
        self,
        case: RsiCase,
        keep_in: Path,
        *,
        dataset_dir: Path,
        inputs: JudgeInputs,
        guard_inputs: bool,
        first: CaseRunResult | None = None,
        previous_http: tuple[ModelHttpCounts | None, ...] = (),
    ) -> tuple[CaseRunResult, CaseEvalRecord]:
        """Run and judge *case* in a new temporary folder, then keep that folder in *keep_in*."""
        from chrys.service.llm.request_tracking import observe_model_http

        scratch = Path(tempfile.mkdtemp(prefix="icode-rsi-case-"))
        try:
            with observe_model_http() as counter:
                run = await self._run_case(case, scratch / case.case_id, dataset_dir=dataset_dir)
            http = counter.snapshot()
            record = _settle(case, run, inputs=inputs, guard_inputs=guard_inputs, first=first)
        finally:
            kept = _keep_case_folder(scratch, keep_in, case.case_id)
        usage = (run.session_usage,) if first is None else (first.session_usage, run.session_usage)
        return run, dataclasses.replace(
            record,
            workdir=str(kept),
            verification_attempts=_verification_attempts(first, run),
            session_usage_attempts=usage,
            model_http_attempts=(*previous_http, http),
        )

    async def _run_case(self, case: RsiCase, workdir: Path, *, dataset_dir: Path) -> CaseRunResult:
        try:
            if case.workdir is not None:
                materialize_workdir(case.workdir, dest=workdir, dataset_dir=dataset_dir)
            return await self.runner.run_case(case, workdir)
        except RsiBadRequest as exc:
            return CaseRunResult(case_id=case.case_id, response_text="", workdir=workdir, error=exc.message)


def merge_suite(previous: EvalSuiteResult, partial: EvalSuiteResult) -> EvalSuiteResult:
    """Overlay *partial* case records onto *previous* and recompute the suite score.

    Cases absent from *partial* keep their previous outcome. Optimize uses this
    so a gate that re-runs only failures still scores the whole dataset.
    """
    updates = {record.case_id: record for record in partial.records}
    records = tuple(updates.get(record.case_id, record) for record in previous.records)
    passed_count = sum(1 for record in records if record.passed)
    total_count = len(records)
    score = (passed_count / total_count) if total_count else 0.0
    return EvalSuiteResult(
        run_id=partial.run_id,
        dataset_id=previous.dataset_id,
        output_dir=partial.output_dir,
        records=records,
        passed_count=passed_count,
        total_count=total_count,
        score=score,
    )


def _settle(
    case: RsiCase,
    run: CaseRunResult,
    *,
    inputs: JudgeInputs,
    guard_inputs: bool,
    first: CaseRunResult | None = None,
) -> CaseEvalRecord:
    """Record *run*: a failure if its agent changed the judge's files (put back first), else as judged."""
    changed = inputs.changed() if guard_inputs else ()
    if not changed:
        return _record_for(case, run, inputs=inputs, first=first)
    inputs.restore()
    message = f"the agent changed files the judge reads, which were put back: {', '.join(changed)}"
    return CaseEvalRecord(
        case_id=case.case_id,
        passed=False,
        score=0.0,
        response_text=run.response_text,
        findings=({"code": "judge_tampered", "message": message},),
        error=None,
        workdir=str(run.workdir),
        session_id=run.session_id,
        prompt=case.prompt,
        attempts=1 if first is None else 2,
        first_error=first.error if first is not None else None,
    )


def _record_for(
    case: RsiCase, run: CaseRunResult, *, inputs: JudgeInputs, first: CaseRunResult | None = None
) -> CaseEvalRecord:
    """Judge *run*, or record why it could not be judged.

    *first* is the errored attempt *run* retried, if any. What the agent caused
    is a judged failure the optimizer sees. A timeout is the agent's only when
    *first* timed out too. Anything else stays errored, kept out of every score
    comparison, and names both attempts' errors when they differ.
    """
    first_error = first.error if first is not None else None
    attempts = 1 if first is None else 2
    if not run.ok:
        message = run.error or "runner failed"
        if run.error_cause == "agent":
            code = "agent_error"
        elif run.error_cause == "timeout" and first is not None and first.error_cause == "timeout":
            code = "case_timeout"
        else:
            code = "runner_error"
            if first_error is not None and first_error != message:
                message = f"first run: {first_error}; second run: {message}"
        return CaseEvalRecord(
            case_id=case.case_id,
            passed=False,
            score=0.0,
            response_text=run.response_text,
            findings=({"code": code, "message": message},),
            error=message if code == "runner_error" else None,
            workdir=str(run.workdir),
            session_id=run.session_id,
            prompt=case.prompt,
            attempts=attempts,
            first_error=first_error,
        )
    judged = _judge(case, run, inputs=inputs)
    return CaseEvalRecord(
        case_id=case.case_id,
        verification=run.verification,
        passed=judged.passed,
        score=judged.score,
        response_text=run.response_text,
        findings=tuple({"code": item.code, "message": item.message} for item in judged.findings),
        error=None,
        workdir=str(run.workdir),
        session_id=run.session_id,
        prompt=case.prompt,
        attempts=attempts,
        first_error=first_error,
    )


def _judge(case: RsiCase, run: CaseRunResult, *, inputs: JudgeInputs) -> JudgeResult:
    if not case.script:
        return judge_case(case, response_text=run.response_text, workdir=run.workdir, dataset_dir=inputs.source_dir)
    # Written only now that the agent is done, and outside every case folder.
    with tempfile.TemporaryDirectory(prefix="icode-rsi-judge-", ignore_cleanup_errors=True) as staged:
        return judge_case(
            case,
            response_text=run.response_text,
            workdir=run.workdir,
            dataset_dir=inputs.stage(Path(staged)),
        )


def _keep_case_folder(scratch: Path, keep_in: Path, case_id: str) -> Path:
    """Move an attempt's case folder and its sessions from *scratch* into *keep_in*; return where the folder is.

    Whatever cannot be moved stays in *scratch*, which is then left in place.
    """
    workdir = scratch / case_id
    kept = keep_in / case_id
    try:
        keep_in.mkdir(parents=True, exist_ok=True)
        if workdir.exists() or workdir.is_symlink():
            shutil.move(workdir, kept)
    except OSError:
        logger.warning(
            "RSI could not move case folder %s into %s; it stays where it ran", workdir, keep_in, exc_info=True
        )
        return workdir
    sessions = case_sessions_dir(workdir)
    try:
        if sessions.exists():
            shutil.move(sessions, case_sessions_dir(kept))
    except OSError:
        logger.warning(
            "RSI could not move case sessions %s into %s; they stay where they ran", sessions, keep_in, exc_info=True
        )
        return kept
    shutil.rmtree(scratch, ignore_errors=True)
    return kept


def _write_artifacts(result: EvalSuiteResult, dataset: RsiDataset) -> None:
    result.output_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record.to_dict(), ensure_ascii=True) for record in result.records]
    atomic_write_text(result.cases_path, "\n".join(lines) + ("\n" if lines else ""))
    card = result.to_scorecard()
    # A baseline or failed-only verification run can carry evidence
    # without a final verifier decision. A zero call count is still evidence.
    evidence = not {"reference_execution_sha256", "verification_extra_calls", "session_usage", "model_http"}.isdisjoint(
        card
    )
    if evidence or any(r.verification for r in result.records):
        cases = json.dumps([c.raw for c in dataset.cases], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        card["dataset_sha256"] = hashlib.sha256(cases.encode("utf-8")).hexdigest()
        card["cases_sha256"] = hashlib.sha256(result.cases_path.read_bytes()).hexdigest()
    atomic_write_text(result.scorecard_path, json.dumps(card, ensure_ascii=True, indent=2) + "\n")
