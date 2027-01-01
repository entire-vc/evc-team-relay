from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from datetime import timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, joinedload

from app.core import agent_key_scopes, security
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db import models
from app.schemas import share as share_schema
from app.services import audit_service, posthog_service, usage_service
from app.utils import slug as slug_utils

logger = get_logger(__name__)


def get_web_url(share: models.Share) -> str | None:
    """
    Compute the web URL for a share if web publishing is enabled.

    Args:
        share: Share object

    Returns:
        Full web URL or None if not web published
    """
    if not share.web_published or not share.web_slug:
        return None

    settings = get_settings()
    web_domain = getattr(settings, "web_publish_domain", None)
    if not web_domain:
        return None

    # Ensure domain has https:// prefix
    if not web_domain.startswith("http://") and not web_domain.startswith("https://"):
        web_domain = f"https://{web_domain}"

    return f"{web_domain.rstrip('/')}/{share.web_slug}"


def validate_share_path_safety(path: str, kind: models.ShareKind) -> None:
    """
    Validate path format and safety.

    Raises HTTPException if path is unsafe or invalid format.
    """
    # Empty string is the canonical "whole vault" representation for FOLDER
    # shares (#1f27561a) — there is no other safe spelling: an absolute "/"
    # (what Obsidian's vault-root TFolder.path literally is) stays rejected
    # below since it's genuinely ambiguous with a filesystem absolute path.
    # Every other check in this function is either inapplicable to "" or
    # would reject it for the wrong reason, so return immediately.
    if path == "" and kind == models.ShareKind.FOLDER:
        return

    if not path or path.strip() == "":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path cannot be empty")

    # Check for path traversal attempts
    if ".." in path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path traversal detected: '..' is not allowed in paths",
        )

    # Check for null bytes
    if "\x00" in path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path contains invalid null byte character",
        )

    # Check for absolute paths (should be relative to vault)
    if path.startswith("/") or path.startswith("\\"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path must be relative to vault root, not absolute",
        )

    # Check for Windows drive letters (C:, D:, etc.)
    if re.match(r"^[a-zA-Z]:", path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Path cannot contain drive letters"
        )

    # For document shares, validate file extension
    if kind == models.ShareKind.DOC:
        valid_extensions = [".md", ".canvas"]
        has_valid_ext = any(path.lower().endswith(ext) for ext in valid_extensions)
        if not has_valid_ext:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Document shares must have .md or .canvas extension, got: {path}",
            )

    # Check path length (max 1000 chars to prevent abuse)
    if len(path) > 1000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path exceeds maximum length of 1000 characters",
        )


def ensure_owner_or_admin(user: models.User, share: models.Share) -> None:
    if user.is_admin or share.owner_user_id == user.id:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")


def _get_member(db: Session, share_id: uuid.UUID, user_id: uuid.UUID) -> models.ShareMember | None:
    stmt = select(models.ShareMember).where(
        models.ShareMember.share_id == share_id,
        models.ShareMember.user_id == user_id,
    )
    return db.execute(stmt).scalar_one_or_none()


def _share_has_publishable_content(share: models.Share) -> bool:
    """Whether a share has real content to show on its public web page (TR-39).

    A public+published share with none renders a page (doc) or a folder tree
    whose every entry (folder) is a "Content not available" placeholder —
    see web.py's folder-file fallback / +page.server.ts's equivalent.
    """
    if share.kind == models.ShareKind.DOC:
        return bool(share.web_content and share.web_content.strip())
    if share.kind == models.ShareKind.FOLDER:
        return any(
            item.get("content") or item.get("storage_key")
            for item in (share.web_folder_items or [])
        )
    return False


