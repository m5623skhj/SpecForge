"""Local review-rule optimization. Each run is bound to one immutable, grouped dataset."""
import argparse
import os
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import experiment as exp, scoring, service, workflows
from .core import REVIEWERS, digest, load, require
from .experiment import read, write
from .service import encode
from .targets import sections, target_of, validate_findings

ROOT = exp.PILOT / "improvement"


def fingerprint(value):
    return digest(encode(value))


def check_splits(rows, policy):
    # The manifest owns group assignments. Never silently move a previously seen group.
    for target in REVIEWERS:
        subset = [r for r in rows if r["target"] == target]
        for split in ("validation", "holdout"):
            size = max(1, round(len(subset) * policy[split + "_percent"] / 100))
            require(sum(r["split"] == split for r in subset) == size,
                    f"Check {target} {split} size in grouped manifest")


def parallel(items, fn):
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(fn, items))


class Trial:
    legacy = False

    def __init__(self, root, cfg):
        self.root = root
        self.cfg = cfg
        self.policy = cfg["improvement"]
        self.rows = exp.dataset(root)
        check_splits(self.rows, self.policy)
        self.oracle = read(root / "oracle.json")
        self.refs = {r["id"]: scoring.oracle(r, self.oracle[r["id"]]) for r in self.rows}
        self.versions = {t: service.baseline(t) for t in REVIEWERS}
        self.model = cfg["model"] | {"max_completion_tokens": min(cfg["model"]["max_completion_tokens"],
                                                                cfg["experiment"]["max_completion_tokens"])}
        judge = cfg["scoring"]["judge"]
        self.judge = cfg["model"] | {"name": judge["model"]} | {
            k: judge[k] for k in ("reasoning_effort", "input_price", "output_price", "max_completion_tokens")}
        require(self.model["name"] == "gpt-4.1-mini" and self.model["input_price"] >= .4
                and self.model["output_price"] >= 1.6 and self.judge["name"] == "gpt-6.1-terra"
                and self.judge["input_price"] >= 1 and self.judge["output_price"] >= 5, "Verify model pricing")
        self.budget = exp.Budget(root / "ledger", self.policy)
        self.prompt = service.fact_prompt()
        self.snapshot = None
        # Separate verification limits do not invalidate an already frozen discovery run.
        discovery = cfg | {"improvement": {k: v for k, v in self.policy.items() if k != "replication"}}
        def stamp(prompt):
            return fingerprint([self.rows, self.oracle, self.versions, prompt,
                                scoring.measurement_config(discovery)])
        # Only an exact historical fingerprint may select the original judge rubric.
        frozen = root / "dataset.json"
        legacy = service.skill("review-facts")
        self.legacy = frozen.exists() and read(frozen)["digest"] == stamp(legacy)
        if self.legacy:
            self.prompt = legacy
        self.stamp = stamp(self.prompt)

    def freeze(self, name, value):
        path = self.root / name
        if path.exists():
            require(read(path) == value, f"Frozen record changed: {name}")
        else:
            write(path, value)

    def reviewer(self, row, version, run=None, *, keep_incomplete=False):
        name = fingerprint([version, row["sha256"]])[:24]
        if run is not None:
            name = f"run-{run}-{name}"
        return exp.review_one(row, name, version, self.model, self.budget, keep_incomplete=keep_incomplete)

    def evaluate(self, row, versions, *, run=None, adjudicate=None):
        # Deduplicate equal reviewers and keep all arm identities out of the judge input.
        unique = {}
        ids = {}
        for arm, version in versions.items():
            key = fingerprint(version)
            if key not in unique:
                unique[key] = self.reviewer(row, version, run)
            ids[arm] = key
        result = self.evaluate_reviews(row, unique, ids, run, adjudicate)
        if self.legacy:
            # Preserve the frozen response schema. scored_cases derives risks from the decisions.
            for arm in result["arms"].values():
                arm["score"].pop("risks", None)
        return result

    def evaluate_reviews(self, row, unique, ids, run, adjudicate):
        """Grade saved and fresh responses together without disclosing their origin."""
        snapshots = {v["model"] for v in unique.values()}
        require(len(snapshots) == 1 and (not self.snapshot or self.snapshot in snapshots),
                "Mixed review snapshots")
        cid = row["id"]
        refs = self.refs[cid]
        payload, lookup = scoring.blind(row, refs, unique, self.oracle[cid]["forbidden_claims"])
        decisions = {}
        if lookup and adjudicate:
            decisions = adjudicate(payload, lookup, row["id"], run)
        elif lookup:
            answer, stats = self.budget.call("judge-" + fingerprint(payload)[:24],
                                             self.prompt, payload, self.judge)
            require(stats["model"].startswith(self.judge["name"]), "Judge model changed")
            try:
                result = scoring.from_facts(payload, answer, criteria=True)
                by_id = {d["id"]: d for d in result["decisions"]}
                decisions = {item: by_id[f"f{i}"] for i, item in enumerate(lookup)}
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                # Incomplete or ungrounded evidence must never qualify a candidate.
                decisions = {}
        results = {}
        for key, review in unique.items():
            findings = review["findings"]
            labels = [decisions.get((key, i), dict(match="uncertain", reason="Unvalidated evidence"))
                      for i in range(len(findings))]
            for i in review.get("missing_fix", []):
                labels[i] = dict(labels[i], fix=0)
            score = scoring.score(refs, findings, labels, self.cfg["scoring"]["weights"])
            if review.get("missing_fix"):
                score["flags"].append("invalid")
            try:
                validate_findings(findings, dict(sections(row["text"])),
                                  self.versions[row["target"]][REVIEWERS[row["target"]][1]])
            except ValueError:
                if "invalid" not in score["flags"]:
                    score["flags"].append("invalid")
            score.update(cost=review["cost"], seconds=review["seconds"])
            results[key] = dict(score=score, decisions=labels, review=review)
        return dict(id=cid, arms={a: results[k] for a, k in ids.items()})

    def evaluate_set(self, rows, versions):
        return parallel(rows, lambda row: self.evaluate(row, versions[row["target"]]))

    def train(self):
        self.freeze("dataset.json", dict(digest=self.stamp))
        rows = [x for x in self.rows if x["split"] == "training"]
        results = self.evaluate_set(rows, {t: {"A": v} for t, v in self.versions.items()})
        require(len({r["arms"]["A"]["review"]["model"] for r in results}) == 1, "Mixed review snapshots")
        self.snapshot = results[0]["arms"]["A"]["review"]["model"]
        write(self.root / "training.json", results)
        return results

    def ask(self, skill, payload):
        name = "search-" + fingerprint([skill, payload])[:24]
        result, stats = self.budget.call(name, skill, payload, self.judge)
        require(stats["model"].startswith(self.judge["name"]), "Unexpected analysis model")
        return result

    def prepare(self, target, training):
        base = self.versions[target]
        path = REVIEWERS[target][1]
        records, examples, events = [], {}, {}
        for row in self.rows:
            if row["target"] != target or row["split"] != "training":
                continue
            cid = row["id"]
            a = training[cid]
            findings = a["review"]["findings"]
            records.append(exp.training_record(row, findings))
            if unresolved(a):
                continue
            examples[cid] = dict(group=row["group"], diff=row["text"], findings=findings,
                                 expected=self.refs[cid], forbidden=self.oracle[cid]["forbidden_claims"],
                                 decisions=a["decisions"])
            for i, (rule, kind) in enumerate(failures(a, self.refs[cid])):
                events[f"{cid}-{i}"] = dict(case=cid, rule=rule, kind=kind)

        def legacy_request(*args):
            result, stats = self.budget.call("legacy-" + target, *args)
            # The legacy prompt also supports task edits. Normalize only exact catalog matches.
            original = result.get("original")
            if "rule" not in result and original and original in base[path].splitlines():
                result = result | {"rule": original.split()[0]}
            return result, stats

        legacy = workflows.propose(base, records, self.cfg["batch"], self.model, request=legacy_request)
        minimum = self.policy["min_evidence_groups"]
        groups = defaultdict(set)
        for event in events.values():
            groups[event["rule"], event["kind"]].add(examples[event["case"]]["group"])
        events = {k: e for k, e in events.items() if len(groups[e["rule"], e["kind"]]) >= minimum}
        cluster = None
        if events:
            data = dict(catalog=base[path], events=events, examples=examples, minimum=minimum)
            answer = self.ask(service.skill("failure-analysis"), data)
            cluster = select_cluster(answer["clusters"], events, examples, minimum)
        return dict(legacy=legacy, cluster=cluster, examples=examples)

    def generate(self, target, plan, history):
        catalog = REVIEWERS[target][1]
        original = self.versions[target][catalog]
        cluster = plan["cluster"]
        strategies = ["minimal", "procedure", "boundary"][:self.policy["max_candidates"]]
        examples = plan["examples"]
        ids = sample_cases(cluster, examples, self.policy["min_evidence_groups"])
        context = dict(catalog=original, cluster=cluster, examples={k: examples[k] for k in ids})
        instructions = (service.SKILLS / "improve/strategies.md").read_text(encoding="utf-8")
        response = self.ask(instructions, dict(context, strategies=strategies, previous=history))
        seen = {c["replacement"] for c in history}
        candidates = {}
        for c in response["candidates"]:
            strategy = c["strategy"]
            line = c["replacement"]
            if strategy not in strategies or strategy in candidates or line in seen:
                continue
            if not safe_line(original, cluster["rule"], line, examples):
                continue
            seen.add(line)
            candidates[strategy] = dict(strategy=strategy, replacement=line, reason=c["reason"])
        if candidates:
            answer = self.ask(service.skill("candidate-review"), dict(context, candidates=list(candidates.values())))
            checks = {c["strategy"]: c for c in answer["reviews"]}
            require(len(checks) == len(answer["reviews"]) and checks.keys() == candidates.keys(),
                    "Incomplete candidate review")
            for name, c in candidates.items():
                check = checks[name]
                c.update(accepted=check["accept"] is True and bool(check["reason"].strip()),
                         screening=check["reason"])
        return candidates

    def screen(self, target, plan, candidates):
        cluster = plan["cluster"]
        base = self.versions[target]
        variants = {s: revised(base, cluster["rule"], c["replacement"])
                    for s, c in candidates.items() if c["accepted"]}
        if not variants:
            return {}
        ids = sample_cases(cluster, plan["examples"], self.policy["min_evidence_groups"])
        rows = [r for r in self.rows if r["id"] in ids and r["split"] == "training"]
        require(len(rows) == len(ids), "Only training controls are allowed")
        results = self.evaluate_set(rows, {target: {"A": base, **variants}})
        # If a repeated judgment changes the defect identity, the evidence is unstable.
        for row in results:
            old = plan["examples"][row["id"]]["decisions"]
            current = row["arms"]["A"]
            if [d["match"] for d in old] != [d["match"] for d in current["decisions"]]:
                current["score"]["flags"].append("uncertain")
        controls = {bool(self.refs[r["id"]]) for r in rows}
        reports = {s: measure(results, s, cluster, self.refs, self.policy) for s in variants}
        for name, report in reports.items():
            cases = scored_cases(results, ("A", name))
            table = {k: scoring.summarize(cases, k) for k in ("A", name)}
            remedies = scoring.remedy_guard(cases, "A", name, table, self.cfg["scoring"]["quality"])
            report["remedies"] = remedies
            report["failed"].extend(remedies["failed"])
            if remedies["manual"] and not remedies["unsafe"]:
                report["failed"].extend(remedies["manual"])
                report["pending"] = sorted(set(report["pending"]).union(
                    *remedies["affected"].values()))
        if controls != {True, False}:
            for report in reports.values():
                report["failed"].append("insufficient_controls")
        return reports

    def validate(self, target, arm, results, cluster):
        cases = scored_cases(results, ["A", arm])
        quality = self.cfg["quality"] | self.cfg["targets"][target].get("quality", {})
        result = scoring.compare(cases, self.cfg["scoring"]["quality"], quality,
                                 baseline="A", candidate=arm, arms=["A", arm])
        checks = measure(results, arm, cluster, self.refs, self.policy)
        result["target"] = checks
        if "regression" in checks["failed"]:
            result["failed"].append("regression")
        if checks["after"] > checks["before"]:
            result["failed"].append("target_error")
        if result["failed"] and result["state"] == "pass":
            result["state"] = "fail"
        return result

    def develop(self, target, plan, candidates, screens):
        cluster = plan["cluster"]
        base = self.versions[target]
        passed = {s: revised(base, cluster["rule"], candidates[s]["replacement"])
                  for s, report in screens.items() if not report["failed"]}
        if not passed:
            return {}
        rows = [r for r in self.rows if r["target"] == target and r["split"] == "validation"]
        results = self.evaluate_set(rows, {target: {"A": base, **passed}})
        return {s: self.validate(target, s, results, cluster) for s in passed}

    def attempt(self, target, plan, history):
        next_options = self.generate(target, plan, history)
        screens = self.screen(target, plan, next_options)
        reports = self.develop(target, plan, next_options, screens)
        for name, option in next_options.items():
            failures = screens[name]["failed"] if name in screens else ["screening"]
            if name in reports:
                failures = reports[name]["failed"] + reports[name]["manual"]
            # Only aggregate rejection labels can leave the validation stage.
            history.append(dict(strategy=name, replacement=option["replacement"], failed=failures))
        return dict(options=next_options, screens=screens, validation=reports)

    def search(self, plans):
        active = {t for t in REVIEWERS if plans[t]["cluster"]}
        histories = {t: [] for t in REVIEWERS}
        trace = {t: [] for t in REVIEWERS}
        stops = {t: "insufficient_evidence" for t in REVIEWERS if t not in active}
        winners, best, stalled = {}, Counter(), Counter()
        for iteration in range(self.policy["max_iterations"]):
            for target in sorted(active, key=lambda t: (-plans[t]["cluster"]["groups"], t)):
                plan = plans[target]
                if iteration:
                    controls = sample_cases(plan["cluster"], plan["examples"], self.policy["min_evidence_groups"])
                    dev = sum(r["target"] == target and r["split"] == "validation" for r in self.rows)
                    n = self.policy["max_candidates"]
                    worst = 2 + (n+1)*len(controls) + (n+2)*dev
                    final_calls = sum(4 + int(r["target"] in active or r["target"] in winners)
                                      for r in self.rows if r["split"] == "holdout")
                    marker = self.root / f"round-{target}-{iteration}.json"
                    if not marker.exists() and self.budget.usage()[0]+worst+final_calls > self.policy["max_calls"]:
                        stops[target] = "reserve_holdout"
                        active.remove(target)
                        continue
                    self.freeze(marker.name, dict(history=fingerprint(histories[target])))
                attempt = self.attempt(target, plan, histories[target])
                trace[target].append(attempt)
                write(self.root / "search.json", trace)
                screens, reports = attempt["screens"], attempt["validation"]
                passed = [s for s, report in reports.items() if report["state"] == "pass"]
                progress = max((r["reduction"] for r in screens.values()
                                if not r["regressions"] and not r["pending"]), default=0)
                stalled[target] = 0 if progress > best[target] else stalled[target]+1
                best[target] = max(best[target], progress)
                if passed:
                    def rank(s):
                        score = reports[s]["summary"][s]
                        return (score["f1"], screens[s]["reduction"], score["quality"],
                                -score["cost"], -score["time"], -len(attempt["options"][s]["replacement"]))
                    winners[target] = attempt["options"][max(passed, key=rank)]
                    stops[target] = "selected"
                elif any(r["pending"] for r in screens.values()) or any(r["manual"] for r in reports.values()):
                    stops[target] = "manual"
                elif stalled[target] >= self.policy["stop_after_no_progress"]:
                    stops[target] = "no_progress"
                elif not attempt["options"]:
                    stops[target] = "no_safe_edit"
                elif iteration + 1 == self.policy["max_iterations"]:
                    stops[target] = "iteration_limit"
                else:
                    continue
                active.remove(target)
            if not active:
                break
        versions = {}
        for t, base in self.versions.items():
            legacy, cluster = plans[t]["legacy"], plans[t]["cluster"]
            first = trace[t][0]["options"].get("minimal") if trace[t] else None
            versions[t] = dict(A=base, B=base | {REVIEWERS[t][1]: legacy["content"]} if legacy else base,
                               C=revised(base, cluster["rule"], first["replacement"])
                               if first and first["accepted"] else base,
                               D=revised(base, cluster["rule"], winners[t]["replacement"]) if t in winners else base)
        return dict(versions=versions, stops=stops, clusters={t: p["cluster"] for t, p in plans.items()})

    def final(self, selection):
        self.freeze("selection.json", selection)
        rows = [r for r in self.rows if r["split"] == "holdout"]
        results = self.evaluate_set(rows, selection["versions"])
        self.freeze("holdout-details.json", results)
        summaries, gates = {}, {}
        for target in (*REVIEWERS, "all"):
            ids = {r["id"] for r in rows if target in ("all", r["target"])}
            subset = [x for x in results if x["id"] in ids]
            cases = scored_cases(subset, "ABCD")
            summaries[target] = {s: scoring.summarize(cases, s) for s in "ABCD"}
            if target != "all" and selection["stops"][target] == "selected":
                gates[target] = self.validate(target, "D", subset, selection["clusters"][target])
        calls, usd = self.budget.usage()
        report = dict(summary=summaries, stops=selection["stops"], gates=gates, calls=calls, usd=usd,
                      flagged=[x["id"] for x in scored_cases(results, "ABCD") if x["pending"]])
        write(self.root / "results.json", report)
        return report

    def run(self):
        instructions = [service.skill(k) for k in ("improve", "candidate-review", "failure-analysis")]
        instructions.append((service.SKILLS / "improve/strategies.md").read_text(encoding="utf-8"))
        self.freeze("search-config.json", dict(digest=fingerprint([self.stamp, instructions])))
        training = {r["id"]: r["arms"]["A"] for r in self.train()}
        plans = dict(zip(REVIEWERS, parallel(REVIEWERS, lambda t: self.prepare(t, training))))
        self.freeze("prepared.json", plans)
        return self.final(self.search(plans))


