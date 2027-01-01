from __future__ import annotations

import enum
import hashlib
import io
import logging
import threading
import time
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import anyio.from_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from jwt.exceptions import InvalidTokenError
from minio import Minio
from minio.error import S3Error
from pydantic import BaseModel
from slowapi import Limiter
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.api import deps
from app.api.admission import db_admission_slot
from app.clients import storage_client
from app.core import agent_key_scopes, security
from app.core.config import get_settings
from app.core.http import get_client_ip
from app.core.metrics import SHARE_UPDATE_COALESCED_TOTAL
from app.core.path_validation import validate_relative_path
from app.core.ratelimit import rate_limit_key
from app.core.sync_origin import (
    SYNC_ASSET_METADATA,
    SYNC_ORIGIN_EXTERNAL,
    item_sync_origin,
    resolve_sync_origin,
)
from app.db import models
from app.db.session import get_db
from app.schemas import share as share_schema
from app.services import (
    billing_service,
    posthog_service,
    share_service,
    sync_tombstones,
    usage_service,
)
from app.services.notification_service import get_notification_service

router = APIRouter(prefix="/shares", tags=["shares"])
limiter = Limiter(key_func=rate_limit_key)
logger = logging.getLogger(__name__)


@router.get("", response_model=list[share_schema.ShareListItem])
def list_shares(
    kind: models.ShareKind | None = Query(
        default=None, description="Filter by share kind (doc or folder)"
    ),
    owned_only: bool = Query(default=False, description="Only return shares owned by current user"),
    member_only: bool = Query(
        default=False, description="Only return shares where user is a member"
    ),
    skip: int = Query(default=0, ge=0, description="Pagination offset"),
    limit: int = Query(default=50, ge=1, le=100, description="Maximum results per page"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    """
    List all shares accessible to the current user.

    Returns shares where user is either:
    - Owner of the share
    - Explicit member of the share

    Use filters to narrow down results:
    - kind: Filter by 'doc' or 'folder'
    - owned_only: Only show shares you own
    - member_only: Only show shares where you're a member (not owner)
    - skip/limit: Pagination
    """
    return share_service.list_user_shares(
        db=db,
        user=current_user,
        kind=kind,
        owned_only=owned_only,
        member_only=member_only,
        skip=skip,
        limit=limit,
    )


def _billing_owner(db: Session, share: models.Share, current_user: models.User) -> models.User:
    """Resolve the user whose plan governs a share's billing limits (its owner).

    Share mutations may be performed by an admin acting on someone else's
    share (ensure_owner_or_admin allows both) — quotas always apply to the
    owner, not the acting admin.
    """
    if share.owner_user_id == current_user.id:
        return current_user
    owner = db.query(models.User).filter_by(id=share.owner_user_id).first()
    return owner or current_user


@router.post("", response_model=share_schema.ShareRead, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")  # Max 20 share creations per minute per IP
async def create_share(
    request: Request,
    payload: share_schema.ShareCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    settings = get_settings()
    share_warning = publication_warning = None
    if settings.billing_enabled:
        casdoor_id = billing_service.get_casdoor_id(db, current_user)
        share_count = usage_service.count_user_shares(db, current_user.id)
        published_count = (
            usage_service.count_web_published(db, current_user.id) if payload.web_published else 0
        )
        owner_id = current_user.id
        db.close()
        share_warning = await billing_service.check_limit(
            casdoor_id, "max_shares", share_count, owner_id
        )
        if payload.web_published:
            publication_warning = await billing_service.check_limit(
                casdoor_id,
                "max_web_published",
                published_count,
                owner_id,
            )
            await billing_service.check_visibility(casdoor_id, payload.visibility.value)
        db.add(current_user)

    share = share_service.create_share(db, current_user, payload)
    if share_warning is not None:
        share_warning()
    if publication_warning is not None:
        publication_warning()

    # Queue notifications (queues to DB, actual delivery is async via workers)
    notification_service = get_notification_service()
    ip_address = get_client_ip(request)
    user_agent = request.headers.get("user-agent")

    await notification_service.notify_share_created(db, share, current_user, ip_address, user_agent)

    # Build response with web_url
    response = share_schema.ShareRead.model_validate(share)
    response.web_url = share_service.get_web_url(share)
    db.close()
    return response


@router.get("/{share_id}", response_model=share_schema.ShareRead)
def read_share(
    share_id: uuid.UUID,
    password: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
):
    share = share_service.get_share(db, share_id)
    share_service.ensure_read_access(db, share, current_user, password=password)
    # Build response with web_url
    response = share_schema.ShareRead.model_validate(share)
    response.web_url = share_service.get_web_url(share)
    db.close()
    return response


class SyncArtifactItem(BaseModel):
    path: str
    sha256: str
    size: int
    updated_at: str
    type: str = "sync-artifact"
    # Who produced the stored version: "crdt" = an Obsidian client
    # mirrored its live CRDT text here, so every other client already has it via
    # the relay and must not write it to disk again; "external" = anything else
    # (Mesh/agent writes, legacy items without the field), which the plugin's
    # inbound downloader has to pull into the vault.
    origin: str = "external"


def _get_minio_client() -> Minio:
    """Shared MinIO client with bounded timeouts."""
    return storage_client.get_minio_client()


def _ensure_minio_bucket(client: Minio, bucket_name: str) -> None:
    try:
        with storage_client.storage_errors("ensure_bucket"):
            if not client.bucket_exists(bucket_name):
                client.make_bucket(bucket_name)
    except S3Error as e:
        raise HTTPException(status_code=500, detail=f"Failed to access storage: {e}")


# --- Sync-protocol authentication -------------------------------------------
#
# The /shares/{id}/files-index + /download + /sync-write trio is the SYNC
# PROTOCOL: unlike the /v1/web/ family it carries `sha256` and `updated_at`, so
# it is the only surface on which a caller can reconcile two copies of a
# document instead of blindly overwriting one with the other.
#
# It used to be user-JWT-only (`Depends(deps.get_current_user)`), which meant
# the agent key a Mesh project is configured with — a credential that is
# already trusted to write the same share's bytes through
# /v1/web/shares/{id}/sync-upload — could not read a document's hash, and so
# could not write safely. Task #ee1745ce extends that SAME key to this
# protocol; it does not mint a second credential or a service user.
#
# Scope policy is the literal one (ADR-0001) via
# share_service.authenticate_agent_key: `write` does not imply `read`, and
# there is deliberately no lenient-read grace here — these routes are
# UUID-addressable and therefore reach shares that were never web-published.


def _authorize_share_sync(
    request: Request,
    share: models.Share,
    db: Session,
    current_user: models.User | None,
    *,
    required_scope: str,
) -> tuple[str, models.ShareAgentKey | None]:
    """Authorize a sync-protocol request via X-Agent-Key or user JWT.

    Returns (method, agent_key): method is "agent_key" or "user"; agent_key is
    the authenticated row when method == "agent_key", else None. Exposing the
    row (not just the fact that `required_scope` was satisfied) lets a caller
    that needs to know MORE than the one scope it required — e.g. file-token
    minting, which only requires `read` to mint but must remember whether that
    same key also holds `write` — inspect `agent_key.scopes` without a second
    authentication round trip. The agent-key branch also checks the key's
    standing (creator still owner/member/admin) and the literal scope, and
    stamps last_used_at — committed here, because the read routes commit
    nothing of their own and an uncommitted stamp would be silently discarded.
    Failing to record usage must never fail the request.
    """
    raw_key = request.headers.get("X-Agent-Key")
    if raw_key:
        agent_key = share_service.authenticate_agent_key(
            db, share, raw_key, required_scope=required_scope
        )
        agent_key.last_used_at = security.utcnow()
        try:
            db.commit()
        except Exception:  # pragma: no cover - telemetry must not 500
            db.rollback()
        return "agent_key", agent_key

    if current_user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing credentials")

    if required_scope == "write":
        share_service.ensure_write_access(db, share, current_user)
    else:
        share_service.ensure_read_access(db, share, current_user)
    return "user", None


@router.get("/{share_id}/files-index", response_model=list[SyncArtifactItem])
def get_share_files_index(
    request: Request,
    share_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
) -> list[SyncArtifactItem]:
    """
    List sync-artifact files for a share (sync protocol).

    Returns only items uploaded via sync-upload (source=sync-artifact) in
    SyncArtifactItem format expected by the Obsidian plugin InboundFileDownloader.
    Each item carries `sha256` + `updated_at` — the values a caller feeds back
    into `If-Match` on PUT /sync-write.

    Auth: Authorization: Bearer <user JWT>, or X-Agent-Key with `read` scope.
    """
    share = share_service.get_share(db, share_id)
    _authorize_share_sync(request, share, db, current_user, required_scope="read")

    folder_items = share.web_folder_items or []
    # Snapshot loaded JSON before closing: authorization may have committed
    # telemetry and expired the ORM row. No DB work is needed while building
    # or sending the index (which can be several megabytes).
    db.close()
    result = []
    for item in folder_items:
        if item.get("source") != "sync-artifact":
            continue
        sha256 = item.get("sha256")
        if not sha256:
            continue
        result.append(
            SyncArtifactItem(
                path=item["path"],
                sha256=sha256,
                size=item.get("size", 0),
                updated_at=item.get("modified_at", ""),
                origin=item_sync_origin(item),
            )
        )
    return result


def _sync_read_headers(item: dict[str, Any]) -> dict[str, str]:
    """ETag/X-Updated-At for a sync-protocol read.

    The ETag is the item's stored sha256 — the exact token PUT /sync-write
    expects back in If-Match, so a caller can do read → edit → conditional
    write off a single GET without a second index call.
    """
    headers: dict[str, str] = {}
    sha256 = item.get("sha256")
    if sha256:
        headers["ETag"] = f'"{sha256}"'
    modified_at = item.get("modified_at")
    if modified_at:
        headers["X-Updated-At"] = str(modified_at)
    return headers


@router.get("/{share_id}/download")
def download_share_file(
    request: Request,
    share_id: uuid.UUID,
    path: str = Query(..., description="Relative file path within share"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
) -> Response:
    """
    Download a file by relative path (sync protocol).

    Resolution order: inline content in JSONB index → MinIO storage.
    Responds with `ETag: "<sha256>"` and `X-Updated-At` when the index knows them.

    Auth: Authorization: Bearer <user JWT>, or X-Agent-Key with `read` scope.
    """
    share = share_service.get_share(db, share_id)
    _authorize_share_sync(request, share, db, current_user, required_scope="read")

    folder_items = share.web_folder_items or []
    # Return the connection before object storage access or response sending.
    # Keeping the loaded JSON list does not require a live ORM transaction.
    db.close()
    for item in folder_items:
        if item.get("path") != path:
            continue

        extra_headers = _sync_read_headers(item)

        content_str = item.get("content")
        if content_str is not None:
            mime = item.get("mime", "text/plain; charset=utf-8")
            content_bytes = (
                content_str.encode("utf-8") if isinstance(content_str, str) else content_str
            )
            return Response(content=content_bytes, media_type=mime, headers=extra_headers)

        storage_key = item.get("storage_key")
        if storage_key:
            settings = get_settings()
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
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="File not found in storage",
                    )
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to retrieve file: {e}",
                )
            mime = item.get("mime", "application/octet-stream")
            return Response(content=data, media_type=mime, headers=extra_headers)

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"File not found: {path}",
    )


# --- Sync-protocol conditional write ----------------------------------------

# Same 25MB ceiling as the web-publish family's mesh/sync uploads.
MAX_SYNC_WRITE_SIZE = 25 * 1024 * 1024


class SyncWriteResult(BaseModel):
    path: str
    sha256: str
    size: int
    updated_at: str


def _parse_etag_value(raw: str) -> str:
    """Normalise one entity-tag: strip W/ prefix, quotes and case."""
    value = raw.strip()
    if value.startswith("W/"):
        value = value[2:].strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    return value.strip().lower()


def _sync_entry_exists(item: dict[str, Any] | None) -> bool:
    """Reserve paths for folders and stored files, but allow filling navigation entries."""
    if item is None:
        return False
    return item.get("type") == "folder" or any(
        item.get(key) for key in ("source", "sha256", "storage_key", "content")
    )


def _require_sync_precondition(
    if_match: str | None,
    if_none_match: str | None,
    current: dict[str, Any] | None,
    path: str,
) -> None:
    """Enforce compare-and-swap on a sync-protocol write.

    Why this exists at all: before #ee1745ce the server had NO conditional
    write anywhere — `/v1/web/.../sync-upload` computes the sha256 of whatever
    body it is handed and stores it, so two writers silently last-write-wins.
    A credential that can write documents without proving which version it is
    replacing cannot be given to an automated agent, so the precondition is
    mandatory rather than opt-in: a write with neither header is 428, never an
    unchecked overwrite.

    - ``If-Match: <sha256>``  — the item must exist and its stored sha256 must
      be one of the supplied tags.
    - ``If-None-Match: *``    — the path must be absent or a navigation-only entry.
    - ``If-Match: *`` is rejected: RFC-wise it only asserts existence, which is
      precisely the blind overwrite this endpoint refuses to perform.
    """
    if if_match is not None and if_none_match is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Send either If-Match or If-None-Match, not both",
        )

    if if_none_match is not None:
        if _parse_etag_value(if_none_match) != "*":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="If-None-Match is only supported as '*' (create-only)",
            )
        if _sync_entry_exists(current):
            raise HTTPException(
                status_code=status.HTTP_412_PRECONDITION_FAILED,
                detail=f"File already exists: {path}",
            )
        return

    if if_match is None:
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail=(
                "If-Match: <sha256> (or If-None-Match: * to create) is required — "
                "unconditional writes are not accepted on the sync protocol"
            ),
        )

    candidates = {_parse_etag_value(part) for part in if_match.split(",") if part.strip()}
    if "*" in candidates:
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail="If-Match: * is not accepted — supply the sha256 of the version you replace",
        )
    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="If-Match header is empty"
        )
    if current is None:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail=f"File not found: {path}",
        )
    stored = str(current.get("sha256") or "").lower()
    if not stored or stored not in candidates:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail="sha256 mismatch: the file changed since it was read",
        )


