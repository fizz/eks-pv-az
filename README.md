# pv-az

An EBS volume lives in one Availability Zone, and its PersistentVolume pins every pod that mounts it to that zone. After a nodegroup scales to zero and back, or its subnets change, the nodes can come up in other zones, and the pod stays `Pending` with a volume node affinity conflict.

pv-az finds those stranded volumes and moves each one to a zone where its pod can run: it stops the workload, snapshots the volume, creates a copy in the target zone, and binds the same claim name to the copy.

It is a GitHub composite action and a command-line tool. Both run the same Python program, which uses only the standard library and calls `kubectl` and the `aws` CLI.

## Modes

| Mode | What it does | Changes anything? |
|---|---|---|
| `detect` | Reports every stranded volume: namespace, claim, PV, volume ID, current zone, the zones that would work, and why. Also lists relocations that were interrupted. | Never. It makes no AWS calls. |
| `relocate` | Plans or carries out the move of one claim. Picks the target zone, unless `--to` names one. | Only with `--apply`. |
| `heal` | Continues interrupted relocations, then relocates every stranded volume, one at a time. Meant to run unattended after nodegroups scale back up. | Only with `--apply`. |

`relocate` and `heal` are dry runs by default. A dry run reads the cluster and EC2 and prints the plan, step by step. Nothing changes until you pass `--apply` (or `apply: "true"` to the action).

## Use it in a workflow

The action needs AWS credentials and a kube context on the runner. It does not need a checkout of your repository. GitHub-hosted Ubuntu runners include `kubectl` and the `aws` CLI.

```yaml
jobs:
  heal-volumes:
    needs: scale-up          # the job that brings the nodegroups back
    runs-on: ubuntu-24.04
    permissions:
      id-token: write
      contents: read
    steps:
      - uses: aws-actions/configure-aws-credentials@e1253824e5c10ff9df46874f81ed3ec929e19cfd # v6.3.0
        with:
          role-to-assume: arn:aws:iam::111122223333:role/pv-az
          aws-region: us-east-1
      - run: aws eks update-kubeconfig --name my-cluster --region us-east-1 --alias my-cluster
      - uses: fizz/eks-pv-az@FULL_COMMIT_SHA # v2.0.0
        id: heal
        with:
          mode: heal
          context: my-cluster
          region: us-east-1
          apply: "true"
```

To check without changing anything, use `mode: detect`, or leave `apply` out.

| Input | Used by | Meaning |
|---|---|---|
| `mode` | all | `detect`, `relocate` or `heal`. Default `detect`. |
| `context` | all | kube context. Empty: the current context. |
| `region` | relocate, heal | AWS region of the volumes. Empty: the `aws` CLI's region. |
| `namespace` | all | `relocate`: the claim's namespace (required). `detect`, `heal`: only this namespace. |
| `pvc` | relocate | the claim's name. |
| `to` | relocate | target zone. Empty: the tool picks one. |
| `apply` | relocate, heal | `"true"` carries out the changes. Anything else is a dry run. |

| Output | Meaning |
|---|---|
| `report` | path of the JSON report |
| `stranded` | `detect`: stranded volumes found. `heal`: claims handled. `relocate`: empty. |

The step fails (exit 1) when a relocation is refused, rolled back or failed, so a stranded volume that the tool cannot move does not go unnoticed. Volumes that cannot be evaluated are reported, but they do not fail the run.

## Use it by hand

Requirements: Python 3.11 or later, `kubectl`, and the `aws` CLI v2. Nothing to install.

```sh
git clone https://github.com/fizz/eks-pv-az && cd eks-pv-az

python -m pvaz detect --context my-cluster
python -m pvaz relocate --context my-cluster --region us-east-1 \
  --namespace monitoring --pvc data-prometheus-0            # dry run: prints the plan
python -m pvaz relocate --context my-cluster --region us-east-1 \
  --namespace monitoring --pvc data-prometheus-0 --apply    # carries it out
python -m pvaz heal --context my-cluster --region us-east-1 --apply
```

Every mode takes `--output json` and `--report FILE`. `relocate` and `heal` take `--timeout SECONDS`, which bounds each wait (pods stopping, the snapshot, the new volume, binding). The default is 1800.

If a run is interrupted, run the same command again. The progress is recorded on the old PV and on the EBS resources, so the rerun goes on from where the first run stopped.

## When is a volume stranded

A volume is stranded when no Ready, schedulable node in its zone can run the pods that use its claim. `detect`, `relocate` and `heal` all decide with the same function, so they always agree.

Whether a node "can run" the pod depends on:

