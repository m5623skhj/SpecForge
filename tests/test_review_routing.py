import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from specforge import review_routing as routing


def section(name, line):
    return (f"diff --git a/{name}.py b/{name}.py\n--- /dev/null\n+++ b/{name}.py\n"
            f"@@ -0,0 +1,1 @@\n+{line}\n")


def reply(**extra):
    return dict(model="sample", tokens=12, cost=.01, seconds=1.5, findings=[]) | extra


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.consumer = section("consumer", "from source import value")
        self.independent = section("util", "n = 1")
        self.source = section("source", "value = 2")
        self.text = self.consumer + self.independent + self.source

    def test_partitions_keep_original_order_and_group_nonadjacent_import(self):
        splits = routing.partitions(self.text)
        self.assertEqual(splits["batch"], [self.text])
        self.assertEqual(splits["file"], [self.consumer, self.independent, self.source])
        self.assertEqual(splits["group"], [self.consumer + self.source, self.independent])
        with self.assertRaises(ValueError):
            routing.partitions(self.text.replace("from source", "from external"))

    def test_merge_preserves_duplicates_and_missing_fix_offsets(self):
        item = dict(path="consumer.py")
        merged = routing.combine([reply(findings=[item, item]), reply(findings=[item], missing_fix=[0])])
        self.assertEqual(merged["findings"], [item]*3)
        self.assertEqual(merged["missing_fix"], [2])
        self.assertEqual(merged["tokens"], 24)
        self.assertEqual(merged["seconds"], 3)
        self.assertEqual(merged["cost"], .02)
        with self.assertRaises(ValueError):
            routing.combine([reply(), reply(model="other")])

    def test_independent_requests_and_one_blind_grading_on_full_diff(self):
        trial = SimpleNamespace(budget=None, model={}, evaluate_reviews=Mock(return_value={}))
        row = dict(id="test", sha256="abc", group="g", text=self.text)
        with patch.object(routing.experiment, "review_one", return_value=reply()) as invoke:
            routing.evaluate(trial, {}, row, routing.partitions(self.text), 1, 1)
        self.assertEqual(len({c.args[1] for c in invoke.call_args_list}), 6)
        self.assertEqual([c.args[0]["text"] for c in invoke.call_args_list].count(self.independent), 2)
        trial.evaluate_reviews.assert_called_once()
        original, reviews, labels, _, _ = trial.evaluate_reviews.call_args.args
        self.assertEqual(original, row)
        self.assertEqual([reviews[labels[k]]["calls"] for k in routing.MODES], [1, 3, 2])

    def test_comparison_uses_unmodified_batch_as_control_in_both_gates(self):
        def arm():
            return dict(review=reply(calls=1), decisions=[], score=dict(flags=[], points={}))
        arms = {mode: arm() for mode in routing.MODES}
        result = dict(arms=arms, id="x", run=1)
        with patch.object(routing.replication, "compare", return_value={}) as gate:
            routing.report([result], {"x": []}, {})
        self.assertEqual(gate.call_count, 2)
        for call, mode in zip(gate.call_args_list, ("file", "group")):
            self.assertIs(call.args[0][0]["arms"]["A"], arms["batch"])
            self.assertIs(call.args[0][0]["arms"]["C"], arms[mode])
            self.assertEqual(call.args[2], routing.preservation.CLUSTER)
