"""Web publishing public API endpoints."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
from datetime import datetime
from datetime import timezone as _tz
from typing import AsyncIterator
from uuid import UUID

# escape() only character-escapes a string we build for XML *output* (the
# sitemap <loc> entry below) — it never parses XML, so the XXE/entity-expansion
# risk use-defused-xml exists to catch does not apply here.
# nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from minio import Minio
from minio.error import S3Error
from pydantic import BaseModel
from slowapi import Limiter
from sqlalchemy import select, text
from sqlalchemy.orm import Session, defer

from app.api.admission import DbAdmissionGate
from app.clients import storage_client
from app.core import agent_key_scopes, security
from app.core.config import get_settings
from app.core.http import get_client_ip
from app.core.path_validation import validate_relative_path
from app.core.ratelimit import rate_limit_key
from app.core.sync_origin import (
    SYNC_ASSET_METADATA,
    SYNC_ORIGIN_EXTERNAL,
    is_sync_asset_object,
    resolve_sync_origin,
)
from app.db import models
from app.db.session import get_db
from app.services import posthog_service, share_service, sync_tombstones
from app.services.web_session_service import WebSessionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/web", tags=["web"])
limiter = Limiter(key_func=rate_limit_key)


# NOTE: the TR-03 (#ae52ba05) "standing authority" check that used to live
# here as a private `_agent_key_creator_authorized` was moved to
# `share_service.agent_key_creator_authorized` (TR-07, #cecd6baf) so
# relay-token issuance shares the identical, security-hardened check instead
# of a second copy that could drift. Call sites below now delegate to it.


def _require_private_web_auth(
    request: Request,
    share: models.Share,
    db: Session,
    required_scope: str = "read",
) -> UUID | None:
    """Raise 401/403 if the request carries no valid credential for a PRIVATE share.

    Returns the authenticated user ID, or None for an agent key.

    Accepts (in order):
    1. X-Agent-Key header — non-expired, non-revoked key for this share.
    2. Authorization: Bearer <JWT> — valid user token; caller must be owner or member.
    3. access_token cookie — same JWT validation (for browser iframes via withCredentials).

    required_scope: "read" (default) accepts read or write keys; "write" rejects read-only keys.

    Agent key is HEADER-ONLY (TR-14): a ?agent_key= query param puts a
    write-scoped bearer secret into Caddy access logs, the Referer header sent
    to any embedded/linked resource, and browser history. Callers that need to
    reach this from a browser-rendered <img>/<iframe> src (which can't attach
    custom headers) go through web-publish's own server-side asset proxy
    (routes/[slug]/_assets/[...path]/+server.ts), which reads agent_key off
    its OWN incoming request and forwards it here as X-Agent-Key.
    """
    # --- Agent key path (X-Agent-Key header only) ---
    raw_key = request.headers.get("X-Agent-Key")
    if raw_key:
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        agent_key = db.execute(
            select(models.ShareAgentKey).where(
                models.ShareAgentKey.key_hash == key_hash,
                models.ShareAgentKey.share_id == share.id,
            )
        ).scalar_one_or_none()
        if (
            agent_key is not None
            and agent_key.revoked_at is None
            and share_service.agent_key_creator_authorized(db, agent_key, share)
        ):
            exp = agent_key.expires_at
            if exp is not None:
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=_tz.utc)
            if exp is None or exp >= security.utcnow():
                scopes = agent_key_scopes.parse_scopes(agent_key.scopes)
                has_any = bool(scopes & {"read", "write"})
                # Single source of truth for the policy — see ADR-0001 and
                # app/core/agent_key_scopes.py. This route family used to answer
                # "write implies read" while /download and /files-index answered
                # the literal question, so one key read the same document through
                # one route and was refused it through the other (#b69d73fb).
                has_required = agent_key_scopes.check(
                    scopes,
                    required_scope,
                    grace=get_settings().agent_key_lenient_read_grace,
                    key_id=agent_key.id,
                    share_id=share.id,
                    route=request.url.path,
                )
                if has_any and not has_required:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Agent key does not have {required_scope} scope",
                    )
                if has_any:
                    # Record use here too. Until now only _auth_share_read_access
                    # stamped last_used_at, so every read through this route family
                    # was invisible in the key's usage record — which is exactly why
                    # "is anyone reading with a write-only key?" could not be
                    # answered from the data (#b69d73fb).
                    #
                    # Committed here rather than left to the caller: every route in
                    # this family is a GET that commits nothing, so an uncommitted
                    # stamp would be silently discarded — the same blind spot in a
                    # new costume. Failure to record usage must never fail the
                    # request, hence the rollback-and-continue.
                    agent_key.last_used_at = security.utcnow()
                    try:
                        db.commit()
                    except Exception:  # pragma: no cover - telemetry must not 500
                        db.rollback()
                    return None  # authenticated via agent key with sufficient scope

    # --- User JWT path ---
    token: str | None = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:]
    if not token:
        token = request.cookies.get("access_token")

    if token:
        try:
            payload = security.decode_access_token(token)
            user_id_str = payload.get("sub")
            if user_id_str:
                user_id = UUID(user_id_str)
                user = db.execute(
                    select(models.User).where(models.User.id == user_id)
                ).scalar_one_or_none()
                if user and user.is_active:
                    if share.owner_user_id == user_id:
                        return user_id  # authenticated as owner
                    member = db.execute(
                        select(models.ShareMember).where(
                            models.ShareMember.share_id == share.id,
                            models.ShareMember.user_id == user_id,
                        )
                    ).scalar_one_or_none()
                    if member is not None:
                        return user_id  # authenticated as member
        except Exception:
            pass

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required for private share",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _private_embed_headers(settings) -> dict[str, str]:
    """Return CSP frame-ancestors header for PRIVATE published responses, if configured."""
    if not settings.web_frame_ancestors:
        return {}
    return {"Content-Security-Policy": f"frame-ancestors {settings.web_frame_ancestors.strip()}"}


class WebFolderItem(BaseModel):
    """Item in a folder for navigation."""

    path: str
    name: str
    type: str


class WebSharePublic(BaseModel):
    """Public share data for web rendering."""

    id: str
    kind: str
    path: str
    visibility: str
    web_slug: str
    web_noindex: bool
    created_at: datetime
    updated_at: datetime
    web_content: str | None = None
    web_content_updated_at: datetime | None = None
    web_folder_items: list[WebFolderItem] | None = None


class WebShareAuthRequest(BaseModel):
    """Request to authenticate for a protected share."""

    password: str


class WebSessionValidation(BaseModel):
    """Response for session validation."""

    valid: bool
    share_id: str | None = None


class WebFileSyncRequest(BaseModel):
    """Request to sync individual file content within a folder share."""

    content: str


class WebContentUpdateRequest(BaseModel):
    """Request to update document content."""

    content: str


class WebAssetUploadRequest(BaseModel):
    """Request to upload a web asset (image)."""

    path: str
    data: str  # base64-encoded binary data
    content_type: str


class AgentKeySelfDescribeResponse(BaseModel):
    """Self-describe response for GET .../agent-key.

    Deliberately its own model, not a reuse of agent_keys.AgentKeyListItem: that
    model is owner-facing and carries created_by (a user UUID the key holder has
    no business seeing) and revoked_at (which would always be null here, since a
    revoked key is rejected before this model is ever built — a field that can
    never be non-null is worse than no field, someone will write a check against
    it that can never fire). Keeping this model separate means a field added to
    the owner-facing model tomorrow does not silently leak onto this route.
    """

    id: str
    label: str | None
    share_id: str
    scopes: list[str]
    expires_at: datetime | None
    last_used_at: datetime | None


class AgentKeyShareSummary(BaseModel):
    """The share an agent key is bound to, as seen by the key holder.

    No owner identity (email, user id): the key holder is not the owner and
    the existing self-describe model already withholds created_by for the
    same reason.
    """

    id: str
    kind: str
    path: str
    web_slug: str | None
    web_published: bool


class AgentKeyWhoAmIResponse(AgentKeySelfDescribeResponse):
    """Response for GET /v1/web/agent-key: self-describe plus the key's share."""

    share: AgentKeyShareSummary


