# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Headless ``chrys rsi`` commands — RSI task control, eval, optimize, install."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chrys.app.cli import headless
from chrys.app.cli.rsi_headless import build_candidate_runner_factory, build_case_runner
from chrys.foundation.branding import APP_COMMAND, APP_DISPLAY_NAME
from chrys.foundation.config.spec import Source
from chrys.foundation.platform.files import surrogate_safe_text
from chrys.foundation.platform.signals import hangup_as_interrupt
from chrys.service.profiles.agents.loader import AgentProfileLoadError, load_profile_from_yaml
from chrys.service.profiles.agents.registry import AgentProfileRegistry
from chrys.service.profiles.agents.schema import AgentProfile
from chrys.service.profiles.models.registry import ModelProfileRegistry
from chrys.service.profiles.models.resolver import (
    format_available_profile_labels,
    loaded_with_active_model_profile,
    resolve_active_profile,
    resolve_for_agent,
    resolve_profile_selector,
)
from chrys.service.profiles.models.schema import ModelProfile, is_model_profile_selectable
from chrys.service.rsi import RsiError, RsiServiceContext, build_rsi_service_context, validate_dataset_file
from chrys.service.rsi.case_runner import CaseRunner
from chrys.service.rsi.llm_optimizer import LlmOptimizer, complete_with_model_profile
from chrys.service.rsi.verified import POLICIES, VerifiedRunner
from chrys.service.rsi.workdir_seed import enclosing_git_work_tree


def _write_stderr(message: str) -> None:
    sys.stderr.write(f"{surrogate_safe_text(message)}\n")


def _write_stdout(message: str) -> None:
    sys.stdout.write(f"{surrogate_safe_text(message)}\n")


def _add_help(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-h", "--help", action="help", default=argparse.SUPPRESS, help="Show this help message and exit"
    )


def _extra_call_budget(value: str) -> int:
    if not value.isdecimal():
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return int(value)


