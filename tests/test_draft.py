import unittest
from unittest.mock import Mock, patch

from draft import draft_for_incident


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.config = {"mode": "active"}
        self.answer = {"edits": []}
        self.request = {
            "incident_id": "a" * 64,
            "base_sha": "b" * 40,
            "paths": ["app.py"],
            "allowed_paths": ["app.py"],
            "scope": {"operation": "test_only"},
        }
        self.candidate = {
            "incident_id": self.request["incident_id"],
            "repo": "example-owner/example-app",
        }

    def test_draft_uses_repository_from_current_candidate(self):
        with (
            patch("draft.plan_cycle", return_value={
                "repair_candidates": [self.candidate],
            }) as planner,
            patch("draft.prepare_repair") as prepare,
        ):
            draft_for_incident(self.config, self.api, 7, self.request, self.answer)
        planner.assert_called_once_with(self.config, self.api, 7)
        prepare.assert_called_once_with(
            self.api, self.config, "example-owner/example-app", "b" * 40,
            ["app.py"], ["app.py"], self.answer, scope=self.request["scope"],
            incident_id=self.candidate["incident_id"],
        )

    def test_mismatched_or_ambiguous_incident_stops_before_preparing_patch(self):
        for candidates in ([], [self.candidate, self.candidate]):
            with (
                self.subTest(candidates=candidates),
                patch("draft.plan_cycle", return_value={
                    "repair_candidates": candidates,
                    "new_coverage_gaps": [self.candidate],
                }),
                patch("draft.prepare_repair") as prepare,
            ):
                with self.assertRaisesRegex(ValueError, "not a new repair candidate"):
                    draft_for_incident(
                        self.config, self.api, 7, self.request, self.answer
                    )
                prepare.assert_not_called()
