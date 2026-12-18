"""Inspect contract and behavior (v13.6), optionally with independent evidence (v13.7)."""
import argparse
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from types import SimpleNamespace

from . import correction, edit_comparison, expanded, experiment, optimization, portable, replication
from . import preservation as prior
from .core import REVIEW, load, require
from .experiment import read
from .optimization import fingerprint
from .targets import sections

SOURCE = experiment.PILOT / "v13.5-measure"
ROOT = experiment.PILOT / "v13.6-measure"
EVIDENCE_ROOT = experiment.PILOT / "v13.7-measure"
ORIGINAL = "Return only a JSON object with a findings array (empty if clean)."
STRUCTURED = """Return only a JSON object with checks first, then findings (an array, empty if clean).
checks is an array with one object per changed file, even if there is no finding.
Use this shape with brief factual strings, no analysis or private reasoning:
{"path":"repository relative","contract":{"inputs":"explicit input constraints",
"required":"required output or state","invalid":"required handling of excluded input"},
"behavior":{"case":"concrete input or event","scope":"allowed","expected":"required result",
"actual":"result produced by changed code"},"verdict":"pass"}
Use "unspecified" for unstated terms. Use scope allowed, excluded or unknown.
For each file record the case that demonstrates its finding, or a challenging valid
case if clean. Record the observable effect, not advice. Set verdict to fail for
a demonstrated violation, pass for agreement, or unclear for insufficient evidence.
Each value should be short. Keep findings separate and self-contained."""
EVIDENCE_METHOD = """Keep the two sources independent. For requirement, extract only explicit specification
comments. Derive contract and expected behavior from their words, never from what the
implementation happens to do. Do not add preconditions to make the implementation fit.
For implementation, independently extract the code lines that determine the result,
including relevant operations in execution order. Derive actual behavior only from
executable code and language semantics, never from what the comments promise.
Quote complete lines from this file's new side without diff markers or indentation,
keeping the # for comments. Use [] for absent evidence. Compare on the same case.
Keep verdict at file level, outside behavior."""
EVIDENCE = STRUCTURED.replace(
    '"contract":', '"requirement":["verbatim specification comment"],"contract":'
).replace(
    '"behavior":', '"implementation":["verbatim code line"],"behavior":'
) + "\n" + EVIDENCE_METHOD


def candidate(base):
    """Change only the output contract of the generated code reviewer."""
    require(portable.check(base) == "code" and base[REVIEW].count(ORIGINAL) == 1
            and correction.INDEPENDENT in base[REVIEW], "Expected the independent code reviewer")
    return base | {REVIEW: base[REVIEW].replace(ORIGINAL, STRUCTURED)}


def evidence_candidate(previous):
    require(portable.check(previous) == "code" and previous[REVIEW].count(STRUCTURED) == 1,
            "Expected the v13.6 diagnostic reviewer")
    return previous | {REVIEW: previous[REVIEW].replace(STRUCTURED, EVIDENCE)}


def evidence_locations(section, check):
    """Match whole lines from the Python panel by file and source, without executing code."""
    sources = {"requirement": {}, "implementation": {}}
    number = None
    for line in section.splitlines():
        header = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if header:
            number = int(header[1])
        elif number is not None and line.startswith((" ", "+")):
            text = line[1:].strip()
            if text:
                source = "requirement" if text.startswith("#") else "implementation"
                sources[source].setdefault(text, []).append(number)
            number += 1
    locations = {}
    for source, lines in sources.items():
        quotes = check.get(source)
        if not isinstance(quotes, list) or not all(isinstance(q, str) and q.strip() for q in quotes):
            locations[source] = dict(status="invalid", lines=[])
            continue
        matches = [lines.get(q.strip(), []) for q in quotes]
        status = "missing" if not quotes else "matched" if all(matches) else "unmatched"
        locations[source] = dict(status=status, lines=matches)
    return locations


def evidence_index(results, rows):
    """Distinguish dropped Python comment markers without changing strict matches."""
    files = {row["id"]: dict(sections(row["text"])) for row in rows}
    index = []
    for result in results:
        for path, record in result["checks"].items():
            sources = record["evidence"]
            requirement = sources["requirement"]
            if requirement["status"] == "unmatched":
                quotes = record["check"]["requirement"]
                marked = [q if q.strip().startswith("#") else "# " + q.strip() for q in quotes]
                section = files[result["id"]][path]
                recovered = evidence_locations(section, {"requirement": marked})["requirement"]
                if recovered["status"] == "matched":
                    requirement = dict(recovered, status="omitted_marker")
            index.append(dict(run=result["run"], id=result["id"], path=path, requirement=requirement,
                              implementation=sources["implementation"]))
    return index


