"""Tests for RFC 8628 Device Authorization Flow, /connect, /account/tokens, and self-revoke."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta

import pyotp
import pytest
from sqlalchemy import select

from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import device_auth_service

_AMBIGUOUS_CHARS = set("0O1IL")


@pytest.fixture(autouse=True)
def web_publish_enabled(monkeypatch):
    monkeypatch.setenv("WEB_PUBLISH_DOMAIN", "docs.test.com")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, f"csrf_token not found in HTML: {html[:300]}"
    return match.group(1)


def _create_user(
    db_session,
    *,
    email: str,
    password: str = "secret123456",
    is_admin: bool = False,
    totp_secret: str | None = None,
) -> models.User:
    user = models.User(
        email=email,
        password_hash=security.get_password_hash(password),
        is_admin=is_admin,
        is_active=True,
        totp_enabled=bool(totp_secret),
        totp_secret_encrypted=totp_secret,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_share(
    db_session,
    *,
    owner: models.User,
    path: str,
    kind: models.ShareKind = models.ShareKind.FOLDER,
    web_slug: str | None = None,
    web_published: bool = False,
) -> models.Share:
    share = models.Share(
        kind=kind,
        path=path,
        visibility=models.ShareVisibility.PRIVATE,
        owner_user_id=owner.id,
        web_slug=web_slug,
        web_published=web_published,
    )
    db_session.add(share)
    db_session.commit()
    db_session.refresh(share)
    return share


def _login_connect(client, email: str, password: str = "secret123456", next_path: str = "/connect"):
    page = client.get(f"/connect?next={next_path}" if next_path != "/connect" else "/connect")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)
    return client.post(
        "/connect/login",
        data={
            "email": email,
            "password": password,
            "csrf_token": csrf,
            "next": next_path,
        },
        follow_redirects=False,
    )


def test_device_start_contract_and_no_raw_code_in_db(client, db_session):
    res = client.post(
        "/v1/auth/device/start",
        json={
            "client_name": "BB Plugin",
            "scopes": ["read", "write"],
            "device_label": "MacBook Pro",
        },
    )
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"

    data = res.json()
    assert data["expires_in"] == 600
    assert data["interval"] == 5
    assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", data["user_code"])
    assert not (set(data["user_code"]) & _AMBIGUOUS_CHARS)
    assert data["verification_uri"].endswith("/connect")
    assert data["verification_uri_complete"].endswith(f"/connect?code={data['user_code']}")

    row = db_session.execute(
        select(models.DeviceAuthSession).where(
            models.DeviceAuthSession.user_code == data["user_code"]
        )
    ).scalar_one()
    assert row.device_code_hash == hashlib.sha256(data["device_code"].encode()).hexdigest()
    assert row.device_code_hash != data["device_code"]
    assert row.status == "pending"


def test_device_start_forbids_extra_fields(client):
    res = client.post(
        "/v1/auth/device/start",
        json={"client_name": "BB Plugin", "scope": "read"},
    )
    assert res.status_code == 422


def test_device_full_flow_approve_single_and_one_time_poll(client, db_session):
    user = _create_user(db_session, email="alice@example.com")
    share = _create_share(
        db_session,
        owner=user,
        path="TeamNotes",
        web_slug="team-notes",
        web_published=True,
    )

    start_res = client.post(
        "/v1/auth/device/start",
        json={"client_name": "BB Plugin", "device_label": "Alice Laptop"},
    )
    assert start_res.status_code == 200
    device_code = start_res.json()["device_code"]
    user_code = start_res.json()["user_code"]

    # First poll -> authorization_pending
    poll1 = client.post("/v1/auth/device/poll", json={"device_code": device_code})
    assert poll1.status_code == 200
    assert poll1.headers.get("cache-control") == "no-store"
    assert poll1.json()["status"] == "authorization_pending"

    # Immediate second poll -> slow_down
    poll_fast = client.post("/v1/auth/device/poll", json={"device_code": device_code})
    assert poll_fast.status_code == 200
    assert poll_fast.json()["status"] == "slow_down"
    assert poll_fast.json()["interval"] == 10

    # User logs in via /connect
    login_res = _login_connect(client, user.email, next_path=f"/connect?code={user_code}")
    assert login_res.status_code == 302
    assert login_res.headers["location"] == f"/connect?code={user_code}"

    # User views /connect?code=...
    confirm_page = client.get(f"/connect?code={user_code}")
    assert confirm_page.status_code == 200
    assert user_code in confirm_page.text
    assert "TeamNotes" in confirm_page.text
    csrf = _extract_csrf(confirm_page.text)

    # Approve single share with read+write
    approve_res = client.post(
        "/connect/approve",
        data={
            "csrf_token": csrf,
            "user_code": user_code,
            "access_mode": "selected",
            "share_ids": [str(share.id)],
            "scope_mode": "read_write",
        },
    )
    assert approve_res.status_code == 200
    assert "Connected" in approve_res.text

    # Poll returns approved with agent_key + share_keys (one-time)
    poll_ok = client.post("/v1/auth/device/poll", json={"device_code": device_code})
    assert poll_ok.status_code == 200
    assert poll_ok.headers.get("cache-control") == "no-store"
    body = poll_ok.json()
    assert body["status"] == "approved"
    assert body["user_email"] == "alice@example.com"
    assert body["agent_key"].startswith("tr_agent_")
    assert body["share_keys"] == {str(share.id): body["agent_key"]}
    assert len(body["shares"]) == 1
    assert body["shares"][0]["id"] == str(share.id)
    assert body["shares"][0]["path"] == "TeamNotes"
    assert body["shares"][0]["scopes"] == ["read", "write"]
    assert body["shares"][0]["web_slug"] == "team-notes"
    assert body["shares"][0]["web_published"] is True

    # Encrypted payload is wiped in DB
    db_session.expire_all()
    row = db_session.execute(
        select(models.DeviceAuthSession).where(models.DeviceAuthSession.user_code == user_code)
    ).scalar_one()
    assert row.status == "consumed"
    assert row.approved_payload_encrypted is None

    # Repeat poll -> 410 Gone
    poll_again = client.post("/v1/auth/device/poll", json={"device_code": device_code})
    assert poll_again.status_code == 410
    assert poll_again.json()["status"] == "expired_token"

    # Minted key works with /v1/web/agent-key
    whoami = client.get("/v1/web/agent-key", headers={"X-Agent-Key": body["agent_key"]})
    assert whoami.status_code == 200
    assert whoami.json()["share_id"] == str(share.id)
    assert whoami.json()["scopes"] == ["read", "write"]


def test_device_approve_all_shares_and_self_revoke(client, db_session):
    user = _create_user(db_session, email="bob@example.com")
    s1 = _create_share(db_session, owner=user, path="VaultA")
    s2 = _create_share(db_session, owner=user, path="VaultB")

    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    _login_connect(client, user.email)
    confirm = client.get(f"/connect?code={start['user_code']}")
    csrf = _extract_csrf(confirm.text)

    res = client.post(
        "/connect/approve",
        data={
            "csrf_token": csrf,
            "user_code": start["user_code"],
            "access_mode": "all",
            "scope_mode": "read",
        },
    )
    assert res.status_code == 200

    poll = client.post("/v1/auth/device/poll", json={"device_code": start["device_code"]})
    assert poll.status_code == 200
    data = poll.json()
    assert data["status"] == "approved"
    assert set(data["share_keys"].keys()) == {str(s1.id), str(s2.id)}
    assert data["share_keys"][str(s1.id)] != data["share_keys"][str(s2.id)]
    assert data["agent_key"] in data["share_keys"].values()
    assert all(s["scopes"] == ["read"] for s in data["shares"])

    # Self-revoke key for s1 -> 200, then 401 on subsequent calls
    k1 = data["share_keys"][str(s1.id)]
    rev = client.delete("/v1/agent-keys/self", headers={"X-Agent-Key": k1})
    assert rev.status_code == 200
    assert rev.headers.get("cache-control") == "no-store"
    assert rev.json()["share_id"] == str(s1.id)

    assert client.get("/v1/web/agent-key", headers={"X-Agent-Key": k1}).status_code == 403
    assert client.delete("/v1/agent-keys/self", headers={"X-Agent-Key": k1}).status_code == 401

    # s2 key still works
    k2 = data["share_keys"][str(s2.id)]
    assert client.get("/v1/web/agent-key", headers={"X-Agent-Key": k2}).status_code == 200


def test_device_deny_and_expired_flow(client, db_session):
    user = _create_user(db_session, email="carol@example.com")
    _create_share(db_session, owner=user, path="Private")

    # Deny flow
    start_deny = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    _login_connect(client, user.email)
    confirm = client.get(f"/connect?code={start_deny['user_code']}")
    csrf = _extract_csrf(confirm.text)

    deny_res = client.post(
        "/connect/deny",
        data={"csrf_token": csrf, "user_code": start_deny["user_code"]},
    )
    assert deny_res.status_code == 200
    assert "Denied" in deny_res.text

    poll_deny = client.post("/v1/auth/device/poll", json={"device_code": start_deny["device_code"]})
    assert poll_deny.status_code == 200
    assert poll_deny.json() == {"status": "access_denied"}

    # Expired flow
    start_exp = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    row = db_session.execute(
        select(models.DeviceAuthSession).where(
            models.DeviceAuthSession.user_code == start_exp["user_code"]
        )
    ).scalar_one()
    row.expires_at = security.utcnow() - timedelta(seconds=1)
    row.approved_payload_encrypted = "should-be-wiped"
    db_session.commit()

    poll_exp = client.post("/v1/auth/device/poll", json={"device_code": start_exp["device_code"]})
    assert poll_exp.status_code == 410
    assert poll_exp.json()["status"] == "expired_token"

    db_session.expire_all()
    row_after = db_session.execute(
        select(models.DeviceAuthSession).where(models.DeviceAuthSession.id == row.id)
    ).scalar_one()
    assert row_after.status == "expired"
    assert row_after.approved_payload_encrypted is None


def test_csrf_required_on_connect_and_account_posts(client, db_session):
    user = _create_user(db_session, email="csrf@example.com")
    share = _create_share(db_session, owner=user, path="Docs")
    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()

    # Login without CSRF cookie/token -> 403
    bad_login = client.post(
        "/connect/login",
        data={"email": user.email, "password": "secret123456", "csrf_token": "wrong"},
    )
    assert bad_login.status_code == 403

    # Real login
    _login_connect(client, user.email)

    # Approve with mismatched CSRF -> 403
    bad_approve = client.post(
        "/connect/approve",
        data={
            "csrf_token": "tampered-token",
            "user_code": start["user_code"],
            "access_mode": "selected",
            "share_ids": [str(share.id)],
            "scope_mode": "read",
        },
    )
    assert bad_approve.status_code == 403

    # Manual token create with mismatched CSRF -> 403
    bad_create = client.post(
        "/account/tokens/create",
        data={
            "csrf_token": "tampered-token",
            "share_id": str(share.id),
            "label": "Test",
            "scope_mode": "read",
        },
    )
    assert bad_create.status_code == 403


def test_foreign_shares_forbidden_even_for_admin(client, db_session):
    victim = _create_user(db_session, email="victim@example.com")
    victim_share = _create_share(db_session, owner=victim, path="VictimSecrets")

    admin = _create_user(db_session, email="admin@example.com", is_admin=True)
    _create_share(db_session, owner=admin, path="AdminOwn")

    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    _login_connect(client, admin.email)

    confirm = client.get(f"/connect?code={start['user_code']}")
    assert confirm.status_code == 200
    assert "AdminOwn" in confirm.text
    assert "VictimSecrets" not in confirm.text
    csrf = _extract_csrf(confirm.text)

    # Attempting to approve victim's share -> 403
    res = client.post(
        "/connect/approve",
        data={
            "csrf_token": csrf,
            "user_code": start["user_code"],
            "access_mode": "selected",
            "share_ids": [str(victim_share.id)],
            "scope_mode": "read",
        },
    )
    assert res.status_code == 403

    # Attempting to create manual key for victim's share on /account/tokens -> 403
    res_manual = client.post(
        "/account/tokens/create",
        data={
            "csrf_token": csrf,
            "share_id": str(victim_share.id),
            "label": "Stolen",
            "scope_mode": "read",
        },
    )
    assert res_manual.status_code == 403


def test_connect_2fa_required_when_totp_enabled(client, db_session):
    totp_secret = pyotp.random_base32()
    user = _create_user(db_session, email="totp@example.com", totp_secret=totp_secret)
    _create_share(db_session, owner=user, path="SecureVault")
    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    next_path = f"/connect?code={start['user_code']}"

    login_res = _login_connect(client, user.email, next_path=next_path)
    assert login_res.status_code == 302
    assert login_res.headers["location"].startswith("/connect/2fa")
    assert "user_session" not in client.cookies

    page_2fa = client.get(login_res.headers["location"])
    assert page_2fa.status_code == 200
    csrf = _extract_csrf(page_2fa.text)

    # Wrong TOTP -> 401
    bad_2fa = client.post(
        "/connect/2fa",
        data={"totp_code": "000000", "csrf_token": csrf, "next": next_path},
        follow_redirects=False,
    )
    assert bad_2fa.status_code == 401
    assert "user_session" not in client.cookies

    # Valid TOTP -> 302 to /connect?code=... and user_session cookie set
    valid_code = pyotp.TOTP(totp_secret).now()
    ok_2fa = client.post(
        "/connect/2fa",
        data={"totp_code": valid_code, "csrf_token": csrf, "next": next_path},
        follow_redirects=False,
    )
    assert ok_2fa.status_code == 302
    assert ok_2fa.headers["location"] == next_path
    assert "user_session" in client.cookies


def test_password_browser_session_is_revocable_and_logout_revokes(client, db_session):
    import uuid

    user = _create_user(db_session, email="browser-revocation@example.com")
    user_id = user.id
    db_session.commit()
    assert _login_connect(client, user.email).status_code == 302
    token = client.cookies.get("user_session")
    session_id = uuid.UUID(security.decode_access_token(token)["session_id"])
    source = db_session.get(models.UserSession, session_id)
    assert source.user_id == user_id
    db_session.commit()
    page = client.get("/connect")
    response = client.post(
        "/connect/logout", data={"csrf_token": _extract_csrf(page.text)}, follow_redirects=False
    )
    assert response.status_code == 302
    assert "user_session" not in client.cookies
    assert db_session.get(models.UserSession, session_id, populate_existing=True) is None


@pytest.mark.parametrize("service_id", ["relay", "relay-ru"])
def test_account_tokens_list_create_and_revoke(client, db_session, monkeypatch, service_id):
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    monkeypatch.setenv("AGENT_KEY_MAX_PER_SHARE", "1")
    get_settings.cache_clear()
    is_ru = service_id == "relay-ru"
    user = _create_user(db_session, email="tokens@example.com")
    share = _create_share(db_session, owner=user, path="KnowledgeBase")

    # Unauthenticated -> redirect to /connect
    anon = client.get("/account/tokens", follow_redirects=False)
    assert anon.status_code == 302
    assert anon.headers["location"] == "/connect?next=/account/tokens"

    _login_connect(client, user.email, next_path="/account/tokens")
    page = client.get("/account/tokens")
    assert page.status_code == 200
    assert "KnowledgeBase" in page.text
    assert ('class="account-ru operate"' in page.text) == is_ru
    assert "/account/recover" not in page.text
    if is_ru:
        assert "Casdoor" not in page.text
    csrf = _extract_csrf(page.text)

    # Manual create
    create_form = {
        "csrf_token": csrf,
        "share_id": str(share.id),
        "label": "Manual CLI",
        "scope_mode": "read_write",
    }
    create_res = client.post("/account/tokens/create", data=create_form)
    assert create_res.status_code == 200
    assert create_res.headers.get("cache-control") == "no-store"
    assert ('class="secret-reveal"' in create_res.text) == is_ru
    key_match = re.search(r"tr_agent_[0-9a-f]{48}", create_res.text)
    assert key_match, "Expected raw tr_agent_ key on one-time creation response"
    raw_key = key_match.group(0)
    assert raw_key not in client.get("/account/tokens").text

    at_limit = client.post("/account/tokens/create", data=create_form)
    assert at_limit.status_code == 409
    assert at_limit.headers.get("cache-control") == "no-store"
    assert ('class="account-ru operate"' in at_limit.text) == is_ru
    assert raw_key not in at_limit.text

    # Key works
    assert client.get("/v1/web/agent-key", headers={"X-Agent-Key": raw_key}).status_code == 200

    # Find key_id and revoke via UI
    key_row = db_session.execute(
        select(models.ShareAgentKey).where(models.ShareAgentKey.share_id == share.id)
    ).scalar_one()
    revoke_res = client.post(
        f"/account/tokens/{key_row.id}/revoke",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert revoke_res.status_code == 302
    assert revoke_res.headers["location"] == "/account/tokens?revoked=1"

    # Key now rejected on both web/agent-key (403) and self-revoke (401)
    assert client.get("/v1/web/agent-key", headers={"X-Agent-Key": raw_key}).status_code == 403
    assert client.delete("/v1/agent-keys/self", headers={"X-Agent-Key": raw_key}).status_code == 401


def test_device_start_rate_limit(client):
    statuses = []
    for _ in range(22):
        res = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"})
        statuses.append(res.status_code)
    assert 200 in statuses
    assert 429 in statuses


def test_oauth_provider_button_and_return_url_sanitization(client, db_session):
    provider = models.OAuthProvider(
        name="casdoor",
        provider_type=models.OAuthProviderType.OIDC,
        issuer_url="https://sso.example.com",
        client_id="client-1",
        client_secret_encrypted="secret",
        enabled=True,
        auto_register=True,
    )
    db_session.add(provider)
    db_session.commit()

    page = client.get("/connect?next=https://evil.example/phish")
    assert page.status_code == 200
    assert "Sign in with Casdoor" in page.text
    assert "evil.example" not in page.text
    assert 'name="next" value="/connect"' in page.text


def test_device_auth_service_user_code_normalization():
    assert device_auth_service.normalize_user_code("abcd2345") == "ABCD-2345"
    assert device_auth_service.normalize_user_code(" abcd-2345 ") == "ABCD-2345"


def test_expired_approved_session_purged_without_poll_and_orphaned_keys_revoked(client, db_session):
    """Finding #1 & #2: expired approved session secret is wiped & keys revoked without /poll."""
    user = _create_user(db_session, email="purge@example.com")
    share = _create_share(db_session, owner=user, path="PurgeVault")

    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    _login_connect(client, user.email)
    confirm = client.get(f"/connect?code={start['user_code']}")
    csrf = _extract_csrf(confirm.text)

    res = client.post(
        "/connect/approve",
        data={
            "csrf_token": csrf,
            "user_code": start["user_code"],
            "access_mode": "selected",
            "share_ids": [str(share.id)],
            "scope_mode": "read_write",
        },
    )
    assert res.status_code == 200

    # Expire the approved session without ever calling /poll
    row = db_session.execute(
        select(models.DeviceAuthSession).where(
            models.DeviceAuthSession.user_code == start["user_code"]
        )
    ).scalar_one()
    assert row.approved_payload_encrypted is not None
    assert row.issued_key_ids is not None
    row_id = row.id
    row.expires_at = security.utcnow() - timedelta(seconds=10)
    db_session.commit()

    # Trigger opportunistic purge via a new /start (no /poll on the expired session)
    other = client.post("/v1/auth/device/start", json={"client_name": "Other Client"})
    assert other.status_code == 200

    db_session.expire_all()
    row_after = db_session.execute(
        select(models.DeviceAuthSession).where(models.DeviceAuthSession.id == row_id)
    ).scalar_one()
    assert row_after.status == "expired"
    assert row_after.approved_payload_encrypted is None
    assert row_after.issued_key_ids is None

    # The minted key was revoked instead of staying orphaned
    keys = (
        db_session.execute(
            select(models.ShareAgentKey).where(models.ShareAgentKey.share_id == share.id)
        )
        .scalars()
        .all()
    )
    assert len(keys) == 1
    assert keys[0].revoked_at is not None

    # Terminal rows older than retention window are hard-deleted by purge
    row_after.updated_at = security.utcnow() - timedelta(hours=25)
    db_session.commit()
    counts = device_auth_service.purge_expired_device_sessions(db_session)
    db_session.commit()
    assert counts["terminal_rows_deleted"] >= 1
    assert (
        db_session.execute(
            select(models.DeviceAuthSession).where(models.DeviceAuthSession.id == row_id)
        ).scalar_one_or_none()
        is None
    )


