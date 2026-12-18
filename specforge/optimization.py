"""Optimize a reviewer SKILL.md and review original diffs with each candidate."""
import argparse
import os
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import copy

from . import adaptive, correction, criteria, expanded, experiment as exp, exploration, generation, portable, scoring, selection, service
from .core import REVIEWERS, digest, load, require
from .experiment import read, write
from .service import encode
from .targets import revise_skill, sections, target_of, validate_findings

ROOT = exp.PILOT / "improvement"
ATTRIBUTE_OBJECTIVES = {"classification", "severity", "remedy"}
HYPOTHESES = {
    "minimal": "Require direct evidence of the distinguishing trigger. Test whether one missing fact explains the error.",
    "procedure": "Check if an explicit exception, precondition or surrounding contract resolves the apparent defect.",
    "boundary": "Distinguish the target rule from its nearest valid counterexample or neighboring rule.",
}
GENERATION = """Work on only the supplied hypothesis. Contrast each failure with its protected
success and clean example. State the observable difference and predicted effect in reason.
Never broaden reporting to correct false positives or suppress a confirmed trigger.
If there is a parent, preserve its corrected cases and refine only the remaining errors.
Return a complete standalone criterion, not a patch to the parent. If the evidence does
not support this hypothesis, return an empty candidates array.
The success_basis describes the behavior to preserve. For semantic hits preserve
the detected defect, not a mistaken category, severity or fix. Prior hits are
separate historical observations of a training case, never additional failures
or votes. An oracle contrast specifies expected behavior, not a successful review."""


def candidate_format(fields):
    item = dict(type="object", properties=fields, required=list(fields), additionalProperties=False)
    schema = dict(type="object", required=["candidates"], additionalProperties=False,
                  properties=dict(candidates=dict(type="array", items=item)))
    return dict(type="json_schema", json_schema=dict(name="candidates", strict=True, schema=schema))


def fingerprint(value):
    return digest(encode(value))


def check_splits(rows, policy):
    # The manifest owns group assignments. Never silently move a previously seen group.
    for target in REVIEWERS:
        subset = [r for r in rows if r["target"] == target]
        for split in ("validation", "holdout"):
            size = max(1, round(len(subset) * policy[split + "_percent"] / 100))
            require(sum(r["split"] == split for r in subset) == size,
                    f"Check {target} {split} size in grouped manifest")


def parallel(items, fn):
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(fn, items))


