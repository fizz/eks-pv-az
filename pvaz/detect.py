"""detect: read the cluster, report stranded volumes. Reads only."""

from pvaz import marks
from pvaz.verdict import ClusterState, assess, ebs_volume


def read_state(kube):
    return ClusterState(
        nodes=kube.list("nodes"),
        pvs=kube.list("persistentvolumes"),
        pvcs=kube.list("persistentvolumeclaims", all_namespaces=True),
        pods=kube.list("pods", all_namespaces=True),
    )


def ebs_claims(state, namespace=None):
    """(namespace, name) of every claim bound to an EBS volume, sorted."""
    found = []
    for claim in state.pvcs:
        ns = claim["metadata"]["namespace"]
        if namespace and ns != namespace:
            continue
        pv = state.pv_for_claim(ns, claim["metadata"]["name"])
        if pv is not None and ebs_volume(pv) is not None:
            found.append((ns, claim["metadata"]["name"]))
    return sorted(found)


def unfinished(state, namespace=None):
    found = []
    for pv in state.pvs:
        if not marks.in_progress(pv):
            continue
        notes = marks.annotations(pv)
        claim = notes.get(marks.CLAIM, "")
        if namespace and claim.split("/", 1)[0] != namespace:
            continue
        found.append({"pv": pv["metadata"]["name"], "claim": claim, "attempt": notes.get(marks.ATTEMPT),
                      "target_zone": notes.get(marks.TARGET_ZONE)})
    return sorted(found, key=lambda item: item["claim"])


def detect(state, namespace=None):
    claims = ebs_claims(state, namespace)
    verdicts = [assess(state, ns, name) for ns, name in claims]
    return {
        "stranded": [v.as_dict() for v in verdicts if v.status == "stranded"],
        "unevaluated": [v.as_dict() for v in verdicts if v.status == "unevaluated"],
        "in_progress": unfinished(state, namespace),
        "checked": len(claims),
    }


def render_verdict(item):
    lines = ["%s %s/%s" % (item["status"].upper(), item["namespace"], item["pvc"]),
             "  pv:      %s" % item["pv"],
             "  volume:  %s (%s)" % (item["volume_id"], item["volume_kind"]),
             "  zone:    %s" % ", ".join(item["zones"]),
             "  targets: %s" % (", ".join(item["targets"]) or "none"),
             "  pods:    %s" % (", ".join(item["pods"]) or "none"),
             "  why:     %s" % item["reason"]]
    if item["volume_kind"] == "in-tree":
        lines.append("  note:    in-tree EBS volume; relocate supports CSI volumes only")
    return "\n".join(lines)


def render(report):
    blocks = [render_verdict(item) for item in report["stranded"] + report["unevaluated"]]
    for item in report["in_progress"]:
        blocks.append("UNFINISHED %s\n  pv:      %s\n  attempt: %s\n  target:  %s\n"
                      "  rerun relocate for this claim to continue it"
                      % (item["claim"], item["pv"], item["attempt"], item["target_zone"]))
    blocks.append("%d stranded, %d unevaluated, %d unfinished, %d EBS claims checked"
                  % (len(report["stranded"]), len(report["unevaluated"]), len(report["in_progress"]),
                     report["checked"]))
    return "\n\n".join(blocks) + "\n"
