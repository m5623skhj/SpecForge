"""v11 SPEC-002. Interpret only a small, closed vocabulary of numeric contracts."""
import re
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from . import criteria
from .core import REVIEWERS, require
from .targets import revise_skill, sections

RULE = "SPEC-002"
CHECKS = ("partition", "default")
PREFIX = "v11 boundary_checks="
ASSIGNED = "v11.1 numeric_owner="
PROJECTED = "v11.2 semantic_input="
SUPPORT = ("Report a gap, overlap or invalid default with the failing value and source line. "
           "Use boundary_checks for the stated scope. For other cases show a concrete "
           "counterexample within the stated domain")
CONTRAST = ("Pass means that numeric relation is satisfied. Omit that concern under every "
            "ID. Do not invent extra cases, units or required defaults. Check unrelated defects independently")
NUMBER = r"(?<![\d.,+\-])(-?[0-9]{1,12}(?:\.[0-9]{1,6})?)"
UNIT = r"\s*(밀리초|킬로그램|그램|kg|g|ms|초|원|곳|장|행|개|일|점|픽셀|배|%)?"
VALUE = NUMBER + UNIT
BOUND = re.compile(VALUE + r"\s*(이상|이하|미만|초과|까지)")
RANGE = re.compile(VALUE + r"\s*(?:~|부터)\s*" + VALUE + r"(?:까지)?")
END = r"(?=(?:이다|다|로|으로|을|를|입니다)?(?:[.,](?!\d)|\s|$))"
DEFAULT = re.compile(r"(?:기본값(?:은|이|으로)?\s*:?|미지정하면|생략하면)\s*" + VALUE + END)
MAXIMUM = re.compile(r"최대\s*" + VALUE + END)
SCALE = {"kg": ("g", 1000), "킬로그램": ("g", 1000), "그램": ("g", 1),
         "초": ("ms", 1000), "밀리초": ("ms", 1)}


def normalize(values, text):
    """Use exact arithmetic. Never compare different dimensions."""
    units = {u for _, u in values if u}
    declared = re.search(r"(밀리초|초|킬로그램|그램|kg|ms|g)\s*단위", text)
    implicit = declared[1] if declared else next(iter(units)) if len(units) == 1 else None
    dimensions, numbers = set(), []
    for number, unit in values:
        unit = unit or implicit or ""
        dim, factor = SCALE.get(unit, (unit, 1))
        dimensions.add(dim)
        numbers.append(Decimal(number) * factor)
    if len(dimensions) == 1:
        return numbers, dimensions.pop()


def default_check(text, default):
    interval = RANGE.search(text)
    bounds = list(BOUND.finditer(text))
    maximum = MAXIMUM.search(text)
    if interval and not maximum:
        low, u, high, v = interval.groups()
    elif maximum and not interval:
        low, u = None, None
        high, v = maximum.groups()
    elif len(bounds) == 2 and [b[3] for b in bounds] == ["이상", "이하"]:
        low, u = bounds[0].groups()[:2]
        high, v = bounds[1].groups()[:2]
    else:
        return None
    values = ([(low, u)] if low else []) + [(high, v), default.groups()]
    if len(re.findall(NUMBER, text)) != len(values):
        return None
    scaled = normalize(values, text)
    if not scaled:
        return None
    nums, unit = scaled
    x, hi = nums[-1], nums[-2]
    lo = nums[0] if low else None
    if lo is not None and lo > hi:
        return None
    invalid = x > hi or (lo is not None and x < lo)
    return dict(check="default", unit=unit, value=str(x), maximum=str(hi),
                minimum=str(lo) if lo is not None else None, result="invalid_default" if invalid else "pass")


def partition_check(text):
    """Check the join between an upper and a lower half-line in the same partition."""
    domain = re.search(r"([0-9]+)\s*이상의\s*정수", text)
    bounds = list(BOUND.finditer(text, domain.end() if domain else 0))
    if len(bounds) != 2 or not re.search(r"모든|하나만|한\s*등급|나머지|겹치지|각각\s*하나", text):
        return None
    upper = [b for b in bounds if b[3] in ("미만", "이하", "까지")]
    lower = [b for b in bounds if b[3] in ("초과", "이상")]
    if not upper or not lower:
        return None
    hi, lo = upper[0], lower[0]
    scaled = normalize([hi.groups()[:2], lo.groups()[:2]], text)
    if not scaled:
        return None
    (a, b), unit = scaled
    if domain and min(a, b) < Decimal(domain[1]):
        return None
    scope = RANGE.search(text)
    if scope and not (Decimal(scope[1]) <= min(a, b) <= max(a, b) <= Decimal(scope[3])):
        return None
    left, right = hi[3] != "미만", lo[3] == "이상"
    if "정수" in text and unit not in ("ms", "g"):
        # Convert open endpoints to the last and first permitted integers.
        last = a.to_integral_value(rounding=ROUND_FLOOR if left else ROUND_CEILING) - int(not left)
        first = b.to_integral_value(rounding=ROUND_CEILING if right else ROUND_FLOOR) + int(not right)
        result = "overlap" if last >= first else "gap" if last + 1 < first else "pass"
        witness = first if result == "overlap" else last + 1
    else:
        if a == b:
            result = ("overlap" if left else "gap") if left == right else "pass"
        else:
            result = "gap" if a < b else "overlap"
        witness = (a + b) / 2
    return dict(check="partition", unit=unit, upper=("<=" if left else "<") + str(a),
                lower=(">=" if right else ">") + str(b), result=result,
                witness=None if result == "pass" else str(witness))


