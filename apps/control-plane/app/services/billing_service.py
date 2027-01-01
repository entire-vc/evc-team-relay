"""Billing service — entitlement cache, limit enforcement, plan info."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, TypeVar

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.clients.billing_client import BillingClient, BillingServiceError
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import BILLING_CIRCUIT_OPEN_TOTAL, BILLING_REQUEST_DURATION_SECONDS
from app.db import models, session
from app.services import posthog_service
from app.services.billing_stub import (
    _format_entitlement_value,
    cancel_stub_subscription,
    create_stub_checkout,
    create_stub_portal_session,
    get_stub_entitlements,
    get_stub_plans,
)

logger = get_logger(__name__)

RECEIPT_EMAIL_REQUIRED = "receipt_email_required"
RECEIPT_EMAIL_INVALID = "receipt_email_invalid"
_RECEIPT_EMAIL_MAX_LENGTH = 320  # Billing's subscription request limit.

# In-memory entitlements cache: {casdoor_id: (data, timestamp)}
_entitlements_cache: dict[str, tuple[dict[str, Any], float]] = {}
_CACHE_TTL_SECONDS = 300  # 5 minutes

# Stale access is bounded across restarts. An unverified account gets a
# retryable error until Billing confirms its plan.
_SNAPSHOT_MAX_AGE = timedelta(hours=24)
_FREE_ENTITLEMENTS = {
    "relay": {
        "max_shares": 3,
        "max_members_per_share": 3,
        "max_web_published": 1,
        "allowed_web_visibility": ["public"],
        "max_storage_bytes": 524288000,
    },
    "relay-ru": {
        "max_shares": 1,
        "max_members_per_share": 5,
        "max_web_published": 1,
        "allowed_web_visibility": ["public"],
        "max_storage_bytes": 1073741824,
        "max_file_size_bytes": 26214400,
        "version_history_days": 7,
    },
}


class BillingEntitlementsUnavailable(BillingServiceError):
    def __init__(self) -> None:
        super().__init__("billing_unavailable", "Billing entitlements temporarily unavailable", 503)


# In-memory cache of the resolved free-tier product entitlements per
# service_id: {service_id: (entitlements | None, timestamp)}. See
# _get_catalog_free_entitlements() below.
_free_product_cache: dict[str, tuple[dict[str, Any] | None, float]] = {}
_FREE_PRODUCT_CACHE_TTL_SECONDS = 300  # 5 minutes, matches _CACHE_TTL_SECONDS

# Singleton billing client (lazy init)
_billing_client: BillingClient | None = None

# Read calls (entitlements, catalog) gate share PATCHes. Bound each one well
# under the client's 30 s read timeout, and after a failure stop calling
# Billing for a while so a slow or down service is not hit by every request
# (26.10 incident: 118 ConnectTimeouts inside PATCH /shares in a minute).
_BILLING_CALL_TIMEOUT_SECONDS = 3.0
_BILLING_CIRCUIT_OPEN_SECONDS = 30.0
_billing_circuit_open_until = 0.0

# One in-flight entitlements fetch per casdoor_id: concurrent cache misses
# share it instead of each calling Billing.
_entitlements_inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}

_T = TypeVar("_T")


def _open_billing_circuit() -> None:
    global _billing_circuit_open_until
    _billing_circuit_open_until = time.monotonic() + _BILLING_CIRCUIT_OPEN_SECONDS
    BILLING_CIRCUIT_OPEN_TOTAL.inc()


def reset_billing_circuit() -> None:
    """Close the circuit (tests, and an operator-driven retry)."""
    global _billing_circuit_open_until
    _billing_circuit_open_until = 0.0


async def _call_billing(operation: str, call: Callable[[], Awaitable[_T]]) -> _T:
    """Run a Billing read with a deadline, circuit breaker and duration metric.

    Raises BillingServiceError for timeouts, an open circuit and Billing's own
    errors, so callers keep a single fallback path.
    """
    if time.monotonic() < _billing_circuit_open_until:
        BILLING_REQUEST_DURATION_SECONDS.labels(operation, "circuit_open").observe(0)
        raise BillingServiceError("billing_unavailable", "Billing Service circuit open", 503)

    started = time.perf_counter()
    outcome = "error"
    try:
        result = await asyncio.wait_for(call(), timeout=_BILLING_CALL_TIMEOUT_SECONDS)
        outcome = "ok"
        return result
    except asyncio.TimeoutError as e:
        outcome = "timeout"
        _open_billing_circuit()
        raise BillingServiceError(
            "billing_unavailable",
            f"Billing Service did not answer within {_BILLING_CALL_TIMEOUT_SECONDS:g}s",
            503,
        ) from e
    except BillingServiceError as e:
        # 4xx means Billing is up and answered; only outages open the circuit.
        if e.status >= 500:
            _open_billing_circuit()
        raise
    finally:
        BILLING_REQUEST_DURATION_SECONDS.labels(operation, outcome).observe(
            time.perf_counter() - started
        )


def get_billing_identity(db: Session, user: models.User) -> str:
    """Resolve the identity string sent to Billing Service for a user.

    Priority: users.casdoor_id (rarely set — see models.py, a 02/2026
    billing-pilot rudiment no code path writes) -> the user's linked OAuth
    provider_user_id -> the internal user.id as a last resort for users with
    neither. find_user_by_billing_identity() below is the exact reverse of
    this, tried in the same order, so a webhook can always resolve back to
    the user whatever form this function used when the identity was sent.
    """
    if user.casdoor_id:
        return user.casdoor_id
    oauth = db.query(models.UserOAuthAccount).filter_by(user_id=user.id).first()
    if oauth:
        return oauth.provider_user_id
    return str(user.id)


def find_user_by_billing_identity(db: Session, identity: str) -> models.User | None:
    """Reverse of get_billing_identity(): resolve a User from an identity
    string Billing Service echoes back in a webhook payload. Tries the same
    three forms get_billing_identity() can produce, in the same order —
    without this, a lookup keyed on casdoor_id alone misses the ~87% of
    users whose identity was actually sent as their OAuth provider_user_id.

    users.casdoor_id IS globally unique at the DB level (a real unique
    index, ix_users_casdoor_id — see models.py) so that branch can never
    match more than one row. provider_user_id is different: the schema's
    uq_provider_user constraint is composite, (provider_id,
    provider_user_id) — the same subject string legitimately CAN exist
    under two different providers once a second one is configured. See
    _resolve_oauth_account_by_provider_user_id() for how that's resolved
    deterministically instead of letting scalar_one_or_none() raise
    MultipleResultsFound (#1ccd7956).
    """
    user = db.execute(
        select(models.User).where(models.User.casdoor_id == identity)
    ).scalar_one_or_none()
    if user:
        return user

    oauth = _resolve_oauth_account_by_provider_user_id(db, identity)
    if oauth:
        return db.execute(
            select(models.User).where(models.User.id == oauth.user_id)
        ).scalar_one_or_none()

    try:
        user_uuid = uuid.UUID(identity)
    except ValueError:
        return None
    return db.execute(select(models.User).where(models.User.id == user_uuid)).scalar_one_or_none()


def _resolve_oauth_account_by_provider_user_id(
    db: Session, provider_user_id: str
) -> models.UserOAuthAccount | None:
    """Resolve a UserOAuthAccount by provider_user_id alone, deterministically.

    provider_user_id is only unique paired with provider_id (uq_provider_user
    in models.py) — with more than one OAuth provider configured, the same
    subject string can legitimately match rows under different providers,
    and a plain scalar_one_or_none() would raise MultipleResultsFound (a
    real prod incident shape: a webhook that used to silently lose data
    would start hard-failing with a 500 instead, the moment a second
    provider is added).

    Prefers the provider actually configured for OAuth
    (settings.oauth_provider_name — the same one get_billing_identity()
    read from when this identity was originally sent), falling back to
    created_at for a stable order among any remaining ties. Logs when more
    than one candidate existed, since silently picking one is still a
    judgment call worth being able to find in the logs later.
    """
    settings = get_settings()
    stmt = (
        select(models.UserOAuthAccount)
        .join(models.OAuthProvider)
        .where(models.UserOAuthAccount.provider_user_id == provider_user_id)
        .order_by(
            models.OAuthProvider.name != settings.oauth_provider_name,
            models.UserOAuthAccount.created_at,
        )
    )
    matches = list(db.execute(stmt).scalars().all())
    if len(matches) > 1:
        logger.warning(
            "provider_user_id matched multiple OAuth accounts across providers; "
            "using the one on the configured OAuth provider (or the oldest)",
            extra={
                "provider_user_id": provider_user_id,
                "match_count": len(matches),
                "resolved_provider_id": str(matches[0].provider_id),
            },
        )
    return matches[0] if matches else None


def _get_limit(entitlements: dict[str, Any], key: str) -> int | None:
    """Extract limit value from entitlements.

    Supports both structured format {"limit": N} and plain int (backwards compat).

    Args:
        entitlements: Entitlements dict
        key: Entitlement key (e.g. 'max_shares')

    Returns:
        Limit value (int) or None (unlimited)
    """
    value = entitlements.get(key)
    if value is None:
        return None
    if isinstance(value, dict) and "limit" in value:
        return value["limit"]
    if isinstance(value, int):
        return value
    return None


def _get_allowed_list(entitlements: dict[str, Any], key: str) -> list[str]:
    """Extract allowed-values list from entitlements.

    Supports:
        - {"allowed": ["public", "protected"]}  (Billing Service format)
        - ["public", "protected"]                (plain list, stub/backwards compat)

    Args:
        entitlements: Entitlements dict
        key: Entitlement key (e.g. 'allowed_web_visibility')

    Returns:
        List of allowed values, defaults to ["public"] if missing/invalid.
    """
    value = entitlements.get(key)
    if value is None:
        return ["public"]
    if isinstance(value, dict) and "allowed" in value:
        return value["allowed"]
    if isinstance(value, list):
        return value
    return ["public"]


class LimitExceededError(Exception):
    """Raised when a user exceeds their plan limit."""

    def __init__(self, limit: str, current: int, max_value: int, plan: str):
        self.limit = limit
        self.current = current
        self.max_value = max_value
        self.plan = plan
        super().__init__(f"Limit exceeded: {limit} ({current}/{max_value}) on plan {plan}")


class VisibilityNotAllowedError(Exception):
    """Raised when a user tries to use a visibility tier not in their plan."""

    def __init__(self, visibility: str, allowed: list[str], plan: str):
        self.visibility = visibility
        self.allowed = allowed
        self.plan = plan
        super().__init__(
            f"Visibility '{visibility}' not allowed on plan {plan}. Allowed: {', '.join(allowed)}"
        )


def _get_billing_client() -> BillingClient:
    """Get or create singleton billing client."""
    global _billing_client
    if _billing_client is None:
        _billing_client = _new_billing_client()
    return _billing_client


def _new_billing_client() -> BillingClient:
    settings = get_settings()
    return BillingClient(
        base_url=settings.billing_base_url,
        service_token=settings.billing_service_token,
        service_id=settings.billing_service_id,
        signing_key_pem=settings.billing_signing_key_pem,
        signing_key_id=settings.billing_signing_key_id,
    )


async def live_account_subscription_status(identity: str) -> str | None:
    """Read current account access, including replacements and bundles."""
    try:
        client = _get_billing_client()
        current = await _call_billing("get_entitlements", lambda: client.get_entitlements(identity))
    except (BillingServiceError, ValueError):
        return None
    if not isinstance(current, dict) or "subscription" not in current:
        return None
    subscription = current["subscription"]
    if subscription is None:
        return "absent"
    if isinstance(subscription, dict):
        status = subscription.get("status")
        if status in ("active", "trialing"):
            return status
    return None


async def live_subscription_status_for_deletion(
    identity: str, subscription_id: str | None
) -> str | None:
    """Check current access and, if absent, verify the recorded subscription directly."""
    settings = get_settings()
    if not settings.billing_enabled or settings.billing_stub_mode:
        return None

    access = await live_account_subscription_status(identity)
    if access in ("active", "trialing"):
        return access
    if access != "absent" or not subscription_id:
        return None

    try:
        client = _get_billing_client()
        # No active entitlement is also possible during payment recovery or a pause.
        details = await _call_billing(
            "get_subscription", lambda: client.get_subscription(subscription_id)
        )
    except (BillingServiceError, ValueError):
        return None
    if (
        not isinstance(details, dict)
        or details.get("id") != subscription_id
        or details.get("user_id") != identity
        or details.get("service_id") != settings.billing_service_id
    ):
        return None
    status = details.get("status")
    if status not in ("cancelled", "expired"):
        return None
    period_end = details.get("current_period_end")
    if not isinstance(period_end, str):
        return None
    try:
        ended_at = datetime.fromisoformat(period_end.replace("Z", "+00:00"))
    except ValueError:
        return None
    retention_days = max(
        settings.billing_grace_period_days, settings.billing_cancellation_data_deletion_days
    )
    if ended_at.tzinfo is None or ended_at + timedelta(days=retention_days) > datetime.now(
        timezone.utc
    ):
        return None
    return status


async def read_subscription_for_telemetry(subscription_id: str) -> dict[str, Any]:
    # The worker owns this client's event loop and leaves the product circuit
    # breaker and entitlement cache untouched.
    client = _new_billing_client()
    try:
        details = await asyncio.wait_for(
            client.get_subscription(subscription_id), timeout=_BILLING_CALL_TIMEOUT_SECONDS
        )
    except (BillingServiceError, TimeoutError, ValueError):
        return {}
    finally:
        await client.close()
    if isinstance(details, dict) and details.get("id", subscription_id) == subscription_id:
        return details
    return {}


def get_casdoor_id(db: Session, user: models.User) -> str:
    """Resolve a user's Casdoor UUID for billing API calls.

    Prefers user.casdoor_id; falls back to the linked OAuth account's
    provider_user_id, then to the internal user id as a last resort.
    Most users have no direct casdoor_id and resolve via the OAuth fallback.
    """
    if user.casdoor_id:
        return user.casdoor_id
    oauth = db.query(models.UserOAuthAccount).filter_by(user_id=user.id).first()
    if oauth:
        return oauth.provider_user_id
    return str(user.id)


async def _get_catalog_free_entitlements() -> dict[str, Any] | None:
    """Resolve the CURRENT service_id's free-tier product entitlements from
    the live billing catalog (GET /products), cached for 5 minutes.

    A zero-price product is Billing's way of identifying the free product.
    If the catalog is unavailable, the caller can use the storefront defaults
    only for an account already confirmed to be on Free.
    """
    settings = get_settings()
    service_id = settings.billing_service_id
    now = time.monotonic()

    cached = _free_product_cache.get(service_id)
    if cached and now - cached[1] < _FREE_PRODUCT_CACHE_TTL_SECONDS:
        return cached[0]

    try:
        client = _get_billing_client()
        result = await _call_billing("get_products", client.get_products)
    except (BillingServiceError, ValueError):
        logger.exception(
            "Billing catalog unreachable while resolving free-tier entitlements for service_id=%s",
            service_id,
        )
        return None

    free_entitlements: dict[str, Any] | None = None
    products = result.get("products") if isinstance(result, dict) else None
    for product in products if isinstance(products, list) else []:
        if not isinstance(product, dict):
            continue
        prices = product.get("prices")
        entitlements = product.get("entitlements")
        if (
            isinstance(entitlements, dict)
            and entitlements
            and isinstance(prices, list)
            and any(isinstance(price, dict) and price.get("amount") == 0 for price in prices)
        ):
            free_entitlements = entitlements
            break

    if free_entitlements is None:
        logger.warning(
            "No zero-price product found in billing catalog for service_id=%s",
            service_id,
        )

    _free_product_cache[service_id] = (free_entitlements, now)
    return free_entitlements


async def get_entitlements_cached(casdoor_id: str) -> dict[str, Any]:
    """Get user entitlements with 5-minute TTL cache.

    Returns:
        Dict with 'plan' and 'entitlements' keys.
    """
    now = time.monotonic()

    # Check cache
    cached = _entitlements_cache.get(casdoor_id)
    if cached:
        data, ts = cached
        if now - ts < _CACHE_TTL_SECONDS:
            return data

    loop = asyncio.get_running_loop()
    inflight = _entitlements_inflight.get(casdoor_id)
    if inflight is None or inflight.get_loop() is not loop:
        inflight = loop.create_task(_fetch_entitlements(casdoor_id))
        _entitlements_inflight[casdoor_id] = inflight

        def _forget(done: asyncio.Future[dict[str, Any]]) -> None:
            if _entitlements_inflight.get(casdoor_id) is done:
                del _entitlements_inflight[casdoor_id]

        inflight.add_done_callback(_forget)
    # shield: one cancelled waiter must not cancel the fetch the others share.
    return await asyncio.shield(inflight)


async def _fetch_entitlements(casdoor_id: str) -> dict[str, Any]:
    settings = get_settings()
    if settings.billing_stub_mode:
        data = await get_stub_entitlements(casdoor_id)
    else:
        observed_at = datetime.now(timezone.utc)
        try:
            client = _get_billing_client()
            data = await _call_billing(
                "get_entitlements", lambda: client.get_entitlements(casdoor_id)
            )
        except (BillingServiceError, ValueError) as exc:
            last_known = await asyncio.to_thread(
                _read_entitlement_snapshot, casdoor_id, settings.billing_service_id
            )
            logger.warning(
                "Billing entitlement refresh failed (snapshot=%s)", last_known is not None
            )
            if last_known is not None:
                return last_known
            raise BillingEntitlementsUnavailable() from exc

        if not isinstance(data, dict) or not isinstance(data.get("entitlements"), dict):
            raise BillingEntitlementsUnavailable()
        if not data["entitlements"]:
            if (
                "subscription" not in data
                or data["subscription"] is not None
                or data.get("plan") not in ("free", "Free", None)
            ):
                raise BillingEntitlementsUnavailable()
            data = data | {"entitlements": await _confirmed_free_entitlements()}
        saved = await asyncio.to_thread(
            _save_entitlement_snapshot, casdoor_id, settings.billing_service_id, data, observed_at
        )
        detached_free = (
            data.get("subscription") is None
            and _entitlements_inflight.get(casdoor_id) is not asyncio.current_task()
        )
        if not saved or detached_free:
            newest = await asyncio.to_thread(
                _read_entitlement_snapshot, casdoor_id, settings.billing_service_id
            )
            if newest is None:
                raise BillingEntitlementsUnavailable()
            return newest

    if _entitlements_inflight.get(casdoor_id) is asyncio.current_task():
        _entitlements_cache[casdoor_id] = (data, time.monotonic())
    return data


def _read_entitlement_snapshot(identity: str, service_id: str) -> dict[str, Any] | None:
    with session.get_sessionmaker()() as db:
        user = find_user_by_billing_identity(db, identity)
        if user is None:
            return None
        snapshot = db.get(models.BillingEntitlementSnapshot, (user.id, service_id))
        if snapshot is None or not snapshot.data:
            return None
        observed_at = snapshot.observed_at
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - observed_at >= _SNAPSHOT_MAX_AGE:
            return None
        if snapshot.data.get("subscription") is None:
            cutoff = snapshot.free_invalidated_at
            if cutoff is not None:
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=timezone.utc)
                if observed_at <= cutoff:
                    return None
            if snapshot.billing_subscription_id != user.billing_subscription_id:
                return None
        return snapshot.data


def _save_entitlement_snapshot(
    identity: str, service_id: str, data: dict[str, Any], observed_at: datetime
) -> bool:
    with session.get_sessionmaker().begin() as db:
        user = find_user_by_billing_identity(db, identity)
        if user is None:
            return True
        table = models.BillingEntitlementSnapshot
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        values = {
            "billing_subscription_id": user.billing_subscription_id,
            "data": data,
            "observed_at": observed_at,
        }
        may_replace = table.observed_at <= observed_at
        if data.get("subscription") is None:
            may_replace = may_replace & or_(
                table.free_invalidated_at.is_(None), table.free_invalidated_at < observed_at
            )
        saved_user = db.scalar(
            insert(table)
            .values(user_id=user.id, service_id=service_id, **values)
            .on_conflict_do_update(
                index_elements=[table.user_id, table.service_id], set_=values, where=may_replace
            )
            .returning(table.user_id)
        )
        return saved_user is not None


def invalidate_free_entitlement_snapshot(db: Session, user: models.User) -> None:
    """Keep the activation boundary even if the free response has not arrived yet."""
    settings = get_settings()
    if settings.billing_stub_mode:
        return
    table = models.BillingEntitlementSnapshot
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    activated_at = datetime.now(timezone.utc)
    db.execute(
        insert(table)
        .values(
            user_id=user.id,
            service_id=settings.billing_service_id,
            data={},
            observed_at=activated_at,
            free_invalidated_at=activated_at,
        )
        .on_conflict_do_update(
            index_elements=[table.user_id, table.service_id],
            set_={"free_invalidated_at": activated_at},
            where=or_(
                table.free_invalidated_at.is_(None), table.free_invalidated_at < activated_at
            ),
        )
    )


async def _confirmed_free_entitlements() -> dict[str, Any]:
    entitlements = await _get_catalog_free_entitlements()
    if entitlements is not None:
        return entitlements
    defaults = _FREE_ENTITLEMENTS.get(get_settings().billing_service_id)
    if defaults is None:
        raise BillingEntitlementsUnavailable()
    return {key: _format_entitlement_value(value) for key, value in defaults.items()}


def cached_entitlements_for_telemetry(identity: str) -> dict[str, Any]:
    """Reuse billing context without making a network request on a telemetry cache miss."""
    cached = _entitlements_cache.get(identity)
    if cached and time.monotonic() - cached[1] < _CACHE_TTL_SECONDS:
        return cached[0]
    return {}


def invalidate_cache(casdoor_id: str) -> None:
    """Invalidate cached entitlements for a user (called by webhook handler)."""
    _entitlements_cache.pop(casdoor_id, None)
    _entitlements_inflight.pop(casdoor_id, None)


def is_in_grace_period(subscription: dict[str, Any] | None) -> bool:
    """Check if user is in grace period after subscription expiry.

    Grace period applies when:
    - Subscription status is "cancelled"
    - current_period_end is set
    - Current time < current_period_end + grace_period_days

    Args:
        subscription: Subscription object with status and current_period_end

    Returns:
        True if in grace period, False otherwise
    """
    import datetime

    if not subscription:
        return False

    status = subscription.get("status")
    period_end_str = subscription.get("current_period_end")

    if status != "cancelled" or not period_end_str:
        return False

    settings = get_settings()
    try:
        period_end = datetime.datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
        grace_end = period_end + datetime.timedelta(days=settings.billing_grace_period_days)
        return datetime.datetime.now(datetime.timezone.utc) < grace_end
    except (ValueError, AttributeError):
        return False


async def check_limit(
    casdoor_id: str,
    entitlement_key: str,
    current_count: int,
    owner_id: uuid.UUID | None = None,
    share_id: uuid.UUID | None = None,
) -> Callable[[], None] | None:
    """Check if current usage is within plan limits.

    Accounts for grace period: if subscription is cancelled but within grace period,
    continue using the cancelled plan's entitlements. After grace period expires,
    fall back to Free plan limits.

    Args:
        casdoor_id: User's Casdoor UUID
        entitlement_key: Entitlement key (e.g. 'max_shares')
        current_count: Current usage count
        owner_id: Internal account UUID for quota telemetry
        share_id: Share scope for membership quotas

    Raises:
        LimitExceededError: If the user has reached or exceeded the limit

    Returns a quota warning to record if the increase commits.
    """
    data = await get_entitlements_cached(casdoor_id)
    plan_name = data.get("plan", "Unknown")
    subscription = data.get("subscription")
    entitlements = data.get("entitlements", {})

    # Check if in grace period
    if (
        subscription
        and subscription.get("status") in ("cancelled", "expired")
        and not is_in_grace_period(subscription)
    ):
        # Grace period expired, use Free plan limits -- resolved from the
        # billing catalog for our service_id (see
        # _get_catalog_free_entitlements), not a hardcoded constant.
        if not get_settings().billing_stub_mode:
            entitlements = await _confirmed_free_entitlements()
            plan_name = "Free (expired)"

    max_value = _get_limit(entitlements, entitlement_key)

    # None means unlimited
    if max_value is None:
        return None

    at_limit = current_count >= max_value
    approaching = max_value >= 5 and (current_count + 1) * 100 >= max_value * 80
    if owner_id is not None and (at_limit or approaching) and posthog_service.enabled():
        context = posthog_service.billing_context(data)
        if plan_name == "Free (expired)":
            context = replace(context, tier="free")
        if at_limit:
            posthog_service.track_quota(owner_id, entitlement_key, 100, context, share_id)
        else:
            return partial(
                posthog_service.track_quota, owner_id, entitlement_key, 80, context, share_id
            )
    if at_limit:
        raise LimitExceededError(
            limit=entitlement_key,
            current=current_count,
            max_value=max_value,
            plan=plan_name,
        )
    return None


async def check_visibility(casdoor_id: str, visibility: str) -> None:
    """Check if a visibility tier is allowed by the user's plan.

    Accounts for grace period: after grace period expires, falls back to Free plan
    which only allows 'public'.

    Args:
        casdoor_id: User's Casdoor UUID
        visibility: Target visibility value (e.g. 'public', 'protected', 'private')

    Raises:
        VisibilityNotAllowedError: If the visibility is not in the user's allowed list
    """
    data = await get_entitlements_cached(casdoor_id)
    plan_name = data.get("plan", "Unknown")
    subscription = data.get("subscription")
    entitlements = data.get("entitlements", {})

    # Check if grace period expired → fallback to Free plan
    if (
        subscription
        and subscription.get("status") in ("cancelled", "expired")
        and not is_in_grace_period(subscription)
    ):
        if not get_settings().billing_stub_mode:
            entitlements = await _confirmed_free_entitlements()
            plan_name = "Free (expired)"

    allowed = _get_allowed_list(entitlements, "allowed_web_visibility")

    if visibility not in allowed:
        raise VisibilityNotAllowedError(
            visibility=visibility,
            allowed=allowed,
            plan=plan_name,
        )


async def get_billing_plan(
    casdoor_id: str,
    db: Session,
    user_id: Any,
) -> dict[str, Any]:
    """Get full billing plan info with usage data for /v1/billing/plan endpoint.

    Args:
        casdoor_id: User's Casdoor UUID
        db: Database session
        user_id: Internal user UUID

    Returns:
        Dict with plan, entitlements, and usage.
    """
    from app.services import usage_service

    data = await get_entitlements_cached(casdoor_id)
    entitlements = data.get("entitlements", {})

    # Get current usage
    shares_count = usage_service.count_user_shares(db, user_id)
    web_published_count = usage_service.count_web_published(db, user_id)
    max_storage = _get_limit(entitlements, "max_storage_bytes")
    storage_bytes = await usage_service.get_user_storage_bytes(
        db, user_id, billing_data=data, storage_limit=max_storage
    )

    max_shares = _get_limit(entitlements, "max_shares")
    max_web = _get_limit(entitlements, "max_web_published")
    allowed_visibility = _get_allowed_list(entitlements, "allowed_web_visibility")

    return {
        "plan": data.get("plan", "Unknown"),
        "subscription": data.get("subscription"),
        "entitlements": entitlements,
        "allowed_web_visibility": allowed_visibility,
        "usage": {
            "shares": {
                "current": shares_count,
                "max": max_shares,
                "percentage": (round(shares_count / max_shares * 100) if max_shares else None),
            },
            "web_published": {
                "current": web_published_count,
                "max": max_web,
                "percentage": (round(web_published_count / max_web * 100) if max_web else None),
            },
            "storage": {
                # Matches "shares"/"web_published" above: current/max, not
                # current_bytes/max_bytes. The asymmetric naming (this was
                # the only usage entry using a _bytes-suffixed pair) meant
                # the client's uniform `usage.current`/`usage.max` read for
                # every row picked up `undefined` for storage specifically
                # -- rendered as "-- / Unlimited" regardless of the real
                # numbers.
                "current": storage_bytes,
                "max": max_storage,
                # Deprecated aliases -- remove once installed plugin builds
                # older than the current/max rename (<=1.1.43) are no longer
                # in the field. 1.1.43 reads usage.current_bytes directly
                # with no current/max fallback, so dropping these outright
                # would blank the Storage row for every already-installed
                # user.
                "current_bytes": storage_bytes,
                "max_bytes": max_storage,
                "percentage": (
                    round(storage_bytes / max_storage * 100)
                    if storage_bytes is not None and max_storage
                    else None
                ),
            },
        },
    }


async def get_available_plans() -> list[dict[str, Any]]:
    """Get available plans for upgrade UI.

    Stub catalog is served ONLY when billing_stub_mode is explicitly on. A real
    Billing Service failure must not be masked by silently substituting the dev
    stub — that reads to the caller as a healthy catalog response, not an error
    (Mesh #fa109ff5: a stubbed-mode-off instance that can't reach Billing showed
    the international USD catalog with zero errors, indistinguishable from success).
    Let BillingServiceError propagate; the router maps it to a 502.
    """
    settings = get_settings()
    if settings.billing_stub_mode:
        return await get_stub_plans()

    client = _get_billing_client()
    result = await client.get_products()
    return result.get("products", [])


async def get_account_subscription(subscription: dict[str, Any]) -> dict[str, Any]:
    """Enrich the signed-in RU user's entitlements snapshot with renewal details."""
    snapshot = subscription.copy()
    snapshot.pop("auto_renew", None)
    subscription_id = snapshot.get("id")
    if not isinstance(subscription_id, str) or not subscription_id:
        return snapshot

    try:
        details = await _get_billing_client().get_subscription(subscription_id)
    except (BillingServiceError, ValueError):
        logger.warning("Could not read Billing subscription renewal details")
        return snapshot

    if (
        isinstance(details, dict)
        and details.get("id", subscription_id) == subscription_id
        and isinstance(details.get("auto_renew"), bool)
    ):
        snapshot["auto_renew"] = details["auto_renew"]
    return snapshot


async def create_checkout_session(
    casdoor_id: str,
    payload: dict[str, Any],
    db: Any,
    user: Any,
    *,
    browser_return_url: str | None = None,
    browser_receipt_email: str | None = None,
    browser_card_auto_renew: bool = False,
) -> dict[str, Any]:
    """Create a checkout session for plan upgrade.

    Args:
        casdoor_id: User's Casdoor UUID
        payload: Dict with product_id and optional price_id
        db: Database session
        user: User model instance
        browser_return_url: Trusted account return URL; omitted for plugin checkout
        browser_receipt_email: Receipt recipient entered during RU browser checkout
        browser_card_auto_renew: Explicit consent verified by the RU account checkout

    Returns:
        Dict with checkout_url and subscription_id
    """
    settings = get_settings()
    if settings.billing_stub_mode:
        return await create_stub_checkout(casdoor_id, payload)

    # Prepare payload with required fields
    full_payload = {
        "service_id": settings.billing_service_id,
        "user_id": casdoor_id,
        "product_id": payload.get("product_id"),
        "price_id": payload.get("price_id"),
        "return_url": browser_return_url
        or settings.billing_return_url
        or payload.get("return_url", ""),
        "idempotency_key": payload.get("idempotency_key") or str(uuid.uuid4()),
        "metadata": payload.get("metadata", {}),
    }

    if settings.billing_service_id == "relay-ru":
        supplied_email = (browser_receipt_email or "").strip() if browser_return_url else ""
        if len(supplied_email) > _RECEIPT_EMAIL_MAX_LENGTH:
            raise BillingServiceError(
                RECEIPT_EMAIL_INVALID, "Enter a valid email address for your receipt", 422
            )
        if supplied_email:
            full_payload["receipt_email"] = supplied_email
        elif user.email_verified:
            full_payload["receipt_email"] = user.email
        if browser_return_url and browser_card_auto_renew:
            full_payload.update(auto_renew=True, payment_mode="card")

    if (
        settings.billing_tochka_prelive_enabled
        and full_payload["product_id"] == "prod_relay_ru_personal"
        and full_payload["price_id"] == "price_relay_ru_personal_month"
    ):
        # Both routes load this user from the verified CP session.
        cp_sub = str(user.id)
        if cp_sub == settings.billing_tochka_prelive_allowed_cp_sub:
            full_payload["option_id"] = "teamrelay-tochka-prelive"
            full_payload["cp_sub"] = cp_sub

    if (
        browser_return_url is not None
        and settings.billing_service_id == "relay-ru"
        and "option_id" not in full_payload
        and not full_payload.get("receipt_email", "").strip()
    ):
        raise BillingServiceError(
            RECEIPT_EMAIL_REQUIRED, "Enter an email address for your receipt", 422
        )

    try:
        client = _get_billing_client()
        result = await client.create_subscription(full_payload)

        # Store subscription_id on user
        if result.get("id"):
            user.billing_subscription_id = result["id"]
            db.commit()

        return result
    except BillingServiceError as exc:
        logger.warning("Failed to create checkout session (status=%s)", exc.status)
        raise


async def cancel_user_subscription(casdoor_id: str, subscription_id: str | None) -> dict[str, Any]:
    """Cancel user's active subscription.

    Args:
        casdoor_id: User's Casdoor UUID
        subscription_id: Subscription ID to cancel

    Returns:
        Dict with status and message
    """
    settings = get_settings()
    if settings.billing_stub_mode:
        return await cancel_stub_subscription(casdoor_id)

    # Prefer subscription_id from Billing Service (authoritative)
    try:
        ent_data = await get_entitlements_cached(casdoor_id)
        billing_sub = ent_data.get("subscription") or {}
        fresh_sub_id = billing_sub.get("id") or ent_data.get("subscription_id")
        if fresh_sub_id:
            subscription_id = fresh_sub_id
    except Exception:
        logger.debug("Could not fetch entitlements for subscription_id lookup")

    if not subscription_id:
        raise BillingServiceError(
            code="NO_SUBSCRIPTION",
            message="No active subscription found",
            status=400,
        )

    try:
        client = _get_billing_client()
        result = await client.cancel_subscription(subscription_id)
        # Invalidate cache so next entitlement check fetches fresh data
        invalidate_cache(casdoor_id)
        return result
    except BillingServiceError:
        logger.exception("Failed to cancel subscription")
        raise


async def change_subscription_plan(
    casdoor_id: str,
    subscription_id: str | None,
    product_id: str,
    price_id: str | None = None,
) -> dict[str, Any]:
    """Change plan on an existing subscription.

    Args:
        casdoor_id: User's Casdoor UUID
        subscription_id: Current subscription ID
        product_id: New product to switch to
        price_id: New price ID (optional)

    Returns:
        Dict with updated subscription info from Billing Service
    """
    settings = get_settings()
    if settings.billing_stub_mode:
        return {
            "status": "changed",
            "message": "Plan changed (stub mode)",
            "product_id": product_id,
        }

    # Prefer subscription_id from Billing Service entitlements (authoritative source)
    # over the potentially stale value stored in our DB.
    try:
        ent_data = await get_entitlements_cached(casdoor_id)
        billing_sub = ent_data.get("subscription") or {}
        fresh_sub_id = billing_sub.get("id") or ent_data.get("subscription_id")
        if fresh_sub_id:
            subscription_id = fresh_sub_id
    except Exception:
        logger.debug("Could not fetch entitlements for subscription_id lookup")

    if not subscription_id:
        raise BillingServiceError(
            code="NO_SUBSCRIPTION",
            message="No active subscription to change",
            status=400,
        )

    try:
        client = _get_billing_client()
        result = await client.change_plan(subscription_id, product_id, price_id)
        invalidate_cache(casdoor_id)
        return result
    except BillingServiceError:
        logger.exception("Failed to change subscription plan")
        raise


async def get_usage_warnings(casdoor_id: str, db: Any, user_id: Any) -> list[str]:
    """Get usage warnings for entitlements at >= 80% of limit.

    Args:
        casdoor_id: User's Casdoor UUID
        db: Database session
        user_id: Internal user UUID

    Returns:
        List of warning strings like ['shares:approaching_limit', ...]
    """
    from app.services import usage_service

    warnings = []
    data = await get_entitlements_cached(casdoor_id)
    entitlements = data.get("entitlements", {})

    # Check shares
    max_shares = _get_limit(entitlements, "max_shares")
    if max_shares:
        shares_count = usage_service.count_user_shares(db, user_id)
        if shares_count >= max_shares * 0.8:
            warnings.append("shares:approaching_limit")

    # Check web published
    max_web = _get_limit(entitlements, "max_web_published")
    if max_web:
        web_count = usage_service.count_web_published(db, user_id)
        if web_count >= max_web * 0.8:
            warnings.append("web_published:approaching_limit")

    # Check storage
    max_storage = _get_limit(entitlements, "max_storage_bytes")
    if max_storage:
        storage_bytes = await usage_service.get_user_storage_bytes(
            db, user_id, billing_data=data, storage_limit=max_storage
        )
        if storage_bytes is not None and storage_bytes >= max_storage * 0.8:
            warnings.append("storage:approaching_limit")

    # Note: members check would need share_id context, skip for now

    return warnings


async def create_portal_session(casdoor_id: str, return_url: str) -> dict[str, Any]:
    """Create a Stripe Customer Portal session for subscription management.

    Args:
        casdoor_id: User's Casdoor UUID
        return_url: URL to redirect to after portal session

    Returns:
        Dict with portal_url
    """
    settings = get_settings()
    if settings.billing_stub_mode:
        return await create_stub_portal_session(casdoor_id)

    try:
        client = _get_billing_client()
        result = await client.create_portal_session(casdoor_id, return_url)
        return result
    except BillingServiceError:
        logger.exception("Failed to create portal session")
        raise
