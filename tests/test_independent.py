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
