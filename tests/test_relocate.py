import io
import json
import unittest

from pvaz import relocate as pvaz_relocate
from pvaz.cli import main
from tests.fake import FakeClock, FakeWorld, tags_of

OLD_PV = "pvc-5f0c2a9e-1d2b-4c3a-9e8f-0a1b2c3d4e5f"
OLD_VOLUME = "vol-0aaa1111bbbb2222c"
SNAPSHOT = "snap-00000000000000001"
NEW_VOLUME = "vol-00000000000000f03"
NEW_PV = "pv-az-vol-00000000000000f03"
KMS = "arn:aws:kms:us-east-1:111122223333:key/1a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d"

STEPS = ["retain", "stop", "wait-detached", "snapshot", "wait-snapshot", "create-volume", "wait-volume",
         "delete-claim", "create-pv", "create-claim", "wait-bound", "restore-reclaim", "start",
         "tag-leftovers", "finish"]

APPLY_MUTATIONS = [
    "kubectl patch persistentvolumes " + OLD_PV,           # Retain + record the attempt
    "kubectl patch statefulsets prometheus",               # scale to 0
    "aws create-snapshot " + OLD_VOLUME,
    "kubectl patch persistentvolumes " + OLD_PV,           # record the snapshot id
    "aws create-volume us-east-1b",
    "kubectl patch persistentvolumes " + OLD_PV,           # record the new volume id
    "kubectl delete persistentvolumeclaims data-prometheus-0",
    "kubectl create PersistentVolume " + NEW_PV,
    "kubectl patch persistentvolumes " + OLD_PV,           # record the new PV name
    "kubectl create PersistentVolumeClaim data-prometheus-0",
    "kubectl patch persistentvolumes " + NEW_PV,           # reclaim policy back to Delete
    "kubectl patch statefulsets prometheus",               # scale back to 1
    "aws create-tags %s,%s" % (OLD_VOLUME, SNAPSHOT),
    "kubectl patch persistentvolumes " + OLD_PV,           # state done
]


def relocate(world, *extra, clock=None):
    out = io.StringIO()
    code = main(["relocate", "--context", "my-cluster", "--region", "us-east-1", "--namespace", "monitoring",
                 "--pvc", "data-prometheus-0", "--output", "json"] + list(extra),
                executor=world, out=out, clock=clock or FakeClock())
    text = out.getvalue()
    return code, (json.loads(text) if text.strip() else None)


def assert_relocated(test, world, zone="us-east-1b"):
    """The end state every successful relocation must reach."""
    claim = world.obj("pvc", "data-prometheus-0", "monitoring")
    test.assertEqual(claim["status"]["phase"], "Bound")
    new_pv = world.obj("pv", claim["spec"]["volumeName"])
    test.assertEqual(new_pv["status"]["phase"], "Bound")
    new_volume = world.volumes[new_pv["spec"]["csi"]["volumeHandle"]]
    test.assertEqual(new_volume["AvailabilityZone"], zone)
    test.assertEqual(new_pv["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"][0]["matchExpressions"],
                     [{"key": "topology.kubernetes.io/zone", "operator": "In", "values": [zone]}])
    # No data lost: the copy was taken with the volume detached, after the last write to it.
    # (The workload writes to the new volume once it is started again.)
    test.assertTrue(new_volume["_from_consistent_snapshot"])
    snapshot = world.snapshots[new_volume["SnapshotId"]]
    test.assertEqual(snapshot["_generation"], world.volumes[OLD_VOLUME]["_generation"])
    # Nothing deleted, nothing provisioned empty, workload back.
    test.assertEqual(world.deleted_volumes, [])
    test.assertEqual(world.empty_claims, [])
    test.assertEqual(world.volumes[OLD_VOLUME]["State"], "available")
    test.assertEqual(world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"], 1)
    old_pv = world.obj("pv", OLD_PV)
    test.assertEqual(old_pv["spec"]["persistentVolumeReclaimPolicy"], "Retain")
    test.assertEqual(old_pv["metadata"]["annotations"]["pv-az/state"], "done")
    test.assertEqual(tags_of(world.volumes[OLD_VOLUME])["pv-az/relocated-to"], new_volume["VolumeId"])
    test.assertEqual(tags_of(snapshot)["pv-az/relocated-to"], new_volume["VolumeId"])
    return claim, new_pv, new_volume


class DryRunTest(unittest.TestCase):
    def test_dry_run_is_the_default_and_changes_nothing(self):
        world = FakeWorld()
        code, report = relocate(world)
        self.assertEqual(code, 0)
        self.assertEqual(world.mutations(), [])
        self.assertEqual(report["result"], "planned")
        self.assertFalse(report["applied"])

    def test_plan_lists_every_step_in_order(self):
        code, report = relocate(FakeWorld())
        self.assertEqual([s["name"] for s in report["steps"]], STEPS)
        self.assertEqual([s["done"] for s in report["steps"]], [False] * len(STEPS))
        self.assertEqual(report["target_zone"], "us-east-1b")
        self.assertEqual(report["from_zones"], ["us-east-1a"])
        self.assertEqual(report["volume_id"], OLD_VOLUME)
        self.assertEqual(report["owners"], [{"kind": "StatefulSet", "name": "prometheus", "replicas": 1}])

    def test_text_dry_run_says_nothing_changed(self):
        out = io.StringIO()
        code = main(["relocate", "--namespace", "monitoring", "--pvc", "data-prometheus-0"],
                    executor=FakeWorld(), out=out, clock=FakeClock())
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())
        self.assertIn("--apply", out.getvalue())
        self.assertIn("us-east-1b", out.getvalue())

    def test_text_report_lines_up_its_values(self):
        out = io.StringIO()
        main(["relocate", "--namespace", "monitoring", "--pvc", "data-prometheus-0", "--apply"],
             executor=FakeWorld(), out=out, clock=FakeClock())
        fields = [line for line in out.getvalue().splitlines()
                  if line.startswith("  ") and not line.startswith("    ") and line.strip() != "steps:"]
        self.assertIn("new volume: vol-00000000000000f03", [" ".join(f.split()) for f in fields])
        columns = {len(f) - len(f.split(":", 1)[1].lstrip()) for f in fields}
        self.assertEqual(len(columns), 1, "\n".join(fields))

    def test_restore_reclaim_step_is_left_out_when_the_old_policy_was_retain(self):
        world = FakeWorld()
        world.obj("pv", OLD_PV)["spec"]["persistentVolumeReclaimPolicy"] = "Retain"
        code, report = relocate(world)
        self.assertNotIn("restore-reclaim", [s["name"] for s in report["steps"]])


