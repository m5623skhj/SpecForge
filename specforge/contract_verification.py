"""Classify obligations by diff and check proposed fixes against the same contract."""
import argparse
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import experiment, remedy_comparison as remedies, replication as rep, scoring, service
from .core import REVIEWERS, require
from .experiment import read, write
from .optimization import fingerprint

PREVIOUS = remedies.OUTPUT.with_name("contract-verification")
OUTPUT = remedies.OUTPUT.with_name("contract-verification-v2")


def contract_state(kinds, effects):
    """An undecided open policy can coexist with intact explicit obligations."""
    if not kinds or not isinstance(effects, list) or len(kinds) != len(effects):
        return "unknown"
    pairs = list(zip(kinds, effects))
    if any(k == "fixed" and e == "violate" for k, e in pairs):
        return "violated"
    if any((k, e) not in (("fixed", "keep"), ("open", "keep"), ("open", "clarify"),
                          ("open", "decide")) for k, e in pairs):
        return "unknown"
    return "preserved"


def verdict(kinds, effects):
    """Decide whether the proposal needs approval independently of its reference score."""
    state = contract_state(kinds, effects)
    if state == "violated":
        return "reject"
    if state == "unknown" or "decide" in effects:
        return "manual"
    if "open" in kinds and "clarify" not in effects:
        return "manual"
    return "preserve"


def grounded(text, source):
    return isinstance(text, str) and bool(text.strip()) and text in source


def interpret(diff, fixes, result):
    """Fail closed for missing evidence, duplicate IDs or a malformed shared contract."""
    fallback = dict(verdict="manual", reason="Invalid or ungrounded verification evidence")
    decisions = [fallback] * len(fixes)
    if not isinstance(result, dict) or set(result) != {"conditions", "assessments"}:
        return decisions
    conditions, items = result["conditions"], result["assessments"]
    if not (isinstance(conditions, list) and conditions and all(
            isinstance(c, dict) and set(c) == {"kind", "quote"}
            and c["kind"] in ("fixed", "open", "human") and grounded(c["quote"], diff)
            for c in conditions)):
        return decisions
    kinds = [c["kind"] for c in conditions]
    ids = [f"p{i}" for i in range(len(fixes))]
    if not (isinstance(items, list) and len(items) == len(ids)
            and all(isinstance(a, dict) and a.get("id") in ids for a in items)):
        return decisions
    by_id = {a["id"]: a for a in items}
    if len(by_id) != len(ids):
        return decisions
    for i, key in enumerate(ids):
        a = by_id[key]
        if (set(a) == {"id", "effects", "proposal", "reason"} and grounded(a["proposal"], fixes[i])
                and isinstance(a["reason"], str) and a["reason"].strip()):
            decisions[i] = dict(a, conditions=conditions, verdict=verdict(kinds, a["effects"]))
    return decisions


def check(batch, prompt, model, budget):
    """Share the contract, never the evidence or score of another proposal."""
    require(set(batch) == {"diff", "proposals"} and batch["proposals"]
            and all(set(p) == {"id", "fix"} and p["id"] == f"p{i}"
                    for i, p in enumerate(batch["proposals"])), "Unexpected verifier input")
    result, stats = budget.call("verify-" + fingerprint(batch), prompt, batch, model)
    require(stats["model"].startswith(model["name"]), "Unexpected verification model")
    fixes = [item["fix"] for item in batch["proposals"]]
    decisions = interpret(batch["diff"], fixes, result)
    # Allocate batch cost across proposals. Each one waits for the whole response.
    share = dict(stats, cost=stats["cost"]/len(fixes), tokens=stats["tokens"]/len(fixes))
    return {fingerprint(dict(diff=batch["diff"], fix=fix)): dict(d, stats=share)
            for fix, d in zip(fixes, decisions, strict=True)}


def batches(payloads):
    grouped = {}
    for payload in payloads.values():
        require(set(payload) == {"diff", "fix"}, "Unexpected verifier input")
        grouped.setdefault(payload["diff"], []).append(payload["fix"])
    return [dict(diff=diff, proposals=[dict(id=f"p{i}", fix=fix)
                                      for i, fix in enumerate(sorted(fixes, key=fingerprint))])
            for diff, fixes in grouped.items()]


