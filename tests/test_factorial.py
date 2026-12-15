import unittest
from pathlib import Path

from specforge import contract_audit, core, criteria, factorial as f, scoring


class FactorialTests(unittest.TestCase):
    def setUp(self):
        folder = core.ROOT / "experiments" / "manual" / "review-specification"
        self.base = {k: (folder / Path(k).name).read_text(encoding="utf-8") for k in (f.PROMPT, f.CATALOG)}
        self.table = criteria.layout(self.base[f.PROMPT], self.base[f.CATALOG])
        self.row = next(line for line in self.table.splitlines() if line.startswith("- SPEC-003 |"))
        new_row = self.row.replace(criteria.DEFAULT, "condition one | condition two")
        self.full = self.base | {f.PROMPT: self.table.replace(self.row, new_row)}

    def test_only_the_two_factors_vary(self):
        versions = f.variants(self.base, self.full)
        self.assertEqual(versions["C"], self.base)
        self.assertEqual(versions["E"], self.full)
        self.assertEqual(versions["E1"][f.PROMPT], self.table)
        for k, v in versions.items():
            self.assertEqual(v[f.CATALOG], self.base[f.CATALOG])
            self.assertEqual(criteria.HEADER in v[f.PROMPT], k in ("E1", "E"))
            for word in ("condition one", "condition two"):
                self.assertEqual(v[f.PROMPT].count(word), int(k in ("E2", "E")))
            self.assertEqual(v[f.PROMPT].rpartition("\n\nReturn ")[2],
                             self.base[f.PROMPT].rpartition("\n\nReturn ")[2])

    def test_reject_unrelated_edits(self):
        for v in [self.base | {f.PROMPT: self.table}, self.full | {f.CATALOG: "other rules"},
                  self.full | {f.PROMPT: self.full[f.PROMPT] + "extra"}]:
            with self.assertRaises(ValueError):
                f.variants(self.base, v)

    def test_judge_labels_rotate(self):
        for pos in range(4):
            self.assertEqual({f.order(i, 0)[pos] for i in range(1, 5)}, set(f.ARMS))

    def test_guidance_pair_regenerates_only_three_deleted_lines(self):
        trial = f.optimization.Trial.__new__(f.optimization.Trial)
        pair = f.guidance_pair(trial, self.base, self.full)
        self.assertEqual(tuple(pair), f.GUIDANCE_ARMS)
        self.assertEqual(pair["E"], self.full)
        body = pair["v12.1"][f.PROMPT]
        self.assertEqual(body, self.full[f.PROMPT].replace(criteria.GUIDANCE + "\n", ""))
        self.assertEqual(body, criteria.layout(body, self.base[f.CATALOG], include_guidance=False))
        self.assertEqual(pair["v12.1"][f.CATALOG], self.base[f.CATALOG])
        self.assertIn("## Review criteria\nID | catalog test | support | contrast\n", body)
        self.assertEqual(body.count("\n- SPEC-"), self.full[f.PROMPT].count("\n- SPEC-"))
        with self.assertRaises(ValueError):
            f.guidance_pair(trial, self.base, pair["v12.1"])

    def test_alternative_check_is_the_only_change_to_v121(self):
        trial = f.optimization.Trial.__new__(f.optimization.Trial)
        baseline = f.guidance_pair(trial, self.base, self.full)["v12.1"]
        pair = f.alternative_pair(trial, self.base, self.full)
        self.assertEqual(tuple(pair), f.ALTERNATIVE_ARMS)
        self.assertEqual(pair["v12.1"], baseline)
        prompt = pair["v12.1a"][f.PROMPT]
        block = criteria.ALTERNATIVE_CHECK + "\n\n"
        self.assertEqual(prompt.count(block), 1)
        self.assertEqual(pair["v12.1a"] | {f.PROMPT: prompt.replace(block, "")}, baseline)
        self.assertEqual(criteria.layout(prompt, baseline[f.CATALOG], include_guidance=False), prompt)
        self.assertEqual(f.order(2, 0, f.ALTERNATIVE_ARMS), ["v12.1a", "v12.1"])

    def test_contract_classification_precedes_and_preserves_each_alternative_check(self):
        trial = f.optimization.Trial.__new__(f.optimization.Trial)
        baseline = f.alternative_pair(trial, self.base, self.full)["v12.1a"]
        pair = f.contract_pair(trial, self.base, self.full)
        self.assertEqual(tuple(pair), f.CONTRACT_ARMS)
        self.assertEqual(pair["v12.1a"], baseline)
        prompt = pair["v12.1b"][f.PROMPT]
        block = criteria.CONTRACT_FIRST + "\n\n"
        self.assertEqual(prompt.count(block), 1)
        self.assertIn(block + criteria.ALTERNATIVE_CHECK, prompt)
        self.assertEqual(pair["v12.1b"] | {f.PROMPT: prompt.replace(block, "")}, baseline)
        self.assertEqual(criteria.layout(prompt, baseline[f.CATALOG], include_guidance=False), prompt)
        self.assertEqual(f.order(2, 0, f.CONTRACT_ARMS), ["v12.1b", "v12.1a"])

    def test_trace_changes_output_only_and_preserves_baseline(self):
        trial = f.optimization.Trial.__new__(f.optimization.Trial)
        baseline = f.contract_pair(trial, self.base, self.full)["v12.1b"]
        pair = f.trace_pair(trial, self.base, self.full)
        self.assertEqual(tuple(pair), f.TRACE_ARMS)
        self.assertEqual(pair["v12.1b"], baseline)
        prompt = pair["v12.1c"][f.PROMPT]
        self.assertEqual(prompt.replace(criteria.CONTRACT_OUTPUT, "condition, evidence and fix."),
                         baseline[f.PROMPT].replace("privately separate", "separate"))
        self.assertEqual(pair["v12.1c"][f.CATALOG], baseline[f.CATALOG])
        with self.assertRaises(ValueError):
            criteria.contract_output(prompt)
        with self.assertRaises(ValueError):
            f.run(None, classify_contract=True, trace_contract=True)

    def test_consistency_only_changes_the_classification_step(self):
        trial = f.optimization.Trial.__new__(f.optimization.Trial)
        baseline = f.trace_pair(trial, self.base, self.full)["v12.1c"]
        pair = f.consistency_pair(trial, self.base, self.full)
        self.assertEqual(tuple(pair), f.CONSISTENCY_ARMS)
        self.assertEqual(pair["v12.1c"], baseline)
        prompt = pair["v12.1d"][f.PROMPT]
        self.assertEqual(prompt.count(criteria.CONSISTENT_CONTRACT), 1)
        original = criteria.CONTRACT_FIRST.replace("privately separate", "separate")
        self.assertEqual(pair["v12.1d"] | {f.PROMPT: prompt.replace(criteria.CONSISTENT_CONTRACT, original)}, baseline)
        self.assertEqual(f.order(2, 0, f.CONSISTENCY_ARMS), ["v12.1d", "v12.1c"])
        with self.assertRaises(ValueError):
            f.run(None, trace_contract=True, check_consistency=True)

    def test_blind_classification_is_independent_of_risk_and_missing_detections(self):
        a, b = f.CONSISTENCY_ARMS
        decision = dict(remedy_flags=["regresses", "changes_contract"])
        left = dict(review=dict(findings=[{}, {}]), decisions=[decision, {}],
                    score=dict(points={"common": dict(index=1), "extra": dict(index=0)}))
        right = dict(review=dict(findings=[{}]), decisions=[decision], score=dict(points={"common": dict(index=0)}))
        row = dict(run=1, id="test", arms={a: left, b: right})
        traces = [dict(run=1, id="test", arm=k, findings=[
            dict(index=i, contract={}, status="grounded", before_fix=True) for i in range(n)])
            for k, n in ((a, 2), (b, 1))]
        records = contract_audit.observations([row], traces)
        for t in contract_audit.blind(records):
            self.assertEqual(set(t), {"token", "id", "defect", "contract", "status", "before_fix"})
        labels = {r["token"]: "error" if r["arm"] == a else "ok" for r in records}
        report = contract_audit.summarize(records, labels)
        self.assertEqual(report["all"][a]["risk_percent"], 50)
        self.assertEqual(report["matched"][a]["risk_percent"], 0)
        self.assertEqual(report["matched"][a]["error_percent"], 100)
        self.assertEqual(report["matched"][b]["error_percent"], 0)
        self.assertEqual(report["matched"][b]["risk_percent"], 100)
        with self.assertRaises(ValueError):
            contract_audit.summarize(records, {})
        with self.assertRaises(ValueError):
            contract_audit.observations([row], traces[:1]*2)
        records[0]["trace"]["before_fix"] = False
        with self.assertRaises(ValueError):
            contract_audit.summarize(records, labels)
        labels[records[0]["token"]] = "unavailable"
        report = contract_audit.summarize(records, labels)
        self.assertEqual(report["all"][records[0]["arm"]]["labels"]["unavailable"], 1)
        self.assertIsNone(contract_audit.summarize([], {})["matched"][a]["risk_percent"])

    def test_contracts_never_affect_blind_input_or_original_review(self):
        patch = "diff --git a/p.md b/p.md\n--- a/p.md\n+++ b/p.md\n@@ -1 +1 @@\n-old\n+new\n"
        item = dict(path="p.md", line=1, rule="SPEC-003", severity="P2", condition="c", evidence="e")
        contract = dict(source="new", preserve="a", change="b", decide="")
        options = [contract, dict(contract, source="old"), dict(contract, decide=3), {}, None]
        review = dict(findings=[dict(item, contract=c, fix="edit") for c in options] + [dict(item, fix="edit")])
        cleaned, traces = f.split_contracts(review, patch)
        self.assertEqual([t["status"] for t in traces],
                         ["grounded", "unverified", "invalid", "invalid", "missing", "missing"])
        self.assertEqual([t["index"] for t in traces], list(range(6)))
        self.assertTrue(traces[0]["before_fix"])
        self.assertFalse(traces[-1]["before_fix"])
        self.assertEqual(review["findings"][0]["contract"], contract)
        self.assertEqual(cleaned["findings"], [dict(item, fix="edit")]*6)
        row = dict(sha256="h", text=patch)
        self.assertEqual(scoring.blind(row, [], {"a": review}, []), scoring.blind(row, [], {"a": cleaned}, []))
        self.assertEqual(f.split_contracts(dict(findings=[]), patch), (dict(findings=[]), []))

    def test_reject_mixed_experiments_and_repeated_classification(self):
        with self.assertRaises(ValueError):
            f.run(None, verify_alternatives=True, classify_contract=True)
        with self.assertRaises(ValueError):
            criteria.check_alternatives(criteria.CONTRACT_FIRST + "\n\n" + self.table, classify_contract=True)

    def test_reject_duplicate_check_and_incomplete_reviewer(self):
        for invalid in (criteria.check_alternatives(self.table), self.base[f.PROMPT],
                        self.table.partition("\n\nReturn ")[0], self.table + self.table):
            with self.assertRaises(ValueError):
                criteria.check_alternatives(invalid)
        with self.assertRaises(ValueError):
            f.run(None, guidance_only=True, verify_alternatives=True)

    def test_alternative_diagnostics_keep_good_and_bad_options_distinct(self):
        good = dict(score=2, changes_contract=False, regresses=False)
        bad = dict(score=0, changes_contract=True, regresses=True)
        partial = dict(score=1, changes_contract=False, regresses=False)
        left = dict(score=dict(points={"d": dict(index=0), "miss": dict(index=1)}),
                    decisions=[dict(alternatives=[good, bad]), dict(alternatives=[bad])])
        right = dict(score=dict(points={"d": dict(index=0)}),
                     decisions=[dict(alternatives=[good, partial]), dict(alternatives=[bad])])
        totals = f.alternative_metrics([dict(arms={"v12.1": left, "v12.1a": right})])
        comparison = f.alternative_metrics([dict(arms={"v12.1a": left, "v12.1b": right})], f.CONTRACT_ARMS)
        self.assertEqual(comparison, {"v12.1a": totals["v12.1"], "v12.1b": totals["v12.1a"]})
        self.assertEqual(totals["v12.1"], dict(fixes=2, multiple=1, options=3, risky_options=2,
                         risky_multiple=1, matched=1, matched_risky=1, matched_full=1, matched_full_without_risk=0))
        self.assertEqual(totals["v12.1a"], dict(fixes=2, multiple=1, options=3, risky_options=1,
                         risky_multiple=0, matched=1, matched_risky=0, matched_full=1, matched_full_without_risk=1))

    def test_guidance_pair_rotates_and_uses_e_as_baseline(self):
        self.assertEqual(f.order(1, 0, f.GUIDANCE_ARMS), ["E", "v12.1"])
        self.assertEqual(f.order(1, 1, f.GUIDANCE_ARMS), ["v12.1", "E"])
        self.assertEqual(f.order(2, 0, f.GUIDANCE_ARMS), ["v12.1", "E"])
        cfg = core.load()["scoring"]
        refs = [dict(defect_id="x", rule=f.RULE, path="p", line_start=1, line_end=1, severity="P2")]
        arms = {}
        for k, severity, fix in [("E", "P3", 2), ("v12.1", "P2", 1)]:
            labels = [dict(match="g0", root_cause=2, impact=2, fix=fix)]
            findings = [dict(path="p", line=1, rule=f.RULE, severity=severity)]
            score = scoring.score(refs, findings, labels, cfg["weights"])
            arms[k] = dict(score=dict(score, cost=0, seconds=0), decisions=labels, review=dict(findings=findings))
        row = dict(id="case", run=1, group="g", arms=arms)
        vectors, report = f.analyze([row], {"case": refs}, cfg, f.GUIDANCE_ARMS)
        self.assertEqual(set(vectors[0]["changes"]), {"v12.1"})
        self.assertEqual(report["effects"]["p2_to_p3"], -1)
        self.assertEqual(report["effects"]["severity"], 100)
        self.assertEqual(report["effects"]["fix"], -50)

    def test_main_effects_are_not_simple_differences(self):
        self.assertEqual(f.effects(dict(C=1, E1=3, E2=4, E=10)),
                         dict(table=4, condition=5, interaction=4))

    def test_only_shared_hits_are_matched_and_unresolved_is_separate(self):
        refs = [dict(defect_id="x", rule=f.RULE, path="p", line_start=1, line_end=1, severity="P2")]
        finding = dict(path="p", line=1, rule=f.RULE, severity="P3")
        cfg = core.load()["scoring"]
        arms = {}
        for k in f.ARMS:
            labels = [dict(match="g0", root_cause=2, impact=2, fix=1)]
            if k == "E1":
                labels += [dict(match="false"), dict(match="uncertain")]
            findings = [finding]*len(labels)
            score = scoring.score(refs, findings, labels, cfg["weights"])
            arms[k] = dict(score=dict(score, cost=0, seconds=0), decisions=labels, review=dict(findings=findings))
        row = dict(id="case", run=1, group="g", arms=arms)
        vectors, report = f.analyze([row], {"case": refs}, cfg)
        self.assertEqual(report["resolved_pairs"], 0)
        self.assertEqual(report["arms"]["E1"]["target_fp"], 1)
        self.assertEqual(report["arms"]["E1"]["p2_to_p3"], 1)
        self.assertEqual(report["arms"]["E1"]["fix"], 50)
        self.assertEqual(vectors[0]["changes"]["E1"]["false_by_rule"], {f.RULE: 1})
        self.assertEqual(vectors[0]["changes"]["E1"]["defects"]["x"]["fix"], 0)
        vectors[0]["arms"]["E2"]["hits"].clear()
        loss = f.changes(vectors[0]["arms"]["C"], vectors[0]["arms"]["E2"], refs)
        self.assertEqual(loss["defects"]["x"], {"detected": -1})
        for v in f.matched_metrics(vectors).values():
            self.assertEqual(v["matched"], 0)
            self.assertIsNone(v["fix"])