- `nodeSelector`;
- required node affinity: terms are ORed, expressions are ANDed, and every operator (`In`, `NotIn`, `Exists`, `DoesNotExist`, `Gt`, `Lt`, and `matchFields` on `metadata.name`) is supported;
- taints with effect `NoSchedule` or `NoExecute`, checked against the pod's tolerations;
- the node must be Ready and not cordoned.

The zone of a node comes from `topology.kubernetes.io/zone`, then `topology.ebs.csi.aws.com/zone`, then the old `failure-domain.beta.kubernetes.io/zone`. The zone of a volume comes from `In` rules on any of those keys in the PV's node affinity.

A target zone must have a node that can run every pod using the claim. It must also hold the pods' other volumes, so a pod with a healthy volume in zone B can only move to B. Zones are ranked by how many such nodes they have.

Not considered:

- **CPU and memory fit.** The question is whether the pod can ever run in the zone, not whether a node has room this minute. Room changes all the time and the scheduler (or an autoscaler) sorts it out. A missing zone does not sort itself out. Checking fit would make `detect` flap and could move a volume only because its nodes were busy. As a result, a pod moved to a full zone stays `Pending` until room frees up.
- Pod affinity and anti-affinity, topology spread constraints, preferred (soft) node affinity, and `PreferNoSchedule` taints. None of these is a hard rule about zones.

If a pod uses a rule the tool cannot evaluate (for example a toleration operator other than `Equal` or `Exists`), the claim is reported as `unevaluated` and is never moved.

## How a relocation works

| Step | What happens |
|---|---|
| retain | The old PV gets reclaim policy `Retain`. The attempt, the claim's manifest, the owners and their replica counts are recorded in annotations on the old PV. |
| stop | The owning StatefulSet, or the Deployment behind the pod's ReplicaSet, is scaled to 0. |
| wait-detached | The tool waits until the pods are gone, no VolumeAttachment names the PV, and EC2 reports the volume `available`. |
| snapshot | Snapshot the volume. The snapshot is tagged with the attempt, the source volume, the claim, and the owners' `metadata.generation`. |
| wait-snapshot | Wait until the snapshot is `completed`. |
| create-volume | Create a volume from the snapshot in the target zone with the same size, type, IOPS, throughput, encryption, KMS key and tags (`aws:` tags excepted, since EC2 does not allow setting them). |
| wait-volume | Wait until the volume is `available`. |
| delete-claim | Delete the claim. The old PV is `Retain`, so the old volume stays. |
| create-pv | Create a PV for the new volume, pre-bound to the claim's namespace and name, with reclaim policy `Retain`. |
| create-claim | Create the claim again with the same name, labels, user annotations and spec, and `volumeName` set to the new PV. |
| wait-bound | Wait until the claim is `Bound`. |
| restore-reclaim | Give the new PV the old PV's reclaim policy. This step is skipped when that policy was `Retain`. |
| start | Scale the owners back to their recorded replica counts. |
| tag-leftovers | Tag the old volume and the snapshot with `pv-az/relocated-to: <new volume>`. |
| finish | Mark the attempt done on the old PV. |

A PVC's `volumeName` cannot be changed, which is why the claim is re-created rather than edited.

**Rollback.** Until `delete-claim`, a failure is undone. The owners are scaled back up, the attempt's snapshot and volume are tagged `pv-az/abandoned` (never deleted, never reused), and the attempt is cleared from the old PV, which stays `Retain`. After `delete-claim` there is nothing to roll back to. The workload stays stopped until the claim is bound again, and the error names the step to continue from.

**Resuming.** On a rerun, each step checks the cluster and EC2 for its own result. It finds the attempt's snapshot and volume by their tags, the new PV by its name, and the claim by its `volumeName`. A step that is already done is skipped. Volume creation uses a client token, so a retry cannot make a second copy.

**Stale snapshots.** If the workload ran again after the snapshot, the snapshot misses those writes. Someone may have scaled it up between an interrupted run and the rerun. The tool detects this through the owners' replica counts, their `metadata.generation` (any scale up and down changes it), and the pods using the claim. A stale snapshot and its copy are tagged abandoned, and a fresh snapshot is taken. The tool checks again immediately before deleting the claim.

**Refused.** These are reported, and nothing is changed:
- an owner kind other than StatefulSet or Deployment (DaemonSet, Job, a bare pod, a ReplicaSet without a Deployment);
- a StatefulSet or Deployment controlled by something else, such as an operator, which would scale it straight back;
- a StatefulSet with `persistentVolumeClaimRetentionPolicy.whenScaled: Delete`, because scaling it to zero would delete the claim;
- a finished pod that still references the claim, because Kubernetes keeps a claim that a Pod object uses, finished or not;
- an in-tree `awsElasticBlockStore` volume;
- a volume whose EC2 zone disagrees with its PV;
- a claim that is not stranded, unless `--to` is given;
- a stranded claim with no zone to go to.