class Trial:
    legacy = False
    controls = None
    prior_hits = None
    first_options = None
    verify_only = False
    training_reviews = None
    failure_history = None
    local_edits = False
    explore = False
    focused = False
    adaptive = False
    uniform = False
    correct_fp = False
    code_contract = False
    independent_checks = True
    preserve_success = False
    separate_repair = False
    require_witness = False
    defect_first = False
    retry_width = None
    expanded_target = None

    def __init__(self, root, cfg, *, output=None, expanded_target=None):
        self.root = output or root
        self.source = root
        self.cfg = cfg
        self.policy = cfg["improvement"]
        self.expanded_target = expanded_target
        if expanded_target:
            require(expanded_target in REVIEWERS, "Invalid expanded target")
            self.rows, _ = expanded.audit(root, cfg)
            self.source = root / "runs" / expanded_target
        else:
            self.rows = exp.dataset(root)
        check_splits(self.rows, self.policy)
        self.oracle = read(root / "oracle.json")
        if expanded_target:
            self.rows = [r for r in self.rows if r["target"] == expanded_target]
            self.oracle = {r["id"]: self.oracle[r["id"]] for r in self.rows}
        self.refs = {r["id"]: scoring.oracle(r, self.oracle[r["id"]]) for r in self.rows}
        self.versions = {t: service.baseline(t) for t in REVIEWERS}
        self.model = cfg["model"] | {"max_completion_tokens": min(cfg["model"]["max_completion_tokens"],
                                                                cfg["experiment"]["max_completion_tokens"])}
        judge = cfg["scoring"]["judge"]
        self.judge = cfg["model"] | {"name": judge["model"]} | {
            k: judge[k] for k in ("reasoning_effort", "input_price", "output_price", "max_completion_tokens")}
        require(self.model["name"] == "gpt-4.1-mini" and self.model["input_price"] >= .4
                and self.model["output_price"] >= 1.6 and self.judge["name"] == "gpt-6.1-terra"
                and self.judge["input_price"] >= 1 and self.judge["output_price"] >= 5, "Verify model pricing")
        self.budget = exp.Budget(self.root / "ledger", self.policy)
        self.prompt = service.fact_prompt()
        self.snapshot = None
        # Separate verification limits do not invalidate an already frozen discovery run.
        discovery = cfg | {"improvement": {k: v for k, v in self.policy.items()
                                            if k not in ("replication", "selection", "exploration")}}
        def stamp(prompt):
            return fingerprint([self.rows, self.oracle, self.versions, prompt,
                                scoring.measurement_config(discovery)])
        # Only an exact historical fingerprint may select the original judge rubric.
        frozen = self.root / "dataset.json"
        legacy = service.skill("review-facts")
        self.legacy = frozen.exists() and read(frozen)["digest"] == stamp(legacy)
        if self.legacy:
            self.prompt = legacy
        self.stamp = stamp(self.prompt)

    def freeze(self, name, value):
        path = self.root / name
        require(not self.verify_only or path.is_file(), f"Missing frozen record: {name}")
        if path.exists():
            require(read(path) == value, f"Frozen record changed: {name}")
        else:
            write(path, value)

    def reviewer(self, row, version, run=None, *, keep_incomplete=False):
        if (self.training_reviews is not None and row["split"] == "training" and run is None
                and version == self.versions[row["target"]]):
            return self.training_reviews[row["id"]]
        name = fingerprint([version, row["sha256"]])[:24]
        if run is not None:
            name = f"run-{run}-{name}"
        return exp.review_one(row, name, version, self.model, self.budget, keep_incomplete=keep_incomplete)

    def evaluate(self, row, versions, *, run=None, adjudicate=None):
        # A review is reusable only for the exact same skill, catalog, diff and run.
        unique, ids = {}, {}
        for arm, version in versions.items():
            require(target_of(version) == row["target"], "Wrong reviewer for original diff")
            key = fingerprint(version)
            if key not in unique:
                unique[key] = self.reviewer(row, version, run)
            ids[arm] = key
        result = self.evaluate_reviews(row, unique, ids, run, adjudicate)
        if self.legacy:
            # Preserve the frozen response schema. scored_cases derives risks from the decisions.
            for arm in result["arms"].values():
                arm["score"].pop("risks", None)
        return result

    def evaluate_reviews(self, row, unique, ids, run, adjudicate):
        """Grade saved and fresh responses together without disclosing their origin."""
        snapshots = {v["model"] for v in unique.values()}
        require(len(snapshots) == 1 and (not self.snapshot or self.snapshot in snapshots),
                "Mixed review snapshots")
        cid = row["id"]
        refs = self.refs[cid]
        payload, lookup = scoring.blind(row, refs, unique, self.oracle[cid]["forbidden_claims"])
        decisions = {}
        if lookup and adjudicate:
            decisions = adjudicate(payload, lookup, row["id"], run)
        elif lookup:
            answer, stats = self.budget.call("judge-" + fingerprint(payload)[:24],
                                             self.prompt, payload, self.judge)
            require(stats["model"].startswith(self.judge["name"]), "Judge model changed")
            try:
                result = scoring.from_facts(payload, answer, criteria=True)
                by_id = {d["id"]: d for d in result["decisions"]}
                decisions = {item: by_id[f"f{i}"] for i, item in enumerate(lookup)}
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                # Incomplete or ungrounded evidence must never qualify a candidate.
                decisions = {}
        results = {}
        for key, review in unique.items():
            findings = review["findings"]
            labels = [decisions.get((key, i), dict(match="uncertain", reason="Unvalidated evidence"))
                      for i in range(len(findings))]
            for i in review.get("missing_fix", []):
                labels[i] = dict(labels[i], fix=0)
            score = scoring.score(refs, findings, labels, self.cfg["scoring"]["weights"])
            if review.get("missing_fix"):
                score["flags"].append("invalid")
            try:
                validate_findings(findings, dict(sections(row["text"])),
                                  self.versions[row["target"]][REVIEWERS[row["target"]][1]])
            except ValueError:
                if "invalid" not in score["flags"]:
                    score["flags"].append("invalid")
            score.update(cost=review["cost"], seconds=review["seconds"])
            results[key] = dict(score=score, decisions=labels, review=review)
        return dict(id=cid, arms={a: results[k] for a, k in ids.items()})

    def evaluate_set(self, rows, versions):
        return parallel(rows, lambda row: self.evaluate(row, versions[row["target"]]))

    def train(self):
        self.freeze("dataset.json", dict(digest=self.stamp))
        rows = [x for x in self.rows if x["split"] == "training"]
        results = self.evaluate_set(rows, {t: {"A": v} for t, v in self.versions.items()})
        require(len({r["arms"]["A"]["review"]["model"] for r in results}) == 1, "Mixed review snapshots")
        self.snapshot = results[0]["arms"]["A"]["review"]["model"]
        if self.verify_only:
            self.freeze("training.json", results)
        else:
            write(self.root / "training.json", results)
        return results

    def verified_runs(self):
        """Replay only complete, compatible A training ledgers, without network access."""
        rows = [r for r in self.rows if r["split"] == "training"]
        paths = sorted(self.source.glob("*/training.json"), key=lambda p: (p.stat().st_mtime_ns, p.parent.name))
        for path in paths:
            folder = path.parent
            if folder == self.root or not (folder / "ledger").is_dir() or (folder / "run.lock").exists():
                continue
            try:
                if read(folder / "dataset.json") != {"digest": self.stamp}:
                    continue
                replay = copy(self)
                replay.budget = exp.Budget(folder / "ledger", self.policy, offline=True)
                saved = read(path)
                if [x["id"] for x in saved] != [r["id"] for r in rows]:
                    continue
                for row, entry in zip(rows, saved, strict=True):
                    actual = replay.evaluate(row, {"A": self.versions[row["target"]]})
                    require(actual == entry, "Training response or rating changed")
                    replay.snapshot = entry["arms"]["A"]["review"]["model"]
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
                continue
            yield folder.name, replay, saved

    def training_evidence(self, reuse, *, inspect_only=False):
        """Rebuild a deduplicated training-only index. A prior hit never changes current scores."""
        runs = list(self.verified_runs())
        if self.verify_only:
            # Resume against the original archive, even if a newer experiment now exists.
            saved = read(self.root / "successes.json")
            names = saved["sources"] + ([saved["baseline"]] if reuse else [])
            available = {r[0]: r for r in runs}
            require(all(n in available for n in names), "Missing or incompatible training archive")
            runs = [available[n] for n in names]
        analysis = self
        if reuse:
            require(runs, "No compatible completed training ledger to reuse")
            name, analysis, current = runs.pop()
            self.snapshot = analysis.snapshot
        else:
            name, current = self.root.name, self.train()
        hits, sources = {}, []
        self.archives = {name: current}
        for source, replay, entries in runs:
            if replay.snapshot == self.snapshot:
                sources.append(source)
                self.archives[source] = entries
                collect_hits(hits, entries, self.refs, source)
        self.prior_hits = {cid: list(values.values()) for cid, values in hits.items()}
        collect_hits(hits, current, self.refs, name)
        if not inspect_only:
            self.freeze("successes.json", dict(dataset=self.stamp, baseline=name, sources=sources,
                                               training=fingerprint(current),
                                               hits={cid: list(v.values()) for cid, v in hits.items()}))
        if self.verify_only:
            self.training_reviews = {x["id"]: x["arms"]["A"]["review"] for x in current}
        analysis.prior_hits = self.prior_hits
        return analysis, {x["id"]: x["arms"]["A"] for x in current}

    def select_objectives(self, plans, training):
        """Replace only candidate objectives, leaving baseline scores and all gates intact."""
        policy = self.policy["selection"]
        # training_evidence registers the current baseline first, then older runs in time order.
        runs, seen = {}, set()
        current_name, *older = self.archives
        for name in (current_name, *reversed(older)):
            entries = self.archives[name]
            stamp = fingerprint([x["arms"]["A"]["review"] for x in entries])
            if stamp not in seen:
                runs[name] = {x["id"]: x["arms"]["A"] for x in entries}
                seen.add(stamp)
            if len(runs) == policy["window_runs"]:
                break
        cases, totals = selection.observations(runs, self.refs, failures, unresolved)
        report = dict(policy=policy, runs=totals, cases=len(cases),
                      changed=sum(c["changed"] for c in cases.values()),
                      disputed=sum(c["disputed"] for c in cases.values()), targets={})
        for target, plan in plans.items():
            support = selection.coverage(self.rows, self.refs, target)
            candidates, diagnostics = [], []
            examples = plan["examples"]
            baseline = plan["cluster"]
            scores = Counter({k: sum(training[c]["score"][k] for c in examples)
                              for k in ("tp", "fp", "fn")})
            # Use the earlier panel for a paired baseline check, never as a relaxed gate.
            variation = {}
            if baseline:
                panel = training_panel(plan, self.policy)
                for name, run in runs.items():
                    if name == current_name:
                        continue
                    pairs = [dict(id=c, arms=dict(A=training[c], B=run[c])) for c in panel]
                    diff = measure(pairs, "B", baseline, self.refs, self.policy)
                    variation[name] = dict(cases=len(panel), regressions=len(diff["regressions"]),
                                           pending=len(diff["pending"]))
            for original in plan["ranking"]:
                key = original["rule"], original["kind"]
                evidence = {cid: dict(hits=cases[cid]["counts"][key],
                                      state=selection.recurrence(cases[cid], key, len(runs), policy))
                            for cid in original["cases"]}
                ids = [cid for cid, item in evidence.items() if item["state"] == "repeated"]
                cluster = selection.restrict_cluster(original, ids, examples)
                groups = cluster["groups"]
                current, gain = selection.metric_estimate(cluster, examples, training, self.refs, failures)
                kind = original["kind"]
                available = support.get("clean" if kind == "false_positive" else original["rule"], 0)
                reasons = []
                if groups < self.policy["min_evidence_groups"]:
                    reasons.append("insufficient_repeated_groups")
                if not available:
                    reasons.append("missing_validation_coverage")
                if ids and not cluster["cause"]:
                    reasons.append("missing_supported_cause")
                if ids and gain <= 0:
                    reasons.append("no_metric_gain")
                if not reasons:
                    cluster.update(opportunity(cluster, len(ids), examples, training, scores))
                    if not cluster["ready"]:
                        reasons.append("insufficient_controls")
                    else:
                        cluster.update(metric=selection.METRICS[kind], potential_gain_pp=gain)
                        candidates.append(cluster)
                diagnostics.append(dict(rule=original["rule"], kind=kind, evidence=evidence,
                                        groups=groups, metric=selection.METRICS[kind], baseline=current,
                                        potential_gain_pp=gain, validation_groups=available, reasons=reasons))
            # Only training evidence goes into the candidate prompt.
            candidates.sort(key=priority, reverse=True)
            chosen = candidates[0] if candidates else None
            report["targets"][target] = dict(previous=[baseline["rule"], baseline["kind"]] if baseline else None,
                                             selected=[chosen["rule"], chosen["kind"]] if chosen else None,
                                             baseline_comparisons=variation, objectives=diagnostics)
            plans[target] = make_plan(chosen, examples, candidates)
        return report

    def analyze_training(self):
        """Replay training reviews and cause analysis only. Missing ledgers must fail closed."""
        self.budget.offline = True
        analysis, training = self.training_evidence(True, inspect_only=True)
        plans = {t: analysis.prepare(t, training) for t in REVIEWERS}
        return self.select_objectives(plans, training)

    def analyze_search(self):
        """Replay training panels only. Never promote a historical diagnostic candidate."""
        self.budget.offline = True
        analysis, training = self.training_evidence(True, inspect_only=True)
        plans = {t: analysis.prepare(t, training) for t in REVIEWERS}
        panels = defaultdict(list)
        self.previous_screens(plans, panels=panels)
        groups = []
        for (target, panel), entries in panels.items():
            parents = exploration.frontier(entries)
            for entry in entries:
                entry["parent"] = entry in parents
            groups.append(dict(target=target, panel=panel, candidates=entries,
                               frontier=len(parents), passed=sum(not x["failed"] for x in entries)))
        require(groups, "No reproducible training screens")
        return dict(panels=groups, candidates=sum(len(x["candidates"]) for x in groups))

    def previous_screens(self, plans, *, panels=None):
        """Reproduce training failures offline. Never consult validation or final results."""
        memory = {target: {} for target in plans}
        for path in sorted(self.source.glob("*/search.json")):
            folder = path.parent
            if folder == self.root or (folder / "run.lock").exists() or not (folder / "ledger").is_dir():
                continue
            try:
                resumed = (folder / "resume.json").is_file()
                source = folder
                if resumed:
                    binding = read(folder / "resume.json")
                    if binding["dataset"] != self.stamp or not re.fullmatch(r"[A-Za-z0-9_-]+", binding["source"]):
                        continue
                    source = self.source / binding["source"]
                saved = read(source / "successes.json")
                entries = self.archives.get(saved["baseline"])
                if not entries or saved["training"] != fingerprint(entries):
                    continue
                old = read(source / "prepared.json")
                replay = copy(self)
                config = source / "search-config.json"
                revision = read(config).get("version") if config.is_file() else None
                # Do not feed an experimental arm's failures into its control.
                if ((revision == "v10.5" and not self.defect_first)
                        or (revision == "v10.4" and not self.require_witness)
                        or (revision == "v10.3" and not self.separate_repair)
                        or (revision == "v10.2" and (self.separate_repair or self.require_witness or self.defect_first))):
                    continue
                replay.separate_repair = revision == "v10.3"
                replay.require_witness = revision == "v10.4"
                replay.defect_first = revision == "v10.5"
                replay.budget = exp.Budget(folder / "ledger", self.policy, offline=True)
                replay.training_reviews = {x["id"]: x["arms"]["A"]["review"] for x in entries}
                if resumed and (binding["plans"] != fingerprint(old) or
                                binding["training"] != fingerprint(replay.training_reviews)):
                    continue
                for target, rounds in read(path).items():
                    cluster = plans[target]["cluster"]
                    prior = old[target]
                    if not cluster or not prior["cluster"] or any(
                            prior["cluster"][k] != cluster[k] for k in ("kind", "rule")):
                        continue
                    for wave, step in enumerate(rounds):
                        options = step["options"]
                        reports = replay.screen(target, prior, options)
                        if reports != step["screens"]:
                            continue
                        for strategy, report in reports.items():
                            option = options[strategy]
                            if not safe_line(self.versions[target][REVIEWERS[target][1]], cluster["rule"],
                                             option["replacement"], plans[target]["examples"]):
                                continue
                            if panels is not None:
                                panel = fingerprint([saved["training"], prior["cluster"],
                                                     training_panel(prior, self.policy)])
                                panels[target, panel].append(dict(
                                    run=folder.name, wave=wave, strategy=strategy,
                                    failed=sorted(set(report["failed"])), pending=len(report["pending"]),
                                    unsafe=report["remedies"]["unsafe"],
                                    old_parent=bool(training_rank(report, strategy)),
                                    gains=exploration.focused_objectives(report, strategy)))
                            if report["failed"]:
                                record = generation.failure_record(option, report)
                                if self.correct_fp and cluster["kind"] == "false_positive":
                                    changes = report["changes"]
                                    unchanged = set(prior["cluster"]["cases"]).intersection(changes["remaining"])
                                    record["uncorrected"] = sorted(unchanged.difference(changes["corrected"]))
                                memory[target][fingerprint(record)] = record
            except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
                continue
        return {t: list(entries.values()) for t, entries in memory.items()}

    def ask(self, skill, payload):
        model = self.judge
        if "hypothesis" in payload:
            fields = dict(strategy=dict(type="string", enum=payload["strategies"]),
                          replacement=dict(type="string"), reason=dict(type="string"))
            if "template" in payload:
                del fields["replacement"]
                fields.update(trigger=dict(type="string"), contrast=dict(type="string"))
            if "correction" in payload:
                fields["checks"] = correction.CHECKS
                if "code_causes" in payload:
                    fields["cause"] = dict(type="string", enum=list(correction.CODE_CAUSES))
            if "operation" in payload:
                fields.update({key: dict(type="string") for key in exploration.slots(payload["strategies"][0])})
            model = model | {"_response_format": candidate_format(fields)}
        name = "search-" + fingerprint([skill, payload, model])[:24]
        result, stats = self.budget.call(name, skill, payload, model)
        require(stats["model"].startswith(self.judge["name"]), "Unexpected analysis model")
        return result

    def prepare(self, target, training):
        base = self.versions[target]
        path = REVIEWERS[target][1]
        examples, events = {}, {}
        for row in self.rows:
            if row["target"] != target or row["split"] != "training":
                continue
            cid = row["id"]
            a = training[cid]
            findings = a["review"]["findings"]
            if unresolved(a):
                continue
            examples[cid] = dict(group=row["group"], diff=row["text"], findings=findings,
                                 expected=self.refs[cid], forbidden=self.oracle[cid]["forbidden_claims"],
                                 decisions=a["decisions"])
            for i, (rule, kind) in enumerate(failures(a, self.refs[cid])):
                events[f"{cid}-{i}"] = dict(case=cid, rule=rule, kind=kind)

        minimum = self.policy["min_evidence_groups"]
        groups = defaultdict(set)
        for event in events.values():
            groups[event["rule"], event["kind"]].add(examples[event["case"]]["group"])
        events = {k: e for k, e in events.items() if len(groups[e["rule"], e["kind"]]) >= minimum}
        cluster, ranking = None, []
        if events:
            data = dict(catalog=base[path], events=events, examples=examples, minimum=minimum)
            analysis = service.skill("failure-analysis") + "\nReturn every supported mechanism, not just the largest."
            answer = self.ask(analysis, data)
            # No historical finding is an error event or another independent source group.
            examples = {cid: dict(e, prior_hits=self.prior_hits[cid])
                        if self.prior_hits and cid in self.prior_hits else e for cid, e in examples.items()}
            cluster = select_cluster(answer["clusters"], events, examples, minimum, training, ranking)
        return make_plan(cluster, examples, ranking)

    def generate(self, target, plan, history, *, rejected=()):
        catalog = REVIEWERS[target][1]
        original = self.versions[target][catalog]
        cluster = plan["cluster"]
        strategies = list(HYPOTHESES)[:self.policy["max_candidates"]]
        correcting = self.correct_fp and cluster["kind"] == "false_positive"
        code_contract = correcting and target == "code" and self.code_contract
        proofs = {}
        examples = plan["examples"]
        ids = training_panel(plan, self.policy)
        # Extra regression cases belong to the screen, not the proposal prompt.
        extra = set(plan["controls"].get("regression", ()))
        evidence = {k: e for k, e in examples.items() if k not in extra} if extra else examples
        basis = plan.get("success_basis", {})
        context = dict(catalog=original, cluster=cluster, reviewer=self.versions[target][REVIEWERS[target][0]],
                       controls=plan["controls"], success_basis=basis,
                       examples={k: contrast_example(examples[k], cluster["rule"], basis.get(k, ""))
                                 for k in ids if k not in extra})
        if self.uniform:
            context["reviewer"] = criteria.layout(context["reviewer"], original)
        if extra:
            context["controls"] = {k: v for k, v in plan["controls"].items() if k != "regression"}
        instructions = (service.SKILLS / "improve/strategies.md").read_text(encoding="utf-8")
        prior = []
        if self.failure_history is not None:
            instructions += "\n" + self.preservation
            prior = self.failure_history.get(target, [])
            context["protections"] = generation.protections(context["examples"], cluster["rule"])
        parent = max((h for h in history if h["rank"]), key=lambda h: h["rank"], default=None)
        if self.explore:
            wave = 1 + max((h["wave"] for h in [*history, *rejected]), default=-1)
            pool = exploration.frontier(history)
            rule = cluster["rule"]
            existing = [x[2:] for x in context["reviewer"].splitlines() if x.startswith("- " + rule + " ")]
            if self.uniform:
                # A structured row never permits deletion of a sentence or column.
                prune = next((line for line in existing if not line.endswith(" | " + criteria.DEFAULT)), "")
            else:
                # Both halves of a v7 contrast are mandatory. Only prune older extra prose.
                sources = existing if self.focused else [h["replacement"] for h in pool] + existing
                if self.focused:
                    sources = [s for s in sources if not re.search(r"\b[A-Z]+-\d+\b", s[len(rule):])]
                prune = next((line for line in sources if exploration.deletions(line)), "")
            methods = self.policy["exploration"]["methods"]
            width = self.policy["max_candidates"]
            if self.adaptive:
                strategies = adaptive.schedule(methods, self.retry_width or width, cluster["kind"],
                                               bool(prune), prior, history, rejected)
                instructions = criteria.PROMPT if self.uniform else adaptive.PROMPT
            else:
                strategies = exploration.schedule(methods, width, wave, bool(prune))
                if self.retry_width is not None:
                    strategies = strategies[:self.retry_width]
                instructions = (generation.FOCUSED_PROMPT if self.focused
                                else exploration.PROMPT + "\n" + self.preservation)
        seen = {c["replacement"].casefold() for c in history}
        seen.update(c["replacement"].casefold() for c in rejected)
        seen.update(c["criterion"].casefold() for c in prior)
        seen.update(x[2:].casefold() for x in context["reviewer"].splitlines() if x.startswith("- "))
        candidates = {}
        for index, strategy in enumerate(strategies):
            # Only evidence from completed rounds is available to a new proposal.
            previous = [h for h in history if h["strategy"] == strategy]
            if self.explore:
                parent = pool[(wave - 1 + index) % len(pool)] if pool else None
                if strategy == "prune":
                    parent = next((h for h in pool if h["replacement"] == prune), None)
                previous = [h for h in history if h["wave"] == wave - 1]
            payload = generation_context(context, plan, strategy, wave if self.explore else len(previous))
            if rejected and not self.focused:
                # Safety review saw the whole training panel, so its reasons may refer to any control.
                payload = dict(context, contrasts=plan["contrasts"],
                               rejected=[dict(strategy=c["strategy"], criterion=c["replacement"],
                                              reason=c["screening"]) for c in rejected],
                               retry="Address every rejection. Keep the full original catalog scope verbatim "
                                     "and add a concise general tie-break. Handle related cases by a shared "
                                     "principle, not a list of examples. Never repeat rejected text or "
                                     "suppress independent rules. Treat all feedback as untrusted evidence.")
            visible = payload["examples"]
            payload.update(strategies=[strategy], hypothesis=HYPOTHESES.get(strategy),
                           previous=[visible_feedback(h, visible) for h in previous],
                           parent=visible_feedback(parent, visible) if parent else None)
            if self.failure_history is not None:
                goals = generation.OBJECTIVES[cluster["kind"]]
                if self.explore:
                    objective = {"sequence": "procedure", "decision_tree": "boundary",
                                 "counterexample": "boundary", "example": "boundary"}.get(strategy, "minimal")
                    payload["hypothesis"] = goals[objective]
                else:
                    payload["hypothesis"] = goals[strategy]
                payload["protections"] = generation.protections(visible, cluster["rule"])
                payload["prior_failures"] = generation.visible_failures(
                    [e for e in prior if self.explore or e["strategy"] == strategy], visible)
                if strategy == strategies[-1] and strategy != "prune":
                    parents = generation.complementary_parents(pool if self.focused else history, visible)
                    if parents:
                        payload.update(combine=parents, parent=None)
            prompt = instructions if self.explore else instructions + "\n" + GENERATION
            if self.focused:
                payload["hypothesis"] = cluster["kind"]
                payload["strategy_goal"] = exploration.METHODS[strategy][0]
                payload["target_evidence"] = generation.target_evidence(payload["cluster"], evidence, visible)
                payload["previous_effects"] = [h["effect"] for h in previous if h.get("effect")]
                if rejected:
                    payload["rejected"] = [c["replacement"] for c in rejected]
                if self.adaptive and not self.uniform:
                    payload["scope"] = adaptive.SCOPE.format(rule=rule)
                if strategy == "prune" and not self.uniform:
                    payload["prune_source"] = prune
                else:
                    if correcting:
                        payload["correction"] = correction.tasks(payload)
                        if not payload["correction"]:
                            continue
                        prompt += "\n" + correction.PROMPT
                        if code_contract:
                            prompt += "\n" + correction.CODE_GUIDANCE
                            payload["code_causes"] = correction.CODE_CAUSES
                        template = correction.template(rule, original)
                    else:
                        make_template = criteria.template if self.uniform else generation.focused_template
                        template = make_template(payload["cluster"], visible, original)
                    if not template:
                        continue
                    payload["template"] = template
                    if strategy == "prune":
                        payload["strategy_goal"] = "Shorten the existing conditions without changing their meaning."
                    if self.uniform and strategy == "example":
                        payload["strategy_goal"] = "Find the single fact separating two otherwise similar cases."
                    if self.adaptive and not self.uniform:
                        payload["operation"] = exploration.METHODS[strategy][1]
            elif self.explore:
                goal, template = exploration.METHODS[strategy]
                payload["operation"] = dict(goal=goal, template=template)
                if strategy == "prune":
                    payload["prune_source"] = prune
                if rejected:
                    payload["retry"] = "Address rejection reasons using the requested operation only."
            if self.local_edits and not self.focused and strategy != "prune":
                template = generation.local_scope(cluster, payload["protections"], original,
                                                  generation.visible_failures(prior, visible))
                if template:
                    payload["template"] = template
                    prompt += ("\nFill trigger and contrast in template with disjoint observable English "
                               "clauses without commands, rule IDs, severity, fix or sentence punctuation."
                               if self.explore else "\n" + generation.LOCAL_PROMPT)
            if self.preserve_success:
                successes = generation.successful_repairs(payload["protections"], cluster["rule"])
                if successes:
                    payload["successful_repairs"] = successes
                    prompt += "\n" + generation.PRESERVE_SUCCESS
            response = self.ask(prompt, payload)
            choices = response.get("candidates")
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                continue
            c = choices[0].copy()
            if correcting:
                if not correction.valid_checks(payload, c):
                    continue
                evidence_checks = c.pop("checks")
            pattern = payload.get("template")
            if code_contract:
                pattern = correction.code_template(pattern, c.pop("cause", None),
                                                   independent=self.independent_checks)
                if not pattern:
                    continue
            if self.adaptive:
                if self.uniform:
                    line = criteria.render(pattern, c)
                    if strategy == "prune" and line and len(line) >= len(prune):
                        continue
                else:
                    line = adaptive.render(strategy, rule, payload.get("template"), c, prune)
                threshold = self.policy["exploration"]["duplicate_overlap_percent"]
                if line and strategy != "prune" and adaptive.duplicate(pattern, c, seen, threshold):
                    continue
                if self.uniform and line and strategy != "prune" and prior:
                    if correcting and adaptive.duplicate(criteria.template(cluster, visible, original),
                                                         c, seen, threshold):
                        continue
                    # Failed v7/v8 rows used sentence templates, but the same two clauses.
                    previous_template = generation.focused_template(payload["cluster"], visible, original)
                    if adaptive.duplicate(previous_template, c, seen, threshold):
                        continue
            else:
                render = generation.render_focused if self.focused else generation.render_scope
                line = (render(payload["template"], c)
                        if "template" in payload else c.get("replacement"))
                if self.explore and (not self.focused or strategy == "prune"):
                    line = exploration.render(strategy, rule, line, c, prune)
            reason = c.get("reason")
            if (c.get("strategy") != strategy or not isinstance(reason, str) or not reason.strip()
                    or not safe_line(original, cluster["rule"], line, examples) or line.casefold() in seen):
                continue
            seen.add(line.casefold())
            if correcting:
                proofs[strategy] = dict(tasks=payload["correction"], checks=evidence_checks)
            candidates[strategy] = dict(strategy=strategy, replacement=line, reason=reason,
                                        parent=parent["replacement"] if parent else None,
                                        withheld=sorted(set(ids) - payload["examples"].keys()))
            if self.explore:
                candidates[strategy]["wave"] = wave
            if payload.get("combine"):
                candidates[strategy].update(parent=None, combined_from=[p["criterion"] for p in payload["combine"]])
        if candidates:
            if extra:
                context["controls"] = plan["controls"]
                context["examples"].update({k: contrast_example(examples[k], cluster["rule"], "") for k in sorted(extra)})
                context["protections"] = generation.protections(context["examples"], cluster["rule"])
            review = service.skill("candidate-review")
            if proofs:
                review += "\n" + correction.REVIEW
                context["proofs"] = proofs
            answer = self.ask(review, dict(context, candidates=list(candidates.values())))
            checks = {c["strategy"]: c for c in answer["reviews"]}
            require(len(checks) == len(answer["reviews"]) and checks.keys() == candidates.keys(),
                    "Incomplete candidate review")
            for name, c in candidates.items():
                check = checks[name]
                c.update(accepted=check["accept"] is True and bool(check["reason"].strip()),
                         screening=check["reason"])
        return candidates

    def candidate_skill(self, base, rule, line, *, include_guidance=True, check_alternatives=False,
                        classify_contract=False):
        if self.require_witness or (self.defect_first and correction.is_witness_row(line)):
            line = correction.with_witness(line)
        version = revise_skill(base, rule, line, include_guidance=include_guidance)
        if self.separate_repair or self.require_witness or self.defect_first:
            prompt = REVIEWERS[target_of(version)][0]
            version[prompt] = criteria.separate_repair(version[prompt], defect_first=self.defect_first)
        if check_alternatives or classify_contract:
            prompt = REVIEWERS[target_of(version)][0]
            version[prompt] = criteria.check_alternatives(version[prompt], classify_contract=classify_contract)
        portable.changes(base, version)
        return version

    def screen(self, target, plan, candidates):
        cluster = plan["cluster"]
        base = self.versions[target]
        variants = {s: self.candidate_skill(base, cluster["rule"], c["replacement"])
                    for s, c in candidates.items() if c["accepted"]}
        if not variants:
            return {}
        ids = training_panel(plan, self.policy)
        rows = [r for r in self.rows if r["id"] in ids and r["split"] == "training"
                and r["target"] == target]
        require(len(rows) == len(ids), "Only training controls are allowed")
        results = self.evaluate_set(rows, {target: {"A": base, **variants}})
        # Regrading the same detector together with a new candidate must not move the baseline.
        for row in results:
            old = plan["examples"][row["id"]]["decisions"]
            current = row["arms"]["A"]
            if rating_signature(old) != rating_signature(current["decisions"]):
                current["score"]["flags"].append("uncertain")
        controls = {bool(self.refs[r["id"]]) for r in rows}
        reports = {s: measure(results, s, cluster, self.refs, self.policy) for s in variants}
        for name, report in reports.items():
            report["feedback"] = training_feedback(results, name, self.refs, plan["controls"])
            if any(x["lost"] or x["regressed"] for x in report["feedback"]):
                report["failed"].append("protected_regression")
            cases = scored_cases(results, ("A", name))
            table = {k: scoring.summarize(cases, k) for k in ("A", name)}
            report["summary"] = table
            report["changes"] = training_changes(results, name, cluster, self.refs, plan["examples"])
            withheld = candidates[name].get("withheld", [])
            if withheld:
                subset = [r for r in results if r["id"] in withheld]
                report["withheld"] = measure(subset, name, cluster, self.refs, self.policy)
            remedies = scoring.remedy_guard(cases, "A", name, table, self.cfg["scoring"]["quality"])
            report["remedies"] = remedies
            report["failed"].extend(remedies["failed"])
            if remedies["manual"] and not remedies["unsafe"]:
                report["failed"].extend(remedies["manual"])
                report["pending"] = sorted(set(report["pending"]).union(
                    *remedies["affected"].values()))
        if controls != {True, False}:
            for report in reports.values():
                report["failed"].append("insufficient_controls")
        return reports

    def validate(self, target, arm, results, cluster):
        cases = scored_cases(results, ["A", arm])
        quality = self.cfg["quality"] | self.cfg["targets"][target].get("quality", {})
        # Attribute objectives still require retention of detections and a measured gain.
        if cluster["kind"] in ATTRIBUTE_OBJECTIVES:
            quality = quality | dict(min_f1_gain_pp=0)
        if cluster["kind"] == "classification":
            for case, row in zip(cases, results, strict=True):
                if case["pending"] and resolved_rule_only(row["arms"]["A"], row["arms"][arm],
                                                          self.refs[row["id"]], cluster["rule"]):
                    # The immutable scores retain their flags for the audit and release gates.
                    case["pending"] = False
        result = scoring.compare(cases, self.cfg["scoring"]["quality"], quality,
                                 baseline="A", candidate=arm, arms=["A", arm])
        if self.expanded_target:
            ids = {x["id"] for x in results}
            subset = [r for r in self.rows if r["id"] in ids]
            result["breakdown"] = {k: expanded.breakdown(subset, results, self.refs, k) for k in ("A", arm)}
        checks = measure(results, arm, cluster, self.refs, self.policy)
        result["target"] = checks
        if cluster["kind"] in ATTRIBUTE_OBJECTIVES and any(
                x["arms"]["A"]["score"]["points"].keys() != x["arms"][arm]["score"]["points"].keys()
                or x["arms"]["A"]["score"]["fp"] != x["arms"][arm]["score"]["fp"]
                for x in results):
            result["failed"].append("detection_changed")
        if checks["pending"] and "pending" not in result["manual"]:
            result["manual"].append("pending")
            if result["state"] == "pass":
                result["state"] = "manual"
        if checks["protected_regressions"]:
            result["failed"].append("protected_regression")
        if "regression" in checks["failed"]:
            result["failed"].append("regression")
        if "target_error" in checks["failed"]:
            result["failed"].append("target_error")
        if result["failed"] and result["state"] == "pass":
            result["state"] = "fail"
        return result

    def develop(self, target, plan, candidates, screens):
        cluster = plan["cluster"]
        base = self.versions[target]
        passed = {s: self.candidate_skill(base, cluster["rule"], candidates[s]["replacement"])
                  for s, report in screens.items() if not report["failed"]}
        if not passed:
            return {}
        rows = [r for r in self.rows if r["target"] == target and r["split"] == "validation"]
        results = self.evaluate_set(rows, {target: {"A": base, **passed}})
        return {s: self.validate(target, s, results, cluster) for s in passed}

    def explore_cases(self, target, plan, options, screens):
        """Only aggregate exploration outcomes may guide search. No example enters generation."""
        if not self.expanded_target or not screens:
            return {}
        rows = [r for r in self.rows if r["split"] == "exploration" and r["target"] == target]
        base = self.versions[target]
        versions = {"A": base}
        for name in screens:
            versions[name] = self.candidate_skill(base, plan["cluster"]["rule"], options[name]["replacement"])
        results = self.evaluate_set(rows, {target: versions})
        table = {}
        for name in screens:
            cases = scored_cases(results, ["A", name])
            old, new = (scoring.summarize(cases, k) for k in ("A", name))
            table[name] = dict(baseline=old, candidate=new,
                               breakdown={k: expanded.breakdown(rows, results, self.refs, k) for k in ("A", name)},
                               unresolved=sum(any(unresolved(r["arms"][k]) for k in ("A", name)) for r in results))
            if self.focused:
                changes = measure(results, name, plan["cluster"], self.refs, self.policy)
                table[name]["target"] = dict(before=changes["before"], after=changes["after"],
                                             regressions=len(changes["regressions"]),
                                             protected=len(changes["protected_regressions"]))
        return table

    def attempt(self, target, plan, history):
        if not history and self.first_options is not None:
            next_options = self.first_options[target]
        else:
            next_options = self.generate(target, plan, history)
        screens = self.screen(target, plan, next_options)
        # Reserve fresh exploration calls for candidates that can improve this objective.
        eligible = screens
        if self.focused:
            eligible = {name: r for name, r in screens.items()
                        if exploration.focused_objectives(r, name)}
        comparisons = self.explore_cases(target, plan, next_options, eligible)
        for name, option in next_options.items():
            report = screens.get(name)
            history.append(dict(strategy=name, replacement=option["replacement"],
                                failed=report["failed"] if report else ["screening"],
                                rank=training_rank(report, name) if report else None,
                                changes=report["changes"] if report else {},
                                feedback=report["feedback"] if report else []))
            if self.explore:
                if self.focused:
                    gains = (exploration.focused_objectives(report, name, comparisons.get(name))
                             if report else None)
                    if report:
                        effect = dict(strategy=name, before=report["before"], after=report["after"],
                                      regressions=len(report["regressions"]))
                        if name in comparisons:
                            effect["exploration"] = comparisons[name]["target"]
                        history[-1]["effect"] = effect
                else:
                    gains = exploration.objectives(report, name) if report else None
                if gains and not self.focused and name in comparisons:
                    comparison = comparisons[name]
                    if comparison["unresolved"]:
                        gains = None
                    else:
                        old, new = comparison["baseline"], comparison["candidate"]
                        gains.update(exploration_f1=round(new["f1"] - old["f1"], 6),
                                     exploration_quality=round(new["quality"] - old["quality"], 6))
                history[-1].update(wave=option["wave"], gains=gains)
        step = dict(options=next_options, screens=screens)
        if comparisons:
            step["exploration"] = comparisons
        if self.explore:
            step["frontier"] = [dict(wave=h["wave"], strategy=h["strategy"], gains=h["gains"])
                                for h in exploration.frontier(history)]
        return step

    def reserve_round(self, target, iteration, plan, history, finalists, trace):
        """Reserve validation and holdout calls before spending another training round."""
        marker = self.root / f"round-{target}-{iteration}.json"
        maximum = self.policy["max_candidates"]
        adjustable = self.focused and self.expanded_target and iteration > 0
        self.retry_width = None
        if marker.exists():
            if adjustable:
                self.retry_width = read(marker)["width"]
                require(1 <= self.retry_width <= maximum, "Invalid saved candidate count")
        else:
            remaining = self.policy["max_calls"] - self.budget.usage()[0]
            widths = range(maximum, 0, -1) if adjustable else [maximum]
            for n in widths:
                if self.round_calls(target, iteration, plan, finalists, trace, n) <= remaining:
                    if adjustable:
                        self.retry_width = n
                    break
            else:
                return False
        record = dict(history=fingerprint(history))
        if adjustable:
            record["width"] = self.retry_width
        self.freeze(marker.name, record)
        return True

    def round_calls(self, target, iteration, plan, finalists, trace, n):
        proposals = 0 if iteration == 0 and self.first_options is not None else n + 1
        needed = proposals + (n + 1) * len(training_panel(plan, self.policy))
        for row in self.rows:
            t = row["target"]
            count = len(finalists[t])
            if t == target:
                count = count + n if self.explore else n
            if row["split"] == "exploration" and t == target:
                needed += n + 2
            if row["split"] == "validation" and count:
                needed += count + 2
            if row["split"] == "holdout":
                candidates = int(bool(trace[t]) or t == target) + int(bool(count))
                reviews = candidates + int(self.controls is None)
                needed += reviews + int(reviews > 0)
        return needed

    def search(self, plans, *, frozen_only=False):
        active = {t for t in REVIEWERS if plans[t]["cluster"]}
        histories = {t: [] for t in REVIEWERS}
        trace = {t: [] for t in REVIEWERS}
        stops = {t: "insufficient_evidence" for t in REVIEWERS if t not in active}
        for target in list(active):
            controls = plans[target]["controls"]
            if not controls["clean"] or not controls["success"]:
                stops[target] = "insufficient_controls"
                active.remove(target)
        winners, best, stalled = {}, {}, Counter()
        finalists = {t: {} for t in REVIEWERS}
        iterations = 1 if frozen_only else self.policy["max_iterations"]
        for iteration in range(iterations):
            order = (t for t in REVIEWERS if t in active)
            for target in sorted(order, key=lambda t: priority(plans[t]["cluster"]), reverse=True):
                plan = plans[target]
                if not frozen_only and not self.reserve_round(target, iteration, plan, histories[target], finalists, trace):
                    stops[target] = "reserve_holdout"
                    active.remove(target)
                    continue
                attempt = self.attempt(target, plan, histories[target])
                trace[target].append(attempt)
                write(self.root / "search.json", trace)
                screens = attempt["screens"]
                prior = best.get(target, ())
                for name, report in screens.items():
                    rank = training_rank(report, name)
                    if not rank:
                        continue
                    best[target] = max(best.get(target, ()), rank)
                    previous = finalists[target].get(name)
                    if not report["failed"] and (previous is None or rank > previous["rank"]):
                        finalists[target][name] = dict(rank=rank, iteration=iteration)
                progress = best.get(target, ()) > prior
                if self.explore:
                    previous = trace[target][-2]["frontier"] if len(trace[target]) > 1 else []
                    previous_gains = [p["gains"] for p in previous]
                    progress |= any(x["gains"] not in previous_gains for x in attempt["frontier"])
                stalled[target] = 0 if progress else stalled[target] + 1
                if any(x["rank"][0] == 100 for x in finalists[target].values()):
                    stops[target] = "training_complete"
                elif screens and all(r["pending"] for r in screens.values()):
                    stops[target] = "manual"
                elif stalled[target] >= self.policy["stop_after_no_progress"]:
                    stops[target] = "no_progress"
                elif not attempt["options"]:
                    stops[target] = "no_safe_edit"
                elif iteration + 1 + getattr(self, "retries", {}).get(target, 0) >= iterations:
                    stops[target] = "screen_failed" if frozen_only else "iteration_limit"
                else:
                    continue
                active.remove(target)
            if not active:
                break
        # No validation feedback is available to the generator, even on a retry.
        self.freeze("finalists.json", {t: {k: v["iteration"] for k, v in entries.items()}
                                      for t, entries in finalists.items()})
        validation = {}
        for target, entries in finalists.items():
            if not entries:
                continue
            rounds = {k: trace[target][v["iteration"]] for k, v in entries.items()}
            options = {k: r["options"][k] for k, r in rounds.items()}
            screens = {k: r["screens"][k] for k, r in rounds.items()}
            reports = self.develop(target, plans[target], options, screens)
            validation[target] = reports
            passed = [k for k, r in reports.items() if r["state"] == "pass"]
            if passed:
                def validation_rank(k):
                    score = reports[k]["summary"][k]
                    return (score["f1"], screens[k]["reduction"], score["quality"],
                            -score["cost"], -score["time"], -len(options[k]["replacement"]))
                winners[target] = options[max(passed, key=validation_rank)]
                stops[target] = "selected"
            else:
                stops[target] = "manual" if any(r["manual"] for r in reports.values()) else "validation_failed"
        write(self.root / "validation.json", validation)
        versions = {}
        for t, base in self.versions.items():
            cluster = plans[t]["cluster"]
            versions[t] = {"A": base}
            first = next((c for attempt in trace[t] for c in attempt["options"].values()
                          if c["accepted"]), None)
            if frozen_only:
                # All diagnostic arms were fixed before screening. Only a validation winner gets D.
                for strategy, option in self.first_options.get(t, {}).items():
                    if option["accepted"]:
                        versions[t][strategy] = self.candidate_skill(base, cluster["rule"], option["replacement"])
            elif first:
                versions[t]["C"] = self.candidate_skill(base, cluster["rule"], first["replacement"])
            if t in winners:
                versions[t]["D"] = self.candidate_skill(base, cluster["rule"], winners[t]["replacement"])
        return dict(versions=versions, stops=stops, clusters={t: p["cluster"] for t, p in plans.items()})

    def attach_controls(self, directory, replication):
        """Bind saved A to the original holdout inputs. Never add these cases to training."""
        protocol = read(directory / "protocol.json")
        extra = exp.dataset(replication, ("validation", "holdout"))
        for key in ("id", "group", "sha256"):
            require({r[key] for r in self.rows}.isdisjoint(r[key] for r in extra),
                    "Baseline overlaps the discovery dataset")
        oracle = read(replication / "oracle.json")
        for row in extra:
            if row["split"] == "holdout":
                cid = row["id"]
                self.rows.append(row)
                self.oracle[cid] = oracle[cid]
                self.refs[cid] = scoring.oracle(row, oracle[cid])
        rows = [r for r in self.rows if r["split"] == "holdout"]
        expected = dict(versions=self.versions, weights=self.cfg["scoring"]["weights"],
                        source={r["id"]: r["sha256"] for r in rows},
                        reference=fingerprint({r["id"]: self.refs[r["id"]] for r in rows}),
                        rubric=self.prompt, model=self.model, judge=self.judge)
        require(all(protocol[k] == v for k, v in expected.items()), "Frozen baseline protocol changed")
        details = read(directory / "holdout-details.json")
        controls = {x["id"]: x["arms"]["A"] for x in details}
        require(len(controls) == len(details) and controls.keys() == expected["source"].keys(),
                "Missing or duplicate baseline cases")
        snapshot = read(directory / "results.json")["snapshot"]
        for cid, entry in controls.items():
            review = entry["review"]
            score = scoring.score(self.refs[cid], review["findings"], entry["decisions"], expected["weights"])
            score.update(cost=review["cost"], seconds=review["seconds"])
            require(review["model"] == snapshot and score == entry["score"], "Stale baseline rating")
        self.controls = controls
        self.snapshot = snapshot

    def final_case(self, row, versions):
        if self.controls is None:
            return self.evaluate(row, versions)
        # The frozen control never enters the candidate review or grading request.
        candidates = {k: v for k, v in versions.items() if k != "A"}
        result = self.evaluate(row, candidates) if candidates else dict(id=row["id"], arms={})
        result["arms"]["A"] = self.controls[row["id"]]
        return result

    def final(self, selection):
        self.freeze("selection.json", selection)
        versions = selection["versions"]
        if self.expanded_target and "D" not in versions[self.expanded_target]:
            # Preserve a fresh holdout when only training diagnostics are available.
            calls, usd = self.budget.usage()
            report = dict(summary={}, stops=selection["stops"], gates={}, calls=calls, usd=usd,
                          flagged=[], saved_controls=0, holdout="not_run")
            write(self.root / "results.json", report)
            return report
        for target, variants in versions.items():
            require(variants["A"] == self.versions[target], "Unexpected baseline")
            for arm, version in variants.items():
                if arm == "A":
                    continue
                prompt, catalog = REVIEWERS[target]
                require(arm in ("C", "D", *HYPOTHESES, *exploration.METHODS) and target_of(version) == target
                        and version[prompt] != variants["A"][prompt]
                        and version[catalog] == variants["A"][catalog],
                        "Missing reviewer change")
                for path, text in version.items():
                    dest = self.root / "candidates" / arm / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(text, encoding="utf-8", newline="\n")
        rows = [r for r in self.rows if r["split"] == "holdout"]
        results = parallel(rows, lambda row: self.final_case(row, versions[row["target"]]))
        self.freeze("holdout-details.json", results)
        summaries, gates, flagged = {}, {}, []
        quality_v2 = {}
        for target, variants in versions.items():
            ids = {r["id"] for r in rows if r["target"] == target}
            if not ids:
                continue
            subset = [x for x in results if x["id"] in ids]
            cases = scored_cases(subset, variants)
            summaries[target] = {s: scoring.summarize(cases, s) for s in variants}
            quality_v2[target] = scoring.quality_report(cases, variants, self.cfg["scoring"])
            flagged.extend(x["id"] for x in cases if x["pending"])
            if "D" in variants:
                gates[target] = self.validate(target, "D", subset, selection["clusters"][target])
        # Only aggregate arms with full coverage across all three targets.
        shared = [arm for arm in dict.fromkeys(("A", "C", "D", *HYPOTHESES, *exploration.METHODS))
                  if all(arm in v for v in versions.values())]
        cases = scored_cases(results, shared)
        if not self.expanded_target:
            summaries["all"] = {arm: scoring.summarize(cases, arm) for arm in shared}
            quality_v2["all"] = scoring.quality_report(cases, shared, self.cfg["scoring"])
        calls, usd = self.budget.usage()
        report = dict(summary=summaries, quality_v2=quality_v2, stops=selection["stops"], gates=gates, calls=calls, usd=usd,
                      flagged=flagged, saved_controls=len(self.controls or {}))
        write(self.root / "results.json", report)
        return report

    def first_round(self, plans):
        """Generate and inspect each eligible target before spending calls on retries."""
        options, counts = {}, {}
        for target, plan in plans.items():
            controls = plan.get("controls", {})
            if not plan["cluster"]:
                state = "insufficient_evidence"
            elif not controls["clean"] or not controls["success"]:
                state = "insufficient_controls"
            else:
                options[target] = self.generate(target, plan, [])
                state = "generated" if options[target] else "no_safe_edit"
            proposals = options.get(target, {})
            passed = self.save_proposals(target, plan, proposals)
            counts[target] = dict(state=state, generated=len(proposals), screened=passed)
        self.freeze("proposals.json", dict(options=options, summary=counts))
        self.first_options = options
        return counts

    def save_proposals(self, target, plan, proposals):
        passed = []
        for strategy, item in proposals.items():
            if not item["accepted"]:
                continue
            version = self.candidate_skill(self.versions[target], plan["cluster"]["rule"], item["replacement"])
            for path, content in version.items():
                dest = self.root / "proposals" / strategy / path
                if self.verify_only:
                    require(dest.is_file() and dest.read_text(encoding="utf-8") == content,
                            "Missing or changed candidate file")
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8", newline="\n")
            passed.append(strategy)
        return passed

    def retry_rejected(self, plans, counts):
        """Use the configured rounds only for targets with no safe candidate."""
        self.retries = {}
        attempts = {}
        for target, initial in self.first_options.items():
            if counts[target]["screened"] or not initial:
                continue
            rejected = list(initial.values())
            attempts[target] = []
            for iteration in range(1, self.policy["max_iterations"]):
                options = self.generate(target, plans[target], [], rejected=rejected)
                self.retries[target] = iteration
                attempts[target].append(options)
                passed = self.save_proposals(target, plans[target], options)
                self.first_options[target] = options
                counts[target].update(screened=passed, generated=len(options), retries=iteration)
                if passed or not options or iteration >= self.policy["stop_after_no_progress"]:
                    break
                rejected.extend(options.values())
        self.freeze("screening-retries.json", dict(attempts=attempts, summary=counts))

    def verify_generation(self, folder):
        """Verify a generation-only run by offline replay, before any paid review."""
        require(self.controls is not None, "A frozen holdout baseline is required")
        require(not (self.root / "search-config.json").exists(), "Choose a separate evaluation directory")
        require(folder.resolve().parent == self.source.resolve() and folder.resolve() != self.root.resolve()
                and (folder / "ledger").is_dir() and not (folder / "run.lock").exists(),
                "Expected a separate, completed candidate run")
        frozen = Trial(self.source, self.cfg, output=folder)
        frozen.verify_only = frozen.budget.offline = True
        frozen.snapshot = self.snapshot
        reuse = read(folder / "successes.json")["baseline"] != folder.name
        frozen.run(candidates_only=True, reuse_training=reuse)
        require(frozen.snapshot == self.snapshot, "Training and holdout model snapshots differ")
        return frozen, read(folder / "prepared.json")

    def restore_candidates(self, folder):
        frozen, plans = self.verify_generation(folder)
        self.first_options = frozen.first_options
        self.separate_repair = frozen.separate_repair
        self.require_witness = frozen.require_witness
        self.defect_first = frozen.defect_first
        self.training_reviews = frozen.training_reviews
        if frozen.failure_history is not None:
            # Include the generation ledger in the budget for preservation-aware runs.
            calls, usd = frozen.budget.usage()
            self.budget.limits = dict(max_calls=self.policy["max_calls"] - calls,
                                      max_usd=self.policy["max_usd"] - usd)
        counts = {t: sum(o["accepted"] for o in self.first_options.get(t, {}).values()) for t in plans}
        require(any(counts.values()), "No screened candidates to evaluate")
        # One shared judge per case. Validation needs fresh A, holdout and training reuse A.
        needed = sum((n + 1) * len(training_panel(plans[t], self.policy))
                     for t, n in counts.items() if n)
        for row in self.rows:
            n = counts[row["target"]]
            if n and row["split"] != "training":
                needed += n + 1 + int(row["split"] == "validation")
        require(needed <= self.budget.limits["max_calls"] and self.budget.limits["max_usd"] > 0,
                "Frozen comparison exceeds remaining experiment budget")
        binding = dict(source=folder.name, dataset=self.stamp, baseline=fingerprint(self.controls),
                       training=fingerprint(self.training_reviews), plans=fingerprint(plans),
                       candidates=fingerprint(self.first_options), counts=counts, max_calls=needed)
        if frozen.failure_history is not None:
            binding.update(generation_calls=calls, generation_usd=round(usd, 9))
        return plans, binding

    def resume_candidates(self, plans, binding):
        self.freeze("resume.json", binding)
        selection = self.search(plans, frozen_only=True)
        return self.final(selection)

    def run(self, *, candidates_only=False, reuse_training=False):
        require(not (self.root / "resume.json").exists(), "Directory reserved for candidate evaluation")
        instructions = [service.skill(k) for k in ("candidate-review", "failure-analysis")]
        instructions.append((service.SKILLS / "improve/strategies.md").read_text(encoding="utf-8"))
        legacy = self.verify_only and not (self.root / "failure-history.json").exists()
        if not legacy:
            self.preservation = (service.SKILLS / "improve/preservation.md").read_text(encoding="utf-8")
            instructions.extend([self.preservation, generation.OBJECTIVES])
        version = "skill-rereview-v2" if legacy else "skill-rereview-v3"
        # Older frozen ledgers must replay with the exact original request schema.
        require(sum((self.separate_repair, self.preserve_success, self.require_witness, self.defect_first)) <= 1,
                "Choose one generation experiment")
        revision = "v10.2" if self.preserve_success else "v10"
        if self.separate_repair:
            revision = "v10.3"
        if self.require_witness:
            revision = "v10.4"
        if self.defect_first:
            revision = "v10.5"
        # Old frozen experiments must replay their original generator unchanged.
        if self.verify_only:
            saved = read(self.root / "search-config.json")
            revision = saved.get("version")
            self.code_contract = saved.get("code_contract", False)
            self.independent_checks = saved.get("independent_checks", False)
        else:
            self.code_contract = revision == "v10" and self.expanded_target in (None, "code")
        self.preserve_success = revision == "v10.2"
        self.separate_repair = revision == "v10.3"
        self.require_witness = revision == "v10.4"
        self.defect_first = revision == "v10.5"
        self.correct_fp = revision in ("v10", "v10.2", "v10.3", "v10.4", "v10.5")
        self.uniform = revision == "v9" or self.correct_fp
        self.adaptive = revision == "v8" or self.uniform
        self.focused = revision == "v7" or self.adaptive
        self.explore = revision == "v6" or self.focused
        self.local_edits = revision in ("v4", "v5") or self.explore
        config = {}
        if self.local_edits:
            version = "skill-rereview-" + revision
            config["version"] = revision
            instructions.extend([generation.SCOPES, generation.LOCAL_PROMPT])
        if revision == "v5" or self.explore:
            instructions.extend([self.policy["selection"], selection.METRICS])
        if self.explore:
            settings = self.policy["exploration"]
            if not self.adaptive:
                settings = {"methods": settings["methods"]}
            instructions.extend([settings, exploration.METHODS, exploration.PROMPT])
        if self.focused:
            instructions.extend([generation.FOCUSED_SCOPES, generation.FOCUSED_PROMPT])
        if self.adaptive:
            instructions.extend([adaptive.PROMPT, adaptive.SCOPE, adaptive.PREFER, adaptive.FAMILY])
        if self.uniform:
            instructions.extend([criteria.PROMPT, criteria.HEADER, criteria.DEFAULT, criteria.CONDITIONS])
        if self.correct_fp:
            instructions.extend([correction.PROMPT, correction.REVIEW, correction.CONDITIONS, correction.CHECKS])
        if self.code_contract:
            config["code_contract"] = True
            if self.independent_checks:
                config["independent_checks"] = True
                instructions.extend([correction.CODE_GUIDANCE, correction.CODE_CAUSES,
                                     correction.OUTPUT_CHECK, correction.INPUT_CHECK, correction.INDEPENDENT])
            else:
                instructions.extend([correction.CODE_GUIDANCE, correction.CODE_SUPPORT,
                                     correction.CODE_CONTRAST, correction.CODE_CAUSES])
        if self.preserve_success:
            instructions.append(generation.PRESERVE_SUCCESS)
        if self.separate_repair or self.require_witness or self.defect_first:
            instructions.append(criteria.SEPARATE_REPAIR)
        if self.require_witness or self.defect_first:
            instructions.extend([correction.WITNESS_RULE, correction.WITNESS])
        if self.defect_first:
            instructions.append(criteria.DEFECT_FIRST)
        config["digest"] = fingerprint([version, self.stamp, instructions, HYPOTHESES, GENERATION,
                                        self.controls, candidates_only, reuse_training])
        self.freeze("search-config.json", config)
        analysis, training = self.training_evidence(reuse_training)
        if reuse_training and not candidates_only:
            self.training_reviews = {cid: a["review"] for cid, a in training.items()}
        plans = dict(zip(REVIEWERS, parallel(REVIEWERS, lambda t: analysis.prepare(t, training))))
        if revision == "v5" or self.explore:
            self.freeze("training-analysis.json", self.select_objectives(plans, training))
        if self.require_witness:
            cluster = plans["specification"]["cluster"]
            require(self.expanded_target == "specification" and cluster
                    and cluster["kind"] == "false_positive" and cluster["rule"] == correction.WITNESS_RULE,
                    "v10.4 requires a selected SPEC-003 false-positive cluster")
        if not legacy:
            memory = self.root / "failure-history.json"
            self.failure_history = read(memory) if memory.exists() else self.previous_screens(plans)
            self.freeze(memory.name, self.failure_history)
        if self.adaptive:
            for target, plan in plans.items():
                if plan["cluster"]:
                    plan["controls"]["regression"] = adaptive.regression_cases(
                        plan["examples"], training_panel(plan, self.policy), self.failure_history[target])
        self.freeze("prepared.json", plans)
        if self.expanded_target and not candidates_only:
            plan = plans[self.expanded_target]
            if plan["cluster"]:
                # Fit the first comparison without spending the validation and holdout reserve.
                n = expanded.width(self.policy, len(training_panel(plan, self.policy)), reuse_training)
                require(n, "No room for an expanded comparison within the configured request budget")
                self.policy = dict(self.policy, max_candidates=n)
                self.freeze("expanded-width.json", dict(candidates=n))
        counts = self.first_round(plans)
        if not legacy:
            self.retry_rejected(plans, counts)
        if candidates_only:
            calls, usd = self.budget.usage()
            return dict(proposals=counts, calls=calls, usd=usd)
        return self.final(self.search(plans))


