from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import Mock, patch

from demo import run_demo
from provider_preview import (
    HARVEST, VERIFIER, NOTICE_SOURCES, Notice, Preview, Receipt, demo,
)

NOW = datetime(2030, 1, 6, 9, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)
DIGEST = Receipt(NOW, "digest", "generation", 200, delivery="smtp_accepted", lessons=2, headlines=1)
ANSWER = Receipt(NOW, "answer", "generation", 200, citations=1)


class ProviderPreviewTests(unittest.TestCase):
    def setUp(self):
        self.preview = Preview({HARVEST: "free"})
        self.preview.observe(HARVEST, 1, lambda: DIGEST)
        self.preview.observe(VERIFIER, 1, lambda: ANSWER)

    def put(self, app, receipt, number=2):
        self.preview.observe(app, number, lambda: receipt)

    def row(self, app, when=LATER):
        return self.preview.check(app, when)

    def test_deadline_is_visible_before_cutoff_without_creating_an_outage(self):
        notice = Notice(NOTICE_SOURCES["groq"], date(2030, 1, 2), date(2030, 1, 15),
                        "groq", "openai/gpt-oss-120b", "generation", "free")
        read = Mock(return_value=[notice])
        for at in (NOW, LATER):
            self.preview.refresh_official("groq", at, read)
        read.assert_called_once_with(NOTICE_SOURCES["groq"])
        report = self.preview.scan(NOW)
        item, = report["notices"]
        self.assertEqual((item["timing"], item["evidence"], item["applicability"]),
                         ("upcoming", "documented_policy", "matched"))
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["new_incidents"], [])
        self.assertEqual(len(report["notification_preview"]), 1)
        self.assertEqual(self.preview.scan(NOW)["notification_preview"], [])
        item, = Preview().scan(NOW, [notice])["notices"]
        self.assertEqual((item["evidence"], item["applicability"]), ("owner_reported", "possible"))
        for mismatch in (replace(notice, model="other"), replace(notice, operation="embedding"),
                         replace(notice, affected_plan="paid")):
            self.assertEqual(Preview().scan(NOW, [mismatch])["notices"], [])
        self.assertEqual(Preview({HARVEST: "other"}).scan(NOW, [notice])["notices"], [])
        with self.assertRaises(ValueError):
            self.preview.refresh_official("untrusted fixture", NOW, read)
        expired = NOW + timedelta(hours=1)
        cached, = self.preview.scan(expired)["notices"]
        self.assertEqual(cached["source_check"], "stale")
        self.preview.refresh_official("groq", expired, read)
        self.assertEqual(read.call_count, 2)

    def test_headlines_after_provider_error_and_skipped_backup(self):
        reader = Mock(return_value=replace(DIGEST, at=LATER, http=429, retry_after="120",
                                           lessons=0, headlines=4))
        self.preview.observe(HARVEST, 2, reader)
        self.put(HARVEST, Receipt(LATER, "workflow_green"), 4)
        first = self.preview.scan(LATER)
        row = self.row(HARVEST)
        self.assertEqual(row["workflow"], "success")
        self.assertEqual((row["status"], row["feature"], row["delivery"], row["provider_health"]),
                         ("fail", "headlines_only", "smtp_accepted", "rate_limited"))
        self.assertEqual(row["retry_not_before"], (LATER + timedelta(minutes=2)).isoformat())
        self.put(HARVEST, Receipt(LATER + timedelta(minutes=1), "backup_skipped"), 3)
        self.preview.observe(HARVEST, 2, reader)
        second = self.preview.scan(LATER + timedelta(minutes=1))
        reader.assert_called_once_with()
        self.assertEqual(len(first["new_incidents"]), 1)
        self.assertEqual(second["new_incidents"], [])
        self.assertEqual(second["notification_preview"], [])
        self.assertEqual(self.row(HARVEST), row)
        self.assertEqual(first["repair_candidates"], [])
        later = LATER + timedelta(minutes=2)
        self.put(HARVEST, replace(reader.return_value, at=later, retry_after="180"), 5)
        repeat = self.preview.scan(later)
        self.assertEqual(repeat["new_incidents"], [])
        self.assertEqual(repeat["notification_preview"], [])

    def test_402_without_retries_and_page_load_during_qa_failure(self):
        failed = Receipt(LATER, "qa_failed", "embedding", 402, code=2314)
        reader = Mock(return_value=failed)
        with patch("socket.socket.connect") as connect:
            self.preview.observe(VERIFIER, 2, reader)
            self.put(VERIFIER, Receipt(LATER + timedelta(seconds=1), "page_loaded"), 3)
            for _ in range(2):
                self.preview.scan(LATER + timedelta(seconds=1))
            connect.assert_not_called()
        reader.assert_called_once_with()
        row = self.row(VERIFIER, LATER + timedelta(seconds=1))
        self.assertEqual((row["page"], row["feature"], row["provider_health"], row["reason_code"]),
                         ("loaded", "qa_unavailable", "billing_or_allowance_block", 2314))
        self.assertNotIn("retry_not_before", row)

    def test_rate_limit_dates_resets_and_capacity(self):
        for http_date, reset, code, health in (
            ("Sun, 06 Jan 2030 09:10:00 GMT", None, 1300, "rate_limited"),
            ("", NOW + timedelta(minutes=10), 1300, "rate_limited"),
            ("", NOW + timedelta(minutes=10), 3505, "capacity_limited"),
        ):
            with self.subTest(code=code, http_date=http_date):
                replay = Preview()
                replay.observe(VERIFIER, 1, lambda: Receipt(
                    LATER, "qa_failed", "judge", 429, code, http_date, reset))
                row = replay.check(VERIFIER, LATER)
                self.assertEqual(row["provider_health"], health)
                self.assertEqual(row["retry_not_before"], (NOW + timedelta(minutes=10)).isoformat())

    def test_no_content_and_uncertain_or_failed_mail(self):
        for delivery, expected in (("rejected", "fail"), ("partial", "fail"), ("unknown", "unknown")):
            replay = Preview()
            replay.observe(HARVEST, 1, lambda: replace(DIGEST, delivery=delivery))
            row = replay.check(HARVEST, NOW)
            self.assertEqual((row["status"], row["feature"], row["delivery"]), (expected, "lessons", delivery))
        self.put(HARVEST, Receipt(LATER, "no_eligible", delivery="not_due"))
        row = self.row(HARVEST)
        self.assertEqual((row["status"], row["feature"], row["provider_health"]),
                         ("pass", "no_eligible_stories", "unknown"))

    def test_valid_abstention_and_substantive_fallback_are_distinct(self):
        self.put(VERIFIER, Receipt(LATER, "abstention", "judge", 200, valid_insufficient_votes=2))
        self.assertEqual(self.row(VERIFIER)["feature"], "valid_abstention")
        self.assertEqual(self.row(VERIFIER)["status"], "pass")
        later = LATER + timedelta(seconds=1)
        self.put(VERIFIER, Receipt(later, "fallback_served", "generation", 403, citations=1), 3)
        row = self.row(VERIFIER, later)
        self.assertEqual((row["feature"], row["provider_health"]), ("useful_fallback", "access_denied"))

    def test_missing_evidence_cannot_confirm_recovery(self):
        self.put(VERIFIER, Receipt(LATER, "qa_failed", "generation", 402, code=2303))
        self.preview.scan(LATER)
        for offset, event in enumerate(("unreadable", "abstention", "answer"), 1):
            at = LATER + timedelta(minutes=offset)
            self.put(VERIFIER, Receipt(at, event), offset + 2)
            report = self.preview.scan(at)
            self.assertEqual(self.row(VERIFIER, at)["status"], "unknown")
            self.assertEqual(report["notification_preview"], [])
        last = at + timedelta(minutes=1)
        self.put(VERIFIER, replace(ANSWER, at=last), 6)
        self.assertEqual(self.preview.scan(last)["notification_preview"],
                         [{"app": VERIFIER, "event": "recovery"}])
        self.assertEqual(self.preview.scan(last)["notification_preview"], [])
        self.assertEqual(self.row(VERIFIER, last + timedelta(days=2))["detail"], "stale_or_future_receipt")
        self.assertEqual(Preview().check(HARVEST, NOW)["detail"], "missing_app_receipt")

    def test_recovery_requires_matching_provider_operation(self):
        failure = Receipt(LATER, "qa_failed", "embedding", 402, code=2303)
        self.put(VERIFIER, failure)
        first, = self.preview.scan(LATER)["new_incidents"]
        second_time = LATER + timedelta(minutes=1)
        self.put(VERIFIER, replace(failure, at=second_time, operation="judge"), 3)
        second, = self.preview.scan(second_time)["new_incidents"]
        self.assertNotEqual(first["incident_id"], second["incident_id"])
        third_time = second_time + timedelta(minutes=1)
        self.put(VERIFIER, replace(ANSWER, at=third_time), 4)
        self.assertEqual(self.preview.scan(third_time)["notification_preview"], [])
        fourth_time = third_time + timedelta(minutes=1)
        self.put(VERIFIER, replace(ANSWER, at=fourth_time, operation="embedding"), 5)
        self.assertEqual(self.preview.scan(fourth_time)["notification_preview"],
                         [{"app": VERIFIER, "event": "recovery"}])

    def test_page_only_and_headlines_without_a_provider_signal(self):
        replay = Preview()
        replay.observe(VERIFIER, 1, lambda: Receipt(NOW, "page_loaded"))
        self.assertEqual(replay.check(VERIFIER, NOW)["detail"], "missing_qa_outcome")
        self.put(HARVEST, replace(DIGEST, at=LATER, http=None, lessons=0))
        self.assertEqual(self.row(HARVEST)["provider_health"], "unknown")

    def test_default_scanner_and_fixture_replay_open_no_connections(self):
        with patch("socket.socket.connect") as connect, patch("socket.getaddrinfo") as resolve:
            for scenario in ("healthy", "failed", "unavailable"):
                run_demo(scenario)
            report = demo()
            connect.assert_not_called()
            resolve.assert_not_called()
        self.assertEqual(len(report["new_incidents"]), 1)
        secret_marker = "PRIVATE_FIXTURE_MARKER"
        self.put(VERIFIER, Receipt(LATER, secret_marker, http=402, code=8675309))
        rendered = json.dumps(self.preview.scan(LATER))
        self.assertNotIn(secret_marker, rendered)
        self.assertNotIn("8675309", rendered)
        failed_read = Mock(side_effect=OSError(secret_marker))
        later = LATER + timedelta(seconds=1)
        self.preview.observe(VERIFIER, 3, failed_read, observed_at=later)
        self.assertEqual(self.row(VERIFIER, later)["detail"], "unreadable_app_receipt")
        self.assertNotIn(secret_marker, json.dumps(self.preview.scan(later)))
