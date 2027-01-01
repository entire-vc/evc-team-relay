"""User-facing SSR pages for Device Flow (/connect) and token management (/account/tokens)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import timedelta, timezone
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from slowapi import Limiter
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import deps
from app.core import security
from app.core.config import get_settings
from app.core.http import get_client_ip
from app.core.ratelimit import rate_limit_key
from app.db import models
from app.db.session import get_db
from app.services import (
    audit_service,
    auth_service,
    device_auth_service,
    instance_settings_service,
    oauth_link_service,
    oauth_service,
    posthog_service,
    session_service,
    totp_service,
)
from app.utils.url import (
    ACCOUNT_B2B_URL,
    ACCOUNT_OAUTH_HEADERS,
    build_connect_oauth_url,
    get_base_url,
    sanitize_account_return_path,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["connect-ui"])
templates = Jinja2Templates(directory="app/templates")
limiter = Limiter(key_func=rate_limit_key)

USER_SESSION_COOKIE = "user_session"
CONNECT_2FA_PENDING_COOKIE = "connect_2fa_pending"
CONNECT_CSRF_COOKIE = "connect_csrf"
USER_SESSION_MAX_AGE = 3600  # 1 hour


def _is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if request.headers.get("x-forwarded-proto") == "https":
        return True
    settings = get_settings()
    return (settings.control_plane_public_url or "").startswith("https://")


def _sanitize_return_path(raw: str | None, default: str = "/connect") -> str:
    """Allow only known local browser-session destinations."""
    if not raw:
        return default
    if any(ch in raw for ch in ("\r", "\n", "\\")):
        return default
    if raw.startswith("/account"):
        return sanitize_account_return_path(raw) or default
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return default
    if parsed.scheme or parsed.netloc:
        return default
    path = parsed.path
    if path != "/connect" and not path.startswith("/connect/"):
        return default
    return f"{path}?{parsed.query}" if parsed.query else path


def _get_current_user_from_cookie(request: Request, db: Session) -> models.User | None:
    token = request.cookies.get(USER_SESSION_COOKIE)
    if not token:
        return None
    try:
        return deps.get_current_user(db, token)
    except HTTPException:
        return None


def _get_or_create_csrf_token(request: Request) -> str:
    existing = request.cookies.get(CONNECT_CSRF_COOKIE)
    if existing and len(existing) >= 32:
        return existing
    return secrets.token_hex(32)


def _set_csrf_cookie(
    response: HTMLResponse | RedirectResponse,
    request: Request,
    token: str,
) -> None:
    response.set_cookie(
        key=CONNECT_CSRF_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_is_secure_request(request),
        max_age=USER_SESSION_MAX_AGE,
        path="/",
    )


def _verify_csrf(request: Request, csrf_token: str | None) -> None:
    cookie_token = request.cookies.get(CONNECT_CSRF_COOKIE)
    if not cookie_token or not csrf_token or not hmac.compare_digest(cookie_token, csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token",
        )


def _get_branding(db: Session) -> dict | None:
    try:
        return instance_settings_service.get_branding(db)
    except Exception:
        return None


def _build_oauth_providers(
    request: Request,
    db: Session,
    next_path: str,
) -> list[dict[str, str]]:
    providers = oauth_service.get_oauth_providers(db)
    safe_next = _sanitize_return_path(next_path)
    return _oauth_provider_links(request, providers, safe_next)


def _oauth_provider_links(
    request: Request,
    providers: list[models.OAuthProvider],
    next_path: str,
) -> list[dict[str, str]]:
    base_url = get_base_url(request)
    attribution = posthog_service.utm_query_suffix(request.query_params)
    return [
        {
            "name": p.name,
            "display_name": p.name.title(),
            "authorize_url": build_connect_oauth_url(base_url, p.name, next_path) + attribution,
        }
        for p in providers
    ]


def _account_oauth_options(
    request: Request, db: Session, next_path: str
) -> tuple[list[dict[str, str]], RedirectResponse | None]:
    try:
        providers = oauth_service.get_oauth_providers(db)
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Could not load OAuth providers for account sign-in")
        return [], None

    available = [
        provider for provider in providers if oauth_service.is_provider_configured(provider)
    ]
    if (
        len(providers) == 1
        and available
        and available[0].name == "casdoor"
        and not get_settings().account_password_login_enabled
        and "error" not in request.query_params
        and request.query_params.get("logged_out") != "1"
    ):
        attribution = posthog_service.utm_query_suffix(request.query_params)
        return [], RedirectResponse(
            f"/v1/auth/oauth/casdoor/login?next={quote(next_path, safe='')}{attribution}",
            status_code=303,
            headers=ACCOUNT_OAUTH_HEADERS,
        )
    return _oauth_provider_links(request, available, next_path), None


def _render_html(
    request: Request,
    template_name: str,
    context: dict,
    *,
    db: Session,
    csrf_token: str,
    status_code: int = 200,
    no_store: bool = False,
) -> HTMLResponse:
    ctx = dict(context)
    ctx.setdefault("request", request)
    ctx.setdefault("csrf_token", csrf_token)
    ctx.setdefault("branding", _get_branding(db))
    response = templates.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
        status_code=status_code,
    )
    _set_csrf_cookie(response, request, csrf_token)
    if no_store:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


def _issue_user_session(
    request: Request,
    db: Session,
    user: models.User,
    redirect_to: str,
    *,
    source_session_id: uuid.UUID | None = None,
) -> RedirectResponse:
    if source_session_id is None:
        # A fresh password (and, if configured, second factor) was verified.
        source, _ = session_service.create_session(
            db,
            user.id,
            device_name="CP browser",
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
        )
        source.expires_at = security.utcnow() + timedelta(seconds=USER_SESSION_MAX_AGE)
    else:
        source = db.get(
            models.UserSession, source_session_id, populate_existing=True, with_for_update=True
        )
        expiry = source.expires_at if source else security.utcnow()
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if not source or source.user_id != user.id or expiry <= security.utcnow():
            raise HTTPException(401, "An independently authenticated CP session is required")
    token = security.create_access_token(
        str(user.id), expires_minutes=USER_SESSION_MAX_AGE // 60, session_id=str(source.id)
    )
    auth_service.log_login(
        db,
        user,
        get_client_ip(request),
        request.headers.get("user-agent"),
    )
    response = RedirectResponse(_sanitize_return_path(redirect_to), status_code=302)
    response.set_cookie(
        key=USER_SESSION_COOKIE,
        value=token,
        httponly=True,
        max_age=USER_SESSION_MAX_AGE,
        samesite="lax",
        secure=_is_secure_request(request),
        path="/",
    )
    response.delete_cookie(CONNECT_2FA_PENDING_COOKIE, path="/")
    return response


def _get_owned_shares(db: Session, user_id: uuid.UUID) -> list[models.Share]:
    """Strictly return shares owned by user_id (even when user.is_admin is True)."""
    return list(
        db.execute(
            select(models.Share)
            .where(models.Share.owner_user_id == user_id)
            .order_by(models.Share.created_at.desc())
        )
        .scalars()
        .all()
    )


def _get_active_owned_keys(
    db: Session,
    user_id: uuid.UUID,
) -> list[dict]:
    """Return active agent keys belonging strictly to shares owned by user_id."""
    now = security.utcnow()
    rows = db.execute(
        select(models.ShareAgentKey, models.Share)
        .join(models.Share, models.ShareAgentKey.share_id == models.Share.id)
        .where(
            models.Share.owner_user_id == user_id,
            models.ShareAgentKey.revoked_at.is_(None),
        )
        .order_by(models.ShareAgentKey.created_at.desc())
    ).all()

    items: list[dict] = []
    for key_row, share_row in rows:
        if key_row.expires_at is not None:
            exp = (
                key_row.expires_at.replace(tzinfo=timezone.utc)
                if key_row.expires_at.tzinfo is None
                else key_row.expires_at
            )
            if exp <= now:
                continue
        scopes = [s.strip() for s in key_row.scopes.split(",") if s.strip()]
        items.append(
            {
                "id": str(key_row.id),
                "label": key_row.label or "Untitled key",
                "share_id": str(share_row.id),
                "share_name": share_row.path or share_row.vault_name or "Root",
                "share_kind": share_row.kind.value,
                "scopes": scopes,
                "created_at": key_row.created_at,
                "last_used_at": key_row.last_used_at,
                "expires_at": key_row.expires_at,
            }
        )
    return items


@router.get("/connect", response_class=HTMLResponse)
def connect_page(
    request: Request,
    code: str | None = None,
    next: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Device Authorization Flow entry page: login if needed, then approve/deny."""
    csrf_token = _get_or_create_csrf_token(request)
    user = _get_current_user_from_cookie(request, db)

    if not user:
        if next:
            next_path = _sanitize_return_path(next)
        elif code:
            next_path = f"/connect?code={quote(code.strip(), safe='')}"
        else:
            next_path = "/connect"

        return _render_html(
            request,
            "connect/login.html",
            {
                "error": error,
                "next_path": next_path,
                "oauth_providers": _build_oauth_providers(request, db, next_path),
            },
            db=db,
            csrf_token=csrf_token,
            no_store=True,
        )

    if _sanitize_return_path(next) == ACCOUNT_B2B_URL:
        return RedirectResponse(ACCOUNT_B2B_URL, status_code=302)

    if not code or not code.strip():
        return _render_html(
            request,
            "connect/approve.html",
            {
                "user": user,
                "state": "enter_code",
                "error": error,
            },
            db=db,
            csrf_token=csrf_token,
            no_store=True,
        )

    normalized_code = device_auth_service.normalize_user_code(code)
    session_row = device_auth_service.get_pending_session_by_user_code(db, normalized_code)
    if session_row is None:
        return _render_html(
            request,
            "connect/approve.html",
            {
                "user": user,
                "state": "invalid_code",
                "user_code": normalized_code,
                "error": "This authorization code is invalid, expired, or has already been used.",
            },
            db=db,
            csrf_token=csrf_token,
            status_code=404,
            no_store=True,
        )

    owned_shares = _get_owned_shares(db, user.id)
    default_scope_mode = "read" if session_row.requested_scopes == "read" else "read_write"

    return _render_html(
        request,
        "connect/approve.html",
        {
            "user": user,
            "state": "confirm",
            "device_session": session_row,
            "user_code": session_row.user_code,
            "shares": owned_shares,
            "default_scope_mode": default_scope_mode,
            "error": error,
        },
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.post("/connect/login", response_class=HTMLResponse)
@limiter.limit("10/minute")
def connect_login_submit(
    request: Request,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    next_path: Annotated[str, Form(alias="next")] = "/connect",
    db: Session = Depends(get_db),
):
    """Process email/password login for /connect and /account/tokens."""
    _verify_csrf(request, csrf_token)
    safe_next = _sanitize_return_path(next_path)

    try:
        user = auth_service.authenticate_user(db, email, password)
    except HTTPException:
        user = None

    if not user or not user.is_active:
        return _render_html(
            request,
            "connect/login.html",
            {
                "error": "Invalid email or password.",
                "email": email,
                "next_path": safe_next,
                "oauth_providers": _build_oauth_providers(request, db, safe_next),
            },
            db=db,
            csrf_token=csrf_token,
            status_code=401,
            no_store=True,
        )

    if user.totp_enabled:
        pending_token = auth_service.create_admin_2fa_pending_token(db, user.id)
        response = RedirectResponse(
            f"/connect/2fa?next={quote(safe_next, safe='')}",
            status_code=302,
        )
        response.set_cookie(
            key=CONNECT_2FA_PENDING_COOKIE,
            value=pending_token,
            httponly=True,
            max_age=auth_service.ADMIN_2FA_PENDING_TOKEN_EXPIRE_MINUTES * 60,
            samesite="lax",
            secure=_is_secure_request(request),
            path="/",
        )
        return response

    return _issue_user_session(request, db, user, safe_next)


@router.get("/connect/oauth/complete", response_class=HTMLResponse)
def connect_oauth_complete(
    request: Request,
    next: str | None = None,
    db: Session = Depends(get_db),
):
    """Bridge a completed OAuth login into a user_session cookie (enforcing 2FA if enabled)."""
    safe_next = _sanitize_return_path(next)
    token = request.cookies.get("invite_token")
    user = None
    if token:
        try:
            user, _ = oauth_link_service.authenticated_session(db, token)
        except HTTPException:
            user = None

    if not user or not user.is_active:
        response = RedirectResponse(
            f"/connect?next={quote(safe_next, safe='')}"
            "&error=OAuth+login+failed.+Please+try+again.",
            status_code=302,
        )
        response.delete_cookie("invite_token", path="/")
        return response

    source_id = uuid.UUID(security.decode_access_token(token)["session_id"])
    if user.totp_enabled:
        pending_token = auth_service.create_admin_2fa_pending_token(
            db, user.id, source_session_id=source_id
        )
        response = RedirectResponse(
            f"/connect/2fa?next={quote(safe_next, safe='')}",
            status_code=302,
        )
        response.set_cookie(
            key=CONNECT_2FA_PENDING_COOKIE,
            value=pending_token,
            httponly=True,
            max_age=auth_service.ADMIN_2FA_PENDING_TOKEN_EXPIRE_MINUTES * 60,
            samesite="lax",
            secure=_is_secure_request(request),
            path="/",
        )
        response.delete_cookie("invite_token", path="/")
        return response

    response = _issue_user_session(request, db, user, safe_next, source_session_id=source_id)
    response.delete_cookie("invite_token", path="/")
    return response


@router.get("/connect/2fa", response_class=HTMLResponse)
def connect_2fa_page(
    request: Request,
    next: str | None = None,
    db: Session = Depends(get_db),
):
    """Show the TOTP 2FA verification form for /connect."""
    safe_next = _sanitize_return_path(next)
    pending_token = request.cookies.get(CONNECT_2FA_PENDING_COOKIE)
    user = auth_service.validate_admin_2fa_pending_token(db, pending_token or "")
    if not user:
        response = RedirectResponse(
            f"/connect?next={quote(safe_next, safe='')}"
            "&error=Session+expired%2C+please+sign+in+again.",
            status_code=302,
        )
        response.delete_cookie(CONNECT_2FA_PENDING_COOKIE, path="/")
        return response

    csrf_token = _get_or_create_csrf_token(request)
    return _render_html(
        request,
        "connect/login_2fa.html",
        {"next_path": safe_next},
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.post("/connect/2fa", response_class=HTMLResponse)
@limiter.limit("10/minute")
def connect_2fa_submit(
    request: Request,
    totp_code: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    next_path: Annotated[str, Form(alias="next")] = "/connect",
    db: Session = Depends(get_db),
):
    """Verify TOTP code and issue user_session cookie."""
    _verify_csrf(request, csrf_token)
    safe_next = _sanitize_return_path(next_path)

    pending_token = request.cookies.get(CONNECT_2FA_PENDING_COOKIE)
    user = auth_service.validate_admin_2fa_pending_token(db, pending_token or "")
    if not user:
        response = RedirectResponse(
            f"/connect?next={quote(safe_next, safe='')}"
            "&error=Session+expired%2C+please+sign+in+again.",
            status_code=302,
        )
        response.delete_cookie(CONNECT_2FA_PENDING_COOKIE, path="/")
        return response

    if not user.totp_enabled:
        auth_service.mark_admin_2fa_pending_token_used(db, pending_token)
        return _issue_user_session(
            request,
            db,
            user,
            safe_next,
            source_session_id=auth_service.pending_2fa_source_session_id(pending_token),
        )

    is_valid, was_backup = totp_service.verify_user_totp(db, user.id, totp_code)
    if not is_valid:
        return _render_html(
            request,
            "connect/login_2fa.html",
            {"error": "Invalid code. Please try again.", "next_path": safe_next},
            db=db,
            csrf_token=csrf_token,
            status_code=401,
            no_store=True,
        )

    auth_service.mark_admin_2fa_pending_token_used(db, pending_token)
    if was_backup:
        audit_service.log_action(
            db=db,
            action=models.AuditAction.TOTP_BACKUP_USED,
            actor_user_id=user.id,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
        db.commit()

    return _issue_user_session(
        request,
        db,
        user,
        safe_next,
        source_session_id=auth_service.pending_2fa_source_session_id(pending_token),
    )


@router.post("/connect/logout", response_class=RedirectResponse)
def connect_logout(
    request: Request,
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Log out of user web session."""
    _verify_csrf(request, csrf_token)
    user = _get_current_user_from_cookie(request, db)
    if user:
        try:
            claims = security.decode_access_token(request.cookies.get(USER_SESSION_COOKIE, ""))
            if claims.get("session_id"):
                session = db.get(models.UserSession, uuid.UUID(claims["session_id"]))
                if session and session.user_id == user.id:
                    db.delete(session)
            auth_service.log_logout(
                db,
                user,
                get_client_ip(request),
                request.headers.get("user-agent"),
            )
        except Exception:
            pass
    response = RedirectResponse("/connect", status_code=302)
    response.delete_cookie(USER_SESSION_COOKIE, path="/")
    response.delete_cookie(CONNECT_2FA_PENDING_COOKIE, path="/")
    return response


@router.post("/connect/approve", response_class=HTMLResponse)
def connect_approve(
    request: Request,
    user_code: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    scope_mode: Annotated[str, Form()] = "read_write",
    access_mode: Annotated[str, Form()] = "selected",
    share_ids: Annotated[list[str] | None, Form()] = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Approve a pending device authorization request."""
    _verify_csrf(request, csrf_token)
    user = _get_current_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(
            f"/connect?code={quote(user_code.strip(), safe='')}",
            status_code=302,
        )

    normalized_code = device_auth_service.normalize_user_code(user_code)
    session_row = device_auth_service.get_pending_session_by_user_code(db, normalized_code)
    if session_row is None:
        return _render_html(
            request,
            "connect/approve.html",
            {
                "user": user,
                "state": "invalid_code",
                "user_code": normalized_code,
                "error": "This authorization code is invalid, expired, or has already been used.",
            },
            db=db,
            csrf_token=csrf_token,
            status_code=410,
            no_store=True,
        )

    owned_shares = _get_owned_shares(db, user.id)
    owned_by_id = {str(s.id): s for s in owned_shares}

    if access_mode == "all":
        selected_shares = owned_shares
    else:
        requested_ids = share_ids or []
        selected_shares = []
        for sid in requested_ids:
            if sid not in owned_by_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cannot authorize shares that you do not own",
                )
            selected_shares.append(owned_by_id[sid])

    if scope_mode == "read":
        scopes = ["read"]
    elif scope_mode in ("read_write", "read+write"):
        scopes = ["read", "write"]
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid scope_mode",
        )

    try:
        device_auth_service.approve_device_session(
            db,
            session_row=session_row,
            user=user,
            selected_shares=selected_shares,
            scopes=scopes,
            client_ip=get_client_ip(request),
        )
    except device_auth_service.DeviceApprovalError as exc:
        return _render_html(
            request,
            "connect/approve.html",
            {
                "user": user,
                "state": "confirm",
                "device_session": session_row,
                "user_code": session_row.user_code,
                "shares": owned_shares,
                "default_scope_mode": scope_mode,
                "error": exc.message,
            },
            db=db,
            csrf_token=csrf_token,
            status_code=exc.status_code,
            no_store=True,
        )

    return _render_html(
        request,
        "connect/approve.html",
        {
            "user": user,
            "state": "approved",
            "device_session": session_row,
            "approved_share_count": len(selected_shares),
            "approved_scopes": scopes,
        },
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.post("/connect/deny", response_class=HTMLResponse)
def connect_deny(
    request: Request,
    user_code: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Deny a pending device authorization request."""
    _verify_csrf(request, csrf_token)
    user = _get_current_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(
            f"/connect?code={quote(user_code.strip(), safe='')}",
            status_code=302,
        )

    normalized_code = device_auth_service.normalize_user_code(user_code)
    session_row = device_auth_service.get_pending_session_by_user_code(db, normalized_code)
    if session_row is None:
        return _render_html(
            request,
            "connect/approve.html",
            {
                "user": user,
                "state": "invalid_code",
                "user_code": normalized_code,
                "error": "This authorization code is invalid, expired, or has already been used.",
            },
            db=db,
            csrf_token=csrf_token,
            status_code=410,
            no_store=True,
        )

    device_auth_service.deny_device_session(
        db,
        session_row=session_row,
        user=user,
        client_ip=get_client_ip(request),
    )
    return _render_html(
        request,
        "connect/approve.html",
        {
            "user": user,
            "state": "denied",
            "device_session": session_row,
        },
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.get("/account/tokens", response_class=HTMLResponse)
def account_tokens_page(
    request: Request,
    revoked: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    """List active agent keys across the signed-in user's owned shares."""
    user = _get_current_user_from_cookie(request, db)
    if not user:
        _, redirect = _account_oauth_options(request, db, "/account/tokens")
        if redirect:
            return redirect
        return RedirectResponse("/connect?next=/account/tokens", status_code=302)

    csrf_token = _get_or_create_csrf_token(request)
    owned_shares = _get_owned_shares(db, user.id)
    active_keys = _get_active_owned_keys(db, user.id)

    flash_message = "Agent key revoked." if revoked else None
    return _render_html(
        request,
        "connect/account_tokens.html",
        {
            "is_ru": get_settings().billing_service_id == "relay-ru",
            "user": user,
            "shares": owned_shares,
            "keys": active_keys,
            "flash_message": flash_message,
            "error": error,
        },
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.post("/account/tokens/create", response_class=HTMLResponse)
@limiter.limit("30/hour")
def account_tokens_create(
    request: Request,
    share_id: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    label: Annotated[str | None, Form()] = None,
    scope_mode: Annotated[str, Form()] = "read_write",
    db: Session = Depends(get_db),
):
    """Manually create an agent key for one of the user's owned shares (one-time display)."""
    _verify_csrf(request, csrf_token)
    user = _get_current_user_from_cookie(request, db)
    if not user:
        return RedirectResponse("/connect?next=/account/tokens", status_code=302)

    try:
        share_uuid = uuid.UUID(share_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid share_id")

    share = db.execute(
        select(models.Share).where(
            models.Share.id == share_uuid,
            models.Share.owner_user_id == user.id,
        )
    ).scalar_one_or_none()
    if share is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Share not found or not owned by current user",
        )

    if scope_mode == "read":
        scopes = ["read"]
    elif scope_mode in ("read_write", "read+write"):
        scopes = ["read", "write"]
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid scope_mode",
        )

    cleaned_label = (label or "").strip()[:255] or "Manual key"
    settings = get_settings()
    active_count = db.execute(
        select(func.count()).where(
            models.ShareAgentKey.share_id == share.id,
            models.ShareAgentKey.revoked_at.is_(None),
        )
    ).scalar_one()
    if active_count >= settings.agent_key_max_per_share:
        return _render_html(
            request,
            "connect/account_tokens.html",
            {
                "is_ru": settings.billing_service_id == "relay-ru",
                "user": user,
                "shares": _get_owned_shares(db, user.id),
                "keys": _get_active_owned_keys(db, user.id),
                "key_limit": settings.agent_key_max_per_share,
                "error": (
                    f"Share has reached the maximum of {settings.agent_key_max_per_share} "
                    "active agent keys."
                ),
            },
            db=db,
            csrf_token=csrf_token,
            status_code=409,
            no_store=True,
        )

    now = security.utcnow()
    raw_key = "tr_agent_" + secrets.token_hex(24)
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    agent_key = models.ShareAgentKey(
        share_id=share.id,
        key_hash=key_hash,
        label=cleaned_label,
        scopes=",".join(scopes),
        created_by=user.id,
        expires_at=now + timedelta(days=settings.agent_key_default_ttl_days),
    )
    db.add(agent_key)
    db.commit()

    logger.info(
        "agent_key.created",
        extra={
            "event": "agent_key.created",
            "key_id": str(agent_key.id),
            "share_id": str(share.id),
            "created_by": str(user.id),
            "label": cleaned_label,
            "scopes": agent_key.scopes,
            "source": "account_tokens_ui",
            "ip": get_client_ip(request),
        },
    )

    return _render_html(
        request,
        "connect/account_tokens.html",
        {
            "is_ru": settings.billing_service_id == "relay-ru",
            "user": user,
            "shares": _get_owned_shares(db, user.id),
            "keys": _get_active_owned_keys(db, user.id),
            "created_key": raw_key,
            "created_key_label": cleaned_label,
            "created_key_share": share.path or share.vault_name or "Root",
        },
        db=db,
        csrf_token=csrf_token,
        no_store=True,
    )


@router.post("/account/tokens/{key_id}/revoke", response_class=RedirectResponse)
def account_tokens_revoke(
    key_id: str,
    request: Request,
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Revoke an agent key belonging to one of the user's owned shares."""
    _verify_csrf(request, csrf_token)
    user = _get_current_user_from_cookie(request, db)
    if not user:
        return RedirectResponse("/connect?next=/account/tokens", status_code=302)

    try:
        key_uuid = uuid.UUID(key_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid key_id")

    agent_key = db.execute(
        select(models.ShareAgentKey)
        .join(models.Share, models.ShareAgentKey.share_id == models.Share.id)
        .where(
            models.ShareAgentKey.id == key_uuid,
            models.Share.owner_user_id == user.id,
        )
    ).scalar_one_or_none()
    if agent_key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent key not found",
        )

    if agent_key.revoked_at is None:
        agent_key.revoked_at = security.utcnow()
        audit_service.log_action(
            db=db,
            action=models.AuditAction.SESSION_REVOKED,
            actor_user_id=user.id,
            target_share_id=agent_key.share_id,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            details={
                "event": "agent_key.revoked_ui",
                "key_id": str(agent_key.id),
                "label": agent_key.label,
            },
        )
        db.commit()

        logger.info(
            "agent_key.revoked",
            extra={
                "event": "agent_key.revoked",
                "key_id": str(agent_key.id),
                "share_id": str(agent_key.share_id),
                "revoked_by": str(user.id),
                "source": "account_tokens_ui",
                "ip": get_client_ip(request),
            },
        )

    return RedirectResponse("/account/tokens?revoked=1", status_code=302)
