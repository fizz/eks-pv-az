import unittest

from pvaz.kube import Kube
from pvaz.owners import Refusal, resolve_owners
from tests.builders import pod
from tests.fake import FakeWorld


def owners_of(world, *pod_names):
    pods = [world.obj("pod", name, "monitoring") for name in pod_names]
    return resolve_owners(Kube(world), pods)


class OwnerTest(unittest.TestCase):
    def test_statefulset_pod(self):
        world = FakeWorld()
        self.assertEqual(owners_of(world, "prometheus-0"),
                         [{"kind": "StatefulSet", "name": "prometheus", "replicas": 1}])
        self.assertEqual(world.mutations(), [])

    def test_deployment_through_its_replicaset(self):
        world = FakeWorld()
        world.obj("deployment", "grafana", "monitoring")["spec"]["replicas"] = 2
        self.assertEqual(owners_of(world, "grafana-6f8d9c7b5-q2w4e"),
                         [{"kind": "Deployment", "name": "grafana", "replicas": 2}])

    def test_statefulset_without_replicas_field_defaults_to_one(self):
        world = FakeWorld()
        del world.obj("statefulset", "prometheus", "monitoring")["spec"]["replicas"]
        self.assertEqual(owners_of(world, "prometheus-0")[0]["replicas"], 1)

    def test_pods_of_one_owner_give_one_owner(self):
        world = FakeWorld()
        world.k8s["pods"].append(pod("prometheus-1", "monitoring", claims=["data-prometheus-1"],
                                     owner=("StatefulSet", "prometheus")))
        self.assertEqual(owners_of(world, "prometheus-0", "prometheus-1"),
                         [{"kind": "StatefulSet", "name": "prometheus", "replicas": 1}])

    def assertRefused(self, world, pod_name, *fragments):
        with self.assertRaises(Refusal) as caught:
            owners_of(world, pod_name)
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))
        self.assertEqual(world.mutations(), [])

    def test_unknown_owner_kinds_are_refused(self):
        for kind in ("DaemonSet", "Job", "CloneSet"):
            world = FakeWorld()
            world.k8s["pods"].append(pod("x-0", "monitoring", claims=["data"], owner=(kind, "x")))
            self.assertRefused(world, "x-0", "owner kind %s" % kind, "monitoring/x-0")

    def test_pod_without_owner_is_refused(self):
        world = FakeWorld()
        world.k8s["pods"].append(pod("bare", "monitoring", claims=["data"]))
        self.assertRefused(world, "bare", "monitoring/bare", "no controller")

    def test_replicaset_without_deployment_is_refused(self):
        world = FakeWorld()
        del world.obj("replicaset", "grafana-6f8d9c7b5", "monitoring")["metadata"]["ownerReferences"]
        self.assertRefused(world, "grafana-6f8d9c7b5-q2w4e", "ReplicaSet grafana-6f8d9c7b5", "no Deployment")

    def test_missing_owner_object_is_refused(self):
        world = FakeWorld()
        world.k8s["statefulsets"] = []
        self.assertRefused(world, "prometheus-0", "StatefulSet prometheus", "not found")

    def test_workload_run_by_another_controller_is_refused(self):
        world = FakeWorld()
        world.obj("statefulset", "prometheus", "monitoring")["metadata"]["ownerReferences"] = [{
            "apiVersion": "monitoring.coreos.com/v1", "kind": "Prometheus", "name": "main",
            "uid": "u-cr", "controller": True, "blockOwnerDeletion": True}]
        self.assertRefused(world, "prometheus-0", "StatefulSet prometheus", "Prometheus/main")

    def test_statefulset_that_deletes_claims_on_scale_down_is_refused(self):
        world = FakeWorld()
        world.obj("statefulset", "prometheus", "monitoring")["spec"]["persistentVolumeClaimRetentionPolicy"] = {
            "whenDeleted": "Retain", "whenScaled": "Delete"}
        self.assertRefused(world, "prometheus-0", "whenScaled: Delete")


if __name__ == "__main__":
    unittest.main()