def create_share(
    db: Session, owner: models.User, payload: share_schema.ShareCreate
) -> models.Share:
    # Validate path safety and format
    validate_share_path_safety(payload.path, payload.kind)

    # Reject an EXACT duplicate: same owner + same kind + byte-identical path.
    # Overlapping-but-different folder shares stay legal on purpose (a root
    # share at path="" overlaps every other folder share, and carving a
    # narrower folder out of a broad one with different visibility is a
    # supported pattern) — find_share_for_path resolves those by
    # "most specific wins". An exact duplicate is the one case that has no
    # legitimate use and no deterministic resolution: two rows with identical
    # path length make that function's max() tie-break arbitrary, so which of
    # the two visibilities applies depends on DB row order.
    #
    # Compared with == against payload.path directly because nothing
    # normalizes the path on the way in: the schema declares it a plain str
    # and validate_share_path_safety only validates, so what lands in
    # Share.path is byte-identical to the request. (find_share_for_path
    # strip("/")-es at read time, but that is a read-side concern and
    # normalizing here instead would change what gets persisted.)
    duplicate_stmt = select(models.Share.id).where(
        models.Share.owner_user_id == owner.id,
        models.Share.kind == payload.kind,
        models.Share.path == payload.path,
        # GH #265: vault identity is part of the key. NULL == NULL (legacy)
        # still collides; two different vault_ids at the same path do not.
        (models.Share.vault_id == payload.vault_id)
        if payload.vault_id is not None
        else models.Share.vault_id.is_(None),
    )
    # .first(), not scalar_one_or_none(): rows predating this check may already
    # contain duplicates, and that must surface as this 409 rather than as a
    # MultipleResultsFound 500.
    if db.execute(duplicate_stmt).first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A share already exists at this exact path",
        )

    # TR-39: a share can't carry content at creation time (ShareCreate has no
    # content field — it's added via a later update), so public+published at
    # creation would always be an empty public page. Require content first.
    if payload.web_published and payload.visibility == models.ShareVisibility.PUBLIC:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Cannot create a share as public and published before it has content. "
                "Create it (private or protected), sync content, then publish as public."
            ),
        )

    password_hash = None
    if payload.visibility == models.ShareVisibility.PROTECTED:
        if not payload.password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password is required for protected shares",
            )
        password_hash = security.get_password_hash(payload.password)

    # Handle web publishing slug
    web_slug = None
    if payload.web_published:
        if payload.web_slug:
            # Custom slug provided
            slug_candidate = slug_utils.slugify(payload.web_slug)
            if not slug_utils.is_slug_available(db, slug_candidate):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Slug '{slug_candidate}' is already taken or reserved",
                )
            web_slug = slug_candidate
        else:
            # Auto-generate slug from path
            web_slug = slug_utils.generate_unique_slug(db, payload.path)

    share = models.Share(
        kind=payload.kind,
        path=payload.path,
        vault_id=payload.vault_id,
        vault_name=payload.vault_name,
        visibility=payload.visibility,
        password_hash=password_hash,
        owner_user_id=owner.id,
        web_published=payload.web_published,
        web_slug=web_slug,
        web_noindex=payload.web_noindex,
        web_sync_mode=payload.web_sync_mode,
    )
    db.add(share)
    db.flush()

    # Log share creation
    audit = audit_service.log_action(
        db=db,
        action=models.AuditAction.SHARE_CREATED,
        actor_user_id=owner.id,
        target_share_id=share.id,
        details={
            "kind": share.kind.value,
            "path": share.path,
            "visibility": share.visibility.value,
            "web_published": share.web_published,
        },
        commit=False,
    )

    if posthog_service.enabled():
        db.flush()
        posthog_service.track_share_created(db, owner.id, audit.id)
    db.commit()
    db.refresh(share)
    return share


def get_share(db: Session, share_id: uuid.UUID) -> models.Share:
    stmt = select(models.Share).where(models.Share.id == share_id)
    share = db.execute(stmt).scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found")
    return share