@router.get("/shares/{slug}", response_model=WebSharePublic)
def get_share_by_slug(
    slug: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> WebSharePublic:
    """
    Get share information by web slug (public API).

    This endpoint is used by the web publishing frontend to fetch share metadata.

    For PRIVATE shares:
    - Without credentials: returns metadata only (web_content/folder_items stripped) so the
      frontend can show an "authentication required" prompt.
    - With valid credentials (Bearer JWT, access_token cookie, or X-Agent-Key header):
      returns full metadata + frame-ancestors CSP header.

    For PROTECTED shares: the client calls POST /web/shares/{slug}/auth to obtain
    a web_session cookie (see WebSessionService). Without a valid cookie here:
    returns metadata only (web_content/web_folder_items stripped, same shape as
    the unauthenticated PRIVATE case) -- so the frontend can show a password
    prompt without ever anonymously exposing the folder tree / document names
    (#92840c94: previously unguarded, live prod leaked the full tree of a
    protected folder share while every child document path correctly rejected
    unauthenticated reads).
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share by slug
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # For PRIVATE shares: attempt auth.
    # - No credentials → 200 with content stripped so SPA can render a "login required" prompt.
    # - Credentials present but invalid → re-raise 401 (don't expose metadata on failed auth).
    expose_content = True
    if share.visibility == models.ShareVisibility.PRIVATE:
        has_credentials = bool(
            request.headers.get("X-Agent-Key")
            or (request.headers.get("Authorization") or "").startswith("Bearer ")
            or request.cookies.get("access_token")
        )
        try:
            _require_private_web_auth(request, share, db)
            for header_name, header_value in _private_embed_headers(settings).items():
                response.headers[header_name] = header_value
        except HTTPException:
            if has_credentials:
                raise  # invalid credentials → propagate 401
            expose_content = False

    # For PROTECTED shares: no web_session cookie, or one that doesn't validate
    # against THIS share → 200 with content stripped, same shape as the
    # unauthenticated PRIVATE case above. validate_web_session RAISES
    # HTTPException(401) on a malformed/expired token instead of returning
    # False (only a well-formed token for a DIFFERENT share returns False) --
    # caught here so a stale cookie degrades to the same soft "show password
    # prompt" response as no cookie at all, rather than surfacing as a hard
    # error on the metadata endpoint the frontend polls on every page load
    # (contrast get_folder_file_content, which legitimately hard-403s once the
    # user has already committed to reading a specific document).
    if share.visibility == models.ShareVisibility.PROTECTED:
        session_token = request.cookies.get("web_session")
        session_valid = False
        if session_token:
            try:
                session_valid = WebSessionService.validate_web_session(session_token, share.id)
            except HTTPException:
                session_valid = False
        if not session_valid:
            expose_content = False

    # Parse folder items if present (only for authenticated PRIVATE/PROTECTED
    # or non-gated shares)
    folder_items = None
    if expose_content and share.web_folder_items:
        folder_items = [WebFolderItem(**item) for item in share.web_folder_items]

    return WebSharePublic(
        id=str(share.id),
        kind=share.kind.value,
        path=share.path,
        visibility=share.visibility.value,
        web_slug=share.web_slug,
        web_noindex=share.web_noindex,
        created_at=share.created_at,
        updated_at=share.updated_at,
        web_content=share.web_content if expose_content else None,
        web_content_updated_at=share.web_content_updated_at if expose_content else None,
        web_folder_items=folder_items,
    )


@router.post("/shares/{slug}/auth", status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")  # Max 5 password attempts per minute per IP
def authenticate_protected_share(
    request: Request,
    slug: str,
    payload: WebShareAuthRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """
    Authenticate for a protected share using password.

    On success, sets a secure HttpOnly cookie with a session token.
    Rate limited to 5 attempts per minute per IP to prevent brute force attacks.

    Returns:
        Success message with share_id
        Cookie: web_session={token}; HttpOnly; Secure; SameSite=Strict
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Verify it's a protected share
    if share.visibility != models.ShareVisibility.PROTECTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This endpoint is only for protected shares",
        )

    # Verify password
    if not share.password_hash or not security.verify_password(
        payload.password, share.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid password",
        )

    # Create session token (24h expiry)
    session_token = WebSessionService.create_web_session(share.id, hours=24)

    # Set secure cookie
    # Note: In production, Secure flag is set automatically via HTTPS
    response.set_cookie(
        key="web_session",
        value=session_token,
        max_age=86400,  # 24 hours in seconds
        httponly=True,
        secure=True,  # Only send over HTTPS
        samesite="strict",  # CSRF protection
        path="/",
    )

    return {"message": "Authentication successful", "share_id": str(share.id)}


