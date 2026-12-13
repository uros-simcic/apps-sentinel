import base64
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from config import ConfigError, validate
from repo_json import check_repo_json
from weather_pilot import RECOVERY_URL, check_weather, probe_recovery, validate_repair_target


class WeatherPilotTests(unittest.TestCase):
    now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)

    def report(self):
        return {
            "t": 0, "rh": 80, "source": "stations",
            "measured_at": self.now.isoformat(), "observed_at": self.now.isoformat(),
        }

    def test_numeric_zero_passes_but_invalid_temperature_and_humidity_fail(self):
        data = self.report()
        self.assertEqual(check_weather(data, self.now)[0], "pass")
        for change in ({"t": False}, {"t": "0"}, {"rh": 101}, {"rh": None}, {"rh": float("inf")}):
            self.assertEqual(check_weather({**data, **change}, self.now)[0], "fail")

    def test_fresh_publication_does_not_hide_stale_station_observation(self):
        data = self.report()
        data["observed_at"] = (self.now - timedelta(hours=3)).isoformat()
        self.assertEqual(check_weather(data, self.now)[0], "fail")
        data["observed_at"] = None
        data["source"] = "model_fallback"
        self.assertIn("fallback is present", check_weather(data, self.now)[1])
        data["measured_at"] = "2026-12-12T12:00:00"
        self.assertEqual(check_weather(data, self.now)[0], "unknown")

    def test_config_uses_actual_public_output_and_explicit_repair_path(self):
        config = json.loads(Path("config.weather.example.json").read_text())
        validate(config)
        app = config["apps"][0]
        check = app["checks"][0]
        api = Mock()
        api.get.return_value = {
            "type": "file", "encoding": "base64",
            "content": base64.b64encode(json.dumps(self.report()).encode()).decode(),
        }
        self.assertEqual(check_repo_json(api, check, self.now)[0], "pass")
        api.get.assert_called_once_with("/repos/uros-simcic/weather-app/contents/docs/now.json")
        candidate = {"app": app["id"], "repo": app["repo"]}
        validate_repair_target(candidate, {"paths": ["pipeline/fetch_obs.py"]})
        with self.assertRaises(ValueError):
            validate_repair_target(candidate, {"paths": ["docs/now.json"]})
        check["path"] = "docs/forecast.json"
        with self.assertRaises(ConfigError):
            validate(config)

    def test_deployed_recovery_reuses_the_weather_contract(self):
        with patch("weather_pilot.build_opener") as factory:
            opener = factory.return_value
            opener.open.return_value = io.BytesIO(json.dumps(self.report()).encode())
            self.assertEqual(probe_recovery(self.now)[0], "pass")
            opener.open.assert_called_once_with(RECOVERY_URL, timeout=15)
            opener.open.return_value = io.BytesIO(b"")
            self.assertEqual(probe_recovery(self.now)[0], "fail")
