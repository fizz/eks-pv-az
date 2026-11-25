import unittest

from pvaz.verdict import ClusterState, assess, ebs_volume, volume_zones
from tests.builders import ebs_pv, load_fixture, node, pod, pvc, required_affinity

NS = "monitoring"


def fixture_state():
    doc = load_fixture("cluster.json")
    return ClusterState(
        nodes=doc["nodes"]["items"],
        pvs=doc["persistentvolumes"]["items"],
        pvcs=doc["persistentvolumeclaims"]["items"],
        pods=doc["pods"]["items"],
    )


def one_volume(nodes, zones=("us-east-1a",), pods=None, key="topology.kubernetes.io/zone", extra_pvs=(),
               extra_pvcs=()):
    """A single claim `data` in `monitoring`, backed by pv-data in the given zones."""
    pods = pods if pods is not None else [pod("app-0", NS, claims=["data"], owner=("StatefulSet", "app"))]
    return ClusterState(
        nodes=nodes,
        pvs=[ebs_pv("pv-data", "vol-0123456789abcdef0", zones, (NS, "data"), key=key)] + list(extra_pvs),
        pvcs=[pvc(NS, "data", "pv-data")] + list(extra_pvcs),
        pods=pods,
    )


class VolumeFactsTest(unittest.TestCase):
    def test_csi_volume_id_comes_from_volume_handle(self):
        pv = ebs_pv("pv-a", "vol-0123456789abcdef0", ["us-east-1a"], (NS, "data"))
        self.assertEqual(ebs_volume(pv), {"volume_id": "vol-0123456789abcdef0", "kind": "csi"})

    def test_in_tree_volume_id_is_parsed_from_aws_url(self):
        pv = ebs_pv("pv-a", "vol-0123456789abcdef0", ["us-east-1a"], (NS, "data"), in_tree=True)
        self.assertEqual(ebs_volume(pv), {"volume_id": "vol-0123456789abcdef0", "kind": "in-tree"})

    def test_other_drivers_are_not_ebs(self):
        pv = ebs_pv("pv-a", "fs-0123", ["us-east-1a"], (NS, "data"))
        pv["spec"]["csi"]["driver"] = "efs.csi.aws.com"
        self.assertIsNone(ebs_volume(pv))

    def test_zones_come_from_either_zone_key(self):
        self.assertEqual(volume_zones(ebs_pv("a", "vol-1", ["us-east-1a"], (NS, "d"))), ["us-east-1a"])
        self.assertEqual(volume_zones(ebs_pv("a", "vol-1", ["us-east-1c"], (NS, "d"),
                                             key="topology.ebs.csi.aws.com/zone")), ["us-east-1c"])

    def test_pv_without_node_affinity_has_no_zone(self):
        pv = ebs_pv("a", "vol-1", ["us-east-1a"], (NS, "d"))
        del pv["spec"]["nodeAffinity"]
        self.assertEqual(volume_zones(pv), [])


class FixtureVerdictTest(unittest.TestCase):
    def test_pending_statefulset_volume_in_a_zone_without_nodes_is_stranded(self):
        verdict = assess(fixture_state(), NS, "data-prometheus-0")
        self.assertEqual(verdict.status, "stranded")
        self.assertTrue(verdict.stranded)
        self.assertEqual(verdict.pv, "pvc-5f0c2a9e-1d2b-4c3a-9e8f-0a1b2c3d4e5f")
        self.assertEqual(verdict.volume_id, "vol-0aaa1111bbbb2222c")
        self.assertEqual(verdict.zones, ["us-east-1a"])
        self.assertEqual(verdict.pods, ["prometheus-0"])
        # us-east-1b has two nodes that can run the pod, us-east-1c has one.
        self.assertEqual(verdict.targets, ["us-east-1b", "us-east-1c"])
        self.assertEqual(verdict.reason, "no Ready, schedulable node in us-east-1a can run the pod: "
                                         "the zone has no nodes")

    def test_running_volume_with_a_node_in_its_zone_is_fine(self):
        verdict = assess(fixture_state(), NS, "grafana")
        self.assertEqual(verdict.status, "ok")
        self.assertFalse(verdict.stranded)
        self.assertEqual(verdict.targets, [])

    def test_claim_used_only_by_a_finished_pod_is_unclaimed(self):
        verdict = assess(fixture_state(), "batch", "scratch")
        self.assertEqual(verdict.status, "unclaimed")
        self.assertFalse(verdict.stranded)
        self.assertEqual(verdict.pods, [])


