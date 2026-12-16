"""Offline, training-only capability profiles. Never changes a review, score or gate."""
from collections import Counter, defaultdict
from math import ceil
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from . import expanded, factorial, optimization, repair, scoring, variation
from .core import REVIEWERS, load, require
from .experiment import PILOT, read, write
from .optimization import fingerprint

OUTPUT = PILOT / "profiles"
RISK = {"changes_contract", "regresses"}


def percent(values):
    return 100 * mean(values) if values else None


def missing(entry, index):
    text = entry["review"]["findings"][index].get("fix")
    return not isinstance(text, str) or text.strip() in ("", scoring.MISSING_FIX) or (
        index in entry["review"].get("missing_fix", []))


def profile(results, arm, refs, repairs_only=False):
    """Rates for all hits in this arm. Paired denominators are reported separately."""
    entries = [r["arms"][arm] for r in results]
    findings = [(entry, i) for entry in entries for i in range(len(entry["review"]["findings"]))]
    gaps = sum(missing(a, i) for a, i in findings)
    hits = []
    severity, location, causes = [], [], []
    false = Counter()
    for row, entry in zip(results, entries, strict=True):
        items = entry["review"]["findings"]
        decisions = entry["decisions"]
        false.update(x["rule"] for x, d in zip(items, decisions, strict=True) if d["match"] == "false")
        for ref in refs[row["id"]]:
            point = entry["score"]["points"].get(ref["defect_id"])
            if point is None:
                continue
            i = point["index"]
            hits.append(decisions[i])
            severity.append(items[i]["severity"] == ref["severity"])
            location.append(scoring.located(items[i], ref))
            causes.append(decisions[i]["root_cause"] / 2)
    report = dict(reviews=len(entries), findings=len(findings), missing=gaps,
                  coverage=100 * (len(findings)-gaps) / len(findings) if findings else None,
                  unresolved=sum(map(optimization.unresolved, entries)),
                  rated=len(hits), repair=percent([d["fix"]/2 for d in hits]),
                  flagged_risk=percent([bool(RISK.intersection(d.get("remedy_flags", []))) for d in hits]))
    if not repairs_only:
        cases = optimization.scored_cases(results, [arm])
        totals = scoring.summarize(cases, arm)
        report.update({k: totals[k] for k in ("tp", "fp", "fn", "precision", "recall", "f1", "p1_missed")})
        report.update(confirmed_false=dict(false), severity=percent(severity),
                      location=percent(location), root_cause=percent(causes))
        by_run = defaultdict(list)
        for case in cases:
            by_run[case["run"]].append(case)
        rates = [scoring.summarize(batch, arm)["f1"] for batch in by_run.values()]
        report["f1_span_pp"] = max(rates)-min(rates) if len(rates) > 1 else None
    return report


def classify(votes, policy):
    """Use the configured recurrence ratio over all repeats of a single PR, never across PRs."""
    counts = Counter(votes)
    if counts["disputed"]:
        return "disputed"
    if len(votes) < policy["window_runs"] or counts["absent"]:
        return "insufficient"
    threshold = ceil(len(votes)*policy["required_runs"]/policy["window_runs"])
    if counts["pass"] >= threshold and counts["fail"] >= threshold:
        return "mixed"
    if counts["fail"] >= threshold:
        return "improve"
    if counts["pass"] >= threshold:
        return "preserve"
    return "mixed"


def defect_votes(entry, ref):
    point = entry["score"]["points"].get(ref["defect_id"])
    if point is None:
        return dict(detection=False)
    i = point["index"]
    item, decision = entry["review"]["findings"][i], entry["decisions"][i]
    flags = set(decision.get("remedy_flags", []))
    pending = bool(flags & {"uncertain", "mixed"})
    return dict(detection=True, severity=item["severity"] == ref["severity"],
                evidence=scoring.located(item, ref) and decision["root_cause"] == 2,
                repair=None if pending else decision["fix"] == 2 and not missing(entry, i) and not flags,
                no_risk_flag=False if flags & RISK else None if pending or missing(entry, i) else True)


