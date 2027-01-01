"""Browser account view using the same identity and billing contract as the plugin."""

import hashlib
import re
from typing import Annotated
from urllib.parse import quote, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.api.routers import billing, connect_ui
from app.clients.billing_client import BillingServiceError
from app.core.config import get_settings
from app.db import models
from app.db.session import get_db
from app.services import billing_service, oauth_link_service, oauth_service, posthog_service
from app.utils.url import ACCOUNT_B2B_URL, get_base_url, sanitize_account_return_path

router = APIRouter(prefix="/account", tags=["account-ui"])
_ATTEMPT_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_RU_AUTO_RENEW_PRICE_IDS = (
    "price_relay_ru_personal_month",
    "price_relay_ru_personal_year",
    "price_relay_ru_team_month",
    "price_relay_ru_team_year",
)
_RECEIPT_EMAIL_ERRORS = {
    billing_service.RECEIPT_EMAIL_REQUIRED: "Enter an email address for your receipt",
    billing_service.RECEIPT_EMAIL_INVALID: "Enter a valid email address for your receipt",
}


def _billing_error_response(
    exc: BillingServiceError | httpx.TransportError,
    fallback_detail: str,
    headers: dict[str, str],
) -> JSONResponse:
    """Map client-side 4xx billing errors through and mask upstream failures as 502."""
    if isinstance(exc, BillingServiceError) and 400 <= exc.status < 500:
        return JSONResponse({"detail": exc.message}, status_code=exc.status, headers=headers)
    return JSONResponse({"detail": fallback_detail}, status_code=502, headers=headers)


@router.post("/link")
@connect_ui.limiter.limit("5/minute")
def account_link(
    request: Request,
    provider_name: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    connect_ui._verify_csrf(request, csrf_token)
    provider = oauth_service.get_oauth_provider(db, provider_name)
    callback = f"{get_base_url(request)}/v1/auth/oauth/{quote(provider.name, safe='')}/callback"
    authorize_url = oauth_link_service.start(
        db, request.cookies.get("user_session"), provider, callback
    )
    return RedirectResponse(authorize_url, status_code=303, headers={"Cache-Control": "no-store"})


@router.get("", include_in_schema=False)
def account_redirect(request: Request):
    path = "/account/"
    if request.query_params.get("tab") == "b2b" and get_settings().billing_service_id == "relay-ru":
        path = "/account/billing"
    query = urlencode(request.query_params.multi_items())
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=302)


@router.get("/", response_class=HTMLResponse)
def account_page(request: Request, db: Session = Depends(get_db)):
    is_ru = get_settings().billing_service_id == "relay-ru"
    if is_ru and request.query_params.get("tab") == "b2b":
        return account_b2b_page(request, db)

    user = connect_ui._get_current_user_from_cookie(request, db)
    next_path = sanitize_account_return_path(request.query_params.get("next")) or "/account/"
    oauth_providers = []
    if not user:
        oauth_providers, redirect = connect_ui._account_oauth_options(request, db, next_path)
        if redirect:
            return redirect
    if user and request.query_params.get("checkout") == "returned":
        billing_service.invalidate_cache(billing_service.get_casdoor_id(db, user))
    checkout_enabled = _checkout_enabled()
    return connect_ui._render_html(
        request,
        "account/index.html",
        {
            "user": user,
            "show_sra": user is not None and user.sra_answer == posthog_service.SRA_PENDING,
            "is_ru": is_ru,
            "checkout_enabled": checkout_enabled,
            "auto_renew_price_ids": _ru_auto_renew_price_ids() if checkout_enabled else (),
            "returned": request.query_params.get("checkout") == "returned",
            "oauth_error": request.query_params.get("error"),
            "oauth_providers": oauth_providers,
            "password_login_url": _password_login_url(next_path),
        },
        db=db,
        csrf_token=connect_ui._get_or_create_csrf_token(request),
        no_store=True,
    )