def _lock_for_sync_write(
    db: Session,
    share_id: uuid.UUID,
    path: str,
    if_match: str | None,
    if_none_match: str | None,
) -> tuple[models.Share, list[dict], dict | None]:
    """Row-lock the share and check the If-Match/If-None-Match precondition."""
    locked = db.execute(
        select(models.Share).where(models.Share.id == share_id).with_for_update()
    ).scalar_one_or_none()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
    folder_items = list(locked.web_folder_items or [])
    current = next((i for i in folder_items if i.get("path") == path), None)
    _require_sync_precondition(if_match, if_none_match, current, path)
    return locked, folder_items, current


def _put_sync_object(storage_key: str, body: bytes, mime: str, is_text: bool) -> None:
    settings = get_settings()
    minio_client = _get_minio_client()
    _ensure_minio_bucket(minio_client, settings.minio_bucket)
    try:
        with storage_client.storage_errors("sync_write"):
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
            detail=f"Failed to store document: {e}",
        )


def _apply_sync_write(
    db: Session,
    share_id: uuid.UUID,
    path: str,
    body: bytes,
    mime: str,
    is_text: bool,
    sha256: str,
    if_match: str | None,
    if_none_match: str | None,
    origin: str = SYNC_ORIGIN_EXTERNAL,
    sync_user_id: uuid.UUID | None = None,
) -> tuple[SyncWriteResult, bool]:
    """Locked compare-and-swap for PUT /sync-write; blocking, run off the loop."""
    # Same storage layout as web-publish sync-upload: text is content-addressed
    # (dedup for the plugin), binary keeps its path so /_assets/ can serve it.
    storage_key = (
        f"sync-uploads/{share_id}/{sha256}" if is_text else f"web-assets/{share_id}/{path}"
    )
    try:
        if is_text:
            # A content-addressed object holds the same bytes whoever writes it, so
            # it is stored outside the lock: fail fast on a stale tag, release the
            # row lock and the connection for the storage round-trip, then re-check
            # the precondition when swapping the index entry.
            _lock_for_sync_write(db, share_id, path, if_match, if_none_match)
            db.rollback()
            _put_sync_object(storage_key, body, mime, is_text)
        locked, folder_items, current = _lock_for_sync_write(
            db, share_id, path, if_match, if_none_match
        )
        if not is_text:
            # Path-keyed asset: a writer that loses the swap must not overwrite the
            # winner's bytes, so this put stays under the row lock. The storage
            # client's connect/read timeouts bound how long the lock is held.
            _put_sync_object(storage_key, body, mime, is_text)

        changed_at = security.utcnow()
        now_iso = changed_at.isoformat()
        content_changed = current is None or current.get("sha256") != sha256
        inline_content = (
            body.decode("utf-8", errors="replace") if (is_text and len(body) < 256 * 1024) else None
        )
        entry = {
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
            # Always set, never inherited: an external write over a crdt item
            # must stop being skipped by the clients' inbound path.
            "origin": origin,
        }
        is_new_file = not _sync_entry_exists(current)
        if current is None:
            folder_items.append(entry)
        else:
            current.update(entry)

        locked.web_folder_items = folder_items
        flag_modified(locked, "web_folder_items")
        locked.web_content_updated_at = changed_at
        if sync_user_id is not None and content_changed:
            posthog_service.track_sync_change(db, sync_user_id, changed_at)
        db.commit()
    except BaseException:
        # Release the row lock now, not when the request finally unwinds.
        db.rollback()
        raise
    result = SyncWriteResult(path=path, sha256=sha256, size=len(body), updated_at=now_iso)
    return result, is_new_file


