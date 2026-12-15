"""Paired verification of frozen rule edits on regression, validation and untouched holdout groups."""
import argparse
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from statistics import mean, stdev

from . import experiment as exp, scoring
from .core import REVIEWERS, load, require
from .experiment import read, write
from .optimization import ROOT, Trial, fingerprint, revised, safe_line, scored_cases, unresolved

DATA = ROOT.parent / "replication"
STAGES = ("regression", "validation", "holdout")
ARMS = "AC"


def check_sources(old, rows):
    for field in ("id", "group", "sha256"):
        require(not {r[field] for r in old}.intersection(r[field] for r in rows),
                f"Reused discovery {field} in fresh benchmark")
    pairs = defaultdict(list)
    for row in rows:
        pairs[row["target"], row["group"]].append(bool(row["gold"]["findings"]))
    require(all(sorted(pair) == [False, True] for pair in pairs.values()),
            "Each replication group needs a clean and a defective case")


def candidates(previous, plans, trace):
    versions = {}
    for target, base in previous.versions.items():
        cluster = plans[target]["cluster"]
        option = trace[target][0]["options"].get("minimal") if trace[target] else None
        require(cluster and option and option["accepted"] is True, f"No screened minimal edit for {target}")
        line = option["replacement"]
        require(safe_line(base[REVIEWERS[target][1]], cluster["rule"], line, plans[target]["examples"]),
                "Unsafe candidate")
        versions[target] = dict(A=base, C=revised(base, cluster["rule"], line))
    return versions


