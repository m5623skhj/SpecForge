"""Route each Git diff section exactly once. Never execute input from a PR."""
import codecs
import re
from fnmatch import fnmatchcase

from .core import REVIEWERS, require


def classify(path, settings):
    if path.startswith("benchmarks/"):
        return None  # Never feed the answer keys back into PR review or improvement.
    for name in ("skill", "specification", "code"):
        if any(fnmatchcase(path, pattern) for pattern in settings[name]["patterns"]):
            return name if settings[name]["enabled"] else None
    return None


def file_path(section):
    header = section.split("\n@@", 1)[0]
    for prefix in ("+++ ", "--- ", "rename to ", "copy to "):
        for line in header.splitlines():
            if not line.startswith(prefix):
                continue
            path = line[len(prefix):].rstrip("\t")
            if path == "/dev/null":
                continue
            if path.startswith('"') and path.endswith('"'):
                path = codecs.escape_decode(path[1:-1].encode())[0].decode()
            return path[2:] if prefix in ("+++ ", "--- ") else path
    return None  # binary or mode-only change


def sections(patch):
    for section in re.split(r"(?m)(?=^diff --git )", patch):
        if section.startswith("diff --git "):
            path = file_path(section)
            if path:
                yield path, section


def group_diff(patch, settings):
    groups = {}
    for path, section in sections(patch):
        target = classify(path, settings)
        if target:
            groups.setdefault(target, {})[path] = section
    return groups


def restore(patch, paths):
    if paths is None:  # old code-only record
        return patch
    allowed = set(paths)
    return "".join(section for path, section in sections(patch) if path in allowed)


def target_of(version):
    matches = [name for name, paths in REVIEWERS.items() if set(paths) == version.keys()]
    require(len(matches) == 1, "Expected a single registered reviewer")
    return matches[0]


def validate_findings(findings, paths, rules):
    ids = {line.split()[0] for line in rules.splitlines() if re.match(r"^[A-Z]+-\d+ ", line)}
    for x in findings:
        require(x["path"] in paths and x["rule"] in ids, "Finding outside reviewed files or rule catalog")
