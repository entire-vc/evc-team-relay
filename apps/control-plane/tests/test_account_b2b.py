"""Contract coverage for the RU account invoice flow and billing proxy."""

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.clients.billing_client import BillingClient
from app.core import security
from app.core.config import get_settings
from app.db import models
from app.services import billing_service, session_service

B2B_PAGE = "/account/billing?tab=b2b"


@pytest.fixture
def ru_account(client, monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("BILLING_STUB_MODE", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def account_owner(db_session):
    user = models.User(email="b2b@example.com", password_hash="", is_active=True)
    db_session.add(user)
    db_session.commit()
    return user


@pytest.mark.parametrize("path", [B2B_PAGE, "/account/?tab=b2b"])
def test_invoice_link_survives_oauth(ru_account, client, db_session, account_owner, path):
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

    page = client.get(path, params={"tab": "b2b", "logged_out": "1"}, follow_redirects=False)
    assert page.status_code == 200
    assert "Счёт для юрлиц / ЭДО" in page.text
    assert "%252Faccount%252Fbilling%253Ftab%253Db2b" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert 'id="b2b-form"' not in page.text

    source, _ = session_service.create_session(db_session, account_owner.id)
    db_session.commit()
    client.cookies.set(
        "invite_token",
        security.create_access_token(str(account_owner.id), session_id=str(source.id)),
        domain="testserver.local",
    )
    callback = client.get(
        "/connect/oauth/complete", params={"next": B2B_PAGE}, follow_redirects=False
    )
    assert callback.status_code == 302
    assert callback.headers["location"] == B2B_PAGE
    assert client.cookies.get("user_session")
    both_paths = (B2B_PAGE, path)
    for landing_path in both_paths:
        landing = client.get(landing_path)
        assert 'id="b2b-form"' in landing.text
        assert 'aria-current="page"' in landing.text


def test_password_entry_preserves_b2b_destination(ru_account, client, db_session, account_owner):
    account_owner.password_hash = security.get_password_hash("test-account-password")
    db_session.commit()
    response = client.get("/connect", params={"next": "/account/?tab=b2b"})
    assert f'name="next" value="{B2B_PAGE}"' in response.text

    response = client.get(
        "/connect/oauth/complete", params={"next": B2B_PAGE}, follow_redirects=False
    )
    assert parse_qs(urlsplit(response.headers["location"]).query)["next"] == [B2B_PAGE]

    response = client.post(
        "/connect/login",
        data={
            "email": account_owner.email,
            "password": "test-account-password",
            "csrf_token": client.cookies["connect_csrf"],
            "next": B2B_PAGE,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["location"] == B2B_PAGE
    assert 'id="b2b-form"' in client.get(B2B_PAGE).text


def test_b2b_is_ru_only(client, monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay")
    get_settings.cache_clear()
    try:
        assert client.get(B2B_PAGE).status_code == 404
        assert "Счёт для юрлиц / ЭДО" not in client.get("/account/?tab=b2b").text
    finally:
        get_settings.cache_clear()


B2B_API = "/v1/b2b"
INVOICE_ID = "test-invoice"
INVOICE_PATH = f"{B2B_API}/invoices/{INVOICE_ID}"
VALID_BUYER = {
    "type": "company",
    "inn": "1234567894",
    "kpp": "123456789",
    "name": "Test organisation",
    "legal_address": "Test address",
    "email": "billing@example.com",
    "edo_operator": "Диадок",
}
VALID_INVOICE = {
    "product_slug": "prod_relay_ru_team",
    "plan_code": "price_relay_ru_team_month",
    "buyer": VALID_BUYER,
}
B2B_ENDPOINTS = [
    ("GET", f"{B2B_API}/counterparty?inn={VALID_BUYER['inn']}"),
    ("GET", f"{B2B_API}/invoices?limit=1&offset=2&status=issued"),
    ("POST", f"{B2B_API}/invoices"),
    ("GET", INVOICE_PATH),
    ("GET", f"{INVOICE_PATH}/pdf"),
    ("POST", f"{INVOICE_PATH}/resend-email"),
    ("POST", f"{INVOICE_PATH}/cancel"),
    ("GET", f"{INVOICE_PATH}/closing-doc/pdf"),
]


@pytest.fixture
def browser_login(ru_account, client, db_session, account_owner):
    account_owner.casdoor_id = "trusted-billing-user"
    db_session.commit()
    client.cookies.set(
        "user_session",
        security.create_access_token(str(account_owner.id)),
        domain="testserver.local",
    )
    client.get(B2B_PAGE)
    return {
        "X-CSRF-Token": client.cookies["connect_csrf"],
        "Idempotency-Key": "f03470df-93cd-453a-8d76-95975295758e",
        "X-Billing-User-Id": "browser-supplied-identity",
        "X-Service-Id": "browser-supplied-service",
    }


@pytest.fixture
def billing_http(monkeypatch):
    # mock: external boundary — Billing HTTP without bank or production credentials.
    upstream = BillingClient(
        "https://billing.test/api/v1", service_token="test-token", service_id="relay-ru"
    )
    monkeypatch.setattr(billing_service, "_billing_client", upstream)
    monkeypatch.setattr(upstream._client, "_mounts", {})

    def set_handler(handler):
        upstream._client._transport = httpx.MockTransport(handler)

    return set_handler


def test_b2b_gateway_forwards_all_contract_operations(browser_login, billing_http, client):
    calls = []

    def billing(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.headers["X-Billing-User-Id"] == "trusted-billing-user"
        assert request.headers["X-Service-Id"] == "relay-ru"
        path = request.url.path
        assert path.startswith(f"{B2B_API}/")
        if path.endswith("counterparty"):
            assert request.url.params["inn"] == VALID_BUYER["inn"]
            return httpx.Response(
                200,
                json={"lookup_available": False, "inn": VALID_BUYER["inn"], "type": "company"},
            )
        if path.endswith("resend-email"):
            return httpx.Response(204)
        if path.endswith("/pdf"):
            data = b"%PDF-1.7 closing" if "closing-doc" in path else b"%PDF-1.7 invoice"
            return httpx.Response(200, content=data, headers={"Content-Type": "application/pdf"})
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"invoice_id": INVOICE_ID, "status": "cancelled"})
        if path == f"{B2B_API}/invoices":
            if request.method == "POST":
                assert request.headers["Idempotency-Key"] == browser_login["Idempotency-Key"]
                assert json.loads(request.content) == VALID_INVOICE
                return httpx.Response(202, json={"invoice_id": INVOICE_ID, "status": "creating"})
            assert dict(request.url.params) == {"limit": "1", "offset": "2", "status": "issued"}
            return httpx.Response(200, json={"items": [], "limit": 1, "offset": 2})
        assert path == INVOICE_PATH
        return httpx.Response(200, json={"invoice_id": INVOICE_ID, "status": "issued"})

    billing_http(billing)
    responses = []
    for method, path in B2B_ENDPOINTS:
        response = client.request(
            method,
            path,
            headers=browser_login,
            json={**VALID_INVOICE, "amount_net_rub": 1} if path == f"{B2B_API}/invoices" else None,
        )
        assert response.headers["cache-control"] == "no-store"
        responses.append(response)

    lookup, listing, creation, detail, pdf, resend, cancel, closing = responses
    assert lookup.json() == {
        "lookup_available": False,
        "inn": VALID_BUYER["inn"],
        "type": "company",
    }
    assert listing.json() == {"items": [], "limit": 1, "offset": 2}
    assert creation.status_code == 202 and creation.json()["status"] == "creating"
    assert detail.json() == {"invoice_id": INVOICE_ID, "status": "issued"}
    assert pdf.content == b"%PDF-1.7 invoice"
    assert closing.content == b"%PDF-1.7 closing"
    for file in (pdf, closing):
        assert file.headers["content-type"] == "application/pdf"
        assert file.headers["content-disposition"].startswith("attachment; ")
    assert resend.status_code == 204 and not resend.content
    assert cancel.json()["status"] == "cancelled"
    assert len(calls) == len(B2B_ENDPOINTS)


def test_catalog_uses_live_rub_prices_for_supported_pairs(browser_login, billing_http, client):
    def billing(request):
        assert request.url.path == "/api/v1/products"
        assert dict(request.url.params) == {"service_id": "relay-ru"}
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "id": f"prod_relay_ru_{plan}",
                        "name": name,
                        "prices": [
                            {
                                "id": f"price_relay_ru_{plan}_{period}",
                                "amount": amount,
                                "currency": currency,
                            }
                            for period, amount, currency in prices
                        ],
                    }
                    for plan, name, prices in (
                        ("personal", "Личный", [("month", 29000, "RUB"), ("year", 279100, "RUB")]),
                        ("team", "Командный", [("month", 89000, "RUB"), ("year", 849000, "USD")]),
                        ("org", "Организация", [("year", 990000, "RUB")]),
                    )
                ]
            },
        )

    billing_http(billing)
    response = client.get(f"{B2B_API}/catalog", headers=browser_login)
    assert response.status_code == 200
    assert response.json()["plans"] == [
        {
            "product_slug": "prod_relay_ru_personal",
            "plan_code": "price_relay_ru_personal_year",
            "label": "Личный · год",
            "amount": 279100,
        },
        {
            "product_slug": "prod_relay_ru_team",
            "plan_code": "price_relay_ru_team_month",
            "label": "Командный · месяц",
            "amount": 89000,
        },
    ]


