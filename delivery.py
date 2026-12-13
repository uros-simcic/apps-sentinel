from config import validate
from mailer import prepare_proposal_email
from proposal_store import load_proposal
from state import load_state, require_current_review, save_state, upgrade_outbox, writer_lock


def deliver_proposal(
    api, config, state_issue, number, revision, sender, recipient, send
):
    """Record one transport attempt under the state writer lock."""
    validate(config)
    if config["mode"] != "active" or not callable(send):
        raise ValueError("Delivery requires active mode and a transport")

    with writer_lock(config, state_issue):
        return _deliver(api, config, state_issue, number, revision, sender, recipient, send)


def _deliver(api, config, state_issue, number, revision, sender, recipient, send):
    previous = load_state(api, config, state_issue)
    state = upgrade_outbox(previous)
    entry = next(
        (
            row for row in state["outbox"]
            if row["proposal_issue"] == number
            and row["revision"] == revision
        ),
        None,
    )
    if entry is not None and (
        entry["status"] != "pending" or entry["attempts"] != 0
    ):
        if entry["status"] == "sending" and state["schema_version"] == 4:
            entry["status"] = "uncertain"
            save_state(api, config, state_issue, state, expected=previous)
        return entry["status"]

    if state["schema_version"] == 4:
        proposal = load_proposal(api, config, state_issue, number, revision)
        require_current_review(state, proposal, number)
        if "validation" not in proposal:
            raise ValueError("Current proposal requires exact validation before delivery")

    message = prepare_proposal_email(
        api, config, state_issue, number, revision, sender, recipient
    )
    if entry is None:
        entry = {
            "proposal_issue": number,
            "revision": revision,
            "status": "pending",
            "attempts": 0,
        }
        state["outbox"].append(entry)
        save_state(api, config, state_issue, state, expected=previous)
        previous = upgrade_outbox(state)

    entry["status"] = "sending"
    entry["attempts"] = 1
    save_state(api, config, state_issue, state, expected=previous)
    previous = upgrade_outbox(state)

    try:
        if send(message) is not None:
            raise ValueError("Transport did not confirm acceptance")
    except Exception:
        entry["status"] = "uncertain"
        save_state(api, config, state_issue, state, expected=previous)
        raise ValueError(
            "Email delivery is uncertain; automatic retry stopped"
        ) from None

    entry["status"] = "sent"
    save_state(api, config, state_issue, state, expected=previous)
    return "sent"
