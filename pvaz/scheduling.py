"""Can this pod run on this node? The scheduling rules the stranded verdict uses.

The check covers what decides placement for a pod whose volume is pinned to a
zone: node readiness, cordons, the pod's nodeSelector, its required node
affinity, and its tolerations against the node's taints. CPU and memory fit is
left out on purpose; see the README section "What counts as stranded".
"""

ZONE_LABELS = (
    "topology.kubernetes.io/zone",
    "topology.ebs.csi.aws.com/zone",
    "failure-domain.beta.kubernetes.io/zone",
)

BLOCKING_EFFECTS = ("NoSchedule", "NoExecute")


class UnsupportedSpec(Exception):
    """The object uses a rule this tool cannot evaluate, so it will not guess."""


def node_zone(node):
    labels = node.get("metadata", {}).get("labels") or {}
    for key in ZONE_LABELS:
        if labels.get(key):
            return labels[key]
    return None


def _toleration_matches(toleration, taint):
    operator = toleration.get("operator") or "Equal"
    if operator not in ("Equal", "Exists"):
        raise UnsupportedSpec("toleration operator %r" % operator)
    effect = toleration.get("effect") or ""
    if effect and effect != taint.get("effect"):
        return False
    key = toleration.get("key") or ""
    if not key:
        return operator == "Exists"
    if key != taint.get("key"):
        return False
    if operator == "Exists":
        return True
    return (toleration.get("value") or "") == (taint.get("value") or "")


def tolerates(tolerations, taint):
    return any(_toleration_matches(t, taint) for t in (tolerations or []))


def _is_ready(node):
    for condition in node.get("status", {}).get("conditions") or []:
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def _to_int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _requirement_matches(requirement, value):
    """value is the label (or field) value on the node, or None when absent."""
    operator = requirement.get("operator")
    values = requirement.get("values") or []
    if operator == "In":
        return value is not None and value in values
    if operator == "NotIn":
        return value is None or value not in values
    if operator == "Exists":
        return value is not None
    if operator == "DoesNotExist":
        return value is None
    if operator in ("Gt", "Lt"):
        if len(values) != 1:
            return False
        have, want = _to_int(value), _to_int(values[0])
        if have is None or want is None:
            return False
        return have > want if operator == "Gt" else have < want
    raise UnsupportedSpec("node selector operator %r" % operator)


def _node_fields(node):
    return {"metadata.name": node.get("metadata", {}).get("name")}


def term_matches(term, node):
    """One NodeSelectorTerm. Its expressions are ANDed; an empty term matches nothing."""
    expressions = term.get("matchExpressions") or []
    fields = term.get("matchFields") or []
    if not expressions and not fields:
        return False
    labels = node.get("metadata", {}).get("labels") or {}
    node_fields = _node_fields(node)
    for requirement in expressions:
        if not _requirement_matches(requirement, labels.get(requirement.get("key"))):
            return False
    for requirement in fields:
        key = requirement.get("key")
        if key not in node_fields:
            raise UnsupportedSpec("matchFields key %r" % key)
        if not _requirement_matches(requirement, node_fields[key]):
            return False
    return True


def selector_matches(node_selector, node):
    """A NodeSelector (a list of terms that are ORed)."""
    terms = (node_selector or {}).get("nodeSelectorTerms") or []
    return any(term_matches(term, node) for term in terms)


def _taint_text(taint):
    key = taint.get("key", "")
    if taint.get("value"):
        key += "=" + taint["value"]
    return "%s:%s" % (key, taint.get("effect", ""))


def node_problems(pod, node):
    """Every reason the pod cannot run on the node. An empty list means it can."""
    problems = []
    if not _is_ready(node):
        problems.append("node is not Ready")
    node_spec = node.get("spec") or {}
    if node_spec.get("unschedulable"):
        problems.append("node is cordoned")

    pod_spec = pod.get("spec") or {}
    labels = node.get("metadata", {}).get("labels") or {}
    for key, value in sorted((pod_spec.get("nodeSelector") or {}).items()):
        if labels.get(key) != value:
            problems.append("nodeSelector %s=%s does not match" % (key, value))

    required = (((pod_spec.get("affinity") or {}).get("nodeAffinity") or {})
                .get("requiredDuringSchedulingIgnoredDuringExecution"))
    if required is not None and not selector_matches(required, node):
        problems.append("required node affinity does not match")

    tolerations = pod_spec.get("tolerations") or []
    for taint in node_spec.get("taints") or []:
        if taint.get("effect") not in BLOCKING_EFFECTS:
            continue
        if taint.get("key") == "node.kubernetes.io/unschedulable" and node_spec.get("unschedulable"):
            continue  # already reported as cordoned
        if not tolerates(tolerations, taint):
            problems.append("taint %s is not tolerated" % _taint_text(taint))
    return problems
