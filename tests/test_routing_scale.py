import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from specforge import routing_scale as scale


def diff(files):
    return "".join(
        f"diff --git a/{p} b/{p}\nnew file mode 100644\n--- /dev/null\n+++ b/{p}\n@@ -0,0 +1,1 @@\n+{s}\n"
        for p, s in files.items())


class RoutingScaleTests(unittest.TestCase):
    def test_incomplete_retry_is_scoped_to_original_request_and_charged(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            limits = dict(max_calls=1, max_usd=1)
            model = dict(max_completion_tokens=100, input_price=1, output_price=1)
            fp = scale.digest(scale.service.encode(["review", {}, model]))
            reservation = dict(fingerprint=fp, cost=.01)
            scale.experiment.write(root / "ledger" / "first.json", reservation)
            scale.experiment.write(root / "incomplete.json", dict(name="first.json", reservation=reservation))
            with self.assertRaisesRegex(ValueError, "No retry budget"):
                scale.ScaleBudget(root, limits, limits, offline=True)
            budget = scale.ScaleBudget(root, limits, dict(max_calls=2), offline=True)
            with self.assertRaisesRegex(ValueError, "Retry input changed"):
                budget.call("first", "changed", {}, model)
            scale.experiment.write(root / "ledger" / "retry-first.json",
                                   dict(reservation, answer={}, stats={}))
            self.assertEqual(budget.call("first", "review", {}, model), ({}, {}))
            self.assertEqual(budget.usage(), (2, .02))

    def setUp(self):
        self.files = {"consumer.py": "from provider import data",
                      "separate.py": "name = 'entry'", "provider.py": "data = 5"}
        self.source = dict(id="example", group="root", text=diff(self.files))

    def test_projection_preserves_lines_and_coverage(self):
        seen = set()
        for level in scale.LEVELS:
            for size in scale.SIZES:
                r, plans = scale.make_case(self.source, size, level)
                self.assertEqual(r["group"], self.source["group"])
                self.assertNotIn(r["id"], seen)
                seen.add(r["id"])
                self.assertEqual(plans["batch"], [r["text"]])
                parts = dict(scale.sections(r["text"]))
                self.assertEqual(len(parts), size)
                self.assertEqual(len(plans["group"]), 2)
                self.assertEqual(sorted(item for chunk in plans["group"] for item in scale.sections(chunk)),
                                 sorted(parts.items()))
                first, second = [dict(scale.sections(s)) for s in plans["group"]]
                self.assertIn("consumer.py", first)
                self.assertIn("provider.py", first)
                self.assertIn("separate.py", second)
                for name, line in self.files.items():
                    self.assertEqual(scale.code(parts[name])[0], line)

    def test_same_computations_across_file_counts(self):
        for level, count in scale.LEVELS.items():
            for size in scale.SIZES:
                files = scale.extend({k: [v] for k, v in self.files.items()}, size, level)
                self.assertEqual(sum(s.startswith("def stat_") for lines in files.values() for s in lines),
                                 2*count)
                self.assertEqual(sum(s.startswith("from ") for lines in files.values() for s in lines), size-2)
                self.assertEqual(len(scale.components(files)), 2)

    def test_does_not_silently_join_independent_modules(self):
        self.source["text"] = diff(self.files | {"consumer.py": "data = 0"})
        with self.assertRaises(ValueError):
            scale.make_case(self.source, 5, "small")

    def test_gate_is_separate_for_every_condition(self):
        rows = [scale.make_case(self.source, n, level)[0] for n in scale.SIZES for level in scale.LEVELS]
        results = [dict(id=r["id"]) for r in rows]
        def fake(pairs, refs, cfg, *, modes):
            self.assertEqual(len(pairs), 1)
            self.assertEqual(modes, ("batch", "group"))
            return dict(gates={"group": {"summary": {"A": {"tp": 0}, "C": {"tp": 2}}}},
                        stats={k: {"cost": .1} for k in modes})
        with patch.object(scale.routing, "report", side_effect=fake) as gate:
            summary = scale.summarize(rows, results, {}, {})
        self.assertEqual(gate.call_count, 6)
        self.assertIsNone(summary["small-3"]["stats"]["batch"]["per_hit"])
        self.assertEqual(summary["large-10"]["stats"]["group"]["per_hit"], .05)
