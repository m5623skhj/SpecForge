import unittest

from specforge import core, scoring


class CompositeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.policy = self.cfg["scoring"]

    def case(self, *, severity="P1", missed=False, clean=False, fix=2, duplicate=False, flags=()):
        refs = [] if clean else [dict(defect_id="d", path="a", line_start=1, line_end=1, severity="P1", rule="R")]
        finding = dict(path="a", line=1, severity=severity, rule="R", condition="example")
        decision = dict(match="false" if clean else "g0", root_cause=2, impact=2, fix=fix, remedy_flags=flags)
        decisions = [] if missed else [decision]
        if duplicate:
            decisions.append(dict(decision, fix=0, remedy_flags=["regresses"]))
        score = scoring.score(refs, [finding]*len(decisions), decisions, self.policy["weights"])
        return dict(scores={"C": dict(score, cost=0, seconds=0)})

    def report(self, *cases):
        return scoring.quality_v2(cases, "C", self.policy)

    def test_false_positive_changes_only_detection(self):
        good = self.case()
        noisy = self.case(clean=True, severity="P2")
        self.assertEqual(self.report(good)["overall"], 100)
        result = self.report(good, noisy)
        self.assertEqual((result["content"], result["safety"]), (100, 100))
        self.assertAlmostEqual(result["overall"], 60+40*2/3)
        self.assertIsNone(self.report(noisy)["overall"])
        self.assertEqual(scoring.summarize([good, noisy], "C")["quality"], 100)

    def test_miss_downgrade_and_missing_fix(self):
        missed = self.case(missed=True)
        self.assertEqual(self.report(missed)["overall"], 0)
        result = self.report(missed, self.case(severity="P2"), self.case(fix=0))
        self.assertEqual((result["p1_missed"], result["p1_detected"], result["p1_downgraded"]), (1, 2, 1))
        self.assertAlmostEqual(result["safety"], 100/3)
        self.assertAlmostEqual(result["content"], 100*(60+50)/(65*3))

    def test_alternatives_and_discarded_duplicates(self):
        result = self.report(self.case(duplicate=True), self.case(flags=["changes_contract", "mixed"]),
                             self.case(flags=["uncertain"]))
        self.assertEqual((result["risk_reviews"], result["safe_reviews"]), (2, 0))

    def test_one_safe_fix_does_not_cover_a_second_defect(self):
        case = self.case(fix=1)
        self.assertEqual(self.report(case)["safety"], 100)
        case["scores"]["C"]["fn"] = 1
        result = self.report(case)
        self.assertEqual((result["defective_reviews"], result["safe_reviews"]), (1, 0))

    def test_unavailable_axes_are_not_silently_reweighted(self):
        weights = self.policy["weights"]
        weights["detection"] += weights["fix"] + weights["severity"]
        weights.update(fix=0, severity=0)
        result = self.report(self.case())
        for key in ("safety", "overall", "safe_reviews", "p1_downgraded"):
            self.assertIsNone(result[key])
        self.policy["composite"].update(detection=50, content=50, safety=0)
        self.assertEqual(self.report(self.case())["overall"], 100)

    def test_report_only_weights(self):
        original = scoring.measurement_config(self.cfg)
        self.policy["composite"] = dict(detection=100, content=0, safety=0)
        core.validate(self.cfg)
        self.assertEqual(original, scoring.measurement_config(self.cfg))
        self.assertEqual(self.report(self.case(fix=0))["overall"], 100)
        self.policy["composite"]["content"] = 1
        with self.assertRaisesRegex(ValueError, "Composite"):
            core.validate(self.cfg)
