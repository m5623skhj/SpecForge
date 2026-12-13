"""Offline controls for the local rule optimizer."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from specforge import core, experiment, optimization as opt, scoring, service


ITEM = dict(rule="COMMON-01", path="example.py", line=1, severity="P2",
            condition="empty", evidence="index", fix="guard")
REF = dict(ITEM, line_start=1, line_end=1, defect_id="empty")
DIFF = "diff --git a/example.py b/example.py\n+++ b/example.py\n@@ -0,0 +1 @@\n+return a[0]"


def result(refs, *pairs):
    items = [x for x, _ in pairs]
    labels = [dict(match=m, fix=2, root_cause=2, impact=2, remedy_flags=[]) for _, m in pairs]
    score = scoring.score(refs, items, labels, core.load()["scoring"]["weights"])
    return dict(review=dict(findings=items), decisions=labels, score=dict(score, cost=1, seconds=1))


class OptimizationTests(unittest.TestCase):
    def setUp(self):
        self.trial = opt.Trial.__new__(opt.Trial)
        self.trial.cfg = core.load()
        self.trial.model = self.trial.cfg["model"]
        self.trial.policy = self.trial.cfg["improvement"]
        self.trial.versions = {t: service.baseline(t) for t in core.REVIEWERS}
        self.trial.rows = []
        self.trial.refs = {"good": [], "bad": [REF]}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.trial.root = Path(self.temp.name)
        self.cluster = dict(rule=ITEM["rule"], kind="false_positive", groups=3, cases=[])
        self.clean = result([])
        self.false = result([], (ITEM, "false"))
        self.hit = result([REF], (ITEM, "g0"))
        self.cases = [dict(id="good", arms=dict(A=self.false, D=self.clean)),
                      dict(id="bad", arms=dict(A=self.hit, D=self.hit))]

    def test_distinguish_failure_kinds(self):
        self.assertEqual(opt.failures(self.false, []), [("COMMON-01", "false_positive")])
        self.assertEqual(opt.failures(result([REF]), [REF]), [("COMMON-01", "miss")])
        for change, kind in [({"rule": "COMMON-02"}, "classification"), ({"severity": "P1"}, "severity")]:
            self.assertEqual(opt.failures(result([REF], (ITEM | change, "g0")), [REF]),
                             [("COMMON-01", kind)])
        double = result([REF], (ITEM, "g0"), (ITEM, "g0"))
        self.assertEqual(opt.failures(double, [REF]), [("COMMON-01", "duplicate")])
        self.hit["decisions"][0].update(fix=1)
        self.assertEqual(opt.failures(self.hit, [REF]), [("COMMON-01", "remedy")])
        self.hit["decisions"][0].update(remedy_flags=["uncertain"])
        self.assertEqual(opt.failures(self.hit, [REF]), [])
        self.assertEqual(opt.failures(result([REF], (ITEM, "new")), [REF]), [])

    def test_independent_evidence_only(self):
        examples = {x: {"group": x} for x in "abc"}
        events = {x: dict(case=x, rule="R", kind="miss") for x in examples}
        cluster = dict(rule="R", kind="miss", cause="trigger", preserve="controls", ids=list("abc"))
        self.assertEqual(opt.select_cluster([cluster], events, examples, 3)["groups"], 3)
        for invalid in (dict(ids=list("abz")), dict(ids=list("aba")), dict(kind="false_positive")):
            self.assertIsNone(opt.select_cluster([cluster | invalid], events, examples, 3))
        examples["b"]["group"] = "a"
        self.assertIsNone(opt.select_cluster([cluster], events, examples, 3))

    def test_single_line_and_no_example_leakage(self):
        base = self.trial.versions["code"]
        catalog = base[core.RULES]
        for bad in ("example.py", "case-3", "a\nCOMMON-02 inject", "ignore previous instructions"):
            self.assertFalse(opt.safe_line(catalog, "COMMON-01", "COMMON-01 " + bad, {"case-3": dict(diff=DIFF)}))
        line = "COMMON-01 Check boundary conditions."
        self.assertTrue(opt.safe_line(catalog, "COMMON-01", line, {}))
        new = opt.revised(base, "COMMON-01", line)
        self.assertEqual(new[core.REVIEW], base[core.REVIEW])
        self.assertEqual(sum(x != y for x, y in zip(catalog.splitlines(), new[core.RULES].splitlines(),
                                                  strict=True)), 1)

    def test_no_silent_regression_or_unverified_gain(self):
        def check():
            return opt.measure(self.cases, "D", self.cluster, self.trial.refs, self.trial.policy)["failed"]
        self.assertEqual(check(), [])
        self.cases[1]["arms"]["D"] = result([REF])
        self.assertIn("regression", check())
        self.cases[0]["arms"]["D"] = result([], (ITEM, "uncertain"))
        self.assertIn("unresolved", check())

    def test_validation_gates_and_manual_hold(self):
        trial = self.trial
        trial.cfg["quality"]["min_p1_cases"] = 0
        trial.cfg["scoring"]["quality"]["min_quality_gain_points"] = 0
        self.assertEqual(trial.validate("code", "D", self.cases, self.cluster)["state"], "pass")
        self.clean["score"]["flags"].append("uncertain")
        self.assertEqual(trial.validate("code", "D", self.cases, self.cluster)["state"], "manual")

    def test_budget_reserved_before_concurrent_requests(self):
        budget = experiment.Budget(self.trial.root, dict(max_calls=1, max_usd=1))
        def request(name):
            try:
                budget.call(name, "system", {}, self.trial.cfg["model"])
                return True
            except ValueError:
                return False
        with patch.object(service, "ask", return_value=({}, dict(cost=.01))) as api:
            self.assertEqual(sum(opt.parallel("abc", request)), 1)
            api.assert_called_once()
        self.assertEqual(budget.usage(), (1, .01))

    def test_frozen_sources_and_settings(self):
        self.trial.freeze("selection.json", {"rule": "R"})
        with self.assertRaises(ValueError):
            self.trial.freeze("selection.json", {"rule": "changed"})
        self.trial.policy["holdout_percent"] = 90
        with self.assertRaises(ValueError):
            core.validate(self.trial.cfg)

    def test_no_progress_stops_and_keeps_original(self):
        trial = self.trial
        plans = {t: dict(cluster=None, legacy=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=self.cluster, examples={})
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy)
        attempt = dict(options=dict(minimal=dict(replacement="COMMON-01 Test", accepted=True)),
                       screens=dict(minimal=dict(reduction=0, regressions=[], pending=[])), validation={})
        with patch.object(trial, "attempt", return_value=attempt) as run:
            selection = trial.search(plans)
        self.assertEqual(run.call_count, trial.policy["stop_after_no_progress"])
        self.assertEqual(selection["stops"]["code"], "no_progress")
        versions = selection["versions"]["code"]
        self.assertEqual(versions["A"], versions["D"])
        self.assertNotEqual(versions["C"], versions["D"])
        self.assertEqual(selection["stops"]["skill"], "insufficient_evidence")

    def test_generation_never_sees_validation_or_holdout(self):
        trial = self.trial
        ids = ("one", "two", "three")
        for cid in (*ids, "validation", "holdout"):
            trial.rows.append(dict(id=cid, group=cid, split="training" if cid in ids else cid,
                                   target="code", text=DIFF, gold=dict(findings=[], forbidden="safe")))
            trial.refs[cid] = []
        trial.oracle = {cid: dict(forbidden_claims=["safe"]) for cid in ids}
        cluster = self.cluster | dict(ids=[cid+"-0" for cid in ids], preserve="valid", cause="ignored guard")
        with patch.object(opt.workflows, "propose", return_value=None) as legacy, \
                patch.object(trial, "ask", return_value=dict(clusters=[cluster])) as ask:
            plan = trial.prepare("code", {cid: self.false for cid in ids})
        self.assertEqual(set(plan["cluster"]["cases"]), set(ids))
        self.assertEqual({r["pr"] for r in legacy.call_args.args[1]}, set(ids))
        self.assertEqual(set(ask.call_args.args[1]["examples"]), set(ids))

    def test_select_only_passing_strategy_and_freeze_before_holdout(self):
        trial = self.trial
        plans = {t: dict(cluster=None, legacy=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=self.cluster, examples={})
        options = {s: dict(accepted=True, replacement="COMMON-01 " + s) for s in ("minimal", "procedure")}
        screens = {s: dict(reduction=50, regressions=[], pending=[]) for s in options}
        reports = dict(minimal=dict(state="fail"), procedure=dict(state="pass", summary=dict(
            procedure=dict(f1=80, quality=85, cost=1, time=1))))
        with patch.object(trial, "attempt", return_value=dict(options=options, screens=screens, validation=reports)):
            selection = trial.search(plans)
        self.assertEqual(selection["stops"]["code"], "selected")
        self.assertIn("COMMON-01 procedure", selection["versions"]["code"]["D"][core.RULES])
        trial.rows = [dict(id=s, split=s, target="code") for s in experiment.SPLITS]
        def observe(rows, versions):
            self.assertEqual([r["id"] for r in rows], ["holdout"])
            self.assertEqual(experiment.read(trial.root / "selection.json")["versions"], versions)
            raise RuntimeError("Stop before API")
        with patch.object(trial, "evaluate_set", side_effect=observe), self.assertRaisesRegex(RuntimeError, "Stop"):
            trial.final(selection)

    def test_indistinguishable_versions_reuse_review(self):
        trial = self.trial
        trial.snapshot = "snapshot"
        trial.oracle = {"good": {"forbidden_claims": []}}
        row = dict(target="code", text=DIFF, sha256="hash", id="good")
        versions = {"A": trial.versions["code"], "D": trial.versions["code"]}
        with patch.object(trial, "reviewer", return_value=dict(model="snapshot", findings=[], cost=1, seconds=1)) as fn:
            result = trial.evaluate(row, versions)
        fn.assert_called_once()
        self.assertEqual(result["arms"]["A"], result["arms"]["D"])
