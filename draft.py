import argparse
import json
import os
import re
import sys

from config import load, validate
from github_client import APIError, GitHub
from scan import plan_cycle
from sources import prepare_repair


REQUEST_FIELDS = {"incident_id", "base_sha", "paths", "allowed_paths", "scope"}


def draft_for_incident(config, api, state_issue, request, answer):
    if not isinstance(request, dict) or set(request) != REQUEST_FIELDS:
        raise ValueError("Invalid draft request")
    incident_id = request["incident_id"]
    if not isinstance(incident_id, str) or not re.fullmatch(r"[0-9a-f]{64}", incident_id):
        raise ValueError("Invalid draft incident ID")
    if request["scope"] is None:
        raise ValueError("A test approval scope is required")

    report = plan_cycle(config, api, state_issue)
    matches = [
        candidate for candidate in report["repair_candidates"]
        if candidate["incident_id"] == incident_id
    ]
    if len(matches) != 1:
        raise ValueError("Incident is not a new repair candidate")

    return prepare_repair(
        api, config, matches[0]["repo"], request["base_sha"],
        request["paths"], request["allowed_paths"], answer,
        scope=request["scope"],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Draft a proposal locally")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--state-issue", required=True, type=int)
    parser.add_argument("--request", required=True, help="Trusted draft request JSON")
    parser.add_argument("--answer", required=True, help="Candidate edit JSON")
    args = parser.parse_args(argv)

    try:
        config = validate(load(args.config))
        request, answer = load(args.request), load(args.answer)
        api = GitHub(os.environ.get("READ_TOKEN"))
        proposal = draft_for_incident(
            config, api, args.state_issue, request, answer
        )
    except (APIError, ValueError) as exc:
        print("Draft stopped: " + type(exc).__name__, file=sys.stderr)
        return 2

    print(json.dumps(proposal, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
