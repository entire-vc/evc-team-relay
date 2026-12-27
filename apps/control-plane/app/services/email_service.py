"""Email service for sending system emails.

This module handles:
- SMTP email delivery
- Jinja2 template rendering
- Email queue management
- Various notification types (invites, security alerts, etc.)
"""

from __future__ import annotations

import smtplib
import uuid
from datetime import date, datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.models import EmailQueue, EmailStatus, UserEmailPreferences
from app.services import email_i18n
from app.services.email_suppression import is_suppressed_test_email
from app.services.instance_settings_service import get_branding

if TYPE_CHECKING:
    pass

logger = get_logger(__name__)

# Email types for tracking and preferences
EMAIL_TYPE_INVITE_NOTIFICATION = "invite_notification"
EMAIL_TYPE_INVITE_ACCEPTED = "invite_accepted"
EMAIL_TYPE_MEMBER_ADDED = "member_added"
EMAIL_TYPE_SHARE_DELETED = "share_deleted"
EMAIL_TYPE_PASSWORD_RESET = "password_reset"
EMAIL_TYPE_EMAIL_VERIFICATION = "email_verification"
EMAIL_TYPE_SECURITY_NEW_SESSION = "security_new_session"
EMAIL_TYPE_SECURITY_PASSWORD_CHANGED = "security_password_changed"
EMAIL_TYPE_LIFECYCLE_NO_SHARE_24H = "lifecycle_no_share_24h"
EMAIL_TYPE_LIFECYCLE_INACTIVE_AFTER_SHARE = "lifecycle_inactive_after_share"
EMAIL_TYPE_BILLING_CANCELLATION_DELETION_SCHEDULED = "billing_cancellation_deletion_scheduled"
EMAIL_TYPE_BILLING_CANCELLATION_DELETION_EXECUTED = "billing_cancellation_deletion_executed"
EMAIL_TYPE_BILLING_PAYMENT_FAILED = "billing_payment_failed"
EMAIL_TYPE_BILLING_RENEWAL_UPCOMING = "billing_renewal_upcoming"

# Retry intervals for email queue (seconds). TR-35: matches the webhook
# worker's schedule (webhook_service.RETRY_INTERVALS) — 3 attempts over
# ~21min gave up well inside a routine SMTP outage window; transactional
# email (invites, security alerts) deserves at least the 24h the webhook
# worker already gives itself.
EMAIL_RETRY_INTERVALS = [60, 300, 900, 3600, 21600, 86400]  # 1m, 5m, 15m, 1h, 6h, 24h
MAX_EMAIL_RETRIES = len(EMAIL_RETRY_INTERVALS)

# TR-11 (#8a509876): a claimed (SENDING) row older than this is assumed
# abandoned — the worker that claimed it died before marking SENT/FAILED —
# and becomes eligible for another worker to re-claim. Generous relative to
# SMTP's own connect+send timeout so a merely-slow send is never reclaimed
# out from under a worker that's still actively processing it.
EMAIL_CLAIM_LEASE_SECONDS = 300

# Template directory
TEMPLATE_DIR = Path(__file__).parent.parent / "templates" / "emails"


