# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Protect policy selection against different verifier generations and unbound task inputs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from chrys.service.rsi import case_runner
from chrys.service.rsi.competition import compete
from chrys.service.rsi.errors import RsiBadRequest
from tests.service.rsi.test_competition import _runs


def _set_revision(path: Path, version: object, *, omit_trace: bool = False, clear: bool = False) -> None:
    card = json.loads(path.read_bytes())
    details = path.with_name("cases.jsonl")
    rows = [json.loads(line) for line in details.read_bytes().splitlines()]
    for record in (card, *(row["verification"] for row in rows)):
        if clear:
            record.pop("verifier_revision", None)
        else:
            record["verifier_revision"] = version
    if omit_trace:
        del rows[-1]["verification"]["verifier_revision"]
    details.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    card["cases_sha256"] = hashlib.sha256(details.read_bytes()).hexdigest()
    path.write_text(json.dumps(card), encoding="utf-8")


def test_require_consistency_even_for_an_unsupported_last_case(tmp_path: Path) -> None:
    dataset, cards = _runs(tmp_path)
    for path in cards:
        _set_revision(path, 1)
    assert compete(dataset, cards)["verifier_revision"] == 1
    _set_revision(cards[-1], 1, omit_trace=True)
    with pytest.raises(RsiBadRequest, match="verifier_revision"):
        compete(dataset, cards)


@pytest.mark.parametrize("version", [None, True, 1.0, "1", 0, -1, getattr(case_runner, "VERIFIER_REVISION", 1) + 1])
def test_bad_revision_on_every_record_does_not_make_it_valid(tmp_path: Path, version: object) -> None:
    dataset, cards = _runs(tmp_path)
    for path in cards:
        _set_revision(path, version)
    with pytest.raises(RsiBadRequest, match="verifier_revision"):
        compete(dataset, cards)


def test_legacy_batches_stay_separate_across_development_and_holdout(tmp_path: Path) -> None:
    dev, cards = _runs(tmp_path)
    holdout, reserve = _runs(tmp_path, holdout=True)
    for path in [*cards, *reserve]:
        _set_revision(path, None, clear=True)
    assert "verifier_revision" not in compete(dev, cards, holdout_dataset=holdout, holdout_runs=reserve)
    _set_revision(reserve[0], 1)
    with pytest.raises(RsiBadRequest, match="verifier_revision"):
        compete(holdout, reserve)
    _set_revision(reserve[1], 1)
    with pytest.raises(RsiBadRequest, match="verifier_revision"):
        compete(dev, cards, holdout_dataset=holdout, holdout_runs=reserve)


def test_seeded_workspace_is_not_bound_by_digest_of_its_path(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    data = json.loads(path.read_bytes())
    data["cases"][0]["workdir"] = {"from": "assets", "strategy": "copy"}
    path.write_text(json.dumps(data), encoding="utf-8")
    raw = json.dumps(data["cases"], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    for card in cards:
        report = json.loads(card.read_bytes())
        report["dataset_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        card.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(RsiBadRequest, match="workdir"):
        compete(path, cards)


def test_verifier_revisions_are_not_interchangeable(tmp_path: Path) -> None:
    path, cards = _runs(tmp_path)
    _set_revision(cards[0], 1)
    _set_revision(cards[1], 2)
    with pytest.raises(RsiBadRequest, match="verifier_revision"):
        compete(path, cards)