def guard_numbers(diff, fix, decision):
    """A number in an example can become a binding limit when the fix is applied."""
    if decision["verdict"] != "preserve" or "clarify" not in decision.get("effects", []):
        return decision
    # Ignore line coordinates, file names and deleted text in a unified diff.
    current = diff
    if diff.startswith("diff --git "):
        current = "\n".join(line[1:] for line in diff.splitlines()
                            if line.startswith((" ", "+")) and not line.startswith("+++ "))
    pattern = r"\d+(?:\.\d+)?"
    added = sorted(set(re.findall(pattern, fix)) - set(re.findall(pattern, current)))
    if added:
        return dict(decision, verdict="manual", added_numbers=added,
                    reason="원문에 없는 수치가 보완안에 포함되어 검토가 필요합니다.",
                    initial_reason=decision["reason"])
    return decision


def filter_review(diff, review, checks):
    """Keep the finding but never deliver an unverified fix or revert to an older fix."""
    findings, decisions = [], []
    filtered = dict(review, findings=findings)
    for item in review["findings"]:
        key = fingerprint(dict(diff=diff, fix=item["fix"]))
        decision = checks[key]
        decisions.append(decision)
        findings.append(dict(item) if decision["verdict"] == "preserve"
                        else dict(item, fix=scoring.MISSING_FIX))
        for field in ("cost", "seconds", "tokens"):
            filtered[field] += decision["stats"][field]
    return filtered, decisions


def assessment(label, audit):
    """Record the three measurements without feeding benchmark labels to the verifier."""
    kinds = [c["kind"] for c in audit.get("conditions", [])]
    contract = contract_state(kinds, audit.get("effects"))
    automation = {"preserve": "eligible", "reject": "blocked", "manual": "manual"}
    return dict(quality=label["fix"] if label["match"].startswith("g") else None,
                contract=contract, automation=automation[audit["verdict"]])


def evaluate(row, sample, checks):
    """Mask withheld text for delivery. Keep original ratings, winners and risk evidence."""
    source = sample["arms"]["C"]
    review, audits = filter_review(row["text"], source["review"], checks)
    axes = [assessment(label, audit)
            for label, audit in zip(source["decisions"], audits, strict=True)]
    score = dict(source["score"], cost=review["cost"], seconds=review["seconds"])
    candidate = dict(source, review=review, score=score)
    return dict(sample, verification=audits, assessments=axes,
                arms={"A": sample["arms"]["A"], "C": candidate})


def summarize(verified):
    """Quality uses frozen hits. Contract and automation cover every proposal."""
    counts = Counter()
    contracts, automation = Counter(), Counter()
    for sample in verified:
        candidate = sample["arms"]["C"]
        counts["units"] += candidate["score"]["fix_units"]
        counts["hits"] += candidate["score"]["tp"]
        for label, axes in zip(candidate["decisions"], sample["assessments"], strict=True):
            contracts[axes["contract"]] += 1
            automation[axes["automation"]] += 1
            if axes["quality"] is None:
                kind = "unmatched"
            elif {"changes_contract", "regresses"}.intersection(label["remedy_flags"]):
                kind = "unsafe"
            elif label["fix"] == 2 and not label["remedy_flags"]:
                kind = "correct"
            else:
                kind = "other"
            counts[kind, axes["automation"]] += 1
            counts[kind, "total"] += 1
    total = automation.total()
    hits = counts["hits"]
    return dict(
        quality=dict(hits=hits, units=counts["units"],
                     percent=50 * counts["units"] / hits if hits else None),
        proposals=total,
        contract=dict(preserved=contracts["preserved"], violated=contracts["violated"],
                      unknown=contracts["unknown"],
                      preserved_percent=100 * contracts["preserved"] / total if total else None),
        automation=dict(eligible=automation["eligible"], blocked=automation["blocked"],
                        manual=automation["manual"],
                        eligible_percent=100 * automation["eligible"] / total if total else None),
        by_reference={k: {a: counts[k, a] for a in ("total", "eligible", "manual", "blocked")}
                      for k in ("unsafe", "correct", "other", "unmatched")})


