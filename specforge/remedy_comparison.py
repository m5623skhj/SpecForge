"""Paired fix-only experiment on frozen evidence reviews. Offline by default."""
import argparse
import os
from concurrent.futures import ThreadPoolExecutor

from . import control_comparison as controls, experiment, gate_controls as gc, replication as rep
from . import scoring, service
from .core import REVIEWERS, require
from .experiment import read, write
from .optimization import fingerprint, unresolved

OUTPUT = gc.OUTPUT.with_name("remedy-comparison")
OBJECTIVE = dict(kind="remedy", rule=None)
JUDGE = """
For this fix-only comparison the detection phase is complete. Each finding has an
assigned_defect. Use that exact defect ID and evaluate only its proposed fix.
Keep the facts schema including a literal quote and supported cause/effect.
Examine every alternative, even when a better option is also present. Do not
transfer text or credit between findings. The reference never supplies a missing fix.
"""


def propose(row, review, run, prompt, model, budget):
    """Generate for every finding, even false positives. No reference or old fix is sent."""
    findings = []
    result = dict(review, findings=findings)
    for i, item in enumerate(review["findings"]):
        payload = dict(target=row["target"], diff=row["text"],
                       finding={k: item[k] for k in ("path", "line", "rule", "severity", "condition", "evidence")})
        answer, stats = budget.call(f"fix-{row['id']}-{run}-{i}", prompt, payload, model)
        require(stats["model"] == review["model"], "Generator snapshot differs from detector")
        require(isinstance(answer, dict) and set(answer) == {"fix"} and
                isinstance(answer["fix"], str) and answer["fix"].strip(), "Expected one fix only")
        findings.append(dict(item, fix=answer["fix"].strip()))
        for field in ("cost", "seconds", "tokens"):
            result[field] += stats[field]
    return result


def judge_pair(trial, row, run, source, candidate):
    """Blind the two fixes to the judge. Reuse only the remedy portion of each decision."""
    refs = trial.trial.refs[row["id"]]
    original = source["review"]
    for old, new in zip(original["findings"], candidate["findings"], strict=True):
        require(new == dict(old, fix=new["fix"]), "Only the fix field may change")
    indices = [i for i, d in enumerate(source["decisions"]) if d["match"].startswith("g")]
    versions = {"A": original, "C": candidate}
    subset = {arm: dict(findings=[v["findings"][i] for i in indices]) for arm, v in versions.items()}
    payload, lookup = scoring.blind(row, refs, subset, [], run=run)
    for finding, (_, k) in zip(payload["findings"], lookup, strict=True):
        finding["assigned_defect"] = source["decisions"][indices[k]]["match"]
    labels = trial.adjudicate(payload, lookup, row["id"], run) if lookup else {}
    result = {}
    for arm, review in versions.items():
        decisions = list(source["decisions"])
        for k, i in enumerate(indices):
            previous = decisions[i]
            label = labels.get((arm, k))
            if not label or label["match"] != previous["match"]:
                # Disputes are visible and block promotion, never silently restore an old score.
                remedy = dict(fix=0, remedy_flags=["uncertain"], alternatives=[])
            else:
                remedy = {key: label[key] for key in ("fix", "remedy_flags", "alternatives")}
            decisions[i] = dict(previous, **remedy)
        old = source["score"]
        score = scoring.score(refs, review["findings"], decisions, trial.cfg["scoring"]["weights"],
                              frozen_points=old["points"])
        require(all(old[k] == score[k] for k in ("tp", "fp", "fn", "missed", "false_p1")),
                "Detection changed during remedy evaluation")
        score.update(cost=review["cost"], seconds=review["seconds"])
        result[arm] = dict(review=review, decisions=decisions, score=score)
    return result


