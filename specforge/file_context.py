"""Paired v13.3 file-context experiment. Offline replay unless --live is explicit."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from . import expanded, experiment, independent, optimization, preservation, replication
from .core import digest, load, require
from .experiment import read
from .optimization import fingerprint
from .targets import sections

ROOT = experiment.PILOT / "v13.3-context"


def variants(bad, good, refs, forbidden):
    """Keep original defect IDs and reference order even when diff order is reversed."""
    parts = dict(sections(bad["text"]))
    clean = dict(sections(good["text"]))
    paths = list(parts)
    require(len(paths) == 2 and paths == list(clean) == [ref["path"] for ref in refs]
            and bad["group"] == good["group"] and len(forbidden) == 2
            and all(claim.startswith(path + "에서") for claim, path in zip(forbidden, paths))
            and "".join(parts.values()) == bad["text"] and "".join(clean.values()) == good["text"],
            "Expected two matched files and path-aligned references")

    def make(kind, text, expected, excluded=()):
        sha = digest(text)
        row = dict(id="X" + sha[:16], target="code", split="validation", group=bad["group"],
                   text=text, sha256=sha, kind=kind)
        present = [p for p, _ in sections(text)]
        require(len(set(present)) == len(present) == len(expected) + len(excluded)
                and {ref["path"] for ref in expected} <= set(present), "Invalid file projection")
        return row, expected, dict(forbidden_claims=list(excluded))

    yield make("original", bad["text"], refs)
    yield make("reverse", "".join(parts[p] for p in reversed(paths)), refs)
    yield make("clean", good["text"], [], forbidden)
    for j, ref in enumerate(refs):
        text = parts[ref["path"]]
        yield make("solo", text, [ref])
        if ref["rule"] == "PROJECT-01":
            yield make("mixed", clean[paths[1-j]] + text, [ref], [forbidden[1-j]])


def prepare_panel(trial, old):
    first = [r for r in trial.rows if r["split"] == "validation"]
    extra = SimpleNamespace()
    second = independent.panel(independent.ROOT, extra)
    prior = read(independent.ROOT / "protocol.json")
    require(fingerprint(first) == old["panel"] and fingerprint(second) == prior["panel"]
            and fingerprint(extra.oracle) == prior["oracle"], "Original benchmark changed")
    sources, refs, oracle = defaultdict(list), {}, {}
    for batch, source in ((first, trial), (second, extra)):
        for row in batch:
            if len(list(sections(row["text"]))) == 2:
                sources[row["group"]].append(row)
                refs[row["id"]] = source.refs[row["id"]]
                oracle[row["id"]] = source.oracle[row["id"]]
    rows, trial.refs, trial.oracle = [], {}, {}
    for pair in sources.values():
        good, bad = sorted(pair, key=lambda r: len(refs[r["id"]]))
        require(not refs[good["id"]], "Missing matched clean input")
        for row, expected, supp in variants(bad, good, refs[bad["id"]], oracle[good["id"]]["forbidden_claims"]):
            cid = row["id"]
            require(cid not in trial.refs, "Duplicate input")
            trial.refs[cid], trial.oracle[cid] = expected, supp
            rows.append(row)
    require(rows, "Missing multi-file groups")
    return rows


def context_table(rows, results, refs):
    """Match each finding to the same source defect across conditions and repetitions."""
    plan = {r["id"]: r for r in rows}
    cells = defaultdict(dict)
    for result in results:
        row = plan[result["id"]]
        paths = [p for p, _ in sections(row["text"])]
        for ref in refs[row["id"]]:
            kind = row["kind"]
            if kind in ("original", "reverse"):
                kind = ("first", "last")[paths.index(ref["path"])]
            key = (row["group"], ref["defect_id"], ref["rule"], result["run"])
            require(kind not in cells[key], "Repeated comparison cell")
            cells[key][kind] = {k: ref["defect_id"] in result["arms"][k]["score"]["points"]
                                for k in replication.ARMS}
    observations = []
    for (group, defect, rule, run), hits in sorted(cells.items()):
        expected = {"solo", "first", "last"}
        if rule == "PROJECT-01":
            expected.add("mixed")
        require(set(hits) == expected, "Missing comparison cell")
        observations.append(dict(group=group, defect=defect, rule=rule, run=run, hits=hits))
    return observations


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select only one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=preservation.TARGET)
    trial.verify_only = not (prepare or live)
    versions, old = independent.frozen_versions(trial)
    rows = prepare_panel(trial, old)
    policy = trial.policy["replication"]
    limits = dict(max_calls=len(rows)*old["runs"]*3, max_usd=old["limits"]["max_usd"])
    require(all(limits[k] <= min(policy[k], trial.policy[k]) for k in limits), "Budget exceeds policy")
    trial.freeze("protocol.json", dict(source=fingerprint(old), versions=versions, panel=fingerprint(rows),
                                       refs=fingerprint(trial.refs), oracle=fingerprint(trial.oracle),
                                       runs=old["runs"], limits=limits))
    print("Contexts", len(rows), "rounds", old["runs"], limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    results = []
    for run_id in range(1, old["runs"]+1):
        order = sorted(rows, key=lambda r: fingerprint([run_id, r["id"]]))
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(lambda row: preservation.paired(trial, versions, row, run_id), order))
        trial.freeze(f"round-{run_id}.json", batch)
        results.extend(batch)
        print("Round", run_id, "usage", trial.budget.usage(), flush=True)
    # Only the original, matched clean/defective PRs enter the unchanged gate.
    original = {r["id"] for r in rows if r["kind"] in ("original", "clean")}
    gate = replication.compare([r for r in results if r["id"] in original], trial.refs, preservation.CLUSTER, cfg)
    cells = context_table(rows, results, trial.refs)
    trial.freeze("comparison.json", dict(gate=gate, observations=cells))
    print("Original gate", gate["state"], gate["failed"], "pending", len(gate["pending"]))
    for k in replication.ARMS:
        print(k, {s: sum(r["hits"][s][k] for r in cells if s in r["hits"])
                  for s in ("solo", "first", "last", "mixed")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Run billable reviews and blind grading")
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
