import unittest

from delivery import deliver_proposal
from preflight import validate_fixture_patch
from repair_demo import (
    STATE_ISSUE, FixtureGitHub, fixture_conditions, fixture_config, fixture_draft, run_demo,
)
from review_cycle import register_proposal
from scan import checkpoint_cycle


class RepairDemoTests(unittest.TestCase):
    def setUp(self):
        self.now, self.baseline, self.first, self.candidate = fixture_conditions()
        self.api = FixtureGitHub(self.baseline)
        self.config = fixture_config()
        report = checkpoint_cycle(self.config, self.api, STATE_ISSUE)
        incident = report["episode_preview"]["active"][0]["incident_id"]
        self.draft = fixture_draft(self.api, self.config, incident, self.baseline, self.candidate)
        self.messages = []

    def deliver(self, issue, proposal, sender=None):
        return deliver_proposal(
            self.api, self.config, STATE_ISSUE, issue, proposal["revision"],
            "sender@example.com", "owner@example.com", sender or self.messages.append,
        )

    def test_exact_repair_feedback_and_recovery(self):
        self.assertEqual(run_demo(), {
            "transport": "offline capture", "failure": "fail",
            "repeat_reused_episode": True, "private_fixture_issues": 2,
            "captured_emails": 2, "exact_diff_and_link": True,
            "owner_feedback": "feedback", "approved_fixture_test": "succeeded",
            "simulated_release": "pass", "original_episode_recovered": True,
        })

    def test_passing_fixture_that_does_not_match_exact_diff_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "does not match the proposed diff"):
            validate_fixture_patch(self.draft, self.baseline, self.first, self.now)

    def test_unvalidated_revision_is_not_delivered(self):
        issue = register_proposal(self.api, self.config, STATE_ISSUE, self.draft)
        with self.assertRaisesRegex(ValueError, "requires exact validation"):
            self.deliver(issue, self.draft)
        self.assertEqual(self.messages, [])

    def test_recovered_episode_is_not_delivered(self):
        proposal = validate_fixture_patch(self.draft, self.baseline, self.candidate, self.now)
        issue = register_proposal(self.api, self.config, STATE_ISSUE, proposal)
        self.api.output = self.candidate
        checkpoint_cycle(self.config, self.api, STATE_ISSUE)
        with self.assertRaisesRegex(ValueError, "no confirmed active episode"):
            self.deliver(issue, proposal)
        self.assertEqual(self.messages, [])

    def test_crash_after_transport_accepts_does_not_resend(self):
        proposal = validate_fixture_patch(self.draft, self.baseline, self.candidate, self.now)
        issue = register_proposal(self.api, self.config, STATE_ISSUE, proposal)

        def interrupted(message):
            self.messages.append(message)
            raise SystemExit

        with self.assertRaises(SystemExit):
            self.deliver(issue, proposal, interrupted)
        self.assertEqual(self.deliver(issue, proposal), "uncertain")
        self.assertEqual(self.deliver(issue, proposal), "uncertain")
        self.assertEqual(len(self.messages), 1)