class EmailService:
    """Email service for sending system emails via SMTP."""

    def __init__(self, settings: Settings | None = None):
        if settings is None:
            settings = get_settings()

        self.hosted_locale = email_i18n.hosted_locale(
            settings.control_plane_public_url, str(settings.relay_public_url)
        )
        self.relay_http_url = (
            str(settings.relay_public_url).replace("wss://", "https://").replace("ws://", "http://")
        )
        self.control_plane_url = email_i18n.HOSTED_CONTROL_PLANES.get(
            self.hosted_locale, self.relay_http_url.rstrip("/")
        )
        self.smtp_host = settings.smtp_host
        self.smtp_port = settings.smtp_port
        self.smtp_user = settings.smtp_user
        self.smtp_password = settings.smtp_password
        self.smtp_use_tls = settings.smtp_use_tls
        self.from_email, self.reply_to = email_i18n.HOSTED_SENDERS.get(
            self.hosted_locale, (settings.email_from, settings.email_reply_to)
        )
        self.email_enabled = settings.email_enabled
        self.extra_suppressed_email_patterns = settings.extra_suppressed_email_patterns
        self.server_name = settings.server_name
        self.locale = self.hosted_locale or email_i18n.normalize_locale(settings.email_locale)

        # Initialize Jinja2 environment
        self._init_templates()

    def _init_templates(self) -> None:
        """Initialize Jinja2 template environment."""
        if TEMPLATE_DIR.exists():
            # A locale directory is searched first, so it overrides only the
            # templates it translates; the rest fall back to the English ones.
            search_path = [str(TEMPLATE_DIR)]
            locale_dir = TEMPLATE_DIR / self.locale
            if self.locale != email_i18n.DEFAULT_LOCALE and locale_dir.is_dir():
                search_path.insert(0, str(locale_dir))
            if self.hosted_locale:
                hosted = TEMPLATE_DIR / "hosted"
                search_path[:0] = [str(hosted / self.locale), str(hosted)]
            self.jinja_env = Environment(
                loader=FileSystemLoader(search_path),
                autoescape=select_autoescape(["html", "xml"]),
            )
            self.jinja_env.filters["role_label"] = lambda v: email_i18n.role_label(self.locale, v)
            self.jinja_env.filters["kind_label"] = lambda v: email_i18n.share_kind_label(
                self.locale, v
            )
            if self.hosted_locale:
                self.jinja_env.filters["hosted_link_target"] = self._hosted_link_target
        else:
            logger.warning(f"Email template directory not found: {TEMPLATE_DIR}")
            self.jinja_env = None

    def _hosted_link_target(self, url: str) -> str:
        """Validate the public origin before inserting a URL after a literal HTTPS scheme."""
        if not url.startswith(f"{self.control_plane_url}/"):
            raise ValueError("Email link must use the hosted control-plane HTTPS origin")
        return url.removeprefix("https://")

    def _get_base_context(self, db: Session | None = None) -> dict:
        """Get base context for all email templates."""
        ctx = {
            "server_name": "Team Relay" if self.hosted_locale else self.server_name,
            "base_url": self.relay_http_url,
            "account_url": f"{self.control_plane_url}/account/",
            "logo_url": email_i18n.HOSTED_LOGOS.get(self.hosted_locale),
            "timestamp": email_i18n.format_datetime(
                self.locale, datetime.now(timezone.utc), seconds=True
            ),
            "locale": self.locale,
            "year": datetime.now().year,
        }
        # Include branding from instance settings if DB available
        if db is not None and not self.hosted_locale:
            try:
                branding = get_branding(db)
                ctx["branding"] = branding
                # Override server_name with branding name if set
                if branding.get("name"):
                    ctx["server_name"] = branding["name"]
            except Exception:
                pass
        return ctx

    def render_template(
        self, template_name: str, context: dict, db: Session | None = None
    ) -> tuple[str | None, str | None]:
        """Render email template.

        Args:
            template_name: Template name without extension
            context: Template context variables
            db: Optional database session for branding lookup

        Returns:
            Tuple of (html_content, text_content)
        """
        if not self.jinja_env:
            return None, None

        full_context = {**self._get_base_context(db), **context}
        html_content = None
        text_content = None

        try:
            html_template = self.jinja_env.get_template(f"{template_name}.html")
            html_content = html_template.render(**full_context)
        except Exception as e:
            logger.warning(
                "Failed to render HTML email template", extra={"error_type": type(e).__name__}
            )

        try:
            text_template = self.jinja_env.get_template(f"{template_name}.txt")
            text_content = text_template.render(**full_context)
        except Exception as e:
            logger.warning(
                "Failed to render text email template", extra={"error_type": type(e).__name__}
            )

        if self.hosted_locale and not (html_content and text_content):
            return None, None
        return html_content, text_content

    def _matches_hosted_brand(self, html_body: str | None) -> bool:
        if not self.hosted_locale:
            return True
        logo = email_i18n.HOSTED_LOGOS[self.hosted_locale]
        return bool(
            html_body
            and html_body.startswith(f'<!DOCTYPE html>\n<html lang="{self.locale}">')
            and f'src="{logo}"' in html_body
        )

    def _create_mime_message(
        self, to_email: str, subject: str, text_body: str, html_body: str | None = None
    ) -> MIMEMultipart:
        """Create MIME message with both text and HTML parts.

        Args:
            to_email: Recipient email address
            subject: Email subject
            text_body: Plain text body
            html_body: Optional HTML body

        Returns:
            MIMEMultipart message
        """
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = self.from_email
        msg["To"] = to_email

        if self.reply_to:
            msg["Reply-To"] = self.reply_to

        # Attach plain text version
        msg.attach(MIMEText(text_body, "plain", "utf-8"))

        # Attach HTML version if available
        if html_body:
            msg.attach(MIMEText(html_body, "html", "utf-8"))

        return msg

    def _send_smtp(self, msg: MIMEMultipart) -> bool:
        """Send email via SMTP.

        Args:
            msg: MIME message to send

        Returns:
            True if sent successfully
        """
        if not self.smtp_host:
            logger.warning("SMTP host not configured, cannot send email")
            return False

        try:
            if self.smtp_use_tls:
                server = smtplib.SMTP(self.smtp_host, self.smtp_port)
                server.starttls()
            else:
                server = smtplib.SMTP(self.smtp_host, self.smtp_port)

            if self.smtp_user and self.smtp_password:
                server.login(self.smtp_user, self.smtp_password)

            server.send_message(msg)
            server.quit()

            logger.info("Email sent successfully")
            return True

        except Exception as e:
            logger.error(
                "Failed to send email via SMTP",
                extra={"error_type": type(e).__name__},
            )
            return False

    async def send_email(
        self,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        email_type: str = "generic",
    ) -> bool:
        """Send email immediately.

        Args:
            to_email: Recipient email
            subject: Email subject
            text_body: Plain text body
            html_body: Optional HTML body
            email_type: Email category supplied by the caller

        Returns:
            True on successful delivery. False on suppression, disabled transport,
            or delivery failure.
        """
        if is_suppressed_test_email(to_email, self.extra_suppressed_email_patterns):
            return False

        if not self.email_enabled:
            logger.info("Email delivery disabled", extra={"email_enabled": False})
            return False

        if not self._matches_hosted_brand(html_body):
            logger.error("Hosted email is missing its branded template")
            return False

        msg = self._create_mime_message(to_email, subject, text_body, html_body)
        return self._send_smtp(msg)

    def queue_email(
        self,
        db: Session,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str,
        email_type: str,
        *,
        commit: bool = True,
    ) -> EmailQueue | None:
        """Queue email for async delivery.

        Args:
            db: Database session
            to_email: Recipient email
            subject: Email subject
            text_body: Plain text body
            html_body: HTML body
            email_type: Email type for tracking
            commit: Commit (and refresh) immediately. Set False to fold this
                insert into a caller-managed transaction — e.g. lifecycle_service
                (TR-18) commits the queued email and its idempotency-key row
                together, so a crash lands on neither side of that gap instead
                of leaving an email queued with no record that it was sent.

        Returns:
            Created EmailQueue instance, or None for a suppressed recipient.
            With commit=False, database-generated values are available after flush.
        """
        if is_suppressed_test_email(to_email, self.extra_suppressed_email_patterns):
            return None

        email = EmailQueue(
            to_email=to_email,
            subject=subject,
            body_text=text_body,
            body_html=html_body,
            email_type=email_type,
            status=EmailStatus.PENDING,
            next_retry_at=datetime.now(timezone.utc),
        )

        db.add(email)
        if commit:
            db.commit()
            db.refresh(email)

        logger.info(
            "Email queued",
            extra={"email_id": str(email.id), "committed": commit},
        )

        return email

    async def process_queued_email(self, db: Session, email: EmailQueue) -> bool:
        """Process a queued email.

        Args:
            db: Database session
            email: EmailQueue instance

        Returns:
            True if sent successfully
        """
        if is_suppressed_test_email(email.to_email, self.extra_suppressed_email_patterns):
            email.status = EmailStatus.FAILED
            email.error_message = "Suppressed test recipient; no SMTP attempt"
            email.next_retry_at = None
            email.claimed_at = None
            db.add(email)
            db.commit()
            return False

        if not self.email_enabled:
            # A disabled transport is not a delivery
            # outcome — it must not fabricate SENT (the row would then lie
            # forever about having reached the recipient) and must not burn
            # retry budget on an attempt that never touched SMTP. Release
            # the SENDING claim back to PENDING, untouched attempt_count,
            # so the next worker cycle — or the moment EMAIL_ENABLED flips
            # back on — picks it up for a real send.
            logger.info(
                "Email delivery disabled",
                extra={"email_enabled": False, "email_id": str(email.id)},
            )
            email.status = EmailStatus.PENDING
            email.claimed_at = None
            email.error_message = "Email delivery disabled (EMAIL_ENABLED=false); not sent"
            db.add(email)
            db.commit()
            return False

        if not self._matches_hosted_brand(email.body_html):
            # Legacy queue entries store rendered bodies; there is no template
            # context to safely recover their language, links or event details.
            email.status = EmailStatus.FAILED
            email.claimed_at = None
            email.next_retry_at = None
            email.error_message = "Email body does not match the hosted brand; regenerate to send"
            db.add(email)
            db.commit()
            logger.warning(
                "Held queued email with obsolete branding",
                extra={"email_id": str(email.id), "locale": self.locale},
            )
            return False

        email.attempt_count += 1

        msg = self._create_mime_message(
            email.to_email, email.subject, email.body_text, email.body_html
        )

        success = self._send_smtp(msg)

        if success:
            email.status = EmailStatus.SENT
            email.sent_at = datetime.now(timezone.utc)
            email.next_retry_at = None
            email.claimed_at = None
        else:
            if email.attempt_count >= MAX_EMAIL_RETRIES:
                email.status = EmailStatus.FAILED
                email.error_message = "Max retries exceeded"
                email.next_retry_at = None
                email.claimed_at = None
                logger.warning(
                    "Email max retries exceeded",
                    extra={"email_id": str(email.id), "attempts": email.attempt_count},
                )
            else:
                # TR-11: back to PENDING (it was flipped to SENDING at claim
                # time by claim_pending_emails, not here) so the next claim
                # cycle picks it up again at next_retry_at.
                email.status = EmailStatus.PENDING
                email.claimed_at = None
                retry_interval = EMAIL_RETRY_INTERVALS[email.attempt_count - 1]
                email.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=retry_interval)
                email.error_message = "SMTP delivery failed, scheduled for retry"
                logger.info(
                    "Email scheduled for retry",
                    extra={
                        "email_id": str(email.id),
                        "attempt": email.attempt_count,
                        "retry_in": retry_interval,
                    },
                )

        db.add(email)
        db.commit()

        return success

    def claim_pending_emails(self, db: Session, limit: int = 100) -> list[EmailQueue]:
        """Atomically claim up to `limit` pending emails for processing.

        TR-11 (#8a509876): root cause of the 08-09.07 duplicate-email
        incident — two worker instances (split-brain) both read the same
        PENDING rows and both sent, since nothing marked a row as "claimed"
        before delivery. `SELECT ... FOR UPDATE SKIP LOCKED` means two
        workers racing the same poll cycle can never claim the same row —
        one gets it, the other silently skips past the locked row instead
        of blocking or double-claiming. Claimed rows are flipped to SENDING
        and committed in THIS transaction, before any SMTP attempt — so a
        SIGKILL between claim and send leaves the row safely stuck in
        SENDING (never actually sent), not back in PENDING where the next
        poll would blindly resend it.

        Also reclaims rows stuck in SENDING past EMAIL_CLAIM_LEASE_SECONDS —
        the recovery path for a worker that claimed a row and then died
        before process_queued_email could mark it SENT/FAILED/retry-PENDING.

        Args:
            db: Database session
            limit: Maximum number of emails to claim

        Returns:
            List of claimed EmailQueue instances (status now SENDING)
        """
        now = datetime.now(timezone.utc)
        lease_cutoff = now - timedelta(seconds=EMAIL_CLAIM_LEASE_SECONDS)

        stmt = (
            select(EmailQueue)
            .where(
                or_(
                    and_(
                        EmailQueue.status == EmailStatus.PENDING,
                        EmailQueue.next_retry_at <= now,
                    ),
                    and_(
                        EmailQueue.status == EmailStatus.SENDING,
                        EmailQueue.claimed_at <= lease_cutoff,
                    ),
                )
            )
            .order_by(EmailQueue.next_retry_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )

        claimed = list(db.execute(stmt).scalars().all())
        for email in claimed:
            email.status = EmailStatus.SENDING
            email.claimed_at = now
            db.add(email)
        db.commit()

        return claimed

    def get_email(self, db: Session, email_id: uuid.UUID) -> EmailQueue | None:
        """Get a single queued/sent/failed email by id.

        Args:
            db: Database session
            email_id: EmailQueue id

        Returns:
            EmailQueue instance, or None if not found
        """
        return db.execute(select(EmailQueue).where(EmailQueue.id == email_id)).scalar_one_or_none()

    def list_emails(
        self,
        db: Session,
        status_filter: EmailStatus | None = None,
        email_type: str | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> list[EmailQueue]:
        """List queued emails with optional filters (admin visibility — TR-35).

        Args:
            db: Database session
            status_filter: Filter by status
            email_type: Filter by email type
            skip: Number of records to skip
            limit: Maximum number of records to return

        Returns:
            List of EmailQueue instances, most recent first
        """
        stmt = select(EmailQueue)

        if status_filter:
            stmt = stmt.where(EmailQueue.status == status_filter)
        if email_type:
            stmt = stmt.where(EmailQueue.email_type == email_type)

        stmt = stmt.order_by(EmailQueue.created_at.desc()).offset(skip).limit(limit)

        return list(db.execute(stmt).scalars().all())

    def requeue_email(self, db: Session, email: EmailQueue) -> EmailQueue:
        """Manually requeue a FAILED email for another delivery attempt (TR-35).

        The router does its own `status == FAILED` check first so it can
        return a clean 409 — this is a hard backstop, not just documentation:
        resetting a still-retrying PENDING or already-SENT email's budget
        would let the worker silently re-send it (e.g. a duplicate
        security-alert or invite to a real user).

        Args:
            db: Database session
            email: EmailQueue instance to requeue

        Returns:
            The updated EmailQueue instance

        Raises:
            ValueError: If `email.status` is not FAILED.
        """
        if email.status != EmailStatus.FAILED:
            raise ValueError(
                f"Cannot requeue email {email.id} in status {email.status.value!r} "
                "— only FAILED emails may be requeued"
            )

        email.status = EmailStatus.PENDING
        email.attempt_count = 0
        email.error_message = None
        email.next_retry_at = datetime.now(timezone.utc)
        db.add(email)
        db.commit()
        db.refresh(email)

        logger.info("Email manually requeued", extra={"email_id": str(email.id)})

        return email

    def get_user_email_preferences(
        self, db: Session, user_id: uuid.UUID
    ) -> UserEmailPreferences | None:
        """Get user's email preferences.

        Args:
            db: Database session
            user_id: User ID

        Returns:
            UserEmailPreferences or None
        """
        return db.execute(
            select(UserEmailPreferences).where(UserEmailPreferences.user_id == user_id)
        ).scalar_one_or_none()

    def get_or_create_preferences(self, db: Session, user_id: uuid.UUID) -> UserEmailPreferences:
        """Get or create user's email preferences with defaults.

        Args:
            db: Database session
            user_id: User ID

        Returns:
            UserEmailPreferences instance
        """
        prefs = self.get_user_email_preferences(db, user_id)

        if not prefs:
            prefs = UserEmailPreferences(user_id=user_id)
            db.add(prefs)
            db.commit()
            db.refresh(prefs)

        return prefs

    def should_send_email(
        self,
        db: Session,
        user_id: uuid.UUID,
        email_type: str,
    ) -> bool:
        """Check if email should be sent based on user preferences.

        Security alerts are always sent regardless of preferences.

        Args:
            db: Database session
            user_id: User ID
            email_type: Email type

        Returns:
            True if email should be sent
        """
        # Security alerts always sent
        if email_type in (
            EMAIL_TYPE_SECURITY_NEW_SESSION,
            EMAIL_TYPE_SECURITY_PASSWORD_CHANGED,
            EMAIL_TYPE_PASSWORD_RESET,
            EMAIL_TYPE_EMAIL_VERIFICATION,
        ):
            return True

        prefs = self.get_user_email_preferences(db, user_id)

        # Default to True if no preferences set
        if not prefs:
            return True

        # Map email types to preference fields
        if email_type in (EMAIL_TYPE_INVITE_NOTIFICATION, EMAIL_TYPE_INVITE_ACCEPTED):
            return prefs.invite_notifications

        if email_type in (EMAIL_TYPE_SHARE_DELETED,):
            return prefs.share_update_notifications

        if email_type in (EMAIL_TYPE_MEMBER_ADDED,):
            return prefs.member_notifications

        return True

    # High-level email methods

    async def send_invite_notification(
        self,
        db: Session,
        to_email: str,
        inviter_email: str,
        share_path: str,
        share_kind: str,
        role: str,
        invite_url: str,
        expires_at: datetime | None = None,
    ) -> bool:
        """Send invite notification email.

        Args:
            db: Database session
            to_email: Recipient email
            inviter_email: Who sent the invite
            share_path: Path of the share
            share_kind: Type of share (doc/folder)
            role: Role being granted
            invite_url: URL to accept invite
            expires_at: Optional expiration datetime

        Returns:
            True if queued successfully
        """
        subject = email_i18n.subject(self.locale, "invite_notification", share_path=share_path)

        html_body, text_body = self.render_template(
            "invite-notification",
            {
                "inviter_email": inviter_email,
                "share_path": share_path,
                "share_kind": share_kind,
                "role": role,
                "invite_url": invite_url,
                "expires_at": (
                    email_i18n.format_datetime(self.locale, expires_at) if expires_at else None
                ),
                "recipient_email": to_email,
            },
            db=db,
        )

        if not text_body:
            text_body = (
                f"{inviter_email} has invited you to collaborate on {share_path}.\n\n"
                f"Role: {role}\n"
                f"Accept invite: {invite_url}\n"
            )
            if expires_at:
                text_body += (
                    f"\nThis invite expires on {expires_at.strftime('%Y-%m-%d %H:%M UTC')}."
                )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_INVITE_NOTIFICATION,
        )
        return True

    async def send_invite_accepted(
        self,
        db: Session,
        owner_email: str,
        owner_user_id: uuid.UUID,
        new_member_email: str,
        share_path: str,
        role: str,
    ) -> bool:
        """Send notification to owner when invite is accepted.

        Args:
            db: Database session
            owner_email: Share owner's email
            owner_user_id: Share owner's user ID
            new_member_email: Email of user who accepted
            share_path: Path of the share
            role: Role granted

        Returns:
            True if queued successfully
        """
        if not self.should_send_email(db, owner_user_id, EMAIL_TYPE_INVITE_ACCEPTED):
            return False

        subject = email_i18n.subject(
            self.locale,
            "invite_accepted",
            new_member_email=new_member_email,
            share_path=share_path,
        )

        html_body, text_body = self.render_template(
            "invite-accepted",
            {
                "new_member_email": new_member_email,
                "share_path": share_path,
                "role": role,
                "recipient_email": owner_email,
            },
        )

        if not text_body:
            text_body = (
                f"{new_member_email} has accepted your invite and joined {share_path} as {role}."
            )

        self.queue_email(
            db,
            owner_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_INVITE_ACCEPTED,
        )
        return True

    async def send_member_added(
        self,
        db: Session,
        member_email: str,
        member_user_id: uuid.UUID,
        adder_email: str,
        share_path: str,
        role: str,
    ) -> bool:
        """Send notification when user is added as member.

        Args:
            db: Database session
            member_email: New member's email
            member_user_id: New member's user ID
            adder_email: Who added them
            share_path: Path of the share
            role: Role granted

        Returns:
            True if queued successfully
        """
        if not self.should_send_email(db, member_user_id, EMAIL_TYPE_MEMBER_ADDED):
            return False

        subject = email_i18n.subject(self.locale, "member_added", share_path=share_path)

        html_body, text_body = self.render_template(
            "member-added",
            {
                "adder_email": adder_email,
                "share_path": share_path,
                "role": role,
                "recipient_email": member_email,
            },
        )

        if not text_body:
            text_body = f"{adder_email} has added you to {share_path} as {role}."

        self.queue_email(
            db,
            member_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_MEMBER_ADDED,
        )
        return True

    async def send_share_deleted(
        self,
        db: Session,
        member_email: str,
        member_user_id: uuid.UUID,
        share_path: str,
        share_kind: str,
    ) -> bool:
        """Send notification when share is deleted.

        Args:
            db: Database session
            member_email: Member's email
            member_user_id: Member's user ID
            share_path: Path of deleted share
            share_kind: Type of share

        Returns:
            True if queued successfully
        """
        if not self.should_send_email(db, member_user_id, EMAIL_TYPE_SHARE_DELETED):
            return False

        subject = email_i18n.subject(self.locale, "share_deleted", share_path=share_path)

        html_body, text_body = self.render_template(
            "share-deleted",
            {
                "share_path": share_path,
                "share_kind": share_kind,
                "recipient_email": member_email,
            },
        )

        if not text_body:
            text_body = (
                f"The {share_kind} '{share_path}' has been deleted and is no longer accessible."
            )

        self.queue_email(
            db,
            member_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_SHARE_DELETED,
        )
        return True

    async def send_password_reset(self, to_email: str, reset_url: str) -> bool:
        """Send password reset email.

        Args:
            to_email: Recipient email address
            reset_url: Password reset URL with token

        Returns:
            True if email sent successfully
        """
        subject = email_i18n.subject(self.locale, "password_reset")

        html_body, text_body = self.render_template(
            "password-reset",
            {"reset_url": reset_url, "recipient_email": to_email},
        )

        if not text_body:
            text_body = (
                f"You requested a password reset.\n\n"
                f"Click the link below to reset your password:\n{reset_url}\n\n"
                f"If you didn't request this, you can safely ignore this email."
            )

        return await self.send_email(
            to_email, subject, text_body, html_body, EMAIL_TYPE_PASSWORD_RESET
        )

    async def send_verification_email(self, to_email: str, verification_url: str) -> bool:
        """Send email verification email.

        Args:
            to_email: Recipient email address
            verification_url: Email verification URL with token

        Returns:
            True if email sent successfully
        """
        subject = email_i18n.subject(self.locale, "email_verification")

        html_body, text_body = self.render_template(
            "email-verification",
            {"verification_url": verification_url, "recipient_email": to_email},
        )

        if not text_body:
            text_body = (
                f"Please verify your email address by clicking the link below:\n\n"
                f"{verification_url}\n\n"
                f"If you didn't create an account, you can safely ignore this email."
            )

        return await self.send_email(
            to_email, subject, text_body, html_body, EMAIL_TYPE_EMAIL_VERIFICATION
        )

    async def send_security_new_session(
        self,
        db: Session,
        to_email: str,
        user_id: uuid.UUID,
        device_name: str | None,
        ip_address: str | None,
        user_agent: str | None,
    ) -> bool:
        """Send security alert for new session.

        Args:
            db: Database session
            to_email: User's email
            user_id: User's ID
            device_name: Device name
            ip_address: IP address
            user_agent: User agent string

        Returns:
            True if queued successfully
        """
        subject = email_i18n.subject(self.locale, "security_new_session")
        unknown = "Неизвестно" if self.hosted_locale == "ru" else "Unknown"
        unknown_device = (
            "Неизвестное устройство" if self.hosted_locale == "ru" else "Unknown device"
        )

        html_body, text_body = self.render_template(
            "security-new-session",
            {
                # X-Device-Name is optional and no client we ship (curl, our own
                # web UI, the Obsidian plugin) sends it — falling back to a fixed
                # "Unknown device" string threw away the one signal we always do
                # have, the User-Agent, and made every real alert say "Unknown"
                # (TR follow-up to #228403f8). "curl/8.5.0" / "obsidian/1.6.7" is
                # more honest than a fixed placeholder even unparsed.
                "device_name": device_name or user_agent or unknown_device,
                "ip_address": ip_address or unknown,
                "user_agent": user_agent or unknown,
                "recipient_email": to_email,
            },
        )

        if not text_body:
            text_body = (
                f"A new login was detected on your account.\n\n"
                f"Device: {device_name or user_agent or 'Unknown'}\n"
                f"IP Address: {ip_address or 'Unknown'}\n"
                f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                f"If this wasn't you, please change your password immediately."
            )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_SECURITY_NEW_SESSION,
        )
        return True

    async def send_security_password_changed(
        self,
        db: Session,
        to_email: str,
        user_id: uuid.UUID,
        changed_by_admin: bool = False,
    ) -> bool:
        """Send security alert for password change.

        Args:
            db: Database session
            to_email: User's email
            user_id: User's ID
            changed_by_admin: Whether change was made by admin

        Returns:
            True if queued successfully
        """
        subject = email_i18n.subject(self.locale, "security_password_changed")

        html_body, text_body = self.render_template(
            "security-password-changed",
            {
                "changed_by_admin": changed_by_admin,
                "recipient_email": to_email,
            },
        )

        if not text_body:
            initiator = "an administrator" if changed_by_admin else "you"
            text_body = (
                f"Your password was changed by {initiator}.\n\n"
                f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                f"If you didn't make this change, please contact support immediately."
            )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_SECURITY_PASSWORD_CHANGED,
        )
        return True

    async def send_billing_cancellation_deletion_scheduled(
        self,
        db: Session,
        to_email: str,
        deletion_date: datetime,
        retention_days: int,
    ) -> bool:
        """Notify a user their share data will be deleted N days after cancellation
        (offer §13.3). Always sent — not gated by email preferences, same as the
        other billing/security notices: this is a legal notice, not a nudge.
        """
        formatted_date = email_i18n.format_date(self.locale, deletion_date)
        subject = email_i18n.subject(
            self.locale,
            "billing_cancellation_deletion_scheduled",
            deletion_date=formatted_date,
        )

        html_body, text_body = self.render_template(
            "billing-cancellation-deletion-scheduled",
            {
                "deletion_date": formatted_date,
                "retention_days": retention_days,
                "recipient_email": to_email,
            },
            db=db,
        )

        if not text_body:
            text_body = (
                f"Your subscription was cancelled. Your shares will be permanently "
                f"deleted on {formatted_date} ({retention_days} days "
                f"after cancellation) unless you resubscribe before then."
            )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_BILLING_CANCELLATION_DELETION_SCHEDULED,
        )
        return True

    async def send_billing_cancellation_deletion_executed(
        self,
        db: Session,
        to_email: str,
    ) -> bool:
        """Confirm to a user that their share data has been deleted (offer §13.3)."""
        subject = email_i18n.subject(self.locale, "billing_cancellation_deletion_executed")

        html_body, text_body = self.render_template(
            "billing-cancellation-deletion-executed",
            {"recipient_email": to_email},
            db=db,
        )

        if not text_body:
            text_body = (
                "The retention period after your subscription cancellation has ended "
                "and your shares have now been permanently deleted."
            )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_BILLING_CANCELLATION_DELETION_EXECUTED,
        )
        return True

    async def send_billing_payment_failed(
        self,
        db: Session,
        to_email: str,
    ) -> bool:
        """Warn a user that a subscription charge failed (offer §6.5)."""
        subject = email_i18n.subject(self.locale, "billing_payment_failed")

        html_body, text_body = self.render_template(
            "billing-payment-failed",
            {"recipient_email": to_email},
            db=db,
        )

        if not text_body:
            text_body = (
                "The most recent charge for your subscription did not go through. "
                "Please update your payment method to keep your subscription active."
            )

        self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body or text_body,
            EMAIL_TYPE_BILLING_PAYMENT_FAILED,
        )
        return True

    def queue_billing_renewal_notice(
        self, db: Session, to_email: str, renewal_date: date, amount_minor: int
    ) -> EmailQueue | None:
        """Queue a Team Relay RU renewal notice in the webhook transaction."""
        subject = email_i18n.SUBJECTS["ru"].get(EMAIL_TYPE_BILLING_RENEWAL_UPCOMING)
        if not self.email_enabled or self.locale != "ru" or not subject:
            return None

        rubles, kopecks = divmod(amount_minor, 100)
        amount = f"{rubles},{kopecks:02d}" if kopecks else str(rubles)
        html_body, text_body = self.render_template(
            "billing-renewal-upcoming",
            {
                "renewal_date": renewal_date.strftime("%d.%m.%Y"),
                "amount": amount,
            },
            db=db,
        )
        if not text_body or not html_body or not self._matches_hosted_brand(html_body):
            return None

        return self.queue_email(
            db,
            to_email,
            subject,
            text_body,
            html_body,
            EMAIL_TYPE_BILLING_RENEWAL_UPCOMING,
            commit=False,
        )


# Singleton instance
_email_service: EmailService | None = None


def get_email_service() -> EmailService:
    """Get or create email service singleton."""
    global _email_service
    if _email_service is None:
        _email_service = EmailService()
    return _email_service
