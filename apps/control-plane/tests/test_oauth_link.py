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
            if stub.get("token_error"):
                return httpx.Response(
                    400, json={"error": "invalid_grant", "error_description": "private detail"}
                )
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
                    **stub.get("userinfo_claims", {}),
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
    assert client.get("/account/").status_code == 200
    csrf = client.cookies.get("connect_csrf")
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
    assert finish(client, state).headers["location"] == "/account/?result=linked"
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
    assert client.get("/account/?logged_out=1", follow_redirects=False).status_code == 200
    csrf = client.cookies.get("connect_csrf")
    response = client.post(
        "/account/link", data={"provider_name": provider.name, "csrf_token": csrf}
    )
    assert response.status_code == 401
    assert db_session.query(models.OAuthLinkAttempt).count() == 0


def account_oauth_state(client, destination="/account/"):
    page = client.get(destination, follow_redirects=False)
    assert page.status_code == 303
    authorization = client.get(page.headers["location"], follow_redirects=False)
    assert authorization.status_code == 302
    return parse_qs(urlsplit(authorization.headers["location"]).query)["state"][0]


@pytest.mark.parametrize("destination", ["/account/", "/account/billing?tab=b2b"])
def test_account_oauth_callback_returns_to_destination(client, flow, monkeypatch, destination):
    user, _, old, *_, stub = flow
    client.cookies.clear()
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    get_settings.cache_clear()
    stub.update(sub=old.provider_user_id, email=user.email)

    state = account_oauth_state(client, destination)
    callback = finish(client, state)
    assert callback.status_code == 302, callback.text
    bridge = client.get(callback.headers["location"], follow_redirects=False)
    assert bridge.status_code == 302
    assert bridge.headers["location"] == destination
    assert "user_session" in client.cookies
    page = client.get(destination, follow_redirects=False)
    assert page.status_code == 200
    assert user.email in page.text


