"""Build and audit the private four-way benchmark. No model or GitHub calls."""
import argparse
import re
from collections import Counter, defaultdict

from . import experiment as exp, scoring, service
from .core import REVIEWERS, digest, load, require
from .targets import classify, sections

ROOT = exp.PILOT / "expanded"
SOURCE = exp.PILOT / "expanded-source" / "pairs.json"
SIZES = {"training": 40, "exploration": 20, "validation": 20, "holdout": 20}


def width(policy, panel_size, reuse):
    """Reserve one full comparison, including the fresh A, diagnostic C and selected D."""
    baseline = 0 if reuse else 2 * SIZES["training"] + 1
    for n in range(policy["max_candidates"], 0, -1):
        calls = (baseline + n + 1 + (n + 1) * panel_size
                 + (n + 2) * (SIZES["exploration"] + SIZES["validation"]) + 4 * SIZES["holdout"])
        if calls <= policy["max_calls"]:
            return n
    return 0


def materialize(pairs, root):
    """Paired variants share paths and context. Opaque IDs never enter the diff."""
    require(not (root / "manifest.json").exists(), "Benchmark already exists, refusing to overwrite")
    rows, oracle = [], {}
    for pair in pairs:
        target, stage = pair["target"], pair["split"]
        require(target in REVIEWERS and stage in SIZES and pair["files"], "Invalid benchmark source")
        group = "pair-" + digest(service.encode([target, [f["path"] for f in pair["files"]]]))[:16]
        for variant in ("good", "bad"):
            text, findings, defects, forbidden = "", [], [], []
            for file in pair["files"]:
                path = file["path"]
                require(re.fullmatch(r"[a-zA-Z0-9_./-]+", path) and ".." not in path, "Invalid fixture path")
                intro = file["intro"].splitlines()
                lines = intro + file[variant].splitlines()
                text += (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n"
                         f"+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + x + "\n" for x in lines))
                if variant == "good":
                    claim = file.get("forbidden_claim", file["cause"])
                    forbidden.append(f"{path}에서 다음 문제가 발생한다는 주장: {claim}")
                    continue
                shared = 0
                for a, b in zip(file["good"].splitlines(), file["bad"].splitlines()):
                    if a != b:
                        break
                    shared += 1
                first = len(intro) + shared + 1
                findings.append(dict(rule=file["rule"], severity=file["severity"], path=path,
                                     line=first, line_start=first, line_end=len(lines),
                                     reason=file["cause"], remedy=file["fix"]))
                defects.append(dict(defect_id=digest(group + path)[:16], condition=file["condition"],
                                    root_cause=file["cause"], impact=file["impact"],
                                    expected_fix=file["fix"],
                                    acceptable_alternatives=file.get("acceptable_alternatives", [])))
            cid = "X" + digest(text)[:16]
            meta = dict(id=cid, target=target, split=stage, group=group, sha256=digest(text))
            gold = dict(meta, findings=findings, forbidden=" ".join(forbidden))
            rows.append(meta)
            path = root / "inputs" / stage / (cid + ".diff")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
            exp.write(root / "gold" / stage / (cid + ".json"), gold)
            oracle[cid] = dict(gold_hash=digest(service.encode(gold)), defects=defects, forbidden_claims=forbidden)
    exp.write(root / "oracle.json", oracle)
    exp.write(root / "manifest.json", sorted(rows, key=lambda r: r["id"]))


def content_key(section):
    lines = [s[1:] for s in section.splitlines() if s.startswith("+") and not s.startswith("+++ ")]
    return "".join("".join(lines).split())


def audit(root, cfg):
    rows = exp.dataset(root, SIZES)
    oracle = exp.read(root / "oracle.json")
    require(set(oracle) == {r["id"] for r in rows}, "Missing or orphaned answers")
    groups, bodies, owners = defaultdict(list), {}, {}
    previous = []
    for path in (exp.PILOT, exp.PILOT / "improvement", exp.PILOT / "replication"):
        if not (path / "manifest.json").exists():
            continue
        for old_row in exp.read(path / "manifest.json"):
            previous.append(old_row)
            old_path = path / "inputs" / old_row["split"] / (old_row["id"] + ".diff")
            if old_path.is_file():
                for _, section in sections(old_path.read_text(encoding="utf-8")):
                    bodies[content_key(section)] = old_row["id"]
    old = {k: {r[k] for r in previous} for k in ("id", "sha256", "group")}
    for row in rows:
        cid, target, group = row["id"], row["target"], row["group"]
        require(all(row[k] not in old[k] for k in old), "Overlaps an earlier suite")
        refs = scoring.oracle(row, oracle[cid])
        parts = dict(sections(row["text"]))
        require(all(classify(p, cfg["targets"]) == target for p in parts), "Incorrect review routing")
        require((len(refs) == len(parts) and {r["path"] for r in refs} == set(parts)) if refs
                else bool(oracle[cid]["forbidden_claims"]), "Incomplete case reference")
        for path, section in parts.items():
            require(owners.setdefault(path, group) == group, "A source file crosses groups")
            body = content_key(section)
            require(body and body not in bodies, "Repeated content under another file name")
            bodies[body] = cid
        groups[group].append(row)
    for pair in groups.values():
        require(len(pair) == 2 and len({r["target"] for r in pair}) == 1 and
                {bool(r["gold"]["findings"]) for r in pair} == {True, False} and
                list(dict(sections(pair[0]["text"]))) == list(dict(sections(pair[1]["text"]))),
                "Unpaired clean and defective sources")
        a, b = [dict(sections(row["text"])) for row in pair]
        for path in a:
            lines = [[s for s in version[path].splitlines() if s.startswith("+") and not s.startswith("+++ ")]
                     for version in (a, b)]
            require(lines[0][0] == lines[1][0] and lines[0] != lines[1], "Not a matched control")
    summary = {}
    for target, (_, catalog) in REVIEWERS.items():
        rules = set(re.findall(r"^([A-Z]+-\d+) ", service.baseline(target)[catalog], re.M))
        summary[target] = {}
        for stage, size in SIZES.items():
            subset = [r for r in rows if r["target"] == target and r["split"] == stage]
            findings = [r["gold"]["findings"] for r in subset]
            counts = Counter(f["rule"] for case in findings for f in case)
            levels = Counter(f["severity"] for case in findings for f in case)
            critical = levels["P1"]
            multi = sum(len(c) > 1 for c in findings)
            require(len(subset) == size and set(counts) == rules and critical and multi,
                    f"Incomplete coverage for {target}/{stage}")
            if stage == "training":
                for rule in rules:
                    independent = {r["group"] for r in subset if any(f["rule"] == rule for f in r["gold"]["findings"])}
                    require(len(independent) >= cfg["improvement"]["min_evidence_groups"],
                            f"Insufficient independent training examples for {rule}")
            summary[target][stage] = dict(cases=size, clean=findings.count([]), multiple=multi,
                                          critical=critical, severity=dict(levels),
                                          defects=sum(counts.values()), rules=dict(counts))
    return rows, summary


def breakdown(rows, results, refs, arm):
    """Keep exact pair success and rule assignment distinct from semantic F1."""
    groups = defaultdict(list)
    rules = defaultdict(Counter)
    by_id = {r["id"]: r["group"] for r in rows}
    for row in results:
        cid = row["id"]
        answer = row["arms"][arm]
        score = answer["score"]
        groups[by_id[cid]].append(not score["fp"] and not score["fn"])
        used = set()
        for ref in refs[cid]:
            counts = rules[ref["rule"]]
            counts["expected"] += 1
            point = score["points"].get(ref["defect_id"])
            if point is not None:
                i = point["index"]
                used.add(i)
                item = answer["review"]["findings"][i]
                counts.update(detected=1, correct_rule=int(item["rule"] == ref["rule"]),
                              correct_severity=int(item["severity"] == ref["severity"]),
                              full_fix=int(answer["decisions"][i]["fix"] == 2))
        for i, item in enumerate(answer["review"]["findings"]):
            if i not in used:
                rules[item["rule"]]["unmatched"] += 1
    require({r["id"] for r in results} == set(by_id) and all(len(v) == 2 for v in groups.values()),
            "Incomplete benchmark pairs")
    return dict(groups=len(groups), correct_pairs=sum(all(v) for v in groups.values()), rules=dict(rules))


def calibrate(rows, oracle, weights):
    """Known-output sensitivity test. Neither reviews nor judge decisions come from a model."""
    examples = [scoring.oracle(r, oracle[r["id"]]) for r in rows]
    critical = next(i for i, refs in enumerate(examples) if any(x["severity"] == "P1" for x in refs))
    clean = examples.index([])
    ordinary = next(i for i, refs in enumerate(examples) if refs and i != critical)
    cases = []
    for i, refs in enumerate(examples):
        scores = {}
        for arm in ("correct", "noisy", "miss", "classification", "severity", "remedy"):
            findings = [dict(x) for x in refs]
            labels = [dict(match=f"g{j}", root_cause=2, impact=2, fix=2, remedy_flags=[])
                      for j in range(len(refs))]
            if arm == "noisy" and i == clean:
                findings.append(dict(examples[ordinary][0], severity="P2",
                                     path=next(iter(dict(sections(rows[i]["text"]))))))
                labels.append(dict(match="false", remedy_flags=[]))
            if arm == "miss" and i == critical:
                j = next(j for j, x in enumerate(refs) if x["severity"] == "P1")
                findings.pop(j)
                labels.pop(j)
            if i == ordinary:
                if arm == "classification":
                    findings[0]["rule"] = next(x["rule"] for case in examples for x in case
                                                if x["rule"] != findings[0]["rule"])
                if arm == "severity":
                    findings[0]["severity"] = "P3" if refs[0]["severity"] != "P3" else "P2"
                if arm == "remedy":
                    labels[0]["fix"] = 0
            scores[arm] = dict(scoring.score(refs, findings, labels, weights), cost=0, seconds=0)
        cases.append(dict(scores=scores))
    table = {arm: scoring.summarize(cases, arm) for arm in cases[0]["scores"]}
    require(table["correct"]["f1"] == 100 and table["correct"]["quality"] == 100 and
            table["noisy"]["fp"] == 1 and table["noisy"]["precision"] < 100 and
            table["miss"]["fn"] == table["miss"]["p1_missed"] == 1 and table["miss"]["recall"] < 100 and
            all(table[k]["f1"] == 100 and table[k]["quality"] < 100
                for k in ("classification", "severity", "remedy")) and table["remedy"]["remedy_percent"] < 100,
            "Synthetic scoring sensitivity check failed")
    return table


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="Create a new local dataset from private pairs")
    if parser.parse_args().build:
        materialize(exp.read(SOURCE), ROOT)
    rows, summary = audit(ROOT, load())
    for target, stages in summary.items():
        print(target, {stage: info["cases"] for stage, info in stages.items()},
              "defects", sum(info["defects"] for info in stages.values()))
    weights = load()["scoring"]["weights"]
    oracle = exp.read(ROOT / "oracle.json")
    synthetic = {t: {s: calibrate([r for r in rows if r["target"] == t and r["split"] == s], oracle, weights)
                     for s in SIZES} for t in REVIEWERS}
    exp.write(ROOT / "coverage.json", dict(dataset=digest(service.encode(rows)), data=summary,
                                          synthetic_scoring=synthetic))


if __name__ == "__main__":
    main()
