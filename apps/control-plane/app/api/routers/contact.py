"""Local intake for the teamrelay.ru context-v1 form."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from limits import RateLimitItemPerMinute
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.core.config import get_settings
from app.core.http import get_client_ip
from app.db.models import ContactSubmission
from app.db.session import get_sessionmaker

PATH = "/v1/contact"
SITE = "teamrelay.ru"
ORIGINS = {f"https://{SITE}", f"https://www.{SITE}"}
INTENTS = {"organization", "installation", "self_hosted", "publication", "security", "support"}
ATTRIBUTION_FIELDS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
    "referrer_origin",
    "ym_client_id",
    "ga_client_id",
}
CONSENT_VERSION = "24.09.2026"
MAX_BODY = 16 * 1024
POST_LIMIT = RateLimitItemPerMinute(10)
GET_LIMIT = RateLimitItemPerMinute(60)
UUID_PATTERN = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")

router = APIRouter()


class InvalidField(ValueError):
    def __init__(self, field: str, code: str = "invalid_field") -> None:
        self.field = field
        self.code = code


def _response(body: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _error(status: int, code: str, field: str | None = None) -> JSONResponse:
    body = {"ok": False, "error": code}
    if field is not None:
        body["field"] = field
    return _response(body, status)


def _receipt(request_id: UUID, receipt_id: UUID) -> JSONResponse:
    # The deployed browser expects crm_id. Here it identifies the committed local row.
    return _response(
        {"ok": True, "request_id": str(request_id), "status": "accepted", "crm_id": str(receipt_id)}
    )


def _request_id(value: object) -> UUID:
    if not isinstance(value, str) or not UUID_PATTERN.fullmatch(value):
        raise InvalidField("request_id", "invalid_request_id")
    return UUID(value)


def _text(raw: dict, field: str, maximum: int, *, required: bool = False) -> str:
    value = raw.get(field)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise InvalidField(field)
    # Match the form contract's allowance for multiline messages.
    allowed_control = "\r\n\t" if field == "message" else ""
    if any(
        (ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF)
        and char not in allowed_control
        for char in value
    ):
        raise InvalidField(field)
    value = value.strip()
    if len(value) > maximum:
        raise InvalidField(field)
    if required and not value:
        raise InvalidField(field, "required")
    return value


def _validated_submission(raw: dict) -> dict:
    intent = _text(raw, "intent", 24).lower()
    if intent not in INTENTS:
        raise InvalidField("intent", "invalid_intent")
    for field, expected in (("form", intent), ("form_id", f"contact_{intent}")):
        actual = _text(raw, field, 32)
        if field == "form":
            actual = actual.lower()
        if actual and actual != expected:
            raise InvalidField(field)

    consent = raw.get("consent")
    if not isinstance(consent, dict) or consent.get("personal_data") is not True:
        raise InvalidField("consent", "consent_required")
    if consent.get("policy") != "/privacy/" or consent.get("version") != CONSENT_VERSION:
        raise InvalidField("consent", "consent_invalid")

    email = _text(raw, "email", 254, required=True).lower()
    try:
        # Syntax only. Intake never uses DNS to validate addresses.
        validate_email(email, check_deliverability=False, test_environment=True)
    except EmailNotValidError:
        raise InvalidField("email") from None

    page = _text(raw, "page", 500)
    if page:
        try:
            parsed = urlsplit(page)
        except ValueError:
            raise InvalidField("page") from None
        origin = f"{parsed.scheme}://{parsed.netloc.lower()}"
        if origin not in ORIGINS:
            raise InvalidField("page")
        page = origin + parsed.path

    lang = _text(raw, "lang", 2).lower() or "ru"
    if lang not in {"ru", "en"}:
        raise InvalidField("lang")

    attribution = raw.get("attribution")
    if attribution is not None and (
        not isinstance(attribution, dict) or attribution.keys() - ATTRIBUTION_FIELDS
    ):
        raise InvalidField("attribution")
    for field, value in (attribution or {}).items():
        if not isinstance(value, str):
            raise InvalidField("attribution")
        try:
            _text(attribution, field, 200)
        except InvalidField:
            raise InvalidField("attribution") from None

    # Only retain the application and its consent. Analytics IDs, network
    # address and user-agent are unnecessary for handling the local request.
    return {
        "site": SITE,
        "intent": intent,
        "name": _text(raw, "name", 120, required=True),
        "email": email,
        "company": _text(raw, "company", 200),
        "message": _text(raw, "message", 5000),
        "page": page,
        "cta": _text(raw, "cta", 200),
        "lang": lang,
        "consent": {"personal_data": True, "policy": "/privacy/", "version": CONSENT_VERSION},
    }


def _store(request_id: UUID, payload: dict | None) -> JSONResponse:
    try:
        with get_sessionmaker()() as db:
            if db.get_bind().dialect.name != "postgresql":
                return _error(503, "contact_unavailable")
            if payload is not None:
                receipt_id = db.scalar(
                    insert(ContactSubmission)
                    .values(id=uuid4(), request_id=request_id, payload=payload)
                    .on_conflict_do_nothing(index_elements=[ContactSubmission.request_id])
                    .returning(ContactSubmission.id)
                )
                if receipt_id is not None:
                    db.commit()
                    return _receipt(request_id, receipt_id)

            # A concurrent insert with this key is committed before the
            # conflict is reported. Under READ COMMITTED this read sees it.
            row = db.get(ContactSubmission, request_id)
            if row is None:
                return _error(404, "not_found")
            if payload is not None and row.payload != payload:
                return _error(409, "request_id_conflict")
            return _receipt(request_id, row.id)
    except SQLAlchemyError:
        # SQLAlchemy errors can carry statement parameters containing personal data.
        return _error(503, "contact_unavailable")


@router.api_route(PATH, methods=["GET", "POST"], include_in_schema=False)
async def contact(request: Request) -> JSONResponse:
    if not get_settings().contact_intake_enabled:
        return _error(503, "contact_unavailable")

    is_post = request.method == "POST"
    limit = POST_LIMIT if is_post else GET_LIMIT
    if not request.app.state.contact_limiter.hit(
        limit, request.method, get_client_ip(request) or "unknown"
    ):
        if is_post:
            return _response({"error": "too many requests"}, 429)
        return _error(429, "too_many_requests")

    if request.headers.get("origin") not in ORIGINS:
        return _error(403, "origin_not_allowed")
    if not is_post:
        try:
            request_id = _request_id(request.query_params.get("request_id"))
        except InvalidField as exc:
            return _error(400, exc.code, exc.field)
        return await run_in_threadpool(_store, request_id, None)

    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        return _error(415, "json_required")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                return _response({"error": "invalid json"}, 400)
            body.extend(chunk)
        raw = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError, ClientDisconnect):
        return _response({"error": "invalid json"}, 400)
    if not isinstance(raw, dict):
        return _response({"error": "invalid json"}, 400)
    if raw.get("site", SITE) != SITE:
        return _response({"error": "unknown site"}, 400)

    try:
        if _text(raw, "website", MAX_BODY):
            # Terminal spam response preserved from context-v1. No row or receipt.
            value = raw.get("request_id")
            echoed_id = (
                value.lower() if isinstance(value, str) and UUID_PATTERN.fullmatch(value) else ""
            )
            return _response(
                {
                    "ok": False,
                    "request_id": echoed_id,
                    "status": "failed",
                    "error": "delivery_failed",
                }
            )
        request_id = _request_id(raw.get("request_id"))
        payload = _validated_submission(raw)
    except InvalidField as exc:
        return _error(400, exc.code, exc.field)

    if request.headers.get("x-forms-qa"):
        return _error(403, "qa_not_authorized")
    return await run_in_threadpool(_store, request_id, payload)
