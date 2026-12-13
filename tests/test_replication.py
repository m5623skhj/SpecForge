"""Controls for paired trials. No external requests or private fixtures."""
import unittest
from unittest.mock import Mock, patch

from specforge import core, optimization, replication as rep, scoring

ITEM = dict(rule="PROJECT-01", severity="P2", path="item.py", line=1, condition="wrong",
            fix="correct", evidence="statement")
REF = dict(ITEM, defect_id="d", line_start=1, line_end=1)
CLUSTER = dict(rule=ITEM["rule"], kind="classification")


def result(refs, *pairs):
    findings = [item for item, _ in pairs]
    labels = [dict(match=m, fix=2, root_cause=2, impact=2, remedy_flags=[]) for _, m in pairs]
    score = scoring.score(refs, findings, labels, core.load()["scoring"]["weights"])
    return dict(review=dict(findings=findings), decisions=labels, score=dict(score, seconds=1, cost=1))


class ReplicationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.cfg["quality"]["min_p1_cases"] = 0
        self.trial = rep.Replication.__new__(rep.Replication)
        self.trial.cfg = self.cfg
        self.trial.policy = self.cfg["improvement"]["replication"]
        self.good = result([REF], (ITEM, "g0"))
        self.bad = result([REF], (ITEM | {"rule": "COMMON-01"}, "g0"))
        self.clean = result([])
        self.refs = {"clear": [], **{str(i): [REF] for i in range(3)}}
        self.rows = [dict(id=k, group=k, run=run, target="code",
                          arms=dict(A=self.bad, C=self.good) if refs else dict(A=self.clean, C=self.clean))
                     for run in range(1, 4) for k, refs in self.refs.items()]

    def test_six_objectives(self):
        def value(kind, entry, refs=None):
            return rep.objective(entry, [REF] if refs is None else refs, CLUSTER | dict(kind=kind))
        self.assertEqual(value("classification", self.bad), (0, 1))
        self.assertEqual(value("miss", self.bad), (1, 1))
        self.assertEqual(value("miss", result([REF])), (0, 1))
        self.assertEqual(value("severity", result([REF], (ITEM | dict(severity="P3"), "g0"))), (0, 1))
        self.assertEqual(value("duplicate", result([REF], (ITEM, "g0"), (ITEM, "g0"))), (0, 1))
        self.assertEqual(value("false_positive", result([], (ITEM, "false")), []), (0, 1))
        self.good["decisions"][0]["fix"] = 1
        self.assertEqual(value("remedy", self.good), (.5, 1))

    def test_classification_can_improve_at_constant_f1(self):
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertEqual(report["state"], "pass")
        self.assertEqual(report["gain_pp"], 100)
        self.assertEqual(report["summary"]["C"]["f1"], report["summary"]["A"]["f1"])
        self.assertFalse(rep.unstable(report))

    def test_remedy_protection_is_independent_of_classification_gain(self):
        for flag in ("changes_contract", "regresses"):
            with self.subTest(flag=flag):
                self.good["score"]["flags"] = ["remedy_mixed", "remedy_" + flag]
                report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
                self.assertEqual(report["gain_pp"], 100)
                self.assertEqual(report["state"], "reject")
                self.assertIn("remedy_" + flag, report["failed"])
                self.assertEqual(report["remedies"]["affected"][flag], ["0", "1", "2"])
        for flag in ("uncertain", "mixed"):
            self.good["score"]["flags"] = ["remedy_" + flag]
            self.assertEqual(rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["state"], "manual")

    def test_partial_and_zero_remedies(self):
        self.good["score"]["fix_units"] = 1
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertEqual(report["remedies"]["after"], 50)
        self.assertIn("remedy_drop", report["failed"])
        self.cfg["scoring"]["quality"]["max_remedy_drop_pp"] = 50
        self.assertEqual(rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["state"], "pass")
        self.good["score"]["fix_units"] = 0
        self.bad["score"]["fix_units"] = 0
        self.assertIn("remedy_floor", rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["failed"])

    def test_improved_detection_with_mixed_contract_fix_cannot_auto_pass(self):
        # Baseline misses this noncritical defect on every run. All other hits are partial.
        self.bad["score"]["fix_units"] = 1
        for row in self.rows:
            if row["id"] != "0":
                continue
            row["arms"]["A"] = result([REF])
            new = row["arms"]["C"] = result([REF], (ITEM, "g0"))
            new["decisions"][0].update(fix=1, remedy_flags=["mixed", "changes_contract"],
                                       alternatives=[dict(score=2, changes_contract=False),
                                                     dict(score=0, changes_contract=True)])
            score = scoring.score([REF], [ITEM], new["decisions"], self.cfg["scoring"]["weights"])
            # Exercise migration from frozen evidence as well as current-format records.
            if row["run"] == 1:
                score.pop("risks")
            new["score"] = dict(score, cost=1, seconds=1)
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertEqual(report["performance"]["state"], "improved")
        self.assertEqual(report["state"], "manual")
        self.assertEqual(len(report["remedies"]["review"]), 3)
        self.assertEqual(report["remedies"]["blocked"], [])
        self.assertIn("remedy_changes_contract", report["manual"])

    def test_small_recall_loss_needs_review_not_automatic_promotion(self):
        # Twenty defect opportunities with one ordinary miss, while removing five false alarms.
        refs = {str(i): [REF] for i in range(4)}
        refs["clean"] = []
        rows = []
        for run in range(1, 6):
            for cid in refs:
                if cid == "clean":
                    arms = dict(A=result([], (ITEM, "false")), C=self.clean)
                else:
                    arms = dict(A=self.bad, C=self.good)
                rows.append(dict(id=cid, group=cid, run=run, target="code", arms=arms))
        rows[0]["arms"]["C"] = result([REF])
        def check(regression=False):
            return rep.compare(rows, refs, CLUSTER, self.cfg, regression)
        self.assertEqual(check()["state"], "manual")
        self.assertEqual(check()["manual"], ["transient_recall"])
        self.assertEqual(check()["missed_runs"], {"0": 1})
        self.assertIn("recall", check(True)["failed"])
        self.cfg["scoring"]["quality"]["max_recall_review_drop_pp"] = 0
        self.assertEqual(check()["state"], "fail")
        self.cfg["scoring"]["quality"]["max_recall_review_drop_pp"] = 10
        rows[5]["arms"]["C"] = result([REF])
        self.assertIn("recall", check()["failed"])
        rows[0]["arms"]["C"]["score"]["missed"] = ["critical"]
        self.assertEqual(check()["state"], "reject")

    def test_guard_range_and_snapshot(self):
        original = scoring.measurement_config(core.load())
        for key in ("min_remedy_percent", "max_remedy_drop_pp", "max_recall_review_drop_pp"):
            cfg = core.load()
            cfg["scoring"]["quality"][key] = 101
            with self.assertRaises(ValueError):
                core.validate(cfg)
            cfg["scoring"]["quality"][key] = 23
            self.assertEqual(scoring.measurement_config(cfg), original)
        cfg["scoring"]["weights"]["fix"] = 0
        self.assertNotEqual(scoring.measurement_config(cfg), original)

    def test_independent_group_and_variability_checks(self):
        for r in self.rows:
            if r["run"] != 1:
                r["arms"]["C"] = r["arms"]["A"]
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertTrue(rep.unstable(report))
        self.assertIn("target_gain", report["failed"])
        for r in self.rows:
            r["group"] = "same"
        self.assertIn("insufficient_groups", rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["manual"])

    def test_p1_in_one_run_vetoes_and_other_losses_need_repetition(self):
        old = self.rows[1]["arms"]["C"]
        self.rows[1]["arms"]["C"] = result([REF])
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertEqual(report["regressions"], [])
        self.assertTrue(rep.unstable(report))
        self.rows[1]["arms"]["C"]["score"]["missed"] = ["critical"]
        self.assertEqual(rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["state"], "reject")
        self.rows[1]["arms"]["C"] = old
        for r in self.rows:
            if r["id"] == "0" and r["run"] != 2:
                r["arms"]["C"] = result([REF])
        self.assertEqual(rep.compare(self.rows, self.refs, CLUSTER, self.cfg)["regressions"], ["0"])

    def test_missing_evidence_rechecked_in_isolation(self):
        t = self.trial
        t.trial = Mock(prompt="verify", judge={"name": "judge"})
        first, second = (dict(ITEM, id=f"f{i}") for i in range(2))
        payload = dict(findings=[first, second], defects=[])
        def fact(key, quote):
            return dict(id=key, defect="false", cause="absent", effect="absent", quote=quote,
                        why="unsupported", options=[])
        t.budget = Mock()
        t.budget.call.side_effect = [
            (dict(facts=[fact("f0", "wrong"), fact("f1", "invented")]), {"model": "judge"}),
            (dict(facts=[fact("f1", "statement")]), {"model": "judge"})]
        out = t.adjudicate(payload, ["a", "b"], "case", 1)
        self.assertEqual(out["a"]["checks"], 1)
        self.assertEqual(out["b"]["checks"], 2)
        self.assertEqual(t.budget.call.call_args.args[2], dict(findings=[second], defects=[]))

    def test_independent_keys_and_no_leakage(self):
        old = dict(id="a", group="parent", sha256="one")
        new = dict(id="b", group="new", sha256="two", target="code", gold=dict(findings=[]))
        pair = dict(new, id="c", sha256="three", gold=dict(findings=[REF]))
        rep.check_sources([old], [new, pair])
        with self.assertRaisesRegex(ValueError, "clean and a defective"):
            rep.check_sources([old], [new])
        for field in old:
            with self.assertRaisesRegex(ValueError, "Reused discovery"):
                rep.check_sources([old], [new | {field: old[field]}, pair])
        trial = optimization.Trial.__new__(optimization.Trial)
        trial.budget, trial.model = Mock(), {}
        with patch.object(rep.exp, "review_one") as review:
            for i in (1, 2, 1):
                trial.reviewer(old, {"skill": "same"}, i)
        names = [c.args[1] for c in review.call_args_list]
        self.assertNotEqual(names[0], names[1])
        self.assertEqual(names[0], names[2])

    def test_diagnostic_holdout_never_promotes_rejected_candidates(self):
        self.assertEqual(rep.outcome_for([dict(state=s) for s in ("reject","pass","pass")]), "reject")
        self.assertEqual(rep.outcome_for([dict(state=s) for s in ("pass","manual","pass")]), "manual")
        self.trial.policy["max_runs"] = 2
        with self.assertRaises(ValueError):
            core.validate(self.cfg)

    def test_repeat_only_unstable_targets(self):
        trial = self.trial
        trial.rows = [dict(target=t, split="validation") for t in core.REVIEWERS]
        trial.trial = Mock()
        trial.clusters = {t: CLUSTER for t in core.REVIEWERS}
        trial.root = rep.DATA
        def batch(rows, runs):
            return [dict(target=row["target"], run=i) for row in rows for i in runs]
        def evaluate(rows, *args):
            values = list(range(len(rows))) if rows[0]["target"] == "skill" else [0]*len(rows)
            return dict(rates=dict(A=values, C=values), pending=[], intermittent=[])
        with patch.object(trial, "batch", side_effect=batch) as calls, \
                patch.object(rep, "compare", side_effect=evaluate), patch.object(rep, "write"):
            trial.stage("validation")
        self.assertEqual(calls.call_count, 2)
        rows, runs = calls.call_args.args
        self.assertEqual([r["target"] for r in rows], ["skill"])
        self.assertEqual(list(runs), [4, 5])

    def test_cannot_promote_a_partial_batch(self):
        with self.assertRaisesRegex(ValueError, "Missing or duplicate"):
            rep.compare(self.rows[:-1], self.refs, CLUSTER, self.cfg)
        one = [x for x in self.rows if x["run"] == 1]
        self.assertIn("insufficient_runs", rep.compare(one, self.refs, CLUSTER, self.cfg, True)["manual"])

    def test_unresolved_review_blocks_selection(self):
        self.rows[1]["arms"]["C"] = result([REF], (ITEM, "uncertain"))
        report = rep.compare(self.rows, self.refs, CLUSTER, self.cfg)
        self.assertEqual(report["state"], "manual")
        self.assertTrue(rep.unstable(report))
