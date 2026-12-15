"""Training-only 2×2 experiment on the specification reviewer. Offline by default.

Use a private panel.json under ROOT. C and E are reviewer file maps, ids are
training cases in dataset order and snapshot pins the review model. Also set
runs, workers and limits (max_calls, max_usd). Never include credentials.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from statistics import mean

from . import criteria, expanded, experiment, optimization, portable, repair, scoring
from .core import REVIEWERS, load, require
from .experiment import read, write
from .replication import compare
from .targets import sections

ROOT = experiment.PILOT / "specification-factorial"
PROMPT, CATALOG = REVIEWERS["specification"]
RULE = "SPEC-003"
ARMS = ("C", "E1", "E2", "E")
GUIDANCE_ARMS = ("E", "v12.1")
ALTERNATIVE_ARMS = ("v12.1", "v12.1a")
CONTRACT_ARMS = ("v12.1a", "v12.1b")
TRACE_ARMS = ("v12.1b", "v12.1c")
CONSISTENCY_ARMS = ("v12.1c", "v12.1d")


def guidance_pair(trial, base, candidate):
    """Rebuild both prompts from the frozen E row, changing only the table guidance."""
    variants(base, candidate)
    line = next(s[2:] for s in candidate[PROMPT].splitlines() if s.startswith(f"- {RULE} | "))
    require(trial.candidate_skill(base, RULE, line) == candidate, "Cannot reproduce E")
    revised = trial.candidate_skill(base, RULE, line, include_guidance=False)
    remove = criteria.GUIDANCE + "\n"
    require(candidate[PROMPT].count(remove) == 1 and
            revised == candidate | {PROMPT: candidate[PROMPT].replace(remove, "")},
            "Unexpected edits beyond table guidance")
    return {"E": candidate, "v12.1": revised}


def alternative_pair(trial, base, candidate):
    """Isolate the option-by-option repair check on the same frozen review criteria."""
    before = guidance_pair(trial, base, candidate)["v12.1"]
    line = next(s[2:] for s in candidate[PROMPT].splitlines() if s.startswith(f"- {RULE} | "))
    after = trial.candidate_skill(base, RULE, line, include_guidance=False, check_alternatives=True)
    block = criteria.ALTERNATIVE_CHECK + "\n\n"
    require(after[PROMPT].count(block) == 1 and
            before == after | {PROMPT: after[PROMPT].replace(block, "")},
            "Unexpected edits beyond the alternative check")
    return {"v12.1": before, "v12.1a": after}


def contract_pair(trial, base, candidate):
    """Keep the same alternative checks, adding only the prior contract classification."""
    before = alternative_pair(trial, base, candidate)["v12.1a"]
    line = next(s[2:] for s in candidate[PROMPT].splitlines() if s.startswith(f"- {RULE} | "))
    after = trial.candidate_skill(base, RULE, line, include_guidance=False, classify_contract=True)
    block = criteria.CONTRACT_FIRST + "\n\n"
    expected = before[PROMPT].replace(criteria.ALTERNATIVE_CHECK, block + criteria.ALTERNATIVE_CHECK)
    require(after[PROMPT].count(block) == 1 and after == before | {PROMPT: expected},
            "Unexpected edits beyond contract classification")
    return {"v12.1a": before, "v12.1b": after}


def trace_pair(trial, base, candidate):
    before = contract_pair(trial, base, candidate)["v12.1b"]
    after = before | {PROMPT: criteria.contract_output(before[PROMPT])}
    require(portable.changes(before, after) == [PROMPT], "Expected a prompt-only trace")
    return {"v12.1b": before, "v12.1c": after}


def consistency_pair(trial, base, candidate):
    versions = trace_pair(trial, base, candidate)
    before = versions["v12.1c"]
    after = criteria.contract_output(versions["v12.1b"][PROMPT], consistent=True)
    old = criteria.CONTRACT_FIRST.replace("privately separate", "separate")
    require(before[PROMPT].count(old) == 1 and after == before[PROMPT].replace(old, criteria.CONSISTENT_CONTRACT),
            "Unexpected edits outside the classification instructions")
    return {"v12.1c": before, "v12.1d": before | {PROMPT: after}}


def split_contracts(review, patch):
    """Separate observations by finding index. Never discard or rewrite a scored finding."""
    files = dict(sections(patch))
    findings, traces = [], []
    fields = {"source", "preserve", "change", "decide"}
    for index, original in enumerate(review["findings"]):
        item = original.copy()
        contract = item.pop("contract", None)
        findings.append(item)
        status = "missing"
        if contract is not None:
            status = "invalid"
            if (isinstance(contract, dict) and contract.keys() == fields
                    and all(isinstance(s, str) for s in contract.values())
                    and any(contract[k].strip() for k in fields - {"source"})):
                quote = contract["source"].strip()
                lines = files.get(item["path"], "").splitlines()
                grounded = quote and any(line.startswith(("+", " ")) and not line.startswith("+++ ")
                                         and quote in line[1:] for line in lines)
                status = "grounded" if grounded else "unverified"
        keys = list(original)
        traces.append(dict(index=index, contract=contract, status=status,
                           before_fix="contract" in keys and keys.index("contract") < keys.index("fix")))
    return dict(review, findings=findings), traces


def variants(base, candidate):
    """Keep the original endpoints. Isolate the two condition cells without the table."""
    require(portable.changes(base, candidate) == [PROMPT], "Expected a prompt-only edit")
    body = base[PROMPT]
    head, sep, tail = body.rpartition("\n\nReturn ")
    require(sep and criteria.HEADER not in body, "Expected a reviewer without a table")
    neutral = criteria.layout(body, base[CATALOG])
    test = criteria.catalog_tests(base[CATALOG])[RULE]
    prefix = f"- {RULE} | {test} | "
    rows = [line for line in candidate[PROMPT].splitlines() if line.startswith(prefix)]
    require(len(rows) == 1, "Expected exactly one target row")
    criteria.validate_row(rows[0][2:], RULE, test)
    conditions = rows[0][len(prefix):]
    require(conditions != criteria.DEFAULT and
            neutral.replace(prefix + criteria.DEFAULT, rows[0]) == candidate[PROMPT],
            "Candidate must change only the target conditions after table insertion")
    support, contrast = conditions.split(" | ")
    standalone = f"{head}\n\n{RULE}: {support}. {contrast}.{sep}{tail}"
    return dict(C=base, E1=base | {PROMPT: neutral}, E2=base | {PROMPT: standalone}, E=candidate)


def effects(values):
    """Average simple effects over the other factor. Interaction is a difference of differences."""
    c, table, condition, both = (values[k] for k in ARMS)
    return dict(table=((table-c)+(both-condition))/2,
                condition=((condition-c)+(both-table))/2,
                interaction=(both-table)-(condition-c))


def order(run, index, arms=ARMS):
    # Rotate a balanced order, including the IDs used for blind grading.
    positions = (0, 1, 3, 2) if arms == ARMS else (0, 1)
    return [arms[(pos+run-1+index) % len(arms)] for pos in positions]


def changes(before, after, refs):
    """Compare only paired ratings. Count missed or newly detected defects separately."""
    deltas = {}
    for ref in refs:
        key = ref["defect_id"]
        old, new = (a["hits"].get(key) for a in (before, after))
        diff = dict(detected=int(new is not None)-int(old is not None))
        if old is not None and new is not None:
            for field in ("root_cause", "impact", "fix", "severity_correct", "rule_correct", "located"):
                diff[field] = new[field]-old[field]
            for flag in ("changes_contract", "regresses"):
                diff[flag] = int(flag in new["remedy_flags"])-int(flag in old["remedy_flags"])
        deltas[key] = diff
    old_fp, new_fp = before["false_by_rule"], after["false_by_rule"]
    return dict(defects=deltas, false_by_rule={k: new_fp.get(k, 0)-old_fp.get(k, 0)
                                              for k in sorted(old_fp.keys() | new_fp.keys())})


def vectors(row, refs, baseline="C"):
    """Keep false reports separate from ground truth. A missing rating is not zero."""
    arms = {}
    for key, a in row["arms"].items():
        findings, decisions = a["review"]["findings"], a["decisions"]
        false = Counter(f["rule"] for f, d in zip(findings, decisions, strict=True) if d["match"] == "false")
        hits = {}
        for identity, point in a["score"]["points"].items():
            i = point["index"]
            f, d = findings[i], decisions[i]
            ref = refs[int(d["match"][1:])]
            require(ref["defect_id"] == identity, "Wrong reference for selected finding")
            hits[identity] = dict(root_cause=d["root_cause"]/2, impact=d["impact"]/2, fix=d["fix"]/2,
                                  severity=f["severity"], severity_correct=f["severity"] == ref["severity"],
                                  rule_correct=f["rule"] == ref["rule"], located=scoring.located(f, ref),
                                  remedy_flags=d.get("remedy_flags", []))
        arms[key] = dict(false_by_rule=dict(false), hits=hits, flags=a["score"]["flags"],
                         unresolved=optimization.unresolved(a))
    return dict(id=row["id"], group=row["group"], run=row["run"], arms=arms,
                changes={k: changes(arms[baseline], v, refs) for k, v in arms.items() if k != baseline},
                expected=[{field: ref[field] for field in ("defect_id", "rule", "severity")} for ref in refs])


def matched_metrics(records, arms=ARMS):
    """Use exactly the same detected defects for every arm's severity and fix rates."""
    matched = [(ref, r["arms"]) for r in records for ref in r["expected"]
               if all(ref["defect_id"] in r["arms"][a]["hits"] for a in arms)]
    target = [(ref, scores) for ref, scores in matched if ref["rule"] == RULE and ref["severity"] == "P2"]
    result = {}
    for a in arms:
        hits = [s[a]["hits"][ref["defect_id"]] for ref, s in matched]
        result[a] = dict(target_fp=sum(r["arms"][a]["false_by_rule"].get(RULE, 0) for r in records),
                         matched=len(hits), p2=len(target),
                         p2_to_p3=sum(s[a]["hits"][ref["defect_id"]]["severity"] == "P3" for ref, s in target),
                         severity=100*mean(h["severity_correct"] for h in hits) if hits else None,
                         fix=100*mean(h["fix"] for h in hits) if hits else None)
    return result