class Replication:
    def __init__(self, root, source, cfg):
        self.root = root
        self.cfg = cfg
        self.policy = cfg["improvement"]["replication"]
        trial = self.trial = Trial(source, cfg)
        require(read(source / "dataset.json")["digest"] == trial.stamp, "Discovery changed")
        fresh = exp.dataset(root, STAGES[1:])
        check_sources(trial.rows, fresh)
        self.rows = [dict(r, split="regression") for r in trial.rows if r["split"] == "holdout"] + fresh
        plans = read(source / "prepared.json")
        self.versions = candidates(trial, plans, read(source / "search.json"))
        self.clusters = {t: dict(rule=p["cluster"]["rule"], kind=p["cluster"]["kind"]) for t, p in plans.items()}
        selected = read(source / "selection.json")
        for t, pair in self.versions.items():
            frozen = selected["versions"][t]
            require(plans[t]["cluster"] == selected["clusters"][t], "Discovery objective changed")
            require(all(pair[a] == frozen[a] for a in ARMS), "Candidate changed")
        supplements = read(root / "oracle.json")
        require(set(supplements) == {r["id"] for r in fresh}, "Oracle coverage mismatch")
        trial.oracle.update(supplements)
        trial.refs.update({r["id"]: scoring.oracle(r, supplements[r["id"]]) for r in fresh})
        self.budget = trial.budget = exp.Budget(root / "ledger", self.policy)
        trial.root = root
        trial.snapshot = read(source / "training.json")[0]["arms"]["A"]["review"]["model"]
        self.stamp = fingerprint([trial.stamp, self.rows, supplements, self.versions, self.clusters, self.policy])

    def freeze(self):
        self.trial.freeze("protocol.json", dict(digest=self.stamp, objectives=self.clusters,
                                               versions=self.versions, settings=self.policy))

    def evaluate(self, job):
        row, run = job
        # Alternate the order within a pair. Each repetition gets a distinct ledger key.
        pair = self.versions[row["target"]]
        if (run + int(row["sha256"][:8], 16)) % 2:
            pair = dict(reversed(pair.items()))
        result = self.trial.evaluate(row, pair, run=run, adjudicate=self.adjudicate)
        return dict(result, run=run, group=row["group"], target=row["target"], split=row["split"])

    def adjudicate(self, payload, lookup, cid, run):
        # Recheck only disputed findings, with no first decision or arm names in the prompt.
        labels = {}
        remaining = payload["findings"]
        duplicates = defaultdict(list)
        for finding in remaining:
            duplicates[tuple(finding[k] for k in ("path", "condition", "evidence", "fix"))].append(finding)
        for attempt in range(self.policy["max_rechecks"] + 1):
            if not remaining:
                break
            batch = dict(payload, findings=remaining)
            name = f"facts-{cid}-{run}-{attempt}"
            answer, stats = self.budget.call(name, self.trial.prompt, batch, self.trial.judge)
            require(stats["model"].startswith(self.trial.judge["name"]), "Unexpected judge snapshot")
            facts = answer.get("facts", []) if isinstance(answer, dict) else []
            by_id = defaultdict(list)
            if isinstance(facts, list):
                for fact in facts:
                    if isinstance(fact, dict) and isinstance(fact.get("id"), str):
                        by_id[fact["id"]].append(fact)
            retry = []
            for finding in remaining:
                key = finding["id"]
                try:
                    one = dict(batch, findings=[finding])
                    decision, = scoring.from_facts(one, {"facts": by_id[key]}, criteria=True)["decisions"]
                    require(decision["match"] not in ("new", "uncertain"), "Unresolved defect")
                    if key in labels and labels[key]["match"] != decision["match"]:
                        labels[key] = dict(match="uncertain", reason="Independent judges disagree",
                                           checks=attempt+1)
                        continue
                    labels[key] = dict(decision, checks=attempt+1)
                    if "uncertain" in decision["remedy_flags"] and attempt < self.policy["max_rechecks"]:
                        retry.append(finding)
                except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                    retry.append(finding)
            for group in duplicates.values():
                if len({labels[f["id"]]["match"] for f in group if f["id"] in labels}) > 1:
                    for f in group:
                        labels.pop(f["id"], None)
                        if f not in retry:
                            retry.append(f)
            remaining = retry
        return {item: labels[f"f{i}"] for i, item in enumerate(lookup) if f"f{i}" in labels}

    def batch(self, rows, runs):
        jobs = [(row, run) for run in runs for row in rows]
        with ThreadPoolExecutor(max_workers=self.policy["workers"]) as pool:
            return list(pool.map(self.evaluate, jobs))

    def stage(self, stage):
        rows = [r for r in self.rows if r["split"] == stage]
        initial = self.policy["initial_runs"]
        results = self.batch(rows, range(1, initial+1))

        def reports():
            return {t: compare([x for x in results if x["target"] == t], self.trial.refs,
                               self.clusters[t], self.cfg, stage == "regression") for t in REVIEWERS}

        checks = reports()
        extra = {t for t, report in checks.items() if unstable(report)}
        if extra and initial < self.policy["max_runs"]:
            results.extend(self.batch([r for r in rows if r["target"] in extra],
                                      range(initial+1, self.policy["max_runs"]+1)))
            checks = reports()
        self.trial.freeze(f"{stage}-details.json", results)
        write(self.root / f"{stage}.json", checks)
        return checks

    def run(self):
        require(self.policy["max_calls"] >= len(self.rows)*len(ARMS)*self.policy["initial_runs"],
                "Insufficient call limit for the initial paired reviews")
        self.freeze()
        checks = {}
        for stage in STAGES:
            if stage == "holdout":
                self.trial.freeze("selection.json", dict(digest=self.stamp, eligible={
                    t: all(report[t]["state"] == "pass" for report in checks.values()) for t in REVIEWERS}))
            checks[stage] = self.stage(stage)
            print(stage, {t: r["state"] for t, r in checks[stage].items()}, self.budget.usage(), flush=True)
        outcome = {t: outcome_for([checks[s][t] for s in STAGES]) for t in REVIEWERS}
        calls, usd = self.budget.usage()
        report = dict(outcome=outcome, stages=checks, calls=calls, usd=usd)
        write(self.root / "results.json", report)
        return report


