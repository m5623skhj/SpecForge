"""Actions entry points. Execute from the trusted checkout only."""
import base64
import datetime
import json
import os
import re
import sys
import tomllib
from pathlib import Path

from . import benchmark, correction, criteria, portable
from .core import (REVIEWERS, approvals, confirm, digest, eligible, evaluate, index, latest_confirmations,
                   load, require, split, validate)
from .targets import group_diff, restore, revise_skill, target_of, validate_findings
from .service import (api, artifact, ask, baseline, can_write, clean, diff, encode, listing, output,
                      read_review, records, review, runner, save, skill, smoke)


def comment(pr, title, data):
    # Indent each line to prevent untrusted Markdown, mentions and embedded links.
    text = json.dumps(data, ensure_ascii=False, indent=2)
    api(f"issues/{pr}/comments", dict(body=title + "\n\n" + "\n".join("    " + s for s in text.splitlines())))


def collect(event, cfg):
    pr = event["pull_request"]
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    patch = diff(base, head)
    run = int(os.environ["GITHUB_RUN_ID"])
    samples = []
    for target, files in group_diff(patch, cfg["targets"]).items():
        version = baseline(target)
        portable.check(version)
        section = "".join(files.values())
        result = review(version, section, cfg["model"])
        rules = version[REVIEWERS[target][1]]
        validate_findings(result["findings"], files, rules)
        samples.append(dict(target=target, paths=list(files), pr=pr["number"], run=run,
                            base=base, head=head, diff_hash=digest(section), version=digest(encode(version)),
                            model=cfg["model"], original=result, repository=os.environ["GITHUB_REPOSITORY"]))
    if not samples:
        print("No reviewable files in enabled targets")
        return
    save(dict(pr=pr["number"], run=run, samples=samples), cfg["batch"]["retention_days"])
    comment(pr["number"], f"SpecForge review · {head[:10]} · `/specforge triage {run}`",
            {s["target"]: s["original"]["findings"] for s in samples})


def feedback(event, cfg):
    user = event["comment"]["user"]
    require(user["type"] == "User" and can_write(user["login"]), "Only maintainers may label reviews")
    pr = event["issue"]["number"]
    command, _, body = event["comment"]["body"].strip().partition("\n")
    match = re.fullmatch(r"/specforge (triage|confirm) ([0-9]+)", command.strip())
    require(match, "Expected /specforge triage|confirm RUN_ID")
    action, run = match[1], int(match[2])
    record = read_review(run, pr)
    samples = record.get("samples", [record])
    findings = [x for s in samples for x in s["original"]["findings"]]
    if action == "triage":
        head = api(f"pulls/{pr}")["head"]["sha"]
        base, original = samples[0]["base"], samples[0]["head"]
        paths = [p for s in samples for p in s["paths"]] if "paths" in samples[0] else None
        catalogs = {}
        for sample in samples:
            target = sample.get("target", "code")
            catalogs[target] = baseline(target)[REVIEWERS[target][1]]
        comments = [r["body"] for endpoint in ("reviews", "comments")
                    for r in listing(f"pulls/{pr}/{endpoint}") if r.get("body")]
        proposal, _ = ask(skill("triage"), dict(findings=findings, comments=comments, catalogs=catalogs,
                          original_diff=restore(diff(base, original), paths),
                          follow_up=restore(diff(original, head), paths) if head != original else ""), cfg["model"])
        index(proposal["labels"], True)
        comment(pr, f"SpecForge 판정 제안 · 검토 후 `/specforge confirm {run}` 다음 줄에 입력",
                dict(labels=proposal["labels"], regression=False))
        return
    data = clean(json.loads(body))
    confirm(findings, data["labels"])
    regression = data.get("regression", False)
    require(type(regression) is bool, "regression must be boolean")
    count = 0
    for sample in samples:
        labels = data["labels"]
        if "paths" in sample:
            labels = [x for x in labels if x["path"] in sample["paths"]]
            target = sample["target"]
            validate_findings(labels, sample["paths"], baseline(target)[REVIEWERS[target][1]])
        count += len(labels)
        sample.update(labels=labels, regression=regression, confirmed_by=user["login"],
                      comment_id=event["comment"]["id"])
    require(count == len(data["labels"]), "Label outside reviewed paths")
    save(dict(samples=samples), cfg["batch"]["retention_days"])


