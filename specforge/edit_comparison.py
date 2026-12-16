"""v13.3: compare portable catalog edits with one frozen baseline, offline by default."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import copy

from . import expanded, experiment, optimization, portable, replication
from . import preservation as prior
from .core import load, require
from .experiment import read
from .optimization import fingerprint

ROOT = experiment.PILOT / "v13.3"
METHODS = ("rewrite", "delete", "clarify")
OPERATIONS = {
    "delete": """Delete only a redundant word or contiguous phrase from the existing rule.
Use only the remaining original words in their original order with unchanged punctuation.
Keep the ID and both boundary and empty inputs. Consider redundancy with SKILL.md.
Return the complete shortened rule, without adding any text.""",
    "clarify": """Copy the original rule verbatim including its final period, then append a space
and one concise sentence clarifying the criterion for applying it. Keep it on one line.""",
}


def line(version):
    original, = [s for s in version[prior.CATALOG].splitlines() if s.startswith(prior.RULE + " ")]
    return original


def check_edit(base, version, method):
    """Constrain the operation before any validation diff can be reviewed."""
    original, edited = line(base), line(version)
    require(portable.changes(base, version) == [prior.CATALOG] and
            optimization.revised(base, prior.RULE, edited) == version, "Unexpected catalog changes")
    if method == "delete":
        words, new = original.split(), edited.split()
        gap = len(words) - len(new)
        require(gap > 0 and {"boundary", "empty"} <= set(new)
                and any(words[:i] + words[i+gap:] == new for i in range(1, len(new)+1)),
                "Deletion must only remove a contiguous phrase and keep both input classes")
    elif method == "clarify":
        require(edited.startswith(original + " ") and edited[len(original):].strip(),
                "Clarification must preserve the original rule")
    else:
        require(method == "rewrite" and not edited.startswith(original), "Expected a rewrite")


def source(trial, old):
    """Reconstruct the v13.2 training inputs and replay only its generation and control requests."""
    profile, names, examples, rows = prior.prepare_plan(trial, old["sources"])
    trial.snapshot = profile["snapshot"]
    base = trial.versions[prior.TARGET]
    require(old["base"] == base and old["profile"] == fingerprint(profile)
            and old["sources"] == names and old["inputs"] == fingerprint(examples)
            and old["panel"] == fingerprint(rows) and old["snapshot"] == trial.snapshot
            and old["config"] == fingerprint(trial.cfg) and old["rubric"] == fingerprint(trial.prompt)
            and old["model"] == trial.model and old["judge"] == trial.judge
            and old["target"] == prior.CLUSTER, "Incompatible v13.2 experiment")
    replay = copy(trial)
    replay.budget = experiment.Budget(prior.ROOT / "ledger", {}, offline=True)
    rewrite, reason = prior.make_candidate(replay, examples)
    require(read(prior.ROOT / "candidate.json") == dict(version=rewrite, reason=reason), "Rewrite changed")
    check_edit(base, rewrite, "rewrite")
    controls = []
    for run in range(1, old["runs"]+1):
        saved = read(prior.ROOT / f"round-{run}.json")
        batch = []
        for r, case in zip(rows, saved, strict=True):
            review = prior.scoped(replay, r, run).reviewer(r, base, run=run, keep_incomplete=True)
            require(case["id"] == r["id"] and case["run"] == run and case["arms"]["A"]["review"] == review
                    and review["model"] == trial.snapshot, "Changed baseline review")
            batch.append(review)
        controls.append(batch)
    return examples, rows, controls, rewrite


def evaluate(trial, versions, row, control, run, index):
    local = prior.scoped(trial, row, run)
    offset = (index + run - 1) % len(METHODS)
    order = METHODS[offset:] + METHODS[:offset]
    reviews = {"A": control}
    for method in order:
        reviews[method] = local.reviewer(row, versions[method], run=run, keep_incomplete=True)
    # Rotate anonymous labels; the judge sees neither the technique nor any previous score.
    names = ("A", *METHODS)
    labels = {k: f"arm{(i+run+index) % len(names)}" for i, k in enumerate(names)}
    anonymous = {labels[k]: reviews[k] for k in names}
    result = local.evaluate_reviews(row, anonymous, labels, run, None)
    return dict(result, run=run, group=row["group"], target=prior.TARGET, split="validation")


def retention(results, refs, method, rule=None):
    """Only a hit on the same defect in the same PR and round is a retained hit."""
    expected = kept = lost = gained = 0
    for r in results:
        keys = {ref["defect_id"] for ref in refs[r["id"]] if rule is None or ref["rule"] == rule}
        before, after = [keys & r["arms"][k]["score"]["points"].keys() for k in ("A", method)]
        expected += len(keys)
        kept += len(before & after)
        lost += len(before - after)
        gained += len(after - before)
    return dict(expected=expected, kept=kept, lost=lost, gained=gained,
                percent=100*kept/(kept+lost) if kept+lost else None)


def report(results, refs, cfg):
    comparisons = {}
    for method in METHODS:
        pairs = [dict(r, arms=dict(A=r["arms"]["A"], C=r["arms"][method])) for r in results]
        comparisons[method] = dict(
            gate=replication.compare(pairs, refs, prior.CLUSTER, cfg),
            clean=prior.clean_movement(pairs, refs),
            target=retention(results, refs, method, prior.RULE),
            total=retention(results, refs, method))
    counts = {}
    for key in ("A", *METHODS):
        entries = [r["arms"][key] for r in results]
        false = [item["rule"] for a in entries for item, d in
                 zip(a["review"]["findings"], a["decisions"], strict=True) if d["match"] == "false"]
        counts[key] = dict(confirmed=len(false), target=false.count(prior.RULE),
                           pending=sum(map(optimization.unresolved, entries)))
    return dict(comparisons=comparisons, counts=counts)


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select only one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.budget.offline = True
    trial.verify_only = not (live or prepare)
    old = read(prior.ROOT / "protocol.json")
    examples, rows, controls, rewrite = source(trial, old)
    policy = trial.policy["replication"]
    calls = len(OPERATIONS) + len(rows) * old["runs"] * (len(METHODS)+1)
    require(calls <= min(policy["max_calls"], trial.policy["max_calls"]), "Call budget exceeded")
    limits = dict(max_calls=calls, max_usd=old["limits"]["max_usd"])
    prompts = {k: prior.INSTRUCTIONS.replace("strategy minimal", "strategy " + k) + "\n" + v
               for k, v in OPERATIONS.items()}
    trial.freeze("protocol.json", dict(source=fingerprint(old), controls=fingerprint(controls),
                                       rewrite=fingerprint(rewrite), prompts=prompts, limits=limits))
    if prepare:
        print("Prepared", len(rows), "validation PRs,", old["runs"], "rounds", limits)
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    versions = {"rewrite": rewrite}
    for method, prompt in prompts.items():
        candidate, reason = prior.make_candidate(trial, examples, strategy=method, instructions=prompt)
        check_edit(old["base"], candidate, method)
        require(candidate not in versions.values(), "Duplicate strategy")
        versions[method] = candidate
        trial.freeze(method + ".json", dict(version=candidate, reason=reason))
    trial.freeze("versions.json", versions)
    print("All edits frozen", flush=True)
    results = []
    for i, batch in enumerate(controls, 1):
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            def compare_one(j):
                return evaluate(trial, versions, rows[j], batch[j], i, j)
            graded = list(pool.map(compare_one, range(len(rows))))
        trial.freeze(f"round-{i}.json", graded)
        results.extend(graded)
        print("Round", i, "usage", trial.budget.usage(), flush=True)
    summary = report(results, trial.refs, cfg)
    trial.freeze("comparison.json", summary)
    for method, detail in summary["comparisons"].items():
        print(method, detail["gate"]["state"], detail["clean"], detail["target"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Generate and compare edits via the billable API")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
