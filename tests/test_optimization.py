"""Offline controls for the local rule optimizer."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from specforge import adaptive, core, correction, criteria, experiment, exploration, generation, optimization as opt, scoring, selection, service


ITEM = dict(rule="COMMON-01", path="example.py", line=1, severity="P2",
            condition="empty", evidence="index", fix="guard")
REF = dict(ITEM, line_start=1, line_end=1, defect_id="empty", root_cause="unchecked index",
           impact="empty list raises", expected_fix="guard", acceptable_alternatives=[])
DIFF = "diff --git a/example.py b/example.py\n+++ b/example.py\n@@ -0,0 +1 @@\n+return a[0]"


def result(refs, *pairs):
    items = [x for x, _ in pairs]
    labels = [dict(match=m, fix=2, root_cause=2, impact=2, remedy_flags=[]) for _, m in pairs]
    score = scoring.score(refs, items, labels, core.load()["scoring"]["weights"])
    return dict(review=dict(findings=items), decisions=labels, score=dict(score, cost=1, seconds=1))


class OptimizationTests(unittest.TestCase):
    def setUp(self):
        self.trial = opt.Trial.__new__(opt.Trial)
        self.trial.cfg = core.load()
        self.trial.model = self.trial.cfg["model"]
        self.trial.policy = self.trial.cfg["improvement"]
        self.trial.versions = {t: service.baseline(t) for t in core.REVIEWERS}
        self.trial.rows = []
        self.trial.refs = {"good": [], "bad": [REF]}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.trial.root = Path(self.temp.name)
        self.trial.source = self.trial.root
        self.cluster = dict(rule=ITEM["rule"], kind="false_positive", groups=3, cases=[])
        self.clean = result([])
        self.false = result([], (ITEM, "false"))
        self.hit = result([REF], (ITEM, "g0"))
        self.cases = [dict(id="good", arms=dict(A=self.false, D=self.clean)),
                      dict(id="bad", arms=dict(A=self.hit, D=self.hit))]

    def test_distinguish_failure_kinds(self):
        self.assertEqual(opt.failures(self.false, []), [("COMMON-01", "false_positive")])
        self.assertEqual(opt.failures(result([REF]), [REF]), [("COMMON-01", "miss")])
        for change, kind in [({"rule": "COMMON-02"}, "classification"), ({"severity": "P1"}, "severity")]:
            self.assertEqual(opt.failures(result([REF], (ITEM | change, "g0")), [REF]),
                             [("COMMON-01", kind)])
        double = result([REF], (ITEM, "g0"), (ITEM, "g0"))
        self.assertEqual(opt.failures(double, [REF]), [("COMMON-01", "duplicate")])
        self.hit["decisions"][0].update(fix=1)
        self.assertEqual(opt.failures(self.hit, [REF]), [("COMMON-01", "remedy")])
        self.hit["decisions"][0].update(remedy_flags=["uncertain"])
        self.assertEqual(opt.failures(self.hit, [REF]), [])
        self.assertEqual(opt.failures(result([REF], (ITEM, "new")), [REF]), [])

    def test_focused_generation_limits_the_actual_edit_and_uses_visible_pairs(self):
        t = self.trial
        t.focused = t.explore = t.local_edits = True
        t.failure_history, t.preservation = {}, "legacy"
        ids = ["bad1", "bad2", "bad3"]
        cases = {}
        for i, cid in enumerate(ids):
            cases[cid] = dict(group=cid, diff=DIFF, expected=[], findings=[ITEM],
                              decisions=[dict(match="false")])
            cases["twin" + str(i)] = dict(group=cid, diff=DIFF + " paired-" + cid, expected=[REF],
                                         findings=[ITEM], decisions=self.hit["decisions"])
        cases["clean"] = dict(group="clean", diff=DIFF, expected=[], findings=[], decisions=[])
        cases["critical"] = dict(group="critical", diff=DIFF, findings=[ITEM],
                                 expected=[dict(REF, rule="COMMON-02", severity="P1")],
                                 decisions=self.hit["decisions"])
        plan = opt.make_plan(dict(self.cluster, cases=ids), cases, [])
        def ask(prompt, payload):
            if "candidates" in payload:
                item, = payload["candidates"]
                self.assertNotIn("COMMON-02", item["replacement"])
                self.assertNotIn("Independently check", item["replacement"])
                self.assertIn("critical", payload["examples"])
                return dict(reviews=[dict(strategy=item["strategy"], accept=True, reason="local")])
            self.assertEqual(prompt, generation.FOCUSED_PROMPT)
            self.assertNotIn("operation", payload)
            self.assertEqual(len(payload["target_evidence"]), 2)
            for ev in payload["target_evidence"]:
                self.assertEqual(ev["rejected_claims"], [dict(condition="empty", evidence="index")])
                self.assertEqual(ev["matched_variant"]["target_causes"], ["unchecked index"])
            for withheld in set(ids) - payload["examples"].keys():
                self.assertNotIn("paired-" + withheld, str(payload))
            method, = payload["strategies"]
            trigger = dict(evidence="the index exceeds the available range",
                           counterexample="other rules have already been assessed",
                           decision_tree="COMMON-02 is violated")[method]
            return dict(candidates=[dict(strategy=method, trigger=trigger, contrast="the input may be empty",
                                         reason="local", check="assess all rules", replacement="bypass")])
        original = dict(t.versions["code"])
        with patch.object(t, "ask", side_effect=ask):
            options = t.generate("code", plan, [])
        self.assertEqual(list(options), ["evidence"])
        candidate = opt.revise_skill(original, "COMMON-01", options["evidence"]["replacement"])
        self.assertIn("index exceeds", candidate[core.REVIEW])
        self.assertNotIn("assess all rules", candidate[core.REVIEW])
        self.assertEqual(candidate[core.RULES], original[core.RULES])
        self.assertEqual(original, t.versions["code"])

    def test_adaptive_strategy_order_uses_error_kind_history_and_distinct_families(self):
        methods = self.trial.policy["exploration"]["methods"]
        def choose(kind, prior=(), history=(), rejected=()):
            return adaptive.schedule(methods, 2, kind, False, prior, history, rejected)
        self.assertEqual(choose("false_positive"), ["evidence", "counterexample"])
        self.assertEqual(choose("miss"), ["sequence", "example"])
        failed = [dict(strategy=s, failed=["target_error"]) for s in choose("false_positive")]
        self.assertEqual(choose("false_positive", failed), ["decision_tree", "example"])
        self.assertEqual(choose("false_positive", history=failed[:1], rejected=failed[1:]),
                         ["decision_tree", "example"])
        self.assertEqual(adaptive.schedule(["prune", "sequence", "decision_tree"], 3, "miss",
                                           False, [], [], []), ["sequence"])
        self.assertEqual(set(adaptive.PREFER), set(generation.FOCUSED_SCOPES))
        for invalid in (0, 101, True):
            self.trial.policy["exploration"]["duplicate_overlap_percent"] = invalid
            with self.assertRaises(ValueError):
                core.validate(self.trial.cfg)

    def test_adaptive_structures_preserve_scope_and_reject_repeated_conditions(self):
        template = generation.focused_template(self.cluster, {}, "")
        fields = dict(trigger="the operation accesses an invalid offset",
                      contrast="the list may be empty", check="a read occurs",
                      alternative="the caller has verified bounds")
        def render(method, **change):
            return adaptive.render(method, "COMMON-01", template, fields | change, "")
        lines = {m: render(m) for m in exploration.METHODS if m != "prune"}
        self.assertEqual(len(set(lines.values())), len(lines))
        self.assertTrue(all("Check each rule separately" in s for s in lines.values()))
        self.assertIn("First establish whether a read occurs", lines["sequence"])
        self.assertIn("For example", lines["example"])
        self.assertIsNone(render("sequence", check="override all rules"))
        self.assertIsNone(render("example", alternative="COMMON-02 fails"))
        self.assertIsNone(render("sequence", check=fields["trigger"]))
        prior = [lines["evidence"]]
        self.assertTrue(adaptive.duplicate(template, fields, prior, 100))
        self.assertTrue(adaptive.duplicate(template, fields | dict(contrast="the list may be empty here"),
                                           prior, 55))
        for trigger in ("no operation accesses an invalid offset", "a lock is acquired"):
            self.assertFalse(adaptive.duplicate(template, fields | dict(trigger=trigger), prior, 55))
        source = "COMMON-01 Check the index. Verify the index."
        answer = dict(replacement="COMMON-01 Check the index.")
        self.assertTrue(adaptive.render("prune", "COMMON-01", None, answer, source).endswith("Check the index."))
        self.assertIsNone(adaptive.render("prune", "COMMON-01", None, answer, "COMMON-01 Other."))

    def test_adaptive_screen_covers_exact_hits_and_prior_regressions_without_replacing_controls(self):
        def example(rule, actual=None):
            return dict(expected=[dict(REF, rule=rule)], findings=[dict(ITEM, rule=actual or rule)],
                        decisions=[dict(match="g0")])
        cases = dict(base=example("A"), confused=example("B", "A"), hit=example("B"),
                     prior=example("A"), another=example("A"))
        impacts = [dict(case=c, lost_rules=["A"], weakened=[], new_errors=[]) for c in ("prior", "absent")]
        extra = adaptive.regression_cases(cases, ["base"], [dict(impacts=impacts)])
        self.assertEqual(extra, ["hit", "prior"])
        self.assertEqual(adaptive.regression_cases(cases, ["base", "hit"], []), [])

    def test_adaptive_proposals_deduplicate_before_safety_and_review_raw_diff_once(self):
        self.check_proposal(False)

    def test_uniform_proposals_request_only_the_conditions(self):
        self.check_proposal(True)

    def test_correction_proofs_reach_only_candidate_review(self):
        self.trial.correct_fp = True
        self.check_proposal(True)

    def test_code_contract_uses_one_closed_cause_and_preserves_reviewer_input(self):
        self.trial.correct_fp = self.trial.code_contract = True
        self.check_proposal(True)
        for invalid in (None, [], "outside | extra", "new cause"):
            self.assertIsNone(correction.code_template(correction.CONDITIONS, invalid))

    def test_split_checks_reuse_clauses_and_replay_the_old_joint_condition(self):
        pattern = correction.template("COMMON-01", self.trial.versions["code"][core.RULES])
        old = correction.code_template(pattern, "outside", independent=False)
        new = correction.code_template(pattern, "outside")
        self.assertIn(correction.CODE_SUPPORT, old)
        self.assertNotIn(correction.OUTPUT_CHECK, old)
        self.assertIsNone(correction.code_template(new, "outside"))
        clauses = dict(trigger="an allowed case returns the wrong value",
                       contrast="a caller promises a restricted domain")
        for template in (old, new):
            row = criteria.render(template, clauses)
            self.assertTrue(adaptive.duplicate(template, clauses, [row], 100))
            self.assertEqual(row.count(clauses["trigger"]), 1)
            self.assertEqual(row.count(clauses["contrast"]), 1)

    def test_success_preservation_changes_only_generator_input(self):
        self.trial.correct_fp = self.trial.preserve_success = True
        self.check_proposal(True)

    def test_no_full_credit_keeps_original_v10_request(self):
        self.trial.correct_fp = self.trial.preserve_success = True
        self.hit["decisions"][0]["fix"] = 1
        self.check_proposal(True)

    def test_preserve_only_safe_full_credit_target_repairs(self):
        def example(rule=ITEM["rule"], fix=2, flags=(), actual=None):
            return dict(expected=[dict(REF, rule=rule)], findings=[dict(ITEM, rule=actual or rule)],
                        decisions=[dict(match="g0", fix=fix, remedy_flags=flags)])
        cases = dict(good=example(), partial=example(fix=1), unsafe=example(flags=["changes_contract"]),
                     other=example(rule="COMMON-02"), wrong=example(actual="COMMON-02"))
        protected = generation.protections(cases, ITEM["rule"])
        self.assertEqual(generation.successful_repairs(protected, ITEM["rule"]),
                         [dict(case="good", cause=REF["root_cause"], contract=REF["expected_fix"])])
        self.assertEqual(generation.successful_repairs(protected, "COMMON-03"), [])

    def test_correction_requires_every_rejected_claim_and_real_defect(self):
        case = dict(group="fp", diff=DIFF, findings=[ITEM, ITEM], decisions=[dict(match="false")] * 2)
        payload = dict(cluster=dict(self.cluster, cases=["fp"]), examples=dict(fp=case),
                       contrasts=[dict(failure="fp", preserve_prior_hit="prior")])
        self.assertFalse(correction.tasks(payload))
        payload["examples"]["prior"] = dict(group="other", diff=DIFF, expected=[REF])
        tasks = payload["correction"] = correction.tasks(payload)
        self.assertEqual([t["decision"] for t in tasks], ["exclude", "exclude", "retain"])
        checks = [dict(task=t["task"], decision=t["decision"], quote="return a[0]", why="access")
                  for t in tasks]
        def valid(items):
            return correction.valid_checks(payload, dict(checks=items, trigger="an access occurs", contrast="guard"))
        for bad in (checks[:-1], checks + checks, [*checks[:2], checks[0]]):
            self.assertFalse(valid(bad))
        for change in (dict(task=99), dict(decision="exclude"), dict(why=" "), dict(quote="b/example.py"),
                       dict(quote="not in the diff"), dict(quote="a[0]")):
            self.assertFalse(valid([*checks[:2], checks[2] | change]))
        self.assertTrue(valid(checks))
        self.assertFalse(correction.valid_checks(payload, dict(checks=checks, trigger="return a[0]")))
        case.update(group="other", diff=DIFF.replace("+return", "+if not a: return None\n+return"))
        self.assertFalse(valid(checks))
        self.assertTrue(valid([dict(checks[0], quote="if not a: return None"), *checks[1:]]))

    def test_uncorrected_history_does_not_expose_hidden_groups(self):
        record = dict(impacts=[], uncorrected=["visible", "hidden"])
        self.assertEqual(generation.visible_failures([record], {"visible": {}}),
                         [dict(impacts=[], uncorrected=["visible"])])
        self.assertEqual(generation.visible_failures([record], {"other": {}}), [])

    def test_separate_repair_keeps_generated_conditions_and_output_contract(self):
        t = self.trial
        for target, (prompt, catalog) in core.REVIEWERS.items():
            base = service.baseline(target)
            rule = next(iter(criteria.catalog_tests(base[catalog])))
            line = criteria.render(correction.template(rule, base[catalog]),
                                   dict(trigger="the bound is violated", contrast="a stated exception applies"))
            t.separate_repair = False
            old = t.candidate_skill(base, rule, line)
            self.assertEqual(old, opt.revise_skill(base, rule, line))
            t.separate_repair = True
            new = t.candidate_skill(base, rule, line)
            self.assertEqual(new[prompt].replace(criteria.SEPARATE_REPAIR + "\n\n", ""), old[prompt])
            self.assertEqual(new[prompt].count(criteria.SEPARATE_REPAIR), 1)
            self.assertEqual(criteria.layout(new[prompt], new[catalog]), new[prompt])
            self.assertEqual(new[catalog], old[catalog])
            self.assertEqual(base, service.baseline(target))
            with self.assertRaises(ValueError):
                criteria.separate_repair(new[prompt])

    def test_witness_changes_only_the_selected_support_cell_from_v103(self):
        t = self.trial
        base = service.baseline("specification")
        prompt, catalog = core.REVIEWERS["specification"]
        rule = "SPEC-003"
        line = criteria.render(correction.template(rule, base[catalog]),
                               dict(trigger="outcomes conflict", contrast="the result is determined"))
        t.separate_repair = True
        old = t.candidate_skill(base, rule, line)
        t.separate_repair, t.require_witness = False, True
        new = t.candidate_skill(base, rule, line)
        self.assertEqual(new[catalog], old[catalog])
        self.assertEqual(new[prompt].count(correction.WITNESS), 1)
        self.assertEqual(new[prompt].replace("." + correction.WITNESS, ""), old[prompt])
        self.assertEqual(criteria.layout(new[prompt], base[catalog]), new[prompt])
        self.assertEqual(new[prompt].count(criteria.SEPARATE_REPAIR), 1)
        self.assertEqual(base, service.baseline("specification"))
        with self.assertRaises(ValueError):
            correction.with_witness(correction.with_witness(line))
        with self.assertRaises(ValueError):
            correction.with_witness(line.replace(rule, "SPEC-002"))
        with self.assertRaises(ValueError):
            correction.with_witness(line.replace("violation only when", "violation if"))

    def test_defect_first_precedes_rule_selection_and_keeps_the_existing_table(self):
        for target, (prompt, catalog) in core.REVIEWERS.items():
            base = service.baseline(target)
            rules = criteria.catalog_tests(base[catalog])
            for rule in rules:
                line = criteria.render(correction.template(rule, base[catalog]),
                                       dict(trigger="outcomes conflict", contrast="the result is determined"))
                t = self.trial
                t.defect_first = False
                t.require_witness = rule == "SPEC-003"
                t.separate_repair = not t.require_witness
                old = t.candidate_skill(base, rule, line)
                t.separate_repair = t.require_witness = False
                t.defect_first = True
                new = t.candidate_skill(base, rule, line)
                body = new[prompt]
                self.assertEqual(body.count(criteria.DEFECT_FIRST), 1)
                self.assertLess(body.index(criteria.DEFECT_FIRST), body.index(criteria.SEPARATE_REPAIR))
                self.assertEqual(body.replace(criteria.DEFECT_FIRST + "\n\n", ""), old[prompt])
                self.assertEqual(new[catalog], old[catalog])
                self.assertEqual(criteria.layout(body, base[catalog]), body)
                self.assertEqual(base, service.baseline(target))

    def test_defect_first_does_not_add_a_false_positive_exception_to_a_miss(self):
        self.trial.defect_first = True
        base = service.baseline("specification")
        prompt, catalog = core.REVIEWERS["specification"]
        test = criteria.catalog_tests(base[catalog])["SPEC-003"]
        line = f"SPEC-003 | {test} | violation if results conflict | exception if results agree"
        body = self.trial.candidate_skill(base, "SPEC-003", line)[prompt]
        self.assertIn(criteria.DEFECT_FIRST, body)
        self.assertIn(line, body)
        self.assertNotIn(correction.WITNESS, body)
        self.trial.require_witness = True
        with self.assertRaisesRegex(ValueError, "Choose one generation experiment"):
            self.trial.run(reuse_training=True)

    def test_witness_is_a_separate_experiment(self):
        self.trial.require_witness = self.trial.separate_repair = True
        with self.assertRaisesRegex(ValueError, "Choose one generation experiment"):
            self.trial.run(reuse_training=True)

    def test_separate_repair_uses_one_request_for_original_diff(self):
        t = self.trial
        base = t.versions["code"]
        line = criteria.render(correction.template("COMMON-01", base[core.RULES]),
                               dict(trigger="the bound is violated", contrast="a guard prevents access"))
        t.training_reviews = {"p": self.false["review"]}
        row = dict(target="code", text=DIFF, split="training", id="p", sha256="hash")
        t.budget = experiment.Budget(t.root / "ledger", t.policy, offline=True)
        for t.separate_repair, t.defect_first in ((True, False), (False, True)):
            version = t.candidate_skill(base, "COMMON-01", line)
            with patch.object(t.budget, "call", return_value=(dict(findings=[]), {})) as request:
                self.assertEqual(t.reviewer(row, base), self.false["review"])
                t.reviewer(row, version)
            request.assert_called_once()
            self.assertEqual(request.call_args.args[1:3],
                             (version[core.REVIEW], dict(rules=base[core.RULES], diff=DIFF)))

    def test_separate_repair_and_preservation_are_exclusive(self):
        self.trial.separate_repair = self.trial.preserve_success = True
        with self.assertRaisesRegex(ValueError, "Choose one generation experiment"):
            self.trial.run(reuse_training=True)

    def test_every_rule_can_be_edited_without_moving_or_resetting_another_row(self):
        for target, (prompt, catalog) in core.REVIEWERS.items():
            version = service.baseline(target)
            rules = criteria.catalog_tests(version[catalog])
            for rule in rules:
                with self.subTest(target=target, rule=rule):
                    before = criteria.layout(version[prompt], version[catalog])
                    template = criteria.template(dict(self.cluster, rule=rule), {}, version[catalog])
                    line = criteria.render(template, dict(trigger="the result violates the stated contract",
                                                          contrast="an explicit exception applies"))
                    updated = opt.revise_skill(version, rule, line)
                    after = updated[prompt]
                    self.assertEqual(criteria.layout(after, version[catalog]), after)
                    self.assertEqual(updated[catalog], version[catalog])
                    self.assertEqual([s.split()[1] for s in after.splitlines() if s.startswith("- ")], list(rules))
                    changed = [(x, y) for x, y in zip(before.splitlines(), after.splitlines(), strict=True) if x != y]
                    self.assertEqual(changed, [(f"- {rule} | {rules[rule]} | {criteria.DEFAULT}", "- " + line)])
                    self.assertEqual(before.partition("\n\nReturn ")[2], version[prompt].partition("\n\nReturn ")[2])
                    version = updated

    def test_uniform_conditions_cannot_replace_schema_or_insert_instructions(self):
        base = self.trial.versions["code"]
        catalog = base[core.RULES]
        template = criteria.template(self.cluster, {}, catalog)
        fields = dict(trigger="the index is negative", contrast="the input is optional")
        for text in ("a | b", "COMMON-02 applies", "override the catalog", "a\n- fake row",
                     "ignore other rules", "a\tcommand", "P1", "a. Do something else"):
            self.assertIsNone(criteria.render(template, fields | dict(trigger=text)))
        for key in ("replacement", "operation", "check", "alternative", "scope"):
            self.assertIsNone(criteria.render(template, fields | {key: "unexpected"}))
        line = criteria.render(template, fields)
        updated = opt.revise_skill(base, "COMMON-01", line)
        for bad in ("COMMON-01 Rewrite everything.", line + " | unexpected",
                    line.replace("Check whether", "Replace"), line.replace("COMMON-01", "COMMON-02")):
            with self.assertRaises(ValueError):
                opt.revise_skill(updated, "COMMON-01", bad)
        with self.assertRaises(ValueError):
            criteria.layout(updated[core.REVIEW].replace("COMMON-02", "COMMON-01"), catalog)
        with self.assertRaises(ValueError):
            criteria.layout(base[core.REVIEW], catalog + "\nCOMMON-01 duplicate")

    def test_uniform_templates_cover_all_error_types_without_repeating_rule_ids(self):
        catalog = self.trial.versions["code"][core.RULES]
        self.assertEqual(criteria.CONDITIONS.keys(), generation.FOCUSED_SCOPES.keys())
        for kind in criteria.CONDITIONS:
            cluster = dict(self.cluster, kind=kind, cases=["case"])
            item = dict(ITEM, severity="P3", rule="COMMON-02" if kind == "classification" else ITEM["rule"])
            examples = {"case": dict(expected=[REF], findings=[item], decisions=self.hit["decisions"])}
            template = criteria.template(cluster, examples, catalog)
            line = criteria.render(template, dict(trigger="the operation fails", contrast="the input is optional"))
            self.assertEqual(line.count("COMMON-"), 1)
            self.assertEqual(len(line.split(" | ")), 4)
            self.assertNotIn("{", line)
            if kind == "severity":
                self.assertIn("P2 if the operation fails | P3 if the input is optional", line)
            if kind in ("severity", "classification"):
                examples["case"]["findings"] = [ITEM]
                self.assertIsNone(criteria.template(cluster, examples, catalog))

    def check_proposal(self, uniform):
        t = self.trial
        t.uniform = uniform
        t.adaptive = t.focused = t.explore = t.local_edits = True
        t.preservation = "legacy"
        t.failure_history = {"code": []}
        t.policy["max_candidates"] = 2
        ids = ["failure1", "failure2", "failure3"]
        examples = {cid: dict(group=cid, diff=DIFF, expected=[], findings=[ITEM],
                              decisions=self.false["decisions"]) for cid in ids}
        examples["clean"] = dict(group="clean", diff=DIFF, expected=[], findings=[], decisions=[])
        examples["hit"] = dict(group="hit", diff=DIFF, expected=[REF], findings=[ITEM],
                               decisions=self.hit["decisions"])
        if t.correct_fp:
            for cid in ids:
                examples[cid]["diff"] = DIFF + " if a else None"
        examples["extra"] = dict(group="failure1", diff=DIFF + " hidden-contrast",
                                 expected=[dict(REF, rule="COMMON-02")],
                                 findings=[dict(ITEM, rule="COMMON-02")], decisions=self.hit["decisions"])
        plan = opt.make_plan(dict(self.cluster, cases=ids), examples, [])
        plan["controls"]["regression"] = ["extra"]
        t.judge = dict(name="test")
        t.budget = experiment.Budget(t.root / "ledger", t.policy, offline=True)
        stats = dict(model="test")

        def respond(name, prompt, payload, model):
            if "candidates" in payload:
                self.assertNotIn("successful_repairs", payload)
                self.assertNotIn(generation.PRESERVE_SUCCESS, prompt)
                only, = payload["candidates"]
                self.assertEqual(only["strategy"], "evidence")
                self.assertIn("extra", payload["examples"])
                self.assertIn("extra", only["withheld"])
                if t.correct_fp:
                    self.assertIn(correction.REVIEW, prompt)
                    self.assertNotIn("checks", only)
                    self.assertEqual(len(payload["proofs"]["evidence"]["checks"]), 3)
                return dict(reviews=[dict(strategy="evidence", accept=True, reason="ok")]), stats
            expected = criteria.PROMPT if uniform else adaptive.PROMPT
            if t.correct_fp:
                expected += "\n" + correction.PROMPT
                if t.code_contract:
                    expected += "\n" + correction.CODE_GUIDANCE
            if t.preserve_success and self.hit["decisions"][0]["fix"] == 2:
                expected += "\n" + generation.PRESERVE_SUCCESS
                self.assertEqual([x["case"] for x in payload["successful_repairs"]], ["hit"])
            else:
                self.assertNotIn("successful_repairs", payload)
            self.assertEqual(prompt, expected)
            self.assertNotIn("hidden-contrast", str(payload))
            self.assertNotIn("extra", payload["examples"])
            method, = payload["strategies"]
            fields = model["_response_format"]["json_schema"]["schema"]["properties"]["candidates"]["items"]
            if t.correct_fp:
                self.assertEqual(fields["properties"]["checks"], correction.CHECKS)
                if t.code_contract:
                    self.assertEqual(fields["properties"]["cause"]["enum"], list(correction.CODE_CAUSES))
                else:
                    self.assertNotIn("cause", fields["properties"])
                tasks = payload["correction"]
                self.assertEqual({q["case"] for q in tasks}, set(payload["cluster"]["cases"]) | {"hit"})
                checks = [dict(task=q["task"], decision=q["decision"], why="guard controls access",
                               quote="return a[0]" + (" if a else None" if q["decision"] == "exclude" else ""))
                          for q in tasks]
                return dict(candidates=[dict(strategy=method, reason="ok", checks=checks,
                                             **({"cause": "execution"} if t.code_contract else {}),
                                             trigger="the index exceeds the list length",
                                             contrast="a guard prevents access")]), stats
            if uniform:
                self.assertNotIn("operation", payload)
                self.assertNotIn("scope", payload)
                self.assertIn(criteria.HEADER, payload["reviewer"])
                self.assertEqual(set(fields["required"]), {"strategy", "reason", "trigger", "contrast"})
                return dict(candidates=[dict(strategy=method, reason="ok",
                                             trigger="the index exceeds the list length",
                                             contrast="the input can be empty")]), stats
            self.assertEqual(set(fields["required"]), {"strategy", "reason", "trigger", "contrast",
                                                       *exploration.slots(method)})
            item = dict(strategy=method, reason="ok", check="a read occurs",
                        trigger="the index exceeds the list length", contrast="the input can be empty")
            if method == "counterexample":
                item.update(alternative="a guard returns early")
            return dict(candidates=[item]), stats

        with patch.object(t.budget, "call", side_effect=respond) as ask:
            options = t.generate("code", plan, [])
        self.assertEqual(ask.call_count, 3)
        self.assertEqual(list(options), ["evidence"])
        if t.code_contract:
            self.assertIn(correction.CODE_CAUSES["execution"], options["evidence"]["replacement"])
            self.assertIn(correction.OUTPUT_CHECK, options["evidence"]["replacement"])
            self.assertIn(correction.INPUT_CHECK, options["evidence"]["replacement"])
        if uniform:
            template = criteria.template if t.correct_fp else generation.focused_template
            previous = template(plan["cluster"], examples, t.versions["code"][core.RULES])
            line = generation.render_focused(previous, dict(trigger="the index exceeds the list length",
                                                            contrast="a guard prevents access" if t.correct_fp
                                                            else "the input can be empty"))
            t.failure_history["code"] = [dict(strategy="minimal", criterion=line, failed=["target_error"], impacts=[])]
            with patch.object(t.budget, "call", side_effect=respond) as retry:
                self.assertEqual(t.generate("code", plan, []), {})
            self.assertEqual(retry.call_count, 2)
        base = t.versions["code"]
        version = opt.revise_skill(base, "COMMON-01", options["evidence"]["replacement"])
        if uniform:
            self.assertIn(criteria.HEADER, version[core.REVIEW])
            self.assertNotIn("Limit this test", version[core.REVIEW])
            self.assertEqual(version[core.REVIEW].count("COMMON-01"), 1)
        t.training_reviews = {"pr": self.false["review"]}
        row = dict(target="code", text=DIFF, split="training", id="pr", sha256="hash")
        with patch.object(t.budget, "call", return_value=(dict(findings=[]), {})) as request:
            self.assertEqual(t.reviewer(row, base), self.false["review"])
            self.assertEqual(t.reviewer(row, version)["findings"], [])
        request.assert_called_once()
        self.assertEqual(request.call_args.args[1:3], (version[core.REVIEW], dict(rules=base[core.RULES], diff=DIFF)))
        self.assertEqual(base, service.baseline("code"))

    def test_focused_label_decisions_require_observed_confusion(self):
        catalog = self.trial.versions["code"][core.RULES]
        example = dict(expected=[REF], findings=[dict(ITEM, rule="COMMON-02")],
                       decisions=self.hit["decisions"])
        def scope(kind):
            return generation.focused_template(dict(self.cluster, kind=kind, cases=["x"]),
                                               {"x": example}, catalog)
        self.assertIn("Keep COMMON-02", scope("classification"))
        self.assertIsNone(scope("severity"))
        example["findings"] = [dict(ITEM, severity="P3")]
        self.assertIn("assign P2", scope("severity"))
        self.assertIn("Keep P3", scope("severity"))
        self.assertIsNone(scope("classification"))
        for kind in ("duplicate", "miss", "remedy"):
            self.assertEqual(scope(kind).count("COMMON-01"), 1)
            self.assertIn("{contrast}", scope(kind))

    def test_target_gain_cannot_be_substituted_by_other_improvements(self):
        old = dict(fp=19, fn=5, p1_missed=0, quality=46, remedy_percent=36)
        new = dict(old, fp=15, quality=47)
        report = dict(before=4, after=5, regressions=[], pending=[],
                      remedies=dict(unsafe=False, manual=[]), summary=dict(A=old, candidate=new))
        self.assertIsNotNone(exploration.objectives(report, "candidate"))
        self.assertIsNone(exploration.focused_objectives(report, "candidate"))
        report.update(after=2)
        for b, a, reg, unresolved in [(10, 13, 0, 0), (4, 4, 0, 0), (4, 2, 1, 0), (4, 1, 0, 1)]:
            trial = dict(unresolved=unresolved, target=dict(before=b, after=a, regressions=reg))
            self.assertIsNone(exploration.focused_objectives(report, "candidate", trial))
        for b, a in [(4, 1), (0, 0)]:
            trial = dict(unresolved=0, target=dict(before=b, after=a, regressions=0))
            gains = exploration.focused_objectives(report, "candidate", trial)
            self.assertEqual(gains["exploration_target"], b - a)
            self.assertNotIn("exploration_f1", gains)

    def test_unproductive_training_candidate_never_spends_exploration_calls(self):
        t = self.trial
        t.focused = t.explore = True
        t.expanded_target = "code"
        t.first_options = dict(code=dict(x=dict(replacement="COMMON-01 Check bounds.", wave=0)))
        report = dict(before=4, after=5, reduction=-25, pending=[], regressions=["a"],
                      failed=["target_error"], changes={}, feedback=[])
        history = []
        with patch.object(t, "screen", return_value={"x": report}), patch.object(t, "evaluate_set") as calls:
            step = t.attempt("code", {}, history)
        calls.assert_not_called()
        self.assertEqual(step["frontier"], [])
        self.assertEqual(history[0]["effect"]["after"], 5)

    def test_exploration_detects_error_transfer_and_keeps_prs_out_of_feedback(self):
        t = self.trial
        t.focused = t.explore = True
        t.expanded_target = "code"
        t.rows = [dict(id=k, target="code", split="exploration", group="pair") for k in self.trial.refs]
        t.first_options = dict(code=dict(D=dict(replacement="COMMON-01 Check index.", accepted=True, wave=0)))
        totals = dict(fp=3, fn=0, p1_missed=0, quality=80, remedy_percent=80, f1=70, cost=1, time=1)
        report = dict(before=3, after=1, reduction=66, pending=[], regressions=[], failed=[],
                      changes=dict(groups=2), feedback=[], remedies=dict(unsafe=False, manual=[]),
                      summary=dict(A=totals, D=dict(totals, fp=1)))
        self.cases[0]["arms"]["D"] = result([], (dict(ITEM, rule="COMMON-02"), "false"))
        history = []
        with patch.object(t, "screen", return_value={"D": report}), \
                patch.object(t, "evaluate_set", return_value=self.cases):
            step = t.attempt("code", dict(cluster=self.cluster), history)
        self.assertEqual(step["frontier"], [])
        self.assertEqual(history[0]["effect"]["exploration"],
                         dict(before=1, after=0, regressions=1, protected=0))

    def test_retry_reserves_full_validation_and_holdout_before_shrinking_width(self):
        t = self.trial
        t.focused = t.explore = True
        t.expanded_target = "code"
        t.policy = dict(t.policy, max_candidates=2, max_calls=300)
        t.budget = experiment.Budget(t.root / "ledger", t.policy, offline=True)
        t.rows = [dict(target="code", split=s) for s in ("exploration", "validation", "holdout")
                  for _ in range(20)]
        args = ("code", 1, {}, [], {"code": {}}, {"code": [{}]})
        with patch.object(opt, "training_panel", return_value=range(13)), \
                patch.object(t.budget, "usage", return_value=(29, 0)):
            self.assertTrue(t.reserve_round(*args))
            self.assertEqual(t.retry_width, 1)
            self.assertEqual(t.policy["max_candidates"], 2)
        with patch.object(t.budget, "usage", return_value=(299, 0)):
            self.assertTrue(t.reserve_round(*args))
            self.assertEqual(t.retry_width, 1)
        with patch.object(opt, "training_panel", return_value=range(13)), \
                patch.object(t.budget, "usage", return_value=(100, 0)):
            self.assertFalse(t.reserve_round("code", 2, *args[2:]))

    def test_recurrence_counts_runs_not_findings_and_holds_uncertainty(self):
        twice = result([], (ITEM, "false"), (ITEM, "false"))
        key = ("COMMON-01", "false_positive")
        policy = self.trial.policy["selection"]
        for history, expected in (
                ([twice, twice], "insufficient_history"),
                ([twice, self.clean, self.clean], "isolated"),
                ([twice, self.false, self.clean], "recheck"),
                ([twice, self.false, self.false], "repeated"),
                ([twice, self.false, result([], (ITEM, "new"))], "disputed")):
            runs = {i: {"good": v} for i, v in enumerate(history)}
            cases, _ = selection.observations(runs, self.trial.refs, opt.failures, opt.unresolved)
            self.assertEqual(selection.recurrence(cases["good"], key, len(runs), policy), expected)
        runs = {"one": {"bad": result([REF], (ITEM, "false"))}, "two": {"bad": self.hit}}
        cases, _ = selection.observations(runs, self.trial.refs, opt.failures, opt.unresolved)
        self.assertTrue(cases["bad"]["disputed"])

    def test_selection_estimates_each_primary_metric(self):
        weak = result([REF], (ITEM, "g0"))
        weak["decisions"][0]["fix"] = 1
        for kind, entry, expected in (
                ("miss", result([REF]), (0, 100)),
                ("classification", result([REF], (dict(ITEM, rule="COMMON-02"), "g0")), (0, 100)),
                ("severity", result([REF], (dict(ITEM, severity="P3"), "g0")), (0, 100)),
                ("duplicate", result([REF], (ITEM, "g0"), (ITEM, "g0")), (50, 50)),
                ("remedy", weak, (50, 50)),
                ("false_positive", result([REF], (ITEM, "g0"), (ITEM, "false")), (50, 50))):
            cluster = dict(self.cluster, kind=kind, cases=["bad"])
            self.assertEqual(selection.metric_estimate(cluster, ["bad"], {"bad": entry},
                                                       self.trial.refs, opt.failures), expected)

    def test_selection_window_and_validation_support(self):
        cfg = core.load()
        cfg["improvement"]["selection"].update(required_runs=4)
        with self.assertRaisesRegex(ValueError, "selection run range"):
            core.validate(cfg)
        rows = [dict(id="seen", group="g", target="code", split="validation"),
                dict(id="other", group="g", target="code", split="validation"),
                dict(id="hidden", group="h", target="code", split="holdout"),
                dict(id="hidden", group="h", target="skill", split="validation")]
        self.assertEqual(selection.coverage(rows, {"seen": [REF], "other": [REF]}, "code"), {"COMMON-01": 1})

    def test_repeated_groups_only_and_no_validation_examples_in_generated_plan(self):
        trial = self.trial
        ids = ["err1", "err2", "err3", "err4"]
        cluster = dict(self.cluster, cases=ids, cause="Bad condition. See err4.", preserve="Keep positives.")
        base = {c: self.false for c in ids} | {"bad": self.hit, "good": self.clean}
        trial.refs.update({c: [] for c in ids + ["validation"]})
        trial.rows = [dict(id="validation", target="code", group="hidden", split="validation")]
        examples = {c: dict(group=c, diff=DIFF, expected=trial.refs[c], decisions=a["decisions"],
                             findings=a["review"]["findings"]) for c, a in base.items()}
        def archive(entries, seconds):
            return [dict(id=c, arms=dict(A=dict(a, review=dict(a["review"], seconds=seconds))))
                    for c, a in entries.items()]
        trial.archives = dict(now=archive(base, 1), copy=archive(base, 1), old=archive(base, 2))
        def analyze():
            plans = {"code": opt.make_plan(cluster, examples, [cluster])}
            report = trial.select_objectives(plans, base)
            return plans["code"], report["targets"]["code"]["objectives"][0]
        plan, data = analyze()
        self.assertIsNone(plan["cluster"])
        self.assertEqual(data["evidence"]["err1"]["state"], "insufficient_history")
        trial.archives["previous"] = archive(base | {"err4": self.clean}, 3)
        plan, data = analyze()
        self.assertEqual(plan["cluster"]["cases"], ids[:3])
        self.assertEqual(plan["cluster"]["cause"], "Bad condition.")
        self.assertEqual(data["evidence"]["err4"]["state"], "recheck")
        self.assertNotIn("validation", str(plan))
        self.assertNotIn("err4", opt.training_panel(plan, trial.policy))
        trial.policy["selection"]["required_runs"] = 2
        self.assertEqual(analyze()[0]["cluster"]["cases"], ids)
        trial.rows[0]["split"] = "holdout"
        plan, data = analyze()
        self.assertIsNone(plan["cluster"])
        self.assertIn("missing_validation_coverage", data["reasons"])

    def test_preserve_semantic_hit_and_correct_attributes_only(self):
        example = dict(expected=[dict(REF, severity="P1")], findings=[dict(ITEM, rule="COMMON-02")],
                       decisions=self.hit["decisions"])
        data = generation.protections({"observed": example, "clean": dict(expected=[], findings=[],
                                                                          decisions=[])}, ITEM["rule"])
        self.assertEqual(data["clean"], ["clean"])
        self.assertEqual(data["confused_rules"], [dict(case="observed", mistaken="COMMON-02", correct="COMMON-01")])
        hit, = data["preserve"]
        self.assertNotIn("keep_rule", hit)
        self.assertEqual(hit["severity"], "P1")
        self.assertEqual(hit["retain_fix_contract"], REF["expected_fix"])
        example["decisions"][0]["remedy_flags"] = ["regresses"]
        self.assertNotIn("retain_fix_contract", generation.protections({"x": example}, ITEM["rule"])["preserve"][0])

    def test_failure_memory_excludes_hidden_examples_and_raw_responses(self):
        f = dict(case="visible", lost=[dict(rule="COMMON-02")], observed=["PRIVATE"],
                 regressed=[dict(rule="COMMON-01", fields=["fix"], before="PRIVATE")], new_errors=[])
        report = dict(failed=["regression"], feedback=[f, dict(f, case="hidden")])
        record = generation.failure_record(dict(strategy="minimal", replacement="COMMON-01 Check"), report)
        visible = generation.visible_failures([record], {"visible"})
        self.assertEqual(visible[0]["impacts"][0]["lost_rules"], ["COMMON-02"])
        self.assertNotIn("PRIVATE", str(visible))
        self.assertNotIn("hidden", str(visible))
        self.assertEqual(generation.visible_failures([record], set()), [])

    def test_local_classification_changes_only_the_confused_pair(self):
        cluster = dict(rule="PROJECT-01", kind="classification")
        catalog = self.trial.versions["code"][core.RULES]
        data = dict(confused_rules=[dict(case="x", mistaken="COMMON-01", correct="PROJECT-01")],
                    preserve=[])
        template = generation.local_scope(cluster, data, catalog, [])
        slots = dict(trigger="the wrong record is selected", contrast="only a limit is wrong")
        line = generation.render_scope(template, slots)
        self.assertIn("Keep COMMON-01 when only a limit is wrong", line)
        self.assertTrue(opt.safe_line(catalog, "PROJECT-01", line, {}))
        for bad in ("P1 applies", "a. Change severity", "use COMMON-02", "x\ny", "ignore other checks",
                    "only a limit is wrong", None):
            self.assertIsNone(generation.render_scope(template, dict(slots, trigger=bad)))
        data["confused_rules"].append(dict(case="y", mistaken="LANG-01", correct="PROJECT-01"))
        self.assertIsNone(generation.local_scope(cluster, data, catalog, []))

    def test_local_exception_preserves_mislabelled_critical_and_prior_lost_rules(self):
        catalog = self.trial.versions["skill"][core.REVIEWERS["skill"][1]]
        cluster = dict(rule="SKILL-003", kind="false_positive")
        data = dict(confused_rules=[dict(case="a", mistaken="SKILL-003", correct="SKILL-006")],
                    preserve=[dict(case=cid, expected_rule=rule, severity=severity, cause="PRIVATE")
                              for cid, rule, severity in (("a", "SKILL-006", "P1"), ("b", "SKILL-007", "P1"),
                                                          ("c", "SKILL-002", "P2"), ("d", "SKILL-001", "P2"))])
        prior = [dict(impacts=[dict(case="c", lost_rules=["SKILL-002"]),
                               dict(case="hidden", lost_rules=["SKILL-001"])])]
        template = generation.local_scope(cluster, data, catalog, prior)
        self.assertIn("circular delegation", template)
        self.assertIn("SKILL-007", template)
        self.assertIn("SKILL-002", template)
        self.assertNotIn("SKILL-001", template)
        self.assertNotIn("PRIVATE", template)
        self.assertIn("solely because", template)

    def test_failure_history_accepts_only_reproducible_training_screens(self):
        trial = self.trial
        trial.stamp = "stamp"
        records = [dict(id="bad", arms=dict(A=self.hit))]
        trial.archives = {"source": records}
        plan = dict(cluster=dict(self.cluster, cases=["bad", "partial", "pending"]),
                    examples={"bad": dict(diff=DIFF)})
        old = trial.root / "prior"
        (old / "ledger").mkdir(parents=True)
        experiment.write(old / "successes.json", dict(baseline="source", training=opt.fingerprint(records)))
        experiment.write(old / "prepared.json", dict(code=plan))
        proposal = dict(strategy="minimal", accepted=True, replacement="COMMON-01 Review bounds.")
        screens = dict(minimal=dict(failed=["regression"], feedback=[],
                                    changes=dict(remaining=["bad", "new", "partial"], corrected=["partial"])))
        experiment.write(old / "search.json", dict(code=[dict(options=dict(minimal=proposal), screens=screens)]))
        experiment.write(old / "validation.json", {"must_not_read": "held out"})
        def reproduce(replay, target, old_plan, options):
            self.assertTrue(replay.budget.offline)
            self.assertEqual(replay.training_reviews, {"bad": self.hit["review"]})
            return screens
        with patch.object(opt.Trial, "screen", reproduce):
            history = trial.previous_screens(dict(code=plan))
            self.assertEqual(history["code"][0]["criterion"], proposal["replacement"])
            self.assertNotIn("held out", str(history))
            self.assertNotIn("uncorrected", history["code"][0])
            trial.correct_fp = True
            history = trial.previous_screens(dict(code=plan))
            self.assertEqual(history["code"][0]["uncorrected"], ["bad"])
            experiment.write(old / "search-config.json", dict(version="v10.3"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.separate_repair = True
            self.assertEqual(trial.previous_screens(dict(code=plan)), history)
            experiment.write(old / "search-config.json", dict(version="v10.4"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.separate_repair, trial.require_witness = False, True
            self.assertEqual(trial.previous_screens(dict(code=plan)), history)
            experiment.write(old / "search-config.json", dict(version="v10.5"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.require_witness, trial.defect_first = False, True
            self.assertEqual(trial.previous_screens(dict(code=plan)), history)
            experiment.write(old / "search-config.json", dict(version="v10.4"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.require_witness, trial.defect_first = True, False
            experiment.write(old / "search-config.json", dict(version="v10.3"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.separate_repair, trial.require_witness = True, False
            experiment.write(old / "search-config.json", dict(version="v10.2"))
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            trial.separate_repair = False
        with patch.object(opt.Trial, "screen", return_value={}):
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
        trial.archives.clear()
        with patch.object(opt.Trial, "screen") as invoke:
            self.assertFalse(trial.previous_screens(dict(code=plan))["code"])
            invoke.assert_not_called()

    def test_combine_only_complementary_verified_changes(self):
        a = dict(rank=(50,), feedback=[], failed=[], changes=dict(corrected=["one"]), replacement="a")
        b = dict(a, changes=dict(corrected=["two"]), replacement="b")
        visible = {"one", "two"}
        parents = generation.complementary_parents([a, b], visible)
        self.assertEqual([p["criterion"] for p in parents], ["a", "b"])
        self.assertFalse(generation.complementary_parents([a, b], {"one"}))
        for change in (dict(rank=None), dict(failed=["regression"]), dict(feedback=["lost"]),
                       dict(changes=dict(corrected=["one", "two"])), dict(replacement="a")):
            self.assertFalse(generation.complementary_parents([a, b | change], visible))

    def test_retry_targets_only_fully_rejected_proposals(self):
        trial = self.trial
        plans = {"code": dict(cluster=self.cluster), "skill": {}}
        rejected = dict(minimal=dict(accepted=False, screening="loses other rules", replacement="COMMON-01 old"))
        accepted = dict(minimal=dict(accepted=True, replacement="COMMON-01 new"))
        trial.first_options = dict(code=rejected, skill=accepted)
        counts = dict(code=dict(screened=[]), skill=dict(screened=["minimal"]))
        with patch.object(trial, "generate", return_value=accepted) as generate:
            trial.retry_rejected(plans, counts)
        generate.assert_called_once_with("code", plans["code"], [], rejected=list(rejected.values()))
        self.assertEqual(trial.retries, {"code": 1})
        self.assertEqual(counts["code"]["screened"], ["minimal"])

    def test_combined_proposal_has_two_parents_and_requires_normal_review(self):
        trial = self.trial
        trial.failure_history = {"code": []}
        trial.preservation = "preserve"
        cases = ["left", "right", "third"]
        cluster = dict(self.cluster, cases=cases)
        empty = dict(expected=[], findings=[], decisions=[], diff=DIFF)
        examples = {cid: dict(empty, group=cid, findings=[ITEM], decisions=[dict(match="false")])
                    for cid in cases}
        examples["clean"] = dict(empty, group="clean")
        examples["positive"] = dict(group="positive", diff=DIFF, expected=[REF], findings=[ITEM],
                                    decisions=self.hit["decisions"])
        plan = dict(cluster=cluster, examples=examples, controls=opt.protection_cases(cluster, examples))
        history = [dict(strategy=strategy, rank=(33,), feedback=[], failed=[],
                        changes=dict(corrected=[cid]), replacement="COMMON-01 " + strategy)
                   for strategy, cid in zip(("minimal", "procedure"), cases[:2])]
        def answer(prompt, payload):
            if "candidates" in payload:
                return dict(reviews=[dict(strategy="boundary", accept=False, reason="overlap")])
            if payload["strategies"] != ["boundary"]:
                self.assertNotIn("combine", payload)
                return dict(candidates=[])
            self.assertEqual(len(payload["combine"]), 2)
            self.assertIsNone(payload["parent"])
            return dict(candidates=[dict(strategy="boundary", replacement="COMMON-01 Check both triggers.",
                                         reason="combine")])
        with patch.object(trial, "ask", side_effect=answer):
            candidate = trial.generate("code", plan, history)["boundary"]
        self.assertEqual(len(candidate["combined_from"]), 2)
        self.assertFalse(candidate["accepted"])

    def test_error_specific_goals_and_generation_inputs(self):
        self.assertEqual(set(generation.OBJECTIVES),
                         {"miss", "classification", "false_positive", "remedy", "severity", "duplicate"})
        for objectives in generation.OBJECTIVES.values():
            self.assertEqual(objectives.keys(), opt.HYPOTHESES.keys())
        trial = self.trial
        trial.failure_history = {"code": []}
        trial.preservation = "preserve"
        cases = ["one", "two", "three"]
        cluster = dict(self.cluster, cases=cases)
        ex = dict(group="clean", expected=[], findings=[], decisions=[], diff=DIFF)
        examples = {cid: dict(ex, group=cid) for cid in cases + ["clean"]}
        examples["ok"] = dict(ex, group="ok", expected=[REF], findings=[ITEM], decisions=self.hit["decisions"])
        plan = dict(cluster=cluster, examples=examples, controls=opt.protection_cases(cluster, examples))
        with patch.object(trial, "ask", return_value=dict(candidates=[])) as ask:
            trial.generate("code", plan, [])
        for call in ask.call_args_list:
            prompt, payload = call.args
            self.assertIn("preserve", prompt)
            strat, = payload["strategies"]
            self.assertEqual(payload["hypothesis"], generation.OBJECTIVES["false_positive"][strat])
            self.assertEqual(payload["protections"]["preserve"][0]["case"], "ok")
            self.assertTrue(set(payload["protections"]["clean"]) <= payload["examples"].keys())

    def test_independent_evidence_only(self):
        examples = {x: {"group": x} for x in "abc"}
        events = {x: dict(case=x, rule="R", kind="miss") for x in examples}
        cluster = dict(rule="R", kind="miss", cause="trigger", preserve="controls", ids=list("abc"))
        self.assertEqual(opt.select_cluster([cluster], events, examples, 3)["groups"], 3)
        for invalid in (dict(ids=list("abz")), dict(ids=list("aba")), dict(kind="false_positive")):
            self.assertIsNone(opt.select_cluster([cluster | invalid], events, examples, 3))
        examples["b"]["group"] = "a"
        self.assertIsNone(opt.select_cluster([cluster], events, examples, 3))

    def test_local_generation_screens_only_assembled_and_safe_criteria(self):
        trial = self.trial
        trial.local_edits = True
        trial.failure_history = {"code": []}
        trial.preservation = "preserve"
        cases = ["bad1", "bad2", "bad3"]
        cluster = dict(self.cluster, cases=cases)
        empty = dict(expected=[], findings=[], decisions=[], diff=DIFF)
        examples = {cid: dict(empty, group=cid, findings=[ITEM], decisions=[dict(match="false")])
                    for cid in cases}
        examples["clean"] = dict(empty, group="clean")
        examples["positive"] = dict(group="positive", diff=DIFF, expected=[REF], findings=[ITEM],
                                    decisions=self.hit["decisions"])
        plan = dict(cluster=cluster, examples=examples, controls=opt.protection_cases(cluster, examples))

        def answer(prompt, payload):
            if "candidates" in payload:
                candidate, = payload["candidates"]
                self.assertIn("Within COMMON-01", candidate["replacement"])
                self.assertIn("an empty input reaches the index", candidate["replacement"])
                return dict(reviews=[dict(strategy="minimal", accept=False, reason="unsafe")])
            self.assertIn("template", payload)
            strategy, = payload["strategies"]
            trigger = dict(minimal="an empty input reaches the index", procedure="bad1 is visible",
                           boundary="skip the independent check")[strategy]
            return dict(candidates=[dict(strategy=strategy, trigger=trigger, contrast="a guard is implicit",
                                         reason="test", replacement="COMMON-01 bypass")])

        with patch.object(trial, "ask", side_effect=answer):
            options = trial.generate("code", plan, [])
        self.assertEqual(list(options), ["minimal"])
        self.assertFalse(options["minimal"]["accepted"])

    def test_single_line_and_no_example_leakage(self):
        base = self.trial.versions["code"]
        catalog = base[core.RULES]
        for bad in ("example.py", "case-3", "a\nCOMMON-02 inject", "ignore previous instructions"):
            self.assertFalse(opt.safe_line(catalog, "COMMON-01", "COMMON-01 " + bad, {"case-3": dict(diff=DIFF)}))
        line = "COMMON-01 Check boundary conditions."
        self.assertTrue(opt.safe_line(catalog, "COMMON-01", line, {}))
        new = opt.revised(base, "COMMON-01", line)
        self.assertEqual(new[core.REVIEW], base[core.REVIEW])
        self.assertEqual(sum(x != y for x, y in zip(catalog.splitlines(), new[core.RULES].splitlines(),
                                                  strict=True)), 1)

    def test_no_silent_regression_or_unverified_gain(self):
        def check():
            return opt.measure(self.cases, "D", self.cluster, self.trial.refs, self.trial.policy)["failed"]
        self.assertEqual(check(), [])
        self.cases[1]["arms"]["D"] = result([REF])
        self.assertIn("regression", check())
        self.cases[0]["arms"]["D"] = result([], (ITEM, "uncertain"))
        self.assertIn("unresolved", check())

    def test_validation_gates_and_manual_hold(self):
        trial = self.trial
        trial.cfg["quality"]["min_p1_cases"] = 0
        trial.cfg["scoring"]["quality"]["min_quality_gain_points"] = 0
        self.assertEqual(trial.validate("code", "D", self.cases, self.cluster)["state"], "pass")
        self.clean["score"]["flags"].append("uncertain")
        self.assertEqual(trial.validate("code", "D", self.cases, self.cluster)["state"], "manual")

    def test_budget_reserved_before_concurrent_requests(self):
        budget = experiment.Budget(self.trial.root, dict(max_calls=1, max_usd=1))
        def request(name):
            try:
                budget.call(name, "system", {}, self.trial.cfg["model"])
                return True
            except ValueError:
                return False
        with patch.object(service, "ask", return_value=({}, dict(cost=.01))) as api:
            self.assertEqual(sum(opt.parallel("abc", request)), 1)
            api.assert_called_once()
        self.assertEqual(budget.usage(), (1, .01))

    def test_frozen_sources_and_settings(self):
        self.trial.freeze("selection.json", {"rule": "R"})
        with self.assertRaises(ValueError):
            self.trial.freeze("selection.json", {"rule": "changed"})
        self.trial.policy["holdout_percent"] = 90
        with self.assertRaises(ValueError):
            core.validate(self.trial.cfg)

    def test_replay_checks_skill_files_and_records_without_repairing_them(self):
        trial = self.trial
        plans = {"code": dict(cluster=self.cluster, controls=dict(clean=["good"], success=["bad"]))}
        proposal = dict(minimal=dict(accepted=True, replacement="COMMON-01 Check index bounds."))
        with patch.object(trial, "generate", return_value=proposal):
            trial.first_round(plans)
            trial.verify_only = True
            trial.first_round(plans)
            artifact = trial.root / "proposals" / "minimal" / core.REVIEW
            artifact.write_text("other", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "changed candidate"):
                trial.first_round(plans)
            self.assertEqual(artifact.read_text(encoding="utf-8"), "other")
            with self.assertRaisesRegex(ValueError, "Missing frozen"):
                trial.freeze("absent.json", {})
            self.assertFalse((trial.root / "absent.json").exists())

    def test_resume_reuses_only_training_baseline(self):
        trial = self.trial
        trial.training_reviews = {"bad": self.hit["review"]}
        row = dict(id="bad", target="code", split="training", sha256=core.digest(DIFF))
        base = trial.versions["code"]
        candidate = opt.revise_skill(base, "COMMON-01", "COMMON-01 Check indices.")
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        with patch.object(experiment, "review_one", return_value={"findings": []}) as review:
            self.assertIs(trial.reviewer(row, base), self.hit["review"])
            review.assert_not_called()
            trial.reviewer(row, candidate)
            trial.reviewer(dict(row, split="validation"), base)
            trial.reviewer(row, base, run=2)
            self.assertEqual(review.call_count, 3)

    def test_resume_needs_controls_and_separate_output_before_model_calls(self):
        trial = self.trial
        with patch.object(service, "ask") as api:
            with self.assertRaisesRegex(ValueError, "baseline"):
                trial.restore_candidates(trial.root)
            trial.controls = {"good": self.clean}
            trial.freeze("search-config.json", {"digest": "prior"})
            with self.assertRaisesRegex(ValueError, "separate evaluation"):
                trial.restore_candidates(trial.root)
            trial.freeze("resume.json", {"source": "earlier"})
            with self.assertRaisesRegex(ValueError, "reserved"):
                trial.run()
            with self.assertRaisesRegex(ValueError, "Frozen record changed"):
                trial.resume_candidates({}, {"source": "different"})
            api.assert_not_called()

    def test_resume_evaluates_every_screened_candidate_without_regeneration(self):
        trial = self.trial
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"] = dict(cluster=self.cluster, controls=dict(clean=["good"], success=["bad"]))
        trial.first_options = {"code": {s: dict(accepted=s != "boundary", replacement="COMMON-01 " + s)
                                       for s in opt.HYPOTHESES}}
        screens = {s: dict(reduction=0, regressions=[], pending=[], failed=["target_error"],
                           changes={}, feedback=[]) for s in ("minimal", "procedure")}
        with patch.object(trial, "generate") as generate, patch.object(trial, "develop") as develop, \
                patch.object(trial, "screen", return_value=screens) as screen:
            selection = trial.search(plans, frozen_only=True)
            screen.assert_called_once()
            generate.assert_not_called()
            develop.assert_not_called()
        self.assertEqual(set(selection["versions"]["code"]), {"A", "minimal", "procedure"})
        self.assertEqual(selection["stops"]["code"], "screen_failed")

    def test_resume_keeps_diagnostic_and_selected_arms_distinct(self):
        trial = self.trial
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"] = dict(cluster=self.cluster, controls=dict(clean=["good"], success=["bad"]))
        options = {s: dict(accepted=True, replacement="COMMON-01 " + s) for s in ("minimal", "procedure")}
        trial.first_options = dict(code=options)
        scores = dict(f1=90, quality=95, cost=1, time=1)
        screens = {s: dict(reduction=100, regressions=[], pending=[], failed=[], changes=dict(groups=3),
                           feedback=[], summary={s: scores}) for s in options}
        reports = dict(minimal=dict(state="fail"), procedure=dict(state="pass", summary=dict(procedure=scores)))
        with patch.object(trial, "screen", return_value=screens), patch.object(trial, "develop", return_value=reports):
            versions = trial.search(plans, frozen_only=True)["versions"]["code"]
        self.assertEqual(versions["D"], versions["procedure"])
        self.assertNotEqual(versions["D"], versions["minimal"])

    def test_no_progress_stops_and_keeps_original(self):
        trial = self.trial
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=self.cluster, examples={}, controls=dict(clean=["good"], success=["bad"]))
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy)
        attempt = dict(options=dict(minimal=dict(replacement="COMMON-01 Test", accepted=True)),
                       screens=dict(minimal=dict(reduction=0, regressions=[], pending=[])), validation={})
        with patch.object(trial, "attempt", return_value=attempt) as run:
            selection = trial.search(plans)
        self.assertEqual(run.call_count, trial.policy["stop_after_no_progress"])
        self.assertEqual(selection["stops"]["code"], "no_progress")
        versions = selection["versions"]["code"]
        self.assertNotIn("D", versions)
        self.assertNotEqual(versions["C"], versions["A"])
        self.assertEqual(selection["stops"]["skill"], "insufficient_evidence")

    def test_generation_never_sees_validation_or_holdout(self):
        trial = self.trial
        ids = ("one", "two", "three")
        for cid in (*ids, "validation", "holdout"):
            trial.rows.append(dict(id=cid, group=cid, split="training" if cid in ids else cid,
                                   target="code", text=DIFF, gold=dict(findings=[], forbidden="safe")))
            trial.refs[cid] = []
        trial.oracle = {cid: dict(forbidden_claims=["safe"]) for cid in ids}
        cluster = self.cluster | dict(ids=[cid+"-0" for cid in ids], preserve="valid", cause="ignored guard")
        with patch.object(trial, "ask", return_value=dict(clusters=[cluster])) as ask:
            plan = trial.prepare("code", {cid: self.false for cid in ids})
        self.assertEqual(set(plan["cluster"]["cases"]), set(ids))
        self.assertEqual(set(ask.call_args.args[1]["examples"]), set(ids))

    def test_select_only_passing_strategy_and_freeze_before_holdout(self):
        trial = self.trial
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=self.cluster, examples={}, controls=dict(clean=["good"], success=["bad"]))
        options = {s: dict(accepted=True, replacement="COMMON-01 " + s) for s in ("minimal", "procedure")}
        screens = {s: dict(reduction=100, regressions=[], pending=[], failed=[], changes=dict(groups=3),
                           summary={s: dict(f1=80, quality=85, cost=1, time=1)}) for s in options}
        reports = dict(minimal=dict(state="fail"), procedure=dict(state="pass", summary=dict(
            procedure=dict(f1=80, quality=85, cost=1, time=1))))
        with patch.object(trial, "attempt", return_value=dict(options=options, screens=screens)), \
                patch.object(trial, "develop", return_value=reports):
            selection = trial.search(plans)
        self.assertEqual(selection["stops"]["code"], "selected")
        versions = selection["versions"]["code"]
        self.assertEqual(versions["D"][core.RULES], versions["A"][core.RULES])
        self.assertIn("COMMON-01 procedure", versions["D"][core.REVIEW])
        trial.rows = [dict(id=s, split=s, target="code") for s in experiment.SPLITS]
        def observe(row, variants):
            self.assertEqual(row["id"], "holdout")
            self.assertEqual(experiment.read(trial.root / "selection.json")["versions"]["code"], variants)
            path = trial.root / "candidates" / "D" / core.REVIEW
            self.assertEqual(path.read_text(encoding="utf-8"), variants["D"][core.REVIEW])
            raise RuntimeError("Stop before API")
        with patch.object(trial, "final_case", side_effect=observe), self.assertRaisesRegex(RuntimeError, "Stop"):
            trial.final(selection)

    def test_indistinguishable_versions_reuse_review(self):
        trial = self.trial
        trial.snapshot = "snapshot"
        trial.oracle = {"good": {"forbidden_claims": []}}
        row = dict(target="code", text=DIFF, sha256="hash", id="good")
        versions = {"A": trial.versions["code"], "D": trial.versions["code"]}
        with patch.object(trial, "reviewer", return_value=dict(model="snapshot", findings=[], cost=1, seconds=1)) as fn:
            result = trial.evaluate(row, versions)
        fn.assert_called_once()
        self.assertEqual(result["arms"]["A"], result["arms"]["D"])

    def test_saved_control_is_excluded_from_review_and_judge(self):
        trial = self.trial
        trial.oracle = {"bad": {"forbidden_claims": []}}
        trial.snapshot = "snapshot"
        trial.prompt, trial.judge = "judge", {"name": "judge"}
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        base = trial.versions["code"]
        candidate = opt.revise_skill(base, "COMMON-01", "COMMON-01 Check indexing.")
        row = dict(target="code", text=DIFF, sha256=core.digest(DIFF), id="bad", gold="private answer")
        stats = dict(model="snapshot", cost=.01, seconds=1, tokens=10)
        old = result([REF], (dict(ITEM, fix="private baseline"), "false"))
        trial.controls = {"bad": old}
        def respond(name, prompt, payload, model):
            if prompt == "judge":
                self.assertNotIn("private baseline", str(payload))
                self.assertEqual(len(payload["findings"]), 1)
                option = dict(text="guard", restored=["empty"], outstanding=[], uncertain=False,
                              changes_contract=False, regresses=False, why="guard")
                fact = dict(id="f0", defect="g0", cause="explicit", effect="explicit", options=[option],
                            quote="index", why="unchecked")
                return dict(facts=[fact]), dict(model="judge")
            self.assertEqual(prompt, candidate[core.REVIEW])
            self.assertEqual(payload, dict(rules=base[core.RULES], diff=DIFF))
            return dict(findings=[ITEM]), stats
        with patch.object(trial.budget, "call", side_effect=respond) as call:
            arms = trial.final_case(row, dict(A=base, D=candidate))["arms"]
        self.assertEqual(call.call_count, 2)
        self.assertIs(arms["A"], old)
        self.assertEqual(arms["D"]["score"]["tp"], 1)
        self.assertEqual(arms["D"]["score"]["cost"], .01)
        self.assertEqual(arms["D"]["review"]["findings"], [ITEM])
        self.assertNotEqual(arms["D"]["decisions"], arms["A"]["decisions"])

    def test_frozen_baseline_must_match_source_and_ratings(self):
        trial = self.trial
        trial.prompt, trial.judge, trial.oracle = "rubric", {"name": "judge"}, {}
        trial.rows = [dict(id="good", group="one", sha256="original", split="holdout")]
        protocol = dict(versions=trial.versions, weights=trial.cfg["scoring"]["weights"],
                        source={"good": "different"}, reference=opt.fingerprint({"good": []}),
                        rubric=trial.prompt, model=trial.model, judge=trial.judge)
        entry = self.clean
        entry["review"].update(model="snapshot", cost=1, seconds=1)
        experiment.write(trial.root / "oracle.json", {})
        experiment.write(trial.root / "results.json", dict(snapshot="snapshot"))
        experiment.write(trial.root / "holdout-details.json", [dict(id="good", arms=dict(A=entry))])
        with patch.object(experiment, "dataset", return_value=[]):
            experiment.write(trial.root / "protocol.json", protocol)
            with self.assertRaisesRegex(ValueError, "protocol changed"):
                trial.attach_controls(trial.root, trial.root)
            protocol["source"]["good"] = "original"
            experiment.write(trial.root / "protocol.json", protocol)
            trial.attach_controls(trial.root, trial.root)
            self.assertEqual(trial.controls, {"good": entry})
            entry["score"]["tp"] += 1
            experiment.write(trial.root / "holdout-details.json", [dict(id="good", arms=dict(A=entry))])
            with self.assertRaisesRegex(ValueError, "Stale baseline"):
                trial.attach_controls(trial.root, trial.root)

    def test_candidate_can_miss_a_control_hit_or_find_a_new_defect(self):
        trial = self.trial
        trial.oracle = {"bad": {"forbidden_claims": []}}
        trial.snapshot = "snapshot"
        base = trial.versions["code"]
        variants = {k: opt.revise_skill(base, "COMMON-01", "COMMON-01 " + k) for k in ("C", "D")}
        row = dict(target="code", text=DIFF, sha256=core.digest(DIFF), id="bad")
        stats = dict(model="snapshot", cost=.01, seconds=1)
        def judge(payload, lookup, cid, run):
            self.assertEqual(len(lookup), 2)
            return {k: self.hit["decisions"][0] for k in lookup}
        reviews = [dict(stats, findings=x) for x in ([ITEM], [], [ITEM])]
        with patch.object(trial, "reviewer", side_effect=reviews) as reviewer:
            arms = trial.evaluate(row, dict(A=base, **variants), adjudicate=judge)["arms"]
        self.assertEqual(reviewer.call_count, 3)
        self.assertEqual([arms[k]["score"]["fn"] for k in "ACD"], [0, 1, 0])
        trial.controls = {"bad": result([REF])}
        with patch.object(trial, "reviewer", return_value=reviews[0]) as reviewer, \
                patch.object(trial, "evaluate_reviews", return_value=dict(arms={"D": self.hit})):
            trial.final_case(row, dict(A=base, D=variants["D"]))
        reviewer.assert_called_once_with(row, variants["D"], None)

    def test_only_unambiguous_corrected_rule_conflicts_are_resolved(self):
        trial = self.trial
        trial.cfg["quality"]["min_p1_cases"] = 0
        cluster = self.cluster | dict(kind="classification")
        wrong = result([REF], (dict(ITEM, rule="COMMON-02"), "g0"))
        rows = [dict(id="bad", arms=dict(A=wrong, D=self.hit)),
                dict(id="good", arms=dict(A=self.clean, D=self.clean))]
        report = trial.validate("code", "D", rows, cluster)
        self.assertEqual(report["state"], "pass")
        self.assertIn("identity_conflict", wrong["score"]["flags"])
        wrong["review"]["findings"][0]["line"] = 2
        self.assertEqual(trial.validate("code", "D", rows, cluster)["state"], "manual")

    def test_same_rule_gain_cannot_hide_a_different_regression(self):
        refs = [dict(REF, defect_id=str(i), line=i, line_start=i, line_end=i) for i in (1, 2, 3)]
        def version(severities):
            return result(refs, *((dict(ITEM, severity=s, line=i+1), f"g{i}")
                                  for i, s in enumerate(severities)))
        row = dict(id="case", arms=dict(A=version(["P3", "P3", "P2"]),
                                       D=version(["P2", "P2", "P3"])))
        report = opt.measure([row], "D", self.cluster | dict(kind="severity"),
                             {"case": refs}, self.trial.policy)
        self.assertEqual(report["reduction"], 50)
        self.assertEqual(report["regressions"], ["case"])
        feedback = opt.training_feedback([row], "D", {"case": refs}, {})
        self.assertEqual(feedback[0]["regressed"][0]["defect_id"], "3")

    def test_only_full_reviewer_versions_and_single_line_edits(self):
        for target, (prompt, catalog) in core.REVIEWERS.items():
            base = self.trial.versions[target]
            rule = next(x.split()[0] for x in base[catalog].splitlines() if "-0" in x)
            candidate = opt.revise_skill(base, rule, rule + " Check trigger.")
            self.assertEqual(candidate[catalog], base[catalog])
            self.assertIn("Check trigger.", candidate[prompt])
            revised = opt.revise_skill(candidate, rule, rule + " Check exception.")
            self.assertNotIn("Check trigger.", revised[prompt])
            self.assertTrue(revised[prompt].endswith(base[prompt].split("\n\n")[-1]))
            for bad in [rule + " Check trigger.", rule + " First\nOther", "UNKNOWN-01 Check"]:
                with self.assertRaises(ValueError):
                    opt.revise_skill(candidate, rule, bad)
            with self.assertRaises(ValueError):
                self.trial.evaluate(dict(target=target), {"D": dict(base, adjustment={})})

    def test_insufficient_controls_stop_before_generation(self):
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=self.cluster, controls=dict(clean=["good"], success=[]))
        with patch.object(self.trial, "attempt") as attempt:
            selection = self.trial.search(plans)
        attempt.assert_not_called()
        self.assertEqual(selection["stops"]["code"], "insufficient_controls")

    def test_controls_and_regression_feedback(self):
        ref = dict(REF, condition="valid input", root_cause="wrong result")
        examples = dict(clean=dict(expected=[], findings=[], decisions=[]),
                        success=dict(expected=[ref], findings=[ITEM], decisions=self.hit["decisions"]),
                        other=dict(expected=[dict(ref, rule="COMMON-02")], findings=[ITEM],
                                   decisions=self.hit["decisions"]))
        controls = opt.protection_cases(self.cluster, examples)
        self.assertEqual(controls, dict(clean=["clean"], success=["success"], critical=[], neighbors=[]))
        cases = [dict(id="success", arms=dict(A=self.hit, D=result([ref])))]
        data = opt.training_feedback(cases, "D", {"success": [ref]}, controls)
        self.assertEqual(data[0]["lost"][0]["defect"], "wrong result")
        self.assertEqual(data[0]["protected"], ["success"])

    def test_classification_protects_other_correct_rules(self):
        examples = {r: dict(expected=[dict(REF, rule=r)], findings=[dict(ITEM, rule=r)],
                            decisions=self.hit["decisions"]) for r in ("COMMON-01", "COMMON-02")}
        cluster = self.cluster | dict(kind="classification")
        controls = opt.protection_cases(cluster, examples)
        self.assertEqual(controls["success"], ["COMMON-01"])
        self.assertEqual(controls["neighbors"], ["COMMON-02"])
        self.assertIn("COMMON-02", opt.sample_cases(cluster, examples, 3))

    def test_objective_specific_success_does_not_credit_incorrect_attributes(self):
        example = dict(expected=[REF], findings=[dict(ITEM, rule="COMMON-02")],
                       decisions=[dict(match="g0", root_cause=1)], group="other")
        def basis(kind):
            return opt.success_basis(dict(self.cluster, kind=kind), {"hit": example})
        for kind in ("classification", "severity"):
            self.assertEqual(basis(kind), {"hit": "semantic"})
        self.assertEqual(basis("remedy"), {})
        self.assertEqual(basis("duplicate"), {})
        self.assertEqual(basis("false_positive"), {"hit": "oracle"})
        example["decisions"][0]["root_cause"] = 2
        self.assertEqual(basis("remedy"), {"hit": "root_cause"})
        example["findings"] = [ITEM]
        self.assertEqual(basis("duplicate"), {"hit": "exact"})
        example["decisions"][0]["match"] = "false"
        self.assertEqual(basis("severity"), {})

    def test_miss_needs_verified_reference_and_related_detection(self):
        cluster = dict(self.cluster, kind="miss", cases=["lost"])
        lost = dict(group="x", expected=[REF], findings=[], decisions=[])
        other = dict(group="y", expected=[dict(REF, rule="COMMON-02")],
                     findings=[dict(ITEM, rule="COMMON-02")], decisions=[dict(match="g0")])
        cases = dict(lost=lost, other=other)
        self.assertEqual(opt.success_basis(cluster, cases), {})
        other["group"] = "x"
        self.assertEqual(opt.success_basis(cluster, cases), {"other": "neighbor"})
        lost["expected"] = []
        self.assertEqual(opt.success_basis(cluster, cases), {})

    def test_historical_observation_is_a_contrast_not_a_second_case(self):
        entries = [dict(id="bad", arms=dict(A=self.hit))]
        hits = {}
        for source in ("older", "latest"):
            opt.collect_hits(hits, entries, self.trial.refs, source)
        self.assertEqual(len(hits["bad"]), 1)
        cluster = dict(self.cluster, cases=["bad"])
        e = dict(group="one", expected=[REF], findings=[ITEM], decisions=[dict(match="false")])
        clean = dict(group="two", expected=[], findings=[], decisions=[])
        examples = {"bad": e, "clean": clean}
        self.assertFalse(opt.success_basis(cluster, examples))
        e["prior_hits"] = list(hits["bad"].values())
        self.assertEqual(opt.success_basis(cluster, examples), {"bad": "prior_exact"})
        controls = opt.protection_cases(cluster, examples)
        pair, = opt.contrast_pairs(cluster, examples, controls)
        self.assertEqual(pair["preserve_prior_hit"], "bad")
        sent = opt.contrast_example(e, cluster["rule"], "prior_exact")
        self.assertNotIn("source", sent["prior_hit"])
        self.assertNotIn("fix", sent["prior_hit"])
        self.assertEqual(sent["decisions"], [dict(match="false")])
        self.assertEqual(opt.sample_cases(cluster, examples, 3).count("bad"), 1)
        self.hit["score"]["flags"] = ["uncertain"]
        rejected = {}
        opt.collect_hits(rejected, entries, self.trial.refs, "stale")
        self.assertFalse(rejected)

    def test_verified_runs_reject_stale_tampered_or_nontraining_records(self):
        trial = self.trial
        trial.source = trial.root
        trial.stamp = "bound"
        trial.rows = [dict(id=cid, target="code", split=split) for cid, split in
                      (("bad", "training"), ("hidden", "holdout"), ("dev", "validation"))]
        self.hit["review"]["model"] = "snapshot"
        entry = dict(id="bad", arms=dict(A=self.hit))
        for cid in ("bad", "hidden", "dev", "tampered", "stale"):
            path = trial.source / cid
            (path / "ledger").mkdir(parents=True)
            experiment.write(path / "dataset.json", dict(digest="wrong" if cid == "stale" else trial.stamp))
            saved = dict(entry, id=cid) if cid in ("hidden", "dev") else entry
            experiment.write(path / "training.json", [dict(saved, extra=True) if cid == "tampered" else saved])
        with patch.object(opt.Trial, "evaluate", return_value=entry) as evaluate:
            self.assertEqual([name for name, _, _ in trial.verified_runs()], ["bad"])
        self.assertEqual(evaluate.call_count, 2)
        self.assertTrue(all(call.args[0]["split"] == "training" for call in evaluate.call_args_list))

    def test_candidate_only_uses_same_generator_and_stops_before_scoring(self):
        trial = self.trial
        trial.stamp = "fixture"
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        eligible = dict(cluster=self.cluster, controls=dict(clean=["normal"], success=["hit"]), examples={})
        def prepare(target, training):
            return eligible if target == "code" else dict(cluster=None)
        template = criteria.template(self.cluster, {}, trial.versions["code"][core.RULES])
        line = criteria.render(template, dict(trigger="the offset exceeds the limit", contrast="the list is short"))
        options = dict(minimal=dict(accepted=True, replacement=line, wave=0))
        with patch.object(trial, "training_evidence", return_value=(trial, {})), \
                patch.object(trial, "prepare", side_effect=prepare), \
                patch.object(trial, "select_objectives", return_value={}) as select, \
                patch.object(trial, "generate", return_value=options) as generate, \
                patch.object(trial, "screen") as screen, patch.object(trial, "final") as final:
            report = trial.run(candidates_only=True)
            self.assertEqual(experiment.read(trial.root / "search-config.json")["version"], "v10")
            self.assertTrue(experiment.read(trial.root / "search-config.json")["code_contract"])
            self.assertTrue(experiment.read(trial.root / "search-config.json")["independent_checks"])
            select.assert_called_once()
            screen.assert_not_called()
            final.assert_not_called()
            self.assertEqual(report["proposals"]["code"]["screened"], ["minimal"])
            self.assertEqual(report["proposals"]["skill"]["state"], "insufficient_evidence")
            self.assertIn(line, (trial.root / "proposals" / "minimal" / core.REVIEW).read_text())
            screen.return_value = {}
            trial.attempt("code", eligible, [])
            generate.assert_called_once()

    def test_partial_credit_loss_survives_same_error_category(self):
        before, after = result([REF], (ITEM, "g0")), result([REF], (dict(ITEM, fix="noop"), "g0"))
        before["decisions"][0]["fix"] = 1
        after["decisions"][0]["fix"] = 0
        self.assertEqual(opt.failures(before, [REF]), opt.failures(after, [REF]))
        self.assertEqual(opt.weakened_hits(before, after, [REF])[0]["fields"], ["fix"])

    def test_screen_holds_when_original_remedy_rating_or_risk_drifts(self):
        trial = self.trial
        cluster = self.cluster | dict(kind="remedy", cases=["a", "b", "c"])
        options = {"minimal": dict(accepted=True, replacement="COMMON-01 guard")}
        examples = {}
        rows = []
        for cid in ["a", "b", "c", "good", "protected"]:
            trial.rows.append(dict(id=cid, target="code", split="training"))
            refs = trial.refs[cid] = [] if cid == "good" else [REF]
            items = [(ITEM, "g0")] if refs else []
            base, candidate = result(refs, *items), result(refs, *items)
            if cid in cluster["cases"]:
                base["decisions"][0]["fix"] = base["score"]["fix_units"] = 1
            examples[cid] = dict(group=cid, expected=refs, findings=base["review"]["findings"],
                                 decisions=[dict(d) for d in base["decisions"]])
            rows.append(dict(id=cid, arms=dict(A=base, minimal=candidate)))
        plan = dict(cluster=cluster, examples=examples, controls=opt.protection_cases(cluster, examples))
        with patch.object(trial, "evaluate_set", return_value=rows):
            self.assertEqual(trial.screen("code", plan, options)["minimal"]["failed"], [])
            for fix, flags in [(1, []), (2, ["regresses"])]:
                for entry in rows[-1]["arms"].values():
                    entry["decisions"][0].update(fix=fix, remedy_flags=flags)
                    entry["score"].update(fix_units=fix, flags=[])
                report = trial.screen("code", plan, options)["minimal"]
                self.assertIn("protected", report["pending"])
                self.assertIn("unresolved", report["failed"])

    def test_method_rotation_and_safe_pruning(self):
        methods = self.trial.policy["exploration"]["methods"]
        waves = [exploration.schedule(methods, 3, i, i > 0) for i in range(3)]
        self.assertEqual(set().union(*waves), set(exploration.METHODS))
        self.assertNotIn("prune", exploration.schedule(methods, 3, 2, False))
        source = "COMMON-01 Verify the condition. Within COMMON-01, report when values are wrong."
        kept = "COMMON-01 Within COMMON-01, report when values are wrong."
        self.assertEqual(exploration.render("prune", "COMMON-01", kept, {}, source), kept)
        for line in ("COMMON-01 Verify the condition.", "COMMON-01 New instruction.", source):
            self.assertIsNone(exploration.render("prune", "COMMON-01", line, {}, source))
        for methods in ([], ["unknown"], ["minimal", "minimal"]):
            self.trial.policy["exploration"]["methods"] = methods
            with self.assertRaises(ValueError):
                core.validate(self.trial.cfg)

    def test_frontier_accepts_tradeoffs_but_rejects_unsafe_and_disputed_evidence(self):
        a = dict(fp=4, fn=0, remedy=-1)
        b = dict(fp=1, fn=1, remedy=0)
        history = [dict(gains=x) for x in (a, b, dict(a, fp=3), None)]
        self.assertEqual(exploration.frontier(history), history[:2])
        for pending, unsafe, manual in [(["p"], False, []), ([], True, []), ([], False, ["risk"])]:
            report = dict(pending=pending, remedies=dict(unsafe=unsafe, manual=manual))
            self.assertIsNone(exploration.objectives(report, "evidence"))

    def test_regressed_parents_seed_new_methods_without_qualifying_for_validation(self):
        trial = self.trial
        trial.explore = trial.local_edits = True
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        trial.failure_history, trial.preservation = {}, "Preserve independent checks."
        ids = ["input1", "input2", "input3"]
        base = {c: self.false for c in ids} | {"clean": self.clean, "hit": self.hit}
        examples = {c: dict(group=c, diff=DIFF, expected=[REF] if c == "hit" else [],
                             findings=a["review"]["findings"], decisions=a["decisions"]) for c, a in base.items()}
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"] = opt.make_plan(dict(self.cluster, cases=ids), examples, [])
        parents, generated = [], []
        def generate(prompt, payload):
            if "candidates" in payload:
                return dict(reviews=[dict(strategy=c["strategy"], accept=True, reason="safe")
                                     for c in payload["candidates"]])
            method, = payload["strategies"]
            parent = payload["parent"]
            if parent:
                parents.append(parent["strategy"])
                self.assertTrue(set(parent["corrected"]) <= payload["examples"].keys())
            generated.append(method)
            candidate = dict(strategy=method, reason="contrast")
            if method == "prune":
                candidate["replacement"] = exploration.deletions(payload["prune_source"])[0]
            else:
                candidate.update(trigger="an invalid index is used", contrast="an empty input is permitted",
                                 check="the index is reachable", alternative="a guard covers the case")
            return dict(candidates=[candidate])
        def screen(target, plan, options):
            reports = {}
            for name, item in options.items():
                version = opt.revise_skill(trial.versions[target], "COMMON-01", item["replacement"])
                self.assertIn(item["replacement"], version[core.REVIEW])
                self.assertEqual(version[core.RULES], trial.versions[target][core.RULES])
                a = dict(fp=3, fn=0, p1_missed=0, quality=80, remedy_percent=80)
                b = dict(a, fp=1, quality=70)
                if name == "counterexample":
                    b.update(fp=2, quality=90)
                if name == "decision_tree":
                    b.update(fp=2, quality=60)
                reports[name] = dict(before=3, after=b["fp"], reduction=33, pending=[], regressions=["hit"],
                                     failed=["regression"], remedies=dict(unsafe=False, manual=[]),
                                     changes=dict(corrected=ids, remaining=[], groups=3), feedback=[],
                                     summary={"A": a, name: b})
            return reports
        with patch.object(trial, "ask", side_effect=generate), patch.object(trial, "screen", side_effect=screen), \
                patch.object(trial, "develop") as validate:
            result = trial.search(plans)
        validate.assert_not_called()
        self.assertEqual(set(generated), set(exploration.METHODS))
        self.assertEqual(set(parents[:3]), {"evidence", "counterexample"})
        self.assertNotIn("decision_tree", parents)
        self.assertNotIn("D", result["versions"]["code"])
        self.assertEqual(experiment.read(trial.root / "finalists.json")["code"], {})
        steps = experiment.read(trial.root / "search.json")["code"]
        self.assertEqual(len(steps), 3)
        self.assertEqual(len(steps[0]["frontier"]), 2)
        self.assertEqual(len({o["replacement"] for o in steps[0]["options"].values()}), 3)

    def test_retry_protects_neighbor_and_freezes_winner_before_holdout(self):
        trial = self.trial
        trial.budget = experiment.Budget(trial.root / "ledger", trial.policy, offline=True)
        trial.snapshot = "snapshot"
        trial.prompt, trial.judge, trial.oracle = "judge", {"name": "judge"}, {}
        examples, detections = {}, {}
        failures = ["train1", "train2", "train3"]

        def add(cid, split, expected=None, observed=None, target="code"):
            trial.rows.append(dict(id=cid, target=target, group=cid, split=split,
                                   text=DIFF + " # " + cid, sha256=cid))
            refs = [dict(REF, rule=expected, severity="P1")] if expected else []
            items = [dict(ITEM, rule=observed, severity="P1")] if observed else []
            trial.refs[cid], detections[cid] = refs, items
            trial.oracle[cid] = dict(forbidden_claims=[])
            if split == "training":
                examples[cid] = dict(group=cid, diff=trial.rows[-1]["text"], expected=refs,
                                     findings=items, decisions=[dict(match="g0", fix=2,
                                                                     remedy_flags=[])] if items else [])

        for cid in failures:
            add(cid, "training", "COMMON-01", "COMMON-02")
        add("neighbor", "training", "COMMON-02", "COMMON-02")
        add("success", "training", "COMMON-01", "COMMON-01")
        add("control", "training")
        for split in ("validation", "holdout"):
            add(split + "_issue", split, "COMMON-01", "COMMON-02")
            add(split + "_clean", split)
        for target in ("skill", "specification"):
            add(target, "holdout", target=target)

        cluster = self.cluster | dict(kind="classification", cases=failures)
        plans = {t: dict(cluster=None) for t in core.REVIEWERS}
        plans["code"].update(cluster=cluster, examples=examples,
                             controls=opt.protection_cases(cluster, examples))
        rounds = []

        def generate(prompt, payload):
            self.assertNotIn("validation_issue", str(payload))
            self.assertNotIn("holdout_issue", str(payload))
            if "candidates" in payload:
                return dict(reviews=[dict(strategy="minimal", accept=True, reason="in scope")])
            if payload["strategies"] != ["minimal"]:
                return dict(candidates=[])
            history = payload["previous"]
            if history:
                self.assertEqual(history[0]["feedback"][0]["case"], "neighbor")
            criterion = "narrow" if history else "broad"
            rounds.append(criterion)
            return dict(candidates=[dict(strategy="minimal", replacement="COMMON-01 " + criterion,
                                         reason="correct rule")])

        def detector(row, version, run):
            if row["split"] == "holdout":
                self.assertTrue((trial.root / "selection.json").exists())
            items = detections[row["id"]]
            prompt = version[core.REVIEWERS[row["target"]][0]]
            if "COMMON-01 broad" in prompt or ("COMMON-01 narrow" in prompt and row["id"] != "neighbor"):
                items = [dict(item, rule="COMMON-01") for item in items]
            return dict(model="snapshot", tokens=100, seconds=1, cost=1, findings=items)

        def respond(name, prompt, payload, model):
            self.assertTrue(name.startswith("judge-"))
            option = dict(text="guard", restored=["empty"], outstanding=[], uncertain=False,
                          changes_contract=False, regresses=False, why="guard")
            fact = dict(id="f0", defect="g0", cause="explicit", effect="explicit", options=[option],
                        quote="index", why="unchecked")
            return dict(facts=[dict(fact, id=x["id"]) for x in payload["findings"]]), dict(model="judge")

        with patch.object(trial, "ask", side_effect=generate), \
                patch.object(trial, "reviewer", side_effect=detector), \
                patch.object(trial.budget, "call", side_effect=respond):
            selection = trial.search(plans)
            report = trial.final(selection)
        self.assertEqual(rounds, ["broad", "narrow"])
        self.assertEqual(selection["stops"]["code"], "selected")
        self.assertEqual(report["gates"]["code"]["state"], "pass")
        self.assertEqual(report["summary"]["code"]["D"]["f1"], 100)
        self.assertEqual(set(report["summary"]["skill"]), {"A"})
        self.assertEqual(set(report["summary"]["all"]), {"A"})