def test_cancelled_b2b_oauth_preserves_destination_for_manual_retry(client, flow, monkeypatch):
    client.cookies.clear()
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    get_settings.cache_clear()
    destination = "/account/billing?tab=b2b"
    state = account_oauth_state(client, destination)
    callback = client.get(
        "/v1/auth/oauth/casdoor/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    location = urlsplit(callback.headers["location"])
    assert location.path == "/account/"
    assert parse_qs(location.query) == {"error": ["oauth_sign_in_failed"], "next": [destination]}
    page = client.get(callback.headers["location"], follow_redirects=False)
    assert page.status_code == 200
    assert 'role="alert"' in page.text
    assert "%252Faccount%252Fbilling%253Ftab%253Db2b" in page.text


@pytest.mark.parametrize(
    "link_by_email,verified,reason",
    [("false", True, "email_linking_disabled"), ("true", False, "email_not_verified")],
)
@pytest.mark.parametrize(
    "billing_service_id,lang,support,copy",
    [
        ("relay-ru", "ru", "to@teamrelay.ru", "Учётная запись с этим email уже существует"),
        ("relay", "en", "support@entire.vc", "An account with this email already exists"),
    ],
)
def test_email_collision_stays_denied_in_account_browser(
    client,
    db_session,
    flow,
    monkeypatch,
    link_by_email,
    verified,
    reason,
    billing_service_id,
    lang,
    support,
    copy,
):
    user, provider, old, share, log, token, stub = flow
    client.cookies.clear()
    monkeypatch.setenv("BILLING_SERVICE_ID", billing_service_id)
    monkeypatch.setenv("OAUTH_LINK_EXISTING_BY_EMAIL", link_by_email)
    monkeypatch.setenv("OAUTH_STATE_SECRET", "test-account-callback-secret")
    get_settings.cache_clear()
    # mock: external boundary — the IdP claims the SAME email as the CP user.
    stub["claims"].update(email=user.email, email_verified=verified)
    stub["email"] = user.email
    result = finish(client, account_oauth_state(client))
    assert result.status_code == 303, result.text
    assert result.headers["location"] == "/account/?error=oauth_account_conflict"
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["referrer-policy"] == "no-referrer"
    assert "invite_token" not in client.cookies
    assert "user_session" not in client.cookies

    page = client.get(result.headers["location"])
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "no-store"
    assert f'<html lang="{lang}">' in page.text
    assert 'role="alert"' in page.text
    assert copy in page.text
    assert f'href="mailto:{support}"' in page.text
    assert "sign in using your original method" not in page.text.lower()
    assert db_session.query(models.UserOAuthAccount).filter_by(user_id=user.id).count() == 1
    denied = db_session.scalar(
        select(models.AuditLog).where(
            models.AuditLog.action == models.AuditAction.OAUTH_ACCOUNT_LINK_DENIED
        )
    )
    assert denied.details["reason"] == reason


@pytest.mark.parametrize("failure", ["cancelled", "invalid_grant", "provider_missing"])
def test_account_oauth_expected_failures_redirect(client, db_session, flow, failure):
    _, provider, *_, stub = flow
    client.cookies.clear()
    state = account_oauth_state(client)
    if failure == "cancelled":
        result = client.get(
            "/v1/auth/oauth/casdoor/callback",
            params={
                "state": state,
                "error": "access_denied",
                "error_description": "private detail",
            },
            follow_redirects=False,
        )
        assert not stub["calls"]
    else:
        if failure == "invalid_grant":
            stub["token_error"] = True
        else:
            provider.enabled = False
            db_session.commit()
        result = finish(client, state)

    assert result.status_code == 303, result.text
    assert result.headers["location"] == "/account/?error=oauth_sign_in_failed"
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["referrer-policy"] == "no-referrer"
    page = client.get(result.headers["location"])
    assert "Could not sign in. Please try again." in page.text
    assert "private detail" not in page.text


def test_account_ignores_unknown_oauth_error(client):
    result = client.get("/account/", params={"error": "<script>private detail</script>"})
    assert result.status_code == 200
    assert 'role="alert"' not in result.text
    assert "private detail" not in result.text


def test_tampered_account_state_does_not_redirect(client, flow, monkeypatch):
    client.cookies.clear()
    monkeypatch.setenv("OAUTH_STATE_SECRET", "test-account-callback-secret")
    get_settings.cache_clear()
    state = account_oauth_state(client)

    response = finish(client, state + "a")

    assert response.status_code == 400
    assert "location" not in response.headers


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
        assert client.get("/account/").status_code == 200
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
    user, provider, _, _, _, _, _ = flow
    client.cookies.clear()
    token = security.create_access_token(str(user.id))
    cookie = "invite_token" if use_bridge else "user_session"
    client.cookies.set(cookie, token, domain="testserver.local")
    if use_bridge:
        response = client.get("/connect/oauth/complete", follow_redirects=False)
        assert response.status_code == 302
        assert "user_session" not in client.cookies
    else:
        assert client.get("/account/").status_code == 200
        response = client.post(
            "/account/link",
            data={"csrf_token": client.cookies.get("connect_csrf"), "provider_name": provider.name},
        )
        assert response.status_code == 401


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


@pytest.mark.parametrize(
    "locale,copy",
    [
        (
            "relay-ru",
            "Вы вошли под служебной учётной записью админки Casdoor. "
            "Откройте личный кабинет в отдельном окне или профиле браузера без админки "
            "Casdoor и войдите клиентской учётной записью.",
        ),
        (
            "relay",
            "You are signed in with a Casdoor admin account. "
            "Open the account portal in a separate browser window or profile "
            "without the Casdoor admin session.",
        ),
    ],
    ids=["ru", "en"],
)
def test_oidc_owner_denied_before_email_lookup(client, db_session, flow, monkeypatch, locale, copy):
    user, *_, stub = flow
    client.cookies.clear()
    monkeypatch.setenv("BILLING_SERVICE_ID", locale)
    monkeypatch.setenv("OIDC_ALLOWED_OWNER", "prototypes_clients")
    monkeypatch.setenv("ACCOUNT_PASSWORD_LOGIN_ENABLED", "false")
    get_settings.cache_clear()
    stub["email"] = user.email
    stub["claims"]["owner"] = "built-in"
    stub["userinfo_claims"] = {"owner": "prototypes_clients"}

    result = finish(client, account_oauth_state(client))

    assert result.status_code == 303
    assert result.headers["location"] == "/account/?error=oauth_owner_not_allowed"
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["referrer-policy"] == "no-referrer"
    assert "invite_token" not in client.cookies
    assert "user_session" not in client.cookies
    denied = db_session.scalar(
        select(models.AuditLog).where(
            models.AuditLog.action == models.AuditAction.OAUTH_ACCOUNT_LINK_DENIED
        )
    )
    assert denied.details == {
        "provider": "casdoor",
        "reason": "owner_not_allowed",
        "owner": "built-in",
    }
    assert denied.actor_user_id is None and denied.target_user_id is None
    assert db_session.query(models.User).filter_by(email=user.email).count() == 1
    assert db_session.query(models.UserOAuthAccount).count() == 1

    page = client.get(result.headers["location"], follow_redirects=False)
    assert page.status_code == 200
    assert 'role="alert"' in page.text
    assert copy in page.text


def authorize_oauth_client(client, return_url=None):
    params = {"redirect_uri": "http://testserver/v1/auth/oauth/casdoor/callback"}
    if return_url:
        params["return_url"] = return_url
    result = client.get(
        "/v1/auth/oauth/casdoor/authorize", params=params, headers={"Accept": "application/json"}
    )
    assert result.status_code == 200
    return result.json()["state"]


@pytest.mark.parametrize(
    "allowlist,token_owner,userinfo_owner,proof,allowed",
    [
        ("other, prototypes_clients", "prototypes_clients", "built-in", "valid", True),
        ("prototypes_clients", None, "prototypes_clients", "valid", True),
        ("prototypes_clients", None, "prototypes_clients", "absent", True),
        ("prototypes_clients", "built-in", "prototypes_clients", "valid", False),
        ("prototypes_clients", None, None, "valid", False),
        ("prototypes_clients", "other", None, "valid", False),
        ("prototypes_clients", "prototypes_clients", "prototypes_clients", "mismatch", False),
        ("prototypes_clients", "prototypes_clients", "prototypes_clients", "invalid", False),
        ("", "built-in", None, "valid", True),
        ("", None, None, "valid", True),
    ],
)
def test_oidc_owner_for_json_callback(
    client, db_session, flow, monkeypatch, allowlist, token_owner, userinfo_owner, proof, allowed
):
    *_, stub = flow
    client.cookies.clear()
    monkeypatch.setenv("OIDC_ALLOWED_OWNER", allowlist)
    get_settings.cache_clear()
    if token_owner is not None:
        stub["claims"]["owner"] = token_owner
    if userinfo_owner is not None:
        stub["userinfo_claims"] = {"owner": userinfo_owner}
    if proof == "absent":
        stub["id_token"] = False
    elif proof == "mismatch":
        stub["claims"]["sub"] = "different-subject"
    elif proof == "invalid":
        stub["claims"]["aud"] = "different-client"

    user_count = db_session.query(models.User).count()
    result = finish(client, authorize_oauth_client(client))

    if allowed:
        assert result.status_code == 200, result.text
        assert result.json()["user_email"] == "new-untrusted@example.test"
    else:
        assert result.status_code == 403, result.text
        assert result.json()["error"]["code"] == "oauth_owner_not_allowed"
        assert result.json()["error"]["message"]
    assert db_session.query(models.User).count() == user_count + int(allowed)
    assert db_session.query(models.UserOAuthAccount).count() == (2 if allowed else 1)


@pytest.mark.parametrize(
    "return_url",
    [
        "http://testserver/connect/oauth/complete?next=%2Fconnect%3Fcode%3DABCD-EFGH",
        "http://testserver/admin-ui/login/oauth/complete",
    ],
    ids=["device", "admin"],
)
def test_oidc_owner_denied_for_device_and_admin_oauth(client, flow, monkeypatch, return_url):
    user, _, old, *_, stub = flow
    client.cookies.clear()
    monkeypatch.setenv("OIDC_ALLOWED_OWNER", "prototypes_clients")
    get_settings.cache_clear()
    stub.update(sub=old.provider_user_id, email=user.email)
    stub["claims"]["owner"] = "built-in"

    result = finish(client, authorize_oauth_client(client, return_url))

    assert result.status_code == 403
    assert result.json()["error"]["code"] == "oauth_owner_not_allowed"
    assert "invite_token" not in client.cookies
    assert "user_session" not in client.cookies


def test_oidc_owner_denied_before_explicit_link(client, db_session, flow, monkeypatch):
    *_, stub = flow
    monkeypatch.setenv("OIDC_ALLOWED_OWNER", "prototypes_clients")
    get_settings.cache_clear()
    stub["claims"]["owner"] = "built-in"

    result = finish(client, begin(client, stub))

    assert result.status_code == 303
    assert result.headers["location"] == "/account/?result=failed"
    assert db_session.query(models.UserOAuthAccount).count() == 1