def update_share(
    db: Session,
    share: models.Share,
    payload: share_schema.ShareUpdate,
    actor_user_id: uuid.UUID | None = None,
) -> models.Share:
    # `changes` lists only values that really differ: a PATCH that changes
    # nothing (the plugin resends the whole folder tree on every file event)
    # returns without a write, an audit row or a commit.
    changes = {}
    if payload.kind and payload.kind != share.kind:
        changes["kind"] = {"old": share.kind.value, "new": payload.kind.value}
        share.kind = payload.kind
    if payload.path and payload.path != share.path:
        changes["path"] = {"old": share.path, "new": payload.path}
        share.path = payload.path
    if payload.visibility:
        if payload.visibility != share.visibility:
            changes["visibility"] = {
                "old": share.visibility.value,
                "new": payload.visibility.value,
            }
        share.visibility = payload.visibility
        if payload.visibility != models.ShareVisibility.PROTECTED:
            if share.password_hash is not None:
                changes["password"] = "cleared"
            share.password_hash = None
        elif payload.password:
            share.password_hash = security.get_password_hash(payload.password)
        elif not share.password_hash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password required for protected share",
            )
    if payload.password and share.visibility == models.ShareVisibility.PROTECTED:
        changes["password"] = "updated"
        share.password_hash = security.get_password_hash(payload.password)

    # Handle web publishing updates
    if payload.web_published is not None:
        if payload.web_published != share.web_published:
            changes["web_published"] = {"old": share.web_published, "new": payload.web_published}
        share.web_published = payload.web_published

        # If enabling web publishing, ensure we have a slug
        if payload.web_published and not share.web_slug:
            if payload.web_slug:
                slug_candidate = slug_utils.slugify(payload.web_slug)
                if not slug_utils.is_slug_available(db, slug_candidate, str(share.id)):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Slug '{slug_candidate}' is already taken or reserved",
                    )
                share.web_slug = slug_candidate
            else:
                share.web_slug = slug_utils.generate_unique_slug(db, share.path, str(share.id))
            changes["web_slug"] = {"old": None, "new": share.web_slug}

        # If disabling web publishing, optionally clear slug (keep it for re-enabling)
        # We'll keep the slug for now to allow toggling without losing the URL

    if payload.web_slug is not None:
        slug_candidate = slug_utils.slugify(payload.web_slug)
        if slug_candidate != share.web_slug:
            if not slug_utils.is_slug_available(db, slug_candidate, str(share.id)):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Slug '{slug_candidate}' is already taken or reserved",
                )
            changes["web_slug"] = {"old": share.web_slug, "new": slug_candidate}
            share.web_slug = slug_candidate

    if payload.web_noindex is not None and payload.web_noindex != share.web_noindex:
        changes["web_noindex"] = {"old": share.web_noindex, "new": payload.web_noindex}
        share.web_noindex = payload.web_noindex

    if payload.web_sync_mode is not None and payload.web_sync_mode != share.web_sync_mode:
        changes["web_sync_mode"] = {"old": share.web_sync_mode, "new": payload.web_sync_mode}
        share.web_sync_mode = payload.web_sync_mode

    # Handle web content update
    if payload.web_content is not None and (payload.web_content or None) != share.web_content:
        from datetime import datetime, timezone

        # Only log that content was updated, not the actual content (could be large)
        old_has_content = share.web_content is not None
        new_has_content = payload.web_content != ""
        changes["web_content"] = {"old": old_has_content, "new": new_has_content}
        share.web_content = payload.web_content if payload.web_content else None
        share.web_content_updated_at = datetime.now(timezone.utc) if payload.web_content else None

    # Handle web folder items update — MERGE to preserve content/source/storage_key/
    # sha256/size/modified_at
    if payload.web_folder_items is not None:
        # Flush THIS call's pending changes (kind/path/visibility/web_published/
        # web_content/etc., set earlier in this same function) before refreshing —
        # Session.refresh() does NOT autoflush, it reloads straight from the last
        # COMMITTED row, silently discarding any unflushed in-memory attribute
        # changes on `share`. Without the flush, a PATCH combining web_folder_items
        # with e.g. visibility in one call would revert the visibility change with
        # no error (found while testing the TR-39 guard below, verified via a
        # standalone SQLAlchemy repro — real bug, not specific to that guard).
        db.flush()
        # Fresh read under the row lock — sync_upload or a web file push may have
        # added artifacts after load, and without the lock one committing between
        # this read and our write would be overwritten.
        db.refresh(share, with_for_update=True)
        old_has_items = share.web_folder_items is not None
        new_has_items = len(payload.web_folder_items) > 0
        folder_items_change = {"old": old_has_items, "new": new_has_items}
        if payload.web_folder_items:
            existing_by_path = {item.get("path"): item for item in (share.web_folder_items or [])}
            new_items = []
            for item in payload.web_folder_items:
                new_item = item.model_dump()
                existing = existing_by_path.get(new_item["path"], {})
                # #d4c851af finding 2: modified_at/size dropped here would silently
                # re-empty files-index's `updated_at` on the very next nav-tree-only
                # PATCH (WebSyncManager fires one on every create/rename/delete),
                # undoing sync_folder_file_content's stamp without touching sha256.
                for key in (
                    "content",
                    "source",
                    "storage_key",
                    "sha256",
                    "size",
                    "modified_at",
                    "origin",
                ):
                    if key in existing:
                        new_item[key] = existing[key]
                new_items.append(new_item)
            # Preserve sync-artifacts not yet pulled to vault (absent from vault payload)
            new_paths = {item["path"] for item in new_items}
            for existing_item in share.web_folder_items or []:
                if (
                    existing_item.get("source") == "sync-artifact"
                    and existing_item.get("path") not in new_paths
                ):
                    new_items.append(existing_item)
            if new_items != (share.web_folder_items or []):
                changes["web_folder_items"] = folder_items_change
                share.web_folder_items = new_items
        elif share.web_folder_items is not None:
            changes["web_folder_items"] = folder_items_change
            share.web_folder_items = None

    # Handle explicit web_content_updated_at bump (set by plugin after initial full-sync)
    if (
        payload.web_content_updated_at is not None
        and payload.web_content_updated_at != share.web_content_updated_at
    ):
        changes["web_content_updated_at"] = "bumped"
        share.web_content_updated_at = payload.web_content_updated_at

    if not changes:
        return share

    # TR-39: reject the RESULTING state of this update if it would leave the
    # share public + published with no content — regardless of which field(s)
    # in this call caused it (flipping visibility/web_published on, or clearing
    # content while already public+published). Checked last, against the final
    # mutated `share`, so it sees content changes made earlier in this same call.
    if (
        share.web_published
        and share.visibility == models.ShareVisibility.PUBLIC
        and not _share_has_publishable_content(share)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Cannot make a share with no content public. Add content first, "
                "or keep it private/protected until it does."
            ),
        )

    db.add(share)
    db.commit()
    db.refresh(share)

    # Log share update
    if changes:
        audit_service.log_action(
            db=db,
            action=models.AuditAction.SHARE_UPDATED,
            actor_user_id=actor_user_id,
            target_share_id=share.id,
            details={"changes": changes},
        )

    return share


