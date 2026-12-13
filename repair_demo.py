"""Run a synthetic failure, private review, approval, and recovery offline."""

import base64
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json

from delivery import deliver_proposal
from draft import draft_for_incident
from execution import claim_execution, finish_execution
from preflight import fixture_profile_sha256, validate_fixture_patch
from proposals import FIXTURE_PATH, FIXTURE_PROFILE, FIXTURE_REPO
from review_cycle import reconcile_review, register_proposal
from scan import checkpoint_cycle
from state import load_state


BASE = "a" * 40
TREE = "b" * 40
STATE_ISSUE = 7
CONTROL = "example-owner/fixture-control"
CONTROL_ISSUES = f"/repos/{CONTROL}/issues"
TARGET = f"/repos/{FIXTURE_REPO}"


class FixtureGitHub:
    def __init__(self, source):
        self.owner = {"id": 12345, "login": "example-owner"}
        self.output = source
        raw = source.encode()
        blob = sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        self.responses = {
            "/user": self.owner,
            f"/repos/{CONTROL}": {"owner": self.owner, "private": True, "full_name": CONTROL},
            f"{CONTROL_ISSUES}/{STATE_ISSUE}": self.issue(
                STATE_ISSUE, "State", '{"schema_version":1,"checks":[]}',
            ),
            TARGET: {"default_branch": "main"},
            f"{TARGET}/commits/main": {"sha": BASE},
            f"{TARGET}/commits/{BASE}": {"sha": BASE, "commit": {"tree": {"sha": TREE}}},
            f"{TARGET}/git/trees/{TREE}?recursive=1": {
                "sha": TREE, "truncated": False,
                "tree": [{"path": FIXTURE_PATH, "type": "blob", "mode": "100644",
                          "sha": blob, "size": len(raw)}],
            },
            f"{TARGET}/git/blobs/{blob}": {
                "sha": blob, "size": len(raw), "encoding": "base64",
                "content": base64.b64encode(raw).decode(),
            },
        }
        self.proposals = []
        self.comments = {}

    def issue(self, number, title, body):
        return {
            "number": number, "title": title, "body": body, "user": self.owner,
            "state": "open", "html_url": f"https://github.com/{CONTROL}/issues/{number}",
        }

    def get(self, path):
        if path == f"{TARGET}/contents/{FIXTURE_PATH}":
            return {
                "type": "file", "encoding": "base64",
                "content": base64.b64encode(self.output.encode()).decode(),
            }
        return self.responses[path]

    def pages(self, path):
        if "/comments?" in path:
            return self.comments.get(path.split("?")[0], [])
        if path.startswith(CONTROL_ISSUES + "?"):
            return self.proposals
        raise ValueError("Unknown fixture listing")

    def create_issue(self, path, title, body):
        if path != CONTROL_ISSUES:
            raise ValueError("Unexpected fixture issue destination")
        number = STATE_ISSUE + 1 + len(self.proposals)
        issue = self.issue(number, title, body)
        self.proposals.append(issue)
        self.responses[f"{path}/{number}"] = issue
        return issue

    def update_issue_body(self, path, body):
        self.responses[path]["body"] = body
        return self.responses[path]

    def reply(self, number, body, identifier, timestamp):
        self.comments[f"{CONTROL_ISSUES}/{number}/comments"] = [{
            "id": identifier, "user": self.owner, "body": body,
            "created_at": timestamp, "updated_at": timestamp,
        }]


def fixture_config():
    return {
        "schema_version": 1, "mode": "active", "control_repo": CONTROL,
        "owner_login": "example-owner", "owner_id": 12345,
        "apps": [{
            "id": "weather-fixture", "repo": FIXTURE_REPO,
            "checks": [{
                "id": "current-conditions", "kind": "repo_json", "repo": FIXTURE_REPO,
                "path": FIXTURE_PATH, "timestamp_field": "measured_at",
                "max_age_hours": 2, "required_fields": ["t", "rh", "source"],
            }],
        }],
    }


