"""Weather pilot evidence and a fixed public recovery probe."""

from datetime import datetime
import math
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from checks import check_json
from github_client import NoRedirect

APP_ID = "weather-app"
REPO = "uros-simcic/weather-app"
OUTPUT_PATH = "docs/now.json"
REPAIR_PATH = "pipeline/fetch_obs.py"
RECOVERY_URL = "https://uros-simcic.github.io/weather-app/now.json"
MAX_AGE_HOURS = 2


def check_weather(data, now=None):
    """Report fresh station readings separately from forecast fallback."""
    status, detail = check_json(data, ("t", "source"), "measured_at", MAX_AGE_HOURS, now)
    if status != "pass":
        return status, detail
    temperature = data["t"]
    if not _finite_number(temperature):
        return "fail", "Weather temperature is not numeric"
    if data["source"] == "model_fallback":
        return "fail", "Station readings are unavailable; forecast fallback is present"
    if data["source"] != "stations":
        return "unknown", "Unrecognized weather observation source"
    humidity = data.get("rh")
    if not _finite_number(humidity) or not 0 <= humidity <= 100:
        return "fail", "Station humidity is outside the expected range"
    status, detail = check_json(data, (), "observed_at", MAX_AGE_HOURS, now)
    if status != "pass":
        return status, "Station observation is stale or missing" if status == "fail" else detail
    measured = datetime.fromisoformat(data["measured_at"].replace("Z", "+00:00"))
    observed = datetime.fromisoformat(data["observed_at"].replace("Z", "+00:00"))
    if observed > measured:
        return "unknown", "Observation timestamp is later than publication"
    return "pass", "Current station readings are fresh"


def _finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def validate_repair_target(candidate, request):
    if candidate.get("app") == APP_ID and (
        candidate["repo"].casefold() != REPO or request["paths"] != [REPAIR_PATH]
    ):
        raise ValueError("Weather pilot repair target is outside the permitted producer file")


def probe_recovery(now=None):
    from repo_json import MAX_JSON_BYTES, decode_application_json

    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(RECOVERY_URL, timeout=15) as res:
            raw = res.read(MAX_JSON_BYTES + 1)
    except (OSError, URLError):
        return "unknown", "Deployed weather output is unavailable"
    if len(raw) > MAX_JSON_BYTES:
        return "unknown", "Deployed weather output exceeds size limit"
    try:
        data = decode_application_json(raw)
    except (ValueError, RecursionError):
        return "fail", "Deployed weather output is invalid JSON"
    return check_weather(data, now)
