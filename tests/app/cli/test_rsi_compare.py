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
from chrys.service.rsi.competition import compete
from chrys.service.rsi.dataset import load_dataset
from chrys.service.rsi.errors import RsiBadRequest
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
    # Dropping x leaves 1,2 direct versus 2,3 verified. A swap can tie, unlike dropping r.
    omissions = first["leave_one_out"]["independent"]
    assert omissions["strict_gain_count"] == 2
    assert omissions["strict_gain_for_all_pairings_count"] == 1
    args[4], args[5] = args[5], args[4]
    assert rsi.main([*args, "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["baseline"]["passed_per_round"] == [3, 2]
    assert second["independent"]["gain_per_round"] == [0, 2]
    assert not second["independent"]["strict_gain"]
    assert second["pairing_sensitivity"] == first["pairing_sensitivity"]
    swapped = second["leave_one_out"]["independent"]
    assert swapped["strict_gain_count"] == 1
    assert swapped["strict_gain_for_all_pairings_count"] == 1
    assert second["paired"] == first["paired"]
    assert second["paired"]["gain_per_round"] == [1, 2]
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "independent.strict_gain=false" in lines
    assert "leave_one_out.independent.strict_gain_for_all_pairings_count=1" in lines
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
            "strict_gain_for_all_pairings_count": 3,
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


def test_robust_pairings_and_robust_omissions_need_not_jointly_hold(compare_cli, capsys):
    args = compare_cli(direct_misses=("srq", "sq"), wrong=("sr", "sq"))
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["pairing_sensitivity"]["strict_gain_for_all_pairings"]
    omissions = report["leave_one_out"]["independent"]
    assert omissions["strict_gain_for_all_omissions"]
    # Omitting either s or q leaves 1,2 direct versus 2,3 verified, allowing a tie.
    assert omissions["strict_gain_for_all_pairings_count"] == 2


def test_all_pairings_still_require_no_remaining_regressions(compare_cli, capsys):
    # Verified wins 3 to 1 in both rounds, but only dropping r removes the regression.
    args = compare_cli(direct_misses=("sqx",) * 2, wrong=("r",) * 2)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["independent"]["regressed"] == ["r"]
    omissions = report["leave_one_out"]["independent"]
    assert omissions["all_rounds_positive_count"] == 4
    assert omissions["strict_gain_for_all_pairings_count"] == 1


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
            assert result["independent"]["strict_gain_for_all_pairings_count"] == 1
            assert result[name]["strict_gain_count"] == 1
            assert result[name]["strict_gain_lost"]
        else:
            assert result["omissions"] == 0 and result[name] is None


def _meter(path, inputs=(11, 17, 9, 0), *, cache=0):
    """Attach one session per observed case, independently of evaluator support for the feature."""
    card = json.loads(path.read_bytes())
    rows = [json.loads(line) for line in path.with_name("cases.jsonl").read_bytes().splitlines()]
    for index, (row, count) in enumerate(zip(rows, inputs, strict=True)):
        if count is not None:
            row["session_usage_attempts"] = [
                {
                    "input_tokens": count,
                    "output_tokens": 2 if count else 0,
                    "total_tokens": count + 5,
                    "cache_hit_tokens": cache if index == 0 else None,
                }
            ]
    observed = [n for n in inputs if n is not None]
    card["session_usage"] = {
        "observed_attempts": len(observed),
        "missing_attempts": len(inputs) - len(observed),
        "cache_reported_attempts": int(cache is not None),
        "input_tokens": sum(observed),
        "output_tokens": 2 * sum(bool(n) for n in observed),
        "total_tokens": sum(observed) + 5 * len(observed),
        "cache_hit_tokens": cache,
    }
    _write(path, card, rows)
    return card, rows


@pytest.mark.parametrize("policy", ["all", "operations"])
def test_session_usage_compares_cases_even_when_round_sums_cancel(compare_cli, capsys, policy):
    args = compare_cli(policy)
    assert rsi.main([*args, "--json"]) == 0
    original = json.loads(capsys.readouterr().out)
    assert "session_usage" not in original
    for index in (4, 5, -1):
        _meter(Path(args[index]))
    path = Path(args[-2])
    card, rows = _meter(path, (17, 11, 9, 0), cache=None)
    _write(path, card, rows[::-1])
    assert rsi.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    usage = result.pop("session_usage")
    assert result == original
    totals = {
        "observed_attempts": 4,
        "missing_attempts": 0,
        "cache_reported_attempts": 1,
        "input_tokens": 37,
        "output_tokens": 6,
        "total_tokens": 57,
        "cache_hit_tokens": 0,
    }
    assert usage == {
        "baseline": [totals, totals],
        "verified": [{**totals, "cache_hit_tokens": None, "cache_reported_attempts": 0}, totals],
        "input_pairs_per_round": [
            {"comparable": 3, "different": 2, "unknown": 1},
            {"comparable": 3, "different": 0, "unknown": 1},
        ],
    }
    assert rsi.main(args) == 0
    text = capsys.readouterr().out
    assert "session_usage.input_pairs_per_round.different=2,0" in text
    assert "session_usage.verified.cache_hit_tokens=unknown,0" in text


def test_session_usage_partial_rounds_and_legacy_runs_show_missing_counts(compare_cli, capsys):
    args = compare_cli()
    _meter(Path(args[4]), (11, None, 0, 14), cache=3)
    _meter(Path(args[-2]), (11, 9, 7, None), cache=None)
    _meter(Path(args[-1]))
    assert rsi.main([*args, "--json"]) == 0
    usage = json.loads(capsys.readouterr().out)["session_usage"]
    assert usage["baseline"] == [
        {
            "observed_attempts": 3,
            "missing_attempts": 1,
            "cache_reported_attempts": 1,
            "input_tokens": 25,
            "output_tokens": 4,
            "total_tokens": 40,
            "cache_hit_tokens": 3,
        },
        {
            "observed_attempts": 0,
            "missing_attempts": 4,
            "cache_reported_attempts": 0,
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cache_hit_tokens": None,
        },
    ]
    assert usage["input_pairs_per_round"] == [
        {"comparable": 1, "different": 0, "unknown": 3},
        {"comparable": 0, "different": 0, "unknown": 4},
    ]


@pytest.mark.parametrize("index", [4, -1], ids=["baseline", "verified"])
@pytest.mark.parametrize(
    ("location", "key", "value"),
    [
        ("row", "session_usage_attempts", [None, None]),
        ("row", "session_usage_attempts", [None]),
        ("row", "session_usage_attempts", ...),
        ("row", "session_usage", {}),
        ("card", "session_usage", ...),
        ("card", "session_usage", None),
        ("card", "session_usage_attempts", []),
        ("case_summary", "session_usage_attempts", []),
        ("total", "cache_reported_attempts", True),
        ("total", "observed_attempts", 4.0),
        ("total", "missing_attempts", 1),
        ("total", "total_tokens", 58),
        ("total", "unexpected", 42),
        ("attempt", "input_tokens", 11.0),
        ("attempt", "total_tokens", 42),
        ("attempt", "extra", 0),
        ("attempt", "cache_hit_tokens", ...),
        ("attempt", "cache_hit_tokens", None),
        ("attempt", "cache_hit_tokens", False),
    ],
)
def test_session_usage_invalid_claims_fail_even_after_rehash(compare_cli, capsys, index, location, key, value):
    args = compare_cli()
    path = Path(args[index])
    card, rows = _meter(path)
    target = {
        "row": rows[0],
        "card": card,
        "case_summary": card["cases"][0],
        "total": card["session_usage"],
        "attempt": rows[0]["session_usage_attempts"][0],
    }[location]
    if value is ...:
        del target[key]
    else:
        target[key] = value
    _write(path, card, rows)
    assert rsi.main([*args, "--json"]) == 1
    capture = capsys.readouterr()
    assert not capture.out and capture.err and _PRIVATE not in capture.err


@pytest.mark.parametrize("index", [4, -1], ids=["baseline", "verified"])
def test_session_usage_rejects_matching_negative_counts_and_stale_digest(compare_cli, capsys, index):
    args = compare_cli()
    path = Path(args[index])
    _meter(path, cache=-1)
    assert rsi.main([*args, "--json"]) == 1
    _meter(path)
    details = path.with_name("cases.jsonl")
    details.write_bytes(b" " + details.read_bytes())
    assert rsi.main([*args, "--json"]) == 1
    assert not capsys.readouterr().out


def _http_evidence(path, counts=((1, 0), None, None, None)):
    """Attach synthetic request-hook observations to real single-attempt evaluator output."""
    card = json.loads(path.read_bytes())
    rows = [json.loads(line) for line in path.with_name("cases.jsonl").read_bytes().splitlines()]
    observed = [pair for pair in counts if pair is not None]
    for row, pair in zip(rows, counts, strict=True):
        if pair is not None:
            row["model_http_attempts"] = [{"prepared": pair[0], "headers_received": pair[1]}]
    card["model_http"] = {
        "observed_attempts": len(observed),
        "missing_attempts": len(rows) - len(observed),
        "prepared": sum(pair[0] for pair in observed),
        "headers_received": sum(pair[1] for pair in observed),
    }
    _write(path, card, rows)
    return card, rows


@pytest.mark.parametrize("meter_session", [True, False])
def test_model_http_compares_by_case_without_counting_drafts_twice(compare_cli, capsys, meter_session):
    args = compare_cli("all")
    if meter_session:
        _meter(Path(args[4]))
    assert rsi.main([*args, "--json"]) == 0
    original = json.loads(capsys.readouterr().out)
    assert "model_http" not in original
    _http_evidence(Path(args[4]), ((3, 1), (1, 1), (1, 0), None))
    path = Path(args[-2])
    card, rows = _http_evidence(path, ((1, 1), (3, 0), (1, 1), None))
    _write(path, card, rows[::-1])
    _http_evidence(Path(args[-1]), ((2, 0), None, None, None))
    assert rsi.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    totals = {"observed_attempts": 3, "missing_attempts": 1, "prepared": 5, "headers_received": 2}
    assert result.pop("model_http") == {
        "baseline": [
            totals,
            {"observed_attempts": 0, "missing_attempts": 4, "prepared": None, "headers_received": None},
        ],
        "verified": [totals, {"observed_attempts": 1, "missing_attempts": 3, "prepared": 2, "headers_received": 0}],
        "pairs_per_round": [
            {"comparable": 3, "unknown": 1, "different_prepared": 2, "different_headers_received": 2},
            {"comparable": 0, "unknown": 4, "different_prepared": 0, "different_headers_received": 0},
        ],
    }
    assert result == original
    assert rsi.main(args) == 0
    text = capsys.readouterr().out
    assert "model_http.baseline.prepared=5,unknown" in text
    assert "model_http.verified.headers_received=2,0" in text
    assert "model_http.pairs_per_round.different_prepared=2,0" in text


@pytest.mark.parametrize("pair", [(0, 0), (1, -1), (1, 2), (True, 0), (1, False), (1.0, 0)])
def test_model_http_rejects_invalid_observations_even_if_totals_agree(compare_cli, capsys, pair):
    args = compare_cli()
    _http_evidence(Path(args[4]), (pair, None, None, None))
    assert rsi.main([*args, "--json"]) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    ("location", "key", "value"),
    [
        ("row", "model_http_attempts", ...),
        ("row", "model_http_attempts", [None]),
        ("row", "model_http_attempts", [None, None]),
        ("row", "model_http", {}),
        ("card", "model_http", ...),
        ("card", "model_http", None),
        ("card", "model_http_attempts", []),
        ("case_summary", "model_http", {}),
        ("total", "headers_received", False),
        ("total", "observed_attempts", 1.0),
        ("total", "missing_attempts", 1),
        ("total", "unexpected", 0),
        ("attempt", "headers_received", ...),
        ("attempt", "prepared", 2),
        ("attempt", "unexpected", 0),
    ],
)
def test_model_http_rejects_inconsistent_claims_after_rehash(compare_cli, capsys, location, key, value):
    args = compare_cli()
    path = Path(args[-1])
    card, rows = _http_evidence(path)
    target = {
        "row": rows[0],
        "card": card,
        "case_summary": card["cases"][0],
        "total": card["model_http"],
        "attempt": rows[0]["model_http_attempts"][0],
    }[location]
    if value is ...:
        del target[key]
    else:
        target[key] = value
    _write(path, card, rows)
    assert rsi.main([*args, "--json"]) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize("holdout", [False, True])
@pytest.mark.parametrize(
    ("attach", "field", "counter"),
    [(_meter, "session_usage", "input_tokens"), (_http_evidence, "model_http", "prepared")],
)
def test_compete_checks_usage_without_changing_selection(tmp_path, holdout, attach, field, counter):
    dev, cards = _runs(tmp_path)
    held, runs = _runs(tmp_path, holdout=True) if holdout else (None, None)
    path = (runs or cards)[0]
    original = compete(dev, cards, holdout_dataset=held, holdout_runs=runs)
    card, rows = attach(path)
    assert compete(dev, cards, holdout_dataset=held, holdout_runs=runs) == original
    card[field][counter] = False
    _write(path, card, rows)
    with pytest.raises(RsiBadRequest):
        compete(dev, cards, holdout_dataset=held, holdout_runs=runs)


@pytest.mark.parametrize("attach", [_meter, _http_evidence])
def test_compete_rejects_unbound_usage_even_on_legacy_batches(tmp_path, attach):
    dev, cards = _runs(tmp_path)
    for path in cards:
        card, _ = attach(path)
        del card["dataset_sha256"], card["cases_sha256"]
        path.write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest):
        compete(dev, cards)


