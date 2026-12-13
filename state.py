from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
import re
import stat

from config import validate_identity
from github_client import MAX_ISSUE_BODY_BYTES


class StateError(ValueError):
    pass


@contextmanager
def writer_lock(config, number):
    """Serialize a private state issue's controller on this POSIX host."""
    try:
        import fcntl
    except ImportError:
        raise StateError("State writes require a POSIX host") from None
    identity = f"{config['control_repo'].casefold()}:{number}".encode()
    digest = hashlib.sha256(identity).hexdigest()
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    path = f"/tmp/apps-sentinel-{os.getuid()}-{digest}.lock"
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        raise StateError("Cannot open local state writer lock") from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise StateError("Invalid local state writer lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StateError("Another local state writer is already running") from None
        yield
    finally:
        os.close(fd)


def _owner(value, config):
    return (
        isinstance(value, dict)
        and type(value.get("id")) is int
        and value["id"] == config["owner_id"]
        and isinstance(value.get("login"), str)
        and value["login"].casefold() == config["owner_login"].casefold()
    )


def _issue(api, config, number):
    validate_identity(config)
    if type(number) is not int or number <= 0:
        raise StateError("Invalid state issue number")
    if not _owner(api.get("/user"), config):
        raise StateError("State credential does not match owner")

    base = "/repos/" + config["control_repo"]
    repo = api.get(base)
    if (
        not isinstance(repo, dict)
        or repo.get("private") is not True
        or not _owner(repo.get("owner"), config)
        or not isinstance(repo.get("full_name"), str)
        or repo["full_name"].casefold() != config["control_repo"].casefold()
    ):
        raise StateError("State repository must be private and owner-controlled")

    path = f"{base}/issues/{number}"
    issue = api.get(path)
    if (
        not isinstance(issue, dict)
        or type(issue.get("number")) is not int
        or issue["number"] != number
        or "pull_request" in issue
        or issue.get("state") != "open"
        or not _owner(issue.get("user"), config)
    ):
        raise StateError("Invalid owner-controlled state issue")
    return path, issue


def _validate(state):
    if not isinstance(state, dict):
        raise StateError("Invalid state document")
    version = state.get("schema_version")
    expected = {"schema_version", "checks"}
    if version in (2, 3, 4):
        expected.add("executions")
    if version in (3, 4):
        expected.add("outbox")
    if version == 4:
        expected.add("episodes")
    if (
        type(version) is not int
        or version not in (1, 2, 3, 4)
        or set(state) != expected
        or not isinstance(state["checks"], list)
    ):
        raise StateError("Invalid state document")

    seen = set()
    for row in state["checks"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"status", "incident_id"}
            or row["status"] not in ("fail", "unknown")
            or not isinstance(row["incident_id"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["incident_id"])
            or row["incident_id"] in seen
        ):
            raise StateError("Invalid or duplicate state incident")
        seen.add(row["incident_id"])
    if version >= 2:
        _validate_executions(state["executions"])
    if version >= 3:
        _validate_outbox(state["outbox"])
    if version == 4:
        _validate_episodes(state["episodes"])
    return state


def _validate_episodes(rows):
    if not isinstance(rows, list):
        raise StateError("Invalid active episodes")
    patterns = {
        "app": r"[A-Za-z0-9_-]+",
        "repo": r"[a-z0-9-]+/[a-z0-9_.-]+",
        "check": r"[A-Za-z0-9_-]+",
        "episode_id": r"[0-9a-f]{64}",
        "incident_id": r"[0-9a-f]{64}",
    }
    checks, episode_ids = set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) not in (set(patterns), {*patterns, "review"}) or any(
            not isinstance(row[key], str) or not re.fullmatch(pattern, row[key])
            for key, pattern in patterns.items()
        ):
            raise StateError("Invalid active episode")
        if "review" in row:
            _validate_episode_review(row["review"])
        identity = (row["app"], row["repo"], row["check"])
        if identity in checks or row["episode_id"] in episode_ids:
            raise StateError("Duplicate active episode")
        checks.add(identity)
        episode_ids.add(row["episode_id"])


def _validate_episode_review(review):
    if not isinstance(review, dict) or set(review) != {"issue", "revision", "disposition"}:
        raise StateError("Invalid episode review")
    disposition = review["disposition"]
    issue = review["issue"]
    revision = review["revision"]
    if (
        disposition not in ("publishing", "review", "feedback", "reject")
        or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
        or (disposition == "publishing" and issue is not None)
        or (disposition != "publishing" and (type(issue) is not int or issue <= 0))
    ):
        raise StateError("Invalid episode review")


