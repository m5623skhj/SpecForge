"""Offline variation uses the same scores and pair assignments as the optimizer."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from specforge import core, scoring, variation


ITEM = dict(path="file.py", line=1, rule="COMMON-01", severity="P2", condition="bounds")
REF = dict(ITEM, defect_id="first", line_start=1, line_end=1)


def entry(cid, refs, *pairs):
    findings = [item for item, _, _ in pairs]
    decisions = [dict(match=match, root_cause=2, impact=2, fix=fix, remedy_flags=[])
                 for _, match, fix in pairs]
    result = scoring.score(refs, findings, decisions, core.load()["scoring"]["weights"])
    arm = dict(review=dict(findings=findings), decisions=decisions, score=dict(result, cost=0.001, seconds=1))
    return dict(id=cid, arms=dict(A=arm))


class VariationTests(unittest.TestCase):
    def setUp(self):
        self.refs = [REF, dict(REF, defect_id="second", rule="COMMON-02")]
        a = [entry("bad", self.refs, (ITEM, "g0", 2), (dict(ITEM, rule="COMMON-02"), "g1", 0)),
             entry("clean", [], (ITEM, "false", 0))]
        b = [entry("bad", self.refs, (dict(ITEM, severity="P3"), "g0", 0)),
             entry("clean", [], (ITEM, "uncertain", 0))]
        self.model = SimpleNamespace(snapshot="same-model")
        self.runs = [("a", self.model, a), ("b", self.model, b)]
        self.trial = SimpleNamespace(
            verified_runs=lambda: iter(self.runs), policy=dict(selection=dict(window_runs=2)),
            refs=dict(bad=self.refs, clean=[]), stamp="fixture", expanded_target="code", judge=dict(name="judge"),
            rows=[dict(id="bad", group="pair", split="training"), dict(id="clean", group="pair", split="training"),
                  dict(id="outside", group="other", split="holdout")])

    def test_common_defects_and_false_alarms(self):
        with patch("specforge.service.ask", side_effect=AssertionError("No network")):
            report = variation.measure(self.trial)
        self.assertEqual((report["cases"], report["groups"], report["common_hits"]), (2, 1, 1))
        self.assertEqual(report["changed_counts"], 1)
        self.assertEqual(report["disputed"], 1)
        self.assertEqual(report["metrics"]["a"]["remedy_percent"], 50)
        self.assertEqual(report["variation"]["common_remedy_percent"]["span"], 100)
        self.assertEqual(report["metrics"]["b"]["severity_accuracy"], 0)
        self.assertEqual(report["variation"]["fp"]["span"], 0)
        self.assertEqual(report["variation"]["confirmed_false"]["span"], 1)
        self.assertEqual(report["rules"]["b"]["COMMON-01"]["confirmed_false"], 0)
        self.assertNotIn("file.py", str(report))
        self.assertNotIn("outside", str(report))

    def test_missing_remedy_denominator_is_not_zero(self):
        self.runs[1][2][0] = entry("bad", self.refs)
        result = variation.measure(self.trial)
        self.assertEqual(result["common_hits"], 0)
        for key in ("remedy_percent", "common_remedy_percent", "rule_accuracy", "severity_accuracy"):
            self.assertIsNone(result["variation"][key])
        self.assertEqual(result["metrics"]["b"]["recall"], 0)

    def test_pinned_runs_fail_closed_on_missing_duplicate_or_mixed_sources(self):
        for names in (["a"], ["a", "a"], ["a", "missing"], ["a", "b", "c"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                variation.measure(self.trial, names)
        self.runs.append(("copy", self.model, self.runs[1][2]))
        with self.assertRaises(ValueError):
            variation.measure(self.trial, ["b", "copy"])
        self.runs.append(("new", SimpleNamespace(snapshot="other"), self.runs[0][2]))
        with self.assertRaises(ValueError):
            variation.measure(self.trial)
        with self.assertRaises(ValueError):
            variation.measure(self.trial, ["b", "new"])
        self.assertEqual(list(variation.measure(self.trial, ["a", "b"])["training"]), ["a", "b"])

    def test_constant_and_variable_metrics(self):
        self.assertEqual(variation.spread([5, 5])["span"], 0)
        self.assertEqual(variation.spread([1, 2, 3]), dict(min=1, max=3, span=2, mean=2, sample_sd=1))