def _stock_variants():
    table = test_competition._STOCK_TABLE
    return json.dumps(table), json.dumps({**table, "rows": table["rows"][::-1]}, sort_keys=True)


def test_protocol_omissions_expose_one_table_supporting_a_strict_gain(compare_cli, capsys, monkeypatch):
    stock, copy = _stock_variants()
    prompts = {"s": stock, "q": stock, "t": copy, "x": "Repeat a word"}
    monkeypatch.setattr(test_competition, "_PROMPTS", prompts)
    for key in "sqt":
        monkeypatch.setitem(test_competition._EXPECTED, key, "0|7|7|K:16")
    args = compare_cli(direct_misses=("sqt",) * 3, wrong=("sqt",) * 3)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cases_per_round"] == 4
    assert report["leave_one_out"]["omissions"] == 3
    for mode in ("independent", "paired"):
        assert report[mode]["gain_per_round"] == [3, 3, 3]
        assert report[mode]["strict_gain"]
        assert report["leave_one_out"][mode]["strict_gain_count"] == 3
    grouped = {
        "all_rounds_positive_count": 1,
        "no_regression_count": 2,
        "strict_gain_count": 1,
        "strict_gain_for_all_omissions": False,
        "strict_gain_lost": True,
    }
    assert report["protocol_leave_one_out"] == {
        "exact_prompts": 3,
        "groups": 2,
        "omissions": 2,
        "independent": grouped,
        "paired": grouped,
    }
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "leave_one_out.independent.strict_gain_count=3" in lines
    assert "protocol_leave_one_out.exact_prompts=3" in lines
    assert "protocol_leave_one_out.groups=2" in lines
    assert "protocol_leave_one_out.paired.strict_gain_lost=true" in lines


