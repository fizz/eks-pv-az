"""A fake cluster and EC2 account behind the executor interface.

FakeWorld.run() takes the same argv the real executor would run, answers from
JSON fixtures, and changes its state the way the real systems would:

- Scaling a StatefulSet or Deployment to 0 removes its pods after a read or
  two, then detaches their volumes.
- Scaling a workload back up counts as writes to the volumes it mounts. A
  StatefulSet whose claim is missing gets a new, empty claim from its
  template, as the real controller does.
- Deleting a claim whose PersistentVolume has reclaim policy Delete deletes
  the EBS volume.
- Snapshots and volumes start pending/creating and finish after some reads.

Each call is recorded as a short summary in `ops`, in order. Faults can be
injected: an error the tool sees, or Interrupted, which stands for the
process being killed and is not an Exception, so the tool cannot clean up.
"""

import copy
import json

from pvaz.executor import CommandError
from tests.builders import load_fixture

RESOURCES = {
    "node": "nodes", "nodes": "nodes",
    "pv": "persistentvolumes", "persistentvolume": "persistentvolumes", "persistentvolumes": "persistentvolumes",
    "pvc": "persistentvolumeclaims", "persistentvolumeclaim": "persistentvolumeclaims",
    "persistentvolumeclaims": "persistentvolumeclaims",
    "pod": "pods", "pods": "pods",
    "statefulset": "statefulsets", "statefulsets": "statefulsets",
    "deployment": "deployments", "deployments": "deployments",
    "replicaset": "replicasets", "replicasets": "replicasets",
    "volumeattachment": "volumeattachments", "volumeattachments": "volumeattachments",
}
KINDS = {"PersistentVolume": "persistentvolumes", "PersistentVolumeClaim": "persistentvolumeclaims"}
CLUSTER_SCOPED = {"nodes", "persistentvolumes", "volumeattachments"}


class Interrupted(BaseException):
    """The process died here."""


class FakeClock:
    """now() and sleep() without waiting; stamp() gives a new attempt id each call."""

    def __init__(self):
        self.t = 0.0
        self.stamps = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def stamp(self):
        self.stamps += 1
        return "20261125T1000%02dZ-test%02d" % (self.stamps, self.stamps)


