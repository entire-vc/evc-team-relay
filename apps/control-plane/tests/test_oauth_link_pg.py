"""Real PostgreSQL commits: OIDC user reads, concurrent callbacks and session revocation.

Run only against the disposable FAULT_TEST_DATABASE_URL used by the CI PG job.
The shared browser fixture substitutes external OIDC HTTP/JWKS only.
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
import test_oauth_link as browser_flow
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from test_oauth_link import begin, finish
from test_oauth_link import flow as flow
from test_oauth_link import signing_key as signing_key

from app.core import security
from app.db import models
from app.db import session as session_module
from app.services import oauth_link_service

PG_URL = os.environ.get("FAULT_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.db_commit,
    pytest.mark.skipif(not PG_URL, reason="disposable PostgreSQL database not configured"),
]


@pytest.fixture
def engine(test_env, monkeypatch):
    engine = create_engine(PG_URL, pool_size=4, max_overflow=0)
    monkeypatch.setattr(session_module, "_engine", engine)
    monkeypatch.setattr(session_module, "_SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(session_module, "_probe_engine", None)
    yield engine
    engine.dispose()


def test_postgres_browser_link_preserves_profile(client, db_session, flow):
    browser_flow.test_link_preserves_account_old_identity_permissions_billing_and_login_history(
        client, db_session, flow
    )


@pytest.mark.parametrize("revoke_at", [None, "bridge", "callback"])
def test_postgres_ordinary_oauth_revocation(client, db_session, flow, revoke_at):
    browser_flow.test_real_oauth_browser_session_revocation(client, db_session, flow, revoke_at)


@pytest.mark.parametrize("historical", [True, False], ids=["historical", "new-oidc"])
def test_postgres_user_reads_with_reserved_email(client, db_session, flow, test_user, historical):
    existing, _, mapping, _, _, _, stub = flow
    admin = models.User(email="operator@example.com", password_hash="", is_admin=True)
    db_session.add(admin)
    email = "synthetic@example.invalid"
    existing.email = email if historical else "existing@example.com"
    mapping.email = existing.email
    if historical:
        stub["sub"] = mapping.provider_user_id
    db_session.commit()
    admin_headers = {"Authorization": f"Bearer {security.create_access_token(str(admin.id))}"}
    stub.update(email=email, groups=[])
    stub["claims"].update(email=email, email_verified=True)

    with closing(TestClient(client.app, raise_server_exceptions=False)) as api:
        before = api.get("/v1/admin/users", headers=admin_headers)
        start = api.get("/v1/auth/oauth/casdoor/login", follow_redirects=False)
        assert start.status_code == 302
        query = parse_qs(urlsplit(start.headers["location"]).query)
        stub["challenge"] = query["code_challenge"][0]
        callback = finish(api, query["state"][0])
        assert callback.status_code == 302
        assert urlsplit(callback.headers["location"]).path == "/connect/oauth/complete"
        token = api.cookies["invite_token"]
        user_headers = {"Authorization": f"Bearer {token}"}
        user_id = security.decode_access_token(token)["sub"]

        assert api.get("/v1/auth/me").status_code == 401
        assert api.get("/v1/admin/users").status_code == 401
        assert api.get("/v1/admin/users", headers=user_headers).status_code == 403
        after = api.get("/v1/admin/users", headers=admin_headers)
        me = api.get("/v1/auth/me", headers=user_headers)

        read_statuses = (before.status_code, after.status_code, me.status_code)
        assert read_statuses == (200, 200, 200), f"admin before, admin after, /me: {read_statuses}"
        before_emails = {row["email"] for row in before.json()}
        assert test_user.email in before_emails
        assert (email in before_emails) == historical
        after_by_id = {row["id"]: row for row in after.json()}
        assert after_by_id[str(test_user.id)]["email"] == test_user.email
        profile = me.json()
        assert after_by_id[user_id] == profile
        assert profile == {
            "id": user_id,
            "email": email,
            "is_active": True,
            "is_admin": False,
        }
        assert (user_id == str(existing.id)) == historical


def test_parallel_callbacks_have_one_winner(client, db_session, db_connection, engine, flow):
    user, provider, old, share, log, token, stub = flow
    state = begin(client, stub)
    provider_id, user_id = provider.id, user.id
    db_session.commit()
    db_connection.commit()  # Workers must see the real committed flow, not a savepoint.
    barrier = Barrier(2, timeout=5)

    def callback(_):
        with Session(engine) as db:
            provider = db.get(models.OAuthProvider, provider_id)
            barrier.wait()
            try:
                asyncio.run(oauth_link_service.complete(db, token, provider, state, "code"))
            except HTTPException as exc:
                return exc.status_code
            return 200

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(callback, range(2))) == [200, 400]
    assert sum(req.url.path.endswith("/access_token") for req in stub["calls"]) == 1
    with Session(engine) as db:
        links = db.scalars(select(models.UserOAuthAccount).filter_by(user_id=user_id)).all()
        assert {link.provider_user_id for link in links} == {"legacy-subject", "new-subject"}
        assert (
            db.query(models.AuditLog)
            .filter_by(action=models.AuditAction.OAUTH_ACCOUNT_LINKED)
            .count()
            == 1
        )
        attempt = db.scalar(select(models.OAuthLinkAttempt))
        assert attempt.consumed_at and attempt.verifier_encrypted is None


def test_revocation_during_exchange_prevents_link(client, db_session, db_connection, engine, flow):
    user, provider, old, share, log, token, stub = flow
    session = models.UserSession(
        user_id=user.id,
        refresh_token_hash="disposable-source-session",
        last_activity=security.utcnow(),
        expires_at=security.utcnow() + timedelta(minutes=5),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.id
    tracked_token = security.create_access_token(str(user.id), session_id=str(session_id))
    client.cookies.set("user_session", tracked_token, domain="testserver.local")
    state = begin(client, stub)
    db_session.commit()
    db_connection.commit()

    def revoke():
        with Session(engine) as db:
            db.delete(db.get(models.UserSession, session_id))
            db.commit()

    stub["on_exchange"] = revoke  # Concurrent user revocation while the external IdP answers.
    assert finish(client, state).headers["location"].endswith("result=failed")
    with Session(engine) as db:
        assert db.get(models.UserSession, session_id) is None
        assert db.query(models.UserOAuthAccount).count() == 1
        assert (
            db.query(models.AuditLog)
            .filter_by(action=models.AuditAction.OAUTH_ACCOUNT_LINKED)
            .count()
            == 0
        )
