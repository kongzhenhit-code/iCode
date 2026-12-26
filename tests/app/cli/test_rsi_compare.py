# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Separate same-draft repairs from changes versus independent direct runs."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chrys.app.cli import rsi
from chrys.service.rsi.dataset import load_dataset
from chrys.service.rsi.evaluator import ScriptBasedEvaluator
from tests.service.rsi import test_competition
from tests.service.rsi.test_competition import _PRIVATE, _Drafts, _runs, _stamp


@pytest.fixture
def compare_cli(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(rsi, "_prepare_runtime", lambda: SimpleNamespace(loaded=object()))
    context = rsi.build_rsi_service_context(tasks_root=tmp_path / "tasks")
    monkeypatch.setattr(rsi, "build_rsi_service_context", lambda: context)

    def make(policy="operations", direct_misses=("s", "q"), **options):
        dataset, verified = _runs(tmp_path, policy=policy, **options)
        direct = []
        for n, (card, misses) in enumerate(zip(verified, direct_misses, strict=True)):
            _stamp(card, "a" * 64)
            runner = ScriptBasedEvaluator(_Drafts(50 + n, misses, ""))
            result = asyncio.run(runner.run_suite(load_dataset(dataset), output_dir=tmp_path / "direct"))
            # Model the baseline exporter contract on real direct evaluator output.
            ref = {"baseline_for": policy, "reference_execution_sha256": "a" * 64}
            evidence = json.loads(result.scorecard_path.read_bytes())
            evidence.update(ref, dataset_sha256=json.loads(card.read_bytes())["dataset_sha256"])
            rows = [json.loads(line) | ref for line in result.cases_path.read_bytes().splitlines()]
            _write(result.scorecard_path, evidence, rows)
            direct.append(result.scorecard_path)
        return [
            "compare",
            "--dataset",
            str(dataset),
            "--baseline-runs",
            *map(str, direct),
            "--verified-runs",
            *map(str, verified),
        ]

    return make


def _write(path, card, rows):
    details = path.with_name("cases.jsonl")
    details.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
    card["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
    path.write_text(json.dumps(card), encoding="utf-8")


def test_independent_tie_can_hide_regression_despite_paired_gain(compare_cli, capsys):
    args = compare_cli()
    assert rsi.main([*args, "--json"]) == 0
    out = capsys.readouterr().out
    assert _PRIVATE not in out and "response_text" not in out
    report = json.loads(out)
    assert "winner" not in report
    assert report["policy"] == "operations"
    assert report["baseline"]["passed_all_rounds"] == 2
    assert report["draft"]["passed_per_round"] == [1, 2]
    assert report["verified"]["passed_per_round"] == [3, 3]
    assert report["paired"]["strict_gain"] and report["paired"]["gain_per_round"] == [2, 1]
    assert report["independent"]["total_gain"] == 0
    assert not report["independent"]["strict_gain"]
    assert report["independent"]["improved"] == ["q", "s"]
    assert report["independent"]["regressed"] == ["r"]
    assert report["extra_calls_per_round"] == [0, 0]
    assert rsi.main(args) == 0
    assert "independent.strict_gain=false" in capsys.readouterr().out


def test_ceiling_is_distinct_from_failure_to_fix(compare_cli, capsys):
    assert rsi.main([*compare_cli("all", ("", "q")), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["baseline"]["perfect_rounds"] == [1]
    assert result["verified"]["passed"] == result["verified"]["total"] == 8
    assert result["independent"]["gain_per_round"] == [0, 1]
    assert not result["independent"]["strict_gain"]
    assert result["extra_calls_per_round"] == [1, 1]


@pytest.mark.parametrize(
    "change",
    [
        "run",
        "session",
        "digest",
        "policy",
        "response",
        "score",
        "verification",
        "reference",
        "stale_cost",
        "revision_in_baseline",
        "unbound",
        "retry",
        "length",
        "one",
    ],
)
def test_reject_incomparable_evidence_even_after_rehash(change, compare_cli, capsys):
    args = compare_cli()
    path = Path(args[-1] if change in ("reference", "stale_cost") else args[5])
    card = json.loads(path.read_bytes())
    rows = [json.loads(line) for line in path.with_name("cases.jsonl").read_bytes().splitlines()]
    if change == "run":
        card["run_id"] = json.loads(Path(args[-1]).read_bytes())["run_id"]
    elif change == "session":
        rows[0]["session_id"] = "session-1-q"
    elif change == "digest":
        rows[0]["reference_execution_sha256"] = "b" * 64
    elif change == "policy":
        card["baseline_for"] = "all"
    elif change == "response":
        rows[0]["response_text"] = _PRIVATE
    elif change == "score":
        card["cases"][0]["passed"] = 1
    elif change == "verification":
        rows[0]["verification_attempts"] = []
    elif change == "reference":
        rows[0]["baseline_for"] = "operations"
    elif change == "revision_in_baseline":
        card["verifier_revision"] = 1
    elif change == "stale_cost":
        card["verification_extra_calls"] = 1
    elif change == "unbound":
        del card["dataset_sha256"]
    elif change == "retry":
        rows[0]["attempts"] = 2
    elif change == "length":
        args.pop()
    else:
        args.pop()
        del args[5]
    _write(path, card, rows)
    assert rsi.main([*args, "--json"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and _PRIVATE not in captured.err and captured.err


def test_report_distinguishes_unsupported_from_verified_unchanged(compare_cli, capsys):
    args = compare_cli(direct_misses=("sx", "sx"), blank_routes=("sqrxt", "sqrxt"))
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verification"]["checked_per_round"] == [0, 0]
    assert report["verification"]["unchecked_by_reason"] == {"none.unsupported": 10}
    assert report["verification"]["changed_per_round"] == [0, 0]
    assert rsi.main(args) == 0
    assert "verification.checked=0/10" in capsys.readouterr().out


def test_failed_extraction_does_not_count_as_a_check(compare_cli, capsys):
    args = compare_cli(direct_misses=("sq", "sq"), blank_routes=("", ""), invalid_route=True, policy="all")
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verification"]["checked_per_round"] == [2, 2]
    assert report["verification"]["changed_per_round"] == [2, 1]
    assert report["verification"]["corrected"] == 3
    assert report["verification"]["introduced"] == 0
    assert report["verification"]["unchecked_by_reason"] == {"none.unsupported": 2, "route.ungrounded": 4}


def test_independent_gain_without_changing_any_answer(compare_cli, capsys):
    args = compare_cli(direct_misses=("sq", "sq"), wrong=("", ""))
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["strict_gain"]
    assert not report["paired"]["strict_gain"]
    assert report["verification"]["checked_per_round"] == [2, 2]
    assert report["verification"]["changed_per_round"] == [0, 0]
    assert report["verification"]["corrected"] == 0
    assert report["attribution"]["gain_without_net_correction_rounds"] == [1, 2]
    assert report["attribution"]["unchecked_decisive_rounds"] == []


def test_both_comparisons_can_win_on_different_cases(compare_cli, capsys):
    args = compare_cli(direct_misses=("s", "x"), wrong=("sq", "sq"))
    assert rsi.main([*args, "--json"]) == 0
    out = capsys.readouterr().out
    assert _PRIVATE not in out
    report = json.loads(out)
    assert report["independent"]["strict_gain"] and report["paired"]["strict_gain"]
    assert report["attribution"] == {
        "draft_gain_per_round": [-1, -1],
        "checked_gain_per_round": [1, 0],
        "unchecked_gain_per_round": [0, 1],
        "corrected_per_round": [2, 2],
        "introduced_per_round": [0, 0],
        "unchecked_decisive_rounds": [2],
        "gain_without_net_correction_rounds": [],
    }
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "attribution.checked_gain_per_round=1,0" in lines
    assert "attribution.unchecked_decisive_rounds=2" in lines
    assert "attribution.gain_without_net_correction_rounds=none" in lines


def test_offsetting_corrections_do_not_explain_a_win(compare_cli, capsys):
    args = compare_cli(direct_misses=("", "x"), wrong=("sqr", "sq"), penalize="q")
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["gain_per_round"] == [-1, 1]
    assert report["paired"]["gain_per_round"] == [0, 0]
    assert report["attribution"] == {
        "draft_gain_per_round": [-1, 1],
        "checked_gain_per_round": [0, 0],
        "unchecked_gain_per_round": [-1, 1],
        "corrected_per_round": [1, 1],
        "introduced_per_round": [1, 1],
        "unchecked_decisive_rounds": [2],
        "gain_without_net_correction_rounds": [2],
    }


def test_attribution_uses_actual_checks_in_each_round(compare_cli, capsys):
    args = compare_cli(direct_misses=("sx", "sx"), wrong=("s", "s"), blank_routes=("s", "r"), policy="all")
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["attribution"]["checked_gain_per_round"] == [0, 1]
    assert report["attribution"]["unchecked_gain_per_round"] == [1, 0]
    assert report["attribution"]["corrected_per_round"] == [0, 1]
    assert report["attribution"]["gain_without_net_correction_rounds"] == [1]


def test_pairing_sensitivity_preserves_observed_order_and_same_drafts(compare_cli, capsys):
    args = compare_cli(direct_misses=("sr", "q"), wrong=("sr", "sq"))
    paths = [Path(value) for value in args if value.endswith("scorecard.json")]
    files = [Path(args[2]), *paths, *(card.with_name("cases.jsonl") for card in paths)]
    original = {path: path.read_bytes() for path in files}
    assert rsi.main([*args, "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["independent"]["gain_per_round"] == [1, 1]
    assert first["independent"]["strict_gain"]
    assert first["pairing_sensitivity"] == {
        "worst_gain_lower_bound": 0,
        "worst_gain_upper_bound": 1,
        "round_gain_depends_on_order": True,
        "strict_gain_for_all_pairings": False,
        "strict_gain_depends_on_order": True,
    }
    args[4], args[5] = args[5], args[4]
    assert rsi.main([*args, "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["baseline"]["passed_per_round"] == [3, 2]
    assert second["independent"]["gain_per_round"] == [0, 2]
    assert not second["independent"]["strict_gain"]
    assert second["pairing_sensitivity"] == first["pairing_sensitivity"]
    assert second["paired"] == first["paired"]
    assert second["paired"]["gain_per_round"] == [1, 2]
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "independent.strict_gain=false" in lines
    for key, value in second["pairing_sensitivity"].items():
        assert f"pairing_sensitivity.{key}={str(value).lower()}" in lines
    assert original == {path: path.read_bytes() for path in files}


@pytest.mark.parametrize(
    ("direct", "wrong", "bounds", "order_sensitive", "always_strict", "regressed"),
    [
        (("sq", "s"), ("sr", "s"), (0, 1), True, False, ["r"]),
        (("sq", "sq"), ("sr", "s"), (1, 1), False, False, ["r"]),
        (("sqrx", "sqr"), ("sr", "s"), (2, 3), False, True, []),
        (("srx", "q"), ("srx", "s"), (-1, 1), True, False, []),
        (("sqr", "r", "r"), ("sr", "sr", "sq"), (0, 0), False, False, []),
    ],
)
def test_pairing_bounds_preserve_ties_multiplicity_and_regressions(
    compare_cli, capsys, direct, wrong, bounds, order_sensitive, always_strict, regressed
):
    args = compare_cli(direct_misses=direct, wrong=wrong)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["regressed"] == regressed
    assert report["pairing_sensitivity"] == {
        "worst_gain_lower_bound": bounds[0],
        "worst_gain_upper_bound": bounds[1],
        "round_gain_depends_on_order": order_sensitive,
        "strict_gain_for_all_pairings": always_strict,
        "strict_gain_depends_on_order": order_sensitive and not regressed,
    }


def test_omit_a_whole_case_across_repeated_rounds(compare_cli, capsys):
    args = compare_cli(direct_misses=("s",) * 3, wrong=("sq",) * 3)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["strict_gain"] and report["paired"]["strict_gain"]
    assert report["leave_one_out"] == {
        "omissions": 4,
        "independent": {
            "all_rounds_positive_count": 3,
            "no_regression_count": 4,
            "strict_gain_count": 3,
            "strict_gain_for_all_omissions": False,
            "strict_gain_lost": True,
        },
        "paired": {
            "all_rounds_positive_count": 4,
            "no_regression_count": 4,
            "strict_gain_count": 4,
            "strict_gain_for_all_omissions": True,
            "strict_gain_lost": False,
        },
    }
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "leave_one_out.independent.strict_gain_lost=true" in lines
    assert "leave_one_out.paired.strict_gain_count=4" in lines


@pytest.mark.parametrize(
    ("direct", "wrong", "penalize", "mode", "counts"),
    [
        (("sq", "sq"), ("r", "r"), "", "independent", (2, 1, 1)),
        (("", ""), ("rx", "rx"), "", "independent", (0, 0, 0)),
        (("s", "s"), ("sq", "sq"), "q", "paired", (1, 1, 1)),
        (("s", "q"), ("s", "q"), "", "paired", (2, 4, 2)),
    ],
)
def test_omission_counts_check_each_round_and_remaining_net_regressions(
    compare_cli, capsys, direct, wrong, penalize, mode, counts
):
    args = compare_cli(direct_misses=direct, wrong=wrong, penalize=penalize)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    result = report["leave_one_out"][mode]
    assert (result["all_rounds_positive_count"], result["no_regression_count"], result["strict_gain_count"]) == counts
    assert not result["strict_gain_for_all_omissions"]
    assert result["strict_gain_lost"] is report[mode]["strict_gain"]


def test_single_case_has_no_omission_verdict(compare_cli, capsys, monkeypatch):
    monkeypatch.setattr(test_competition, "_PROMPTS", {"s": test_competition._PROMPTS["s"]})
    args = compare_cli(direct_misses=("s", "s"), wrong=("s", "s"))
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["strict_gain"] and report["paired"]["strict_gain"]
    assert report["leave_one_out"] == {"omissions": 0, "independent": None, "paired": None}
    assert rsi.main(args) == 0
    assert "leave_one_out=insufficient_cases" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("include_control", [False, True])
def test_identical_prompt_under_several_ids_is_omitted_together(compare_cli, capsys, monkeypatch, include_control):
    stock = test_competition._PROMPTS["s"]
    prompts = {"s": stock, "t": stock}
    if include_control:
        prompts["x"] = test_competition._PROMPTS["x"]
    monkeypatch.setattr(test_competition, "_PROMPTS", prompts)
    monkeypatch.setitem(test_competition._EXPECTED, "t", test_competition._EXPECTED["s"])
    args = compare_cli(direct_misses=("st", "st"), wrong=("st", "st"))
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cases_per_round"] == len(prompts)
    for name in ("independent", "paired"):
        assert report[name]["gain_per_round"] == [2, 2]
        assert report[name]["strict_gain"]
        result = report["leave_one_out"]
        if include_control:
            assert result["omissions"] == 2
            assert result[name]["strict_gain_count"] == 1
            assert result[name]["strict_gain_lost"]
        else:
            assert result["omissions"] == 0 and result[name] is None