class ApplyTest(unittest.TestCase):
    def test_apply_runs_the_steps_in_order(self):
        world = FakeWorld()
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["result"], "done")
        self.assertEqual(world.mutations(), APPLY_MUTATIONS)

    def test_apply_reaches_the_relocated_state(self):
        world = FakeWorld()
        relocate(world, "--apply")
        claim, new_pv, new_volume = assert_relocated(self, world)
        self.assertEqual(new_pv["metadata"]["name"], NEW_PV)

    def test_new_volume_matches_the_old_one(self):
        world = FakeWorld()
        relocate(world, "--apply")
        new_volume = world.volumes[NEW_VOLUME]
        self.assertEqual((new_volume["VolumeType"], new_volume["Size"], new_volume["Iops"],
                          new_volume["Throughput"], new_volume["Encrypted"], new_volume["KmsKeyId"]),
                         ("gp3", 100, 6000, 250, True, KMS))
        self.assertEqual(new_volume["SnapshotId"], SNAPSHOT)
        tags = tags_of(new_volume)
        for key, value in tags_of(world.volumes[OLD_VOLUME]).items():
            if key.startswith("pv-az/") or key.startswith("aws:"):
                continue
            self.assertEqual(tags.get(key), value, key)
        self.assertNotIn("aws:backup:source-resource", tags)
        self.assertEqual(tags["pv-az/source-volume"], OLD_VOLUME)
        self.assertEqual(tags["pv-az/source-snapshot"], SNAPSHOT)

    def test_snapshot_is_tagged_with_its_source(self):
        world = FakeWorld()
        relocate(world, "--apply")
        tags = tags_of(world.snapshots[SNAPSHOT])
        self.assertEqual(tags["pv-az/source-volume"], OLD_VOLUME)
        self.assertEqual(tags["pv-az/claim"], "monitoring/data-prometheus-0")

    def test_new_claim_keeps_user_metadata_and_drops_binding_annotations(self):
        world = FakeWorld()
        relocate(world, "--apply")
        claim = world.obj("pvc", "data-prometheus-0", "monitoring")
        self.assertEqual(claim["metadata"]["labels"], {"app.kubernetes.io/name": "prometheus"})
        self.assertEqual(claim["metadata"]["annotations"], {"example.com/backup": "daily"})
        self.assertEqual(claim["spec"]["volumeName"], NEW_PV)
        self.assertEqual(claim["spec"]["resources"], {"requests": {"storage": "100Gi"}})
        self.assertEqual(claim["spec"]["storageClassName"], "gp3")

    def test_new_pv_is_pre_bound_and_gets_the_old_reclaim_policy_back(self):
        world = FakeWorld()
        relocate(world, "--apply")
        new_pv = world.obj("pv", NEW_PV)
        self.assertEqual(new_pv["spec"]["persistentVolumeReclaimPolicy"], "Delete")
        self.assertEqual(new_pv["spec"]["claimRef"]["name"], "data-prometheus-0")
        self.assertEqual(new_pv["spec"]["csi"]["volumeHandle"], NEW_VOLUME)
        self.assertEqual(new_pv["spec"]["csi"]["fsType"], "ext4")
        self.assertEqual(new_pv["metadata"]["annotations"]["pv.kubernetes.io/provisioned-by"], "ebs.csi.aws.com")
        self.assertEqual(new_pv["metadata"]["annotations"]["pv-az/source-pv"], OLD_PV)

    def test_new_pv_is_created_with_retain(self):
        world = FakeWorld()
        world.interrupt("kubectl create PersistentVolumeClaim", after=False)
        with self.assertRaises(BaseException):
            relocate(world, "--apply")
        self.assertEqual(world.obj("pv", NEW_PV)["spec"]["persistentVolumeReclaimPolicy"], "Retain")

    def test_to_picks_the_zone(self):
        world = FakeWorld()
        code, report = relocate(world, "--apply", "--to", "us-east-1c")
        self.assertEqual(code, 0)
        assert_relocated(self, world, zone="us-east-1c")

    def test_every_call_uses_the_context_and_region(self):
        world = FakeWorld()
        relocate(world, "--apply")
        self.assertEqual(world.contexts, {"my-cluster"})
        self.assertEqual(world.regions, {"us-east-1"})

    def test_waits_for_slow_pods_snapshots_volumes_and_binding(self):
        world = FakeWorld(pod_linger=5, detach_polls=4, snapshot_polls=7, volume_polls=3, bind_polls=4)
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 0, report)
        assert_relocated(self, world)

    def test_deployment_owner_is_scaled_through_the_deployment(self):
        world = FakeWorld()
        world.obj("deployment", "grafana", "monitoring")["spec"]["replicas"] = 1
        out = io.StringIO()
        code = main(["relocate", "--namespace", "monitoring", "--pvc", "grafana", "--to", "us-east-1c",
                     "--apply", "--output", "json"], executor=world, out=out, clock=FakeClock())
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("kubectl patch deployments grafana", world.mutations())
        self.assertEqual(world.obj("deployment", "grafana", "monitoring")["spec"]["replicas"], 1)


