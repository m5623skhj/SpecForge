import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from specforge import independent as study
from specforge.experiment import write


def row(path, body, defective):
    text = (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,1 @@\n+{body}\n")
    return dict(id=study.digest(text)[:16], group=path, sha256=study.digest(text), text=text,
                split="validation", target="code", gold=dict(findings=[1] if defective else []))


class IndependentTests(unittest.TestCase):
    def test_renaming_and_reformatting_an_earlier_case_is_not_independent(self):
        old = row("old.py", "return x + 1", True)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "manifest.json", [old])
            path = root / "inputs" / "validation" / (old["id"] + ".diff")
            path.parent.mkdir(parents=True)
            path.write_bytes(old["text"].encode())
            clean = row("other.py", "return x", False)
            study.check_independence([clean, row("other.py", "return y", True)], [root])
            with self.assertRaisesRegex(ValueError, "Repeated source"):
                study.check_independence([clean, row("other.py", "return x+1", True)], [root])
            with self.assertRaisesRegex(ValueError, "clean and a defective"):
                study.check_independence([clean], [root])

    def test_changed_clarification_cannot_be_used_even_if_both_files_agree(self):
        version = {"rules": "other"}
        with patch.object(study, "read", side_effect=[{}, {"clarify": version}, {"version": version}]):
            with self.assertRaisesRegex(ValueError, "original v13.3"):
                study.frozen_versions(SimpleNamespace())

    def test_evidence_comparison_requires_both_frozen_versions_and_their_link(self):
        previous = {"version": {"prompt": "prior"}}
        current = {"version": {"prompt": "new"}, "source": study.fingerprint(previous)}
        pins = tuple(study.fingerprint(x["version"]) for x in (previous, current))
        for old, new in [(previous, dict(current, source="other")),
                         (previous, dict(current, version={"prompt": "changed"})),
                         (current, previous | {"source": study.fingerprint(current)})]:
            with patch.object(study, "REVIEWERS", pins), patch.object(study, "read", side_effect=[{}, old, new]):
                with self.assertRaisesRegex(ValueError, "frozen v13.6"):
                    study.frozen_versions(SimpleNamespace(), evidence=True)

    def test_evidence_sample_cannot_be_replaced_by_old_panel(self):
        with patch.object(study, "read", return_value=[]), patch.object(study, "SAMPLE", study.fingerprint([])):
            with self.assertRaisesRegex(ValueError, "sample changed"):
                study.panel(Path("panel"), SimpleNamespace(), evidence=True)

    def test_extension_reuses_only_complete_historical_pairs(self):
        rows = [row(f"file{i//2}.py", f"return {i}", i % 2) for i in range(100)]
        saved = [dict(id=r["id"], run=n) for r in rows[:20] for n in (1, 2, 3)]
        self.assertEqual(study.extension_rows(rows, saved, 3), rows[20:])
        for invalid in [saved[1:], saved[:-1] + saved[:1], saved[3:] + [dict(id="other", run=n)
                                                                      for n in (1, 2, 3)]]:
            with self.assertRaises(ValueError):
                study.extension_rows(rows, invalid, 3)
        rows[20]["group"] = rows[0]["group"]
        with self.assertRaisesRegex(ValueError, "Reused discovery group"):
            study.extension_rows(rows, saved, 3)

    def test_extension_checks_original_and_new_samples(self):
        with patch.object(study, "read", return_value=[]):
            with self.assertRaisesRegex(ValueError, "extension sample"):
                study.panel(Path("panel"), SimpleNamespace(), evidence=True, fifty=True)
            with patch.object(study, "EXTENSION", study.fingerprint([])):
                with self.assertRaisesRegex(ValueError, "sample changed"):
                    study.panel(Path("panel"), SimpleNamespace(), evidence=True, fifty=True)

    def test_count_confirmed_findings_separately_from_pr_flags(self):
        def arm(matches):
            return dict(review=dict(findings=[dict(rule=study.prior.RULE) for _ in matches]),
                        decisions=[dict(match=m) for m in matches], score=dict(points={}))
        results = [dict(id="x", arms=dict(A=arm(["false", "false", "uncertain"]), C=arm([])))]
        with patch.object(study.replication, "compare", return_value={"state": "manual"}) as compare:
            report = study.report(results, {"x": []}, {})
            compare.assert_called_once_with(results, {"x": []}, study.prior.CLUSTER, {})
        self.assertEqual(report["counts"]["A"]["target"], 2)
        self.assertEqual(report["clean"]["removed"], 1)
        self.assertEqual(report["gate"]["state"], "manual")
