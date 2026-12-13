"""Offline replay of allowlisted, synthetic normal-use receipts. All times are UTC."""
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from zoneinfo import ZoneInfo

from incidents import incident_key, new_incidents

HARVEST = "AI-daily-harvest"
VERIFIER = "eu-reg-verifier"
DEPENDENCIES = {
    HARVEST: ("groq", {"generation": "openai/gpt-oss-120b"}),
    VERIFIER: ("mistral", {"embedding": "mistral-embed", "judge": "ministral-8b-latest",
                           "generation": "ministral-8b-latest"}),
}
NOTICE_SOURCES = {
    "groq": "https://console.groq.com/docs/changelog",
    "mistral": "https://docs.mistral.ai/resources/release-notes",
}
MISTRAL_BILLING_CODES = {2300, 2302, 2303, 2304, 2308, 2309, 2310, 2311, 2312, 2313, 2314}
HARVEST_DAY = ZoneInfo("Europe/Ljubljana")


@dataclass(frozen=True)
class Receipt:
    at: datetime
    event: str
    operation: str = ""
    http: int | None = None
    code: int | None = None
    retry_after: str = ""
    reset_at: datetime | None = None
    delivery: str = "unknown"
    lessons: int | None = None
    headlines: int | None = None
    citations: int | None = None
    valid_insufficient_votes: int = 0


def retry_time(receipt):
    value = receipt.retry_after
    if value.isascii() and value.isdigit() and len(value) <= 8:
        return receipt.at + timedelta(seconds=int(value))
    if value and len(value) <= 64:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is not None and when >= receipt.at:
                return when
        except (ValueError, TypeError, OverflowError):
            pass
    if receipt.reset_at is not None and receipt.reset_at >= receipt.at:
        return receipt.reset_at
    return None


def provider_result(provider, receipt):
    http = receipt.http
    if http is None:
        return "unknown", None, None
    if http == 402:
        code = receipt.code if provider == "mistral" and receipt.code in MISTRAL_BILLING_CODES else None
        return "billing_or_allowance_block", code, None
    if http == 429:
        capacity = provider == "mistral" and receipt.code in (3505, 3801)
        code = receipt.code if provider == "mistral" and receipt.code in (1300, 3505, 3801) else None
        return ("capacity_limited" if capacity else "rate_limited"), code, retry_time(receipt)
    if 200 <= http < 300:
        return "ok", None, None
    if http in (401, 403):
        return "access_denied", None, None
    return "provider_error", None, None


def harvest_result(receipt):
    delivery = receipt.delivery
    if delivery not in ("smtp_accepted", "partial", "rejected", "unknown", "not_due"):
        return "unknown", "unknown", "invalid_delivery_signal"
    if receipt.event == "no_eligible" and delivery == "not_due":
        return "no_eligible_stories", delivery, "pass"
    if receipt.event != "digest":
        return "unknown", delivery, "missing_digest_outcome"
    counts = (receipt.lessons, receipt.headlines)
    if any(type(n) is not int or not 0 <= n <= 10000 for n in counts) or not any(counts):
        feature = "unknown"
    else:
        feature = "lessons" if receipt.lessons else "headlines_only"
    if delivery in ("partial", "rejected"):
        return feature, delivery, "delivery_" + delivery
    if delivery != "smtp_accepted":
        return feature, delivery, "missing_smtp_confirmation"
    if feature == "unknown":
        return feature, delivery, "missing_digest_counts"
    return feature, delivery, "pass" if feature == "lessons" else "lessons_unavailable"


def verifier_result(receipt):
    event = receipt.event
    if event == "answer" and type(receipt.citations) is int and 0 < receipt.citations <= 10000:
        return "cited_answer", "not_applicable", "pass"
    if event == "abstention" and receipt.valid_insufficient_votes in (2, 3):
        return "valid_abstention", "not_applicable", "pass"
    if (event == "fallback_served" and type(receipt.citations) is int
            and 0 < receipt.citations <= 10000):
        return "useful_fallback", "not_applicable", "primary_answer_unavailable"
    if event == "qa_failed":
        return "qa_unavailable", "not_applicable", "qa_unavailable"
    return "unknown", "not_applicable", "missing_qa_outcome"


@dataclass(frozen=True)
class Notice:
    source: str
    announced: date
    effective: date
    provider: str
    model: str
    operation: str
    affected_plan: str