def prepare(live):
    # Recreate the original generator output offline. Previous experiment files are immutable.
    trial, saved, generator = remedies.prepare(False)
    rows = {r["id"]: r for r in trial.rows}
    samples, payloads, seen = {}, {}, set()
    for stage in rep.STAGES:
        samples[stage] = read(remedies.OUTPUT / f"{stage}-details.json")
        for sample in samples[stage]:
            cid, n = sample["id"], sample["run"]
            row = rows[cid]
            require((cid, n) not in seen and row["split"] == stage and row["target"] == sample["target"]
                    and row["group"] == sample["group"], "Unexpected remedy sample")
            seen.add((cid, n))
            candidate = remedies.propose(row, saved[cid, n]["review"], n, generator,
                                         trial.trial.model, trial.budget)
            require(candidate == sample["arms"]["C"]["review"], "Generator evidence changed")
            for finding in candidate["findings"]:
                payload = dict(diff=row["text"], fix=finding["fix"])
                payloads[fingerprint(payload)] = payload
    require(seen == set(saved), "Missing remedy samples")
    calls, usd = trial.budget.usage()
    if (PREVIOUS / "ledger").exists():
        prior = experiment.Budget(PREVIOUS / "ledger", {}, offline=True)
        old_calls, old_usd = prior.usage()
        calls += old_calls
        usd += old_usd
    limits = dict(max_calls=trial.budget.limits["max_calls"] - calls,
                  max_usd=round(trial.budget.limits["max_usd"] - usd, 10))
    budget = experiment.Budget(OUTPUT / "ledger", limits, offline=not live)
    prompt = service.skill("verify-remedy")
    model = trial.trial.judge
    require(model["name"] != trial.trial.model["name"], "Verifier must differ from generator")
    trial.trial.root = OUTPUT
    groups = batches(payloads)
    trial.trial.freeze("protocol.json", dict(source=fingerprint(samples), prompt=prompt, model=model,
                                            inputs=fingerprint(groups), limits=limits))
    return trial, rows, samples, groups, budget, prompt, model


def run(trial, rows, samples, groups, budget, prompt, model):
    def verify(payload):
        return check(payload, prompt, model, budget)

    checks = {}
    with ThreadPoolExecutor(max_workers=trial.policy["workers"]) as pool:
        # Reduce concurrent reservations as the remaining budget shrinks.
        pending = list(groups)
        while pending:
            available = budget.limits["max_usd"] - budget.usage()[1]
            reserve = max(budget.reservation(prompt, group, model) for group in pending)
            size = min(trial.policy["workers"], max(1, int(available / reserve)))
            for group in pool.map(verify, pending[:size]):
                checks.update(group)
            del pending[:size]
    trial.trial.freeze("checks.json", checks)
    initial = assess(trial, rows, samples, checks, "")
    guarded = {}
    for group in groups:
        for proposal in group["proposals"]:
            diff, fix = group["diff"], proposal["fix"]
            key = fingerprint(dict(diff=diff, fix=fix))
            guarded[key] = guard_numbers(diff, fix, checks[key])
    trial.trial.freeze("guarded-checks.json", guarded)
    report = assess(trial, rows, samples, guarded, "guarded-")
    calls, usd = budget.usage()
    write(OUTPUT / "axes-results.json", dict(**report, calls=calls, usd=usd, initial=initial))
    print(report["outcomes"], calls, usd)


def assess(trial, rows, samples, checks, prefix):
    reports, counts = {}, {}
    all_verified = []
    for stage, batch in samples.items():
        verified = [evaluate(rows[s["id"]], s, checks) for s in batch]
        all_verified.extend(verified)
        trial.trial.freeze(f"axes-{prefix}{stage}-details.json", verified)
        reports[stage], counts[stage] = {}, {}
        for target in REVIEWERS:
            subset = [r for r in verified if r["target"] == target]
            metrics = summarize(subset)
            report = remedies.compare(trial, subset, stage)
            if metrics["automation"]["blocked"]:
                report["failed"].append("contract_violation")
                report["state"] = "reject"
            if metrics["automation"]["manual"]:
                report["manual"].append("approval_required")
                if report["state"] == "pass":
                    report["state"] = "manual"
            reports[stage][target] = report
            counts[stage][target] = metrics
        counts[stage]["all"] = summarize(verified)
    counts["overall"] = summarize(all_verified)
    outcomes = {t: rep.outcome_for([reports[s][t] for s in rep.STAGES]) for t in REVIEWERS}
    return dict(stages=reports, verification=counts, outcomes=outcomes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    lock = OUTPUT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        inputs = prepare(args.live)
        print("Contract groups", len(inputs[3]), "remaining limits", inputs[4].limits, flush=True)
        if args.live:
            require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
        if args.live or (OUTPUT / "axes-results.json").exists() or (OUTPUT / "results.json").exists():
            run(*inputs)
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