@router.get("/shares/{slug}/validate", response_model=WebSessionValidation)
def validate_share_session(
    slug: str,
    request: Request,
    db: Session = Depends(get_db),
) -> WebSessionValidation:
    """
    Validate if user has a valid session for a protected share.

    Checks the web_session cookie and returns validation status.
    This endpoint is called by the web frontend to determine if password prompt is needed.
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Only validate sessions for protected shares
    if share.visibility != models.ShareVisibility.PROTECTED:
        return WebSessionValidation(valid=True, share_id=str(share.id))

    # Check for session cookie
    session_token = request.cookies.get("web_session")
    if not session_token:
        return WebSessionValidation(valid=False, share_id=None)

    # Validate token
    try:
        is_valid = WebSessionService.validate_web_session(session_token, share.id)
        return WebSessionValidation(valid=is_valid, share_id=str(share.id) if is_valid else None)
    except HTTPException:
        return WebSessionValidation(valid=False, share_id=None)


class _WebFilePushGate(DbAdmissionGate):
    """Caps folder-file content pushes in flight per process.

    27.10 incident: two clients of one owner pushed a 1224-file share at the
    same time, 548 requests in 5 minutes, each queued on the same share row
    while holding a pool connection, and the pool (5 + 10) ran dry for every
    other route. With the shared admission gate (8) this leaves room in the pool.
    """

    MAX_IN_FLIGHT = 4
    BUSY_DETAIL = "Too many concurrent file pushes, retry later"


_web_file_push_gate = _WebFilePushGate()


async def web_file_push_slot() -> AsyncIterator[None]:
    semaphore = await _web_file_push_gate.acquire()
    try:
        yield
    finally:
        semaphore.release()


# Finds one item of web_folder_items inside PostgreSQL, so the route never
# loads the whole column (8.8 MB for a 1224-file share) into Python.
_FIND_FOLDER_ITEM = text(
    """
    SELECT e.ord - 1 AS idx,
           e.item ->> 'sha256' AS sha256,
           jsonb_typeof(e.item -> 'content') = 'string' AS has_content
    FROM shares s,
         jsonb_array_elements(s.web_folder_items) WITH ORDINALITY AS e(item, ord)
    WHERE s.id = :share_id AND e.item ->> 'path' = :path
    LIMIT 1
    """
)
_LOCK_SHARE_ROW = text("SELECT 1 FROM shares WHERE id = :share_id FOR UPDATE")
_PATCH_FOLDER_ITEM = text(
    """
    UPDATE shares
    SET web_folder_items = jsonb_set(
            web_folder_items,
            ARRAY[CAST(:idx AS text)],
            (web_folder_items -> CAST(:idx AS integer)) || CAST(:fields AS jsonb)
        ),
        updated_at = now()
    WHERE id = :share_id
    """
)
_APPEND_FOLDER_ITEM = text(
    """
    UPDATE shares
    SET web_folder_items = COALESCE(web_folder_items, '[]'::jsonb)
            || jsonb_build_array(CAST(:item AS jsonb)),
        updated_at = now()
    WHERE id = :share_id
    """
)


def _is_unchanged(found, sha256: str) -> bool:
    # An item stamped by sync-write keeps its body in object storage, not in
    # `content`; the web reader needs `content`, so only skip when it is there.
    return found is not None and found.sha256 == sha256 and found.has_content


def _push_folder_item_pg(
    db: Session, share_id: UUID, path: str, fields: dict, user_id: UUID | None
) -> bool:
    """Write one item in place; returns False when nothing had to change.

    The share row is locked before the item index is looked up again, so the
    index stays valid until the UPDATE and two pushes to different paths of
    one share cannot drop each other's item. The other web_folder_items
    writers (PATCH /shares/{id}, sync-write) lock the same row.
    """
    params = {"share_id": share_id, "path": path}
    if _is_unchanged(db.execute(_FIND_FOLDER_ITEM, params).first(), fields["sha256"]):
        return False

    db.execute(_LOCK_SHARE_ROW, {"share_id": share_id})
    found = db.execute(_FIND_FOLDER_ITEM, params).first()
    if _is_unchanged(found, fields["sha256"]):
        db.rollback()
        return False
    if found is not None:
        db.execute(
            _PATCH_FOLDER_ITEM,
            {"share_id": share_id, "idx": found.idx, "fields": json.dumps(fields)},
        )
    else:
        item = {"path": path, "name": path.split("/")[-1], "type": "doc", **fields}
        db.execute(_APPEND_FOLDER_ITEM, {"share_id": share_id, "item": json.dumps(item)})
    if user_id is not None and (found is None or found.sha256 != fields["sha256"]):
        posthog_service.track_sync_change(
            db, user_id, datetime.fromisoformat(fields["modified_at"])
        )
    db.commit()
    return True


def _push_folder_item_orm(
    db: Session, share: models.Share, path: str, fields: dict, user_id: UUID | None
) -> bool:
    """Same contract as _push_folder_item_pg for databases without JSONB (SQLite tests)."""
    from sqlalchemy.orm.attributes import flag_modified

    db.refresh(share, ["web_folder_items"], with_for_update=True)
    folder_items = share.web_folder_items or []
    found = next((item for item in folder_items if item.get("path") == path), None)
    if (
        found is not None
        and found.get("sha256") == fields["sha256"]
        and isinstance(found.get("content"), str)
    ):
        db.rollback()
        return False
    content_changed = found is None or found.get("sha256") != fields["sha256"]
    if found is not None:
        found.update(fields)
    else:
        folder_items.append({"path": path, "name": path.split("/")[-1], "type": "doc", **fields})

    share.web_folder_items = folder_items
    flag_modified(share, "web_folder_items")
    if user_id is not None and content_changed:
        posthog_service.track_sync_change(
            db, user_id, datetime.fromisoformat(fields["modified_at"])
        )
    db.commit()
    return True


# The gate is a route dependency so FastAPI resolves it before get_db and
# tears it down after it, as on POST /tokens/relay.
@router.post(
    "/shares/{slug}/files",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(web_file_push_slot)],
)
@limiter.limit("300/minute")  # raised for bulk initial full-sync (was 30/min)
def sync_folder_file_content(
    request: Request,
    slug: str,
    path: str = Query(..., description="File path within folder"),
    payload: WebFileSyncRequest = ...,
    db: Session = Depends(get_db),
) -> dict:
    """
    Sync individual file content within a folder share.

    This is the plugin's actual content-push path (the `web_folder_items` PATCH
    on /shares/{id} only ever carries path/name/type — no content, no hash).
    Stamps sha256/size/modified_at/source=sync-artifact on the item so it
    becomes visible and writable through the sync protocol
    (GET /v1/shares/{id}/files-index, PUT /sync-write) — before this it was
    content-only, invisible to that protocol regardless of who asked (#ee1745ce
    finding 1/2).

    A push whose content hash equals the stored one writes nothing (two
    clients re-pushing the same share made ~2/3 of all writes no-ops).

    Access control:
    - This is an authenticated endpoint (requires valid session or user token)
    - Only the share owner can sync content
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share; web_folder_items is left unloaded (see _FIND_FOLDER_ITEM)
    stmt = (
        select(models.Share)
        .options(defer(models.Share.web_folder_items))
        .where(
            models.Share.web_slug == slug,
            models.Share.web_published == True,  # noqa: E712
        )
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Must be a folder share
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This endpoint is only for folder shares",
        )

    # H-M scope-gate: write endpoint must reject read-only agent keys
    user_id = _require_private_web_auth(request, share, db, required_scope="write")
    auth_method = "user" if user_id is not None else "agent_key"

    content_bytes = payload.content.encode("utf-8")
    fields = {
        "content": payload.content,
        "sha256": hashlib.sha256(content_bytes).hexdigest(),
        "size": len(content_bytes),
        "modified_at": security.utcnow().isoformat(),
        "source": "sync-artifact",
        # Same rule as PUT /shares/{id}/sync-write: the plugin's
        # auto-sync pushes CRDT-backed text and says so; an agent key never can.
        "origin": resolve_sync_origin(request, auth_method),
    }

    if db.get_bind().dialect.name == "postgresql":
        changed = _push_folder_item_pg(db, share.id, path, fields, user_id)
    else:
        changed = _push_folder_item_orm(db, share, path, fields, user_id)

    if not changed:
        return {"message": "File content unchanged", "path": path}
    return {"message": "File content synced", "path": path}