def _model_http_budget(value: str) -> int:
    number = int(value) if value.isdecimal() else 0
    if not number:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _add_http_budget(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-model-http-per-case",
        type=_model_http_budget,
        metavar="N",
        help="Reject the offline report if any case lacks model HTTP evidence or prepared more than N requests. "
        "N must be positive. Live requests are unaffected.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the ``chrys rsi`` parser."""
    parser = argparse.ArgumentParser(
        prog=f"{APP_COMMAND} rsi",
        description=(
            f"Experimental RSI (recursive self-improvement) for {APP_DISPLAY_NAME}. "
            "Tasks live under <config_dir>/rsi/tasks/. "
            "Phases 1-3: mock train, script_based eval, gated profile/skills optimize "
            "(stub by default; --agent runs live eval and an LLM proposer)."
        ),
        add_help=False,
    )
    _add_help(parser)
    commands = parser.add_subparsers(dest="command", metavar="command", required=True)

    create = commands.add_parser("create", help="Create a PROFILE RSI task", add_help=False)
    _add_help(create)
    create.add_argument("--name", required=True, help="Task display name")
    create.add_argument(
        "--max-iterations",
        type=int,
        default=2,
        metavar="N",
        help="Mock epoch count for rsi start (default: 2)",
    )
    create.add_argument("--instruction", default=None, help="Optional optimization instruction")
    create.add_argument(
        "--dataset",
        metavar="PATH",
        default=None,
        help="Optional chrys-rsi.dataset.v1 JSON to copy into the task input/",
    )
    create.add_argument("--json", action="store_true", help="Emit JSON")

    list_parser = commands.add_parser("list", help="List RSI tasks", add_help=False)
    _add_help(list_parser)
    list_parser.add_argument("--json", action="store_true", help="Emit JSON")

    get_parser = commands.add_parser("get", help="Show one RSI task", add_help=False)
    _add_help(get_parser)
    get_parser.add_argument("task_id", help="Task id (rsi-…)")
    get_parser.add_argument("--json", action="store_true", help="Emit JSON")

    start = commands.add_parser("start", help="Queue and run a task with the mock provider", add_help=False)
    _add_help(start)
    start.add_argument("task_id", help="Task id (rsi-…)")
    start.add_argument("--json", action="store_true", help="Emit JSON")

    tree = commands.add_parser("tree", help="Show the evolution tree projection", add_help=False)
    _add_help(tree)
    tree.add_argument("task_id", help="Task id (rsi-…)")
    tree.add_argument("--json", action="store_true", help="Emit JSON")

    delete = commands.add_parser("delete", help="Delete a terminal or CREATED task", add_help=False)
    _add_help(delete)
    delete.add_argument("task_id", help="Task id (rsi-…)")

    dataset = commands.add_parser("dataset", help="Dataset helpers", add_help=False)
    _add_help(dataset)
    dataset_commands = dataset.add_subparsers(dest="dataset_command", metavar="command", required=True)
    validate = dataset_commands.add_parser("validate", help="Validate a dataset JSON file", add_help=False)
    _add_help(validate)
    validate.add_argument("path", help="Path to dataset JSON")
    validate.add_argument("--json", action="store_true", help="Emit JSON")

    eval_parser = commands.add_parser(
        "eval",
        help="Run script_based evaluation over a dataset (or a task's attached dataset)",
        add_help=False,
    )
    _add_help(eval_parser)
    eval_parser.add_argument("--dataset", metavar="PATH", default=None, help="Dataset JSON path")
    eval_parser.add_argument("--task", metavar="ID", default=None, help="Use the dataset attached to this task")
    eval_parser.add_argument(
        "--stub",
        action="store_true",
        help="Use case fixtures instead of a live agent (required unless --agent is set)",
    )
    eval_parser.add_argument("-a", "--agent", default=None, help="Agent profile for live headless case runs")
    eval_parser.add_argument(
        "--profile",
        metavar="PATH",
        default=None,
        help="Live-run this agent profile YAML instead of --agent (e.g. an exported candidate)",
    )
    eval_parser.add_argument("-m", "--model", default=None, help="Optional model profile for live runs")
    eval_parser.add_argument(
        "--out",
        metavar="DIR",
        default=None,
        help="Output directory for scorecard artifacts (default: task run/evaluations or <tasks>/_evals)",
    )
    eval_parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        metavar="SECONDS",
        help="Per-case headless timeout (default: 300)",
    )
    eval_parser.add_argument("--json", action="store_true", help="Emit JSON")

    optimize = commands.add_parser(
        "optimize",
        help="Gate profile/skills mutations on the task dataset (stub by default)",
        add_help=False,
    )
    _add_help(optimize)
    optimize.add_argument("task_id", help="Task id with an attached dataset")
    optimize.add_argument(
        "--epochs",
        type=int,
        default=None,
        metavar="N",
        help="Max optimize epochs (default: task max_iterations)",
    )
    optimize.add_argument(
        "--profile",
        metavar="PATH",
        default=None,
        help="Optional base agent profile YAML (default: --agent, else empty RsiCandidate)",
    )
    optimize.add_argument(
        "-a",
        "--agent",
        default=None,
        help="Live-eval each candidate (approval bypass). Names the base profile unless --profile is set",
    )
    optimize.add_argument(
        "-m",
        "--model",
        default=None,
        help="Model profile for live case runs (default: the active profile)",
    )
    optimize.add_argument(
        "--optimizer-model",
        default=None,
        metavar="PROFILE",
        help="Model profile that proposes mutations (default with --agent: the case-run model)",
    )
    optimize.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        metavar="SECONDS",
        help="Per-case headless timeout when --agent is set (default: 300)",
    )
    optimize.add_argument("--json", action="store_true", help="Emit JSON")

    for command in (eval_parser, optimize):
        command.add_argument(
            "--verified",
            nargs="?",
            const="all",
            choices=POLICIES,
            help="Check supported live answers before grading (may make one extra model call per route)",
        )

    compare = commands.add_parser(
        "compare", help="Compare verified answers with independent direct runs and their own drafts", add_help=False
    )
    _add_help(compare)
    _add_http_budget(compare)
    compare.add_argument("--dataset", required=True, type=Path)
    compare.add_argument(
        "--baseline-runs",
        required=True,
        type=Path,
        nargs="+",
        action="extend",
        help="Ordered direct reference scorecards",
    )
    compare.add_argument(
        "--verified-runs", required=True, type=Path, nargs="+", action="extend", help="Ordered verified scorecards"
    )
    compare.add_argument("--json", action="store_true", help="Emit JSON")

    race = commands.add_parser(
        "compete", help="Rank verification policies on repeated verified evaluations", add_help=False
    )
    _add_help(race)
    _add_http_budget(race)
    race.add_argument("--dataset", required=True, type=Path)
    race.add_argument(
        "--runs", required=True, type=Path, nargs="+", action="extend", help="Full scorecards from verified evaluations"
    )
    race.add_argument(
        "--verified",
        choices=("all", "operations"),
        default="all",
        help="Policy used to collect every run. Operations evidence compares only direct and operations.",
    )
    race.add_argument("--holdout-dataset", type=Path, help="Independent dataset for confirming the selected policy")
    race.add_argument(
        "--holdout-runs",
        type=Path,
        nargs="+",
        action="extend",
        help="At least two complete holdout scorecards with the same policy",
    )
    race.add_argument(
        "--max-extra-calls-per-round",
        type=_extra_call_budget,
        metavar="N",
        help="Exclude policies exceeding N extra verification calls in any round of offline replay. "
        "Live evaluation requests are unaffected.",
    )
    race.add_argument("--json", action="store_true", help="Emit JSON")

    install = commands.add_parser(
        "install",
        help="Export the best gated candidate YAML (never auto-writes user agents)",
        add_help=False,
    )
    _add_help(install)
    install.add_argument(
        "--verified",
        nargs="?",
        const="all",
        choices=POLICIES,
        help="Export from a verified run (YAML alone does not enable execution checks)",
    )
    install.add_argument("task_id", help="Task id that has been optimized")
    install.add_argument(
        "--out",
        metavar="PATH",
        default=None,
        help="Explicit export path (default: <task>/export/<name>.yaml)",
    )
    install.add_argument(
        "--user",
        action="store_true",
        help="Also require --user-dir; write into that agents directory (opt-in)",
    )
    install.add_argument(
        "--user-dir",
        metavar="DIR",
        default=None,
        help="User agents directory when --user is set (explicit; no default)",
    )
    install.add_argument(
        "--candidate",
        metavar="ID",
        default=None,
        help="Export a specific candidate id instead of best.json",
    )
    install.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing export destination",
    )
    install.add_argument("--json", action="store_true", help="Emit JSON")

    return parser