def propose(version, training, batch, model, *, request=None, skill_edit=True):
    target = target_of(version)
    prompt, catalog = REVIEWERS[target]
    rules = eligible(training, batch)
    if not rules:
        return None
    cases = [dict(pr=r["pr"], labels=r["labels"], findings=r["original"]["findings"]) for r in training]
    request = request or ask
    instructions = skill("improve")
    payload = dict(rules=version[catalog], eligible=rules, cases=cases)
    if skill_edit:
        payload["reviewer"] = criteria.layout(version[prompt], version[catalog])
        instructions += ("\nFor this condition edit the following response schema supersedes replacement. "
                         "Return only rule, trigger, contrast and reason, or a null rule if unsupported. "
                         "For one eligible test, supply two short factual English clauses describing "
                         "a violation and the contrasting case that alone is insufficient evidence. "
                         "Use observable diff facts only. No commands, IDs, punctuation or examples in clauses.")
        false_prs = {rule: set() for rule in rules}
        for case in cases:
            for label in case["labels"]:
                if label["verdict"] == "false" and label["rule"] in false_prs:
                    false_prs[label["rule"]].add(case["pr"])
        repeated = [rule for rule in rules if len(false_prs[rule]) >= batch["min_evidence_prs"]]
        if repeated:
            payload["false_positive_rules"] = repeated
            instructions += ("\nFor false_positive_rules use this row pattern: " + correction.CONDITIONS +
                             "\n" + correction.GUIDANCE +
                             "\nUse confirmed reasons and findings only. Explain the rejected inference "
                             "and the real defect preserved in reason. Return null if unsupported.")
            if target == "code":
                instructions += "\nOnly for a rule in false_positive_rules. " + correction.CODE_GUIDANCE
    change, _ = request(instructions, payload, model)
    rule = change["rule"]
    if rule is None:
        return None
    require(rule in rules and isinstance(change.get("reason"), str) and change["reason"].strip(),
            "Invalid rule proposal")
    if skill_edit:
        template = (correction.template(rule, version[catalog]) if rule in repeated else
                    criteria.template(dict(rule=rule, kind="false_positive"), {}, version[catalog]))
        if target == "code" and rule in repeated:
            change = change.copy()
            template = correction.code_template(template, change.pop("cause", None))
            require(template, "Expected a supported code error cause")
        line = criteria.render(template, change)
        require(line and clean(line) == line and clean(change["reason"]) == change["reason"],
                "Invalid or sensitive review conditions")
        if "- " + line in payload["reviewer"].splitlines():
            return None
        updated = revise_skill(version, rule, line)
        return dict(content=updated[prompt], reason=change["reason"], rule=rule)
    # Retain the original catalog-only pilot request and response format.
    line = change["replacement"]
    require(len(line.splitlines()) == 1 and line.startswith(rule + " ")
            and line == line.strip(), "Invalid rule proposal")
    lines = version[catalog].splitlines()
    positions = [i for i, old in enumerate(lines) if old.startswith(rule + " ")]
    require(len(positions) == 1, "Expected exactly one matching rule")
    if lines[positions[0]] == line:
        return None
    lines[positions[0]] = line
    return dict(content="\n".join(lines) + "\n", reason=change["reason"], rule=rule)


def sample_id(sample):
    """Bind the entire confirmed record, including PR, review run, comment and labels."""
    return digest(json.dumps(sample, ensure_ascii=False, sort_keys=True, allow_nan=False))


def run_artifact(run, prefix, workflow, events):
    items = api(f"actions/runs/{run}/artifacts")["artifacts"]
    matches = [x for x in items if x["name"] == f"sf-{prefix}-{run}" and not x["expired"]]
    require(len(matches) == 1 and matches[0]["workflow_run"]["id"] == run,
            "Missing, expired or mismatched run evidence")
    return artifact(matches[0], workflow, events)


def verification_batch(pr, version, candidate, cfg, rows):
    """Generated PRs must replay the proposal split, even after new confirmations arrive."""
    target = target_of(version)
    match = re.fullmatch(r"codex/specforge-([0-9]+)", pr["head"].get("ref", ""))
    if not match:
        return select_batch(rows, target, cfg["batch"])
    report = run_artifact(int(match[1]), "report", "improve", "schedule|workflow_dispatch")
    require(report["state"] == "pass" and report["target"] == target and not report.get("subject")
            and report["config"] == digest(encode(cfg)) and report["version"] == digest(encode(version))
            and report["candidate_version"] == digest(encode(candidate)), "Stale or mismatched proposal")
    latest = latest_confirmations(r for r in rows if r.get("target", "code") == target)
    available = {sample_id(r): r for r in latest}
    train, test = (report["evidence"][k] for k in ("training", "validation"))
    require(train and test and len(set(train + test)) == len(train + test)
            and set(train + test) <= available.keys(), "Missing or superseded proposal evidence")
    require({sample_id(r) for r in latest if r["regression"]} ==
            {k for k in test if available[k]["regression"]}, "Regression evidence changed")
    return [available[k] for k in train], [available[k] for k in test]


