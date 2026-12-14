"""Cross-stage checks using synthetic events and local artifacts only."""
import base64
import datetime
import json
import os
import unittest
from unittest.mock import patch

from specforge import benchmark, core, service, targets, workflows as wf


def sample(pr, regression=False):
    return dict(pr=pr, run=100 + pr, comment_id=pr, regression=regression, labels=[], target="code")


def finding(severity):
    return dict(path="a.py", line=1, rule="COMMON-01", severity=severity,
                condition="empty", evidence="index", fix="guard")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.cfg["batch"].update(min_prs=4, validation_percent=25)
        self.base = service.baseline()
        self.candidate = self.base | {core.RULES: "changed"}
        self.rows = [sample(i) for i in range(1, 21)] + [sample(70, True)]
        self.train, self.test = wf.select_batch(self.rows, "code", self.cfg["batch"])
        self.pr = dict(number=7, state="open", user=dict(login="author"), changed_files=1,
                       base=dict(sha="base"), body="", merge_commit_sha="merged",
                       head=dict(sha="abc", repo=dict(full_name="org/repo"), ref="codex/specforge-42"))

    def test_generated_skill_reviews_only_the_original_pr_diff(self):
        patch_text = "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+return a[0]\n"
        candidate = targets.revise_skill(self.base, "COMMON-01", "COMMON-01 Check indexing.")
        model = self.cfg["model"]
        case = dict(pr=7, paths=["a.py"], base="base", head="head", model=model,
                    version=core.digest(service.encode(self.base)), diff_hash=core.digest(patch_text),
                    original=dict(findings=[finding("P2")]), labels=["private label"])
        with patch.object(service, "diff", return_value=patch_text) as diff, \
                patch.object(service, "ask", return_value=(dict(findings=[]), {})) as ask:
            run = service.runner(self.base, candidate, model)
            self.assertIs(run(case, 0, 1), case["original"])
            self.assertEqual(run(case, 1, 1)["findings"], [])
            diff.assert_called_once_with("base", "head")
            ask.assert_called_once_with(candidate[core.REVIEW], dict(rules=self.base[core.RULES],
                                                                    diff=patch_text), model)
            with self.assertRaisesRegex(ValueError, "Review input changed"):
                service.runner(self.base, candidate, model)(dict(case, diff_hash="stale"), 1, 1)
            ask.assert_called_once()

    def report(self, **kwargs):
        with patch.object(wf, "evaluate", return_value={"state": "pass"}), \
                patch.object(benchmark, "run_suite", return_value={"state": "pass"}), \
                patch.object(wf, "save"):
            return wf.compare(self.base, self.candidate, self.train, self.test, self.cfg, **kwargs)

    def test_reconfirmation_becomes_recent(self):
        rows = [sample(i) for i in range(1, 6)] + [dict(sample(1), comment_id=123)]
        for order in (rows, reversed(rows)):
            train, test = core.split(order, self.cfg["batch"])
            self.assertEqual({r["comment_id"] for r in train + test}, {3, 4, 5, 123})

    def test_proposal_replays_original_split_and_rejects_changed_evidence(self):
        rows = self.rows + [sample(21)]
        new_test = wf.select_batch(rows, "code", self.cfg["batch"])[1]
        self.assertTrue({r["pr"] for r in self.train} & {r["pr"] for r in new_test})
        with patch.object(wf, "run_artifact", return_value=self.report()) as load:
            def replay(data):
                return wf.verification_batch(self.pr, self.base, self.candidate, self.cfg, data)
            self.assertEqual(replay(rows), (self.train, self.test))
            load.assert_called_once_with(42, "report", "improve", "schedule|workflow_dispatch")
            for change in (dict(comment_id=222), dict(run=999), dict(labels=[{"verdict": "false"}])):
                stale = [r for r in rows if r != self.train[0]] + [self.train[0] | change]
                with self.assertRaises(ValueError):
                    replay(stale)
            with self.assertRaises(ValueError):
                replay(rows + [sample(71, True)])
            with self.assertRaises(ValueError):
                replay([r for r in rows if not r["regression"]])
            with self.assertRaises(ValueError):
                wf.verification_batch(self.pr, self.base, self.base, self.cfg, rows)

    def test_p1_downgrade_cannot_hide_behind_detection(self):
        case = dict(sample(1), labels=[dict(finding("P1"), verdict="valid", reason="confirmed")])
        def run(row, side, attempt):
            return dict(model="m", cost=1, seconds=1, findings=[finding("P2" if side else "P1")])
        quality = self.cfg["quality"] | dict(min_f1_gain_pp=0, retry_margin_pp=0)
        report = core.evaluate([case], quality, run)
        self.assertEqual(report["delta_pp"]["f1"], 0)
        self.assertEqual(report["failed"], ["p1_misses"])

    def test_reviewer_cost_and_time_limits(self):
        suite = benchmark.suites()["code"]
        def execute(suite, version, item, model):
            factor = 1 if version is self.base else 9
            return item["expected"], dict(model="same", seconds=factor, cost=factor)
        with patch.object(benchmark, "execute", side_effect=execute):
            result = benchmark.run_suite(suite, self.base, self.cfg, self.candidate)
        self.assertEqual(result["failed"], ["cost", "seconds"])

    def test_rotation_respects_explicit_and_disabled_targets(self):
        first = datetime.date(2026, 12, 7)
        settings = self.cfg["targets"]
        for t in core.REVIEWERS:
            settings[t]["enabled"] = True
        self.assertEqual({wf.reviewer_order(settings, "", first + datetime.timedelta(weeks=w))[0]
                          for w in range(3)}, set(core.REVIEWERS))
        self.assertEqual(wf.reviewer_order(settings, "skill", first), ["skill"])
        settings["skill"]["enabled"] = False
        self.assertNotIn("skill", wf.reviewer_order(settings, "", first))
        self.assertEqual(wf.reviewer_order(settings, "skill", first), [])

    def test_answer_keys_never_follow_renames_or_copies(self):
        for op in ("rename", "copy"):
            for old, new in (("benchmarks/code/review.json", "case.py"),
                             ("case.py", "benchmarks/code/review.json")):
                section = (f'diff --git a/{old} b/{new}\n{op} from "{old}"\n{op} to "{new}"\n'
                           f'--- "a/{old}"\n+++ "b/{new}"\n@@ -1 +1 @@\n-answer\n+code\n')
                self.assertEqual(targets.group_diff(section, self.cfg["targets"]), {})
                self.assertEqual(targets.restore(section, [new]), "")
                self.assertEqual(targets.restore(section, None), "")

    @patch.dict(os.environ, GITHUB_RUN_ID="55", GITHUB_REPOSITORY="org/repo",
                GITHUB_SERVER_URL="https://github.com")
    def test_incomplete_file_list_closes_pending_statuses(self):
        with patch.object(wf, "listing", return_value=[]), patch.object(wf, "api", return_value=self.pr) as api:
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                wf.verify(dict(number=7), self.cfg)
        final = {c.args[1]["context"]: c.args[1]["state"] for c in api.call_args_list
                 if c.args[0] == "statuses/abc"}
        self.assertEqual(final, {"specforge/quality": "failure", "specforge/approval": "failure"})

    @patch.dict(os.environ, GITHUB_RUN_ID="55", GITHUB_REPOSITORY="org/repo",
                GITHUB_SERVER_URL="https://github.com")
    def test_generated_pr_verification_uses_proposal_and_checks_head(self):
        proposal = self.report()
        item = dict(name="sf-report-42", expired=False, workflow_run=dict(id=42))
        files = [dict(filename=core.RULES, status="modified")]
        head = self.pr["head"].copy()
        def api(path, data=None):
            if path == "actions/runs/42/artifacts":
                return dict(artifacts=[item])
            if path == "pulls/7":
                return dict(self.pr, head=head.copy())
            self.assertEqual(path, "statuses/abc")
        with patch.object(wf, "api", side_effect=api) as calls, \
                patch.object(wf, "listing", side_effect=lambda path: files if path.endswith("/files") else []), \
                patch.object(wf, "records", return_value=self.rows + [sample(21)]), \
                patch.object(wf, "contents", return_value="changed"), \
                patch.object(wf, "artifact", return_value=proposal) as read, \
                patch.object(wf, "evaluate", return_value=dict(state="pass")) as evaluate, \
                patch.object(benchmark, "run_suite", return_value=dict(state="pass")), \
                patch.object(wf, "save") as save:
            wf.verify(dict(number=7), self.cfg)
            read.assert_called_once_with(item, "improve", "schedule|workflow_dispatch")
            self.assertEqual(evaluate.call_args.args[0], self.test)
            verified = save.call_args.args[0]
            self.assertEqual((verified["pr"], verified["head"]), (7, "abc"))
            self.assertEqual(verified["regression"], [sample(70, True)])
            self.assertEqual(calls.call_args.args[1]["state"], "success")
            item["expired"] = True
            with self.assertRaisesRegex(ValueError, "expired"):
                wf.verify(dict(number=7), self.cfg)
            evaluate.assert_called_once()
            item["expired"] = False
            evaluate.side_effect = lambda *_: head.update(sha="updated") or dict(state="pass")
            with self.assertRaisesRegex(ValueError, "Head changed"):
                wf.verify(dict(number=7), self.cfg)
            self.assertEqual(calls.call_args.args[1]["state"], "failure")

    @patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch")
    def test_evidence_only_in_saved_proposal(self):
        with patch.object(wf, "listing", return_value=[]), patch.object(wf, "records", return_value=self.rows), \
                patch.object(wf, "propose", return_value=dict(content="changed", reason="test")), \
                patch.object(wf, "evaluate", return_value=dict(state="pass")), \
                patch.object(benchmark, "run_suite", return_value=dict(state="pass")), \
                patch("builtins.print") as log, patch.object(wf, "save") as save, patch.object(wf, "output") as output:
            wf.improve(dict(inputs=dict(suite="code")), self.cfg)
        report = save.call_args.args[0]
        self.assertIn("evidence", report)
        self.assertNotIn("evidence", json.loads(log.call_args.args[0]))
        summary = json.loads(base64.b64decode(output.call_args.args[1]))["report"]
        self.assertNotIn("evidence", summary)
        self.assertEqual(summary["candidate_version"], report["candidate_version"])

    @patch("specforge.workflows.can_write", return_value=True)
    @patch("specforge.workflows.save")
    @patch("specforge.workflows.contents")
    @patch("specforge.workflows.run_artifact")
    @patch("specforge.workflows.listing")
    def test_archive_consumes_only_approved_exact_candidate(self, listing, artifact, contents, save, can_write):
        report = self.report(head="abc", pr=7)
        contents.side_effect = lambda path, sha: self.candidate[path]
        files = [dict(filename=core.RULES, status="modified")]
        statuses = [dict(context="specforge/" + gate, state="success", target_url="runs/55")
                    for gate in ("approval", "quality")]
        statuses[0]["target_url"] = "runs/56"
        approved = dict(id=1, state="APPROVED", user=dict(login="maintainer", type="User"), commit_id="abc")
        def archive(statuses, reviews=None, **changes):
            listing.side_effect = [files, statuses, [approved] if reviews is None else reviews]
            artifact.return_value = report | changes
            wf.archive(dict(pull_request=self.pr), self.cfg)
        for changes in (dict(pr=8), dict(head="old"), dict(target="skill"), dict(config="old"),
                        dict(candidate_version="different"), dict(regression=[sample(71, True)]),
                        dict(regression=[]), dict(regression=report["regression"] * 2),
                        dict(evidence=dict(report["evidence"], validation=[]))):
            with self.assertRaises(ValueError):
                archive(statuses, **changes)
        for reviews in ([], [dict(approved, commit_id="old")],
                        [approved, dict(approved, id=2, state="DISMISSED")]):
            with self.assertRaisesRegex(ValueError, "Missing approval"):
                archive(statuses, reviews)
        with self.assertRaises(ValueError):
            archive([dict(statuses[0], state="failure"), *statuses])
        save.assert_not_called()
        with patch.object(wf, "records", side_effect=AssertionError("must use original snapshot")):
            archive(statuses)
        self.assertEqual(listing.call_args.args, ("pulls/7/reviews",))
        self.assertEqual(save.call_args.args[0]["regression"], [sample(70, True)])
