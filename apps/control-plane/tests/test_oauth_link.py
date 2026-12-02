"""Exercise the complete browser flow with real DB and JWT/PKCE verification.

Only external OIDC HTTP/JWKS responses are substituted; the router, sessions,
single-use database claim, signature validation and account writes run normally.
"""

import json
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from authlib.integrations.httpx_client import AsyncOAuth2Client
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import inspect, select

from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import oauth_link_service, oauth_service, session_service


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def flow(client, db_session, monkeypatch, signing_key):
    # External HTTP stubs read these fixture records during a handler transaction.
    # Keep their loaded fields, avoiding a second SQLite savepoint from lazy reads.
    db_session.expire_on_commit = False
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "http://testserver")
    monkeypatch.setenv("OAUTH_LINK_EXISTING_BY_EMAIL", "false")
    monkeypatch.setenv("OAUTH_ADMIN_GROUPS", "admins")
    monkeypatch.setenv("OAUTH_SYNC_USER_INFO", "true")
    get_settings.cache_clear()
    user = models.User(
        email="existing@example.test",
        password_hash="",
        is_active=True,
        is_admin=False,
        casdoor_id="legacy-billing-id",
        billing_subscription_id="existing-subscription",
    )
    provider = models.OAuthProvider(
        name="casdoor",
        provider_type=models.OAuthProviderType.OIDC,
        issuer_url="https://idp.example.test",
        client_id="test-client",
        client_secret_encrypted="test-client-secret",
        enabled=True,
        auto_register=True,
    )
    db_session.add_all([user, provider])
    db_session.flush()
    old = models.UserOAuthAccount(
        user_id=user.id,
        provider_id=provider.id,
        provider_user_id="legacy-subject",
        email=user.email,
        name="Previous identity",
    )
    share = models.Share(
        owner_user_id=user.id,
        path="private-folder",
        kind=models.ShareKind.FOLDER,
        visibility=models.ShareVisibility.PRIVATE,
    )
    log = models.AuditLog(
        actor_user_id=user.id,
        action=models.AuditAction.OAUTH_LOGIN,
        details={"provider": "casdoor", "provider_user_id": "legacy-subject"},
    )
    db_session.add_all([old, share, log])
    source, _ = session_service.create_session(db_session, user.id, device_name="Independent CP")
    token = security.create_access_token(str(user.id), session_id=str(source.id))
    db_session.commit()
    client.cookies.set("user_session", token, domain="testserver.local")
    stub = {"nonce": "", "sub": "new-subject", "claims": {}, "calls": [], "id_token": True}

    def transport(request):
        stub["calls"].append(request)
        if request.url.path.endswith("/access_token"):
            if "on_exchange" in stub:
                stub["on_exchange"]()
            form = parse_qs(request.content.decode())
            if "challenge" in stub:
                assert (
                    oauth_service.generate_code_challenge(form["code_verifier"][0])
                    == stub["challenge"]
                )
            claims = {
                "iss": provider.issuer_url,
                "aud": provider.client_id,
                "sub": stub["sub"],
                "exp": security.utcnow() + timedelta(minutes=5),
                "nonce": stub["nonce"],
            }
            claims.update(stub["claims"])
            response = {"access_token": "external-test-access", "token_type": "Bearer"}
            if stub["id_token"]:
                key = stub.get("key", signing_key)
                response["id_token"] = jwt.encode(
                    claims, key, algorithm="RS256", headers={"kid": "test-key"}
                )
            return httpx.Response(200, json=response)
        if request.url.path == "/api/userinfo":
            return httpx.Response(
                200,
                json={
                    "sub": stub.get("userinfo_sub", stub["sub"]),
                    "email": stub.get("email", "new-untrusted@example.test"),
                    "groups": stub.get("groups", ["admins"]),
                    "email_verified": True,
                    "name": "New identity",
                },
            )
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": provider.issuer_url,
                    "jwks_uri": provider.issuer_url + "/jwks",
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        raise AssertionError(f"Unexpected external URL: {request.url}")

    # mock: external boundary — OIDC token/userinfo/discovery HTTP.
    monkeypatch.setattr(
        oauth_service,
        "AsyncOAuth2Client",
        lambda **kw: AsyncOAuth2Client(**kw, transport=httpx.MockTransport(transport)),
    )

    # mock: external boundary — OIDC discovery HTTP only.
    async def discovery(issuer):
        return {
            "issuer": provider.issuer_url,
            "jwks_uri": provider.issuer_url + "/jwks",
            "id_token_signing_alg_values_supported": ["RS256"],
        }

    monkeypatch.setattr(oauth_service, "_discover_oidc_config", discovery)

    class TestJWKS(jwt.PyJWKClient):
        def fetch_data(self):
            # mock: external boundary — JWKS network download, real key parsing/verification.
            return {
                "keys": [
                    {
                        **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key())),
                        "kid": "test-key",
                        "use": "sig",
                    }
                ]
            }

    monkeypatch.setattr(oauth_service, "_get_jwks_client", lambda uri: TestJWKS(uri))
    yield user, provider, old, share, log, token, stub
    get_settings.cache_clear()


