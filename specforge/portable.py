"""Prepare a reviewer from two text files without loading the project or its data."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from .core import REVIEWERS, require
from .targets import target_of


# The child only reads data. Never interpret reviewer text as Python or shell code.
_READ = """
import json, pathlib, sys
def read(name):
    return pathlib.Path(name).read_bytes().decode('utf-8')
print(json.dumps([read('SKILL.md'), dict(rules=read('rules.md'), diff=sys.stdin.buffer.read().decode('utf-8'))]))
"""
_DEPENDENCY = re.compile(
    r"\b(?:boundary_checks|numeric_owner|semantic_input|semantic_files|numeric_scope)\b"
    r"|(?:\.specforge[/\\]|specforge\.(?:boundaries|boundary_review)\b)"
    r"|\]\((?!(?:\./)?(?:rules|SKILL)\.md(?:#|\))|#)", re.I)


def check(version):
    """Reject pipeline directives even when the current diff wouldn't trigger them."""
    target = target_of(version)
    for text in version.values():
        require(isinstance(text, str) and text.strip() and not _DEPENDENCY.search(text),
                "Expected self-contained reviewer files without external dependencies")
    return target


def changes(base, candidate):
    target = check(base)
    require(check(candidate) == target, "Different reviewer targets")
    return [path for path in REVIEWERS[target] if base[path] != candidate[path]]


def prepare(version, patch, model):
    """Only the original diff crosses stdin. No credentials, examples or model tools."""
    prompt, catalog = REVIEWERS[check(version)]
    require(not any(k in model for k in ("_response_format", "tools", "messages")),
            "Reviewer needs the standard model interface")
    with tempfile.TemporaryDirectory() as tmp:
        for path in (prompt, catalog):
            (Path(tmp) / Path(path).name).write_bytes(version[path].encode("utf-8"))
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", _READ], cwd=tmp,
            env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
            input=patch.encode("utf-8"), capture_output=True, timeout=15, check=True)
    instructions, payload = json.loads(result.stdout)
    require(instructions == version[prompt] and payload == dict(rules=version[catalog], diff=patch),
            "Isolated review input changed")
    return instructions, payload
