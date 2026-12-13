import hashlib
import json
from secrets import token_hex


def incident_key(result):
    if result.get("status") not in ("fail", "unknown"):
        raise ValueError("Only unresolved problems have incident keys")

    fields = ("repo", "check", "status", "detail")
    if "app" in result:
        fields += ("app",)
    values = [result.get(field) for field in fields]
    if any(not isinstance(value, str) or not value.strip()
           for value in values):
        raise ValueError("Incomplete incident identity")

    values[0] = values[0].casefold()
    encoded = json.dumps(values, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def new_incidents(report, previous):
    known = {
        result["incident_id"]
        for result in previous["checks"]
        if result["status"] in ("fail", "unknown")
    }
    return [
        result for result in report["checks"]
        if result["status"] in ("fail", "unknown")
        and result["incident_id"] not in known
    ]


def _check_identity(row):
    return row["app"], row["repo"].casefold(), row["check"]


def preview_episodes(previous, checks):
    """Project active failures from complete, confirmed check outcomes."""
    active = {_check_identity(row): dict(row) for row in previous}
    pending = []
    recovered = []
    for row in checks:
        identity = _check_identity(row)
        current = active.get(identity)
        if row["status"] == "pass" and current is not None:
            recovered.append(active.pop(identity)["episode_id"])
        elif row["status"] == "fail":
            episode_id = current["episode_id"] if current else token_hex(32)
            active[identity] = {
                "app": row["app"],
                "repo": row["repo"].casefold(),
                "check": row["check"],
                "incident_id": row["incident_id"],
                "episode_id": episode_id,
            }
            if current and "review" in current and (
                current["incident_id"] == row["incident_id"]
                or current["review"]["disposition"] == "reject"
            ):
                active[identity]["review"] = dict(current["review"])
            pending.append({**row, "episode_id": episode_id})
    return {"active": list(active.values()), "pending": pending, "recovered": recovered}