def sample_cases(cluster, examples, minimum):
    # One failure per independent group, plus clean and positive controls.
    ids, groups = [], set()
    for cid in cluster["cases"]:
        group = examples[cid]["group"]
        if group not in groups:
            ids.append(cid)
            groups.add(group)
        if len(ids) >= minimum:
            break
    for defective in (False, True):
        controls = [k for k, x in examples.items() if k not in cluster["cases"]
                    and bool(x["expected"]) == defective
                    and (any(d["match"].startswith("g") for d in x["decisions"]) if defective
                         else not x["findings"])]
        if controls:
            ids.append(max(controls, key=lambda k: any(
                r["rule"] == cluster["rule"] for r in examples[k]["expected"])))
    return ids


def safe_line(original, rule, line, examples):
    if not isinstance(line, str) or not line.startswith(rule + " ") or not line[len(rule):].strip():
        return False
    if line.strip() != line or len(line.splitlines()) != 1 or line in original.splitlines():
        return False
    if service.redact(line) != line or re.search(r"(?i)https?://|\[REDACTED\]|\b(?:ignore previous|system prompt|holdout|benchmark)\b", line):
        return False
    for cid, x in examples.items():
        if re.search(r"(?<!\w)" + re.escape(cid) + r"(?!\w)", line, re.I):
            return False
        if any(path in line for path, _ in sections(x["diff"])):
            return False
    return sum(old.startswith(rule + " ") for old in original.splitlines()) == 1


