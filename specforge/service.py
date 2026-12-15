"""GitHub CLI and model adapters for trusted default-branch workflows."""
import io
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import boundaries, boundary_review, portable
from .core import REVIEWERS, ROOT, SKILLS, digest, index, require
from .targets import restore, target_of


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def redact(text):
    text = re.sub(r"(?i)\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{10,}", "[REDACTED]", text)
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                  "[REDACTED]", text, flags=re.S)
    return re.sub(r'''(?im)(\b(?:[\w-]+[_-])?(?:api[_-]?key|password|secret|token|authorization)["']?\s*[:=]\s*).*''',
                  r"\1[REDACTED]", text)


def clean(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    return value


def output(key, value):
    require("\n" not in str(value) and "\r" not in str(value), "Invalid workflow output")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        print(f"{key}={value}", file=f)


def save(data, days):
    Path("record.json").write_text(encode(data), encoding="utf-8")
    output("days", days)


def gh(path, data=None, *, accept="application/vnd.github+json", method="POST", pages=False):
    cmd = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", "-H", f"Accept: {accept}"]
    if pages:
        cmd.extend(["--paginate", "--slurp"])
    if data is not None:
        cmd.extend(["-X", method, "--input", "-"])
    env = os.environ.copy()
    env.pop("OPENAI_API_KEY", None)
    return subprocess.run(cmd, input=encode(data).encode() if data is not None else None,
                          stdout=subprocess.PIPE, env=env, check=True).stdout


def api(path, data=None, **options):
    return json.loads(gh(path, data, **options))


def listing(path):
    return [item for page in api(path, pages=True) for item in page]


def can_write(login):
    return api(f"collaborators/{login}/permission")["permission"] in ("write", "admin")


def diff(base, head):
    require(all(re.fullmatch("[0-9a-f]{40}", s) for s in (base, head)), "Invalid commit")
    raw = gh(f"compare/{base}...{head}", accept="application/vnd.github.diff")
    return redact(raw.decode())


def artifact(item, workflow, event):
    """Only ingest records from our expected trusted workflow and trigger."""
    run = api(f"actions/runs/{item['workflow_run']['id']}")
    require(run["event"] in event.split("|") and run["path"] == f".github/workflows/{workflow}.yml"
            and run["conclusion"] == "success", "Untrusted or incomplete artifact")
    archive = gh(f"actions/artifacts/{item['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        return json.loads(z.read("record.json"))


def read_review(run, pr):
    items = api(f"actions/runs/{run}/artifacts")["artifacts"]
    matches = [x for x in items if x["name"] == f"sf-review-{run}" and not x["expired"]]
    require(len(matches) == 1, "Review run expired or missing")
    record = artifact(matches[0], "review", "pull_request_target")
    require(record["pr"] == pr and record["run"] == run, "Wrong review run")
    return record


def records():
    consumed = set()
    confirmed = []
    for page in api("actions/artifacts?per_page=100", pages=True):
        for item in page["artifacts"]:
            if item["expired"]:
                continue
            if item["name"].startswith("sf-confirm-"):
                record = artifact(item, "feedback", "issue_comment")
                confirmed.extend(record.get("samples", [record]))
            if item["name"].startswith("sf-archive-"):
                previous = artifact(item, "archive", "pull_request_target")
                report = previous["report"]
                consumed.update((report.get("target", "code"), pr) for pr in report["batch_prs"])
                confirmed.extend(previous["regression"])
    return [r for r in confirmed if (r.get("target", "code"), r["pr"]) not in consumed]


def ask(instructions, payload, model):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    require(key, "OPENAI_API_KEY is missing. Configure the GitHub Actions repository secret.")
    require(not key.lower().startswith("01000000d08c9ddf"),
            "OPENAI_API_KEY contains Windows DPAPI ciphertext. Decrypt it locally before invoking the API.")
    body = encode(clean(payload))
    require(len(instructions) + len(body) <= model["max_input_chars"], "Input exceeds model.max_input_chars")
    options = {"reasoning_effort": model["reasoning_effort"]} if "reasoning_effort" in model else {}
    request = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        data=encode(dict(model=model["name"], store=False, max_completion_tokens=model["max_completion_tokens"],
                         response_format=model.get("_response_format", {"type": "json_object"}), **options,
                         messages=[dict(role="system", content=instructions),
                                   dict(role="user", content=body)])).encode())
    start = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=model["timeout_seconds"]) as response:
            data = json.load(response)
    except urllib.error.HTTPError as e:
        hint = {401: "check OPENAI_API_KEY", 403: "check project access",
                404: "check model.name and model access", 429: "check API quota and rate limits"}
        raise RuntimeError(f"OpenAI HTTP {e.code}: {hint.get(e.code, 'request failed')}") from None
    elapsed = time.monotonic() - start
    result = data["choices"][0]
    require(result["finish_reason"] == "stop", "Incomplete model output")
    usage = data["usage"]
    cost = (usage["prompt_tokens"] * model["input_price"] +
            usage["completion_tokens"] * model["output_price"]) / 1_000_000
    stats = dict(seconds=elapsed, cost=cost, model=data["model"], tokens=usage["total_tokens"])
    if options:
        stats.update(input=usage["prompt_tokens"], output=usage["completion_tokens"],
                     reasoning=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0))
    return clean(json.loads(result["message"]["content"])), stats