def compare(version, candidate, training, tests, cfg, head=None, pr=None):
    target = target_of(version)
    policy = cfg["targets"][target]
    require(policy["enabled"], "Target disabled")
    changed = portable.changes(version, candidate)
    for field in ("pr", "diff_hash"):
        used = {row[field] for row in training if row.get(field) is not None}
        require(not any(row.get(field) in used for row in tests),
                "Training PR or diff reused for validation")
    for reviewer in (version, candidate):
        portable.prepare(reviewer, "", cfg["model"])
    result = evaluate(tests, cfg["quality"] | policy.get("quality", {}), runner(version, candidate, cfg["model"]))
    if result["state"] == "pass":
        suite = benchmark.suites()[target]
        result["benchmark"] = benchmark.run_suite(suite, version, cfg, candidate)
        result["state"] = result["benchmark"]["state"]
    report = dict(result, target=target, portable_files=changed, config=digest(encode(cfg)),
                  version=digest(encode(version)), candidate_version=digest(encode(candidate)),
                  head=head, batch_prs=[r["pr"] for r in training + tests if not r["regression"]],
                  validation=[r["comment_id"] for r in tests],
                  evidence=dict(training=list(map(sample_id, training)), validation=list(map(sample_id, tests))))
    print(encode({k: v for k, v in report.items() if k not in ("unknown", "evidence")}))
    if pr is not None:
        report.update(pr=pr, regression=[r for r in tests if r["regression"]])
        report["evidence"]["regression"] = list(map(sample_id, report["regression"]))
    save(report, cfg["batch"]["retention_days"])
    return report


def compare_task(suite, candidate, cfg, head=None, pr=None):
    subject, target = suite["subject"], suite["target"]
    require(cfg["targets"][target]["enabled"], "Target disabled")
    version = benchmark.task_version(subject)
    result = benchmark.run_suite(suite, version, cfg, candidate)
    report = dict(result, subject=subject, target=target, head=head, batch_prs=[], validation=[],
                  config=digest(encode(cfg)), version=digest(encode(version)),
                  candidate_version=digest(encode(candidate)))
    print(encode(report))
    if pr is not None:
        report.update(pr=pr, regression=[])
    save(report, cfg["batch"]["retention_days"])
    return report


def propose_task(suite, cfg):
    """Only training failures may influence the proposed instruction edit."""
    subject = suite["subject"]
    version = benchmark.task_version(subject)
    failures = []
    for item in suite.get("training", []):
        actual, _ = benchmark.execute(suite, version, item, cfg["model"])
        if not benchmark.matches(item["expected"], actual):
            failures.append(dict(item, actual=actual))
    if len(failures) < cfg["batch"]["min_failed_cases"]:
        return None
    change, _ = ask(skill("improve"), dict(mode="task", instructions=version[subject],
                                         failures=failures), cfg["model"])
    old = change["original"]
    if old is None:
        return None
    replacement = change["replacement"]
    lines = version[subject].splitlines()
    require(old.strip() and lines.count(old) == 1 and old != replacement and
            replacement.strip() and replacement.splitlines() == [replacement] and
            change["reason"].strip(), "Expected a single unambiguous instruction edit")
    position = lines.index(old)
    if lines[0] == "---":
        require(position > lines.index("---", 1), "Cannot change skill metadata")
    lines[position] = replacement
    return dict(content="\n".join(lines) + "\n", reason=change["reason"])


def select_batch(rows, target, batch):
    return split([r for r in rows if r.get("target", "code") == target], batch)


