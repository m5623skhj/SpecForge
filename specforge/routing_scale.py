"""Matched file-count and change-size experiment using the frozen routing benchmark."""
import argparse
import ast
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import expanded, experiment, independent, optimization, review_routing as routing, service
from .core import digest, load, require
from .optimization import fingerprint
from .targets import sections

ROOT = experiment.PILOT / "v13.3-scale"
MODES = ("batch", "group")
SIZES = (3, 5, 10)
# Real, total functions over finite integer tuples. Same computations at each file count.
METRICS = (
    ("count", "len(xs)"), ("total", "sum(xs)"),
    ("minimum", "min(xs, default=None)"), ("maximum", "max(xs, default=None)"),
    ("positive", "sum(x > 0 for x in xs)"), ("negative", "sum(x < 0 for x in xs)"),
    ("distinct", "len(set(xs))"), ("zeroes", "xs.count(0)"),
    ("squares", "sum(x*x for x in xs)"), ("magnitude", "sum(abs(x) for x in xs)"),
    ("first", "xs[0] if xs else None"), ("last", "xs[-1] if xs else None"),
    ("even", "sum(x % 2 == 0 for x in xs)"), ("odd", "sum(x % 2 != 0 for x in xs)"),
    ("rises", "sum(a < b for a, b in zip(xs, xs[1:]))"),
    ("falls", "sum(a > b for a, b in zip(xs, xs[1:]))"),
    ("repeats", "len(xs) - len(set(xs))"),
    ("changes", "sum(a != b for a, b in zip(xs, xs[1:]))"),
    ("peak", "max(map(abs, xs), default=0)"),
    ("distance", "sum(abs(a-b) for a, b in zip(xs, xs[1:]))"),
)
TEXT_METRICS = (
    ("length", "len(xs)"), ("words", "len(xs.split())"),
    ("spaces", "xs.count(' ')"), ("digits", "sum(x.isdigit() for x in xs)"),
    ("letters", "sum(x.isalpha() for x in xs)"), ("upper", "sum(x.isupper() for x in xs)"),
    ("lower", "sum(x.islower() for x in xs)"), ("tabs", "xs.count('\\t')"),
    ("unique", "len(set(xs))"), ("lines", "len(xs.splitlines())"),
    ("longest", "max(map(len, xs.split()), default=0)"),
    ("shortest", "min(map(len, xs.split()), default=0)"),
    ("numeric", "sum(x.isnumeric() for x in xs)"), ("ascii_only", "xs.isascii()"),
    ("blank", "not xs.strip()"), ("leading", "len(xs) - len(xs.lstrip())"),
    ("trailing", "len(xs) - len(xs.rstrip())"), ("alnum", "xs.isalnum()"),
    ("printable", "xs.isprintable()"), ("bytes_utf8", "len(xs.encode('utf8', errors='replace'))"),
)
LEVELS = {"small": 5, "large": len(METRICS)}


def code(section):
    return [s[1:] for s in section.splitlines() if s.startswith("+") and not s.startswith("+++ ")]


def components(files):
    """Undirected connected components of local from-imports, preserving PR order."""
    modules = {Path(path).stem: path for path in files}
    require(len(modules) == len(files), "Ambiguous module name")
    edges = defaultdict(set)
    for path, lines in files.items():
        for node in ast.walk(ast.parse("\n".join(lines))):
            if isinstance(node, ast.ImportFrom) and node.module in modules:
                other = modules[node.module]
                edges[path].add(other)
                edges[other].add(path)
    seen, result = set(), []
    for path in files:
        if path in seen:
            continue
        pending, group = [path], set()
        while pending:
            here = pending.pop()
            group.add(here)
            pending.extend(edges[here] - group)
        seen.update(group)
        result.append([p for p in files if p in group])
    return result


def extend(files, size, level):
    """Append a statistics API to each component, keeping the original lines intact."""
    groups = components(files)
    require(sorted(map(len, groups)) == [1, 2] and size in SIZES, "Unexpected source layout")
    output = {path: list(lines) for path, lines in files.items()}
    additions = []
    for group in groups:
        root = group[0]
        prefix = Path(root).stem
        metrics = (METRICS if len(group) == 2 else TEXT_METRICS)[:LEVELS[level]]
        annotation = "tuple[int, ...]" if len(group) == 2 else "str"
        extra = {3: 0, 5: 1, 10: 5-len(group)}[size]
        helpers = []
        for j in range(extra):
            mod = f"{prefix}_stats_{j}"
            helpers.append([])
            names = ", ".join("stat_" + name for name, _ in metrics[j::extra])
            output[root].append(f"from {mod} import {names}")
            additions.append((mod + ".py", helpers[-1]))
        for j, (name, expression) in enumerate(metrics):
            lines = helpers[j % extra] if extra else output[root]
            lines.extend([f"def stat_{name}(xs: {annotation}):", f"    return {expression}"])
        output[root].extend([f"def summarize(xs: {annotation}):", "    return {"])
        output[root].extend(f'        "{name}": stat_{name}(xs),' for name, _ in metrics)
        output[root].append("    }")
    output.update(additions)
    require(len(output) == size, "Unexpected file count")
    return output