def test_approve_extends_claim_window_and_poll_expiry_revokes_orphans(client, db_session):
    """Finding #2: Approve extends claim window to >=120s; poll after expiry revokes orphan keys."""
    user = _create_user(db_session, email="claimwin@example.com")
    share = _create_share(db_session, owner=user, path="ClaimVault")

    start = client.post("/v1/auth/device/start", json={"client_name": "BB Plugin"}).json()
    row = db_session.execute(
        select(models.DeviceAuthSession).where(
            models.DeviceAuthSession.user_code == start["user_code"]
        )
    ).scalar_one()
    # Only 5 seconds left before Approve
    row.expires_at = security.utcnow() + timedelta(seconds=5)
    db_session.commit()

    _login_connect(client, user.email)
    confirm = client.get(f"/connect?code={start['user_code']}")
    csrf = _extract_csrf(confirm.text)
    res = client.post(
        "/connect/approve",
        data={
            "csrf_token": csrf,
            "user_code": start["user_code"],
            "access_mode": "selected",
            "share_ids": [str(share.id)],
            "scope_mode": "read",
        },
    )
    assert res.status_code == 200

    db_session.expire_all()
    row_after = db_session.execute(
        select(models.DeviceAuthSession).where(models.DeviceAuthSession.id == row.id)
    ).scalar_one()
    remaining = (
        device_auth_service._ensure_utc(row_after.expires_at) - security.utcnow()
    ).total_seconds()
    assert remaining >= 110

    # Now force expiry before poll -> 410 and minted key is revoked
    row_after.expires_at = security.utcnow() - timedelta(seconds=1)
    db_session.commit()
    poll = client.post("/v1/auth/device/poll", json={"device_code": start["device_code"]})
    assert poll.status_code == 410

    db_session.expire_all()
    key = db_session.execute(
        select(models.ShareAgentKey).where(models.ShareAgentKey.share_id == share.id)
    ).scalar_one()
    assert key.revoked_at is not None