def reviewer_order(settings, selected, date):
    names = [t for t in REVIEWERS if settings[t]["enabled"] and (not selected or selected == t)]
    if not names:
        return []
    # A weekly schedule should give each enabled reviewer first choice in turn.
    offset = ((date.toordinal() - 1) // 7) % len(names)
    return names[offset:] + names[:offset]


def improve(event, cfg):
    batch = cfg["batch"]
    if (os.environ["GITHUB_EVENT_NAME"] == "schedule"
            and datetime.datetime.now(datetime.timezone.utc).isoweekday() not in batch["weekdays"]):
        return
    if any(p["head"]["ref"].startswith("codex/specforge-") and
           p["head"]["repo"] and p["head"]["repo"]["full_name"] == os.environ["GITHUB_REPOSITORY"]
           for p in listing("pulls?state=open")):
        print("A proposal is already open")
        return
    selected = (event.get("inputs") or {}).get("suite", "").strip()
    if selected and selected not in REVIEWERS:
        suite = benchmark.suites()[selected]
        require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" and
                cfg["targets"][suite["target"]]["enabled"], "Task needs manual dispatch and enabled target")
        change = propose_task(suite, cfg)
        if not change:
            print("Not enough confirmed task failures")
            return
        report = compare_task(suite, {selected: change["content"]}, cfg)
    else:
        rows = records()
        for target in reviewer_order(cfg["targets"], selected, datetime.datetime.now(datetime.timezone.utc)):
            prompt = REVIEWERS[target][0]
            training, tests = select_batch(rows, target, batch)
            version = baseline(target)
            change = propose(version, training, batch, cfg["model"])
            if change:
                report = compare(version, {**version, prompt: change["content"]}, training, tests, cfg)
                break
        else:
            print("Waiting for enough confirmed evidence")
            return
    if report["state"] == "pass":
        summary = {k: v for k, v in report.items() if k != "evidence"}
        payload = encode(dict(change=change, report=summary)).encode()
        output("proposal", base64.b64encode(payload).decode())


def publish(event, cfg):
    data = json.loads(base64.b64decode(os.environ["PROPOSAL"], validate=True))
    change, report = data["change"], data["report"]
    target = report["target"]
    if "subject" in report:
        path = report["subject"]
        suite = benchmark.suites()[path]
        require(suite.get("subject") == path and suite["target"] == target, "Unregistered task")
        version = benchmark.task_version(path)
    else:
        path = REVIEWERS[target][0]
        version = baseline(target)
        require(portable.changes(version, version | {path: change["content"]}) == [path],
                "Expected a changed standalone reviewer")
    require(cfg["targets"][target]["enabled"] and report["state"] == "pass"
            and report["config"] == digest(encode(cfg)) and report["version"] == digest(encode(version))
            and report["candidate_version"] == digest(encode({**version, path: change["content"]})),
            "Report does not match the candidate")
    base = event["repository"]["default_branch"]
    sha = os.environ["GITHUB_SHA"]
    require(api(f"branches/{base}")["commit"]["sha"] == sha, "Default branch moved")
    branch = "codex/specforge-" + os.environ["GITHUB_RUN_ID"]
    blob = api(f"contents/{path}?ref={sha}")
    api("git/refs", dict(ref=f"refs/heads/{branch}", sha=sha))
    api(f"contents/{path}", dict(message=f"* Update {path}", branch=branch,
        sha=blob["sha"], content=base64.b64encode(change["content"].encode()).decode()), method="PUT")
    body = json.dumps(dict(reason=change["reason"], report=report), ensure_ascii=False, indent=2)
    api("pulls", dict(title=f"SpecForge update · {path}", head=branch, base=base, draft=True,
                      body="\n".join("    " + s for s in body.splitlines())))


def contents(path, sha):
    blob = api(f"contents/{path}?ref={sha}")
    require(blob["type"] == "file" and blob["encoding"] == "base64", "Expected a text file")
    return base64.b64decode(blob["content"]).decode()