def fixture_conditions():
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    conditions = {"t": 5, "source": "stations", "measured_at": timestamp,
                  "observed_at": timestamp}
    baseline = json.dumps(conditions, indent=2) + "\n"
    first_candidate = json.dumps({**conditions, "t": 6, "rh": 70}, indent=2) + "\n"
    candidate = json.dumps({**conditions, "rh": 70}, indent=2) + "\n"
    return now, baseline, first_candidate, candidate


def fixture_draft(api, config, incident, baseline, candidate):
    return draft_for_incident(
        config, api, STATE_ISSUE,
        {
            "incident_id": incident, "base_sha": BASE,
            "paths": [FIXTURE_PATH], "allowed_paths": [FIXTURE_PATH],
            "scope": {
                "operation": "test_only", "base_branch": "main", "test_profile": FIXTURE_PROFILE,
                "test_profile_sha256": fixture_profile_sha256(),
            },
        },
        {
            "summary": "Restore station conditions",
            "explanation": "Include the station humidity in the synthetic output.",
            "edits": [{
                "path": FIXTURE_PATH, "base_sha256": sha256(baseline.encode()).hexdigest(),
                "old_text": baseline, "new_text": candidate,
            }],
        },
    )


def run_demo():
    now, baseline, first_candidate, candidate = fixture_conditions()
    api, config = FixtureGitHub(baseline), fixture_config()
    first = checkpoint_cycle(config, api, STATE_ISSUE)
    repeated = checkpoint_cycle(config, api, STATE_ISSUE)
    episode, = first["episode_preview"]["active"]
    incident = episode["incident_id"]
    captured = []

    def review(candidate_text):
        draft = fixture_draft(api, config, incident, baseline, candidate_text)
        proposal = validate_fixture_patch(draft, baseline, candidate_text, now)
        issue = register_proposal(api, config, STATE_ISSUE, proposal)
        duplicate = register_proposal(api, config, STATE_ISSUE, proposal)
        if duplicate != issue:
            raise ValueError("Repeated proposal returned a different issue")
        for _ in range(2):
            deliver_proposal(
                api, config, STATE_ISSUE, issue, proposal["revision"],
                "sender@example.com", "owner@example.com", captured.append,
            )
        return issue, proposal

    first_issue, initial = review(first_candidate)
    api.reply(first_issue, "Keep the original temperature.", 21, now.isoformat())
    feedback = reconcile_review(api, config, STATE_ISSUE, initial, first_issue)
    issue, final = review(candidate)
    api.reply(issue, "Approve", 22, now.isoformat())
    approved = claim_execution(api, config, STATE_ISSUE, issue, final["revision"])
    tested = validate_fixture_patch(approved["proposal"], baseline, candidate, now)
    if tested != final:
        raise ValueError("Approved fixture test changed the reviewed revision")
    finish_execution(api, config, STATE_ISSUE, issue, final["revision"], 22, "succeeded")

    api.output = candidate
    recovered = checkpoint_cycle(config, api, STATE_ISSUE)
    state = load_state(api, config, STATE_ISSUE)
    exact_mail = all(
        proposal["diff"] in mail.get_content()
        and proposal["revision"] in mail.get_content()
        and f"https://github.com/{CONTROL}/issues/{issue_number}" in mail.get_content()
        for mail, (issue_number, proposal) in zip(
            captured, [(first_issue, initial), (issue, final)], strict=True,
        )
    )
    return {
        "transport": "offline capture",
        "failure": first["status"],
        "repeat_reused_episode": repeated["episode_preview"]["active"] == [episode],
        "private_fixture_issues": len(api.proposals), "captured_emails": len(captured),
        "exact_diff_and_link": exact_mail, "owner_feedback": feedback,
        "approved_fixture_test": state["executions"][0]["status"],
        "simulated_release": recovered["status"],
        "original_episode_recovered": recovered["episode_preview"]["recovered"] == [episode["episode_id"]],
    }


if __name__ == "__main__":
    print(json.dumps(run_demo(), indent=2))
