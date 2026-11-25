import json
import sys
import unittest

from pvaz.ec2 import Ec2
from pvaz.executor import CommandError, SubprocessExecutor
from pvaz.kube import Kube


class Recorder:
    """Executor double: returns queued stdout strings and records every call."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def run(self, argv, stdin=None):
        self.calls.append((list(argv), stdin))
        return self.outputs.pop(0) if self.outputs else ""


class SubprocessExecutorTest(unittest.TestCase):
    def test_returns_stdout_and_passes_stdin(self):
        out = SubprocessExecutor().run(
            [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"], stdin="abc")
        self.assertEqual(out, "ABC")

    def test_nonzero_exit_raises_with_stderr(self):
        with self.assertRaises(CommandError) as caught:
            SubprocessExecutor().run([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"])
        self.assertEqual(caught.exception.returncode, 3)
        self.assertEqual(caught.exception.stderr, "boom")
        self.assertIn("boom", str(caught.exception))

    def test_missing_program_raises_command_error(self):
        with self.assertRaises(CommandError):
            SubprocessExecutor().run(["pvaz-test-no-such-program-xyz"])


class KubeTest(unittest.TestCase):
    LIST = json.dumps({"apiVersion": "v1", "kind": "List", "items": [{"metadata": {"name": "n1"}}]})

    def test_cluster_scoped_list(self):
        rec = Recorder(self.LIST)
        items = Kube(rec, context="my-cluster").list("nodes")
        self.assertEqual(items, [{"metadata": {"name": "n1"}}])
        self.assertEqual(rec.calls, [(["kubectl", "--context", "my-cluster", "get", "nodes", "-o", "json"], None)])

    def test_list_across_namespaces(self):
        rec = Recorder(self.LIST)
        Kube(rec).list("pods", all_namespaces=True)
        self.assertEqual(rec.calls[0][0], ["kubectl", "get", "pods", "--all-namespaces", "-o", "json"])

    def test_list_in_one_namespace(self):
        rec = Recorder(self.LIST)
        Kube(rec).list("pods", namespace="monitoring")
        self.assertEqual(rec.calls[0][0], ["kubectl", "-n", "monitoring", "get", "pods", "-o", "json"])

    def test_get_returns_object(self):
        rec = Recorder(json.dumps({"kind": "PersistentVolume", "metadata": {"name": "pv-a"}}))
        obj = Kube(rec, context="ctx").get("persistentvolume", "pv-a")
        self.assertEqual(obj["metadata"]["name"], "pv-a")
        self.assertEqual(rec.calls[0][0], ["kubectl", "--context", "ctx", "get", "persistentvolume", "pv-a",
                                           "--ignore-not-found", "-o", "json"])

    def test_get_missing_object_returns_none(self):
        rec = Recorder("")
        self.assertIsNone(Kube(rec).get("persistentvolumeclaim", "data", namespace="monitoring"))
        self.assertEqual(rec.calls[0][0], ["kubectl", "-n", "monitoring", "get", "persistentvolumeclaim", "data",
                                           "--ignore-not-found", "-o", "json"])

    def test_patch_sends_a_merge_patch(self):
        rec = Recorder("")
        Kube(rec).patch("statefulset", "prometheus", {"spec": {"replicas": 0}}, namespace="monitoring")
        self.assertEqual(rec.calls[0][0], ["kubectl", "-n", "monitoring", "patch", "statefulset", "prometheus",
                                           "--type", "merge", "-p", '{"spec": {"replicas": 0}}'])

    def test_create_posts_the_object_on_stdin_to_its_collection(self):
        rec = Recorder(json.dumps({"metadata": {"name": "pv-b", "uid": "u1"}}))
        created = Kube(rec, context="ctx").create(
            {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": "pv-b"}})
        self.assertEqual(created["metadata"]["uid"], "u1")
        argv, stdin = rec.calls[0]
        self.assertEqual(argv, ["kubectl", "--context", "ctx", "create", "--raw", "/api/v1/persistentvolumes",
                                "-f", "-"])
        self.assertEqual(json.loads(stdin), {"apiVersion": "v1", "kind": "PersistentVolume",
                                             "metadata": {"name": "pv-b"}})

    def test_create_posts_a_claim_as_is_so_kubectl_keeps_its_last_applied_configuration(self):
        # Plain `kubectl create -f -` rewrites an existing last-applied-configuration annotation
        # with the whole new object, volumeName included; a later `kubectl apply` of the user's
        # own manifest would then try to remove volumeName, which is immutable.
        rec = Recorder(json.dumps({"metadata": {"name": "data"}}))
        claim = {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                 "metadata": {"name": "data", "namespace": "monitoring",
                              "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"}},
                 "spec": {"volumeName": "pv-az-vol-1"}}
        Kube(rec).create(claim)
        argv, stdin = rec.calls[0]
        self.assertEqual(argv, ["kubectl", "create", "--raw",
                                "/api/v1/namespaces/monitoring/persistentvolumeclaims", "-f", "-"])
        self.assertEqual(json.loads(stdin), claim)

    def test_create_refuses_kinds_it_has_no_path_for(self):
        with self.assertRaises(ValueError):
            Kube(Recorder("")).create({"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": "a"}})

    def test_delete_does_not_block_on_finalizers(self):
        rec = Recorder("")
        Kube(rec).delete("persistentvolumeclaim", "data", namespace="monitoring")
        self.assertEqual(rec.calls[0][0], ["kubectl", "-n", "monitoring", "delete", "persistentvolumeclaim", "data",
                                           "--wait=false"])


class Ec2Test(unittest.TestCase):
    def test_call_uses_cli_input_json_with_api_shaped_parameters(self):
        rec = Recorder(json.dumps({"Volumes": []}))
        out = Ec2(rec, region="us-east-1").call("describe-volumes", {"VolumeIds": ["vol-0123456789abcdef0"]})
        self.assertEqual(out, {"Volumes": []})
        argv, stdin = rec.calls[0]
        self.assertEqual(argv[:6], ["aws", "ec2", "describe-volumes", "--region", "us-east-1", "--output"])
        self.assertEqual(argv[6:8], ["json", "--cli-input-json"])
        self.assertEqual(json.loads(argv[8]), {"VolumeIds": ["vol-0123456789abcdef0"]})
        self.assertIsNone(stdin)

    def test_region_is_optional(self):
        rec = Recorder("{}")
        Ec2(rec).call("create-tags", {"Resources": ["vol-1"], "Tags": []})
        self.assertEqual(rec.calls[0][0][:5], ["aws", "ec2", "create-tags", "--output", "json"])

    def test_empty_output_is_an_empty_dict(self):
        # create-tags prints nothing on success.
        self.assertEqual(Ec2(Recorder("")).call("create-tags", {"Resources": ["vol-1"], "Tags": []}), {})

    def test_describe_volume(self):
        volume = {"VolumeId": "vol-1", "AvailabilityZone": "us-east-1a", "State": "available"}
        rec = Recorder(json.dumps({"Volumes": [volume]}))
        self.assertEqual(Ec2(rec).describe_volume("vol-1"), volume)

    def test_describe_volume_that_does_not_exist(self):
        class Missing:
            def run(self, argv, stdin=None):
                raise CommandError(argv, 254, "An error occurred (InvalidVolume.NotFound) when calling the "
                                              "DescribeVolumes operation: The volume 'vol-1' does not exist.")
        self.assertIsNone(Ec2(Missing()).describe_volume("vol-1"))

    def test_other_describe_errors_propagate(self):
        class Denied:
            def run(self, argv, stdin=None):
                raise CommandError(argv, 254, "An error occurred (UnauthorizedOperation) when calling the "
                                              "DescribeVolumes operation")
        with self.assertRaises(CommandError):
            Ec2(Denied()).describe_volume("vol-1")


if __name__ == "__main__":
    unittest.main()
