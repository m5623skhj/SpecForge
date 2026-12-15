import unittest
from unittest.mock import Mock, patch

from specforge import boundaries as b, boundary_trial, criteria, experiment, service
from specforge.core import REVIEWERS


def diff(body, path="specs/example.md"):
    lines = ["## 시험", *body.splitlines()]
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + s + "\n" for s in lines))


class BoundaryTests(unittest.TestCase):
    def test_integer_partition_mutations(self):
        for n in (-20, 0, 47, 840):
            for a, left in [("미만", False), ("이하", True)]:
                for z, right in [("초과", False), ("이상", True)]:
                    for d in (-2, -1, 0, 1, 2):
                        with self.subTest(n=n, a=a, z=z, d=d):
                            body = f"모든 정수는 한 등급을 받는다.\n{n} {a}는 X, {n+d} {z}은 Y."
                            fact, = b.analyze(diff(body))
                            hits = {x: int(x < n or x == n and left) + int(x > n+d or x == n+d and right)
                                    for x in range(n-4, n+5)}
                            expected = "gap" if 0 in hits.values() else "overlap" if 2 in hits.values() else "pass"
                            self.assertEqual(fact["result"], expected)
                            if expected != "pass":
                                self.assertEqual(hits[int(fact["witness"])], 0 if expected == "gap" else 2)

    def test_exact_conversions_and_real_interval(self):
        for body, verdict in [
            ("모든 실수에서 7.1 이하 X, 7.2 이상 Y.", "gap"),
            ("모든 하중은 3kg 이하 X, 3000g 초과 Y.", "pass"),
            ("모든 하중은 3kg 이하 X, 3000g 이상 Y.", "overlap"),
            ("밀리초 단위. 80부터 200까지.\n기본값은 0.2초.", "pass"),
            ("밀리초 단위. 80부터 200까지.\n기본값은 0.201초.", "invalid_default"),
            ("밀리초 단위. 80부터 200까지.\n기본값으로 0.1초를 사용한다.", "pass"),
            ("개수는 3개 이상 18개 이하.\n기본값은 2개.", "invalid_default"),
            ("최대 0.25초.\n기본값은 250밀리초.", "pass"),
            ("허용 범위는 1~9이다.\n미지정하면 10개.", "invalid_default"),
        ]:
            with self.subTest(body=body):
                self.assertEqual(b.analyze(diff(body))[0]["result"], verdict)

    def test_unsupported_unrelated_and_deleted_content_abstains(self):
        body = "모든 무게는 3kg 이하 X, 3000g 초과 Y."
        for text in ["모든 무게는 3kg 이하 X, 5초 이상 Y.", "적당한 값을 기본값으로 사용한다.",
                     "최대 2분. 기본값은 70초.", "최대 1초. 기본값은 1시간.",
                     "0~20 정수에서 모든 값은 45 이하 X, 46 이상 Y.",
                     "예외가 있다. " + body, "X는 1 이상이다.\nY는 2 미만이다.", body + "\n## 다음 항목"]:
            self.assertEqual(b.analyze(diff(text)), [])
        self.assertEqual(b.analyze(diff(body).replace("-0,0", "-1,1")), [])
        self.assertEqual(b.analyze(diff(body, "benchmarks/key.md")), [])
        self.assertEqual(b.analyze(diff(body), ("default",)), [])
        self.assertEqual(len(b.analyze(diff(body) + diff("정보 없음", "specs/two.md"))), 1)

    def test_paired_selection_requires_an_error_and_correct_contrast(self):
        body = "모든 정수에 23 미만은 X, 23 {}은 Y."
        rows = [dict(id=i, group="same", split="training", target="specification", text=diff(body.format(op)))
                for i, op in enumerate(["이상", "초과"])]
        target = dict(path="specs/example.md", rule=b.RULE)
        refs = {0: [], 1: [target]}
        reviews = {0: dict(findings=[target])}
        self.assertEqual(b.fit(rows, refs, reviews), ("partition",))
        self.assertEqual(b.fit(rows, refs, {0: dict(findings=[])}), ())
        self.assertEqual(b.fit(rows, {0: [], 1: [dict(target, rule="SPEC-001")]}, reviews), ())
        rows[1]["split"] = "holdout"
        with self.assertRaises(ValueError):
            b.fit(rows, refs, reviews)

    def test_no_postprocessing_or_extra_request(self):
        base = service.baseline("specification")
        prompt, catalog = REVIEWERS["specification"]
        version = b.candidate(base, b.CHECKS)
        self.assertEqual(version[catalog], base[catalog])
        self.assertEqual(criteria.layout(version[prompt], version[catalog]), version[prompt])
        body = diff("모든 정수에서 8 미만은 X, 8 초과는 Y.")
        row = dict(target="specification", id="private-id", text=body, gold="secret")
        budget = Mock()
        budget.call.return_value = (dict(findings=[]), {})
        review = experiment.review_one(row, "candidate", version, {}, budget)
        budget.call.assert_called_once()
        payload = budget.call.call_args.args[2]
        self.assertEqual(set(payload), {"rules", "diff", "boundary_checks"})
        self.assertEqual(payload["diff"], body)
        self.assertEqual(payload["boundary_checks"][0]["witness"], "8")
        self.assertEqual(review["findings"], [])
        self.assertEqual(service.review_payload(base, body), dict(rules=base[catalog], diff=body))
        hidden = diff("최대 9초.\nsecret: 기본값은 8초.")
        self.assertEqual(service.review_payload(version, hidden)["boundary_checks"], [])
        with patch.object(service, "ask", return_value=(dict(findings=[]), {})) as ask:
            service.review(version, body, {})
            ask.assert_called_once_with(version[prompt], payload, {})
        with self.assertRaises(ValueError):
            b.candidate(base, ("unknown",))

    def test_paired_metric_uses_path_and_rule(self):
        rows = [dict(id=i, group=1) for i in (0, 1)]
        ref = dict(path="a.md", rule=b.RULE)
        reviews = {0: dict(findings=[dict(ref, path="b.md")]), 1: dict(findings=[ref])}
        self.assertEqual(boundary_trial.paired(rows, {0: [], 1: [ref]}, reviews),
                         dict(total=1, clean_flag=0, defect_flag=1, separated=1))
        refs = {0: [], 1: [ref]}
        items = [dict(id=i, arms={"D": dict(review=reviews[i], decisions=[dict(match="g0")])})
                 for i in reviews]
        self.assertEqual(boundary_trial.semantic_pairs(rows, refs, items, "D")["separated"], 1)
        reviews[0]["findings"] = [dict(ref, rule="SPEC-003")]
        self.assertEqual(boundary_trial.paired(rows, refs, reviews)["separated"], 1)
        self.assertEqual(boundary_trial.semantic_pairs(rows, refs, items, "D")["separated"], 0)
        items[1]["arms"]["D"]["decisions"][0]["match"] = "false"
        self.assertEqual(boundary_trial.semantic_pairs(rows, refs, items, "D")["confirmed_hits"], 0)


class DelegatedBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.parent = b.candidate(service.baseline("specification"), b.CHECKS)
        self.version = b.candidate(self.parent, b.CHECKS, assign=True)
        self.path = "specs/example.md"
        self.semantic = dict(path=self.path, line=3, rule="SPEC-005", condition="조건", evidence="근거",
                             fix="검수 추가", severity="P2")

    def test_projected_pair_hides_boundary_and_preserves_outcomes(self):
        version = b.candidate(self.version, b.CHECKS, project=True)
        body = "모든 정수 주문에 731 미만이면 45원을 부과한다.\n731 {}이면 무료다."
        good, bad = [service.review_request(version, diff(body.format(op)), {}) for op in ("이상", "초과")]
        self.assertEqual(good.payload, bad.payload)
        self.assertEqual(good.instructions, bad.instructions)
        self.assertFalse(good.numeric)
        self.assertEqual(len(bad.numeric), 1)
        self.assertEqual(bad.payload["diff"], "")
        self.assertNotIn("731", repr(bad.payload))
        view, = bad.payload["semantic_files"]
        self.assertEqual([line["line"] for line in view["lines"]], [1, 2, 3])
        self.assertEqual(view["lines"][1]["parts"],
                         ["모든 정수 주문에 ", {"role": "lower_branch"}, "이면 45원을 부과한다."])
        self.assertEqual(view["lines"][2]["parts"], [{"role": "upper_branch"}, "이면 무료다."])

    def test_projected_default_keeps_other_files_and_same_line_findings(self):
        version = b.candidate(self.version, b.CHECKS, project=True)
        other = diff("이름을 유지한다.", "specs/other.md")
        text = diff("최대 7초.\n기본값은 8초.\n추가 검수 조건은 미정이다.") + other
        req = service.review_request(version, text, {})
        self.assertEqual(req.payload["diff"], other)
        self.assertNotIn("7초", repr(req.payload))
        self.assertNotIn("8초", repr(req.payload))
        self.assertIn("추가 검수 조건은 미정이다.", repr(req.payload))
        raw = dict(findings=[self.semantic], other_boundaries=[], open_lines_0=[])
        self.assertEqual(req.complete(raw)["findings"], [req.numeric[0], self.semantic])

    def test_projected_range_and_two_branches_on_one_line(self):
        version = b.candidate(self.version, b.CHECKS, project=True)
        for body, roles in [("허용 범위는 3~5개다.\n기본값은 4개다.", ["allowed_range", "default_value"]),
                            ("모든 무게는 9kg 이하 X, 9000g 초과 Y.", ["lower_branch", "upper_branch"])]:
            req = service.review_request(version, diff(body), {})
            lines = req.payload["semantic_files"][0]["lines"]
            self.assertEqual([p["role"] for line in lines for p in line["parts"] if isinstance(p, dict)], roles)
            self.assertFalse(req.numeric)

    def test_unknown_or_incomplete_projection_preserves_original_diff(self):
        version = b.candidate(self.version, b.CHECKS, project=True)
        for text in [diff("모든 정수에서 8\n미만이면 X, 8 이상이면 Y."), diff("허용 범위는 미정이다.")]:
            req = service.review_request(version, text, {})
            self.assertEqual(req.payload["diff"], text)
            self.assertNotIn("semantic_files", req.payload)
            self.assertNotIn("numeric_scope", req.payload)
        self.assertEqual(req, service.review_request(self.version, text, {}))

    def test_multiple_views_keep_separate_paths_and_redact_before_projection(self):
        version = b.candidate(self.version, b.CHECKS, project=True)
        body = diff("최대 5초.\n기본값은 7초.") + diff("모든 정수는 3 미만 X, 3 이상 Y.", "specs/b.md")
        other = diff("secret: private-value", "specs/c.md")
        req = service.review_request(version, body + other, {})
        self.assertEqual(req.payload["diff"], service.redact(other))
        self.assertNotIn("private-value", repr(req.payload))
        self.assertEqual([view["path"] for view in req.payload["semantic_files"]], [self.path, "specs/b.md"])
        self.assertEqual([finding["path"] for finding in req.numeric], [self.path])

    def test_number_and_semantic_reviews_are_disjoint_before_call(self):
        for body, violation in [
            ("모든 정수는 11 미만 X, 11 초과 Y.", True),
            ("모든 실수는 4 이하 X, 4 이상 Y.", True),
            ("최대 5초.\n기본값은 6000밀리초.", True),
            ("모든 무게는 4kg 이하 X, 4000g 초과 Y.", False),
            ("최대 3초.\n기본값은 0.75초.", False),
        ]:
            with self.subTest(body=body):
                model = {}
                req = service.review_request(self.version, diff(body), model)
                self.assertEqual(len(req.numeric), int(violation))
                self.assertEqual(req.payload["diff"], diff(body))
                self.assertNotIn("boundary_checks", req.payload)
                self.assertNotIn("result", req.payload["numeric_scope"][0])
                self.assertFalse(model)
                schema = req.model["_response_format"]["json_schema"]["schema"]
                rules = schema["properties"]["findings"]["items"]["properties"]["rule"]["enum"]
                self.assertNotIn(b.RULE, rules)
                self.assertIn(self.semantic["rule"], rules)
                self.assertEqual(req.complete({"findings": []})["findings"], list(req.numeric))
                if violation:
                    self.assertEqual(req.numeric[0]["rule"], b.RULE)
                    self.assertEqual(req.numeric[0]["line"], body.count("\n") + 2)
                with self.assertRaises(ValueError):
                    req.complete({"findings": [dict(self.semantic, rule=b.RULE)]})

    def test_same_line_and_unrelated_file_survive_one_request(self):
        other = "specs/other.md"
        body = diff("최대 2초.\n기본값은 4초.\n별도 조건의 허용 범위는 미정이다.") + diff("설명", other)
        extra = dict(self.semantic, rule=b.RULE, path=other, line=2)
        uncovered = dict(self.semantic, rule=b.RULE, line=4)
        raw = dict(findings=[self.semantic], other_boundaries=[extra], open_lines_0=[uncovered])
        req = service.review_request(self.version, body, {})
        with self.assertRaises(ValueError):
            req.complete(dict(raw, other_boundaries=[dict(extra, path=self.path)]))
        with self.assertRaises(ValueError):
            req.complete(dict(raw, open_lines_0=[dict(uncovered, line=3)]))
        budget = Mock()
        budget.call.return_value = (raw, {})
        row = dict(target="specification", id="sample", text=body, gold="not reviewer input")
        result = experiment.review_one(row, "candidate", self.version, {}, budget)
        budget.call.assert_called_once_with("candidate-sample", req.instructions, req.payload, req.model)
        self.assertEqual(result["findings"], [*req.numeric, self.semantic, extra, uncovered])
        with patch.object(service, "ask", return_value=(raw, {})) as ask:
            self.assertEqual(service.review(self.version, body, {}), result)
            ask.assert_called_once_with(req.instructions, req.payload, req.model)
        self.assertEqual(raw["findings"], [self.semantic])

    def test_unknown_conditions_and_v11_stay_model_owned(self):
        for version, text in [(self.version, "허용 범위를 별도로 정의한다."),
                              (self.version, "최대 1시간.\n기본값은 4초."),
                              (self.version, "최대 1초.\nsecret: 기본값은 4초."),
                              (self.parent, "최대 1초.\n기본값은 4초.")]:
            req = service.review_request(version, diff(text), {})
            self.assertNotIn("numeric_scope", req.payload)
            self.assertNotIn("_response_format", req.model)
            raw = dict(findings=[dict(self.semantic, rule=b.RULE)])
            self.assertIs(req.complete(raw), raw)