@pytest.mark.parametrize(
    "table",
    [
        test_competition._STOCK_TABLE,
        test_competition._QUEUE_TABLE,
        test_competition._PARALLEL_TABLE,
        test_competition._ledger(),
        test_competition._SELECTION,
    ],
)
def test_one_protocol_group_has_no_omission_verdict(compare_cli, capsys, monkeypatch, table):
    key = "items" if "items" in table else "rows"
    copy = {**table, key: table[key][::-1]}
    monkeypatch.setattr(test_competition, "_PROMPTS", {"s": json.dumps(table), "t": json.dumps(copy)})
    args = compare_cli()
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["leave_one_out"]["omissions"] == 2
    assert report["protocol_leave_one_out"] == {
        "exact_prompts": 2,
        "groups": 1,
        "omissions": 0,
        "independent": None,
        "paired": None,
    }
    assert rsi.main(args) == 0
    assert "protocol_leave_one_out=insufficient_cases" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize(
    "prompts",
    [
        ("Return ABC", "Return abc"),
        ("Return ABC", "Return \uff21BC"),
        ("Return a b", "Return a  b"),
        ('{"schema":"custom","a":1}', '{"a":1,"schema":"custom"}'),
        ('{"schema":"stock_v1","rows":[]}', '{"rows":[],"schema":"stock_v1"}'),
        ('{"schema":"stock_v1","a":1,"a":2}', '{"schema":"stock_v1","a":2}'),
        (
            json.dumps(test_competition._QUEUE_TABLE),
            json.dumps({**test_competition._QUEUE_TABLE, "report": ["Y", "X"]}),
        ),
    ],
)
def test_protocol_omissions_only_merge_validated_equivalent_tables(compare_cli, capsys, monkeypatch, prompts):
    monkeypatch.setattr(test_competition, "_PROMPTS", dict(zip("st", prompts, strict=True)))
    args = compare_cli()
    assert rsi.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["leave_one_out"]["omissions"] == 2
    assert "protocol_leave_one_out" not in result
    assert rsi.main(args) == 0
    assert "protocol_leave_one_out" not in capsys.readouterr().out