def _prepare_runtime() -> headless.PreparedRuntime:
    prepared = headless.prepare_runtime()
    headless.write_pending_warnings(prepared, as_json=False)
    return prepared


def _emit(payload: object, *, as_json: bool, lines: list[str] | None = None) -> None:
    if as_json:
        _write_stdout(json.dumps(payload, ensure_ascii=True, indent=2))
        return
    if lines is not None:
        for line in lines:
            _write_stdout(line)
        return
    _write_stdout(str(payload))


def _expanded_path(value: str | None) -> Path | None:
    if value is None or not str(value).strip():
        return None
    return Path(value).expanduser()


def _omission_lines(name: str, stats: dict[str, Any]) -> list[str]:
    lines = [f"{name}.{key}={stats[key]}" for key in ("exact_prompts", "groups") if key in stats]
    if not stats["omissions"]:
        return [*lines, f"{name}=insufficient_cases"]
    lines.append(f"{name}.omissions={stats['omissions']}")
    for mode in ("independent", "paired"):
        for key, value in stats[mode].items():
            lines.append(f"{name}.{mode}.{key}={str(value).lower()}")
    return lines


def _usage_lines(name: str, usage: dict[str, list[dict[str, int | None]]]) -> list[str]:
    lines = []
    for group, rounds in usage.items():
        for key in rounds[0]:
            values = ("unknown" if item[key] is None else str(item[key]) for item in rounds)
            lines.append(f"{name}.{group}.{key}={','.join(values)}")
    return lines


def _http_budget_lines(report: dict[str, Any]) -> list[str]:
    return [f"{key}={report[key]}" for key in ("max_model_http_per_case", "peak_model_http_per_case") if key in report]


def _get_detail_lines(detail: dict[str, object]) -> list[str]:
    config = detail.get("config")
    config_dict = config if isinstance(config, dict) else {}
    lines = [
        f"task_id={detail['task_id']}",
        f"name={detail['name']}",
        f"status={detail['status']}",
        f"scenario={detail['scenario']}",
        f"max_iterations={config_dict.get('max_iterations')}",
        f"input_file={config_dict.get('input_file')}",
    ]
    lines.extend(
        f"{key}={config_dict[key]}"
        for key in sorted(config_dict)
        if str(key).startswith(("last_eval_", "last_optimize_"))
    )
    return lines


