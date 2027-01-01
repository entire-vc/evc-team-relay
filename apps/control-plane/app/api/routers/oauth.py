"""OAuth/OIDC authentication endpoints."""

from __future__ import annotations

import logging
import uuid
from urllib.parse import quote, unquote

import httpx
from authlib.integrations.base_client import OAuthError
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.http import get_client_ip
from app.core.metrics import OAUTH_LOGINS_TOTAL
from app.db import models
from app.db.session import get_db
from app.schemas import oauth as oauth_schema
from app.services import (
    audit_service,
    invite_service,
    oauth_link_service,
    oauth_service,
    session_service,
)
from app.services.notification_service import get_notification_service
from app.utils.url import (
    ACCOUNT_OAUTH_HEADERS,
    build_connect_oauth_return_url,
    get_base_url,
    sanitize_account_return_path,
)

router = APIRouter(prefix="/auth/oauth", tags=["oauth"])
logger = logging.getLogger(__name__)


def _account_oauth_error(
    error: oauth_schema.AccountOAuthError, next_path: str = "/account/"
) -> RedirectResponse:
    destination = f"/account/?error={error}"
    if next_path != "/account/":
        destination += f"&next={quote(next_path, safe='')}"
    return RedirectResponse(
        destination,
        status_code=status.HTTP_303_SEE_OTHER,
        headers=ACCOUNT_OAUTH_HEADERS,
    )


def _account_oauth_destination(base_url: str, return_url: str | None) -> str | None:
    prefix = build_connect_oauth_return_url(base_url, "")
    if not return_url or not return_url.startswith(prefix):
        return None
    next_path = sanitize_account_return_path(unquote(return_url[len(prefix) :]))
    if next_path and return_url == build_connect_oauth_return_url(base_url, next_path):
        return next_path
    return None


def _signup_invite_id(
    db: Session, base_url: str, return_url: str | None, email: str
) -> uuid.UUID | None:
    prefix = f"{base_url}/invite/"
    if not return_url or not return_url.startswith(prefix) or not return_url.endswith("/page"):
        return None
    token = unquote(return_url[len(prefix) : -len("/page")])
    if return_url != f"{prefix}{quote(token, safe='')}/page":
        return None
    invite = invite_service.get_invite_by_token(db, token)
    if invite is None or not invite_service.validate_invite(invite)[0]:
        return None
    if invite.email and invite.email.strip().lower() != email.strip().lower():
        return None
    return invite.id


@router.get("/providers", response_model=list[oauth_schema.OAuthProviderInfo])
def list_providers(db: Session = Depends(get_db)) -> list[oauth_schema.OAuthProviderInfo]:
    """List available OAuth providers for login UI.

    Returns:
        List of OAuth providers with their authorization URLs.
    """
    get_settings()
    providers = oauth_service.get_oauth_providers(db)

    result = []
    for provider in providers:
        # Generate authorize URL template (without state, just for display)
        authorize_url_base = f"{provider.issuer_url.rstrip('/')}/login/oauth/authorize"

        result.append(
            oauth_schema.OAuthProviderInfo(
                name=provider.name,
                display_name=provider.name.title(),
                authorize_url=authorize_url_base,
            )
        )

    return result


@router.get("/{provider}/authorize", response_model=None)
def authorize(
    provider: str,
    redirect_uri: str,
    request: Request,
    db: Session = Depends(get_db),
    return_url: str | None = None,
    utm_campaign: str | None = None,
    utm_source: str | None = None,
    utm_medium: str | None = None,
):
    """Initiate OAuth flow.

    For browser clients: returns 302 redirect to provider authorization page.
    For programmatic clients (Accept: application/json): returns JSON with authorize URL.

    Args:
        provider: OAuth provider name (e.g., 'casdoor')
        redirect_uri: Callback URI after OAuth completes
        return_url: Optional URL to redirect to after OAuth callback
        request: FastAPI request (for Accept header)
        db: Database session

    Returns:
        Redirect to OAuth provider or JSON with authorize URL
    """
    # Get provider config
    provider_obj = oauth_service.get_oauth_provider(db, provider)

    # Normalize redirect_uri to HTTPS if behind proxy
    # This ensures Casdoor gets the correct HTTPS callback URL
    # BUT: do NOT change localhost/127.0.0.1 - they MUST stay HTTP
    forwarded_proto = request.headers.get("x-forwarded-proto")
    is_localhost = "localhost" in redirect_uri or "127.0.0.1" in redirect_uri
    if forwarded_proto == "https" and redirect_uri.startswith("http://") and not is_localhost:
        redirect_uri = redirect_uri.replace("http://", "https://", 1)

    # Normalize return_url to HTTPS if behind proxy
    if return_url and forwarded_proto == "https" and return_url.startswith("http://"):
        return_url = return_url.replace("http://", "https://", 1)

    # Generate authorize URL with PKCE (includes return_url in state if provided)
    authorize_url, state_token = oauth_service.generate_authorize_url(
        db,
        provider_obj,
        redirect_uri,
        return_url=return_url,
        utm_campaign=utm_campaign,
        utm_source=utm_source,
        utm_medium=utm_medium,
    )

    # Check if client wants JSON response
    accept_header = request.headers.get("accept", "")
    if "application/json" in accept_header:
        return oauth_schema.OAuthAuthorizeResponse(
            authorize_url=authorize_url,
            state=state_token,
        )

    # Default: redirect user to OAuth provider
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)