def test_double_approve_is_atomic_and_mints_only_once(db_session):
    """Finding #3: atomic pending->approving->approved prevents duplicate key minting."""
    user = _create_user(db_session, email="race@example.com")
    share = _create_share(db_session, owner=user, path="RaceVault")

    session_row, _raw = device_auth_service.create_device_session(
        db_session,
        client_name="BB Plugin",
    )

    device_auth_service.approve_device_session(
        db_session,
        session_row=session_row,
        user=user,
        selected_shares=[share],
        scopes=["read"],
    )

    with pytest.raises(device_auth_service.DeviceApprovalError) as exc_info:
        device_auth_service.approve_device_session(
            db_session,
            session_row=session_row,
            user=user,
            selected_shares=[share],
            scopes=["read"],
        )
    assert exc_info.value.status_code == 409

    keys = (
        db_session.execute(
            select(models.ShareAgentKey).where(models.ShareAgentKey.share_id == share.id)
        )
        .scalars()
        .all()
    )
    assert len(keys) == 1


def test_connect_approve_page_shows_unverified_client_name_and_origin(client, db_session):
    """Finding #4: Approve screen labels client_name as unverified and shows origin IP & time."""
    user = _create_user(db_session, email="phish@example.com")
    _create_share(db_session, owner=user, path="MyVault")

    start = client.post(
        "/v1/auth/device/start",
        json={"client_name": "Totally Legit App"},
    ).json()
    _login_connect(client, user.email)
    page = client.get(f"/connect?code={start['user_code']}")
    assert page.status_code == 200
    assert "Totally Legit App" in page.text
    assert "unverified" in page.text.lower()
    assert "127.0.0.1" in page.text
    assert "UTC" in page.text
