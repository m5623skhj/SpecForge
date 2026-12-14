"""Training-only repeatability and objective estimates, separate from release decisions."""
from collections import Counter
import json
import re


METRICS = {
    "miss": "recall", "false_positive": "precision", "duplicate": "duplicate_rate",
    "classification": "rule_accuracy", "severity": "severity_accuracy", "remedy": "remedy_percent",
}


def observations(runs, refs, failures, unresolved):
    """Each run votes at most once per PR, rule and error type, regardless of finding count."""
    cases, totals = {}, {}
    for name, entries in runs.items():
        totals[name] = {k: sum(a["score"][k] for a in entries.values()) for k in ("tp", "fp", "fn")}
    for cid in next(iter(runs.values())):
        counts, signatures, judged = Counter(), set(), {}
        disputed = False
        for entries in runs.values():
            a = entries[cid]
            signatures.add(tuple(a["score"][k] for k in ("tp", "fp", "fn")))
            if unresolved(a):
                disputed = True
                continue
            # A changed judgment of an identical review is not a new model error.
            review = json.dumps(a["review"]["findings"], sort_keys=True)
            decisions = tuple((d["match"], d.get("fix"), tuple(sorted(d.get("remedy_flags", []))))
                              for d in a["decisions"])
            if judged.setdefault(review, decisions) != decisions:
                disputed = True
            counts.update(set(failures(a, refs[cid])))
        cases[cid] = dict(changed=len(signatures) > 1, disputed=disputed, counts=counts)
    return cases, totals


def recurrence(case, key, runs, policy):
    count = case["counts"][key]
    if case["disputed"]:
        return "disputed"
    if runs < policy["window_runs"]:
        return "insufficient_history"
    if count >= policy["required_runs"]:
        return "repeated"
    return "recheck" if count > 1 else "isolated"


def restrict_cluster(original, ids, examples):
    """Keep the original mechanism but not sentences citing excluded training cases."""
    excluded = set(original["cases"]) - set(ids)
    cluster = dict(original, cases=ids, groups=len({examples[c]["group"] for c in ids}))
    if excluded:
        pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, excluded)) + r")(?!\w)", re.I)
        for field in ("cause", "preserve"):
            cluster[field] = " ".join(s for s in re.split(r"(?<=[.!?])\s+", original[field])
                                      if not pattern.search(s))
    return cluster


def metric_estimate(cluster, examples, training, refs, failures):
    """Estimate one corrected occurrence per recurring case, holding other behavior fixed."""
    kind, rule = cluster["kind"], cluster["rule"]
    eligible = set(cluster["cases"])
    tp, fp, fn = (sum(training[c]["score"][k] for c in examples) for k in ("tp", "fp", "fn"))
    count = len(eligible)
    if kind == "miss":
        before, after, denom = tp, tp + count, tp + fn
    elif kind == "false_positive":
        # Removing the last false positive with zero hits is not perfect precision.
        base = 100 * tp / max(1, tp + fp)
        return base, 100 * tp / max(1, tp + fp - count) - base
    elif kind == "duplicate":
        duplicates = sum(k == kind for c in examples for _, k in failures(training[c], refs[c]))
        base = 100 * duplicates / max(1, tp + fp)
        return base, base - 100 * (duplicates - count) / max(1, tp + fp - count)
    else:
        before = gain = 0
        denom = tp
        for cid in examples:
            a = training[cid]
            by_id = {r["defect_id"]: r for r in refs[cid]}
            possible = []
            for identity, point in a["score"]["points"].items():
                i = point["index"]
                ref, item = by_id[identity], a["review"]["findings"][i]
                if kind == "remedy":
                    score = a["decisions"][i]["fix"] / 2
                else:
                    field = "rule" if kind == "classification" else "severity"
                    score = int(ref[field] == item[field])
                before += score
                if cid in eligible and ref["rule"] == rule:
                    possible.append(1 - score)
            gain += max(possible, default=0)
        after = before + gain
    return 100 * before / max(1, denom), 100 * (after - before) / max(1, denom)


def coverage(rows, refs, target):
    """Only static validation coverage. No results, prompts, case IDs or holdout examples."""
    groups = {}
    for row in rows:
        if row["target"] == target and row["split"] == "validation":
            for key in {r["rule"] for r in refs[row["id"]]} or {"clean"}:
                groups.setdefault(key, set()).add(row["group"])
    return {k: len(v) for k, v in groups.items()}
