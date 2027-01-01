from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core import security
from app.db import models
from app.schemas import user as user_schema
from app.services import argus_service, audit_service, posthog_service


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def get_user_by_email(db: Session, email: str) -> models.User | None:
    stmt = select(models.User).where(models.User.email == _normalize_email(email))
    return db.execute(stmt).scalar_one_or_none()


def create_user(
    db: Session,
    payload: user_schema.UserCreate,
    actor_user_id: uuid.UUID | None = None,
    *,
    utm_campaign: str | None = None,
    invited_by_share_id: uuid.UUID | None = None,
    commit: bool = True,
) -> models.User:
    if get_user_by_email(db, payload.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
        )
    user = models.User(
        email=_normalize_email(payload.email),
        password_hash=security.get_password_hash(payload.password),
        is_admin=payload.is_admin,
        is_active=payload.is_active,
        utm_campaign=posthog_service.allowed_campaign(utm_campaign),
        invited_by_share_id=invited_by_share_id,
        sra_answer=posthog_service.SRA_PENDING,
    )
    db.add(user)
    db.flush()
    posthog_service.track_signup(db, user.id)

    # Log user creation
    audit_service.log_action(
        db=db,
        action=models.AuditAction.USER_CREATED,
        actor_user_id=actor_user_id,
        target_user_id=user.id,
        details={"email": user.email, "is_admin": user.is_admin},
        commit=False,
    )

    if commit:
        db.commit()
        db.refresh(user)
        register_password_user_in_argus(user)
    return user


def register_password_user_in_argus(user: models.User) -> None:
    # Register in Argus CRM for cross-product ownership / suppression tracking (S7/S2-3).
    argus_service.register_product_user(
        email=user.email,
        display_name=user.email.split("@")[0],
        registered_at=user.created_at,
    )


def update_user(
    db: Session,
    user_id: uuid.UUID,
    payload: user_schema.UserUpdate,
    actor_user_id: uuid.UUID | None = None,
) -> models.User:
    stmt = select(models.User).where(models.User.id == user_id)
    user = db.execute(stmt).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    changes = {}
    if payload.email and payload.email.lower() != user.email:
        if get_user_by_email(db, payload.email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
            )
        changes["email"] = {"old": user.email, "new": _normalize_email(payload.email)}
        user.email = _normalize_email(payload.email)

    if payload.password:
        changes["password"] = "updated"
        user.password_hash = security.get_password_hash(payload.password)

    if payload.is_active is not None:
        changes["is_active"] = {"old": user.is_active, "new": payload.is_active}
        user.is_active = payload.is_active

    if payload.is_admin is not None:
        changes["is_admin"] = {"old": user.is_admin, "new": payload.is_admin}
        user.is_admin = payload.is_admin

    db.add(user)
    db.commit()
    db.refresh(user)

    # Log user update
    if changes:
        audit_service.log_action(
            db=db,
            action=models.AuditAction.USER_UPDATED,
            actor_user_id=actor_user_id,
            target_user_id=user.id,
            details={"changes": changes},
        )

    return user


def delete_user(
    db: Session,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
) -> None:
    stmt = select(models.User).where(models.User.id == user_id)
    user = db.execute(stmt).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Log before deletion
    audit_service.log_action(
        db=db,
        action=models.AuditAction.USER_DELETED,
        actor_user_id=actor_user_id,
        target_user_id=user.id,
        details={"email": user.email},
    )

    # Revoke every agent key this user created, across ALL shares (TR-03,
    # #ae52ba05). ShareAgentKey.created_by is ON DELETE SET NULL, not
    # cascaded — without this, deleting the user silently orphans their keys
    # (created_by -> NULL) rather than disabling them, and they keep
    # authenticating forever (confirmed live: 13 such active keys in prod).
    db.execute(
        update(models.ShareAgentKey)
        .where(
            models.ShareAgentKey.created_by == user.id,
            models.ShareAgentKey.revoked_at.is_(None),
        )
        .values(revoked_at=security.utcnow())
    )

    db.delete(user)
    db.commit()


def list_users(db: Session) -> list[models.User]:
    stmt = select(models.User).order_by(models.User.created_at.asc())
    return list(db.execute(stmt).scalars().all())


def get_user(db: Session, user_id: uuid.UUID) -> models.User | None:
    stmt = select(models.User).where(models.User.id == user_id)
    return db.execute(stmt).scalar_one_or_none()


def set_admin(db: Session, user_id: uuid.UUID, value: bool) -> models.User:
    user = get_user(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.is_admin = value
    db.add(user)
    db.commit()
    db.refresh(user)
    return user
