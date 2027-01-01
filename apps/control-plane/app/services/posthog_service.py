"""Deliver allowlisted SaaS events from a durable outbox."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.db import models, session

logger = logging.getLogger(__name__)

_CAMPAIGNS = {"localsync", "spark"}
_UTM_VALUES = {
    "utm_campaign": _CAMPAIGNS,
    "utm_source": {"webpublish", "obsidian-plugin"},
    "utm_medium": {"referral", "plugin-header"},
}
SRA_PENDING = "pending"
SRA_SKIP = "skip"
SRA_CATEGORIES = {"obsidian_community", "ai_mcp", "search", "invite", "other"}
_TIERS = {"free", "trial", "starter", "builder", "pro", "enterprise"}
_QUOTAS = {"max_shares", "max_members_per_share", "max_web_published", "max_storage_bytes"}
_ACTIVE_DAY_MILESTONES = (1, 7, 30)
_STORAGE_BUCKETS = ("lt_100_mib", "100_mib_to_1_gib", "1_to_10_gib", "gte_10_gib")
_ACCOUNT = "account"
Properties = dict[str, str | int | bool]


@dataclass(frozen=True)
class BillingContext:
    tier: str | None = None
    is_test: bool | None = None
    subscription_id: str | None = None
    no_subscription: bool = False


def allowed_campaign(value: str | None) -> str | None:
    return value if value in _CAMPAIGNS else None


def allowed_utm(values: Mapping[str, str | None]) -> dict[str, str]:
    return {
        key: value
        for key, allowed in _UTM_VALUES.items()
        if (value := values.get(key)) is not None and value in allowed
    }


def utm_query_suffix(values: Mapping[str, str | None]) -> str:
    query = urlencode(allowed_utm(values))
    return f"&{query}" if query else ""


def _plan_tier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip().lower().replace(" ", "_")
    if name == "prod_relay_pro":
        return "builder"
    for prefix in ("prod_relay_", "team_relay_", "relay_"):
        if name.startswith(prefix):
            name = name.removeprefix(prefix)
            break
    name = name.removeprefix("ru_")
    if name == "personal":
        return "starter"
    if name == "team":
        return "builder"
    return name if name in _TIERS else None


def billing_context(data: dict[str, Any]) -> BillingContext:
    subscription = data.get("subscription") or {}
    if not isinstance(subscription, dict):
        subscription = {}
    subscription_id = data.get("subscription_id") or subscription.get("id")
    if not isinstance(subscription_id, str) or not subscription_id.strip():
        subscription_id = None
    no_subscription = subscription_id is None and any(
        key in data and data[key] is None for key in ("subscription", "subscription_id")
    )
    tier = None
    for record in (data, subscription):
        for key in ("plan_tier", "product_slug", "product_id", "plan"):
            tier = tier or _plan_tier(record.get(key))
    if data.get("status") == "trialing" or subscription.get("status") == "trialing":
        tier = "trial"
    is_test = None
    for record in (data, subscription):
        metadata = record.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("test_grant"), bool):
            is_test = metadata["test_grant"]
            break
    return BillingContext(tier, is_test, subscription_id, no_subscription)


def _subscription_scope(subscription_id: str) -> str:
    return "sub:" + hashlib.sha256(subscription_id.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class _Event:
    name: str
    properties: Properties


def enabled() -> bool:
    settings = get_settings()
    return settings.posthog_telemetry_enabled and bool(
        settings.posthog_api_key.get_secret_value().strip()
    )


def _enqueue(
    user_id: uuid.UUID,
    scope: str,
    kind: str,
    arguments: list,
    context: BillingContext = BillingContext(),
    *,
    db: Session | None = None,
    sync_day: str | None = None,
) -> None:
    if not enabled():
        return
    if db is None:
        with session.get_sessionmaker().begin() as own_session:
            _enqueue(user_id, scope, kind, arguments, context, db=own_session, sync_day=sync_day)
        return
    now = datetime.now(timezone.utc)
    table = models.SaaSTelemetryOutbox
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(
        insert(table)
        .values(
            user_id=user_id,
            scope=scope,
            kind=kind,
            arguments=arguments,
            context=asdict(context),
            sync_day=sync_day,
            created_at=now,
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(index_elements=[table.user_id, table.sync_day])
    )


class _RetryCapture(Exception):
    pass


def process_outbox(client: httpx.Client, *, limit: int = 32) -> int:
    """Claim due jobs in account order and retain failed attempts for retry."""
    table = models.SaaSTelemetryOutbox
    prior = aliased(table)
    processed = 0
    for _ in range(limit):
        if not enabled():
            break
        with session.get_sessionmaker().begin() as db:
            job = db.scalar(
                select(table)
                .where(
                    table.next_attempt_at <= datetime.now(timezone.utc),
                    ~select(prior.id)
                    .where(prior.user_id == table.user_id, prior.id < table.id)
                    .exists(),
                )
                .order_by(table.next_attempt_at, table.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                break
            try:
                _process(client, db, job)
            except (httpx.HTTPError, _RetryCapture) as exc:
                job.attempts += 1
                seconds = min(900, 2 ** min(job.attempts, 10))
                job.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
                logger.warning("SaaS telemetry capture deferred (%s)", type(exc).__name__)
            else:
                db.delete(job)
            processed += 1
    return processed


def _deliver_batch() -> int:
    # Never inherit proxy configuration or follow redirects with the project key.
    with httpx.Client(timeout=3.0, trust_env=False) as client:
        return process_outbox(client)


async def run_outbox() -> None:
    while True:
        try:
            await asyncio.to_thread(_deliver_batch)
        except Exception as exc:
            # Database or unexpected failures roll back the attempt and leave the job queued.
            logger.warning("SaaS telemetry outbox failed (%s)", type(exc).__name__)
        await asyncio.sleep(2)


def _lock_state(db: Session, user_id: uuid.UUID, scope: str) -> models.SaaSTelemetryState:
    # Claim and lock a telemetry row. Concurrent workers never lock a product row,
    # and same-account milestones serialize across control-plane processes.
    table = models.SaaSTelemetryState
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(insert(table).values(user_id=user_id, scope=scope, data={}).on_conflict_do_nothing())
    return db.execute(
        select(table).where(table.user_id == user_id, table.scope == scope).with_for_update()
    ).scalar_one()


def _process(client: httpx.Client, db: Session, job: models.SaaSTelemetryOutbox) -> None:
    from app.services import billing_service

    settings = get_settings()
    user = db.get(models.User, job.user_id)
    if user is None:
        return
    context = BillingContext(**job.context)
    lifecycle = job.kind == "lifecycle"
    if lifecycle and context.tier is None and context.subscription_id is not None:
        details = asyncio.run(
            billing_service.read_subscription_for_telemetry(context.subscription_id)
        )
        resolved = billing_context(details)
        context = replace(
            context,
            tier=resolved.tier,
            is_test=resolved.is_test if context.is_test is None else context.is_test,
        )

    account = _lock_state(db, job.user_id, _ACCOUNT)
    scoped = account if job.scope == _ACCOUNT else _lock_state(db, job.user_id, job.scope)
    account_data = dict(account.data)
    scope_data = account_data if scoped is account else dict(scoped.data)
    event = _UPDATES[job.kind](*job.arguments, db, account_data, scope_data, context)
    if lifecycle and account_data.get("subscription_scope") == job.scope:
        if context.tier is not None:
            scope_data["plan_tier"] = context.tier
        if context.is_test is not None:
            scope_data["is_test"] = context.is_test
        context = replace(
            context, tier=scope_data.get("plan_tier"), is_test=scope_data.get("is_test")
        )
    if event is not None:
        if lifecycle and context.tier is None:
            raise _RetryCapture("Billing plan unresolved")
        if not lifecycle and settings.billing_enabled:
            identity = billing_service.get_billing_identity(db, user)
            cached = billing_context(billing_service.cached_entitlements_for_telemetry(identity))
            context = _resolve_account_context(db, job.user_id, account_data, context, cached)
        common = {
            "distinct_id": str(user.id),
            "service_id": "team-relay",
            "storefront": "ru" if settings.billing_service_id == "relay-ru" else "global",
            "plan_tier": context.tier or "free",
            "utm_campaign": allowed_campaign(user.utm_campaign) or "none",
            "is_test": settings.billing_stub_mode or context.is_test is True,
            "$process_person_profile": False,
            "$geoip_disable": True,
        }
        common.update(allowed_utm({"utm_source": user.utm_source, "utm_medium": user.utm_medium}))
        if user.invited_by_share_id is not None:
            common["invited_by_share_id"] = str(user.invited_by_share_id)
        created_at = (
            job.created_at.astimezone(timezone.utc)
            if job.created_at.tzinfo
            else job.created_at.replace(tzinfo=timezone.utc)
        )
        response = client.post(
            f"{settings.posthog_host.rstrip('/')}/capture/",
            json={
                "api_key": settings.posthog_api_key.get_secret_value(),
                "event": event.name,
                "uuid": str(job.event_id),
                "timestamp": created_at.isoformat(),
                "properties": common | event.properties,
            },
        )
        if not response.is_success:
            logger.warning("SaaS telemetry capture rejected (%d)", response.status_code)
            raise _RetryCapture("HTTP capture rejected")

    # Persist the milestone and remove its queued job in the same commit, after capture.
    account.data = account_data
    scoped.data = scope_data


def _signup(_: Session, account: dict, __: dict, ___: BillingContext) -> _Event | None:
    if account.get("signup"):
        return None
    account["signup"] = True
    return _Event("signup", {})


def track_signup(db: Session, user_id: uuid.UUID) -> None:
    _enqueue(user_id, _ACCOUNT, "signup", [], db=db)


def _invite_accepted(_: Session, __: dict, ___: dict, ____: BillingContext) -> _Event:
    return _Event("invite_accepted", {})


def track_invite_accepted(db: Session, user_id: uuid.UUID) -> None:
    _enqueue(user_id, _ACCOUNT, "invite_accepted", [], db=db)


def _sra_answered(
    category: str, _: Session, __: dict, ___: dict, ____: BillingContext
) -> _Event | None:
    if category in SRA_CATEGORIES:
        return _Event("sra_answered", {"sra_category": category})
    return None


def track_sra_answer(db: Session, user_id: uuid.UUID, category: str) -> None:
    if category in SRA_CATEGORIES:
        _enqueue(user_id, _ACCOUNT, "sra_answered", [category], db=db)


def _first_share(
    audit_id: str, user_id: str, db: Session, account: dict, _: dict, __: BillingContext
) -> _Event | None:
    if account.get("first_share"):
        return None
    # Audit history keeps earlier creations visible even after share deletion.
    first_creation = db.execute(
        select(models.AuditLog.id)
        .where(
            models.AuditLog.actor_user_id == uuid.UUID(user_id),
            models.AuditLog.action == models.AuditAction.SHARE_CREATED,
        )
        .order_by(models.AuditLog.timestamp, models.AuditLog.id)
        .limit(1)
    ).first()
    if first_creation is None or str(first_creation[0]) != audit_id:
        return None
    account["first_share"] = True
    return _Event("saas_account_activated", {"activation_step": "first_share"})


def track_share_created(db: Session, user_id: uuid.UUID, audit_id: uuid.UUID) -> None:
    _enqueue(user_id, _ACCOUNT, "first_share", [str(audit_id), str(user_id)], db=db)


def _second_member(
    share_id: str, reached: bool, db: Session, _: dict, share: dict, __: BillingContext
) -> _Event | None:
    from app.services.usage_service import count_share_members

    if share.get("second_member") or (
        not reached and count_share_members(db, uuid.UUID(share_id)) < 2
    ):
        return None
    share["second_member"] = True
    return _Event("saas_account_activated", {"activation_step": "second_member"})


def track_member_added(
    db: Session, owner_id: uuid.UUID, share_id: uuid.UUID, *, reached: bool
) -> None:
    _enqueue(owner_id, str(share_id), "second_member", [str(share_id), reached], db=db)


def _active_day(
    day: str, _: Session, account: dict, __: dict, ___: BillingContext
) -> _Event | None:
    days = account.get("change_sync_days", [])
    if day in days or len(days) >= _ACTIVE_DAY_MILESTONES[-1]:
        return None
    count = len(days) + 1
    account["change_sync_days"] = [*days, day]
    if count not in _ACTIVE_DAY_MILESTONES:
        return None
    return _Event(
        "saas_usage_milestone", {"milestone_type": "active_sync_days", "count_bucket": count}
    )


def track_sync_change(db: Session, user_id: uuid.UUID, changed_at: datetime) -> None:
    if not enabled():
        return
    day = changed_at.astimezone(timezone.utc).date().isoformat()
    state = db.get(models.SaaSTelemetryState, (user_id, _ACCOUNT))
    days = state.data.get("change_sync_days", []) if state is not None else []
    if day not in days and len(days) < _ACTIVE_DAY_MILESTONES[-1]:
        _enqueue(user_id, _ACCOUNT, "active_day", [day], db=db, sync_day=day)


def _quota_threshold(current: int, maximum: int) -> int | None:
    if current >= maximum:
        return 100
    if maximum > 0 and current * 100 >= maximum * 80:
        return 80
    return None


def _quota(
    quota_type: str,
    threshold: int,
    _: Session,
    __: dict,
    scope: dict,
    context: BillingContext,
) -> _Event | None:
    reached = scope.get("quotas", {})
    key = f"{context.tier or 'free'}:{quota_type}"
    if reached.get(key, 0) >= threshold:
        return None
    scope["quotas"] = reached | {key: threshold}
    return _Event("saas_quota_hit", {"quota_type": quota_type, "threshold_pct": threshold})


def track_quota(
    user_id: uuid.UUID,
    quota_type: str,
    threshold: int,
    context: BillingContext,
    share_id: uuid.UUID | None = None,
) -> None:
    if quota_type not in _QUOTAS:
        return
    scope = str(share_id) if share_id is not None else _ACCOUNT
    _enqueue(user_id, scope, "quota", [quota_type, threshold], context)


def _storage(
    bucket: int, _: Session, account: dict, __: dict, ___: BillingContext
) -> _Event | None:
    if bucket <= account.get("storage_bucket", -1):
        return None
    account["storage_bucket"] = bucket
    return _Event(
        "saas_usage_milestone",
        {"milestone_type": "storage_bucket", "count_bucket": _STORAGE_BUCKETS[bucket]},
    )


def track_storage(
    user_id: uuid.UUID,
    size: int,
    maximum: int | None,
    context: BillingContext,
) -> None:
    if size > 0:
        bucket = sum(size >= limit for limit in (100 * 1024**2, 1024**3, 10 * 1024**3))
        _enqueue(user_id, _ACCOUNT, "storage", [bucket], context)
    if maximum is not None:
        threshold = _quota_threshold(size, maximum)
        if threshold is not None:
            track_quota(user_id, "max_storage_bytes", threshold, context)


def _resolve_account_context(
    db: Session,
    user_id: uuid.UUID,
    account: dict,
    context: BillingContext,
    cached: BillingContext,
) -> BillingContext:
    if context.no_subscription or (context.subscription_id is None and cached.no_subscription):
        # A Billing snapshot with no subscription supersedes the last webhook's scope.
        return replace(context, tier=context.tier or cached.tier or "free", is_test=False)
    subscription_id = context.subscription_id or cached.subscription_id
    scope = (
        _subscription_scope(subscription_id)
        if subscription_id
        else account.get("subscription_scope")
    )
    previous = db.get(models.SaaSTelemetryState, (user_id, scope)) if scope else None
    recorded = previous.data if previous is not None else {}
    if context.subscription_id and context.subscription_id != cached.subscription_id:
        cached = BillingContext()
    test_grant = context.is_test if context.is_test is not None else cached.is_test
    return replace(
        context,
        tier=context.tier or cached.tier or recorded.get("plan_tier"),
        is_test=recorded.get("is_test", False) if test_grant is None else test_grant,
    )


def _lifecycle(
    subscription_scope: str,
    default_from: str,
    to_state: str,
    reason: str,
    _: Session,
    account: dict,
    subscription: dict,
    context: BillingContext,
) -> _Event | None:
    current_scope = account.get("subscription_scope")
    if current_scope and current_scope != subscription_scope:
        # A previously observed subscription cannot reclaim the account from
        # its replacement. A late cancellation must never affect its successor.
        if reason != "subscription_started" or "lifecycle_state" in subscription:
            return None
    account["subscription_scope"] = subscription_scope
    from_state = subscription.get("lifecycle_state", default_from)
    if reason == "subscription_started" and context.tier == "trial":
        to_state = "trial"
    if reason == "cancellation_reversed" and from_state != "cancel_scheduled":
        return None
    subscription["lifecycle_state"] = to_state
    if from_state == to_state:
        return None
    return _Event(
        "saas_lifecycle_changed",
        {
            "from_state": from_state,
            "to_state": to_state,
            "reason_code": reason,
        },
    )


def track_billing_lifecycle(
    db: Session, user_id: uuid.UUID, event_type: str, data: dict, metadata: object
) -> None:
    if not enabled():
        return
    context = billing_context(data | {"metadata": data.get("metadata", metadata)})
    if context.subscription_id is None:
        return
    if event_type == "subscription.created" and data.get("status") not in ("active", "trialing"):
        # Paid checkout starts in `created`. Wait for the activation that follows payment.
        return
    scope = _subscription_scope(context.subscription_id)
    if event_type in ("subscription.created", "subscription.activated"):
        transition = (
            "free",
            "active",
            "subscription_started",
        )
    elif event_type == "subscription.updated" and data.get("cancel_at_period_end") is True:
        transition = ("active", "cancel_scheduled", "cancellation_scheduled")
    elif event_type == "subscription.updated" and data.get("cancel_at_period_end") is False:
        previous = data.get("previous_attributes")
        reversal = isinstance(previous, dict) and previous.get("cancel_at_period_end") is True
        transition = (
            "cancel_scheduled" if reversal else "active",
            "active",
            "cancellation_reversed",
        )
    elif event_type == "subscription.renewed":
        transition = ("active", "active", "subscription_renewed")
    elif event_type == "subscription.cancelled":
        transition = ("active", "cancelled", "subscription_cancelled")
    elif event_type == "subscription.expired":
        transition = ("active", "expired", "subscription_expired")
    elif event_type == "subscription.payment_failed":
        transition = ("active", "past_due", "renewal_failed")
    else:
        return
    _enqueue(user_id, scope, "lifecycle", [scope, *transition], context, db=db)


_UPDATES = {
    "signup": _signup,
    "invite_accepted": _invite_accepted,
    "sra_answered": _sra_answered,
    "first_share": _first_share,
    "second_member": _second_member,
    "active_day": _active_day,
    "quota": _quota,
    "storage": _storage,
    "lifecycle": _lifecycle,
}