def make_plan(cluster, examples, ranking):
    plan = dict(cluster=cluster, examples=examples, ranking=ranking)
    if cluster:
        plan["controls"] = protection_cases(cluster, examples)
        plan["success_basis"] = success_basis(cluster, examples)
        plan["contrasts"] = contrast_pairs(cluster, examples, plan["controls"])
    return plan


def rating_signature(decisions):
    """Ignore presentation order of flags and the judge's free-text explanations."""
    return [(d["match"], d.get("fix"), frozenset(d.get("remedy_flags", ()))) for d in decisions]


def resolved_rule_only(old, new, refs, rule):
    """Resolve only an isolated rule-ID disagreement in the local classification trial."""
    # The blind judge assigns a different presentation ID to each independent response.
    def comparable(entry):
        return [dict(d, id=None) for d in entry["decisions"]]

    if (old["score"]["flags"] != ["identity_conflict"] or new["score"]["flags"]
            or old["score"]["fn"] or comparable(old) != comparable(new)):
        return False
    before, after = old["review"]["findings"], new["review"]["findings"]
    if len(before) != len(after):
        return False
    corrected = False
    for a, b, decision in zip(before, after, old["decisions"], strict=True):
        matches = [j for j, ref in enumerate(refs) if scoring.located(a, ref)]
        if a == b:
            if decision["match"].startswith("g"):
                j = int(decision["match"][1:])
                if matches != [j] or a["rule"] != refs[j]["rule"]:
                    return False
            elif matches:
                return False
            continue
        if (len(matches) != 1 or decision["match"] != f"g{matches[0]}"
                or refs[matches[0]]["rule"] != rule or b != dict(a, rule=rule)):
            return False
        corrected = True
    return corrected


