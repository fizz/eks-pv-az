"""relocate: move the EBS volume behind one claim to another zone.

The steps, in order (STEPS):

  retain           old PV: reclaim policy Retain, and record the attempt in its annotations
  stop             scale the owning StatefulSet or Deployment to 0
  wait-detached    the pods are gone, no VolumeAttachment, the EBS volume is available
  snapshot         snapshot the volume (tagged with the attempt and the owners' generations)
  wait-snapshot    the snapshot is completed
  create-volume    a copy in the target zone: same size, type, IOPS, throughput, encryption, key, tags
  wait-volume      the copy is available
  delete-claim     delete the claim; the old PV is Retain, so the old volume stays
  create-pv        a PV for the copy, Retain, pre-bound to the claim's namespace and name
  create-claim     the claim again, same name and spec, volumeName set to the new PV
  wait-bound       the claim is Bound to the new PV
  restore-reclaim  the new PV gets the old PV's reclaim policy (left out when that was Retain)
  start            scale the owners back to their replica counts
  tag-leftovers    tag the old volume and the snapshot with the volume that replaced them
  finish           mark the attempt done

Everything needed to continue is on the old PV (annotations) and on the EBS
resources (tags), so a rerun works out which steps are done and goes on from
there. Until delete-claim, a failure is rolled back: the owners are scaled
back up and the attempt's snapshot and volume are tagged abandoned, never
reused. After delete-claim the workload stays stopped and a rerun continues.
Nothing is ever deleted except the claim, once its data is in a completed
snapshot and a new volume.
"""

import copy
import json
import secrets
import time

from pvaz import marks
from pvaz.detect import read_state
from pvaz.executor import CommandError
from pvaz.owners import Refusal, resolve_owners
from pvaz.scheduling import UnsupportedSpec, node_problems, node_zone
from pvaz.verdict import assess, pod_claims, volume_zones

STEPS = ("retain", "stop", "wait-detached", "snapshot", "wait-snapshot", "create-volume", "wait-volume",
         "delete-claim", "create-pv", "create-claim", "wait-bound", "restore-reclaim", "start",
         "tag-leftovers", "finish")
ZONE_KEY = "topology.kubernetes.io/zone"
DEFAULT_TIMEOUT = 1800
POLL_INTERVAL = 5
IOPS_TYPES = ("gp3", "io1", "io2")
BINDING_ANNOTATIONS = ("pv.kubernetes.io/", "volume.kubernetes.io/", "volume.beta.kubernetes.io/")
OWNER_GENERATIONS = marks.key("owner-generations")
SOURCE_SNAPSHOT = marks.key("source-snapshot")


class StepFailed(Exception):
    pass


class Clock:
    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def stamp(self):
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


def tags_of(obj):
    return {t["Key"]: t["Value"] for t in obj.get("Tags") or []}


def tag_list(mapping):
    return [{"Key": k, "Value": v} for k, v in mapping.items()]


def new_volume_params(old, zone, snapshot_id, extra_tags):
    """CreateVolume parameters for a copy of `old` (a DescribeVolumes entry) in `zone`."""
    volume_type = old.get("VolumeType") or "gp2"
    params = {"AvailabilityZone": zone, "SnapshotId": snapshot_id, "Size": old["Size"], "VolumeType": volume_type}
    if volume_type in IOPS_TYPES and old.get("Iops"):
        params["Iops"] = old["Iops"]
    if volume_type == "gp3" and old.get("Throughput"):
        params["Throughput"] = old["Throughput"]
    if old.get("Encrypted"):
        params["Encrypted"] = True
        if old.get("KmsKeyId"):
            params["KmsKeyId"] = old["KmsKeyId"]
    if old.get("MultiAttachEnabled"):
        params["MultiAttachEnabled"] = True
    tags = {k: v for k, v in tags_of(old).items()
            if not k.startswith("aws:") and not k.startswith(marks.PREFIX + "/")}
    tags.update(extra_tags)
    params["TagSpecifications"] = [{"ResourceType": "volume", "Tags": tag_list(tags)}]
    return params