def observations(patch, response):
    """Preserve missing and malformed evidence as unavailable without changing a finding."""
    checks = response.get("checks")
    items = [x for x in checks if isinstance(x, dict)] if isinstance(checks, list) else []
    before = "checks" in response and list(response)[0] == "checks"
    records = {}
    for path, _ in sections(patch):
        matches = [x for x in items if x.get("path") == path]
        status = "missing" if not matches else "duplicate" if len(matches) > 1 else "ok"
        item = matches[0] if len(matches) == 1 else {}
        if item:
            for field, keys in (("contract", {"inputs", "required", "invalid"}),
                                ("behavior", {"case", "scope", "expected", "actual"})):
                obj = item.get(field)
                if (not isinstance(obj, dict) or obj.keys() != keys
                        or not all(isinstance(v, str) and v.strip() for v in obj.values())):
                    status = "invalid"
                    break
            if status == "ok" and (item["behavior"]["scope"] not in ("allowed", "excluded", "unknown")
                                   or item.get("verdict") not in ("pass", "fail", "unclear")):
                status = "invalid"
            if status == "ok" and not before:
                status = "late"
        records[path] = dict(status=status, check=item)
    return records


def check_index(results):
    """Locate verdicts for inspection only. Keep malformed records marked as such."""
    index = []
    for row in results:
        arm = row["arms"]["C"]
        for path, record in row["checks"].items():
            item = record["check"]
            behavior = item.get("behavior")
            nested = isinstance(behavior, dict) and "verdict" in behavior
            if "verdict" in item and nested:
                source, verdict = "ambiguous", None
            elif nested:
                source, verdict = "behavior", behavior["verdict"]
            else:
                source, verdict = ("file" if "verdict" in item else "missing"), item.get("verdict")
            matches = [d["match"] for f, d in zip(arm["review"]["findings"], arm["decisions"], strict=True)
                       if f["path"] == path]
            index.append(dict(run=row["run"], id=row["id"], path=path, status=record["status"],
                              source=source, verdict=verdict, matches=matches))
    return index


def controls(trial, evidence=False):
    """Verify both archived review arms against their exact requests before new calls."""
    saved = read(SOURCE / "protocol.json")
    baseline = trial.versions["code"]
    previous = read(SOURCE / "candidate.json")["version"]
    rows = [x for x in trial.rows if x["split"] == "validation"]
    replication.check_sources([x for x in trial.rows if x["split"] == "training"], rows)
    require(saved["config"] == fingerprint(trial.cfg) and saved["panel"] == fingerprint(rows)
            and saved["model"] == trial.model and saved["judge"] == trial.judge
            and saved["rubric"] == fingerprint(trial.prompt) and saved["base"] == fingerprint(baseline)
            and portable.changes(baseline, previous) == [REVIEW], "Changed v13.5 protocol")
    trial.snapshot = saved["snapshot"]
    source = ROOT if evidence else SOURCE
    versions = (("A", prior.ROOT, baseline), ("C", SOURCE, previous))
    if evidence:
        current = candidate(previous)
        require(read(ROOT / "protocol.json")["version"] == current, "Changed v13.6 reviewer")
        versions = (("B", SOURCE, previous), ("C", ROOT, current))
    archive = {}
    for arm, path, _ in versions:
        replay = copy(trial)
        replay.budget = experiment.Budget(path / "ledger", {}, offline=True)
        archive[arm] = replay
    batches = []
    for run in range(1, trial.policy["replication"]["initial_runs"] + 1):
        batch = []
        for row, record in zip(rows, read(source / f"round-{run}.json"), strict=True):
            require(record["id"] == row["id"] and record["run"] == run, "Unpaired control")
            pair = {}
            for key, (arm, _, version) in zip("AB", versions, strict=True):
                local = prior.scoped(archive[arm], row, run)
                result = local.reviewer(row, version, run=run, keep_incomplete=True)
                require(result == record["arms"][arm]["review"] and result["model"] == trial.snapshot,
                        "Changed review or model")
                pair[key] = result
            batch.append(pair)
        batches.append(batch)
    return rows, batches, versions[-1][2]


