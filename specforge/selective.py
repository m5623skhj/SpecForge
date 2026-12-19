"""v13.8: limit separate evidence extraction to two rules, one review per original PR."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import copy

from . import code_diagnostics as diag, expanded, experiment, independent, optimization, portable, targets
from . import preservation as prior
from .core import REVIEW, load, require
from .optimization import fingerprint

PILOTS = tuple(experiment.PILOT / name for name in ("v13.8-selective", "v13.8-structured", "v13.8-scoped"))
ROOT = experiment.PILOT / "v13.8-rule-evidence"
RULES = {"COMMON-02": "state_integrity", "PROJECT-01": "project_contract"}
ARMS = ("v13.6", "v13.7", "v13.8")
SCOPE = """
Always include state_integrity and project_contract before contract.
state_integrity (COMMON-02): quote the failure/cleanup obligation and the resource
or state modifications. Use null if the code has no such state or resource.
project_contract (PROJECT-01): quote an explicit repository-specific convention
and its implementation. Use null when there is no such convention.
For ordinary boundary, concurrency and language checks, retain the original
contract and behavior check. Never gate these findings on either extra field.
Only inside state_integrity and project_contract, apply this evidence method:
"""
SOURCES = "".join(
    f'"{field}":{{"requirement":["verbatim specification comment"],"implementation":["verbatim code line"]}},'
    for field in RULES.values())


def candidate(previous, evidence):
    """Attach v13.7 extraction instructions to the selected rows of frozen v13.6."""
    require(diag.evidence_candidate(previous) == evidence, "Expected matching diagnostic reviewers")
    body = previous[REVIEW]
    for rule, field in RULES.items():
        rows = [s for s in body.splitlines() if s.startswith(f"- {rule} | ")]
        require(len(rows) == 1 and rows[0].count(" | ") == 3, "Missing or ambiguous rule")
        head, contrast = rows[0].rsplit(" | ", 1)
        body = body.replace(rows[0], f"{head}. Use separate evidence in {field} for this rule | {contrast}")
    scoped = diag.STRUCTURED.replace('"contract":', SOURCES + '"contract":') + SCOPE + diag.EVIDENCE_METHOD
    version = previous | {REVIEW: body.replace(diag.STRUCTURED, scoped)}
    require(portable.changes(previous, version) == [REVIEW], "Expected one changed skill")
    return version


def decode_evidence(answer):
    """Read a list of quoted lines as one text field, preserving the raw ledger."""
    if not isinstance(answer.get("findings"), list):
        return answer
    findings = []
    for finding in answer["findings"]:
        lines = finding.get("evidence")
        if isinstance(lines, list) and lines and all(isinstance(s, str) for s in lines):
            finding = dict(finding, evidence="\n".join(lines))
        findings.append(finding)
    return dict(answer, findings=findings)


def review_once(local, row, version, number, *, decode=decode_evidence):
    """Retry only a missing findings field, never a valid empty or poorly graded review."""
    try:
        return diag.review(local, row, version, number, decode=decode)
    except KeyError as exc:
        if exc.args != ("findings",) or local.policy["replication"]["max_rechecks"] < 1:
            raise
    retry = copy(local)

    class RetryBudget:
        def call(self, name, *args):
            return local.budget.call("missing-findings-" + name, *args)

    retry.budget = RetryBudget()
    review, checks = diag.review(retry, row, version, number, decode=decode)
    for record in checks.values():
        record["retry"] = "missing-findings"
    return review, checks


def evaluate(trial, version, row, saved):
    number = saved["run"]
    local = prior.scoped(trial, row, number)
    fresh, checks = review_once(local, row, version, number)
    reviews = [saved["arms"][k]["review"] for k in ("A", "C")] + [fresh]
    # Rotate opaque labels; the judge receives only the original diff, references and findings.
    shift = (int(row["sha256"][:8], 16) + number) % len(ARMS)
    labels = {arm: f"arm{(i + shift) % len(ARMS)}" for i, arm in enumerate(ARMS)}
    blind = dict(zip(labels.values(), reviews, strict=True))
    result = local.evaluate_reviews(row, blind, labels, number, None)
    return dict(result, run=number, group=row["group"], target=prior.TARGET, split="validation", checks=checks)


def comparisons(results, refs, cfg, arms=ARMS):
    reports = {}
    for i, left in enumerate(arms):
        for right in arms[i+1:]:
            pairs = [dict(r, arms={"A": r["arms"][left], "C": r["arms"][right]}) for r in results]
            reports[f"{left}-{right}"] = independent.report(pairs, refs, cfg)
    return reports


def evidence_index(results, rows):
    """Audit provenance after grading. Missing citations never suppress a finding."""
    files = {r["id"]: dict(targets.sections(r["text"])) for r in rows}
    index = []
    for rule, field in RULES.items():
        records = []
        for result in results:
            checks = {}
            for path, record in result["checks"].items():
                item = record["check"].get(field)
                section = files[result["id"]][path]
                source = item if isinstance(item, dict) else {}
                checks[path] = dict(check=source, evidence=diag.evidence_locations(section, source))
            records.append(dict(id=result["id"], run=result["run"], checks=checks))
        for item in diag.evidence_index(records, rows):
            index.append(dict(item, rule=rule))
    return index


def rule_counts(results, refs, arms=ARMS):
    """Count misses by the reference rule and confirmed false claims by the reported rule."""
    expected = Counter(ref["rule"] for row in results for ref in refs[row["id"]])
    counts = {}
    for arm in arms:
        missed, false = Counter(), Counter()
        for row in results:
            entry = row["arms"][arm]
            missed.update(ref["rule"] for ref in refs[row["id"]]
                          if ref["defect_id"] not in entry["score"]["points"])
            false.update(f["rule"] for f, d in zip(entry["review"]["findings"], entry["decisions"], strict=True)
                         if d["match"] == "false")
        counts[arm] = {k: dict(expected=expected[k], missed=missed[k], false=false[k])
                       for k in sorted(expected.keys() | false.keys())}
    return counts


def remaining(policy, pairs, pilots):
    # Include even unanswered requests at the full reserved cost.
    calls, spent = map(sum, zip(*(p.usage() for p in pilots)))
    limits = dict(max_calls=min(2*pairs, policy["max_calls"])-calls, max_usd=round(policy["max_usd"]-spent, 9))
    require(limits["max_calls"] >= pairs and limits["max_usd"] > 0, "Insufficient review budget")
    return limits


def frozen_panel(trial, cfg):
    """Replay both frozen controls offline and require exact coverage of the paired panel."""
    versions, old = independent.frozen_versions(trial, evidence=True)
    panel = independent.panel(independent.FIFTY_ROOT, trial, evidence=True, fifty=True)
    rows = {r["id"]: r for r in panel}
    controls = independent.run(independent.FIFTY_ROOT, cfg, fifty=True)
    runs = range(1, old["runs"] + 1)
    archive = {(s["run"], s["id"]): s for s in controls}
    require(len(controls) == len(archive) and set(archive) == {(i, cid) for i in runs for cid in rows},
            "Unpaired historical reviews")
    return versions, panel, rows, runs, controls, archive


def run(root, cfg, *, prepare=False, live=False, sample=False):
    require(not (prepare and live), "Select one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.verify_only = not (prepare or live)
    versions, panel, rows, runs, controls, archive = frozen_panel(trial, cfg)
    version = candidate(versions["A"], versions["C"])
    policy = trial.policy["replication"]
    limits = remaining(policy, len(controls), [experiment.Budget(p / "ledger", {}, offline=True) for p in PILOTS])
    trial.freeze("protocol.json", dict(controls=fingerprint(controls), panel=fingerprint(panel),
                                       version=version, rules=list(RULES), limits=limits))
    print("Verified control pairs", len(controls), limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    if sample:
        # Cache this fixed prefix as part of round one, without requesting any grades yet.
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            prefix = list(rows.values())[:12]
            checks = list(pool.map(lambda r: review_once(prior.scoped(trial, r, 1), r, version, 1)[1], prefix))
        records = [x["check"] for group in checks for x in group.values()]
        print("Sample files", len(records), {k: sum(bool(x.get(k)) for x in records) for k in RULES.values()})
        return
    results = []
    for i in runs:
        def review(cid):
            return evaluate(trial, version, rows[cid], archive[i, cid])

        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(review, rows))
        trial.freeze(f"round-{i}.json", batch)
        results.extend(batch)
        print("Round", i, "usage", trial.budget.usage(), flush=True)
    reports = comparisons(results, trial.refs, cfg)
    trial.freeze("comparison.json", reports)
    trial.freeze("rules.json", rule_counts(results, trial.refs))
    trial.freeze("evidence-index.json", evidence_index(results, panel))
    for label, report in reports.items():
        print(label, report["gate"]["state"], report["counts"], report["total"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    parser.add_argument("--sample", action="store_true", help="Inspect only the first 12 reviews")
    mode.add_argument("--live", action="store_true", help="Billable reviews and joint blind grading")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()