def delete_share(
    db: Session,
    share: models.Share,
    actor_user_id: uuid.UUID | None = None,
    *,
    commit: bool = True,
) -> None:
    # Persist the audit entry before deleting the share.
    audit_service.log_action(
        db=db,
        action=models.AuditAction.SHARE_DELETED,
        actor_user_id=actor_user_id,
        target_share_id=share.id,
        details={"kind": share.kind.value, "path": share.path},
        commit=commit,
    )

    if not commit:
        db.flush()
    db.delete(share)
    if commit:
        db.commit()


def add_member(
    db: Session,
    share: models.Share,
    payload: share_schema.ShareMemberCreate,
    actor_user_id: uuid.UUID | None = None,
    quota_warning: Callable[[], None] | None = None,
) -> dict:
    # Validate user exists BEFORE any DB modifications
    user = db.get(models.User, payload.user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if payload.user_id == share.owner_user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Owner already has full access"
        )

    member = _get_member(db, share.id, payload.user_id)
    is_update = member is not None
    members_before = (
        usage_service.count_share_members(db, share.id)
        if not is_update and posthog_service.enabled()
        else None
    )
    if member:
        member.role = payload.role
    else:
        member = models.ShareMember(share_id=share.id, user_id=payload.user_id, role=payload.role)
        db.add(member)
    # Log member addition or update
    action = (
        models.AuditAction.SHARE_MEMBER_UPDATED
        if is_update
        else models.AuditAction.SHARE_MEMBER_ADDED
    )
    audit_service.log_action(
        db=db,
        action=action,
        actor_user_id=actor_user_id,
        target_user_id=payload.user_id,
        target_share_id=share.id,
        details={"role": payload.role.value},
        commit=False,
    )

    if members_before is not None and members_before < 2:
        posthog_service.track_member_added(
            db, share.owner_user_id, share.id, reached=members_before == 1
        )
    db.commit()
    if not is_update and quota_warning is not None:
        quota_warning()
    db.refresh(member)

    return {
        "id": member.id,
        "share_id": member.share_id,
        "user_id": member.user_id,
        "user_email": user.email,
        "role": member.role,
    }


