from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import Enum as PgEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):  # type: ignore[too-many-ancestors]
    pass


class ContactSubmission(Base):
    __tablename__ = "contact_submissions"

    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    payload: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class ShareKind(str, Enum):
    DOC = "doc"
    FOLDER = "folder"


class ShareVisibility(str, Enum):
    PRIVATE = "private"
    PUBLIC = "public"
    PROTECTED = "protected"


class ShareMemberRole(str, Enum):
    VIEWER = "viewer"
    EDITOR = "editor"


class AuditAction(str, Enum):
    USER_CREATED = "user_created"
    USER_UPDATED = "user_updated"
    USER_DELETED = "user_deleted"
    USER_LOGIN = "user_login"
    USER_LOGOUT = "user_logout"
    SHARE_CREATED = "share_created"
    SHARE_UPDATED = "share_updated"
    SHARE_DELETED = "share_deleted"
    SHARE_MEMBER_ADDED = "share_member_added"
    SHARE_MEMBER_UPDATED = "share_member_updated"
    SHARE_MEMBER_REMOVED = "share_member_removed"
    TOKEN_ISSUED = "token_issued"
    INVITE_CREATED = "invite_created"
    INVITE_REVOKED = "invite_revoked"
    INVITE_REDEEMED = "invite_redeemed"
    SESSION_CREATED = "session_created"
    SESSION_REVOKED = "session_revoked"
    TOKEN_REFRESHED = "token_refreshed"
    OAUTH_LOGIN = "oauth_login"
    OAUTH_ACCOUNT_LINKED = "oauth_account_linked"
    OAUTH_ACCOUNT_UNLINKED = "oauth_account_unlinked"
    OAUTH_ACCOUNT_LINK_DENIED = "oauth_account_link_denied"
    PASSWORD_RESET_REQUESTED = "password_reset_requested"
    PASSWORD_RESET_COMPLETED = "password_reset_completed"
    EMAIL_VERIFICATION_SENT = "email_verification_sent"
    EMAIL_VERIFIED = "email_verified"
    TOTP_ENABLED = "totp_enabled"
    TOTP_DISABLED = "totp_disabled"
    TOTP_BACKUP_USED = "totp_backup_used"
    # Billing (enterprise edition) — values match the auditaction Postgres enum
    # labels already live on prod from the 2026-02 billing pilot; see the
    # 202607250001 reconciliation migration.
    BILLING_SUBSCRIPTION_CREATED = "billing_subscription_created"
    BILLING_SUBSCRIPTION_UPDATED = "billing_subscription_updated"
    BILLING_SUBSCRIPTION_CANCELLED = "billing_subscription_cancelled"
    BILLING_SUBSCRIPTION_ACTIVATED = "billing_subscription_activated"
    BILLING_PAYMENT_FAILED = "billing_payment_failed"


class OAuthProviderType(str, Enum):
    OIDC = "oidc"
    OAUTH2 = "oauth2"


class WebhookDeliveryStatus(str, Enum):
    PENDING = "pending"
    # TR-11 (#8a509876): in-flight/claimed by a worker, set atomically with
    # the SELECT ... FOR UPDATE SKIP LOCKED claim, before the HTTP attempt.
    SENDING = "sending"
    SUCCESS = "success"
    FAILED = "failed"
    MAX_RETRIES_EXCEEDED = "max_retries_exceeded"