def merge_patch(target, patch):
    """RFC 7386 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def tags_of(obj):
    return {t["Key"]: t["Value"] for t in obj.get("Tags") or []}


class FakeWorld:
    def __init__(self, cluster="cluster.json", ec2="ec2.json", pod_linger=1, detach_polls=1,
                 snapshot_polls=2, volume_polls=1, bind_polls=1):
        doc = load_fixture(cluster) if isinstance(cluster, str) else copy.deepcopy(cluster)
        self.k8s = {resource: [] for resource in set(RESOURCES.values())}
        for resource, listing in doc.items():
            self.k8s[resource] = copy.deepcopy(listing["items"])
        ec2_doc = load_fixture(ec2) if isinstance(ec2, str) else copy.deepcopy(ec2)
        self.volumes = {v["VolumeId"]: v for v in copy.deepcopy(ec2_doc["Volumes"])}
        for v in self.volumes.values():
            v.setdefault("_generation", 0)
        self.snapshots = {}
        self.pod_linger, self.detach_polls = pod_linger, detach_polls
        self.snapshot_polls, self.volume_polls, self.bind_polls = snapshot_polls, volume_polls, bind_polls
        self.ops = []
        self.contexts = set()
        self.regions = set()
        self.faults = []
        self.deleted_volumes = []
        self.empty_claims = []
        self.client_tokens = {}
        self._dying_pods = {}       # pod key -> reads left
        self._detaching = {}        # pv name -> reads left
        self._pending_binds = {}    # (ns, pvc) -> reads left
        self._serial = 0

    # ----- fault injection -------------------------------------------------

    def fail(self, op_prefix, stderr="An error occurred (InternalError)", nth=1):
        self.faults.append({"prefix": op_prefix, "nth": nth, "kind": "error", "stderr": stderr})

    def interrupt(self, op_prefix, nth=1, after=False):
        self.faults.append({"prefix": op_prefix, "nth": nth, "kind": "interrupt", "after": after})

    def _fault_for(self, summary):
        for fault in self.faults:
            if summary.startswith(fault["prefix"]):
                fault["nth"] -= 1
                if fault["nth"] == 0:
                    self.faults.remove(fault)
                    return fault
        return None

    # ----- queries for tests -----------------------------------------------

    def mutations(self):
        return [op for op in self.ops
                if not op.startswith(("kubectl get", "aws describe-"))]

    def obj(self, resource, name, namespace=None):
        for item in self.k8s[RESOURCES[resource]]:
            meta = item["metadata"]
            if meta["name"] == name and (namespace is None or meta.get("namespace") == namespace):
                return item
        return None

    def volume_for_claim(self, namespace, name):
        claim = self.obj("pvc", name, namespace)
        pv = self.obj("pv", claim["spec"]["volumeName"])
        return pv["spec"]["csi"]["volumeHandle"]

    # ----- executor --------------------------------------------------------

    def run(self, argv, stdin=None):
        argv = list(argv)
        summary = self._summary(argv, stdin)
        self.ops.append(summary)
        fault = self._fault_for(summary)
        if fault and fault["kind"] == "error":
            raise CommandError(argv, 254, fault["stderr"])
        if fault and fault["kind"] == "interrupt" and not fault["after"]:
            raise Interrupted(summary)
        if argv[0] == "kubectl":
            out = self._kubectl(argv[1:], stdin)
        elif argv[:2] == ["aws", "ec2"]:
            out = self._aws(argv[2:])
        else:
            raise AssertionError("unexpected program: %r" % argv)
        if fault and fault["kind"] == "interrupt":
            raise Interrupted(summary)
        return out

    def _summary(self, argv, stdin):
        if argv[0] == "kubectl":
            args = self._strip_kube_globals(argv[1:])[2]
            verb = args[0]
            if verb == "create":
                obj = json.loads(stdin)
                return "kubectl create %s %s" % (obj["kind"], obj["metadata"]["name"])
            if verb == "get" and (len(args) < 3 or args[2].startswith("-")):
                return "kubectl get %s" % RESOURCES[args[1]]
            return "kubectl %s %s %s" % (verb, RESOURCES[args[1]], args[2])
        op = argv[2]
        params = json.loads(argv[argv.index("--cli-input-json") + 1])
        key = {"create-snapshot": params.get("VolumeId"),
               "create-volume": params.get("AvailabilityZone"),
               "create-tags": ",".join(params.get("Resources") or [])}.get(op, "")
        return ("aws %s %s" % (op, key)).strip()

    @staticmethod
    def _collection(obj):
        if obj["kind"] == "PersistentVolume":
            return "/api/v1/persistentvolumes"
        if obj["kind"] == "PersistentVolumeClaim":
            return "/api/v1/namespaces/%s/persistentvolumeclaims" % obj["metadata"]["namespace"]
        raise AssertionError("the tool created a %s" % obj["kind"])

    @staticmethod
    def _strip_kube_globals(args):
        context = namespace = None
        args = list(args)
        while args and args[0] in ("--context", "-n"):
            if args[0] == "--context":
                context = args[1]
            else:
                namespace = args[1]
            args = args[2:]
        return context, namespace, args

    # ----- kubectl ---------------------------------------------------------

    def _kubectl(self, args, stdin):
        context, namespace, args = self._strip_kube_globals(args)
        self.contexts.add(context)
        verb = args[0]
        if verb == "get":
            return self._get(args[1:], namespace)
        if verb == "patch":
            resource, name = RESOURCES[args[1]], args[2]
            assert args[3:5] == ["--type", "merge"], args
            self._patch(resource, name, namespace, json.loads(args[6]))
            return ""
        if verb == "create":
            obj = json.loads(stdin)
            assert args[1] == "--raw" and args[3:] == ["-f", "-"], args
            assert args[2] == self._collection(obj), (args[2], obj["kind"])
            return json.dumps(self._create(obj))
        if verb == "delete":
            resource, name = RESOURCES[args[1]], args[2]
            if resource != "persistentvolumeclaims":
                raise AssertionError("the tool deleted a %s" % resource)
            self._delete_claim(namespace, name)
            return ""
        raise AssertionError("unexpected kubectl verb %r" % verb)

    def _items(self, resource, namespace, all_namespaces=False):
        if resource == "pods":
            self._advance_pods()
        if resource == "volumeattachments":
            self._advance_detach()
        if resource == "persistentvolumeclaims":
            self._advance_binds()
        items = self.k8s[resource]
        if resource in CLUSTER_SCOPED or all_namespaces:
            return items
        return [i for i in items if i["metadata"].get("namespace") == (namespace or "default")]

    def _get(self, args, namespace):
        resource = RESOURCES[args[0]]
        rest = args[1:]
        if rest and not rest[0].startswith("-"):
            name = rest[0]
            if resource == "persistentvolumes":
                self._advance_binds()
            for item in self._items(resource, namespace):
                if item["metadata"]["name"] == name:
                    return json.dumps(item)
            if "--ignore-not-found" in rest:
                return ""
            raise CommandError(["kubectl"], 1, 'Error from server (NotFound): %s "%s" not found' % (resource, name))
        items = self._items(resource, namespace, "--all-namespaces" in rest)
        return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})

    def _find(self, resource, name, namespace):
        for item in self.k8s[resource]:
            meta = item["metadata"]
            if meta["name"] == name and (resource in CLUSTER_SCOPED or meta.get("namespace") == namespace):
                return item
        raise CommandError(["kubectl"], 1, 'Error from server (NotFound): %s "%s" not found' % (resource, name))

    def _patch(self, resource, name, namespace, patch):
        item = self._find(resource, name, namespace)
        before = (item.get("spec") or {}).get("replicas")
        before_spec = copy.deepcopy(item.get("spec"))
        patched = merge_patch(item, patch)
        item.clear()
        item.update(patched)
        if resource in ("statefulsets", "deployments"):
            if item.get("spec") != before_spec:
                item["metadata"]["generation"] = item["metadata"].get("generation", 1) + 1
            after = item["spec"].get("replicas")
            if after == 0 and before != 0:
                self._stop_workload(resource, item)
            if after and not before:
                self._start_workload(resource, item)

    def _owned_pods(self, resource, workload):
        name = workload["metadata"]["name"]
        ns = workload["metadata"]["namespace"]
        owners = {name}
        if resource == "deployments":
            owners = {rs["metadata"]["name"] for rs in self.k8s["replicasets"]
                      if any(o["kind"] == "Deployment" and o["name"] == name
                             for o in rs["metadata"].get("ownerReferences") or [])}
        kind = "StatefulSet" if resource == "statefulsets" else "ReplicaSet"
        return [p for p in self.k8s["pods"] if p["metadata"]["namespace"] == ns and any(
            o["kind"] == kind and o["name"] in owners for o in p["metadata"].get("ownerReferences") or [])]

    def _stop_workload(self, resource, workload):
        for p in self._owned_pods(resource, workload):
            self._dying_pods[(p["metadata"]["namespace"], p["metadata"]["name"])] = self.pod_linger

    def _advance_pods(self):
        for key in list(self._dying_pods):
            if self._dying_pods[key] > 0:
                self._dying_pods[key] -= 1
                continue
            del self._dying_pods[key]
            gone = [p for p in self.k8s["pods"]
                    if (p["metadata"]["namespace"], p["metadata"]["name"]) == key]
            for p in gone:
                self.k8s["pods"].remove(p)
                for volume in p["spec"].get("volumes") or []:
                    claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
                    pvc = claim and self.obj("pvc", claim, key[0])
                    if pvc and pvc["spec"].get("volumeName"):
                        self._detaching[pvc["spec"]["volumeName"]] = self.detach_polls

    def _advance_detach(self):
        for pv_name in list(self._detaching):
            if self._detaching[pv_name] > 0:
                self._detaching[pv_name] -= 1
                continue
            del self._detaching[pv_name]
            self.k8s["volumeattachments"] = [
                va for va in self.k8s["volumeattachments"]
                if va["spec"]["source"].get("persistentVolumeName") != pv_name]
            pv = self.obj("pv", pv_name)
            volume = self.volumes.get(pv["spec"]["csi"]["volumeHandle"]) if pv else None
            if volume:
                volume["Attachments"] = []
                volume["State"] = "available"

    def _start_workload(self, resource, workload):
        ns = workload["metadata"]["namespace"]
        claims = []
        if resource == "statefulsets":
            for template in workload["spec"].get("volumeClaimTemplates") or []:
                for ordinal in range(workload["spec"]["replicas"]):
                    claim_name = "%s-%s-%d" % (template["metadata"]["name"], workload["metadata"]["name"], ordinal)
                    claims.append(claim_name)
                    if self.obj("pvc", claim_name, ns) is None:
                        self.empty_claims.append(claim_name)
                        self.k8s["persistentvolumeclaims"].append({
                            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
                            "metadata": {"name": claim_name, "namespace": ns, "uid": self._uid("pvc")},
                            "spec": copy.deepcopy(template["spec"]), "status": {"phase": "Pending"}})
        for volume in workload["spec"]["template"]["spec"].get("volumes") or []:
            claim_name = (volume.get("persistentVolumeClaim") or {}).get("claimName")
            if claim_name:
                claims.append(claim_name)
        for claim_name in claims:
            pvc = self.obj("pvc", claim_name, ns)
            pv = pvc and pvc["spec"].get("volumeName") and self.obj("pv", pvc["spec"]["volumeName"])
            if pv and pv["spec"]["csi"]["volumeHandle"] in self.volumes:
                self.volumes[pv["spec"]["csi"]["volumeHandle"]]["_generation"] += 1

    def _uid(self, prefix):
        self._serial += 1
        return "%s-%04d" % (prefix, self._serial)

    def _create(self, obj):
        resource = KINDS[obj["kind"]]
        meta = obj["metadata"]
        for item in self.k8s[resource]:
            if item["metadata"]["name"] == meta["name"] and item["metadata"].get("namespace") == meta.get("namespace"):
                raise CommandError(["kubectl"], 1, 'Error from server (AlreadyExists): %s "%s" already exists'
                                   % (resource, meta["name"]))
        obj = copy.deepcopy(obj)
        obj["metadata"]["uid"] = self._uid(resource[:3])
        if resource == "persistentvolumes":
            obj["status"] = {"phase": "Available"}
        else:
            obj["status"] = {"phase": "Pending"}
            self._pending_binds[(meta["namespace"], meta["name"])] = self.bind_polls
        self.k8s[resource].append(obj)
        return obj

    def _advance_binds(self):
        for key in list(self._pending_binds):
            if self._pending_binds[key] > 0:
                self._pending_binds[key] -= 1
                continue
            claim = self.obj("pvc", key[1], key[0])
            if claim is None:
                del self._pending_binds[key]
                continue
            pv = self.obj("pv", claim["spec"].get("volumeName") or "")
            if pv is None:
                continue
            ref = pv["spec"].get("claimRef")
            if ref and (ref.get("namespace"), ref.get("name")) != key:
                continue
            if ref and ref.get("uid") and ref["uid"] != claim["metadata"]["uid"]:
                continue
            if pv["spec"].get("storageClassName", "") != claim["spec"].get("storageClassName", ""):
                continue
            del self._pending_binds[key]
            pv["spec"]["claimRef"] = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "name": key[1],
                                      "namespace": key[0], "uid": claim["metadata"]["uid"]}
            pv["status"] = {"phase": "Bound"}
            claim["status"] = {"phase": "Bound", "capacity": dict(pv["spec"]["capacity"]),
                               "accessModes": list(pv["spec"]["accessModes"])}

    def _delete_claim(self, namespace, name):
        claim = self._find("persistentvolumeclaims", name, namespace)
        users = [p for p in self.k8s["pods"] if p["metadata"]["namespace"] == namespace and any(
            (v.get("persistentVolumeClaim") or {}).get("claimName") == name for v in p["spec"].get("volumes") or [])]
        if users:
            claim["metadata"]["deletionTimestamp"] = "2026-11-25T10:00:00Z"
            return
        self.k8s["persistentvolumeclaims"].remove(claim)
        pv = self.obj("pv", claim["spec"].get("volumeName") or "")
        if pv is None:
            return
        if pv["spec"].get("persistentVolumeReclaimPolicy") == "Delete":
            self.k8s["persistentvolumes"].remove(pv)
            volume_id = pv["spec"]["csi"]["volumeHandle"]
            self.deleted_volumes.append(volume_id)
            self.volumes[volume_id]["State"] = "deleted"
        else:
            pv["status"] = {"phase": "Released"}

    # ----- aws ec2 ---------------------------------------------------------

    def _aws(self, args):
        op = args[0]
        if "--region" in args:
            self.regions.add(args[args.index("--region") + 1])
        params = json.loads(args[args.index("--cli-input-json") + 1])
        handler = {
            "describe-volumes": self._describe_volumes,
            "describe-snapshots": self._describe_snapshots,
            "create-snapshot": self._create_snapshot,
            "create-volume": self._create_volume,
            "create-tags": self._create_tags,
        }.get(op)
        if handler is None:
            raise AssertionError("the tool called aws ec2 %s" % op)
        result = handler(params)
        return json.dumps(result) if result is not None else ""

    @staticmethod
    def _filter(objects, filters):
        out = []
        for obj in objects:
            tags = tags_of(obj)
            keep = True
            for f in filters or []:
                name, values = f["Name"], f["Values"]
                if name.startswith("tag:"):
                    keep &= tags.get(name[4:]) in values
                elif name == "tag-key":
                    keep &= any(k in values for k in tags)
                elif name == "status":
                    keep &= obj["State"] in values
                elif name == "volume-id":
                    keep &= obj.get("VolumeId") in values
                else:
                    raise AssertionError("filter %s not faked" % name)
            if keep:
                out.append(obj)
        return out

    @staticmethod
    def _public(obj):
        return {k: v for k, v in obj.items() if not k.startswith("_")}

    def _tick(self, obj, final):
        if obj["_polls"] > 0:
            obj["_polls"] -= 1
        else:
            obj["State"] = final
            if "Progress" in obj:
                obj["Progress"] = "100%"

    def _describe_volumes(self, params):
        if params.get("VolumeIds"):
            found = []
            for volume_id in params["VolumeIds"]:
                volume = self.volumes.get(volume_id)
                if volume is None or volume["State"] == "deleted":
                    raise CommandError(["aws"], 254, "An error occurred (InvalidVolume.NotFound) when calling the "
                                                     "DescribeVolumes operation: The volume '%s' does not exist."
                                       % volume_id)
                found.append(volume)
        else:
            found = self._filter([v for v in self.volumes.values() if v["State"] != "deleted"],
                                 params.get("Filters"))
        for volume in found:
            if volume["State"] == "creating":
                self._tick(volume, "available")
        return {"Volumes": [self._public(v) for v in found]}

    def _describe_snapshots(self, params):
        if params.get("SnapshotIds"):
            found = []
            for snapshot_id in params["SnapshotIds"]:
                if snapshot_id not in self.snapshots:
                    raise CommandError(["aws"], 254, "An error occurred (InvalidSnapshot.NotFound)")
                found.append(self.snapshots[snapshot_id])
        else:
            assert params.get("OwnerIds") == ["self"], params
            found = self._filter(self.snapshots.values(), params.get("Filters"))
        for snapshot in found:
            if snapshot["State"] == "pending":
                self._tick(snapshot, "completed")
        return {"Snapshots": [self._public(s) for s in found]}

    @staticmethod
    def _spec_tags(params, resource_type):
        for spec in params.get("TagSpecifications") or []:
            assert spec["ResourceType"] == resource_type, spec
            return [dict(t) for t in spec["Tags"]]
        return []

    def _create_snapshot(self, params):
        volume = self.volumes.get(params["VolumeId"])
        if volume is None or volume["State"] == "deleted":
            raise CommandError(["aws"], 254, "An error occurred (InvalidVolume.NotFound)")
        snapshot_id = "snap-0%016x" % (len(self.snapshots) + 1)
        snapshot = {
            "Description": params.get("Description", ""),
            "Encrypted": volume["Encrypted"],
            "OwnerId": "111122223333",
            "Progress": "0%",
            "SnapshotId": snapshot_id,
            "StartTime": "2026-11-25T10:00:00+00:00",
            "State": "pending",
            "VolumeId": volume["VolumeId"],
            "VolumeSize": volume["Size"],
            "Tags": self._spec_tags(params, "snapshot"),
            "_polls": self.snapshot_polls,
            "_consistent": volume["State"] == "available",
            "_generation": volume["_generation"],
        }
        if volume.get("KmsKeyId"):
            snapshot["KmsKeyId"] = volume["KmsKeyId"]
        self.snapshots[snapshot_id] = snapshot
        return self._public(snapshot)

    def _create_volume(self, params):
        token = params.get("ClientToken")
        if token and token in self.client_tokens:
            return self._public(self.volumes[self.client_tokens[token]])
        snapshot = self.snapshots.get(params.get("SnapshotId"))
        if snapshot is None:
            raise CommandError(["aws"], 254, "An error occurred (InvalidSnapshot.NotFound)")
        if snapshot["State"] != "completed":
            raise CommandError(["aws"], 254, "An error occurred (IncorrectState): snapshot is pending")
        volume_type = params.get("VolumeType", "gp2")
        if "Throughput" in params and volume_type != "gp3":
            raise CommandError(["aws"], 254, "An error occurred (InvalidParameterCombination): Throughput")
        if "Iops" in params and volume_type not in ("gp3", "io1", "io2"):
            raise CommandError(["aws"], 254, "An error occurred (InvalidParameterCombination): Iops")
        if params.get("KmsKeyId") and not params.get("Encrypted"):
            raise CommandError(["aws"], 254, "An error occurred (InvalidParameterDependency): KmsKeyId")
        if any(t["Key"].startswith("aws:") for t in self._spec_tags(params, "volume")):
            raise CommandError(["aws"], 254, "An error occurred (InvalidParameterValue): aws: tag prefix")
        volume_id = "vol-0%016x" % (0xf00 + len(self.volumes))
        volume = {
            "Attachments": [],
            "AvailabilityZone": params["AvailabilityZone"],
            "CreateTime": "2026-11-25T10:05:00+00:00",
            "Encrypted": bool(params.get("Encrypted") or snapshot["Encrypted"]),
            "Size": params.get("Size", snapshot["VolumeSize"]),
            "SnapshotId": snapshot["SnapshotId"],
            "State": "creating",
            "VolumeId": volume_id,
            "Iops": params.get("Iops", 3000),
            "Tags": self._spec_tags(params, "volume"),
            "VolumeType": volume_type,
            "MultiAttachEnabled": False,
            "_polls": self.volume_polls,
            "_generation": snapshot["_generation"],
            "_from_consistent_snapshot": snapshot["_consistent"],
        }
        if volume["Encrypted"]:
            volume["KmsKeyId"] = params.get("KmsKeyId") or snapshot.get("KmsKeyId")
        if volume_type == "gp3":
            volume["Throughput"] = params.get("Throughput", 125)
        self.volumes[volume_id] = volume
        if token:
            self.client_tokens[token] = volume_id
        return self._public(volume)

    def _create_tags(self, params):
        for resource_id in params["Resources"]:
            target = self.volumes.get(resource_id) or self.snapshots.get(resource_id)
            if target is None:
                raise CommandError(["aws"], 254, "An error occurred (InvalidID)")
            current = tags_of(target)
            for tag in params["Tags"]:
                current[tag["Key"]] = tag["Value"]
            target["Tags"] = [{"Key": k, "Value": v} for k, v in current.items()]
        return None