def list_members(db: Session, share: models.Share) -> list[dict]:
    """
    List all members of a share with user emails.
    Returns dicts with ShareMember data + user_email for better UX.
    """
    stmt = (
        select(models.ShareMember, models.User.email)
        .join(models.User, models.ShareMember.user_id == models.User.id)
        .where(models.ShareMember.share_id == share.id)
    )
    results = db.execute(stmt).all()

    # Convert to dict format that matches ShareMemberRead schema
    members = []
    for member, email in results:
        members.append(
            {
                "id": member.id,
                "share_id": member.share_id,
                "user_id": member.user_id,
                "user_email": email,
                "role": member.role,
                "created_at": member.created_at,
            }
        )
    return members


def update_member_role(
    db: Session,
    share: models.Share,
    user_id: uuid.UUID,
    payload: share_schema.ShareMemberUpdate,
    actor_user_id: uuid.UUID | None = None,
) -> dict:
    """Update a member's role."""
    member = _get_member(db, share.id, user_id)
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

    old_role = member.role
    member.role = payload.role
    db.add(member)
    db.commit()
    db.refresh(member)

    # Log role update
    audit_service.log_action(
        db=db,
        action=models.AuditAction.SHARE_MEMBER_UPDATED,
        actor_user_id=actor_user_id,
        target_user_id=user_id,
        target_share_id=share.id,
        details={"role": {"old": old_role.value, "new": payload.role.value}},
    )

    # Fetch user email to return in response
    user = db.get(models.User, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    return {
        "id": member.id,
        "share_id": member.share_id,
        "user_id": member.user_id,
        "user_email": user.email,
        "role": member.role,
    }


def remove_member(
    db: Session,
    share: models.Share,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
) -> None:
    member = _get_member(db, share.id, user_id)
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

    # Log before deletion
    audit_service.log_action(
        db=db,
        action=models.AuditAction.SHARE_MEMBER_REMOVED,
        actor_user_id=actor_user_id,
        target_user_id=user_id,
        target_share_id=share.id,
        details={"role": member.role.value},
    )

    # Revoke agent keys this member created for THIS share (TR-03, #ae52ba05).
    # created_by is not FK-cascaded on membership removal, so without this an
    # ex-member's key keeps authenticating (_auth_agent_key checks revoked_at,
    # not membership) — this is the write side of that check's defense.
    db.execute(
        update(models.ShareAgentKey)
        .where(
            models.ShareAgentKey.share_id == share.id,
            models.ShareAgentKey.created_by == user_id,
            models.ShareAgentKey.revoked_at.is_(None),
        )
        .values(revoked_at=security.utcnow())
    )

    db.delete(member)
    db.commit()


def ensure_read_access(
    db: Session,
    share: models.Share,
    user: models.User | None,
    password: str | None = None,
) -> None:
    if user and (user.is_admin or share.owner_user_id == user.id):
        return

    member = None
    if user:
        member = _get_member(db, share.id, user.id)
        if member:
            return

    if share.visibility == models.ShareVisibility.PUBLIC:
        return

    if share.visibility == models.ShareVisibility.PROTECTED:
        if (
            password
            and share.password_hash
            and security.verify_password(password, share.password_hash)
        ):
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Password required for protected share"
        )

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Share is private")


