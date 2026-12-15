"""Training-only boundary comparisons against frozen reviewers, offline by default."""
import argparse
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import adaptive, boundaries, expanded, experiment as exp, optimization as opt, scoring, service
from .core import REVIEWERS, load, require
from .experiment import read
from .optimization import fingerprint

TARGET = "specification"


def controls(cfg, run, strategy):
    """Recreate v10, verifying each saved review against the exact original request."""
    folder = expanded.ROOT / "runs" / TARGET / run
    require(read(folder / "search-config.json")["version"] == "v10" and
            (folder / "results.json").exists() and not (folder / "run.lock").exists(), "Expected completed v10 run")
    trial = opt.Trial(expanded.ROOT, cfg, output=folder, expanded_target=TARGET)
    trial.budget.offline = trial.verify_only = True
    _, baseline = trial.training_evidence(True, inspect_only=True)
    plan = read(folder / "prepared.json")[TARGET]
    option = read(folder / "proposals.json")["options"][TARGET][strategy]
    require(option["accepted"], "Parent was rejected")
    parent = trial.candidate_skill(trial.versions[TARGET], plan["cluster"]["rule"], option["replacement"])
    require(all((folder / "proposals" / strategy / k).read_text(encoding="utf-8") == v
                for k, v in parent.items()), "Frozen v10 skill changed")
    rows = [r for r in trial.rows if r["split"] == "training"]
    panel = set(opt.training_panel(plan, trial.policy))
    extra = opt.copy(trial)
    folder = exp.PILOT / run / "ledger"
    require(folder.is_dir(), "Missing supplementary v10 review ledger")
    extra.budget = exp.Budget(folder, trial.policy, offline=True)
    saved = {}
    for row in rows:
        cid = row["id"]
        source = trial if cid in panel else extra
        saved[cid] = {"A": baseline[cid]["review"], "v10": source.reviewer(row, parent)}
        require(all(v["model"] == trial.snapshot for v in saved[cid].values()), "Model snapshot changed")
    return trial, rows, parent, saved, plan


def paired(rows, refs, reviews):
    """Unjudged path/ID contrasts complement, but never replace, the semantic scores."""
    clean = {r["group"]: r["id"] for r in rows if not refs[r["id"]]}
    counts = Counter()
    for row in rows:
        for ref in refs[row["id"]]:
            if ref["rule"] != boundaries.RULE:
                continue
            def flagged(cid):
                return any(f["rule"] == boundaries.RULE and f["path"] == ref["path"]
                           for f in reviews[cid]["findings"])
            good, bad = flagged(clean[row["group"]]), flagged(row["id"])
            counts.update(total=1, clean_flag=int(good), defect_flag=int(bad), separated=int(bad and not good))
    return dict(counts)


def semantic_pairs(rows, refs, items, arm):
    """Diagnose cross-rule false alarms separately from the unchanged selection gates."""
    clean = {r["group"]: r["id"] for r in rows if not refs[r["id"]]}
    results = {x["id"]: x["arms"][arm] for x in items}
    counts = Counter()
    for row in rows:
        for i, ref in enumerate(refs[row["id"]]):
            if ref["rule"] != boundaries.RULE:
                continue
            good = results[clean[row["group"]]]["review"]["findings"]
            bad = results[row["id"]]
            silent = not any(f["path"] == ref["path"] for f in good)
            hit = any(f["rule"] == boundaries.RULE and f["path"] == ref["path"] and d["match"] == f"g{i}"
                      for f, d in zip(bad["review"]["findings"], bad["decisions"], strict=True))
            counts.update(total=1, clean_silent=int(silent), confirmed_hits=int(hit), separated=int(hit and silent))
    return dict(counts)


def summarize(rows, refs, items, arm):
    stats = scoring.summarize(opt.scored_cases(items, [arm]), arm)
    reviews = {x["id"]: x["arms"][arm]["review"] for x in items}
    false = Counter(f["rule"] for x in items for f, d in zip(
        reviews[x["id"]]["findings"], x["arms"][arm]["decisions"], strict=True) if d["match"] == "false")
    return dict(scores=stats, confirmed=sum(false.values()), false_by_rule=false,
                pairs=paired(rows, refs, reviews), detail=expanded.breakdown(rows, items, refs, arm))