@router.get("/shares/{slug}/files", response_model=dict)
def get_folder_file_content(
    slug: str,
    path: str = Query(..., description="File path within folder"),
    request: Request = None,
    response: Response = None,
    db: Session = Depends(get_db),
) -> dict:
    """
    Get individual file content from a folder share.

    Returns the content stored for a specific file within a folder share.
    Access control is based on share visibility:
    - PUBLIC: open
    - PROTECTED: web_session cookie required
    - PRIVATE: Casdoor/OAuth session (Bearer or access_token cookie)
              or ShareAgentKey with read/write scope
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Must be a folder share
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This endpoint is only for folder shares",
        )

    # Check access based on visibility
    if share.visibility == models.ShareVisibility.PROTECTED:
        session_token = request.cookies.get("web_session")
        if not session_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authentication required for protected share",
            )
        if not WebSessionService.validate_web_session(session_token, share.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or expired session",
            )

    if share.visibility == models.ShareVisibility.PRIVATE:
        _require_private_web_auth(request, share, db)
        if response is not None:
            for header_name, header_value in _private_embed_headers(settings).items():
                response.headers[header_name] = header_value

    # Find file in folder items
    folder_items = share.web_folder_items or []
    for item in folder_items:
        if item.get("path") == path:
            return {
                "path": path,
                "name": item.get("name"),
                "type": item.get("type"),
                "content": item.get("content", ""),
            }

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="File not found in folder share",
    )


@router.put("/shares/{slug}/content", status_code=status.HTTP_200_OK)
@limiter.limit("30/minute")  # Rate limit for content updates
def update_share_content(
    request: Request,
    slug: str,
    content_update: WebContentUpdateRequest,
    db: Session = Depends(get_db),
) -> dict:
    """
    Update document content for web editing.

    This endpoint allows users with editor role to update the content of a document.
    Only works for document shares (not folders).

    Access control:
    - Requires a JWT (Bearer token) proving the caller is the share owner or
      an editor-role member — for BOTH protected and private shares. A
      protected share's web_session cookie (knowledge of the view password)
      is a read-only credential and is never sufficient for write (TR-13,
      #7d32a104).
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Must be a document share
    if share.kind != models.ShareKind.DOC:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only document shares can be edited via web",
        )

    # Check authentication and editor role.
    #
    # TR-13 (#7d32a104): PROTECTED shares used to be allowed to write here
    # just by presenting a valid web_session cookie — i.e. by knowing the
    # share's view password. The old comment even said the quiet part
    # aloud: "we can't determine editor role [from a password alone], so
    # we allow editing if authenticated" — but knowing a share's password
    # is proof of VIEW access, not of editor identity. A protected share's
    # password only ever governed read visibility; write has always
    # required a real user account with owner/editor role, exactly like
    # PRIVATE shares — the visibility distinction is irrelevant for write,
    # so both now go through the identical JWT + owner-or-editor check.
    if share.visibility in (
        models.ShareVisibility.PROTECTED,
        models.ShareVisibility.PRIVATE,
    ):
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            # A PROTECTED share's web_session cookie proves only that the
            # caller knows the view password — distinguish "presented a
            # credential, just not a strong enough one" (403) from "no
            # credential of any kind" (401) for clearer client feedback.
            if share.visibility == models.ShareVisibility.PROTECTED and request.cookies.get(
                "web_session"
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Editor role required to edit this share",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )

        # Validate JWT and get user
        token = auth_header.split(" ")[1]
        try:
            from app.core import security as sec_module

            payload = sec_module.decode_access_token(token)
            user_id_str = payload.get("sub")
            if not user_id_str:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid token",
                )

            # Check if user is owner or has editor role
            from uuid import UUID

            user_id = UUID(user_id_str)
            if share.owner_user_id == user_id:
                # Owner can always edit
                pass
            else:
                # Check if user has editor role
                member_stmt = select(models.ShareMember).where(
                    models.ShareMember.share_id == share.id,
                    models.ShareMember.user_id == user_id,
                    models.ShareMember.role == models.ShareMemberRole.EDITOR,
                )
                member = db.execute(member_stmt).scalar_one_or_none()
                if not member:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Editor role required to edit this share",
                    )
        except HTTPException:
            raise  # re-raise 401/403 as-is; don't swallow 403 into a 401
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )
    else:
        # Public shares - anyone can view but editing requires authentication
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public shares cannot be edited via web. Use protected or private visibility.",
        )

    # Update content
    share.web_content = content_update.content
    share.web_content_updated_at = security.utcnow()
    db.commit()

    return {
        "message": "Content updated successfully",
        "updated_at": share.web_content_updated_at.isoformat(),
    }


def _get_indexable_shares(db: Session) -> list[models.Share]:
    """Shares eligible for robots.txt/sitemap.xml: published, indexable, and
    genuinely PUBLIC (TR-44) — without the visibility check a private/protected
    share flipped to web_published+web_noindex=false would leak its slug."""
    stmt = select(models.Share).where(
        models.Share.web_published == True,  # noqa: E712
        models.Share.web_noindex == False,  # noqa: E712
        models.Share.web_slug.isnot(None),
        models.Share.visibility == models.ShareVisibility.PUBLIC,
    )
    return list(db.execute(stmt).scalars().all())


@router.get("/robots.txt", response_class=Response)
def get_robots_txt(db: Session = Depends(get_db)) -> Response:
    """
    Dynamic robots.txt for web publishing domain.

    Crawl control only -- NOT index control. `Disallow` prevents a crawler
    from ever fetching a page, which means it never sees that page's
    `noindex` meta tag either; the two signals are mutually exclusive and
    `Disallow` always wins. Since `web_noindex` defaults to True
    (app/db/models.py), the previous "Disallow: / + per-share Allow" shape
    made `noindex` unreadable on the default path -- decided #a38092aa,
    executed #ffbe9108. Crawling is now allowed broadly; indexing is
    controlled entirely by each share's `noindex` tag plus sitemap.xml as
    the positive signal. Private/protected shares are unaffected -- they
    answer 401 regardless of robots.txt.
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled",
        )

    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /login",
        "",
    ]

    indexable_shares = _get_indexable_shares(db)

    # Sitemap reference stays a positive-only signal, gated on there being
    # something to list -- same eligibility _get_indexable_shares always
    # used, untouched by this change.
    if indexable_shares:
        domain = settings.web_publish_domain
        if not domain.startswith("http"):
            domain = f"https://{domain}"
        lines.append(f"Sitemap: {domain.rstrip('/')}/sitemap.xml")

    content = "\n".join(lines)
    return Response(content=content, media_type="text/plain")


@router.get("/sitemap.xml", response_class=Response)
def get_sitemap_xml(db: Session = Depends(get_db)) -> Response:
    """
    Dynamic sitemap.xml (TR-61) for the shares robots.txt advertises.

    Same eligibility as robots.txt's Allow rules: published, web_noindex=false,
    and visibility=PUBLIC (TR-44) — kept in one place (_get_indexable_shares)
    so the two endpoints can't drift apart on that filter.
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled",
        )

    domain = settings.web_publish_domain
    if not domain.startswith("http"):
        domain = f"https://{domain}"
    domain = domain.rstrip("/")

    indexable_shares = _get_indexable_shares(db)

    urls = []
    for share in indexable_shares:
        loc = escape(f"{domain}/{share.web_slug}")
        entry = [f"  <url>\n    <loc>{loc}</loc>"]
        if share.web_content_updated_at:
            lastmod = share.web_content_updated_at.strftime("%Y-%m-%d")
            entry.append(f"    <lastmod>{lastmod}</lastmod>")
        entry.append("  </url>")
        urls.append("\n".join(entry))

    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + ("\n" if urls else "")
        + "</urlset>\n"
    )
    return Response(content=content, media_type="application/xml")


def _get_minio_client() -> Minio:
    """Shared MinIO client with bounded timeouts."""
    return storage_client.get_minio_client()


