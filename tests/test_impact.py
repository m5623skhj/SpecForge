import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from specforge import code_diagnostics as diag, core, experiment, impact, portable, scoring, service


class ImpactTests(unittest.TestCase):
    def test_only_finding_contract_changes(self):
        text = diag.EVIDENCE + "\n" + impact.ORIGINAL
        base = service.baseline() | {core.REVIEW: text}
        new = impact.candidate(base)
        self.assertEqual(portable.changes(base, new), [core.REVIEW])
        self.assertEqual(new[core.REVIEW].replace(impact.FORMAT, impact.ORIGINAL), text)
        for other in (diag.STRUCTURED + impact.ORIGINAL, text + impact.ORIGINAL, new[core.REVIEW]):
            with self.assertRaises(ValueError):
                impact.candidate(base | {core.REVIEW: other})

    def test_blind_judge_gets_only_supplied_evidence(self):
        parts = dict(source="return 0", expected="1", actual="0", impact="caller loses one item")
        item = dict(path="x.py", rule="COMMON-01", severity="P2", line=2,
                    condition="one item", evidence=parts, fix="return the count")
        raw = dict(checks=[dict(impact="hidden")], findings=[item])
        decoded = impact.decode(raw)
        self.assertEqual(raw["findings"][0]["evidence"], parts)
        self.assertEqual(impact.decode(decoded), decoded)
        review = dict(findings=experiment.parse_findings(decoded))
        payload, _ = scoring.blind(dict(text="diff", sha256="abc"), [], {"arm1": review}, [])
        finding, = payload["findings"]
        self.assertEqual(finding["evidence"], "source: return 0\nexpected: 1\nactual: 0\nimpact: caller loses one item")
        self.assertEqual(set(finding), {"id", "path", "condition", "evidence", "fix"})
        self.assertNotIn("hidden", str(payload))

    def test_missing_impact_is_neither_filled_nor_filtered(self):
        raw = dict(checks=[dict(impact="private")], findings=[
            dict(evidence=dict(source="line", impact=None)), dict(evidence="legacy")])
        self.assertEqual([x["evidence"] for x in impact.decode(raw)["findings"]], ["source: line", "legacy"])
        self.assertEqual(impact.decode({"findings": []}), {"findings": []})
        self.assertNotIn("findings", impact.decode({}))

    def test_v137_only_and_one_fresh_review(self):
        row = dict(id="x", group="g", sha256="abc")
        fresh = dict(findings=[])
        saved = dict(run=2, arms=dict(C=dict(review=dict(model="control"))))
        local = SimpleNamespace(evaluate_reviews=Mock(return_value=dict(id="x")))
        with patch.object(impact.prior, "scoped", return_value=local), patch.object(
                diag, "review", return_value=(fresh, {})) as review:
            impact.evaluate(None, {"version": "new"}, row, saved)
        review.assert_called_once_with(local, row, {"version": "new"}, 2, decode=impact.decode)
        _, blind, labels, _, _ = local.evaluate_reviews.call_args.args
        self.assertIs(blind[labels["A"]], saved["arms"]["C"]["review"])
        self.assertIs(blind[labels["C"]], fresh)

    def test_impact_pairs_use_defect_id_not_finding_order(self):
        old = dict(score=dict(points=dict(shared=dict(index=0), lost=dict(index=1))),
                   decisions=[dict(impact=1), dict(impact=2)])
        new = dict(score=dict(points=dict(shared=dict(index=1), gained=dict(index=0))),
                   decisions=[dict(impact=0), dict(impact=2)],
                   review=dict(findings=[{}, dict(parts=dict(source="text", impact="effect"))]))
        report = impact.diagnostics([dict(arms=dict(A=old, C=new))])
        self.assertEqual(report["matched_impact"], {"1->2": 1})
        self.assertEqual(report["fields"]["findings"], 2)
        self.assertEqual(report["fields"]["impact"], 1)
