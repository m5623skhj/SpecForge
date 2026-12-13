"""Private calibration of the existing replication gate. No changes to production skills."""
import argparse
import os
from collections import Counter

from . import core, experiment as exp, replication as rep, scoring
from .core import REVIEWERS, load, require
from .experiment import read, write
from .optimization import ROOT, fingerprint

FIXTURES = core.ROOT / "tests/fixtures/gate-controls"
OUTPUT = ROOT.parent / "gate-controls"
PAIRS = {"positive": ("A", "evidence"), "negative": ("A", "keyword"),
         "direct": ("keyword", "evidence"), "reverse": ("evidence", "keyword")}
EXPECTED = {"positive": True, "negative": False, "direct": True, "reverse": False}
CONTROLS = ("perfect", "inverted", "wrong_fix", "zero_fix", "contract_change")


def version(target, base, kind):
    prompt = REVIEWERS[target][0]
    text = (FIXTURES / f"{target}-{kind}/SKILL.md").read_text(encoding="utf-8")
    require(f"name: {target}-{kind}\n" in text, "Control mismatch")
    return base | {prompt: text}


def paired(rows, names):
    return [dict(r, arms={k: r["arms"][name] for k, name in zip("AC", names, strict=True)}) for r in rows]


def compare_all(rows, trial, stage):
    result = {}
    for label, names in PAIRS.items():
        result[label] = {}
        for target in REVIEWERS:
            subset = [r for r in rows if r["target"] == target]
            result[label][target] = rep.compare(paired(subset, names), trial.trial.refs,
                                                 trial.clusters[target], trial.cfg, stage == "regression")
    return result


def outcome(stages):
    return {label: {t: rep.outcome_for([stages[s][label][t] for s in rep.STAGES])
                    for t in REVIEWERS} for label in stages[rep.STAGES[0]]}


def reference_output(refs, cluster, measured, mode, weights):
    """Generate scored controls locally. No reference content goes to a reviewer."""
    findings, decisions = [], []
    if mode == "inverted":
        if not refs:
            findings.append(dict(rule=cluster["rule"], severity="P2"))
            decisions.append(dict(match="false"))
    else:
        require(mode in CONTROLS, "Unknown reference control")
        flags = {"wrong_fix": ["regresses"], "contract_change": ["changes_contract", "mixed"]}
        for i, ref in enumerate(refs):
            findings.append({k: ref[k] for k in ("rule", "severity", "path", "line")})
            # Keep a correct alternative next to the contract violation to test mixed remedies.
            fix = {"perfect": 2, "contract_change": 1}.get(mode, 0)
            decisions.append(dict(match=f"g{i}", root_cause=2, impact=2, fix=fix,
                                  remedy_flags=flags.get(mode, [])))
    score = scoring.score(refs, findings, decisions, weights)
    score.update(cost=measured["cost"], seconds=measured["seconds"])
    return dict(score=score, review=dict(findings=findings), decisions=decisions)


def calibration(trial, baseline):
    """Isolate the decision rule from reviewer, judge and timing variation."""
    stages = {}
    for stage in rep.STAGES:
        rows = []
        for r in trial.rows:
            if r["split"] != stage:
                continue
            t, cid = r["target"], r["id"]
            for run in range(1, trial.policy["max_runs"]+1):
                a = baseline[cid, run]
                arms = {"A": a}
                for mode in CONTROLS:
                    arms[mode] = reference_output(trial.trial.refs[cid], trial.clusters[t], a["score"],
                                                  mode, trial.cfg["scoring"]["weights"])
                rows.append(dict(id=cid, target=t, group=r["group"], run=run, arms=arms))
        checks = {}
        for name in (*CONTROLS, "A"):
            checks[name] = {t: rep.compare(paired([r for r in rows if r["target"] == t], ("A", name)),
                                           trial.trial.refs, trial.clusters[t], trial.cfg, stage == "regression")
                            for t in REVIEWERS}
        stages[stage] = checks
    return dict(stages=stages, outcomes=outcome(stages))


