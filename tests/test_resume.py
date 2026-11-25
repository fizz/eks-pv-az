"""A relocation killed at any point, then run again, ends relocated with no data lost."""

import io
import json
import unittest

from pvaz.cli import main
from tests.fake import FakeClock, FakeWorld, Interrupted, tags_of
from tests.test_relocate import APPLY_MUTATIONS, NEW_VOLUME, OLD_PV, OLD_VOLUME, assert_relocated, relocate


def scale(world, replicas):
    world.run(["kubectl", "-n", "monitoring", "patch", "statefulset", "prometheus", "--type", "merge",
               "-p", json.dumps({"spec": {"replicas": replicas}})])


def kill_at(world, op, nth=1, after=False):
    world.interrupt(op, nth=nth, after=after)
    with_interrupt = False
    try:
        relocate(world, "--apply")
    except Interrupted:
        with_interrupt = True
    return with_interrupt


def live(items):
    return [i for i in items if "pv-az/abandoned" not in tags_of(i)]


class ResumeEveryStepTest(unittest.TestCase):
    def test_rerun_after_a_kill_before_or_after_each_change(self):
        for index, op in enumerate(APPLY_MUTATIONS):
            nth = APPLY_MUTATIONS[:index + 1].count(op)
            for after in (False, True):
                with self.subTest(op=op, nth=nth, after=after):
                    world = FakeWorld()
                    self.assertTrue(kill_at(world, op, nth, after))
                    code, report = relocate(world, "--apply")
                    last = index == len(APPLY_MUTATIONS) - 1 and after
                    if last:
                        # Finished: nothing to continue, and the volume is no longer stranded.
                        self.assertEqual(report["result"], "refused")
                    else:
                        self.assertEqual((code, report["result"]), (0, "done"), report)
                    assert_relocated(self, world)
                    self.assertEqual(len(world.snapshots), 1)
                    self.assertEqual(sorted(world.volumes), sorted([OLD_VOLUME, NEW_VOLUME,
                                                                     "vol-0bbb3333cccc4444d",
                                                                     "vol-0ccc5555dddd6666e"]))
                    # ops records a call even when the kill came before it ran.
                    killed_before_delete = op.startswith("kubectl delete") and not after
                    self.assertEqual(world.mutations().count("kubectl delete persistentvolumeclaims "
                                                             "data-prometheus-0"),
                                     2 if killed_before_delete else 1)

    def test_rerun_resumes_the_recorded_attempt(self):
        world = FakeWorld()
        kill_at(world, "aws create-volume")
        code, report = relocate(world, "--apply")
        self.assertTrue(report["resumed"])
        self.assertEqual(report["attempt"], "20261125T100001Z-test01")

    def test_dry_run_of_an_unfinished_attempt_shows_where_it_stopped(self):
        world = FakeWorld()
        kill_at(world, "kubectl delete persistentvolumeclaims", after=True)
        before = list(world.ops)
        code, report = relocate(world)
        self.assertEqual(world.mutations(), [op for op in before
                                             if not op.startswith(("kubectl get", "aws describe-"))])
        self.assertEqual(report["result"], "planned")
        done = [s["name"] for s in report["steps"] if s["done"]]
        self.assertEqual(done, ["retain", "stop", "wait-detached", "snapshot", "wait-snapshot",
                                "create-volume", "wait-volume", "delete-claim"])

    def test_detect_lists_the_unfinished_attempt(self):
        world = FakeWorld()
        kill_at(world, "kubectl create PersistentVolume ")
        out = io.StringIO()
        main(["detect", "--output", "json"], executor=world, out=out)
        self.assertEqual([i["claim"] for i in json.loads(out.getvalue())["in_progress"]],
                         ["monitoring/data-prometheus-0"])

    def test_to_cannot_change_the_target_of_an_unfinished_attempt(self):
        world = FakeWorld()
        kill_at(world, "aws create-snapshot")
        code, report = relocate(world, "--apply", "--to", "us-east-1c")
        self.assertEqual(report["result"], "refused")
        self.assertIn("us-east-1b", report["error"])


class StaleSnapshotTest(unittest.TestCase):
    """The workload ran again between the kill and the rerun: the snapshot misses those writes."""

    def assertFreshCopy(self, world):
        code, report = relocate(world, "--apply")
        self.assertEqual((code, report["result"]), (0, "done"), report)
        assert_relocated(self, world)
        self.assertEqual(len(world.snapshots), 2)
        self.assertEqual(len(live(world.snapshots.values())), 1)
        first = world.snapshots["snap-00000000000000001"]
        self.assertTrue(tags_of(first)["pv-az/abandoned"])

    def test_restart_after_the_snapshot_was_taken(self):
        world = FakeWorld()
        kill_at(world, "aws create-snapshot", after=True)
        scale(world, 1)
        self.assertFreshCopy(world)

    def test_restart_and_stop_again_after_the_snapshot_was_taken(self):
        world = FakeWorld()
        kill_at(world, "aws create-snapshot", after=True)
        scale(world, 1)
        scale(world, 0)
        self.assertFreshCopy(world)

    def test_restart_after_the_snapshot_was_recorded(self):
        world = FakeWorld()
        kill_at(world, "kubectl patch persistentvolumes " + OLD_PV, nth=2, after=True)
        scale(world, 1)
        self.assertFreshCopy(world)

    def test_restart_after_the_copy_was_made(self):
        world = FakeWorld()
        kill_at(world, "aws create-volume", after=True)
        scale(world, 1)
        self.assertFreshCopy(world)
        self.assertTrue(tags_of(world.volumes[NEW_VOLUME])["pv-az/abandoned"])
        self.assertEqual(len(live(v for v in world.volumes.values() if v.get("SnapshotId"))), 1)


class AfterTheSwitchTest(unittest.TestCase):
    def test_a_claim_made_by_someone_else_stops_the_rerun_at_create_claim(self):
        world = FakeWorld()
        kill_at(world, "kubectl create PersistentVolumeClaim")
        scale(world, 1)  # the StatefulSet controller makes an empty claim from its template
        code, report = relocate(world, "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(report["result"], "failed")
        self.assertEqual(report["failed_step"], "create-claim")
        self.assertIn(NEW_VOLUME, report["error"])
        self.assertEqual(world.deleted_volumes, [])

    def test_interrupted_rollback_is_finished_as_a_relocation(self):
        world = FakeWorld(pod_linger=10 ** 6)
        world.interrupt("kubectl patch persistentvolumes " + OLD_PV, nth=2)
        with self.assertRaises(Interrupted):
            relocate(world, "--apply", "--timeout", "60")
        world.pod_linger = 0
        world._dying_pods = {key: 0 for key in world._dying_pods}
        code, report = relocate(world, "--apply")
        self.assertEqual((code, report["result"]), (0, "done"), report)
        assert_relocated(self, world)


if __name__ == "__main__":
    unittest.main()
