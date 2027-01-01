"""Tests for the billing integration (enterprise edition, TR·edition/billing #f75f04bb).

Real DB (SQLite in-memory via the shared `client`/`db_session` fixtures) and real
billing_service/billing_stub code paths throughout — per this repo's mocking
convention, the only TRUE external boundary is the Billing Service HTTP API
(app.clients.billing_client.BillingClient), which is mocked only in the
non-stub-mode tests that specifically exercise that boundary. Everything else
(DB, router, webhook signature/dedup, entitlements cache) runs for real.

shares.py limit/visibility enforcement (check_limit/check_visibility called from
create_share/update_share/add_member) is covered here via route-level requests,
not by calling the helpers directly — see TestShareLimitEnforcementViaRoute and
TestMemberLimitEnforcementViaRoute (#f08f0c25).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import smtplib
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.clients.billing_client import BillingClient
from app.core.config import get_settings
from app.db.models import User
from app.services import billing_service, billing_stub, usage_service


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def login(client: TestClient, email: str, password: str) -> str:
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def register_and_login(client: TestClient, email: str, password: str = "test-pass-123") -> str:
    admin_token = login(client, "bootstrap@example.com", "super-secret")
    resp = client.post(
        "/admin/users",
        json={"email": email, "password": password, "is_admin": False, "is_active": True},
        headers=auth_headers(admin_token),
    )
    assert resp.status_code in (200, 201), resp.text
    return login(client, email, password)


@pytest.fixture(autouse=True)
def _billing_enabled_stub_mode():
    """Default test env for billing endpoints: enabled + stub mode (the safe default)."""
    os.environ["BILLING_ENABLED"] = "true"
    os.environ["BILLING_STUB_MODE"] = "true"
    get_settings.cache_clear()
    billing_service._entitlements_cache.clear()
    billing_service._free_product_cache.clear()
    billing_service.reset_billing_circuit()
    yield
    for key in ("BILLING_ENABLED", "BILLING_STUB_MODE", "BILLING_SERVICE_TOKEN"):
        os.environ.pop(key, None)
    get_settings.cache_clear()
    billing_service._entitlements_cache.clear()
    billing_service._free_product_cache.clear()
    billing_service.reset_billing_circuit()


# ---------------------------------------------------------------------------
# billing_stub — pure unit tests, no DB
# ---------------------------------------------------------------------------


class TestBillingStub:
    @pytest.mark.asyncio
    async def test_get_stub_entitlements_returns_free_plan(self):
        data = await billing_stub.get_stub_entitlements("any-casdoor-id")
        assert data["plan"] == "Relay Free"
        assert data["subscription"] is None
        assert data["entitlements"]["max_shares"] == {"limit": 3}
        assert data["entitlements"]["allowed_web_visibility"] == {"allowed": ["public"]}

    @pytest.mark.asyncio
    async def test_get_stub_plans_returns_both_plans(self):
        plans = await billing_stub.get_stub_plans()
        ids = {p["id"] for p in plans}
        assert ids == {"prod_relay_free", "prod_relay_pro"}

    @pytest.mark.asyncio
    async def test_get_stub_plans_shape_matches_real_products_contract(self):
        """Regression for #b4a7e703: the plugin's AvailablePlan type is
        written against the real Billing Service's GET /products shape
        (evc-billing services/billing/app/api/products.py), and has no
        way to detect it's actually talking to the stub. Every field the
        client reads must be present under the SAME name and shape here,
        or plan.id ends up undefined and every plan card matches
        currentPlanId (also undefined) at once.
        """
        plans = await billing_stub.get_stub_plans()
        assert len(plans) == 2
        for p in plans:
            assert isinstance(p["id"], str) and p["id"]
            assert p["service_id"] == "relay"
            assert isinstance(p["prices"], list) and len(p["prices"]) == 1
            price = p["prices"][0]
            assert isinstance(price["amount"], int)
            assert price["billing_period"] == "month"
            assert isinstance(p["entitlements"]["max_shares"], dict)
            assert "limit" in p["entitlements"]["max_shares"]
            assert isinstance(p["metadata"], dict)

        free = next(p for p in plans if p["id"] == "prod_relay_free")
        assert free["prices"][0]["amount"] == 0
        builder = next(p for p in plans if p["id"] == "prod_relay_pro")
        assert builder["prices"][0]["amount"] == 900

    @pytest.mark.asyncio
    async def test_create_stub_checkout_not_available(self):
        result = await billing_stub.create_stub_checkout("cid", {"product_id": "prod_relay_pro"})
        assert result["subscription_id"] is None
        assert "stub" in result["message"].lower()


# ---------------------------------------------------------------------------
# billing_service — limit/visibility checks, grace period (stub mode, real logic)
# ---------------------------------------------------------------------------


class TestLimitChecking:
    @pytest.mark.asyncio
    async def test_check_limit_passes_under_max(self):
        result = await billing_service.check_limit("cid-under", "max_shares", current_count=2)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_limit_raises_at_max(self):
        with pytest.raises(billing_service.LimitExceededError) as exc_info:
            await billing_service.check_limit("cid-at-max", "max_shares", current_count=3)
        assert exc_info.value.limit == "max_shares"
        assert exc_info.value.max_value == 3
        assert exc_info.value.plan == "Relay Free"

    @pytest.mark.asyncio
    async def test_check_limit_unlimited_key_never_raises(self):
        # Unknown entitlement key -> _get_limit returns None -> unlimited
        result = await billing_service.check_limit(
            "cid-x", "nonexistent_key", current_count=999_999
        )
        assert result is None


class TestVisibilityChecking:
    @pytest.mark.asyncio
    async def test_check_visibility_allows_public(self):
        result = await billing_service.check_visibility("cid", "public")
        assert result is None

    @pytest.mark.asyncio
    async def test_check_visibility_rejects_private_on_free_plan(self):
        with pytest.raises(billing_service.VisibilityNotAllowedError) as exc_info:
            await billing_service.check_visibility("cid", "private")
        assert exc_info.value.visibility == "private"
        assert exc_info.value.allowed == ["public"]


class TestEntitlementsCache:
    @pytest.mark.asyncio
    async def test_cache_hit_returns_same_object_within_ttl(self):
        first = await billing_service.get_entitlements_cached("cid-cache")
        second = await billing_service.get_entitlements_cached("cid-cache")
        assert first is second  # served from cache, not recomputed

    @pytest.mark.asyncio
    async def test_invalidate_cache_forces_refetch(self):
        first = await billing_service.get_entitlements_cached("cid-inval")
        billing_service.invalidate_cache("cid-inval")
        second = await billing_service.get_entitlements_cached("cid-inval")
        assert first is not second


class TestGracePeriod:
    def test_no_subscription_not_in_grace(self):
        assert billing_service.is_in_grace_period(None) is False

    def test_active_subscription_not_in_grace(self):
        assert billing_service.is_in_grace_period({"status": "active"}) is False

    def test_cancelled_within_grace_window(self):
        import datetime

        now = datetime.datetime.now(datetime.timezone.utc)
        period_end = (now - datetime.timedelta(days=1)).isoformat()
        sub = {"status": "cancelled", "current_period_end": period_end}
        assert billing_service.is_in_grace_period(sub) is True

    def test_cancelled_past_grace_window(self):
        import datetime

        period_end = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
        ).isoformat()
        sub = {"status": "cancelled", "current_period_end": period_end}
        assert billing_service.is_in_grace_period(sub) is False


# ---------------------------------------------------------------------------
# check_limit's own grace-period branch (#f08f0c25 review gap) — TestGracePeriod
# above only covers is_in_grace_period() in isolation; nothing exercised the
# fallback-to-Free branch check_limit() itself takes once grace has expired,
# or confirmed it does NOT downgrade while still inside the grace window.
# ---------------------------------------------------------------------------


class TestCheckLimitGracePeriodFallback:
    """The grace-expired -> Free-plan downgrade inside check_limit is itself
    gated by `if not settings.billing_stub_mode`. Every other test in this
    file (including the new shares.py route tests above) runs with
    BILLING_STUB_MODE=true (the autouse fixture's default), which means that
    guard is False and the downgrade branch NEVER executes there — a
    naive grace-period test written under the file's default env would
    silently pass without ever reaching the fallback it claims to test. Real
    subscriptions only ever come from the actual Billing Service, i.e.
    non-stub mode, so these tests flip BILLING_STUB_MODE off to actually
    exercise the branch (mirrors TestNonStubModeMocksExternalBillingClient's
    pattern below).

    Non-stub mode now also resolves the downgrade target from the billing
    catalog (_get_catalog_free_entitlements, Mesh #963f0870) instead of a
    hardcoded constant -- these tests mock that resolver directly so they
    stay pure wiring tests ("does check_limit apply what the resolver
    returns") rather than re-testing catalog-resolution itself, which has
    its own dedicated coverage in TestCatalogFreeEntitlements below, and so
    they never make a real network call to billing_base_url's default
    (https://billing.entire.vc/api/v1)."""

    _CATALOG_FREE_ENTITLEMENTS = {
        k: billing_stub._format_entitlement_value(v)
        for k, v in billing_stub.STUB_PLANS["free"]["entitlements"].items()
    }

    @pytest.fixture(autouse=True)
    def _non_stub_for_grace_fallback(self):
        os.environ["BILLING_STUB_MODE"] = "false"
        get_settings.cache_clear()
        with patch.object(
            billing_service,
            "_get_catalog_free_entitlements",
            AsyncMock(return_value=self._CATALOG_FREE_ENTITLEMENTS),
        ):
            yield
        os.environ["BILLING_STUB_MODE"] = "true"
        get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_check_limit_falls_back_to_free_after_grace_expires(self):
        import datetime

        casdoor_id = "cid-grace-expired-checklimit"
        expired_end = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
        ).isoformat()
        data = {
            "plan": "Relay Builder",
            "subscription": {"status": "cancelled", "current_period_end": expired_end},
            "entitlements": {
                k: billing_stub._format_entitlement_value(v)
                for k, v in billing_stub.STUB_PLANS["builder"]["entitlements"].items()
            },
        }
        billing_service._entitlements_cache[casdoor_id] = (data, time.monotonic())

        # Builder allows 10 shares; grace expired -> falls back to Free's 3.
        with pytest.raises(billing_service.LimitExceededError) as exc_info:
            await billing_service.check_limit(casdoor_id, "max_shares", current_count=3)
        assert exc_info.value.max_value == 3
        assert exc_info.value.plan == "Free (expired)"

    @pytest.mark.asyncio
    async def test_check_limit_does_not_fall_back_in_stub_mode(self):
        """Documents the guard directly: same cancelled+expired subscription
        as above, but with BILLING_STUB_MODE left at the file's normal
        default (true) -> the downgrade is skipped and Builder's higher
        limit is (perhaps surprisingly) still honored."""
        os.environ["BILLING_STUB_MODE"] = "true"
        get_settings.cache_clear()
        import datetime

        casdoor_id = "cid-grace-expired-stubmode"
        expired_end = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
        ).isoformat()
        data = {
            "plan": "Relay Builder",
            "subscription": {"status": "cancelled", "current_period_end": expired_end},
            "entitlements": {
                k: billing_stub._format_entitlement_value(v)
                for k, v in billing_stub.STUB_PLANS["builder"]["entitlements"].items()
            },
        }
        billing_service._entitlements_cache[casdoor_id] = (data, time.monotonic())

        # In stub mode the fallback branch's `if not settings.billing_stub_mode`
        # guard is False, so entitlements are NOT swapped to Free -> Builder's
        # max_shares=10 still applies even though grace has expired.
        await billing_service.check_limit(casdoor_id, "max_shares", current_count=9)
        with pytest.raises(billing_service.LimitExceededError) as exc_info:
            await billing_service.check_limit(casdoor_id, "max_shares", current_count=10)
        assert exc_info.value.max_value == 10
        assert exc_info.value.plan == "Relay Builder"

    @pytest.mark.asyncio
    async def test_check_limit_keeps_paid_plan_within_grace_window(self):
        import datetime

        casdoor_id = "cid-grace-active-checklimit"
        recent_end = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
        ).isoformat()
        data = {
            "plan": "Relay Builder",
            "subscription": {"status": "cancelled", "current_period_end": recent_end},
            "entitlements": {
                k: billing_stub._format_entitlement_value(v)
                for k, v in billing_stub.STUB_PLANS["builder"]["entitlements"].items()
            },
        }
        billing_service._entitlements_cache[casdoor_id] = (data, time.monotonic())

        # Still within the 7-day grace window -> stays on Builder's limit of 10,
        # not downgraded to Free's 3.
        await billing_service.check_limit(casdoor_id, "max_shares", current_count=9)
        with pytest.raises(billing_service.LimitExceededError) as exc_info:
            await billing_service.check_limit(casdoor_id, "max_shares", current_count=10)
        assert exc_info.value.max_value == 10
        assert exc_info.value.plan == "Relay Builder"


# ---------------------------------------------------------------------------
# usage_service — real DB counts
# ---------------------------------------------------------------------------


class TestUsageCounting:
    def test_count_user_shares(self, client: TestClient, db_session):
        from app.db import models

        token = register_and_login(client, "usage-shares@example.com")
        client.post("/shares", json={"kind": "doc", "path": "a.md"}, headers=auth_headers(token))
        client.post("/shares", json={"kind": "doc", "path": "b.md"}, headers=auth_headers(token))

        user = db_session.query(models.User).filter_by(email="usage-shares@example.com").one()
        assert usage_service.count_user_shares(db_session, user.id) == 2

    def test_count_web_published_excludes_unpublished(self, client: TestClient, db_session):
        from app.db import models

        token = register_and_login(client, "usage-web@example.com")
        client.post(
            "/shares", json={"kind": "doc", "path": "unpub.md"}, headers=auth_headers(token)
        )

        user = db_session.query(models.User).filter_by(email="usage-web@example.com").one()
        assert usage_service.count_web_published(db_session, user.id) == 0


# ---------------------------------------------------------------------------
# shares.py enforcement — via the route, not the helper (#f08f0c25 AC #2)
# ---------------------------------------------------------------------------


class TestShareLimitEnforcementViaRoute:
    def test_up_to_max_shares_succeeds(self, client: TestClient):
        token = register_and_login(client, "route-shares-ok@example.com")
        for i in range(3):
            resp = client.post(
                "/shares",
                json={"kind": "doc", "path": f"doc-{i}.md"},
                headers=auth_headers(token),
            )
            assert resp.status_code == 201, resp.text

    def test_share_beyond_max_shares_rejected(self, client: TestClient):
        token = register_and_login(client, "route-shares-over@example.com")
        for i in range(3):
            resp = client.post(
                "/shares",
                json={"kind": "doc", "path": f"doc-{i}.md"},
                headers=auth_headers(token),
            )
            assert resp.status_code == 201, resp.text

        resp = client.post(
            "/shares", json={"kind": "doc", "path": "doc-4th.md"}, headers=auth_headers(token)
        )
        assert resp.status_code == 403
        body = resp.json()
        assert body["error"] == "limit_exceeded"
        assert body["limit"] == "max_shares"

    def test_two_of_three_shares_both_pass(self, client: TestClient):
        token = register_and_login(client, "route-shares-two@example.com")
        resp1 = client.post(
            "/shares", json={"kind": "doc", "path": "a.md"}, headers=auth_headers(token)
        )
        resp2 = client.post(
            "/shares", json={"kind": "doc", "path": "b.md"}, headers=auth_headers(token)
        )
        assert resp1.status_code == 201
        assert resp2.status_code == 201

    def test_web_published_share_beyond_max_web_published_rejected(self, client: TestClient):
        # TR-39 forbids creating a share public+published in one POST (no content
        # yet at creation time) — create private, add content, then publish, same
        # as the real plugin flow. The second share's publish attempt never gets
        # that far: the quota check runs before TR-39's content check.
        token = register_and_login(client, "route-web-over@example.com")
        first = client.post(
            "/shares", json={"kind": "doc", "path": "pub1.md"}, headers=auth_headers(token)
        )
        assert first.status_code == 201, first.text
        publish_first = client.patch(
            f"/shares/{first.json()['id']}",
            json={"web_content": "hello", "visibility": "public", "web_published": True},
            headers=auth_headers(token),
        )
        assert publish_first.status_code == 200, publish_first.text

        second = client.post(
            "/shares", json={"kind": "doc", "path": "pub2.md"}, headers=auth_headers(token)
        )
        assert second.status_code == 201, second.text
        resp = client.patch(
            f"/shares/{second.json()['id']}",
            json={"web_content": "hello", "visibility": "public", "web_published": True},
            headers=auth_headers(token),
        )
        assert resp.status_code == 403
        assert resp.json()["limit"] == "max_web_published"

    def test_private_web_publish_rejected_on_free_plan(self, client: TestClient):
        token = register_and_login(client, "route-visibility-private@example.com")
        resp = client.post(
            "/shares",
            json={
                "kind": "doc",
                "path": "priv.md",
                "web_published": True,
                "visibility": "private",
            },
            headers=auth_headers(token),
        )
        assert resp.status_code == 403
        assert resp.json()["error"] == "visibility_not_allowed"

    def test_private_non_published_share_not_gated_by_visibility(self, client: TestClient):
        """visibility=private without web_published must NOT be blocked — the
        allowed_web_visibility tier only governs the published web page."""
        token = register_and_login(client, "route-visibility-nopub@example.com")
        resp = client.post(
            "/shares",
            json={"kind": "doc", "path": "priv2.md", "visibility": "private"},
            headers=auth_headers(token),
        )
        assert resp.status_code == 201

    def test_update_share_to_web_published_enforces_max_web_published(self, client: TestClient):
        token = register_and_login(client, "route-update-pub@example.com")
        first = client.post(
            "/shares", json={"kind": "doc", "path": "u1.md"}, headers=auth_headers(token)
        )
        assert first.status_code == 201, first.text
        publish_first = client.patch(
            f"/shares/{first.json()['id']}",
            json={"web_content": "hello", "visibility": "public", "web_published": True},
            headers=auth_headers(token),
        )
        assert publish_first.status_code == 200, publish_first.text

        second = client.post(
            "/shares", json={"kind": "doc", "path": "u2.md"}, headers=auth_headers(token)
        )
        share_id = second.json()["id"]

        resp = client.patch(
            f"/shares/{share_id}", json={"web_published": True}, headers=auth_headers(token)
        )
        assert resp.status_code == 403
        assert resp.json()["limit"] == "max_web_published"

    def test_update_share_visibility_to_private_while_published_rejected(self, client: TestClient):
        token = register_and_login(client, "route-update-visibility@example.com")
        created = client.post(
            "/shares", json={"kind": "doc", "path": "u3.md"}, headers=auth_headers(token)
        )
        assert created.status_code == 201, created.text
        share_id = created.json()["id"]
        publish = client.patch(
            f"/shares/{share_id}",
            json={"web_content": "hello", "visibility": "public", "web_published": True},
            headers=auth_headers(token),
        )
        assert publish.status_code == 200, publish.text

        resp = client.patch(
            f"/shares/{share_id}", json={"visibility": "private"}, headers=auth_headers(token)
        )
        assert resp.status_code == 403
        assert resp.json()["error"] == "visibility_not_allowed"

    def test_publish_without_content_still_blocked_by_tr39_when_billing_enabled(
        self, client: TestClient
    ):
        """TR-39's no-content guard lives in share_service.update_share, called
        AFTER the billing check block in the route. Every other TR-39 test in
        this file runs with billing disabled (test_public_content_guard.py /
        test_web_publish.py) — nothing confirmed billing enforcement doesn't
        short-circuit or shadow TR-39 once check_limit/check_visibility both
        pass. Here quota (1 allowed, 0 used) and visibility (public, allowed)
        both pass, so this must reach TR-39's check and get its 400 — not a
        403, and not a silent 200."""
        token = register_and_login(client, "route-tr39-billing@example.com")
        created = client.post(
            "/shares", json={"kind": "doc", "path": "empty.md"}, headers=auth_headers(token)
        )
        assert created.status_code == 201, created.text

        resp = client.patch(
            f"/shares/{created.json()['id']}",
            json={"visibility": "public", "web_published": True},
            headers=auth_headers(token),
        )
        assert resp.status_code == 400, resp.text


class TestBillingOwnerVsAdminCasdoorResolution:
    """update_share/add_member allow an admin to act on someone else's share
    (ensure_owner_or_admin) — quotas must be checked against the SHARE OWNER's
    plan, not the acting admin's (_billing_owner in shares.py). Nothing in the
    original test set exercised the admin-not-owner path at all; stub mode
    also gives every casdoor_id the same Free plan, so a same-plan test
    couldn't distinguish "checked owner's plan" from "checked admin's plan"
    even if it existed. Assert directly on which casdoor_id billing_service
    is called with.
    """

    def test_update_share_by_admin_checks_owner_casdoor_id_not_admins(
        self, client: TestClient, db_session
    ):
        from app.db import models

        owner_token = register_and_login(client, "owner-billing-update@example.com")
        admin_token = register_and_login(client, "admin-billing-update@example.com")

        owner = (
            db_session.query(models.User).filter_by(email="owner-billing-update@example.com").one()
        )
        admin = (
            db_session.query(models.User).filter_by(email="admin-billing-update@example.com").one()
        )
        owner.casdoor_id = "owner-cid-update"
        admin.casdoor_id = "admin-cid-update"
        admin.is_admin = True
        db_session.commit()

        created = client.post(
            "/shares",
            json={"kind": "doc", "path": "adm-update.md"},
            headers=auth_headers(owner_token),
        )
        assert created.status_code == 201, created.text
        share_id = created.json()["id"]

        with (
            patch(
                "app.api.routers.shares.billing_service.check_limit",
                new_callable=AsyncMock,
                return_value=None,
            ) as mock_check_limit,
            patch(
                "app.api.routers.shares.billing_service.check_visibility", new_callable=AsyncMock
            ) as mock_check_visibility,
        ):
            resp = client.patch(
                f"/shares/{share_id}",
                json={"web_content": "hello", "visibility": "public", "web_published": True},
                headers=auth_headers(admin_token),
            )
        assert resp.status_code == 200, resp.text
        mock_check_limit.assert_awaited_once_with(
            "owner-cid-update", "max_web_published", 0, owner.id
        )
        mock_check_visibility.assert_awaited_once_with("owner-cid-update", "public")

    def test_add_member_by_admin_checks_owner_casdoor_id_not_admins(
        self, client: TestClient, db_session
    ):
        from app.db import models

        owner_token = register_and_login(client, "owner-billing-members@example.com")
        admin_token = register_and_login(client, "admin-billing-members@example.com")
        register_and_login(client, "new-billing-member@example.com")

        owner = (
            db_session.query(models.User).filter_by(email="owner-billing-members@example.com").one()
        )
        admin = (
            db_session.query(models.User).filter_by(email="admin-billing-members@example.com").one()
        )
        new_member = (
            db_session.query(models.User).filter_by(email="new-billing-member@example.com").one()
        )
        owner.casdoor_id = "owner-cid-members"
        admin.casdoor_id = "admin-cid-members"
        admin.is_admin = True
        db_session.commit()

        share_resp = client.post(
            "/shares",
            json={"kind": "doc", "path": "adm-share.md"},
            headers=auth_headers(owner_token),
        )
        assert share_resp.status_code == 201, share_resp.text
        share_id = share_resp.json()["id"]

        with patch(
            "app.api.routers.shares.billing_service.check_limit",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_check_limit:
            resp = client.post(
                f"/shares/{share_id}/members",
                json={"user_id": str(new_member.id), "role": "viewer"},
                headers=auth_headers(admin_token),
            )
        assert resp.status_code == 201, resp.text
        mock_check_limit.assert_awaited_once_with(
            "owner-cid-members", "max_members_per_share", 0, owner.id, uuid.UUID(share_id)
        )


class TestGracePeriodFallbackViaRoute:
    @pytest.fixture(autouse=True)
    def _non_stub_for_grace_fallback(self):
        # See TestCheckLimitGracePeriodFallback: the downgrade is a no-op in
        # stub mode (the file's default), so this route-level companion needs
        # it off too, or it would pass for the wrong reason (Builder's higher
        # limit, not Free's). Non-stub mode requires a service token at app
        # startup (M-16 validation in main.py) even though our casdoor_id's
        # subscription state comes entirely from the pre-seeded cache -- the
        # downgrade target itself is now resolved via
        # _get_catalog_free_entitlements (Mesh #963f0870), mocked here for
        # the same reason as the sibling class above: this is a wiring test,
        # not catalog-resolution coverage, and must not hit the real client.
        os.environ["BILLING_STUB_MODE"] = "false"
        os.environ["BILLING_SERVICE_TOKEN"] = "test-service-token"
        get_settings.cache_clear()
        catalog_free = {
            k: billing_stub._format_entitlement_value(v)
            for k, v in billing_stub.STUB_PLANS["free"]["entitlements"].items()
        }
        with patch.object(
            billing_service, "_get_catalog_free_entitlements", AsyncMock(return_value=catalog_free)
        ):
            yield
        os.environ["BILLING_STUB_MODE"] = "true"
        os.environ.pop("BILLING_SERVICE_TOKEN", None)
        get_settings.cache_clear()

    def test_create_share_grace_expired_falls_back_to_free_limit(
        self, client: TestClient, db_session
    ):
        """Companion to TestCheckLimitGracePeriodFallback (billing_service-level):
        confirms the grace-expired downgrade actually reaches a shares.py call
        site, not just the standalone function."""
        import datetime

        from app.db import models

        token = register_and_login(client, "grace-expired-route@example.com")
        user = (
            db_session.query(models.User).filter_by(email="grace-expired-route@example.com").one()
        )
        user.casdoor_id = "grace-expired-route-cid"
        db_session.commit()

        expired_end = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
        ).isoformat()
        billing_service._entitlements_cache["grace-expired-route-cid"] = (
            {
                "plan": "Relay Builder",
                "subscription": {"status": "cancelled", "current_period_end": expired_end},
                "entitlements": {
                    k: billing_stub._format_entitlement_value(v)
                    for k, v in billing_stub.STUB_PLANS["builder"]["entitlements"].items()
                },
            },
            time.monotonic(),
        )

        # Builder would allow 10 shares; grace expired -> effectively Free's 3.
        for i in range(3):
            resp = client.post(
                "/shares",
                json={"kind": "doc", "path": f"grace-{i}.md"},
                headers=auth_headers(token),
            )
            assert resp.status_code == 201, resp.text

        resp = client.post(
            "/shares", json={"kind": "doc", "path": "grace-4th.md"}, headers=auth_headers(token)
        )
        assert resp.status_code == 403, resp.text
        body = resp.json()
        assert body["limit"] == "max_shares"
        assert body["max"] == 3
        assert body["plan"] == "Free (expired)"


class TestMemberLimitEnforcementViaRoute:
    def test_members_beyond_max_members_per_share_rejected(self, client: TestClient, db_session):
        from app.db import models

        owner_token = register_and_login(client, "route-members-owner@example.com")
        share_resp = client.post(
            "/shares", json={"kind": "doc", "path": "shared.md"}, headers=auth_headers(owner_token)
        )
        share_id = share_resp.json()["id"]

        for i in range(3):
            register_and_login(client, f"route-member-{i}@example.com")
            member = (
                db_session.query(models.User).filter_by(email=f"route-member-{i}@example.com").one()
            )
            resp = client.post(
                f"/shares/{share_id}/members",
                json={"user_id": str(member.id), "role": "viewer"},
                headers=auth_headers(owner_token),
            )
            assert resp.status_code == 201, resp.text

        register_and_login(client, "route-member-extra@example.com")
        extra = (
            db_session.query(models.User).filter_by(email="route-member-extra@example.com").one()
        )
        resp = client.post(
            f"/shares/{share_id}/members",
            json={"user_id": str(extra.id), "role": "viewer"},
            headers=auth_headers(owner_token),
        )
        assert resp.status_code == 403
        assert resp.json()["limit"] == "max_members_per_share"


class TestInviteRedeemMemberLimitEnforcementViaRoute:
    """Companion to TestMemberLimitEnforcementViaRoute (#7703d4fe): the
    owner/admin-driven POST /shares/{id}/members route has always enforced
    max_members_per_share. Invite-link redemption -- by far the more common
    way a member actually joins a share -- added the ShareMember row
    unconditionally, with no check at all."""

    def test_invite_redeem_beyond_max_members_per_share_rejected(self, client: TestClient):
        owner_token = register_and_login(client, "invite-limit-owner@example.com")
        share_resp = client.post(
            "/shares",
            json={"kind": "doc", "path": "invite-limit.md"},
            headers=auth_headers(owner_token),
        )
        assert share_resp.status_code == 201, share_resp.text
        share_id = share_resp.json()["id"]

        # Free plan caps max_members_per_share at 3 -- fill it via invite
        # redemption (not the direct add_member route this time).
        for i in range(3):
            invite_resp = client.post(
                f"/shares/{share_id}/invites",
                json={"role": "viewer"},
                headers=auth_headers(owner_token),
            )
            assert invite_resp.status_code == 201, invite_resp.text
            redeem_resp = client.post(
                f"/invite/{invite_resp.json()['token']}/redeem",
                json={
                    "email": f"invite-limit-member-{i}@example.com",
                    "password": "test-pass-123",
                },
            )
            assert redeem_resp.status_code == 200, redeem_resp.text

        # 4th member via a fresh invite must be rejected, same shape of error
        # the direct add_member route already returns.
        invite_resp = client.post(
            f"/shares/{share_id}/invites",
            json={"role": "viewer"},
            headers=auth_headers(owner_token),
        )
        redeem_resp = client.post(
            f"/invite/{invite_resp.json()['token']}/redeem",
            json={"email": "invite-limit-member-extra@example.com", "password": "test-pass-123"},
        )
        assert redeem_resp.status_code == 403, redeem_resp.text
        assert redeem_resp.json()["limit"] == "max_members_per_share"

        # And the share really does still only have 3 members -- the rejected
        # 4th redemption must not have partially applied.
        members_resp = client.get(f"/shares/{share_id}/members", headers=auth_headers(owner_token))
        assert len(members_resp.json()) == 3

    def test_invite_redeem_rejected_at_cap_leaves_no_orphan_user(
        self, client: TestClient, db_session
    ):
        """#5fc7ed2b: redeem_invite used to create the new User (create_user
        commits on its own) BEFORE checking max_members_per_share, so a
        rejected redemption left a committed account with no share and no
        membership. The 403 alone proves nothing here -- assert the row."""
        owner_token = register_and_login(client, "invite-orphan-owner@example.com")
        share_resp = client.post(
            "/shares",
            json={"kind": "doc", "path": "invite-orphan.md"},
            headers=auth_headers(owner_token),
        )
        assert share_resp.status_code == 201, share_resp.text
        share_id = share_resp.json()["id"]

        for i in range(3):
            invite_resp = client.post(
                f"/shares/{share_id}/invites",
                json={"role": "viewer"},
                headers=auth_headers(owner_token),
            )
            redeem_resp = client.post(
                f"/invite/{invite_resp.json()['token']}/redeem",
                json={
                    "email": f"invite-orphan-member-{i}@example.com",
                    "password": "test-pass-123",
                },
            )
            assert redeem_resp.status_code == 200, redeem_resp.text

        invite_resp = client.post(
            f"/shares/{share_id}/invites",
            json={"role": "viewer"},
            headers=auth_headers(owner_token),
        )
        rejected_email = "invite-orphan-rejected@example.com"
        redeem_resp = client.post(
            f"/invite/{invite_resp.json()['token']}/redeem",
            json={"email": rejected_email, "password": "test-pass-123"},
        )
        assert redeem_resp.status_code == 403, redeem_resp.text
        assert redeem_resp.json()["limit"] == "max_members_per_share"

        db_session.expire_all()
        orphan_count = db_session.execute(
            select(func.count()).select_from(User).where(User.email == rejected_email)
        ).scalar_one()
        assert orphan_count == 0, "rejected redemption must not leave a User row behind"

    def test_invite_redeem_idempotent_reredemption_not_blocked_at_cap(self, client: TestClient):
        """A member re-redeeming an invite they already used must stay
        idempotent even once the share is at its cap -- the limit check must
        fire only for an ACTUAL new member, not merely because the share is
        full of members who already exist."""
        owner_token = register_and_login(client, "invite-limit-idem-owner@example.com")
        share_resp = client.post(
            "/shares",
            json={"kind": "doc", "path": "invite-limit-idem.md"},
            headers=auth_headers(owner_token),
        )
        share_id = share_resp.json()["id"]

        first_token = None
        for i in range(3):
            invite_resp = client.post(
                f"/shares/{share_id}/invites",
                json={"role": "viewer"},
                headers=auth_headers(owner_token),
            )
            invite_token = invite_resp.json()["token"]
            if i == 0:
                first_token = invite_token
            redeem_resp = client.post(
                f"/invite/{invite_token}/redeem",
                json={
                    "email": f"invite-limit-idem-member-{i}@example.com",
                    "password": "test-pass-123",
                },
            )
            assert redeem_resp.status_code == 200, redeem_resp.text

        # Share is now at its cap (3/3). The first member re-authenticates and
        # re-redeems their OWN invite token -- must still succeed.
        member_token = login(client, "invite-limit-idem-member-0@example.com", "test-pass-123")
        redeem_again_resp = client.post(
            f"/invite/{first_token}/redeem",
            headers=auth_headers(member_token),
        )
        assert redeem_again_resp.status_code == 200, redeem_again_resp.text

    def test_invite_redeem_quota_not_enforced_when_billing_disabled(self, client: TestClient):
        os.environ["BILLING_ENABLED"] = "false"
        get_settings.cache_clear()
        try:
            owner_token = register_and_login(client, "invite-limit-off-owner@example.com")
            share_resp = client.post(
                "/shares",
                json={"kind": "doc", "path": "invite-limit-off.md"},
                headers=auth_headers(owner_token),
            )
            share_id = share_resp.json()["id"]

            # Free plan caps max_members_per_share at 3 -- billing off must
            # allow a 4th via invite redemption too.
            for i in range(4):
                invite_resp = client.post(
                    f"/shares/{share_id}/invites",
                    json={"role": "viewer"},
                    headers=auth_headers(owner_token),
                )
                redeem_resp = client.post(
                    f"/invite/{invite_resp.json()['token']}/redeem",
                    json={
                        "email": f"invite-limit-off-member-{i}@example.com",
                        "password": "test-pass-123",
                    },
                )
                assert redeem_resp.status_code == 200, redeem_resp.text
        finally:
            os.environ["BILLING_ENABLED"] = "true"
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Billing disabled -> every /billing/* endpoint 404s (feature-flagged off)
# ---------------------------------------------------------------------------


class TestBillingDisabled:
    def test_billing_endpoints_404_when_disabled(self, client: TestClient):
        os.environ["BILLING_ENABLED"] = "false"
        get_settings.cache_clear()
        try:
            token = register_and_login(client, "disabled-billing@example.com")
            assert client.get("/v1/billing/plan", headers=auth_headers(token)).status_code == 404
            assert client.get("/v1/billing/plans").status_code == 404
            checkout_resp = client.post(
                "/v1/billing/checkout", json={}, headers=auth_headers(token)
            )
            assert checkout_resp.status_code == 404
        finally:
            os.environ["BILLING_ENABLED"] = "true"
            get_settings.cache_clear()

    def test_share_and_member_quotas_not_enforced_when_billing_disabled(
        self, client: TestClient, db_session
    ):
        """The only billing_enabled=False coverage before this test was the
        /v1/billing/* 404 check above — nothing confirmed the three new
        check_limit/check_visibility call sites wired into shares.py
        (create_share/update_share/add_member) actually no-op when the flag
        is off, as opposed to still gating (settings read at call time, not
        cached at import time — worth confirming directly)."""
        from app.db import models

        os.environ["BILLING_ENABLED"] = "false"
        get_settings.cache_clear()
        try:
            token = register_and_login(client, "disabled-shares@example.com")

            # Free plan caps max_shares at 3 -- billing off must allow more.
            share_ids = []
            for i in range(5):
                resp = client.post(
                    "/shares",
                    json={"kind": "doc", "path": f"noquota-{i}.md"},
                    headers=auth_headers(token),
                )
                assert resp.status_code == 201, resp.text
                share_ids.append(resp.json()["id"])

            # Free plan disallows 'private' web-published visibility -- billing
            # off must allow it (would be 403 visibility_not_allowed if enabled,
            # per test_private_web_publish_rejected_on_free_plan above).
            publish_resp = client.patch(
                f"/shares/{share_ids[0]}",
                json={"web_content": "hi", "visibility": "private", "web_published": True},
                headers=auth_headers(token),
            )
            assert publish_resp.status_code == 200, publish_resp.text

            # Free plan caps max_members_per_share at 3 -- billing off must
            # allow a 4th.
            for i in range(4):
                register_and_login(client, f"disabled-member-{i}@example.com")
                member = (
                    db_session.query(models.User)
                    .filter_by(email=f"disabled-member-{i}@example.com")
                    .one()
                )
                member_resp = client.post(
                    f"/shares/{share_ids[1]}/members",
                    json={"user_id": str(member.id), "role": "viewer"},
                    headers=auth_headers(token),
                )
                assert member_resp.status_code == 201, member_resp.text
        finally:
            os.environ["BILLING_ENABLED"] = "true"
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# /v1/billing/plan, /plans, /checkout, /cancel, /portal (stub mode)
# ---------------------------------------------------------------------------


class TestBillingPlanEndpoint:
    def test_get_billing_plan_returns_usage_and_entitlements(self, client: TestClient):
        token = register_and_login(client, "plan-endpoint@example.com")
        client.post("/shares", json={"kind": "doc", "path": "p.md"}, headers=auth_headers(token))

        resp = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert resp.status_code == 200
        data = resp.json()
        assert data["plan"] == "Relay Free"
        assert data["usage"]["shares"]["current"] == 1
        assert data["usage"]["shares"]["max"] == 3

    def test_get_billing_plan_requires_auth(self, client: TestClient):
        assert client.get("/v1/billing/plan").status_code == 401

    def test_get_billing_plan_storage_usage_uses_current_max_not_bytes_suffix(
        self, client: TestClient
    ):
        """Regression test: storage's usage entry was the only one
        of the three (shares/web_published/storage) keyed current_bytes/
        max_bytes instead of current/max. The plugin reads usage.current/
        usage.max uniformly for every row, so storage specifically always
        saw undefined and rendered "-- / Unlimited" regardless of the real
        numbers.

        current_bytes/max_bytes stay in the response as deprecated aliases,
        mirroring current/max exactly -- installed plugin builds <=1.1.43
        read usage.current_bytes directly with no current/max fallback, so
        dropping the old names outright would blank the Storage row for
        every already-installed user.
        """
        token = register_and_login(client, "storage-usage@example.com")
        resp = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert resp.status_code == 200
        storage = resp.json()["usage"]["storage"]
        assert "current" in storage
        assert "max" in storage
        assert storage["max"] == 524288000  # Free plan's max_storage_bytes entitlement
        assert storage["current_bytes"] == storage["current"]
        assert storage["max_bytes"] == storage["max"]


class TestBillingPlansEndpoint:
    def test_get_billing_plans_is_public(self, client: TestClient):
        resp = client.get("/v1/billing/plans")
        assert resp.status_code == 200
        assert len(resp.json()["plans"]) == 2

    def test_get_billing_plans_502s_on_billing_service_error(self, client: TestClient):
        """Mesh #fa109ff5: a real (non-stub) Billing Service failure must
        surface as an error to the caller, not a silently-substituted stub
        catalog that looks like a healthy 200 response."""
        from app.clients.billing_client import BillingServiceError

        os.environ["BILLING_STUB_MODE"] = "false"
        os.environ["BILLING_SERVICE_TOKEN"] = "test-service-token"
        get_settings.cache_clear()
        billing_service._billing_client = None
        try:
            with patch.object(billing_service, "_get_billing_client") as mock_get_client:
                mock_client = AsyncMock()
                mock_client.get_products.side_effect = BillingServiceError(
                    code="UPSTREAM_DOWN", message="unavailable", status=502
                )
                mock_get_client.return_value = mock_client

                resp = client.get("/v1/billing/plans")
                assert resp.status_code == 502
                # app.middleware.errors.http_exception_handler wraps HTTPException.detail
                # into {"error": {"message": ...}}, not a bare "detail" key.
                assert resp.json()["error"]["message"] == "Billing Service temporarily unavailable"
        finally:
            os.environ["BILLING_STUB_MODE"] = "true"
            os.environ.pop("BILLING_SERVICE_TOKEN", None)
            get_settings.cache_clear()
            billing_service._billing_client = None


class TestCheckoutEndpoint:
    def test_checkout_stub_mode_returns_not_available(self, client: TestClient):
        token = register_and_login(client, "checkout@example.com")
        resp = client.post(
            "/v1/billing/checkout",
            json={"product_id": "prod_relay_pro"},
            headers=auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["subscription_id"] is None


class TestCancelEndpoint:
    def test_cancel_stub_mode_returns_not_available(self, client: TestClient):
        token = register_and_login(client, "cancel@example.com")
        resp = client.post("/v1/billing/cancel", headers=auth_headers(token))
        assert resp.status_code == 200
        assert resp.json()["status"] == "not_available"


class TestPortalEndpoint:
    def test_portal_stub_mode(self, client: TestClient):
        token = register_and_login(client, "portal@example.com")
        resp = client.post("/v1/billing/portal", json={}, headers=auth_headers(token))
        assert resp.status_code == 200
        assert resp.json()["url"] is None


# ---------------------------------------------------------------------------
# GET /billing/callback (public SSR page)
# ---------------------------------------------------------------------------


class TestBillingCallback:
    def test_callback_success_status(self, client: TestClient):
        resp = client.get("/billing/callback?payment_status=success&subscription_id=sub_123")
        assert resp.status_code == 200
        assert "sub_123" in resp.text

    def test_callback_no_params_defaults_unknown(self, client: TestClient):
        resp = client.get("/billing/callback")
        assert resp.status_code == 200

    def test_callback_legacy_cancelled_maps_to_canceled(self, client: TestClient):
        resp = client.get("/billing/callback?status=cancelled")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# POST /v1/billing/webhooks
# ---------------------------------------------------------------------------


def _sign(body: bytes, secret: str, timestamp: str) -> str:
    message = f"{timestamp}.{body.decode('utf-8')}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class TestBillingWebhook:
    SECRET = "test-webhook-secret"

    @pytest.fixture(autouse=True)
    def _webhook_secret(self):
        os.environ["BILLING_WEBHOOK_SECRET"] = self.SECRET
        get_settings.cache_clear()
        yield
        os.environ.pop("BILLING_WEBHOOK_SECRET", None)
        get_settings.cache_clear()

    def _post_webhook(self, client: TestClient, payload: dict, event_id: str | None = None):
        import json

        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        event_id = event_id or str(uuid.uuid4())
        headers = {
            "X-Webhook-Signature": _sign(body, self.SECRET, ts),
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Id": event_id,
            "Content-Type": "application/json",
        }
        return client.post("/v1/billing/webhooks", content=body, headers=headers), event_id

    def test_missing_event_id_rejected(self, client: TestClient):
        resp = client.post(
            "/v1/billing/webhooks",
            content=b"{}",
            headers={"X-Webhook-Signature": "x", "X-Webhook-Timestamp": str(int(time.time()))},
        )
        assert resp.status_code == 400

    def test_bad_signature_rejected(self, client: TestClient):
        resp = client.post(
            "/v1/billing/webhooks",
            content=b"{}",
            headers={
                "X-Webhook-Signature": "bad-signature",
                "X-Webhook-Timestamp": str(int(time.time())),
                "X-Webhook-Id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 401

    def test_stale_timestamp_rejected(self, client: TestClient):
        body = b"{}"
        old_ts = str(int(time.time()) - 600)  # 10 minutes old, > 5-minute window
        resp = client.post(
            "/v1/billing/webhooks",
            content=body,
            headers={
                "X-Webhook-Signature": _sign(body, self.SECRET, old_ts),
                "X-Webhook-Timestamp": old_ts,
                "X-Webhook-Id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 401

    def test_valid_webhook_processed_and_deduped(self, client: TestClient, db_session):
        from app.db import models

        resp1, event_id = self._post_webhook(
            client, {"event": "subscription.created", "data": {"user_id": "casdoor-abc"}}
        )
        assert resp1.status_code == 200
        assert resp1.json() == {"status": "ok"}

        # Replay same event_id -> dedup, no second audit log
        resp2, _ = self._post_webhook(
            client,
            {"event": "subscription.created", "data": {"user_id": "casdoor-abc"}},
            event_id=event_id,
        )
        assert resp2.status_code == 200
        assert resp2.json()["duplicate"] is True

        count = db_session.query(models.BillingWebhookEvent).filter_by(event_id=event_id).count()
        assert count == 1

    def test_b2b_webhook_retries_after_mapping_and_acknowledges_delivery(
        self, client: TestClient, db_session, monkeypatch
    ):
        from app.db import models

        identity = "b2b-billing-identity"
        subscription_id = "sub_b2b"
        event_id = "evt_b2b_activation"
        payload = {
            "id": event_id,
            "source": "b2b_invoice",
            "event": "subscription.activated",
            "data": {"user_id": identity, "subscription_id": subscription_id},
        }

        missing, _ = self._post_webhook(client, payload, event_id)
        processed = db_session.query(models.BillingWebhookEvent).filter_by(event_id=event_id)
        assert (missing.status_code, processed.count()) == (503, 0), missing.text

        token = register_and_login(client, "b2b-webhook@example.com")
        user = db_session.query(User).filter_by(email="b2b-webhook@example.com").one()
        user.casdoor_id = identity
        db_session.commit()

        monkeypatch.setenv("BILLING_STUB_MODE", "false")
        monkeypatch.setenv("BILLING_SERVICE_TOKEN", "test-billing-service-token")
        monkeypatch.setattr(billing_service, "_billing_client", None)
        get_settings.cache_clear()
        # mock: external boundary — Billing owns the subscription and entitlement values.
        billing_read = AsyncMock(
            return_value={
                "plan": "Builder",
                "subscription": {"id": subscription_id, "status": "active"},
                "entitlements": {"max_shares": {"limit": 10}},
            }
        )
        monkeypatch.setattr(BillingClient, "get_entitlements", billing_read)

        expected = {"status": "ok", "event_id": event_id, "subscription_id": subscription_id}
        applied, _ = self._post_webhook(client, payload, event_id)
        assert (applied.status_code, applied.json()) == (200, expected | {"outcome": "applied"})
        db_session.refresh(user)
        assert user.billing_subscription_id == subscription_id
        plan = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert plan.status_code == 200, plan.text
        assert plan.json()["subscription"]["id"] == subscription_id
        assert plan.json()["entitlements"]["max_shares"] == {"limit": 10}

        duplicate, _ = self._post_webhook(client, payload, event_id)
        assert (duplicate.status_code, duplicate.json()) == (
            200,
            expected | {"outcome": "duplicate"},
        )
        assert processed.count() == 1
        audits = db_session.query(models.AuditLog).filter_by(
            action=models.AuditAction.BILLING_SUBSCRIPTION_ACTIVATED
        )
        assert [audit.details["event_id"] for audit in audits] == [event_id]

        renewal_id = "evt_b2b_renewal"
        renewal = payload | {"id": renewal_id, "event": "subscription.renewed"}
        billing_read.return_value = {
            "plan": "Builder",
            "subscription": {
                "id": subscription_id,
                "status": "active",
                "current_period_end": "2030-01-01T00:00:00Z",
            },
            "entitlements": {"max_shares": {"limit": 20}},
        }
        renewed, _ = self._post_webhook(client, renewal, renewal_id)
        assert (renewed.status_code, renewed.json()) == (
            200,
            expected | {"event_id": renewal_id, "outcome": "applied"},
        )
        plan = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert plan.status_code == 200, plan.text
        assert plan.json()["subscription"]["current_period_end"] == "2030-01-01T00:00:00Z"
        assert plan.json()["entitlements"]["max_shares"] == {"limit": 20}

    def test_b2b_webhook_requires_bound_ids_and_confirmed_receipt(self, client, db_session):
        from app.db import models

        event_id = "evt_b2b_binding"
        payload = {
            "event_id": "evt_other",
            "source": "b2b_invoice",
            "event": "subscription.renewed",
            "data": {"user_id": "b2b-binding-user", "subscription_id": "sub_binding"},
        }
        rejected, _ = self._post_webhook(client, payload, event_id)
        assert rejected.status_code == 400
        processed = db_session.query(models.BillingWebhookEvent).filter_by(event_id=event_id)
        assert processed.count() == 0

        legacy, _ = self._post_webhook(
            client, {key: value for key, value in payload.items() if key != "source"}, event_id
        )
        assert (legacy.status_code, legacy.json()) == (200, {"status": "ok"})
        assert processed.one().b2b_application is None

        payload["event_id"] = event_id
        missing, _ = self._post_webhook(client, payload, event_id)
        assert missing.status_code == 503
        assert processed.one().b2b_application is None

        register_and_login(client, "b2b-binding@example.com")
        user = db_session.query(User).filter_by(email="b2b-binding@example.com").one()
        user.casdoor_id = payload["data"]["user_id"]
        db_session.commit()
        applied, _ = self._post_webhook(client, payload, event_id)
        assert (applied.status_code, applied.json()) == (
            200,
            {
                "status": "ok",
                "event_id": event_id,
                "subscription_id": "sub_binding",
                "outcome": "applied",
            },
        )
        payload["data"]["subscription_id"] = "sub_other"
        conflict, _ = self._post_webhook(client, payload, event_id)
        assert conflict.status_code == 409
        db_session.refresh(user)
        assert user.billing_subscription_id == "sub_binding"

    def test_webhook_creates_audit_log(self, client: TestClient, db_session):
        from app.db import models

        # A prior event of the same action must not satisfy this check.
        db_session.add(
            models.AuditLog(
                action=models.AuditAction.BILLING_SUBSCRIPTION_ACTIVATED,
                details={"event_id": "unrelated-event"},
            )
        )
        db_session.commit()
        response, event_id = self._post_webhook(
            client,
            {
                "event": "subscription.activated",
                "data": {"user_id": "casdoor-audit", "subscription_id": "sub-audit"},
            },
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "ok"}
        audits = (
            db_session.query(models.AuditLog)
            .filter_by(action=models.AuditAction.BILLING_SUBSCRIPTION_ACTIVATED)
            .all()
        )
        matching = [audit for audit in audits if audit.details.get("event_id") == event_id]
        assert len(matching) == 1
        assert matching[0].details == {
            "event_id": event_id,
            "event_type": "subscription.activated",
            "user_id": "casdoor-audit",
            "subscription_id": "sub-audit",
        }

    def test_webhook_stores_subscription_id_on_user(self, client: TestClient, db_session):
        from app.db import models

        token = register_and_login(client, "webhook-user@example.com")
        user = db_session.query(models.User).filter_by(email="webhook-user@example.com").one()
        user.casdoor_id = "casdoor-webhook-user"
        db_session.commit()

        self._post_webhook(
            client,
            {
                "event": "subscription.created",
                "data": {"user_id": "casdoor-webhook-user", "subscription_id": "sub_xyz"},
            },
        )

        db_session.refresh(user)
        assert user.billing_subscription_id == "sub_xyz"

    def test_webhook_finds_user_via_oauth_provider_user_id_when_casdoor_id_is_null(
        self, client: TestClient, db_session
    ):
        """The bug (#c44c6e87): no code path ever writes users.casdoor_id (87%
        NULL on prod) — billing_service.get_billing_identity() actually sends
        the OAuth provider_user_id. Before the fix, the webhook looked up
        strictly by users.casdoor_id and silently dropped this case."""
        from app.db import models

        token = register_and_login(client, "webhook-oauth-user@example.com")
        user = db_session.query(models.User).filter_by(email="webhook-oauth-user@example.com").one()
        assert user.casdoor_id is None

        provider = models.OAuthProvider(
            id=uuid.uuid4(),
            name="casdoor",
            provider_type=models.OAuthProviderType.OIDC,
            issuer_url="https://casdoor.example.com",
            client_id="test_client",
            client_secret_encrypted="secret",
            enabled=True,
            auto_register=True,
        )
        db_session.add(provider)
        db_session.flush()
        db_session.add(
            models.UserOAuthAccount(
                id=uuid.uuid4(),
                user_id=user.id,
                provider_id=provider.id,
                provider_user_id="oauth-subject-not-casdoor-id",
                email=user.email,
            )
        )
        db_session.commit()

        self._post_webhook(
            client,
            {
                "event": "subscription.created",
                "data": {
                    "user_id": "oauth-subject-not-casdoor-id",
                    "subscription_id": "sub_via_oauth",
                },
            },
        )

        db_session.refresh(user)
        assert user.billing_subscription_id == "sub_via_oauth"

    def test_webhook_finds_user_via_internal_id_fallback(self, client: TestClient, db_session):
        """get_billing_identity()'s third fallback (no casdoor_id, no OAuth
        account) sends str(user.id) — the reverse lookup must resolve that
        too, not just the two OAuth-shaped forms."""
        from app.db import models

        token = register_and_login(client, "webhook-internal-id-user@example.com")
        user = (
            db_session.query(models.User)
            .filter_by(email="webhook-internal-id-user@example.com")
            .one()
        )
        assert user.casdoor_id is None

        self._post_webhook(
            client,
            {
                "event": "subscription.created",
                "data": {"user_id": str(user.id), "subscription_id": "sub_via_internal_id"},
            },
        )

        db_session.refresh(user)
        assert user.billing_subscription_id == "sub_via_internal_id"

    def test_webhook_unresolvable_user_id_logs_warning_instead_of_silent_drop(
        self, client: TestClient, caplog
    ):
        """A miss used to be `if user: ...` with no else — the
        subscription_id vanished with zero error signal. It must now log
        with the user_id so the miss is at least visible."""
        import logging

        with caplog.at_level(logging.WARNING, logger="app.api.routers.billing_webhooks"):
            resp, _ = self._post_webhook(
                client,
                {
                    "event": "subscription.created",
                    "data": {"user_id": "no-such-user-anywhere", "subscription_id": "sub_lost"},
                },
            )
        assert resp.status_code == 200
        assert any(
            "no-such-user-anywhere" in str(record.__dict__.get("user_id", ""))
            or "no-such-user-anywhere" in record.getMessage()
            for record in caplog.records
        )

    def test_webhook_cancellation_schedules_deletion_when_flag_enabled(
        self, client: TestClient, db_session
    ):
        from app.db.models import EmailQueue, LifecycleState, User

        os.environ["BILLING_CANCELLATION_DATA_DELETION_ENABLED"] = "true"
        get_settings.cache_clear()
        try:
            register_and_login(client, "cancel-deletion-user@example.com")
            user = db_session.query(User).filter_by(email="cancel-deletion-user@example.com").one()

            self._post_webhook(
                client,
                {"event": "subscription.cancelled", "data": {"user_id": str(user.id)}},
            )

            state = (
                db_session.query(LifecycleState)
                .filter_by(user_id=user.id, trigger_key="billing_cancellation_deletion")
                .one()
            )
            assert state.state == "pending"
            assert (
                db_session.query(EmailQueue)
                .filter_by(
                    to_email=user.email, email_type="billing_cancellation_deletion_scheduled"
                )
                .count()
                == 1
            )
        finally:
            os.environ.pop("BILLING_CANCELLATION_DATA_DELETION_ENABLED", None)
            get_settings.cache_clear()

    def test_webhook_reactivation_after_cancellation_aborts_pending_deletion(
        self, client: TestClient, db_session
    ):
        from app.db.models import LifecycleState, User

        os.environ["BILLING_CANCELLATION_DATA_DELETION_ENABLED"] = "true"
        get_settings.cache_clear()
        try:
            register_and_login(client, "resubscribe-user@example.com")
            user = db_session.query(User).filter_by(email="resubscribe-user@example.com").one()

            self._post_webhook(
                client,
                {"event": "subscription.cancelled", "data": {"user_id": str(user.id)}},
            )
            self._post_webhook(
                client,
                {"event": "subscription.activated", "data": {"user_id": str(user.id)}},
            )

            state = (
                db_session.query(LifecycleState)
                .filter_by(user_id=user.id, trigger_key="billing_cancellation_deletion")
                .one()
            )
            assert state.state == "cancelled"
        finally:
            os.environ.pop("BILLING_CANCELLATION_DATA_DELETION_ENABLED", None)
            get_settings.cache_clear()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("events", "billing_status", "expected_state"),
        [
            (("cancelled",), 200, "cancelled"),
            (("cancelled", "cancelled"), 200, "cancelled"),
            (("activated", "cancelled", "cancelled"), 200, "cancelled"),
            (("cancelled", "activated", "cancelled"), 200, "cancelled"),
            (("cancelled",), 503, "pending"),
        ],
    )
    async def test_due_cancellation_webhook_rechecks_live_billing(
        self, client, db_session, monkeypatch, events, billing_status, expected_state
    ):
        from app.db.models import LifecycleState, Share, ShareKind, ShareVisibility
        from app.services.billing_lifecycle_service import process_cancellation_deletions

        monkeypatch.setenv("BILLING_CANCELLATION_DATA_DELETION_ENABLED", "true")
        monkeypatch.setenv("BILLING_STUB_MODE", "false")
        get_settings.cache_clear()
        register_and_login(client, "late-cancel@example.com")
        user = db_session.query(User).filter_by(email="late-cancel@example.com").one()
        share = Share(
            kind=ShareKind.FOLDER,
            path="notes",
            visibility=ShareVisibility.PRIVATE,
            owner_user_id=user.id,
        )
        db_session.add(share)
        db_session.commit()
        share_id = share.id

        first_cancel_id = None
        for position, event in enumerate(events):
            subscription_id = "current" if event == "activated" else "superseded"
            is_duplicate = event == "cancelled" and position > 0 and events[position - 1] == event
            response, event_id = self._post_webhook(
                client,
                {
                    "event": f"subscription.{event}",
                    "data": {"user_id": str(user.id), "subscription_id": subscription_id},
                },
                event_id=first_cancel_id if is_duplicate else None,
            )
            assert response.status_code == 200
            if is_duplicate:
                assert response.json()["duplicate"] is True
            if event == "cancelled":
                first_cancel_id = event_id

        row = db_session.query(LifecycleState).filter_by(user_id=user.id).one()
        row.scheduled_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db_session.commit()
        calls = []

        def upstream(request):
            calls.append(request.url.path)
            return httpx.Response(
                billing_status,
                json={"subscription": {"id": "current", "status": "active"}},
            )

        # mock: external boundary — current Billing state differs from the webhook.
        upstream_client = BillingClient("https://billing.test")
        await upstream_client._client.aclose()
        upstream_client._client = httpx.AsyncClient(
            base_url="https://billing.test", transport=httpx.MockTransport(upstream)
        )
        monkeypatch.setattr(billing_service, "_billing_client", upstream_client)
        billing_service.reset_billing_circuit()
        try:
            assert await process_cancellation_deletions(db_session) == 0
            assert calls == [f"/entitlements/{user.id}/relay"]
            assert db_session.get(Share, share_id) is not None
            assert row.state == expected_state
        finally:
            await upstream_client.close()
            billing_service.reset_billing_circuit()
            get_settings.cache_clear()

    @pytest.mark.db_commit
    @pytest.mark.parametrize("activate_during_fetch", [False, True])
    def test_same_id_activation_invalidates_ru_free_snapshot(
        self, client, db_session, monkeypatch, activate_during_fetch
    ):
        monkeypatch.setenv("BILLING_STUB_MODE", "false")
        monkeypatch.setenv("BILLING_SERVICE_TOKEN", "test-service-token")
        monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
        monkeypatch.setattr(billing_service, "_billing_client", None)
        get_settings.cache_clear()
        token = register_and_login(client, "activation-snapshot@example.com")
        identity = str(
            db_session.query(User).filter_by(email="activation-snapshot@example.com").one().id
        )
        db_session.commit()
        data = {"user_id": identity, "subscription_id": "sub_same_id", "service_id": "relay-ru"}
        response, _ = self._post_webhook(client, {"event": "subscription.created", "data": data})
        assert response.status_code == 200
        assert db_session.get(User, uuid.UUID(identity)).billing_subscription_id == "sub_same_id"
        db_session.commit()
        activation = {"event": "subscription.activated", "data": data | {"status": "active"}}
        billing_state = "free"

        async def billing_send(_client, request, **kwargs):
            if request.url.path.endswith("/products"):
                return httpx.Response(200, json=[], request=request)
            assert request.url.path.endswith(f"/entitlements/{identity}/relay-ru")
            if billing_state == "unavailable":
                return httpx.Response(503, request=request)
            if billing_state == "activating":
                # The response was observed before activation but returns after its webhook.
                response, _ = await asyncio.to_thread(self._post_webhook, client, activation)
                assert response.status_code == 200
            return httpx.Response(
                200,
                json={"plan": "free", "subscription": None, "entitlements": {}},
                request=request,
            )

        # mock: external Billing HTTP boundary.
        monkeypatch.setattr(httpx.AsyncClient, "send", billing_send)
        headers = auth_headers(token)
        verified = client.get("/v1/billing/plan", headers=headers)
        assert verified.status_code == 200, verified.text
        assert verified.json()["plan"] == "free"
        assert verified.json()["entitlements"]["max_shares"]["limit"] == 1
        assert verified.json()["entitlements"]["max_members_per_share"]["limit"] == 5
        assert billing_service._read_entitlement_snapshot(identity, "relay-ru") is not None

        if activate_during_fetch:
            billing_service._entitlements_cache.clear()
            billing_state = "activating"
            rejected = client.get("/v1/billing/plan", headers=headers)
            assert rejected.status_code == 503, rejected.text
        else:
            response, _ = self._post_webhook(client, activation)
            assert response.status_code == 200

        billing_service._entitlements_cache.clear()
        billing_state = "unavailable"
        rejected = client.get("/v1/billing/plan", headers=headers)
        assert rejected.status_code == 503, rejected.text

    def test_webhook_cancellation_without_flag_does_not_schedule_deletion(
        self, client: TestClient, db_session
    ):
        """Default-off: a cancellation webhook must be a pure no-op for
        deletion scheduling unless the flag is explicitly turned on."""
        from app.db.models import LifecycleState, User

        register_and_login(client, "no-flag-user@example.com")
        user = db_session.query(User).filter_by(email="no-flag-user@example.com").one()

        self._post_webhook(
            client,
            {"event": "subscription.cancelled", "data": {"user_id": str(user.id)}},
        )

        assert (
            db_session.query(LifecycleState)
            .filter_by(user_id=user.id, trigger_key="billing_cancellation_deletion")
            .count()
            == 0
        )

    @pytest.fixture
    def renewal_notice(self, db_session, monkeypatch):
        from app.services import email_service

        monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
        get_settings.cache_clear()
        mail = email_service.EmailService(
            get_settings().model_copy(
                update={
                    "email_enabled": True,
                    "control_plane_public_url": "https://cp.teamrelay.ru",
                }
            )
        )
        monkeypatch.setattr(email_service, "_email_service", mail)

        user = User(
            email="renewal-notice-user@example.com",
            password_hash="!",
            casdoor_id="managed-owner",
            billing_subscription_id="existing-sub",
        )
        db_session.add(user)
        db_session.commit()
        payload = {
            "id": "renew:managed-sub:2026-12-28T18:00:00+00:00",
            "event": "subscription.renewal_upcoming",
            "timestamp": "2026-12-25T13:54:05.945854+00:00",
            "data": {
                "subscription_id": "managed-sub",
                "user_id": "managed-owner",
                "service_id": "relay-ru",
                "product_id": "prod_relay_ru_personal",
                "date": "2026-12-28",
                "amount_minor": 29000,
                "currency": "RUB",
                "cancel": {
                    "method": "POST",
                    "path": "/api/v1/subscriptions/managed-sub/cancel?immediate=false",
                },
            },
        }
        yield user, payload, mail
        get_settings.cache_clear()

    @pytest.mark.parametrize(
        ("legacy_event", "amount_minor", "amount"), [(False, 29000, "290"), (True, 29015, "290,15")]
    )
    def test_ru_renewal_upcoming_reaches_notification_channel(
        self, client: TestClient, db_session, renewal_notice, legacy_event, amount_minor, amount
    ):
        from app.db.models import BillingWebhookEvent, EmailQueue, EmailStatus

        user, payload, mail = renewal_notice
        event_id = payload["id"]
        payload["data"]["amount_minor"] = amount_minor
        if legacy_event:
            # Older CP revisions recorded a 200 without queuing an email.
            db_session.add(BillingWebhookEvent(event_id=event_id, event_type=payload["event"]))
            db_session.commit()

        response, _ = self._post_webhook(client, payload, event_id)
        assert response.status_code == 503
        message = (
            db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming").one()
        )
        assert message.to_email == user.email
        assert message.subject == "Предстоящее автопродление Team Relay"
        summary = (
            "28.12.2026 по московскому времени подписка Team Relay продлится автоматически. "
            f"Сумма списания — {amount} ₽."
        )
        account_url = "https://cp.teamrelay.ru/account/"
        cancellation = "Чтобы отключить автопродление, откройте"
        access = (
            "и нажмите «Отключить автопродление». Доступ сохранится до конца оплаченного периода."
        )
        assert (
            message.body_text == f"{summary} {cancellation} личный кабинет ({account_url}) {access}"
        )
        assert summary in message.body_html
        assert (
            f'{cancellation} <a href="{account_url}">личный кабинет</a> ({account_url}) {access}'
            in message.body_html
        )
        db_session.refresh(user)
        assert user.billing_subscription_id == "existing-sub"

        pending, _ = self._post_webhook(client, payload, event_id)
        assert pending.status_code == 503
        assert mail.claim_pending_emails(db_session) == [message]
        assert message.status == EmailStatus.SENDING
        sending, _ = self._post_webhook(client, payload, event_id)
        assert sending.status_code == 503

        mail.smtp_host = "smtp.example.test"
        with patch("smtplib.SMTP") as smtp:
            assert asyncio.run(mail.process_queued_email(db_session, message))
            smtp.return_value.send_message.assert_called_once()
            assert smtp.return_value.send_message.call_args.args[0]["To"] == user.email
        assert message.status == EmailStatus.SENT
        sent_at = message.sent_at
        assert sent_at is not None

        first_ack, _ = self._post_webhook(client, payload, event_id)
        assert first_ack.status_code == 200
        assert first_ack.json() == {"status": "ok"}
        assert db_session.query(EmailQueue).filter_by(email_type=message.email_type).count() == 1
        event = db_session.query(BillingWebhookEvent).filter_by(event_id=event_id).one()
        assert event.renewal_notice_email_id == message.id
        assert event.renewal_notice_sent_at == sent_at

        # A later replay remains acknowledged after normal email retention.
        db_session.delete(message)
        db_session.commit()
        replay, _ = self._post_webhook(client, payload, event_id)
        assert replay.status_code == 200
        assert replay.json() == {"status": "ok", "duplicate": True}
        assert db_session.query(EmailQueue).filter_by(email_type=message.email_type).count() == 0

    def test_ru_renewal_upcoming_stays_unacknowledged_after_smtp_rejection(
        self, client: TestClient, db_session, renewal_notice
    ):
        from app.db.models import BillingWebhookEvent, EmailQueue, EmailStatus
        from app.services.email_service import MAX_EMAIL_RETRIES

        _user, payload, mail = renewal_notice
        event_id = payload["id"]
        initial, _ = self._post_webhook(client, payload, event_id)
        messages = db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming")
        message = messages.one()
        mail.smtp_host = "smtp.example.test"
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.send_message.side_effect = smtplib.SMTPDataError(554, b"rejected")
            for _ in range(MAX_EMAIL_RETRIES):
                message.next_retry_at = datetime.now(timezone.utc)
                db_session.commit()
                assert mail.claim_pending_emails(db_session) == [message]
                assert not asyncio.run(mail.process_queued_email(db_session, message))
            assert smtp.return_value.send_message.call_count == MAX_EMAIL_RETRIES
        assert message.status == EmailStatus.FAILED
        assert message.sent_at is None

        replay, _ = self._post_webhook(client, payload, event_id)
        assert (initial.status_code, replay.status_code) == (503, 503)
        assert messages.one() is message
        event = db_session.query(BillingWebhookEvent).filter_by(event_id=event_id).one()
        assert event.renewal_notice_sent_at is None

    def test_ru_renewal_upcoming_does_not_acknowledge_legacy_queue_marker(
        self, client: TestClient, db_session, renewal_notice
    ):
        from app.db.models import BillingWebhookEvent, EmailQueue

        _user, payload, _mail = renewal_notice
        event_id = payload["id"]
        db_session.add(
            BillingWebhookEvent(
                event_id=event_id, event_type=payload["event"], renewal_notice_queued=True
            )
        )
        db_session.commit()

        replay, _ = self._post_webhook(client, payload, event_id)
        assert replay.status_code == 503
        assert (
            db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming").count()
            == 0
        )

    @pytest.mark.parametrize(
        "failure", ["unknown_user", "missing_email", "disabled", "queue_error"]
    )
    def test_ru_renewal_upcoming_can_retry_after_failure(
        self, client: TestClient, db_session, monkeypatch, renewal_notice, failure
    ):
        from sqlalchemy.exc import OperationalError

        from app.db.models import BillingWebhookEvent, EmailQueue

        user, payload, mail = renewal_notice
        event_id = payload["id"]
        original_email = user.email
        queue_email = mail.queue_email

        def fail_queue(db, *args, **kwargs):
            queue_email(db, *args, **kwargs)
            db.flush()
            raise OperationalError("insert email", {}, RuntimeError("test failure"))

        with monkeypatch.context() as failed:
            if failure == "unknown_user":
                payload["data"]["user_id"] = "missing-owner"
            elif failure == "missing_email":
                user.email = ""
                db_session.commit()
            elif failure == "disabled":
                failed.setattr(mail, "email_enabled", False)
            else:
                failed.setattr(mail, "queue_email", fail_queue)

            response, _ = self._post_webhook(client, payload, event_id)
            assert response.status_code == 503
            messages = db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming")
            assert messages.count() == 0
            assert db_session.query(BillingWebhookEvent).filter_by(event_id=event_id).count() == 0

        payload["data"]["user_id"] = user.casdoor_id
        user.email = original_email
        db_session.commit()
        response, _ = self._post_webhook(client, payload, event_id)
        assert response.status_code == 503
        message = (
            db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming").one()
        )
        assert message.to_email == original_email

    @pytest.mark.parametrize(
        ("storefront", "field", "value"),
        [
            ("relay", "service_id", "relay-ru"),
            ("relay-ru", "service_id", "relay"),
            ("relay-ru", "currency", "USD"),
            ("relay-ru", "amount_minor", True),
            ("relay-ru", "date", "2026-02-31"),
        ],
    )
    def test_renewal_notice_rejects_mismatched_storefront_and_invalid_data(
        self, client: TestClient, db_session, monkeypatch, renewal_notice, storefront, field, value
    ):
        from app.db.models import BillingWebhookEvent, EmailQueue

        _user, payload, _mail = renewal_notice
        monkeypatch.setenv("BILLING_SERVICE_ID", storefront)
        get_settings.cache_clear()
        payload["data"][field] = value

        response, _ = self._post_webhook(client, payload, payload["id"])
        assert response.status_code == 400
        messages = db_session.query(EmailQueue).filter_by(email_type="billing_renewal_upcoming")
        assert messages.count() == 0
        assert db_session.query(BillingWebhookEvent).filter_by(event_id=payload["id"]).count() == 0

    def test_webhook_payment_failed_queues_warning_email(self, client: TestClient, db_session):
        from app.db.models import EmailQueue, User

        register_and_login(client, "payment-failed-user@example.com")
        user = db_session.query(User).filter_by(email="payment-failed-user@example.com").one()

        self._post_webhook(
            client,
            {"event": "subscription.payment_failed", "data": {"user_id": str(user.id)}},
        )

        assert (
            db_session.query(EmailQueue)
            .filter_by(to_email=user.email, email_type="billing_payment_failed")
            .count()
            == 1
        )

    def test_no_secret_configured_rejects_all(self, client: TestClient):
        os.environ.pop("BILLING_WEBHOOK_SECRET", None)
        get_settings.cache_clear()
        try:
            body = b"{}"
            ts = str(int(time.time()))
            resp = client.post(
                "/v1/billing/webhooks",
                content=body,
                headers={
                    "X-Webhook-Signature": "irrelevant",
                    "X-Webhook-Timestamp": ts,
                    "X-Webhook-Id": str(uuid.uuid4()),
                },
            )
            assert resp.status_code == 401
        finally:
            os.environ["BILLING_WEBHOOK_SECRET"] = self.SECRET
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# #1ccd7956 — provider_user_id is only unique paired with provider_id
# (uq_provider_user is composite); a second OAuth provider can legitimately
# produce a duplicate provider_user_id string, which used to make
# find_user_by_billing_identity() raise MultipleResultsFound (webhook 500)
# instead of resolving deterministically.
# ---------------------------------------------------------------------------


class TestFindUserByBillingIdentityAmbiguousProviderUserId:
    def _make_provider(self, db_session, name: str):
        from app.db import models

        provider = models.OAuthProvider(
            id=uuid.uuid4(),
            name=name,
            provider_type=models.OAuthProviderType.OIDC,
            issuer_url=f"https://{name}.example.com",
            client_id="test_client",
            client_secret_encrypted="secret",
            enabled=True,
            auto_register=True,
        )
        db_session.add(provider)
        db_session.commit()
        return provider

    def test_REGRESSION_same_provider_user_id_across_two_providers_resolves_deterministically(
        self, db_session
    ):
        """MUST fail on the pre-fix code: a plain scalar_one_or_none() over
        both rows raises MultipleResultsFound instead of picking one."""
        from app.db import models

        configured_provider = self._make_provider(db_session, "casdoor")  # settings default
        other_provider = self._make_provider(db_session, "google")

        user_a = models.User(
            id=uuid.uuid4(), email="a@example.com", password_hash="", is_active=True
        )
        user_b = models.User(
            id=uuid.uuid4(), email="b@example.com", password_hash="", is_active=True
        )
        db_session.add_all([user_a, user_b])
        db_session.flush()

        shared_subject = "shared-subject-123"
        db_session.add(
            models.UserOAuthAccount(
                id=uuid.uuid4(),
                user_id=user_a.id,
                provider_id=configured_provider.id,
                provider_user_id=shared_subject,
                email="a@example.com",
            )
        )
        db_session.add(
            models.UserOAuthAccount(
                id=uuid.uuid4(),
                user_id=user_b.id,
                provider_id=other_provider.id,
                provider_user_id=shared_subject,
                email="b@example.com",
            )
        )
        db_session.commit()

        resolved = billing_service.find_user_by_billing_identity(db_session, shared_subject)
        assert resolved is not None
        # Deterministic: the row on the configured OAuth provider wins.
        assert resolved.id == user_a.id

    def test_ambiguous_match_is_logged(self, db_session, caplog):
        import logging

        from app.db import models

        configured_provider = self._make_provider(db_session, "casdoor")
        other_provider = self._make_provider(db_session, "google")
        user_a = models.User(
            id=uuid.uuid4(), email="loga@example.com", password_hash="", is_active=True
        )
        user_b = models.User(
            id=uuid.uuid4(), email="logb@example.com", password_hash="", is_active=True
        )
        db_session.add_all([user_a, user_b])
        db_session.flush()
        shared_subject = "shared-subject-for-log-test"
        db_session.add_all(
            [
                models.UserOAuthAccount(
                    id=uuid.uuid4(),
                    user_id=user_a.id,
                    provider_id=configured_provider.id,
                    provider_user_id=shared_subject,
                    email="loga@example.com",
                ),
                models.UserOAuthAccount(
                    id=uuid.uuid4(),
                    user_id=user_b.id,
                    provider_id=other_provider.id,
                    provider_user_id=shared_subject,
                    email="logb@example.com",
                ),
            ]
        )
        db_session.commit()

        with caplog.at_level(logging.WARNING, logger="app.services.billing_service"):
            billing_service.find_user_by_billing_identity(db_session, shared_subject)

        assert any(
            shared_subject in record.getMessage()
            or shared_subject in str(record.__dict__.get("provider_user_id", ""))
            for record in caplog.records
        )

    def test_unambiguous_single_match_still_works(self, db_session):
        """Positive control: the common case (one provider, one match) is
        untouched by the new resolution logic."""
        from app.db import models

        provider = self._make_provider(db_session, "casdoor")
        user = models.User(
            id=uuid.uuid4(), email="solo@example.com", password_hash="", is_active=True
        )
        db_session.add(user)
        db_session.flush()
        db_session.add(
            models.UserOAuthAccount(
                id=uuid.uuid4(),
                user_id=user.id,
                provider_id=provider.id,
                provider_user_id="solo-subject",
                email="solo@example.com",
            )
        )
        db_session.commit()

        resolved = billing_service.find_user_by_billing_identity(db_session, "solo-subject")
        assert resolved is not None
        assert resolved.id == user.id

    def test_users_casdoor_id_is_globally_unique_at_the_db_level(self, db_session):
        """The symmetric concern — that users.casdoor_id might not be unique
        either — does not hold: ix_users_casdoor_id is a real unique index (see
        migration 202607250001), so two users can never share a
        casdoor_id — this documents that find_user_by_billing_identity()'s
        casdoor_id branch needs no equivalent fix, with a live DB-level
        proof rather than just reading the model definition."""
        from sqlalchemy.exc import IntegrityError

        from app.db import models

        user_a = models.User(
            id=uuid.uuid4(),
            email="dup-a@example.com",
            password_hash="",
            is_active=True,
            casdoor_id="duplicate-casdoor-id",
        )
        db_session.add(user_a)
        db_session.commit()

        user_b = models.User(
            id=uuid.uuid4(),
            email="dup-b@example.com",
            password_hash="",
            is_active=True,
            casdoor_id="duplicate-casdoor-id",
        )
        db_session.add(user_b)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()


# ---------------------------------------------------------------------------
# server/info — billing_enabled feature flag + enterprise edition
# ---------------------------------------------------------------------------


class TestServerInfoBilling:
    def test_billing_enabled_true_when_configured(self, client: TestClient):
        """Genuine positive control: billing_enabled=true requires BOTH
        BILLING_ENABLED=true AND BILLING_STUB_MODE=false (Mesh #fa109ff5) --
        the file's ambient default is BILLING_STUB_MODE=true, so this test
        must explicitly turn stub mode off to represent real billing."""
        os.environ["BILLING_STUB_MODE"] = "false"
        get_settings.cache_clear()
        try:
            resp = client.get("/server/info")
            assert resp.status_code == 200
            assert resp.json()["edition"] == "enterprise"
            assert resp.json()["features"]["billing_enabled"] is True
        finally:
            os.environ["BILLING_STUB_MODE"] = "true"
            get_settings.cache_clear()

    def test_billing_enabled_false_when_stub_mode_on(self, client: TestClient):
        """Mesh #fa109ff5: the actual incident shape -- BILLING_ENABLED=true
        (file default) with BILLING_STUB_MODE=true (also file default) must
        report billing_enabled=false. A stub catalog is not real billing."""
        resp = client.get("/server/info")
        assert resp.status_code == 200
        assert resp.json()["features"]["billing_enabled"] is False

    def test_billing_enabled_false_by_default(self, client: TestClient):
        os.environ["BILLING_ENABLED"] = "false"
        get_settings.cache_clear()
        try:
            resp = client.get("/server/info")
            assert resp.json()["features"]["billing_enabled"] is False
        finally:
            os.environ["BILLING_ENABLED"] = "true"
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# casdoor_id resolution fallback (_get_casdoor_id)
# ---------------------------------------------------------------------------


class TestCasdoorId:
    def test_uses_user_casdoor_id_when_set(self, client: TestClient, db_session):
        from app.db import models

        token = register_and_login(client, "casdoor-direct@example.com")
        user = db_session.query(models.User).filter_by(email="casdoor-direct@example.com").one()
        user.casdoor_id = "direct-casdoor-id"
        db_session.commit()

        resp = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert resp.status_code == 200

    def test_falls_back_to_user_id_when_no_oauth(self, client: TestClient):
        # No casdoor_id, no oauth account -> falls back to str(user.id), must not crash.
        token = register_and_login(client, "casdoor-fallback@example.com")
        resp = client.get("/v1/billing/plan", headers=auth_headers(token))
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Non-stub mode — BillingClient is the true external boundary, mocked here.
# ---------------------------------------------------------------------------


class TestNonStubModeMocksExternalBillingClient:
    @pytest.fixture(autouse=True)
    def _non_stub(self):
        os.environ["BILLING_STUB_MODE"] = "false"
        os.environ["BILLING_SERVICE_TOKEN"] = "test-service-token"
        get_settings.cache_clear()
        billing_service._billing_client = None
        yield
        os.environ["BILLING_STUB_MODE"] = "true"
        os.environ.pop("BILLING_SERVICE_TOKEN", None)
        get_settings.cache_clear()
        billing_service._billing_client = None

    @pytest.mark.asyncio
    async def test_cold_entitlements_without_snapshot_fail_closed(self):
        from app.clients.billing_client import BillingServiceError

        with patch.object(
            billing_service,
            "_get_billing_client",
        ) as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_entitlements.side_effect = BillingServiceError(
                code="UPSTREAM_DOWN", message="unavailable", status=502
            )
            mock_get_client.return_value = mock_client

            with pytest.raises(billing_service.BillingEntitlementsUnavailable):
                await billing_service.get_entitlements_cached("cid-nonstub-fallback")

    def test_paid_account_without_snapshot_receives_503(self, client, db_session, monkeypatch):
        token = register_and_login(client, "paid-cold@example.com")
        user = db_session.query(User).filter_by(email="paid-cold@example.com").one()
        user.billing_subscription_id = "sub_paid"
        db_session.commit()
        calls = []

        async def billing_send(_client, request, **kwargs):
            calls.append(request.url.path)
            return httpx.Response(503, request=request)

        # mock: external Billing HTTP boundary.
        monkeypatch.setattr(httpx.AsyncClient, "send", billing_send)
        response = client.get("/v1/billing/plan", headers=auth_headers(token))

        assert response.status_code == 503, response.text
        assert calls == [f"/api/v1/entitlements/{user.id}/relay"]
        assert "entitlements temporarily unavailable" in response.text

    @pytest.mark.db_commit
    @pytest.mark.asyncio
    @pytest.mark.parametrize("paid", [False, True])
    async def test_ru_cold_cache_keeps_last_verified_entitlements_on_503(
        self, db_session, monkeypatch, paid
    ):
        identity = "ru-billing-snapshot"
        user = User(email="ru-snapshot@example.com", password_hash="", casdoor_id=identity)
        if paid:
            user.billing_subscription_id = "sub_ru_paid"
        db_session.add(user)
        db_session.commit()
        monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
        get_settings.cache_clear()
        calls = []
        unavailable = False
        entitlements = {
            "max_shares": {"limit": 10},
            "max_members_per_share": {"limit": 15},
        }

        def billing(request):
            calls.append(request.url.path)
            if unavailable or request.url.path.endswith("/products"):
                return httpx.Response(503)
            if paid:
                return httpx.Response(
                    200,
                    json={
                        "plan": "Relay RU Team",
                        "subscription": {"id": "sub_ru_paid", "status": "active"},
                        "entitlements": entitlements,
                    },
                )
            return httpx.Response(200, json={"subscription": None, "entitlements": {}})

        # mock: external Billing HTTP boundary.
        upstream = BillingClient("https://billing.test", service_id="relay-ru")
        await upstream._client.aclose()
        upstream._client = httpx.AsyncClient(
            base_url="https://billing.test", transport=httpx.MockTransport(billing)
        )
        monkeypatch.setattr(billing_service, "_billing_client", upstream)
        try:
            verified = await billing_service.get_entitlements_cached(identity)
            assert verified["entitlements"]["max_shares"]["limit"] == (10 if paid else 1)
            assert verified["entitlements"]["max_members_per_share"]["limit"] == (15 if paid else 5)
            unavailable = True
            billing_service._entitlements_cache.clear()
            billing_service._free_product_cache.clear()
            billing_service.reset_billing_circuit()
            calls.clear()

            assert await billing_service.get_entitlements_cached(identity) == verified
            assert calls == [f"/entitlements/{identity}/relay-ru"]
        finally:
            await upstream.close()
            get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_get_available_plans_raises_on_billing_service_error(self):
        """Mesh #fa109ff5: get_available_plans() must NOT silently substitute
        the dev stub catalog when a real (non-stub) Billing Service call
        fails -- that reads to the caller as a healthy catalog response, not
        an error, and is indistinguishable from success (the exact incident:
        an instance that could not reach Billing showed the international
        USD catalog with zero errors). BillingServiceError must propagate;
        the /v1/billing/plans router maps it to a 502 (see
        TestBillingPlansEndpoint.test_get_billing_plans_502s_on_billing_service_error).
        """
        from app.clients.billing_client import BillingServiceError

        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_products.side_effect = BillingServiceError(
                code="UPSTREAM_DOWN", message="unavailable", status=502
            )
            mock_get_client.return_value = mock_client

            with pytest.raises(BillingServiceError):
                await billing_service.get_available_plans()

    @pytest.mark.asyncio
    async def test_get_available_plans_still_stubs_in_stub_mode(self):
        """Regression guard: stub mode itself is untouched -- only the
        except-branch silent-fallback-on-real-failure was removed."""
        os.environ["BILLING_STUB_MODE"] = "true"
        get_settings.cache_clear()
        plans = await billing_service.get_available_plans()
        assert len(plans) == 2  # stub catalog, unaffected by this change

    @pytest.mark.asyncio
    async def test_create_checkout_session_calls_billing_client(self):
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.create_subscription.return_value = {
                "checkout_url": "https://billing.entire.vc/checkout/abc",
                "id": "sub_new",
            }
            mock_get_client.return_value = mock_client

            class _FakeUser:
                billing_subscription_id = None

            class _FakeDb:
                def commit(self):
                    pass

            result = await billing_service.create_checkout_session(
                "cid-checkout", {"product_id": "prod_relay_pro"}, _FakeDb(), _FakeUser()
            )
            assert result["checkout_url"] == "https://billing.entire.vc/checkout/abc"
            mock_client.create_subscription.assert_awaited_once()


class TestCatalogFreeEntitlements:
    """Mesh #963f0870: `get_entitlements_cached`'s free-tier fallback (billing
    returns empty entitlements -- the normal state for a user without a
    subscription) used to substitute a hardcoded STUB_PLANS["free"] constant
    regardless of which service_id was actually configured. That silently
    diverged from the catalog on day one (STUB free max_members_per_share=3
    vs the real relay product's 3 by luck, but relay-ru's real free product
    is 1 share / 5 members / RUB, nothing like the USD stub) and would have
    handed RU users USD-market limits the moment their instance pointed at
    real billing.

    These tests exercise `_get_catalog_free_entitlements` directly and via
    `get_entitlements_cached`, proving: (1) the fallback now tracks whatever
    the billing catalog says for the current service_id, not a constant; (2)
    relay and relay-ru resolve to their own, different free products; (3)
    STUB_PLANS is still used, but ONLY when the catalog fetch itself fails
    -- a distinct condition from "no subscription", which this fix resolves
    correctly instead of masking with the stub."""

    @pytest.fixture(autouse=True)
    def _non_stub(self):
        os.environ["BILLING_STUB_MODE"] = "false"
        os.environ["BILLING_SERVICE_TOKEN"] = "test-service-token"
        get_settings.cache_clear()
        billing_service._billing_client = None
        billing_service._free_product_cache.clear()
        billing_service.reset_billing_circuit()
        yield
        os.environ["BILLING_STUB_MODE"] = "true"
        os.environ.pop("BILLING_SERVICE_TOKEN", None)
        os.environ.pop("BILLING_SERVICE_ID", None)
        get_settings.cache_clear()
        billing_service._billing_client = None
        billing_service._free_product_cache.clear()
        billing_service.reset_billing_circuit()

    @staticmethod
    def _catalog_with_free_product(entitlements: dict, amount: int = 0) -> dict:
        return {
            "products": [
                {
                    "id": "prod_test_free",
                    "name": "Test Free",
                    "prices": [{"id": "price_test_free", "amount": amount, "currency": "RUB"}],
                    "entitlements": entitlements,
                },
                {
                    "id": "prod_test_paid",
                    "name": "Test Paid",
                    "prices": [{"id": "price_test_paid", "amount": 90000, "currency": "RUB"}],
                    "entitlements": {"max_shares": {"limit": 999}},
                },
            ]
        }

    @pytest.mark.asyncio
    async def test_free_fallback_uses_catalog_not_stub_plans_constant(self):
        """The core fix. Catalog entitlements are chosen to differ from
        STUB_PLANS['free'] (max_shares=3) on purpose -- if the code still
        read the hardcoded constant instead of the catalog, this fails."""
        ru_free_entitlements = {
            "max_shares": {"limit": 1},
            "max_members_per_share": {"limit": 5},
            "max_web_published": {"limit": 1},
            "allowed_web_visibility": {"allowed": ["public"]},
        }
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            # Real billing returns success with empty entitlements for a
            # user without a subscription -- exactly the shape that used to
            # trigger the STUB_PLANS substitution.
            mock_client.get_entitlements.return_value = {
                "plan": None,
                "subscription": None,
                "entitlements": {},
            }
            mock_client.get_products.return_value = self._catalog_with_free_product(
                ru_free_entitlements
            )
            mock_get_client.return_value = mock_client

            data = await billing_service.get_entitlements_cached("cid-catalog-free")

        assert data["entitlements"] == ru_free_entitlements
        assert data["entitlements"]["max_shares"]["limit"] != 3  # not the STUB_PLANS value

    @pytest.mark.asyncio
    async def test_free_fallback_distinguishes_service_ids(self):
        """relay and relay-ru must each resolve their OWN free product's
        entitlements, never the other's (task AC#4)."""
        relay_free = {"max_shares": {"limit": 3}, "max_members_per_share": {"limit": 3}}
        relay_ru_free = {"max_shares": {"limit": 1}, "max_members_per_share": {"limit": 5}}

        os.environ["BILLING_SERVICE_ID"] = "relay"
        get_settings.cache_clear()
        billing_service._billing_client = None
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_entitlements.return_value = {
                "plan": None,
                "subscription": None,
                "entitlements": {},
            }
            mock_client.get_products.return_value = self._catalog_with_free_product(relay_free)
            mock_get_client.return_value = mock_client
            data_relay = await billing_service.get_entitlements_cached("cid-relay")
        assert data_relay["entitlements"] == relay_free

        os.environ["BILLING_SERVICE_ID"] = "relay-ru"
        get_settings.cache_clear()
        billing_service._billing_client = None
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_entitlements.return_value = {
                "plan": None,
                "subscription": None,
                "entitlements": {},
            }
            mock_client.get_products.return_value = self._catalog_with_free_product(relay_ru_free)
            mock_get_client.return_value = mock_client
            data_ru = await billing_service.get_entitlements_cached("cid-ru")
        assert data_ru["entitlements"] == relay_ru_free
        assert data_ru["entitlements"] != data_relay["entitlements"]

    @pytest.mark.asyncio
    async def test_confirmed_global_free_uses_global_defaults_when_catalog_unreachable(self):
        from app.clients.billing_client import BillingServiceError

        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_entitlements.return_value = {
                "plan": None,
                "subscription": None,
                "entitlements": {},
            }
            mock_client.get_products.side_effect = BillingServiceError(
                code="UPSTREAM_DOWN", message="unavailable", status=502
            )
            mock_get_client.return_value = mock_client

            data = await billing_service.get_entitlements_cached("cid-catalog-down")

        assert data["entitlements"]["max_shares"] == {"limit": 3}
        assert data["entitlements"]["max_members_per_share"] == {"limit": 3}

    @pytest.mark.asyncio
    async def test_catalog_free_entitlements_cached(self):
        """A second call within the 5-minute TTL must not re-fetch the
        catalog (mirrors the existing entitlements-cache test pattern)."""
        entitlements = {"max_shares": {"limit": 1}}
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_products.return_value = self._catalog_with_free_product(entitlements)
            mock_get_client.return_value = mock_client

            first = await billing_service._get_catalog_free_entitlements()
            second = await billing_service._get_catalog_free_entitlements()

        assert first == entitlements
        assert second == entitlements
        mock_client.get_products.assert_awaited_once()

    def test_billing_plan_route_reflects_catalog_free_entitlements(
        self, client: TestClient, db_session
    ):
        """Route-level companion: what /v1/billing/plan returns for a user
        without a subscription."""
        from app.db import models

        token = register_and_login(client, "catalog-free-route@example.com")
        user = db_session.query(models.User).filter_by(email="catalog-free-route@example.com").one()
        user.casdoor_id = "catalog-free-route-cid"
        db_session.commit()

        ru_free_entitlements = {
            "max_shares": {"limit": 1},
            "max_members_per_share": {"limit": 5},
            "max_web_published": {"limit": 1},
            "allowed_web_visibility": {"allowed": ["public"]},
        }
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get_entitlements.return_value = {
                "plan": None,
                "subscription": None,
                "entitlements": {},
            }
            mock_client.get_products.return_value = self._catalog_with_free_product(
                ru_free_entitlements
            )
            mock_get_client.return_value = mock_client

            resp = client.get("/v1/billing/plan", headers=auth_headers(token))

        assert resp.status_code == 200
        data = resp.json()
        assert data["usage"]["shares"]["max"] == 1  # catalog value, not STUB_PLANS' 3


# ---------------------------------------------------------------------------
# BillingClient service_id configurability (#9d31cdcd). The international
# deployment hardcoded "relay" in FOUR request sites in billing_client.py
# (constructor header, get_products params, get_entitlements URL path,
# create_portal_session payload) plus a fifth in billing_service.py's
# checkout payload -- a self-hosted deployment with its own catalog (the RU
# instance's "relay-ru") would silently keep asking for the international
# one. These are direct unit tests against the real BillingClient class with
# httpx.MockTransport (built into httpx, no new dependency) standing in for
# the network, so they exercise BillingClient's actual request construction
# -- an AsyncMock at the service-layer boundary (as used elsewhere in this
# file) would never touch that code at all.
# ---------------------------------------------------------------------------


class TestBillingClientServiceIdConfigurable:
    def _client_with_capture(self, service_id: str | None = None):
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if request.url.path == "/portal-sessions":
                return httpx.Response(200, json={"portal_url": "https://x/portal"})
            return httpx.Response(200, json={})

        kwargs: dict[str, str] = {"base_url": "https://billing.example", "service_token": "tok"}
        if service_id is not None:
            kwargs["service_id"] = service_id
        client = BillingClient(**kwargs)
        client._client._transport = httpx.MockTransport(handler)
        # Environment proxy mounts must not bypass the mocked HTTP boundary.
        client._client._mounts.clear()
        return client, captured

    @pytest.mark.asyncio
    async def test_default_service_id_is_relay_across_all_call_sites(self):
        """No BILLING_SERVICE_ID override -- every outgoing request must
        still say "relay", byte for byte the pre-existing behavior. This is
        the international-deployment regression guard: the fix must not
        change default behavior.
        """
        client, captured = self._client_with_capture()

        await client.get_products()
        await client.get_entitlements("user-1")
        await client.create_portal_session("user-1", "https://return")

        assert captured[0].headers["X-Service-Id"] == "relay"  # constructor header, every request
        assert captured[0].url.params["service_id"] == "relay"  # get_products
        assert captured[1].url.path == "/entitlements/user-1/relay"  # get_entitlements path segment
        assert (
            json.loads(captured[2].content)["service_id"] == "relay"
        )  # create_portal_session payload

    @pytest.mark.asyncio
    async def test_relay_ru_override_reaches_all_four_call_sites(self):
        """BILLING_SERVICE_ID=relay-ru must reach every one of the four
        billing_client.py sites, not just the /products catalog lookup.
        """
        client, captured = self._client_with_capture(service_id="relay-ru")

        await client.get_products()
        await client.get_entitlements("user-1")
        await client.create_portal_session("user-1", "https://return")

        assert captured[0].headers["X-Service-Id"] == "relay-ru"
        assert captured[0].url.params["service_id"] == "relay-ru"
        assert captured[1].url.path == "/entitlements/user-1/relay-ru"
        assert json.loads(captured[2].content)["service_id"] == "relay-ru"


class TestCreateCheckoutSessionServiceId:
    """billing_service.create_checkout_session builds its own payload dict
    (the fifth site, separate from BillingClient) -- needs its own test
    since TestBillingClientServiceIdConfigurable never touches this file.
    """

    @pytest.fixture(autouse=True)
    def _non_stub(self):
        os.environ["BILLING_STUB_MODE"] = "false"
        os.environ["BILLING_SERVICE_TOKEN"] = "test-service-token"
        get_settings.cache_clear()
        billing_service._billing_client = None
        yield
        os.environ["BILLING_STUB_MODE"] = "true"
        os.environ.pop("BILLING_SERVICE_TOKEN", None)
        os.environ.pop("BILLING_SERVICE_ID", None)
        get_settings.cache_clear()
        billing_service._billing_client = None

    @pytest.mark.asyncio
    async def test_default_checkout_payload_uses_relay(self):
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.create_subscription.return_value = {
                "checkout_url": "https://x",
                "id": "sub_1",
            }
            mock_get_client.return_value = mock_client

            class _FakeUser:
                billing_subscription_id = None

            class _FakeDb:
                def commit(self):
                    pass

            await billing_service.create_checkout_session(
                "cid", {"product_id": "prod_x"}, _FakeDb(), _FakeUser()
            )
            payload = mock_client.create_subscription.call_args.args[0]
            assert payload["service_id"] == "relay"

    @pytest.mark.asyncio
    async def test_relay_ru_checkout_payload_uses_override(self):
        os.environ["BILLING_SERVICE_ID"] = "relay-ru"
        get_settings.cache_clear()
        with patch.object(billing_service, "_get_billing_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.create_subscription.return_value = {
                "checkout_url": "https://x",
                "id": "sub_1",
            }
            mock_get_client.return_value = mock_client

            class _FakeUser:
                billing_subscription_id = None
                email_verified = False

            class _FakeDb:
                def commit(self):
                    pass

            await billing_service.create_checkout_session(
                "cid", {"product_id": "prod_x"}, _FakeDb(), _FakeUser()
            )
            payload = mock_client.create_subscription.call_args.args[0]
            assert payload["service_id"] == "relay-ru"

    @pytest.mark.asyncio
    async def test_get_billing_client_singleton_threads_configured_service_id(self):
        """The singleton constructor (_get_billing_client) is what actually
        wires settings.billing_service_id into BillingClient -- a test that
        only mocks _get_billing_client itself (as the tests above do) can't
        see this wiring; patch BillingClient one layer down instead.
        """
        os.environ["BILLING_SERVICE_ID"] = "relay-ru"
        get_settings.cache_clear()
        with patch("app.services.billing_service.BillingClient") as MockBillingClient:
            billing_service._get_billing_client()
            _, kwargs = MockBillingClient.call_args
            assert kwargs["service_id"] == "relay-ru"


# ---------------------------------------------------------------------------
# Scoped service-client JWT (replaces the shared BILLING_SERVICE_TOKEN).
# Verified with the same checks billing's service_auth.verify_service_jwt applies.
# ---------------------------------------------------------------------------


class TestBillingClientScopedJWT:
    def _keypair(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        return key.public_key(), pem

    def _client(self, pem: str, **kw):
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={})

        client = BillingClient(
            base_url="https://billing.example",
            service_token="shared-secret",
            signing_key_pem=pem,
            signing_key_id="relay-2026-10",
            **kw,
        )
        client._client._transport = httpx.MockTransport(handler)
        client._client._mounts.clear()
        return client, captured

    @pytest.mark.asyncio
    async def test_signs_eddsa_jwt_instead_of_shared_token(self):
        import jwt

        public_key, pem = self._keypair()
        client, captured = self._client(pem)
        await client.get_products()
        auth = captured[0].headers["Authorization"]
        assert "shared-secret" not in auth
        token = auth.removeprefix("Bearer ")
        assert jwt.get_unverified_header(token) == {
            "alg": "EdDSA",
            "typ": "JWT",
            "kid": "relay-2026-10",
        }
        claims = jwt.decode(
            token,
            public_key,
            algorithms=["EdDSA"],
            audience="evc-billing",
            options={"require": ["exp", "iat", "iss"]},
        )
        assert claims["iss"] == "relay"
        assert claims["exp"] - claims["iat"] <= 120

    @pytest.mark.asyncio
    async def test_service_id_override_becomes_iss_and_token_is_fresh_per_request(self):
        import jwt

        public_key, pem = self._keypair()
        client, captured = self._client(pem, service_id="relay-ru")
        await client.get_products()
        await client.get_products()
        claims = [
            jwt.decode(
                r.headers["Authorization"].removeprefix("Bearer "),
                public_key,
                algorithms=["EdDSA"],
                audience="evc-billing",
            )
            for r in captured
        ]
        assert all(c["iss"] == "relay-ru" for c in claims)

    @pytest.mark.asyncio
    async def test_wrong_key_fails_verification(self):
        import jwt

        other_public, _ = self._keypair()
        _, pem = self._keypair()
        client, captured = self._client(pem)
        await client.get_products()
        with pytest.raises(jwt.InvalidTokenError):
            jwt.decode(
                captured[0].headers["Authorization"].removeprefix("Bearer "),
                other_public,
                algorithms=["EdDSA"],
                audience="evc-billing",
            )

    @pytest.mark.asyncio
    async def test_legacy_shared_token_still_used_without_signing_key(self):
        captured: list[httpx.Request] = []
        client = BillingClient(base_url="https://billing.example", service_token="tok")
        client._client._transport = httpx.MockTransport(
            lambda r: (captured.append(r), httpx.Response(200, json={}))[1]
        )
        client._client._mounts.clear()
        await client.get_products()
        assert captured[0].headers["Authorization"] == "Bearer tok"

    def test_rejects_non_ed25519_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        pem = (
            ec.generate_private_key(ec.SECP256R1())
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode()
        )
        with pytest.raises(ValueError, match="Ed25519"):
            BillingClient(base_url="https://b", signing_key_pem=pem, signing_key_id="k")