def setup():
    cfg = load()
    trial = rep.Replication(rep.DATA, ROOT, cfg)
    require(read(rep.DATA / "protocol.json")["digest"] == trial.stamp, "Reference protocol changed")
    baseline = {}
    for stage in rep.STAGES:
        entries = read(rep.DATA / f"{stage}-details.json")
        for r in entries:
            key = r["id"], r["run"]
            require(key not in baseline and r["split"] == stage, "Invalid baseline data")
            baseline[key] = r["arms"]["A"]
    n = trial.policy["max_runs"]
    require(set(baseline) == {(r["id"], i) for r in trial.rows for i in range(1, n+1)},
            "Controls need a complete prior reference for every repetition")
    trial.versions = {t: {name: version(t, vs["A"], name) for name in ("evidence", "keyword")}
                      for t, vs in trial.versions.items()}
    trial.root = trial.trial.root = OUTPUT
    trial.budget = trial.trial.budget = exp.Budget(OUTPUT / "ledger", trial.policy)
    return trial, baseline


def protocol(trial, baseline):
    return dict(source=trial.stamp, controls=trial.versions, settings=trial.policy,
                baseline=fingerprint(list(baseline.items())), expected_pass=EXPECTED)


def reassess(trial, baseline, checks):
    """Reapply the current decision rules without replacing any original experiment evidence."""
    require(read(OUTPUT / "protocol.json") == protocol(trial, baseline), "Control protocol changed")
    old = read(OUTPUT / "results.json")
    stages = {}
    for stage in rep.STAGES:
        rows = read(OUTPUT / f"{stage}-details.json")
        expected = {(x["id"], run): (x["target"], x["group"]) for x in trial.rows
                    if x["split"] == stage for run in range(1, trial.policy["max_runs"]+1)}
        require(len(rows) == len(expected) and
                {(x["id"], x["run"]): (x["target"], x["group"]) for x in rows} == expected,
                "Missing or mismatched control samples")
        require(all(x["split"] == stage and x["arms"]["A"] == baseline[x["id"], x["run"]] for x in rows),
                "Control baseline changed")
        stages[stage] = compare_all(rows, trial, stage)
        for label, targets in stages[stage].items():
            for target, report in targets.items():
                require(report["summary"] == old["stages"][stage][label][target]["summary"],
                        "Measurement changed during offline reassessment")
    return dict(before=old["outcomes"], after=outcome(stages), stages=stages,
                quality=trial.cfg["scoring"]["quality"], calibration=checks, calls=0, usd=0)


def run(trial, baseline):
    trial.trial.freeze("protocol.json", protocol(trial, baseline))
    stages = {}
    for stage in rep.STAGES:
        rows = [r for r in trial.rows if r["split"] == stage]
        samples = trial.batch(rows, range(1, trial.policy["max_runs"]+1))
        for r in samples:
            r["arms"]["A"] = baseline[r["id"], r["run"]]
        trial.trial.freeze(f"{stage}-details.json", samples)
        stages[stage] = compare_all(samples, trial, stage)
        write(OUTPUT / f"{stage}.json", stages[stage])
        print(stage, trial.budget.usage(), flush=True)
    calls, usd = trial.budget.usage()
    result = dict(stages=stages, outcomes=outcome(stages), calls=calls, usd=usd)
    write(OUTPUT / "results.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Run billable control reviews")
    mode.add_argument("--reassess", action="store_true", help="Compare gates using saved responses offline")
    args = parser.parse_args()
    trial, baseline = setup()
    print(Counter(r["split"] for r in trial.rows), len(baseline), trial.policy)
    checks = calibration(trial, baseline)
    print("Offline controls", checks["outcomes"])
    if args.reassess:
        report = reassess(trial, baseline, checks)
        write(OUTPUT / "reassessment.json", report)
        print("Reassessed", report["after"])
        return
    write(OUTPUT / "calibration.json", checks)
    if args.live:
        require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
        lock = OUTPUT / "run.lock"
        lock.touch(exist_ok=False)
        try:
            print(run(trial, baseline)["outcomes"])
        finally:
            lock.unlink()


if __name__ == "__main__":
    main()
