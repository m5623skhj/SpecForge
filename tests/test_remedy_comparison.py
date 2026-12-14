"""Offline guarantees for the independent fix stage."""
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from specforge import core, remedy_comparison as fixes, replication, scoring


ITEM = dict(path="x.py", line=1, rule="PROJECT-01", severity="P2",
            condition="wrong result", evidence="returns 1", fix="original")
REVIEW = dict(findings=[ITEM], cost=1, seconds=2, tokens=10, model="test")
ROW = dict(id="case", target="code", text="diff", sha256="hash", gold="secret answer")


class RemedyTests(unittest.TestCase):
    def test_generator_gets_no_fix_labels_or_answers(self):
        budget = Mock()
        budget.call.return_value = dict(fix="replacement"), dict(cost=.25, seconds=1, tokens=3, model="test")
        before = deepcopy(REVIEW)
        after = fixes.propose(ROW, REVIEW, 1, "skill", {}, budget)
        payload = budget.call.call_args.args[2]
        self.assertEqual(payload, dict(diff="diff", target="code",
                                       finding={k: v for k, v in ITEM.items() if k != "fix"}))
        self.assertEqual(REVIEW, before)
        self.assertEqual(after["findings"], [dict(ITEM, fix="replacement")])
        self.assertEqual((after["cost"], after["seconds"], after["tokens"]), (1.25, 3, 13))
        budget.call.return_value = dict(fix="replacement", rule="OTHER"), dict(model="test")
        with self.assertRaises(ValueError):
            fixes.propose(ROW, REVIEW, 2, "skill", {}, budget)

    def test_no_finding_no_call(self):
        budget = Mock()
        empty = dict(REVIEW, findings=[])
        self.assertEqual(fixes.propose(ROW, empty, 1, "skill", {}, budget), empty)
        budget.call.assert_not_called()

    def test_false_alarm_is_processed_but_no_credit_is_awarded(self):
        budget = Mock()
        budget.call.return_value = dict(fix="proposal"), dict(cost=.1, seconds=1, tokens=4, model="test")
        cfg = core.load()
        candidate = fixes.propose(ROW, REVIEW, 1, "skill", {}, budget)
        decisions = [dict(match="false", fix=0)]
        source = dict(review=REVIEW, decisions=decisions,
                      score=scoring.score([], [ITEM], decisions, cfg["scoring"]["weights"]))
        trial = SimpleNamespace(cfg=cfg, trial=SimpleNamespace(refs={"case": []}), adjudicate=Mock())
        pair = fixes.judge_pair(trial, ROW, 1, source, candidate)
        budget.call.assert_called_once()
        trial.adjudicate.assert_not_called()
        self.assertEqual(pair["C"]["score"]["fp"], 1)
        self.assertEqual(pair["C"]["score"]["fix_units"], 0)
        candidate["findings"][0]["line"] = 99
        with self.assertRaisesRegex(ValueError, "Only the fix"):
            fixes.judge_pair(trial, ROW, 1, source, candidate)

    def test_all_rules_are_counted_only_for_the_fix_only_objective(self):
        refs = [dict(ITEM, defect_id="d1"), dict(ITEM, rule="OTHER", defect_id="d2")]
        failed = dict(review=dict(findings=[]), decisions=[], score=dict(points={}))
        self.assertEqual(replication.objective(failed, refs, fixes.OBJECTIVE), (0, 2))
        specific = dict(kind="remedy", rule="OTHER")
        self.assertEqual(replication.objective(failed, refs, specific), (0, 1))
        self.assertEqual(replication.objective(failed, refs, dict(kind="miss", rule=None)), (0, 0))

    def test_matching_and_duplicate_winner_stay_fixed_even_if_judge_disagrees(self):
        cfg = core.load()
        ref = dict(ITEM, line_start=1, line_end=1, defect_id="d", root_cause="cause",
                   impact="impact", expected_fix="solution", acceptable_alternatives=[])
        review = dict(REVIEW, findings=[ITEM, ITEM])
        decisions = [dict(match="g0", fix=i, root_cause=2, impact=2, remedy_flags=[]) for i in (2, 0)]
        score = scoring.score([ref], review["findings"], decisions, cfg["scoring"]["weights"])
        source = dict(review=review, decisions=decisions, score=score)
        candidate = dict(review, findings=[dict(ITEM, fix="new"), dict(ITEM, fix="other")])
        def judge(payload, lookup, cid, run):
            self.assertTrue(all(f["assigned_defect"] == "g0" and "arm" not in f for f in payload["findings"]))
            return {(arm, k): dict(match="false" if arm == "C" and k == 0 else "g0",
                                   fix=2, remedy_flags=[], alternatives=[]) for arm, k in lookup}
        trial = SimpleNamespace(cfg=cfg, trial=SimpleNamespace(refs={"case": [ref]}), adjudicate=judge)
        pair = fixes.judge_pair(trial, ROW, 1, source, candidate)
        self.assertEqual(pair["A"]["score"]["fix_units"], 2)
        self.assertEqual(pair["C"]["score"]["fix_units"], 0)
        self.assertEqual(pair["C"]["score"]["tp"], 1)
        self.assertEqual(pair["C"]["score"]["points"]["d"]["index"], 0)
        self.assertIn("remedy_uncertain", pair["C"]["score"]["flags"])
        self.assertEqual(replication.objective(pair["C"], [ref], fixes.OBJECTIVE), (0, 1))
        self.assertEqual(decisions[0]["fix"], 2)
