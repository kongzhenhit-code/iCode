# SPDX-License-Identifier: Apache-2.0

"""Run-level and per-case checks for repeated RSI scorecards."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from stability import main
from test_compare import card


class StabilityTests(unittest.TestCase):
    def run_cards(self, groups, status, options=()):
        argv = []
        records = {}
        for label, outcomes in zip(
            ("baseline", "candidate", "shifted-baseline", "shifted-candidate"), groups, strict=False
        ):
            argv.append("--" + label)
            for index, outcome in enumerate(outcomes):
                key = f"{label}-{index}"
                argv.append(key)
                entry = card(*outcome) if isinstance(outcome, str) else outcome
                records[key] = {
                    **entry,
                    "run_id": key,
                    "dataset_id": "changed" if label.startswith("shifted") else "original",
                }
        return self.invoke(argv + list(options), records, status)

    def invoke(self, argv, records, status):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(Path, "read_text", lambda p, **kw: json.dumps(records[str(p)])),
            redirect_stderr(err),
            redirect_stdout(out),
        ):
            if status == 2:
                with self.assertRaises(SystemExit) as exc:
                    main(argv)
                self.assertEqual(exc.exception.code, 2)
                self.assertFalse(out.getvalue())
                return {}
            self.assertEqual(main(argv), status)
        return json.loads(out.getvalue())

    def test_stable_gain(self):
        group = self.run_cards([["a"] * 3, ["ab"] * 3], 0)["groups"]["original"]
        self.assertEqual(group["newly_stable"], ["b"])
        self.assertEqual(group["candidate"]["never"], ["c"])

    def test_lucky_pass_and_regression(self):
        group = self.run_cards([["a"] * 3, ["ab", "ab", "b"]], 1)["groups"]["original"]
        self.assertEqual(group["lost_stability"], ["a"])
        self.assertEqual(group["candidate"]["inconsistent"], ["a"])
        self.assertEqual(group["candidate"]["total_passes"], 5)
        self.run_cards([["a", "a"], ["ab", "a"]], 1)

    def test_smaller_than_or_equal_to_observed_variation(self):
        g = self.run_cards([["a", "ab"], ["ab", "ab"]], 1)
        self.assertFalse(g["groups"]["original"]["gain_exceeds_baseline_range"])
        self.run_cards([["a", "ab"], ["abc", "abc"]], 0)
        self.run_cards([["a", "ab"], ["abc", "ab"]], 1)

    def test_shifted_inputs_have_their_own_veto(self):
        result = self.run_cards([["a"] * 3, ["ab"] * 3, ["a"] * 3, ["ab", "b", "ab"]], 1)
        self.assertEqual(result["blockers"], ["shifted:regression"])
        self.assertEqual(result["groups"]["shifted"]["candidate"]["stable_only_on_original"], ["a"])
        self.run_cards([["a"] * 3, ["a"] * 3, ["a"] * 3, ["ab"] * 3], 0)

    def test_retry_budget_is_separate(self):
        retry = card("a", "b")
        retry["cases"][0].update(attempts=2, first_error="private")
        groups = [["a"] * 2, ["ab", retry]]
        result = self.run_cards(groups, 1)
        self.assertEqual(result["blockers"], ["original:retry_budget"])
        self.assertNotIn("private", json.dumps(result))
        self.run_cards(groups, 0, ["--max-extra-attempts", "1"])

    def test_no_reusing_runs_or_mixing_tasks(self):
        keys = list("abcd")
        argv = ["--baseline", "a", "b", "--candidate", "c", "d"]
        for change in [{"run_id": "eval-a"}, {"dataset_id": "new"}, {"errored": 1}]:
            records = {key: card("a") | {"run_id": "eval-" + key} for key in keys}
            records["d"].update(change)
            self.invoke(argv, records, 2)
        self.run_cards([["a"], ["a"]], 2)
        self.run_cards([["a"] * 2, ["a"] * 3], 2)
        self.run_cards([["a"] * 2, ["a"] * 2, ["a"] * 2], 2)
        self.run_cards([["a"] * 2, ["a"] * 2], 2, ["--max-extra-attempts", "-1"])


if __name__ == "__main__":
    unittest.main()
