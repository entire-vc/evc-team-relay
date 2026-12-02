"""Browser session isolation and parity with the plugin's billing API."""

import re

import httpx
import pytest

from app.clients.billing_client import BillingClient, BillingServiceError
from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import billing_service, session_service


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


def test_checkout_is_disabled_and_csrf_protected(client, db_session):
    _, csrf = account_session(client, db_session)
    payload = {"product_id": "paid", "price_id": "monthly", "csrf_token": "wrong"}
    assert client.post("/account/checkout", data=payload).status_code == 403
    payload["csrf_token"] = csrf
    response = client.post("/account/checkout", data=payload)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert 'data-checkout-enabled="false"' in client.get("/account/").text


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
    for product, price in [
        ("paid", "foreign-price"),
        ("foreign", "foreign-price"),
        ("inactive", "inactive-price"),
    ]:
        payload.update(product_id=product, price_id=price)
        assert client.post("/account/checkout", data=payload).status_code == 422
    assert len(calls) == 2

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
    "service_id,lang,title",
    [
        ("relay", "en", "Your account"),
        ("relay-ru", "ru", "Личный кабинет"),
    ],
)
def test_account_signin_uses_instance_provider(
    client, db_session, monkeypatch, service_id, lang, title
):
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    get_settings.cache_clear()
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
    page = client.get("/account/")
    assert page.status_code == 200
    assert f'lang="{lang}"' in page.text and title in page.text
    assert "/v1/auth/oauth/casdoor/authorize" in page.text
    assert "%252Faccount%252F" in page.text  # nested, encoded OAuth return path
    assert "user_code" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert client.get("/account/data").status_code == 401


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
        "user_session", security.create_access_token(str(user.id), expires_minutes=-1)
    )
    response = client.get("/account/data")
    assert response.status_code == 401
    assert user.email not in response.text
    page = client.get("/account/")
    assert "Sign in with your existing account" in page.text
    assert user.email not in page.text


def test_logout_checks_csrf_and_clears_browser_session(client, db_session):
    user = make_user(db_session)
    client.cookies.set(
        "user_session", security.create_access_token(str(user.id)), domain="testserver.local"
    )
    page = client.get("/account/")
    assert client.post("/account/logout", data={"csrf_token": "invalid"}).status_code == 403
    assert client.get("/account/data").status_code == 200
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    response = client.post("/account/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/account/"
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
