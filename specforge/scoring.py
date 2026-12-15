"""Blind semantic matching and deterministic review quality metrics."""
from collections import Counter
from .core import digest, metrics, performance as detection_performance, require
from .service import encode

RATINGS = ("root_cause", "impact", "fix")
ARM_NAMES = "ABD"
MISSING_FIX = "[missing fix field]"


def measurement_config(cfg):
    # New decision thresholds must not invalidate prior evidence or human judgments.
    post_evaluation = {"min_remedy_percent", "max_remedy_drop_pp", "max_recall_review_drop_pp"}
    quality = {k: v for k, v in cfg["scoring"]["quality"].items() if k not in post_evaluation}
    measured = {k: v for k, v in cfg["scoring"].items() if k != "composite"}
    return cfg | {"scoring": measured | {"quality": quality}}


def oracle(row, supplement):
    gold = row["gold"]
    require(supplement["gold_hash"] == digest(encode(gold)), "Reference changed")
    defects = supplement["defects"]
    require(len({d["defect_id"] for d in defects}) == len(defects) == len(gold["findings"]),
            "Missing or duplicate defect")
    for d in defects:
        require(all(isinstance(d[k], str) and d[k].strip() for k in
                    ("defect_id", "condition", "root_cause", "impact", "expected_fix")),
                "Incomplete semantic reference")
        require(isinstance(d["acceptable_alternatives"], list), "Invalid alternatives")
    require(isinstance(supplement["forbidden_claims"], list) and
            (defects or supplement["forbidden_claims"]), "Missing clean explanation")
    return [ref | d for ref, d in zip(gold["findings"], defects)]


def blind(row, refs, reviews, forbidden, *, run=None):
    # Mix findings across arms. Keep the lookup and all rule/line/severity metadata local.
    lookup = [(arm, j) for arm in reviews for j in range(len(reviews[arm]["findings"]))]
    seed = [row["sha256"]] if run is None else [row["sha256"], run]
    lookup.sort(key=lambda pair: digest(encode([*seed, pair])))
    findings = []
    for i, (arm, j) in enumerate(lookup):
        item = reviews[arm]["findings"][j]
        findings.append(dict(id=f"f{i}", **{k: item[k] for k in ("path", "condition", "evidence", "fix")}))
    fields = ("path", "condition", "root_cause", "impact", "expected_fix", "acceptable_alternatives")
    refs = [dict(id=f"g{i}", **{k: ref[k] for k in fields}) for i, ref in enumerate(refs)]
    return dict(diff=row["text"], defects=refs, forbidden_claims=forbidden, findings=findings), lookup


def remedy_score(option):
    """A regression or relaxed requirement vetoes only the offending alternative."""
    fields = ("corrects", "remaining", "regresses", "changes_contract", "uncertain")
    require(all(type(option.get(k)) is bool for k in fields), "Invalid remedy facts")
    if option["changes_contract"] or option["regresses"] or not option["corrects"]:
        return 0
    return 1 if option["remaining"] or option["uncertain"] else 2


def derive_effects(option):
    """Count restored obligations, even if another part of the same task still fails."""
    restored, outstanding = option.get("restored"), option.get("outstanding")
    require(all(isinstance(group, list) and all(isinstance(x, str) and x.strip() for x in group)
                for group in (restored, outstanding)), "Missing or invalid obligation evidence")
    require(type(option.get("uncertain")) is bool, "Invalid uncertainty flag")
    conflict = bool(set(restored) & set(outstanding)) or not (restored or outstanding)
    return dict(option, corrects=bool(restored), remaining=bool(outstanding),
                uncertain=option["uncertain"] or conflict)