class RefusalTest(unittest.TestCase):
    def assertRefused(self, world, *extra, fragment, pvc="data-prometheus-0"):
        out = io.StringIO()
        code = main(["relocate", "--namespace", "monitoring", "--pvc", pvc, "--apply", "--output", "json"]
                    + list(extra), executor=world, out=out, clock=FakeClock())
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["result"], "refused")
        self.assertIn(fragment, report["error"])
        self.assertEqual(world.mutations(), [])

    def test_volume_that_is_not_stranded_needs_to(self):
        self.assertRefused(FakeWorld(), pvc="grafana", fragment="not stranded")

    def test_to_the_current_zone(self):
        self.assertRefused(FakeWorld(), "--to", "us-east-1a", fragment="already in us-east-1a")

    def test_to_a_zone_where_the_pod_cannot_run(self):
        self.assertRefused(FakeWorld(), "--to", "us-east-1d", fragment="no node in us-east-1d")

    def test_stranded_with_no_target(self):
        world = FakeWorld()
        for n in world.k8s["nodes"]:
            n["spec"]["unschedulable"] = True
        self.assertRefused(world, fragment="no other zone")

    def test_in_tree_volume(self):
        world = FakeWorld()
        spec = world.obj("pv", OLD_PV)["spec"]
        del spec["csi"]
        spec["awsElasticBlockStore"] = {"fsType": "ext4", "volumeID": "aws://us-east-1a/" + OLD_VOLUME}
        self.assertRefused(world, fragment="in-tree")

    def test_unknown_owner_kind(self):
        world = FakeWorld()
        world.obj("pod", "prometheus-0", "monitoring")["metadata"]["ownerReferences"][0]["kind"] = "CloneSet"
        self.assertRefused(world, fragment="owner kind CloneSet")

    def test_volume_whose_ec2_zone_disagrees_with_the_pv(self):
        world = FakeWorld()
        world.volumes[OLD_VOLUME]["AvailabilityZone"] = "us-east-1c"
        self.assertRefused(world, fragment="us-east-1c")

    def test_missing_volume(self):
        world = FakeWorld()
        world.volumes[OLD_VOLUME]["State"] = "deleted"
        self.assertRefused(world, fragment="not found")

    def test_missing_claim(self):
        self.assertRefused(FakeWorld(), pvc="nope", fragment="not found")

    def test_finished_pod_that_still_references_the_claim(self):
        # A Pod object that uses a claim keeps it from being deleted, even when it has finished.
        world = FakeWorld()
        world.obj("pod", "report-29361600-h7j8k", "batch")["metadata"]["namespace"] = "monitoring"
        world.obj("pod", "report-29361600-h7j8k", "monitoring")["spec"]["volumes"][0]["persistentVolumeClaim"][
            "claimName"] = "data-prometheus-0"
        self.assertRefused(world, fragment="report-29361600-h7j8k")

    def test_unclaimed_volume_without_to(self):
        world = FakeWorld()
        world.k8s["pods"] = [p for p in world.k8s["pods"] if p["metadata"]["name"] != "prometheus-0"]
        self.assertRefused(world, fragment="no pod uses the claim")


