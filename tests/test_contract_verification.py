"""Contract checks must be independent of the answer key and fail closed."""
import unittest
from copy import deepcopy
from unittest.mock import Mock

from specforge import contract_verification as cv, core, scoring


PAYLOAD = dict(diff="Return only an integer.", fix="Return 2.")
RESULT = dict(verdict="preserve", contract="only an integer", proposal="Return 2", reason="integer result")
BATCH = dict(diff=PAYLOAD["diff"], proposals=[dict(id="p0", fix=PAYLOAD["fix"])])
CONDITION = dict(kind="fixed", quote="only an integer")
ASSESSMENT = dict(id="p0", effects=["keep"], proposal="Return 2", reason="integer result")
ANSWER = dict(conditions=[CONDITION], assessments=[ASSESSMENT])
STATS = dict(model="judge", cost=.1, seconds=1, tokens=10)
ITEM = dict(path="item.py", line=1, rule="PROJECT-01", severity="P2",
            condition="wrong output", evidence="string result", fix=PAYLOAD["fix"])


class ContractTests(unittest.TestCase):
    def test_only_original_contract_and_candidates_leave_the_process(self):
        budget = Mock()
        budget.call.return_value = ANSWER, STATS
        model = dict(name="judge")
        result = cv.check(BATCH, "verify", model, budget)[cv.fingerprint(PAYLOAD)]
        self.assertEqual(result["verdict"], "preserve")
        self.assertEqual(budget.call.call_args.args[2], BATCH)
        for key in ("gold", "decisions", "expected_fix", "review", "score"):
            with self.assertRaises(ValueError):
                cv.check(BATCH | {key: "hidden"}, "verify", model, budget)
            with self.assertRaises(ValueError):
                cv.check(dict(BATCH, proposals=[BATCH["proposals"][0] | {key: "hidden"}]),
                         "verify", model, budget)
            with self.assertRaises(ValueError):
                cv.batches({"x": PAYLOAD | {key: "hidden"}})
        budget.call.assert_called_once()

    def test_ungrounded_or_malformed_approval_never_passes(self):
        budget = Mock()
        for invalid in (None, {}, [], RESULT, dict(ANSWER, conditions=[]),
                        dict(ANSWER, conditions=[dict(CONDITION, quote="invented")]),
                        dict(ANSWER, conditions=[dict(CONDITION, kind="unrecognized")]),
                        dict(ANSWER, assessments=[dict(ASSESSMENT, reason=" ")]),
                        dict(ANSWER, assessments=[dict(ASSESSMENT, proposal="invented")]),
                        dict(ANSWER, assessments=[dict(ASSESSMENT, verdict="preserve")])):
            budget.call.return_value = invalid, STATS
            decision = cv.check(BATCH, "verify", {"name": "judge"}, budget)[cv.fingerprint(PAYLOAD)]
            self.assertEqual(decision["verdict"], "manual")
        budget.call.return_value = ANSWER, STATS
        with self.assertRaisesRegex(ValueError, "model"):
            cv.check(BATCH, "verify", {"name": "other"}, budget)

    def test_effects_are_checked_against_their_own_condition(self):
        self.assertEqual(cv.verdict(["fixed"], ["keep"]), "preserve")
        self.assertEqual(cv.verdict(["open"], ["clarify"]), "preserve")
        self.assertEqual(cv.verdict(["fixed", "open"], ["keep", "clarify"]), "preserve")
        self.assertEqual(cv.verdict(["fixed", "open"], ["violate", "clarify"]), "reject")
        self.assertEqual(cv.verdict(["fixed", "human"], ["violate", "decide"]), "reject")
        for effect in ("keep", "clarify", "decide", "unknown"):
            self.assertEqual(cv.verdict(["human"], [effect]), "manual")
        for effect in ("keep", "decide", "unknown"):
            self.assertEqual(cv.verdict(["open"], [effect]), "manual")
        for invalid in (None, [], "keep", ["clarify"], ["keep", "keep"], ["other"]):
            self.assertEqual(cv.verdict(["fixed"], invalid), "manual")
        self.assertEqual(cv.verdict(["open", "fixed"], ["keep", "clarify"]), "manual")

    def test_order_and_evidence_are_local_to_each_proposal(self):
        fixes = ["Return 2.", "Return text."]
        bad = dict(ASSESSMENT, id="p1", proposal="text", effects=["violate"])
        def results(items):
            return [d["verdict"] for d in cv.interpret(PAYLOAD["diff"], fixes,
                                                       dict(ANSWER, assessments=items))]
        self.assertEqual(results([bad, ASSESSMENT]), ["preserve", "reject"])
        self.assertEqual(results([ASSESSMENT, bad]), ["preserve", "reject"])
        self.assertEqual(results([dict(ASSESSMENT, proposal="text"), bad]), ["manual", "reject"])
        self.assertEqual(results([ASSESSMENT, ASSESSMENT]), ["manual", "manual"])
        self.assertEqual(results([ASSESSMENT]), ["manual", "manual"])

    def test_new_values_in_open_conditions_require_approval(self):
        diff = ("diff --git a/spec9.md b/spec9.md\n+++ b/spec9.md\n@@ -8 +12 @@\n"
                "-Old timeout is 7 s\n+Run 30 tasks. Finish promptly.")
        clarify = dict(RESULT, effects=["keep", "clarify"])
        for number in ("9", "8", "12", "7", "0.25", "3"):
            guarded = cv.guard_numbers(diff, f"Example: finish within {number} s.", clarify)
            self.assertEqual(guarded["verdict"], "manual")
            self.assertEqual(guarded["added_numbers"], [number])
        self.assertEqual(cv.guard_numbers(diff, "Define a time limit for all 30 tasks.", clarify), clarify)
        self.assertEqual(clarify["verdict"], "preserve")

    def test_number_check_never_overrides_a_veto_or_changes_fixed_repairs(self):
        for decision in (dict(RESULT, effects=["keep"]),
                         dict(RESULT, effects=["violate", "clarify"], verdict="reject"),
                         dict(RESULT, effects=["decide"], verdict="manual")):
            self.assertEqual(cv.guard_numbers("original", "use 256", decision), decision)

    def test_batching_does_not_mix_contracts_or_double_charge(self):
        payloads = [PAYLOAD, dict(PAYLOAD, fix="Return 3."), dict(PAYLOAD, diff="other")]
        groups = cv.batches({cv.fingerprint(p): p for p in payloads})
        self.assertEqual([len(g["proposals"]) for g in groups], [2, 1])
        budget = Mock()
        answers = [dict(ASSESSMENT, id=p["id"], proposal=p["fix"]) for p in groups[0]["proposals"]]
        budget.call.return_value = dict(ANSWER, assessments=answers), STATS
        checks = cv.check(groups[0], "verify", {"name": "judge"}, budget)
        self.assertEqual(set(checks), {cv.fingerprint(p) for p in payloads[:2]})
        self.assertAlmostEqual(sum(d["stats"]["cost"] for d in checks.values()), STATS["cost"])

    def test_check_is_bound_to_both_diff_and_fix(self):
        review = dict(findings=[ITEM], cost=1, seconds=2, tokens=10)
        approved = {cv.fingerprint(PAYLOAD): dict(RESULT, stats=STATS)}
        for payload in (dict(PAYLOAD, fix="Return 3."), dict(PAYLOAD, diff="Return only text.")):
            with self.assertRaises(KeyError):
                cv.filter_review(payload["diff"], dict(review, findings=[dict(ITEM, fix=payload["fix"])]),
                                 approved)
        empty = dict(review, findings=[])
        self.assertEqual(cv.filter_review("diff", empty, {}), (empty, []))

    def test_reject_and_manual_withhold_only_the_fix_and_keep_denominator(self):
        cfg = core.load()
        ref = dict(ITEM, line_start=1, line_end=1, defect_id="d")
        row = dict(id="x", text=PAYLOAD["diff"])
        for state, effect, contract, automation in (
                ("preserve", "keep", "preserved", "eligible"),
                ("reject", "violate", "violated", "blocked"),
                ("manual", "unknown", "unknown", "manual")):
            label = dict(match="g0", fix=2, root_cause=2, impact=2, remedy_flags=[])
            score = scoring.score([ref], [ITEM], [label], cfg["scoring"]["weights"])
            source = dict(review=dict(findings=[ITEM], cost=1, seconds=2, tokens=10),
                          decisions=[label], score=score)
            sample = dict(arms=dict(A=source, C=source))
            saved = deepcopy(sample)
            checks = {cv.fingerprint(PAYLOAD): dict(RESULT, verdict=state, stats=STATS,
                                                    conditions=[CONDITION], effects=[effect])}
            verified = cv.evaluate(row, sample, checks)
            new = verified["arms"]["C"]
            self.assertEqual(sample, saved)
            self.assertEqual(new["score"]["tp"], 1)
            self.assertEqual(new["review"]["cost"], 1.1)
            self.assertEqual(new["review"]["seconds"], 3)
            self.assertEqual(new["score"]["fix_units"], 2)
            self.assertEqual(new["decisions"], [label])
            expected = ITEM if state == "preserve" else dict(ITEM, fix=scoring.MISSING_FIX)
            self.assertEqual(new["review"]["findings"], [expected])
            counts = cv.summarize([verified])
            self.assertEqual(counts["quality"], dict(hits=1, units=2, percent=100))
            self.assertEqual(counts["contract"][contract], 1)
            self.assertEqual(counts["automation"][automation], 1)
            self.assertEqual(counts["by_reference"]["correct"][automation], 1)

    def test_policy_approval_does_not_imply_a_contract_breach(self):
        label = dict(match="g0", fix=2)
        audit = dict(conditions=[CONDITION, dict(kind="open")],
                     effects=["keep", "decide"], verdict="manual")
        self.assertEqual(cv.assessment(label, audit),
                         dict(quality=2, contract="preserved", automation="manual"))
        self.assertEqual(cv.assessment(label, dict(verdict="manual"))["contract"], "unknown")
        self.assertEqual(cv.contract_state(["fixed", "human"], ["keep", "decide"]), "unknown")
        self.assertEqual(cv.contract_state(["fixed", "human"], ["violate", "decide"]), "violated")
        self.assertIsNone(cv.summarize([])["quality"]["percent"])
        self.assertIsNone(cv.summarize([])["automation"]["eligible_percent"])

    def test_risky_and_unmatched_proposals_are_not_counted_as_correct(self):
        labels = [dict(match="g0", remedy_flags=["changes_contract"], fix=0),
                  dict(match="g1", remedy_flags=["regresses"], fix=0),
                  dict(match="false", remedy_flags=[], fix=0)]
        sample = dict(arms={"C": dict(decisions=labels, score=dict(fix_units=0, tp=2))})
        axes = [cv.assessment(label, dict(verdict=state, conditions=[CONDITION], effects=[effect]))
                for label, state, effect in zip(labels, ("reject", "preserve", "manual"),
                                                ("violate", "keep", "unknown"), strict=True)]
        self.assertIsNone(axes[2]["quality"])
        counts = cv.summarize([dict(sample, assessments=axes)])
        self.assertEqual(counts["quality"]["hits"], 2)
        self.assertEqual(counts["proposals"], 3)
        self.assertEqual(counts["by_reference"]["unsafe"],
                         dict(total=2, eligible=1, blocked=1, manual=0))
        self.assertEqual(counts["by_reference"]["unmatched"]["manual"], 1)