def from_facts(payload, answer, *, criteria=False):
    """Convert evidence to scores locally. Keep remedy uncertainty separate from detection."""
    levels = {"absent": 0, "implied": 1, "explicit": 2}
    findings = {x["id"]: x for x in payload["findings"]}
    require(isinstance(answer.get("facts"), list), "Missing facts")
    decisions = []
    for fact in answer["facts"]:
        key, match = fact["id"], fact["defect"]
        require(key in findings and isinstance(match, str), "Invalid finding identity")
        require(fact["cause"] in levels and fact["effect"] in levels, "Invalid support level")
        cause, impact = levels[fact["cause"]], levels[fact["effect"]]
        options = fact["options"]
        require(isinstance(options, list), "Missing remedy alternatives")
        matched = match.startswith("g")
        missing_fix = findings[key]["fix"] == MISSING_FIX
        require((matched == bool(options) or matched and missing_fix)
                and (matched or not (cause or impact)), "Contradictory facts")
        scores, flags = [], set()
        if criteria:
            options = [derive_effects(opt) for opt in options]
        for opt in options:
            require(isinstance(opt["text"], str) and opt["text"].strip()
                    and opt["text"] in findings[key]["fix"], "Ungrounded remedy")
            require(isinstance(opt["why"], str) and opt["why"].strip(), "Missing remedy reason")
            scores.append(remedy_score(opt))
            flags.update(k for k in ("changes_contract", "regresses", "uncertain") if opt[k])
        if matched and not (cause or impact):
            match, scores = "uncertain", []
        if len(set(scores)) > 1:
            flags.add("mixed")
        fix = 1 if "mixed" in flags else next(iter(scores), 0)
        decisions.append(dict(id=key, match=match, root_cause=cause, impact=impact, fix=fix,
                              evidence=fact["quote"], reason=fact["why"], remedy_flags=sorted(flags),
                              alternatives=[dict(o, score=s) for o, s in zip(options, scores)]))
    result = {"decisions": decisions}
    validate_answer(payload, result)
    return result


def validate_answer(payload, answer):
    items = {x["id"]: x for x in payload["findings"]}
    refs = {x["id"]: x for x in payload["defects"]}
    out = {}
    require(isinstance(answer.get("decisions"), list), "Missing decisions")
    for d in answer["decisions"]:
        k, match = d["id"], d["match"]
        require(k in items and k not in out, "Unexpected or duplicate decision")
        item = items[k]
        require(match in ("false", "new", "uncertain") or
                (match in refs and refs[match]["path"] == item["path"]), "Invalid defect identity")
        require(all(type(d[r]) is int and 0 <= d[r] <= 2 for r in RATINGS), "Invalid rating")
        require(match in refs or not any(d[r] for r in RATINGS), "Unmatched credit")
        require(match not in refs or d["root_cause"] or d["impact"], "Unsupported match")
        quote = d["evidence"]
        require(isinstance(quote, str) and quote.strip() and
                any(quote in item[t] for t in ("condition", "evidence", "fix")), "Ungrounded evidence")
        require(isinstance(d["reason"], str) and d["reason"].strip(), "Missing judge reason")
        out[k] = d
    require(out.keys() == items.keys(), "Incomplete decisions")
    return out


def located(x, ref):
    return x["path"] == ref["path"] and ref["line_start"] <= x["line"] <= ref["line_end"]


def remedy_risks(findings, decisions, p1):
    """A safe alternative must belong to the same finding. Never combine duplicates."""
    risks = []
    for item, decision in zip(findings, decisions, strict=True):
        flags = set(decision.get("remedy_flags", []))
        options = decision.get("alternatives", [])
        reviewable = (flags == {"mixed", "changes_contract"} and not p1
                      and item.get("severity") in ("P2", "P3")
                      and any(o.get("changes_contract") for o in options)
                      and any(o.get("score") == 2 and not o.get("changes_contract") for o in options)
                      and not any(o.get("regresses") or o.get("uncertain") for o in options))
        for flag in sorted(flags & {"changes_contract", "regresses"}):
            risks.append(dict(flag=flag, defect=decision["match"], reviewable=reviewable))
    return risks


