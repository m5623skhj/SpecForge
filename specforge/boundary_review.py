"""Route numeric and semantic checks before review. No learned output is filtered."""
from dataclasses import dataclass
import re

from . import boundaries as b, criteria
from .core import require
from .targets import sections


def ownership(patch, checks):
    """Only delegate the quantitative lines of an unambiguous new-file relation."""
    sources = dict(sections(patch))
    for fact in b.analyze(patch, checks):
        added = [s[1:] for s in sources[fact["path"]].split("\n@@ ", 1)[1].splitlines()[1:]]
        lines = {i: added[i-1] for i in fact["lines"]}
        text = " ".join(lines.values())
        if re.search(r"아닌|아니다|제외|또는\s*예외|반올림|버림|올림", text):
            continue
        if fact["check"] == "partition":
            # Scaled integers need an explicit step size. Never infer a fractional witness.
            if ("정수" in text and fact["unit"] in ("g", "ms")
                    and fact["upper"].lstrip("<=") != fact["lower"].lstrip(">=")):
                continue
            patterns = (b.BOUND,)
        else:
            patterns = (b.MAXIMUM, b.RANGE, b.BOUND, b.DEFAULT)
        owned = [i for i, s in lines.items() if any(p.search(s) for p in patterns)]
        if not owned:
            continue
        # Additional, unrelated numeric clauses cannot be delegated as one relation.
        if any(len(re.findall(b.NUMBER, lines[i])) > 2 and not b.RANGE.search(lines[i]) for i in owned):
            continue
        yield dict(fact, lines=owned), [i for i in lines if i not in owned]


def finding(fact):
    """Create the complete numeric finding independently of the model response."""
    unit = fact["unit"]
    if fact["check"] == "default":
        value = fact["value"] + unit
        low, high = fact["minimum"], fact["maximum"] + unit
        limit = f"{low}{unit} 이상 {high} 이하" if low is not None else f"{high} 이하"
        condition = "입력값을 생략하고 기본값을 적용할 때"
        evidence = f"기본값({value})이 허용 범위({limit})를 벗어나 지정된 제한을 지킬 수 없다."
        fix = f"허용 범위는 유지하고 기본값이 {limit} 조건을 만족하도록 변경한다."
    else:
        value = fact["witness"] + unit
        condition = f"입력값이 {value}일 때"
        constraints = f"{fact['upper']}{unit}, {fact['lower']}{unit}"
        if fact["result"] == "gap":
            evidence = f"두 조건({constraints})이 모두 거짓이므로 적용할 결과가 없다."
            fix = f"기존 배정을 유지하면서 누락된 범위(예시 값 {value})를 한쪽 구간에만 포함한다."
        else:
            evidence = f"두 조건({constraints})이 {value}에서 동시에 성립해 결과가 중복된다."
            fix = f"기존 비중복 구간을 유지하고 중복된 범위(예시 값 {value})를 한쪽에서만 제외한다."
    return dict(path=fact["path"], line=fact["lines"][-1], rule=b.RULE, severity="P2",
                condition=condition, evidence=evidence, fix=fix)


def channel(rules, paths=None, lines=None):
    fields = dict(path=dict(type="string"), line=dict(type="integer"),
                  rule=dict(type="string", enum=rules), severity=dict(type="string", enum=["P1", "P2", "P3"]),
                  condition=dict(type="string"), evidence=dict(type="string"), fix=dict(type="string"))
    if paths:
        fields["path"]["enum"] = paths
    if lines:
        fields["line"]["enum"] = lines
    return dict(type="array", items=dict(type="object", properties=fields, required=list(fields),
                                         additionalProperties=False))


@dataclass
class Request:
    instructions: str
    payload: dict
    model: dict
    numeric: tuple = ()

    def complete(self, response):
        if "numeric_scope" not in self.payload:
            return response
        # Validate the same disjoint channels supplied to the API, including on offline replay.
        channels = self.model["_response_format"]["json_schema"]["schema"]["properties"]
        require(isinstance(response, dict) and response.keys() == channels.keys(), "Missing review channel")
        findings = list(self.numeric)
        for key, schema in channels.items():
            require(isinstance(response[key], list), "Invalid review channel")
            fields = schema["items"]["properties"]
            for item in response[key]:
                require(isinstance(item, dict) and item.keys() == fields.keys() and
                        all(item[k] in s["enum"] for k, s in fields.items() if "enum" in s),
                        "Finding outside its assigned scope")
                findings.append(item)
        return dict(findings=findings)