def test_protocol_omissions_preserve_case_regressions_and_exact_text_controls(compare_cli, capsys, monkeypatch):
    stock, copy = _stock_variants()
    prompts = {"s": stock, "t": copy, "x": "Repeat ABC", "q": "Repeat abc"}
    monkeypatch.setattr(test_competition, "_PROMPTS", prompts)
    for key in "st":
        monkeypatch.setitem(test_competition._EXPECTED, key, "0|7|7|K:16")
    args = compare_cli(direct_misses=("s", "s"), wrong=("st", "st"), penalize="t")
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    grouped = report["protocol_leave_one_out"]
    assert (grouped["exact_prompts"], grouped["groups"]) == (4, 3)
    assert report["paired"]["regressed"] == ["t"]
    assert grouped["paired"]["no_regression_count"] == 1
    assert grouped["independent"]["no_regression_count"] == 3


@pytest.mark.parametrize("error", [KeyError, TypeError, OverflowError])
def test_unreadable_protocol_keeps_exact_omission_report(compare_cli, capsys, monkeypatch, error):
    from chrys.service.rsi import competition

    def reject_table(data, size):
        raise error("invalid table")

    stock, copy = _stock_variants()
    monkeypatch.setattr(test_competition, "_PROMPTS", {"s": stock, "t": copy})
    args = compare_cli()
    assert rsi.main([*args, "--json"]) == 0
    previous = json.loads(capsys.readouterr().out)
    del previous["protocol_leave_one_out"]
    monkeypatch.setattr(competition, "_unordered_table", reject_table)
    assert rsi.main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == previous


