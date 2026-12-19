import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from specforge import core, experiment, original_comparison as comparison, service


class OriginalComparisonTests(unittest.TestCase):
    def test_original_is_pilot_b_and_must_reproduce_every_request(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = service.baseline()
            experiment.write(root / "frozen.json", {"versions": {"code": {"B": version, "D": {}}}})
            folder = root / "inputs" / "training"
            folder.mkdir(parents=True)
            rows = []
            for n in range(20):
                cid = f"case{n}"
                rows.append(dict(id=cid, target="code", split="training", sha256=core.digest(cid)))
                (folder / f"{cid}.diff").write_text(cid, encoding="utf8")
                request = [version[core.REVIEW], service.review_payload(version, cid), {}]
                experiment.write(root / "ledger" / f"B-{cid}.json",
                                 dict(fingerprint=core.digest(service.encode(request)), answer={}))
            experiment.write(root / "manifest.json", rows)
            with patch.object(comparison, "ORIGINAL", comparison.fingerprint(version)):
                self.assertEqual(comparison.restore(root, {}), version)
                with self.assertRaisesRegex(ValueError, "request mismatch"):
                    comparison.restore(root, dict(name="different"))
                (folder / "case19.diff").write_text("changed", encoding="utf8")
                with self.assertRaisesRegex(ValueError, "request mismatch"):
                    comparison.restore(root, {})
            with patch.object(comparison, "ORIGINAL", "other"):
                with self.assertRaisesRegex(ValueError, "Changed V1"):
                    comparison.restore(root, {})

    def test_one_fresh_review_per_round_and_four_blind_arms(self):
        local = SimpleNamespace(reviewer=Mock(return_value={"ref": 0}),
                                evaluate_reviews=Mock(return_value={"id": "x"}))
        row = dict(sha256="aa22", group="g", text="diff")
        history = [{"ref": n} for n in range(1, 4)]
        with patch.object(comparison.prior, "scoped", return_value=local):
            for i in range(1, 4):
                result = comparison.evaluate(None, row, i, {"skill": "original"}, history)
                self.assertEqual(result["run"], i)
                local.reviewer.assert_called_with(row, {"skill": "original"}, run=i, keep_incomplete=True)
        self.assertEqual(local.reviewer.call_count, 3)
        self.assertEqual(local.evaluate_reviews.call_count, 3)
        labels = set()
        for call in local.evaluate_reviews.call_args_list:
            _, blind, ids, _, _ = call.args
            self.assertEqual(set(blind), {"arm0", "arm1", "arm2", "arm3"})
            self.assertEqual([blind[ids[k]]["ref"] for k in comparison.ARMS], [0, 1, 2, 3])
            labels.add(ids["V1"])
        self.assertEqual(len(labels), 3)

    def test_historical_pairs_are_checked_before_any_request(self):
        trial = SimpleNamespace()
        with patch.object(comparison, "read", return_value=dict(controls="unexpected")), patch.object(
                comparison.impact, "evaluate") as evaluate:
            with self.assertRaisesRegex(ValueError, "historical controls"):
                comparison.replay(trial, [], [], [], {}, {})
            evaluate.assert_not_called()

    def test_all_six_comparisons_use_same_scores_in_original_order(self):
        arms = comparison.ARMS
        rows = [dict(arms={k: k for k in arms})]
        with patch.object(comparison.selective.independent, "report",
                          side_effect=lambda rs, *_: rs[0]["arms"]) as report:
            reports = comparison.selective.comparisons(rows, {}, {}, arms)
        self.assertEqual(report.call_count, 6)
        for i, left in enumerate(arms):
            for right in arms[i + 1:]:
                self.assertEqual(reports[f"{left}-{right}"], {"A": left, "C": right})