def current_episode(state, proposal):
    incident = proposal.get("incident_id")
    if state["schema_version"] != 4 or not any(
        row["status"] == "fail" and row["incident_id"] == incident for row in state["checks"]
    ):
        raise StateError("Proposal has no confirmed active episode")
    for episode in state["episodes"]:
        if (
            episode["episode_id"] == proposal.get("episode_id")
            and episode["incident_id"] == incident
            and episode["repo"] == proposal["repo"].casefold()
        ):
            return episode
    raise StateError("Proposal has no confirmed active episode")


def require_current_review(state, proposal, number):
    if state["schema_version"] != 4 and "episode_id" not in proposal:
        return
    episode = current_episode(state, proposal)
    review = episode.get("review", {})
    if review != {"issue": number, "revision": proposal["revision"], "disposition": "review"}:
        raise StateError("Proposal is no longer the current review")


def _validate_executions(receipts):
    if not isinstance(receipts, list):
        raise StateError("Invalid execution receipts")
    seen = set()
    for row in receipts:
        if (
            not isinstance(row, dict)
            or set(row) != {
                "proposal_issue", "revision", "comment_id", "status"
            }
            or type(row["proposal_issue"]) is not int
            or row["proposal_issue"] <= 0
            or type(row["comment_id"]) is not int
            or row["comment_id"] <= 0
            or row["comment_id"] in seen
            or not isinstance(row["revision"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["revision"])
            or row["status"] not in (
                "claimed", "succeeded", "failed", "uncertain"
            )
        ):
            raise StateError("Invalid or duplicate execution receipt")
        seen.add(row["comment_id"])


def _validate_outbox(rows):
    if not isinstance(rows, list) or len(rows) > 100:
        raise StateError("Invalid or oversized outbox")
    seen = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {
                "proposal_issue", "revision", "status", "attempts"
            }
            or type(row["proposal_issue"]) is not int
            or row["proposal_issue"] <= 0
            or not isinstance(row["revision"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["revision"])
            or row["status"] not in (
                "pending", "sending", "sent", "uncertain"
            )
            or type(row["attempts"]) is not int
            or not 0 <= row["attempts"] <= 2
            or (row["status"] != "pending" and row["attempts"] == 0)
        ):
            raise StateError("Invalid outbox entry")
        key = (row["proposal_issue"], row["revision"])
        if key in seen:
            raise StateError("Duplicate outbox entry")
        seen.add(key)


def upgrade_state(state):
    _validate(state)
    result = {
        "schema_version": max(2, state["schema_version"]),
        "checks": [dict(row) for row in state["checks"]],
        "executions": [
            dict(row) for row in state.get("executions", [])
        ],
    }
    if state["schema_version"] >= 3:
        result["outbox"] = [dict(row) for row in state["outbox"]]
    if state["schema_version"] == 4:
        result["episodes"] = deepcopy(state["episodes"])
    return result


def upgrade_outbox(state):
    result = upgrade_state(state)
    result["schema_version"] = max(3, result["schema_version"])
    result.setdefault("outbox", [])
    return result


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise StateError("Duplicate state key")
        result[key] = value
    return result


def _decode(body):
    if (
        not isinstance(body, str)
        or len(body.encode("utf-8")) > MAX_ISSUE_BODY_BYTES
    ):
        raise StateError("Invalid state body")
    try:
        state = json.loads(body, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise StateError("Invalid state JSON") from None
    return _validate(state)


def load_state(api, config, number):
    _, issue = _issue(api, config, number)
    return _decode(issue.get("body"))


def save_state(api, config, number, state, *, expected):
    body = json.dumps(_validate(state), sort_keys=True)
    if len(body.encode("utf-8")) > MAX_ISSUE_BODY_BYTES:
        raise StateError("State exceeds size limit")

    path, issue = _issue(api, config, number)
    if _decode(issue.get("body")) != expected:
        raise StateError("State changed since it was read")
    saved = api.update_issue_body(path, body)
    if (
        not isinstance(saved, dict)
        or type(saved.get("number")) is not int
        or saved["number"] != number
        or saved.get("body") != body
    ):
        raise StateError("GitHub did not confirm the intended state")