def test_chinese_selection_reordering_cannot_hide_loss_of_a_gain(compare_cli, capsys, monkeypatch):
    prompts = {"s": test_competition._SELECTION_PLAIN, "t": test_competition._SELECTION_COPY, "x": "Independent"}
    monkeypatch.setattr(test_competition, "_PROMPTS", prompts)
    for key in "st":
        monkeypatch.setitem(test_competition._EXPECTED, key, "BD|6|5|13")
    args = compare_cli(direct_misses=("st",) * 3, wrong=("st",) * 3)
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    grouped = report["protocol_leave_one_out"]
    assert (grouped["exact_prompts"], grouped["groups"]) == (3, 2)
    for mode in ("independent", "paired"):
        assert report[mode]["gain_per_round"] == [2, 2, 2]
        assert report["leave_one_out"][mode]["strict_gain_count"] == 3
        assert grouped[mode]["strict_gain_count"] == 1
        assert grouped[mode]["strict_gain_lost"]


def _http_groups(command, compare_cli, tmp_path):
    if command == "compare":
        args = compare_cli()
        return args, {"baseline": list(map(Path, args[4:6])), "verified": list(map(Path, args[-2:]))}
    dev, cards = _runs(tmp_path)
    held, runs = _runs(tmp_path, holdout=True)
    args = ["compete", "--dataset", str(dev), "--runs", *map(str, cards), "--max-extra-calls-per-round", "0"]
    args.extend(["--holdout-dataset", str(held), "--holdout-runs", *map(str, runs)])
    return args, {"development": cards, "holdout": runs}


