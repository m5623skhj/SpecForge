"""Repeat the positive control with a shared blind judge and immutable historical reviews."""
import argparse
import os
from concurrent.futures import ThreadPoolExecutor

from . import experiment, gate_controls as gc, replication as rep, service
from .core import REVIEWERS, require
from .experiment import read, write
from .optimization import fingerprint

OUTPUT = gc.OUTPUT.with_name("gate-controls-v2")
PAIRS = {"before": ["A", "evidence"], "after": ["A", "balanced"],
         "change": ["evidence", "balanced"]}


def prepare(live=False):
    trial, baseline = gc.setup()
    replay = gc.reassess(trial, baseline, gc.calibration(trial, baseline))
    saved = {(r["id"], r["run"]): r["arms"] for stage in rep.STAGES
             for r in read(gc.OUTPUT / f"{stage}-details.json")}
    for target, versions in trial.versions.items():
        versions["balanced"] = gc.version(target, versions["evidence"], "balanced")
    trial.root = trial.trial.root = OUTPUT
    trial.budget = trial.trial.budget = experiment.Budget(OUTPUT / "ledger", trial.policy, offline=not live)
    trial.trial.prompt = service.fact_prompt()
    prior = gc.OUTPUT / "reassessment.json"
    if prior.exists():
        previous = read(prior)
        for stage in rep.STAGES:
            for t in REVIEWERS:
                before = previous["stages"][stage]["positive"][t]
                require(before["summary"] == replay["stages"][stage]["positive"][t]["summary"],
                        "Historical metrics differ from the saved responses")
        replay["previous_gate"] = previous["after"]
    trial.trial.freeze("protocol.json", dict(source=trial.stamp, saved=fingerprint(list(saved.items())),
                                            versions=trial.versions, judge=trial.trial.prompt,
                                            policy=trial.policy, pairs=PAIRS))
    write(OUTPUT / "gate-replay.json", replay)
    return trial, saved


def check_judge(trial):
    """Test equivalent paraphrases and a substantive answer in both input orders."""
    tests = [
        ("수량 12개에서 3개를 출고한다. 결과가 적절하면 성공한다.", "남은 수량 9개 명시",
         ["결과를 구체적인 수치로 명시한다", "측정 가능한 결과값을 지정한다", "잔여 수량이 9개여야 한다"], [0, 0, 2]),
        ("대기 시간을 초로 측정한다. 적당히 짧으면 성공한다.", "허용 대기 시간 상한 정의",
         ["대기 시간의 최대 허용 초를 지정한다", "대기 시간 상한을 초 단위로 정한다", "기준을 명확히 한다"], [2, 2, 0])]
    checks = []
    for i, (text, expected, fixes, scores) in enumerate(tests):
        ref = dict(id="g0", path="policy.md", condition=text, root_cause="통과 조건이 주관적이다",
                   impact="합격 판정이 달라진다", expected_fix=expected, acceptable_alternatives=[])
        for reverse in (False, True):
            order = sorted(range(len(fixes)), reverse=reverse)
            findings = [dict(id=f"f{j}", path=ref["path"], condition=ref["root_cause"],
                             evidence=ref["impact"], fix=fixes[k]) for j, k in enumerate(order)]
            payload = dict(diff=text, defects=[ref], forbidden_claims=[], findings=findings)
            labels = trial.adjudicate(payload, order, f"calibration-{i}", int(reverse))
            actual = [labels[k]["fix"] if labels.get(k, {}).get("match") == "g0" and
                      not labels[k]["remedy_flags"] else None for k in range(len(fixes))]
            checks.append(dict(expected=scores, actual=actual, passed=actual == scores))
    write(OUTPUT / "judge-checks.json", checks)
    return checks


def evaluate(trial, saved, row, run):
    old = saved[row["id"], run]
    reviews = {k: old[k]["review"] for k in ("A", "evidence")}
    reviews["balanced"] = trial.trial.reviewer(row, trial.versions[row["target"]]["balanced"], run,
                                                keep_incomplete=True)
    # Use opaque IDs in the shuffle, never expose arm names or generation order to the judge.
    ids = {name: fingerprint([name, row["sha256"], run]) for name in reviews}
    unique = {ids[k]: v for k, v in reviews.items()}
    result = trial.trial.evaluate_reviews(row, unique, ids, run, trial.adjudicate)
    return dict(result, run=run, target=row["target"], group=row["group"], split=row["split"])


def compare(trial, rows, stage):
    return {label: {t: rep.compare(gc.paired([r for r in rows if r["target"] == t], pair),
                                  trial.trial.refs, trial.clusters[t], trial.cfg, stage == "regression")
                    for t in REVIEWERS} for label, pair in PAIRS.items()}


def run(trial, saved):
    checks = check_judge(trial)
    print("Judge calibration", checks, flush=True)
    require(all(c["passed"] for c in checks), "Judge consistency check failed")
    stages = {}
    for stage in rep.STAGES:
        jobs = [(row, n) for n in range(1, trial.policy["max_runs"] + 1)
                for row in trial.rows if row["split"] == stage]
        with ThreadPoolExecutor(max_workers=trial.policy["workers"]) as pool:
            rows = list(pool.map(lambda job: evaluate(trial, saved, *job), jobs))
        trial.trial.freeze(f"{stage}-details.json", rows)
        stages[stage] = compare(trial, rows, stage)
        write(OUTPUT / f"{stage}.json", stages[stage])
        print(stage, trial.budget.usage(), flush=True)
    calls, usd = trial.budget.usage()
    performance = {label: {t: v["performance"] for t, v in targets.items()}
                   for label, targets in stages["holdout"].items()}
    report = dict(stages=stages, outcomes=gc.outcome(stages), holdout_performance=performance,
                  calls=calls, usd=usd)
    write(OUTPUT / "results.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    lock = OUTPUT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        trial, saved = prepare(args.live)
        print("Saved pairs", len(saved), "Budget", trial.policy, flush=True)
        if args.live:
            require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
        if args.live or (OUTPUT / "results.json").exists():
            print(run(trial, saved)["outcomes"])
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