@router.post("/sra")
def account_sra(
    request: Request,
    answer: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    user = connect_ui._get_current_user_from_cookie(request, db)
    if user is None:
        raise HTTPException(401, "Not authenticated")
    connect_ui._verify_csrf(request, csrf_token)
    if answer != posthog_service.SRA_SKIP and answer not in posthog_service.SRA_CATEGORIES:
        raise HTTPException(400, "Invalid survey answer")

    updated_user = db.scalar(
        update(models.User)
        .where(models.User.id == user.id, models.User.sra_answer == posthog_service.SRA_PENDING)
        .values(sra_answer=answer)
        .returning(models.User.id)
    )
    if updated_user is not None:
        posthog_service.track_sra_answer(db, updated_user, answer)
    db.commit()
    return RedirectResponse("/account/", status_code=303, headers={"Cache-Control": "no-store"})


@router.get("/billing", response_class=HTMLResponse)
def account_b2b_page(request: Request, db: Session = Depends(get_db)):
    if get_settings().billing_service_id != "relay-ru":
        raise HTTPException(404, "Not found")
    user = connect_ui._get_current_user_from_cookie(request, db)
    oauth_providers = []
    if not user:
        oauth_providers, redirect = connect_ui._account_oauth_options(request, db, ACCOUNT_B2B_URL)
        if redirect:
            return redirect
    return connect_ui._render_html(
        request,
        "account/operate_b2b.html",
        {
            "user": user,
            "is_ru": True,
            "oauth_error": request.query_params.get("error"),
            "oauth_providers": oauth_providers,
            "password_login_url": _password_login_url(ACCOUNT_B2B_URL),
        },
        db=db,
        csrf_token=connect_ui._get_or_create_csrf_token(request),
        no_store=True,
    )


def _password_login_url(next_path: str) -> str | None:
    if get_settings().account_password_login_enabled:
        return f"/connect?next={quote(next_path, safe='')}"
    return None


@router.get("/data")
async def account_data(request: Request, db: Session = Depends(get_db)):
    user = connect_ui._get_current_user_from_cookie(request, db)
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if not user:
        return JSONResponse({"detail": "Session expired"}, status_code=401, headers=headers)

    data = {
        # The stored account identifier may use a domain reserved for testing.
        "profile": {
            "id": str(user.id),
            "email": user.email,
            "is_active": user.is_active,
            "is_admin": user.is_admin,
        },
        "errors": {},
        "history": _history(db, user),
    }
    # Reuse the plugin's router functions and keep the billing reads independent.
    for name, read in (
        ("billing", lambda: billing.get_billing_plan(db=db, current_user=user)),
        ("catalog", billing.get_billing_plans),
    ):
        try:
            data[name] = await read()
        except HTTPException as exc:
            data["errors"][name] = {"status": exc.status_code}
    settings = get_settings()
    if settings.billing_service_id == "relay-ru" and not settings.billing_stub_mode:
        plan = data.get("billing", {})
        subscription = plan.get("subscription")
        if isinstance(subscription, dict):
            plan["subscription"] = await billing_service.get_account_subscription(subscription)
    return JSONResponse(data, headers=headers)


def _checkout_enabled() -> bool:
    settings = get_settings()
    return (
        settings.billing_enabled
        and settings.billing_web_checkout_enabled
        and not settings.billing_stub_mode
        and bool(settings.control_plane_public_url)
    )


def _ru_auto_renew_price_ids() -> tuple[str, ...]:
    settings = get_settings()
    if (
        settings.billing_service_id == "relay-ru"
        and settings.billing_web_ru_auto_renew_enabled
        and not settings.billing_tochka_prelive_enabled
    ):
        return _RU_AUTO_RENEW_PRICE_IDS
    return ()


def _history(db: Session, user: models.User) -> list[dict]:
    # Legacy webhook audit rows store the identity in details, not target_user_id.
    # Resolve each candidate as the webhook does; ambiguous identities reveal nothing.
    identities = {str(user.id), billing_service.get_casdoor_id(db, user)}
    safe_ids = [
        identity
        for identity in identities
        if (resolved := billing_service.find_user_by_billing_identity(db, identity))
        and resolved.id == user.id
    ]
    actions = [action for action in models.AuditAction if action.value.startswith("billing_")]
    rows = db.scalars(
        select(models.AuditLog)
        .where(
            models.AuditLog.action.in_(actions),
            models.AuditLog.details["user_id"].as_string().in_(safe_ids),
        )
        .order_by(models.AuditLog.timestamp.desc(), models.AuditLog.id.desc())
        .limit(20)
    ).all()
    return [{"action": row.action.value, "at": row.timestamp.isoformat()} for row in rows]


@router.post("/checkout")
async def account_checkout(
    request: Request,
    csrf_token: Annotated[str, Form()],
    attempt_nonce: Annotated[str, Form()],
    product_id: Annotated[str, Form()],
    price_id: Annotated[str, Form()],
    receipt_email: Annotated[str | None, Form()] = None,
    auto_renew: Annotated[str | None, Form()] = None,
    payment_mode: Annotated[str | None, Form()] = None,
    db: Session = Depends(get_db),
):
    headers = {"Cache-Control": "no-store"}
    user = connect_ui._get_current_user_from_cookie(request, db)
    if not user:
        return JSONResponse({"detail": "Session expired"}, status_code=401, headers=headers)
    connect_ui._verify_csrf(request, csrf_token)
    if not _checkout_enabled():
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=403, headers=headers)
    if not _ATTEMPT_NONCE_RE.fullmatch(attempt_nonce):
        return JSONResponse({"detail": "Invalid attempt nonce"}, status_code=422, headers=headers)

    catalog = await billing.get_billing_plans()
    price = next(
        (
            price
            for plan in catalog["plans"]
            if plan["id"] == product_id
            and plan.get("status") == "active"
            and plan.get("service_id") == get_settings().billing_service_id
            for price in plan.get("prices", [])
            if price["id"] == price_id
        ),
        None,
    )
    if not price or price.get("amount", 0) <= 0:
        return JSONResponse({"detail": "Invalid plan or price"}, status_code=422, headers=headers)

    # The identity, price, return destination and attempt-scoped key are server-controlled.
    # Billing remains responsible for activation and notification deduplication.
    card_auto_renew = (
        auto_renew == "true"
        and payment_mode == "card"
        and price.get("currency") == "RUB"
        and price_id in _ru_auto_renew_price_ids()
    )
    attempt = f"account:{user.id}:{attempt_nonce}:{product_id}:{price_id}"
    if card_auto_renew:
        attempt += ":auto-renew"
    key = hashlib.sha256(attempt.encode()).hexdigest()
    identity = billing_service.get_casdoor_id(db, user)
    try:
        result = await billing_service.create_checkout_session(
            identity,
            {"product_id": product_id, "price_id": price_id, "idempotency_key": key},
            db,
            user,
            browser_return_url=f"{get_base_url(request)}/account/?checkout=returned",
            browser_receipt_email=receipt_email,
            browser_card_auto_renew=card_auto_renew,
        )
    except (BillingServiceError, httpx.TransportError) as exc:
        if (
            isinstance(exc, BillingServiceError)
            and exc.status == 422
            and exc.code in _RECEIPT_EMAIL_ERRORS
        ):
            return JSONResponse(
                {"code": exc.code, "detail": _RECEIPT_EMAIL_ERRORS[exc.code]},
                status_code=422,
                headers=headers,
            )
        return _billing_error_response(exc, "Checkout unavailable", headers)
    checkout_url = result.get("checkout_url", "")
    if not isinstance(checkout_url, str):
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=502, headers=headers)
    try:
        parsed = urlsplit(checkout_url)
    except ValueError:
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=502, headers=headers)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(ord(char) < 32 for char in checkout_url)
    ):
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=502, headers=headers)
    return JSONResponse({"checkout_url": checkout_url}, headers=headers)


@router.post("/cancel")
async def account_cancel(
    request: Request,
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    headers = {"Cache-Control": "no-store"}
    user = connect_ui._get_current_user_from_cookie(request, db)
    if not user:
        return JSONResponse({"detail": "Session expired"}, status_code=401, headers=headers)
    connect_ui._verify_csrf(request, csrf_token)
    settings = get_settings()
    if not settings.billing_enabled:
        return JSONResponse({"detail": "Billing is not enabled"}, status_code=404, headers=headers)

    identity = billing_service.get_casdoor_id(db, user)
    subscription_id = (
        None if settings.billing_service_id == "relay-ru" else user.billing_subscription_id
    )
    try:
        result = await billing_service.cancel_user_subscription(identity, subscription_id)
    except (BillingServiceError, httpx.TransportError) as exc:
        return _billing_error_response(exc, "Cancellation unavailable", headers)
    billing_service.invalidate_cache(identity)
    return JSONResponse(result, headers=headers)


@router.post("/logout")
def account_logout(
    request: Request,
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    response = connect_ui.connect_logout(request=request, csrf_token=csrf_token, db=db)
    response.headers["location"] = "/account/?logged_out=1"
    response.headers["Cache-Control"] = "no-store"
    return response