def _ensure_minio_bucket(client: Minio, bucket_name: str) -> None:
    """Ensure MinIO bucket exists, create if not."""
    try:
        with storage_client.storage_errors("ensure_bucket"):
            if not client.bucket_exists(bucket_name):
                client.make_bucket(bucket_name)
    except S3Error as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to access storage: {e}",
        )


# Allowed image content types for web assets
ALLOWED_IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/svg+xml",
    "image/bmp",
    "image/x-icon",
}


@router.post("/shares/{slug}/assets", status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")  # Rate limit for asset uploads
def upload_web_asset(
    request: Request,
    slug: str,
    payload: WebAssetUploadRequest,
    db: Session = Depends(get_db),
) -> dict:
    """
    Upload a web asset (image) for a folder share.

    Stores the binary data in MinIO under key `web-assets/{share_id}/{path}`.
    Only authenticated users who are admin or owner/member of the share can upload.

    Max size: 5MB
    Allowed content types: PNG, JPEG, GIF, WebP, SVG, BMP, ICO
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Validate content type
    if payload.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid content type. Allowed: {', '.join(ALLOWED_IMAGE_TYPES)}",
        )

    # Decode base64 data
    try:
        binary_data = base64.b64decode(payload.data)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid base64 data",
        )

    # Check max size (5MB)
    if len(binary_data) > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Asset too large. Max size: 5MB",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Authenticate user via JWT token
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    token = auth_header.split(" ")[1]
    try:
        from uuid import UUID

        from app.core import security as sec_module

        payload_jwt = sec_module.decode_access_token(token)
        user_id_str = payload_jwt.get("sub")
        if not user_id_str:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )

        user_id = UUID(user_id_str)

        # Load user to check if admin
        user_stmt = select(models.User).where(models.User.id == user_id)
        user = db.execute(user_stmt).scalar_one_or_none()
        if not user:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User not found",
            )

        # Check if user is admin, owner, or member of the share
        is_authorized = user.is_admin or share.owner_user_id == user_id
        if not is_authorized:
            member_stmt = select(models.ShareMember).where(
                models.ShareMember.share_id == share.id,
                models.ShareMember.user_id == user_id,
            )
            member = db.execute(member_stmt).scalar_one_or_none()
            is_authorized = member is not None

        if not is_authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this share",
            )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )

    object_name = f"web-assets/{share.id}/{payload.path}"
    # Nothing below touches the database: hand the connection back before the
    # storage round-trip instead of holding it idle in a transaction.
    db.close()

    # Upload to MinIO
    client = _get_minio_client()
    bucket_name = settings.minio_bucket
    _ensure_minio_bucket(client, bucket_name)

    data_stream = io.BytesIO(binary_data)

    try:
        with storage_client.storage_errors("asset_upload"):
            client.put_object(
                bucket_name,
                object_name,
                data_stream,
                length=len(binary_data),
                content_type=payload.content_type,
            )
    except S3Error as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload asset: {e}",
        )

    # Untagged, never indexed: republishing a path removed by sync DELETE
    # makes it public again.
    sync_tombstones.clear(db, share.id, payload.path)

    return {
        "message": "Asset uploaded successfully",
        "path": payload.path,
        "size": len(binary_data),
    }


@router.get("/shares/{slug}/assets")
def serve_web_asset(
    slug: str,
    path: str = Query(..., description="Asset path within share"),
    request: Request = None,
    db: Session = Depends(get_db),
) -> Response:
    """
    Serve a web asset (image) from a folder share.

    Reads from MinIO bucket key `web-assets/{share_id}/{path}`.
    No auth required for public shares, session/JWT required for protected/private.
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Find share
    stmt = select(models.Share).where(
        models.Share.web_slug == slug,
        models.Share.web_published == True,  # noqa: E712
    )
    share = db.execute(stmt).scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found or not published",
        )

    # Check access based on visibility (same logic as get_folder_file_content)
    if share.visibility == models.ShareVisibility.PROTECTED:
        session_token = request.cookies.get("web_session")
        if not session_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authentication required for protected share",
            )
        if not WebSessionService.validate_web_session(session_token, share.id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or expired session",
            )

    if share.visibility == models.ShareVisibility.PRIVATE:
        _require_private_web_auth(request, share, db)

    indexed = any(item.get("path") == path for item in (share.web_folder_items or []))
    if not indexed and sync_tombstones.is_deleted(db, share.id, path):
        # Removed by sync DELETE; the bytes stay in storage only so a racing
        # upload keeps its own (objects written before the sync tag included).
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")

    # Read from MinIO
    client = _get_minio_client()
    bucket_name = settings.minio_bucket
    object_name = f"web-assets/{share.id}/{path}"

    try:
        with storage_client.storage_errors("asset"):
            minio_resp = client.get_object(bucket_name, object_name)
            try:
                data = minio_resp.read()
                content_type = minio_resp.headers.get("Content-Type", "application/octet-stream")
            finally:
                minio_resp.close()
                minio_resp.release_conn()

        if not indexed and is_sync_asset_object(minio_resp.headers):
            # A sync-written object whose path is not indexed: deleted, or its
            # index write never committed.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Asset not found",
            )

        headers: dict[str, str] = {}
        # SVG XSS mitigation: block script execution for SVG assets regardless of visibility.
        # SVG is XML that the browser renders and executes inline JS from — treat like HTML.
        headers["X-Content-Type-Options"] = "nosniff"
        if content_type == "image/svg+xml":
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            )

        if share.visibility == models.ShareVisibility.PUBLIC:
            headers["Cache-Control"] = "public, max-age=86400"
        elif share.visibility == models.ShareVisibility.PRIVATE:
            headers.update(_private_embed_headers(settings))

        return Response(content=data, media_type=content_type, headers=headers)
    except S3Error as e:
        if e.code == "NoSuchKey":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Asset not found",
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve asset: {e}",
        )


MAX_MESH_UPLOAD_SIZE = 25 * 1024 * 1024  # 25MB


def _validate_upload_path(path: str) -> None:
    """Raise 400 if path is invalid for mesh artifact upload."""
    validate_relative_path(path)