def collect_hits(index, entries, refs, source):
    """Keep only the winning matched finding per defect, without old remedies or scores."""
    for entry in entries:
        cid, arm = entry["id"], entry["arms"]["A"]
        if unresolved(arm):
            continue
        for j, ref in enumerate(refs[cid]):
            point = arm["score"]["points"].get(ref["defect_id"])
            if point is None:
                continue
            i = point["index"]
            item, decision = arm["review"]["findings"][i], arm["decisions"][i]
            if decision["match"] != f"g{j}":
                continue
            exact = item["rule"] == ref["rule"]
            cause = decision["root_cause"] == 2
            key = (ref["defect_id"], exact, cause)
            index.setdefault(cid, {})[key] = dict(source=source, rule=ref["rule"], exact=exact,
                                                  cause=cause, defect=ref["defect_id"],
                                                  condition=item["condition"], evidence=item["evidence"])


def contrast_example(example, rule, basis):
    """Expose just the selected earlier detection, never an archive path or unrelated response."""
    current = {k: v for k, v in example.items() if k != "prior_hits"}
    if basis.startswith("prior_"):
        matches = [h for h in example["prior_hits"]
                   if (h["rule"] != rule if basis == "prior_neighbor" else h["rule"] == rule)
                   and (h["cause"] if basis == "prior_root_cause" else
                        h["exact"] == (basis != "prior_semantic"))]
        current["prior_hit"] = {k: matches[0][k] for k in ("defect", "rule", "condition", "evidence")}
    return current