def begin(client, stub):
    page = client.get("/account/recover")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    response = client.post(
        "/account/link",
        data={
            "provider_name": "casdoor",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    stub["nonce"] = query["nonce"][0]
    stub["challenge"] = query["code_challenge"][0]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://testserver/v1/auth/oauth/casdoor/callback"]
    assert query["prompt"] == ["login"]
    return query["state"][0]


def finish(client, state, provider="casdoor"):
    return client.get(
        f"/v1/auth/oauth/{provider}/callback",
        params={
            "state": state,
            "code": "external-test-code",
        },
        follow_redirects=False,
    )


def snapshot(row):
    return {col.key: getattr(row, col.key) for col in inspect(type(row)).columns}


def test_link_preserves_account_old_identity_permissions_billing_and_login_history(
    client, db_session, flow
):
    user, provider, old, share, log, token, stub = flow
    before = [snapshot(row) for row in (user, old, share, log)]
    state = begin(client, stub)
    attempt = db_session.scalar(select(models.OAuthLinkAttempt))
    assert state.startswith("link.") and state != attempt.state_hash
    assert stub["challenge"] not in attempt.verifier_encrypted
    assert attempt.session_hash != token and token not in attempt.verifier_encrypted
    assert finish(client, state).headers["location"] == "/account/recover?result=linked"
    assert client.cookies.get("user_session") == token
    for row in (user, old, share, log):
        db_session.refresh(row)
    assert before == [snapshot(row) for row in (user, old, share, log)]
    assert db_session.query(models.User).filter_by(email=user.email).count() == 1
    links = db_session.scalars(
        select(models.UserOAuthAccount).where(models.UserOAuthAccount.user_id == user.id)
    ).all()
    assert {row.provider_user_id for row in links} == {"legacy-subject", "new-subject"}
    added = db_session.scalar(
        select(models.AuditLog).where(
            models.AuditLog.action == models.AuditAction.OAUTH_ACCOUNT_LINKED
        )
    )
    assert added.actor_user_id == added.target_user_id == user.id
    assert added.details == {
        "provider": "casdoor",
        "provider_user_id": "new-subject",
        "method": "explicit_cp_session",
    }
    db_session.refresh(attempt)
    assert attempt.consumed_at is not None and attempt.verifier_encrypted is None
    calls = len(stub["calls"])
    assert finish(client, state).headers["location"].endswith("result=failed")
    assert len(stub["calls"]) == calls
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 2


def test_restored_identity_signs_in_without_elevating_and_old_login_still_works(
    client, db_session, flow
):
    from app.schemas.oauth import OAuthStateData

    user, provider, old, share, log, token, stub = flow
    before = snapshot(user)
    assert finish(client, begin(client, stub)).headers["location"].endswith("result=linked")
    stub.pop("challenge")
    client.cookies.clear()  # A fresh ordinary sign-in, independent of the source cookie.
    for subject in ("new-subject", "legacy-subject"):
        stub["sub"] = subject
        if subject == "legacy-subject":
            stub["groups"] = []  # The old mapping keeps its original sync policy.
        state = oauth_service.encode_state(
            OAuthStateData(
                code_verifier="fresh-login-pkce",
                redirect_uri="http://testserver/v1/auth/oauth/casdoor/callback",
            )
        )
        response = finish(client, state)
        assert response.status_code == 200
        claims = security.decode_access_token(response.json()["access_token"])
        assert claims["sub"] == str(user.id)
        db_session.refresh(user)
        assert snapshot(user) == before
    links = db_session.scalars(select(models.UserOAuthAccount)).all()
    assert {row.provider_user_id: row.profile_sync_allowed for row in links} == {
        "legacy-subject": True,
        "new-subject": False,
    }


def test_original_identity_keeps_existing_idp_group_sync_policy(client, db_session, flow):
    from app.schemas.oauth import OAuthStateData

    user, provider, old, share, log, token, stub = flow
    stub["sub"] = "legacy-subject"
    state = oauth_service.encode_state(
        OAuthStateData(
            code_verifier="fresh-login-pkce",
            redirect_uri="http://testserver/v1/auth/oauth/casdoor/callback",
        )
    )
    assert finish(client, state).status_code == 200
    db_session.refresh(user)
    assert user.is_admin  # Positive control: only recovery links suppress group elevation.


@pytest.mark.parametrize(
    "change", ["missing", "same-user-other-session", "other-user", "file-scope", "expired"]
)
def test_callback_requires_exact_independent_session(client, db_session, flow, change):
    user, provider, old, share, log, token, stub = flow
    state = begin(client, stub)
    client.cookies.clear()
    new_token = None
    if change == "same-user-other-session":
        new_token = security.create_access_token(str(user.id), expires_minutes=61)
    elif change == "other-user":
        other = models.User(email="other@example.test", password_hash="", is_active=True)
        db_session.add(other)
        db_session.commit()
        new_token = security.create_access_token(str(other.id))
    elif change in ("file-scope", "expired"):
        claims = security.decode_access_token(token)
        if change == "file-scope":
            claims["scope"] = "file"
        else:
            claims["exp"] = security.utcnow() - timedelta(seconds=1)
        new_token = jwt.encode(
            claims, get_settings().jwt_secret, algorithm=get_settings().jwt_algorithm
        )
    if new_token:
        client.cookies.set("user_session", new_token, domain="testserver.local")
    assert finish(client, state).headers["location"].endswith("result=failed")
    assert stub["calls"] == []
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 1


@pytest.mark.parametrize(
    "change", ["nonce", "sub", "iss", "aud", "exp", "signature", "no-id-token", "no-nonce"]
)
def test_invalid_oidc_proof_is_burned_without_linking(client, db_session, flow, change):
    user, provider, old, share, log, token, stub = flow
    state = begin(client, stub)
    if change in ("nonce", "iss", "aud"):
        stub["claims"][change] = "wrong"
    elif change == "sub":
        stub["userinfo_sub"] = "a-different-subject"
    elif change == "exp":
        stub["claims"]["exp"] = security.utcnow() - timedelta(seconds=1)
    elif change == "signature":
        stub["key"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    elif change == "no-id-token":
        stub["id_token"] = False
    elif change == "no-nonce":
        stub["claims"]["nonce"] = None
    assert finish(client, state).headers["location"].endswith("result=failed")
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 1
    calls = len(stub["calls"])
    assert finish(client, state).headers["location"].endswith("result=failed")
    assert len(stub["calls"]) == calls


def test_foreign_identity_cannot_be_stolen(client, db_session, flow):
    user, provider, old, share, log, token, stub = flow
    other = models.User(email="foreign@example.test", password_hash="", is_active=True)
    db_session.add(other)
    db_session.flush()
    foreign = models.UserOAuthAccount(
        user_id=other.id,
        provider_id=provider.id,
        provider_user_id="new-subject",
        email=other.email,
    )
    db_session.add(foreign)
    db_session.commit()
    before = snapshot(foreign)
    state = begin(client, stub)
    assert finish(client, state).headers["location"].endswith("result=conflict")
    db_session.refresh(foreign)
    assert snapshot(foreign) == before
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 1
    assert (
        db_session.query(models.AuditLog)
        .filter_by(action=models.AuditAction.OAUTH_ACCOUNT_LINKED)
        .count()
        == 0
    )


@pytest.mark.parametrize("change", ["expired", "provider", "disabled-user", "revoked-session"])
def test_expiry_provider_changes_and_revocation_fail_closed(client, db_session, flow, change):
    user, provider, old, share, log, token, stub = flow
    session = models.UserSession(
        user_id=user.id,
        refresh_token_hash="test-session-hash",
        last_activity=security.utcnow(),
        expires_at=security.utcnow() + timedelta(minutes=2),
    )
    db_session.add(session)
    db_session.commit()
    token = security.create_access_token(str(user.id), session_id=str(session.id))
    client.cookies.set("user_session", token, domain="testserver.local")
    state = begin(client, stub)
    attempt = db_session.scalar(select(models.OAuthLinkAttempt))
    assert oauth_link_service._utc(attempt.expires_at) <= oauth_link_service._utc(
        session.expires_at
    )
    if change == "expired":
        attempt.expires_at = security.utcnow() - timedelta(seconds=1)
    elif change == "provider":
        provider.issuer_url = "https://different.example.test"
    elif change == "disabled-user":
        user.is_active = False
    else:
        db_session.delete(session)
    db_session.commit()
    assert finish(client, state).headers["location"].endswith("result=failed")
    assert stub["calls"] == []


def test_no_session_no_csrf_and_no_new_callback_registration_required(client, db_session, flow):
    user, provider, old, share, log, token, stub = flow
    assert (
        client.post(
            "/account/link", data={"provider_name": provider.name, "csrf_token": "bad"}
        ).status_code
        == 403
    )
    client.cookies.clear()
    page = client.get("/account/recover")
    assert "An active Team Relay session" in page.text
    assert 'action="/account/link"' not in page.text
    assert "no-store" in page.headers["cache-control"]
    csrf = client.cookies.get("connect_csrf")
    response = client.post(
        "/account/link", data={"provider_name": provider.name, "csrf_token": csrf}
    )
    assert response.status_code == 401
    assert db_session.query(models.OAuthLinkAttempt).count() == 0


@pytest.mark.parametrize("valid", [True, False])
def test_legacy_cookie_uses_existing_bridge_only_when_valid(client, flow, valid):
    user, provider, old, share, log, token, stub = flow
    client.cookies.clear()
    client.cookies.set(
        "invite_token", token if valid else "expired-or-invalid", domain="testserver.local"
    )
    response = client.get("/account/recover", follow_redirects=False)
    if valid:
        assert response.status_code == 303
        assert response.headers["location"] == "/connect/oauth/complete?next=%2Faccount%2F"
        assert "user_session" not in response.cookies  # The bridge still owns its 2FA step.
    else:
        assert response.status_code == 200
        assert "An active Team Relay session" in response.text
        assert 'action="/account/link"' not in response.text


def test_email_collision_stays_denied_and_account_browser_gets_recovery_guidance(
    client, db_session, flow
):
    from app.schemas.oauth import OAuthStateData

    user, provider, old, share, log, token, stub = flow
    # mock: external boundary — the IdP claims the SAME email as the CP user.
    # Changing this externally supplied profile must never suffice for linking.
    stub["claims"]["email_verified"] = True
    stub["email"] = user.email
    state = oauth_service.encode_state(
        OAuthStateData(
            code_verifier="test-pkce",
            redirect_uri="http://testserver/v1/auth/oauth/casdoor/callback",
            return_url="http://testserver/connect/oauth/complete?next=%2Faccount%2F",
        )
    )
    result = finish(client, state)
    assert result.status_code == 303
    assert result.headers["location"] == "/account/recover?result=required"
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 1
    denied = db_session.scalar(
        select(models.AuditLog).where(
            models.AuditLog.action == models.AuditAction.OAUTH_ACCOUNT_LINK_DENIED
        )
    )
    assert denied.details["reason"] == "email_linking_disabled"


def ordinary_oauth_login(client, flow):
    from app.schemas.oauth import OAuthStateData

    user, provider, old, share, log, token, stub = flow
    client.cookies.clear()
    stub["sub"], stub["groups"] = "legacy-subject", []
    state = oauth_service.encode_state(
        OAuthStateData(
            code_verifier="ordinary-browser-login",
            redirect_uri="http://testserver/v1/auth/oauth/casdoor/callback",
            return_url="http://testserver/connect/oauth/complete?next=%2Faccount%2F",
        )
    )
    assert finish(client, state).status_code == 302
    claims = security.decode_access_token(client.cookies.get("invite_token"))
    return claims["session_id"]


@pytest.mark.parametrize("revoke_at", [None, "bridge", "start", "callback", "exchange"])
def test_real_oauth_browser_session_revocation(client, db_session, flow, revoke_at):
    import uuid

    user, provider, old, share, log, token, stub = flow
    source_id = uuid.UUID(ordinary_oauth_login(client, flow))
    source = db_session.get(models.UserSession, source_id)
    assert source is not None
    db_session.commit()

    def revoke():
        session_service.revoke_session(db_session, source_id)
        db_session.commit()

    if revoke_at == "bridge":
        revoke()
    bridge = client.get("/connect/oauth/complete?next=%2Faccount%2F", follow_redirects=False)
    assert bridge.status_code == 302
    if revoke_at == "bridge":
        assert "user_session" not in client.cookies
        assert bridge.headers["location"].startswith("/connect?")
        return
    cookie = client.cookies.get("user_session")
    assert security.decode_access_token(cookie)["session_id"] == str(source_id)
    if revoke_at == "start":
        revoke()
        page = client.get("/account/recover")
        assert 'action="/account/link"' not in page.text
        csrf = client.cookies.get("connect_csrf")
        response = client.post(
            "/account/link",
            data={"csrf_token": csrf, "provider_name": provider.name},
            follow_redirects=False,
        )
        assert response.status_code == 401
        return
    stub["sub"] = "new-subject"
    state = begin(client, stub)
    if revoke_at == "callback":
        revoke()
    elif revoke_at == "exchange":
        stub["on_exchange"] = revoke
    response = finish(client, state)
    added = (
        db_session.query(models.UserOAuthAccount).filter_by(provider_user_id="new-subject").count()
    )
    db_session.commit()
    assert added == (0 if revoke_at else 1), response.headers["location"]
    assert response.headers["location"].endswith("result=failed" if revoke_at else "result=linked")


@pytest.mark.parametrize("use_bridge", [False, True])
def test_untracked_legacy_credential_cannot_link_or_upgrade(client, flow, use_bridge):
    user, _, _, _, _, _, _ = flow
    client.cookies.clear()
    token = security.create_access_token(str(user.id))
    cookie = "invite_token" if use_bridge else "user_session"
    client.cookies.set(cookie, token, domain="testserver.local")
    if use_bridge:
        response = client.get("/connect/oauth/complete", follow_redirects=False)
        assert response.status_code == 302
        assert "user_session" not in client.cookies
    else:
        page = client.get("/account/recover")
        assert page.status_code == 200
        assert 'action="/account/link"' not in page.text


@pytest.mark.parametrize("revoke", [False, True])
def test_oauth_second_factor_preserves_revocation(client, db_session, flow, revoke):
    import uuid

    import pyotp

    user = flow[0]
    secret = pyotp.random_base32()
    user.totp_enabled = True
    user.totp_secret_encrypted = secret
    db_session.commit()
    source_id = uuid.UUID(ordinary_oauth_login(client, flow))
    response = client.get("/connect/oauth/complete", follow_redirects=False)
    assert response.headers["location"].startswith("/connect/2fa")
    assert "user_session" not in client.cookies
    page = client.get(response.headers["location"])
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    if revoke:
        session_service.revoke_session(db_session, source_id)
        db_session.commit()
    response = client.post(
        "/connect/2fa",
        data={"csrf_token": csrf, "totp_code": pyotp.TOTP(secret).now()},
        follow_redirects=False,
    )
    assert response.status_code == 302
    if revoke:
        assert "user_session" not in client.cookies
    else:
        claims = security.decode_access_token(client.cookies.get("user_session"))
        assert claims["session_id"] == str(source_id)
