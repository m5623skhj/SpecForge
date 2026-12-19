"""v13.9: separate the source quotation from the impact of a finding on v13.7."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import code_diagnostics as diag, expanded, experiment, independent, optimization, portable
from . import preservation as prior, replication, selective
from .core import REVIEW, load, require
from .optimization import fingerprint
from .routing_scale import ScaleBudget

ROOT = experiment.PILOT / "v13.9-impact"
ORIGINAL = "(catalog ID), severity (P1/P2/P3), condition, evidence and fix (short strings)."
EVIDENCE_FORMAT = """{"source":"one verbatim executable line","expected":"required outcome",
"actual":"observed outcome","impact":"concrete consequence for the caller or state"}
Use the same condition for expected and actual. Explain the observable consequence
in impact in your own words. A code quotation alone does not explain the impact.
Keep each field concise, without repeating the quotation."""
FORMAT = """(catalog ID), severity (P1/P2/P3), condition and fix (short strings), and an
evidence object with four separate short strings:
""" + EVIDENCE_FORMAT
FIELDS = ("source", "expected", "actual", "impact")


def candidate(base):
    body = base[REVIEW]
    require(body.count(diag.EVIDENCE) == 1 and body.count(ORIGINAL) == 1, "Expected v13.7 output contract")
    version = base | {REVIEW: body.replace(ORIGINAL, FORMAT)}
    require(portable.changes(base, version) == [REVIEW], "Expected one changed skill")
    return version


def decode(answer):
    """Serialize only supplied text for the existing judge. Never infer missing fields from checks."""
    answer = selective.decode_evidence(answer)
    if not isinstance(answer.get("findings"), list):
        return answer
    findings = []
    for item in answer["findings"]:
        parts = item.get("evidence")
        if isinstance(parts, dict):
            text = "\n".join(f"{key}: {parts[key]}" for key in FIELDS
                             if isinstance(parts.get(key), str) and parts[key].strip())
            item = dict(item, evidence=text, parts=parts)
        findings.append(item)
    return dict(answer, findings=findings)


def evaluate(trial, version, row, saved):
    number = saved["run"]
    local = prior.scoped(trial, row, number)
    fresh, checks = selective.review_once(local, row, version, number, decode=decode)
    result = compare_pair(local, row, number, saved["arms"]["C"]["review"], fresh)
    return dict(result, checks=checks)


def compare_pair(local, row, number, control, fresh):
    reviews = [control, fresh]
    shift = (int(row["sha256"][:8], 16) + number) % 2
    labels = {arm: f"arm{(i + shift) % 2}" for i, arm in enumerate(replication.ARMS)}
    blind = dict(zip(labels.values(), reviews, strict=True))
    result = local.evaluate_reviews(row, blind, labels, number, None)
    return dict(result, run=number, group=row["group"], target=prior.TARGET, split="validation")


def diagnostics(results):
    """Compare impact on identical detected defects, retaining unmatched losses separately in the gate."""
    counts = Counter()
    transitions = Counter()
    for row in results:
        arms = row["arms"]
        for item in arms["C"]["review"]["findings"]:
            parts = item.get("parts", {})
            counts["findings"] += 1
            for key in FIELDS:
                counts[key] += int(isinstance(parts.get(key), str) and bool(parts[key].strip()))
        a, c = (arms[k]["score"]["points"] for k in replication.ARMS)
        for defect in a.keys() & c.keys():
            left = arms["A"]["decisions"][a[defect]["index"]]["impact"]
            right = arms["C"]["decisions"][c[defect]["index"]]["impact"]
            transitions[f"{left}->{right}"] += 1
    return dict(fields=dict(counts), matched_impact=dict(transitions))


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.verify_only = not (prepare or live)
    versions, panel, rows, runs, controls, archive = selective.frozen_panel(trial, cfg)
    version = candidate(versions["C"])
    policy = trial.policy["replication"]
    limits = dict(max_calls=2 * len(controls), max_usd=policy["max_usd"])
    require(limits["max_calls"] <= policy["max_calls"], "Replication call budget exceeded")
    trial.freeze("protocol.json", dict(controls=fingerprint(controls), panel=fingerprint(panel),
                                      base=fingerprint(versions["C"]), version=version, limits=limits))
    print("Verified control pairs", len(controls), limits, flush=True)
    if prepare:
        return
    # ScaleBudget adds one slot for an inspected incomplete call. Keep it within the frozen cap.
    reserved = int((root / "incomplete.json").is_file())
    require(reserved <= policy["max_rechecks"], "No retry allowed")
    budget = dict(limits, max_calls=limits["max_calls"] - reserved)
    trial.budget = ScaleBudget(root, budget, limits, offline=not live)
    results = []
    for i in runs:
        def review(cid):
            return evaluate(trial, version, rows[cid], archive[i, cid])

        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(review, rows))
        trial.freeze(f"round-{i}.json", batch)
        results.extend(batch)
        print("Round", i, "usage", trial.budget.usage(), flush=True)
    report = independent.report(results, trial.refs, cfg)
    trial.freeze("comparison.json", report)
    trial.freeze("rules.json", selective.rule_counts(results, trial.refs, replication.ARMS))
    trial.freeze("impact.json", diagnostics(results))
    print(report["gate"]["state"], report["counts"], report["total"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Verify controls and freeze the candidate offline")
    mode.add_argument("--live", action="store_true", help="Billable reviews and joint blind grading")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()