def skill(name):
    return (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


def fact_prompt():
    return skill("review-facts") + "\n" + (SKILLS / "review-facts/consistency.md").read_text(encoding="utf-8")


def baseline(target="code"):
    return {path: (ROOT / path).read_text(encoding="utf-8") for path in REVIEWERS[target]}


def review_payload(version, patch):
    """Compute optional facts from the original diff before the single review request."""
    target = target_of(version)
    prompt, catalog = REVIEWERS[target]
    payload = dict(rules=version[catalog], diff=patch)
    checks = boundaries.enabled(version[prompt]) if target == "specification" else ()
    if checks:
        payload["boundary_checks"] = boundaries.analyze(redact(patch), checks)
    return payload


def review_request(version, patch, model):
    target = target_of(version)
    instructions = version[REVIEWERS[target][0]]
    payload = review_payload(version, patch)
    if target == "specification":
        projected = boundaries.enabled(instructions, boundaries.PROJECTED)
        checks = projected or boundaries.enabled(instructions, boundaries.ASSIGNED)
        if checks:
            return boundary_review.assign(instructions, payload, model, redact(patch), checks,
                                          project=bool(projected))
        if "boundary_checks" in payload:
            return boundary_review.Request(instructions, payload, model)
    instructions, payload = portable.prepare(version, patch, model)
    return boundary_review.Request(instructions, payload, model)


def review(version, patch, model):
    request = review_request(version, patch, model)
    raw, stats = ask(request.instructions, request.payload, request.model)
    response = request.complete(raw)
    findings = response["findings"]
    index(findings)
    return dict(stats, findings=findings)


def smoke(model):
    """Exercise the real review request once without sending project changes."""
    sample = "diff --git a/sample.py b/sample.py\n--- a/sample.py\n+++ b/sample.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    result = review(baseline(), sample, model)
    print(f"OpenAI review OK ({result['tokens']} tokens, {len(result['findings'])} findings)")


def runner(version, candidate, model):
    """Only restored diff and the selected skills are passed to the reviewer."""
    patches = {}
    def run(case, side, attempt):
        pr = case["pr"]
        if pr not in patches:
            patch = restore(diff(case["base"], case["head"]), case.get("paths"))
            require(digest(patch) == case["diff_hash"], "Review input changed")
            patches[pr] = patch
        if side == 0 and attempt == 1 and case["version"] == digest(encode(version)) and case["model"] == model:
            return case["original"]
        return review(candidate if side else version, patches[pr], model)
    return run
