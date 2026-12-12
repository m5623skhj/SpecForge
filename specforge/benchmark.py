"""Independent JSON expectations for reviewer and task benchmarks."""
import argparse
import json
import re

from . import service
from .core import ROOT, REVIEWERS, digest, key, load, require
from .targets import sections, validate_findings


def suites():
    """Read only trusted local fixtures. A case never supplies executable commands."""
    result = {}
    for target in REVIEWERS:
        for path in sorted((ROOT / "benchmarks" / target).glob("*.json")):
            suite = json.loads(path.read_text(encoding="utf-8"))
            require(set(suite) <= {"subject", "training", "cases"}, f"Unexpected fields in {path}")
            subject = suite.get("subject")
            if subject:
                pattern = {"skill": r"skills/(?:[a-z0-9-]+/)+SKILL\.md",
                           "specification": r"specs/[\w/-]+\.md"}.get(target)
                require(pattern and re.fullmatch(pattern, subject)
                        and not subject.startswith("skills/improve/")
                        and all(subject not in paths for paths in REVIEWERS.values()),
                        "A task may only target an ordinary skill or a specification")
                file = (ROOT / subject).resolve()
                require(file.is_relative_to(ROOT.resolve()) and file.is_file(), "Invalid task path")
            name = subject or target
            require(name not in result and suite["cases"], "Missing or duplicate suite")
            result[name] = dict(suite, target=target)
            seen, prompts = set(), set()
            for item in suite.get("training", []) + suite["cases"]:
                require(set(item) == {"id", "input", "expected"} and item["id"] and
                        isinstance(item["expected"], dict) and item["expected"], "Invalid benchmark case")
                prompt = json.dumps(item["input"], sort_keys=True)
                require(item["id"] not in seen and prompt not in prompts, "Duplicate case or input across splits")
                seen.add(item["id"])
                prompts.add(prompt)
                if subject:
                    require(isinstance(item["input"], dict), "Task input must be a JSON object")
                else:
                    paths = dict(sections(item["input"]))
                    expected = item["expected"]["findings"]
                    require(paths and len({key(x) for x in expected}) == len(expected), "Invalid review fixture")
                    validate_findings(expected, paths, service.baseline(target)[REVIEWERS[target][1]])
                    require(all(type(x["line"]) is int and x["line"] > 0 and
                                x["severity"] in ("P1", "P2", "P3") for x in expected), "Invalid expected finding")
    require(REVIEWERS.keys() <= result.keys(), "Missing reviewer benchmark")
    return result


def matches(expected, actual):
    """Check declared JSON fields, ignoring optional explanations; preserve list cardinality."""
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict):
        return all(k in actual and matches(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(matches(a, b) for a, b in zip(expected, actual))
    return expected == actual


def execute(suite, version, item, model):
    if "subject" in suite:
        instructions = version[suite["subject"]]
        if "JSON" not in instructions:
            instructions += "\nReturn the result as a JSON object."
        return service.ask(instructions, item["input"], model)
    result = service.review(version, item["input"], model)
    return {"findings": result["findings"]}, result


def score(suite, answers):
    """Grade detection, whole-case compliance or fulfilled requirements, respectively."""
    target = suite["target"]
    require(len(answers) == len(suite["cases"]), "Incomplete benchmark")
    matched = predicted = expected = 0
    passed = []
    for item, answer in zip(suite["cases"], answers):
        truth = item["expected"]
        if "subject" in suite:
            ok = matches(truth, answer)
            expected += len(truth)
            matched += sum(matches({k: v}, answer) for k, v in truth.items())
        else:
            wanted, got = truth["findings"], answer["findings"]
            actual = {key(x): x for x in got}
            hits = sum(matches(x, actual.get(key(x))) for x in wanted)
            ok = hits == len(wanted) == len(got)
            matched += hits if wanted else int(ok and target == "specification")
            expected += len(wanted) or int(target == "specification")
            predicted += len(got)
        if ok:
            passed.append(item["id"])
    if target == "code":
        metric = "f1"
        value = 200 * matched / (expected + predicted) if expected + predicted else 100
    elif target == "skill":
        metric = "instruction_compliance"
        value = 100 * len(passed) / len(answers)
    else:
        metric = "requirement_coverage"
        value = 100 * matched / expected
    return dict(metric=metric, percent=value, passed=passed, cases=len(answers))


def run_suite(suite, version, cfg, candidate=None):
    """Keep expected outputs outside the model request and compare revisions on identical inputs."""
    target = suite["target"]
    policy = cfg["targets"][target]
    quality = cfg["quality"] | policy.get("quality", {})
    reports = []
    for revision in [version] if candidate is None else [version, candidate]:
        outputs = [execute(suite, revision, item, cfg["model"]) for item in suite["cases"]]
        result = score(suite, [a for a, _ in outputs])
        reports.append(dict(result, cost=sum(s["cost"] for _, s in outputs),
                            seconds=sum(s["seconds"] for _, s in outputs),
                            models=[s["model"] for _, s in outputs]))
    old, new = reports[0], reports[-1]
    lost = sorted(set(old["passed"]) - set(new["passed"]))
    failed = []
    if new["percent"] < policy["min_benchmark_percent"]:
        failed.append(new["metric"])
    if len(lost) > policy["max_regressions"]:
        failed.append("regressions")
    if candidate is not None:
        require(old["models"] == new["models"], "Different model snapshots in benchmark")
        if "subject" in suite:
            if new["percent"] - old["percent"] < quality["min_task_gain_pp"]:
                failed.append("task_gain")
            for field, limit in (("cost", "max_cost_growth_percent"), ("seconds", "max_time_growth_percent")):
                if new[field] > old[field] * (1 + quality[limit] / 100) + 1e-12:
                    failed.append(field)
    return dict(state="fail" if failed else "pass", failed=failed, regressions=lost,
                fixture=digest(service.encode(suite)), baseline=old, candidate=new if candidate else None)


def task_version(subject):
    return {subject: (ROOT / subject).read_text(encoding="utf-8")}


def main():
    parser = argparse.ArgumentParser(description="Validate benchmark fixtures or run with the configured model")
    parser.add_argument("--live", metavar="SUITE", help="Run a named suite via OpenAI (billable)")
    args = parser.parse_args()
    registry = suites()
    if not args.live:
        for name, suite in registry.items():
            print(name, len(suite["cases"]), "validation cases")
        return
    cfg = load()
    suite = registry[args.live]
    require(cfg["targets"][suite["target"]]["enabled"], "Target disabled")
    version = task_version(args.live) if "subject" in suite else service.baseline(args.live)
    report = run_suite(suite, version, cfg)
    print(service.encode(report))
    if report["state"] != "pass":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
