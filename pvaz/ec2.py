"""The aws CLI's ec2 commands, through the executor.

Parameters go in with --cli-input-json, so they have the same names and shape
as the EC2 API reference (VolumeId, TagSpecifications, ...).
"""

import json

from pvaz.executor import CommandError


class Ec2:
    def __init__(self, executor, region=None):
        self.executor = executor
        self.region = region

    def call(self, operation, params):
        argv = ["aws", "ec2", operation]
        if self.region:
            argv += ["--region", self.region]
        argv += ["--output", "json", "--cli-input-json", json.dumps(params, sort_keys=True)]
        out = self.executor.run(argv)
        return json.loads(out) if out.strip() else {}

    def describe_volume(self, volume_id):
        try:
            volumes = self.call("describe-volumes", {"VolumeIds": [volume_id]}).get("Volumes") or []
        except CommandError as exc:
            if "InvalidVolume.NotFound" in exc.stderr:
                return None
            raise
        return volumes[0] if volumes else None
