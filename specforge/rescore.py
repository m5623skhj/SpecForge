"""Re-score frozen local reviews. Never calls a reviewer or modifies a reference."""
import argparse
import math
import os
from pathlib import Path

from . import experiment as exp, scoring, service
from .core import REVIEWERS, digest, load, require
from .experiment import PILOT, read, write
from .service import encode


def control():
    # Same file and same line, two unrelated defects. The key stays local.
    path = "orders.md"
    def finding(i, claim, evidence, fix):
        return dict(id=f"f{i}", path=path, condition=claim, evidence=evidence, fix=fix)

    return dict(diff="+Orders must accept every integer from 1 through 10 inclusive. "
                "Receipt ID must be a string.\n+Only 1 through 8 are accepted. Receipt ID is a number.",
                defects=[dict(id="g0", path=path, condition="orders of 9 or 10",
                              root_cause="upper bound 8", impact="valid sizes rejected",
                              expected_fix="accept 1 through 10"),
                         dict(id="g1", path=path, condition="reading a receipt", root_cause="numeric ID",
                              impact="string contract violated", expected_fix="return string")],
                forbidden_claims=[], findings=[
                    finding(0, "A client expecting text receives a numeric identifier.",
                            "Receipt ID is a number", "Serialize the receipt ID as text."),
                    finding(1, "The cap rejects valid orders of nine and ten.",
                            "Only 1 through 8", "Raise the maximum from 8 to 9."),
                    finding(2, "An order of one is incorrectly rejected.",
                            "1 through 8", "Allow one as the lower bound."),
                    finding(3, "The limit of eight excludes two supported sizes.",
                            "Only 1 through 8", "Accept all integers 1 to 10 inclusive.")])


def calibrate(answer):
    decisions = scoring.validate_answer(control(), answer)
    require([decisions[f"f{i}"]["match"] for i in range(4)] == ["g1", "g0", "false", "g0"],
            "STOP: control defect identity failed")
    require([decisions[f"f{i}"]["fix"] for i in range(4)] == [2, 1, 0, 2],
            "STOP: control remedy ratings failed")
    return decisions


def remedy_control():
    case = control()
    issue = case["findings"][0]
    options = [
        "Return the receipt ID as text or change the contract to accept numbers.",
        "Change the contract to permit numeric IDs.",
        "Return the ID as a string or serialize the ID as text.",
    ]
    case["findings"] = [dict(issue, id=f"f{i}", fix=fix) for i, fix in enumerate(options)]
    return case


def check_remedies(answer):
    decisions = scoring.validate_answer(remedy_control(), answer)
    for i, (score, options) in enumerate([(1, [0, 2]), (0, [0]), (2, [2, 2])]):
        item = decisions[f"f{i}"]
        require(item["match"] == "g1" and item["fix"] == score and
                sorted(o["score"] for o in item["alternatives"]) == options and
                ("changes_contract" in item["remedy_flags"]) == (i < 2),
                f"STOP: alternative remedy control failed for f{i}")


def prepare(root, cfg):
    rows = exp.dataset(root)
    supplement = read(root / "oracle.json")
    require(set(supplement) == {r["id"] for r in rows}, "Oracle coverage mismatch")
    frozen = read(root / "frozen.json")
    base = {k: v for k, v in cfg.items() if k not in ("scoring", "improvement")}
    require(digest(encode([frozen["versions"], rows, base])) == frozen["digest"], "Original trial changed")
    model = cfg["model"] | {"max_completion_tokens": min(cfg["experiment"]["max_completion_tokens"],
                                                       cfg["model"]["max_completion_tokens"])}
    cases = []
    for row in rows:
        cid, target = row["id"], row["target"]
        oracle = supplement[cid]
        refs = scoring.oracle(row, oracle)
        if row["split"] == "training":
            continue
        reviews = {}
        for arm in scoring.ARM_NAMES:
            source = "B" if arm == "D" and not frozen["changes"][target] else arm
            record = read(root / "ledger" / f"{source}-{cid}.json")
            version = frozen["versions"][target][source]
            request = service.review_request(version, row["text"], model)
            require(digest(encode([request.instructions, request.payload, request.model])) == record["fingerprint"],
                    "Original request mismatch")
            reviews[arm] = dict(record["stats"], findings=exp.parse_findings(request.complete(record["answer"])))
        payload, lookup = scoring.blind(row, refs, reviews, oracle["forbidden_claims"])
        cases.append(dict(id=cid, stage=row["split"], target=target, refs=refs, reviews=reviews,
                          payload=service.clean(payload), lookup=lookup))
    require(len({v["model"] for c in cases for v in c["reviews"].values()}) == 1, "Mixed reviewers")
    return cases, model


def assess(case, answer, policy, audit, human=None):
    payload = case["payload"]
    predicted = scoring.validate_answer(payload, answer)
    decisions = scoring.validate_answer(payload, human) if human is not None else predicted
    by_item = {key: decisions[f"f{i}"] for i, key in enumerate(case["lookup"])}
    scores = {}
    flags = set()
    for arm, review in case["reviews"].items():
        items = review["findings"]
        choices = [by_item[arm, j] for j in range(len(items))]
        result = scoring.score(case["refs"], items, choices, policy["weights"])
        flags.update(result["flags"])
        scores[arm] = dict(result, cost=review["cost"], seconds=review["seconds"])
    if audit:
        flags.add("audit")
    resolved = human is not None and not flags.intersection({"new", "uncertain"})
    agreement = None
    if human is not None:
        agreement = dict(count=len(predicted), matches=sum(d["match"] == predicted[k]["match"]
                                                          for k, d in decisions.items()))
    return dict(id=case["id"], target=case["target"], scores=scores, flags=sorted(flags),
                pending=bool(flags) and not resolved, agreement=agreement,
                mapping=case["lookup"], decisions=decisions)