def make_case(source, size, level):
    originals = {path: code(section) for path, section in sections(source["text"])}
    files = extend(originals, size, level)
    pieces = {}
    for path, lines in files.items():
        pieces[path] = (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n"
                        f"+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join("+"+s+"\n" for s in lines))
    text = "".join(pieces.values())
    groups = components(files)
    require(len(groups) == 2, "Related files must form two components")
    chunks = dict(batch=[text], group=["".join(pieces[p] for p in group) for group in groups])
    sha = digest(text)
    row = dict(id="X"+sha[:16], group=source["group"], sha256=sha, text=text, target="code",
               split="validation", source=source["id"], size=size, level=level,
               lines=sum(len(lines) for lines in files.values()))
    return row, chunks


def panel(trial):
    sources = routing.panel(routing.ROOT, trial)
    rows, plans = [], {}
    for level in LEVELS:
        for size in SIZES:
            for source in sources:
                row, chunks = make_case(source, size, level)
                cid = row["id"]
                require(cid not in plans, "Duplicate scaled PR")
                rows.append(row)
                plans[cid] = chunks
                trial.refs[cid] = trial.refs[source["id"]]
                trial.oracle[cid] = trial.oracle[source["id"]]
    return rows, plans


def summarize(rows, results, refs, cfg):
    summary = {}
    for level in LEVELS:
        for size in SIZES:
            subset = [r for r in rows if r["level"] == level and r["size"] == size]
            ids = {r["id"] for r in subset}
            pairs = [r for r in results if r["id"] in ids]
            report = routing.report(pairs, refs, cfg, modes=MODES)
            for k, arm in zip(MODES, "AC"):
                cost = report["stats"][k]["cost"]
                hits = report["gates"]["group"]["summary"][arm]["tp"]
                report["stats"][k].update(per_pr=cost/len(pairs), per_hit=cost/hits if hits else None)
            report["lines"] = [min(r["lines"] for r in subset), max(r["lines"] for r in subset)]
            summary[f"{level}-{size}"] = report
    return summary


class ScaleBudget(experiment.Budget):
    """Keep a failed call's reservation and replay one explicitly inspected incomplete output."""
    def __init__(self, root, limits, policy, offline):
        path = root / "incomplete.json"
        self.incomplete = experiment.read(path) if path.is_file() else None
        if self.incomplete:
            name = self.incomplete["name"]
            require(Path(name).name == name and name.endswith(".json"), "Invalid reservation")
            record = experiment.read(root / "ledger" / name)
            require("answer" not in record and record == self.incomplete["reservation"],
                    "Only an unchanged incomplete reservation may be retried")
            limits = dict(limits, max_calls=limits["max_calls"] + 1)
            require(limits["max_calls"] <= policy["max_calls"], "No retry budget")
        super().__init__(root / "ledger", limits, offline=offline)

    def call(self, name, instructions, payload, model):
        if self.incomplete and name + ".json" == self.incomplete["name"]:
            require(digest(service.encode([instructions, payload, model])) ==
                    self.incomplete["reservation"]["fingerprint"], "Retry input changed")
            name = "retry-" + name
        return super().call(name, instructions, payload, model)


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target="code")
    trial.verify_only = not (prepare or live)
    versions, old = independent.frozen_versions(trial)
    rows, chunks = panel(trial)
    policy = trial.policy["replication"]
    repeats = policy["initial_runs"]
    calls = repeats * sum(1 + sum(map(len, splits.values())) for splits in chunks.values())
    require(calls <= policy["max_calls"], "Replication call budget exceeded")
    limits = dict(max_calls=calls, max_usd=policy["max_usd"])
    trial.freeze("protocol.json", dict(source=fingerprint(old), version=fingerprint(versions["A"]),
                                      sample=routing.SAMPLE, plan=fingerprint(chunks), runs=repeats,
                                      limits=limits))
    print("Panel", len(rows), "runs", repeats, limits, flush=True)
    if prepare:
        return
    trial.budget = ScaleBudget(root, limits, policy, offline=not live)
    results = []
    for j in range(1, repeats+1):
        order = sorted(enumerate(rows), key=lambda p: fingerprint([j, p[1]["id"]]))
        def one(pair):
            index, row = pair
            return routing.evaluate(trial, versions["A"], row, chunks[row["id"]], j, index,
                                    modes=MODES)
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(one, order))
        trial.freeze(f"round-{j}.json", batch)
        results.extend(batch)
        print("Round", j, trial.budget.usage(), flush=True)
    summary = summarize(rows, results, trial.refs, cfg)
    trial.freeze("comparison.json", summary)
    for key, report in summary.items():
        gate = report["gates"]["group"]
        print(key, gate["state"], [report["stats"][k]["per_hit"] for k in MODES])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Run billable validation")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