@pytest.mark.parametrize("command", ["compare", "compete"])
def test_model_http_limit_preserves_the_complete_report(compare_cli, tmp_path, capsys, command):
    args, groups = _http_groups(command, compare_cli, tmp_path)
    for paths in groups.values():
        for path in paths:
            _http_evidence(path, ((1, 0), (2, 1), (3, 0), (1, 1)))
    assert rsi.main([*args, "--json"]) == 0
    original = json.loads(capsys.readouterr().out)
    assert "max_model_http_per_case" not in original and "peak_model_http_per_case" not in original
    assert rsi.main([*args, "--max-model-http-per-case", "3", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {**original, "max_model_http_per_case": 3, "peak_model_http_per_case": 3}
    assert rsi.main([*args, "--max-model-http-per-case", "4"]) == 0
    text = capsys.readouterr().out
    assert "max_model_http_per_case=4" in text and "peak_model_http_per_case=3" in text


@pytest.mark.parametrize("group", ["baseline", "verified", "development", "holdout"])
def test_model_http_limit_checks_every_case_and_round(compare_cli, tmp_path, capsys, group):
    command = "compare" if group in {"baseline", "verified"} else "compete"
    args, groups = _http_groups(command, compare_cli, tmp_path)
    limited = [*args, "--max-model-http-per-case", "2", "--json"]
    for paths in groups.values():
        for path in paths:
            if path != groups[group][-1]:
                _http_evidence(path, ((2, 1),) * 4)
    target = groups[group][-1]
    # No record, partial coverage, then an overrun despite the same round total as the other runs.
    for counts, reason in [
        (None, "missing"),
        (((2, 1), None, (2, 1), (2, 1)), "missing"),
        (((1, 0), (2, 1), (3, 0), (2, 1)), "exceeds"),
    ]:
        if counts is not None:
            _http_evidence(target, counts)
        assert rsi.main(limited) == 1
        capture = capsys.readouterr()
        assert not capture.out and _PRIVATE not in capture.err
        assert f"{group} round 2" in capture.err and reason in capture.err


def test_model_http_limit_validates_all_evidence_before_enforcing_budget(compare_cli, tmp_path):
    dev, cards = _runs(tmp_path)
    held, runs = _runs(tmp_path, holdout=True)
    for path in [*cards, runs[0]]:
        _http_evidence(path, ((2, 0),) * 4)
    with pytest.raises(RsiBadRequest, match="development round 1"):
        compete(dev, cards, max_model_http_per_case=1)
    with pytest.raises(RsiBadRequest, match=r"holdout round 2.*missing"):
        compete(dev, cards, holdout_dataset=held, holdout_runs=runs, max_model_http_per_case=1)
    card, _ = _http_evidence(runs[-1], ((2, 0),) * 4)
    card["model_http"]["prepared"] = 4
    runs[-1].write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match="Inconsistent model_http"):
        compete(dev, cards, holdout_dataset=held, holdout_runs=runs, max_model_http_per_case=1)


@pytest.mark.parametrize("value", ["-1", "0", "1.5"])
def test_model_http_limit_requires_a_positive_integer(value, capsys):
    with pytest.raises(SystemExit) as exc:
        rsi.main(["compete", "--dataset", "d", "--runs", "a", "b", "--max-model-http-per-case", value])
    assert exc.value.code == 2
    assert "positive integer" in capsys.readouterr().err


def test_model_http_limit_rejects_boolean_service_argument(tmp_path):
    dev, cards = _runs(tmp_path)
    with pytest.raises(RsiBadRequest, match="positive integer"):
        compete(dev, cards, max_model_http_per_case=True)


@pytest.mark.parametrize("group", ["baseline", "verified", "development", "holdout"])
def test_repeated_run_flags_keep_early_rounds_in_order(compare_cli, tmp_path, capsys, group):
    misses = ("s", "q", "r")
    if group in {"baseline", "verified"}:
        args = compare_cli(direct_misses=misses, wrong=misses)
        flags = {"baseline": "--baseline-runs", "verified": "--verified-runs"}
    else:
        dev, cards = _runs(tmp_path, misses)
        held, runs = _runs(tmp_path, misses, holdout=True)
        args = ["compete", "--dataset", str(dev), "--runs", *map(str, cards)]
        args.extend(["--holdout-dataset", str(held), "--holdout-runs", *map(str, runs)])
        flags = {"development": "--runs", "holdout": "--holdout-runs"}

    repeated = args.copy()
    for name, flag in flags.items():
        first = args.index(flag) + 1
        for index, path in enumerate(args[first : first + 3]):
            prepared = 3 if name == group and index == 0 else 1
            _http_evidence(Path(path), ((prepared, 1),) * 4)
        repeated.insert(repeated.index(flag) + 2, flag)

    assert rsi.main([*args, "--json"]) == 0
    original = json.loads(capsys.readouterr().out)
    assert rsi.main([*repeated, "--max-model-http-per-case", "2", "--json"]) == 1
    capture = capsys.readouterr()
    assert not capture.out and f"{group} round 1" in capture.err
    assert rsi.main([*repeated, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == original


def test_repeated_run_flags_preserve_duplicate_run_checks(compare_cli, tmp_path, capsys):
    dev, cards = _runs(tmp_path)
    args = ["compete", "--dataset", str(dev), "--runs", str(cards[0]), "--runs", *map(str, cards)]
    assert rsi.main([*args, "--json"]) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize(("kind", "group"), [("revision", "verified"), ("solver", "verified"), ("score", "baseline")])
def test_replay_error_locates_round_without_echoing_evidence(kind, group, compare_cli, capsys):
    args = compare_cli()
    path = Path(args[-1] if group == "verified" else args[5])
    card = json.loads(path.read_bytes())
    rows = [json.loads(line) for line in path.with_name("cases.jsonl").read_bytes().splitlines()]
    if kind == "revision":
        card["verifier_revision"] = 999
    elif kind == "solver":
        rows[0]["verification"]["solver"] = _PRIVATE
    else:
        card["score"] = -1
    _write(path, card, rows)
    assert rsi.main([*args, "--json"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and _PRIVATE not in captured.err and str(path) not in captured.err
    assert f"{group} round 2" in captured.err
    if kind == "revision":
        assert "999" in captured.err and "supports up to" in captured.err
    elif kind == "solver":
        assert "solver" in captured.err and "original verifier" in captured.err


def test_holdout_error_uses_its_own_round_numbers(tmp_path):
    dev, cards = _runs(tmp_path)
    held, held_cards = _runs(tmp_path, holdout=True)
    card = json.loads(held_cards[0].read_bytes())
    card["verifier_revision"] = True
    held_cards[0].write_text(json.dumps(card), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match=r"holdout round 1.*verifier_revision") as exc:
        compete(dev, cards, holdout_dataset=held, holdout_runs=held_cards)
    assert "supports up to" not in str(exc.value)


def test_compare_reliability_reveals_exchanged_passes_at_equal_totals(compare_cli, capsys):
    args = compare_cli()
    assert rsi.main([*args, "--json"]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report["independent"]["total_gain"] == 0
    assert report["independent"]["reliability"] == {
        "always_to_always": ["x"],
        "always_to_never": ["r"],
        "sometimes_to_always": ["q", "s"],
    }
    assert report["paired"]["reliability"] == {
        "always_to_always": ["x"],
        "never_to_always": ["s"],
        "never_to_never": ["r"],
        "sometimes_to_always": ["q"],
    }
    assert _PRIVATE not in raw
    assert rsi.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "independent.reliability.always_to_never=1" in lines
    assert "paired.reliability.never_to_always=1" in lines


def test_compare_reliability_partitions_cases_without_using_round_order(compare_cli, capsys):
    args = compare_cli(direct_misses=("sx", "qx", "qr"), wrong=("sx", "qr", "s"))
    direct = args.index("--baseline-runs") + 1
    assert rsi.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    moves = report["independent"]["reliability"]
    assert moves == {"sometimes_to_always": ["q", "s"], "sometimes_to_sometimes": ["r", "x"]}
    args[direct : direct + 3] = reversed(args[direct : direct + 3])
    assert rsi.main([*args, "--json"]) == 0
    reversed_report = json.loads(capsys.readouterr().out)
    for name in ("independent", "paired"):
        groups = reversed_report[name]["reliability"]
        assert groups == report[name]["reliability"]
        assert sorted(case_id for cases in groups.values() for case_id in cases) == ["q", "r", "s", "x"]
