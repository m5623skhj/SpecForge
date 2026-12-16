import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from specforge import edit_comparison as edit
from specforge import preservation as prior


class EditComparisonTests(unittest.TestCase):
    def setUp(self):
        self.original = "COMMON-01 Find changed boundary and empty inputs."
        self.base = {prior.PROMPT: "Review", prior.CATALOG: self.original + "\nCOMMON-02 Other.\n"}

    def change(self, line):
        return self.base | {prior.CATALOG: line + "\nCOMMON-02 Other.\n"}

    def test_edit_shapes(self):
        shorter = self.change(self.original.replace("changed ", ""))
        longer = self.change(self.original + " Check the required outcome.")
        edit.check_edit(self.base, shorter, "delete")
        edit.check_edit(self.base, longer, "clarify")
        for invalid in (self.base, longer, self.change(self.original.replace("empty ", "")),
                        self.change(self.original.replace("changed", "altered")),
                        shorter | {prior.PROMPT: "Another task"}):
            with self.assertRaises(ValueError):
                edit.check_edit(self.base, invalid, "delete")
        with self.assertRaises(ValueError):
            edit.check_edit(self.base, shorter, "clarify")

    def test_new_hits_do_not_replace_old_ones(self):
        refs = {"pr": [dict(defect_id=k, rule=r) for k, r in
                       [("a", prior.RULE), ("b", prior.RULE), ("c", "OTHER")]]}
        def hits(*ids):
            return dict(score=dict(points=dict.fromkeys(ids)))
        rows = [dict(id="pr", arms={"A": hits("a", "c"), "delete": hits("b", "c")}),
                dict(id="pr", arms={"A": hits("b"), "delete": hits("b")})]
        self.assertEqual(edit.retention(rows, refs, "delete", prior.RULE),
                         dict(expected=4, kept=1, lost=1, gained=1, percent=50))
        self.assertEqual(edit.retention(rows, refs, "delete")["kept"], 2)
        self.assertIsNone(edit.retention(rows, refs, "delete", "missing")["percent"])

    def test_three_fresh_reviews_and_one_blind_comparison(self):
        trial = SimpleNamespace(reviewer=Mock(side_effect=lambda r, v, **kw: v),
                                evaluate_reviews=Mock(return_value={}), budget=None)
        row = dict(sha256="hash", group="g")
        versions = {k: {"version": k} for k in edit.METHODS}
        edit.evaluate(trial, versions, row, {"baseline": True}, 1, 0)
        self.assertEqual(trial.reviewer.call_count, 3)
        trial.evaluate_reviews.assert_called_once()
        _, reviews, labels, run, _ = trial.evaluate_reviews.call_args.args
        self.assertEqual(len(reviews), 4)
        self.assertEqual(reviews[labels["A"]], {"baseline": True})
        self.assertEqual(run, 1)
        for key in edit.METHODS:
            self.assertNotIn(key, reviews)
            self.assertEqual(reviews[labels[key]], versions[key])
