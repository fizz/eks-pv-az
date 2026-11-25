"""The stranded verdict. detect, relocate and heal all decide with assess()."""

from collections import Counter

from pvaz.scheduling import ZONE_LABELS, UnsupportedSpec, node_problems, node_zone

EBS_CSI_DRIVER = "ebs.csi.aws.com"
TERMINAL_PHASES = ("Succeeded", "Failed")


class ClusterState:
    """One read of the cluster: the item lists from `kubectl get ... -o json`."""

    def __init__(self, nodes, pvs, pvcs, pods):
        self.nodes = list(nodes)
        self.pvs = list(pvs)
        self.pvcs = list(pvcs)
        self.pods = list(pods)
        self._pv = {p["metadata"]["name"]: p for p in self.pvs}
        self._pvc = {(c["metadata"]["namespace"], c["metadata"]["name"]): c for c in self.pvcs}

    def pv(self, name):
        return self._pv.get(name)

    def pvc(self, namespace, name):
        return self._pvc.get((namespace, name))

    def pv_for_claim(self, namespace, name):
        claim = self.pvc(namespace, name)
        if claim is None:
            return None
        return self.pv((claim.get("spec") or {}).get("volumeName") or "")

    def claimants(self, namespace, name):
        """Pods that are not finished and mount the claim."""
        found = []
        for p in self.pods:
            if p["metadata"].get("namespace") != namespace:
                continue
            if (p.get("status") or {}).get("phase") in TERMINAL_PHASES:
                continue
            if name in pod_claims(p):
                found.append(p)
        return sorted(found, key=lambda p: p["metadata"]["name"])


def pod_claims(pod):
    names = []
    for volume in (pod.get("spec") or {}).get("volumes") or []:
        claim = volume.get("persistentVolumeClaim")
        if claim and claim.get("claimName"):
            names.append(claim["claimName"])
    return names


def ebs_volume(pv):
    spec = pv.get("spec") or {}
    csi = spec.get("csi")
    if csi and csi.get("driver") == EBS_CSI_DRIVER:
        return {"volume_id": csi.get("volumeHandle"), "kind": "csi"}
    in_tree = spec.get("awsElasticBlockStore")
    if in_tree and in_tree.get("volumeID"):
        return {"volume_id": in_tree["volumeID"].rsplit("/", 1)[-1], "kind": "in-tree"}
    return None


def volume_zones(pv):
    """Zones named by `In` rules on a zone key in the PV's required node affinity."""
    zones = set()
    terms = ((((pv.get("spec") or {}).get("nodeAffinity") or {}).get("required") or {})
             .get("nodeSelectorTerms") or [])
    for term in terms:
        for requirement in term.get("matchExpressions") or []:
            if requirement.get("key") in ZONE_LABELS and requirement.get("operator") == "In":
                zones.update(requirement.get("values") or [])
    return sorted(zones)


class Verdict:
    def __init__(self, namespace, claim, status, reason, pv=None, volume=None, zones=(), pods=(),
                 targets=()):
        self.namespace = namespace
        self.claim = claim
        self.status = status
        self.reason = reason
        self.pv = pv
        self.volume_id = (volume or {}).get("volume_id")
        self.volume_kind = (volume or {}).get("kind")
        self.zones = list(zones)
        self.pods = list(pods)
        self.targets = list(targets)

    @property
    def stranded(self):
        return self.status == "stranded"

    def as_dict(self):
        return {
            "namespace": self.namespace,
            "pvc": self.claim,
            "pv": self.pv,
            "volume_id": self.volume_id,
            "volume_kind": self.volume_kind,
            "zones": self.zones,
            "pods": self.pods,
            "status": self.status,
            "targets": self.targets,
            "reason": self.reason,
        }


def _problems_for_all(pods, node):
    problems = []
    for p in pods:
        for problem in node_problems(p, node):
            if problem not in problems:
                problems.append(problem)
    return problems


def _pinned_zone_sets(state, namespace, claim, pods, eligible_zones):
    """Zones of the pods' other volumes that can stay where they are.

    A pod can only run where all of its volumes are. A volume that is not
    stranded itself keeps its zone, so the moving volume has to join it there.
    Other stranded volumes are left out: they move too, and assess() gives
    them the same ranking, so they end up in the same zone.
    """
    pins = []
    for p in pods:
        for other in pod_claims(p):
            if other == claim:
                continue
            other_pv = state.pv_for_claim(namespace, other)
            if other_pv is None:
                continue
            zones = set(volume_zones(other_pv))
            if zones and zones & eligible_zones:
                pins.append(zones)
    return pins


def assess(state, namespace, claim):
    """Decide whether the volume behind a claim is stranded, and where it could go.

    Stranded: no Ready, uncordoned node in the volume's zone can run every pod
    that uses the claim. Targets: the other zones with a node that can, best
    first (most such nodes, then zone name).
    """
    pvc = state.pvc(namespace, claim)
    if pvc is None:
        return Verdict(namespace, claim, "missing", "the claim does not exist")
    pv = state.pv_for_claim(namespace, claim)
    if pv is None:
        return Verdict(namespace, claim, "unevaluated", "the claim is not bound to a PersistentVolume")
    pv_name = pv["metadata"]["name"]
    volume = ebs_volume(pv)
    zones = volume_zones(pv)
    pods = state.claimants(namespace, claim)
    pod_names = [p["metadata"]["name"] for p in pods]

    def verdict(status, reason, targets=()):
        return Verdict(namespace, claim, status, reason, pv=pv_name, volume=volume, zones=zones,
                       pods=pod_names, targets=targets)

    if not zones:
        return verdict("unevaluated", "the PersistentVolume has no zone in its node affinity")
    if not pods:
        return verdict("unclaimed", "no running or pending pod uses the claim")

    try:
        problems = {n["metadata"]["name"]: _problems_for_all(pods, n) for n in state.nodes}
    except UnsupportedSpec as exc:
        return verdict("unevaluated", "cannot evaluate: %s" % exc)

    eligible = [n for n in state.nodes if not problems[n["metadata"]["name"]]]
    for n in sorted(eligible, key=lambda n: n["metadata"]["name"]):
        if node_zone(n) in zones:
            return verdict("ok", "node %s in %s can run the pod" % (n["metadata"]["name"], node_zone(n)))

    in_zone = sorted((n for n in state.nodes if node_zone(n) in zones), key=lambda n: n["metadata"]["name"])
    where = ", ".join(zones)
    if in_zone:
        detail = "; ".join("%s: %s" % (n["metadata"]["name"], ", ".join(problems[n["metadata"]["name"]]))
                           for n in in_zone)
    else:
        detail = "the zone has no nodes" if len(zones) == 1 else "the zones have no nodes"
    reason = "no Ready, schedulable node in %s can run the pod: %s" % (where, detail)

    counts = Counter(node_zone(n) for n in eligible if node_zone(n) and node_zone(n) not in zones)
    allowed = set(counts)
    for pin in _pinned_zone_sets(state, namespace, claim, pods, set(counts)):
        allowed &= pin
    targets = sorted(allowed, key=lambda z: (-counts[z], z))
    if not targets:
        reason += "; no other zone has a node that can run the pod"
    return verdict("stranded", reason, targets)
