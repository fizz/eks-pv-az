"""Which workload must be stopped before a volume can be copied.

Supported: a StatefulSet, or a Deployment (found through its ReplicaSet).
Anything else is refused, because the tool cannot stop it and bring it back
safely.
"""


class Refusal(Exception):
    """The tool will not relocate this claim. The message says why."""


def _controller(obj):
    for ref in (obj.get("metadata") or {}).get("ownerReferences") or []:
        if ref.get("controller"):
            return ref
    return None


def _workload(kube, kind, name, namespace):
    obj = kube.get(kind.lower(), name, namespace=namespace)
    if obj is None:
        raise Refusal("%s %s in %s was not found" % (kind, name, namespace))
    boss = _controller(obj)
    if boss is not None:
        raise Refusal("%s %s is controlled by %s/%s; stop it through that controller and relocate by hand"
                      % (kind, name, boss.get("kind"), boss.get("name")))
    spec = obj.get("spec") or {}
    if kind == "StatefulSet":
        retention = spec.get("persistentVolumeClaimRetentionPolicy") or {}
        if retention.get("whenScaled") == "Delete":
            raise Refusal("StatefulSet %s has persistentVolumeClaimRetentionPolicy whenScaled: Delete; scaling "
                          "it to zero would delete its claims" % name)
    replicas = spec.get("replicas")
    return {"kind": kind, "name": name, "replicas": 1 if replicas is None else int(replicas)}


def _owner_of(kube, pod):
    namespace = pod["metadata"]["namespace"]
    where = "%s/%s" % (namespace, pod["metadata"]["name"])
    ref = _controller(pod)
    if ref is None:
        raise Refusal("pod %s has no controller; stop it by hand and relocate with --to" % where)
    kind, name = ref.get("kind"), ref.get("name")
    if kind == "StatefulSet":
        return _workload(kube, "StatefulSet", name, namespace)
    if kind == "ReplicaSet":
        replicaset = kube.get("replicaset", name, namespace=namespace)
        if replicaset is None:
            raise Refusal("ReplicaSet %s of pod %s was not found" % (name, where))
        parent = _controller(replicaset)
        if parent is None or parent.get("kind") != "Deployment":
            raise Refusal("ReplicaSet %s of pod %s has no Deployment; owner kind ReplicaSet is not supported"
                          % (name, where))
        return _workload(kube, "Deployment", parent.get("name"), namespace)
    raise Refusal("pod %s: owner kind %s is not supported (StatefulSet and Deployment are)" % (where, kind))


def resolve_owners(kube, pods):
    """The workloads to scale to zero, each once, with their current replicas."""
    owners = []
    for pod in pods:
        owner = _owner_of(kube, pod)
        if (owner["kind"], owner["name"]) not in [(o["kind"], o["name"]) for o in owners]:
            owners.append(owner)
    return sorted(owners, key=lambda o: (o["kind"], o["name"]))
