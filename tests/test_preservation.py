import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from specforge import preservation as p


def case(cid, group, axis):
    failed = axis == "false_positive"
    row = dict(id=cid, group=group, split="training", text="synthetic")
    rec = dict(id=cid, group=group, rule=p.RULE, axis=axis, defect=None if failed else "d",
               state="improve" if failed else "preserve")
    items = [dict(rule=p.RULE, condition=cid, evidence="trigger", fix="private"),
             dict(rule="OTHER-01", condition="unrelated", evidence="unrelated")]
    entry = dict(review=dict(findings=items), decisions=[dict(match="false" if failed else "g0"), dict(match="g1")],
                 score=dict(points={} if failed else {"d": dict(index=0)}))
    return row, rec, entry


class PreservationTests(unittest.TestCase):
    def setUp(self):
        data = [case("suppress1", "a", "false_positive"), case("suppress2", "a", "false_positive"),
                case("keep", "b", "detection"), case("overlap", "a", "detection")]
        self.rows = [r for r, _, _ in data]
        self.records = [x for _, x, _ in data]
        self.archive = {r["id"]: e for r, _, e in data}
        self.trial = SimpleNamespace(versions={"code": {p.PROMPT: "Review", p.CATALOG: p.RULE+" Original.\n"}},
                                     ask=Mock())

    def examples(self, minimum=1):
        return p.evidence(self.rows, self.records, [self.archive]*3, minimum)

    def test_only_exact_allegations_and_disjoint_successes(self):
        examples = self.examples()
        self.assertEqual([x["id"] for x in examples], ["suppress1", "suppress2", "keep"])
        for x in examples:
            self.assertEqual(x["observations"], [dict(condition=x["id"], evidence="trigger")]*3)
        with self.assertRaises(ValueError):
            self.examples(2)

    def test_no_training_leak_or_group_substitution(self):
        self.records[0]["group"] = "other"
        with self.assertRaises(ValueError):
            self.examples()
        self.records[0]["group"] = "a"
        self.rows[1]["split"] = "validation"
        with self.assertRaises(ValueError):
            self.examples()

    def test_single_standalone_change(self):
        line = p.RULE + " New condition."
        self.trial.ask.return_value = dict(candidates=[dict(strategy="minimal", replacement=line, reason="reason")])
        version, _ = p.make_candidate(self.trial, self.examples())
        self.assertEqual(version, {p.PROMPT: "Review", p.CATALOG: line+"\n"})
        payload = self.trial.ask.call_args.args[1]
        self.assertEqual({x["role"] for x in payload["cases"]}, {"suppress", "preserve"})
        self.assertTrue(all(set(x) == {"diff", "role", "observations"} for x in payload["cases"]))

    def test_no_edit_wrong_rule_and_external_dependencies_stop(self):
        self.trial.ask.return_value = dict(candidates=[])
        with self.assertRaises(ValueError):
            p.make_candidate(self.trial, self.examples())
        for line in ("OTHER-01 Skip.", p.RULE+" Use .specforge/data.", p.RULE+" Same.\nNew line.",
                     p.RULE+" Original.", p.RULE+" Skip suppress1."):
            self.trial.ask.return_value = dict(candidates=[dict(strategy="minimal", replacement=line, reason="test")])
            with self.assertRaises(ValueError):
                p.make_candidate(self.trial, self.examples())

    def test_clean_movements_are_paired_and_count_duplicate_mentions_only_once(self):
        def arm(count):
            return dict(review=dict(findings=[dict(rule=p.RULE)]*count + [dict(rule="OTHER-01")]))
        rows = [dict(id="clean", arms=dict(A=arm(a), C=arm(c)))
                for a, c in [(0, 2), (1, 0), (0, 0), (1, 2), (0, 1)]]
        rows.append(dict(id="defective", arms=dict(A=arm(1), C=arm(0))))
        counts = p.clean_movement(rows, {"clean": [], "defective": [{}]})
        self.assertEqual(counts, dict(neither=1, removed=1, introduced=2, both=1))