def run(root, cfg, live=False, human=None, controls_only=False):
    cases, _ = prepare(root, cfg)
    policy = cfg["scoring"]
    judge = policy["judge"]
    require(judge["model"] == "gpt-6.1-terra" and judge["input_price"] >= 1
            and judge["output_price"] >= 5, "Verify judge pricing")
    model = cfg["model"] | {"name": judge["model"]} | {
        k: judge[k] for k in ("reasoning_effort", "input_price", "output_price", "max_completion_tokens")}
    directory = root / "facts-criteria"
    limit = dict(max_calls=judge["max_calls"], max_usd=judge["max_usd"])
    budget = exp.Budget(directory / "ledger", limit)
    instructions = service.fact_prompt()
    settings = {k: v for k, v in cfg.items() if k != "improvement"}
    def signature(prompt):
        return digest(encode([cases, prompt, scoring.measurement_config(settings), control(), remedy_control()]))
    manifest = directory / "freeze.json"
    legacy = service.skill("review-facts")
    if manifest.exists() and read(manifest)["fingerprint"] == signature(legacy):
        instructions = legacy
    stamp = signature(instructions)
    requests = {"control": control(), "remedy-control": remedy_control(),
                **{c["id"]: c["payload"] for c in cases if c["lookup"]}}
    require(len(requests) <= limit["max_calls"], "Not enough calls for a full comparison")
    print("Cases", len(cases), "controls + judge requests", len(requests), "limit", limit, flush=True)
    if not live and human is None:
        return
    if manifest.exists():
        require(read(manifest)["fingerprint"] == stamp, "Frozen evaluation changed")
    else:
        write(manifest, dict(fingerprint=stamp))
    labels = {}
    if human is not None:
        require(human["fingerprint"] == stamp, "Stale adjudication")
        labels = human["cases"]
        require(isinstance(labels, dict) and labels.keys() <= {c["id"] for c in cases}, "Invalid human labels")

    snapshots = set()
    def ask(name):
        if name not in requests:
            return {"decisions": []}
        if not live:
            require((budget.directory / f"{name}.json").is_file(), "Missing cached judgment")
        answer, stats = budget.call(name, instructions, requests[name], model)
        snapshots.add(stats["model"])
        require(len(snapshots) == 1, "Judge snapshot changed")
        return scoring.from_facts(requests[name], answer, criteria=True)

    calibrate(ask("control"))
    check_remedies(ask("remedy-control"))
    print("Passed both controls.", budget.usage(), flush=True)
    if controls_only:
        return
    n = math.ceil(len(cases)*policy["random_audit_percent"]/100)
    audit = {c["id"] for c in sorted(cases, key=lambda c: digest(stamp+c["id"]))[:n]}
    rows, queue = {}, {}
    for c in cases:
        cid = c["id"]
        result = assess(c, ask(cid), policy, cid in audit, labels.get(cid))
        rows.setdefault(c["stage"], []).append(result)
        if result["pending"]:
            queue[cid] = c["payload"]
        print(cid, budget.usage(), flush=True)
    calls, usd = budget.usage()
    report = dict(fingerprint=stamp, model=snapshots.pop(), effort=judge["reasoning_effort"],
                  calls=calls, usd=usd, stages={})
    for stage, outcomes in rows.items():
        tables = {}
        for target in (*REVIEWERS, "all"):
            selected = [r for r in outcomes if target in ("all", r["target"])]
            quality = cfg["quality"] | cfg["targets"].get(target, {}).get("quality", {})
            tables[target] = scoring.compare(selected, policy["quality"], quality)
            tables[target]["quality_v2"] = scoring.quality_report(selected, scoring.ARM_NAMES, policy)
        report["stages"][stage] = tables
        write(directory / f"{stage}-details.json", outcomes)
        print(stage, encode(tables["all"]))
    report["pending"] = len(queue)
    agreements = [r["agreement"] for group in rows.values() for r in group if r["agreement"] is not None]
    report["human_agreement"] = {k: sum(a[k] for a in agreements) for k in ("count", "matches")}
    report["state"] = ("manual" if queue or not agreements else
                       "pass" if all(t["state"] == "pass" for s in report["stages"].values()
                                     for t in s.values()) else "fail")
    write(directory / "audit.json", dict(fingerprint=stamp, cases=queue))
    write(directory / "results.json", report)
    print("Scoring requests", calls, "estimated USD", usd, "pending", len(queue))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Billable calibration then blind scoring")
    mode.add_argument("--calibrate", action="store_true", help="Only run the two billable controls")
    mode.add_argument("--human", type=Path, help="Reconcile a complete human label file offline")
    args = parser.parse_args()
    if args.live or args.calibrate:
        require(os.environ.get("OPENAI_API_KEY"), "Missing API key")
    lock = PILOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(PILOT, load(), args.live or args.calibrate, read(args.human) if args.human else None,
            controls_only=args.calibrate)
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
