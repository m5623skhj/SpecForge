import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from specforge import frozen_impact as stage, impact


class FrozenImpactTests(unittest.TestCase):
    def setUp(self):
        self.local = SimpleNamespace(model={"name": "model"}, budget=Mock())
        item = dict(path="x.py", line=2, condition="empty", rule="COMMON-01",
                    severity="P2", fix="handle empty", evidence="old")
        self.control = dict(model="test", cost=1, seconds=3, tokens=10,
                            findings=[item, dict(item, message="preserve", line=3)])
        self.parts = dict(source="return n", actual="zero", expected="one", impact="wrong count")
        self.answer = dict(f1=dict(self.parts, actual="two"), f0=self.parts)
        self.stats = dict(model="test", cost=.5, seconds=1, tokens=4)
        self.local.budget.call.return_value = self.answer, self.stats

    def test_keyed_explanations_cannot_reorder_or_edit_findings(self):
        before = deepcopy(self.control)
        result = stage.explain(self.local, "patch", self.control)
        self.assertEqual(self.control, before)
        self.assertEqual(stage.frozen(result["findings"]), stage.frozen(before["findings"]))
        self.assertIn("actual: zero", result["findings"][0]["evidence"])
        self.assertIn("actual: two", result["findings"][1]["evidence"])
        self.assertEqual((result["cost"], result["seconds"], result["tokens"]), (1.5, 4, 14))
        self.local.budget.call.assert_called_once()
        _, _, payload, model = self.local.budget.call.call_args.args
        self.assertEqual(set(payload), {"diff", "findings"})
        self.assertEqual(payload["diff"], "patch")
        self.assertEqual(model["_response_format"]["json_schema"]["schema"]["required"], ["f0", "f1"])
        self.assertNotIn("_response_format", self.local.model)

    def test_no_explanations_for_clean_review(self):
        empty = dict(self.control, findings=[])
        self.assertEqual(stage.explain(self.local, "diff", empty), empty)
        self.local.budget.call.assert_not_called()

    def test_fail_closed_on_missing_extra_or_invalid_fields(self):
        for bad in (dict(f0=self.parts), dict(self.answer, f2=self.parts),
                    dict(self.answer, f1=dict(self.parts, fix="new")),
                    dict(self.answer, f0=dict(self.parts, impact="  ")), dict(self.answer, f1=None)):
            self.local.budget.call.return_value = bad, self.stats
            with self.assertRaises(ValueError):
                stage.explain(self.local, "patch", self.control)
        self.stats["model"] = "other"
        self.local.budget.call.return_value = self.answer, self.stats
        with self.assertRaisesRegex(ValueError, "model changed"):
            stage.explain(self.local, "patch", self.control)

    def test_only_saved_control_and_diff_reach_explainer(self):
        row = dict(text="patch", gold="hidden")
        saved = dict(run=1, arms=dict(C=dict(review=self.control, decisions=["hidden"])))
        with patch.object(stage.prior, "scoped", return_value=self.local), patch.object(
                impact, "compare_pair") as compare:
            stage.evaluate(None, row, saved)
        self.assertNotIn("hidden", str(self.local.budget.call.call_args))
        self.assertIs(compare.call_args.args[3], self.control)
        self.assertNotEqual(compare.call_args.args[4]["findings"], self.control["findings"])

    def test_regraded_match_counts_are_distinct_from_raw_preservation(self):
        new = stage.explain(self.local, "patch", self.control)
        old = dict(review=self.control, score=dict(points={}), decisions=[dict(match="false")]*2)
        other = dict(review=new, score=dict(points={}), decisions=[dict(match="g0"), dict(match="false")])
        rows = [dict(arms=dict(A=old, C=other))]
        report = stage.audit(rows)
        self.assertEqual((report["fixed"], report["changed_matches"]), (2, 1))
        for field in ("path", "line", "severity", "rule", "condition", "fix"):
            changed = deepcopy(rows)
            changed[0]["arms"]["C"]["review"]["findings"][0][field] = "changed"
            with self.assertRaisesRegex(ValueError, "Unpaired"):
                stage.audit(changed)