class StrandedVerdictTest(unittest.TestCase):
    def test_ready_node_in_the_zone_means_not_stranded(self):
        verdict = assess(one_volume([node("a1", "us-east-1a"), node("b1", "us-east-1b")]), NS, "data")
        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.reason, "node a1 in us-east-1a can run the pod")

    def test_cordoned_node_in_the_zone_does_not_count(self):
        verdict = assess(one_volume([node("a1", "us-east-1a", unschedulable=True),
                                     node("b1", "us-east-1b")]), NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.targets, ["us-east-1b"])
        self.assertEqual(verdict.reason, "no Ready, schedulable node in us-east-1a can run the pod: "
                                         "a1: node is cordoned")

    def test_not_ready_node_in_the_zone_does_not_count(self):
        verdict = assess(one_volume([node("a1", "us-east-1a", ready="Unknown"),
                                     node("b1", "us-east-1b")]), NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.reason, "no Ready, schedulable node in us-east-1a can run the pod: "
                                         "a1: node is not Ready")

    def test_untolerated_taint_strands_and_toleration_frees(self):
        taint = [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]
        nodes = [node("a1", "us-east-1a", taints=taint), node("b1", "us-east-1b")]
        self.assertEqual(assess(one_volume(nodes), NS, "data").status, "stranded")
        tolerant = [pod("app-0", NS, claims=["data"], tolerations=[
            {"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}])]
        self.assertEqual(assess(one_volume(nodes, pods=tolerant), NS, "data").status, "ok")

    def test_node_selector_limits_both_verdict_and_targets(self):
        nodes = [node("a1", "us-east-1a"),
                 node("b1", "us-east-1b"),
                 node("c1", "us-east-1c", labels={"workload": "db"})]
        pods = [pod("app-0", NS, claims=["data"], node_selector={"workload": "db"})]
        verdict = assess(one_volume(nodes, pods=pods), NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.targets, ["us-east-1c"])
        self.assertEqual(verdict.reason, "no Ready, schedulable node in us-east-1a can run the pod: "
                                         "a1: nodeSelector workload=db does not match")

    def test_pod_pinned_to_the_volume_zone_has_no_target(self):
        aff = required_affinity([("topology.kubernetes.io/zone", "In", ["us-east-1a"])])
        nodes = [node("a1", "us-east-1a", unschedulable=True), node("b1", "us-east-1b")]
        pods = [pod("app-0", NS, claims=["data"], affinity=aff)]
        verdict = assess(one_volume(nodes, pods=pods), NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.targets, [])
        self.assertEqual(verdict.reason, "no Ready, schedulable node in us-east-1a can run the pod: "
                                         "a1: node is cordoned; no other zone has a node that can run the pod")

    def test_every_pod_that_uses_the_claim_must_fit(self):
        nodes = [node("a1", "us-east-1a", labels={"role": "x"}), node("b1", "us-east-1b", labels={"role": "y"})]
        pods = [pod("app-0", NS, claims=["data"]),
                pod("debug-0", NS, claims=["data"], node_selector={"role": "y"})]
        verdict = assess(one_volume(nodes, pods=pods), NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.pods, ["app-0", "debug-0"])
        self.assertEqual(verdict.targets, ["us-east-1b"])

    def test_pods_in_other_namespaces_with_the_same_claim_name_are_ignored(self):
        nodes = [node("b1", "us-east-1b")]
        pods = [pod("other-0", "elsewhere", claims=["data"])]
        self.assertEqual(assess(one_volume(nodes, pods=pods), NS, "data").status, "unclaimed")

    def test_failed_and_succeeded_pods_are_ignored(self):
        nodes = [node("b1", "us-east-1b")]
        pods = [pod("job-1", NS, claims=["data"], phase="Succeeded"),
                pod("job-2", NS, claims=["data"], phase="Failed")]
        self.assertEqual(assess(one_volume(nodes, pods=pods), NS, "data").status, "unclaimed")

    def test_volume_affinity_listing_two_zones_is_fine_in_either(self):
        verdict = assess(one_volume([node("b1", "us-east-1b")], zones=("us-east-1a", "us-east-1b")), NS, "data")
        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.zones, ["us-east-1a", "us-east-1b"])

    def test_zone_match_does_not_wait_for_the_csi_zone_label(self):
        # The node registered with the cloud zone label; the EBS CSI node plugin
        # has not added topology.ebs.csi.aws.com/zone yet.
        n = node("a1", None, labels={"topology.kubernetes.io/zone": "us-east-1a"})
        verdict = assess(one_volume([n], key="topology.ebs.csi.aws.com/zone"), NS, "data")
        self.assertEqual(verdict.status, "ok")

    def test_targets_rank_by_node_count_then_name(self):
        nodes = [node("c1", "us-east-1c"), node("d1", "us-east-1d"), node("d2", "us-east-1d"),
                 node("b1", "us-east-1b")]
        self.assertEqual(assess(one_volume(nodes), NS, "data").targets,
                         ["us-east-1d", "us-east-1b", "us-east-1c"])

    def test_nodes_without_a_zone_label_are_not_targets(self):
        nodes = [node("x1", None), node("b1", "us-east-1b")]
        self.assertEqual(assess(one_volume(nodes), NS, "data").targets, ["us-east-1b"])

    def test_unusable_nodes_are_not_targets(self):
        nodes = [node("b1", "us-east-1b", ready="False"), node("c1", "us-east-1c", unschedulable=True),
                 node("d1", "us-east-1d")]
        self.assertEqual(assess(one_volume(nodes), NS, "data").targets, ["us-east-1d"])

    def test_another_healthy_volume_of_the_pod_restricts_targets(self):
        nodes = [node("b1", "us-east-1b"), node("c1", "us-east-1c"), node("c2", "us-east-1c")]
        pods = [pod("app-0", NS, claims=["data", "wal"])]
        state = one_volume(nodes, pods=pods,
                           extra_pvs=[ebs_pv("pv-wal", "vol-0fedcba9876543210", ["us-east-1b"], (NS, "wal"))],
                           extra_pvcs=[pvc(NS, "wal", "pv-wal")])
        verdict = assess(state, NS, "data")
        self.assertEqual(verdict.status, "stranded")
        self.assertEqual(verdict.targets, ["us-east-1b"])

    def test_two_stranded_volumes_of_one_pod_get_the_same_target(self):
        nodes = [node("b1", "us-east-1b"), node("c1", "us-east-1c"), node("c2", "us-east-1c")]
        pods = [pod("app-0", NS, claims=["data", "wal"])]
        state = one_volume(nodes, pods=pods,
                           extra_pvs=[ebs_pv("pv-wal", "vol-0fedcba9876543210", ["us-east-1a"], (NS, "wal"))],
                           extra_pvcs=[pvc(NS, "wal", "pv-wal")])
        self.assertEqual(assess(state, NS, "data").targets, ["us-east-1c", "us-east-1b"])
        self.assertEqual(assess(state, NS, "wal").targets, ["us-east-1c", "us-east-1b"])

    def test_rule_the_tool_cannot_evaluate_is_reported_not_guessed(self):
        pods = [pod("app-0", NS, claims=["data"], tolerations=[
            {"key": "gen", "operator": "Gt", "value": "3", "effect": "NoSchedule"}])]
        tainted = node("b1", "us-east-1b", taints=[{"key": "gen", "value": "5", "effect": "NoSchedule"}])
        verdict = assess(one_volume([tainted], pods=pods), NS, "data")
        self.assertEqual(verdict.status, "unevaluated")
        self.assertFalse(verdict.stranded)
        self.assertEqual(verdict.reason, "cannot evaluate: toleration operator 'Gt'")

    def test_missing_claim(self):
        verdict = assess(one_volume([node("b1", "us-east-1b")]), NS, "nope")
        self.assertEqual(verdict.status, "missing")
        self.assertFalse(verdict.stranded)

    def test_pv_without_zone_affinity_is_unevaluated(self):
        state = one_volume([node("b1", "us-east-1b")])
        del state.pv("pv-data")["spec"]["nodeAffinity"]
        verdict = assess(state, NS, "data")
        self.assertEqual(verdict.status, "unevaluated")
        self.assertEqual(verdict.reason, "the PersistentVolume has no zone in its node affinity")


if __name__ == "__main__":
    unittest.main()