def analyze(results, refs, policy, arms=ARMS):
    data = [vectors(r, refs[r["id"]], arms[0]) for r in results]
    cases = optimization.scored_cases(results, arms)
    table = matched_metrics(data, arms)
    for key in arms:
        table[key].update(scoring.summarize(cases, key))
        table[key].update(scoring.quality_v2(cases, key, policy))
    contrasts = {m: (effects({k: v[m] for k, v in table.items()}) if arms == ARMS
                     else table[arms[1]][m]-table[arms[0]][m])
                 for m in ("target_fp", "p2_to_p3", "severity", "fix", "f1", "overall")
                 if all(v[m] is not None for v in table.values())}
    resolved = [r for r in data if not any(a["unresolved"] for a in r["arms"].values())]
    return data, dict(arms=table, effects=contrasts, resolved_pairs=len(resolved),
                      resolved=matched_metrics(resolved, arms))


def alternative_metrics(results, pair=ALTERNATIVE_ARMS):
    """Describe saved option labels without rescoring or affecting the gate."""
    def risky(option):
        return option["changes_contract"] or option["regresses"]

    # Measure retention only on defects found by both versions.
    shared = {k: [] for k in pair}
    for row in results:
        left, right = (row["arms"][k]["score"]["points"] for k in pair)
        for identity in left.keys() & right.keys():
            for key in pair:
                arm = row["arms"][key]
                index = arm["score"]["points"][identity]["index"]
                shared[key].append(arm["decisions"][index].get("alternatives", []))

    totals = {}
    for key in pair:
        arms = [row["arms"][key] for row in results]
        fixes = [d["alternatives"] for a in arms for d in a["decisions"] if d.get("alternatives")]
        multiple = [fix for fix in fixes if len(fix) > 1]
        options = [o for fix in fixes for o in fix]
        matched = shared[key]
        full = [fix for fix in matched if any(o["score"] == 2 for o in fix)]
        totals[key] = dict(fixes=len(fixes), multiple=len(multiple), options=len(options),
                           risky_options=sum(map(risky, options)),
                           risky_multiple=sum(any(map(risky, fix)) for fix in multiple),
                           matched=len(matched), matched_risky=sum(any(map(risky, fix)) for fix in matched),
                           matched_full=len(full),
                           matched_full_without_risk=sum(not any(map(risky, fix)) for fix in full))
    return totals