def ballot(entry, refs, rules):
    """Keep ambiguous matches local to the affected defects and rules where possible."""
    points = entry["score"]["points"]
    ambiguous, uncertain_rules = set(), set()
    false = set()
    for item, decision in zip(entry["review"]["findings"], entry["decisions"], strict=True):
        match = decision["match"]
        if match == "false":
            false.add(item["rule"])
        candidates = {r["defect_id"] for r in refs if scoring.located(item, r) and r["rule"] == item["rule"]}
        selected = {refs[int(match[1:])]["defect_id"]} if match.startswith("g") else set()
        if candidates != selected:
            ambiguous.update(candidates | selected)
            uncertain_rules.add(item["rule"])
    votes = {}
    for ref in refs:
        key = ref["defect_id"]
        outcomes = defect_votes(entry, ref)
        for axis in ("detection", "severity", "evidence", "repair", "no_risk_flag"):
            if key in ambiguous or optimization.unresolved(entry):
                vote = "disputed"
            elif axis not in outcomes:
                vote = "absent"
            elif outcomes[axis] is None:
                vote = "disputed"
            else:
                vote = "pass" if outcomes[axis] else "fail"
            votes[ref["rule"], key, axis] = vote
    for rule in sorted(rules):
        miss = any(r["rule"] == rule and r["defect_id"] not in points for r in refs)
        if optimization.unresolved(entry) or rule in uncertain_rules:
            vote = "disputed"
        elif rule in false:
            vote = "fail"
        else:
            vote = "absent" if miss else "pass"
        votes[rule, None, "false_positive"] = vote
    return votes


def signals(results, arm, refs, policy):
    """One vote per case/defect/axis/run. Conflicting judgments cannot become examples."""
    grouped = defaultdict(list)
    for row in results:
        grouped[row["id"]].append(row)
    records = []
    for cid, rows in grouped.items():
        rules = {item["rule"] for row in rows for a in row["arms"].values()
                 for item, d in zip(a["review"]["findings"], a["decisions"], strict=True) if d["match"] == "false"}
        votes, judged = defaultdict(list), {}
        for row in rows:
            entry = row["arms"][arm]
            identity = fingerprint(entry["review"]["findings"])
            for key, vote in ballot(entry, refs[cid], rules).items():
                if judged.setdefault((identity, key), vote) != vote:
                    vote = "disputed"
                votes[key].append(vote)
        for (rule, defect, axis), observations in votes.items():
            records.append(dict(id=cid, group=rows[0]["group"], defect=defect, rule=rule,
                                axis=axis, state=classify(observations, policy), votes=dict(Counter(observations))))
    return records


def transitions(vectors, candidate):
    """Directional shifts in paired observations. Lower risk and fewer false positives are gains."""
    table = defaultdict(Counter)
    for row in vectors:
        delta = row["changes"][candidate]
        for ref in row["expected"]:
            for axis, value in delta["defects"][ref["defect_id"]].items():
                if axis in RISK:
                    value = -value
                if value:
                    table[ref["rule"]][axis + ("_better" if value > 0 else "_worse")] += 1
        for rule, value in delta["false_by_rule"].items():
            if value:
                table[rule]["false_positive_delta"] += value
    return dict(table)


def objectives(records):
    """Count independent groups, retaining the cases needed to check for regressions."""
    failures, successes = defaultdict(set), defaultdict(set)
    for rec in records:
        key = (rec["rule"], rec["axis"])
        if rec["state"] == "improve":
            failures[key].add(rec["group"])
        elif rec["state"] == "preserve":
            successes[key].add(rec["group"])
    candidates = []
    for (rule, axis), groups in sorted(failures.items()):
        # When suppressing false reports, protect true detections of the same rule.
        protect = "detection" if axis == "false_positive" else axis
        controls = successes[rule, protect]
        candidates.append(dict(rule=rule, axis=axis, groups=len(groups), preserve_axis=protect,
                               independent_controls=sorted(controls - groups),
                               overlapping_groups=len(controls & groups)))
    return candidates


def validate_batches(batches, rows, arms, snapshot):
    """Reject incomplete rounds, validation leakage, model drift and copied batches."""
    require(batches and rows and all(r["split"] == "training" for r in rows), "Expected training cases only")
    ids = [r["id"] for r in rows]
    require(len(set(ids)) == len(ids), "Duplicate training case")
    seen = set()
    for run, batch in enumerate(batches, 1):
        require([r["id"] for r in batch] == ids, "Wrong training panel or order")
        for row, source in zip(batch, rows, strict=True):
            require(row["run"] == run and row["group"] == source["group"]
                    and row["target"] == source["target"] and set(row["arms"]) == set(arms),
                    "Wrong run, group, target or arm")
            for a in row["arms"].values():
                require(a["review"]["model"] == snapshot, "Different model snapshot")
        stamp = fingerprint([r["arms"] for r in batch])
        require(stamp not in seen, "Repeated batch")
        seen.add(stamp)