def run(root, cfg, *, live=False, prepare=False, evidence=False):
    require(not (prepare and live), "Choose one mode")
    trial = optimization.Trial(expanded.ROOT, cfg, output=root, expanded_target="code")
    trial.budget.offline = True
    rows, batches, previous = controls(trial, evidence)
    version = evidence_candidate(previous) if evidence else candidate(previous)
    policy = trial.policy["replication"]
    limits = dict(max_calls=2*len(rows)*len(batches), max_usd=min(policy["max_usd"], trial.policy["max_usd"]))
    require(limits["max_calls"] <= min(policy["max_calls"], trial.policy["max_calls"]), "Call budget exceeded")
    for row in rows:
        portable.prepare(version, row["text"], trial.model)
    source = ROOT if evidence else SOURCE
    trial.freeze("protocol.json", dict(source=fingerprint(read(source / "protocol.json")),
                                       controls=fingerprint(batches), version=version, limits=limits))
    print("Verified", len(rows)*len(batches), "pairs", limits, flush=True)
    if prepare:
        return
    trial.budget = experiment.Budget(root / "ledger", limits, offline=not live)
    results = []
    for run_id, batch in enumerate(batches, 1):
        def evaluate(index):
            row = rows[index]
            local = prior.scoped(trial, row, run_id)
            new, checks = review(local, row, version, run_id)
            if evidence:
                for path, section in sections(row["text"]):
                    checks[path]["evidence"] = evidence_locations(section, checks[path]["check"])
            arms = batch[index] | {"C": new}
            labels = {k: f"arm{(run_id+index+i)%3}" for i, k in enumerate(arms)}
            blind = {labels[k]: v for k, v in arms.items()}
            pair = local.evaluate_reviews(row, blind, labels, run_id, None)
            return dict(pair, run=run_id, group=row["group"], target="code", split="validation", checks=checks)

        first = evaluate(0)
        with ThreadPoolExecutor(max_workers=policy["workers"]) as pool:
            current = [first, *pool.map(evaluate, range(1, len(rows)))]
        trial.freeze(f"round-{run_id}.json", current)
        print("Round", run_id, trial.budget.usage(), flush=True)
        results.extend(current)

    report = {}
    for a, b in (("A", "B"), ("A", "C"), ("B", "C")):
        paired = [dict(r, arms=dict(A=r["arms"][a], C=r["arms"][b])) for r in results]
        report[a+b] = dict(gate=replication.compare(paired, trial.refs, prior.CLUSTER, cfg),
                           total=edit_comparison.retention(paired, trial.refs, "C"),
                           target=edit_comparison.retention(paired, trial.refs, "C", prior.RULE))
    errors = error_records(results, trial.refs)
    trial.freeze("errors.json", errors)
    trial.freeze("comparison.json", report)
    trial.freeze("check-index.json", check_index(results))
    if evidence:
        trial.freeze("evidence-index.json", evidence_index(results, rows))
    print("Diagnostics", Counter(v["status"] for r in results for v in r["checks"].values()),
          Counter(e["error"] for e in errors), report["AC"]["gate"]["state"])


def review(trial, row, version, run, *, decode=None):
    """Capture the same response that the existing review parser reads, once per PR."""
    local = copy(trial)
    traces = []

    def capture(*args):
        answer, stats = trial.budget.call(*args)
        traces.append(observations(row["text"], answer))
        return (decode(answer) if decode else answer), stats

    local.budget = SimpleNamespace(call=capture)
    result = local.reviewer(row, version, run=run, keep_incomplete=True)
    trace, = traces
    return result, trace


def error_records(results, refs):
    """Join judged false findings and missed reference identities to the original file."""
    records = []
    for row in results:
        arm = row["arms"]["C"]
        trace = row["checks"]
        def add(kind, path, rule, index):
            item = trace.get(path, dict(status="unmapped", check={}))
            records.append(dict(run=row["run"], id=row["id"], error=kind,
                                path=path, rule=rule, index=index, **item))
        for i, (finding, decision) in enumerate(zip(arm["review"]["findings"], arm["decisions"], strict=True)):
            if decision["match"] == "false":
                add("false", finding["path"], finding["rule"], i)
        for i, ref in enumerate(refs[row["id"]]):
            if ref["defect_id"] not in arm["score"]["points"]:
                add("miss", ref["path"], ref["rule"], i)
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", action="store_true", help="Compare v13.5 and v13.6 with v13.7")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--live", action="store_true", help="Review and jointly judge via the paid API")
    args = parser.parse_args()
    root = EVIDENCE_ROOT if args.evidence else ROOT
    root.mkdir(parents=True, exist_ok=True)
    lock = root / "run.lock"
    lock.touch(exist_ok=False)
    try:
        run(root, load(), **vars(args))
    finally:
        lock.unlink()