def ensure_write_access(db: Session, share: models.Share, user: models.User | None) -> None:
    if user and (user.is_admin or share.owner_user_id == user.id):
        return
    if not user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Authentication required for write"
        )
    member = _get_member(db, share.id, user.id)
    if member and member.role == models.ShareMemberRole.EDITOR:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Write access denied")


def agent_key_creator_authorized(
    db: Session, agent_key: models.ShareAgentKey, share: models.Share
) -> bool:
    """True if the key's creator still has standing authority over this share.

    Single source of truth for every X-Agent-Key auth path (CAS reads/writes
    in web.py, web-publish embeds, and relay-token issuance in
    token_service.py) — moved here from web.py's private
    `_agent_key_creator_authorized` (TR-03, #ae52ba05) so a future fix to
    this check lands everywhere at once instead of risking a second,
    drifted copy.

    `ShareAgentKey.created_by` is `ON DELETE SET NULL`, not cascaded, so a
    key survives its creator's membership removal or account deletion and
    would otherwise keep authenticating indefinitely. "Standing authority"
    mirrors create_agent_key's own gate: owner, active member, or a
    currently-active global admin (admin-issued keys on a share the admin
    doesn't own/belong to are the normal case for fleet agent keys, not an
    orphan — only demotion/deletion of that admin makes it orphaned).
    """
    if agent_key.created_by is None:
        return False
    if agent_key.created_by == share.owner_user_id:
        return True
    member = db.execute(
        select(models.ShareMember.id).where(
            models.ShareMember.share_id == share.id,
            models.ShareMember.user_id == agent_key.created_by,
        )
    ).scalar_one_or_none()
    if member is not None:
        return True
    creator_is_active_admin = db.execute(
        select(models.User.id).where(
            models.User.id == agent_key.created_by,
            models.User.is_admin.is_(True),
            models.User.is_active.is_(True),
        )
    ).scalar_one_or_none()
    return creator_is_active_admin is not None


def authenticate_agent_key(
    db: Session,
    share: models.Share,
    raw_key: str,
    required_scope: str | None = None,
) -> models.ShareAgentKey:
    """Validate an X-Agent-Key value against a specific share.

    Same checks as web.py's `_auth_agent_key` (hash lookup, share match,
    revoked/expired, creator standing authority, scope) — shared here so
    relay-token issuance (TR-07, #cecd6baf) enforces the identical,
    security-hardened rules the CAS read/write endpoints already do,
    instead of a second hand-rolled copy that could silently drift.

    Raises HTTPException (401/403) on any failure; returns the row on success.
    """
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
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < security.utcnow():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Agent key has expired"
            )
    # Scope goes through the shared policy object (ADR-0001), not a local
    # `scopes.split(",")`: the hand-rolled copy that used to live here did not
    # strip whitespace, so a key stored as "read, write" — which the PATCH
    # scopes endpoint can produce — silently failed every check for `write`.
    # Deliberately NO grace: this helper serves UUID-addressable, possibly
    # never-published shares, exactly like `_auth_share_read_access`.
    if required_scope and not agent_key_scopes.satisfies(
        agent_key_scopes.parse_scopes(agent_key.scopes), required_scope
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Agent key does not have {required_scope} scope",
        )
    if not agent_key_creator_authorized(db, agent_key, share):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent key creator is no longer an owner or member of this share",
        )
    return agent_key