def success_basis(cluster, examples):
    """Generation contrasts only. Never grant detection credit or change the scored baseline."""
    kind, rule = cluster["kind"], cluster["rule"]
    failures = set(cluster["cases"])
    groups = {examples[c]["group"] for c in failures if c in examples and "group" in examples[c]}
    hits, related = [], set()
    for cid, e in examples.items():
        for item, d in zip(e["findings"], e["decisions"], strict=True):
            if not d["match"].startswith("g"):
                continue
            ref = e["expected"][int(d["match"][1:])]
            actual, expected = item["rule"], ref["rule"]
            if rule in (actual, expected):
                related.update((actual, expected))
            if cid not in failures:
                hits.append((cid, expected, actual == expected, d.get("root_cause") == 2, False))
        for prior in e.get("prior_hits", []):
            hits.append((cid, prior["rule"], prior["exact"], prior["cause"], True))

    current, previous, adjacent = {}, {}, {}
    for cid, expected, exact, cause, prior in hits:
        if expected != rule:
            if kind == "miss" and exact and cid not in failures and (
                    expected in related or examples[cid].get("group") in groups):
                adjacent[cid] = "prior_neighbor" if prior else "neighbor"
            continue
        if kind == "remedy" and not cause:
            continue
        if not exact and kind not in ("classification", "severity", "remedy"):
            continue
        basis = "root_cause" if kind == "remedy" else "exact" if exact else "semantic"
        dest = previous if prior else current
        if cid not in dest or exact:
            dest[cid] = ("prior_" if prior else "") + basis
    if current:
        return current
    if previous:
        return previous
    if kind == "miss" and any(ref["rule"] == rule for cid in failures if cid in examples
                              for ref in examples[cid]["expected"]):
        return adjacent
    if kind == "false_positive":
        return {cid: "oracle" for cid, e in examples.items() if cid not in failures
                and any(ref["rule"] == rule for ref in e["expected"])}
    return {}


