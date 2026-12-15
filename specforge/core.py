"""Configuration, dataset selection and scoring. No network or model access."""
import hashlib
import math
import tomllib
from collections import Counter
from pathlib import Path

from .exploration import METHODS

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
RULES = "skills/review/rules.md"
REVIEW = "skills/review/SKILL.md"
REVIEWERS = {
    "code": (REVIEW, RULES),
    "skill": ("skills/review-skill/SKILL.md", "skills/review-skill/rules.md"),
    "specification": ("skills/review-specification/SKILL.md", "skills/review-specification/rules.md"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def load(path=ROOT / "specforge.toml"):
    return validate(tomllib.loads(Path(path).read_text(encoding="utf-8")))


def validate(cfg):
    def number(low, high=math.inf, integer=False):
        return lambda v: (type(v) in (int, float) and math.isfinite(v)
                          and low <= v <= high and (not integer or type(v) is int))

    def unique_list(check):
        return lambda v: isinstance(v, list) and all(map(check, v)) and len(set(v)) == len(v)

    def text(v):
        return isinstance(v, str) and v.strip() == v and bool(v)

    positive = number(1, integer=True)
    count = number(0, integer=True)
    gain = number(-100, 100)
    def fields(checks):
        return lambda d: (isinstance(d, dict) and d.keys() == checks.keys()
                          and all(check(d[k]) for k, check in checks.items()))

    weights = dict.fromkeys(("detection", "root_cause", "impact", "fix", "severity", "location", "rule"),
                            number(0, 100))
    schema = {
        "batch": dict(min_prs=number(2, integer=True), validation_percent=number(1, 99, True),
                      min_evidence_prs=positive, min_failed_cases=positive, weekdays=unique_list(number(1, 7, True)),
                      retention_days=positive, archive_days=positive),
        "model": dict(name=text, max_completion_tokens=positive, max_input_chars=positive,
                      timeout_seconds=positive, input_price=number(0), output_price=number(0)),
        "quality": dict(min_f1_gain_pp=gain, min_precision_gain_pp=gain,
                        min_recall_gain_pp=gain, max_p1_misses=count, max_new_p1_false=count,
                        min_p1_cases=count, max_cost_growth_percent=number(0),
                        max_time_growth_percent=number(0), retry_margin_pp=number(0, 100),
                        max_runs=positive, min_task_gain_pp=gain),
        "approval": dict(required_reviews=positive, reviewers=unique_list(text)),
        "experiment": dict(max_calls=positive, max_usd=number(0), max_completion_tokens=positive),
        "improvement": dict(max_candidates=number(1, 3, True), max_iterations=positive,
                            min_evidence_groups=number(2, integer=True),
                            validation_percent=number(1, 99, True), holdout_percent=number(1, 99, True),
                            min_target_error_reduction_percent=number(0, 100), max_regressions=count,
                            stop_after_no_progress=positive, max_calls=positive, max_usd=number(0),
                            selection=fields(dict(window_runs=number(2, integer=True),
                                                  required_runs=number(2, integer=True))),
                            exploration=fields(dict(duplicate_overlap_percent=number(1, 100),
                                                    methods=lambda v: bool(v) and unique_list(
                                                        lambda m: isinstance(m, str) and m in METHODS)(v))),
                            replication=fields(dict(initial_runs=number(2, integer=True), max_runs=positive,
                                                    min_groups=positive, min_gain_pp=number(0, 100),
                                                    max_rechecks=count, max_calls=positive, max_usd=number(0),
                                                    workers=number(1, 16, True)))),
        "scoring": dict(random_audit_percent=number(0, 100), weights=fields(weights),
                        composite=fields(dict.fromkeys(("detection", "content", "safety"), number(0, 100))),
                        judge=fields(dict(model=text, max_calls=positive, max_usd=number(0),
                                          max_completion_tokens=positive, input_price=number(0),
                                          output_price=number(0), reasoning_effort=lambda x: x in
                                          ("none", "low", "medium", "high", "xhigh", "max"))),
                        quality=fields(dict(min_quality_gain_points=gain,
                                            max_clean_false_positive_growth_pp=gain,
                                            min_remedy_percent=number(0, 100),
                                            max_remedy_drop_pp=number(0, 100),
                                            max_recall_review_drop_pp=number(0, 100),
                                            max_unresolved_cases=count))),
    }
    def target_settings(section):
        fields = {"enabled", "patterns", "min_benchmark_percent", "max_regressions"}
        if not isinstance(section, dict) or set(section) - {"quality"} != fields:
            return False
        q = section.get("quality", {})
        return (type(section["enabled"]) is bool and section["patterns"]
                and unique_list(text)(section["patterns"])
                and number(0, 100)(section["min_benchmark_percent"])
                and count(section["max_regressions"]) and isinstance(q, dict)
                and all(k in schema["quality"] and schema["quality"][k](v) for k, v in q.items()))

    schema["targets"] = {name: target_settings for name in REVIEWERS}
    for parent, rules in [("", schema), *schema.items()]:
        data = cfg[parent] if parent else cfg
        require(isinstance(data, dict), f"Invalid section {parent}")
        require(data.keys() == rules.keys(), f"Missing/unknown keys in {parent}: {data.keys() ^ rules.keys()}")
        if parent:
            for k, check in rules.items():
                require(check(data[k]), f"Invalid {parent}.{k}")
    users = [u.lower() for u in cfg["approval"]["reviewers"]]
    improvement = cfg["improvement"]
    selection = improvement["selection"]
    require(selection["required_runs"] <= selection["window_runs"], "Invalid selection run range")
    repeated = improvement["replication"]
    require(repeated["initial_runs"] <= repeated["max_runs"], "Invalid replication run range")
    require(improvement["validation_percent"] + improvement["holdout_percent"] < 100,
            "Improvement needs a training split")
    require(math.isclose(sum(cfg["scoring"]["weights"].values()), 100), "Scoring weights must sum to 100")
    require(math.isclose(sum(cfg["scoring"]["composite"].values()), 100), "Composite weights must sum to 100")
    require(len(set(users)) == len(users), "Duplicate reviewers")
    require(not users or len(users) >= cfg["approval"]["required_reviews"], "Too few reviewers")
    batch = cfg["batch"]
    require(batch["min_evidence_prs"] <= batch["min_prs"] - holdout_size(batch["min_prs"], batch),
            "Not enough improvement PRs for min_evidence_prs")
    require(batch["archive_days"] >= batch["retention_days"],
            "archive_days must cover retention_days to prevent reuse")
    require(cfg["model"]["input_price"] + cfg["model"]["output_price"] > 0, "Missing prices")
    return cfg


def holdout_size(n, batch):
    return max(1, min(n - 1, (n * batch["validation_percent"] + 50) // 100))


def latest_confirmations(records):
    """A later confirmation must also move its PR to the latest position."""
    by_pr = {}
    for r in records:
        if r["pr"] not in by_pr or r["comment_id"] > by_pr[r["pr"]]["comment_id"]:
            by_pr[r["pr"]] = r
    return sorted(by_pr.values(), key=lambda r: r["comment_id"])


def split(records, batch):
    """Reserve explicit regressions outside training."""
    latest = latest_confirmations(records)
    fixed = [r for r in latest if r["regression"]]
    pool = [r for r in latest if not r["regression"] and
            (not r["labels"] or any(x["verdict"] not in ("deferred", "uncertain") for x in r["labels"]))]
    if len(pool) < batch["min_prs"]:
        return [], []
    # Bound each evaluation while letting new evidence displace stale cases.
    pool = pool[-batch["min_prs"]:]
    pool.sort(key=lambda r: digest(str(r["pr"])))
    n = holdout_size(len(pool), batch)
    return pool[n:], pool[:n] + fixed


def eligible(training, batch):
    counts = Counter()
    for r in training:
        counts.update({x["rule"] for x in r["labels"] if x["verdict"] in ("false", "partial", "missed")})
    return sorted(rule for rule, n in counts.items() if n >= batch["min_evidence_prs"])


def key(item):
    return item["path"], item["line"], item["rule"]


def index(items, labels=False):
    require(isinstance(items, list), "Expected an array")
    result = {}
    for x in items:
        fields = ["path", "rule"] + (["reason"] if labels else ["condition", "evidence", "fix"])
        require(all(isinstance(x[k], str) and x[k].strip() for k in fields), "Missing review details")
        require(type(x["line"]) is int and x["line"] > 0, "Invalid line")
        require(x["severity"] in ("P1", "P2", "P3"), "Invalid severity")
        if labels:
            require(x["verdict"] in ("valid", "partial", "false", "missed", "deferred", "uncertain"),
                    "Invalid verdict")
        require(key(x) not in result, "Duplicate finding")
        result[key(x)] = x
    return result


def confirm(findings, labels):
    original, truth = index(findings), index(labels, True)
    require(original.keys() <= truth.keys(), "Label every original finding")
    for k, x in truth.items():
        if k in original:
            require(x["verdict"] != "missed", "An original finding cannot be missed")
        else:
            require(x["verdict"] in ("missed", "false"), "Classify the new finding as missed or false")


def metrics(totals):
    tp, fp, fn = (totals[k] for k in ("tp", "fp", "fn"))
    return dict(precision=100 * tp / max(1, tp + fp), recall=100 * tp / max(1, tp + fn),
                f1=200 * tp / max(1, 2 * tp + fp + fn),
                cost=totals["cost"] / totals["runs"], time=totals["seconds"] / totals["runs"])


def performance(delta, quality, pending=False):
    """F1 trend is descriptive. Only the independent eligibility state can unlock a change."""
    if pending:
        state = "inconclusive"
    elif delta["f1"] > 0 and delta["f1"] + 1e-9 >= quality["min_f1_gain_pp"]:
        state = "improved"
    elif delta["f1"] < 0:
        state = "declined"
    else:
        state = "no_gain"
    return dict(state=state, delta_pp=delta)


def evaluate(cases, quality, run):
    """Compare paired runs, reusing a compatible baseline only on the first pass."""
    require(cases, "No validation PRs")
    totals = [Counter(), Counter()]
    truths = [index(c["labels"], True) for c in cases]
    positives = [{k for k, x in t.items() if x["verdict"] in ("valid", "partial", "missed")}
                 for t in truths]
    critical = [{k for k in p if t[k]["severity"] == "P1"} for p, t in zip(positives, truths)]
    if not any(positives) or sum(map(len, critical)) < quality["min_p1_cases"]:
        return {"state": "manual", "reason": "Insufficient confirmed positive/P1 cases"}
    misses, false = set(), set()
    for attempt in range(1, quality["max_runs"] + 1):
        unknown = []
        for case, t, p, p1 in zip(cases, truths, positives, critical):
            found = []
            pair = [run(case, side, attempt) for side in (0, 1)]
            if pair[0]["model"] != pair[1]["model"]:
                pair[0] = run(case, 0, attempt + 1)
                require(pair[0]["model"] == pair[1]["model"], "Different model snapshots")
            for result, counts in zip(pair, totals):
                items = index(result["findings"])
                for k in items.keys() - t.keys():
                    unknown.append(dict(pr=case["pr"], run=case["run"], finding=items[k]))
                hits = {k for k in items if k in t and t[k]["verdict"] not in ("deferred", "uncertain")}
                counts.update(tp=len(hits & p), fp=len(hits - p), fn=len(p - hits), runs=1,
                              cost=result["cost"], seconds=result["seconds"])
                found.append((hits, {k for k in hits - p if items[k]["severity"] == "P1"},
                              {k for k in hits & p1 if items[k]["severity"] == "P1"}))
            old, new = found
            misses.update((case["pr"], k) for k in ((old[0] - new[0]) & p1) | (old[2] - new[2]))
            false.update((case["pr"], k) for k in new[1] - old[1])
        if unknown:
            return {"state": "manual", "reason": "Unconfirmed findings", "unknown": unknown}
        a, b = map(metrics, totals)
        delta = {k: round(b[k] - a[k], 8) for k in ("precision", "recall", "f1")}
        failed = [k for k in delta if delta[k] < quality[f"min_{k}_gain_pp"]]
        for k in ("cost", "time"):
            if b[k] > a[k] * (1 + quality[f"max_{k}_growth_percent"] / 100) + 1e-12:
                failed.append(k)
        if len(misses) > quality["max_p1_misses"]:
            failed.append("p1_misses")
        if len(false) > quality["max_new_p1_false"]:
            failed.append("new_p1_false")
        report = dict(runs=attempt, baseline=a, candidate=b, delta_pp=delta, failed=failed,
                      performance=performance(delta, quality),
                      p1_misses=len(misses), new_p1_false=len(false))
        close = abs(delta["f1"] - quality["min_f1_gain_pp"]) < quality["retry_margin_pp"]
        if not close or set(failed) - {"f1", "precision", "recall"}:
            return dict(report, state="fail" if failed else "pass")
    return dict(report, state="manual", reason="Borderline F1 after maximum runs")


def approvals(reviews, author, sha, policy, can_write):
    latest = {}
    allowed = {name.lower() for name in policy["reviewers"]}
    for r in sorted(reviews, key=lambda r: r["id"]):
        if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and r["user"]:
            latest[r["user"]["login"].lower()] = r
    count = 0
    for name, r in latest.items():
        if (name == author.lower() or r["user"]["type"] != "User"
                or (allowed and name not in allowed) or not can_write(name)):
            continue
        if r["state"] == "CHANGES_REQUESTED":
            return False
        if r["state"] == "APPROVED" and r["commit_id"] == sha:
            count += 1
    return count >= policy["required_reviews"]
