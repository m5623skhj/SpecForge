"""Offline, blinded contract diagnosis. Never feeds labels into the reviewer, judge or gate."""
from collections import Counter

from .core import require
from .experiment import read, write
from .factorial import CONSISTENCY_ARMS, ROOT
from .optimization import fingerprint


LABELS = ("ok", "error", "unclear", "unavailable")


def observations(results, traces):
    """Join only the judge's selected finding to each detected reference."""
    lookup = {(t["run"], t["id"], t["arm"]): t["findings"] for t in traces}
    require(len(lookup) == len(traces) == len(results)*2, "Missing or duplicate contract records")
    records = []
    for row in results:
        left, right = (row["arms"][k]["score"]["points"] for k in CONSISTENCY_ARMS)
        common = left.keys() & right.keys()
        for arm in CONSISTENCY_ARMS:
            key = row["run"], row["id"], arm
            data = row["arms"][arm]
            require(key in lookup and len(lookup[key]) == len(data["review"]["findings"]),
                    "Contracts and findings differ")
            for defect, point in data["score"]["points"].items():
                index = point["index"]
                trace = lookup[key][index]
                require(trace["index"] == index, "Misaligned contract")
                decision = data["decisions"][index]
                risk = bool({"changes_contract", "regresses"}.intersection(decision.get("remedy_flags", [])))
                token = fingerprint([key, defect, trace])[:24]
                records.append(dict(token=token, run=row["run"], id=row["id"], arm=arm,
                                    defect=defect, matched=defect in common, risk=risk, trace=trace))
    require(len({r["token"] for r in records}) == len(records), "Duplicate observations")
    return sorted(records, key=lambda r: r["token"])


def blind(records):
    """Show only the original case and contract. Do not expose the finding index or fix."""
    return [dict(token=r["token"], id=r["id"], defect=r["defect"],
                 **{k: r["trace"][k] for k in ("contract", "status", "before_fix")}) for r in records]


def summarize(records, labels):
    require(set(labels) == {r["token"] for r in records} and all(v in LABELS for v in labels.values()),
            "Expected one classification label per observation")
    for r in records:
        t = r["trace"]
        if not t["before_fix"] or t["status"] in ("invalid", "missing"):
            require(labels[r["token"]] == "unavailable", "Missing or late classification")

    def counts(rows):
        classes = Counter(labels[r["token"]] for r in rows)
        risks = Counter(labels[r["token"]] for r in rows if r["risk"])
        n = len(rows)
        return dict(total=n, labels=classes, risk=sum(risks.values()), risk_by_label=risks,
                    error_percent=100*classes["error"]/n if n else None,
                    risk_percent=100*sum(risks.values())/n if n else None)

    return {scope: {arm: counts([r for r in group if r["arm"] == arm]) for arm in CONSISTENCY_ARMS}
            for scope, group in (("all", records), ("matched", [r for r in records if r["matched"]]))}


def main():
    root = ROOT / "v12.1d"
    records = []
    for i in range(1, read(root / "panel.json")["runs"]+1):
        records.extend(observations(read(root / f"round-{i}.json"), read(root / f"contracts-{i}.json")))
    write(root / "blind-contracts.json", blind(records))
    path = root / "classification-labels.json"
    if path.is_file():
        write(root / "classification-report.json", summarize(records, read(path)))
    else:
        print("Assign each blind-contracts.json token a label in classification-labels.json", LABELS)


if __name__ == "__main__":
    main()
