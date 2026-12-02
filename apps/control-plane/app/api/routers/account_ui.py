"""Browser account view using the same identity and billing contract as the plugin."""

import hashlib
from typing import Annotated
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.routers import billing, connect_ui
from app.clients.billing_client import BillingServiceError
from app.core.config import get_settings
from app.db import models
from app.db.session import get_db
from app.schemas.user import UserRead
from app.services import billing_service, oauth_link_service, oauth_service
from app.utils.url import get_base_url

router = APIRouter(prefix="/account", tags=["account-ui"])


@router.get("/recover", response_class=HTMLResponse)
def account_recovery(request: Request, db: Session = Depends(get_db)):
    try:
        user, _ = oauth_link_service.authenticated_session(db, request.cookies.get("user_session"))
    except HTTPException:
        user = None
    # Reuse the legacy browser-session bridge, including its 2FA step. Never
    # treat an invite_token as a completed CP session or copy it into a URL.
    if not user and request.cookies.get("invite_token"):
        try:
            oauth_link_service.authenticated_session(db, request.cookies["invite_token"])
        except HTTPException:
            pass
        else:
            return RedirectResponse("/connect/oauth/complete?next=%2Faccount%2F", status_code=303)
    return connect_ui._render_html(
        request,
        "account/recover.html",
        {
            "user": user,
            "is_ru": get_settings().billing_service_id == "relay-ru",
            "providers": oauth_service.get_oauth_providers(db) if user else [],
            "result": request.query_params.get("result"),
        },
        db=db,
        csrf_token=connect_ui._get_or_create_csrf_token(request),
        no_store=True,
    )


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
def account_redirect():
    return RedirectResponse("/account/", status_code=302)


@router.get("/", response_class=HTMLResponse)
def account_page(request: Request, db: Session = Depends(get_db)):
    user = connect_ui._get_current_user_from_cookie(request, db)
    if user and request.query_params.get("checkout") == "returned":
        billing_service.invalidate_cache(billing_service.get_casdoor_id(db, user))
    return connect_ui._render_html(
        request,
        "account/index.html",
        {
            "user": user,
            "is_ru": get_settings().billing_service_id == "relay-ru",
            "checkout_enabled": _checkout_enabled(),
            "returned": request.query_params.get("checkout") == "returned",
            "oauth_providers": (
                connect_ui._build_oauth_providers(request, db, "/account/") if not user else []
            ),
        },
        db=db,
        csrf_token=connect_ui._get_or_create_csrf_token(request),
        no_store=True,
    )


@router.get("/data")
async def account_data(request: Request, db: Session = Depends(get_db)):
    user = connect_ui._get_current_user_from_cookie(request, db)
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if not user:
        return JSONResponse({"detail": "Session expired"}, status_code=401, headers=headers)

    # Reuse the plugin's router functions, including billing-disabled and error policy.
    # Keep the independent reads separate so a catalog outage does not hide usage.
    data = {
        "profile": UserRead.model_validate(user).model_dump(mode="json"),
        "errors": {},
        "history": _history(db, user),
    }
    for name, read in (
        ("billing", lambda: billing.get_billing_plan(db=db, current_user=user)),
        ("catalog", billing.get_billing_plans),
    ):
        try:
            data[name] = await read()
        except HTTPException as exc:
            data["errors"][name] = {"status": exc.status_code}
    return JSONResponse(data, headers=headers)


def _checkout_enabled() -> bool:
    settings = get_settings()
    return (
        settings.billing_enabled
        and settings.billing_web_checkout_enabled
        and not settings.billing_stub_mode
        and bool(settings.control_plane_public_url)
    )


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
    product_id: Annotated[str, Form()],
    price_id: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    headers = {"Cache-Control": "no-store"}
    user = connect_ui._get_current_user_from_cookie(request, db)
    if not user:
        return JSONResponse({"detail": "Session expired"}, status_code=401, headers=headers)
    connect_ui._verify_csrf(request, csrf_token)
    if not _checkout_enabled():
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=403, headers=headers)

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

    # The identity, price, return destination and retry key are server-controlled.
    # Billing remains responsible for activation and notification deduplication.
    key = hashlib.sha256(
        f"account:{user.id}:{csrf_token}:{product_id}:{price_id}".encode()
    ).hexdigest()
    identity = billing_service.get_casdoor_id(db, user)
    try:
        result = await billing_service.create_checkout_session(
            identity,
            {"product_id": product_id, "price_id": price_id, "idempotency_key": key},
            db,
            user,
            browser_return_url=f"{get_base_url(request)}/account/?checkout=returned",
        )
    except (BillingServiceError, httpx.TransportError):
        return JSONResponse({"detail": "Checkout unavailable"}, status_code=502, headers=headers)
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


@router.post("/logout")
def account_logout(
    request: Request,
    csrf_token: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    response = connect_ui.connect_logout(request=request, csrf_token=csrf_token, db=db)
    response.headers["location"] = "/account/"
    response.headers["Cache-Control"] = "no-store"
    return response
