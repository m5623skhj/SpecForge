"""Compare whole-PR, per-file and import-based reviews on the same frozen code PRs."""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import expanded, experiment, independent, optimization, preservation, replication, scoring
from .core import digest, load, require
from .experiment import read
from .optimization import fingerprint
from .targets import sections, validate_findings

ROOT = experiment.PILOT / "v13.3-routing"
SAMPLE = "cea57416a0cfdf7918bb4b15872b4209ba637fd3f5905e583dd585cabb5fb2bb"
MODES = ("batch", "file", "group")


def partitions(text):
    """The synthetic PRs contain three new top-level Python modules and one local import."""
    parts = list(sections(text))
    require(len(parts) == 3 and "".join(s for _, s in parts) == text, "Expected three complete files")
    names = {Path(path).stem: j for j, (path, _) in enumerate(parts)}
    require(len(names) == len(parts), "Ambiguous module")
    edges = []
    for j, (_, section) in enumerate(parts):
        source = "\n".join(s[1:] for s in section.splitlines() if s.startswith("+") and not s.startswith("+++ "))
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module in names:
                edges.append({j, names[node.module]})
    require(len(edges) == 1 and len(edges[0]) == 2, "Expected one local dependency")
    linked = edges[0]
    groups = sorted([sorted(linked), sorted(set(range(3)) - linked)])
    return dict(batch=[text], file=[s for _, s in parts],
                group=["".join(parts[j][1] for j in g) for g in groups])


def panel(root, trial):
    rows = read(root / "sample.json")
    require(fingerprint(rows) == SAMPLE, "Private benchmark changed")
    replication.check_sources(trial.rows, rows)
    trial.refs, trial.oracle = {}, {}
    for r in rows:
        cid = r["id"]
        require(digest(r["text"]) == r["sha256"] and cid not in trial.refs, "Invalid PR")
        trial.oracle[cid] = r["answers"]
        trial.refs[cid] = scoring.oracle(r, r["answers"])
        validate_findings(trial.refs[cid], dict(sections(r["text"])),
                          trial.versions["code"][preservation.CATALOG])
    return rows


def combine(reviews):
    """Preserve every finding, including duplicates, and charge every sequential call."""
    require(len({r["model"] for r in reviews}) == 1, "Mixed review models")
    merged = dict(model=reviews[0]["model"], findings=[], calls=len(reviews))
    for field in ("cost", "tokens", "seconds"):
        merged[field] = sum(r[field] for r in reviews)
    missing = []
    for review in reviews:
        offset = len(merged["findings"])
        missing.extend(offset + j for j in review.get("missing_fix", []))
        merged["findings"].extend(review["findings"])
    if missing:
        merged["missing_fix"] = missing
    return merged


def evaluate(trial, version, row, chunks, run, index, *, modes=MODES):
    local = preservation.scoped(trial, row, run)
    offset = (run + index - 1) % len(modes)
    reviews, labels = {}, {}
    for j, mode in enumerate(modes[offset:] + modes[:offset]):
        pieces = []
        for n, patch in enumerate(chunks[mode]):
            # Keep identical single-file inputs in different arms independent.
            reply = experiment.review_one(dict(id=row["id"], text=patch), f"{mode}-{n}",
                                          version, local.model, local.budget, keep_incomplete=True)
            require(all(f["path"] in dict(sections(patch)) for f in reply["findings"]),
                    "Finding outside its review input")
            pieces.append(reply)
        labels[mode] = f"arm{j}"
        reviews[labels[mode]] = combine(pieces)
    graded = local.evaluate_reviews(row, reviews, labels, run, None)
    return dict(graded, run=run, group=row["group"], target="code", split="validation")


def report(results, refs, cfg, *, modes=MODES):
    gates = {}
    for mode in modes[1:]:
        paired = [dict(r, arms=dict(A=r["arms"]["batch"], C=r["arms"][mode])) for r in results]
        gates[mode] = replication.compare(paired, refs, preservation.CLUSTER, cfg)
    stats = {}
    for mode in modes:
        arms = [r["arms"][mode] for r in results]
        values = {k: sum(a["review"][k] for a in arms) for k in ("cost", "tokens", "calls", "seconds")}
        values["confirmed"] = sum(d["match"] == "false" for a in arms for d in a["decisions"])
        values["pending"] = sum(optimization.unresolved(a) for a in arms)
        for name, linked in (("contract", True), ("local", False)):
            values[name] = sum(ref["defect_id"] in r["arms"][mode]["score"]["points"]
                               for r in results for ref in refs[r["id"]]
                               if (ref["rule"] == "PROJECT-01") == linked)
        stats[mode] = values
    return dict(stats=stats, gates=gates)


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select only one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target="code")
    trial.verify_only = not (prepare or live)
    versions, old = independent.frozen_versions(trial)
    baseline = versions["A"]
    rows = panel(root, trial)
    chunks = {r["id"]: partitions(r["text"]) for r in rows}
    policy = trial.policy["replication"]
    calls = sum(1 + sum(map(len, splits.values())) for splits in chunks.values()) * old["runs"]
    limits = dict(max_calls=calls, max_usd=old["limits"]["max_usd"])
    require(all(limits[k] <= min(policy[k], trial.policy[k]) for k in limits), "Budget exceeds policy")
    trial.freeze("protocol.json", dict(source=fingerprint(old), version=fingerprint(baseline),
                                       sample=SAMPLE, plan=fingerprint(chunks), runs=old["runs"], limits=limits))
    print("PRs", len(rows), "runs", old["runs"], limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    results = []
    for j in range(1, old["runs"]+1):
        order = sorted(enumerate(rows), key=lambda p: fingerprint([j, p[1]["id"]]))
        def one(pair):
            index, row = pair
            return evaluate(trial, baseline, row, chunks[row["id"]], j, index)
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(one, order))
        trial.freeze(f"round-{j}.json", batch)
        results.extend(batch)
        print("Round", j, trial.budget.usage(), flush=True)
    summary = report(results, trial.refs, cfg)
    trial.freeze("comparison.json", summary)
    print(summary["stats"])
    for mode, gate in summary["gates"].items():
        print(mode, gate["state"], gate["failed"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Billable comparison on synthetic code PRs")
    args = parser.parse_args()
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