def analyze(patch, checks=CHECKS):
    """Accept one complete new section per file. Unsupported prose stays unclassified."""
    facts = []
    for path, section in sections(patch):
        hunks = re.split(r"(?m)^@@ -0,0 \+1,(\d+) @@[^\n]*\n", section)
        if len(hunks) != 3 or "--- /dev/null" not in hunks[0].splitlines():
            continue
        lines = hunks[2].splitlines()
        if (str(len(lines)) != hunks[1] or len(lines) > 12 or len(hunks[2]) > 1600
                or not all(s.startswith("+") for s in lines)):
            continue
        content = [(i, s[1:].strip()) for i, s in enumerate(lines, 1) if s[1:].strip()]
        if content and content[0][1].startswith("#"):
            content.pop(0)
        if not content or any(s.startswith(("#", "~~~", chr(96))) for _, s in content):
            continue
        text = " ".join(s for _, s in content)
        if re.search(r"예외|제외|단,|다만|[0-9],[0-9]|\[REDACTED\]", text):
            continue
        default = DEFAULT.search(text)
        fact = default_check(text, default) if default else partition_check(text)
        if fact and fact["check"] in checks:
            facts.append(dict(path=path, lines=[i for i, _ in content], **fact))
    return facts


def candidate(parent, checks, *, assign=False, project=False):
    """Replace one row in the parent skill. No generated code or sample text is executed."""
    prompt, catalog = REVIEWERS["specification"]
    require(checks and tuple(checks) == tuple(c for c in CHECKS if c in checks), "Unknown boundary checks")
    test = criteria.catalog_tests(parent[catalog])[RULE]
    if assign or project:
        prefix = PROJECTED if project else ASSIGNED
        row = (f"{RULE} | {test} | {prefix}{','.join(checks)}. Check only unresolved boundaries "
               "with an in-scope counterexample | The numeric reviewer owns the listed relations. "
               "Do not reclassify them. Review independent obligations on every file and line.")
    else:
        row = f"{RULE} | {test} | {PREFIX}{','.join(checks)}. {SUPPORT} | {CONTRAST}"
    return revise_skill(parent, RULE, row)


def enabled(body, prefix=PREFIX):
    for line in body.splitlines():
        if line.startswith("- " + RULE + " | ") and prefix in line:
            names = tuple(line.split(prefix, 1)[1].split(".", 1)[0].split(","))
            require(names and names == tuple(c for c in CHECKS if c in names), "Invalid boundary validator list")
            return names
    return ()


def fit(rows, refs, reviews):
    """Select only validators that separate every covered pair and repair a prior false alarm."""
    groups = defaultdict(dict)
    for row in rows:
        require(row["target"] == "specification" and row["split"] == "training", "Training only")
        variant = bool(refs[row["id"]])
        require(variant not in groups[row["group"]], "Duplicate paired variant")
        groups[row["group"]][variant] = row
    evidence = defaultdict(list)
    for pair in groups.values():
        require(len(pair) == 2, "Incomplete training pair")
        good, bad = pair[False], pair[True]
        facts = [{f["path"]: f for f in analyze(r["text"])} for r in (good, bad)]
        expected = {ref["path"] for ref in refs[bad["id"]] if ref["rule"] == RULE}
        for path in set(facts[0]) | set(facts[1]):
            a, b = [d.get(path) for d in facts]
            alarm = any(f["path"] == path and f["rule"] == RULE for f in reviews[good["id"]]["findings"])
            valid = bool(a and b and a["result"] == "pass" and a["check"] == b["check"]
                         and (b["result"] != "pass") == (path in expected))
            for kind in {f["check"] for f in (a, b) if f}:
                evidence[kind].append((valid, path in expected and alarm))
    return tuple(c for c in CHECKS if any(alarm for _, alarm in evidence[c])
                 and all(valid for valid, _ in evidence[c]))
