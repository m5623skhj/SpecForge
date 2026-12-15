"""Route each Git diff section exactly once. Never execute input from a PR."""
import codecs
import re
from fnmatch import fnmatchcase

from . import criteria
from .core import REVIEWERS, require


def classify(path, settings):
    if path.startswith("benchmarks/"):
        return None  # Never feed the answer keys back into PR review or improvement.
    for name in ("skill", "specification", "code"):
        if any(fnmatchcase(path, pattern) for pattern in settings[name]["patterns"]):
            return name if settings[name]["enabled"] else None
    return None


def file_paths(section):
    header = section.split("\n@@", 1)[0]
    for prefix in ("+++ ", "--- ", "rename to ", "copy to ", "rename from ", "copy from "):
        for line in header.splitlines():
            if not line.startswith(prefix):
                continue
            path = line[len(prefix):].rstrip("\t")
            if path == "/dev/null":
                continue
            if path.startswith('"') and path.endswith('"'):
                path = codecs.escape_decode(path[1:-1].encode())[0].decode()
            yield path[2:] if prefix in ("+++ ", "--- ") else path


def file_path(section):
    return next(file_paths(section), None)


def reviewable_sections(patch):
    for section in re.split(r"(?m)(?=^diff --git )", patch):
        paths = list(file_paths(section))
        if not any(path.startswith("benchmarks/") for path in paths):
            yield section, paths


def sections(patch):
    for section, paths in reviewable_sections(patch):
        if section.startswith("diff --git ") and paths:
            yield paths[0], section


def group_diff(patch, settings):
    groups = {}
    for path, section in sections(patch):
        target = classify(path, settings)
        if target:
            groups.setdefault(target, {})[path] = section
    return groups


def restore(patch, paths):
    if paths is None:  # old code-only record
        return "".join(section for section, _ in reviewable_sections(patch))
    allowed = set(paths)
    return "".join(section for path, section in sections(patch) if path in allowed)


def target_of(version):
    matches = [name for name, paths in REVIEWERS.items() if set(paths) == version.keys()]
    require(len(matches) == 1, "Expected a single registered reviewer")
    return matches[0]


def revise_skill(base, rule, line, *, include_guidance=True):
    """Change one review criterion in a copy, preserving the catalog and output contract."""
    prompt, catalog = REVIEWERS[target_of(base)]
    require(isinstance(line, str) and line.startswith(rule + " ") and line.strip() == line
            and len(line.splitlines()) == 1 and line not in base[catalog].splitlines()
            and sum(x.startswith(rule + " ") for x in base[catalog].splitlines()) == 1,
            "Expected one new criterion for a registered rule")
    body = base[prompt]
    if line.startswith(rule + " | ") or criteria.HEADER in body or not include_guidance:
        body = criteria.layout(body, base[catalog], include_guidance=include_guidance)
        criteria.validate_row(line, rule, criteria.catalog_tests(base[catalog])[rule])
    marker = "## Review criteria\n"
    head, section, tail = body.partition(marker)
    if not section:
        head, boundary, output = body.rpartition("\n\nReturn ")
        require(boundary, "Missing reviewer output contract")
        head, tail = head + "\n\n", boundary + output
    section_body, boundary, output = tail.partition("\n\n")
    lines = section_body.splitlines()
    positions = [i for i, old in enumerate(lines) if old.startswith("- " + rule + " ")]
    require(boundary and len(positions) <= 1, "Ambiguous reviewer criteria")
    if positions:
        lines[positions[0]] = "- " + line
    else:
        lines.append("- " + line)
    updated = head + marker + "\n".join(lines) + boundary + output
    require(updated != body, "Unchanged reviewer")
    return base | {prompt: updated}


def validate_findings(findings, paths, rules):
    ids = {line.split()[0] for line in rules.splitlines() if re.match(r"^[A-Z]+-\d+ ", line)}
    for x in findings:
        require(x["path"] in paths and x["rule"] in ids, "Finding outside reviewed files or rule catalog")
