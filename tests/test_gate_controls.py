"""Offline verification of gate controls, independent of private trial data."""
import unittest

from specforge import core, gate_controls as gc, service


class GateControlTests(unittest.TestCase):
    def test_control_versions_change_only_the_prompt(self):
        for target, (prompt, catalog) in core.REVIEWERS.items():
            base = service.baseline(target)
            versions = [gc.version(target, base, name) for name in ("evidence", "keyword")]
            self.assertEqual(len({v[prompt] for v in [base, *versions]}), 3)
            for v in versions:
                self.assertEqual(v[catalog], base[catalog])
                self.assertEqual(v.keys(), base.keys())
            self.assertEqual(base, service.baseline(target))

    def test_score_controls_hold_timing_and_cost_constant(self):
        weights = core.load()["scoring"]["weights"]
        ref = dict(rule="PROJECT-01", severity="P1", path="x.py", line=1, line_start=1,
                   line_end=1, defect_id="d")
        def score(mode, refs):
            return gc.reference_output(refs, ref, dict(cost=.01, seconds=2), mode, weights)["score"]
        for name in ("perfect", "wrong_fix", "inverted"):
            s = score(name, [ref])
            self.assertEqual((s["cost"], s["seconds"]), (.01, 2))
            self.assertEqual(s["tp"], int(name != "inverted"))
            self.assertEqual(s["fix_units"], 2 if name == "perfect" else 0)
            self.assertEqual(score(name, [])["fp"], int(name == "inverted"))
        self.assertEqual(score("inverted", [ref])["missed"], ["d"])
        self.assertIn("remedy_regresses", score("wrong_fix", [ref])["flags"])

    def test_compare_both_directions_without_mutating_scores(self):
        rows = [dict(id="1", arms=dict(A="original", evidence="better", keyword="worse"))]
        direct = gc.paired(rows, gc.PAIRS["direct"])[0]
        reverse = gc.paired(rows, gc.PAIRS["reverse"])[0]
        self.assertEqual(direct["arms"], dict(A="worse", C="better"))
        self.assertEqual(reverse["arms"], dict(A="better", C="worse"))
        self.assertEqual(rows[0]["arms"]["A"], "original")

    def test_no_promotion_after_earlier_regression(self):
        stages = {s: {"positive": {t: dict(state="pass") for t in core.REVIEWERS}}
                  for s in gc.rep.STAGES}
        stages["regression"]["positive"]["code"]["state"] = "fail"
        self.assertEqual(gc.outcome(stages)["positive"],
                         dict(code="fail", skill="pass", specification="pass"))
