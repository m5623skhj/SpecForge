"""Offline controls. The private panel is optional on a public checkout."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from specforge import core, expanded, experiment, optimization, scoring, service
from specforge.targets import sections


class ExpandedTests(unittest.TestCase):
    def test_swapping_p2_and_p3_only_loses_severity_points(self):
        weights = core.load()["scoring"]["weights"]
        for level, other in (("P2", "P3"), ("P3", "P2")):
            with self.subTest(level=level):
                ref = dict(path="sample.py", line=2, line_start=2, line_end=2,
                           severity=level, rule="PROJECT-01", defect_id="sample")
                label = dict(match="g0", root_cause=2, impact=2, fix=2)
                score = scoring.score([ref], [dict(ref, severity=other)], [label], weights)
                self.assertEqual((score["tp"], score["fp"], score["fn"]), (1, 0, 0))
                self.assertEqual(score["points"]["sample"]["total"], 100 - weights["severity"])
                self.assertEqual(score["flags"], [])

    def test_failed_selection_does_not_review_holdout(self):
        trial = optimization.Trial.__new__(optimization.Trial)
        trial.expanded_target = "code"
        with tempfile.TemporaryDirectory() as tmp, patch.object(trial, "final_case") as review:
            trial.root = Path(tmp)
            trial.budget = experiment.Budget(trial.root / "ledger", core.load()["improvement"], offline=True)
            result = trial.final(dict(versions=dict(code=dict(A={}, C={})), stops=dict(code="screen_failed")))
            self.assertEqual(result["holdout"], "not_run")
            self.assertFalse((trial.root / "holdout-details.json").exists())
            review.assert_not_called()

    def test_budget_includes_fresh_controls_and_exploration(self):
        policy = dict(max_calls=300, max_candidates=3)
        self.assertEqual(expanded.width(policy, 10, True), 2)
        self.assertEqual(expanded.width(policy, 10, False), 0)
        self.assertEqual(expanded.width(dict(policy, max_calls=400), 10, True), 3)

    def test_paired_sources_and_oracle_integrity(self):
        pairs = []
        for target, path, rule in (("code", "lib.py", "COMMON-01"),
                                   ("skill", "skills/sample/SKILL.md", "SKILL-001"),
                                   ("specification", "specs/sample.md", "SPEC-001")):
            file = dict(path=path, rule=rule, intro="contract", good="complete", bad="partial",
                        condition="sample", cause="omitted", impact="partial result", fix="complete", severity="P1")
            pairs.append(dict(target=target, split="training", files=[file]))
        pairs[0]["files"][0].update(forbidden_claim="required output missing",
                                    acceptable_alternatives=["restore the field"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expanded.materialize(pairs, root)
            rows = experiment.dataset(root, ("training",))
            self.assertEqual(len(rows), 6)
            self.assertEqual(len({r["group"] for r in rows}), 3)
            refs = experiment.read(root / "oracle.json")
            for row in rows:
                findings = scoring.oracle(row, refs[row["id"]])
                if row["target"] == "code":
                    if findings:
                        self.assertEqual(findings[0]["acceptable_alternatives"], ["restore the field"])
                    else:
                        self.assertIn("required output missing", row["gold"]["forbidden"])
                        self.assertNotIn("omitted", row["gold"]["forbidden"])
                    self.assertNotIn("required output missing", row["text"])
                    self.assertNotIn("restore the field", row["text"])
                self.assertNotIn(row["id"], row["text"])
            with self.assertRaisesRegex(ValueError, "overwrite"):
                expanded.materialize(pairs, root)
            rows[0]["gold"]["forbidden"] += "changed"
            with self.assertRaisesRegex(ValueError, "Reference changed"):
                scoring.oracle(rows[0], refs[rows[0]["id"]])

    @unittest.skipUnless((expanded.ROOT / "manifest.json").exists(), "Private expanded benchmark absent")
    def test_private_suite_four_way_replay_without_network(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, "ask", side_effect=AssertionError) as api:
            for target in core.REVIEWERS:
                trial = optimization.Trial(expanded.ROOT, core.load(), output=Path(tmp) / target,
                                           expanded_target=target)
                trial.budget.offline = True
                trial.explore = True
                stages = []
                rule = {"code": "PROJECT-01", "skill": "SKILL-003", "specification": "SPEC-003"}[target]
                train = [r for r in trial.rows if r["split"] == "training"]
                clean = [r["id"] for r in train if not trial.refs[r["id"]]]
                flags = set(clean[:3])

                def synthetic(row, baseline):
                    refs = trial.refs[row["id"]]
                    items = [dict(ref) for ref in refs]
                    decisions = [dict(match=f"g{i}", root_cause=2, impact=1 if baseline else 2,
                                      fix=2, remedy_flags=[]) for i in range(len(refs))]
                    if baseline and not refs and (row["split"] != "training" or row["id"] in flags):
                        items.append(dict(rule=rule, path=next(iter(dict(sections(row["text"])))),
                                          line=1, severity="P2", condition="mock", evidence="mock", fix="mock"))
                        decisions.append(dict(match="false", fix=0, remedy_flags=[]))
                    score = scoring.score(refs, items, decisions, trial.cfg["scoring"]["weights"])
                    return dict(review=dict(findings=items), decisions=decisions, score=dict(score, cost=0, seconds=1))

                def evaluate(row, versions):
                    stages.append(row["split"])
                    if row["split"] == "holdout":
                        self.assertTrue((trial.root / "selection.json").exists())
                    return dict(id=row["id"], arms={k: synthetic(row, k == "A") for k in versions})

                examples = {}
                for row in train:
                    a = synthetic(row, True)
                    examples[row["id"]] = dict(group=row["group"], diff=row["text"],
                                               expected=trial.refs[row["id"]], findings=a["review"]["findings"],
                                               decisions=a["decisions"])
                cluster = dict(rule=rule, cases=sorted(flags), groups=3, kind="false_positive")
                plans = {t: dict(cluster=None) for t in core.REVIEWERS}
                plans[target] = optimization.make_plan(cluster, examples, [cluster])
                trial.policy = dict(trial.policy, max_candidates=1)
                trial.first_options = {target: dict(evidence=dict(accepted=True, wave=0,
                                                     replacement=rule + " Confirm the contract."))}
                with patch.object(trial, "evaluate", side_effect=evaluate):
                    chosen = trial.search(plans)
                    self.assertNotIn("holdout", stages)
                    self.assertEqual(chosen["stops"][target], "selected")
                    report = trial.final(chosen)
                self.assertEqual([stages.count(k) for k in ("exploration", "validation", "holdout")], [20]*3)
                self.assertEqual(list(dict.fromkeys(stages)), list(expanded.SIZES))
                self.assertEqual(report["gates"][target]["breakdown"]["D"]["correct_pairs"], 10)
                self.assertEqual(report["gates"][target]["state"], "pass")
                self.assertIsNone(trial.controls)
            api.assert_not_called()
