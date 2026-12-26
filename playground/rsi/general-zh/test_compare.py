# SPDX-License-Identifier: Apache-2.0

"""Offline tests for the holdout comparison CLI."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from compare import main


def card(*passed: str) -> dict:
    cases = [
        {
            "case_id": key,
            "passed": key in passed,
            "score": float(key in passed),
            "attempts": 1,
            "errored": False,
            "error": None,
            "first_error": None,
        }
        for key in ("a", "b", "c")
    ]
    return {
        "dataset_id": "holdout",
        "run_id": "eval-" + "".join(passed),
        "cases": cases,
        "passed": len(passed),
        "total": len(cases),
        "score": len(passed) / len(cases),
        "solved_threshold": 1.0,
        "errored": 0,
    }


class TestCompare(unittest.TestCase):
    def check(self, new: dict, expected: int, *options: str, base: dict | None = None, snapshot: tuple = ()) -> dict:
        inputs = [json.dumps(base if base is not None else card("a")), json.dumps(new)]
        inputs.extend(json.dumps(item) for item in snapshot)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(Path, "read_text", side_effect=inputs), redirect_stdout(out), redirect_stderr(err):
            if expected == 2:
                with self.assertRaises(SystemExit) as caught:
                    main(["base", "new", *options])
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("private", err.getvalue())
                return {}
            self.assertEqual(main(["base", "new", *options]), expected)
        self.assertNotIn("private", out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["decision"], "review" if expected == 0 else "keep_baseline")
        return result

    def test_gain_by_id(self):
        new = card("a", "c")
        new["cases"].reverse()
        self.assertEqual(self.check(new, 0)["gained"], ["c"])
        self.check(new, 1, "--min-gain", "2")

    def test_tie_and_net_gain_with_regression(self):
        self.check(card("a"), 1)
        self.assertEqual(self.check(card("b", "c"), 1)["regressed"], ["a"])

    def test_edit_budget_shrinks_even_if_pass_rate_improves(self):
        edits = {"mutations": [{"kind": "append_instructions", "text": "private"}] * 2}
        for epoch, limit in enumerate((4, 3, 2, 1), start=1):
            snap = ({"epoch": epoch, "mutation_count": 2}, edits)
            result = self.check(card("a", "b"), int(limit < 2), "--snapshot", "dir", "--epochs", "4", snapshot=snap)
            self.assertEqual(result["edit_budget"]["limit"], limit)

    def test_incomplete_or_mismatched_snapshot(self):
        new = card("a", "b")
        self.check(new, 2, "--snapshot", "dir")
        self.check(new, 2, "--epochs", "4")
        for epoch, count in [(0, 1), (5, 1), (1, 2)]:
            snap = ({"epoch": epoch, "mutation_count": count}, {"mutations": [{"kind": "remove_inline_skill"}]})
            self.check(new, 2, "--snapshot", "dir", "--epochs", "4", snapshot=snap)

    def test_relative_retry_budget(self):
        new = card("a", "b")
        new["cases"][0].update(attempts=2, first_error="private")
        self.check(new, 1)
        self.assertEqual(self.check(new, 0, "--max-extra-attempts", "1")["candidate_attempts"], 4)
        base = card("a")
        base["cases"][1].update(attempts=2, first_error="private")
        self.check(new, 0, base=base)

    def test_invalid_cases(self):
        identity = [{"case_id": "d"}, {"case_id": "B"}]
        history = [{"attempts": True}, {"attempts": 2}, {"error": "private"}, {"errored": True}]
        for change in [*identity, *history, {"score": 0.0}, {"passed": 1}]:
            with self.subTest(change=change):
                new = card("a", "b")
                new["cases"][0].update(change)
                self.check(new, 2)

    def test_invalid_summary_and_limits(self):
        counts = [{"total": 2}, {"passed": True}, {"errored": 1}]
        scoring = [{"score": 1.0}, {"solved_threshold": 0.5}]
        for change in [*counts, *scoring, {"dataset_id": "other"}, {"cases": []}]:
            with self.subTest(change=change):
                self.check(card("a", "b") | change, 2)
        self.check(card("a", "b"), 2, base={})
        self.check(card("a", "b"), 2, "--min-gain", "0")
        self.check(card("a", "b"), 2, "--max-extra-attempts", "-1")


if __name__ == "__main__":
    unittest.main()
