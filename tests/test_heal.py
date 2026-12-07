import io
import json
import unittest

from pvaz.cli import main
from tests.builders import pod
from tests.fake import FakeClock, FakeWorld, Interrupted
from tests.test_relocate import assert_relocated, relocate

SCRATCH_PV = "pvc-3c3c3c3c-4d4d-4e4e-8f8f-1a1a1a1a1a1a"


def heal(world, *extra):
    out = io.StringIO()
    code = main(["heal", "--context", "my-cluster", "--region", "us-east-1", "--output", "json"] + list(extra),
                executor=world, out=out, clock=FakeClock())
    return code, json.loads(out.getvalue())


def with_stranded_worker(world):
    """batch/scratch (in us-east-1a, no nodes there) gets a StatefulSet pod that uses it.

    The finished Job pod that also references it is gone: it would block deleting the claim.
    """
    world.k8s["pods"] = [p for p in world.k8s["pods"] if p["metadata"]["name"] != "report-29361600-h7j8k"]
    world.k8s["pods"].append(pod("worker-0", "batch", claims=["scratch"], owner=("StatefulSet", "worker")))
    world.k8s["statefulsets"].append({
        "apiVersion": "apps/v1", "kind": "StatefulSet",
        "metadata": {"name": "worker", "namespace": "batch", "generation": 1, "uid": "u-worker"},
        "spec": {"replicas": 1, "template": {"spec": {}}}})
    return world


def results(report):
    return [(r["namespace"], r["pvc"], r["result"]) for r in report["relocations"]]


