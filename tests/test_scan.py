from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from config import ConfigError
from scan import checkpoint_cycle, main, plan_cycle, scan
from state import StateError


class ScanTests(unittest.TestCase):
    def fixture(self):
        return json.loads(Path("config.example.json").read_text())

    def api(self):
        api = Mock()
        api.get.return_value = {
            "id": 12345,
            "login": "example-owner",
        }
        return api

    def test_offline_validation_never_creates_client(self):
        with patch("scan.GitHub") as client:
            with redirect_stdout(io.StringIO()):
                result = main([
                    "validate", "--config", "config.example.json",
                ])
            self.assertEqual(result, 0)
            client.assert_not_called()

    def test_successful_scan(self):
        with patch("scan.check_workflow", return_value=("pass", "OK")):
            report = scan(self.fixture(), self.api())
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["checks"][0]["app"], "example-app")
        self.assertNotIn("incident_id", report["checks"][0])
        self.assertEqual(report["repair_candidates"], [])
        self.assertEqual(report["new_coverage_gaps"], [])

    def test_missing_evidence_is_not_healthy(self):
        with patch("scan.check_workflow", return_value=("unknown", "No access")):
            report = scan(self.fixture(), self.api())
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["repair_candidates"], [])
        self.assertEqual(report["new_coverage_gaps"], report["checks"])
        self.assertRegex(report["checks"][0]["incident_id"], r"^[0-9a-f]{64}$")

    def test_failed_check_is_reported(self):
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            report = scan(self.fixture(), self.api())
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["repair_candidates"], report["checks"])
        self.assertEqual(report["new_coverage_gaps"], [])
        self.assertRegex(report["checks"][0]["incident_id"], r"^[0-9a-f]{64}$")

    def test_repeated_failure_keeps_same_incident(self):
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            first = scan(self.fixture(), self.api())
            second = scan(self.fixture(), self.api())
        self.assertEqual(
            first["checks"][0]["incident_id"],
            second["checks"][0]["incident_id"],
        )

    def test_wrong_owner_blocks_checks(self):
        api = self.api()
        api.get.return_value["id"] = 99999
        with patch("scan.check_workflow") as check:
            with self.assertRaises(ConfigError):
                scan(self.fixture(), api)
            check.assert_not_called()

    def test_active_mode_is_blocked_before_network(self):
        config = self.fixture()
        config["mode"] = "active"
        api = self.api()
        with self.assertRaises(ConfigError):
            scan(config, api)
        api.get.assert_not_called()

    def test_scan_distinguishes_new_and_continuing_problems(self):
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            first = scan(self.fixture(), self.api())
            repeated = scan(self.fixture(), self.api(), previous=first)
        self.assertEqual(first["new_incidents"], first["checks"])
        self.assertEqual(repeated["new_incidents"], [])
        self.assertEqual(repeated["repair_candidates"], [])
        self.assertEqual(repeated["new_coverage_gaps"], [])

    def test_scan_recovery_and_recurrence(self):
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            failed = scan(self.fixture(), self.api())
        with patch("scan.check_workflow", return_value=("pass", "OK")):
            recovered = scan(self.fixture(), self.api(), previous=failed)
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            recurred = scan(self.fixture(), self.api(), previous=recovered)
        self.assertEqual(recovered["new_incidents"], [])
        self.assertEqual(recurred["new_incidents"], recurred["checks"])

    def test_plan_cli_reports_continuing_failure_without_requeuing_it(self):
        with patch("scan.check_workflow", return_value=("fail", "Stale")):
            first = scan(self.fixture(), self.api())
        config = {**self.fixture(), "mode": "active"}
        previous = {"schema_version": 1, "checks": [{
            "status": "fail",
            "incident_id": first["checks"][0]["incident_id"],
        }]}
        api = self.api()
        output = io.StringIO()
        with (
            patch("scan.load", return_value=config),
            patch("scan.GitHub", return_value=api),
            patch("scan.load_state", return_value=previous) as loader,
            patch("scan.check_workflow", return_value=("fail", "Stale")),
            redirect_stdout(output),
        ):
            result = main(["plan", "--state-issue", "7"])
        self.assertEqual(result, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["mode"], "plan")
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["repair_candidates"], [])
        loader.assert_called_once_with(api, config, 7)
        api.update_issue_body.assert_not_called()
        api.create_issue.assert_not_called()

    def test_opt_in_episode_preview_keeps_pending_work_and_requires_real_recovery(self):
        config = {**self.fixture(), "mode": "active"}
        api = self.api()
        previous = {"schema_version": 1, "checks": []}

        def poll(status, detail):
            with (
                patch("scan.load_state", return_value=previous),
                patch("scan.check_workflow", return_value=(status, detail)),
            ):
                return plan_cycle(config, api, 7, with_episode_preview=True)

        first = poll("fail", "Stale")
        active, = first["episode_preview"]["active"]
        previous = {
            "schema_version": 4,
            "checks": [{"status": "fail", "incident_id": active["incident_id"]}],
            "executions": [], "outbox": [], "episodes": [active],
        }
        repeated = poll("fail", "Stale")
        self.assertEqual(repeated["repair_candidates"], [])
        pending, = repeated["episode_preview"]["pending"]
        self.assertEqual(pending["episode_id"], active["episode_id"])

        unknown = poll("unknown", "No access")["episode_preview"]
        self.assertEqual(unknown, {"active": [active], "pending": [], "recovered": []})
        changed = poll("fail", "Failed")["episode_preview"]["active"][0]
        self.assertEqual(changed["episode_id"], active["episode_id"])
        self.assertNotEqual(changed["incident_id"], active["incident_id"])
        recovered = poll("pass", "OK")["episode_preview"]
        self.assertEqual(recovered["active"], [])
        self.assertEqual(recovered["recovered"], [active["episode_id"]])

        previous = {**previous, "checks": [], "episodes": recovered["active"]}
        recurrence, = poll("fail", "Stale")["episode_preview"]["active"]
        self.assertEqual(recurrence["incident_id"], active["incident_id"])
        self.assertNotEqual(recurrence["episode_id"], active["episode_id"])
        api.create_issue.assert_not_called()
        api.update_issue_body.assert_not_called()

    def test_checkpoint_retains_pending_episode_over_restart(self):
        config = {**self.fixture(), "mode": "active"}
        api = self.api()
        previous = {"schema_version": 1, "checks": []}

        def save(api, config, issue, state, *, expected):
            nonlocal previous
            self.assertEqual(expected, previous)
            previous = json.loads(json.dumps(state))

        def poll(status, detail):
            with (
                patch("scan.load_state", return_value=previous),
                patch("scan.save_state", side_effect=save) as writer,
                patch("scan.check_workflow", return_value=(status, detail)),
            ):
                report = checkpoint_cycle(config, api, 7)
            return report, writer.call_count

        first, writes = poll("fail", "Stale")
        self.assertEqual(writes, 1)
        self.assertEqual(previous["schema_version"], 4)
        opened, = previous["episodes"]
        repeated, writes = poll("fail", "Stale")
        self.assertEqual(writes, 0)
        self.assertFalse(repeated["repair_candidates"])
        pending, = repeated["episode_preview"]["pending"]
        self.assertEqual(pending["episode_id"], opened["episode_id"])

        poll("unknown", "No access")
        self.assertEqual(previous["episodes"], [opened])
        poll("pass", "OK")
        self.assertEqual(previous["episodes"], [])
        recurred, _ = poll("fail", "Stale")
        self.assertEqual(previous["episodes"][0]["incident_id"], opened["incident_id"])
        self.assertNotEqual(previous["episodes"][0]["episode_id"], opened["episode_id"])

    def test_preview_uses_saved_state_without_updating_it(self):
        previous = {"schema_version": 1, "checks": []}
        report = {"status": "pass", "checks": []}
        with (
            patch("scan.GitHub") as client,
            patch("scan.load_state", return_value=previous) as loader,
            patch("scan.scan", return_value=report) as scanner,
            redirect_stdout(io.StringIO()),
        ):
            result = main([
                "scan", "--config", "config.example.json",
                "--state-issue", "7",
            ])
        self.assertEqual(result, 0)
        loader.assert_called_once_with(
            client.return_value, self.fixture(), 7
        )
        scanner.assert_called_once_with(
            self.fixture(), client.return_value, previous=previous
        )
        client.return_value.update_issue_body.assert_not_called()

    def test_unreadable_state_stops_before_application_checks(self):
        with (
            patch("scan.GitHub") as client,
            patch("scan.load_state", side_effect=StateError("Unavailable")),
            patch("scan.scan") as scanner,
            redirect_stderr(io.StringIO()),
        ):
            result = main([
                "scan", "--config", "config.example.json",
                "--state-issue", "7",
            ])
        self.assertEqual(result, 2)
        scanner.assert_not_called()
        client.return_value.update_issue_body.assert_not_called()

    def test_scan_without_state_does_not_load_or_update_state(self):
        with (
            patch("scan.GitHub") as client,
            patch("scan.load_state") as loader,
            patch("scan.scan", return_value={"status": "pass"}),
            redirect_stdout(io.StringIO()),
        ):
            result = main(["scan", "--config", "config.example.json"])
        self.assertEqual(result, 0)
        loader.assert_not_called()
        client.return_value.update_issue_body.assert_not_called()