def list_user_shares(
    db: Session,
    user: models.User,
    kind: models.ShareKind | None = None,
    owned_only: bool = False,
    member_only: bool = False,
    skip: int = 0,
    limit: int = 100,
) -> list[share_schema.ShareListItem]:
    """
    List shares accessible to user with role information.

    Args:
        db: Database session
        user: Current user
        kind: Filter by share kind (doc or folder)
        owned_only: Only return shares owned by user
        member_only: Only return shares where user is a member (not owner)
        skip: Pagination offset
        limit: Maximum number of results (max 100)

    Returns:
        List of ShareListItem with user's role information
    """
    limit = min(limit, 100)  # Cap at 100

    # Build query for shares user can access
    if owned_only:
        # Only shares owned by user
        stmt = select(models.Share).where(models.Share.owner_user_id == user.id)
    elif member_only:
        # Only shares where user is a member
        stmt = (
            select(models.Share)
            .join(models.ShareMember, models.Share.id == models.ShareMember.share_id)
            .where(models.ShareMember.user_id == user.id)
        )
    else:
        # All shares: owned OR member
        stmt = (
            select(models.Share)
            .outerjoin(models.ShareMember, models.Share.id == models.ShareMember.share_id)
            .where(
                or_(
                    models.Share.owner_user_id == user.id,
                    models.ShareMember.user_id == user.id,
                )
            )
            .distinct()
        )

    # Apply kind filter if specified
    if kind:
        stmt = stmt.where(models.Share.kind == kind)

    # Eagerly load members for role lookup
    stmt = stmt.options(joinedload(models.Share.members))

    # Pagination
    stmt = stmt.offset(skip).limit(limit)

    shares = db.execute(stmt).unique().scalars().all()

    # Build response with role information
    result = []
    for share in shares:
        is_owner = share.owner_user_id == user.id
        user_role = None

        if not is_owner:
            # Find user's role in members
            for member in share.members:
                if member.user_id == user.id:
                    user_role = member.role
                    break

        result.append(
            share_schema.ShareListItem(
                id=share.id,
                kind=share.kind,
                path=share.path,
                visibility=share.visibility,
                owner_user_id=share.owner_user_id,
                created_at=share.created_at,
                updated_at=share.updated_at,
                is_owner=is_owner,
                user_role=user_role,
                web_published=share.web_published,
                web_slug=share.web_slug,
                web_noindex=share.web_noindex,
                web_sync_mode=share.web_sync_mode,
                web_url=get_web_url(share),
                vault_id=share.vault_id,
                vault_name=share.vault_name,
            )
        )

    return result


def list_all_shares_admin(
    db: Session,
    kind: models.ShareKind | None = None,
    visibility: models.ShareVisibility | None = None,
    owner_id: uuid.UUID | None = None,
    search: str | None = None,
    skip: int = 0,
    limit: int = 50,
) -> tuple[list[models.Share], int]:
    """
    List all shares in the system (admin only).

    Args:
        db: Database session
        kind: Filter by share kind
        visibility: Filter by visibility
        owner_id: Filter by owner
        search: Search by path (case-insensitive)
        skip: Pagination offset
        limit: Maximum number of results

    Returns:
        Tuple of (shares list, total count)
    """
    limit = min(limit, 100)  # Cap at 100

    # Build query
    stmt = select(models.Share)

    # Apply filters
    if kind:
        stmt = stmt.where(models.Share.kind == kind)
    if visibility:
        stmt = stmt.where(models.Share.visibility == visibility)
    if owner_id:
        stmt = stmt.where(models.Share.owner_user_id == owner_id)
    if search:
        stmt = stmt.where(models.Share.path.ilike(f"%{search}%"))

    # Eagerly load relations
    stmt = stmt.options(
        joinedload(models.Share.owner),
        joinedload(models.Share.members),
    )

    # Count total (before pagination)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.execute(count_stmt).scalar() or 0

    # Pagination
    stmt = stmt.order_by(models.Share.created_at.desc()).offset(skip).limit(limit)

    shares = db.execute(stmt).unique().scalars().all()

    return list(shares), total