class EmailStatus(str, Enum):
    PENDING = "pending"
    # TR-11 (#8a509876): in-flight/claimed by a worker, set atomically with
    # the SELECT ... FOR UPDATE SKIP LOCKED claim, before the SMTP attempt.
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    email_verified: Mapped[bool] = mapped_column(default=False, nullable=False)
    utm_campaign: Mapped[str | None] = mapped_column(String(64), nullable=True)
    utm_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    utm_medium: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Keep the original attribution even if the inviting share is deleted.
    invited_by_share_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    signup_invite_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    sra_answer: Mapped[str | None] = mapped_column(String(32), nullable=True)
    totp_secret_encrypted: Mapped[str | None] = mapped_column(String(255), nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(default=False, nullable=False)
    backup_codes_encrypted: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # Casdoor subject ID — already live on prod (2026-02 pilot, raw-SQL-only
    # consumers in oauth_service.py/listmonk_service.py predate this ORM field).
    casdoor_id: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True, index=True
    )
    # Billing (enterprise edition) — Billing Service subscription ID.
    billing_subscription_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    shares_owned: Mapped[list["Share"]] = relationship(
        back_populates="owner",
        cascade="all, delete-orphan",
    )
    memberships: Mapped[list["ShareMember"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    oauth_accounts: Mapped[list["UserOAuthAccount"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    webhooks: Mapped[list["Webhook"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    email_preferences: Mapped["UserEmailPreferences | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    lifecycle_states: Mapped[list["LifecycleState"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class BillingEntitlementSnapshot(Base):
    __tablename__ = "billing_entitlement_snapshots"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    service_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    billing_subscription_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    free_invalidated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class SaaSTelemetryState(Base):
    __tablename__ = "saas_telemetry_state"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    scope: Mapped[str] = mapped_column(String(36), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)


class SaaSTelemetryOutbox(Base):
    __tablename__ = "saas_telemetry_outbox"
    __table_args__ = (
        UniqueConstraint("user_id", "sync_day", name="uq_saas_telemetry_outbox_sync_day"),
        Index("ix_saas_telemetry_outbox_user_order", "user_id", "id"),
        Index("ix_saas_telemetry_outbox_due", "next_attempt_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), default=uuid.uuid4, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    arguments: Mapped[list] = mapped_column(JSON, nullable=False)
    context: Mapped[dict] = mapped_column(JSON, nullable=False)
    sync_day: Mapped[str | None] = mapped_column(String(10), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Share(Base, TimestampMixin):
    __tablename__ = "shares"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[ShareKind] = mapped_column(
        PgEnum(ShareKind, name="sharekind", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    path: Mapped[str] = mapped_column(String(512), nullable=False)
    # Optional vault identity (GH #265): a stable per-vault id sent by the
    # plugin so one owner can hold a whole-vault (path="") share per vault.
    # NULL = legacy share created without a vault (old plugins).
    vault_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    vault_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    visibility: Mapped[ShareVisibility] = mapped_column(
        PgEnum(
            ShareVisibility, name="sharevisibility", values_callable=lambda x: [e.value for e in x]
        ),
        nullable=False,
    )
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Web publishing fields
    web_published: Mapped[bool] = mapped_column(default=False, nullable=False)
    web_slug: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    web_noindex: Mapped[bool] = mapped_column(default=True, nullable=False)
    web_sync_mode: Mapped[str] = mapped_column(String(10), default="manual", nullable=False)
    web_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    web_content_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Use JSONB for PostgreSQL (supports DISTINCT), JSON for SQLite (tests)
    web_folder_items: Mapped[list | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    # DEAD FIELD (#4b06df47): was meant to hold the y-sweet document ID for a
    # web-publish live-view feature. The reader was removed in #edfd1dd3 (never
    # worked — wrong token format, plus 3 further downstream defects) and the
    # writer (plugin, schemas, API response) was removed in this task. Left
    # nullable + unpopulated rather than dropped — an expand/contract removal
    # is its own decision (§1b) and this column carries no data to lose.
    web_doc_id: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # Partial index (not a full one — most shares never publish to the web,
    # so indexing only the non-null slugs keeps it small for the public
    # web-publish routing lookup, which is a hot path: app/api/routers/web.py
    # filters on web_slug on every request). A bare `index=True` on the
    # column above can't express the `WHERE web_slug IS NOT NULL` clause —
    # uniqueness itself is separately enforced by `unique=True` above, which
    # already backs the column with its own (non-partial) unique index.
    __table_args__ = (
        Index(
            "idx_shares_web_slug",
            "web_slug",
            postgresql_where=text("web_slug IS NOT NULL"),
        ),
    )

    owner: Mapped["User"] = relationship(back_populates="shares_owned")
    members: Mapped[list["ShareMember"]] = relationship(
        back_populates="share",
        cascade="all, delete-orphan",
    )
    invites: Mapped[list["ShareInvite"]] = relationship(
        back_populates="share",
        cascade="all, delete-orphan",
    )
    agent_keys: Mapped[list["ShareAgentKey"]] = relationship(
        back_populates="share",
        cascade="all, delete-orphan",
    )


class ShareMember(Base, TimestampMixin):
    __tablename__ = "share_members"
    __table_args__ = (UniqueConstraint("share_id", "user_id", name="uq_share_member"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    share_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("shares.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[ShareMemberRole] = mapped_column(
        PgEnum(
            ShareMemberRole, name="sharememberrole", values_callable=lambda x: [e.value for e in x]
        ),
        nullable=False,
        default=ShareMemberRole.VIEWER,
    )

    share: Mapped["Share"] = relationship(back_populates="members")
    user: Mapped["User"] = relationship(back_populates="memberships")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )
    action: Mapped[AuditAction] = mapped_column(
        PgEnum(AuditAction, name="auditaction", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        index=True,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    target_share_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("shares.id", ondelete="SET NULL"),
        nullable=True,
    )
    details: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)


class ShareInvite(Base, TimestampMixin):
    __tablename__ = "share_invites"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    share_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("shares.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[ShareMemberRole] = mapped_column(
        PgEnum(
            ShareMemberRole, name="sharememberrole", values_callable=lambda x: [e.value for e in x]
        ),
        nullable=False,
        default=ShareMemberRole.VIEWER,
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    max_uses: Mapped[int | None] = mapped_column(nullable=True)
    use_count: Mapped[int] = mapped_column(default=0, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)

    share: Mapped["Share"] = relationship(back_populates="invites")
    creator: Mapped["User"] = relationship()


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    refresh_token_hash: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )
    device_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    last_activity: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship(back_populates="sessions")


class OAuthProvider(Base, TimestampMixin):
    __tablename__ = "oauth_providers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    provider_type: Mapped[OAuthProviderType] = mapped_column(
        PgEnum(
            OAuthProviderType,
            name="oauthprovidertype",
            values_callable=lambda x: [e.value for e in x],
        ),
        nullable=False,
        default=OAuthProviderType.OIDC,
    )
    issuer_url: Mapped[str] = mapped_column(String(500), nullable=False)
    client_id: Mapped[str] = mapped_column(String(255), nullable=False)
    client_secret_encrypted: Mapped[str] = mapped_column(String(500), nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    auto_register: Mapped[bool] = mapped_column(default=True, nullable=False)

    user_accounts: Mapped[list["UserOAuthAccount"]] = relationship(
        back_populates="provider",
        cascade="all, delete-orphan",
    )


class UserOAuthAccount(Base, TimestampMixin):
    __tablename__ = "user_oauth_accounts"
    __table_args__ = (UniqueConstraint("provider_id", "provider_user_id", name="uq_provider_user"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("oauth_providers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    picture_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Explicit recovery adds a sign-in method, not a new source of privileges.
    profile_sync_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )

    user: Mapped["User"] = relationship(back_populates="oauth_accounts")
    provider: Mapped["OAuthProvider"] = relationship(back_populates="user_accounts")


class OAuthSignupState(Base):
    """Short-lived server state for OAuth redirects carrying signup attribution."""

    __tablename__ = "oauth_signup_states"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_name: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class OAuthLinkAttempt(Base):
    """One-use, session-bound proof for explicitly adding an OIDC identity."""

    __tablename__ = "oauth_link_attempts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oauth_providers.id", ondelete="CASCADE"), nullable=False
    )
    provider_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    session_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(64), nullable=False)
    verifier_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    redirect_uri: Mapped[str] = mapped_column(String(1000), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship()


class EmailVerificationToken(Base):
    __tablename__ = "email_verification_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship()


class AdminLoginPendingToken(Base):
    """Second factor of the admin-ui login flow (TR-06, #fceefc4f).

    /admin-ui/login used to issue the full admin_token cookie on password
    alone, never checking totp_enabled — a completely separate code path
    from the JSON /auth/login, which does gate on it. This table holds the
    short-lived, single-use handle for "password verified, TOTP still
    required" state between the two admin-ui login steps, deliberately NOT
    a JWT: a JWT sharing the same signing scheme as admin_token risks being
    replayable as a real session token if any consuming code doesn't
    explicitly reject its purpose claim. A separate table with its own
    token_hash can't be confused with admin_token by construction.
    """

    __tablename__ = "admin_login_pending_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship()


class Webhook(Base, TimestampMixin):
    __tablename__ = "webhooks"

    # Partial index — webhook_service.get_active_webhooks() filters
    # `active == True` directly; a bare `index=True` on the column below
    # can't express the `WHERE active = true` clause that keeps this index
    # limited to the (typically much smaller) set of live webhooks.
    __table_args__ = (
        Index(
            "idx_webhooks_active",
            "active",
            postgresql_where=text("active = true"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,  # NULL for admin/global webhooks
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret: Mapped[str] = mapped_column(String(64), nullable=False)
    events: Mapped[list] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False
    )  # Array of event types
    active: Mapped[bool] = mapped_column(default=True, nullable=False)
    failure_count: Mapped[int] = mapped_column(default=0, nullable=False)

    user: Mapped["User | None"] = relationship(back_populates="webhooks")
    deliveries: Mapped[list["WebhookDelivery"]] = relationship(
        back_populates="webhook",
        cascade="all, delete-orphan",
    )


class WebhookDelivery(Base, TimestampMixin):
    __tablename__ = "webhook_deliveries"

    # Partial index — the retry-scan query (webhook_service.py: WHERE
    # next_retry_at <= now ORDER BY next_retry_at, always alongside a
    # status='pending' filter) only ever looks at pending rows; a bare
    # `index=True` on next_retry_at below can't express the `WHERE status =
    # 'pending'` clause that keeps this index small as the table grows.
    __table_args__ = (
        Index(
            "idx_webhook_deliveries_next_retry",
            "next_retry_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    webhook_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("webhooks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False
    )
    status: Mapped[WebhookDeliveryStatus] = mapped_column(
        PgEnum(
            WebhookDeliveryStatus,
            name="webhookdeliverystatus",
            values_callable=lambda x: [e.value for e in x],
        ),
        nullable=False,
        default=WebhookDeliveryStatus.PENDING,
        # Filtered on directly by the row-claim worker query (TR-11,
        # claim_pending_deliveries: WHERE status IN (...) FOR UPDATE SKIP
        # LOCKED) — a real hot path, not incidental.
        index=True,
    )
    response_status_code: Mapped[int | None] = mapped_column(nullable=True)
    response_body: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    attempt_count: Mapped[int] = mapped_column(default=0, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # TR-11 (#8a509876): set when a worker claims this row (status -> SENDING).
    # A claim older than the lease timeout is treated as abandoned (worker
    # died mid-delivery) and becomes eligible for re-claim.
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    webhook: Mapped["Webhook"] = relationship(back_populates="deliveries")


class EmailQueue(Base):
    __tablename__ = "email_queue"

    # Partial index — the retry-scan query (email_service.py: WHERE
    # next_retry_at <= now ORDER BY next_retry_at, always alongside a
    # status='pending' filter) only ever looks at pending rows; a bare
    # `index=True` on next_retry_at below can't express the `WHERE status =
    # 'pending'` clause that keeps this index small as the table grows.
    __table_args__ = (
        Index(
            "idx_email_queue_next_retry",
            "next_retry_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    to_email: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body_text: Mapped[str] = mapped_column(String, nullable=False)
    body_html: Mapped[str] = mapped_column(String, nullable=False)
    email_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    status: Mapped[EmailStatus] = mapped_column(
        PgEnum(
            EmailStatus,
            name="emailstatus",
            values_callable=lambda x: [e.value for e in x],
        ),
        nullable=False,
        default=EmailStatus.PENDING,
        # Filtered on directly by the row-claim worker query (TR-11,
        # claim_pending_emails: WHERE status IN (...) FOR UPDATE SKIP
        # LOCKED) — a real hot path, not incidental.
        index=True,
    )
    attempt_count: Mapped[int] = mapped_column(default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(String, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # TR-11 (#8a509876): set when a worker claims this row (status -> SENDING).
    # A claim older than the lease timeout is treated as abandoned (worker
    # died mid-send) and becomes eligible for re-claim.
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class UserEmailPreferences(Base):
    __tablename__ = "user_email_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    invite_notifications: Mapped[bool] = mapped_column(default=True, nullable=False)
    share_update_notifications: Mapped[bool] = mapped_column(default=True, nullable=False)
    security_alerts: Mapped[bool] = mapped_column(default=True, nullable=False)
    member_notifications: Mapped[bool] = mapped_column(default=True, nullable=False)
    digest_emails: Mapped[bool] = mapped_column(default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    lifecycle_emails: Mapped[bool] = mapped_column(default=True, nullable=False)

    user: Mapped["User"] = relationship(back_populates="email_preferences")


class LifecycleState(Base):
    """Idempotency-keyed state tracker for the email lifecycle engine.

    One row per (user_id, trigger_key) pair. The worker upserts this table to
    advance state and prevent double-sending. The unique constraint on
    (user_id, trigger_key) is the primary idempotency guard.
    """

    __tablename__ = "lifecycle_state"
    __table_args__ = (
        UniqueConstraint("user_id", "trigger_key", name="uq_lifecycle_state_user_trigger"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trigger_key: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    suppressed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship(back_populates="lifecycle_states")


class InstanceSetting(Base):
    __tablename__ = "instance_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class ShareAgentKey(Base, TimestampMixin):
    __tablename__ = "share_agent_keys"

    # Partial index — looking up a share's currently-active (non-revoked)
    # keys is the real query shape (agent_keys.py, user_service.py,
    # share_service.py all filter share_id + revoked_at IS NULL together);
    # a bare `index=True` on share_id below can't express that WHERE clause.
    __table_args__ = (
        Index(
            "ix_share_agent_keys_share_id_active",
            "share_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    share_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("shares.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scopes: Mapped[str] = mapped_column(String(255), default="write", nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    share: Mapped["Share"] = relationship(back_populates="agent_keys")


class BillingWebhookEvent(Base):
    """Dedup record for processed Billing Service webhook events (enterprise edition)."""

    __tablename__ = "billing_webhook_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    b2b_application: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    renewal_notice_queued: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Keep the association and acknowledgement when email retention deletes the message.
    renewal_notice_email_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    renewal_notice_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class DeviceAuthSession(Base, TimestampMixin):
    """RFC 8628 Device Authorization Flow session.

    Stores only sha256(device_code) and an encrypted one-time payload of minted
    agent keys. The encrypted payload is wiped immediately upon first successful
    poll, denial, or expiration.
    """

    __tablename__ = "device_auth_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_code_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    user_code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False, index=True)
    client_name: Mapped[str] = mapped_column(String(128), nullable=False)
    device_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requested_scopes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    approved_payload_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    issued_key_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RelayDocBinding(Base):
    """doc_id -> owning share (GHSA-9q47-g5jx-w24v).

    The relay authorizes a token by doc_id alone, so the control-plane must
    never mint a token for a doc_id under a share other than the one that
    owns it. Rows are created on the first authorized issuance for a doc_id
    and never rewritten. No FK to shares on purpose: when a share is deleted
    its documents may survive on the relay, so the binding must outlive it and
    keep the doc_id unclaimable by any other share.
    """

    __tablename__ = "relay_doc_bindings"

    doc_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    share_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class SyncAssetTombstone(Base):
    """A path removed from a share's index by sync DELETE.

    Sync DELETE leaves object storage alone (removing a path-keyed object races
    a newer upload and cannot roll back with the index), so the public asset
    route needs to know a path was deleted even for objects written before
    they carried the sync tag. Written in the same transaction as the index
    removal; cleared when an untagged upload (web-publish, attachment)
    republishes the path. A path back in the index is served regardless.
    """

    __tablename__ = "sync_asset_tombstones"

    share_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("shares.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
