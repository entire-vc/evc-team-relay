"""Session-authenticated browser facade for the RU billing B2B contract."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator, model_validator
from sqlalchemy.orm import Session

from app.api.routers import connect_ui
from app.clients.billing_client import BillingServiceError
from app.core.config import get_settings
from app.db.session import get_db
from app.services import billing_service

router = APIRouter(prefix="/v1/b2b", tags=["account-b2b"])
_PRIVATE = {"Cache-Control": "no-store"}
_UNAVAILABLE = "B2B profile unavailable"
_INVOICE_PLANS = {
    ("prod_relay_ru_personal", "price_relay_ru_personal_year"): "год",
    ("prod_relay_ru_team", "price_relay_ru_team_month"): "месяц",
    ("prod_relay_ru_team", "price_relay_ru_team_year"): "год",
}

Inn = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]
InvoiceId = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]+$", max_length=128)]
InvoiceStatus = Literal[
    "creating", "issued", "paid", "expired", "cancelled", "create_review", "cancel_review"
]


def _validate_inn(inn: str) -> str:
    digits = [int(digit) for digit in inn]
    weights = (
        [(9, (2, 4, 10, 3, 5, 9, 4, 6, 8))]
        if len(digits) == 10
        else [
            (10, (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)),
            (11, (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)),
        ]
    )
    for index, coefficients in weights:
        if (
            sum(digit * weight for digit, weight in zip(digits, coefficients)) % 11 % 10
            != digits[index]
        ):
            raise ValueError("Invalid INN checksum")
    return inn


class Buyer(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    type: Literal["company", "ip"]
    inn: Inn
    kpp: Annotated[str, StringConstraints(pattern=r"^[0-9]{9}$")] | None = None
    name: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    legal_address: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    email: (
        Annotated[
            str, StringConstraints(max_length=254, pattern=r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")
        ]
        | None
    ) = None
    edo_operator: Annotated[str, StringConstraints(max_length=60)] | None = None

    @field_validator("inn")
    @classmethod
    def validate_inn(cls, inn: str) -> str:
        return _validate_inn(inn)

    @model_validator(mode="after")
    def validate_company_details(self):
        if self.type == "company" and (len(self.inn) != 10 or not self.kpp):
            raise ValueError("A company requires a 10-digit INN and a 9-digit KPP")
        if self.type == "ip" and (len(self.inn) != 12 or self.kpp):
            raise ValueError("A sole proprietor requires a 12-digit INN")
        return self


class InvoiceCreate(BaseModel):
    product_slug: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    plan_code: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    buyer: Buyer

    @model_validator(mode="after")
    def validate_invoice_plan(self):
        if (self.product_slug, self.plan_code) not in _INVOICE_PLANS:
            raise ValueError("This tariff and period are unavailable for B2B invoices")
        return self


def _billing_user_id(request: Request, db: Session = Depends(get_db)) -> str:
    if get_settings().billing_service_id != "relay-ru":
        raise HTTPException(404, "Not found", headers=_PRIVATE)
    user = connect_ui._get_current_user_from_cookie(request, db)
    if not user:
        raise HTTPException(401, "Session expired", headers=_PRIVATE)
    return billing_service.get_casdoor_id(db, user)


def _verify_csrf(
    request: Request,
    token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> None:
    connect_ui._verify_csrf(request, token)


BillingUserId = Annotated[str, Depends(_billing_user_id)]
Csrf = Depends(_verify_csrf)


async def _proxy_b2b(
    method: str,
    resource: str,
    user_id: str,
    *,
    params: dict[str, str | int] | None = None,
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    filename: str | None = None,
) -> Response:
    settings = get_settings()
    if not settings.billing_enabled or settings.billing_stub_mode:
        return JSONResponse({"available": False}, headers=_PRIVATE)
    try:
        upstream = await billing_service._get_billing_client().request_b2b(
            method,
            resource,
            user_id=user_id,
            params=params,
            payload=payload,
            idempotency_key=idempotency_key,
        )
        if upstream.status_code == 204:
            return Response(status_code=204, headers=_PRIVATE)
        if filename:
            if upstream.headers.get("content-type", "").split(";", 1)[0] != "application/pdf":
                raise ValueError("Unexpected content type from billing PDF endpoint")
            return Response(
                upstream.content,
                status_code=upstream.status_code,
                media_type="application/pdf",
                headers={
                    **_PRIVATE,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        return JSONResponse(upstream.json(), status_code=upstream.status_code, headers=_PRIVATE)
    except BillingServiceError as exc:
        if exc.status == 404 and exc.message == _UNAVAILABLE:
            return JSONResponse({"available": False}, headers=_PRIVATE)
        if 400 <= exc.status < 500:
            raise HTTPException(exc.status, exc.message, headers=_PRIVATE) from exc
    except ValueError:
        pass
    raise HTTPException(502, "Invoice service temporarily unavailable", headers=_PRIVATE)


@router.get("/catalog")
async def invoice_catalog(_user_id: BillingUserId):
    settings = get_settings()
    if not settings.billing_enabled or settings.billing_stub_mode:
        return JSONResponse({"available": False}, headers=_PRIVATE)
    try:
        products = await billing_service.get_available_plans()
    except (BillingServiceError, ValueError) as exc:
        raise HTTPException(
            502, "Invoice catalog temporarily unavailable", headers=_PRIVATE
        ) from exc

    plans = []
    for product in products:
        for price in product.get("prices") or []:
            period = _INVOICE_PLANS.get((product["id"], price["id"]))
            if period and price["currency"] == "RUB" and price["amount"] > 0:
                plans.append(
                    {
                        "product_slug": product["id"],
                        "plan_code": price["id"],
                        "label": f"{product['name']} · {period}",
                        "amount": price["amount"],
                    }
                )
    return JSONResponse({"plans": plans}, headers=_PRIVATE)


@router.get("/counterparty")
async def counterparty(user_id: BillingUserId, inn: Inn):
    try:
        _validate_inn(inn)
    except ValueError as exc:
        raise HTTPException(422, str(exc), headers=_PRIVATE) from exc
    return await _proxy_b2b("GET", "counterparty", user_id, params={"inn": inn})


@router.get("/invoices")
async def invoices(
    user_id: BillingUserId,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    status: InvoiceStatus | None = None,
):
    params: dict[str, str | int] = {"limit": limit, "offset": offset}
    if status:
        params["status"] = status
    return await _proxy_b2b("GET", "invoices", user_id, params=params)


@router.post("/invoices", dependencies=[Csrf])
async def create_invoice(
    user_id: BillingUserId,
    invoice: InvoiceCreate,
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"),
    ],
):
    return await _proxy_b2b(
        "POST",
        "invoices",
        user_id,
        payload=invoice.model_dump(exclude_none=True),
        idempotency_key=idempotency_key,
    )


@router.get("/invoices/{invoice_id}")
async def invoice_detail(user_id: BillingUserId, invoice_id: InvoiceId):
    return await _proxy_b2b("GET", f"invoices/{invoice_id}", user_id)


@router.get("/invoices/{invoice_id}/pdf")
async def invoice_pdf(user_id: BillingUserId, invoice_id: InvoiceId):
    return await _proxy_b2b("GET", f"invoices/{invoice_id}/pdf", user_id, filename="invoice.pdf")


@router.post("/invoices/{invoice_id}/resend-email", dependencies=[Csrf])
async def resend_invoice(user_id: BillingUserId, invoice_id: InvoiceId):
    return await _proxy_b2b("POST", f"invoices/{invoice_id}/resend-email", user_id)


@router.post("/invoices/{invoice_id}/cancel", dependencies=[Csrf])
async def cancel_invoice(user_id: BillingUserId, invoice_id: InvoiceId):
    return await _proxy_b2b("POST", f"invoices/{invoice_id}/cancel", user_id)


@router.get("/invoices/{invoice_id}/closing-doc/pdf")
async def closing_pdf(user_id: BillingUserId, invoice_id: InvoiceId):
    return await _proxy_b2b(
        "GET", f"invoices/{invoice_id}/closing-doc/pdf", user_id, filename="closing-document.pdf"
    )
