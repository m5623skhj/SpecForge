"""Actions entry points. Execute from the trusted checkout only."""
import base64
import datetime
import json
import os
import re
import sys
import tomllib
from pathlib import Path

from .core import (REVIEW, RULES, approvals, confirm, digest, eligible, evaluate, index,
                   load, require, split, validate)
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
    version = baseline()
    result = review(version, patch, cfg["model"])
    run = int(os.environ["GITHUB_RUN_ID"])
    save(dict(pr=pr["number"], run=run, base=base, head=head, diff_hash=digest(patch),
              version=digest(encode(version)), model=cfg["model"], original=result,
              repository=os.environ["GITHUB_REPOSITORY"]), cfg["batch"]["retention_days"])
    comment(pr["number"], f"SpecForge review · {head[:10]} · `/specforge triage {run}`", result["findings"])


def feedback(event, cfg):
    user = event["comment"]["user"]
    require(user["type"] == "User" and can_write(user["login"]), "Only maintainers may label reviews")
    pr = event["issue"]["number"]
    command, _, body = event["comment"]["body"].strip().partition("\n")
    match = re.fullmatch(r"/specforge (triage|confirm) ([0-9]+)", command.strip())
    require(match, "Expected /specforge triage|confirm RUN_ID")
    action, run = match[1], int(match[2])
    record = read_review(run, pr)
    findings = record["original"]["findings"]
    if action == "triage":
        head = api(f"pulls/{pr}")["head"]["sha"]
        comments = [r["body"] for endpoint in ("reviews", "comments")
                    for r in listing(f"pulls/{pr}/{endpoint}") if r.get("body")]
        proposal, _ = ask(skill("triage"), dict(findings=findings, comments=comments,
                          original_diff=diff(record["base"], record["head"]),
                          follow_up=diff(record["head"], head) if head != record["head"] else ""), cfg["model"])
        index(proposal["labels"], True)
        comment(pr, f"SpecForge 판정 제안 · 검토 후 `/specforge confirm {run}` 다음 줄에 입력",
                dict(labels=proposal["labels"], regression=False))
        return
    data = clean(json.loads(body))
    confirm(findings, data["labels"])
    regression = data.get("regression", False)
    require(type(regression) is bool, "regression must be boolean")
    record.update(labels=data["labels"], regression=regression, confirmed_by=user["login"],
                  comment_id=event["comment"]["id"])
    save(record, cfg["batch"]["retention_days"])


def propose(version, training, batch, model):
    rules = eligible(training, batch)
    if not rules:
        return None
    cases = [dict(pr=r["pr"], labels=r["labels"], findings=r["original"]["findings"]) for r in training]
    change, _ = ask(skill("improve"), dict(rules=version[RULES], eligible=rules, cases=cases), model)
    rule = change["rule"]
    if rule is None:
        return None
    line = change["replacement"]
    require(rule in rules and len(line.splitlines()) == 1 and line.startswith(rule + " ")
            and line == line.strip() and change["reason"].strip(), "Invalid rule proposal")
    lines = version[RULES].splitlines()
    positions = [i for i, old in enumerate(lines) if old.startswith(rule + " ")]
    require(len(positions) == 1, "Expected exactly one matching rule")
    if lines[positions[0]] == line:
        return None
    lines[positions[0]] = line
    return dict(rules="\n".join(lines) + "\n", reason=change["reason"], rule=rule)


def compare(version, candidate, training, tests, cfg, head=None):
    result = evaluate(tests, cfg["quality"], runner(version, candidate, cfg["model"]))
    report = dict(result, config=digest(encode(cfg)), version=digest(encode(version)),
                  candidate_version=digest(encode(candidate)),
                  head=head, batch_prs=[r["pr"] for r in training + tests if not r["regression"]],
                  validation=[r["comment_id"] for r in tests])
    print(encode({k: v for k, v in report.items() if k != "unknown"}))
    save(report, cfg["batch"]["retention_days"])
    return report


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
    training, tests = split(records(), batch)
    version = baseline()
    change = propose(version, training, batch, cfg["model"])
    if not change:
        print("Waiting for enough confirmed evidence")
        return
    report = compare(version, {**version, RULES: change["rules"]}, training, tests, cfg)
    if report["state"] == "pass":
        payload = encode(dict(change=change, report=report)).encode()
        output("proposal", base64.b64encode(payload).decode())