def _gain_lines(report: dict[str, Any]) -> list[str]:
    lines = []
    for name in ("independent", "paired"):
        stats = report[name]
        lines.append(f"{name}.gain_per_round={','.join(map(str, stats['gain_per_round']))}")
        lines.append(f"{name}.regressed={len(stats['regressed'])}")
        lines.append(f"{name}.strict_gain={str(stats['strict_gain']).lower()}")
        lines.extend(f"{name}.reliability.{move}={len(ids)}" for move, ids in stats["reliability"].items())
    return lines


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``chrys rsi`` / ``icode rsi``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    prepared = _prepare_runtime()
    ctx = build_rsi_service_context()
    try:
        with hangup_as_interrupt():
            return _dispatch(args, ctx, prepared, parser)
    except KeyboardInterrupt:
        _write_stderr("Interrupted")
        return 130
    except RsiError as exc:
        _write_stderr(f"Error: [{exc.code}] {exc.message}")
        return 1
    except AgentProfileLoadError as exc:
        _write_stderr(f"Error: {exc}")
        return 1
    except OSError as exc:
        _write_stderr(f"Error: {exc}")
        return 1
    except ValueError as exc:
        _write_stderr(f"Error: {exc}")
        return 1


def _dispatch(args: argparse.Namespace, ctx: RsiServiceContext, prepared: headless.PreparedRuntime, parser) -> int:
    if args.command == "create":
        result = ctx.create_task(
            name=args.name,
            max_iterations=args.max_iterations,
            optimization_instruction=args.instruction,
            dataset_path=_expanded_path(args.dataset),
        )
        _emit(
            result,
            as_json=args.json,
            lines=[f"{result['task_id']}\t{result['status']}"],
        )
        return 0
    if args.command == "list":
        tasks = ctx.list_tasks()
        _emit(
            tasks,
            as_json=args.json,
            lines=[f"{item['task_id']}\t{item['status']}\t{item['scenario']}\t{item['name']}" for item in tasks]
            or ["(no RSI tasks)"],
        )
        return 0
    if args.command == "get":
        detail = ctx.get_task(args.task_id)
        _emit(
            detail,
            as_json=args.json,
            lines=_get_detail_lines(detail),
        )
        return 0
    if args.command == "start":
        return asyncio.run(_start(ctx, args.task_id, as_json=args.json))
    if args.command == "tree":
        tree_payload = ctx.get_tree(args.task_id)
        nodes = tree_payload.get("nodes") or []
        _emit(
            tree_payload,
            as_json=args.json,
            lines=[
                f"{node.get('node_id')}\t{node.get('type')}\tscore={node.get('score')}\t{node.get('description') or ''}"
                for node in nodes
            ]
            or ["(empty tree)"],
        )
        return 0
    if args.command == "delete":
        ctx.delete_task(args.task_id)
        _write_stdout(f"deleted {args.task_id}")
        return 0
    if args.command == "dataset" and args.dataset_command == "validate":
        result = validate_dataset_file(str(Path(args.path).expanduser()))
        _emit(
            result,
            as_json=args.json,
            lines=(
                [f"valid={result['valid']}", f"sample_count={result['sample_count']}"]
                if result["valid"]
                else ["valid=false", *(f"{err['code']}: {err['reason']}" for err in result["errors"])]
            ),
        )
        return 0 if result["valid"] else 1
    if args.command == "compare":
        from chrys.service.rsi.competition import compare_runs

        report = compare_runs(
            args.dataset, args.baseline_runs, args.verified_runs, max_model_http_per_case=args.max_model_http_per_case
        )
        lines = [f"policy={report['policy']}", f"rounds={report['rounds']}"]
        lines.extend(
            f"{name}={report[name]['passed']}/{report[name]['total']}" for name in ("baseline", "draft", "verified")
        )
        lines.extend(_gain_lines(report))
        coverage = report["verification"]
        checked = sum(coverage["checked_per_round"])
        lines.append(f"verification.checked={checked}/{report['verified']['total']}")
        lines.append(f"verification.changed={sum(coverage['changed_per_round'])}")
        lines.append(f"verification.corrected={coverage['corrected']}")
        lines.append(f"verification.introduced={coverage['introduced']}")
        for key, value in report["pairing_sensitivity"].items():
            lines.append(f"pairing_sensitivity.{key}={str(value).lower()}")
        for name in ("leave_one_out", "protocol_leave_one_out"):
            if name in report:
                lines.extend(_omission_lines(name, report[name]))
        for key, values in report["attribution"].items():
            lines.append(f"attribution.{key}={','.join(map(str, values)) or 'none'}")
        lines.append(f"extra_calls_per_round={','.join(map(str, report['extra_calls_per_round']))}")
        lines.extend(_usage_lines("session_usage", report.get("session_usage", {})))
        lines.extend(_usage_lines("model_http", report.get("model_http", {})))
        lines.extend(_http_budget_lines(report))
        _emit(report, as_json=args.json, lines=lines)
        return 0
    if args.command == "compete":
        from chrys.service.rsi.competition import compete

        if (args.holdout_dataset is None) != (args.holdout_runs is None):
            _write_stderr("Error: pass --holdout-dataset and --holdout-runs together")
            return 2
        decision = compete(
            args.dataset,
            args.runs,
            holdout_dataset=args.holdout_dataset,
            holdout_runs=args.holdout_runs,
            max_extra_calls_per_round=args.max_extra_calls_per_round,
            max_model_http_per_case=args.max_model_http_per_case,
            verified=args.verified,
        )
        lines = [f"winner={decision['winner']}"]
        if "holdout" in decision:
            held = decision["holdout"]
            lines.extend([f"development_winner={decision['development_winner']}", f"holdout={held['status']}"])
            if held["blocked_by"]:
                lines.append(f"blocked_by={','.join(held['blocked_by'])}")
        if args.max_extra_calls_per_round is not None:
            lines.append(f"max_extra_calls_per_round={args.max_extra_calls_per_round}")
            for group, report in (("development", decision), ("holdout", decision.get("holdout", {}))):
                for name, stats in report.get("policies", {}).items():
                    calls = ",".join(map(str, stats["extra_calls_per_round"]))
                    lines.append(f"{group}.{name}.extra_calls_per_round={calls}")
                    if stats["blocked_by"]:
                        lines.append(f"{group}.{name}.blocked_by={','.join(stats['blocked_by'])}")
        lines.extend(_http_budget_lines(decision))
        _emit(decision, as_json=args.json, lines=lines)
        return 0
    if args.command == "eval":
        return asyncio.run(_eval(ctx, args, prepared))
    if args.command == "optimize":
        return asyncio.run(_optimize(ctx, args, prepared))
    if args.command == "install":
        return _install(ctx, args)
    _write_stderr(f"Error: unknown command {args.command!r}")
    return 2


