import json
import unittest

from execution import claim_execution
from proposals import make_proposal
from review_cycle import reconcile_review, register_proposal
from state import StateError
import test_proposal_store


class EpisodeReviewTests(unittest.TestCase):
    def setUp(self):
        self.api, self.config, sample, self.responses = test_proposal_store.ProposalStoreTests().fixture()
        self.owner = self.responses["/user"]
        self.control = "/repos/" + self.config["control_repo"]
        self.state_path = self.control + "/issues/7"
        self.episode = {
            "app": "sample", "repo": sample["repo"], "check": "workflow",
            "incident_id": "c" * 64, "episode_id": "d" * 64,
        }
        self.state = {
            "schema_version": 4,
            "checks": [{"status": "fail", "incident_id": self.episode["incident_id"]}],
            "executions": [], "outbox": [], "episodes": [self.episode],
        }
        self.responses[self.state_path]["body"] = json.dumps(self.state)
        self.api.update_issue_body.side_effect = self.update
        self.api.create_issue.side_effect = self.create
        self.api.pages.side_effect = self.pages
        self.issues = []
        self.comments = {}
        self.record = {
            **{key: value for key, value in sample.items() if key != "revision"},
            "incident_id": self.episode["incident_id"],
            "episode_id": self.episode["episode_id"],
            "scope": {
                "operation": "test_only", "base_branch": "main",
                "test_profile": "fixture", "test_profile_sha256": "e" * 64,
            },
        }
        self.proposal = make_proposal(self.record)

    def update(self, path, body):
        self.responses[path]["body"] = body
        return self.responses[path]

    def create(self, path, title, body):
        number = 8 + len(self.issues)
        item = {
            "title": title, "body": body, "number": number, "state": "open",
            "user": self.owner, "html_url": f"https://github.com/{self.config['control_repo']}/issues/{number}",
        }
        self.issues.append(item)
        self.responses[f"{path}/{number}"] = item
        return item

    def pages(self, path):
        return self.comments.get(path.split("?")[0], []) if "/comments?" in path else self.issues

    def reply(self, number, body, identifier=21):
        timestamp = "2026-11-22T12:00:00Z"
        self.comments[f"{self.control}/issues/{number}/comments"] = [{
            "id": identifier, "user": self.owner, "body": body,
            "created_at": timestamp, "updated_at": timestamp,
        }]

    def register(self, proposal=None):
        return register_proposal(self.api, self.config, 7, proposal or self.proposal)

    def test_feedback_retires_old_revision_and_reject_suppresses_replacement(self):
        issue = self.register()
        self.assertEqual(self.register(), issue)
        self.api.create_issue.assert_called_once()
        self.reply(issue, "Try a narrower fix")
        self.assertEqual(
            reconcile_review(self.api, self.config, 7, self.proposal, issue), "feedback",
        )
        self.reply(issue, "Approve")
        with self.assertRaises(StateError):
            claim_execution(self.api, self.config, 7, issue, self.proposal["revision"])

        replacement = make_proposal({**self.record, "diff": "-old\n+revised\n"})
        second = self.register(replacement)
        self.assertNotEqual(second, issue)
        self.reply(second, "Reject")
        self.assertEqual(reconcile_review(self.api, self.config, 7, replacement, second), "reject")
        with self.assertRaises(ValueError):
            self.register(make_proposal({**self.record, "diff": "-old\n+third\n"}))
        self.assertEqual(self.api.create_issue.call_count, 2)

    def test_stale_base_does_not_reserve_or_create_issue(self):
        target = "/repos/" + self.proposal["repo"] + "/commits/main"
        fresh = self.responses[target]
        self.responses[target] = {"sha": "f" * 40}
        with self.assertRaisesRegex(ValueError, "base commit is no longer current"):
            self.register()
        self.api.update_issue_body.assert_not_called()
        self.api.create_issue.assert_not_called()
        self.responses[target] = fresh
        self.assertEqual(self.register(), 8)

    def test_retired_issue_cannot_restart_review(self):
        issue = self.register()
        self.reply(issue, "Approve")
        self.responses[self.state_path]["body"] = json.dumps(self.state)
        with self.assertRaisesRegex(ValueError, "existing issue cannot start a new review"):
            self.register()
        self.api.create_issue.assert_called_once()

    def test_reconciles_issue_created_before_response_was_lost(self):
        def accepted(path, title, body):
            self.create(path, title, body)
            raise OSError("Response lost")
        self.api.create_issue.side_effect = accepted
        with self.assertRaises(OSError):
            self.register()
        self.assertEqual(self.register(), 8)
        self.api.create_issue.assert_called_once()

    def test_uncertain_issue_is_never_created_again_blindly(self):
        self.api.create_issue.side_effect = OSError("Response lost")
        with self.assertRaises(OSError):
            self.register()
        with self.assertRaisesRegex(ValueError, "uncertain creation attempt"):
            self.register()
        self.api.create_issue.assert_called_once()

    def test_recovery_or_recurrence_invalidates_old_approval(self):
        issue = self.register()
        self.reply(issue, "Approve")
        self.assertEqual(
            reconcile_review(self.api, self.config, 7, self.proposal, issue), "approve",
        )
        self.state["episodes"] = []
        self.state["checks"] = []
        self.responses[self.state_path]["body"] = json.dumps(self.state)
        with self.assertRaises(StateError):
            claim_execution(self.api, self.config, 7, issue, self.proposal["revision"])
        self.state["episodes"] = [{**self.episode, "episode_id": "f" * 64}]
        self.state["checks"] = [{"status": "fail", "incident_id": self.episode["incident_id"]}]
        self.responses[self.state_path]["body"] = json.dumps(self.state)
        with self.assertRaises(StateError):
            claim_execution(self.api, self.config, 7, issue, self.proposal["revision"])
