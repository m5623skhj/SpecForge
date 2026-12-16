import unittest

from specforge import file_context as study


class ContextTests(unittest.TestCase):
    def setUp(self):
        def section(path, value):
            return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n"
                    f"@@ -0,0 +1,1 @@\n+{value}\n")

        self.paths = ["a.py", "b.py"]
        self.bad = [section(path, "incorrect") for path in self.paths]
        self.good = [section(path, "ok") for path in self.paths]
        self.refs = [dict(path=path, rule=rule, defect_id=path[0])
                     for path, rule in zip(self.paths, ["PROJECT-01", "COMMON-01"])]
        self.forbidden = [path + "에서 금지" for path in self.paths]

    def variants(self):
        rows = study.variants(dict(text="".join(self.bad), group="pair"),
                              dict(text="".join(self.good), group="pair"), self.refs, self.forbidden)
        return list(rows)

    def test_reversal_preserves_identity_and_mixed_excludes_companion_defect(self):
        variants = self.variants()
        self.assertEqual(len({row["id"] for row, _, _ in variants}), 6)
        self.assertEqual([r["text"] for r, _, _ in variants if r["kind"] == "solo"], self.bad)
        for row, refs, supplement in variants:
            if row["kind"] == "reverse":
                self.assertEqual(row["text"], "".join(reversed(self.bad)))
                self.assertEqual(refs, self.refs)
            if row["kind"] == "mixed":
                self.assertEqual(row["text"], self.good[1] + self.bad[0])
                self.assertEqual(refs, self.refs[:1])
                self.assertEqual(supplement["forbidden_claims"], self.forbidden[1:])

    def test_wrong_forbidden_claims_refused(self):
        self.forbidden.reverse()
        with self.assertRaises(ValueError):
            self.variants()

    def test_first_and_last_are_relative_to_each_defect(self):
        rows, results, refs = [], [], {}
        for row, targets, _ in self.variants():
            rows.append(row)
            refs[row["id"]] = targets
            first = next(study.sections(row["text"]))[0]
            hits = {ref["defect_id"]: {} for ref in targets if ref["path"] == first}
            arms = {"A": {"score": {"points": hits}}, "C": {"score": {"points": {}}}}
            results.append(dict(id=row["id"], run=1, arms=arms))
        cells = study.context_table(rows, results, refs)
        self.assertEqual(len(cells), 2)
        for cell in cells:
            self.assertTrue(cell["hits"]["solo"]["A"])
            self.assertTrue(cell["hits"]["first"]["A"])
            self.assertFalse(cell["hits"]["last"]["A"])
            self.assertFalse(cell["hits"]["solo"]["C"])
        self.assertFalse(cells[0]["hits"]["mixed"]["A"])
        with self.assertRaisesRegex(ValueError, "Missing comparison"):
            study.context_table(rows, results[1:], refs)
        with self.assertRaisesRegex(ValueError, "Repeated comparison"):
            study.context_table(rows, results + results[:1], refs)