class HealTest(unittest.TestCase):
    def test_dry_run_plans_every_stranded_claim_and_changes_nothing(self):
        world = with_stranded_worker(FakeWorld())
        code, report = heal(world)
        self.assertEqual(code, 0)
        self.assertFalse(report["applied"])
        self.assertEqual(results(report), [("batch", "scratch", "planned"),
                                           ("monitoring", "data-prometheus-0", "planned")])
        self.assertEqual(world.mutations(), [])

    def test_apply_relocates_every_stranded_claim(self):
        world = with_stranded_worker(FakeWorld())
        code, report = heal(world, "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual(results(report), [("batch", "scratch", "done"),
                                           ("monitoring", "data-prometheus-0", "done")])
        assert_relocated(self, world)
        scratch = world.obj("pvc", "scratch", "batch")
        self.assertEqual(scratch["status"]["phase"], "Bound")
        self.assertEqual(world.obj("pv", scratch["spec"]["volumeName"])["spec"]["persistentVolumeReclaimPolicy"],
                         "Retain")
        self.assertEqual(world.obj("statefulset", "worker", "batch")["spec"]["replicas"], 1)
        self.assertEqual(report["counts"], {"done": 2})

    def test_a_second_run_finds_nothing_to_do(self):
        world = with_stranded_worker(FakeWorld())
        heal(world, "--apply")
        # The fake does not recreate pods; the controllers would bring these back, Pending.
        world.k8s["pods"].append(pod("worker-0", "batch", claims=["scratch"], owner=("StatefulSet", "worker")))
        world.k8s["pods"].append(pod("prometheus-0", "monitoring", claims=["data-prometheus-0"],
                                     owner=("StatefulSet", "prometheus")))
        before = len(world.mutations())
        code, report = heal(world, "--apply")
        self.assertEqual((code, report["relocations"]), (0, []))
        self.assertEqual(len(world.mutations()), before)

    def test_namespace_limits_heal(self):
        world = with_stranded_worker(FakeWorld())
        code, report = heal(world, "--apply", "--namespace", "batch")
        self.assertEqual(results(report), [("batch", "scratch", "done")])
        self.assertEqual(world.obj("pvc", "data-prometheus-0", "monitoring")["spec"]["volumeName"],
                         "pvc-5f0c2a9e-1d2b-4c3a-9e8f-0a1b2c3d4e5f")

    def test_unfinished_attempt_is_continued_first(self):
        world = with_stranded_worker(FakeWorld())
        world.interrupt("kubectl create PersistentVolume ")
        with self.assertRaises(Interrupted):
            relocate(world, "--apply")
        code, report = heal(world, "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual(results(report)[0], ("monitoring", "data-prometheus-0", "done"))
        self.assertTrue(report["relocations"][0]["resumed"])
        assert_relocated(self, world)

    def test_a_refused_claim_is_reported_the_others_still_move_and_the_run_fails(self):
        world = with_stranded_worker(FakeWorld())
        world.obj("pod", "prometheus-0", "monitoring")["metadata"]["ownerReferences"][0]["kind"] = "CloneSet"
        code, report = heal(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(results(report), [("batch", "scratch", "done"),
                                           ("monitoring", "data-prometheus-0", "refused")])
        self.assertIn("owner kind CloneSet", report["relocations"][1]["error"])
        self.assertEqual(report["counts"], {"done": 1, "refused": 1})

    def test_a_failed_relocation_does_not_stop_the_next(self):
        world = with_stranded_worker(FakeWorld())
        world.fail("aws create-snapshot vol-0ccc5555dddd6666e")
        code, report = heal(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(results(report), [("batch", "scratch", "rolled-back"),
                                           ("monitoring", "data-prometheus-0", "done")])
        self.assertEqual(world.obj("statefulset", "worker", "batch")["spec"]["replicas"], 1)

    def test_a_claim_that_fails_while_planning_is_reported_and_the_others_still_move(self):
        world = with_stranded_worker(FakeWorld())
        world.fail("kubectl get statefulsets prometheus", stderr="Forbidden")
        code, report = heal(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(results(report), [("batch", "scratch", "done"),
                                           ("monitoring", "data-prometheus-0", "failed")])
        self.assertIn("Forbidden", report["relocations"][1]["error"])
        self.assertEqual(world.obj("pvc", "scratch", "batch")["status"]["phase"], "Bound")

    def test_text_output_shows_a_refused_claim_and_the_planned_one_in_full(self):
        world = with_stranded_worker(FakeWorld())
        world.obj("pod", "prometheus-0", "monitoring")["metadata"]["ownerReferences"][0]["kind"] = "CloneSet"
        out = io.StringIO()
        code = main(["heal"], executor=world, out=out, clock=FakeClock())
        text = out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("REFUSED monitoring/data-prometheus-0\n  why: ", text)
        self.assertIn("owner kind CloneSet", text)
        self.assertIn("PLANNED batch/scratch", text)
        self.assertIn("[ ] snapshot", text)
        self.assertTrue(text.rstrip().endswith("heal (dry run): 1 planned, 1 refused"), text)

    def test_text_output_shows_a_claim_that_failed_while_planning_and_the_planned_one_in_full(self):
        world = with_stranded_worker(FakeWorld())
        world.fail("kubectl get statefulsets prometheus", stderr="Forbidden")
        out = io.StringIO()
        code = main(["heal"], executor=world, out=out, clock=FakeClock())
        text = out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("FAILED monitoring/data-prometheus-0\n  why: ", text)
        self.assertIn("Forbidden", text)
        self.assertIn("PLANNED batch/scratch", text)
        self.assertIn("[ ] snapshot", text)
        self.assertTrue(text.rstrip().endswith("heal (dry run): 1 failed, 1 planned"), text)

    def test_text_output_ends_with_a_summary(self):
        out = io.StringIO()
        code = main(["heal"], executor=FakeWorld(), out=out, clock=FakeClock())
        self.assertEqual(code, 0)
        self.assertIn("monitoring/data-prometheus-0", out.getvalue())
        self.assertTrue(out.getvalue().rstrip().endswith("heal (dry run): 1 planned"), out.getvalue())


if __name__ == "__main__":
    unittest.main()