@router.post("/shares/{share_identifier}/upload", status_code=status.HTTP_200_OK)
async def upload_mesh_artifact(
    request: Request,
    share_identifier: str,
    path: str = Query(..., description="Relative file path within share"),
    db: Session = Depends(get_db),
) -> dict:
    """
    Upload a file artifact from a Mesh agent into a folder share.

    Auth: X-Agent-Key header — must match a non-revoked, non-expired ShareAgentKey for this share.
    Body: raw bytes (text or binary). Max 25MB.
    Storage: MinIO under web-assets/{share_id}/{path} (reuses existing serve path).
    Index: upserted into share.web_folder_items with source=mesh-artifact.
    Sync trigger: bumps share.web_content_updated_at so plugin pulls on next cycle.

    share_identifier: folder UUID (private/sync shares) or web_slug (web-published shares only).
    """
    import uuid as _uuid_mod

    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    # Path validation
    _validate_upload_path(path)

    # Resolve share: UUID-first (private + public), slug fallback (web-published only).
    try:
        _share_uuid = _uuid_mod.UUID(share_identifier)
        stmt = select(models.Share).where(models.Share.id == _share_uuid)
    except ValueError:
        stmt = select(models.Share).where(
            models.Share.web_slug == share_identifier,
            models.Share.web_published == True,  # noqa: E712
        )
    share = db.execute(stmt.with_for_update()).scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload only supported for folder shares",
        )

    # Agent-key auth (B1). Identity/standing via the shared resolver (same cycle
    # every X-Agent-Key call site needs); scope via the shared literal policy
    # (ADR-0001) — this route previously carried its own inline copy of both,
    # which is how a fourth, undetected scope-check divergence became possible
    # after #b69d73fb consolidated the other three (task #3870a0f1). Deliberately
    # NOT routed through the full `_auth_agent_key()` wrapper: that also enforces
    # `agent_key_creator_authorized`, a check this route has never applied, and
    # this is a scope-consolidation refactor, not a change to who can upload.
    agent_key = _resolve_share_agent_key(share, request, db)
    if not agent_key_scopes.satisfies(agent_key_scopes.parse_scopes(agent_key.scopes), "write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Agent key does not have write scope"
        )

    # Read body with size cap
    body = await request.body()
    if len(body) > MAX_MESH_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Max size: {MAX_MESH_UPLOAD_SIZE // (1024 * 1024)}MB",
        )

    mime = request.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()

    # Store in MinIO under web-assets/{share_id}/{path} (reuses existing serve path)
    object_name = f"web-assets/{share.id}/{path}"

    def store_object() -> None:
        minio_client = _get_minio_client()
        _ensure_minio_bucket(minio_client, settings.minio_bucket)
        try:
            with storage_client.storage_errors("mesh_upload"):
                minio_client.put_object(
                    settings.minio_bucket,
                    object_name,
                    io.BytesIO(body),
                    length=len(body),
                    content_type=mime,
                )
        except S3Error as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to store artifact: {e}",
            )

    # Blocking client: keep it off the event loop.
    await run_in_threadpool(store_object)

    logger.info(
        "agent_key.used",
        extra={
            "event": "agent_key.used",
            "key_id": str(agent_key.id),
            "share_id": str(share.id),
            "path": path,
            "ip": get_client_ip(request),
        },
    )

    # Upsert index entry in web_folder_items
    from sqlalchemy.orm.attributes import flag_modified

    now_iso = security.utcnow().isoformat()
    is_text = mime.startswith("text/") or mime in ("application/json", "application/xml")
    inline_content = (
        body.decode("utf-8", errors="replace") if (is_text and len(body) < 256 * 1024) else None
    )

    folder_items = list(share.web_folder_items or [])
    updated = False
    for item in folder_items:
        if item.get("path") == path:
            item.update(
                {
                    "name": path.split("/")[-1],
                    "type": "doc" if is_text else "asset",
                    "source": "mesh-artifact",
                    "mime": mime,
                    "size": len(body),
                    "modified_at": now_iso,
                    "storage_key": object_name,
                    "content": inline_content,
                }
            )
            updated = True
            break

    if not updated:
        folder_items.append(
            {
                "path": path,
                "name": path.split("/")[-1],
                "type": "doc" if is_text else "asset",
                "source": "mesh-artifact",
                "mime": mime,
                "size": len(body),
                "modified_at": now_iso,
                "storage_key": object_name,
                "content": inline_content,
            }
        )

    share.web_folder_items = folder_items
    flag_modified(share, "web_folder_items")

    # Sync trigger (D1): bump updated_at so plugin pulls on next cycle
    share.web_content_updated_at = security.utcnow()

    # Update key last_used_at
    agent_key.last_used_at = security.utcnow()

    db.commit()

    public_url = None
    if share.web_published and share.web_slug and settings.web_publish_domain:
        domain = settings.web_publish_domain
        if not domain.startswith("http"):
            domain = f"https://{domain}"
        if is_text:
            public_url = f"{domain.rstrip('/')}/{share.web_slug}/{path}"
        else:
            public_url = f"{domain.rstrip('/')}/{share.web_slug}/_assets/{path}"

    return {
        "ok": True,
        "share_id": str(share.id),
        "path": path,
        "size_bytes": len(body),
        "modified_at": now_iso,
        "public_url": public_url,
    }


def _resolve_share_for_agent(share_identifier: str, db: Session) -> models.Share:
    """Resolve share by UUID (private/sync) or slug (web-published only).

    Raises 404 if not found or not a folder share.
    """
    import uuid as _uuid_mod

    try:
        _uuid = _uuid_mod.UUID(share_identifier)
        stmt = select(models.Share).where(models.Share.id == _uuid)
    except ValueError:
        stmt = select(models.Share).where(
            models.Share.web_slug == share_identifier,
            models.Share.web_published == True,  # noqa: E712
        )
    share = db.execute(stmt).scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This endpoint only supports folder shares",
        )
    return share


def _resolve_share_agent_key(
    share: models.Share, request: Request, db: Session
) -> models.ShareAgentKey:
    """Look up and validate the X-Agent-Key header against the given share.

    Covers only identity/standing (hash lookup, share match, revoked, expired) —
    NOT scope. Every X-Agent-Key call site needs this same cycle; previously
    ``upload_mesh_artifact`` carried its own copy (task #3870a0f1), which is how
    a fourth, undetected scope-check divergence became possible after #b69d73fb
    consolidated the other three. Scope policy stays out of this helper on
    purpose — callers apply ``agent_key_scopes`` themselves, since what "the
    right scope" means differs per route (see ADR-0001).
    """
    raw_key = request.headers.get("X-Agent-Key")
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="X-Agent-Key header required"
        )

    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    agent_key = db.execute(
        select(models.ShareAgentKey).where(models.ShareAgentKey.key_hash == key_hash)
    ).scalar_one_or_none()

    if agent_key is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent key")
    if agent_key.share_id != share.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Agent key not valid for this share"
        )
    if agent_key.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Agent key has been revoked"
        )
    if agent_key.expires_at is not None:
        exp = agent_key.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=_tz.utc)
        if exp < security.utcnow():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Agent key has expired"
            )
    return agent_key