@pytest.mark.parametrize("method,path", B2B_ENDPOINTS)
def test_disabled_billing_profile_is_a_successful_availability_response(
    browser_login, billing_http, client, method, path
):
    calls = []

    def billing(request):
        calls.append(request)
        return httpx.Response(404, json={"detail": "B2B profile unavailable"})

    billing_http(billing)
    response = client.request(
        method,
        path,
        headers=browser_login,
        json=VALID_INVOICE if path == f"{B2B_API}/invoices" else None,
    )
    assert response.status_code == 200 and response.json() == {"available": False}
    assert len(calls) == 1


def test_missing_invoice_and_billing_outage_are_distinct(browser_login, billing_http, client):
    for upstream, expected in ((404, 404), (503, 502)):
        billing_http(lambda _: httpx.Response(upstream, json={"detail": "Invoice not found"}))
        response = client.get(INVOICE_PATH, headers=browser_login)
        assert response.status_code == expected
        assert "available" not in response.json()


def test_billing_validates_requests_before_forwarding(browser_login, billing_http, client):
    billing_http(lambda _: pytest.fail("Invalid request reached billing"))
    post_paths = [path for method, path in B2B_ENDPOINTS if method == "POST"]
    for path in post_paths:
        response = client.post(path, headers={**browser_login, "X-CSRF-Token": "invalid"})
        assert response.status_code == 403
    for invalid_key in (None, " ", "a" * 129):
        headers = dict(browser_login)
        del headers["Idempotency-Key"]
        if invalid_key is not None:
            headers["Idempotency-Key"] = invalid_key
        assert client.post(post_paths[0], headers=headers, json=VALID_INVOICE).status_code == 422
    for overrides in ({"inn": "1234567890"}, {"kpp": None}, {"type": "ip"}, {"email": "na"}):
        invoice = {**VALID_INVOICE, "buyer": {**VALID_BUYER, **overrides}}
        assert client.post(post_paths[0], headers=browser_login, json=invoice).status_code == 422
    for product, price in (
        ("prod_relay_ru_team", "price_relay_ru_personal_year"),
        ("prod_relay_ru_personal", "price_relay_ru_personal_month"),
    ):
        invoice = {**VALID_INVOICE, "product_slug": product, "plan_code": price}
        assert client.post(post_paths[0], headers=browser_login, json=invoice).status_code == 422
    for inn in ("1234567890", "123456789048", "1a34567894", "1234"):
        assert client.get(f"{B2B_API}/counterparty", params={"inn": inn}).status_code == 422
    assert client.get(f"{B2B_API}/invoices", params={"limit": 101}).status_code == 422


def test_billing_requires_a_session_and_ru_contour(ru_account, billing_http, client, monkeypatch):
    billing_http(lambda _: pytest.fail("Unauthorized request reached billing"))
    response = client.get(f"{B2B_API}/invoices", headers={"X-Billing-User-Id": "spoofed"})
    assert response.status_code == 401
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay")
    get_settings.cache_clear()
    assert client.get(f"{B2B_API}/invoices").status_code == 404
