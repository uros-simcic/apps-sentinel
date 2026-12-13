import argparse
from datetime import datetime, timezone
import json
import os
import sys

from checks import check_workflow
from config import ConfigError, load, validate
from github_client import APIError, GitHub
from incidents import incident_key, new_incidents, preview_episodes
from repo_json import check_repo_json
from state import load_state, save_state, upgrade_outbox, writer_lock


def scan(config, api, previous=None):
    validate(config)
    if config["mode"] != "preview":
        raise ConfigError("Only preview scans are currently supported")
    return _scan(config, api, previous)


def plan_cycle(config, api, state_issue, *, with_episode_preview=False):
    validate(config)
    if config["mode"] != "active":
        raise ConfigError("Planning requires active configuration")
    if type(state_issue) is not int or state_issue <= 0:
        raise ConfigError("Planning requires a state issue number")
    previous = load_state(api, config, state_issue)
    report = _scan(config, api, previous)
    report["mode"] = "plan"
    if previous["schema_version"] == 4:
        ready = {
            row["incident_id"]: row["episode_id"]
            for row in previous["episodes"]
            if row.get("review", {}).get("disposition") in (None, "feedback")
        }
        report["episode_draft_candidates"] = [
            {**row, "episode_id": ready[row["incident_id"]]}
            for row in report["checks"]
            if row["status"] == "fail" and row["incident_id"] in ready
        ]
    if with_episode_preview:
        report["episode_preview"] = preview_episodes(
            previous.get("episodes", []), report["checks"],
        )
    return report


def checkpoint_cycle(config, api, state_issue):
    validate(config)
    if config["mode"] != "active" or type(state_issue) is not int or state_issue <= 0:
        raise ConfigError("Checkpointing requires active configuration and a state issue")

    with writer_lock(config, state_issue):
        previous = load_state(api, config, state_issue)
        report = _scan(config, api, previous)
        episodes = preview_episodes(previous.get("episodes", []), report["checks"])
        state = upgrade_outbox(previous)
        state["schema_version"] = 4
        state["episodes"] = episodes["active"]
        state["checks"] = [
            {"status": row["status"], "incident_id": row["incident_id"]}
            for row in report["checks"] if row["status"] in ("fail", "unknown")
        ]
        if state != previous:
            save_state(api, config, state_issue, state, expected=previous)
    report["mode"] = "checkpoint"
    report["episode_preview"] = episodes
    return report


def _scan(config, api, previous):
    owner = api.get("/user")
    if not isinstance(owner, dict):
        raise APIError("Invalid GitHub identity response")
    if (
        type(owner.get("id")) is not int
        or owner["id"] != config["owner_id"]
        or not isinstance(owner.get("login"), str)
        or owner["login"].casefold() != config["owner_login"].casefold()
    ):
        raise ConfigError("GitHub credential does not match configured owner")

    observed = datetime.now(timezone.utc)
    results = []
    for app in config["apps"]:
        for check in app["checks"]:
            handler = (
                check_workflow if check["kind"] == "workflow"
                else check_repo_json
            )
            status, detail = handler(api, check, observed)
            result = {
                "app": app["id"],
                "repo": check["repo"],
                "check": check["id"],
                "status": status,
                "detail": detail,
            }
            if status in ("fail", "unknown"):
                result["incident_id"] = incident_key(result)
            results.append(result)

    statuses = {result["status"] for result in results}
    overall = (
        "fail" if "fail" in statuses
        else "unknown" if "unknown" in statuses
        else "pass"
    )
    report = {
        "mode": "preview",
        "observed_at": observed.isoformat(),
        "status": overall,
        "checks": results,
    }
    report["new_incidents"] = new_incidents(
        report, previous if previous is not None else {"checks": []}
    )
    report["repair_candidates"] = [
        result for result in report["new_incidents"] if result["status"] == "fail"
    ]
    report["new_coverage_gaps"] = [
        result for result in report["new_incidents"] if result["status"] == "unknown"
    ]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("validate", "scan", "plan", "checkpoint"))
    parser.add_argument("--config", default="config.json")
    parser.add_argument(
        "--state-issue", type=int,
        help="Read previous incidents from a private state issue",
    )
    parser.add_argument("--preview-episodes", action="store_true",
                        help="Project failure episodes without saving state")
    args = parser.parse_args(argv)
    if args.preview_episodes and args.command != "plan":
        parser.error("--preview-episodes requires plan")

    try:
        config = validate(load(args.config))
        if args.command == "validate":
            print(json.dumps({"status": "valid", "mode": config["mode"]}))
            return 0

        if args.command in ("plan", "checkpoint"):
            if (
                config["mode"] != "active"
                or args.state_issue is None or args.state_issue <= 0
            ):
                raise ConfigError("Active mode and a state issue are required")
            if args.command == "checkpoint":
                api = GitHub(os.environ.get("STATE_TOKEN"))
                report = checkpoint_cycle(config, api, args.state_issue)
            else:
                api = GitHub(os.environ.get("READ_TOKEN"))
                report = plan_cycle(
                    config, api, args.state_issue, with_episode_preview=args.preview_episodes,
                )
        else:
            if config["mode"] != "preview":
                raise ConfigError("Only preview scans are currently supported")
            api = GitHub(os.environ.get("READ_TOKEN"))
            previous = (
                load_state(api, config, args.state_issue)
                if args.state_issue is not None else None
            )
            report = scan(config, api, previous=previous)
        print(json.dumps(report, indent=2))
        return 0 if report["status"] == "pass" else 1
    except (ConfigError, APIError, ValueError) as exc:
        print("Scan stopped: " + type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
