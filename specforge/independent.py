"""Revalidate the fixed v13.3 clarification on a separate private paired panel."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path

from . import edit_comparison as edits, expanded, experiment, optimization, replication, scoring
from . import preservation as prior
from .core import digest, load, require
from .experiment import read
from .optimization import fingerprint
from .targets import sections

ROOT = experiment.PILOT / "v13.3-independent"
CANDIDATE = "ffbcfb372c07637ed7923084ac76ea360188b249245146ff9364eebcaf9c25c4"
SAMPLE = "86260ea0e6b69e4d78808a8e52106a5daa827e46190f2116199eb75d0ed43e5e"


def frozen_versions(trial):
    old = read(prior.ROOT / "protocol.json")
    candidate = read(edits.ROOT / "versions.json")["clarify"]
    require(fingerprint(candidate) == CANDIDATE and candidate == read(edits.ROOT / "clarify.json")["version"],
            "Not the original v13.3 clarification")
    edits.check_edit(old["base"], candidate, "clarify")
    require(trial.versions[prior.TARGET] == old["base"] and old["config"] == fingerprint(trial.cfg)
            and old["rubric"] == fingerprint(trial.prompt) and old["target"] == prior.CLUSTER
            and old["model"] == trial.model and old["judge"] == trial.judge, "Changed experiment settings")
    trial.snapshot = old["snapshot"]
    return dict(A=old["base"], C=candidate), old


def check_independence(rows, archives):
    """Exclude both reused metadata and files copied with only path or whitespace changes."""
    paths, bodies, previous = set(), set(), []
    for archive in archives:
        for meta in read(archive / "manifest.json"):
            previous.append(meta)
            if meta["target"] != prior.TARGET:
                continue
            text = (archive / "inputs" / meta["split"] / (meta["id"] + ".diff")).read_text(encoding="utf8")
            require(digest(text) == meta["sha256"], "Historical input changed")
            for path, section in sections(text):
                paths.add(path)
                bodies.add(expanded.content_key(section))
    replication.check_sources(previous, rows)
    owners = {}
    for row in rows:
        for path, section in sections(row["text"]):
            body = expanded.content_key(section)
            require(path not in paths and owners.setdefault(path, row["group"]) == row["group"],
                    "Reused source path")
            require(body and body not in bodies, "Repeated source content")
            bodies.add(body)


def panel(root, trial):
    source = read(root / "sample" / "source.json")
    require(fingerprint(source) == SAMPLE, "Independent sample changed")
    # Rebuild both inputs and labels from the pinned private source, never from review output.
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        expanded.materialize(source, folder)
        trial.oracle = read(folder / "oracle.json")
        rows = []
        for meta in read(folder / "manifest.json"):
            cid = meta["id"]
            text = (folder / "inputs" / "validation" / (cid + ".diff")).read_text(encoding="utf8")
            gold = read(folder / "gold" / "validation" / (cid + ".json"))
            rows.append(dict(meta, text=text, gold=gold))
    trial.refs = {r["id"]: scoring.oracle(r, trial.oracle[r["id"]]) for r in rows}
    pilot = experiment.PILOT
    archives = [pilot, pilot / "improvement", pilot / "replication", expanded.ROOT,
                pilot / "expanded-v1", pilot / "v10_3-final" / "sample"]
    check_independence(rows, archives)
    return rows


def report(results, refs, cfg):
    counts = {}
    for arm in replication.ARMS:
        false = [item["rule"] for r in results for a in [r["arms"][arm]]
                 for item, d in zip(a["review"]["findings"], a["decisions"], strict=True)
                 if d["match"] == "false"]
        counts[arm] = dict(confirmed=len(false), target=false.count(prior.RULE))
    return dict(gate=replication.compare(results, refs, prior.CLUSTER, cfg), counts=counts,
                clean=prior.clean_movement(results, refs),
                target=edits.retention(results, refs, "C", prior.RULE),
                total=edits.retention(results, refs, "C"))


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select only one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.verify_only = not (prepare or live)
    versions, old = frozen_versions(trial)
    rows = panel(root, trial)
    policy = trial.policy["replication"]
    limits = dict(max_calls=len(rows)*old["runs"]*3, max_usd=old["limits"]["max_usd"])
    require(all(limits[k] <= min(policy[k], trial.policy[k]) for k in limits), "Budget exceeds policy")
    trial.freeze("protocol.json", dict(source=fingerprint(old), versions=versions, panel=fingerprint(rows),
                                       oracle=fingerprint(trial.oracle), runs=old["runs"], limits=limits))
    print("Independent PRs", len(rows), "rounds", old["runs"], limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    results = []
    for i in range(1, old["runs"]+1):
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(lambda r: prior.paired(trial, versions, r, i), rows))
        trial.freeze(f"round-{i}.json", batch)
        results.extend(batch)
        print("Round", i, "usage", trial.budget.usage(), flush=True)
    summary = report(results, trial.refs, cfg)
    trial.freeze("comparison.json", summary)
    print(summary["gate"]["state"], summary["gate"]["failed"], summary["counts"], summary["target"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Billable paired reviews and blind grading")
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