def publish(event, cfg):
    data = json.loads(base64.b64decode(os.environ["PROPOSAL"], validate=True))
    change, report = data["change"], data["report"]
    version = baseline()
    require(report["state"] == "pass" and report["config"] == digest(encode(cfg))
            and report["candidate_version"] == digest(encode({**version, RULES: change["rules"]})),
            "Report does not match the candidate")
    base = event["repository"]["default_branch"]
    sha = os.environ["GITHUB_SHA"]
    require(api(f"branches/{base}")["commit"]["sha"] == sha, "Default branch moved")
    branch = "codex/specforge-" + os.environ["GITHUB_RUN_ID"]
    blob = api(f"contents/{RULES}?ref={sha}")
    api("git/refs", dict(ref=f"refs/heads/{branch}", sha=sha))
    api(f"contents/{RULES}", dict(message="* Update SpecForge review rule", branch=branch,
        sha=blob["sha"], content=base64.b64encode(change["rules"].encode()).decode()), method="PUT")
    body = json.dumps(dict(reason=change["reason"], report=report), ensure_ascii=False, indent=2)
    api("pulls", dict(title="SpecForge review rule update", head=branch, base=base, draft=True,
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

    status("approval", "pending")
    if not approval_only:
        status("quality", "pending")
    files = listing(f"pulls/{number}/files")
    require(len(files) == pr["changed_files"], "Incomplete file list")
    changed = {p for f in files for p in (f.get("previous_filename"), f["filename"]) if p}
    targets = changed & {RULES, REVIEW}
    governed = any(p == "specforge.toml" or p.startswith(("skills/", "specforge/", ".github/workflows/"))
                   for p in changed)
    approved = not governed or approvals(listing(f"pulls/{number}/reviews"), pr["user"]["login"],
                                         sha, cfg["approval"], can_write)
    status("approval", "success" if approved else "failure")
    if approval_only:
        return
    try:
        if "specforge.toml" in changed:
            validate(tomllib.loads(contents("specforge.toml", sha)))
        if targets:
            require("issue" in event or (pr["head"]["repo"] and
                    pr["head"]["repo"]["full_name"] == os.environ["GITHUB_REPOSITORY"]),
                    "Fork changes require /specforge verify from a maintainer")
            require(changed == targets and all(f["status"] == "modified" for f in files),
                    "Review revisions must not change the policy, evaluator or unrelated files")
            version = baseline()
            candidate = {**version, **{p: contents(p, sha) for p in targets}}
            training, tests = split(records(), cfg["batch"])
            report = compare(version, candidate, training, tests, cfg, sha)
            require(report["state"] == "pass", "Quality gate blocked the candidate")
        require(api(f"pulls/{number}")["head"]["sha"] == sha, "Head changed")
    except Exception:
        status("quality", "failure")
        raise
    status("quality", "success")


def archive(event, cfg):
    pr = event["pull_request"]
    changed = {f["filename"] for f in listing(f"pulls/{pr['number']}/files")}
    if changed & {REVIEW, RULES}:
        head = pr["head"]["sha"]
        status = next(s for s in listing(f"commits/{head}/statuses") if s["context"] == "specforge/quality")
        require(status["state"] == "success", "Missing passing verification")
        run = int(status["target_url"].split("/")[-1])
        items = api(f"actions/runs/{run}/artifacts")["artifacts"]
        item = next(x for x in items if x["name"] == f"sf-verify-{run}")
        report = artifact(item, "verify", "pull_request_target|issue_comment")
        require(report["state"] == "pass" and report["head"] == head, "Mismatched verification")
        cases = {r["pr"]: r for r in records() if r["regression"] and r["comment_id"] in report["validation"]}
        save(dict(pr=pr["number"], base=pr["base"]["sha"], head=pr["head"]["sha"],
                  merged=pr["merge_commit_sha"], description=clean(pr["body"]),
                  report=report, regression=list(cases.values())), cfg["batch"]["archive_days"])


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