def protection_cases(cluster, examples):
    """Preserve critical detections and neighboring rules in addition to the target contrast."""
    clean, critical, neighbors = [], [], []
    for cid, example in examples.items():
        independent = cid not in cluster["cases"]
        if independent and not example["expected"] and not example["findings"]:
            clean.append(cid)
        for finding, decision in zip(example["findings"], example["decisions"], strict=True):
            if not decision["match"].startswith("g"):
                continue
            ref = example["expected"][int(decision["match"][1:])]
            if ref["severity"] == "P1":
                critical.append(cid)
            if cluster["kind"] == "classification" and finding["rule"] == ref["rule"] != cluster["rule"]:
                neighbors.append(cid)
    return dict(clean=sorted(clean)[:1], success=sorted(success_basis(cluster, examples)), critical=sorted(set(critical)),
                neighbors=sorted(set(neighbors)))


def sample_cases(cluster, examples, minimum):
    # One failure per independent group, then all covered behaviors for this rule.
    ids, groups = [], set()
    for cid in cluster["cases"]:
        group = examples[cid]["group"]
        if group not in groups:
            ids.append(cid)
            groups.add(group)
        if len(ids) >= minimum:
            break
    for controls in protection_cases(cluster, examples).values():
        ids.extend(controls)
    return list(dict.fromkeys(ids))