def prepare(live):
    trial, baseline = gc.setup()
    require(read(gc.OUTPUT / "protocol.json") == gc.protocol(trial, baseline), "Detector protocol changed")
    previous = read(controls.OUTPUT / "protocol.json")
    require(previous["source"] == trial.stamp and previous["judge"] == service.fact_prompt(),
            "Prior benchmark or judge mismatch")
    checks = read(controls.OUTPUT / "judge-checks.json")
    require(checks and all(c["passed"] for c in checks), "Judge not calibrated")
    saved = {}
    for stage in rep.STAGES:
        raw = {(r["id"], r["run"]): r["arms"]["evidence"]["review"]
               for r in read(gc.OUTPUT / f"{stage}-details.json")}
        for r in read(controls.OUTPUT / f"{stage}-details.json"):
            key = r["id"], r["run"]
            source = r["arms"]["evidence"]
            require(key not in saved and raw[key] == source["review"] and not unresolved(source)
                    and source["review"]["model"] == trial.trial.snapshot, "Invalid source detection")
            saved[key] = source
    require(set(saved) == {(r["id"], i) for r in trial.rows for i in range(1, trial.policy["max_runs"]+1)},
            "Missing or unexpected source review")
    trial.root = trial.trial.root = OUTPUT
    # This follow-up shares the comparison budget, including unfinished reservations.
    prior = read(controls.OUTPUT / "results.json")
    limits = {f"max_{k}": trial.policy[f"max_{k}"] - prior[k] for k in ("calls", "usd")}
    trial.budget = trial.trial.budget = experiment.Budget(OUTPUT / "ledger", limits, offline=not live)
    prompt = service.skill("review-remedy")
    trial.trial.prompt = service.fact_prompt() + JUDGE
    trial.trial.freeze("protocol.json", dict(source=trial.stamp, saved=fingerprint(list(saved.items())),
                                            generator=prompt, judge=trial.trial.prompt, objective=OBJECTIVE))
    return trial, saved, prompt


def compare(trial, rows, stage):
    report = rep.compare(rows, trial.trial.refs, OBJECTIVE, trial.cfg, stage == "regression")
    counts = dict(improved=0, unchanged=0, worse=0)
    risk = dict(A=0, C=0)
    for row in rows:
        old, new = (row["arms"][arm]["score"] for arm in "AC")
        for point in old["points"].values():
            index = point["index"]
            a, c = (row["arms"][arm]["decisions"][index]["fix"] for arm in "AC")
            counts["improved" if c > a else "worse" if c < a else "unchanged"] += 1
        for arm in "AC":
            risk[arm] += bool(row["arms"][arm]["score"]["risks"])
    return dict(report, paired_fixes=counts, risky_reviews=risk)


def run(trial, saved, prompt):
    def evaluate(job):
        row, n = job
        source = saved[row["id"], n]
        candidate = propose(row, source["review"], n, prompt, trial.trial.model, trial.budget)
        arms = judge_pair(trial, row, n, source, candidate)
        return dict(id=row["id"], group=row["group"], run=n, target=row["target"], split=row["split"], arms=arms)

    stages = {}
    for stage in rep.STAGES:
        jobs = [(row, n) for n in range(1, trial.policy["max_runs"] + 1)
                for row in trial.rows if row["split"] == stage]
        with ThreadPoolExecutor(max_workers=trial.policy["workers"]) as pool:
            rows = list(pool.map(evaluate, jobs))
        trial.trial.freeze(f"{stage}-details.json", rows)
        stages[stage] = {t: compare(trial, [r for r in rows if r["target"] == t], stage) for t in REVIEWERS}
        print(stage, trial.budget.usage(), flush=True)
    outcomes = {t: rep.outcome_for([stages[s][t] for s in rep.STAGES]) for t in REVIEWERS}
    calls, usd = trial.budget.usage()
    write(OUTPUT / "results.json", dict(stages=stages, outcomes=outcomes, calls=calls, usd=usd))
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    lock = OUTPUT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        trial, saved, prompt = prepare(args.live)
        print("Frozen reviews", len(saved), "findings", sum(len(a["decisions"]) for a in saved.values()), flush=True)
        if args.live:
            require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
        if args.live or (OUTPUT / "results.json").exists():
            print(run(trial, saved, prompt))
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