def gate_diagnostics(results, refs, cfg, arms=ARMS):
    """Compare each candidate with the first arm for diagnostics only."""
    gates = {}
    for k in arms[1:]:
        paired = [dict(r, arms=dict(A=r["arms"][arms[0]], C=r["arms"][k])) for r in results]
        gate = compare(paired, refs, dict(rule=RULE, kind="false_positive"), cfg)
        gates[k] = {field: gate[field] for field in ("state", "failed", "manual", "gain_pp", "noise_pp")}
    return gates


def run(root, live=False, prepare=False, *, guidance_only=False, verify_alternatives=False,
        classify_contract=False, trace_contract=False, check_consistency=False, repair_only=False,
        structured_repairs=False, author_repairs=False, value_repairs=False):
    require(sum((guidance_only, verify_alternatives, classify_contract, trace_contract, check_consistency,
                 repair_only, structured_repairs, author_repairs, value_repairs)) <= 1,
            "Select only one experiment")
    spec = read(root / "panel.json")
    cfg = load()
    policy = cfg["improvement"]["replication"]
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target="specification")
    trial.snapshot = spec["snapshot"]
    trial.training_reviews = None
    constrained = author_repairs or value_repairs
    repair_mode = repair_only or structured_repairs or constrained
    if repair_mode:
        source = ROOT / repair.SOURCE
        old = read(source / "protocol.json")
        frozen = old["versions"][repair.SOURCE]
        require(frozen == consistency_pair(trial, spec["C"], spec["E"])[repair.SOURCE],
                "Wrong source reviewer")
        versions = repair.prompts(frozen[PROMPT])
        if constrained or structured_repairs:
            baseline = versions[repair.STRUCTURED_ARMS[0]]
            if constrained:
                control, candidate = repair.VALUE_ARMS if value_repairs else repair.AUTHOR_ARMS
                edit = repair.VALUE_EDIT if value_repairs else repair.AUTHOR_EDIT
                revised = baseline.replace(repair.OUTPUT, edit + "\n\n" + repair.OUTPUT)
                versions = {control: baseline, candidate: revised}
            else:
                versions = dict.fromkeys(repair.STRUCTURED_ARMS, baseline)
    elif check_consistency:
        versions = consistency_pair(trial, spec["C"], spec["E"])
    elif trace_contract:
        versions = trace_pair(trial, spec["C"], spec["E"])
    elif classify_contract:
        versions = contract_pair(trial, spec["C"], spec["E"])
    elif verify_alternatives:
        versions = alternative_pair(trial, spec["C"], spec["E"])
    elif guidance_only:
        versions = guidance_pair(trial, spec["C"], spec["E"])
    else:
        versions = variants(spec["C"], spec["E"])
    arms = tuple(versions)
    traced = arms if check_consistency else ()
    if trace_contract:
        traced = TRACE_ARMS[1:]
    rows = [r for r in trial.rows if r["id"] in spec["ids"] and r["split"] == "training"]
    require(rows and any(trial.refs[r["id"]] for r in rows) and [r["id"] for r in rows] == spec["ids"] and
            len({r["sha256"] for r in rows}) == len(rows), "Expected distinct training inputs in source order")
    runs = spec["runs"]
    limits = spec["limits"]
    require(type(runs) is int and 1 <= runs <= policy["max_runs"] and
            type(spec["workers"]) is int and 1 <= spec["workers"] <= policy["workers"] and
            type(limits["max_calls"]) is int and 0 < limits["max_calls"] <= policy["max_calls"] and
            0 < limits["max_usd"] <= policy["max_usd"], "Invalid trial limits")
    require(prepare or (root / "protocol.json").is_file(), "Run --prepare before starting a new trial")
    trial.verify_only = not prepare and not live
    pairs = runs*len(rows)
    extra = {}
    if repair_mode:
        repair.check_source(old, spec, trial, rows)
        inputs = repair.frozen_inputs(source, trial, rows, runs, frozen, split_contracts)
        pairs = sum(bool(p["findings"]) for batch in inputs for p in batch)
        extra = dict(frozen_inputs=optimization.fingerprint(inputs), source_arm=repair.SOURCE)
        if structured_repairs or constrained:
            control = arms[0]
            previous = read(ROOT / control / "protocol.json")
            require(previous["frozen_inputs"] == extra["frozen_inputs"]
                    and previous["versions"][control] == versions[control], "Repair inputs or prompt changed")
            extra["structured_arm"] = arms[1] if structured_repairs else control
            extra["formats"] = {str(len(p["findings"])): repair.response_format(p["findings"])
                                for batch in inputs for p in batch if p["findings"]}
            if constrained:
                require(previous["structured_arm"] == control and previous["formats"] == extra["formats"],
                        "Structured control changed")
                mode = "value" if value_repairs else "author"
                extra[f"{mode}_arm"] = arms[1]
                extra[f"{mode}_formats"] = optimization.fingerprint([
                    repair.response_format(p["findings"], **{f"{mode}_diff": p["diff"]})
                    for batch in inputs for p in batch if p["findings"]])
    else:
        for v in versions.values():
            portable.prepare(v, rows[0]["text"], trial.model)
    require(pairs*(len(arms)+1) <= limits["max_calls"], "Invalid trial call limit")
    trial.freeze("protocol.json", dict(panel=optimization.fingerprint(spec), source=trial.stamp,
                 inputs=optimization.fingerprint(rows), versions=versions, scoring=cfg["scoring"],
                 model=trial.model, judge=trial.judge, rubric=optimization.fingerprint(trial.prompt),
                 order=[[order(i, j, arms) for j in range(len(rows))] for i in range(1, runs+1)], **extra))
    if prepare:
        print("Prepared", runs, "rounds of", len(rows), "paired PRs", limits)
        return
    budget = experiment.Budget(root / "ledger", limits, offline=not live)
    trial.budget = budget
    results = []
    for i in range(1, runs+1):
        def evaluate(pair):
            j, row = pair
            labels = {arm: f"arm{idx}" for idx, arm in enumerate(order(i, j, arms))}
            if repair_mode:
                payload = inputs[i-1][j]
                reviews = {label: repair.generate(payload, versions[arm], f"{i:02}-{j:02}-fix-{arm}", trial,
                                                  structured=arm == extra.get("structured_arm"),
                                                  author=arm == extra.get("author_arm"),
                                                  value_only=arm == extra.get("value_arm"))
                           for arm, label in labels.items()}
            else:
                reviews = {label: trial.reviewer(row, versions[arm], run=i, keep_incomplete=True)
                           for arm, label in labels.items()}
            traces = {}
            for arm in traced:
                label = labels[arm]
                reviews[label], traces[arm] = split_contracts(reviews[label], row["text"])
            # Prefix the judge cache key by round and PR even for identical findings.
            local = copy(trial)

            class PerCase:
                def call(self, name, *args):
                    return budget.call(f"{i:02}-{j:02}-{name}", *args)

            local.budget = PerCase()
            graded = local.evaluate_reviews(row, reviews, {k: labels[k] for k in arms}, i, None)
            result = dict(graded, run=i, group=row["group"], target=row["target"])
            if traced:
                result["contracts"] = traces
            return result

        with ThreadPoolExecutor(max_workers=spec["workers"]) as pool:
            batch = list(pool.map(evaluate, enumerate(rows)))
        if traced:
            observations = [dict(id=r["id"], run=i, arm=arm, findings=r["contracts"][arm])
                            for r in batch for arm in traced]
            trial.freeze(f"contracts-{i}.json", observations)
            for r in batch:
                del r["contracts"]
        trial.freeze(f"round-{i}.json", batch)
        results.extend(batch)
        cases = optimization.scored_cases(batch, arms)
        print("Round", i, {k: round(scoring.quality_v2(cases, k, cfg["scoring"])["overall"], 2)
                           for k in arms}, "unresolved pairs",
              sum(any(optimization.unresolved(a) for a in r["arms"].values()) for r in batch),
              "usage", budget.usage(), flush=True)
    cases = optimization.scored_cases(results, arms)
    trial.freeze("scores.json", scoring.quality_report(cases, arms, cfg["scoring"]))
    data, report = analyze(results, trial.refs, cfg["scoring"], arms)
    report["gates"] = gate_diagnostics(results, trial.refs, cfg, arms)
    if verify_alternatives or classify_contract or traced or repair_mode:
        report["alternatives"] = alternative_metrics(results, arms)
    if repair_mode:
        report["repairs"] = repair.paired_metrics(results, arms)
    if structured_repairs or constrained:
        report["coverage"] = repair.coverage(results, arms)
    if author_repairs:
        report["author_usage"] = repair.author_usage(inputs, results)
    report["rounds"] = [analyze([r for r in results if r["run"] == i], trial.refs, cfg["scoring"], arms)[1]
                        for i in range(1, runs+1)]
    write(root / "vectors.json", data)
    write(root / "comparison.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    study = parser.add_mutually_exclusive_group()
    study.add_argument("--v12-1", action="store_true", help="Compare E to E without the common table guidance")
    study.add_argument("--verify-alternatives", action="store_true", help="Check each fix option in v12.1a")
    study.add_argument("--classify-contract", action="store_true", help="Classify obligations before fixes in v12.1b")
    study.add_argument("--trace-contract", action="store_true", help="Record contract classifications in v12.1c")
    study.add_argument("--check-consistency", action="store_true", help="Compare v12.1c and v12.1d classifications")
    study.add_argument("--repair-only", action="store_true", help="Regenerate only fixes from frozen v12.1d inputs")
    study.add_argument("--structured-repairs", action="store_true", help="Require every finding ID in v12.1f")
    study.add_argument("--author-repairs", action="store_true", help="Reserve open decisions for the author in v12.1g")
    study.add_argument("--value-repairs", action="store_true", help="Keep only author values symbolic in v12.1h")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Billable reviews and joint grading")
    args = parser.parse_args()
    root = ROOT / "v12.1" if args.v12_1 else ROOT
    if args.verify_alternatives:
        root = ROOT / "v12.1a"
    if args.classify_contract:
        root = ROOT / "v12.1b"
    if args.trace_contract:
        root = ROOT / "v12.1c"
    if args.check_consistency:
        root = ROOT / "v12.1d"
    if args.repair_only:
        root = ROOT / "v12.1e"
    if args.structured_repairs:
        root = ROOT / "v12.1f"
    if args.author_repairs:
        root = ROOT / "v12.1g"
    if args.value_repairs:
        root = ROOT / "v12.1h"
    require((root / "panel.json").is_file(), "Missing private panel.json for this comparison")
    lock = root / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(root, args.live, args.prepare, guidance_only=args.v12_1,
            verify_alternatives=args.verify_alternatives, classify_contract=args.classify_contract,
            trace_contract=args.trace_contract, check_consistency=args.check_consistency,
            repair_only=args.repair_only, structured_repairs=args.structured_repairs,
            author_repairs=args.author_repairs, value_repairs=args.value_repairs)
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
