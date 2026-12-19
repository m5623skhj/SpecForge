"""Restore the first pilot's code reviewer and jointly grade four versions on the same panel."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import copy

from . import expanded, experiment, frozen_impact, impact, optimization, selective, service
from . import preservation as prior
from .core import REVIEW, digest, load, require
from .experiment import read
from .optimization import fingerprint

ROOT = experiment.PILOT / "v1-v13-comparison"
ARMS = ("V1", "v13.7", "v13.9", "v13.10")
# Both reviewer files at 867bb7d and the first measured B arm at 938f65e.
ORIGINAL = "fbbc2f6b4eac1605b6a8c8d0825a2d371c7f98db13d4b8cda7da2958c7c54aaf"


def restore(root, model):
    version = read(root / "frozen.json")["versions"]["code"]["B"]
    require(fingerprint(version) == ORIGINAL, "Changed V1 reviewer")
    rows = [r for r in read(root / "manifest.json") if r["target"] == prior.TARGET]
    require(len(rows) == len({r["id"] for r in rows}) == 20, "Incomplete V1 panel")
    for row in rows:
        diff = (root / "inputs" / row["split"] / (row["id"] + ".diff")).read_text(encoding="utf8")
        record = read(root / "ledger" / f"B-{row['id']}.json")
        payload = service.review_payload(version, diff)
        require(digest(diff) == row["sha256"] and "answer" in record and
                digest(service.encode([version[REVIEW], payload, model])) == record["fingerprint"],
                "Original reviewer request mismatch")
    return version


def replay(trial, panel, runs, controls, archive, base):
    """Rebuild saved candidates from offline ledgers. Never reuse an old grade in the comparison."""
    histories = {}
    for module in (impact, frozen_impact):
        local = copy(trial)
        local.root = module.ROOT
        local.verify_only = True
        protocol = read(local.root / "protocol.json")
        require(protocol["controls"] == fingerprint(controls) and protocol["panel"] == fingerprint(panel)
                and protocol["base"] == fingerprint(base), "Different historical controls or panel")
        if module is impact:
            require(protocol["version"] == impact.candidate(base), "Different v13.9 reviewer")
            limits = protocol["limits"]
            reserved = int((local.root / "incomplete.json").is_file())
            local.budget = impact.ScaleBudget(local.root, dict(limits, max_calls=limits["max_calls"] - reserved),
                                              limits, offline=True)
        else:
            require(protocol["prompt"] == frozen_impact.PROMPT and protocol["fields"] == list(impact.FIELDS),
                    "Different v13.10 explainer")
            local.budget = experiment.Budget(local.root / "ledger", protocol["limits"], offline=True)
        for i in runs:
            batch = []
            for row in panel:
                key = i, row["id"]
                saved = archive[key]
                if module is impact:
                    result = impact.evaluate(local, protocol["version"], row, saved)
                else:
                    result = frozen_impact.evaluate(local, row, saved)
                batch.append(result)
                control = saved["arms"]["C"]["review"]
                require(result["arms"]["A"]["review"] == control, "Different paired v13.7 review")
                histories.setdefault(key, [control]).append(result["arms"]["C"]["review"])
            local.freeze(f"round-{i}.json", batch)
    return histories


def evaluate(trial, row, number, version, history):
    local = prior.scoped(trial, row, number)
    fresh = local.reviewer(row, version, run=number, keep_incomplete=True)
    shift = (int(row["sha256"][:8], 16) + number) % len(ARMS)
    labels = {arm: f"arm{(i + shift) % len(ARMS)}" for i, arm in enumerate(ARMS)}
    blind = dict(zip(labels.values(), [fresh, *history], strict=True))
    result = local.evaluate_reviews(row, blind, labels, number, None)
    return dict(result, run=number, group=row["group"], target=prior.TARGET, split="validation")


def run(root, cfg, *, prepare=False, live=False):
    require(not (prepare and live), "Select one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target=prior.TARGET)
    trial.verify_only = not (prepare or live)
    original = restore(experiment.PILOT, trial.model)
    versions, panel, rows, runs, controls, archive = selective.frozen_panel(trial, cfg)
    history = replay(trial, panel, runs, controls, archive, versions["C"])
    policy = trial.policy["replication"]
    limits = dict(max_calls=2 * len(history), max_usd=policy["max_usd"])
    require(limits["max_calls"] <= policy["max_calls"], "Replication call budget exceeded")
    trial.freeze("protocol.json", dict(arms=list(ARMS), original=original, panel=fingerprint(panel),
                                      history=fingerprint([[i, cid, history[i, cid]] for i in runs for cid in rows]),
                                      controls=fingerprint(controls), limits=limits))
    print("Verified V1 and archived reviews", len(history) * 3, limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    results = []
    for i in runs:
        def review(cid):
            return evaluate(trial, rows[cid], i, original, history[i, cid])

        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            batch = list(pool.map(review, rows))
        trial.freeze(f"round-{i}.json", batch)
        results.extend(batch)
        print("Round", i, "usage", trial.budget.usage(), flush=True)
    reports = selective.comparisons(results, trial.refs, cfg, ARMS)
    trial.freeze("comparison.json", reports)
    trial.freeze("rules.json", selective.rule_counts(results, trial.refs, ARMS))
    for pair, report in reports.items():
        print(pair, report["gate"]["state"], report["counts"], report["total"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Verify original and archived requests offline")
    mode.add_argument("--live", action="store_true", help="Billable V1 reviews and joint blind grading")
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = ROOT / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(ROOT, load(), **vars(args))
    finally:
        lock.unlink()