@router.put(
    "/{share_id}/sync-write",
    response_model=SyncWriteResult,
    responses={status.HTTP_201_CREATED: {"model": SyncWriteResult}},
)
@limiter.limit("60/minute")
async def sync_write_file(
    request: Request,
    response: Response,
    share_id: uuid.UUID,
    path: str = Query(..., description="Relative file path within share"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
) -> SyncWriteResult:
    """
    Write one document into a folder share, conditionally on its current sha256.

    Auth: Authorization: Bearer <user JWT> (owner/editor), or X-Agent-Key with
    `write` scope. Body: raw bytes, max 25MB.

    Precondition (mandatory): `If-Match: "<sha256>"` to replace a known version,
    or `If-None-Match: *` to create. Creating a file (including filling a
    navigation-only entry) returns 201. Replacing a file returns 200.
    A mismatch returns 412 and leaves the object store and the index unchanged.

    `X-Sync-Origin: crdt` (user JWT only) records the version as the mirror of
    the live CRDT text (`origin=crdt` in files-index); an agent-key write is
    always `origin=external`.

    Produces the same index entry shape as the web-publish `sync-upload`
    (source=sync-artifact), so the written document is immediately visible to
    GET /shares/{id}/files-index and to the Obsidian plugin's inbound sync.
    """
    share = share_service.get_share(db, share_id)
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="sync-write only supported for folder shares",
        )
    auth_method, _agent_key = _authorize_share_sync(
        request, share, db, current_user, required_scope="write"
    )

    path = validate_relative_path(path)

    # Authentication is complete. A slow request body must not occupy the
    # database pool; the mutation below obtains a fresh, locked row.
    resolved_share_id = share.id
    sync_user_id = current_user.id if auth_method == "user" and current_user else None
    db.close()
    body = await request.body()
    if len(body) > MAX_SYNC_WRITE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Max size: {MAX_SYNC_WRITE_SIZE // (1024 * 1024)}MB",
        )

    mime = request.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
    is_text = mime.startswith("text/") or mime in ("application/json", "application/xml")
    sha256 = hashlib.sha256(body).hexdigest()
    origin = resolve_sync_origin(request, auth_method)

    # Row lock, then check, then write — in that order and in one transaction.
    # The web-publish sync-upload deliberately keeps MinIO I/O outside the row
    # lock (pool-lock hygiene), but that trade is only safe when the write is
    # unconditional. Here a failed precondition must leave BOTH the index and
    # the object store untouched, which only holds if the compare and the swap
    # sit in the same critical section. It runs on a worker thread: the object
    # write blocks, and must not stall the event loop while storage is slow.
    # Its duration is bounded by the storage client's timeouts.
    result, is_new_file = await run_in_threadpool(
        _apply_sync_write,
        db,
        resolved_share_id,
        path,
        body,
        mime,
        is_text,
        sha256,
        if_match,
        if_none_match,
        origin,
        sync_user_id,
    )

    logger.info(
        "sync_write",
        extra={
            "event": "sync_write",
            "auth_method": auth_method,
            "share_id": str(share_id),
            "path": path,
            "sha256": sha256,
            # NOT "created": that is a reserved LogRecord attribute and
            # logging raises KeyError on any attempt to overwrite it.
            "is_new_file": is_new_file,
            "origin": origin,
        },
    )

    # The new version's tag, ready to be fed straight back as the next If-Match.
    response.headers["ETag"] = f'"{sha256}"'
    if is_new_file:
        response.status_code = status.HTTP_201_CREATED
    return result