def reuse_reviews(folder, source, rows, arm, version, saved, protocol):
    """Verify both the prior run and each unmodified review before joint grading."""
    require(not (folder / "run.lock").exists() and read(folder / "protocol.json") == protocol and
            read(folder / "candidate.json") == version, f"Different {arm} inputs or unfinished run")
    recorded = read(folder / "joint.json")
    previous = {x["id"]: x["arms"] for x in recorded}
    require(len(recorded) == len(saved) and previous.keys() == saved.keys(), f"Different {arm} cases")
    replay = opt.copy(source)
    replay.budget = exp.Budget(folder / "ledger", protocol["limits"], offline=True)
    for row in rows:
        cid = row["id"]
        review = replay.reviewer(row, version)
        require(review["model"] == source.snapshot and review == previous[cid][arm]["review"] and
                all(previous[cid][k]["review"] == v for k, v in saved[cid].items()), "Prior review mismatch")
        saved[cid][arm] = review


def compare(cfg, run, strategy, out, mode, assign_from=None, project_from=None):
    require(not project_from or assign_from, "v11.2 needs the frozen v11 and v11.1 runs")
    source, rows, parent, saved, original = controls(cfg, run, strategy)
    cluster = next((c for c in original["ranking"] if c["rule"] == boundaries.RULE
                    and c["kind"] == "false_positive" and c["ready"]), None)
    require(cluster, "No eligible repeated boundary error")
    plan = opt.make_plan(cluster, original["examples"], original["ranking"])
    plan["controls"]["regression"] = adaptive.regression_cases(
        plan["examples"], opt.training_panel(plan, source.policy), read(source.root / "failure-history.json")[TARGET])
    baseline = {cid: v["v10"] for cid, v in saved.items()}
    # Keep both sides of any reserved or unresolved pair out of validator selection.
    reserved = set(plan["controls"]["regression"]) | set(original["controls"].get("regression", []))
    excluded = {r["group"] for r in rows if r["id"] in reserved or r["id"] not in plan["examples"]}
    checks = boundaries.fit([r for r in rows if r["group"] not in excluded], source.refs, baseline)
    version = boundaries.candidate(parent, checks)
    versions = dict(A=source.versions[TARGET], v10=parent, v11=version)
    ids = {k: fingerprint(v) for k, v in versions.items()}
    require(len(set(ids.values())) == 3, "Identical control and candidate")
    inputs = [service.review_payload(version, row["text"]) for row in rows]
    trial = opt.copy(source)
    trial.root, trial.verify_only = out, mode != "prepare"
    limits = dict(max_calls=min(2 * len(rows), trial.policy["max_calls"]), max_usd=trial.policy["max_usd"])
    protocol = dict(stamp=trial.stamp, versions=ids, model=trial.model, judge=trial.judge,
                    snapshot=trial.snapshot, rubric=fingerprint(trial.prompt), limits=limits,
                    controls=fingerprint(saved), panel=fingerprint(plan), inputs=fingerprint(inputs))
    arm = "v11"
    requests, changed = [], set()
    for prior, next_arm in ((assign_from, "v11.1"), (project_from, "v11.2")):
        if not prior:
            break
        reuse_reviews(prior, source, rows, arm, version, saved, protocol)
        arm = next_arm
        version = boundaries.candidate(version, checks, assign=True, project=arm == "v11.2")
        versions[arm] = version
        ids[arm] = fingerprint(version)
        previous = requests
        requests = [service.review_request(version, row["text"], trial.model) for row in rows]
        if arm == "v11.2":
            for row, before, after in zip(rows, previous, requests, strict=True):
                if before != after:
                    changed.add(row["id"])
        protocol.update(versions=ids, controls=fingerprint(saved), inputs=fingerprint([vars(r) for r in requests]))
        print(arm, "delegated PRs", sum("numeric_scope" in r.payload for r in requests),
              "numeric findings", sum(len(r.numeric) for r in requests))
    trial.freeze("protocol.json", protocol)
    trial.freeze("candidate.json", version)
    print("Enabled checks", checks, "training PRs", len(rows), "panel", len(opt.training_panel(plan, trial.policy)),
          "v10", paired(rows, trial.refs, baseline), "limits", limits, flush=True)
    if mode == "prepare":
        return
    trial.budget = exp.Budget(out / "ledger", limits, offline=mode != "live")
    if mode == "live":
        require(not (out / "joint.json").exists(), "Completed run, use offline replay")

    def evaluate(row):
        reviews = {ids[k]: v for k, v in saved[row["id"]].items()}
        reviews[ids[arm]] = trial.reviewer(row, version)
        return trial.evaluate_reviews(row, reviews, ids, None, None)

    with ThreadPoolExecutor(max_workers=trial.policy["replication"]["workers"]) as pool:
        items = list(pool.map(evaluate, rows))
    require(all(x["arms"][k]["review"] == v for x in items for k, v in saved[x["id"]].items()),
            "Stored controls changed")
    trial.verify_only = mode != "live"
    trial.freeze("joint.json", items)
    report = {k: summarize(rows, trial.refs, items, k) for k in versions}
    trial.freeze("summary.json", report)
    trial.freeze("panel.json", plan)
    print("Calls and estimated USD", trial.budget.usage())
    for k, v in report.items():
        print(k, v["pairs"], "confirmed", v["confirmed"], "F1", v["scores"]["f1"])
        if assign_from:
            print(k, "including other rules on the clean path", semantic_pairs(rows, trial.refs, items, k))
    if project_from:
        # Distinguish input changes from variation on identical repeat requests.
        for projected, label in [(True, "semantic input"), (False, "unchanged input")]:
            subset = [x for x in items if (x["id"] in changed) == projected]
            if not subset:
                continue
            for k in ("v11.1", "v11.2"):
                stats = scoring.summarize(opt.scored_cases(subset, [k]), k)
                print(label, len(subset), k, {name: stats[name] for name in ("tp", "fp", "fn", "f1")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-run", default="v10-measure")
    parser.add_argument("--strategy", default="minimal")
    parser.add_argument("--run-name", default="v11-measure")
    parser.add_argument("--assign-from", help="Delegate numeric checks and reuse this completed v11 run")
    parser.add_argument("--project-from", help="Separate semantic input and reuse this completed v11.1 run")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Verify inputs and freeze the v11 candidate offline")
    mode.add_argument("--live", action="store_true", help="Review original PRs and jointly grade all arms (billable)")
    args = parser.parse_args()
    for name in (args.parent_run, args.strategy, args.run_name):
        require(re.fullmatch(r"[A-Za-z0-9_-]+", name), "Invalid run or strategy name")
    require(args.run_name != args.parent_run, "Use a separate output folder")
    prior = None
    if args.assign_from is not None:
        require(re.fullmatch(r"[A-Za-z0-9_-]+", args.assign_from) and
                args.assign_from not in (args.run_name, args.parent_run), "Choose separate v10, v11 and v11.1 runs")
        prior = exp.PILOT / args.assign_from
    projected = None
    if args.project_from is not None:
        require(prior and re.fullmatch(r"[A-Za-z0-9_-]+", args.project_from) and
                args.project_from not in (args.run_name, args.parent_run, args.assign_from),
                "Use --assign-from and separate folders for v11.1 and v11.2")
        projected = exp.PILOT / args.project_from
    out = exp.PILOT / args.run_name
    out.mkdir(parents=True, exist_ok=True)
    lock = out / "run.lock"
    lock.touch(exist_ok=False)
    try:
        compare(load(), args.parent_run, args.strategy, out,
                "prepare" if args.prepare else "live" if args.live else "replay", prior, projected)
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
