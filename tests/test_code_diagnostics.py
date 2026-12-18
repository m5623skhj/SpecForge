import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from specforge import code_diagnostics as diag, core, correction, optimization, service


PATCH = "diff --git a/x.py b/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+return x"
FACT = dict(path="x.py", contract=dict(inputs="integer", required="identity", invalid="unspecified"),
            behavior=dict(case="1", scope="allowed", expected="1", actual="1"), verdict="pass")


class CodeDiagnosticsTests(unittest.TestCase):
    def test_output_only(self):
        base = service.baseline()
        with_rule = base | {core.REVIEW: correction.INDEPENDENT + "\n" + base[core.REVIEW]}
        candidate = diag.candidate(with_rule)
        self.assertEqual(candidate[core.REVIEW].replace(diag.STRUCTURED, diag.ORIGINAL), with_rule[core.REVIEW])
        self.assertEqual(candidate[core.RULES], base[core.RULES])
        evidence = diag.evidence_candidate(candidate)
        self.assertEqual(evidence[core.REVIEW].replace(diag.EVIDENCE, diag.STRUCTURED), candidate[core.REVIEW])
        self.assertEqual(evidence[core.RULES], candidate[core.RULES])
        with self.assertRaises(ValueError):
            diag.evidence_candidate(evidence)
        with self.assertRaises(ValueError):
            diag.candidate(candidate)
        with self.assertRaises(ValueError):
            diag.candidate(base)

    def test_sources_and_new_side_line_numbers_are_independent(self):
        section = "@@ -3,2 +3,2 @@\n # keep x\n-return y\n+    return x\n@@ -9 +9 @@\n+return z"
        result = diag.evidence_locations(section, dict(requirement=["# keep x"],
                                                        implementation=["return x", "return z"]))
        self.assertEqual(result["requirement"], dict(status="matched", lines=[[3]]))
        self.assertEqual(result["implementation"], dict(status="matched", lines=[[4], [9]]))
        for quote in ["return y", "# keep x", "return", "return other"]:
            result = diag.evidence_locations(section, dict(requirement=["return x"], implementation=[quote]))
            self.assertEqual(result["requirement"]["status"], "unmatched")
            self.assertEqual(result["implementation"]["status"], "unmatched")
        result = diag.evidence_locations(section, dict(requirement=[], implementation=[None]))
        self.assertEqual(result["requirement"]["status"], "missing")
        self.assertEqual(result["implementation"]["status"], "invalid")

    def test_marker_omission_is_distinct_from_invented_or_cross_file_evidence(self):
        patch = PATCH.replace("+return x", "+# identity\n+return x")
        patch += "\n" + patch.replace("x.py", "y.py").replace("+return x", "+# reverse")
        for quote, expected in [("identity", "omitted_marker"), ("reverse", "unmatched")]:
            item = dict(requirement=[quote], implementation=["return x"])
            raw = diag.evidence_locations(dict(diag.sections(patch))["x.py"], item)
            row = dict(run=1, id=1, checks={"x.py": dict(check=item, evidence=raw)})
            index, = diag.evidence_index([row], [dict(id=1, text=patch)])
            self.assertEqual(index["requirement"]["status"], expected)
            self.assertEqual(raw["requirement"]["status"], "unmatched")

    def test_invalid_or_missing_records_are_not_evidence(self):
        for answer, status in [(dict(findings=[]), "missing"),
                               (dict(checks=[FACT, FACT], findings=[]), "duplicate"),
                               (dict(checks=[FACT | {"contract": {}}], findings=[]), "invalid"),
                               (dict(findings=[], checks=[FACT]), "late"),
                               (dict(checks=[FACT], findings=[]), "ok")]:
            self.assertEqual(diag.observations(PATCH, answer)["x.py"]["status"], status)

    def test_nested_verdict_is_visible_but_does_not_pass_format_validation(self):
        item = FACT | {"behavior": FACT["behavior"] | {"verdict": "fail"}}
        arm = dict(review=dict(findings=[]), decisions=[])
        for source, verdict in [("ambiguous", None), ("behavior", "fail")]:
            checks = diag.observations(PATCH, dict(checks=[item], findings=[]))
            case = dict(id="test", run=1, arms=dict(C=arm), checks=checks)
            record, = diag.check_index([case])
            self.assertEqual((record["status"], record["source"], record["verdict"]),
                             ("invalid", source, verdict))
            item.pop("verdict", None)

    def test_capture_preserves_even_contradictory_findings_and_clean_reviews(self):
        finding = dict(path="x.py", line=1, rule="COMMON-01", severity="P2",
                       condition="zero", evidence="wrong output", fix="correct it")
        t = optimization.Trial.__new__(optimization.Trial)
        t.model = core.load()["model"]
        row = dict(text=PATCH, id="test", sha256=core.digest(PATCH), split="validation", target="code")
        for findings in ([], [finding]):
            fact = FACT | dict(requirement=["# identity"], implementation=["return x"])
            raw = dict(checks=[fact], findings=findings)
            t.budget = SimpleNamespace(call=Mock(return_value=(raw, dict(tokens=12))))
            result, trace = diag.review(t, row, service.baseline(), 1)
            self.assertEqual(result, dict(tokens=12, findings=findings))
            t.budget.call.assert_called_once()
            self.assertEqual(trace["x.py"]["status"], "ok")
            self.assertEqual(trace["x.py"]["check"], fact)
            arm = dict(review=result, decisions=[dict(match="false") for _ in findings], score=dict(points={}))
            case = dict(id=row["id"], run=1, arms=dict(C=arm), checks=trace)
            record, = diag.check_index([case])
            self.assertEqual(record["verdict"], "pass")
            self.assertEqual(record["matches"], ["false"]*len(findings))
            refs = {"test": [dict(rule="COMMON-01", path="x.py", defect_id="defect")]}
            errors = diag.error_records([case], refs)
            self.assertEqual([x["error"] for x in errors], ["false"]*len(findings)+["miss"])
            self.assertTrue(all(x["check"] == fact for x in errors))