# --- Sync-protocol conditional delete ---------------------------------------
#
# Before this the sync protocol had no file-level delete. A note
# trashed in Obsidian only left the vault's nav tree, and PATCH /shares/{id}
# deliberately keeps sync-artifacts absent from the tree (share_service: they
# may be versions a vault has not pulled yet). So files-index and /download
# served the deleted note forever and Mesh re-mounted it. The server does not
# infer a delete from the tree; the client states it explicitly, here, and
# proves which version it removes.


def _require_delete_precondition(if_match: str | None, if_none_match: str | None) -> set[str]:
    """Parse the mandatory If-Match of a sync delete into candidate tags."""
    if if_none_match is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="If-None-Match is not supported on delete",
        )
    if if_match is None:
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail=(
                "If-Match: <sha256> is required — unconditional deletes are not "
                "accepted on the sync protocol"
            ),
        )
    candidates = {_parse_etag_value(part) for part in if_match.split(",") if part.strip()}
    if "*" in candidates:
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail="If-Match: * is not accepted — supply the sha256 of the version you delete",
        )
    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="If-Match header is empty"
        )
    return candidates


def _apply_sync_delete(
    db: Session,
    share_id: uuid.UUID,
    path: str,
    candidates: set[str],
    sync_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Locked compare-and-delete of the index entry for DELETE /sync-write.

    Blocking (row lock), run off the loop. Returns the removed index entry.
    """
    try:
        locked = db.execute(
            select(models.Share).where(models.Share.id == share_id).with_for_update()
        ).scalar_one_or_none()
        if locked is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
        folder_items = list(locked.web_folder_items or [])
        current = next((i for i in folder_items if i.get("path") == path), None)
        if current is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"File not found: {path}"
            )
        stored = str(current.get("sha256") or "").lower()
        if not stored or stored not in candidates:
            raise HTTPException(
                status_code=status.HTTP_412_PRECONDITION_FAILED,
                detail="sha256 mismatch: the file changed since it was read",
            )

        # Only the index entry goes; object storage is not touched. A text object
        # is content-addressed and may back another path. A path-keyed asset
        # (web-assets/{share}/{path}) is written by uploads BEFORE they take this
        # row lock, so removing it here could erase a newer upload's bytes, and a
        # removal before commit would lose them on a rollback. The next upload to
        # the same path overwrites it. The tombstone, committed with the index
        # removal, stops the public asset route serving what is left behind.
        locked.web_folder_items = [i for i in folder_items if i is not current]
        flag_modified(locked, "web_folder_items")
        changed_at = security.utcnow()
        locked.web_content_updated_at = changed_at
        sync_tombstones.record(db, share_id, path)
        if sync_user_id is not None:
            posthog_service.track_sync_change(db, sync_user_id, changed_at)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return current


@router.delete("/{share_id}/sync-write", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("60/minute")
async def sync_delete_file(
    request: Request,
    share_id: uuid.UUID,
    path: str = Query(..., description="Relative file path within share"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
) -> Response:
    """
    Delete one document from a folder share, conditionally on its current sha256.

    Auth: same as PUT /sync-write — Authorization: Bearer <user JWT>
    (owner/editor), or X-Agent-Key with `write` scope.

    Precondition (mandatory): `If-Match: "<sha256>"` of the version being
    deleted. No entry → 404; a mismatch → 412 and nothing is touched, so a
    delete never removes a newer version than the one the caller saw.

    On success the entry leaves files-index and /download answers 404;
    `web_content_updated_at` is bumped so inbound pollers notice. Object
    storage is left alone (see _apply_sync_delete).
    """
    share = share_service.get_share(db, share_id)
    if share.kind != models.ShareKind.FOLDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="sync-write only supported for folder shares",
        )
    auth_method, _agent_key = _authorize_share_sync(
        request, share, db, current_user, required_scope="write"
    )
    path = validate_relative_path(path)
    candidates = _require_delete_precondition(if_match, if_none_match)

    resolved_share_id = share.id
    sync_user_id = current_user.id if auth_method == "user" and current_user else None
    db.close()
    removed = await run_in_threadpool(
        _apply_sync_delete, db, resolved_share_id, path, candidates, sync_user_id
    )

    logger.info(
        "sync_delete",
        extra={
            "event": "sync_delete",
            "auth_method": auth_method,
            "share_id": str(share_id),
            "path": path,
            "sha256": removed.get("sha256"),
            "origin": item_sync_origin(removed),
        },
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Attachment (CAS) file-token routes -------------------------------------
#
# TR-09: gives the plugin's CAS.ts a JWT-authed presigned-URL contract for
# real Obsidian users, matching the shape the agent-key path already uses
# (web.py's upload_mesh_artifact, same web-assets/{share_id}/{path} bucket
# layout) — extended to a second auth mode rather than a new architecture.
#
# CAS.ts requests exactly one token per operation via a single call shape
# (path, sha256, content_type, content_length — no read/write intent), then
# reuses that token across HEAD (verify) / GET .../download-url (readFile) /
# POST .../upload-url (writeFile). So the token itself only proves "this user
# has SOME access to this exact share+path right now" — each of the three
# consuming routes below independently re-checks read vs write access via
# ensure_read_access/ensure_write_access, rather than trusting a mode baked
# into the token. Least-privilege, short expiry (10 min), single path scope.

FILE_TOKEN_EXPIRE_MINUTES = 10


class FileTokenRequest(BaseModel):
    path: str
    sha256: str
    content_type: str
    content_length: int


class FileTokenResponse(BaseModel):
    token: str
    base_url: str
    expires_at: str


class DownloadUrlResponse(BaseModel):
    downloadUrl: str


class UploadUrlResponse(BaseModel):
    uploadUrl: str


def _decode_file_token_value(token: str, share_id: uuid.UUID, path: str) -> dict[str, Any]:
    """Shared core: decode+validate a raw file-token string against share_id/path.

    Used by both the Authorization-header form below (HEAD/download-url mint,
    upload-url) and the query-string form consumed by GET .../content — the
    actual byte-serving route a client hits with a bare GET and so cannot
    attach a header to (see that route's docstring for why the credential
    rides in the URL there).
    """
    try:
        payload = security.decode_access_token(token)
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
        ) from exc
    if payload.get("scope") != "file":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if payload.get("share_id") != str(share_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Token not valid for this share"
        )
    if payload.get("path") != path:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Token not valid for this path"
        )
    return payload


def _decode_file_token(share_id: uuid.UUID, path: str, authorization: str | None) -> dict[str, Any]:
    """Decode+validate the Bearer file-token on HEAD/download-url/upload-url.

    Deliberately NOT deps.get_current_user — that accepts normal session
    JWTs, and (per its own guard) now explicitly REJECTS scope=file tokens.
    This is the file-token-only counterpart.
    """
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing credentials")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Authorization header"
        )
    return _decode_file_token_value(token, share_id, path)


def _user_from_file_token(db: Session, payload: dict[str, Any]) -> models.User:
    subject = payload.get("sub")
    try:
        user_id = uuid.UUID(str(subject))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload"
        ) from exc
    user = db.execute(select(models.User).where(models.User.id == user_id)).scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="User is inactive or missing"
        )
    return user


@router.post(
    "/{share_id}/file-token",
    response_model=FileTokenResponse,
    dependencies=[Depends(db_admission_slot)],
)
def create_file_token(
    request: Request,
    share_id: uuid.UUID,
    payload: FileTokenRequest,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(deps.get_optional_user),
) -> FileTokenResponse:
    """Mint a short-lived, path-scoped token for attachment (CAS) access.

    Minimum bar to mint at all is read access — write is re-checked
    independently at upload-url, so a viewer can verify/download but a
    write-url request 403s unless they actually have write access.

    Auth: Authorization: Bearer <user JWT>, or X-Agent-Key with `read` scope
    — symmetric to files-index/download/sync-write (#ee1745ce). An agent key
    has no `models.User` of its own, so the minted token's subject is the
    share owner: HEAD/download-url/upload-url decode the token and re-check
    `ensure_read_access`/`ensure_write_access` against that subject. For a
    user-minted token that's the whole story — the owner always clears both,
    but so does re-deriving the real caller's own membership role, since the
    subject IS that real user. For an agent-key-minted token the subject is
    a stand-in (the owner), which would silently launder a read-only key's
    token into write access at upload-url — so the token also carries the
    minting key's own `write` scope as an explicit claim (`agent_write`),
    which upload-url checks BEFORE trusting the owner-subject's access.
    """
    share = share_service.get_share(db, share_id)
    auth_method, agent_key = _authorize_share_sync(
        request, share, db, current_user, required_scope="read"
    )
    path = validate_relative_path(payload.path)

    if auth_method == "user":
        subject = str(current_user.id)
        agent_write: bool | None = None
    else:
        subject = str(share.owner_user_id)
        key_scopes = agent_key_scopes.parse_scopes(agent_key.scopes)
        agent_write = agent_key_scopes.satisfies(key_scopes, "write")

    db.close()
    token = security.create_file_token(
        subject=subject,
        share_id=str(share_id),
        path=path,
        sha256=payload.sha256,
        content_type=payload.content_type,
        content_length=payload.content_length,
        expires_minutes=FILE_TOKEN_EXPIRE_MINUTES,
        agent_write=agent_write,
    )
    expires_at = (security.utcnow() + timedelta(minutes=FILE_TOKEN_EXPIRE_MINUTES)).isoformat()
    settings = get_settings()
    base = settings.control_plane_public_url.rstrip("/")
    base_url = f"{base}/shares/{share_id}/files/{quote(path, safe='/')}"
    return FileTokenResponse(token=token, base_url=base_url, expires_at=expires_at)


@router.head("/{share_id}/files/{path:path}", dependencies=[Depends(db_admission_slot)])
def head_share_file(
    share_id: uuid.UUID,
    path: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Response:
    """CAS.ts verify(): does this attachment already exist in storage?"""
    token_payload = _decode_file_token(share_id, path, authorization)
    user = _user_from_file_token(db, token_payload)
    share = share_service.get_share(db, share_id)
    share_service.ensure_read_access(db, share, user)

    db.close()
    settings = get_settings()
    object_name = f"web-assets/{share_id}/{path}"
    minio_client = _get_minio_client()
    try:
        with storage_client.storage_errors("attachment_stat"):
            minio_client.stat_object(settings.minio_bucket, object_name)
    except S3Error as e:
        if e.code in ("NoSuchKey", "NoSuchObject"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to stat file: {e}"
        ) from e
    return Response(status_code=status.HTTP_200_OK)


@router.get(
    "/{share_id}/files/{path:path}/download-url",
    response_model=DownloadUrlResponse,
    dependencies=[Depends(db_admission_slot)],
)
def get_file_download_url(
    share_id: uuid.UUID,
    path: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> DownloadUrlResponse:
    """CAS.ts readFile() step 1: mint a control-plane URL for this attachment.

    Used to mint a presigned MinIO GET directly (effef307) — unusable outside
    the relay's own compose network, since MinIO has no public endpoint
    (internal DNS name `minio`, no published port or vhost) and publishing
    one would force every self-hoster to expose their object store. Now
    returns a control-plane URL (GET .../content, below) that streams the
    bytes itself, matching web.py's serve_web_asset precedent.

    The returned URL carries the SAME file-token as its `token` query
    credential rather than minting a second one: the token already proves
    read access to exactly this share_id+path and is already short-lived
    (10 min), so reusing it is not weaker than a fresh signature — and it's
    the same shape a MinIO presigned URL already had (credential in the
    query, no header on the final bare GET), not a new exposure class.
    """
    token_payload = _decode_file_token(share_id, path, authorization)
    user = _user_from_file_token(db, token_payload)
    share = share_service.get_share(db, share_id)
    share_service.ensure_read_access(db, share, user)

    db.close()
    settings = get_settings()
    object_name = f"web-assets/{share_id}/{path}"
    minio_client = _get_minio_client()
    try:
        # Confirm the object exists before minting the URL — GET .../content
        # 404ing from OUR api is easier to diagnose than an opaque MinIO 403.
        with storage_client.storage_errors("attachment_stat"):
            minio_client.stat_object(settings.minio_bucket, object_name)
    except S3Error as e:
        if e.code in ("NoSuchKey", "NoSuchObject"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve file: {e}",
        ) from e

    # authorization is guaranteed "Bearer <token>" here — _decode_file_token
    # already rejected anything else above.
    _, _, raw_token = authorization.partition(" ")
    base = settings.control_plane_public_url.rstrip("/")
    download_url = (
        f"{base}/shares/{share_id}/files/{quote(path, safe='/')}/content"
        f"?token={quote(raw_token, safe='')}"
    )
    return DownloadUrlResponse(downloadUrl=download_url)


@router.get(
    "/{share_id}/files/{path:path}/content",
    dependencies=[Depends(db_admission_slot)],
)
def get_file_content(
    share_id: uuid.UUID,
    path: str,
    token: str = Query(..., description="File-token from download-url's downloadUrl"),
    db: Session = Depends(get_db),
) -> Response:
    """Serve attachment bytes directly (CAS.ts readFile() step 2).

    Mirrors web.py's serve_web_asset: reads the object from MinIO server-side
    and streams the bytes back, instead of redirecting the client to MinIO
    directly — MinIO is not publicly reachable (effef307). Auth is a query
    param, not a header, because this is the URL the client fetches with a
    bare GET; see get_file_download_url's docstring for why that's not a new
    exposure class versus the presigned-MinIO-URL shape it replaces.
    """
    token_payload = _decode_file_token_value(token, share_id, path)
    user = _user_from_file_token(db, token_payload)
    share = share_service.get_share(db, share_id)
    share_service.ensure_read_access(db, share, user)

    db.close()
    settings = get_settings()
    object_name = f"web-assets/{share_id}/{path}"
    minio_client = _get_minio_client()
    try:
        with storage_client.storage_errors("attachment_download"):
            minio_resp = minio_client.get_object(settings.minio_bucket, object_name)
            try:
                data = minio_resp.read()
                content_type = minio_resp.headers.get("Content-Type", "application/octet-stream")
            finally:
                minio_resp.close()
                minio_resp.release_conn()
    except S3Error as e:
        if e.code in ("NoSuchKey", "NoSuchObject"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve file: {e}",
        ) from e

    return Response(
        content=data,
        media_type=content_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post(
    "/{share_id}/files/{path:path}/upload-url",
    response_model=UploadUrlResponse,
    dependencies=[Depends(db_admission_slot)],
)
def get_file_upload_url(
    share_id: uuid.UUID,
    path: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> UploadUrlResponse:
    """CAS.ts writeFile() step 1: mint a control-plane URL for this attachment.

    Used to mint a presigned MinIO PUT directly (same gap as effef307's
    download-url, just never closed on this side — #9d24f75c): unusable
    outside the relay's own compose network, since MinIO has no public
    endpoint and publishing one would force every self-hoster to expose
    their object store (same rationale as get_file_download_url's docstring
    above). Now returns a control-plane URL (PUT .../content, below) that
    relays the bytes itself, matching get_file_content's GET-relay
    precedent — this was the one place that precedent hadn't been applied
    yet, and it broke self-host attachment UPLOADS the same way the
    pre-effef307 download path broke attachment DOWNLOADS: connection
    refused against an internal-only hostname the client can never reach.

    The client PUTs directly to the returned URL and never calls back to
    confirm success, so this is the only point where control-plane can index
    the attachment — written optimistically here (same as web.py's
    mesh-artifact/sync-artifact uploads, which write bytes+index together;
    here the storage write happens a moment later, in put_file_content below,
    instead of inline).
    """
    token_payload = _decode_file_token(share_id, path, authorization)
    # An agent-key-minted token's subject is the share owner (a stand-in — the
    # key has no models.User of its own), who always clears ensure_write_access
    # below regardless of the key's own scope. `agent_write` is the minting
    # key's actual scope, explicit and False rather than absent so a read-only
    # key can never fall through: absent (None) means a real user minted this,
    # where ensure_write_access already checks their genuine membership role.
    if token_payload.get("agent_write") is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent key does not have write scope",
        )
    user = _user_from_file_token(db, token_payload)
    share = share_service.get_share(db, share_id)
    share_service.ensure_write_access(db, share, user)

    settings = get_settings()
    object_name = f"web-assets/{share_id}/{path}"
    content_type = token_payload.get("content_type") or "application/octet-stream"
    # authorization is guaranteed "Bearer <token>" here — _decode_file_token
    # already rejected anything else above. Reusing the same file-token as
    # the PUT's own query credential mirrors get_file_download_url exactly:
    # it already proves write access to this exact share_id+path and is
    # already short-lived (10 min).
    _, _, raw_token = authorization.partition(" ")
    base = settings.control_plane_public_url.rstrip("/")
    url = (
        f"{base}/shares/{share_id}/files/{quote(path, safe='/')}/content"
        f"?token={quote(raw_token, safe='')}"
    )

    now_iso = security.utcnow().isoformat()
    folder_items = list(share.web_folder_items or [])
    entry = {
        "path": path,
        "name": path.split("/")[-1],
        "type": "asset",
        "source": "user-upload",
        "mime": content_type,
        "size": token_payload.get("content_length") or 0,
        "sha256": token_payload.get("sha256"),
        "modified_at": now_iso,
        "storage_key": object_name,
        "content": None,
    }
    updated = False
    for item in folder_items:
        if item.get("path") == path:
            item.update(entry)
            updated = True
            break
    if not updated:
        folder_items.append(entry)
    share.web_folder_items = folder_items
    flag_modified(share, "web_folder_items")
    share.web_content_updated_at = security.utcnow()
    db.commit()

    return UploadUrlResponse(uploadUrl=url)


@router.put(
    "/{share_id}/files/{path:path}/content",
    dependencies=[Depends(db_admission_slot)],
)
async def put_file_content(
    request: Request,
    share_id: uuid.UUID,
    path: str,
    token: str = Query(..., description="File-token from upload-url's uploadUrl"),
    db: Session = Depends(get_db),
) -> Response:
    """Accept attachment bytes directly (CAS.ts writeFile() step 2).

    Mirrors get_file_content's GET-relay pattern (and sync_write_file's own
    body-read-then-put_object shape, same file): reads the PUT body and
    writes it to MinIO server-side, instead of the client PUTting straight to
    a presigned MinIO URL — MinIO is not publicly reachable (effef307). Auth
    is a query param, not a header, for the same reason get_file_content's
    is: this is the URL get_file_upload_url hands the client for a bare PUT,
    and reusing the upload file-token as that query credential is not a new
    exposure class versus the presigned-MinIO-URL shape it replaces (see
    get_file_upload_url's docstring).
    """
    token_payload = _decode_file_token_value(token, share_id, path)
    if token_payload.get("agent_write") is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent key does not have write scope",
        )
    user = _user_from_file_token(db, token_payload)
    share = share_service.get_share(db, share_id)
    share_service.ensure_write_access(db, share, user)

    db.close()
    body = await request.body()
    if len(body) > MAX_SYNC_WRITE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Max size: {MAX_SYNC_WRITE_SIZE // (1024 * 1024)}MB",
        )

    settings = get_settings()
    object_name = f"web-assets/{share_id}/{path}"
    content_type = token_payload.get("content_type") or "application/octet-stream"

    def store_object() -> None:
        minio_client = _get_minio_client()
        _ensure_minio_bucket(minio_client, settings.minio_bucket)
        try:
            with storage_client.storage_errors("attachment_upload"):
                minio_client.put_object(
                    settings.minio_bucket,
                    object_name,
                    io.BytesIO(body),
                    length=len(body),
                    content_type=content_type,
                )
        except S3Error as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to store file: {e}",
            ) from e

    # Blocking client: keep it off the event loop.
    await run_in_threadpool(store_object)
    # An attachment upload is untagged and never indexed: republishing a path
    # removed by sync DELETE makes it public again.
    await run_in_threadpool(sync_tombstones.clear, db, share_id, path)
    return Response(status_code=status.HTTP_200_OK)


class _GateOutcome(enum.Enum):
    APPLY = "apply"
    SUPERSEDED = "superseded"
    TIMEOUT = "timeout"


class _FolderItemsGate:
    """Per-share admission for folder-items-only PATCHes.

    The plugin resends the whole folder tree on every vault file event, so a
    bulk move fires thousands of PATCHes per share (26.10 incident: ~2600 in
    10 min on 6 shares, each holding a pool connection). Per share, one update
    applies at a time and at most the newest one waits: an older waiter is
    superseded, since its full-tree payload would be overwritten by the newer
    one anyway. A waiter still queued after WAIT_SECONDS gets 429 Retry-After.
    In-process only; each worker process bounds its own share of the storm.
    """

    WAIT_SECONDS = 10.0
    RETRY_AFTER_SECONDS = 2

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy: set[uuid.UUID] = set()
        self._latest: dict[uuid.UUID, int] = {}
        self._waiting: dict[uuid.UUID, int] = {}

    def enter(self, share_id: uuid.UUID) -> _GateOutcome:
        with self._cond:
            ticket = self._latest.get(share_id, 0) + 1
            self._latest[share_id] = ticket
            self._cond.notify_all()  # older waiters learn they are superseded
            deadline = time.monotonic() + self.WAIT_SECONDS
            self._waiting[share_id] = self._waiting.get(share_id, 0) + 1
            try:
                while share_id in self._busy:
                    if self._latest[share_id] != ticket:
                        return _GateOutcome.SUPERSEDED
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _GateOutcome.TIMEOUT
                    self._cond.wait(remaining)
                if self._latest[share_id] != ticket:
                    return _GateOutcome.SUPERSEDED
                self._busy.add(share_id)
                return _GateOutcome.APPLY
            finally:
                self._waiting[share_id] -= 1
                self._forget_if_idle(share_id)

    def leave(self, share_id: uuid.UUID) -> None:
        with self._cond:
            self._busy.discard(share_id)
            self._forget_if_idle(share_id)
            self._cond.notify_all()

    def _forget_if_idle(self, share_id: uuid.UUID) -> None:
        if share_id not in self._busy and not self._waiting.get(share_id):
            self._latest.pop(share_id, None)
            self._waiting.pop(share_id, None)


_folder_items_gate = _FolderItemsGate()


def _share_read(share: models.Share) -> share_schema.ShareRead:
    response = share_schema.ShareRead.model_validate(share)
    response.web_url = share_service.get_web_url(share)
    return response


# Sync `def`: FastAPI runs it in the worker threadpool, so pool waits and
# queries never block the event loop (health and metrics stayed hung for
# minutes while this was `async def` with a sync Session). The rare async
# calls (billing, notifications) hop back to the loop via anyio.from_thread.
@router.patch("/{share_id}", response_model=share_schema.ShareRead)
def update_share(
    share_id: uuid.UUID,
    request: Request,
    payload: share_schema.ShareUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    share = share_service.get_share(db, share_id)
    share_service.ensure_owner_or_admin(current_user, share)

    if payload.model_dump(exclude_none=True).keys() != {"web_folder_items"}:
        return _apply_share_update(request, share, payload, db, current_user)

    snapshot = _share_read(share)
    # Release the connection while queued behind this share's in-flight update.
    db.close()
    outcome = _folder_items_gate.enter(share_id)
    if outcome is _GateOutcome.SUPERSEDED:
        SHARE_UPDATE_COALESCED_TOTAL.labels("superseded").inc()
        return snapshot
    if outcome is _GateOutcome.TIMEOUT:
        SHARE_UPDATE_COALESCED_TOTAL.labels("rejected").inc()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many concurrent updates for this share, retry later",
            headers={"Retry-After": str(_FolderItemsGate.RETRY_AFTER_SECONDS)},
        )
    try:
        db.add(share)
        db.add(current_user)
        return _apply_share_update(request, share, payload, db, current_user)
    finally:
        _folder_items_gate.leave(share_id)


def _apply_share_update(
    request: Request,
    share: models.Share,
    payload: share_schema.ShareUpdate,
    db: Session,
    current_user: models.User,
) -> share_schema.ShareRead:
    settings = get_settings()
    publication_warning = None
    if settings.billing_enabled:
        new_web_published = (
            payload.web_published if payload.web_published is not None else share.web_published
        )
        new_visibility = payload.visibility if payload.visibility is not None else share.visibility
        enabling_publication = new_web_published and not share.web_published
        # Entitlements gate only the transitions they govern; content-only
        # PATCHes on an already-published share never wait on Billing.
        if new_web_published and (enabling_publication or new_visibility != share.visibility):
            owner = _billing_owner(db, share, current_user)
            casdoor_id = billing_service.get_casdoor_id(db, owner)
            published_count = (
                usage_service.count_web_published(db, owner.id) if enabling_publication else 0
            )
            owner_id = owner.id
            db.close()
            if enabling_publication:
                publication_warning = anyio.from_thread.run(
                    billing_service.check_limit,
                    casdoor_id,
                    "max_web_published",
                    published_count,
                    owner_id,
                )
            anyio.from_thread.run(
                billing_service.check_visibility, casdoor_id, new_visibility.value
            )
            db.add(share)
            db.add(current_user)

    # Capture old values for notification
    old_values = {
        "kind": share.kind.value if share.kind else None,
        "path": share.path,
        "visibility": share.visibility.value if share.visibility else None,
    }

    updated_share = share_service.update_share(db, share, payload, actor_user_id=current_user.id)
    if publication_warning is not None:
        publication_warning()

    # Build changes dict
    changes = {}
    if payload.kind and old_values["kind"] != payload.kind.value:
        changes["kind"] = {"old": old_values["kind"], "new": payload.kind.value}
    if payload.path and old_values["path"] != payload.path:
        changes["path"] = {"old": old_values["path"], "new": payload.path}
    if payload.visibility and old_values["visibility"] != payload.visibility.value:
        changes["visibility"] = {"old": old_values["visibility"], "new": payload.visibility.value}

    # Queue notifications
    if changes:
        notification_service = get_notification_service()
        ip_address = get_client_ip(request)
        user_agent = request.headers.get("user-agent")

        anyio.from_thread.run(
            notification_service.notify_share_updated,
            db,
            updated_share,
            current_user,
            changes,
            ip_address,
            user_agent,
        )

    return _share_read(updated_share)


@router.delete("/{share_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_share(
    share_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
) -> None:
    share = share_service.get_share(db, share_id)
    share_service.ensure_owner_or_admin(current_user, share)

    # Get members before deletion for notifications
    members = list(share.members) if share.members else []

    # Queue notifications before deletion (will email members)
    notification_service = get_notification_service()
    ip_address = get_client_ip(request)
    user_agent = request.headers.get("user-agent")

    await notification_service.notify_share_deleted(
        db, share, members, current_user, ip_address, user_agent
    )

    share_service.delete_share(db, share, actor_user_id=current_user.id)


@router.get("/{share_id}/members", response_model=list[share_schema.ShareMemberRead])
def list_members(
    share_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    """List all members of a share. Requires owner/admin or member access."""
    share = share_service.get_share(db, share_id)
    # Allow owner, admin, or current members to view member list
    share_service.ensure_read_access(db, share, current_user)
    return share_service.list_members(db, share)


@router.post(
    "/{share_id}/members",
    response_model=share_schema.ShareMemberRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("30/minute")  # Max 30 member additions per minute per IP
async def add_member(
    request: Request,
    share_id: uuid.UUID,
    payload: share_schema.ShareMemberCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    share = share_service.get_share(db, share_id)
    share_service.ensure_owner_or_admin(current_user, share)

    settings = get_settings()
    member_warning = None
    if settings.billing_enabled:
        owner = _billing_owner(db, share, current_user)
        casdoor_id = billing_service.get_casdoor_id(db, owner)
        member_count = usage_service.count_share_members(db, share_id)
        owner_id = owner.id
        db.close()
        member_warning = await billing_service.check_limit(
            casdoor_id,
            "max_members_per_share",
            member_count,
            owner_id,
            share_id,
        )
        db.add(share)
        db.add(current_user)

    # User validation is now done inside add_member service
    result = share_service.add_member(
        db, share, payload, actor_user_id=current_user.id, quota_warning=member_warning
    )

    # Get the member for notifications
    member = (
        db.query(models.ShareMember)
        .filter(
            models.ShareMember.share_id == share.id,
            models.ShareMember.user_id == payload.user_id,
        )
        .first()
    )

    if member:
        notification_service = get_notification_service()
        ip_address = get_client_ip(request)
        user_agent = request.headers.get("user-agent")

        await notification_service.notify_member_added(
            db, share, member, current_user, ip_address, user_agent
        )

    return result


@router.patch("/{share_id}/members/{user_id}", response_model=share_schema.ShareMemberRead)
async def update_member_role(
    share_id: uuid.UUID,
    user_id: uuid.UUID,
    request: Request,
    payload: share_schema.ShareMemberUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
):
    """Update a member's role. Requires owner/admin access."""
    share = share_service.get_share(db, share_id)
    share_service.ensure_owner_or_admin(current_user, share)

    # Get old role before update
    member = (
        db.query(models.ShareMember)
        .filter(
            models.ShareMember.share_id == share.id,
            models.ShareMember.user_id == user_id,
        )
        .first()
    )
    old_role = member.role.value if member else None

    result = share_service.update_member_role(
        db, share, user_id, payload, actor_user_id=current_user.id
    )

    # Reload member after update
    db.refresh(member) if member else None

    if member and old_role:
        notification_service = get_notification_service()
        ip_address = get_client_ip(request)
        user_agent = request.headers.get("user-agent")

        await notification_service.notify_member_updated(
            db, share, member, old_role, current_user, ip_address, user_agent
        )

    return result


@router.delete("/{share_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    share_id: uuid.UUID,
    user_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(deps.get_current_user),
) -> None:
    share = share_service.get_share(db, share_id)
    share_service.ensure_owner_or_admin(current_user, share)

    # Get member email before removal
    member = (
        db.query(models.ShareMember)
        .filter(
            models.ShareMember.share_id == share.id,
            models.ShareMember.user_id == user_id,
        )
        .first()
    )
    member_email = member.user.email if member and member.user else None

    # Queue notification before deletion
    notification_service = get_notification_service()
    ip_address = get_client_ip(request)
    user_agent = request.headers.get("user-agent")

    await notification_service.notify_member_removed(
        db, share, user_id, member_email, current_user, ip_address, user_agent
    )

    share_service.remove_member(db, share, user_id, actor_user_id=current_user.id)