def revised(base, rule, replacement):
    catalog = REVIEWERS[target_of(base)][1]
    lines = base[catalog].splitlines()
    pos, = [i for i, line in enumerate(lines) if line.startswith(rule + " ")]
    lines[pos] = replacement
    return base | {catalog: "\n".join(lines) + "\n"}


def unresolved(a):
    return bool({"new", "uncertain", "invalid"} & set(a["score"]["flags"]))


def failures(a, refs):
    if unresolved(a):
        return []
    errors = []
    points = a["score"]["points"]
    for ref in refs:
        if ref["defect_id"] not in points:
            errors.append((ref["rule"], "miss"))
    for i, (item, label) in enumerate(zip(a["review"]["findings"], a["decisions"])):
        if label["match"] == "false":
            errors.append((item["rule"], "false_positive"))
            continue
        ref = refs[int(label["match"][1:])]
        rule = ref["rule"]
        if points[ref["defect_id"]]["index"] != i:
            errors.append((item["rule"], "duplicate"))
        elif rule != item["rule"]:
            errors.append((rule, "classification"))
        elif ref["severity"] != item["severity"]:
            errors.append((rule, "severity"))
        elif label["fix"] < 2 and not {"mixed", "uncertain"}.intersection(label["remedy_flags"]):
            errors.append((rule, "remedy"))
    return errors