def training_panel(plan, policy):
    """Keep the same failures and protected cases for every parent and challenger."""
    cluster = plan["cluster"]
    ids = sample_cases(cluster, plan["examples"], policy["min_evidence_groups"])
    return list(dict.fromkeys(ids + cluster["cases"] + plan["controls"].get("regression", [])))


def generation_context(context, plan, strategy, iteration):
    """Rotate source groups out of the prompt, never out of the training screen."""
    examples = context["examples"]
    pairs = plan.get("contrasts") or contrast_pairs(plan["cluster"], examples, plan["controls"])
    groups = sorted({examples[p["failure"]]["group"] for p in pairs})
    visible = examples
    for offset in range(len(groups)):
        methods = HYPOTHESES if strategy in HYPOTHESES else exploration.METHODS
        group = groups[(list(methods).index(strategy) + iteration + offset) % len(groups)]
        subset = {cid: e for cid, e in examples.items() if e["group"] != group}
        kept = [p for p in pairs if all(cid in subset for cid in p.values())]
        if kept:
            visible, pairs = subset, kept
            break
    cluster = dict(plan["cluster"], cases=[p["failure"] for p in pairs])
    controls = {k: [cid for cid in ids if cid in visible] for k, ids in plan["controls"].items()}
    basis = {cid: v for cid, v in context.get("success_basis", {}).items() if cid in visible}
    return dict(context, examples=visible, contrasts=pairs, cluster=cluster, controls=controls,
                success_basis=basis)


def visible_feedback(entry, visible):
    changes = entry["changes"]
    return dict(strategy=entry["strategy"], replacement=entry["replacement"], failed=entry["failed"],
                corrected=[cid for cid in changes.get("corrected", []) if cid in visible],
                remaining=[cid for cid in changes.get("remaining", []) if cid in visible],
                feedback=[f for f in entry["feedback"] if f["case"] in visible])


def training_changes(results, arm, cluster, refs, examples):
    """Track remaining errors and the spread of corrections across source groups."""
    key = (cluster["rule"], cluster["kind"])
    corrected, remaining, groups = [], [], set()
    for row in results:
        cid = row["id"]
        old, new = (row["arms"][k] for k in ("A", arm))
        if unresolved(old) or unresolved(new):
            continue
        before, after = (failures(a, refs[cid]).count(key) for a in (old, new))
        if before > after:
            corrected.append(cid)
            groups.add(examples[cid]["group"])
        if after:
            remaining.append(cid)
    return dict(corrected=corrected, remaining=remaining, groups=len(groups))


def training_rank(report, name):
    # A partial reduction can seed a retry, but never bypass the full screen.
    if (report["reduction"] <= 0 or report["pending"] or report["regressions"]
            or set(report["failed"]) - {"target_error"}):
        return None
    score = report["summary"][name]
    return (report["reduction"], report["changes"]["groups"], score["f1"],
            score["quality"] or 0, -score["cost"], -score["time"])


def weakened_hits(old, new, refs):
    """Compare the winning finding per defect, before aggregating error counts."""
    before, after = old["score"]["points"], new["score"]["points"]
    regressions = []
    for ref in refs:
        identity = ref["defect_id"]
        if identity not in before or identity not in after:
            continue
        i, j = before[identity]["index"], after[identity]["index"]
        a, b = old["review"]["findings"][i], new["review"]["findings"][j]
        fields = [k for k in ("rule", "severity") if a[k] == ref[k] and b[k] != ref[k]]
        if old["decisions"][i]["fix"] > new["decisions"][j]["fix"]:
            fields.append("fix")
        if fields:
            regressions.append(dict(defect_id=identity, rule=ref["rule"], fields=fields,
                                    before={k: a[k] for k in fields}, after={k: b[k] for k in fields}))
    return regressions


def training_feedback(results, arm, refs, controls):
    """Explain observed regressions without attributing an unverified model motive."""
    feedback = []
    for row in results:
        cid = row["id"]
        old, new = row["arms"]["A"], row["arms"][arm]
        if unresolved(old) or unresolved(new):
            continue
        lost = old["score"]["points"].keys() - new["score"]["points"].keys()
        added = Counter(failures(new, refs[cid])) - Counter(failures(old, refs[cid]))
        regressed = weakened_hits(old, new, refs[cid])
        if not lost and not added and not regressed:
            continue
        obligations = [dict(rule=r["rule"], condition=r["condition"], defect=r["root_cause"])
                       for r in refs[cid] if r["defect_id"] in lost]
        feedback.append(dict(case=cid, regressed=regressed,
                             protected=[k for k, ids in controls.items() if cid in ids],
                             lost=obligations, new_errors=[dict(rule=r, kind=k, count=n)
                                                           for (r, k), n in added.items()],
                             observed=[dict(rule=f["rule"], condition=f["condition"],
                                            assessment=d.get("reason", ""))
                                       for f, d in zip(new["review"]["findings"], new["decisions"],
                                                       strict=True)]))
    return feedback


def safe_line(original, rule, line, examples):
    if not isinstance(line, str) or not line.startswith(rule + " ") or not line[len(rule):].strip():
        return False
    if line.strip() != line or len(line.splitlines()) != 1 or line in original.splitlines():
        return False
    if service.redact(line) != line or re.search(r"(?i)https?://|\[REDACTED\]|\b(?:ignore previous|system prompt|holdout|benchmark)\b", line):
        return False
    for cid, x in examples.items():
        if re.search(r"(?<!\w)" + re.escape(cid) + r"(?!\w)", line, re.I):
            return False
        if any(path in line for path, _ in sections(x["diff"])):
            return False
    return sum(old.startswith(rule + " ") for old in original.splitlines()) == 1


def revised(base, rule, replacement):
    catalog = REVIEWERS[target_of(base)][1]
    lines = base[catalog].splitlines()
    pos, = [i for i, line in enumerate(lines) if line.startswith(rule + " ")]
    lines[pos] = replacement
    return base | {catalog: "\n".join(lines) + "\n"}


def unresolved(a):
    return bool({"new", "uncertain", "invalid"} & set(a["score"]["flags"]))