@router.get("/shares/{share_identifier}/agent-key", response_model=AgentKeySelfDescribeResponse)
def describe_own_agent_key(
    request: Request,
    share_identifier: str,
    db: Session = Depends(get_db),
) -> AgentKeySelfDescribeResponse:
    """
    Let an agent key holder read its own key's metadata.

    Returns the metadata the identity/standing check (_resolve_share_agent_key)
    already reads to decide whether the request may proceed at all — scopes,
    expires_at, last_used_at — so a caller can learn its own lifetime and scope
    grant without waiting to be denied by some other route first. No scope is
    required to call this: a write-only key must be able to discover that it
    is write-only, which is exactly the case a scope requirement would break.

    Never returns key_hash, the raw key, revoked_at, created_by, or any other
    key on the same share.

    Auth: X-Agent-Key header — must be non-revoked, non-expired, and valid for
    this share; any scope. Does NOT update last_used_at — self-describing is
    not "using" the key for its purpose, and last_used_at exists to answer "is
    this key actually in use", which a polling settings screen would corrupt
    into a permanent "now" if reading it counted as use.
    share_identifier: folder UUID (private/sync shares) or web_slug (web-published only).
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    share = _resolve_share_for_agent(share_identifier, db)
    agent_key = _resolve_share_agent_key(share, request, db)

    return AgentKeySelfDescribeResponse(
        id=str(agent_key.id),
        label=agent_key.label,
        share_id=str(agent_key.share_id),
        scopes=sorted(agent_key_scopes.parse_scopes(agent_key.scopes)),
        expires_at=agent_key.expires_at,
        last_used_at=agent_key.last_used_at,
    )


@router.get("/agent-key", response_model=AgentKeyWhoAmIResponse)
def describe_agent_key_without_share(
    request: Request,
    db: Session = Depends(get_db),
) -> AgentKeyWhoAmIResponse:
    """
    Self-describe for a key holder that does not know its own share.

    A key is bound to exactly one share (ShareAgentKey.share_id is NOT NULL)
    and is looked up by key_hash globally, so the share does not need to be in
    the path. Mesh holds only the key, not a Team Relay user token, and needs
    this to show which share a pasted key belongs to instead of asking for the
    share UUID by hand.

    Same contract as describe_own_agent_key — any scope, last_used_at not
    touched, never key material — plus the key creator's standing over the
    share is checked, as on every other agent-key route that reads share data.
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    raw_key = request.headers.get("X-Agent-Key")
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="X-Agent-Key header required"
        )
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    share = db.execute(
        select(models.Share)
        .join(models.ShareAgentKey, models.ShareAgentKey.share_id == models.Share.id)
        .where(models.ShareAgentKey.key_hash == key_hash)
    ).scalar_one_or_none()
    if share is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent key")

    # Revoked/expired policy stays in one place: the share-bound resolver.
    agent_key = _resolve_share_agent_key(share, request, db)
    if not share_service.agent_key_creator_authorized(db, agent_key, share):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent key creator is no longer an owner or member of this share",
        )

    return AgentKeyWhoAmIResponse(
        id=str(agent_key.id),
        label=agent_key.label,
        share_id=str(agent_key.share_id),
        scopes=sorted(agent_key_scopes.parse_scopes(agent_key.scopes)),
        expires_at=agent_key.expires_at,
        last_used_at=agent_key.last_used_at,
        share=AgentKeyShareSummary(
            id=str(share.id),
            kind=share.kind.value,
            path=share.path,
            web_slug=share.web_slug,
            web_published=bool(share.web_published),
        ),
    )


def _auth_agent_key(
    share: models.Share, request: Request, db: Session, required_scope: str | None = None
) -> models.ShareAgentKey:
    """Validate X-Agent-Key header against the given share.

    Returns the ShareAgentKey row on success; raises HTTPException on failure.
    If required_scope is given, the key must have that scope (e.g. "read" or "write").
    """
    agent_key = _resolve_share_agent_key(share, request, db)
    # Third helper, same policy object (ADR-0001). Only ever called with
    # required_scope="write" today; routed through the shared check so a future
    # read-requiring caller cannot silently reintroduce a fourth answer.
    if required_scope and not agent_key_scopes.satisfies(
        agent_key_scopes.parse_scopes(agent_key.scopes), required_scope
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Agent key does not have {required_scope} scope",
        )
    if not share_service.agent_key_creator_authorized(db, agent_key, share):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent key creator is no longer an owner or member of this share",
        )
    return agent_key


def _auth_share_read_access(share: models.Share, request: Request, db: Session) -> str:
    """Authenticate a read request for a folder share via X-Agent-Key or Bearer JWT.

    Returns 'agent_key' or 'bearer' indicating which credential succeeded.
    For agent-key auth, updates last_used_at on the key row (caller must db.commit()).
    Raises HTTPException 401/403 if no valid credential is present.
    """
    import hashlib as _hl
    from datetime import timezone as _tz

    # --- Agent-key path (takes priority if header present) ---
    raw_key = request.headers.get("X-Agent-Key")
    if raw_key:
        key_hash = _hl.sha256(raw_key.encode()).hexdigest()
        agent_key = db.execute(
            select(models.ShareAgentKey).where(models.ShareAgentKey.key_hash == key_hash)
        ).scalar_one_or_none()
        if agent_key is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent key"
            )
        if agent_key.share_id != share.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Agent key not valid for this share"
            )
        if agent_key.revoked_at is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Agent key has been revoked"
            )
        if agent_key.expires_at is not None:
            exp = agent_key.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=_tz.utc)
            if exp < security.utcnow():
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="Agent key has expired"
                )
        # Same policy object as _require_private_web_auth — see ADR-0001. These
        # two helpers used to disagree about whether a write-only key may read,
        # on route families that return identical bytes (#b69d73fb).
        #
        # Deliberately NO grace here. Grace exists to keep the LENIENT routes
        # behaving exactly as they did while their population is measured; it is
        # not a licence to widen this one. These routes are UUID-addressable and
        # therefore reach shares that were never web-published — where a
        # write-only key can read nothing today. Extending grace here would hand
        # five external customers' write-only keys read access to unpublished
        # private vault content, which is the regression this whole change exists
        # to avoid. Convergence happens by the lenient side tightening.
        if not agent_key_scopes.satisfies(agent_key_scopes.parse_scopes(agent_key.scopes), "read"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Agent key does not have read scope",
            )
        agent_key.last_used_at = security.utcnow()
        return "agent_key"

    # --- Bearer JWT path ---
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:]
        try:
            payload = security.decode_access_token(token)
            user_id_str = payload.get("sub")
            if not user_id_str:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
                )
            user_id = UUID(user_id_str)
            user = db.execute(
                select(models.User).where(models.User.id == user_id)
            ).scalar_one_or_none()
            if not user or not user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive"
                )
            if share.owner_user_id == user_id:
                return "bearer"
            member = db.execute(
                select(models.ShareMember).where(
                    models.ShareMember.share_id == share.id,
                    models.ShareMember.user_id == user_id,
                )
            ).scalar_one_or_none()
            if member is not None:
                return "bearer"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to this share"
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=(
            "Authentication required: provide X-Agent-Key header or Authorization: Bearer <token>"
        ),
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.post("/shares/{share_id}/sync-upload", status_code=status.HTTP_200_OK)
@limiter.limit("30/minute")
async def sync_upload(
    request: Request,
    share_id: str,
    path: str = Query(..., description="Relative file path within share"),
    db: Session = Depends(get_db),
) -> dict:
    """
    Upload a file from a Mesh agent into the relay CAS and register it for sync.

    Auth: X-Agent-Key header — non-revoked, non-expired key with write scope for this share.
    Body: raw bytes. Max 25 MB.
    Storage: MinIO under sync-uploads/{share_id}/{sha256} (CAS-style, same bucket as relay-server).
    Index: upserted into share.web_folder_items with source=sync-artifact.
    Sync trigger: bumps share.web_content_updated_at so plugin pulls on next cycle.

    Returns sync_url (relay WebSocket URL for the share) and web_url (web-publish URL) so the
    caller knows where the file will be reachable after the next plugin sync cycle.
    """
    import hashlib
    import uuid as _uuid_mod

    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    _validate_upload_path(path)

    # Resolve share by UUID or web slug.
    try:
        _share_uuid = _uuid_mod.UUID(share_id)
        _stmt = select(models.Share).where(models.Share.id == _share_uuid)
    except ValueError:
        _stmt = select(models.Share).where(
            models.Share.web_slug == share_id,
            models.Share.web_published == True,  # noqa: E712
        )

    # H-M pool-lock: fetch without row lock for read + auth; MinIO upload runs unlocked.
    share = db.execute(_stmt).scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="sync-upload only supported for folder shares",
        )
    agent_key = _auth_agent_key(share, request, db, required_scope="write")
    share_pk, agent_key_id = share.id, agent_key.id
    # Authentication is read-only. Return the connection before the body read
    # and the object write: neither needs the database, and a slow client or a
    # slow store must not hold a pool slot (or a transaction) meanwhile.
    db.close()

    body = await request.body()
    if len(body) > MAX_MESH_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Max size: {MAX_MESH_UPLOAD_SIZE // (1024 * 1024)}MB",
        )

    mime = request.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
    sha256 = hashlib.sha256(body).hexdigest()
    is_text = mime.startswith("text/") or mime in ("application/json", "application/xml")

    # Storage: text files go to CAS (dedup for Obsidian plugin); binary assets go to
    # web-assets/{share_id}/{path} so the _assets/ serve endpoint can find them by path.
    if is_text:
        storage_key = f"sync-uploads/{share_pk}/{sha256}"
    else:
        storage_key = f"web-assets/{share_pk}/{path}"

    def store_object() -> None:
        minio_client = _get_minio_client()
        _ensure_minio_bucket(minio_client, settings.minio_bucket)
        try:
            with storage_client.storage_errors("sync_upload"):
                minio_client.put_object(
                    settings.minio_bucket,
                    storage_key,
                    io.BytesIO(body),
                    length=len(body),
                    content_type=mime,
                    metadata=None if is_text else SYNC_ASSET_METADATA,
                )
        except S3Error as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to store artifact: {e}",
            )

    # Blocking client: keep it off the event loop.
    await run_in_threadpool(store_object)

    logger.info(
        "agent_key.used",
        extra={
            "event": "sync_upload",
            "key_id": str(agent_key_id),
            "share_id": str(share_pk),
            "path": path,
            "sha256": sha256,
            "ip": get_client_ip(request),
        },
    )

    # H-M pool-lock: now acquire the row lock only for the JSONB mutation (no I/O under lock).
    from sqlalchemy.orm.attributes import flag_modified

    share = db.execute(_stmt.with_for_update()).scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")

    # Upsert into web_folder_items with sync-artifact source.
    now_iso = security.utcnow().isoformat()
    inline_content = (
        body.decode("utf-8", errors="replace") if (is_text and len(body) < 256 * 1024) else None
    )

    folder_items = list(share.web_folder_items or [])
    updated = False
    for item in folder_items:
        if item.get("path") == path:
            item.update(
                {
                    "name": path.split("/")[-1],
                    "type": "doc" if is_text else "asset",
                    "source": "sync-artifact",
                    "mime": mime,
                    "size": len(body),
                    "sha256": sha256,
                    "modified_at": now_iso,
                    "storage_key": storage_key,
                    "content": inline_content,
                    # An agent upload replaces whatever version was there,
                    # including a crdt mirror: the vaults must pull it.
                    "origin": SYNC_ORIGIN_EXTERNAL,
                }
            )
            updated = True
            break

    if not updated:
        folder_items.append(
            {
                "path": path,
                "name": path.split("/")[-1],
                "type": "doc" if is_text else "asset",
                "source": "sync-artifact",
                "mime": mime,
                "size": len(body),
                "sha256": sha256,
                "modified_at": now_iso,
                "storage_key": storage_key,
                "content": inline_content,
                "origin": SYNC_ORIGIN_EXTERNAL,
            }
        )

    share.web_folder_items = folder_items
    flag_modified(share, "web_folder_items")
    share.web_content_updated_at = security.utcnow()
    agent_key = db.get(models.ShareAgentKey, agent_key_id)
    if agent_key is not None:
        agent_key.last_used_at = security.utcnow()
    db.commit()

    # Build response URLs.
    relay_base = str(settings.relay_public_url).rstrip("/")
    sync_url = f"{relay_base}/{share.id}"

    web_url = None
    if share.web_published and share.web_slug and settings.web_publish_domain:
        domain = settings.web_publish_domain
        if not domain.startswith("http"):
            domain = f"https://{domain}"
        if is_text:
            web_url = f"{domain.rstrip('/')}/{share.web_slug}/{path}"
        else:
            web_url = f"{domain.rstrip('/')}/{share.web_slug}/_assets/{path}"

    return {
        "sync_url": sync_url,
        "web_url": web_url,
        "path": path,
    }