def study(trial, rows, batches, arms, snapshot, repairs_only=False):
    validate_batches(batches, rows, arms, snapshot)
    results = [r for batch in batches for r in batch]
    profiles = {k: profile(results, k, trial.refs, repairs_only) for k in arms}
    report = dict(target=trial.expanded_target, snapshot=snapshot, source=trial.stamp,
                  runs=len(batches), cases=len(rows), groups=len({r["group"] for r in rows}),
                  fingerprint=fingerprint(results), profiles=profiles)
    if repairs_only:
        report["paired"] = repair.paired_metrics(results, arms)
    else:
        report["signals"] = {k: signals(results, k, trial.refs, trial.policy["selection"]) for k in arms}
        report["objectives"] = {k: objectives(report["signals"][k]) for k in arms}
        if len(arms) > 1:
            vectors = [factorial.vectors(r, trial.refs[r["id"]], arms[0]) for r in results]
            report["common"] = factorial.matched_metrics(vectors, arms)
            report["changes_from_baseline"] = {k: transitions(vectors, k) for k in arms[1:]}
    return report


def baseline(trial):
    model, runs = variation.select_runs(trial)
    rows = [r for r in trial.rows if r["split"] == "training"]
    batches = [[dict(x, run=i, target=r["target"], group=r["group"])
                for x, r in zip(batch, rows, strict=True)] for i, batch in enumerate(runs.values(), 1)]
    return dict(study(trial, rows, batches, ("A",), model), sources=list(runs))


def comparisons(trial):
    """Keep full-skill and frozen-finding studies separate, even for identically named arms."""
    folder = factorial.ROOT
    if not (folder / "protocol.json").is_file():
        return
    ce = PILOT / "manual-comparison" / "ce-repeat" / "quality-v2"
    reference = read(folder / "protocol.json")
    ids = read(folder / "panel.json")["ids"]
    rows = [r for r in trial.rows if r["id"] in ids]
    require([r["id"] for r in rows] == ids, "Changed case list")
    policy = trial.cfg["scoring"]
    for path in [ce, folder, *sorted(folder.glob("v12.*"))]:
        if not (path / "round-1.json").exists():
            continue
        require(not (path / "run.lock").exists(), "Experiment still running")
        config = read(path / "protocol.json")
        if path == ce:
            protocol = config["study"]
            require(config["configuration"] == policy["composite"] and config["legacy_weights"] == policy["weights"]
                    and all(fingerprint(reference["versions"][k]) == v for k, v in protocol["versions"].items()),
                    "Changed C/E configuration")
            runs = max(read(path / "expansion-protocol.json")["stages"])
            saved = read(path / f"analysis-{runs}.json")["overall"]["pooled"]
            snapshot = protocol["snapshot"]
        else:
            panel = read(path / "panel.json")
            protocol = config
            runs, snapshot = panel["runs"], panel["snapshot"]
            require(protocol["panel"] == fingerprint(panel) and protocol["scoring"] == policy,
                    "Changed experiment configuration")
            saved = read(path / "scores.json")["arms"]
        require(protocol["source"] == trial.stamp and protocol["inputs"] == fingerprint(rows)
                and protocol["model"] == trial.model and protocol["judge"] == trial.judge
                and protocol["rubric"] == fingerprint(trial.prompt), "Incompatible saved experiment")
        arms = tuple(protocol["versions"])
        batches = [read(path / f"round-{i}.json") for i in range(1, runs+1)]
        cases = optimization.scored_cases([r for batch in batches for r in batch], arms)
        require(scoring.quality_report(cases, arms, policy)["arms"] == saved, "Saved scores do not match")
        report = study(trial, rows, batches, arms, snapshot, "frozen_inputs" in protocol)
        report["protocol"] = fingerprint(config)
        yield path.name, report


def main():
    cfg = load()
    reports = {}
    with TemporaryDirectory() as temp:
        for target in REVIEWERS:
            trial = optimization.Trial(expanded.ROOT, cfg, output=Path(temp)/target, expanded_target=target)
            trial.budget.offline = True
            reports[target] = baseline(trial)
            if target == "specification":
                reports.update(comparisons(trial))
    data = dict(selection=cfg["improvement"]["selection"], studies=reports)
    path = OUTPUT / (fingerprint(data) + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        write(path, data)
    require(read(path) == data, "Saved profile changed")
    for name, report in reports.items():
        for arm, p in report["profiles"].items():
            counts = Counter(x["state"] for x in report.get("signals", {}).get(arm, []))
            print(name, arm, "reviews", p["reviews"], "F1", p.get("f1"), "repair", p["repair"], dict(counts))
            for obj in report.get("objectives", {}).get(arm, []):
                if obj["groups"] >= cfg["improvement"]["min_evidence_groups"]:
                    print(" ", obj["rule"], obj["axis"], obj["groups"], "groups,",
                          len(obj["independent_controls"]), "separate control groups")
    print(path)


if __name__ == "__main__":
    main()
