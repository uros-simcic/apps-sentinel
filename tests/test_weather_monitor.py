from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

from repo_json import MAX_JSON_BYTES
from weather_monitor import main
from weather_pilot import RECOVERY_URL


class WeatherMonitorTests(unittest.TestCase):
    def test_normal_scan_reports_deployed_health_with_no_extra_requests(self):
        now = datetime.now(timezone.utc)
        reading = {
            "measured_at": now.isoformat(),
            "observed_at": now.isoformat(),
            "source": "stations", "t": 5, "rh": 75,
            "private_body_marker": "do not log response content",
        }
        stale = (now - timedelta(hours=3)).isoformat()
        cases = [
            ("fresh station data", reading, 0, "pass"),
            ("stale publication", {**reading, "measured_at": stale}, 1, "fail"),
            ("fresh publication but old observation", {**reading, "observed_at": stale}, 1, "fail"),
            ("publisher fallback", {**reading, "source": "model_fallback"}, 1, "fail"),
            ("invalid JSON", b"do not log response content", 1, "fail"),
            ("oversized response", b"x" * (MAX_JSON_BYTES + 1), 2, "unknown"),
            ("network failure", URLError("do not log transport details"), 2, "unknown"),
        ]
        for label, evidence, exit_code, status in cases:
            with (
                self.subTest(case=label),
                patch("weather_pilot.build_opener") as factory,
                redirect_stdout(StringIO()) as stdout,
            ):
                download = factory.return_value.open
                if isinstance(evidence, URLError):
                    download.side_effect = evidence
                else:
                    raw = evidence if isinstance(evidence, bytes) else json.dumps(evidence).encode()
                    download.return_value = BytesIO(raw)

                self.assertEqual(main(), exit_code)
                report = json.loads(stdout.getvalue())
                self.assertEqual(set(report), {"app", "status", "detail"})
                self.assertEqual(report["status"], status)
                self.assertNotIn("do not log", stdout.getvalue())
                download.assert_called_once_with(RECOVERY_URL, timeout=15)
                proxy, redirect = factory.call_args.args
                self.assertEqual(proxy.proxies, {})
                self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, ""))
