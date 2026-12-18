import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from specforge import code_diagnostics as diag, core, portable, selective, service


class SelectiveTests(unittest.TestCase):
    def versions(self):
        base = service.baseline()
        criteria = "\n".join(f"- {k} | test | support | contrast" for k in
                             ("COMMON-01", "COMMON-02", "COMMON-03", "LANG-01", "PROJECT-01"))
        previous = base | {core.REVIEW: criteria + "\n" + diag.STRUCTURED}
        return previous, diag.evidence_candidate(previous)

    def test_selective_changes_only_two_criteria_and_preserves_catalog(self):
        previous, evidence = self.versions()
        result = selective.candidate(previous, evidence)
        self.assertEqual(portable.changes(previous, result), [core.REVIEW])
        before, after = (v[core.REVIEW].splitlines()[:5] for v in (previous, result))
        changed = [old.split()[1] for old, new in zip(before, after) if old != new]
        self.assertEqual(changed, ["COMMON-02", "PROJECT-01"])
        self.assertIn(diag.EVIDENCE_METHOD, result[core.REVIEW])
        with self.assertRaises(ValueError):
            selective.candidate(previous, previous)

    def test_missing_or_duplicate_target_is_rejected(self):
        previous, _ = self.versions()
        for text in (previous[core.REVIEW].replace("COMMON-02", "OTHER"),
                     "- PROJECT-01 | two | x | y\n" + previous[core.REVIEW]):
            changed = previous | {core.REVIEW: text}
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                selective.candidate(changed, diag.evidence_candidate(changed))

    def test_one_new_review_and_three_blind_arms_per_round(self):
        row = dict(id="x", sha256="abcd1234", group="group")
        saved = dict(arms={key: dict(review=dict(findings=[], model=key)) for key in "AC"})
        local = SimpleNamespace(evaluate_reviews=Mock(return_value=dict(id="x")))
        fresh = dict(findings=[], model="new")
        checks = {"x.py": {"check": {"state_integrity": {"requirement": ["private"]}}}}
        with patch.object(selective.prior, "scoped", return_value=local), patch.object(
                diag, "review", return_value=(fresh, checks)) as review:
            for run in (1, 2, 3):
                record = selective.evaluate(None, {}, row, saved | dict(run=run))
                self.assertEqual(record["checks"], checks)
        self.assertEqual(review.call_count, 3)
        self.assertEqual(local.evaluate_reviews.call_count, 3)
        seen = set()
        for call in local.evaluate_reviews.call_args_list:
            _, blind, labels, _, _ = call.args
            self.assertNotIn("private", str(blind))
            self.assertEqual([blind[labels[k]]["model"] for k in selective.ARMS], ["A", "C", "new"])
            seen.add(labels["v13.8"])
        self.assertEqual(len(seen), 3)

    def test_evidence_is_file_local_and_separate_by_rule(self):
        text = "diff --git a/x.py b/x.py\n+++ b/x.py\n@@ -0,0 +1,2 @@\n+# keep x\n+return x"
        check = dict(state_integrity=dict(requirement=["keep x"], implementation=["return x"]),
                     project_contract=dict(requirement=["# other"], implementation=["return x"]))
        result = dict(id="x", run=1, checks={"x.py": dict(check=check)})
        state, project = selective.evidence_index([result], [dict(id="x", text=text)])
        self.assertEqual(state["requirement"]["status"], "omitted_marker")
        self.assertEqual(state["implementation"]["lines"], [[2]])
        self.assertEqual(project["requirement"]["status"], "unmatched")
        self.assertEqual(result["checks"]["x.py"]["check"], check)

    def test_only_absent_findings_trigger_a_single_retry(self):
        local = SimpleNamespace(policy={"replication": {"max_rechecks": 1}}, budget=Mock())
        valid = dict(findings=[]), {"file": {}}
        with patch.object(diag, "review", side_effect=[KeyError("findings"), valid]) as review:
            result, checks = selective.review_once(local, {}, {}, 1)
            self.assertEqual(result["findings"], [])
            self.assertEqual(checks["file"]["retry"], "missing-findings")
            self.assertEqual(review.call_count, 2)
            review.call_args.args[0].budget.call("request", "payload")
            local.budget.call.assert_called_once_with("missing-findings-request", "payload")
        with patch.object(diag, "review", side_effect=KeyError("rule")) as review:
            with self.assertRaises(KeyError):
                selective.review_once(local, {}, {}, 1)
            review.assert_called_once()

    def test_line_evidence_preserves_content_and_ledger(self):
        raw = {"findings": [dict(evidence=["    x", "y"], fix="f"), dict(evidence="text")]}
        decoded = selective.decode_evidence(raw)
        self.assertEqual(decoded["findings"], [dict(evidence="    x\ny", fix="f"), dict(evidence="text")])
        self.assertEqual(raw["findings"][0]["evidence"], ["    x", "y"])
        for invalid in [[], [1, "y"], None]:
            item = dict(findings=[dict(evidence=invalid)])
            self.assertEqual(selective.decode_evidence(item), item)

    def test_miss_and_false_claim_use_their_respective_rules(self):
        entry = dict(score=dict(points={}), decisions=[dict(match="false"), dict(match="uncertain")],
                     review=dict(findings=[dict(rule="COMMON-01"), dict(rule="PROJECT-01")]))
        results = [dict(id="x", arms=dict.fromkeys(selective.ARMS, entry))]
        refs = {"x": [dict(rule="PROJECT-01", defect_id="a")]}
        counts = selective.rule_counts(results, refs)
        for arm in selective.ARMS:
            self.assertEqual(counts[arm]["PROJECT-01"], dict(expected=1, missed=1, false=0))
            self.assertEqual(counts[arm]["COMMON-01"], dict(expected=0, missed=0, false=1))

    def test_pilot_reservations_reduce_call_and_cost_limits(self):
        policy = dict(max_calls=1200, max_usd=3)
        pilots = [Mock(usage=Mock(return_value=(n, cost))) for n, cost in [(5, 0.1), (2, 0.2)]]
        self.assertEqual(selective.remaining(policy, 10, pilots), dict(max_calls=13, max_usd=2.7))
        with self.assertRaises(ValueError):
            selective.remaining(policy, 5, pilots)
