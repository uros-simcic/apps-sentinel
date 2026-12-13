import argparse
import json
import os
import re
import sys

from config import load, validate
from edits import validate_edit_path
from github_client import APIError, GitHub
from openrouter_draft import OpenRouter, OpenRouterError
from proposals import validate_test_scope
from scan import plan_cycle
from sources import (
    MAX_SOURCE_FILES, prepare_repair, read_sources, render_repair, validate_repair_answer,
)
from weather_pilot import validate_repair_target


REQUEST_FIELDS = {"incident_id", "base_sha", "paths", "allowed_paths", "scope"}


def _current_candidate(config, api, state_issue, request):
    if not isinstance(request, dict) or set(request) != REQUEST_FIELDS:
        raise ValueError("Invalid draft request")
    incident_id = request["incident_id"]
    if not isinstance(incident_id, str) or not re.fullmatch(r"[0-9a-f]{64}", incident_id):
        raise ValueError("Invalid draft incident ID")
    if request["scope"] is None:
        raise ValueError("A test approval scope is required")

    report = plan_cycle(config, api, state_issue)
    matches = [
        candidate for candidate in report.get("episode_draft_candidates", report["repair_candidates"])
        if candidate["incident_id"] == incident_id
    ]
    if len(matches) != 1:
        raise ValueError("Incident is not a new repair candidate")

    validate_repair_target(matches[0], request)
    return matches[0]


def draft_for_incident(config, api, state_issue, request, answer):
    candidate = _current_candidate(config, api, state_issue, request)
    binding = {"episode_id": candidate["episode_id"]} if "episode_id" in candidate else {}
    return prepare_repair(
        api, config, candidate["repo"], request["base_sha"],
        request["paths"], request["allowed_paths"], answer,
        scope=request["scope"], incident_id=candidate["incident_id"], **binding,
    )


def _public_ranges(context, allowed_paths):
    if not isinstance(context, dict) or set(context) != {"symptom", "excerpts"}:
        raise ValueError("Invalid public draft context")
    symptom, excerpts = context["symptom"], context["excerpts"]
    if (
        not isinstance(symptom, str) or not symptom.strip()
        or len(symptom.encode("utf-8")) > 500
        or not isinstance(excerpts, list) or not 1 <= len(excerpts) <= MAX_SOURCE_FILES
    ):
        raise ValueError("Invalid public draft context")
    ranges = {}
    for entry in excerpts:
        if not isinstance(entry, dict) or set(entry) != {"path", "start", "end"}:
            raise ValueError("Invalid public excerpt")
        path, start, end = entry["path"], entry["start"], entry["end"]
        validate_edit_path(path, allowed_paths)
        if (
            path in ranges or type(start) is not int or type(end) is not int
            or not 1 <= start <= end or end - start >= 120
        ):
            raise ValueError("Invalid public excerpt range")
        ranges[path] = (start, end)
    return symptom, ranges


def draft_with_openrouter(config, api, state_issue, request, context, router):
    candidate = _current_candidate(config, api, state_issue, request)
    app = next((app for app in config["apps"] if app["id"] == candidate.get("app")), None)
    if app is None or candidate["repo"].casefold() != app["repo"].casefold():
        raise ValueError("Hosted drafting requires a check on the app's own source repo")
    scope = request["scope"]
    validate_test_scope(scope)
    symptom, ranges = _public_ranges(context, request["allowed_paths"])
    paths = request["paths"]
    if (
        not isinstance(paths, list) or len(ranges) != len(paths)
        or any(not isinstance(path, str) or path not in ranges for path in paths)
    ):
        raise ValueError("Public excerpts must match the requested source paths")
    bundle = read_sources(
        api, config, app["repo"], request["base_sha"], paths, request["allowed_paths"],
        public_branch=scope["base_branch"],
    )
    excerpts = {}
    for path, (start, end) in ranges.items():
        lines = bundle["sources"][path].split("\n")[:-1]
        if end > len(lines):
            raise ValueError("Public excerpt exceeds source length")
        excerpts[path] = {
            "text": "".join(line + "\n" for line in lines[start - 1:end]),
            "base_sha256": bundle["fingerprints"][path],
        }
    if api.token in json.dumps([symptom, excerpts], ensure_ascii=False):
        raise ValueError("Remove credentials from the public context")
    answer, model = router.draft(symptom, excerpts)
    if api.token in json.dumps([answer, model], ensure_ascii=False):
        raise ValueError("OpenRouter response contains credentials")
    validate_repair_answer(answer)
    for edit in answer["edits"]:
        if (
            not isinstance(edit, dict) or not isinstance(edit.get("path"), str)
            or edit["path"] not in excerpts or not isinstance(edit.get("old_text"), str)
            or not edit["old_text"] or edit["old_text"] not in excerpts[edit["path"]]["text"]
        ):
            raise ValueError("Hosted edit exceeds an approved excerpt")
    proposal = render_repair(
        bundle, request["allowed_paths"], answer, scope=scope,
        incident_id=candidate["incident_id"], episode_id=candidate.get("episode_id"),
    )
    return proposal, model


def main(argv=None):
    parser = argparse.ArgumentParser(description="Draft a proposal locally")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--state-issue", required=True, type=int)
    parser.add_argument("--request", required=True, help="Trusted draft request JSON")
    answers = parser.add_mutually_exclusive_group(required=True)
    answers.add_argument("--answer", help="Candidate edit JSON")
    answers.add_argument("--openrouter", metavar="PUBLIC_CONTEXT_JSON",
                         help="Request one hosted draft from reviewed public context")
    args = parser.parse_args(argv)

    try:
        config = validate(load(args.config))
        request = load(args.request)
        api = GitHub(os.environ.get("READ_TOKEN"))
        if args.answer is not None:
            proposal = draft_for_incident(
                config, api, args.state_issue, request, load(args.answer)
            )
        else:
            router = OpenRouter(os.environ.get("OPENROUTER_API_KEY"))
            proposal, model = draft_with_openrouter(
                config, api, args.state_issue, request, load(args.openrouter), router
            )
            if model:
                print("OpenRouter model: " + model, file=sys.stderr)
    except OpenRouterError as exc:
        print("Draft stopped: " + str(exc), file=sys.stderr)
        return 2
    except (APIError, ValueError) as exc:
        print("Draft stopped: " + type(exc).__name__, file=sys.stderr)
        return 2

    print(json.dumps(proposal, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