@router.get("/{provider}/login", include_in_schema=False)
def account_login(
    provider: str,
    request: Request,
    next: str | None = None,
    db: Session = Depends(get_db),
    utm_campaign: str | None = None,
    utm_source: str | None = None,
    utm_medium: str | None = None,
):
    """Start browser OAuth with a server-selected callback and local account destination."""
    next_path = sanitize_account_return_path(next) or "/account/"
    try:
        provider_obj = oauth_service.get_oauth_provider(db, provider)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        return _account_oauth_error(oauth_schema.AccountOAuthError.SIGN_IN_FAILED, next_path)
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Could not load OAuth provider for account sign-in")
        return _account_oauth_error(oauth_schema.AccountOAuthError.SIGN_IN_FAILED, next_path)
    if not oauth_service.is_provider_configured(provider_obj):
        return _account_oauth_error(oauth_schema.AccountOAuthError.SIGN_IN_FAILED, next_path)

    base_url = get_base_url(request)
    callback_url = f"{base_url}/v1/auth/oauth/{quote(provider_obj.name, safe='')}/callback"
    authorize_url, _ = oauth_service.generate_authorize_url(
        db,
        provider_obj,
        callback_url,
        return_url=build_connect_oauth_return_url(base_url, next_path),
        utm_campaign=utm_campaign,
        utm_source=utm_source,
        utm_medium=utm_medium,
    )
    return RedirectResponse(
        authorize_url, status_code=status.HTTP_302_FOUND, headers=ACCOUNT_OAUTH_HEADERS
    )


@router.get("/{provider}/callback")
async def callback(
    provider: str,
    state: str,
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = None,
):
    """OAuth callback handler - exchanges code for tokens.

    Args:
        provider: OAuth provider name
        code: Authorization code from OAuth provider
        state: State parameter (contains PKCE verifier and optional return_url)
        request: FastAPI request
        db: Database session

    Returns:
        If return_url is present: Redirects to return_url with invite_token cookie
        Otherwise: Returns JSON with access token, refresh token, and user info
    """
    if code is not None and state.startswith(oauth_link_service.STATE_PREFIX):
        provider_obj = oauth_service.get_oauth_provider(db, provider)
        try:
            await oauth_link_service.complete(
                db, request.cookies.get("user_session"), provider_obj, state, code
            )
        except oauth_service.OAuthOwnerNotAllowed:
            result = "failed"
        except HTTPException as exc:
            result = "conflict" if exc.status_code == 409 else "failed"
        else:
            result = "linked"
        return RedirectResponse(
            f"/account/?result={result}",
            status_code=303,
            headers=ACCOUNT_OAUTH_HEADERS,
        )

    try:
        state_data = oauth_service.consume_sign_in_state(db, provider, state)
    except HTTPException:
        if code is not None:
            raise
        state_data = None

    account_next = (
        _account_oauth_destination(get_base_url(request), state_data.return_url)
        if state_data is not None
        else None
    )
    if code is None:
        if account_next:
            # Providers may return an error with state in place of the authorization code.
            return _account_oauth_error(oauth_schema.AccountOAuthError.SIGN_IN_FAILED, account_next)
        raise RequestValidationError(
            [{"type": "missing", "loc": ("query", "code"), "msg": "Field required", "input": None}]
        )

    assert state_data is not None
    try:
        return await _complete_sign_in(provider, code, state_data, request, db)
    except oauth_service.OAuthOwnerNotAllowed:
        OAUTH_LOGINS_TOTAL.labels(provider=provider, status="failure").inc()
        error = oauth_schema.AccountOAuthError.OWNER_NOT_ALLOWED
        if account_next:
            return _account_oauth_error(error, account_next)
        return JSONResponse(
            {
                "error": {
                    "code": error,
                    "message": (
                        "You are signed in with a Casdoor admin account. "
                        "Open the account portal in a separate browser window or profile "
                        "without the Casdoor admin session."
                    ),
                    "request_id": getattr(request.state, "request_id", None),
                },
            },
            status_code=status.HTTP_403_FORBIDDEN,
            headers=ACCOUNT_OAUTH_HEADERS,
        )
    except HTTPException as exc:
        if not account_next or exc.status_code >= 500:
            raise
        error = (
            oauth_schema.AccountOAuthError.ACCOUNT_CONFLICT
            if exc.status_code == status.HTTP_409_CONFLICT
            else oauth_schema.AccountOAuthError.SIGN_IN_FAILED
        )
        return _account_oauth_error(error, account_next)
    except (OAuthError, httpx.HTTPError):
        if not account_next:
            raise
        return _account_oauth_error(oauth_schema.AccountOAuthError.SIGN_IN_FAILED, account_next)