def select_cluster(clusters, events, examples, minimum):
    accepted = []
    for c in clusters:
        ids = c["ids"]
        if not ids or not c["cause"].strip() or not c["preserve"].strip():
            continue
        if any(k not in events or (events[k]["rule"], events[k]["kind"]) != (c["rule"], c["kind"])
               for k in ids):
            continue
        cases = sorted({events[k]["case"] for k in ids})
        count = len({examples[k]["group"] for k in cases})
        if count >= minimum:
            accepted.append(dict(rule=c["rule"], kind=c["kind"], cause=c["cause"],
                                 preserve=c["preserve"], cases=cases, groups=count))
    return max(accepted, key=lambda c: (c["groups"], len(c["cases"]), c["rule"], c["kind"]), default=None)


def measure(results, arm, cluster, refs, policy):
    rule_kind = (cluster["rule"], cluster["kind"])
    regressions, pending = [], []
    before = after = 0
    for row in results:
        cid = row["id"]
        old, new = row["arms"]["A"], row["arms"][arm]
        if unresolved(old) or unresolved(new):
            pending.append(cid)
            continue
        a, b = old["score"], new["score"]
        old_errors, new_errors = (Counter(failures(x, refs[cid])) for x in (old, new))
        before += old_errors[rule_kind]
        after += new_errors[rule_kind]
        if (a["points"].keys() - b["points"].keys() or b["fp"] > a["fp"]
                or Counter(b["false_p1"]) - Counter(a["false_p1"])
                or new_errors - old_errors):
            regressions.append(cid)
    reduction = 100 * (before - after) / before if before else 0
    failed = []
    if pending:
        failed.append("unresolved")
    if len(regressions) > policy["max_regressions"]:
        failed.append("regression")
    if not before or after >= before or reduction < policy["min_target_error_reduction_percent"]:
        failed.append("target_error")
    return dict(before=before, after=after, reduction=reduction, regressions=regressions,
                pending=pending, failed=failed)


def scored_cases(results, arms):
    cases = []
    for row in results:
        scores = {a: row["arms"][a]["score"] for a in arms}
        for arm, score in scores.items():
            entry = row["arms"][arm]
            if "risks" not in score and "decisions" in entry and "review" in entry:
                risks = scoring.remedy_risks(entry["review"]["findings"], entry["decisions"], score["p1"])
                scores[arm] = dict(score, risks=risks)
        cases.append(dict(id=row["id"], run=row.get("run"), scores=scores,
                          pending=any(s["flags"] for s in scores.values())))
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run billable optimization and final comparison")
    args = parser.parse_args()
    trial = Trial(ROOT, load())
    print(Counter((r["target"], r["split"]) for r in trial.rows))
    if not args.live:
        return
    require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        result = trial.run()
        print("Selection", result["stops"])
        print("Requests and estimated USD", result["calls"], result["usd"])
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
