import io
import json
import unittest

from pvaz.cli import main
from tests.fake import FakeWorld

STRANDED_PROMETHEUS = {
    "namespace": "monitoring",
    "pvc": "data-prometheus-0",
    "pv": "pvc-5f0c2a9e-1d2b-4c3a-9e8f-0a1b2c3d4e5f",
    "volume_id": "vol-0aaa1111bbbb2222c",
    "volume_kind": "csi",
    "zones": ["us-east-1a"],
    "pods": ["prometheus-0"],
    "status": "stranded",
    "targets": ["us-east-1b", "us-east-1c"],
    "reason": "no Ready, schedulable node in us-east-1a can run the pod: the zone has no nodes",
}


def run(world, *args):
    out = io.StringIO()
    code = main(list(args), executor=world, out=out)
    return code, out.getvalue()


class DetectTest(unittest.TestCase):
    def test_json_report_lists_the_stranded_volume(self):
        world = FakeWorld()
        code, out = run(world, "detect", "--context", "my-cluster", "--output", "json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["stranded"], [STRANDED_PROMETHEUS])
        self.assertEqual(report["unevaluated"], [])
        self.assertEqual(report["in_progress"], [])
        self.assertEqual(report["checked"], 3)

    def test_detect_only_reads_and_never_calls_aws(self):
        world = FakeWorld()
        run(world, "detect", "--context", "my-cluster")
        self.assertEqual(world.mutations(), [])
        self.assertFalse([op for op in world.ops if op.startswith("aws")])
        self.assertEqual(world.contexts, {"my-cluster"})

    def test_namespace_limits_the_report(self):
        code, out = run(FakeWorld(), "detect", "--namespace", "batch", "--output", "json")
        self.assertEqual(json.loads(out)["stranded"], [])
        self.assertEqual(json.loads(out)["checked"], 1)
        code, out = run(FakeWorld(), "detect", "--namespace", "monitoring", "--output", "json")
        self.assertEqual([v["pvc"] for v in json.loads(out)["stranded"]], ["data-prometheus-0"])

    def test_text_report_names_claim_zone_targets_and_reason(self):
        code, out = run(FakeWorld(), "detect")
        self.assertEqual(code, 0)
        self.assertIn("monitoring/data-prometheus-0", out)
        self.assertIn("vol-0aaa1111bbbb2222c", out)
        self.assertIn("us-east-1b, us-east-1c", out)
        self.assertIn("the zone has no nodes", out)
        self.assertIn("1 stranded", out)

    def test_non_ebs_volumes_are_not_checked(self):
        world = FakeWorld()
        world.obj("pv", "pvc-7a7a7a7a-2b2b-4c4c-8d8d-9e9e9e9e9e9e")["spec"]["csi"]["driver"] = "efs.csi.aws.com"
        code, out = run(world, "detect", "--output", "json")
        self.assertEqual(json.loads(out)["checked"], 2)

    def test_unfinished_relocation_is_reported(self):
        world = FakeWorld()
        pv = world.obj("pv", "pvc-3c3c3c3c-4d4d-4e4e-8f8f-1a1a1a1a1a1a")
        pv["metadata"]["annotations"].update({
            "pv-az/attempt": "20261125T100000Z",
            "pv-az/claim": "batch/scratch",
            "pv-az/target-zone": "us-east-1c",
            "pv-az/state": "running",
        })
        code, out = run(world, "detect", "--output", "json")
        self.assertEqual(json.loads(out)["in_progress"], [{
            "pv": "pvc-3c3c3c3c-4d4d-4e4e-8f8f-1a1a1a1a1a1a",
            "claim": "batch/scratch",
            "attempt": "20261125T100000Z",
            "target_zone": "us-east-1c",
        }])

    def test_finished_relocation_is_not_reported(self):
        world = FakeWorld()
        pv = world.obj("pv", "pvc-3c3c3c3c-4d4d-4e4e-8f8f-1a1a1a1a1a1a")
        pv["metadata"]["annotations"].update({
            "pv-az/attempt": "20261125T100000Z", "pv-az/claim": "batch/scratch",
            "pv-az/target-zone": "us-east-1c", "pv-az/state": "done"})
        code, out = run(world, "detect", "--output", "json")
        self.assertEqual(json.loads(out)["in_progress"], [])


if __name__ == "__main__":
    unittest.main()
