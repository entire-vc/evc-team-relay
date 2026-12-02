"""RFC 8628 Device Authorization Flow API endpoints."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from slowapi import Limiter
from sqlalchemy.orm import Session

from app.core.http import get_client_ip
from app.core.ratelimit import rate_limit_key
from app.db.session import get_db
from app.services import device_auth_service
from app.utils.url import get_base_url

router = APIRouter(prefix="/auth/device", tags=["auth"])
limiter = Limiter(key_func=rate_limit_key)

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


class DeviceStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_name: str = Field(..., min_length=1, max_length=128)
    scopes: list[str] | None = None
    device_label: str | None = Field(default=None, max_length=255)

    @field_validator("client_name")
    @classmethod
    def validate_client_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("client_name must not be blank")
        return v

    @field_validator("device_label")
    @classmethod
    def validate_device_label(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("scopes must not be empty when provided")
        invalid = set(v) - device_auth_service.VALID_SCOPES
        if invalid:
            raise ValueError(
                f"invalid scopes: {sorted(invalid)}; "
                f"allowed: {sorted(device_auth_service.VALID_SCOPES)}"
            )
        return sorted(set(v))


class DeviceStartResponse(BaseModel):
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


class DevicePollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_code: str = Field(..., min_length=1, max_length=256)

    @field_validator("device_code")
    @classmethod
    def validate_device_code(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("device_code must not be blank")
        return v


@router.post("/start", response_model=DeviceStartResponse)
@limiter.limit("20/minute")
def start_device_authorization(
    request: Request,
    response: Response,
    payload: DeviceStartRequest,
    db: Session = Depends(get_db),
) -> DeviceStartResponse:
    """Start an RFC 8628 Device Authorization Flow session."""
    session_row, raw_device_code = device_auth_service.create_device_session(
        db,
        client_name=payload.client_name,
        scopes=payload.scopes,
        device_label=payload.device_label,
        created_ip=get_client_ip(request),
    )
    base_url = get_base_url(request)
    verification_uri = f"{base_url}/connect"
    verification_uri_complete = f"{verification_uri}?code={quote(session_row.user_code, safe='')}"

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

    return DeviceStartResponse(
        device_code=raw_device_code,
        user_code=session_row.user_code,
        verification_uri=verification_uri,
        verification_uri_complete=verification_uri_complete,
        expires_in=device_auth_service.DEVICE_CODE_TTL_SECONDS,
        interval=session_row.interval_seconds,
    )


@router.post("/poll")
@limiter.limit("60/minute")
def poll_device_authorization(
    request: Request,
    payload: DevicePollRequest,
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Poll for the result of a Device Authorization Flow session.

    Returns 200 for authorization_pending, slow_down, access_denied, or approved
    (strictly one-time secret delivery). Returns 410 for expired, unknown, or
    already-consumed device codes.
    """
    status_code, body = device_auth_service.poll_device_session(
        db,
        raw_device_code=payload.device_code,
    )
    return JSONResponse(
        status_code=status_code,
        content=body,
        headers=_NO_STORE_HEADERS,
    )