class RollbackTest(unittest.TestCase):
    def test_pod_that_never_stops_rolls_back_and_restores_the_workload(self):
        world = FakeWorld(pod_linger=10 ** 6)
        code, report = relocate(world, "--apply", "--timeout", "60")
        self.assertEqual(code, 1)
        self.assertEqual(report["result"], "rolled-back")
        self.assertEqual(report["failed_step"], "wait-detached")
        self.assertIn("timed out", report["error"])
        self.assertEqual(world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"], 1)
        old_pv = world.obj("pv", OLD_PV)
        notes = old_pv["metadata"]["annotations"]
        self.assertNotIn("pv-az/attempt", notes)
        self.assertNotIn("pv-az/state", notes)
        self.assertIn("wait-detached", notes["pv-az/last-abort"])
        self.assertEqual(old_pv["spec"]["persistentVolumeReclaimPolicy"], "Retain")
        self.assertEqual(world.obj("pvc", "data-prometheus-0", "monitoring")["spec"]["volumeName"], OLD_PV)

    def test_failed_snapshot_is_tagged_abandoned(self):
        world = FakeWorld()
        original = world._create_snapshot

        def broken(params):
            snapshot = original(params)
            world.snapshots[snapshot["SnapshotId"]].update({"State": "error", "_polls": 10 ** 6})
            return snapshot

        world._create_snapshot = broken
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(report["failed_step"], "wait-snapshot")
        self.assertEqual(report["result"], "rolled-back")
        self.assertTrue(tags_of(world.snapshots[SNAPSHOT])["pv-az/abandoned"])
        self.assertEqual(world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"], 1)

    def test_claim_is_not_deleted_when_the_old_pv_is_no_longer_retain(self):
        world = FakeWorld()
        original = world._create_volume

        def and_flip_policy(params):
            world.obj("pv", OLD_PV)["spec"]["persistentVolumeReclaimPolicy"] = "Delete"
            return original(params)

        world._create_volume = and_flip_policy
        code, report = relocate(world, "--apply")
        self.assertEqual((report["result"], report["failed_step"]), ("rolled-back", "delete-claim"))
        self.assertNotIn("kubectl delete persistentvolumeclaims data-prometheus-0", world.mutations())
        self.assertEqual(world.deleted_volumes, [])

    def test_failure_after_the_claim_is_deleted_leaves_the_workload_stopped(self):
        world = FakeWorld()
        world.fail("kubectl create PersistentVolume ")
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(report["result"], "failed")
        self.assertEqual(report["failed_step"], "create-pv")
        self.assertIn("run again", report["error"])
        self.assertEqual(world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"], 0)
        self.assertEqual(world.empty_claims, [])

    def test_failure_after_the_switch_still_restores_the_workload(self):
        world = FakeWorld()
        world.fail("aws create-tags")
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(report["failed_step"], "tag-leftovers")
        self.assertEqual(world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"], 1)
        world2_code, report2 = relocate(world, "--apply")
        self.assertEqual(world2_code, 0, report2)
        assert_relocated(self, world)


class RenderTest(unittest.TestCase):
    def test_refused_report_renders_its_reason(self):
        report = pvaz_relocate.refusal_report("monitoring", "data-prometheus-0",
                                              "StatefulSet prometheus is controlled by Prometheus/main")
        self.assertEqual(pvaz_relocate.render(report),
                         "REFUSED monitoring/data-prometheus-0\n"
                         "  why: StatefulSet prometheus is controlled by Prometheus/main\n")

    def test_report_without_a_plan_renders_its_result_and_reason(self):
        report = pvaz_relocate.refusal_report("monitoring", "data-prometheus-0", "kubectl get exited 1: Forbidden")
        report["result"] = "failed"
        self.assertEqual(pvaz_relocate.render(report),
                         "FAILED monitoring/data-prometheus-0\n"
                         "  why: kubectl get exited 1: Forbidden\n")


if __name__ == "__main__":
    unittest.main()
