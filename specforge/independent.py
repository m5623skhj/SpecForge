"""Revalidate frozen code reviewers on separate private paired panels."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path

from . import code_diagnostics, edit_comparison as edits, expanded, experiment, optimization, replication, scoring
from . import preservation as prior
from .core import digest, load, require
from .experiment import read
from .optimization import fingerprint
from .targets import sections

ROOT = experiment.PILOT / "v13.3-independent"
CANDIDATE = "ffbcfb372c07637ed7923084ac76ea360188b249245146ff9364eebcaf9c25c4"
SAMPLE = "86260ea0e6b69e4d78808a8e52106a5daa827e46190f2116199eb75d0ed43e5e"
EVIDENCE_ROOT = experiment.PILOT / "v13.7-independent"
EVIDENCE_SAMPLE = "d3b79f6b3378c19b61c9654713831ade28311416d0fc7e97d5c93421ad35a292"
FIFTY_ROOT = experiment.PILOT / "v13.7-fifty"
EXTENSION = "fe9ab905926fe204c5114d64372259feb2d118b2a260f9e70f41a9aca56136ec"
REVIEWERS = ("9752bef78a8e2b6ad2e1e0ea89b798a5d29d2e7b53fb136c9bece488c5f43c53",
             "1426a76ce0702f43dd6fc4690901f268d7269e69bfd129a5bc806247be208057")


def frozen_versions(trial, *, evidence=False):
    old = read(prior.ROOT / "protocol.json")
    if evidence:
        previous = read(code_diagnostics.ROOT / "protocol.json")
        current = read(code_diagnostics.EVIDENCE_ROOT / "protocol.json")
        require(current["source"] == fingerprint(previous) and
                (fingerprint(previous["version"]), fingerprint(current["version"])) == REVIEWERS,
                "Expected frozen v13.6 and v13.7 reviewers")
        versions = dict(A=previous["version"], C=current["version"])
    else:
        candidate = read(edits.ROOT / "versions.json")["clarify"]
        require(fingerprint(candidate) == CANDIDATE and candidate == read(edits.ROOT / "clarify.json")["version"],
                "Not the original v13.3 clarification")
        edits.check_edit(old["base"], candidate, "clarify")
        versions = dict(A=old["base"], C=candidate)
    require(trial.versions[prior.TARGET] == old["base"] and old["config"] == fingerprint(trial.cfg)
            and old["rubric"] == fingerprint(trial.prompt) and old["target"] == prior.CLUSTER
            and old["model"] == trial.model and old["judge"] == trial.judge, "Changed experiment settings")
    trial.snapshot = old["snapshot"]
    return versions, old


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


def panel(root, trial, *, evidence=False, fifty=False):
    source = read(root / "sample" / "source.json")
    if fifty:
        require(evidence and fingerprint(source) == EXTENSION, "Changed extension sample")
        extra = source
        source = read(EVIDENCE_ROOT / "sample" / "source.json")
    require(fingerprint(source) == (EVIDENCE_SAMPLE if evidence else SAMPLE), "Independent sample changed")
    if fifty:
        source = source + extra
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
    if evidence:
        archives.append(ROOT / "sample")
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


def extension_rows(rows, saved, runs):
    """Only complete control pairs can be reused. Never bill for a missing historical case."""
    previous = {r["id"] for r in saved}
    require(len(previous) == 20 and len(rows) == 100 and len(saved) == len(previous)*runs
            and {(r["id"], r["run"]) for r in saved} ==
            {(cid, i) for cid in previous for i in range(1, runs+1)}, "Incomplete historical results")
    new = [r for r in rows if r["id"] not in previous]
    require(len(new) == 80, "Changed historical panel")
    replication.check_sources([r for r in rows if r["id"] in previous], new)
    return new


def run(root, cfg, *, prepare=False, live=False, evidence=False, fifty=False):
    require(not (prepare and live), "Select only one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.verify_only = not (prepare or live)
    versions, old = frozen_versions(trial, evidence=evidence or fifty)
    rows = panel(root, trial, evidence=evidence or fifty, fifty=fifty)
    policy = trial.policy["replication"]
    saved = []
    if fifty:
        # Rebuild the first ten groups from the original ledgers, strictly offline.
        saved = run(EVIDENCE_ROOT, cfg, evidence=True)
        rows = extension_rows(rows, saved, old["runs"])
        limits = dict(max_calls=len(rows)*old["runs"]*3, max_usd=policy["max_usd"])
        require(limits["max_calls"] <= policy["max_calls"], "Replication call budget exceeded")
        trial.freeze("history.json", dict(results=fingerprint(saved), sample=EVIDENCE_SAMPLE))
    else:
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
    if fifty:
        trial.freeze("extension.json", report(results, trial.refs, cfg))
        results = saved + results
    summary = report(results, trial.refs, cfg)
    trial.freeze("comparison.json", summary)
    print(summary["gate"]["state"], summary["gate"]["failed"], summary["counts"], summary["target"])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sample = parser.add_mutually_exclusive_group()
    sample.add_argument("--evidence", action="store_true", help="Compare frozen v13.6 and v13.7")
    sample.add_argument("--fifty", action="store_true", help="Reuse ten groups and evaluate forty more")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Billable paired reviews and blind grading")
    args = parser.parse_args()
    root = FIFTY_ROOT if args.fifty else EVIDENCE_ROOT if args.evidence else ROOT
    root.mkdir(parents=True, exist_ok=True)
    lock = root / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(root, load(), **vars(args))
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