async def _start(ctx: RsiServiceContext, task_id: str, *, as_json: bool) -> int:
    result = {"task_id": task_id, "status": await ctx.run_mock(task_id)}
    _emit(
        result,
        as_json=as_json,
        lines=[f"{result['task_id']}\t{result['status']}"],
    )
    return 0


async def _eval(ctx: RsiServiceContext, args: argparse.Namespace, prepared: headless.PreparedRuntime) -> int:
    if bool(args.dataset) == bool(args.task):
        _write_stderr("Error: provide exactly one of --dataset or --task")
        return 2
    if args.profile and (args.agent or args.stub):
        _write_stderr("Error: --profile runs that profile live; pass it without --agent or --stub")
        return 2
    if not args.stub and not args.agent and not args.profile:
        _write_stderr("Error: live evaluation requires --agent or --profile (or pass --stub)")
        return 2
    candidate: AgentProfile | None = None
    if args.profile:
        profile_path = _expanded_path(args.profile)
        if profile_path is None:
            _write_stderr("Error: --profile path is empty")
            return 2
        candidate = load_profile_from_yaml(profile_path)

    loaded = prepared.loaded
    model_registry = None
    if args.model and not args.stub:
        registry = ModelProfileRegistry()
        registry.load_all()
        profile = resolve_profile_selector(registry, args.model)
        if profile is None:
            available = format_available_profile_labels(registry)
            message = f"Model profile not found: {args.model}"
            if available:
                message = f"{message}. Available model profiles: {available}"
            _write_stderr(f"Error: {message}")
            return 1
        loaded = loaded_with_active_model_profile(loaded, profile, Source.CLI)
        model_registry = registry

    if candidate is not None:
        runner = build_candidate_runner_factory(
            loaded_settings=loaded,
            model_registry=model_registry,
            timeout=args.timeout,
        )(candidate)
    else:
        runner = build_case_runner(
            stub=bool(args.stub),
            agent=args.agent,
            loaded_settings=None if args.stub else loaded,
            model_registry=model_registry,
            timeout=args.timeout,
        )
    if args.verified:
        if args.stub:
            _write_stderr("Error: --verified requires a live agent")
            return 2
        extractor = None
        if args.verified != "operations":
            registry = model_registry
            if registry is None:
                registry = ModelProfileRegistry()
                registry.load_all()
            subject = candidate or _load_agent_profile(args.agent)
            if subject is None:
                _write_stderr("Error: no subject profile for verification")
                return 1
            extractor = resolve_for_agent(registry, loaded.settings, subject)
            if not is_model_profile_selectable(extractor):
                _write_stderr("Error: no selectable model for verification")
                return 1
        runner = _verified_runner(runner, extractor, args.verified, args.timeout)
    out_dir = _expanded_path(args.out)
    if out_dir is not None:
        enclosing = enclosing_git_work_tree(out_dir)
        if enclosing is not None:
            _write_stderr(
                f"Error: --out {out_dir} is inside the git repository {enclosing}; "
                "choose a directory outside any git repository"
            )
            return 2
    if args.task:
        result = await ctx.evaluate_task(args.task, runner=runner, output_dir=out_dir)
    else:
        dataset_path = _expanded_path(args.dataset)
        if dataset_path is None:
            _write_stderr("Error: --dataset is required")
            return 2
        result = await ctx.evaluate_dataset(dataset_path, runner=runner, output_dir=out_dir)

    payload = {
        "run_id": result.run_id,
        "dataset_id": result.dataset_id,
        "passed": result.passed_count,
        "total": result.total_count,
        "errored": result.errored_count,
        "score": result.score,
        "scorecard": str(result.scorecard_path),
        "cases": str(result.cases_path),
    }
    _emit(
        payload,
        as_json=args.json,
        lines=[
            f"run_id={result.run_id}",
            f"dataset_id={result.dataset_id}",
            f"passed={result.passed_count}/{result.total_count}",
            f"errored={result.errored_count}",
            f"score={result.score}",
            f"scorecard={result.scorecard_path}",
        ],
    )
    return 0 if result.passed_count == result.total_count else 1