def semantic_file(section, fact):
    """Keep line coordinates and nonnumeric clauses. Only replace the operands of this check."""
    lines = section.split("\n@@ ", 1)[1].splitlines()[1:]
    view, roles = [], []
    for number, raw in enumerate(lines, 1):
        text = raw[1:]
        spans = []
        if number in fact["lines"]:
            if fact["check"] == "partition":
                for m in b.BOUND.finditer(text):
                    if re.match(r"의\s*정수", text[m.end():]):
                        continue  # Domain declaration, not one of the two branches.
                    role = "lower_branch" if m[3] in ("이하", "미만", "까지") else "upper_branch"
                    spans.append((m.start(), m.end(), role))
            else:
                for pattern, role in ((b.RANGE, "allowed_range"), (b.MAXIMUM, "upper_limit"),
                                      (b.DEFAULT, "default_value"), (b.BOUND, "limit")):
                    for m in pattern.finditer(text):
                        start = m.start(1) if pattern is b.DEFAULT else m.start()
                        if any(start < end and m.end() > begin for begin, end, _ in spans):
                            continue
                        label = ("lower_limit" if m[3] == "이상" else "upper_limit") if pattern is b.BOUND else role
                        spans.append((start, m.end(), label))
        parts, cursor = [], 0
        for start, end, role in sorted(spans):
            if start > cursor:
                parts.append(text[cursor:start])
            parts.append(dict(role=role))
            roles.append(role)
            cursor = end
        if cursor < len(text) or not parts:
            parts.append(text[cursor:])
        view.append(dict(line=number, parts=parts))
    # Reject partial projections (e.g. a split operator or unit) instead of leaking a
    # checked operand or obscuring an unrelated clause.
    if fact["check"] == "partition":
        expected = [["lower_branch", "upper_branch"]]
    elif fact["minimum"] is None:
        expected = [["default_value", "upper_limit"]]
    else:
        expected = [["allowed_range", "default_value"], ["default_value", "lower_limit", "upper_limit"]]
    if sorted(roles) not in expected:
        return None
    return dict(path=fact["path"], lines=view)


def assign(instructions, payload, model, patch, checks, *, project=False):
    delegated = list(ownership(patch, checks))
    if project:
        # Identical requests on PRs outside the intervention.
        instructions = instructions.replace(b.PROJECTED, b.ASSIGNED)
        if delegated:
            sources = list(sections(patch))
            by_path = dict(sources)
            require(len(sources) == len(by_path), "Ambiguous file path in semantic input")
            views = {f["path"]: semantic_file(by_path[f["path"]], f) for f, _ in delegated}
            delegated = [(f, rest) for f, rest in delegated if views[f["path"]] is not None]
            if delegated:
                projected = {f["path"] for f, _ in delegated}
                payload = dict(payload, diff="".join(s for path, s in sources if path not in projected),
                               semantic_files=[views[f["path"]] for f, _ in delegated])
                instructions += ("\nReview diff and semantic_files together. Each numbered line in semantic_files "
                                 "is an added line. Its parts preserve the original text around verified numeric "
                                 "roles. These roles represent fully specified values or conditions, not missing "
                                 "requirements. Use the supplied source line numbers for independent defects.")
    if not delegated:
        return Request(instructions, payload, model)
    facts = [f for f, _ in delegated]
    rules = [r for r in criteria.catalog_tests(payload["rules"]) if r != b.RULE]
    channels = {"findings": channel(rules)}
    paths = sorted(set(dict(sections(patch))) - {f["path"] for f in facts})
    if paths:
        channels["other_boundaries"] = channel([b.RULE], paths)
    for i, (fact, remaining) in enumerate(delegated):
        if remaining:
            channels[f"open_lines_{i}"] = channel([b.RULE], [fact["path"]], remaining)
    schema = dict(type="object", properties=channels, required=list(channels), additionalProperties=False)
    response_format = dict(type="json_schema", json_schema=dict(name="semantic_review", strict=True, schema=schema))
    scope = [dict(path=f["path"], lines=f["lines"], check=f["check"]) for f in facts]
    instructions += ("\nNumeric relations in numeric_scope are reviewed separately. In findings, report only "
                     "independent semantic defects, including any in those files. Check every other file. "
                     "Use extra arrays, if present, only for SPEC-002 on their permitted paths and lines. "
                     "Return an empty array for each channel with no established defect.")
    return Request(instructions, dict(payload, numeric_scope=scope), dict(model, _response_format=response_format),
                   tuple(finding(f) for f in facts if f["result"] != "pass"))