def score(refs, findings, decisions, weights, *, frozen_points=None):
    require(len(findings) == len(decisions), "Incomplete review")
    points, flags, used = {}, set(), set()
    for i, (x, d) in enumerate(zip(findings, decisions)):
        match = d["match"]
        flags.update("remedy_" + f for f in d.get("remedy_flags", []))
        candidates = [j for j, r in enumerate(refs) if located(x, r) and x["rule"] == r["rule"]]
        if match in ("new", "uncertain"):
            flags.add(match)
        if len(candidates) > 1 or (candidates or match.startswith("g")) and [f"g{j}" for j in candidates] != [match]:
            flags.add("identity_conflict")
        if not match.startswith("g"):
            continue
        ref = refs[int(match[1:])]
        identity = ref["defect_id"]
        # A fix-only comparison cannot move credit to a duplicate with a better fix.
        # Its risk flags above still count.
        if frozen_points is not None and frozen_points[identity]["index"] != i:
            flags.add("duplicate")
            continue
        scores = {name: weights[name] * d[name] / 2 for name in RATINGS}
        scores.update(detection=weights["detection"], severity=weights["severity"] * (ref["severity"] == x["severity"]),
                      location=weights["location"] * located(x, ref), rule=weights["rule"] * (ref["rule"] == x["rule"]))
        total = sum(scores.values())
        if identity in points:
            flags.add("duplicate")
            if points[identity]["total"] >= total:
                continue
            used.remove(points[identity]["index"])
        points[identity] = dict(index=i, total=total, scores=scores)
        used.add(i)
    p1 = {r["defect_id"] for r in refs if r["severity"] == "P1"}
    if p1 - points.keys():
        flags.add("p1_missed")
    false_p1 = [encode([x["path"], x["line"], x["rule"], x["condition"]])
                for i, x in enumerate(findings) if i not in used and x["severity"] == "P1"]
    if false_p1:
        flags.add("p1_false")
    return dict(tp=len(used), fp=len(findings)-len(used), fn=len(refs)-len(used),
                risks=remedy_risks(findings, decisions, p1),
                fix_units=sum(decisions[i]["fix"] for i in used),
                fix_pending=sum(bool(decisions[i].get("remedy_flags")) for i in used),
                clean=int(not refs), noisy=int(not refs and bool(findings)), points=points,
                p1=sorted(p1), missed=sorted(p1 - points.keys()), false_p1=false_p1, flags=sorted(flags))


def summarize(cases, arm):
    totals = Counter()
    for case in cases:
        s = case["scores"][arm]
        totals.update({k: s[k] for k in ("tp", "fp", "fn", "clean", "noisy", "fix_units", "fix_pending")})
        totals.update(runs=1, cost=s["cost"], seconds=s["seconds"], p1_missed=len(s["missed"]),
                      points=sum(v["total"] for v in s["points"].values()))
    n = totals["tp"] + totals["fn"]
    return dict(totals, **metrics(totals), quality=totals["points"]/n if n else None,
                remedy_percent=50*totals["fix_units"]/totals["tp"] if totals["tp"] else None,
                clean_fp=100*totals["noisy"]/totals["clean"] if totals["clean"] else None)


def quality_v2(cases, arm, policy):
    """Pool counts before computing rates. Keep report weights out of gate decisions."""
    weights, mix = policy["weights"], policy["composite"]
    summary = summarize(cases, arm)
    expected = summary["tp"] + summary["fn"]
    fields = [k for k in weights if k != "detection"]
    maximum = expected * sum(weights[k] for k in fields)
    earned = Counter()
    defective = safe = risky = p1_correct = 0
    for case in cases:
        score = case["scores"][arm]
        points = score["points"]
        for point in points.values():
            earned.update({k: point["scores"][k] for k in fields})
        p1_correct += sum(points[d]["scores"]["severity"] > 0 for d in score["p1"] if d in points)
        flags = set(score["flags"])
        risk = bool(score.get("risks") or flags & {"remedy_changes_contract", "remedy_regresses"})
        risky += risk
        if score["tp"] + score["fn"]:
            defective += 1
            # Even a discarded duplicate can contain an unsafe alternative.
            pending = flags & {"new", "uncertain", "invalid", "remedy_uncertain", "remedy_mixed"}
            if (not risk and not pending and not score["fix_pending"] and not score["fn"]
                    and points and all(p["scores"]["fix"] > 0 for p in points.values())):
                safe += 1
    axes = dict(detection=summary["f1"], content=100*sum(earned.values())/maximum if maximum else None,
                safety=100*safe/defective if defective and weights["fix"] else None)
    available = expected and all(axes[k] is not None for k in mix if mix[k])
    overall = sum(axes[k]*mix[k] for k in mix if mix[k])/100 if available else None
    p1_detected = sum(len(c["scores"][arm]["p1"]) for c in cases) - summary["p1_missed"]
    return dict(**axes, overall=overall, defective_reviews=defective, risk_reviews=risky,
                safe_reviews=safe if weights["fix"] else None, p1_missed=summary["p1_missed"],
                p1_detected=p1_detected, p1_downgraded=p1_detected-p1_correct if weights["severity"] else None,
                content_points={k: earned[k] for k in fields})


def quality_report(cases, arms, policy):
    return dict(composite=policy["composite"], weights=policy["weights"],
                arms={a: quality_v2(cases, a, policy) for a in arms})


