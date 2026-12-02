"""Service layer for RFC 8628 Device Authorization Flow."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import get_settings
from app.db import models
from app.db.session import get_sessionmaker

logger = logging.getLogger(__name__)

DEVICE_CODE_TTL_SECONDS = 600  # 10 minutes
DEVICE_APPROVAL_MIN_CLAIM_WINDOW_SECONDS = 120  # >=2 min after Approve to claim via poll
DEVICE_POLL_INTERVAL_SECONDS = 5
DEVICE_POLL_MAX_INTERVAL_SECONDS = 30
DEVICE_SWEEPER_INTERVAL_SECONDS = 60
DEVICE_TERMINAL_RETENTION_HOURS = 24

# Unambiguous uppercase alphanumeric alphabet (no 0/O/1/I/L)
USER_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
VALID_SCOPES = {"read", "write"}


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _get_fernet() -> Fernet:
    settings = get_settings()
    digest = hashlib.sha256(
        b"evc-team-relay:device-auth-payload:" + settings.jwt_secret.encode("utf-8")
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return _get_fernet().encrypt(raw).decode("ascii")


def decrypt_payload(ciphertext: str) -> dict[str, Any]:
    raw = _get_fernet().decrypt(ciphertext.encode("ascii"))
    return json.loads(raw.decode("utf-8"))


def hash_device_code(device_code: str) -> str:
    return hashlib.sha256(device_code.encode("utf-8")).hexdigest()


def generate_user_code() -> str:
    part1 = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(4))
    return f"{part1}-{part2}"


def normalize_user_code(raw: str) -> str:
    cleaned = "".join(ch for ch in raw.strip().upper() if ch.isalnum())
    if len(cleaned) == 8:
        return f"{cleaned[:4]}-{cleaned[4:]}"
    return raw.strip().upper()


def _parse_key_ids(raw: str | None) -> list[uuid.UUID]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return []
    result: list[uuid.UUID] = []
    if isinstance(items, list):
        for item in items:
            try:
                result.append(uuid.UUID(str(item)))
            except ValueError:
                continue
    return result


def _revoke_orphaned_keys(db: Session, raw_key_ids: str | None, now: datetime) -> int:
    """Revoke ShareAgentKey rows that were minted on Approve but never claimed before expiry."""
    key_uuids = _parse_key_ids(raw_key_ids)
    if not key_uuids:
        return 0
    res = db.execute(
        update(models.ShareAgentKey)
        .where(
            models.ShareAgentKey.id.in_(key_uuids),
            models.ShareAgentKey.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    return int(res.rowcount or 0)


def purge_expired_device_sessions(
    db: Session,
    now: datetime | None = None,
) -> dict[str, int]:
    """Wipe secrets and revoke unclaimed keys on expired device sessions, and prune old rows.

    Does not commit — caller owns the transaction boundary (unit-testable and safe to
    invoke both from the background sweeper and opportunistically on /start).
    """
    current = now or security.utcnow()

    expired_rows = (
        db.execute(
            select(models.DeviceAuthSession).where(
                models.DeviceAuthSession.expires_at <= current,
                or_(
                    models.DeviceAuthSession.approved_payload_encrypted.is_not(None),
                    models.DeviceAuthSession.issued_key_ids.is_not(None),
                    models.DeviceAuthSession.status.in_(("pending", "approving", "approved")),
                ),
            )
        )
        .scalars()
        .all()
    )

    wiped_count = 0
    revoked_keys_count = 0
    for row in expired_rows:
        if row.issued_key_ids:
            revoked_keys_count += _revoke_orphaned_keys(db, row.issued_key_ids, current)
        row.status = "expired"
        row.approved_payload_encrypted = None
        row.issued_key_ids = None
        wiped_count += 1

    cutoff = current - timedelta(hours=DEVICE_TERMINAL_RETENTION_HOURS)
    deleted_res = db.execute(
        delete(models.DeviceAuthSession)
        .where(
            models.DeviceAuthSession.status.in_(("expired", "consumed", "denied")),
            models.DeviceAuthSession.updated_at < cutoff,
        )
        .execution_options(synchronize_session=False)
    )
    deleted_count = int(deleted_res.rowcount or 0)

    if wiped_count or revoked_keys_count or deleted_count:
        logger.info(
            "device_auth.purge_completed",
            extra={
                "event": "device_auth.purge_completed",
                "expired_wiped": wiped_count,
                "orphaned_keys_revoked": revoked_keys_count,
                "terminal_rows_deleted": deleted_count,
            },
        )

    return {
        "expired_wiped": wiped_count,
        "orphaned_keys_revoked": revoked_keys_count,
        "terminal_rows_deleted": deleted_count,
    }


def _run_sweeper_once() -> None:
    db = get_sessionmaker()()
    try:
        purge_expired_device_sessions(db)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error("device_auth.sweeper_failed", extra={"error": str(exc)})
    finally:
        db.close()


async def run_device_auth_sweeper() -> None:
    """Background loop that periodically wipes expired device-auth secrets and orphaned keys."""
    logger.info(
        "device_auth.sweeper_started",
        extra={"interval": DEVICE_SWEEPER_INTERVAL_SECONDS},
    )
    while True:
        await asyncio.sleep(DEVICE_SWEEPER_INTERVAL_SECONDS)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, _run_sweeper_once)
        except Exception as exc:
            logger.error("device_auth.sweeper_unexpected_error", extra={"error": str(exc)})


def create_device_session(
    db: Session,
    *,
    client_name: str,
    scopes: list[str] | None = None,
    device_label: str | None = None,
    created_ip: str | None = None,
) -> tuple[models.DeviceAuthSession, str]:
    """Create a new pending DeviceAuthSession and return (session, raw_device_code)."""
    now = security.utcnow()

    # Opportunistically sweep expired secrets and orphaned keys on every /start
    purge_expired_device_sessions(db, now=now)

    raw_device_code = secrets.token_urlsafe(32)
    code_hash = hash_device_code(raw_device_code)

    user_code = generate_user_code()
    for _ in range(10):
        existing = db.execute(
            select(models.DeviceAuthSession.id).where(
                models.DeviceAuthSession.user_code == user_code
            )
        ).scalar_one_or_none()
        if existing is None:
            break
        user_code = generate_user_code()

    session_row = models.DeviceAuthSession(
        device_code_hash=code_hash,
        user_code=user_code,
        client_name=client_name,
        device_label=device_label,
        created_ip=created_ip[:64] if created_ip else None,
        requested_scopes=",".join(sorted(set(scopes))) if scopes else None,
        status="pending",
        interval_seconds=DEVICE_POLL_INTERVAL_SECONDS,
        expires_at=now + timedelta(seconds=DEVICE_CODE_TTL_SECONDS),
    )
    db.add(session_row)
    db.commit()
    db.refresh(session_row)
    return session_row, raw_device_code


def get_pending_session_by_user_code(
    db: Session,
    raw_user_code: str,
) -> models.DeviceAuthSession | None:
    """Fetch a pending, non-expired DeviceAuthSession by user_code.

    Marks expired sessions as 'expired', wipes any stored payload, and revokes orphaned keys.
    """
    normalized = normalize_user_code(raw_user_code)
    if not normalized:
        return None
    session_row = db.execute(
        select(models.DeviceAuthSession).where(models.DeviceAuthSession.user_code == normalized)
    ).scalar_one_or_none()
    if session_row is None:
        return None

    now = security.utcnow()
    if _ensure_utc(session_row.expires_at) <= now:
        if (
            session_row.status != "expired"
            or session_row.approved_payload_encrypted is not None
            or session_row.issued_key_ids is not None
        ):
            if session_row.issued_key_ids:
                _revoke_orphaned_keys(db, session_row.issued_key_ids, now)
            session_row.status = "expired"
            session_row.approved_payload_encrypted = None
            session_row.issued_key_ids = None
            db.commit()
        return None

    if session_row.status != "pending":
        return None

    return session_row


class DeviceApprovalError(Exception):
    """Raised when approving a device session fails validation or limits."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def approve_device_session(
    db: Session,
    *,
    session_row: models.DeviceAuthSession,
    user: models.User,
    selected_shares: list[models.Share],
    scopes: list[str],
    client_ip: str | None = None,
) -> None:
    """Atomically claim a pending session, mint one ShareAgentKey per owned share, and approve."""
    now = security.utcnow()
    if _ensure_utc(session_row.expires_at) <= now:
        if session_row.issued_key_ids:
            _revoke_orphaned_keys(db, session_row.issued_key_ids, now)
        session_row.status = "expired"
        session_row.approved_payload_encrypted = None
        session_row.issued_key_ids = None
        db.commit()
        raise DeviceApprovalError("Authorization code has expired.", status_code=410)

    if not selected_shares:
        raise DeviceApprovalError("Select at least one share to authorize.", status_code=400)

    normalized_scopes = sorted(set(scopes))
    if not normalized_scopes or (set(normalized_scopes) - VALID_SCOPES):
        raise DeviceApprovalError("Invalid permission scopes.", status_code=400)

    # Enforce strict ownership: ONLY shares owned by user.id, even for is_admin
    for share in selected_shares:
        if share.owner_user_id != user.id:
            raise DeviceApprovalError(
                "You can only authorize shares that you own.", status_code=403
            )

    settings = get_settings()
    key_exp = now + timedelta(days=settings.agent_key_default_ttl_days)
    key_label = (session_row.device_label or session_row.client_name or "Connected App")[:255]

    # Check active key cap for every selected share before claiming/minting
    for share in selected_shares:
        active_count = db.execute(
            select(func.count()).where(
                models.ShareAgentKey.share_id == share.id,
                models.ShareAgentKey.revoked_at.is_(None),
            )
        ).scalar_one()
        if active_count >= settings.agent_key_max_per_share:
            share_name = share.path or share.vault_name or str(share.id)
            raise DeviceApprovalError(
                f"Share '{share_name}' has reached the maximum of "
                f"{settings.agent_key_max_per_share} active agent keys.",
                status_code=409,
            )

    # Atomically claim pending -> approving BEFORE minting any keys so two concurrent
    # Approve requests cannot both mint key sets (one would otherwise be orphaned).
    claim_res = db.execute(
        update(models.DeviceAuthSession)
        .where(
            models.DeviceAuthSession.id == session_row.id,
            models.DeviceAuthSession.status == "pending",
            models.DeviceAuthSession.expires_at > now,
        )
        .values(status="approving", user_id=user.id)
        .execution_options(synchronize_session=False)
    )
    if claim_res.rowcount != 1:
        db.rollback()
        raise DeviceApprovalError("Authorization code is no longer pending.", status_code=409)

    share_keys_map: dict[str, str] = {}
    shares_payload: list[dict[str, Any]] = []
    minted_key_ids: list[str] = []
    first_raw_key: str | None = None

    for share in selected_shares:
        raw_key = "tr_agent_" + secrets.token_hex(24)
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        agent_key = models.ShareAgentKey(
            id=uuid.uuid4(),
            share_id=share.id,
            key_hash=key_hash,
            label=key_label,
            scopes=",".join(normalized_scopes),
            created_by=user.id,
            expires_at=key_exp,
        )
        db.add(agent_key)
        minted_key_ids.append(str(agent_key.id))
        share_id_str = str(share.id)
        if first_raw_key is None:
            first_raw_key = raw_key
        share_keys_map[share_id_str] = raw_key
        shares_payload.append(
            {
                "id": share_id_str,
                "name": share.path or share.vault_name or "Root",
                "path": share.path,
                "kind": share.kind.value,
                "scopes": normalized_scopes,
                "web_slug": share.web_slug,
                "web_published": bool(share.web_published),
            }
        )

    payload = {
        "agent_key": first_raw_key,
        "share_keys": share_keys_map,
        "user_email": user.email,
        "shares": shares_payload,
    }

    # Guarantee at least DEVICE_APPROVAL_MIN_CLAIM_WINDOW_SECONDS after Approve for poll to claim
    min_claim_exp = now + timedelta(seconds=DEVICE_APPROVAL_MIN_CLAIM_WINDOW_SECONDS)
    new_expires_at = max(_ensure_utc(session_row.expires_at), min_claim_exp)

    db.execute(
        update(models.DeviceAuthSession)
        .where(
            models.DeviceAuthSession.id == session_row.id,
            models.DeviceAuthSession.status == "approving",
        )
        .values(
            status="approved",
            user_id=user.id,
            approved_payload_encrypted=encrypt_payload(payload),
            issued_key_ids=json.dumps(minted_key_ids),
            expires_at=new_expires_at,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(session_row)

    logger.info(
        "device_auth.approved",
        extra={
            "event": "device_auth.approved",
            "device_session_id": str(session_row.id),
            "user_id": str(user.id),
            "share_count": len(selected_shares),
            "scopes": ",".join(normalized_scopes),
            "client_name": session_row.client_name,
            "ip": client_ip,
        },
    )


def deny_device_session(
    db: Session,
    *,
    session_row: models.DeviceAuthSession,
    user: models.User,
    client_ip: str | None = None,
) -> None:
    """Deny a pending device session and wipe any encrypted payload."""
    session_row.status = "denied"
    session_row.user_id = user.id
    session_row.approved_payload_encrypted = None
    session_row.issued_key_ids = None
    db.commit()

    logger.info(
        "device_auth.denied",
        extra={
            "event": "device_auth.denied",
            "device_session_id": str(session_row.id),
            "user_id": str(user.id),
            "client_name": session_row.client_name,
            "ip": client_ip,
        },
    )


def poll_device_session(
    db: Session,
    *,
    raw_device_code: str,
) -> tuple[int, dict[str, Any]]:
    """Process an RFC 8628 device poll request.

    Returns (http_status_code, json_body).
    - 200: authorization_pending | slow_down | access_denied | approved
    - 410: expired_token (expired, unknown, or already consumed)
    """
    code_hash = hash_device_code(raw_device_code)
    session_row = db.execute(
        select(models.DeviceAuthSession).where(
            models.DeviceAuthSession.device_code_hash == code_hash
        )
    ).scalar_one_or_none()

    if session_row is None:
        return 410, {"status": "expired_token", "detail": "Device code is invalid or expired"}

    now = security.utcnow()

    if session_row.status == "consumed":
        if session_row.approved_payload_encrypted is not None or session_row.issued_key_ids:
            session_row.approved_payload_encrypted = None
            session_row.issued_key_ids = None
            db.commit()
        return 410, {"status": "expired_token", "detail": "Device code has already been used"}

    if session_row.status == "expired" or _ensure_utc(session_row.expires_at) <= now:
        if session_row.issued_key_ids:
            _revoke_orphaned_keys(db, session_row.issued_key_ids, now)
        session_row.status = "expired"
        session_row.approved_payload_encrypted = None
        session_row.issued_key_ids = None
        db.commit()
        return 410, {"status": "expired_token", "detail": "Device code has expired"}

    if session_row.status == "denied":
        if session_row.approved_payload_encrypted is not None:
            session_row.approved_payload_encrypted = None
            db.commit()
        return 200, {"status": "access_denied"}

    if session_row.status in ("pending", "approving"):
        if session_row.last_polled_at is not None:
            elapsed = (now - _ensure_utc(session_row.last_polled_at)).total_seconds()
            if elapsed < session_row.interval_seconds:
                session_row.last_polled_at = now
                session_row.interval_seconds = min(
                    session_row.interval_seconds + 5,
                    DEVICE_POLL_MAX_INTERVAL_SECONDS,
                )
                db.commit()
                return 200, {
                    "status": "slow_down",
                    "interval": session_row.interval_seconds,
                }
        session_row.last_polled_at = now
        db.commit()
        return 200, {
            "status": "authorization_pending",
            "interval": session_row.interval_seconds,
        }

    if session_row.status == "approved":
        encrypted = session_row.approved_payload_encrypted
        if not encrypted:
            session_row.status = "consumed"
            session_row.consumed_at = now
            session_row.issued_key_ids = None
            db.commit()
            return 410, {"status": "expired_token", "detail": "Device code has already been used"}

        # Atomic single-use claim: wipe secret and clear issued_key_ids in one UPDATE
        result = db.execute(
            update(models.DeviceAuthSession)
            .where(
                models.DeviceAuthSession.id == session_row.id,
                models.DeviceAuthSession.status == "approved",
            )
            .values(
                status="consumed",
                consumed_at=now,
                approved_payload_encrypted=None,
                issued_key_ids=None,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if result.rowcount != 1:
            return 410, {"status": "expired_token", "detail": "Device code has already been used"}

        try:
            payload = decrypt_payload(encrypted)
        except (InvalidToken, ValueError):
            logger.error(
                "device_auth.decrypt_failed",
                extra={"device_session_id": str(session_row.id)},
            )
            return 410, {
                "status": "expired_token",
                "detail": "Device authorization payload invalid",
            }

        return 200, {
            "status": "approved",
            "agent_key": payload["agent_key"],
            "share_keys": payload["share_keys"],
            "user_email": payload["user_email"],
            "shares": payload["shares"],
        }

    return 410, {"status": "expired_token", "detail": "Device code is no longer valid"}