def claim_manifest(claim):
    """The claim as it must be created again: user metadata and spec, no binding state."""
    meta = claim["metadata"]
    out_meta = {"name": meta["name"], "namespace": meta["namespace"]}
    if meta.get("labels"):
        out_meta["labels"] = dict(meta["labels"])
    notes = {k: v for k, v in (meta.get("annotations") or {}).items() if not k.startswith(BINDING_ANNOTATIONS)}
    if notes:
        out_meta["annotations"] = notes
    if meta.get("ownerReferences"):
        out_meta["ownerReferences"] = copy.deepcopy(meta["ownerReferences"])
    spec = copy.deepcopy(claim["spec"])
    spec.pop("volumeName", None)
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": out_meta, "spec": spec}


def new_pv_manifest(old_pv, name, volume_id, zone, namespace, claim):
    old_spec = old_pv["spec"]
    csi = copy.deepcopy(old_spec["csi"])
    csi["volumeHandle"] = volume_id
    spec = {
        "accessModes": list(old_spec["accessModes"]),
        "capacity": dict(old_spec["capacity"]),
        "csi": csi,
        "persistentVolumeReclaimPolicy": "Retain",
        "claimRef": {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "namespace": namespace, "name": claim},
        "nodeAffinity": {"required": {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": ZONE_KEY, "operator": "In", "values": [zone]}]}]}},
    }
    for key in ("storageClassName", "volumeMode", "mountOptions"):
        if key in old_spec:
            spec[key] = copy.deepcopy(old_spec[key])
    old_meta = old_pv["metadata"]
    notes = {marks.SOURCE_PV: old_meta["name"]}
    provisioner = (old_meta.get("annotations") or {}).get("pv.kubernetes.io/provisioned-by")
    if provisioner:
        notes["pv.kubernetes.io/provisioned-by"] = provisioner
    meta = {"name": name, "annotations": notes}
    if old_meta.get("labels"):
        meta["labels"] = dict(old_meta["labels"])
    return {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": meta, "spec": spec}


def _zone_check(state, namespace, claim, pods, zone):
    where = "%s/%s" % (namespace, claim)
    probes = pods or [{"metadata": {"name": "-"}, "spec": {}}]
    try:
        fits = [n for n in state.nodes if node_zone(n) == zone
                and not any(node_problems(p, n) for p in probes)]
    except UnsupportedSpec as exc:
        raise Refusal("cannot evaluate %s: %s" % (where, exc))
    if not fits:
        raise Refusal("no node in %s can run the pod of %s" % (zone, where))
    for p in pods:
        for other in pod_claims(p):
            other_pv = state.pv_for_claim(namespace, other) if other != claim else None
            zones = volume_zones(other_pv) if other_pv else []
            if zones and zone not in zones:
                raise Refusal("pod %s also mounts %s, whose volume is in %s; it cannot run in %s"
                              % (p["metadata"]["name"], other, ", ".join(zones), zone))


class Relocation:
    def __init__(self, kube, ec2, clock=None, timeout=DEFAULT_TIMEOUT, interval=POLL_INTERVAL):
        self.kube, self.ec2 = kube, ec2
        self.clock = clock or Clock()
        self.timeout, self.interval = timeout, interval
        self.namespace = self.claim = self.old_pv = self.volume_id = self.target_zone = None
        self.from_zones, self.owners = [], []
        self.manifest = None
        self.original_policy = "Delete"
        self.attempt = self.snapshot_id = self.new_volume_id = self.new_pv = None
        self.resumed = False

    # ----- planning --------------------------------------------------------

    @classmethod
    def plan(cls, kube, ec2, namespace, claim, to=None, clock=None, timeout=DEFAULT_TIMEOUT, state=None):
        state = state or read_state(kube)
        r = cls(kube, ec2, clock, timeout)
        key = "%s/%s" % (namespace, claim)
        unfinished = [pv for pv in state.pvs
                      if marks.in_progress(pv) and marks.annotations(pv).get(marks.CLAIM) == key]
        if len(unfinished) > 1:
            raise Refusal("%s has more than one unfinished relocation: %s"
                          % (key, ", ".join(pv["metadata"]["name"] for pv in unfinished)))
        if unfinished:
            r._resume(unfinished[0], to)
        else:
            r._fresh(state, namespace, claim, to)
        return r

    def _resume(self, pv, to):
        notes = marks.annotations(pv)
        try:
            self.namespace, self.claim = notes[marks.CLAIM].split("/", 1)
            self.attempt = notes[marks.ATTEMPT]
            self.target_zone = notes[marks.TARGET_ZONE]
            self.volume_id = notes[marks.SOURCE_VOLUME]
            self.manifest = json.loads(notes[marks.CLAIM_MANIFEST])
            self.owners = json.loads(notes[marks.OWNERS])
        except (KeyError, ValueError) as exc:
            raise Refusal("the relocation annotations on PersistentVolume %s are incomplete (%s); "
                          "finish or undo it by hand" % (pv["metadata"]["name"], exc))
        if to and to != self.target_zone:
            raise Refusal("an unfinished relocation of %s/%s to %s exists (attempt %s); run without --to, "
                          "or with --to %s, to continue it" % (self.namespace, self.claim, self.target_zone,
                                                               self.attempt, self.target_zone))
        self.old_pv = pv["metadata"]["name"]
        self.original_policy = notes.get(marks.RECLAIM_POLICY) or "Delete"
        self.snapshot_id = notes.get(marks.SNAPSHOT)
        self.new_volume_id = notes.get(marks.NEW_VOLUME)
        self.new_pv = notes.get(marks.NEW_PV)
        self.from_zones = volume_zones(pv)
        self.resumed = True

    def _fresh(self, state, namespace, claim, to):
        where = "%s/%s" % (namespace, claim)
        verdict = assess(state, namespace, claim)
        if verdict.status == "missing":
            raise Refusal("claim %s was not found" % where)
        if verdict.pv is None:
            raise Refusal("%s: %s" % (where, verdict.reason))
        if verdict.volume_kind is None:
            raise Refusal("%s is not bound to an EBS volume" % where)
        if verdict.volume_kind == "in-tree":
            raise Refusal("%s uses an in-tree awsElasticBlockStore volume; only ebs.csi.aws.com volumes "
                          "can be relocated" % where)
        if verdict.status == "unevaluated":
            raise Refusal("%s: %s" % (where, verdict.reason))
        pods = state.claimants(namespace, claim)
        finished = sorted(p["metadata"]["name"] for p in state.pods
                          if p["metadata"].get("namespace") == namespace and claim in pod_claims(p)
                          and p not in pods)
        if finished:
            raise Refusal("finished pod %s still references %s, and a claim cannot be deleted while a pod "
                          "uses it; delete the pod and run again" % (", ".join(finished), where))
        if verdict.status == "unclaimed" and not to:
            raise Refusal("no pod uses the claim %s, so there is no zone to choose; pass --to" % where)
        if verdict.status == "ok" and not to:
            raise Refusal("%s is not stranded (%s); pass --to to move it anyway" % (where, verdict.reason))
        if to:
            if to in verdict.zones:
                raise Refusal("the volume of %s is already in %s" % (where, to))
            _zone_check(state, namespace, claim, pods, to)
            target = to
        elif not verdict.targets:
            raise Refusal("%s cannot be moved: %s" % (where, verdict.reason))
        else:
            target = verdict.targets[0]

        pv = state.pv(verdict.pv)
        pvc = state.pvc(namespace, claim)
        if ((pv["spec"].get("claimRef") or {}).get("uid")) != pvc["metadata"].get("uid"):
            raise Refusal("PersistentVolume %s is not bound to %s" % (verdict.pv, where))
        owners = resolve_owners(self.kube, pods)
        volume = self.ec2.describe_volume(verdict.volume_id)
        if volume is None:
            raise Refusal("EBS volume %s of %s was not found" % (verdict.volume_id, where))
        if volume.get("AvailabilityZone") not in verdict.zones:
            raise Refusal("EBS volume %s is in %s, but PersistentVolume %s says %s"
                          % (verdict.volume_id, volume.get("AvailabilityZone"), verdict.pv, ", ".join(verdict.zones)))

        self.namespace, self.claim = namespace, claim
        self.old_pv, self.volume_id = verdict.pv, verdict.volume_id
        self.from_zones, self.target_zone = verdict.zones, target
        self.owners = owners
        self.manifest = claim_manifest(pvc)
        self.original_policy = (marks.annotations(pv).get(marks.RECLAIM_POLICY)
                                or pv["spec"].get("persistentVolumeReclaimPolicy") or "Delete")

    def steps(self):
        return [s for s in STEPS if s != "restore-reclaim" or self.original_policy != "Retain"]

    # ----- reading state ---------------------------------------------------

    def _where(self):
        return "%s/%s" % (self.namespace, self.claim)

    def _old_pv(self):
        pv = self.kube.get("persistentvolume", self.old_pv)
        if pv is None:
            raise StepFailed("PersistentVolume %s is gone" % self.old_pv)
        return pv

    def _claim(self):
        return self.kube.get("persistentvolumeclaim", self.claim, namespace=self.namespace)

    def switched(self):
        """True once the claim no longer points at the old PV: from here on, no rollback."""
        claim = self._claim()
        if claim is None or (claim.get("metadata") or {}).get("deletionTimestamp"):
            return True
        return claim["spec"].get("volumeName") != self.old_pv

    def _owner(self, owner):
        obj = self.kube.get(owner["kind"].lower(), owner["name"], namespace=self.namespace)
        if obj is None:
            raise StepFailed("%s %s in %s was not found" % (owner["kind"], owner["name"], self.namespace))
        return obj

    def owner_generations(self):
        parts = []
        for owner in self.owners:
            obj = self._owner(owner)
            parts.append("%s/%s=%s" % (owner["kind"], owner["name"], obj["metadata"].get("generation", 0)))
        return ",".join(sorted(parts)) or "none"

    def _claimant_pods(self, finished_too=False):
        pods = self.kube.list("pods", namespace=self.namespace)
        return sorted(p["metadata"]["name"] for p in pods
                      if self.claim in pod_claims(p)
                      and (finished_too or (p.get("status") or {}).get("phase") not in ("Succeeded", "Failed")))

    def stale_reason(self, snapshot):
        """Why a snapshot of this attempt may miss writes, or None if it was taken after the last one."""
        for owner in self.owners:
            replicas = (self._owner(owner).get("spec") or {}).get("replicas")
            if replicas != 0:
                return "%s %s was scaled to %s after the snapshot" % (owner["kind"], owner["name"], replicas)
        recorded = tags_of(snapshot).get(OWNER_GENERATIONS)
        current = self.owner_generations()
        if recorded != current:
            return "the owners changed after the snapshot (%s, now %s)" % (recorded, current)
        pods = self._claimant_pods()
        if pods:
            return "pod %s uses the claim" % ", ".join(pods)
        return None

    def _snapshot(self, snapshot_id):
        found = self.ec2.call("describe-snapshots", {"SnapshotIds": [snapshot_id]}).get("Snapshots") or []
        if not found:
            raise StepFailed("snapshot %s was not found" % snapshot_id)
        return found[0]

    def _tagged(self, operation, key, extra_filters=()):
        filters = [{"Name": "tag:%s" % marks.ATTEMPT, "Values": [self.attempt]}] + list(extra_filters)
        params = {"Filters": filters}
        if operation == "describe-snapshots":
            params["OwnerIds"] = ["self"]
        items = self.ec2.call(operation, params).get(key) or []
        return [i for i in items if marks.ABANDONED not in tags_of(i)]

    def _volume(self, volume_id):
        volume = self.ec2.describe_volume(volume_id)
        if volume is None:
            raise StepFailed("EBS volume %s was not found" % volume_id)
        return volume

    def progress(self):
        """The steps of this attempt that are already done, worked out from the cluster and EC2."""
        done = set()
        if not self.attempt:
            return done
        notes = marks.annotations(self._old_pv())
        if notes.get(marks.ATTEMPT) != self.attempt:
            return done
        done.add("retain")
        if notes.get(marks.SNAPSHOT):
            done.update(("stop", "wait-detached", "snapshot"))
        if notes.get(marks.NEW_VOLUME):
            done.update(("wait-snapshot", "create-volume"))
        claim = self._claim()
        if claim is None or claim["spec"].get("volumeName") != self.old_pv:
            done.update(("wait-volume", "delete-claim"))
        new_pv_name = notes.get(marks.NEW_PV)
        if new_pv_name:
            done.add("create-pv")
        if claim is not None and new_pv_name and claim["spec"].get("volumeName") == new_pv_name:
            done.add("create-claim")
            if (claim.get("status") or {}).get("phase") == "Bound":
                done.add("wait-bound")
        if "wait-bound" in done:
            new_pv = self.kube.get("persistentvolume", new_pv_name)
            if new_pv and new_pv["spec"].get("persistentVolumeReclaimPolicy") == self.original_policy:
                done.add("restore-reclaim")
            if all((self._owner(o)["spec"].get("replicas") or 0) > 0 or not o["replicas"] for o in self.owners):
                done.add("start")
        if "start" in done and self.new_volume_id:
            old = self.ec2.describe_volume(self.volume_id)
            if old and tags_of(old).get(marks.RELOCATED_TO) == self.new_volume_id:
                done.add("tag-leftovers")
        if notes.get(marks.STATE) == "done":
            done.add("finish")
        return done

    # ----- writing ---------------------------------------------------------

    def _mark(self, values):
        self.kube.patch("persistentvolume", self.old_pv, {"metadata": {"annotations": values}})

    def _wait(self, what, check):
        deadline = self.clock.now() + self.timeout
        while True:
            result = check()
            if result:
                return result
            if self.clock.now() >= deadline:
                raise StepFailed("timed out after %ds waiting for %s" % (self.timeout, what))
            self.clock.sleep(self.interval)

    def _abandon(self, resource_ids):
        if resource_ids:
            self.ec2.call("create-tags", {"Resources": list(resource_ids),
                                          "Tags": [{"Key": marks.ABANDONED, "Value": self.attempt}]})

    def discard_stale_copy(self):
        """On a rerun before the switch: drop a snapshot (and its volume) that may miss writes."""
        if not self.snapshot_id or self.switched():
            return False
        reason = self.stale_reason(self._snapshot(self.snapshot_id))
        if reason is None:
            return False
        copies = [v["VolumeId"] for v in self._tagged("describe-volumes", "Volumes", [
            {"Name": "tag:%s" % SOURCE_SNAPSHOT, "Values": [self.snapshot_id]}])]
        self._abandon(sorted({self.snapshot_id, *copies, *([self.new_volume_id] if self.new_volume_id else [])}))
        self._mark({marks.SNAPSHOT: None, marks.NEW_VOLUME: None})
        self.snapshot_id = self.new_volume_id = None
        return reason

    def step_retain(self):
        self.attempt = self.clock.stamp()
        self.kube.patch("persistentvolume", self.old_pv, {
            "spec": {"persistentVolumeReclaimPolicy": "Retain"},
            "metadata": {"annotations": {
                marks.ATTEMPT: self.attempt,
                marks.CLAIM: self._where(),
                marks.TARGET_ZONE: self.target_zone,
                marks.SOURCE_VOLUME: self.volume_id,
                marks.CLAIM_MANIFEST: json.dumps(self.manifest, sort_keys=True),
                marks.OWNERS: json.dumps(self.owners, sort_keys=True),
                marks.RECLAIM_POLICY: self.original_policy,
                marks.STATE: "running",
            }}})

    def step_stop(self):
        for owner in self.owners:
            if (self._owner(owner).get("spec") or {}).get("replicas") != 0:
                self.kube.patch(owner["kind"].lower(), owner["name"], {"spec": {"replicas": 0}},
                                namespace=self.namespace)

    def step_wait_detached(self):
        def check():
            if self._claimant_pods():
                return False
            attachments = self.kube.list("volumeattachments")
            if any(va["spec"]["source"].get("persistentVolumeName") == self.old_pv for va in attachments):
                return False
            return self._volume(self.volume_id).get("State") == "available"
        self._wait("the pods of %s to stop and volume %s to detach" % (self._where(), self.volume_id), check)

    def step_snapshot(self):
        reusable = None
        for snapshot in self._tagged("describe-snapshots", "Snapshots"):
            if snapshot.get("State") == "error" or self.stale_reason(snapshot):
                self._abandon([snapshot["SnapshotId"]])
            elif reusable is None:
                reusable = snapshot
        if reusable is None:
            reusable = self.ec2.call("create-snapshot", {
                "VolumeId": self.volume_id,
                "Description": "pv-az copy of %s for %s" % (self.volume_id, self._where()),
                "TagSpecifications": [{"ResourceType": "snapshot", "Tags": tag_list({
                    marks.ATTEMPT: self.attempt,
                    marks.SOURCE_VOLUME: self.volume_id,
                    marks.CLAIM: self._where(),
                    OWNER_GENERATIONS: self.owner_generations(),
                })}]})
        self.snapshot_id = reusable["SnapshotId"]
        self._mark({marks.SNAPSHOT: self.snapshot_id})

    def step_wait_snapshot(self):
        def check():
            snapshot = self._snapshot(self.snapshot_id)
            if snapshot.get("State") == "error":
                raise StepFailed("snapshot %s failed: %s" % (self.snapshot_id, snapshot.get("StateMessage", "")))
            return snapshot.get("State") == "completed"
        self._wait("snapshot %s to complete" % self.snapshot_id, check)

    def step_create_volume(self):
        found = [v for v in self._tagged("describe-volumes", "Volumes",
                                         [{"Name": "tag:%s" % SOURCE_SNAPSHOT, "Values": [self.snapshot_id]}])
                 if v.get("State") in ("creating", "available", "in-use")]
        if found:
            volume = found[0]
        else:
            params = new_volume_params(self._volume(self.volume_id), self.target_zone, self.snapshot_id, {
                marks.ATTEMPT: self.attempt,
                marks.SOURCE_VOLUME: self.volume_id,
                SOURCE_SNAPSHOT: self.snapshot_id,
                marks.CLAIM: self._where(),
            })
            params["ClientToken"] = "pv-az-%s" % self.snapshot_id
            volume = self.ec2.call("create-volume", params)
        self.new_volume_id = volume["VolumeId"]
        self._mark({marks.NEW_VOLUME: self.new_volume_id})

    def step_wait_volume(self):
        def check():
            state = self._volume(self.new_volume_id).get("State")
            if state == "error":
                raise StepFailed("EBS volume %s failed to create" % self.new_volume_id)
            return state in ("available", "in-use")
        self._wait("EBS volume %s to become available" % self.new_volume_id, check)

    def step_delete_claim(self):
        claim = self._claim()
        if claim is None or claim["spec"].get("volumeName") != self.old_pv:
            return
        if not claim["metadata"].get("deletionTimestamp"):
            if self._old_pv()["spec"].get("persistentVolumeReclaimPolicy") != "Retain":
                raise StepFailed("PersistentVolume %s is no longer Retain; not deleting the claim" % self.old_pv)
            reason = self.stale_reason(self._snapshot(self.snapshot_id))
            if reason:
                raise StepFailed("snapshot %s may miss writes: %s" % (self.snapshot_id, reason))
            users = self._claimant_pods(finished_too=True)
            if users:
                raise StepFailed("pod %s still references the claim, so it cannot be deleted; delete the pod "
                                 "and run again" % ", ".join(users))
            self.kube.delete("persistentvolumeclaim", self.claim, namespace=self.namespace)

        def gone():
            current = self._claim()
            return current is None or current["spec"].get("volumeName") != self.old_pv
        self._wait("claim %s to be deleted" % self._where(), gone)

    def step_create_pv(self):
        name = self.new_pv or "pv-az-%s" % self.new_volume_id
        existing = self.kube.get("persistentvolume", name)
        if existing is None:
            self.kube.create(new_pv_manifest(self._old_pv(), name, self.new_volume_id, self.target_zone,
                                             self.namespace, self.claim))
        elif (existing["spec"].get("csi") or {}).get("volumeHandle") != self.new_volume_id:
            raise StepFailed("PersistentVolume %s exists and holds another volume" % name)
        self.new_pv = name
        self._mark({marks.NEW_PV: name})

    def step_create_claim(self):
        claim = self._claim()
        if claim is not None:
            if claim["spec"].get("volumeName") == self.new_pv:
                return
            raise StepFailed("claim %s exists again, bound to %s, not %s; the copy is on %s"
                             % (self._where(), claim["spec"].get("volumeName") or "nothing", self.new_pv,
                                self.new_volume_id))
        obj = copy.deepcopy(self.manifest)
        obj["spec"]["volumeName"] = self.new_pv
        self.kube.create(obj)

    def step_wait_bound(self):
        def bound():
            claim = self._claim()
            return (claim is not None and claim["spec"].get("volumeName") == self.new_pv
                    and (claim.get("status") or {}).get("phase") == "Bound")
        self._wait("claim %s to bind to %s" % (self._where(), self.new_pv), bound)

    def step_restore_reclaim(self):
        self.kube.patch("persistentvolume", self.new_pv,
                        {"spec": {"persistentVolumeReclaimPolicy": self.original_policy}})

    def _start_owners(self):
        for owner in self.owners:
            if owner["replicas"] and (self._owner(owner).get("spec") or {}).get("replicas") == 0:
                self.kube.patch(owner["kind"].lower(), owner["name"], {"spec": {"replicas": owner["replicas"]}},
                                namespace=self.namespace)

    def step_start(self):
        self._start_owners()

    def step_tag_leftovers(self):
        self.ec2.call("create-tags", {"Resources": [self.volume_id, self.snapshot_id], "Tags": tag_list({
            marks.RELOCATED_TO: self.new_volume_id, marks.CLAIM: self._where()})})

    def step_finish(self):
        self._mark({marks.STATE: "done"})

    def roll_back(self, step, error):
        """Undo an attempt that has not reached delete-claim. Raises StepFailed if part of it fails."""
        problems = []
        try:
            self._start_owners()
        except (StepFailed, CommandError) as exc:
            problems.append("restarting the owners: %s" % exc)
        if self.attempt:
            try:
                leftovers = [s["SnapshotId"] for s in self._tagged("describe-snapshots", "Snapshots")]
                leftovers += [v["VolumeId"] for v in self._tagged("describe-volumes", "Volumes")]
                self._abandon(leftovers)
            except (StepFailed, CommandError) as exc:
                problems.append("tagging the attempt's snapshot and volume abandoned: %s" % exc)
        try:
            cleared = {k: None for k in marks.PROGRESS_ANNOTATIONS if k != marks.RECLAIM_POLICY}
            cleared[marks.LAST_ABORT] = "%s at %s: %s" % (self.attempt, step, error)
            self._mark(cleared)
        except CommandError as exc:
            problems.append("clearing the attempt from PersistentVolume %s: %s" % (self.old_pv, exc))
        if problems:
            raise StepFailed("; ".join(problems))

    # ----- running ---------------------------------------------------------

    def report(self, applied, result, done, failed_step=None, error=None):
        return {
            "mode": "relocate",
            "namespace": self.namespace,
            "pvc": self.claim,
            "pv": self.old_pv,
            "volume_id": self.volume_id,
            "from_zones": self.from_zones,
            "target_zone": self.target_zone,
            "owners": self.owners,
            "attempt": self.attempt,
            "resumed": self.resumed,
            "snapshot": self.snapshot_id,
            "new_volume": self.new_volume_id,
            "new_pv": self.new_pv,
            "applied": applied,
            "result": result,
            "failed_step": failed_step,
            "error": error,
            "steps": [{"name": s, "done": s in done} for s in self.steps()],
        }

    def run(self, apply=False):
        done = self.progress()
        if not apply:
            return self.report(False, "planned", done)
        step = None
        try:
            if self.discard_stale_copy():
                done = self.progress()
            for step in self.steps():
                if step in done:
                    continue
                getattr(self, "step_" + step.replace("-", "_"))()
                done.add(step)
        except (StepFailed, CommandError) as exc:
            error = str(exc)
            try:
                if self.switched():
                    if "start" in done:
                        hint = "run again to continue"
                    else:
                        hint = "the workload stays stopped; run again to continue from %s" % step
                    return self.report(True, "failed", done, step, "%s; %s" % (error, hint))
                self.roll_back(step, error)
            except (StepFailed, CommandError) as second:
                return self.report(True, "failed", done, step, "%s; then: %s; run again to continue"
                                   % (error, second))
            return self.report(True, "rolled-back", done, step, error)
        return self.report(True, "done", done)


def refusal_report(namespace, claim, error):
    return {"mode": "relocate", "namespace": namespace, "pvc": claim, "applied": False, "result": "refused",
            "error": error}


def render(report):
    where = "%s/%s" % (report.get("namespace"), report.get("pvc"))
    if report["result"] == "refused" or "pv" not in report:
        # No plan was made: a refusal, or a command that failed while planning (heal reports it as failed).
        return "%s %s\n  why: %s\n" % (report["result"].upper(), where, report.get("error"))
    def field(label, value):
        return "  %-11s %s" % (label + ":", value)

    lines = ["%s %s" % (report["result"].upper(), where),
             field("pv", report["pv"]),
             field("volume", "%s in %s -> %s" % (report["volume_id"], ", ".join(report["from_zones"]),
                                                 report["target_zone"])),
             field("owners", ", ".join("%s/%s (%d)" % (o["kind"], o["name"], o["replicas"])
                                       for o in report["owners"]) or "none")]
    if report.get("attempt"):
        lines.append(field("attempt", report["attempt"] + (" (resumed)" if report.get("resumed") else "")))
    for key in ("snapshot", "new_volume", "new_pv"):
        if report.get(key):
            lines.append(field(key.replace("_", " "), report[key]))
    lines.append("  steps:")
    for s in report["steps"]:
        mark = "x" if s["done"] else ("!" if s["name"] == report.get("failed_step") else " ")
        lines.append("    [%s] %s" % (mark, s["name"]))
    if report.get("error"):
        lines.append(field("error", report["error"]))
    if not report["applied"]:
        lines.append("dry run: nothing was changed. Run again with --apply to carry it out.")
    return "\n".join(lines) + "\n"
