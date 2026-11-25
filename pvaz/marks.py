"""Names of the annotations and tags this tool writes.

Annotations on the old PersistentVolume hold the progress of a relocation, so
a rerun can find it even after the claim is gone. Tags on EBS resources let a
person find what the tool left behind.
"""

PREFIX = "pv-az"


def key(name):
    return "%s/%s" % (PREFIX, name)


# Annotations on the old PersistentVolume.
ATTEMPT = key("attempt")              # id of the relocation attempt
CLAIM = key("claim")                  # namespace/name of the claim being moved
TARGET_ZONE = key("target-zone")
SOURCE_VOLUME = key("source-volume")  # also a tag on the snapshot and the new volume
CLAIM_MANIFEST = key("claim-manifest")
OWNERS = key("owners")                # JSON list of {kind, name, replicas}
RECLAIM_POLICY = key("reclaim-policy")
SNAPSHOT = key("snapshot")            # also a tag on the new volume
NEW_VOLUME = key("new-volume")
NEW_PV = key("new-pv")
STATE = key("state")                  # running | done
LAST_ABORT = key("last-abort")

# Annotation on the new PersistentVolume.
SOURCE_PV = key("source-pv")

# Tags.
RELOCATED_TO = key("relocated-to")    # on the old volume and the snapshot when done
ABANDONED = key("abandoned")          # on a snapshot or volume of an attempt that was rolled back

PROGRESS_ANNOTATIONS = (ATTEMPT, CLAIM, TARGET_ZONE, SOURCE_VOLUME, CLAIM_MANIFEST, OWNERS, RECLAIM_POLICY,
                        SNAPSHOT, NEW_VOLUME, NEW_PV, STATE)


def annotations(obj):
    return (obj.get("metadata") or {}).get("annotations") or {}


def in_progress(pv):
    marks = annotations(pv)
    return bool(marks.get(ATTEMPT)) and marks.get(STATE) != "done"