async def _optimize(ctx: RsiServiceContext, args: argparse.Namespace, prepared: headless.PreparedRuntime) -> int:
    base: AgentProfile | None = None
    if args.profile:
        profile_path = _expanded_path(args.profile)
        if profile_path is None:
            _write_stderr("Error: --profile path is empty")
            return 2
        base = load_profile_from_yaml(profile_path)
    elif args.agent:
        base = _load_agent_profile(args.agent)
        if base is None:
            _write_stderr(f"Error: agent profile not found: {args.agent}")
            return 1

    if args.verified and not args.agent:
        _write_stderr("Error: --verified requires --agent in optimize")
        return 2
    optimizer = None
    runner_factory = None
    if args.agent or args.optimizer_model:
        bound = _bind_live_optimizer(args, prepared, ctx)
        if isinstance(bound, int):
            return bound
        optimizer, runner_factory = bound

    result = await ctx.optimize_task(
        args.task_id,
        base_profile=base,
        max_epochs=args.epochs,
        optimizer=optimizer,
        runner_factory=runner_factory,
        verification_policy=args.verified,
    )
    payload = result.to_dict()
    _emit(
        payload,
        as_json=args.json,
        lines=[
            f"task_id={result.task_id}",
            f"baseline_score={result.baseline_score}",
            f"best_score={result.best_score}",
            f"best_candidate={result.best_candidate_id}",
            f"epochs={len(result.epochs)}",
            f"dropped={sum(1 for epoch in result.epochs if epoch.dropped)}",
            f"inconclusive={sum(1 for epoch in result.epochs if epoch.inconclusive)}",
            f"perfect={result.perfect}",
            f"best_json_updated={result.best_json_updated}",
            f"install_candidate={result.installed_candidate_id}",
            f"install_score={result.installed_score}",
            f"install_kind={result.installed_kind}",
        ],
    )
    return 0 if result.perfect or result.best_score > result.baseline_score else 1


def _load_agent_profile(name: str) -> AgentProfile | None:
    registry = AgentProfileRegistry()
    registry.load_all()
    return registry.resolve_selector(name)


