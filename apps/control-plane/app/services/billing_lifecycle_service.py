"""Billing-cancellation data-retention lifecycle (offer §13.3).

Schedules deletion of a user's owned shares N days after their subscription
cancels/expires, aborts the schedule if they resubscribe in time, and
executes it once due.

Reuses LifecycleState — the same idempotency-keyed (user_id, trigger_key)
tracker the T1/T2 email-nudge engine in lifecycle_service.py already uses —
rather than a new table. The row shape (state + scheduled_at + sent_at)
already fits a scheduled action; this trigger just has three states
(pending/cancelled/executed) instead of two (sent/suppressed).

Gated by billing_cancellation_data_deletion_enabled (default off): this is
an irreversible destructive action on user content and must be turned on
deliberately per deployment, not inherited from billing_enabled.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import LifecycleState, Share, User
from app.services import billing_service, share_service
from app.services.email_service import get_email_service

logger = get_logger(__name__)

TRIGGER_CANCELLATION_DELETION = "billing_cancellation_deletion"


def _get_state_row(db: Session, user_id) -> LifecycleState | None:
    return db.execute(
        select(LifecycleState)
        .where(
            LifecycleState.user_id == user_id,
            LifecycleState.trigger_key == TRIGGER_CANCELLATION_DELETION,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


async def schedule_cancellation_deletion(db: Session, user: User) -> None:
    """Called on subscription.cancelled/.expired: schedule deletion + warn by email.

    Idempotent per user: a second cancellation webhook while a deletion is
    already pending is a no-op — it doesn't push the date out or resend the
    warning. A prior "cancelled" (resubscribed in time) or "executed" row is
    re-armed rather than duplicated, since (user_id, trigger_key) is unique.
    """
    settings = get_settings()
    if not settings.billing_cancellation_data_deletion_enabled:
        return

    existing = _get_state_row(db, user.id)
    if existing is not None and existing.state == "pending":
        return

    deletion_date = datetime.now(timezone.utc) + timedelta(
        days=settings.billing_cancellation_data_deletion_days
    )

    if existing is not None:
        existing.state = "pending"
        existing.scheduled_at = deletion_date
        existing.sent_at = None
        existing.suppressed_reason = None
        db.add(existing)
    else:
        db.add(
            LifecycleState(
                user_id=user.id,
                trigger_key=TRIGGER_CANCELLATION_DELETION,
                state="pending",
                scheduled_at=deletion_date,
            )
        )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.warning(
            "Cancellation-deletion already scheduled (race), skipping",
            extra={"user_id": str(user.id)},
        )
        return

    email_svc = get_email_service()
    await email_svc.send_billing_cancellation_deletion_scheduled(
        db,
        user.email,
        deletion_date,
        settings.billing_cancellation_data_deletion_days,
    )

    logger.info(
        "Cancellation-deletion scheduled",
        extra={"user_id": str(user.id), "deletion_date": deletion_date.isoformat()},
    )


async def cancel_scheduled_deletion(db: Session, user: User, *, commit: bool = True) -> None:
    """Called on a webhook implying an active subscription (created/activated/
    renewed/updated): abort a pending deletion if the user resubscribed.
    """
    settings = get_settings()
    if not settings.billing_cancellation_data_deletion_enabled:
        return

    row = _get_state_row(db, user.id)
    if row is None or row.state != "pending":
        return

    row.state = "cancelled"
    db.add(row)
    if commit:
        db.commit()
        logger.info(
            "Cancellation-deletion aborted (resubscribed)",
            extra={"user_id": str(user.id)},
        )


async def process_cancellation_deletions(db: Session) -> int:
    """Worker cycle: execute any deletion whose scheduled_at is due.

    Returns the number of users whose data was deleted this cycle.
    """
    settings = get_settings()
    if not settings.billing_cancellation_data_deletion_enabled:
        return 0

    now = datetime.now(timezone.utc)
    due = db.scalars(
        select(LifecycleState.user_id).where(
            LifecycleState.trigger_key == TRIGGER_CANCELLATION_DELETION,
            LifecycleState.state == "pending",
            LifecycleState.scheduled_at <= now,
        )
    ).all()

    email_svc = get_email_service()
    executed = 0

    for user_id in due:
        # One transaction per owner. Keep the state lock through share deletion
        # so concurrent workers or webhooks cannot execute this schedule twice.
        row = _get_state_row(db, user_id)
        if row is None or row.state != "pending" or row.scheduled_at is None:
            db.rollback()
            continue
        scheduled_at = row.scheduled_at
        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
        if scheduled_at > now:
            db.rollback()
            continue
        user = db.get(User, user_id, populate_existing=True)
        if user is None:
            db.rollback()
            continue

        identity = billing_service.get_billing_identity(db, user)
        status = await billing_service.live_subscription_status_for_deletion(
            identity, user.billing_subscription_id
        )
        shares_deleted = 0
        if status in ("cancelled", "expired"):
            shares = db.scalars(select(Share).where(Share.owner_user_id == user_id)).all()
            with db.begin_nested() as deletion:
                for share in shares:
                    share_service.delete_share(db, share, actor_user_id=None, commit=False)
                db.flush()
                # The old subscription lookup can overlap a replacement activation.
                # Check current access after all share changes, before they can commit.
                access = await billing_service.live_account_subscription_status(identity)
                if access == "absent":
                    shares_deleted = len(shares)
                else:
                    deletion.rollback()
                    status = access
        if status in ("active", "trialing"):
            row.state = "cancelled"
            db.commit()
            logger.info(
                "Cancellation-deletion aborted after live Billing check",
                extra={"user_id": str(user_id)},
            )
            continue
        if status not in ("cancelled", "expired"):
            db.rollback()
            logger.warning(
                "Cancellation-deletion deferred: Billing did not confirm termination",
                extra={"user_id": str(user_id)},
            )
            continue

        row.state = "executed"
        row.sent_at = now
        db.add(row)
        db.commit()

        await email_svc.send_billing_cancellation_deletion_executed(db, user.email)

        logger.info(
            "Cancellation-deletion executed",
            extra={"user_id": str(user.id), "shares_deleted": shares_deleted},
        )
        executed += 1

    return executed
