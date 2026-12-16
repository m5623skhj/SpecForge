import unittest
from copy import deepcopy

from specforge import profiles, scoring

POLICY = dict(window_runs=3, required_runs=3)


def ref(name="d", line=1):
    return dict(defect_id=name, rule="rule", path="p", line_start=line, line_end=line, severity="P2")


def entry(fix=2, flags=(), text="edit", match="g0"):
    finding = dict(rule="rule", path="p", line=1, severity="P2", fix=text)
    decision = dict(match=match, root_cause=2, fix=fix, remedy_flags=list(flags))
    points = {"d": dict(index=0)} if match == "g0" else {}
    return dict(review=dict(findings=[finding], model="model"), decisions=[decision],
                score=dict(points=points, flags=[]))


def row(run, result):
    return dict(id="pr", run=run, target="code", group="group", arms={"A": result})


class ProfileTests(unittest.TestCase):
    def test_recurrence_scales_to_all_rounds(self):
        self.assertEqual(profiles.classify(["pass"]*2, POLICY), "insufficient")
        self.assertEqual(profiles.classify(["pass"]*3, POLICY), "preserve")
        self.assertEqual(profiles.classify(["fail"]*3, POLICY), "improve")
        votes = ["fail"]*3 + ["pass"]*12
        self.assertEqual(profiles.classify(votes, POLICY), "mixed")
        self.assertEqual(profiles.classify(votes, dict(POLICY, required_runs=2)), "preserve")
        self.assertEqual(profiles.classify(["fail"]*3 + ["absent"], POLICY), "insufficient")

    def test_same_review_different_fix_judgments_do_not_erase_detection(self):
        rows = [row(i, entry(score)) for i, score in enumerate((2, 0, 2), 1)]
        votes = profiles.signals(rows, "A", {"pr": [ref()]}, POLICY)
        states = {x["axis"]: x["state"] for x in votes}
        self.assertEqual(states["repair"], "disputed")
        self.assertEqual(states["detection"], "preserve")
        rows[1]["arms"]["A"]["review"]["findings"][0]["fix"] = "different edit"
        updated = profiles.signals(rows, "A", {"pr": [ref()]}, POLICY)
        self.assertEqual(next(x["state"] for x in updated if x["axis"] == "repair"), "mixed")

    def test_missed_defects_are_not_bad_fixes_or_false_positive_successes(self):
        data = entry(match="false")
        data["review"]["findings"][0]["line"] = 9
        votes = profiles.ballot(data, [ref()], {"rule"})
        self.assertEqual(votes["rule", "d", "detection"], "fail")
        self.assertEqual(votes["rule", "d", "repair"], "absent")
        self.assertEqual(votes["rule", None, "false_positive"], "fail")
        data["review"]["findings"].clear()
        data["decisions"].clear()
        self.assertEqual(profiles.ballot(data, [ref()], {"rule"})["rule", None, "false_positive"], "absent")

    def test_identity_conflict_is_local_to_affected_reference(self):
        data = entry(match="false")
        data["score"]["flags"] = ["identity_conflict"]
        votes = profiles.ballot(data, [ref(), ref("other", 2)], {"rule"})
        self.assertEqual(votes["rule", "d", "detection"], "disputed")
        self.assertEqual(votes["rule", "other", "detection"], "fail")
        self.assertEqual(votes["rule", None, "false_positive"], "disputed")

    def test_group_overlap_and_duplicate_evidence(self):
        def record(group, state, axis):
            return dict(group=group, rule="r", state=state, axis=axis)
        repeated = record("x", "improve", "false_positive")
        obj, = profiles.objectives([repeated, repeated, record("x", "preserve", "detection"),
                                   record("y", "preserve", "detection"), record("z", "mixed", "detection")])
        self.assertEqual(obj["groups"], 1)
        self.assertEqual(obj["overlapping_groups"], 1)
        self.assertEqual(obj["independent_controls"], ["y"])

    def test_repair_only_suppresses_detection_and_tracks_missing_and_risk(self):
        rows = [row(1, entry(2, ["changes_contract"])), row(2, entry(0, text=scoring.MISSING_FIX))]
        report = profiles.profile(rows, "A", {"pr": [ref()]}, repairs_only=True)
        self.assertNotIn("f1", report)
        self.assertEqual(report["missing"], 1)
        self.assertEqual(report["coverage"], 50)
        self.assertEqual(report["flagged_risk"], 50)
        self.assertEqual(report["repair"], 50)
        self.assertIsNone(profiles.percent([]))

    def test_training_only_unique_complete_batches(self):
        source = dict(id="pr", target="code", group="group", split="training")
        batch = [row(1, entry())]
        def check(batches, item=source):
            profiles.validate_batches(batches, [item], ("A",), "model")
        check([batch])
        for split in ("validation", "holdout", "regression"):
            with self.assertRaises(ValueError):
                check([batch], dict(source, split=split))
        with self.assertRaises(ValueError):
            check([batch, [row(2, entry())]])
        with self.assertRaises(ValueError):
            check([[]])
        altered = deepcopy(batch)
        altered[0]["arms"]["A"]["review"]["model"] = "other"
        with self.assertRaises(ValueError):
            check([altered])

    def test_transition_direction_and_separate_rules(self):
        vector = dict(expected=[ref()], changes={"B": dict(defects={"d": dict(
            detected=0, fix=-1, changes_contract=-1, regresses=1)}, false_by_rule={"other": -2})})
        delta = profiles.transitions([vector], "B")
        self.assertEqual(delta["rule"], {"fix_worse": 1, "changes_contract_better": 1, "regresses_worse": 1})
        self.assertEqual(delta["other"], {"false_positive_delta": -2})
