"""Explicit OIDC linking: existing CP session AND a fresh, nonce-bound IdP proof.

This never authenticates by email, creates users, updates their profile/rights, or
issues CP credentials. A user without an independently valid CP browser session
cannot use it as an account-recovery back door.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import oauth_service

STATE_PREFIX = "link."
TTL_SECONDS = 300


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _fernet() -> Fernet:
    key = hashlib.sha256(
        b"evc-team-relay:oauth-link-pkce:" + get_settings().jwt_secret.encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _provider_hash(provider: models.OAuthProvider) -> str:
    return _hash(f"{provider.issuer_url}\0{provider.client_id}")


def authenticated_session(
    db: Session, token: str | None, *, lock: bool = False
) -> tuple[models.User, datetime]:
    """Require a full access credential backed by an unrevoked server session."""
    try:
        claims = security.decode_access_token(token or "")
        if claims.get("scope") is not None:
            raise ValueError("Scoped credentials cannot link identities")
        user_id = uuid.UUID(claims["sub"])
        expires = datetime.fromtimestamp(claims["exp"], timezone.utc)
        user = db.get(models.User, user_id, populate_existing=True, with_for_update=lock)
        if not user or not user.is_active:
            raise ValueError("Inactive user")
        session = db.get(
            models.UserSession,
            uuid.UUID(claims["session_id"]),
            populate_existing=True,
            with_for_update=lock,
        )
        if not session or session.user_id != user_id:
            raise ValueError("Revoked session")
        expires = min(expires, _utc(session.expires_at))
        if expires <= security.utcnow():
            raise ValueError("Expired session")
        return user, expires
    except Exception:
        raise HTTPException(401, "An independently authenticated CP session is required") from None


def start(db: Session, token: str | None, provider: models.OAuthProvider, redirect_uri: str) -> str:
    user, source_expiry = authenticated_session(db, token)
    now = security.utcnow()
    # Expired/consumed proof material is not retained indefinitely.
    db.execute(delete(models.OAuthLinkAttempt).where(models.OAuthLinkAttempt.expires_at <= now))
    verifier = oauth_service.generate_code_verifier()
    state = STATE_PREFIX + secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    db.add(
        models.OAuthLinkAttempt(
            state_hash=_hash(state),
            user_id=user.id,
            provider_id=provider.id,
            provider_hash=_provider_hash(provider),
            session_hash=_hash(token),
            nonce=nonce,
            verifier_encrypted=_fernet().encrypt(verifier.encode()).decode(),
            redirect_uri=redirect_uri,
            expires_at=min(now + timedelta(seconds=TTL_SECONDS), source_expiry),
        )
    )
    db.commit()
    params = {
        "client_id": provider.client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": oauth_service.generate_code_challenge(verifier),
        "code_challenge_method": "S256",
        "prompt": "login",
    }
    return f"{provider.issuer_url.rstrip('/')}/login/oauth/authorize?{urlencode(params)}"


async def complete(
    db: Session, token: str | None, provider: models.OAuthProvider, state: str, code: str
) -> None:
    user, _ = authenticated_session(db, token)
    attempt = db.scalar(
        select(models.OAuthLinkAttempt).where(
            models.OAuthLinkAttempt.state_hash == _hash(state),
            models.OAuthLinkAttempt.user_id == user.id,
            models.OAuthLinkAttempt.provider_id == provider.id,
        )
    )
    if not attempt or not hmac.compare_digest(attempt.session_hash, _hash(token)):
        raise HTTPException(403, "This link request belongs to a different CP session")
    if not hmac.compare_digest(attempt.provider_hash, _provider_hash(provider)):
        raise HTTPException(403, "The identity provider configuration changed; start again")
    now = security.utcnow()
    # One database claim wins even with parallel callbacks/workers. Burn before
    # contacting the IdP, including failed exchanges; never allow a code retry.
    proof = db.execute(
        update(models.OAuthLinkAttempt)
        .where(
            models.OAuthLinkAttempt.id == attempt.id,
            models.OAuthLinkAttempt.consumed_at.is_(None),
            models.OAuthLinkAttempt.expires_at > now,
        )
        .values(consumed_at=now, verifier_encrypted=None)
        .returning(
            models.OAuthLinkAttempt.id,
        ),
        execution_options={"synchronize_session": False},
    ).first()
    verifier_encrypted, nonce, redirect_uri = (
        attempt.verifier_encrypted,
        attempt.nonce,
        attempt.redirect_uri,
    )
    db.commit()
    if not proof or not verifier_encrypted:
        raise HTTPException(400, "This link request expired or was already used")
    try:
        verifier = _fernet().decrypt(verifier_encrypted.encode(), ttl=TTL_SECONDS).decode()
        tokens = await oauth_service.exchange_code_for_tokens(
            provider, code, redirect_uri, verifier
        )
        claims = await oauth_service.validate_id_token(provider, tokens.get("id_token", ""))
        if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(
            claims["nonce"], nonce
        ):
            raise ValueError("Nonce mismatch")
        userinfo = await oauth_service.get_user_info(provider, tokens)
        if not userinfo.sub or userinfo.sub != claims.get("sub"):
            raise ValueError("Subject mismatch")
    except Exception:
        raise HTTPException(400, "The identity provider proof could not be verified") from None

    oauth_service.enforce_allowed_owner(db, provider, userinfo)

    # Network time must not extend the proof or a revoked/expired source session.
    user, _ = authenticated_session(db, token, lock=True)
    if security.utcnow() >= _utc(attempt.expires_at):
        raise HTTPException(400, "This link request expired")
    existing = db.scalar(
        select(models.UserOAuthAccount).where(
            models.UserOAuthAccount.provider_id == provider.id,
            models.UserOAuthAccount.provider_user_id == userinfo.sub,
        )
    )
    if existing:
        if existing.user_id != user.id:
            raise HTTPException(409, "This identity is already linked to another account")
        return  # Keep all existing metadata and history unchanged.
    db.add(
        models.UserOAuthAccount(
            user_id=user.id,
            provider_id=provider.id,
            provider_user_id=userinfo.sub,
            email=userinfo.email,
            name=userinfo.name,
            picture_url=userinfo.picture,
            profile_sync_allowed=False,
        )
    )
    db.add(
        models.AuditLog(
            action=models.AuditAction.OAUTH_ACCOUNT_LINKED,
            actor_user_id=user.id,
            target_user_id=user.id,
            details={
                "provider": provider.name,
                "provider_user_id": userinfo.sub,
                "method": "explicit_cp_session",
            },
        )
    )
    try:
        db.commit()  # Link and audit are one transaction; the old subject is never touched.
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "This identity was already linked; start again") from None
