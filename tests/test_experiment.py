"""No private fixtures, network or API credentials required."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from specforge import core, experiment as exp, service


def issue(line):
    return dict(path="x.cpp", line=line, rule="COMMON-01", severity="P2",
                condition="empty", evidence="access", fix="guard")


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = core.load()
        self.cfg["experiment"] = dict(max_calls=111, max_usd=1, max_completion_tokens=1024)
        self.cfg["model"].update(name="gpt-4.1-mini", input_price=.4, output_price=1.6)
        self.cfg["batch"]["min_evidence_prs"] = 2

    def test_range_exact_priority_and_duplicates(self):
        gold = dict(issue(3), line_start=2, line_end=4)
        self.assertEqual(exp.match([gold], [issue(2), issue(3)]), {0: 1})
        row = dict(gold=dict(findings=[gold]))
        score = exp.grade(row, [issue(2), issue(3), issue(10)])
        self.assertEqual((score["tp"], score["fp"], score["duplicate"]), (1, 2, 1))
        self.assertEqual(exp.grade(row, [issue(4)])["tp"], 1)
        self.assertEqual(exp.grade(row, [issue(5)])["fn"], 1)
        self.assertEqual(exp.grade(row, [dict(issue(3), severity="P3")])["full"], 0)

    @patch("specforge.service.ask")
    def test_ledger_resume_and_limits(self, ask):
        ask.return_value = ({"findings": []}, {"cost": .01})
        budget = exp.Budget(self.root, {"max_calls": 1, "max_usd": 1})
        args = ("prompt", {}, self.cfg["model"])
        budget.call("id", *args)
        budget.call("id", *args)
        with self.assertRaisesRegex(ValueError, "Frozen"):
            budget.call("id", "new prompt", {}, self.cfg["model"])
        with self.assertRaisesRegex(ValueError, "limit"):
            budget.call("id2", *args)
        budget.limits.update(max_calls=2, max_usd=.01)
        with self.assertRaisesRegex(ValueError, "limit"):
            budget.call("id2", *args)
        ask.assert_called_once()

    @patch("specforge.service.ask", side_effect=TimeoutError())
    def test_no_retry_on_ambiguous_failure(self, ask):
        budget = exp.Budget(self.root, self.cfg["experiment"])
        args = ("id", "prompt", {}, self.cfg["model"])
        with self.assertRaises(TimeoutError):
            budget.call(*args)
        with self.assertRaisesRegex(ValueError, "Unfinished"):
            budget.call(*args)
        ask.assert_called_once()

    def test_split_leakage(self):
        text = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1 @@\n+test\n"
        meta = dict(id="t1", group="same", target="code", split="training", sha256=core.digest(text))
        exp.write(self.root / "manifest.json", [meta, dict(meta, id="t2", split="holdout")])
        exp.write(self.root / "gold/training/t1.json", dict(meta, findings=[], forbidden="safe"))
        path = self.root / "inputs/training/t1.diff"
        path.parent.mkdir(parents=True)
        path.write_bytes(text.encode())
        with self.assertRaisesRegex(ValueError, "leaks"):
            exp.dataset(self.root)

    @patch("specforge.service.ask")
    def test_full_trial_blind_holdout_and_unchanged_reuse(self, ask):
        rows = []
        for target, (_, catalog) in core.REVIEWERS.items():
            for i, split in enumerate(("training", "training", "validation", "holdout")):
                rule = next(s.split()[0] for s in service.baseline(target)[catalog].splitlines()
                            if s.startswith(("COMMON-", "SKILL-", "SPEC-")))
                ref = dict(issue(2), rule=rule, reason="hidden" + split, line_start=1, line_end=3)
                rows.append(dict(id=target+str(i), target=target, text=split+str(i), split=split,
                                 gold=dict(findings=[ref])))
        def fake(instructions, payload, model):
            if "cases" in payload:
                self.assertNotIn("hiddenholdout", str(payload))
                self.assertNotIn("hiddenvalidation", str(payload))
                self.assertIn("hiddentraining", str(payload))
                rule = payload["eligible"][0]
                answer = dict(rule=rule, replacement=rule+" Updated.", reason="training") if rule == "COMMON-01" else dict(rule=None)
            else:
                self.assertEqual(set(payload), {"rules", "diff"})
                self.assertNotIn("hidden", str(payload))
                answer = {"findings": []}
            return answer, dict(cost=.001, seconds=1, model="simulated")
        ask.side_effect = fake
        with redirect_stdout(io.StringIO()):
            report = exp.run(self.root, self.cfg, rows)
            resumed = exp.run(self.root, self.cfg, rows)
        self.assertEqual(report, resumed)
        self.assertEqual(ask.call_count, 6 + 3 + 2 * (3 + 2 + 2))
        self.assertEqual(report["stages"]["holdout"]["all"]["D"]["fn"], 3)
