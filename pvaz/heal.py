"""heal: continue unfinished relocations, then relocate every stranded volume.

Claims are handled one at a time, each with a fresh read of the cluster, so a
pod with two stranded volumes gets both moved to the same zone. A claim that
is refused or fails does not stop the others; it makes the run exit 1.
"""

from collections import Counter

from pvaz import relocate
from pvaz.detect import detect, read_state
from pvaz.executor import CommandError
from pvaz.owners import Refusal
from pvaz.relocate import DEFAULT_TIMEOUT, Relocation


def heal(kube, ec2, apply=False, namespace=None, clock=None, timeout=DEFAULT_TIMEOUT):
    found = detect(read_state(kube), namespace=namespace)
    claims = [tuple(item["claim"].split("/", 1)) for item in found["in_progress"]]
    for item in found["stranded"]:
        if (item["namespace"], item["pvc"]) not in claims:
            claims.append((item["namespace"], item["pvc"]))

    reports = []
    for ns, claim in claims:
        try:
            relocation = Relocation.plan(kube, ec2, ns, claim, clock=clock, timeout=timeout)
            reports.append(relocation.run(apply=apply))
        except Refusal as exc:
            reports.append(relocate.refusal_report(ns, claim, str(exc)))
        except CommandError as exc:
            report = relocate.refusal_report(ns, claim, str(exc))
            report["result"] = "failed"
            reports.append(report)
    return {
        "mode": "heal",
        "applied": apply,
        "relocations": reports,
        "unevaluated": found["unevaluated"],
        "counts": dict(sorted(Counter(r["result"] for r in reports).items())),
    }


def ok(report):
    return all(r["result"] in ("planned", "done") for r in report["relocations"])


def render(report):
    blocks = [relocate.render(r).rstrip("\n") for r in report["relocations"]]
    for item in report["unevaluated"]:
        blocks.append("UNEVALUATED %s/%s\n  why: %s" % (item["namespace"], item["pvc"], item["reason"]))
    counts = ", ".join("%d %s" % (n, result) for result, n in report["counts"].items()) or "nothing stranded"
    blocks.append("heal%s: %s" % ("" if report["applied"] else " (dry run)", counts))
    return "\n\n".join(blocks) + "\n"