@router.get("/shares/{share_identifier}/files-index")
def list_mesh_files(
    request: Request,
    share_identifier: str,
    db: Session = Depends(get_db),
) -> dict:
    """
    List files in a folder share.

    Returns the share's file index: mapping path → {type, mime, size, modified_at, source}.
    Content is never included; use /download to fetch individual file content.

    Auth: X-Agent-Key header (returns all items) or Authorization: Bearer JWT (returns
    sync-artifact items only — for plugin inbound sync).
    share_identifier: folder UUID (private/sync shares) or web_slug (web-published only).
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    share = _resolve_share_for_agent(share_identifier, db)
    auth_method = _auth_share_read_access(share, request, db)

    folder_items = share.web_folder_items or []
    if auth_method == "bearer":
        folder_items = [item for item in folder_items if item.get("type") == "sync-artifact"]

    files = {
        item["path"]: {
            "type": item.get("type", "doc"),
            "mime": item.get("mime"),
            "size": item.get("size"),
            "modified_at": item.get("modified_at"),
            "source": item.get("source"),
        }
        for item in folder_items
        if item.get("path")
    }

    db.commit()

    return {"share_id": str(share.id), "files": files}


@router.get("/shares/{share_identifier}/download")
def download_mesh_artifact(
    request: Request,
    share_identifier: str,
    path: str = Query(..., description="Relative file path within share"),
    db: Session = Depends(get_db),
) -> Response:
    """
    Download a file artifact from a folder share.

    Resolution order: inline content in JSONB index → MinIO storage.

    Auth: X-Agent-Key header or Authorization: Bearer JWT.
    share_identifier: folder UUID (private/sync shares) or web_slug (web-published only).
    """
    settings = get_settings()
    if not settings.web_publish_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Web publishing is not enabled on this server",
        )

    _validate_upload_path(path)

    share = _resolve_share_for_agent(share_identifier, db)
    _auth_share_read_access(share, request, db)

    folder_items = share.web_folder_items or []
    for item in folder_items:
        if item.get("path") != path:
            continue

        content_str = item.get("content")
        if content_str is not None:
            mime = item.get("mime", "text/plain; charset=utf-8")
            content_bytes = (
                content_str.encode("utf-8") if isinstance(content_str, str) else content_str
            )
            db.commit()
            return Response(content=content_bytes, media_type=mime)

        storage_key = item.get("storage_key")
        if storage_key:
            mime = item.get("mime", "application/octet-stream")
            # Persist the key's last_used_at and return the connection before
            # the storage read: a slow store must not hold a transaction open.
            db.commit()
            db.close()
            minio_client = _get_minio_client()
            try:
                with storage_client.storage_errors("download"):
                    resp = minio_client.get_object(settings.minio_bucket, storage_key)
                    try:
                        data = resp.read()
                    finally:
                        resp.close()
                        resp.release_conn()
            except S3Error as e:
                if e.code == "NoSuchKey":
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND, detail="File not found in storage"
                    )
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to retrieve file: {e}",
                )
            return Response(content=data, media_type=mime)

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"File not found: {path}")
