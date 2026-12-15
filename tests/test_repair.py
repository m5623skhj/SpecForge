import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from specforge import criteria, factorial, repair, scoring


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.contract = dict(source="clause", preserve="outcome", change="gap", decide="")
        self.item = dict(path="doc.md", line=2, rule="SPEC-002", severity="P2", condition="c", evidence="e")
        self.trace = dict(index=0, before_fix=True, status="grounded", contract=self.contract)
        self.payload = repair.fixed_input(dict(text="diff", gold="secret"),
                                          [dict(self.item, fix="old fix", grade="prior")], [self.trace])
        self.trial = SimpleNamespace(snapshot="model", budget=Mock(), model={})

    def test_same_inputs_and_only_fix_is_generated(self):
        prompts = repair.prompts(repair.BASE_FIX + criteria.ALTERNATIVE_CHECK)
        self.assertEqual(self.payload, dict(diff="diff", findings={"f0": dict(self.item, contract=self.contract)}))
        for arm in repair.ARMS:
            self.trial.budget.call.return_value = ({"f0": arm}, {"model": "model"})
            review = repair.generate(self.payload, prompts[arm], arm, self.trial)
            self.assertEqual(review["findings"], [dict(self.item, fix=arm)])
            self.trial.budget.call.assert_called_with(arm, prompts[arm], self.payload, {})
        self.assertIn(criteria.ALTERNATIVE_CHECK, prompts[repair.ARMS[0]])
        self.assertIn(repair.SINGLE_EDIT, prompts[repair.ARMS[1]])

    def test_empty_review_needs_no_request(self):
        review = repair.generate(dict(findings={}), "prompt", "arm", self.trial)
        self.assertEqual(review["findings"], [])
        self.trial.budget.call.assert_not_called()

    def test_structured_output_requires_every_id_without_changing_control(self):
        self.payload["findings"]["f1"] = dict(self.item, contract=self.contract, line=3)
        self.trial.budget.call.return_value = ({"f1": "second", "f0": "first"}, {})
        review = repair.generate(self.payload, "same", "arm", self.trial, structured=True)
        self.assertEqual([x["fix"] for x in review["findings"]], ["first", "second"])
        model = self.trial.budget.call.call_args.args[3]
        fmt = model["_response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        schema = fmt["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["f0", "f1"])
        self.assertEqual(set(schema["properties"]), {"f0", "f1"})
        self.assertFalse(schema["additionalProperties"])
        for prop in schema["properties"].values():
            self.assertEqual(prop["type"], "string")
            self.assertFalse(re.fullmatch(prop["pattern"], " \n"))
            self.assertTrue(re.fullmatch(prop["pattern"], "a\nb"))
        repair.generate(self.payload, "same", "control", self.trial)
        self.assertEqual(self.trial.budget.call.call_args.args[3], {})
        self.assertEqual(self.trial.model, {})
        with self.assertRaises(ValueError):
            factorial.run(None, repair_only=True, structured_repairs=True)

    def test_structured_omissions_and_blanks_are_still_counted(self):
        for answer in ({}, {"f0": "  "}, {"f0": scoring.MISSING_FIX}):
            self.trial.budget.call.return_value = (answer, {})
            self.assertEqual(repair.generate(self.payload, "test", "arm", self.trial,
                                             structured=True)["missing_fix"], [0])
        self.assertEqual(self.trial.budget.call.call_count, 3)

    def test_author_choices_are_scoped_and_not_rewritten(self):
        diff = ("diff --git a/doc.md b/doc.md\n--- a/doc.md\n+++ b/doc.md\n@@ -1 +1,2 @@\n"
                "-old value\n+# Title\n+Check duration\n"
                "diff --git a/b.md b/b.md\n--- a/b.md\n+++ b/b.md\n@@ -0,0 +1 @@\n+other policy\n")
        items = self.payload["findings"]
        items["f1"] = dict(self.item, contract=dict(self.contract, decide="set a time limit"))
        schema = repair.response_format(items, author_diff=diff)["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["f0", "f1"])
        self.assertIn("pattern", schema["properties"]["f0"])
        choices = schema["properties"]["f1"]["enum"]
        self.assertTrue(any("Check duration" in s and "상한 T" in s for s in choices))
        self.assertTrue(all("작성자" in s and "other policy" not in s and "old value" not in s for s in choices))
        self.trial.budget.call.return_value = ({"f1": choices[0], "f0": "normal"}, {})
        result = repair.generate(dict(self.payload, diff=diff), "prompt", "arm", self.trial, author=True)
        self.assertEqual([x["fix"] for x in result["findings"]], ["normal", choices[0]])
        self.assertEqual(self.trial.model, {})
        self.assertEqual(self.trial.budget.call.call_args.args[3]["_response_format"]["json_schema"]["schema"], schema)
        rows = [dict(arms={repair.AUTHOR_ARMS[1]: dict(review=result)})]
        usage = repair.author_usage([[dict(self.payload, diff=diff)]], rows)
        self.assertEqual(usage, dict(eligible=1, unrestricted=1, missing=0, positions={"1": 1}))

    def test_author_decision_cannot_fall_back_to_an_invented_value(self):
        self.contract["decide"] = "limit"
        with self.assertRaises(ValueError):
            repair.generate(self.payload, "prompt", "arm", self.trial, author=True)
        self.trial.budget.call.assert_not_called()
        diff = "diff --git a/doc.md b/doc.md\n--- a/doc.md\n+++ b/doc.md\n@@ -0,0 +1 @@\n+Check duration\n"
        self.trial.budget.call.return_value = ({"f0": "Set a 50 ms limit"}, {})
        with self.assertRaisesRegex(ValueError, "Unexpected author decision"):
            repair.generate(dict(self.payload, diff=diff), "prompt", "arm", self.trial, author=True)
        self.trial.budget.call.assert_called_once()
        with self.assertRaises(ValueError):
            factorial.run(None, structured_repairs=True, author_repairs=True)

    def test_value_only_keeps_free_prose_and_closed_findings(self):
        diff = ("diff --git a/doc.md b/doc.md\n--- a/doc.md\n+++ b/doc.md\n@@ -1 +1 @@\n"
                "-Discard 45 cases\n+Measure latency on 200 requests\n")
        items = self.payload["findings"]
        items["f1"] = dict(self.item, contract=dict(self.contract, decide="maximum latency"))
        payload = dict(self.payload, diff=diff)
        marker = repair.AUTHOR_VALUE
        free = f"「200」건의 응답 지연 기준은 {marker}으로 두고, 더 느린 응답이 통과하지 않는지 확인한다."
        self.trial.budget.call.return_value = ({"f1": free, "f0": "기존 v2 검사를 유지한다."}, {})
        result = repair.generate(payload, "prompt", "arm", self.trial, value_only=True)
        self.assertEqual([x["fix"] for x in result["findings"]], ["기존 v2 검사를 유지한다.", free])
        schema = self.trial.budget.call.call_args.args[3]["_response_format"]["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["f0", "f1"])
        self.assertNotIn("enum", schema["properties"]["f1"])
        baseline = repair.response_format(items)["json_schema"]["schema"]
        self.assertEqual(schema["properties"]["f0"], baseline["properties"]["f0"])
        self.assertEqual(self.trial.model, {})

    def test_value_pattern_scopes_quotes_to_current_file_and_complete_numbers(self):
        diff = ("diff --git a/doc.md b/doc.md\n--- a/doc.md\n+++ b/doc.md\n@@ -88,2 +19,2 @@\n"
                "-limit 75\n+sample 120\n fixed 2.5\n@@ -90 +21 @@\n+revision 33\n"
                "diff --git a/b.md b/b.md\n--- a/b.md\n+++ b/b.md\n@@ -0,0 +1 @@\n+other 64\n")
        self.contract["decide"] = "limit"
        fmt = repair.response_format(self.payload["findings"], value_diff=diff)
        pattern = fmt["json_schema"]["schema"]["properties"]["f0"]["pattern"]
        marker = repair.AUTHOR_VALUE
        self.assertTrue(re.fullmatch(pattern, f"원래 「120」건, 「2.5」와 「33」 유지\n{marker}을 경계로 {marker}에서 검사"))
        self.assertIsNone(re.fullmatch(pattern, "기존 「120」건을 사용한다."))
        for text in ("75", "예시 90%", "「19」", "「75」", "「64」", "「12」", "「2x5」"):
            self.assertIsNone(re.fullmatch(pattern, marker + text))
        with self.assertRaises(ValueError):
            factorial.run(None, author_repairs=True, value_repairs=True)

    def test_value_only_fails_closed_without_retry_or_replacement(self):
        self.contract["decide"] = "boundary outcome"
        diff = "diff --git a/doc.md b/doc.md\n--- a/doc.md\n+++ b/doc.md\n@@ -0,0 +1 @@\n+Handle equality\n"
        payload = dict(self.payload, diff=diff)
        marker = repair.AUTHOR_VALUE
        for text in ("결과를 확정한다.", f"{marker} = 10"):
            self.trial.budget.call.return_value = ({"f0": text}, {})
            with self.assertRaisesRegex(ValueError, "Missing author value"):
                repair.generate(payload, "prompt", "arm", self.trial, value_only=True)
        self.trial.budget.call.return_value = ({"f0": marker}, {})
        result = repair.generate(payload, "prompt", "arm", self.trial, value_only=True)
        self.assertEqual(result["missing_fix"], [0])
        self.assertEqual(self.trial.budget.call.call_count, 3)

    def test_coverage_includes_unmatched_findings_and_counts_second_position(self):
        a, b = repair.STRUCTURED_ARMS
        complete = dict(review=dict(findings=[{}, {}]))
        incomplete = dict(review=dict(findings=[{}, {}], missing_fix=[1]))
        single = dict(review=dict(findings=[{}], missing_fix=[0]))
        empty = dict(review=dict(findings=[]))
        rows = [dict(arms={a: old, b: new}) for old, new in
                [(incomplete, complete), (single, single), (empty, empty)]]
        counts = repair.coverage(rows, (a, b))
        self.assertEqual(counts[a]["total"], 3)
        self.assertEqual(counts[a]["missing_second"], 1)
        self.assertAlmostEqual(counts[b]["missing_percent"], 100/3)
        self.assertEqual(counts[b]["incomplete_multi"], 0)
        self.assertIsNone(repair.coverage([], (a, b))[a]["missing_percent"])

    def test_missing_fix_and_unexpected_keys(self):
        self.trial.budget.call.return_value = ({"f0": ""}, {})
        review = repair.generate(self.payload, "prompt", "arm", self.trial)
        self.assertEqual(review["missing_fix"], [0])
        self.assertEqual(review["findings"][0]["fix"], scoring.MISSING_FIX)
        for answer in ({"f1": "swapped"}, {"f0": "ok", "rule": "changed"}):
            self.trial.budget.call.return_value = (answer, {})
            with self.assertRaises(ValueError):
                repair.generate(self.payload, "prompt", "arm", self.trial)

    def test_omitted_id_keeps_the_original_finding_and_never_shifts_the_other_fix(self):
        self.payload["findings"]["f1"] = dict(self.item, contract=self.contract, line=3)
        self.trial.budget.call.return_value = ({"f0": "only first"}, {})
        review = repair.generate(self.payload, "prompt", "arm", self.trial)
        self.assertEqual(review["missing_fix"], [1])
        self.assertEqual(review["findings"], [dict(self.item, fix="only first"),
                         dict(self.item, line=3, fix=scoring.MISSING_FIX)])
        self.trial.budget.call.assert_called_once()

    def test_reject_wrong_trace_and_mixed_study(self):
        for traces in ([], [dict(self.trace, index=1)], [dict(self.trace, before_fix=False)]):
            with self.assertRaises(ValueError):
                repair.fixed_input(dict(text="diff"), [self.item], traces)
        with self.assertRaises(ValueError):
            factorial.run(None, repair_only=True, trace_contract=True)

    def test_paired_risk_and_quality_use_same_defect_and_finding(self):
        left, right = repair.ARMS
        def result(index, fix, flags):
            return dict(review=dict(findings=[dict(self.item, fix=str(fix))]*2),
                        score=dict(points={"d": dict(index=index)}),
                        decisions=[dict(fix=fix, remedy_flags=flags)]*2)

        old = result(0, 1, ["changes_contract", "regresses"])
        new = result(0, 2, [])
        rows = [dict(arms={left: old, right: new}), dict(arms={left: old, right: result(1, 0, [])})]
        report = repair.paired_metrics(rows)
        self.assertEqual(report["matched"], 1)
        self.assertEqual(report["unmatched"], {left: 1, right: 1})
        self.assertEqual(report["arms"][left]["risk_percent"], 100)
        self.assertEqual(report["arms"][right]["quality_percent"], 100)
        self.assertEqual((report["resolved"], report["improved"]), (1, 1))
        self.assertIsNone(repair.paired_metrics(rows[1:])["arms"][left]["quality_percent"])
        omitted = result(0, 0, [])
        omitted["review"]["missing_fix"] = [0]
        with_gap = repair.paired_metrics(rows + [dict(arms={left: old, right: omitted})])
        self.assertEqual(with_gap["missing"], {left: 0, right: 1})
        self.assertEqual(with_gap["arms"][right]["quality_percent"], 50)
        self.assertEqual(with_gap["both_answered"]["arms"][right]["quality_percent"], 100)
        new["review"]["findings"][0]["severity"] = "P1"
        with self.assertRaises(ValueError):
            repair.paired_metrics(rows)