## Permissions

### AWS

`detect` needs no AWS permissions. `relocate` and `heal` need:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "CopyVolumes",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeVolumes",
        "ec2:DescribeSnapshots",
        "ec2:CreateSnapshot",
        "ec2:CreateVolume",
        "ec2:CreateTags"
      ],
      "Resource": "*"
    },
    {
      "Sid": "EncryptedVolumesWithACustomerManagedKey",
      "Effect": "Allow",
      "Action": [
        "kms:Decrypt",
        "kms:DescribeKey",
        "kms:GenerateDataKeyWithoutPlaintext",
        "kms:ReEncrypt*"
      ],
      "Resource": "arn:aws:kms:us-east-1:111122223333:key/KEY_ID"
    },
    {
      "Sid": "EncryptedVolumesGrant",
      "Effect": "Allow",
      "Action": "kms:CreateGrant",
      "Resource": "arn:aws:kms:us-east-1:111122223333:key/KEY_ID",
      "Condition": { "Bool": { "kms:GrantIsForAWSResource": "true" } }
    }
  ]
}
```

`ec2:CreateTags` is used both for tagging on create (snapshots and volumes) and for tagging leftovers afterwards. No `Delete*`, `AttachVolume` or `DetachVolume` action is needed, and none should be granted.

### Kubernetes

Two ClusterRoles: one for `detect`, one for everything.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: pv-az-detect
rules:
  - apiGroups: [""]
    resources: [nodes, persistentvolumes, persistentvolumeclaims, pods]
    verbs: [list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: pv-az-relocate
rules:
  - apiGroups: [""]
    resources: [nodes, pods]
    verbs: [list]
  - apiGroups: [""]
    resources: [persistentvolumes]
    verbs: [get, list, create, patch]
  - apiGroups: [""]
    resources: [persistentvolumeclaims]
    verbs: [get, list, create, delete]
  - apiGroups: [apps]
    resources: [statefulsets, deployments]
    verbs: [get, patch]
  - apiGroups: [apps]
    resources: [replicasets]
    verbs: [get]
  - apiGroups: [storage.k8s.io]
    resources: [volumeattachments]
    verbs: [list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: pv-az
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: pv-az-relocate
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: pv-az
```

On EKS, map the workflow's IAM role to that group with an access entry:

```sh
aws eks create-access-entry --cluster-name my-cluster \
  --principal-arn arn:aws:iam::111122223333:role/pv-az --kubernetes-groups pv-az
```

To allow writes in some namespaces only, keep the cluster-scoped rules (nodes, persistentvolumes, volumeattachments, and `list` on claims and pods) in the ClusterRole. Grant the namespaced writes (claims, StatefulSets, Deployments, ReplicaSets) through a Role and RoleBinding in each of those namespaces.

## What it never does

- It never deletes an EBS volume or a snapshot.
- It never deletes a PersistentVolume.
- The only thing it deletes is the claim, and only after:
  - the claim's data is in a completed snapshot and in a new volume;
  - the old PV is `Retain`;
  - the workload has been stopped since the snapshot.
- It never scales anything except the claim's own owners, and only to 0 and back to the recorded count.
- It never reuses a snapshot that may miss writes.
- It never moves a volume that is not stranded, unless you name a zone with `--to`.
- It never touches nodes or nodegroups.
- `detect` and dry runs never write anything.

## Leftovers

After a relocation, the old volume, the snapshot and the old PV (now `Released`) are kept. Remove them by hand once the workload is healthy:

```sh
aws ec2 describe-volumes --filters Name=tag-key,Values=pv-az/relocated-to \
  --query 'Volumes[].[VolumeId,AvailabilityZone,Size]' --output text
aws ec2 describe-snapshots --owner-ids self --filters Name=tag-key,Values=pv-az/relocated-to \
  --query 'Snapshots[].[SnapshotId,VolumeId,StartTime]' --output text
kubectl get pv -o json | jq -r '.items[] | select(.metadata.annotations["pv-az/state"] == "done") | .metadata.name'
```

Resources from rolled-back attempts carry the tag `pv-az/abandoned` instead.

## Notes

- **Downtime.** The workload is down from `stop` to `start`. Most of that is the snapshot: a volume's first snapshot copies all the blocks in use, so a large volume can take a long time. A volume restored from a snapshot loads its blocks lazily, so the first reads are slower.
- **Tags** are copied as they are. This includes the CSI driver's `CSIVolumeName` and `kubernetes.io/created-for/pv/name`, which keep naming the old PV.
- **The new PV** is named `pv-az-<volume ID>`. Its node affinity uses `topology.kubernetes.io/zone`.

## License

MIT
