import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from specforge import boundaries, core, portable, service, workflows


class PortableReviewerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.base = service.baseline("specification")
        self.prompt, self.catalog = core.REVIEWERS["specification"]
        self.candidate = self.base | {self.prompt: self.base[self.prompt] + "\nCheck boundaries.\n"}

    def test_child_has_only_two_files_and_original_input(self):
        original = "원문\r\n+diff 내용\n"
        run = subprocess.run

        def inspect(args, **kwargs):
            self.assertEqual({p.name for p in Path(kwargs["cwd"]).iterdir()}, {"SKILL.md", "rules.md"})
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            self.assertNotIn("PYTHONPATH", kwargs["env"])
            self.assertEqual(kwargs["input"], original.encode("utf-8"))
            self.assertIn("-I", args)
            return run(args, **kwargs)

        with patch.dict(os.environ, OPENAI_API_KEY="placeholder"), \
                patch.object(portable.subprocess, "run", side_effect=inspect) as child:
            for name, (prompt, rules) in core.REVIEWERS.items():
                version = service.baseline(name)
                req = service.review_request(version, original, self.cfg["model"])
                self.assertEqual(req.payload, dict(rules=version[rules], diff=original))
                self.assertEqual(req.instructions, version[prompt])
                raw = dict(findings=[])
                self.assertIs(req.complete(raw), raw)
            self.assertEqual(child.call_count, len(core.REVIEWERS))

    def test_preflight_prevents_dependent_candidates_before_evaluation(self):
        v11 = boundaries.candidate(self.base, boundaries.CHECKS)
        assigned = boundaries.candidate(v11, boundaries.CHECKS, assign=True)
        projected = boundaries.candidate(assigned, boundaries.CHECKS, project=True)
        with patch.object(workflows, "evaluate") as gate, patch.object(service, "ask") as api:
            for candidate in (v11, assigned, projected, self.candidate | {"helper.py": "extra"},
                              service.baseline("skill"), self.candidate | {self.catalog: "Read [data](../data.md)"}):
                with self.assertRaises(ValueError):
                    workflows.compare(self.base, candidate, [], [], self.cfg)
            gate.assert_not_called()
            api.assert_not_called()

    def test_reject_shared_pr_or_injected_inputs(self):
        with self.assertRaisesRegex(ValueError, "Training PR"):
            workflows.compare(self.base, self.candidate, [{"pr": 7}], [{"pr": 7}], self.cfg)
        with self.assertRaisesRegex(ValueError, "diff reused"):
            workflows.compare(self.base, self.candidate, [dict(pr=7, diff_hash="same")],
                              [dict(pr=8, diff_hash="same")], self.cfg)
        with self.assertRaises(ValueError):
            portable.prepare(self.base, "diff", {"tools": ["lookup"]})
        fake = subprocess.CompletedProcess([], 0, stdout=b'["extra", {"diff":"other","rules":"x"}]')
        with patch.object(portable.subprocess, "run", return_value=fake), patch.object(service, "ask") as ask:
            with self.assertRaisesRegex(ValueError, "input changed"):
                service.review(self.candidate, "diff", {})
            ask.assert_not_called()

    def test_standalone_candidate_still_needs_original_gate(self):
        with patch.object(workflows, "evaluate", return_value={"state": "fail"}) as gate, \
                patch.object(workflows, "save"):
            report = workflows.compare(self.base, self.candidate, [], [], self.cfg)
        gate.assert_called_once()
        self.assertEqual(report["state"], "fail")
        self.assertEqual(report["portable_files"], [self.prompt])
