"""No API, local key or private benchmark required."""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from specforge import control_comparison as comparison, core, gate_controls, optimization, scoring, service


class ComparisonTests(unittest.TestCase):
    def test_missing_fix_is_not_resampled_or_awarded_credit(self):
        trial = optimization.Trial.__new__(optimization.Trial)
        trial.cfg, trial.snapshot = core.load(), "reviewer"
        trial.model, trial.budget = {}, Mock()
        version = service.baseline("code")
        trial.versions = {"code": version}
        row = dict(id="x", sha256="s", target="code",
                   text="diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+return 1\n")
        item = dict(path="x.py", line=1, rule="PROJECT-01", severity="P2", condition="wrong",
                    evidence="actual 1, expected 2")
        trial.budget.call.return_value = dict(findings=[item]), dict(cost=1, seconds=1, model="reviewer")
        trial.refs = {"x": [dict(item, defect_id="d", line_start=1, line_end=1,
                                 root_cause="bad", impact="wrong", expected_fix="return 2",
                                 acceptable_alternatives=[])]}
        trial.oracle = {"x": dict(forbidden_claims=[])}
        review = trial.reviewer(row, version, 1, keep_incomplete=True)
        self.assertNotIn("fix", item)
        self.assertEqual(review["missing_fix"], [0])
        def optimistic_judge(payload, lookup, cid, run):
            fact = dict(id="f0", defect="g0", cause="explicit", effect="explicit",
                        quote="actual 1", why="mismatch", options=[])
            decision, = scoring.from_facts(payload, dict(facts=[fact]), criteria=True)["decisions"]
            self.assertEqual(decision["fix"], 0)
            payload["findings"][0]["fix"] = "normal fix"
            with self.assertRaisesRegex(ValueError, "Contradictory"):
                scoring.from_facts(payload, dict(facts=[fact]), criteria=True)
            return {lookup[0]: decision}
        result = trial.evaluate_reviews(row, {"k": review}, {"C": "k"}, 1, optimistic_judge)
        score = result["arms"]["C"]["score"]
        self.assertEqual((score["tp"], score["fix_units"]), (1, 0))
        self.assertIn("invalid", score["flags"])
        trial.budget.call.assert_called_once()

    @patch.object(service, "ask")
    def test_replay_never_fills_missing_response_with_an_api_call(self, ask):
        with tempfile.TemporaryDirectory() as tmp:
            budget = comparison.experiment.Budget(Path(tmp), {}, offline=True)
            model = dict(input_price=1, output_price=5, max_completion_tokens=10)
            with self.assertRaisesRegex(ValueError, "offline replay"):
                budget.call("missing", "prompt", {}, model)
            self.assertEqual(budget.usage(), (0, 0))
            ask.assert_not_called()

    def test_isolated_controls_and_judge(self):
        for target, (prompt, catalog) in core.REVIEWERS.items():
            base = service.baseline(target)
            old = gate_controls.version(target, base, "evidence")
            new = gate_controls.version(target, base, "balanced")
            self.assertEqual(new[catalog], base[catalog])
            self.assertNotIn(new[prompt], (old[prompt], base[prompt]))
            self.assertNotIn("expected_fix", new[prompt])
        self.assertIn("Fixed outcome", service.fact_prompt())
        self.assertIn("Open policy", service.fact_prompt())

    @patch.object(comparison, "write")
    def test_paraphrase_checks_reject_position_bias_before_reviews(self, write):
        trial = Mock()
        def biased(payload, order, case, run):
            return {k: dict(match="g0", remedy_flags=[], fix=2 if i == 2 else 0)
                    for i, k in enumerate(order)}
        trial.adjudicate.side_effect = biased
        with self.assertRaisesRegex(ValueError, "consistency"):
            comparison.run(trial, {})
        self.assertEqual(trial.adjudicate.call_count, 4)
        trial.trial.reviewer.assert_not_called()
        self.assertTrue(write.call_args.args[1][0]["passed"])
        self.assertFalse(write.call_args.args[1][1]["passed"])

    def test_preserve_reviews_rejudge_blind(self):
        trial = Mock()
        trial.versions = {"code": {"balanced": {"prompt": "new"}}}
        row = dict(id="x", target="code", group="pair", split="validation", sha256="sha")
        saved = {("x", 1): {name: dict(review=dict(findings=[name]), decisions=["old"])
                            for name in ("A", "evidence")}}
        original = deepcopy(saved)
        trial.trial.reviewer.return_value = dict(findings=["new"])
        trial.trial.evaluate_reviews.return_value = {"id": "x"}
        comparison.evaluate(trial, saved, row, 1)
        trial.trial.reviewer.assert_called_once_with(row, {"prompt": "new"}, 1, keep_incomplete=True)
        _, reviews, ids, _, _ = trial.trial.evaluate_reviews.call_args.args
        self.assertEqual(set(reviews), set(ids.values()))
        self.assertEqual(set(ids), {"A", "evidence", "balanced"})
        self.assertFalse(set(ids).intersection(reviews))
        self.assertEqual(reviews[ids["evidence"]], dict(findings=["evidence"]))
        self.assertEqual(saved, original)

    def test_performance_does_not_grant_approval(self):
        cfg = core.load()
        before = dict(f1=60, precision=50, recall=100, tp=5, fn=0)
        after = dict(f1=80, precision=100, recall=70, tp=4, fn=1)
        metric = scoring.performance(before, after, cfg["quality"], False)
        self.assertEqual(metric["state"], "improved")
        self.assertEqual(metric["delta_pp"]["recall"], -30)
        self.assertEqual(scoring.performance(before, after, cfg["quality"], True)["state"], "inconclusive")
        self.assertEqual(scoring.performance(after, before, cfg["quality"], False)["state"], "declined")
        self.assertEqual(core.performance(dict(f1=0), cfg["quality"])["state"], "no_gain")

    def test_mixed_requires_proven_safe_option_for_the_same_noncritical_issue(self):
        decision = dict(match="g0", remedy_flags=["changes_contract", "mixed"],
                        alternatives=[dict(score=2, changes_contract=False),
                                      dict(score=0, changes_contract=True)])
        def reviewable(d=decision, severity="P2", p1=()):
            return scoring.remedy_risks([dict(severity=severity)], [d], p1)[0]["reviewable"]
        self.assertTrue(reviewable())
        self.assertFalse(reviewable(severity="P1"))
        self.assertFalse(reviewable(p1=["critical"]))
        self.assertFalse(reviewable(dict(decision, alternatives=[])))
        self.assertFalse(reviewable(dict(decision, alternatives=decision["alternatives"][1:])))
        for flag in ("regresses", "uncertain"):
            self.assertFalse(reviewable(dict(decision, remedy_flags=decision["remedy_flags"] + [flag])))

    def test_recurring_risk_is_not_exempt_from_review(self):
        risk = dict(flag="changes_contract", defect="g0", reviewable=True)
        def result(*risks):
            return dict(flags=["remedy_changes_contract", "remedy_mixed"] if risks else [],
                        risks=list(risks))
        cases = [dict(id="same", run=1, scores=dict(A=result(risk), C=result())),
                 dict(id="same", run=2, scores=dict(A=result(), C=result(risk))),
                 dict(id="new", run=1, scores=dict(A=result(), C=result(risk)))]
        table = {a: dict(remedy_percent=75) for a in "AC"}
        def guard():
            return scoring.remedy_guard(cases, "A", "C", table, core.load()["scoring"]["quality"])
        report = guard()
        self.assertFalse(report["unsafe"])
        self.assertIn("remedy_changes_contract", report["manual"])
        self.assertEqual([x["id"] for x in report["shared"]], ["same"])
        self.assertEqual([x["id"] for x in report["introduced"]], ["new"])
        cases[1]["scores"]["C"] = result(risk, dict(risk, reviewable=False))
        self.assertTrue(guard()["unsafe"])
        self.assertIn("remedy_changes_contract", guard()["failed"])
