"""Browser session isolation and parity with the plugin's billing API."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.clients.billing_client import BillingClient, BillingServiceError
from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import billing_service, oauth_service, session_service


@pytest.fixture(autouse=True)
def billing_config(monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("BILLING_STUB_MODE", "true")
    get_settings.cache_clear()
    billing_service._entitlements_cache.clear()
    yield
    get_settings.cache_clear()
    billing_service._entitlements_cache.clear()


def make_user(db_session, email="account@example.com"):
    user = models.User(email=email, password_hash="", is_active=True)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def account_session(client, db_session):
    user = make_user(db_session)
    client.cookies.set(
        "user_session", security.create_access_token(str(user.id)), domain="testserver.local"
    )
    page = client.get("/account/")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    return user, csrf


@pytest.fixture
def casdoor_provider(db_session):
    provider = models.OAuthProvider(
        name="casdoor",
        provider_type=models.OAuthProviderType.OIDC,
        issuer_url="https://identity.example.test",
        client_id="account-test",
        client_secret_encrypted="unused",
        enabled=True,
    )
    db_session.add(provider)
    db_session.commit()
    return provider


@pytest.mark.parametrize(
    "service_id,path,destination",
    [
        ("relay", "/account/", "/account/"),
        ("relay-ru", "/account/", "/account/"),
        ("relay-ru", "/account/billing?tab=b2b", "/account/billing?tab=b2b"),
        ("relay-ru", "/account/?tab=b2b", "/account/billing?tab=b2b"),
        ("relay", "/account/tokens", "/account/tokens"),
        ("relay", "/account/?next=/account/tokens", "/account/tokens"),
        ("relay", "/account/?next=//outside.example", "/account/"),
    ],
)
def test_account_redirects_directly_to_casdoor(
    client, monkeypatch, casdoor_provider, service_id, path, destination
):
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    get_settings.cache_clear()
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    start = urlsplit(response.headers["location"])
    assert not start.netloc
    assert start.path == "/v1/auth/oauth/casdoor/login"
    assert parse_qs(start.query)["next"] == [destination]

    authorization = client.get(response.headers["location"], follow_redirects=False)
    assert authorization.status_code == 302
    assert authorization.headers["cache-control"] == "no-store"
    assert authorization.headers["referrer-policy"] == "no-referrer"
    authorize_url = urlsplit(authorization.headers["location"])
    assert authorize_url.netloc == "identity.example.test"
    assert authorize_url.path == "/login/oauth/authorize"
    state = oauth_service.decode_state(parse_qs(authorize_url.query)["state"][0])
    assert urlsplit(state.return_url).path == "/connect/oauth/complete"
    assert parse_qs(urlsplit(state.return_url).query)["next"] == [destination]


@pytest.mark.parametrize(
    "destination",
    [
        "https://outside.example",
        "//outside.example",
        "///account/tokens",
        "/connect?code=X",
        "/account/../admin",
        "/account/tokens%5c..",
        "/account/\nadmin",
    ],
)
def test_account_oauth_start_rejects_unsafe_next(client, casdoor_provider, destination):
    response = client.get(
        "/v1/auth/oauth/casdoor/login", params={"next": destination}, follow_redirects=False
    )
    assert response.status_code == 302
    state = oauth_service.decode_state(
        parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    )
    assert parse_qs(urlsplit(state.return_url).query)["next"] == ["/account/"]


@pytest.mark.parametrize(
    "error",
    [
        "oauth_account_conflict",
        "oauth_sign_in_failed",
        "oauth_failed",
        "access_denied",
        "state_invalid",
    ],
)
def test_account_oauth_errors_stop_auto_redirect(client, casdoor_provider, error):
    response = client.get("/account/", params={"error": error}, follow_redirects=False)
    assert response.status_code == 200
    assert 'role="alert"' in response.text
    assert "/v1/auth/oauth/casdoor/authorize" in response.text


def test_account_alias_preserves_logged_out_guard(client, casdoor_provider):
    response = client.get("/account?logged_out=1", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/account/?logged_out=1"
    page = client.get(response.headers["location"], follow_redirects=False)
    assert page.status_code == 200
    assert "/v1/auth/oauth/casdoor/authorize" in page.text


@pytest.mark.parametrize("reason", ["password", "multiple", "invalid", "missing"])
def test_account_uses_manual_signin_when_casdoor_cannot_auto_start(
    client, db_session, monkeypatch, casdoor_provider, reason
):
    if reason == "password":
        monkeypatch.setenv("ACCOUNT_PASSWORD_LOGIN_ENABLED", "true")
        get_settings.cache_clear()
    elif reason == "multiple":
        db_session.add(
            models.OAuthProvider(
                name="other",
                provider_type=models.OAuthProviderType.OIDC,
                issuer_url="https://other.example.test",
                client_id="other-test",
                client_secret_encrypted="unused",
                enabled=True,
            )
        )
    elif reason == "invalid":
        casdoor_provider.issuer_url = ""
    else:
        casdoor_provider.enabled = False
    db_session.commit()

    response = client.get("/account/", follow_redirects=False)
    assert response.status_code == 200
    if reason in ("password", "multiple"):
        assert "/v1/auth/oauth/casdoor/authorize" in response.text
    else:
        assert 'role="status"' in response.text
        start = client.get("/v1/auth/oauth/casdoor/login", follow_redirects=False)
        assert start.status_code == 303
        assert start.headers["location"] == "/account/?error=oauth_sign_in_failed"


def test_checkout_is_disabled_and_csrf_protected(client, db_session):
    _, csrf = account_session(client, db_session)
    payload = {
        "product_id": "paid",
        "price_id": "monthly",
        "attempt_nonce": "attempt-nonce-123456",
        "csrf_token": "wrong",
    }
    assert client.post("/account/checkout", data=payload).status_code == 403
    payload["csrf_token"] = csrf
    response = client.post("/account/checkout", data=payload)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert 'data-checkout-enabled="false"' in client.get("/account/").text


@pytest.mark.parametrize("route", ["/v1/billing/checkout", "/account/checkout"])
@pytest.mark.parametrize(
    "flag,subject,product_id,price_id,prelive",
    [
        (None, "self", "prod_relay_ru_personal", "price_relay_ru_personal_month", False),
        ("false", "self", "prod_relay_ru_personal", "price_relay_ru_personal_month", False),
        ("true", "other", "prod_relay_ru_personal", "price_relay_ru_personal_month", False),
        ("true", "unset", "prod_relay_ru_personal", "price_relay_ru_personal_month", False),
        ("true", "self", "prod_relay_ru_personal", "price_relay_ru_personal_month", True),
        ("true", "self", "prod_relay_ru_personal", "price_relay_ru_personal_year", False),
        ("true", "self", "prod_relay_ru_team", "price_relay_ru_personal_month", False),
    ],
)
def test_tochka_prelive_checkout(
    client, db_session, monkeypatch, route, flag, subject, product_id, price_id, prelive
):
    user, csrf = account_session(client, db_session)
    user.casdoor_id = "00000000-0000-4000-8000-000000000001"
    user.email_verified = not prelive
    db_session.commit()
    other_cp_sub = "00000000-0000-4000-8000-000000000002"
    allowed_cp_sub = {"self": str(user.id), "other": other_cp_sub, "unset": ""}[subject]
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    monkeypatch.setenv("BILLING_TOCHKA_PRELIVE_ALLOWED_CP_SUB", allowed_cp_sub)
    if flag is None:
        monkeypatch.delenv("BILLING_TOCHKA_PRELIVE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BILLING_TOCHKA_PRELIVE_ENABLED", flag)
    get_settings.cache_clear()

    calls = []

    def billing_http(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/products":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "id": product_id,
                            "status": "active",
                            "service_id": "relay-ru",
                            "prices": [{"id": price_id, "amount": 29000, "currency": "RUB"}],
                        }
                    ]
                },
            )
        assert (request.method, request.url.path) == ("POST", "/api/v1/subscriptions")
        calls.append(json.loads(request.content))
        return httpx.Response(
            200, json={"id": "sub_fixture", "checkout_url": "https://payment.example.test/session"}
        )

    # mock: external boundary — capture the HTTP request sent by the real BillingClient.
    billing_client = BillingClient("https://billing.example.test/api/v1", service_id="relay-ru")
    billing_client._client._transport = httpx.MockTransport(billing_http)
    billing_client._client._mounts.clear()
    monkeypatch.setattr(billing_service, "_billing_client", billing_client)
    payload = {
        "product_id": product_id,
        "price_id": price_id,
        "option_id": "different-option" if prelive else "teamrelay-tochka-prelive",
        "cp_sub": other_cp_sub,
    }

    if route == "/account/checkout":
        response = client.post(
            route, data={**payload, "csrf_token": csrf, "attempt_nonce": "attempt-nonce-123456"}
        )
    else:
        token = security.create_access_token(str(user.id))
        response = client.post(route, json=payload, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200, response.text
    (sent,) = calls
    assert sent["user_id"] == user.casdoor_id
    assert sent["product_id"] == product_id
    assert sent["price_id"] == price_id
    if prelive:
        assert sent["option_id"] == "teamrelay-tochka-prelive"
        assert sent["cp_sub"] == str(user.id)
    else:
        assert {"option_id", "cp_sub"}.isdisjoint(sent)


@pytest.mark.parametrize(
    "plan,period,amount,route,verified,receipt_email,upstream_error",
    [
        ("personal", "month", 29000, "/account/checkout", True, None, None),
        ("personal", "year", 279000, "/account/checkout", True, None, None),
        ("team", "month", 89000, "/account/checkout", True, "buyer@example.com", None),
        ("team", "year", 849000, "/account/checkout", True, None, None),
        ("personal", "month", 29000, "/v1/billing/checkout", True, "buyer@example.com", None),
        ("personal", "month", 29000, "/account/checkout", False, " buyer@example.com ", None),
        ("team", "month", 89000, "/account/checkout", False, "buyer@example.com", None),
        ("personal", "month", 29000, "/account/checkout", False, None, None),
        ("team", "month", 89000, "/account/checkout", False, "   ", None),
        ("personal", "month", 29000, "/account/checkout", False, "not-an-email", "error"),
        ("team", "month", 89000, "/account/checkout", False, "not-an-email", "detail"),
        ("team", "month", 89000, "/account/checkout", False, "a" * 309 + "@example.com", None),
    ],
)
def test_ru_checkout_receipt_email(
    client,
    db_session,
    monkeypatch,
    plan,
    period,
    amount,
    route,
    verified,
    receipt_email,
    upstream_error,
):
    user, csrf = account_session(client, db_session)
    profile_email = user.email
    user.email_verified = verified
    db_session.commit()
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("BILLING_TOCHKA_PRELIVE_ENABLED", "false")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    monkeypatch.setenv("BILLING_RETURN_URL", "https://account.example.test/billing/callback")
    get_settings.cache_clear()

    product_id = f"prod_relay_ru_{plan}"
    price_id = f"price_relay_ru_{plan}_{period}"
    checkout_url = "https://payment.example.test/session"
    key = Ed25519PrivateKey.generate()
    calls = []

    def billing_http(request: httpx.Request) -> httpx.Response:
        jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            key.public_key(),
            algorithms=["EdDSA"],
            audience="evc-billing",
            issuer="relay-ru",
        )
        assert request.headers["X-Service-Id"] == "relay-ru"
        if request.method == "GET" and request.url.path == "/api/v1/products":
            assert request.url.params["service_id"] == "relay-ru"
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "id": product_id,
                            "status": "active",
                            "service_id": "relay-ru",
                            "prices": [{"id": price_id, "amount": amount, "currency": "RUB"}],
                        }
                    ]
                },
            )
        assert (request.method, request.url.path) == ("POST", "/api/v1/subscriptions")
        calls.append(json.loads(request.content))
        if upstream_error:
            error = {"error": {"code": "receipt_email_invalid", "message": "Test error"}}
            return httpx.Response(
                422, json={"detail": error} if upstream_error == "detail" else error
            )
        return httpx.Response(200, json={"id": "sub_fixture", "checkout_url": checkout_url})

    # mock: external boundary — Billing HTTP is intercepted before any payment call.
    billing_client = BillingClient(
        "https://billing.example.test/api/v1",
        service_id="relay-ru",
        signing_key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        signing_key_id="test-relay-ru",
    )
    billing_client._client._transport = httpx.MockTransport(billing_http)
    billing_client._client._mounts.clear()
    monkeypatch.setattr(billing_service, "_billing_client", billing_client)
    payload = {"product_id": product_id, "price_id": price_id}
    if receipt_email is not None:
        payload["receipt_email"] = receipt_email

    if route == "/account/checkout":
        response = client.post(
            route, data={**payload, "csrf_token": csrf, "attempt_nonce": "attempt-nonce-123456"}
        )
        return_url = "https://account.example.test/account/?checkout=returned"
    else:
        token = security.create_access_token(str(user.id))
        response = client.post(route, json=payload, headers={"Authorization": f"Bearer {token}"})
        return_url = "https://account.example.test/billing/callback"

    db_session.refresh(user)
    assert user.email == profile_email
    assert user.email_verified is verified

    entered_email = (receipt_email or "").strip()
    if len(entered_email) > 320:
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "receipt_email_invalid"
        assert calls == []
        return
    if not verified and not entered_email:
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "receipt_email_required"
        assert calls == []
        return

    if upstream_error:
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "receipt_email_invalid"
        assert "Test error" not in response.text
    else:
        assert response.status_code == 200, response.text
        assert response.json()["checkout_url"] == checkout_url
    (sent,) = calls
    assert sent["service_id"] == "relay-ru"
    assert sent["user_id"] == str(user.id)
    assert sent["product_id"] == product_id
    assert sent["price_id"] == price_id
    assert sent["return_url"] == return_url
    assert {"option_id", "cp_sub", "amount", "auto_renew", "payment_mode"}.isdisjoint(sent)
    assert sent["receipt_email"] == (
        entered_email if entered_email and route == "/account/checkout" else profile_email
    )


@pytest.mark.parametrize("verified", [False, True])
def test_ru_receipt_email_field(client, db_session, monkeypatch, verified):
    user, _ = account_session(client, db_session)
    user.email_verified = verified
    db_session.commit()
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    get_settings.cache_clear()

    page = client.get("/account/")
    (receipt_input,) = re.findall(r'<input[^>]+id="receipt-email"[^>]+>', page.text)
    assert f'value="{user.email if verified else ""}"' in receipt_input


@pytest.mark.parametrize("service,currency", [("relay", "USD"), ("relay-ru", "RUB")])
def test_checkout_uses_instance_catalog_server_return_and_retry_key(
    client, db_session, monkeypatch, service, currency
):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", service)
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    monkeypatch.setenv("BILLING_RETURN_URL", "https://plugin.example.test/billing/callback")
    get_settings.cache_clear()
    client.base_url = "https://testserver"
    user, csrf = account_session(client, db_session)
    user.email_verified = True
    db_session.commit()
    calls = []

    async def products(self):
        return {
            "products": [
                {
                    "id": "paid",
                    "status": "active",
                    "service_id": service,
                    "prices": [
                        {
                            "id": "monthly",
                            "amount": 900,
                            "currency": currency,
                            "billing_period": "month",
                        },
                        {
                            "id": "yearly",
                            "amount": 9000,
                            "currency": currency,
                            "billing_period": "year",
                        },
                    ],
                },
                {
                    "id": "foreign",
                    "status": "active",
                    "service_id": "other",
                    "prices": [{"id": "foreign-price", "amount": 900, "currency": "EUR"}],
                },
                {
                    "id": "inactive",
                    "status": "inactive",
                    "service_id": service,
                    "prices": [{"id": "inactive-price", "amount": 900, "currency": currency}],
                },
            ]
        }

    async def subscribe(self, payload):
        calls.append(payload.copy())
        return {"id": "sub_fixture", "checkout_url": "https://payment.example.test/session"}

    monkeypatch.setattr(BillingClient, "get_products", products)
    monkeypatch.setattr(BillingClient, "create_subscription", subscribe)
    payload = {
        "csrf_token": csrf,
        "attempt_nonce": "attempt-nonce-123456",
        "product_id": "paid",
        "price_id": "yearly",
        "return_url": "https://attacker.example.test",
        "user_id": "other",
        "amount": 1,
    }
    for _ in range(2):
        response = client.post(
            "/account/checkout",
            data=payload,
            headers={"host": "attacker.example.test", "x-forwarded-host": "attacker.example.test"},
        )
        assert response.status_code == 200
        assert response.json() == {"checkout_url": "https://payment.example.test/session"}
    assert calls[0] == calls[1]
    assert calls[0]["service_id"] == service
    assert calls[0]["user_id"] == str(user.id)
    assert calls[0]["price_id"] == "yearly"
    assert calls[0]["return_url"] == "https://account.example.test/account/?checkout=returned"
    assert len(calls[0]["idempotency_key"]) == 64
    assert "amount" not in calls[0]
    if service == "relay":
        assert "receipt_email" not in calls[0]

    # A new attempt_nonce (e.g. after ?checkout=returned or state change) yields a new key.
    new_attempt_payload = {**payload, "attempt_nonce": "attempt-nonce-654321"}
    response = client.post("/account/checkout", data=new_attempt_payload)
    assert response.status_code == 200
    assert len(calls) == 3
    assert calls[2]["idempotency_key"] != calls[0]["idempotency_key"]

    for bad_nonce in ["", "short", "bad nonce!"]:
        bad_payload = {**payload, "attempt_nonce": bad_nonce}
        assert client.post("/account/checkout", data=bad_payload).status_code == 422
    missing_nonce_payload = {k: v for k, v in payload.items() if k != "attempt_nonce"}
    assert client.post("/account/checkout", data=missing_nonce_payload).status_code == 422

    for product, price in [
        ("paid", "foreign-price"),
        ("foreign", "foreign-price"),
        ("inactive", "inactive-price"),
    ]:
        payload.update(product_id=product, price_id=price)
        assert client.post("/account/checkout", data=payload).status_code == 422
    assert len(calls) == 3

    async def invalid_url(self, payload):
        return {"checkout_url": invalid_checkout_url}

    monkeypatch.setattr(BillingClient, "create_subscription", invalid_url)
    payload.update(product_id="paid", price_id="monthly")
    for invalid_checkout_url in ["javascript:alert(1)", "https://[invalid", None]:
        assert client.post("/account/checkout", data=payload).status_code == 502

    async def timeout(self, payload):
        raise httpx.ReadTimeout("External payment timeout")

    monkeypatch.setattr(BillingClient, "create_subscription", timeout)
    assert client.post("/account/checkout", data=payload).status_code == 502


def test_history_is_scoped_bounded_and_omits_internal_details(client, db_session):
    user, _ = account_session(client, db_session)
    other = make_user(db_session, "other@example.test")
    for i in range(25):
        db_session.add(
            models.AuditLog(
                action=models.AuditAction.BILLING_SUBSCRIPTION_UPDATED,
                details={"user_id": str(user.id), "subscription_id": f"internal-{i}"},
            )
        )
    db_session.add(
        models.AuditLog(
            action=models.AuditAction.BILLING_PAYMENT_FAILED,
            details={"user_id": str(other.id), "subscription_id": "foreign-private-data"},
        )
    )
    db_session.add(
        models.AuditLog(
            action=models.AuditAction.USER_LOGIN,
            details={"user_id": str(user.id)},
        )
    )
    db_session.commit()
    response = client.get("/account/data")
    assert response.status_code == 200
    history = response.json()["history"]
    assert len(history) == 20
    assert all(row["action"] == "billing_subscription_updated" for row in history)
    assert all(set(row) == {"action", "at"} for row in history)
    assert "internal-" not in response.text and "foreign-private-data" not in response.text


def test_return_does_not_activate_from_browser_parameters(client, db_session):
    user, _ = account_session(client, db_session)
    billing_service._entitlements_cache[str(user.id)] = ({"plan": "stale"}, 0)
    page = client.get("/account/?checkout=returned&status=success&subscription_id=sub_forged")
    assert page.status_code == 200
    assert "Returned from payment." in page.text
    assert str(user.id) not in billing_service._entitlements_cache
    db_session.refresh(user)
    assert user.billing_subscription_id is None
    data = client.get("/account/data").json()
    assert data["billing"]["subscription"] is None
    assert data["history"] == []


def test_account_data_loads_for_stored_email_on_reserved_domain(client, db_session):
    user = make_user(db_session, "account@example.test")
    client.cookies.set("user_session", security.create_access_token(str(user.id)))

    response = client.get("/account/data")

    assert response.status_code == 200
    data = response.json()
    assert data["profile"] == {
        "id": str(user.id),
        "email": user.email,
        "is_active": True,
        "is_admin": False,
    }
    assert data["errors"] == {}
    assert data["billing"]["plan"]
    assert data["catalog"]["plans"]


def test_catalog_outage_preserves_current_plan(client, db_session, monkeypatch):
    """A failed external catalog must not substitute the development USD plans."""
    user = make_user(db_session)
    client.cookies.set("user_session", security.create_access_token(str(user.id)))
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    get_settings.cache_clear()

    async def entitlements(self, user_id):
        return {
            "plan": "Existing plan",
            "subscription": None,
            "entitlements": {"max_shares": {"limit": 7}},
        }

    async def products(self):
        raise BillingServiceError(status=503, code="unavailable", message="Catalog unavailable")

    monkeypatch.setattr(BillingClient, "get_entitlements", entitlements)
    monkeypatch.setattr(BillingClient, "get_products", products)
    response = client.get("/account/data")
    assert response.status_code == 200
    data = response.json()
    assert data["billing"]["plan"] == "Existing plan"
    assert data["billing"]["usage"]["shares"]["max"] == 7
    assert "catalog" not in data
    assert data["errors"] == {"catalog": {"status": 502}}


def test_billing_disabled_is_not_an_empty_catalog(client, db_session, monkeypatch):
    user = make_user(db_session)
    client.cookies.set("user_session", security.create_access_token(str(user.id)))
    monkeypatch.setenv("BILLING_ENABLED", "false")
    get_settings.cache_clear()
    data = client.get("/account/data").json()
    assert data["profile"]["email"] == user.email
    assert data["errors"] == {"billing": {"status": 404}, "catalog": {"status": 404}}
    assert "billing" not in data and "catalog" not in data


@pytest.mark.parametrize(
    "service_id,lang,title,signin,recovery_label,link_label",
    [
        (
            "relay",
            "en",
            "Your account",
            "Sign in with Entire",
            "Restore sign-in",
            "Add Casdoor sign-in",
        ),
        (
            "relay-ru",
            "ru",
            "Личный кабинет",
            "Войти через Prototypes",
            "Восстановить вход",
            "Добавить вход через Prototypes",
        ),
    ],
)
def test_account_signin_uses_instance_provider(
    client,
    db_session,
    monkeypatch,
    casdoor_provider,
    service_id,
    lang,
    title,
    signin,
    recovery_label,
    link_label,
):
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    get_settings.cache_clear()
    page = client.get("/account/?logged_out=1", follow_redirects=False)
    assert page.status_code == 200
    assert f'lang="{lang}"' in page.text and title in page.text
    assert recovery_label not in page.text
    assert "/account/recover" not in page.text
    assert f">{signin}</a>" in page.text
    if lang == "ru":
        assert "Casdoor" not in page.text
    assert page.text.count("/v1/auth/oauth/casdoor/authorize") == 1
    assert "%252Faccount%252F" in page.text  # nested, encoded OAuth return path
    assert "user_code" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert client.get("/account/data").status_code == 401

    recovery = client.get("/account/recover?result=required", follow_redirects=False)
    assert recovery.status_code == 404

    user, _ = account_session(client, db_session)
    account = client.get("/account/", follow_redirects=False)
    assert account.status_code == 200
    assert user.email in account.text
    assert 'href="/account/tokens"' in account.text
    assert link_label not in account.text
    assert "/account/recover" not in account.text
    assert "/account/link" not in account.text
    assert client.get("/account/recover", follow_redirects=False).status_code == 404


def test_oauth_browser_bridge_returns_to_account_without_creating_key(client, db_session):
    user = make_user(db_session)
    session, _ = session_service.create_session(db_session, user.id)
    token = security.create_access_token(str(user.id), session_id=str(session.id))
    db_session.commit()
    client.cookies.set("invite_token", token, domain="testserver.local")
    response = client.get("/connect/oauth/complete?next=/account/", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/account/"
    assert client.cookies.get("user_session")
    assert not client.cookies.get("invite_token")
    page = client.get("/account/")
    assert user.email in page.text
    assert "account.js" in page.text
    assert client.cookies.get("user_session") not in page.text
    assert db_session.query(models.ShareAgentKey).count() == 0


@pytest.mark.parametrize("service_id", ["relay", "relay-ru"])
@pytest.mark.parametrize("is_admin", [False, True])
def test_browser_profile_and_billing_match_plugin_and_count_only_own_shares(
    client, db_session, monkeypatch, service_id, is_admin
):
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    get_settings.cache_clear()
    user = make_user(db_session)
    user.is_admin = is_admin
    other = make_user(db_session, "other@example.com")
    for owner in [user, other, other]:
        db_session.add(
            models.Share(
                kind=models.ShareKind.FOLDER,
                path="/notes",
                owner_user_id=owner.id,
                visibility=models.ShareVisibility.PRIVATE,
            )
        )
    db_session.commit()
    token = security.create_access_token(str(user.id))
    client.cookies.set("user_session", token, domain="testserver.local")
    browser = client.get("/account/data")
    assert browser.status_code == 200
    data = browser.json()
    plugin = client.get("/v1/billing/plan", headers={"Authorization": f"Bearer {token}"})
    assert plugin.status_code == 200
    assert data["billing"] == plugin.json()
    assert data["billing"]["usage"]["shares"]["current"] == 1
    assert data["catalog"] == client.get("/v1/billing/plans").json()
    plugin_profile = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert plugin_profile.status_code == 200
    assert data["profile"] == plugin_profile.json()
    assert data["profile"] == {
        "id": str(user.id),
        "email": user.email,
        "is_active": True,
        "is_admin": is_admin,
    }
    assert data["errors"] == {}
    assert browser.headers["cache-control"] == "no-store"


def test_expired_cookie_does_not_expose_account_data(client, db_session):
    user = make_user(db_session)
    client.cookies.set(
        "user_session",
        security.create_access_token(str(user.id)),
        domain="testserver.local",
        path="/",
    )
    fresh_response = client.get("/account/data")
    assert fresh_response.status_code == 200
    profile = fresh_response.json()["profile"]
    assert profile["id"] == str(user.id)
    assert profile["email"] == user.email

    client.cookies.set(
        "user_session",
        security.create_access_token(str(user.id), expires_minutes=-1),
        domain="testserver.local",
        path="/",
    )
    response = client.get("/account/data")
    assert response.status_code == 401
    assert str(user.id) not in response.text
    assert user.email not in response.text
    page = client.get("/account/")
    assert "Sign in with your existing account" in page.text
    assert user.email not in page.text


def test_logout_checks_csrf_and_clears_browser_session(client, db_session, casdoor_provider):
    user = make_user(db_session)
    client.cookies.set(
        "user_session", security.create_access_token(str(user.id)), domain="testserver.local"
    )
    page = client.get("/account/")
    assert client.post("/account/logout", data={"csrf_token": "invalid"}).status_code == 403
    assert client.get("/account/data").status_code == 200
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    response = client.post("/account/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/account/?logged_out=1"
    signed_out = client.get(response.headers["location"], follow_redirects=False)
    assert signed_out.status_code == 200
    assert "/v1/auth/oauth/casdoor/authorize" in signed_out.text
    assert not client.cookies.get("user_session")
    assert client.get("/account/data").status_code == 401


@pytest.mark.parametrize(
    "destination",
    [
        "https://outside.example/account/",
        "//outside.example/account/",
        "/account/admin",
        "/account/../admin-ui",
    ],
)
def test_oauth_account_return_rejects_unknown_paths(client, db_session, destination):
    user = make_user(db_session)
    session, _ = session_service.create_session(db_session, user.id)
    token = security.create_access_token(str(user.id), session_id=str(session.id))
    db_session.commit()
    client.cookies.set("invite_token", token, domain="testserver.local")
    response = client.get(
        "/connect/oauth/complete", params={"next": destination}, follow_redirects=False
    )
    assert response.headers["location"] == "/connect"


def test_checkout_passes_through_409_subscription_exists(client, db_session, monkeypatch):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay")
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    get_settings.cache_clear()
    client.base_url = "https://testserver"
    _, csrf = account_session(client, db_session)

    async def products(self):
        return {
            "products": [
                {
                    "id": "paid",
                    "status": "active",
                    "service_id": "relay",
                    "prices": [{"id": "monthly", "amount": 900, "currency": "USD"}],
                }
            ]
        }

    async def subscribe_conflict(self, payload):
        raise BillingServiceError("subscription_exists", "Active subscription already exists", 409)

    monkeypatch.setattr(BillingClient, "get_products", products)
    monkeypatch.setattr(BillingClient, "create_subscription", subscribe_conflict)
    response = client.post(
        "/account/checkout",
        data={
            "csrf_token": csrf,
            "attempt_nonce": "attempt-nonce-123456",
            "product_id": "paid",
            "price_id": "monthly",
        },
    )
    assert response.status_code == 409
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "Active subscription already exists"}


def test_account_cancel_auth_csrf_4xx_and_success(client, db_session, monkeypatch):
    assert client.post("/account/cancel", data={"csrf_token": "anything"}).status_code == 401

    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    get_settings.cache_clear()
    user, csrf = account_session(client, db_session)
    user.billing_subscription_id = "sub_active_123"
    db_session.commit()

    assert client.post("/account/cancel", data={"csrf_token": "wrong"}).status_code == 403

    async def entitlements_none(self, user_id):
        return {"plan": "Pro", "subscription": {"id": "sub_active_123"}, "entitlements": {}}

    async def cancel_409(self, subscription_id):
        raise BillingServiceError("already_canceled", "Subscription already canceled", 409)

    monkeypatch.setattr(BillingClient, "get_entitlements", entitlements_none)
    monkeypatch.setattr(BillingClient, "cancel_subscription", cancel_409)
    conflict = client.post("/account/cancel", data={"csrf_token": csrf})
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "Subscription already canceled"}

    canceled_ids = []

    async def cancel_ok(self, subscription_id):
        canceled_ids.append(subscription_id)
        return {"status": "canceled", "cancel_at_period_end": True}

    monkeypatch.setattr(BillingClient, "cancel_subscription", cancel_ok)
    billing_service._entitlements_cache[str(user.id)] = ({"plan": "Pro"}, 9999999999)
    ok = client.post("/account/cancel", data={"csrf_token": csrf})
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"
    assert ok.json() == {"status": "canceled", "cancel_at_period_end": True}
    assert canceled_ids == ["sub_active_123"]
    assert str(user.id) not in billing_service._entitlements_cache


@pytest.mark.parametrize(
    "service_id,flag,price_id,currency,consent,mode,expected",
    [
        ("relay-ru", True, "price_relay_ru_personal_month", "RUB", "true", "card", True),
        ("relay-ru", True, "price_relay_ru_personal_year", "RUB", "true", "card", True),
        ("relay-ru", True, "price_relay_ru_team_month", "RUB", "true", "card", True),
        ("relay-ru", True, "price_relay_ru_team_year", "RUB", "true", "card", True),
        ("relay-ru", True, "price_relay_ru_personal_month", "RUB", "true", "sbp", False),
        ("relay-ru", True, "price_relay_ru_personal_month", "RUB", None, "card", False),
        ("relay-ru", True, "price_relay_ru_personal_month", "RUB", "yes", "card", False),
        ("relay-ru", True, "price_relay_ru_personal_month", "RUB", "true", None, False),
        ("relay-ru", False, "price_relay_ru_personal_month", "RUB", "true", "card", False),
        ("relay-ru", True, "price_other", "RUB", "true", "card", False),
        ("relay-ru", True, "price_relay_ru_personal_month", "USD", "true", "card", False),
        ("relay", True, "price_relay_ru_personal_month", "USD", "true", "card", False),
    ],
)
def test_account_checkout_forwards_only_ru_card_consent(
    client, db_session, monkeypatch, service_id, flag, price_id, currency, consent, mode, expected
):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("BILLING_WEB_RU_AUTO_RENEW_ENABLED", str(flag).lower())
    monkeypatch.setenv("BILLING_TOCHKA_PRELIVE_ENABLED", "false")
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    get_settings.cache_clear()
    client.base_url = "https://testserver"
    user, csrf = account_session(client, db_session)
    calls = []

    def billing_http(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Service-Id"] == service_id
        if request.method == "GET":
            assert request.url.path == "/api/v1/products"
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "id": "paid",
                            "status": "active",
                            "service_id": service_id,
                            "prices": [{"id": price_id, "amount": 29000, "currency": currency}],
                        }
                    ]
                },
            )
        assert (request.method, request.url.path) == ("POST", "/api/v1/subscriptions")
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"checkout_url": "https://payment.example.test/session"})

    # mock: external Billing HTTP boundary.
    billing_client = BillingClient("https://billing.example.test/api/v1", service_id=service_id)
    billing_client._client._transport = httpx.MockTransport(billing_http)
    billing_client._client._mounts.clear()
    monkeypatch.setattr(billing_service, "_billing_client", billing_client)
    base = {
        "csrf_token": csrf,
        "attempt_nonce": "attempt-nonce-123456",
        "product_id": "paid",
        "price_id": price_id,
        "receipt_email": "receipt@example.test",
    }
    consent_fields = {
        key: value
        for key, value in (("auto_renew", consent), ("payment_mode", mode))
        if value is not None
    }
    for fields in (base, {**base, **consent_fields}, {**base, **consent_fields}):
        response = client.post("/account/checkout", data=fields)
        assert response.status_code == 200, response.text

    ordinary, sent, retry = calls
    assert sent == retry
    assert sent["user_id"] == str(user.id)
    assert sent["service_id"] == service_id
    assert sent["price_id"] == price_id
    assert {"auto_renew", "payment_mode"}.isdisjoint(ordinary)
    if expected:
        assert sent["auto_renew"] is True
        assert sent["payment_mode"] == "card"
        assert sent["idempotency_key"] != ordinary["idempotency_key"]
    else:
        assert sent == ordinary


def test_ru_account_cancel_keeps_paid_term_and_refreshes_renewal_status(
    client, db_session, monkeypatch
):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    monkeypatch.setenv("BILLING_WEB_RU_AUTO_RENEW_ENABLED", "false")
    get_settings.cache_clear()
    user, csrf = account_session(client, db_session)
    user.billing_subscription_id = "sub_previous_checkout"
    db_session.commit()
    billing_identity = str(user.id)
    subscription = {
        "id": "sub_paid",
        "status": "active",
        "price_id": "price_relay_ru_personal_month",
        "current_period_end": "2099-01-31T12:00:00Z",
        "auto_renew": True,
        "cancel_at_period_end": False,
    }
    calls = []
    detail_reads = []
    details_available = True
    has_subscription = True

    def billing_http(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Service-Id"] == "relay-ru"
        if request.method == "GET" and request.url.path == "/api/v1/products":
            return httpx.Response(200, json={"products": []})
        if request.method == "GET" and request.url.path == "/api/v1/subscriptions/sub_paid":
            detail_reads.append(request.url.path)
            if not details_available:
                return httpx.Response(503)
            return httpx.Response(200, json={**subscription, "internal": "details-only"})
        if request.method == "GET":
            assert request.url.path == f"/api/v1/entitlements/{billing_identity}/relay-ru"
            return httpx.Response(
                200,
                json={
                    "plan": "Personal",
                    "subscription": (
                        {key: value for key, value in subscription.items() if key != "auto_renew"}
                        if has_subscription
                        else None
                    ),
                    "entitlements": {"max_shares": 10},
                },
            )
        assert request.method == "POST"
        assert request.url.path == "/api/v1/subscriptions/sub_paid/cancel"
        assert request.url.params["immediate"] == "false"
        calls.append(request.url.path)
        subscription.update(auto_renew=False, cancel_at_period_end=True)
        return httpx.Response(200, json=subscription)

    # mock: external Billing HTTP boundary; no payment or ledger writes.
    billing_client = BillingClient("https://billing.example.test/api/v1", service_id="relay-ru")
    billing_client._client._transport = httpx.MockTransport(billing_http)
    billing_client._client._mounts.clear()
    monkeypatch.setattr(billing_service, "_billing_client", billing_client)

    response = client.get("/account/data")
    assert response.status_code == 200
    before = response.json()["billing"]
    assert before["subscription"]["auto_renew"] is True
    assert "internal" not in before["subscription"]

    canceled = client.post("/account/cancel", data={"csrf_token": csrf})
    assert canceled.status_code == 200, canceled.text
    assert len(calls) == 1
    response = client.get("/account/data")
    assert response.status_code == 200
    after = response.json()["billing"]
    assert after["subscription"] == {
        **before["subscription"],
        "auto_renew": False,
        "cancel_at_period_end": True,
    }
    assert after["plan"] == before["plan"] == "Personal"
    assert after["usage"]["shares"]["max"] == before["usage"]["shares"]["max"] == 10
    assert len(detail_reads) == 2

    details_available = False
    response = client.get("/account/data")
    assert response.status_code == 200
    degraded = response.json()["billing"]
    assert "auto_renew" not in degraded["subscription"]
    assert degraded["subscription"]["current_period_end"] == "2099-01-31T12:00:00Z"
    assert degraded["subscription"]["cancel_at_period_end"] is True

    has_subscription = False
    billing_service.invalidate_cache(billing_identity)
    response = client.post("/account/cancel", data={"csrf_token": csrf})
    assert response.status_code == 400
    assert response.json() == {"detail": "No active subscription found"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "service_id,checkout_flag,expect_legal,expect_disclaimer",
    [
        ("relay", "true", True, True),
        ("relay", "false", True, False),
        ("relay-ru", "true", False, False),
        ("relay-ru", "false", False, False),
    ],
)
def test_account_page_legal_links_and_disclaimer(
    client, db_session, monkeypatch, service_id, checkout_flag, expect_legal, expect_disclaimer
):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", checkout_flag)
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    get_settings.cache_clear()
    account_session(client, db_session)
    page = client.get("/account/")
    assert page.status_code == 200
    assert f'data-checkout-enabled="{checkout_flag}"' in page.text
    assert ("https://entire.vc/legal/terms/" in page.text) is expect_legal
    assert ("https://entire.vc/legal/privacy/" in page.text) is expect_legal
    assert ("One-time payment per selected billing period" in page.text) is expect_disclaimer
    assert "cancel-subscription" in page.text
    assert "cancel-status" in page.text
    assert "/account/portal" not in page.text


@pytest.mark.parametrize(
    "service_id,settings_override,expected",
    [
        ("relay-ru", {}, False),
        ("relay-ru", {"BILLING_WEB_RU_AUTO_RENEW_ENABLED": "true"}, True),
        ("relay", {"BILLING_WEB_RU_AUTO_RENEW_ENABLED": "true"}, False),
        (
            "relay-ru",
            {"BILLING_WEB_RU_AUTO_RENEW_ENABLED": "true", "BILLING_WEB_CHECKOUT_ENABLED": "false"},
            False,
        ),
        (
            "relay-ru",
            {"BILLING_WEB_RU_AUTO_RENEW_ENABLED": "true", "BILLING_TOCHKA_PRELIVE_ENABLED": "true"},
            False,
        ),
    ],
)
def test_account_page_offers_renewal_only_on_enabled_ru_checkout(
    client, db_session, monkeypatch, service_id, settings_override, expected
):
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    monkeypatch.setenv("BILLING_WEB_CHECKOUT_ENABLED", "true")
    monkeypatch.setenv("BILLING_TOCHKA_PRELIVE_ENABLED", "false")
    monkeypatch.delenv("BILLING_WEB_RU_AUTO_RENEW_ENABLED", raising=False)
    monkeypatch.setenv("CONTROL_PLANE_PUBLIC_URL", "https://account.example.test")
    for key, value in settings_override.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    account_session(client, db_session)
    page = client.get("/account/")
    assert page.status_code == 200
    prices = re.search(r'data-auto-renew-price-ids="([^"]+)"', page.text)
    assert bool(prices) is expected
    if prices:
        assert set(prices.group(1).split()) == {
            "price_relay_ru_personal_month",
            "price_relay_ru_personal_year",
            "price_relay_ru_team_month",
            "price_relay_ru_team_year",
        }


@pytest.mark.parametrize(
    "with_receipt_field,ru,renewal_enabled",
    [(False, False, False), (True, False, False), (True, True, False), (True, True, True)],
)
def test_account_js_cancel_and_checkout_visibility_and_nonce(
    with_receipt_field, ru, renewal_enabled
):
    root = Path(__file__).resolve().parents[1]
    js_path = root / "app" / "static" / "js" / "account.js"

    node_bin = shutil.which("node")
    assert node_bin, "Node.js runtime is required for account.js DOM tests"

    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const jsCode = fs.readFileSync(process.argv[1], "utf8");
const withReceiptField = process.argv[2] === "True";
const ru = process.argv[3] === "True";
const renewalEnabled = process.argv[4] === "True";
function el(tag = "div") {
  const listeners = {};
  return {
    tagName: tag.toUpperCase(), textContent: "", className: "", type: "",
    value: "month", checked: false, disabled: false, hidden: false, children: [], listeners,
    dataset: {}, attributes: {},
    classList: { add() {} },
    get childElementCount() { return this.children.length; },
    querySelectorAll: () => [],
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    setAttribute(k, v) { this.attributes[k] = v; },
    focus() { this.focused = true; },
  };
}
const strings = {
  unknown: "Unavailable", unlimited: "Unlimited", month: "month", year: "year",
  active: "Active", trialing: "Trial", canceled: "Canceled", cancelled: "Canceled",
  expired_status: "Expired", free: "No subscription", loading: "Loading...",
  unavailable: "Could not load data.", empty: "No plans.", expired: "Expired",
  signin: "Sign in", checkout: "Continue to payment", history_empty: "No events",
  period_end: "Current period ends", max_shares: "Shares", max_members_per_share: "Members",
  max_web_published: "Published", max_storage_bytes: "Storage", shares: "Shares",
  web_published: "Published", storage: "Storage",
  cancels_at_period_end: "Cancels at period end",
  paid_until: "Paid through",
  auto_renew_consent: "Enable card renewal",
  auto_renew_on: "Automatic renewal enabled",
  auto_renew_off: "Automatic renewal disabled",
  auto_renew_unknown: "Renewal status unavailable",
  cancel_scheduled: "Subscription will be canceled at the end of the billing period.",
  subscription_exists: "You already have an active subscription.",
  receipt_email_required: "Enter an email address for your receipt.",
  receipt_email_invalid: "Enter a valid email address for your receipt.",
};
const ids = {
  "account-strings": { textContent: JSON.stringify(strings) },
  "plans": el("div"), "period": el("select"), "current-plan": el("p"),
  "subscription-status": el("p"), "period-end": el("p"), "cancel-status": el("p"),
  "cancel-subscription": el("button"), "usage": el("div"), "history": el("ul"),
  "account-message": el("p"), "refresh": el("button"),
  "account-main": el("main"), "history-search": el("input"),
  "history-filter": el("label"), "history-recent": el("tbody"),
};
ids["cancel-status"].hidden = true;
ids["cancel-subscription"].hidden = true;
if (withReceiptField) {
  ids["receipt-field"] = el("div");
  ids["receipt-email"] = el("input");
  ids["receipt-email"].value = "";
  ids["receipt-email"].validity = { valid: false };
  ids["receipt-error"] = el("p");
}
let billingResp = { plan: "Free", subscription: null, usage: {} };
const catalogResp = {
  plans: [{
    id: "pro", name: "Pro", service_id: ru ? "relay-ru" : "relay", status: "active",
    prices: [{
      id: "p_m", amount: 900, currency: ru ? "RUB" : "USD", billing_period: "month",
    }],
    entitlements: {},
  }],
};
const paidThrough = "2099-01-31T12:00:00Z";
let checkoutStatus = 200;
let checkoutBody = { checkout_url: "https://pay.test/1" };
const fetchCalls = [];
let nonceSeq = 0;
const ctx = vm.createContext({
  document: {
    documentElement: { lang: ru ? "ru" : "en" },
    body: { dataset: { checkoutEnabled: "true", autoRenewPriceIds: renewalEnabled ? "p_m" : "" } },
    getElementById: id => ids[id],
    createElement: tag => el(tag),
    querySelector: sel => sel === ".email" ? el("p") : { value: "csrf-123" },
    querySelectorAll: () => [],
  },
  window: { addEventListener: () => {}, location: { hash: "", assign: () => {} } },
  crypto: { randomUUID: () => `nonce-000000000000-${++nonceSeq}` },
  URLSearchParams,
  Intl,
  fetch: async (url, opts) => {
    const body = opts?.body ? Object.fromEntries(opts.body.entries()) : null;
    fetchCalls.push({ url, body });
    if (url === "/account/data") {
      return {
        ok: true, status: 200,
        json: async () => ({
          billing: billingResp, catalog: catalogResp, history: [], errors: {},
        }),
      };
    }
    if (url === "/account/checkout") {
      return {
        ok: checkoutStatus === 200, status: checkoutStatus,
        json: async () => checkoutBody,
      };
    }
    if (url === "/account/cancel") {
      billingResp = {
        plan: "Pro", subscription: {
          status: "active", cancel_at_period_end: true, auto_renew: false,
          current_period_end: paidThrough,
        }, usage: {},
      };
      return { ok: true, status: 200, json: async () => ({ status: "canceled" }) };
    }
  },
});
vm.runInContext(jsCode, ctx);
setTimeout(async () => {
  const buttons = () => ids.plans.children[0].children.filter(
    c => c.className && c.className.includes("checkout-button")
  );
  // Free: checkout visible, cancel hidden
  assert.strictEqual(buttons().length, 1);
  assert.strictEqual(ids["cancel-subscription"].hidden, true);
  const consent = ids.plans.children[0].children.find(c => c.className === "auto-renew-consent");
  assert.strictEqual(Boolean(consent), renewalEnabled);
  if (consent) {
    assert.strictEqual(consent.tagName, "LABEL");
    assert.strictEqual(consent.children[0].type, "checkbox");
    assert.strictEqual(consent.children[0].checked, false);
    assert.strictEqual(consent.children[1].textContent, strings.auto_renew_consent);
  }
  if (withReceiptField) {
    const email = ids["receipt-email"];
    assert.strictEqual(ids["receipt-field"].hidden, false);
    await buttons()[0].listeners.click[0]();
    assert.strictEqual(ids["receipt-error"].textContent, strings.receipt_email_required);
    assert.strictEqual(email.focused, true);
    email.value = "invalid";
    await buttons()[0].listeners.click[0]();
    assert.strictEqual(ids["receipt-error"].textContent, strings.receipt_email_invalid);
    assert.strictEqual(fetchCalls.filter(c => c.url === "/account/checkout").length, 0);
    email.listeners.input[0]();
    assert.strictEqual(ids["receipt-error"].textContent, "");
    email.value = "buyer@example.com";
    email.validity.valid = true;
  }
  // Double-click / retry reuses attempt_nonce
  checkoutStatus = 502;
  await buttons()[0].listeners.click[0]();
  await buttons()[0].listeners.click[0]();
  const checkouts = fetchCalls.filter(c => c.url === "/account/checkout");
  assert.strictEqual(checkouts[0].body.attempt_nonce, checkouts[1].body.attempt_nonce);
  assert.strictEqual(checkouts[0].body.auto_renew, undefined);
  assert.strictEqual(checkouts[0].body.payment_mode, undefined);
  if (consent) {
    consent.children[0].checked = true;
    await buttons()[0].listeners.click[0]();
    const body = fetchCalls.filter(c => c.url === "/account/checkout").at(-1).body;
    assert.strictEqual(body.auto_renew, "true");
    assert.strictEqual(body.payment_mode, "card");
  }
  assert.strictEqual(
    checkouts[0].body.receipt_email, withReceiptField ? "buyer@example.com" : undefined
  );
  assert.strictEqual(ids["account-message"].textContent, strings.unavailable);
  checkoutStatus = 422;
  checkoutBody = { code: "receipt_email_invalid" };
  await buttons()[0].listeners.click[0]();
  assert.strictEqual(
    ids[withReceiptField ? "receipt-error" : "account-message"].textContent,
    strings.receipt_email_invalid
  );
  // Trialing + cancel_at_period_end=false: checkout hidden, cancel visible
  billingResp = {
    plan: "Pro", subscription: { status: "trialing", cancel_at_period_end: false }, usage: {},
  };
  await ids.refresh.listeners.click[0]();
  assert.strictEqual(buttons().length, 0);
  if (withReceiptField) assert.strictEqual(ids["receipt-field"].hidden, true);
  assert.strictEqual(ids["cancel-subscription"].hidden, false);
  if (ru) {
    billingResp = {
      plan: "Pro", subscription: {
        status: "active", auto_renew: false, cancel_at_period_end: false,
        current_period_end: paidThrough,
      }, usage: {},
    };
    await ids.refresh.listeners.click[0]();
    assert.strictEqual(ids["cancel-subscription"].hidden, true);
    assert.strictEqual(ids["cancel-status"].textContent, strings.auto_renew_off);
  }
  billingResp = {
    plan: "Pro", subscription: {
      status: "active", auto_renew: true, cancel_at_period_end: false,
      current_period_end: paidThrough,
    }, usage: {},
  };
  await ids.refresh.listeners.click[0]();
  assert.strictEqual(buttons().length, 0);
  assert.strictEqual(ids["cancel-subscription"].hidden, false);
  const periodEnd = ids["period-end"].textContent;
  assert.ok(periodEnd.startsWith(ru ? strings.paid_until : strings.period_end));
  if (ru) {
    assert.strictEqual(ids["cancel-status"].hidden, false);
    assert.strictEqual(ids["cancel-status"].textContent, strings.auto_renew_on);
  }
  // Cancel click -> reloads with cancel_at_period_end=true -> cancel hidden, status visible
  await ids["cancel-subscription"].listeners.click[0]();
  assert.strictEqual(ids["cancel-subscription"].hidden, true);
  assert.strictEqual(ids["cancel-status"].hidden, false);
  assert.strictEqual(
    ids["cancel-status"].textContent, ru ? strings.auto_renew_off : strings.cancels_at_period_end
  );
  assert.strictEqual(ids["period-end"].textContent, periodEnd);
  assert.strictEqual(buttons().length, 0);
  // Cancelled: checkout visible, cancel hidden
  billingResp = {
    plan: "Pro", subscription: { status: "cancelled", cancel_at_period_end: false }, usage: {},
  };
  await ids.refresh.listeners.click[0]();
  assert.strictEqual(buttons().length, 1);
  assert.strictEqual(ids["cancel-subscription"].hidden, true);
}, 50);
"""
    proc = subprocess.run(
        [
            node_bin,
            "-e",
            script,
            str(js_path),
            str(with_receipt_field),
            str(ru),
            str(renewal_enabled),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"JS/DOM check failed: {proc.stderr}"
