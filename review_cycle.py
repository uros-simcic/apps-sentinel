"""Persist one current private review per observed episode."""

from approval import read_replies
from config import validate
from proposal_store import publish_proposal
from proposals import validate_proposal
from state import (
    current_episode, load_state, save_state, upgrade_state, writer_lock,
)


def register_proposal(api, config, state_issue, proposal):
    """Reuse an observed issue after an interrupted creation attempt."""
    validate(config)
    validate_proposal(proposal)
    if config["mode"] != "active":
        raise ValueError("Private review requires active mode")
    with writer_lock(config, state_issue):
        previous = load_state(api, config, state_issue)
        state = upgrade_state(previous)
        episode = current_episode(state, proposal)
        review = episode.get("review")
        revision = proposal["revision"]
        create = review is None or (
            review["disposition"] == "feedback" and revision != review["revision"]
        )

        def reserve_issue():
            nonlocal previous
            episode["review"] = {
                "issue": None, "revision": revision, "disposition": "publishing",
            }
            save_state(api, config, state_issue, state, expected=previous)
            previous = upgrade_state(state)

        if not create:
            if review["revision"] != revision or review["disposition"] not in (
                "publishing", "review",
            ):
                raise ValueError("This episode already has a current review or decision")
            if review["disposition"] == "review":
                return review["issue"]

        published = publish_proposal(
            api, config, state_issue, proposal, create_if_missing=create,
            before_create=reserve_issue if create else None,
        )
        episode["review"] = {
            "issue": published["number"], "revision": revision, "disposition": "review",
        }
        save_state(api, config, state_issue, state, expected=previous)
        return published["number"]


def reconcile_review(api, config, state_issue, proposal, issue):
    """Read the current owner reply and persist a rejection or feedback."""
    validate(config)
    validate_proposal(proposal)
    if config["mode"] != "active":
        raise ValueError("Private review requires active mode")
    with writer_lock(config, state_issue):
        previous = load_state(api, config, state_issue)
        state = upgrade_state(previous)
        episode = current_episode(state, proposal)
        review = episode.get("review")
        if (
            review is None or review["issue"] != issue
            or review["revision"] != proposal["revision"]
        ):
            raise ValueError("Proposal is no longer the current review")
        if review["disposition"] in ("reject", "feedback"):
            return review["disposition"]
        evidence = read_replies(api, config, state_issue, issue, proposal["revision"])
        replies = evidence["replies"]
        if not replies:
            return "waiting"
        latest = replies[-1]
        decision = latest["kind"]
        if decision in ("reject", "feedback"):
            review["disposition"] = decision
            save_state(api, config, state_issue, state, expected=previous)
        return decision
