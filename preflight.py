"""Validate the exact patch against the synthetic weather fixture."""

from hashlib import sha256
from pathlib import Path

from edits import build_edit
from proposals import (
    FIXTURE_PATH, FIXTURE_PROFILE, FIXTURE_REPO, make_proposal, validate_proposal,
)
from repo_json import decode_application_json
from weather_pilot import check_weather


def fixture_profile_sha256():
    root = Path(__file__).resolve().parent
    files = ("preflight.py", "checks.py", "edits.py", "repo_json.py", "weather_pilot.py")
    digest = sha256()
    for name in files:
        digest.update(name.encode() + b"\0" + sha256((root / name).read_bytes()).digest())
    return digest.hexdigest()


def validate_fixture_patch(proposal, baseline, candidate, now):
    validate_proposal(proposal)
    scope = proposal.get("scope", {})
    if (
        proposal["repo"] != FIXTURE_REPO
        or scope.get("test_profile") != FIXTURE_PROFILE
        or scope.get("test_profile_sha256") != fixture_profile_sha256()
        or "episode_id" not in proposal
    ):
        raise ValueError("This preflight only supports the synthetic weather fixture")
    exact = build_edit(FIXTURE_PATH, baseline, baseline, candidate, (FIXTURE_PATH,))
    if exact["diff"] != proposal["diff"]:
        raise ValueError("Fixture content does not match the proposed diff")
    if (
        check_weather(decode_application_json(baseline.encode()), now)[0] != "fail"
        or check_weather(decode_application_json(candidate.encode()), now)[0] != "pass"
    ):
        raise ValueError("Fixture must reproduce the symptom and pass after the edit")
    record = {key: value for key, value in proposal.items() if key != "revision"}
    record["validation"] = {
        "baseline_sha256": exact["base_sha256"],
        "candidate_sha256": sha256(candidate.encode()).hexdigest(),
    }
    return make_proposal(record)