async def _complete_sign_in(
    provider: str,
    code: str,
    state_data: oauth_schema.OAuthStateData,
    request: Request,
    db: Session,
):
    settings = get_settings()

    # Get provider config
    provider_obj = oauth_service.get_oauth_provider(db, provider)

    # Exchange authorization code for tokens
    token_response = await oauth_service.exchange_code_for_tokens(
        provider_obj,
        code=code,
        redirect_uri=state_data.redirect_uri,
        code_verifier=state_data.code_verifier,
    )

    # Get user info from OAuth provider (email_verified comes from the
    # validated id_token inside token_response, never from userinfo — #f1e6f0dc)
    userinfo = await oauth_service.get_user_info(provider_obj, token_response)
    oauth_service.enforce_allowed_owner(db, provider_obj, userinfo)

    # Find or create user
    user = oauth_service.find_user_by_oauth(db, provider_obj.id, userinfo.sub)

    if not user:
        # Check if user exists with this email
        user = oauth_service.find_user_by_email(db, userinfo.email)

        if user:
            # SECURITY (#b69988f1): email-match linking is off unless the
            # operator explicitly enables it. Some identity providers let a
            # user mark their own email as verified, which makes the
            # id_token claim below untrustworthy. Refuse regardless of
            # email_verified when the flag is off.
            if not settings.oauth_link_existing_by_email:
                deny_reason: str | None = "email_linking_disabled"
            elif not userinfo.email_verified:
                deny_reason = "email_not_verified"
            else:
                deny_reason = None

            if deny_reason is not None:
                # SECURITY (#f1e6f0dc): do NOT link an unverified external
                # identity to an existing account just because the email
                # matches — that's exactly the account-takeover path this
                # gate exists to close. Refuse explicitly here, BEFORE ever
                # reaching auto_register below: falling through would hit
                # users.email's unique constraint and surface as an opaque
                # 409 from the generic integrity-error handler, which
                # explains nothing to the person hitting it.
                OAUTH_LOGINS_TOTAL.labels(provider=provider, status="failure").inc()
                audit_service.log_action(
                    db=db,
                    action=models.AuditAction.OAUTH_ACCOUNT_LINK_DENIED,
                    actor_user_id=None,
                    target_user_id=user.id,
                    details={
                        "provider": provider,
                        "provider_user_id": userinfo.sub,
                        "email": userinfo.email,
                        "reason": deny_reason,
                    },
                )
                db.commit()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "An account with this email already exists with a different sign-in "
                        "method. Contact support@entire.vc for help."
                    ),
                )

            # Link OAuth account to existing user
            oauth_service.link_oauth_account(
                db,
                user_id=user.id,
                provider_id=provider_obj.id,
                provider_user_id=userinfo.sub,
                email=userinfo.email,
                name=userinfo.name,
                picture_url=userinfo.picture,
            )

            # Sync user info from IAM
            sync_updated, sync_changes = oauth_service.sync_user_info(db, user, userinfo)

            # Log account linking
            audit_service.log_action(
                db=db,
                action=models.AuditAction.OAUTH_ACCOUNT_LINKED,
                actor_user_id=user.id,
                details={
                    "provider": provider,
                    "provider_user_id": userinfo.sub,
                    "groups": userinfo.groups,
                    "sync_changes": sync_changes if sync_updated else None,
                },
            )
        elif provider_obj.auto_register:
            # Auto-register new user with group-based admin role
            user = oauth_service.create_user_from_oauth(
                db,
                email=userinfo.email,
                name=userinfo.name,
                provider_id=provider_obj.id,
                provider_user_id=userinfo.sub,
                picture_url=userinfo.picture,
                groups=userinfo.groups,
                email_verified=userinfo.email_verified,
                utm_campaign=state_data.utm_campaign,
                utm_source=state_data.utm_source,
                utm_medium=state_data.utm_medium,
                signup_invite_id=_signup_invite_id(
                    db, get_base_url(request), state_data.return_url, userinfo.email
                ),
            )

            # Log user creation
            audit_service.log_action(
                db=db,
                action=models.AuditAction.USER_CREATED,
                actor_user_id=user.id,
                details={
                    "email": userinfo.email,
                    "oauth_provider": provider,
                    "groups": userinfo.groups,
                    "is_admin": user.is_admin,
                },
            )
        else:
            OAUTH_LOGINS_TOTAL.labels(provider=provider, status="failure").inc()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Auto-registration is disabled. Please contact administrator.",
            )
    else:
        # Recovery links authenticate only; IdP groups cannot elevate CP rights.
        sync_allowed = db.scalar(
            select(models.UserOAuthAccount.profile_sync_allowed).where(
                models.UserOAuthAccount.provider_id == provider_obj.id,
                models.UserOAuthAccount.provider_user_id == userinfo.sub,
            )
        )
        sync_updated, sync_changes = (
            oauth_service.sync_user_info(db, user, userinfo) if sync_allowed else (False, {})
        )

        # Log user info sync if changes were made
        if sync_updated:
            audit_service.log_action(
                db=db,
                action=models.AuditAction.USER_UPDATED,
                actor_user_id=user.id,
                target_user_id=user.id,
                details={
                    "source": "oauth_sync",
                    "provider": provider,
                    "groups": userinfo.groups,
                    "changes": sync_changes,
                },
            )

    # Check if user is active
    if not user.is_active:
        OAUTH_LOGINS_TOTAL.labels(provider=provider, status="failure").inc()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    # Create access token
    from app.core import security

    # Create session with refresh token
    session, refresh_token = session_service.create_session(
        db=db,
        user_id=user.id,
        device_name=f"OAuth ({provider})",
        user_agent=request.headers.get("user-agent"),
        ip_address=get_client_ip(request),
        expires_days=settings.refresh_token_expire_days,
    )
    access_token = security.create_access_token(str(user.id), session_id=str(session.id))

    OAUTH_LOGINS_TOTAL.labels(provider=provider, status="success").inc()

    # Log OAuth login
    audit_service.log_action(
        db=db,
        action=models.AuditAction.OAUTH_LOGIN,
        actor_user_id=user.id,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        details={
            "provider": provider,
            "provider_user_id": userinfo.sub,
        },
    )

    db.commit()

    # TR-16: OAuth was the only login path NOT sending the security-alert email
    # + session.created webhook after create_session() — password login (auth.py)
    # already does this. Same device_name passed to create_session() above.
    notification_service = get_notification_service()
    await notification_service.notify_session_created(
        db,
        user,
        f"OAuth ({provider})",
        get_client_ip(request),
        request.headers.get("user-agent"),
    )

    # If return_url is provided, redirect with cookie
    if hasattr(state_data, "return_url") and state_data.return_url:
        response = RedirectResponse(url=state_data.return_url, status_code=status.HTTP_302_FOUND)
        response.set_cookie(
            key="invite_token",
            value=access_token,
            httponly=True,
            max_age=86400,  # 24 hours
            samesite="lax",
        )
        return response

    # Otherwise, return JSON response
    return oauth_schema.OAuthCallbackResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        user_id=str(user.id),
        user_email=user.email,
        user_name=userinfo.name,
    )