def _select_model(
    registry: ModelProfileRegistry,
    selector: str | None,
    settings: headless.PreparedRuntime,
) -> tuple[ModelProfile | None, str | None]:
    """Resolve a model profile. ``selector`` empty means the active profile."""
    if selector:
        profile = resolve_profile_selector(registry, selector)
        if profile is None:
            available = format_available_profile_labels(registry)
            message = f"Model profile not found: {selector}"
            if available:
                message = f"{message}. Available model profiles: {available}"
            return None, message
    else:
        profile = resolve_active_profile(registry, settings.settings)
    if not is_model_profile_selectable(profile):
        return None, "no selectable model profile; pass -m or --optimizer-model"
    return profile, None


def _verified_runner(
    runner: CaseRunner, model: ModelProfile | None, policy: str, timeout: float, *, strict: bool = False
) -> VerifiedRunner:
    async def extract(prompt: str) -> str:
        if model is None:
            raise ValueError("No model configured for extraction")
        return await complete_with_model_profile(model, prompt)

    return VerifiedRunner(runner, extract, policy=policy, timeout=timeout, strict=strict)


def _bind_live_optimizer(
    args: argparse.Namespace,
    prepared: headless.PreparedRuntime,
    ctx: RsiServiceContext,
) -> tuple[LlmOptimizer, Callable[..., object] | None] | int:
    """Build the LLM proposer and, when ``--agent`` is set, the headless runner factory."""
    registry = ModelProfileRegistry()
    registry.load_all()
    optimizer_profile, error = _select_model(
        registry,
        args.optimizer_model or args.model,
        prepared,
    )
    if optimizer_profile is None:
        _write_stderr(f"Error: {error}")
        return 1
    # Cases run on -m / the active model. --optimizer-model alone must not
    # pull case eval onto the proposer model.
    tester = optimizer_profile
    if args.agent:
        # None → active profile (not args.optimizer_model).
        tester, error = _select_model(registry, args.model, prepared)
        if tester is None:
            _write_stderr(f"Error: {error}")
            return 1

    task = ctx.store.get(args.task_id)
    analysis_dir = Path(task.run_dir) / "analysis"

    async def complete(prompt: str, profile: ModelProfile = optimizer_profile) -> str:
        return await complete_with_model_profile(profile, prompt)

    optimizer = LlmOptimizer(complete, analysis_dir=analysis_dir)
    runner_factory = None
    if args.agent:
        loaded = loaded_with_active_model_profile(prepared.loaded, tester, Source.CLI)
        make_runner = build_candidate_runner_factory(
            loaded_settings=loaded,
            model_registry=registry,
            timeout=args.timeout,
        )
        if args.verified:

            def verified_factory(candidate: AgentProfile) -> CaseRunner:
                extractor = resolve_for_agent(registry, loaded.settings, candidate)
                return _verified_runner(make_runner(candidate), extractor, args.verified, args.timeout, strict=True)

            runner_factory = verified_factory
        else:
            runner_factory = make_runner
    return optimizer, runner_factory


def _install(ctx: RsiServiceContext, args: argparse.Namespace) -> int:
    if args.candidate and args.verified:
        _write_stderr("Error: --candidate and --verified select different sources")
        return 2
    if args.user and not args.user_dir:
        _write_stderr("Error: --user requires an explicit --user-dir")
        return 2
    if args.user_dir and not args.user:
        _write_stderr("Error: --user-dir requires --user")
        return 2
    if args.user and args.out:
        _write_stderr("Error: pass only one of --out or --user/--user-dir")
        return 2
    summary = ctx.install_best(
        args.task_id,
        destination=_expanded_path(args.out),
        user_agents_dir=_expanded_path(args.user_dir),
        write_user=bool(args.user),
        candidate_id=args.candidate,
        verification_policy=args.verified,
        force=bool(args.force),
    )
    if args.verified:
        summary["verification_policy"] = args.verified
        _write_stderr(
            "Export contains the profile only. Enable verification separately with --verified " + args.verified
        )
    _emit(
        summary,
        as_json=args.json,
        lines=[
            f"candidate_id={summary['candidate_id']}",
            f"profile_name={summary['profile_name']}",
            f"score={summary.get('score')}",
            f"export_path={summary['export_path']}",
        ],
    )
    return 0
