"""Describe observed variation in verified expanded training baselines, offline only."""
import argparse
from collections import Counter
from pathlib import Path
from statistics import mean, stdev
from tempfile import TemporaryDirectory

from . import expanded, experiment, optimization, scoring, selection
from .core import REVIEWERS, load, require


def select_runs(trial, names=None):
    """Use the same replay checks and distinct-review identity as objective selection."""
    verified = {name: (replay.snapshot, entries) for name, replay, entries in trial.verified_runs()}
    window = trial.policy["selection"]["window_runs"]
    if names is not None:
        require(len(names) == len(set(names)) == window, "Choose window_runs distinct baseline names")
        require(set(names) <= verified.keys(), "Missing or incompatible baseline ledger")
    else:
        names = list(verified)
    require(names, "No verified training runs")
    snapshot = verified[names[-1]][0]
    seen, runs = set(), {}
    for name in reversed(names):
        model, entries = verified[name]
        stamp = optimization.fingerprint([x["arms"]["A"]["review"] for x in entries])
        if model != snapshot or stamp in seen:
            continue
        seen.add(stamp)
        runs[name] = entries
        if len(runs) == window:
            break
    require(len(runs) == window, "Need a full window of distinct reviews from the same model snapshot")
    return snapshot, dict(reversed(runs.items()))


def spread(values):
    """Never silently drop missing runs or treat an undefined score as zero."""
    if None in values:
        return None
    low, high = min(values), max(values)
    return dict(min=low, max=high, mean=mean(values), span=high-low, sample_sd=stdev(values))


def measure(trial, names=None):
    snapshot, runs = select_runs(trial, names)
    rows = [r for r in trial.rows if r["split"] == "training"]
    indexed = {name: {x["id"]: x["arms"]["A"] for x in entries} for name, entries in runs.items()}
    observations, _ = selection.observations(indexed, trial.refs, optimization.failures, optimization.unresolved)
    # Identity is local to a PR. Compare fix scores on exactly the same detected defects.
    common = set.intersection(*(
        {(cid, did) for cid, a in cases.items() for did in a["score"]["points"]}
        for cases in indexed.values()))
    metrics, breakdowns = {}, {}
    for name, entries in runs.items():
        cases = indexed[name]
        scores = scoring.summarize([dict(scores={"A": a["score"]}) for a in cases.values()], "A")
        rules = expanded.breakdown(rows, entries, trial.refs, "A")["rules"]
        false = Counter(f["rule"] for a in cases.values()
                        for f, d in zip(a["review"]["findings"], a["decisions"], strict=True)
                        if d["match"] == "false")
        fields = ("expected", "detected", "correct_rule", "correct_severity", "full_fix", "unmatched")
        breakdowns[name] = {rule: dict({field: counts[field] for field in fields}, confirmed_false=false[rule])
                            for rule, counts in rules.items()}
        fixes = []
        for cid, did in common:
            a = cases[cid]
            i = a["score"]["points"][did]["index"]
            fixes.append(50 * a["decisions"][i]["fix"])
        metrics[name] = {key: scores[key] for key in (
            "tp", "fp", "fn", "precision", "recall", "f1", "quality", "remedy_percent",
            "clean_fp", "p1_missed", "cost")}
        classified = sum(x["correct_rule"] for x in rules.values())
        severity = sum(x["correct_severity"] for x in rules.values())
        metrics[name].update(
            confirmed_false=sum(false.values()), unresolved=sum(map(optimization.unresolved, cases.values())),
            correct_rule=classified, correct_severity=severity,
            rule_accuracy=100 * classified / scores["tp"] if scores["tp"] else None,
            severity_accuracy=100 * severity / scores["tp"] if scores["tp"] else None,
            common_remedy_percent=mean(fixes) if fixes else None)
    return dict(target=trial.expanded_target, dataset=trial.stamp, model=snapshot, judge=trial.judge["name"],
                training={name: optimization.fingerprint(entries) for name, entries in runs.items()},
                cases=len(rows), groups=len({r["group"] for r in rows}), common_hits=len(common),
                changed_counts=sum(c["changed"] for c in observations.values()),
                disputed=sum(c["disputed"] for c in observations.values()),
                metrics=metrics, rules=breakdowns,
                variation={key: spread([m[key] for m in metrics.values()]) for key in next(iter(metrics.values()))})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expanded", choices=REVIEWERS, help="Limit to one domain (default: all)")
    parser.add_argument("--runs", nargs="+", help="Exact baseline names in chronological order")
    args = parser.parse_args()
    cfg = load()
    reports = {}
    with TemporaryDirectory() as temp:
        for target in ([args.expanded] if args.expanded else REVIEWERS):
            trial = optimization.Trial(expanded.ROOT, cfg, output=Path(temp) / target, expanded_target=target)
            trial.budget.offline = True
            reports[target] = measure(trial, args.runs)
    folder = expanded.ROOT / "variation"
    path = folder / (optimization.fingerprint(reports) + ".json")
    if not path.exists():
        experiment.write(path, reports)
    require(experiment.read(path) == reports, "Changed variation report")
    for target, data in reports.items():
        f1 = data["variation"]["f1"]
        print(target, list(data["training"]), data["cases"], "PRs, F1 span %.2f pp" % f1["span"])
    print(path)


if __name__ == "__main__":
    main()
