"""Judge acceptance controls, adversarial matches, and fail-closed evaluation."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from specforge import core, experiment, rescore, scoring, service


def item(rule="R", line=4):
    return dict(path="orders.md", line=line, rule=rule, severity="P2",
                condition="rejected", evidence="Only 1 through 8", fix="Raise limit")


def verdict(i, match, fix=2, quote="rejected"):
    value = 2 if match.startswith("g") else 0
    return dict(id=f"f{i}", match=match, root_cause=value, impact=value, fix=fix,
                evidence=quote, reason="contradiction")


def control_answer():
    return dict(decisions=[verdict(i, m, f, x["evidence"]) for i, (m, f, x) in enumerate(
        zip(("g1", "g0", "false", "g0"), (2, 1, 0, 2), rescore.control()["findings"]))])


def facts(payload, plans):
    values = []
    for x, (match, options) in zip(payload["findings"], plans, strict=True):
        support = "explicit" if match.startswith("g") else "absent"
        values.append(dict(id=x["id"], defect=match, quote=x["condition"], why="evidence",
                           cause=support, effect=support, options=options))
    return dict(facts=values)


def option(text, **kwargs):
    return dict(dict(text=text, corrects=True, remaining=False, regresses=False,
                     changes_contract=False, uncertain=False, why="boundary",
                     restored=["case 9"], outstanding=["case 10"] if kwargs.get("remaining") else []), **kwargs)


def original_facts():
    p = rescore.control()["findings"]
    return facts(rescore.control(), [("g1", [option(p[0]["fix"])]),
                                     ("g0", [option(p[1]["fix"], remaining=True)]),
                                     ("false", []), ("g0", [option(p[3]["fix"])])])


def remedy_facts():
    p = rescore.remedy_control()
    good, bad = p["findings"][0]["fix"].split(" or ")
    return facts(p, [("g1", [option(good), option(bad, changes_contract=True)]),
                     ("g1", [option(p["findings"][1]["fix"], changes_contract=True)]),
                     ("g1", [option(t) for t in p["findings"][2]["fix"].split(" or ")])])


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.policy = self.cfg["scoring"]
        self.weights = self.policy["weights"]
        self.refs = [dict(item(rule), line_start=3, line_end=5, defect_id=rule)
                     for rule in ("R", "S")]
        self.refs[0]["severity"] = "P1"

    @patch.dict("os.environ", {"OPENAI_API_KEY": "local-test"})
    @patch("specforge.service.urllib.request.urlopen")
    def test_reasoning_tokens_are_not_charged_twice(self, request):
        reply = dict(model="stub", choices=[dict(finish_reason="stop", message=dict(content="{}"))],
                     usage=dict(prompt_tokens=100, completion_tokens=40, total_tokens=140,
                                completion_tokens_details=dict(reasoning_tokens=30)))
        request.side_effect = lambda *args, **kw: io.BytesIO(json.dumps(reply).encode())
        reviewer = self.cfg["model"]
        service.ask("review", {}, reviewer)
        self.assertNotIn("reasoning_effort", json.loads(request.call_args.args[0].data))
        judge = self.policy["judge"]
        _, stats = service.ask("extract", {}, reviewer | judge | {"name": judge["model"]})
        wire = json.loads(request.call_args.args[0].data)
        self.assertEqual(wire["reasoning_effort"], "medium")
        self.assertEqual((stats["output"], stats["reasoning"]), (40, 30))
        self.assertAlmostEqual(stats["cost"], .0003)

    def test_same_line_different_defect_and_missed_p1(self):
        x = item()
        self.assertEqual(experiment.match(self.refs, [x]), {0: 0})
        s = scoring.score(self.refs, [x], [verdict(0, "g1")], self.weights)
        self.assertEqual(list(s["points"]), ["S"])
        self.assertEqual(s["missed"], ["R"])
        self.assertIn("identity_conflict", s["flags"])
        self.assertEqual(s["points"]["S"]["total"], 95)

    def test_safety_of_each_remedy_does_not_change_identity(self):
        rescore.calibrate(scoring.from_facts(rescore.control(), original_facts()))
        result = scoring.from_facts(rescore.remedy_control(), remedy_facts())
        rescore.check_remedies(result)
        mixed, bad, good = result["decisions"]
        for d in (mixed, bad, good):
            score = scoring.score(self.refs, [item()], [d], self.weights)
            self.assertEqual((score["tp"], score["fp"], score["fn"]), (1, 0, 1))
            self.assertEqual(score["fix_pending"], int(d is not good))
        self.assertIn("mixed", mixed["remedy_flags"])
        self.assertEqual(scoring.remedy_score(option("x", regresses=True)), 0)
        self.assertEqual(scoring.remedy_score(option("x", remaining=True)), 1)

    def test_facts_cannot_award_unsupported_detection(self):
        answer = original_facts()
        item0 = answer["facts"][0]
        item0.update(cause="absent", effect="absent")
        result = scoring.from_facts(rescore.control(), answer)["decisions"][0]
        self.assertEqual((result["match"], result["fix"]), ("uncertain", 0))
        for bad in (dict(text="invented"), dict(remaining="false"), dict(why="")):
            raw = original_facts()
            raw["facts"][0]["options"][0].update(bad)
            with self.assertRaises(ValueError):
                scoring.from_facts(rescore.control(), raw)
        with self.assertRaises(ValueError):
            scoring.from_facts(rescore.control(), control_answer())

    def test_partial_progress_and_evidence_conflict(self):
        opt = option("restore both", corrects=False, remaining=False,
                     restored=["first field"], outstanding=["second field"])
        result = scoring.derive_effects(opt)
        self.assertEqual(scoring.remedy_score(result), 1)
        self.assertFalse(opt["corrects"])
        self.assertTrue(scoring.derive_effects(dict(opt, outstanding=opt["restored"]))["uncertain"])
        self.assertTrue(scoring.derive_effects(dict(opt, restored=[], outstanding=[]))["uncertain"])
        self.assertEqual(scoring.remedy_score(scoring.derive_effects(dict(opt, regresses=True))), 0)
        with self.assertRaisesRegex(ValueError, "obligation"):
            scoring.derive_effects(dict(opt, restored="first field"))
        example = original_facts()
        del example["facts"][0]["options"][0]["restored"]
        with self.assertRaisesRegex(ValueError, "obligation"):
            scoring.from_facts(rescore.control(), example, criteria=True)

    def test_partial_when_only_one_required_component_is_restored(self):
        raw = original_facts()
        remedy = raw["facts"][1]["options"][0]
        remedy.update(corrects=False, remaining=True)
        result = scoring.from_facts(rescore.control(), raw, criteria=True)
        self.assertEqual(result["decisions"][1]["fix"], 1)
        self.assertEqual(result["decisions"][1]["alternatives"][0]["outstanding"], ["case 10"])
        self.assertFalse(remedy["corrects"])

    def test_different_rule_and_location_partial_fix_duplicate(self):
        findings = [item("Q", 8), item("Z", 9)]
        s = scoring.score(self.refs, findings, [verdict(0, "g1", 0), verdict(1, "g1", 1)], self.weights)
        self.assertEqual((s["tp"], s["fp"], s["fn"]), (1, 1, 1))
        self.assertEqual(s["points"]["S"]["total"], 82.5)
        self.assertIn("duplicate", s["flags"])
        s.update(cost=.1, seconds=1)
        self.assertEqual(scoring.summarize([dict(scores={"A": s})], "A")["quality"], 41.25)

    def test_invalid_control_stops_before_reviews(self):
        for change in (dict(match="g0"), dict(fix=0), dict(root_cause=True),
                       dict(evidence="invented"), dict(id="f3"), dict(match="g4")):
            answer = control_answer()
            answer["decisions"][0].update(change)
            with self.assertRaises(ValueError):
                rescore.calibrate(answer)
        answer = control_answer()
        answer["decisions"].pop()
        with self.assertRaises(ValueError):
            rescore.calibrate(answer)

    def test_blind_audit_and_human_resolution(self):
        reviews = {a: dict(findings=[item()], seconds=1, cost=.01) for a in "ABD"}
        for ref in self.refs:
            ref.update(condition="orders", root_cause="bound", impact="rejected",
                       expected_fix="change bound", acceptable_alternatives=[])
        payload, lookup = scoring.blind(dict(sha256="hash", text="diff"), self.refs, reviews, [])
        for x in payload["findings"]:
            self.assertEqual(set(x), {"id", "path", "condition", "fix", "evidence"})
        case = dict(payload=payload, lookup=lookup, refs=self.refs, reviews=reviews, id="case", target="code")
        answer = dict(decisions=[verdict(i, "g0") for i in range(3)])
        predicted = rescore.assess(case, answer, self.policy, True)
        self.assertTrue(predicted["pending"])
        human = dict(decisions=[verdict(i, "g1") for i in range(3)])
        confirmed = rescore.assess(case, answer, self.policy, True, human)
        self.assertFalse(confirmed["pending"])
        self.assertEqual(confirmed["agreement"], {"matches": 0, "count": 3})
        human["decisions"][0] = verdict(0, "new", 0)
        self.assertTrue(rescore.assess(case, answer, self.policy, True, human)["pending"])

    def test_policy_failures_and_pending_gate(self):
        def run(refs, n):
            return dict(scoring.score(refs, [item()]*n, [verdict(0, "g0" if refs else "false",
                                                                    2 if refs else 0)]*n, self.weights),
                        cost=.01, seconds=1)
        cases = [dict(id="bad", pending=False, scores={a: run(self.refs, int(a != "D")) for a in "ABD"}),
                 dict(id="clean", pending=True, scores={a: run([], int(a == "D")) for a in "ABD"})]
        def compare():
            return scoring.compare(cases, self.policy["quality"], self.cfg["quality"])
        self.assertEqual(compare()["state"], "manual")
        cases[1]["pending"] = False
        self.assertEqual(compare()["state"], "fail")
        self.assertTrue({"quality", "p1_misses", "clean_fp", "f1"} <= set(compare()["failed"]))
        for c in cases:
            c["scores"]["B"], c["scores"]["D"] = c["scores"]["D"], c["scores"]["B"]
        self.assertEqual(compare()["state"], "pass")

    def test_duplicate_dangerous_alternative_is_not_hidden_by_best_match(self):
        refs = [self.refs[0]]
        winner = verdict(0, "g0")
        unsafe = dict(verdict(1, "g0", 0), remedy_flags=["changes_contract", "regresses"])
        def score(labels):
            return dict(scoring.score(refs, [item("R")] * len(labels), labels, self.weights),
                        seconds=1, cost=1)
        previous, new = score([winner]), score([winner, unsafe])
        self.assertEqual(new["fix_units"], 2)
        cases = [dict(id="risk", scores=dict(B=previous, D=new), pending=True)]
        report = scoring.compare(cases, self.policy["quality"], self.cfg["quality"], arms="BD")
        self.assertEqual(report["state"], "fail")
        self.assertTrue({"remedy_changes_contract", "remedy_regresses"} <= set(report["failed"]))
        self.assertEqual(report["remedies"]["affected"]["changes_contract"], ["risk"])

    @patch("specforge.rescore.prepare")
    @patch("specforge.service.ask")
    def test_bad_judge_cannot_start_rescoring(self, ask, prepare):
        prepare.return_value = ([dict(id="example", payload={}, lookup=[("A", 0)])], self.cfg["model"])
        answer = original_facts()
        answer["facts"][1]["options"][0]["outstanding"] = []
        ask.return_value = answer, dict(cost=.001, model="mock")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "STOP"):
                rescore.run(Path(tmp), self.cfg, True)
            ask.assert_called_once()
            self.assertFalse((Path(tmp)/"facts-criteria/results.json").exists())

    @patch("specforge.rescore.prepare")
    @patch("specforge.service.ask")
    def test_bad_mixed_remedy_stops_second_control(self, ask, prepare):
        prepare.return_value = ([dict(id="example", payload={}, lookup=[("A", 0)])], self.cfg["model"])
        answer = remedy_facts()
        answer["facts"][0]["options"].pop()
        stats = dict(cost=.001, model="mock")
        ask.side_effect = [(original_facts(), stats), (answer, stats)]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "STOP"):
                rescore.run(Path(tmp), self.cfg, True)
            self.assertEqual(ask.call_count, 2)
            self.assertEqual(ask.call_args.args[2]["name"], "gpt-6.1-terra")
            self.assertEqual(ask.call_args.args[2]["reasoning_effort"], "medium")
            self.assertEqual(self.cfg["model"]["name"], "gpt-4.1-mini")

    def test_normalization_and_policy_validation(self):
        self.assertEqual(experiment.parse_findings({"results": [item()]}), [item()])
        self.weights["rule"] += 1
        with self.assertRaisesRegex(ValueError, "sum"):
            core.validate(self.cfg)