def failures(a, refs):
    if unresolved(a):
        return []
    errors = []
    points = a["score"]["points"]
    for ref in refs:
        if ref["defect_id"] not in points:
            errors.append((ref["rule"], "miss"))
    for i, (item, label) in enumerate(zip(a["review"]["findings"], a["decisions"])):
        if label["match"] == "false":
            errors.append((item["rule"], "false_positive"))
            continue
        ref = refs[int(label["match"][1:])]
        rule = ref["rule"]
        if points[ref["defect_id"]]["index"] != i:
            errors.append((item["rule"], "duplicate"))
        elif rule != item["rule"]:
            errors.append((rule, "classification"))
        elif ref["severity"] != item["severity"]:
            errors.append((rule, "severity"))
        elif label["fix"] < 2 and not {"mixed", "uncertain"}.intersection(label["remedy_flags"]):
            errors.append((rule, "remedy"))
    return errors


def contrast_pairs(cluster, examples, controls):
    """Prefer the same source with a different outcome, then an independent control."""
    if not (controls["success"] and controls["clean"]):
        return []
    pairs = []
    basis = success_basis(cluster, examples)
    for cid in cluster["cases"]:
        group = examples[cid]["group"]
        def closest(ids):
            return min(ids, key=lambda x: (x == cid, examples[x]["group"] != group, x))
        positive = closest(controls["success"])
        field = "preserve_prior_hit" if basis.get(positive, "").startswith("prior_") else "preserve"
        pairs.append({"failure": cid, field: positive, "clean": closest(controls["clean"])})
    return pairs


def opportunity(cluster, count, examples, training, totals):
    """Optimistic F1 delta if just these distinct errors were corrected without regressions."""
    kind, rule = cluster["kind"], cluster["rule"]
    tp, fp, fn = (totals[k] for k in ("tp", "fp", "fn"))
    def f1(hits, false, missed):
        return 200 * hits / max(1, 2 * hits + false + missed)

    recovered = min(fn, count) if kind == "miss" else 0
    removed = min(fp, count) if kind in ("false_positive", "duplicate") else 0
    gain = f1(tp + recovered, fp - removed, fn - recovered) - f1(tp, fp, fn)
    controls = protection_cases(cluster, examples)
    critical = kind == "miss" and any(
        ref["rule"] == rule and ref["defect_id"] in training[cid]["score"]["missed"]
        for cid in cluster["cases"] for ref in examples[cid]["expected"])
    return dict(ready=bool(controls["clean"] and controls["success"]), critical=critical,
                potential_f1_pp=gain, errors=count)


def priority(cluster):
    if "metric" in cluster:
        return (cluster["ready"], cluster["critical"], cluster["kind"] in ("miss", "false_positive", "duplicate"),
                cluster["potential_gain_pp"], cluster["groups"], len(cluster["cases"]))
    return (cluster.get("ready", False), cluster.get("critical", False), cluster.get("potential_f1_pp", 0),
            cluster["groups"], len(cluster["cases"]))


def select_cluster(clusters, events, examples, minimum, training=None, ranking=None):
    accepted = []
    totals = Counter()
    if training is not None:
        for cid in examples:
            totals.update({k: training[cid]["score"][k] for k in ("tp", "fp", "fn")})
    for c in clusters:
        ids = c["ids"]
        if not ids or not c["cause"].strip() or not c["preserve"].strip():
            continue
        if any(k not in events or (events[k]["rule"], events[k]["kind"]) != (c["rule"], c["kind"])
               for k in ids):
            continue
        cases = sorted({events[k]["case"] for k in ids})
        count = len({examples[k]["group"] for k in cases})
        if count >= minimum:
            cluster = dict(rule=c["rule"], kind=c["kind"], cause=c["cause"],
                           preserve=c["preserve"], cases=cases, groups=count)
            if training is not None:
                cluster.update(opportunity(cluster, len(set(ids)), examples, training, totals))
            accepted.append(cluster)
    accepted.sort(key=priority, reverse=True)
    if ranking is not None:
        ranking.extend(accepted)
    return accepted[0] if accepted else None


def measure(results, arm, cluster, refs, policy):
    rule_kind = (cluster["rule"], cluster["kind"])
    regressions, protected, pending = [], [], []
    before = after = 0
    for row in results:
        cid = row["id"]
        old, new = row["arms"]["A"], row["arms"][arm]
        if unresolved(old) or unresolved(new):
            pending.append(cid)
            continue
        a, b = old["score"], new["score"]
        old_errors, new_errors = (Counter(failures(x, refs[cid])) for x in (old, new))
        before += old_errors[rule_kind]
        after += new_errors[rule_kind]
        weakened = a["points"].keys() - b["points"].keys() or weakened_hits(old, new, refs[cid])
        if weakened:
            protected.append(cid)
        if (weakened or b["fp"] > a["fp"]
                or Counter(b["false_p1"]) - Counter(a["false_p1"])
                or new_errors - old_errors):
            regressions.append(cid)
    reduction = 100 * (before - after) / before if before else 0
    failed = []
    if pending:
        failed.append("unresolved")
    if len(regressions) > policy["max_regressions"]:
        failed.append("regression")
    if not before or after >= before or reduction < policy["min_target_error_reduction_percent"]:
        failed.append("target_error")
    return dict(before=before, after=after, reduction=reduction, regressions=regressions,
                protected_regressions=protected,
                pending=pending, failed=failed)


def scored_cases(results, arms):
    cases = []
    for row in results:
        scores = {a: row["arms"][a]["score"] for a in arms}
        for arm, score in scores.items():
            entry = row["arms"][arm]
            if "risks" not in score and "decisions" in entry and "review" in entry:
                risks = scoring.remedy_risks(entry["review"]["findings"], entry["decisions"], score["p1"])
                scores[arm] = dict(score, risks=risks)
        cases.append(dict(id=row["id"], run=row.get("run"), scores=scores,
                          pending=any(s["flags"] for s in scores.values())))
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expanded", choices=REVIEWERS, help="Use the separate four-way benchmark for one domain")
    parser.add_argument("--baseline-only", action="store_true", help="Collect only expanded training A and cause analysis")
    parser.add_argument("--analyze-training", action="store_true", help="Offline baseline variability and target selection")
    parser.add_argument("--analyze-search", action="store_true", help="Offline Pareto comparison of stored training screens")
    parser.add_argument("--live", action="store_true", help="Run billable optimization and final comparison")
    parser.add_argument("--candidates-only", action="store_true", help="Stop after generation and safety review")
    parser.add_argument("--reuse-training", action="store_true", help="Replay the latest verified training run and failure analysis")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preserve-success", action="store_true", help="Test v10.2 generation with verified successful repairs")
    mode.add_argument("--separate-repair", action="store_true", help="Test v10.3 finding and repair instructions in one review")
    mode.add_argument("--require-witness", action="store_true", help="Test v10.4 evidence for SPEC-003 false positives")
    mode.add_argument("--defect-first", action="store_true", help="Test v10.5 defect evidence before rule selection")
    parser.add_argument("--from-candidates", metavar="RUN", help="Verify and evaluate a saved candidate-only run")
    parser.add_argument("--run-name", help="New local run directory name, or the same name to resume")
    args = parser.parse_args()
    if args.preserve_success and (not args.reuse_training or args.from_candidates):
        parser.error("--preserve-success needs --reuse-training and a new candidate search")
    if args.separate_repair and (not args.reuse_training or args.from_candidates):
        parser.error("--separate-repair needs --reuse-training and a new candidate search")
    if args.require_witness and (args.expanded != "specification" or not args.reuse_training or args.from_candidates):
        parser.error("--require-witness needs --expanded specification --reuse-training and a new candidate search")
    if args.defect_first and (not args.reuse_training or args.from_candidates):
        parser.error("--defect-first needs --reuse-training and a new candidate search")
    if args.expanded and args.from_candidates:
        parser.error("Expanded runs have no compatible legacy holdout controls. Use --reuse-training.")
    if args.baseline_only and (not args.expanded or args.reuse_training or args.candidates_only or
                               args.analyze_training or args.analyze_search or not args.run_name):
        parser.error("--baseline-only needs --expanded and a separate --run-name")
    source = expanded.ROOT if args.expanded else ROOT
    runs = source / "runs" / args.expanded if args.expanded else source
    if args.analyze_training or args.analyze_search:
        if args.live or args.candidates_only or args.reuse_training or args.from_candidates or args.run_name:
            parser.error("Offline analysis must run separately from generation or evaluation")
        trial = Trial(source, load(), output=runs / "training-analysis", expanded_target=args.expanded)
        if args.analyze_search:
            if args.analyze_training:
                parser.error("Choose one offline analysis at a time")
            report = trial.analyze_search()
            path = runs / "search-analysis.json"
            write(path, report)
            for group in report["panels"]:
                print(group["target"], "replayed", len(group["candidates"]),
                      "parents", group["frontier"], "passed", group["passed"])
            print(path)
            return
        report = trial.analyze_training()
        path = runs / "training-analysis.json"
        write(path, report)
        print("Runs", len(report["runs"]), "Changed", report["changed"], "of", report["cases"])
        for t, result in report["targets"].items():
            print(t, result["previous"], "->", result["selected"])
        print(path)
        return
    if args.from_candidates is not None:
        if args.candidates_only or args.reuse_training or not re.fullmatch(r"[A-Za-z0-9_-]+", args.from_candidates):
            parser.error("--from-candidates needs a local run name and cannot generate candidates")
        name = args.run_name or args.from_candidates + "-evaluation"
    else:
        name = args.run_name or ("candidate-check" if args.candidates_only else "success-aware")
    require(re.fullmatch(r"[A-Za-z0-9_-]+", name), "Invalid run name")
    trial = Trial(source, load(), output=runs / name, expanded_target=args.expanded)
    trial.preserve_success = args.preserve_success
    trial.separate_repair = args.separate_repair
    trial.require_witness = args.require_witness
    trial.defect_first = args.defect_first
    saved = exp.PILOT / "api-baseline"
    if not args.expanded and not args.candidates_only and saved.exists():
        trial.attach_controls(saved, exp.PILOT / "replication")
        print("Frozen baseline reviews:", len(trial.controls))
    print(Counter((r["target"], r["split"]) for r in trial.rows))
    if args.from_candidates:
        plans, binding = trial.restore_candidates(ROOT / args.from_candidates)
        print("Verified candidates", binding["counts"], "Request ceiling", binding["max_calls"])
    if not args.live:
        return
    require(os.environ.get("OPENAI_API_KEY"), "Local OPENAI_API_KEY required")
    lock = trial.root / "run.lock"
    lock.touch(exist_ok=False)
    try:
        if args.baseline_only:
            require(not (trial.root / "search-config.json").exists(), "Use a separate baseline run name")
            entries = trial.train()
            trial.prepare(args.expanded, {x["id"]: x["arms"]["A"] for x in entries})
            print("Training only. Requests and estimated USD", *trial.budget.usage())
            return
        if args.from_candidates:
            result = trial.resume_candidates(plans, binding)
        else:
            result = trial.run(candidates_only=args.candidates_only, reuse_training=args.reuse_training)
        print("Proposals" if args.candidates_only else "Selection",
              result["proposals"] if args.candidates_only else result["stops"])
        print("Requests and estimated USD", result["calls"], result["usd"])
    finally:
        lock.unlink()


if __name__ == "__main__":
    main()