def validate_path_within_folder(folder_path: str, file_path: str) -> bool:
    """
    Validate that file_path is within folder_path boundaries.

    Args:
        folder_path: The folder share path (e.g., "Projects/")
        file_path: The file path to check (e.g., "Projects/doc.md")

    Returns:
        True if file_path is within folder_path, False otherwise

    Examples:
        validate_path_within_folder("Projects/", "Projects/doc.md") -> True
        validate_path_within_folder("Projects/", "Projects/sub/doc.md") -> True
        validate_path_within_folder("Projects/", "Other/doc.md") -> False
        validate_path_within_folder("Projects/", "Projects") -> False (exact match, not within)
        validate_path_within_folder("", "Anything/doc.md") -> True (root share = whole vault)
    """
    # Normalize paths: remove leading/trailing slashes
    folder_path = folder_path.strip("/")
    file_path = file_path.strip("/")

    # Root share ("" = whole vault, #1f27561a) contains every real file path.
    # Handle this before the "/" suffix logic below, which would otherwise
    # normalize "" to "/" and then reject every file_path (file_path is
    # stripped of its own leading "/" above, so it can never start with "/").
    if folder_path == "":
        return bool(file_path)

    # Ensure folder path ends with / for proper prefix matching
    if not folder_path.endswith("/"):
        folder_path_normalized = folder_path + "/"
    else:
        folder_path_normalized = folder_path

    # File must start with folder path and have more content after
    return file_path.startswith(folder_path_normalized)


def find_share_for_path(
    db: Session,
    user: models.User,
    file_path: str,
    vault_id: str | None = None,
) -> models.Share | None:
    """
    Find the most specific share that covers a file path.

    Priority:
    1. Direct doc share matching exact path
    2. Folder share where file_path starts with share.path (most specific/longest match)

    Args:
        db: Database session
        user: User requesting access
        file_path: Path to the file (e.g., "Projects/subdir/file.md")
        vault_id: When supplied, only shares of that vault are considered, so a
            root share of vault B never captures files of vault A (GH #265).
            None = legacy behavior (no vault scoping).

    Returns:
        Share object if found and user has access, None otherwise

    Examples:
        - Direct doc share "Projects/doc.md" takes precedence over folder "Projects/"
        - Folder "Projects/subproject/" takes precedence over "Projects/"
        - User must be owner or member of the share
    """
    # Normalize file path
    file_path = file_path.strip("/")

    # First, check for exact doc share match
    stmt = select(models.Share).where(
        models.Share.kind == models.ShareKind.DOC, models.Share.path == file_path
    )
    if vault_id is not None:
        stmt = stmt.where(models.Share.vault_id == vault_id)
    doc_share = db.execute(stmt).scalar_one_or_none()

    # If doc share exists, check user access
    if doc_share:
        is_owner = doc_share.owner_user_id == user.id
        is_member = _get_member(db, doc_share.id, user.id) is not None
        if is_owner or is_member or user.is_admin:
            return doc_share

    # No direct doc share, look for folder shares
    # Find all folder shares ordered by path length (longest first = most specific)
    stmt = (
        select(models.Share)
        .where(models.Share.kind == models.ShareKind.FOLDER)
        .options(joinedload(models.Share.members))
    )
    if vault_id is not None:
        stmt = stmt.where(models.Share.vault_id == vault_id)
    folder_shares = db.execute(stmt).unique().scalars().all()

    # Filter to shares where file is within folder and user has access
    accessible_folders = []
    for share in folder_shares:
        if validate_path_within_folder(share.path, file_path):
            is_owner = share.owner_user_id == user.id
            is_member = any(m.user_id == user.id for m in share.members)
            if is_owner or is_member or user.is_admin:
                accessible_folders.append(share)

    # Return most specific (longest path) folder share
    if accessible_folders:
        return max(accessible_folders, key=lambda s: len(s.path.strip("/")))

    return None
