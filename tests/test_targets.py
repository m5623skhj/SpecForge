"""Exercise all three target types without network access or executing supplied files."""
import base64
import json
import os
import unittest
from unittest.mock import patch

from specforge import benchmark, core, service, targets, workflows


def section(path):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"


STATS = dict(cost=1, seconds=1, model="offline", tokens=1)


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.load()
        self.settings = self.cfg["targets"]
        for name, patterns in {"code": ["*"], "skill": ["skills/*"], "specification": ["*.md"]}.items():
            self.settings[name].update(enabled=True, patterns=patterns, min_benchmark_percent=80,
                                       max_regressions=0, quality={"min_task_gain_pp": 1})
        self.suites = benchmark.suites()

    def test_routes_and_restores_mixed_diff(self):
        patch_text = "".join(section(p) for p in ("a.py", "skills/a/SKILL.md", "specs/a.md", "b.py",
                                                  "benchmarks/code/review.json"))
        groups = targets.group_diff(patch_text, self.settings)
        self.assertEqual(set(groups), set(core.REVIEWERS))
        self.assertEqual(targets.restore(patch_text, groups["code"]), section("a.py") + section("b.py"))
        self.assertEqual(list(groups["skill"]), ["skills/a/SKILL.md"])
        self.settings["skill"]["enabled"] = False
        self.assertNotIn("skill", targets.group_diff(patch_text, self.settings))
        self.assertIsNone(targets.classify("skills/report/SKILL.md", self.settings))

    def test_quoted_and_deleted_paths(self):
        self.assertEqual(targets.file_path('+++ "b/\\355\\225\\234.md"\n'), "한.md")
        self.assertEqual(targets.file_path("--- a/path with spaces.md\n+++ /dev/null\n"), "path with spaces.md")
        self.assertIsNone(targets.file_path("Binary files differ"))

    def test_target_validation(self):
        for name, value in (("enabled", 1), ("patterns", []), ("min_benchmark_percent", 101),
                            ("quality", {"max_runs": 0}), ("quality", {"unexpected": 1})):
            with patch.dict(self.settings["skill"], {name: value}), self.assertRaises(ValueError):
                core.validate(self.cfg)

    @patch("specforge.workflows.review")
    @patch("specforge.workflows.diff", return_value=section("skills/a/SKILL.md"))
    @patch.dict(os.environ, GITHUB_RUN_ID="50")
    def test_disabled_target_never_calls_model(self, diff, review):
        self.settings["skill"]["enabled"] = False
        workflows.collect(dict(pull_request=dict(number=1, base=dict(sha="a"), head=dict(sha="b"))), self.cfg)
        review.assert_not_called()

    @patch.dict(os.environ, GITHUB_REPOSITORY="org/repo", GITHUB_SERVER_URL="https://github.com",
                GITHUB_RUN_ID="123")
    @patch("specforge.workflows.contents", return_value="updated instructions")
    @patch("specforge.workflows.compare_task", return_value={"state": "pass"})
    @patch("specforge.workflows.listing")
    @patch("specforge.workflows.api")
    def test_verify_uses_registered_task_and_latest_head(self, api, listing, compare, contents):
        path = "skills/triage/SKILL.md"
        pr = dict(state="open", user=dict(login="author"), changed_files=1,
                  head=dict(sha="abc", repo=dict(full_name="org/repo")))
        api.side_effect = lambda route, *args: pr if route == "pulls/7" else {}
        listing.side_effect = [[dict(filename=path, status="modified")], []]
        workflows.verify(dict(number=7), self.cfg)
        contents.assert_called_once_with(path, "abc")
        compare.assert_called_once_with(self.suites[path], {path: "updated instructions"}, self.cfg, "abc", 7)
        statuses = [c.args[1] for c in api.call_args_list if c.args[0] == "statuses/abc"]
        self.assertEqual([(x["context"], x["state"]) for x in statuses[-2:]],
                         [("specforge/approval", "failure"), ("specforge/quality", "success")])

    @patch.dict(os.environ, GITHUB_RUN_ID="24", GITHUB_REPOSITORY="org/repo")
    @patch("specforge.workflows.save")
    @patch("specforge.workflows.comment")
    @patch("specforge.service.ask")
    @patch("specforge.workflows.diff")
    def test_collect_and_confirm_mixed_pr(self, diff, ask, comment, save):
        diff.return_value = "".join(self.suites[t]["cases"][0]["input"] for t in core.REVIEWERS)
        def review(instructions, payload, model):
            target = targets.classify(next(targets.sections(payload["diff"]))[0], self.settings)
            self.assertEqual(instructions, service.baseline(target)[core.REVIEWERS[target][0]])
            finding = self.suites[target]["cases"][0]["expected"]["findings"][0]
            return dict(findings=[dict(finding, condition="c", evidence="e", fix="f")]), STATS
        ask.side_effect = review
        workflows.collect(dict(pull_request=dict(number=9, base=dict(sha="a"), head=dict(sha="b"))), self.cfg)
        record = save.call_args.args[0]
        self.assertEqual(ask.call_count, 3)
        self.assertEqual(set(comment.call_args.args[2]), set(core.REVIEWERS))
        labels = [dict(x["original"]["findings"][0], verdict="valid", reason="yes") for x in record["samples"]]
        event = dict(issue=dict(number=9), comment=dict(id=5, user=dict(type="User", login="owner"),
                     body="/specforge confirm 24\n" + json.dumps(dict(labels=labels))))
        with patch("specforge.workflows.can_write", return_value=True), patch(
                "specforge.workflows.read_review", return_value=record):
            workflows.feedback(event, self.cfg)
        for sample in save.call_args.args[0]["samples"]:
            self.assertEqual(len(sample["labels"]), 1)
            self.assertIn(sample["labels"][0]["path"], sample["paths"])

    def test_no_cross_target_training_or_consumption(self):
        rows = [dict(pr=i, comment_id=i, labels=[], regression=False, target=t)
                for i in range(4) for t in core.REVIEWERS]
        training, tests = workflows.select_batch(rows, "skill", dict(min_prs=4, validation_percent=25))
        self.assertEqual({x["target"] for x in training + tests}, {"skill"})
        self.assertFalse({x["pr"] for x in training} & {x["pr"] for x in tests})
        with patch("specforge.service.api", return_value=[dict(artifacts=[
                dict(name="sf-confirm-1", expired=False), dict(name="sf-archive-2", expired=False)])]), patch(
                "specforge.service.artifact", side_effect=[dict(samples=rows),
                dict(report=dict(target="skill", batch_prs=[1]), regression=[])]):
            remain = service.records()
        self.assertEqual({x["target"] for x in remain if x["pr"] == 1}, {"code", "specification"})

    def test_distinct_metrics(self):
        for target, metric in zip(core.REVIEWERS, ["f1", "instruction_compliance", "requirement_coverage"]):
            suite = self.suites[target]
            answers = [case["expected"] for case in suite["cases"]]
            result = benchmark.score(suite, answers)
            self.assertEqual(result["metric"], metric)
            self.assertEqual(result["percent"], 100)
            answers[0] = {"findings": []}
            self.assertLess(benchmark.score(suite, answers)["percent"], 100)

    @patch("specforge.service.ask")
    def test_task_evaluation_blind_and_regression_blocked(self, ask):
        path = "skills/triage/SKILL.md"
        suite = self.suites[path]
        answers = [item["expected"] for item in suite["cases"]]
        ask.side_effect = [(a, STATS) for a in answers + [answers[0], {"labels": []}]]
        report = benchmark.run_suite(suite, benchmark.task_version(path), self.cfg, {path: "new JSON"})
        self.assertEqual(report["state"], "fail")
        self.assertIn("regressions", report["failed"])
        for call, case in zip(ask.call_args_list, suite["cases"] * 2):
            self.assertEqual(call.args[1], case["input"])
            self.assertNotIn("expected", call.args[1])

    @patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch")
    @patch("specforge.workflows.listing", return_value=[])
    @patch("specforge.workflows.save")
    @patch("specforge.workflows.output")
    @patch("specforge.workflows.ask")
    @patch("specforge.service.ask")
    def test_task_improvement_through_publication_gate(self, execute, propose, output, save, listing):
        path = "specs/priority.md"
        suite = self.suites[path]
        self.cfg["batch"]["min_failed_cases"] = 2
        line = benchmark.task_version(path)[path].splitlines()[-1]
        propose.return_value = (dict(original=line, replacement="Apply P1 before P2 before P3.", reason="tie"), {})
        answers = [dict(priority="unknown")] * 4 + [c["expected"] for c in suite["cases"]]
        execute.side_effect = [(a, STATS) for a in answers]
        workflows.improve(dict(inputs=dict(suite=path)), self.cfg)
        payload = json.loads(base64.b64decode(output.call_args.args[1]))
        self.assertEqual(payload["report"]["subject"], path)
        self.assertEqual(payload["report"]["state"], "pass")
        failures = propose.call_args.args[1]["failures"]
        self.assertEqual([x["id"] for x in failures], [x["id"] for x in suite["training"]])

    @patch("specforge.workflows.api")
    def test_cannot_publish_evaluator_or_answer_key(self, api):
        for path in ("specforge/core.py", "specforge.toml", "benchmarks/code/review.json", "skills/improve/SKILL.md"):
            payload = dict(change={}, report=dict(subject=path, target="skill", state="pass"))
            with patch.dict(os.environ, PROPOSAL=base64.b64encode(json.dumps(payload).encode()).decode()):
                with self.assertRaises((ValueError, KeyError)):
                    workflows.publish({}, self.cfg)
        api.assert_not_called()

    @patch("specforge.workflows.save")
    @patch("specforge.workflows.evaluate", return_value={"state": "pass"})
    @patch("specforge.benchmark.run_suite", return_value={"state": "fail"})
    def test_reviewer_needs_both_gates(self, suite, evaluate, save):
        version = service.baseline("skill")
        self.settings["skill"]["quality"]["min_p1_cases"] = 7
        report = workflows.compare(version, version, [], [], self.cfg)
        self.assertEqual(evaluate.call_args.args[1]["min_p1_cases"], 7)
        self.assertEqual(report["state"], "fail")

    @patch("specforge.workflows.ask")
    def test_non_code_rule_edit(self, ask):
        version = service.baseline("specification")
        training = [dict(pr=i, labels=[dict(rule="SPEC-002", verdict="false")], original=dict(findings=[]))
                    for i in range(2)]
        ask.return_value = (dict(rule="SPEC-002", trigger="two ranges overlap at an endpoint",
                                 contrast="an endpoint belongs to one range", reason="evidence"), {})
        change = workflows.propose(version, training, dict(min_evidence_prs=2), self.cfg["model"])
        self.assertIn("- SPEC-002 |", change["content"])
        self.assertIn("violation only when two ranges overlap at an endpoint", change["content"])
        self.assertEqual(ask.call_args.args[1]["false_positive_rules"], ["SPEC-002"])
        training[1]["pr"] = training[0]["pr"]
        change = workflows.propose(version, training, dict(min_evidence_prs=2), self.cfg["model"])
        self.assertNotIn("false_positive_rules", ask.call_args.args[1])
        self.assertIn("violation if two ranges overlap at an endpoint", change["content"])
        self.assertEqual(change["content"].count("- SPEC-"), 5)
        self.assertNotIn("COMMON-01", change["content"])