def unstable(report):
    rates = report["rates"]
    return bool(report["pending"] or any(len(set(rates[a])) > 1 for a in ARMS)
                or report["intermittent"])


def outcome_for(reports):
    states = {r["state"] for r in reports}
    return next(s for s in ("reject", "fail", "manual", "pass") if s in states)


def objective(entry, refs, cluster):
    """Return numerator and eligible opportunities. Missed references receive no credit."""
    rule, kind = cluster["rule"], cluster["kind"]
    findings = entry["review"]["findings"]
    decisions = entry["decisions"]
    if kind == "false_positive":
        if refs:
            return 0, 0
        return int(not any(f["rule"] == rule for f in findings)), 1
    total = hits = 0
    for j, ref in enumerate(refs):
        if ref["rule"] != rule and not (kind == "remedy" and rule is None):
            continue
        total += 1
        point = entry["score"]["points"].get(ref["defect_id"])
        if not point:
            continue
        i = point["index"]
        credit = {
            "miss": 1,
            "classification": findings[i]["rule"] == rule,
            "severity": findings[i]["severity"] == ref["severity"],
            "remedy": decisions[i]["fix"] / 2,
            "duplicate": sum(d["match"] == f"g{j}" for d in decisions) == 1,
        }
        hits += credit[kind]
    return hits, total


def rate(rows, arm, refs, cluster):
    values = [objective(x["arms"][arm], refs[x["id"]], cluster) for x in rows]
    total = sum(n for _, n in values)
    return 100 * sum(v for v, _ in values) / total if total else None


