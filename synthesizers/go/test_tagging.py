import unittest

from tagging import resolve_label_route, resolve_label_tag, resolve_route, resolve_tag


class TestResolveTag(unittest.TestCase):
    def test_from_domain_match(self):
        message = {"from_address": "someone@example.org", "subject": "Header issue"}
        rules = [{"from_domain": "example.org", "tag": "#msm"}]
        self.assertEqual(resolve_tag(message, rules), "#msm")

    def test_from_domain_is_case_insensitive(self):
        message = {"from_address": "Someone@EXAMPLE.ORG", "subject": ""}
        rules = [{"from_domain": "example.org", "tag": "#msm"}]
        self.assertEqual(resolve_tag(message, rules), "#msm")

    def test_from_address_exact_match(self):
        message = {"from_address": "sam@example.com", "subject": ""}
        rules = [{"from_address": "sam@example.com", "tag": "#friend"}]
        self.assertEqual(resolve_tag(message, rules), "#friend")

    def test_subject_contains_match(self):
        message = {"from_address": "random@somewhere.test", "subject": "Your HostPapa invoice is ready"}
        rules = [{"subject_contains": "hostpapa", "tag": "#example"}]
        self.assertEqual(resolve_tag(message, rules), "#example")

    def test_first_matching_rule_wins(self):
        message = {"from_address": "someone@example.org", "subject": "invoice"}
        rules = [
            {"subject_contains": "invoice", "tag": "#billing"},
            {"from_domain": "example.org", "tag": "#msm"},
        ]
        self.assertEqual(resolve_tag(message, rules), "#billing")

    def test_to_domain_match(self):
        message = {"from_address": "parent@example.com", "to": ["admin@example.com"], "subject": ""}
        rules = [{"to_domain": "example.com", "tag": "#example"}]
        self.assertEqual(resolve_tag(message, rules), "#example")

    def test_to_address_exact_match(self):
        message = {"from_address": "parent@example.com", "to": ["info@example.com"], "subject": ""}
        rules = [{"to_address": "info@example.com", "tag": "#example"}]
        self.assertEqual(resolve_tag(message, rules), "#example")

    def test_cc_domain_match(self):
        message = {"from_address": "parent@example.com", "cc": ["treasurer@example.com"], "subject": ""}
        rules = [{"cc_domain": "example.com", "tag": "#example"}]
        self.assertEqual(resolve_tag(message, rules), "#example")

    def test_to_domain_does_not_match_unrelated_recipient(self):
        message = {"from_address": "parent@example.com", "to": ["someone@example.org"], "subject": ""}
        rules = [{"to_domain": "example.com", "tag": "#example"}]
        self.assertIsNone(resolve_tag(message, rules))

    def test_missing_to_and_cc_fields_do_not_raise(self):
        message = {"from_address": "parent@example.com", "subject": ""}
        rules = [{"to_domain": "example.com", "tag": "#example"}]
        self.assertIsNone(resolve_tag(message, rules))

    def test_falls_back_to_default_tag(self):
        message = {"from_address": "nobody@nowhere.test", "subject": "hi"}
        self.assertEqual(resolve_tag(message, [], default_tag="#misc"), "#misc")

    def test_no_match_no_default_returns_none(self):
        message = {"from_address": "nobody@nowhere.test", "subject": "hi"}
        self.assertIsNone(resolve_tag(message, []))


class TestResolveRoute(unittest.TestCase):
    def test_matching_rule_with_its_own_task_route_overrides(self):
        message = {"from_address": "someone@example.com", "subject": ""}
        rules = [{"from_domain": "example.com", "tag": "#client", "task_route": "go_jems_tasks"}]
        self.assertEqual(resolve_route(message, rules, default_route="go_personal_tasks"), "go_jems_tasks")

    def test_matching_rule_with_no_task_route_falls_back_to_default(self):
        message = {"from_address": "family@example.com", "subject": ""}
        rules = [{"from_address": "family@example.com", "tag": "#family"}]
        self.assertEqual(resolve_route(message, rules, default_route="go_personal_tasks"), "go_personal_tasks")

    def test_no_match_falls_back_to_default(self):
        message = {"from_address": "nobody@nowhere.test", "subject": "hi"}
        self.assertEqual(resolve_route(message, [], default_route="go_personal_tasks"), "go_personal_tasks")

    def test_no_match_no_default_returns_none(self):
        message = {"from_address": "nobody@nowhere.test", "subject": "hi"}
        self.assertIsNone(resolve_route(message, []))

    def test_tag_and_route_come_from_the_same_matched_rule(self):
        message = {"from_address": "someone@a.test", "subject": "invoice"}
        rules = [
            {"subject_contains": "invoice", "tag": "#billing", "task_route": "go_billing_tasks"},
            {"from_domain": "a.com", "tag": "#a", "task_route": "go_jems_tasks"},
        ]
        self.assertEqual(resolve_tag(message, rules), "#billing")
        self.assertEqual(resolve_route(message, rules), "go_billing_tasks")


class TestResolveLabelTag(unittest.TestCase):
    def test_matches_a_label_case_insensitively(self):
        rules = [{"label": "Family", "tag": "#family"}]
        self.assertEqual(resolve_label_tag(["family"], rules), "#family")
        self.assertEqual(resolve_label_tag(["FAMILY"], rules), "#family")

    def test_first_matching_label_rule_wins(self):
        rules = [
            {"label": "Services", "tag": "#services"},
            {"label": "Family", "tag": "#family"},
        ]
        self.assertEqual(resolve_label_tag(["Family", "Services"], rules), "#services")

    def test_no_matching_label_falls_back_to_default(self):
        self.assertEqual(resolve_label_tag(["Work"], [{"label": "Family", "tag": "#family"}],
                                            default_tag="#misc"), "#misc")

    def test_no_labels_at_all_returns_default(self):
        self.assertIsNone(resolve_label_tag([], [{"label": "Family", "tag": "#family"}]))


class TestResolveLabelRoute(unittest.TestCase):
    def test_matching_rule_with_its_own_task_route_overrides(self):
        rules = [{"label": "Family", "tag": "#family", "task_route": "go_personal_tasks"}]
        self.assertEqual(
            resolve_label_route(["Family"], rules, default_route="go_jems_tasks"),
            "go_personal_tasks",
        )

    def test_matching_rule_with_no_task_route_falls_back_to_default(self):
        rules = [{"label": "Family", "tag": "#family"}]
        self.assertEqual(
            resolve_label_route(["Family"], rules, default_route="go_jems_tasks"),
            "go_jems_tasks",
        )

    def test_no_match_falls_back_to_default(self):
        self.assertEqual(resolve_label_route(["Work"], [], default_route="go_jems_tasks"), "go_jems_tasks")


if __name__ == "__main__":
    unittest.main()