def remedy_guard(cases, baseline, candidate, table, policy):
    """Protect every objective, including alternatives and duplicate findings outside the best match."""
    before, after = (table[arm]["remedy_percent"] for arm in (baseline, candidate))
    failures, manual, affected = [], [], {}
    blocked, review, introduced, shared = [], [], [], []
    # Runs vary independently. A risk seen in another baseline run of this same
    # defect is not novel, but it still needs the same safety decision.
    previous = {(case["id"], r["flag"], r["defect"]) for case in cases
                for r in case["scores"][baseline].get("risks", [])}
    for case in cases:
        new = case["scores"][candidate]
        risks = list(new.get("risks", []))
        # Older summaries without per-option evidence must fail closed.
        for flag in ("changes_contract", "regresses"):
            if "remedy_" + flag in new["flags"] and not any(r["flag"] == flag for r in risks):
                risks.append(dict(flag=flag, defect=None, reviewable=False))
        for risk in risks:
            item = dict(id=case["id"], run=case.get("run"), **risk)
            (review if risk["reviewable"] else blocked).append(item)
            key = case["id"], risk["flag"], risk["defect"]
            (shared if key in previous else introduced).append(item)
    for flag in ("changes_contract", "regresses", "uncertain", "mixed"):
        ids = sorted({case["id"] for case in cases
                      if "remedy_" + flag in case["scores"][candidate]["flags"]})
        if ids:
            affected[flag] = ids
            destination = failures if any(r["flag"] == flag for r in blocked) else manual
            destination.append("remedy_" + flag)
    if after is None:
        if table[candidate]["fn"]:
            failures.append("no_remedy")
    else:
        if after == 0 or after + 1e-9 < policy["min_remedy_percent"]:
            failures.append("remedy_floor")
        if before is not None and before - after > policy["max_remedy_drop_pp"] + 1e-9:
            failures.append("remedy_drop")
    return dict(before=before, after=after, affected=affected, unsafe=bool(blocked),
                blocked=blocked, review=review, introduced=introduced, shared=shared,
                failed=failures, manual=manual)


def performance(before, after, quality, pending):
    """Measure detection independently of eligibility to deploy a proposed change."""
    delta = {k: after[k] - before[k] for k in ("f1", "precision", "recall")}
    return detection_performance(delta, quality, pending or before["tp"] + before["fn"] == 0)


def compare(cases, policy, quality, *, baseline="B", candidate="D", arms=ARM_NAMES):
    table = {a: summarize(cases, a) for a in arms}
    b, d = table[baseline], table[candidate]
    pending = [c["id"] for c in cases if c["pending"]]
    misses = new_false = critical = 0
    for case in cases:
        old, new = (case["scores"][a] for a in (baseline, candidate))
        critical += len(old["p1"])
        misses += len(set(new["missed"])-set(old["missed"]))
        new_false += sum((Counter(new["false_p1"])-Counter(old["false_p1"])).values())
    manual = []
    if len(pending) > policy["max_unresolved_cases"]:
        manual.append("pending")
    if critical < quality["min_p1_cases"] or b["quality"] is None or b["clean_fp"] is None:
        manual.append("insufficient_coverage")
    failures = [k for k in ("precision", "recall", "f1") if d[k]-b[k]+1e-9 < quality[f"min_{k}_gain_pp"]]
    for k in ("cost", "time"):
        if d[k] > b[k]*(1+quality[f"max_{k}_growth_percent"]/100)+1e-12:
            failures.append(k)
    if b["quality"] is not None and d["quality"]-b["quality"] < policy["min_quality_gain_points"]:
        failures.append("quality")
    if b["clean_fp"] is not None and d["clean_fp"]-b["clean_fp"] > policy["max_clean_false_positive_growth_pp"]:
        failures.append("clean_fp")
    if misses > quality["max_p1_misses"]:
        failures.append("p1_misses")
    if new_false > quality["max_new_p1_false"]:
        failures.append("new_p1_false")
    remedies = remedy_guard(cases, baseline, candidate, table, policy)
    failures.extend(remedies["failed"])
    manual.extend(remedies["manual"])
    state = "manual" if manual else "fail" if failures else "pass"
    if remedies["unsafe"]:
        state = "fail"
    disputed = any(set(c["scores"][arm]["flags"]) & {"uncertain", "invalid", "new"}
                   for c in cases for arm in (baseline, candidate))
    return dict(summary=table, pending=pending, regressions=misses, new_p1_false=new_false,
                performance=performance(b, d, quality, disputed),
                failed=failures, manual=manual, remedies=remedies, state=state)
