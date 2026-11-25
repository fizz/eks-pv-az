import unittest

from pvaz.scheduling import UnsupportedSpec, node_problems, node_zone, tolerates
from tests.builders import node, pod, required_affinity


class TolerationTest(unittest.TestCase):
    TAINT = {"key": "dedicated", "value": "db", "effect": "NoSchedule"}

    def test_equal_operator_needs_same_key_value_and_effect(self):
        self.assertTrue(tolerates([{"key": "dedicated", "operator": "Equal", "value": "db",
                                    "effect": "NoSchedule"}], self.TAINT))
        self.assertFalse(tolerates([{"key": "dedicated", "operator": "Equal", "value": "web",
                                     "effect": "NoSchedule"}], self.TAINT))
        self.assertFalse(tolerates([{"key": "dedicated", "operator": "Equal", "value": "db",
                                     "effect": "NoExecute"}], self.TAINT))
        self.assertFalse(tolerates([{"key": "other", "operator": "Equal", "value": "db",
                                     "effect": "NoSchedule"}], self.TAINT))

    def test_operator_defaults_to_equal(self):
        self.assertTrue(tolerates([{"key": "dedicated", "value": "db", "effect": "NoSchedule"}],
                                  self.TAINT))
        self.assertFalse(tolerates([{"key": "dedicated", "value": "web", "effect": "NoSchedule"}],
                                   self.TAINT))

    def test_exists_ignores_value(self):
        self.assertTrue(tolerates([{"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}],
                                  self.TAINT))

    def test_empty_effect_matches_every_effect(self):
        self.assertTrue(tolerates([{"key": "dedicated", "operator": "Exists"}], self.TAINT))
        self.assertTrue(tolerates([{"key": "dedicated", "operator": "Equal", "value": "db"}],
                                  {"key": "dedicated", "value": "db", "effect": "NoExecute"}))

    def test_empty_key_with_exists_matches_every_key(self):
        self.assertTrue(tolerates([{"operator": "Exists"}], self.TAINT))
        self.assertTrue(tolerates([{"operator": "Exists", "effect": "NoSchedule"}], self.TAINT))
        self.assertFalse(tolerates([{"operator": "Exists", "effect": "NoExecute"}], self.TAINT))

    def test_taint_without_value_matches_equal_with_empty_value(self):
        taint = {"key": "spot", "effect": "NoSchedule"}
        self.assertTrue(tolerates([{"key": "spot", "operator": "Equal", "value": "",
                                    "effect": "NoSchedule"}], taint))
        self.assertTrue(tolerates([{"key": "spot", "effect": "NoSchedule"}], taint))

    def test_no_tolerations(self):
        self.assertFalse(tolerates([], self.TAINT))
        self.assertFalse(tolerates(None, self.TAINT))

    def test_unknown_toleration_operator_is_unsupported(self):
        with self.assertRaises(UnsupportedSpec):
            tolerates([{"key": "dedicated", "operator": "Gt", "value": "3", "effect": "NoSchedule"}],
                      self.TAINT)


class NodeZoneTest(unittest.TestCase):
    def test_reads_well_known_zone_label(self):
        self.assertEqual(node_zone(node("a1", "us-east-1a")), "us-east-1a")

    def test_falls_back_to_csi_zone_label(self):
        n = node("a1", None, labels={"topology.ebs.csi.aws.com/zone": "us-east-1c"})
        self.assertEqual(node_zone(n), "us-east-1c")

    def test_no_zone_label(self):
        self.assertIsNone(node_zone(node("a1", None)))


class NodeProblemsTest(unittest.TestCase):
    def test_plain_pod_fits_plain_ready_node(self):
        self.assertEqual(node_problems(pod("app-0"), node("n1", "us-east-1a")), [])

    def test_not_ready_node(self):
        self.assertEqual(node_problems(pod("app-0"), node("n1", "us-east-1a", ready="False")),
                         ["node is not Ready"])
        self.assertEqual(node_problems(pod("app-0"), node("n1", "us-east-1a", ready="Unknown")),
                         ["node is not Ready"])

    def test_node_without_ready_condition_is_not_ready(self):
        n = node("n1", "us-east-1a")
        n["status"]["conditions"] = [c for c in n["status"]["conditions"] if c["type"] != "Ready"]
        self.assertEqual(node_problems(pod("app-0"), n), ["node is not Ready"])

    def test_cordoned_node_is_unusable_even_when_pod_tolerates_the_taint(self):
        p = pod("app-0", tolerations=[{"operator": "Exists"}])
        self.assertEqual(node_problems(p, node("n1", "us-east-1a", unschedulable=True)),
                         ["node is cordoned"])

    def test_node_selector_must_match_every_label(self):
        p = pod("app-0", node_selector={"workload": "db", "kubernetes.io/os": "linux"})
        self.assertEqual(node_problems(p, node("n1", "us-east-1a", labels={"workload": "db"})), [])
        self.assertEqual(node_problems(p, node("n1", "us-east-1a", labels={"workload": "web"})),
                         ["nodeSelector workload=db does not match"])
        self.assertEqual(node_problems(p, node("n1", "us-east-1a")),
                         ["nodeSelector workload=db does not match"])

    def test_untolerated_noschedule_and_noexecute_taints_block(self):
        taints = [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"},
                  {"key": "maintenance", "effect": "NoExecute"}]
        self.assertEqual(node_problems(pod("app-0"), node("n1", "us-east-1a", taints=taints)),
                         ["taint dedicated=gpu:NoSchedule is not tolerated",
                          "taint maintenance:NoExecute is not tolerated"])

    def test_prefer_no_schedule_taint_does_not_block(self):
        taints = [{"key": "spot", "value": "true", "effect": "PreferNoSchedule"}]
        self.assertEqual(node_problems(pod("app-0"), node("n1", "us-east-1a", taints=taints)), [])

    def test_tolerated_taint_does_not_block(self):
        taints = [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]
        p = pod("app-0", tolerations=[{"key": "dedicated", "operator": "Equal", "value": "gpu",
                                       "effect": "NoSchedule"}])
        self.assertEqual(node_problems(p, node("n1", "us-east-1a", taints=taints)), [])

    def test_several_problems_are_all_reported(self):
        p = pod("app-0", node_selector={"workload": "db"})
        n = node("n1", "us-east-1a", ready="False", unschedulable=True,
                 taints=[{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}])
        self.assertEqual(node_problems(p, n), [
            "node is not Ready",
            "node is cordoned",
            "nodeSelector workload=db does not match",
            "taint dedicated=gpu:NoSchedule is not tolerated",
        ])


class RequiredAffinityTest(unittest.TestCase):
    MISMATCH = ["required node affinity does not match"]

    def check(self, affinity, labels, name="n1"):
        return node_problems(pod("app-0", affinity=affinity), node(name, "us-east-1a", labels=labels))

    def test_in(self):
        aff = required_affinity([("tier", "In", ["db", "cache"])])
        self.assertEqual(self.check(aff, {"tier": "cache"}), [])
        self.assertEqual(self.check(aff, {"tier": "web"}), self.MISMATCH)
        self.assertEqual(self.check(aff, {}), self.MISMATCH)

    def test_not_in_matches_when_label_is_absent(self):
        aff = required_affinity([("tier", "NotIn", ["web"])])
        self.assertEqual(self.check(aff, {"tier": "db"}), [])
        self.assertEqual(self.check(aff, {}), [])
        self.assertEqual(self.check(aff, {"tier": "web"}), self.MISMATCH)

    def test_exists_and_does_not_exist(self):
        self.assertEqual(self.check(required_affinity([("gpu", "Exists", None)]), {"gpu": ""}), [])
        self.assertEqual(self.check(required_affinity([("gpu", "Exists", None)]), {}), self.MISMATCH)
        self.assertEqual(self.check(required_affinity([("gpu", "DoesNotExist", None)]), {}), [])
        self.assertEqual(self.check(required_affinity([("gpu", "DoesNotExist", None)]), {"gpu": "a"}),
                         self.MISMATCH)

    def test_gt_and_lt_compare_integers(self):
        self.assertEqual(self.check(required_affinity([("gen", "Gt", ["6"])]), {"gen": "7"}), [])
        self.assertEqual(self.check(required_affinity([("gen", "Gt", ["6"])]), {"gen": "6"}), self.MISMATCH)
        self.assertEqual(self.check(required_affinity([("gen", "Lt", ["6"])]), {"gen": "5"}), [])
        self.assertEqual(self.check(required_affinity([("gen", "Lt", ["6"])]), {"gen": "6"}), self.MISMATCH)

    def test_gt_with_missing_or_non_integer_label_does_not_match(self):
        self.assertEqual(self.check(required_affinity([("gen", "Gt", ["6"])]), {}), self.MISMATCH)
        self.assertEqual(self.check(required_affinity([("gen", "Gt", ["6"])]), {"gen": "seven"}),
                         self.MISMATCH)

    def test_expressions_in_one_term_are_anded(self):
        aff = required_affinity([("tier", "In", ["db"]), ("gpu", "DoesNotExist", None)])
        self.assertEqual(self.check(aff, {"tier": "db"}), [])
        self.assertEqual(self.check(aff, {"tier": "db", "gpu": "yes"}), self.MISMATCH)

    def test_terms_are_ored(self):
        aff = required_affinity([("tier", "In", ["db"])], [("tier", "In", ["cache"])])
        self.assertEqual(self.check(aff, {"tier": "cache"}), [])
        self.assertEqual(self.check(aff, {"tier": "db"}), [])
        self.assertEqual(self.check(aff, {"tier": "web"}), self.MISMATCH)

    def test_empty_term_matches_no_node(self):
        aff = required_affinity({})
        self.assertEqual(self.check(aff, {"tier": "db"}), self.MISMATCH)

    def test_match_fields_on_node_name(self):
        aff = required_affinity({"matchFields": [
            {"key": "metadata.name", "operator": "In", "values": ["n2"]}]})
        self.assertEqual(self.check(aff, {}, name="n2"), [])
        self.assertEqual(self.check(aff, {}, name="n1"), self.MISMATCH)

    def test_pod_zone_affinity_is_checked_against_node_labels(self):
        aff = required_affinity([("topology.kubernetes.io/zone", "In", ["us-east-1b"])])
        self.assertEqual(node_problems(pod("app-0", affinity=aff), node("n1", "us-east-1a")),
                         self.MISMATCH)
        self.assertEqual(node_problems(pod("app-0", affinity=aff), node("n2", "us-east-1b")), [])

    def test_preferred_affinity_is_ignored(self):
        aff = {"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [
            {"weight": 1, "preference": {"matchExpressions": [
                {"key": "tier", "operator": "In", "values": ["db"]}]}}]}}
        self.assertEqual(self.check(aff, {}), [])

    def test_unknown_affinity_operator_is_unsupported(self):
        aff = required_affinity([("tier", "Matches", ["d.*"])])
        with self.assertRaises(UnsupportedSpec):
            self.check(aff, {"tier": "db"})


if __name__ == "__main__":
    unittest.main()
