"""Builders for Kubernetes objects in the shape `kubectl get -o json` returns.

Each builder fills the fields a real object carries, so code that reads a
field the test did not think about still sees a realistic value.
"""

import copy
import json
import os

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name)) as handle:
        return json.load(handle)


def node(name, zone, labels=None, taints=None, ready="True", unschedulable=False):
    all_labels = {
        "kubernetes.io/hostname": name,
        "kubernetes.io/os": "linux",
        "kubernetes.io/arch": "arm64",
        "node.kubernetes.io/instance-type": "m7g.large",
        "topology.kubernetes.io/region": "us-east-1",
    }
    if zone is not None:
        all_labels["topology.kubernetes.io/zone"] = zone
        all_labels["topology.ebs.csi.aws.com/zone"] = zone
    all_labels.update(labels or {})
    obj = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": name,
            "uid": "uid-" + name,
            "labels": all_labels,
            "annotations": {"node.alpha.kubernetes.io/ttl": "0"},
            "creationTimestamp": "2026-11-20T10:00:00Z",
        },
        "spec": {"providerID": "aws:///" + (zone or "unknown") + "/i-0" + name.encode().hex()[:16]},
        "status": {
            "conditions": [
                {"type": "MemoryPressure", "status": "False", "reason": "KubeletHasSufficientMemory"},
                {"type": "DiskPressure", "status": "False", "reason": "KubeletHasNoDiskPressure"},
                {"type": "PIDPressure", "status": "False", "reason": "KubeletHasSufficientPID"},
                {"type": "Ready", "status": ready, "reason": "KubeletReady"},
            ],
            "allocatable": {"cpu": "1930m", "memory": "7134020Ki", "pods": "29"},
            "capacity": {"cpu": "2", "memory": "8028996Ki", "pods": "29"},
        },
    }
    if taints:
        obj["spec"]["taints"] = taints
    if unschedulable:
        obj["spec"]["unschedulable"] = True
        obj["spec"].setdefault("taints", []).append(
            {"key": "node.kubernetes.io/unschedulable", "effect": "NoSchedule",
             "timeAdded": "2026-11-20T11:00:00Z"})
    return obj


DEFAULT_TOLERATIONS = [
    {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoExecute",
     "tolerationSeconds": 300},
    {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoExecute",
     "tolerationSeconds": 300},
]


def pod(name, namespace="monitoring", claims=(), node_selector=None, affinity=None,
        tolerations=None, owner=None, phase="Pending", node_name=None):
    volumes = [
        {"name": "vol-%d" % i, "persistentVolumeClaim": {"claimName": claim}}
        for i, claim in enumerate(claims)
    ]
    volumes.append({"name": "kube-api-access", "projected": {"defaultMode": 420, "sources": []}})
    obj = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": "uid-pod-" + name,
            "labels": {"app": name.rsplit("-", 1)[0]},
            "creationTimestamp": "2026-11-20T10:05:00Z",
        },
        "spec": {
            "containers": [{
                "name": "main",
                "image": "registry.example/app:1.0",
                "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
                "volumeMounts": [{"name": v["name"], "mountPath": "/data/" + v["name"]} for v in volumes],
            }],
            "volumes": volumes,
            "tolerations": copy.deepcopy(DEFAULT_TOLERATIONS) + list(tolerations or []),
            "schedulerName": "default-scheduler",
            "restartPolicy": "Always",
        },
        "status": {"phase": phase},
    }
    if node_selector is not None:
        obj["spec"]["nodeSelector"] = node_selector
    if affinity is not None:
        obj["spec"]["affinity"] = affinity
    if node_name:
        obj["spec"]["nodeName"] = node_name
    if owner:
        kind, owner_name = owner
        obj["metadata"]["ownerReferences"] = [{
            "apiVersion": "apps/v1", "kind": kind, "name": owner_name,
            "uid": "uid-" + owner_name, "controller": True, "blockOwnerDeletion": True,
        }]
    if phase == "Pending":
        obj["status"]["conditions"] = [{
            "type": "PodScheduled", "status": "False", "reason": "Unschedulable",
            "message": "0/3 nodes are available: 3 node(s) had volume node affinity conflict.",
        }]
    return obj


def ebs_pv(name, volume_id, zones, claim, key="topology.kubernetes.io/zone", reclaim="Delete",
           size="10Gi", in_tree=False):
    namespace, claim_name = claim
    obj = {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {
            "name": name,
            "uid": "uid-pv-" + name,
            "annotations": {"pv.kubernetes.io/provisioned-by": "ebs.csi.aws.com"},
            "finalizers": ["external-provisioner.volume.kubernetes.io/finalizer",
                           "kubernetes.io/pv-protection"],
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "capacity": {"storage": size},
            "claimRef": {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "name": claim_name,
                         "namespace": namespace, "uid": "uid-pvc-" + claim_name},
            "csi": {"driver": "ebs.csi.aws.com", "fsType": "ext4", "volumeHandle": volume_id},
            "nodeAffinity": {"required": {"nodeSelectorTerms": [
                {"matchExpressions": [{"key": key, "operator": "In", "values": list(zones)}]}]}},
            "persistentVolumeReclaimPolicy": reclaim,
            "storageClassName": "gp3",
            "volumeMode": "Filesystem",
        },
        "status": {"phase": "Bound"},
    }
    if in_tree:
        del obj["spec"]["csi"]
        obj["metadata"]["annotations"] = {"pv.kubernetes.io/provisioned-by": "kubernetes.io/aws-ebs"}
        obj["spec"]["awsElasticBlockStore"] = {"fsType": "ext4",
                                               "volumeID": "aws://%s/%s" % (zones[0], volume_id)}
    return obj


def pvc(namespace, name, pv_name, size="10Gi"):
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": "uid-pvc-" + name,
            "annotations": {"pv.kubernetes.io/bind-completed": "yes",
                            "pv.kubernetes.io/bound-by-controller": "yes",
                            "volume.kubernetes.io/storage-provisioner": "ebs.csi.aws.com"},
            "finalizers": ["kubernetes.io/pvc-protection"],
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": size}},
            "storageClassName": "gp3",
            "volumeMode": "Filesystem",
            "volumeName": pv_name,
        },
        "status": {"accessModes": ["ReadWriteOnce"], "capacity": {"storage": size}, "phase": "Bound"},
    }


def required_affinity(*terms):
    """terms: each term is a list of (key, operator, values) or a dict term."""
    built = []
    for term in terms:
        if isinstance(term, dict):
            built.append(term)
            continue
        built.append({"matchExpressions": [
            {"key": k, "operator": op, **({"values": list(v)} if v is not None else {})}
            for k, op, v in term
        ]})
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": built}}}
