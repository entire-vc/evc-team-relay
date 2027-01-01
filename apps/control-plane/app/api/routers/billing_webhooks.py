"""Billing Service webhook receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db import models
from app.db.session import get_db
from app.services import audit_service, billing_lifecycle_service, billing_service, posthog_service
from app.services.email_service import get_email_service

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/billing", tags=["billing"])


def _verify_webhook_signature(body: bytes, signature: str, timestamp: str) -> bool:
    """Verify HMAC-SHA256 webhook signature."""
    settings = get_settings()
    secret = settings.billing_webhook_secret
    if not secret:
        logger.warning("Billing webhook secret not configured, rejecting webhook")
        return False

    # Check timestamp freshness (reject if older than 5 minutes)
    try:
        ts = int(timestamp)
        if abs(time.time() - ts) > 300:
            return False
    except (ValueError, TypeError):
        return False

    # Compute expected signature
    message = f"{timestamp}.{body.decode('utf-8')}"
    expected = hmac.new(
        secret.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected, signature)


_EVENT_TO_AUDIT: dict[str, models.AuditAction | None] = {
    "subscription.created": models.AuditAction.BILLING_SUBSCRIPTION_CREATED,
    "subscription.updated": models.AuditAction.BILLING_SUBSCRIPTION_UPDATED,
    "subscription.renewed": models.AuditAction.BILLING_SUBSCRIPTION_UPDATED,
    "subscription.cancelled": models.AuditAction.BILLING_SUBSCRIPTION_CANCELLED,
    "subscription.expired": models.AuditAction.BILLING_SUBSCRIPTION_CANCELLED,
    "subscription.activated": models.AuditAction.BILLING_SUBSCRIPTION_ACTIVATED,
    "subscription.payment_failed": models.AuditAction.BILLING_PAYMENT_FAILED,
    "payment.succeeded": None,  # Acknowledge without audit log
}

# Offer §13.3: events that mean "no longer paying" -> (re-)arm the deletion
# countdown. Events that mean "paying again" -> abort a pending one.
_CANCELLATION_EVENTS = {"subscription.cancelled", "subscription.expired"}
_REACTIVATION_EVENTS = {
    "subscription.created",
    "subscription.activated",
    "subscription.renewed",
    "subscription.updated",
}
_B2B_SUBSCRIPTION_EVENTS = ("subscription.activated", "subscription.renewed")
_RU_RENEWAL_NOTICE = "subscription.renewal_upcoming"


async def _apply_b2b_subscription(db: Session, event_id: str, payload: dict) -> dict[str, str]:
    # If both body ID fields are present, both must agree with the header.
    body_ids = [payload[key] for key in ("id", "event_id") if key in payload]
    if len(event_id) > 255 or not body_ids or any(value != event_id for value in body_ids):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Webhook event ID does not match")

    event_type = payload.get("event")
    if event_type not in _B2B_SUBSCRIPTION_EVENTS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsupported B2B subscription event")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing B2B subscription data")
    user_id = data.get("user_id")
    subscription_id = data.get("subscription_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing B2B billing identity")
    if (
        not isinstance(subscription_id, str)
        or not subscription_id.strip()
        or len(subscription_id) > 255
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid B2B subscription ID")

    application = {"user_id": user_id, "subscription_id": subscription_id}
    ack = {"status": "ok", "event_id": event_id, "subscription_id": subscription_id}
    event_query = (
        select(models.BillingWebhookEvent)
        .where(models.BillingWebhookEvent.event_id == event_id)
        .with_for_update()
    )

    try:
        event = db.execute(event_query).scalar_one_or_none()
        if event is None:
            event = models.BillingWebhookEvent(event_id=event_id, event_type=event_type)
            try:
                # Claim the unique event ID before mutating the user or writing an audit.
                db.add(event)
                db.flush()
            except IntegrityError:
                db.rollback()
                event = db.execute(event_query).scalar_one_or_none()
                if event is None:
                    raise

        if event.event_type != event_type:
            raise HTTPException(status.HTTP_409_CONFLICT, "Webhook event type changed")
        if event.b2b_application is not None:
            if event.b2b_application != application:
                raise HTTPException(status.HTTP_409_CONFLICT, "Webhook subscription data changed")
            return ack | {"outcome": "duplicate"}

        user = billing_service.find_user_by_billing_identity(db, user_id)
        if user is None:
            logger.warning("B2B billing identity not mapped", extra={"event_id": event_id})
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Billing identity not mapped")

        cache_identity = billing_service.get_billing_identity(db, user)
        user.billing_subscription_id = subscription_id
        await billing_lifecycle_service.cancel_scheduled_deletion(db, user, commit=False)
        billing_service.invalidate_free_entitlement_snapshot(db, user)
        audit_service.log_action(
            db=db,
            action=_EVENT_TO_AUDIT[event_type],
            details={"event_id": event_id, "event_type": event_type, **application},
            commit=False,
        )
        event.b2b_application = application
        posthog_service.track_billing_lifecycle(
            db, user.id, event_type, data, payload.get("metadata")
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error(
            "B2B webhook application failed",
            extra={"event_id": event_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Could not apply B2B subscription"
        ) from exc

    for identity in {user_id, cache_identity}:
        billing_service.invalidate_cache(identity)
    logger.info("Applied B2B billing webhook", extra={"event_id": event_id})
    return ack | {"outcome": "applied"}


def _handle_ru_renewal_notice(db: Session, event_id: str, payload: dict) -> dict:
    if len(event_id) > 255 or payload.get("id") != event_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Webhook event ID does not match")
    data = payload.get("data")
    if (
        not isinstance(data, dict)
        or get_settings().billing_service_id != "relay-ru"
        or data.get("service_id") != "relay-ru"
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid renewal notice storefront")

    user_id = data.get("user_id")
    amount_minor = data.get("amount_minor")
    if (
        not isinstance(user_id, str)
        or not user_id.strip()
        or data.get("currency") != "RUB"
        or type(amount_minor) is not int
        or amount_minor < 0
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid renewal notice billing data")
    try:
        renewal_date = date.fromisoformat(data.get("date"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid renewal notice date") from exc
    if renewal_date.isoformat() != data["date"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid renewal notice date")

    event_query = (
        select(models.BillingWebhookEvent)
        .where(models.BillingWebhookEvent.event_id == event_id)
        .with_for_update()
    )
    try:
        event = db.execute(event_query).scalar_one_or_none()
        if event is None:
            event = models.BillingWebhookEvent(event_id=event_id, event_type=_RU_RENEWAL_NOTICE)
            try:
                # Claim the ID before queuing. A concurrent sender waits for our commit.
                db.add(event)
                db.flush()
            except IntegrityError:
                db.rollback()
                event = db.execute(event_query).scalar_one_or_none()
                if event is None:
                    raise

        if event.event_type != _RU_RENEWAL_NOTICE:
            raise HTTPException(status.HTTP_409_CONFLICT, "Webhook event type changed")
        if event.renewal_notice_sent_at is not None:
            return {"status": "ok", "duplicate": True}

        if event.renewal_notice_email_id is not None:
            delivery = db.execute(
                select(models.EmailQueue.status, models.EmailQueue.sent_at).where(
                    models.EmailQueue.id == event.renewal_notice_email_id
                )
            ).one_or_none()
            if (
                delivery is None
                or delivery.status != models.EmailStatus.SENT
                or not delivery.sent_at
            ):
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal notice not delivered"
                )
            event.renewal_notice_sent_at = delivery.sent_at
            db.commit()
            return {"status": "ok"}

        # A previous build could queue an email without recording which row it used.
        if event.renewal_notice_queued:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal notice not delivered")

        user = billing_service.find_user_by_billing_identity(db, user_id)
        if user is None or not user.email or not user.email.strip():
            logger.warning("Renewal notice recipient missing", extra={"event_id": event_id})
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal recipient unavailable"
            )
        notice = get_email_service().queue_billing_renewal_notice(
            db, user.email, renewal_date, amount_minor
        )
        if notice is None:
            logger.warning("Renewal notice could not be queued", extra={"event_id": event_id})
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal notice unavailable")
        db.flush()
        event.renewal_notice_email_id = notice.id
        event.renewal_notice_queued = True
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error(
            "Renewal notice transaction failed",
            extra={"event_id": event_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal notice unavailable"
        ) from exc

    # Billing retries on D−3 while the ordinary email worker handles delivery.
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Renewal notice not delivered")


@router.post("/webhooks", status_code=status.HTTP_200_OK)
async def billing_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Receive billing webhooks from Billing Service.

    Verifies HMAC signature, deduplicates events, invalidates entitlements cache,
    and creates audit log entries.
    """
    settings = get_settings()
    if not settings.billing_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Billing is not enabled",
        )

    # Get headers
    signature = request.headers.get("X-Webhook-Signature", "")
    timestamp = request.headers.get("X-Webhook-Timestamp", "")
    event_id = request.headers.get("X-Webhook-Id", "")

    if not event_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing X-Webhook-Id header",
        )

    # Read body
    body = await request.body()

    # Verify signature
    if not _verify_webhook_signature(body, signature, timestamp):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid webhook JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid webhook payload")

    if payload.get("source") == "b2b_invoice":
        return await _apply_b2b_subscription(db, event_id, payload)

    event_type = payload.get("event", "")
    if event_type == _RU_RENEWAL_NOTICE:
        return _handle_ru_renewal_notice(db, event_id, payload)

    # Legacy events use the header ID and keep their original response format.
    existing = db.execute(
        select(models.BillingWebhookEvent).where(models.BillingWebhookEvent.event_id == event_id)
    ).scalar_one_or_none()

    if existing:
        logger.info("Duplicate webhook event, skipping", extra={"event_id": event_id})
        return {"status": "ok", "duplicate": True}

    data = payload.get("data", {})
    user_id = data.get("user_id", "")
    subscription_id = data.get("subscription_id", "")

    # Invalidate entitlements cache
    if user_id:
        billing_service.invalidate_cache(user_id)

    # Resolve the local user once. user_id here is whatever
    # billing_service.get_billing_identity() sent when the subscription was
    # created — casdoor_id, an OAuth provider_user_id, or (rarely) the
    # internal user.id — so the lookup must try all three forms, the same
    # way find_user_by_billing_identity() does, not just casdoor_id (which
    # no code path ever writes — see get_billing_identity()'s docstring).
    user = billing_service.find_user_by_billing_identity(db, user_id) if user_id else None
    if user_id and not user:
        logger.warning(
            "Billing webhook: no user found for billing identity",
            extra={"event_id": event_id, "user_id": user_id, "event_type": event_type},
        )

    # A late cancellation for a previous subscription must not replace the
    # reference the deletion worker checks on Billing.
    activated = event_type in _B2B_SUBSCRIPTION_EVENTS or (
        event_type in _REACTIVATION_EVENTS and data.get("status") in ("active", "trialing")
    )
    if user and (subscription_id or activated):
        if subscription_id and (
            event_type not in _CANCELLATION_EVENTS or not user.billing_subscription_id
        ):
            user.billing_subscription_id = subscription_id
        if activated:
            billing_service.invalidate_free_entitlement_snapshot(db, user)
        db.commit()
        if activated:
            for identity in {user_id, billing_service.get_billing_identity(db, user)}:
                billing_service.invalidate_cache(identity)

    # Offer §13.3: (re-)arm or abort the post-cancellation data-deletion
    # countdown. No-op unless billing_cancellation_data_deletion_enabled.
    if user and event_type in _CANCELLATION_EVENTS:
        await billing_lifecycle_service.schedule_cancellation_deletion(db, user)
    elif user and event_type in _REACTIVATION_EVENTS:
        await billing_lifecycle_service.cancel_scheduled_deletion(db, user)

    # Offer §6.5: warn the user a charge failed. Only actually fires today
    # for the Hyperswitch gateway — Stripe/CloudPayments don't dispatch this
    # event at all yet, but the handler is gateway-agnostic so it starts
    # working the moment they do too.
    if user and event_type == "subscription.payment_failed":
        await get_email_service().send_billing_payment_failed(db, user.email)

    # Create audit log entry
    audit_action = _EVENT_TO_AUDIT.get(event_type)
    if audit_action:
        audit_service.log_action(
            db=db,
            action=audit_action,
            details={
                "event_id": event_id,
                "event_type": event_type,
                "user_id": user_id,
                "subscription_id": subscription_id,
            },
        )

    # Record processed event (dedup) — always use canonical header event_id
    webhook_event = models.BillingWebhookEvent(
        event_id=event_id,
        event_type=event_type,
    )
    db.add(webhook_event)
    if user:
        posthog_service.track_billing_lifecycle(
            db, user.id, event_type, data, payload.get("metadata")
        )
    db.commit()
    logger.info(
        "Processed billing webhook",
        extra={"event_id": event_id, "event_type": event_type, "user_id": user_id},
    )

    return {"status": "ok"}
