import base64
import json
import os
import unittest
from unittest.mock import patch

from specforge import core, correction, criteria, service, workflows


def finding(line, severity="P1"):
    return dict(path="lib.py", line=line, rule="COMMON-01", severity=severity,
                condition="empty", evidence="index", fix="guard")


def label(line, verdict, severity="P1"):
    return dict(finding(line, severity), verdict=verdict, reason="confirmed")


def result(*lines, cost=1, seconds=1, model="m"):
    return dict(findings=[finding(n) for n in lines], cost=cost, seconds=seconds, model=model)


def case(pr):
    return dict(pr=pr, comment_id=pr, regression=False, run=pr, original=result(1, 2),
                labels=[label(1, "valid"), label(2, "false"), label(3, "missed")])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.q = self.cfg["quality"]
        self.batch = self.cfg["batch"]
        self.cfg["targets"]["code"].update(enabled=True, quality={})
        self.batch.update(min_prs=4, validation_percent=25, min_evidence_prs=2)
        self.q.update(min_f1_gain_pp=5, min_precision_gain_pp=0, min_recall_gain_pp=0,
                      max_cost_growth_percent=20, max_time_growth_percent=20, retry_margin_pp=0,
                      max_p1_misses=0, max_new_p1_false=0, min_p1_cases=1)

    def evaluate(self, before, after, sample=None):
        return core.evaluate([sample or case(1)], self.q, lambda c, side, n: (before, after)[side])

    def test_invalid_config(self):
        for section, key, value in [("batch", "min_prs", True), ("batch", "weekdays", [8]),
                                    ("batch", "validation_percent", 100), ("quality", "max_runs", 0),
                                    ("quality", "max_p1_misses", -1), ("quality", "typo", 1),
                                    ("model", "input_price", float("nan")),
                                    ("approval", "required_reviews", 0)]:
            with self.subTest(key=key), patch.dict(self.cfg[section], {key: value}), self.assertRaises(ValueError):
                core.validate(self.cfg)
        del self.q["max_runs"]
        with self.assertRaises(ValueError):
            core.validate(self.cfg)

    def test_disjoint_latest_unique_pr_and_regression(self):
        data = [case(i) for i in range(4)] + [dict(case(2), comment_id=10), dict(case(6), regression=True)]
        train, tests = core.split(data, self.batch)
        self.assertEqual((len(train), len(tests)), (3, 2))
        self.assertIn(6, [x["pr"] for x in tests])
        self.assertNotIn(2, [x["comment_id"] for x in train + tests])
        self.assertEqual(len({x["pr"] for x in train + tests}), 5)
        self.batch["validation_percent"] = 50
        self.assertEqual(len(core.split(data, self.batch)[1]), 3)
        self.batch["min_prs"] = 5
        self.assertEqual(core.split(data, self.batch), ([], []))

    def test_repeated_evidence_counts_prs(self):
        self.assertEqual(core.eligible([case(1)], self.batch), [])
        self.assertEqual(core.eligible([case(1), case(2)], self.batch), ["COMMON-01"])

    def test_policy_changes_decision(self):
        old, new = result(1, 2), result(1, 3, cost=1.2, seconds=1.2)
        self.assertEqual(self.evaluate(old, new)["state"], "pass")
        self.q.update(min_f1_gain_pp=51, max_cost_growth_percent=19, max_time_growth_percent=19)
        self.assertEqual(self.evaluate(old, new)["failed"], ["f1", "cost", "time"])

    def test_p1_regression_and_false_alarm(self):
        report = self.evaluate(result(1), result(2, 3))
        self.assertIn("p1_misses", report["failed"])
        self.assertIn("new_p1_false", report["failed"])
        self.q.update(max_p1_misses=1, max_new_p1_false=1, min_f1_gain_pp=-20, min_precision_gain_pp=-50)
        self.assertEqual(self.evaluate(result(1), result(2, 3))["state"], "pass")

    def test_unconfirmed_or_insufficient(self):
        self.assertEqual(self.evaluate(result(1), result(1, 4))["state"], "manual")
        self.q["min_p1_cases"] = 3
        self.assertEqual(self.evaluate(result(1), result(1, 3))["state"], "manual")

    def test_partial_included_deferred_excluded(self):
        sample = dict(case(1), labels=[label(1, "partial"), label(2, "deferred"), label(3, "uncertain")])
        res = self.evaluate(result(), result(1, 2, 3), sample)
        self.assertEqual(res["candidate"]["precision"], 100)
        self.assertEqual(res["candidate"]["recall"], 100)

    def test_retry_cap(self):
        self.q.update(min_f1_gain_pp=50, retry_margin_pp=1, max_runs=2)
        res = self.evaluate(result(1, 2), result(1, 3))
        self.assertEqual((res["runs"], res["state"]), (2, "manual"))

    def test_approvals(self):
        policy = dict(required_reviews=2, reviewers=["A", "B"])
        def vote(i, name, sha="sha", state="APPROVED"):
            return dict(id=i, user=dict(login=name, type="User"), commit_id=sha, state=state)
        votes = [vote(1, "a"), vote(2, "a"), vote(3, "b", "old"), vote(4, "other")]
        def approved():
            return core.approvals(votes, "author", "sha", policy, lambda name: True)
        self.assertFalse(approved())
        votes.append(vote(5, "b"))
        self.assertTrue(approved())
        votes.append(vote(6, "a", state="DISMISSED"))
        self.assertFalse(approved())

    def test_confirm(self):
        core.confirm(result(1, 2)["findings"], case(1)["labels"])
        with self.assertRaises(ValueError):
            core.confirm(result(1, 2)["findings"], [label(1, "valid")])

    @patch("specforge.service.review")
    @patch("specforge.service.diff", return_value="diff")
    def test_reuse_and_blinding(self, diff, review):
        version = service.baseline()
        rec = dict(case(1), base="a", head="b", version=core.digest(service.encode(version)),
                   diff_hash=core.digest("diff"), model=self.cfg["model"])
        run = service.runner(version, {"new": True}, self.cfg["model"])
        self.assertEqual(run(rec, 0, 1), rec["original"])
        review.assert_not_called()
        run(rec, 1, 1)
        review.assert_called_once_with({"new": True}, "diff", self.cfg["model"])
        rec["model"] = {}
        run(rec, 0, 1)
        review.assert_called_with(version, "diff", self.cfg["model"])
        diff.assert_called_once()

    def test_snapshot_change_forces_rerun(self):
        calls = []
        def run(rec, side, attempt):
            calls.append((side, attempt))
            return result(1, 3, model="new") if side else result(1, model="old" if attempt == 1 else "new")
        self.assertEqual(core.evaluate([case(1)], self.q, run)["state"], "pass")
        self.assertEqual(calls, [(0, 1), (1, 1), (0, 2)])

    def test_redact(self):
        self.assertNotIn("secret-value", service.redact("+ password = secret-value"))

    @patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch")
    @patch("specforge.workflows.listing", return_value=[])
    @patch("specforge.workflows.records", return_value=[case(i) for i in range(4)])
    @patch("specforge.workflows.ask")
    @patch("specforge.workflows.runner", return_value=lambda rec, side, n: result(1, 3) if side else result(1, 2))
    @patch("specforge.workflows.save")
    @patch("specforge.workflows.output")
    @patch("specforge.benchmark.run_suite", return_value={"state":"pass"})
    def test_proposal_only_after_pass(self, suite, output, save, runner, ask, records, listing):
        ask.return_value = (dict(rule="COMMON-01", cause="execution", trigger="empty input reaches an index access",
                                 contrast="a guard prevents the index access", reason="repeat"), {})
        workflows.improve({}, self.cfg)
        payload = json.loads(base64.b64decode(output.call_args.args[1]))
        self.assertEqual(payload["report"]["state"], "pass")
        base, candidate, _ = runner.call_args.args
        self.assertIn("violation occurs when empty input reaches an index access", candidate[core.REVIEW])
        self.assertIn("Insufficient alone if a guard prevents the index access", candidate[core.REVIEW])
        self.assertIn(correction.CODE_CAUSES["execution"], candidate[core.REVIEW])
        self.assertEqual(sum(line.startswith("- ") for line in candidate[core.REVIEW].splitlines()), 5)
        self.assertEqual(base[core.RULES], candidate[core.RULES])
        self.assertEqual(payload["change"]["content"], candidate[core.REVIEW])
        train = ask.call_args.args[1]["cases"]
        self.assertFalse({x["pr"] for x in train} & set(payload["report"]["validation"]))
        self.q["min_f1_gain_pp"] = 51
        workflows.improve({}, self.cfg)
        output.assert_called_once()
        suite.assert_called_once()

    def test_code_contract_changes_only_the_selected_conditions(self):
        version = service.baseline()
        training = [case(1), case(2)]
        baseline = criteria.layout(version[core.REVIEW], version[core.RULES])
        for cause, focus in correction.CODE_CAUSES.items():
            def respond(prompt, payload, model):
                self.assertIn(correction.CODE_GUIDANCE, prompt)
                return dict(rule="COMMON-01", cause=cause, reason="evidence",
                            trigger="a permitted input reaches an invalid access",
                            contrast="an optional check is absent"), {}
            proposal = workflows.propose(version, training, self.batch, self.cfg["model"], request=respond)
            text = proposal["content"]
            differences = [b for a, b in zip(baseline.splitlines(), text.splitlines(), strict=True) if a != b]
            row, = differences
            self.assertTrue(row.startswith("- COMMON-01 | "))
            _, _, support, contrast = row.split(" | ")
            self.assertIn(correction.OUTPUT_CHECK, support)
            self.assertIn("permitted input reaches", support)
            self.assertIn(correction.INPUT_CHECK, contrast)
            self.assertIn("optional check is absent", contrast)
            self.assertIn(correction.INDEPENDENT, contrast)
            self.assertNotIn("violation only when", row)
            self.assertIn("explicitly required handling", row)
            self.assertIn("Omit advice", row)
            self.assertIn(focus, row)
            self.assertEqual(criteria.layout(text, version[core.RULES]), text)
            self.assertIsNone(workflows.propose(version | {core.REVIEW: text}, training, self.batch,
                                                self.cfg["model"], request=respond))
        self.assertEqual(version, service.baseline())

    @patch("specforge.workflows.ask")
    def test_no_multiline_patch(self, ask):
        for edit in (dict(replacement="COMMON-01 Check bounds."), dict(trigger="a\nextra", contrast="b"),
                     dict(trigger="the call fails", contrast="only COMMON-02 applies")):
            ask.return_value = (dict(rule="COMMON-01", reason="r", cause="outside", **edit), {})
            with self.assertRaises(ValueError):
                workflows.propose(service.baseline(), [case(1), case(2)], self.batch, self.cfg["model"])

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo", GITHUB_SERVER_URL="https://github.com",
                GITHUB_RUN_ID="123")
    @patch("specforge.workflows.contents")
    @patch("specforge.workflows.listing")
    @patch("specforge.workflows.api")
    def test_verify_rejects_policy_bundled_with_candidate(self, api, listing, contents):
        pr = dict(state="open", user=dict(login="author"), changed_files=2,
                  head=dict(sha="abc", repo=dict(full_name="org/repo")))
        api.side_effect = lambda path, *args: pr if path == "pulls/7" else {}
        listing.side_effect = [[dict(filename=f, status="modified") for f in (core.RULES, "specforge.toml")], []]
        contents.return_value = (core.ROOT / "specforge.toml").read_text(encoding="utf8")
        with self.assertRaisesRegex(ValueError, "must not change the policy"):
            workflows.verify(dict(number=7), self.cfg)
        statuses = [c.args[1] for c in api.call_args_list if c.args[0] == "statuses/abc"]
        self.assertEqual([(x["context"], x["state"]) for x in statuses[-2:]],
                         [("specforge/approval", "failure"), ("specforge/quality", "failure")])

    @patch.dict(os.environ, GITHUB_SHA="main-sha", GITHUB_RUN_ID="77")
    @patch("specforge.workflows.api")
    def test_publish_validated_skill_only(self, api):
        event = dict(repository=dict(default_branch="main"))
        version = service.baseline()
        candidate = {**version, core.REVIEW: "changed"}
        data = dict(change=dict(content="changed", reason="confirmed"), report=dict(
            state="pass", target="code", version=core.digest(service.encode(version)),
            config=core.digest(service.encode(self.cfg)),
            candidate_version=core.digest(service.encode(candidate))))
        def submit():
            os.environ["PROPOSAL"] = base64.b64encode(service.encode(data).encode()).decode()
            workflows.publish(event, self.cfg)
        data["change"]["content"] = "not checked"
        with self.assertRaises(ValueError):
            submit()
        api.assert_not_called()
        data["change"]["content"] = "changed"
        api.side_effect = [dict(commit=dict(sha="main-sha")), dict(sha="file"), {}, {}, {}]
        submit()
        self.assertEqual(api.call_args_list[-2].args[0], "contents/" + core.REVIEW)
        self.assertEqual(api.call_args.args[0], "pulls")
        self.assertTrue(api.call_args.args[1]["draft"])

    @patch("specforge.service.artifact")
    @patch("specforge.service.api")
    def test_archive_excludes_consumed_and_restores_regression(self, api, artifact):
        api.return_value = [dict(artifacts=[dict(name="sf-" + part, expired=False)
                                           for part in ("confirm-1", "confirm-2", "archive-3")])]
        artifact.side_effect = [case(1), case(2), dict(report=dict(batch_prs=[1]),
                                regression=[dict(case(3), regression=True)])]
        self.assertEqual([r["pr"] for r in service.records()], [2, 3])

    @patch("specforge.workflows.can_write", return_value=False)
    @patch("specforge.workflows.read_review")
    def test_unauthorized_confirmation_is_rejected(self, read_review, can_write):
        with self.assertRaisesRegex(ValueError, "maintainers"):
            workflows.feedback(dict(comment=dict(user=dict(type="User", login="guest"))), self.cfg)
        read_review.assert_not_called()