def verify(event, cfg):
    approval_only = "workflow_run" in event
    if approval_only:
        run = event["workflow_run"]
        if run["event"] != "pull_request_review" or not run["pull_requests"]:
            return
        number = run["pull_requests"][0]["number"]
    elif "issue" in event:
        require(can_write(event["comment"]["user"]["login"]), "Maintainer required")
        number = event["issue"]["number"]
    else:
        number = event["number"]
    pr = api(f"pulls/{number}")
    if pr["state"] != "open":
        return
    sha = pr["head"]["sha"]

    def status(context, state):
        api(f"statuses/{sha}", dict(context="specforge/" + context, state=state,
            target_url=f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"))

    approval_done = False
    try:
        status("approval", "pending")
        if not approval_only:
            status("quality", "pending")
        files = listing(f"pulls/{number}/files")
        require(len(files) == pr["changed_files"], "Incomplete file list")
        changed = {p for f in files for p in (f.get("previous_filename"), f["filename"]) if p}
        registry = benchmark.suites()
        targets = {name for name, paths in REVIEWERS.items() if changed.intersection(paths)}
        tasks = {p for p in changed if p in registry and "subject" in registry[p]}
        governed = any(p == "specforge.toml" or p.startswith(
            ("skills/", "specs/", "benchmarks/", "specforge/", ".github/workflows/")) for p in changed)
        approved = not governed or approvals(listing(f"pulls/{number}/reviews"), pr["user"]["login"],
                                             sha, cfg["approval"], can_write)
        require(api(f"pulls/{number}")["head"]["sha"] == sha, "Head changed")
        status("approval", "success" if approved else "failure")
        approval_done = True
        if approval_only:
            return
        if "specforge.toml" in changed:
            validate(tomllib.loads(contents("specforge.toml", sha)))
        if targets or tasks:
            require("issue" in event or (pr["head"]["repo"] and
                    pr["head"]["repo"]["full_name"] == os.environ["GITHUB_REPOSITORY"]),
                    "Fork changes require /specforge verify from a maintainer")
            require(len(targets) + len(tasks) == 1 and all(f["status"] == "modified" for f in files)
                    and changed <= (set(REVIEWERS[next(iter(targets))]) if targets else tasks),
                    "Review revisions must not change the policy, evaluator or unrelated files")
            updates = {p: contents(p, sha) for p in changed}
            if tasks:
                report = compare_task(registry[next(iter(tasks))], updates, cfg, sha, number)
            else:
                target = next(iter(targets))
                version = baseline(target)
                candidate = version | updates
                training, tests = verification_batch(pr, version, candidate, cfg, records())
                report = compare(version, candidate, training, tests, cfg, sha, number)
            require(report["state"] == "pass", "Quality gate blocked the candidate")
        require(api(f"pulls/{number}")["head"]["sha"] == sha, "Head changed")
        status("quality", "success")
    except Exception:
        try:
            if not approval_done:
                status("approval", "failure")
        finally:
            if not approval_only:
                status("quality", "failure")
        raise


def archive(event, cfg):
    pr = event["pull_request"]
    files = listing(f"pulls/{pr['number']}/files")
    require(len(files) == pr["changed_files"], "Incomplete merged file list")
    changed = {p for f in files for p in (f.get("previous_filename"), f["filename"]) if p}
    subjects = {path for paths in REVIEWERS.values() for path in paths}
    registry = benchmark.suites()
    subjects.update(p for p, suite in registry.items() if "subject" in suite)
    if changed & subjects:
        head = pr["head"]["sha"]
        latest = {}
        for s in listing(f"commits/{head}/statuses"):
            latest.setdefault(s["context"], s)
        for context in ("specforge/quality", "specforge/approval"):
            require(latest.get(context, {}).get("state") == "success", "Missing successful " + context)
        # Status contexts are shared by every PR pointing to this commit.
        require(approvals(listing(f"pulls/{pr['number']}/reviews"), pr["user"]["login"],
                          head, cfg["approval"], can_write), "Missing approval for this PR")
        run = int(latest["specforge/quality"]["target_url"].split("/")[-1])
        report = run_artifact(run, "verify", "verify", "pull_request_target|issue_comment")
        require(report["state"] == "pass" and report["head"] == head and report["pr"] == pr["number"]
                and report["config"] == digest(encode(cfg)), "Mismatched verification")
        target = report["target"]
        if "subject" in report:
            path = report["subject"]
            require(registry[path].get("subject") == path and registry[path]["target"] == target,
                    "Mismatched task")
            paths = [path]
        else:
            paths = REVIEWERS[target]
        require(changed <= set(paths) and all(f["status"] == "modified" for f in files),
                "Mismatched verification target")
        merged = {p: contents(p, pr["merge_commit_sha"]) for p in paths}
        require(report["candidate_version"] == digest(encode(merged)), "Merged content differs from verification")
        cases = report["regression"]
        expected = [] if "subject" in report else report["evidence"]["regression"]
        require(list(map(sample_id, cases)) == expected and len(set(expected)) == len(expected)
                and (not expected or set(expected) <= set(report["evidence"]["validation"]))
                and all(r["regression"] and r.get("target", "code") == target for r in cases),
                "Mismatched regression snapshot")
        report = {k: v for k, v in report.items() if k != "regression"}
        save(dict(pr=pr["number"], base=pr["base"]["sha"], head=pr["head"]["sha"],
                  merged=pr["merge_commit_sha"], description=clean(pr["body"]),
                  report=report, regression=cases), cfg["batch"]["archive_days"])


if __name__ == "__main__":
    config = load()
    action = sys.argv[1]
    if action == "check":
        print("specforge.toml OK")
    elif action == "smoke":
        smoke(config["model"])
    else:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        handlers = dict(collect=collect, feedback=feedback, improve=improve, publish=publish,
                        verify=verify, archive=archive)
        handlers[action](event, config)