def notice_preview(app, plan, notice, today):
    service, models = DEPENDENCIES[app]
    if service != notice.provider:
        return None
    if notice.source not in ("owner_paste", NOTICE_SOURCES[service]):
        raise ValueError("Unrecognized notice source")
    if notice.announced > today or notice.effective < notice.announced:
        raise ValueError("Invalid notice dates")
    if (notice.operation not in models or models[notice.operation] != notice.model or notice.affected_plan != "free"
            or plan not in ("free", "unknown")):
        return None
    impacts = {"generation": "generated_lessons_at_risk" if app == HARVEST else "cited_answers_at_risk",
               "embedding": "retrieval_at_risk", "judge": "evidence_judgment_at_risk"}
    return {
        "source": notice.source, "announced": notice.announced.isoformat(),
        "effective": notice.effective.isoformat(), "provider": service, "plan": notice.affected_plan,
        "model": notice.model, "operation": notice.operation, "app": app,
        "applicability": "possible" if plan == "unknown" else "matched",
        "evidence": "owner_reported" if notice.source == "owner_paste" else "documented_policy",
        "timing": "upcoming" if today < notice.effective else "effective",
        "expected_impact": impacts[notice.operation],
    }


class Preview:
    """One bounded fixture replay. The caller supplies immutable receipt IDs and readers."""
    def __init__(self, plans=None):
        self.plans = dict(plans or {})
        if any(app not in DEPENDENCIES or plan not in ("free", "other", "unknown")
               for app, plan in self.plans.items()):
            raise ValueError("Unrecognized fixture plan")
        self.official = {}
        self.announced = set()
        self.seen = set()
        self.latest = {}
        self.availability = {}
        self.previous = {"checks": []}
        self.open_failures = {}

    def refresh_official(self, provider, now, read):
        if provider not in NOTICE_SOURCES:
            raise ValueError("Unrecognized notice provider")
        cached = self.official.get(provider)
        if cached and timedelta(0) <= now - cached[0] < timedelta(hours=1):
            return
        url = NOTICE_SOURCES[provider]
        entries = tuple(read(url))
        if any(entry.provider != provider for entry in entries):
            raise ValueError("Notice provider mismatch")
        self.official[provider] = (now, [replace(entry, source=url) for entry in entries])

    def observe(self, app, receipt_id, read, *, observed_at=None):
        if app not in DEPENDENCIES:
            raise ValueError("Unrecognized app")
        key = (app, receipt_id)
        if key in self.seen:
            return
        try:
            receipt = read()
        except (OSError, ValueError):
            if observed_at is None:
                raise ValueError("Unreadable receipt without observation time") from None
            receipt = Receipt(observed_at, "unreadable")
        self.seen.add(key)
        if receipt.event == "backup_skipped" and app == HARVEST:
            return
        heartbeat = "page_loaded" if app == VERIFIER else "workflow_green"
        if receipt.event == heartbeat:
            last = self.availability.get(app)
            if last is None or receipt.at > last:
                self.availability[app] = receipt.at
            return
        old = self.latest.get(app)
        if old is None or receipt.at > old.at:
            self.latest[app] = receipt
        elif old.at == receipt.at and old != receipt:
            self.latest[app] = Receipt(old.at, "conflict")

    def check(self, app, now):
        service, models = DEPENDENCIES[app]
        receipt = self.latest.get(app)
        row = {"app": app, "repo": "uros-simcic/" + app, "check": service,
               "status": "unknown", "detail": "missing_app_receipt", "feature": "unknown",
               "delivery": "unknown" if app == HARVEST else "not_applicable",
               "provider_health": "unknown"}
        last = self.availability.get(app)
        fresh = last is not None and timedelta(0) <= now - last <= timedelta(hours=24)
        if app == VERIFIER:
            row["page"] = "loaded" if fresh else "unknown"
            row["detail"] = "missing_qa_outcome"
        else:
            row["workflow"] = "success" if fresh else "unknown"
        if receipt is None:
            return row
        if not timedelta(0) <= now - receipt.at <= timedelta(hours=24):
            row["detail"] = "stale_or_future_receipt"
            return row
        if app == HARVEST and receipt.at.astimezone(HARVEST_DAY).date() != now.astimezone(HARVEST_DAY).date():
            row["detail"] = "missing_current_digest"
            return row
        if receipt.event in ("unreadable", "conflict"):
            row["detail"] = receipt.event + "_app_receipt"
            return row
        if receipt.http is not None and (type(receipt.http) is not int or not 100 <= receipt.http <= 599):
            row["detail"] = "invalid_http_evidence"
            return row
        if receipt.http is not None and receipt.operation not in models:
            row["detail"] = "missing_provider_operation"
            return row
        feature, delivery, result = (harvest_result if app == HARVEST else verifier_result)(receipt)
        health, code, reset = provider_result(service, receipt)
        row.update(feature=feature, delivery=delivery, provider_health=health,
                   observed_at=receipt.at.isoformat())
        if type(receipt.http) is int and 100 <= receipt.http <= 599:
            row["http"] = receipt.http
        for name in ("lessons", "headlines") if app == HARVEST else ("citations",):
            count = getattr(receipt, name)
            if type(count) is int and 0 <= count <= 10000:
                row[name] = count
        if receipt.operation in models:
            row.update(operation=receipt.operation, model=models[receipt.operation])
        if code is not None:
            row["reason_code"] = code
        if reset is not None:
            row["retry_not_before"] = reset.isoformat()
        if health not in ("unknown", "ok"):
            row.update(status="fail", detail=health if code is None else f"{health}_{code}")
        elif result == "pass":
            row.update(status="pass", detail=feature)
        else:
            missing = result.startswith(("missing_", "invalid_"))
            row.update(status="unknown" if missing else "fail", detail=result)
        return row

    def scan(self, now, owner_notices=()):
        notices = [(replace(notice, source="owner_paste"), "owner_reported")
                   for notice in owner_notices]
        for obtained, entries in self.official.values():
            fresh = timedelta(0) <= now - obtained < timedelta(hours=1)
            notices.extend((entry, "fresh" if fresh else "stale") for entry in entries)
        previous_failures = [{"status": "fail", "incident_id": sig[0]}
                             for sig in self.open_failures.values()]
        rows = [self.check(app, now) for app in DEPENDENCIES]
        policy = []
        changes = []
        for app in DEPENDENCIES:
            for notice, source_check in notices:
                matched = notice_preview(app, self.plans.get(app, "unknown"), notice, now.date())
                if matched is None:
                    continue
                matched["source_check"] = source_check
                policy.append(matched)
                key = (app, notice, matched["timing"], matched["applicability"])
                if key not in self.announced:
                    changes.append({"event": "policy_notice", **matched})
                    self.announced.add(key)
        for row in rows:
            app = row["app"]
            operation = row.get("operation")
            failure_key = (app, operation)
            if row["status"] != "pass":
                identity = {**row, "check": f"{row['check']}/{operation}"} if operation else row
                row["incident_id"] = incident_key(identity)
            if row["status"] == "fail":
                signature = (row["incident_id"], row["feature"], row["delivery"])
                if self.open_failures.get(failure_key) != signature:
                    changes.append({"app": app, "event": "material_change"})
                self.open_failures[failure_key] = signature
            elif (row["status"] == "pass"
                  and row["provider_health"] == "ok" and row["feature"] in ("lessons", "cited_answer")):
                same_operation = self.open_failures.pop(failure_key, None)
                app_outcome = self.open_failures.pop((app, None), None)
                if same_operation or app_outcome:
                    changes.append({"app": app, "event": "recovery"})
        # Retain the last confirmed failure through gaps and inconclusive successes.
        known = [*self.previous["checks"], *previous_failures]
        new = new_incidents({"checks": rows}, {"checks": known})
        self.previous = {"checks": rows}
        status = next((s for s in ("fail", "unknown") if any(r["status"] == s for r in rows)), "pass")
        return {"mode": "preview", "evidence_source": "synthetic_fixture",
                "observed_at": now.isoformat(), "status": status, "checks": rows,
                "new_incidents": new, "new_coverage_gaps": [r for r in new if r["status"] == "unknown"],
                "repair_candidates": [], "notification_preview": changes, "notices": policy,
                "dependencies": [{"app": app, "provider": service, "operation": operation,
                                  "model": model, "plan": self.plans.get(app, "unknown")}
                                 for app, (service, models) in DEPENDENCIES.items()
                                 for operation, model in models.items()]}


def demo():
    now = datetime(2030, 1, 6, 9, tzinfo=timezone.utc)
    preview = Preview({HARVEST: "free"})
    preview.observe(HARVEST, 1, lambda: Receipt(
        now, "digest", "generation", 429, retry_after="120", delivery="smtp_accepted",
        lessons=0, headlines=4))
    preview.observe(HARVEST, 2, lambda: Receipt(now, "backup_skipped"))
    preview.observe(HARVEST, 3, lambda: Receipt(now, "workflow_green"))
    preview.observe(VERIFIER, 1, lambda: Receipt(
        now, "answer", "generation", 200, citations=1))
    cutoff = Notice("owner_paste", now.date(), date(2030, 1, 15), "groq",
                    "openai/gpt-oss-120b", "generation", "free")
    return preview.scan(now, [cutoff])


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