def compare(rows, refs, cluster, cfg, regression=False):
    policy = cfg["improvement"]["replication"]
    quality = cfg["quality"] | cfg["targets"][rows[0]["target"]].get("quality", {})
    guard = cfg["scoring"]["quality"]
    pending, hard, groups = set(), set(), set()
    by_run, by_case = defaultdict(list), defaultdict(list)
    pairs_seen = {(x["run"], x["id"]) for x in rows}
    runs = {x["run"] for x in rows}
    require(len(pairs_seen) == len(rows) == len(runs)*len({x["id"] for x in rows}),
            "Missing or duplicate case in repeated comparison")
    for x in rows:
        cid = x["id"]
        a, c = (x["arms"][k] for k in ARMS)
        if any(unresolved(v) or (cluster["kind"] == "remedy" and
               "remedy_uncertain" in v["score"]["flags"]) for v in (a, c)):
            pending.add(cid)
            continue
        old, new = a["score"], c["score"]
        if (set(new["missed"])-set(old["missed"]) or
                Counter(new["false_p1"])-Counter(old["false_p1"])):
            hard.add(cid)
        if objective(a, refs[cid], cluster)[1]:
            groups.add(x["group"])
        by_run[x["run"]].append(x)
        by_case[cid].append((old, new))

    # Use matched pairs, not a larger apparent sample obtained by counting repetitions.
    cases = scored_cases(rows, ARMS)
    summary = {s: scoring.summarize(cases, s) for s in ARMS}
    remedies = scoring.remedy_guard(cases, "A", "C", summary, guard)
    rates = {s: [rate(batch, s, refs, cluster) for _, batch in sorted(by_run.items())] for s in ARMS}
    valid = [(a, c) for a, c in zip(rates["A"], rates["C"]) if a is not None and c is not None]
    gains = [c-a for a, c in valid]
    delta = mean(gains) if gains else None
    noise = max(stdev([a for a, _ in valid]), stdev(gains)) if len(valid) > 1 else None
    changed, intermittent, missed_runs = [], [], {}
    for cid, pairs in by_case.items():
        losses = sum(bool(a["points"].keys()-c["points"].keys()) for a, c in pairs)
        if losses:
            missed_runs[cid] = losses
        worse = sum(bool(a["points"].keys()-c["points"].keys()) or c["fp"] > a["fp"]
                    for a, c in pairs)
        if 0 < worse < len(pairs):
            intermittent.append(cid)
        if len(pairs) >= policy["initial_runs"] and worse > len(pairs)/2:
            changed.append(cid)
    manual, failed = list(remedies["manual"]), list(remedies["failed"])
    if len(runs) < policy["initial_runs"]:
        manual.append("insufficient_runs")
    if pending:
        manual.append("unresolved")
    if hard:
        failed.append("P1")
    if len(changed) > cfg["improvement"]["max_regressions"]:
        failed.append("repeated_regression")
    a, c = summary["A"], summary["C"]
    if not regression:
        if len(groups) < policy["min_groups"] or noise is None:
            manual.append("insufficient_groups")
        elif delta < policy["min_gain_pp"] or delta <= noise or sum(g > 0 for g in gains) <= len(gains)/2:
            failed.append("target_gain")
        if cluster["kind"] == "false_positive" and (a["clean_fp"] is None or
                c["precision"] <= a["precision"] or c["clean_fp"] >= a["clean_fp"]):
            failed.append("false_positive")
        if cluster["kind"] == "miss" and c["recall"] <= a["recall"]:
            failed.append("miss")
    if len({x["id"] for x in rows if x["arms"]["A"]["score"]["p1"]}) < quality["min_p1_cases"]:
        manual.append("p1_coverage")
    if c["precision"]-a["precision"]+1e-9 < quality["min_precision_gain_pp"]:
        failed.append("precision")
    recall_drop = a["recall"]-c["recall"]
    if -recall_drop+1e-9 < quality["min_recall_gain_pp"]:
        # A small, isolated loss with a clear gain warrants review, never automatic acceptance.
        reviewable = (not regression and not hard and not changed and not pending
                      and cluster["kind"] != "miss" and quality["min_recall_gain_pp"] == 0
                      and 0 < recall_drop <= guard["max_recall_review_drop_pp"] + 1e-9
                      and max(missed_runs.values(), default=0) == 1
                      and c["precision"] > a["precision"] and c["f1"] > a["f1"]
                      and c["f1"]-a["f1"]+1e-9 >= quality["min_f1_gain_pp"])
        if reviewable:
            manual.append("transient_recall")
        else:
            failed.append("recall")
    if a["clean_fp"] is None or a["quality"] is None:
        manual.append("insufficient_controls")
    elif c["clean_fp"]-a["clean_fp"] > guard["max_clean_false_positive_growth_pp"]:
        failed.append("clean_fp")
    for metric in ("cost", "time"):
        if c[metric] > a[metric]*(1+quality[f"max_{metric}_growth_percent"]/100)+1e-12:
            failed.append(metric)
    if hard or remedies["unsafe"]:
        state = "reject"
    elif pending:
        state = "manual"
    else:
        state = "fail" if failed else "manual" if manual else "pass"
    disputed = any(unresolved(x["arms"][k]) for x in rows for k in ARMS)
    return dict(summary=summary, rates=rates, gain_pp=delta, noise_pp=noise, groups=len(groups),
                quality_v2=scoring.quality_report(cases, ARMS, cfg["scoring"]),
                performance=scoring.performance(a, c, quality, disputed),
                remedies=remedies, missed_runs=missed_runs,
                hard=sorted(hard), pending=sorted(pending), regressions=sorted(changed), intermittent=sorted(intermittent),
                failed=failed, manual=manual, state=state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Issue billable calls for independent repetitions")
    args = parser.parse_args()
    trial = Replication(DATA, ROOT, load())
    print(Counter((r["target"], r["split"]) for r in trial.rows))
    if args.live:
        require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
        lock = DATA / "run.lock"
        lock.touch(exist_ok=False)
        try:
            print(trial.run()["outcome"])
        finally:
            lock.unlink()


if __name__ == "__main__":
    main()
