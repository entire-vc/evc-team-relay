"""Exercise the SaaS hooks through control-plane routes and capture at the HTTP boundary."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core import security
from app.core.config import get_settings
from app.db import models, session
from app.services import oauth_service, posthog_service

pytestmark = pytest.mark.db_commit
_CAPTURE = "https://eu.i.posthog.com/capture/"
_WEBHOOK_SECRET = "disposable-billing-webhook-test"
_COMMON_PROPERTIES = {
    "distinct_id",
    "service_id",
    "storefront",
    "plan_tier",
    "utm_campaign",
    "is_test",
    "$process_person_profile",
    "$geoip_disable",
}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    # The telemetry worker needs its own committed connection.
    url = os.environ.get("FAULT_TEST_DATABASE_URL") or f"sqlite+pysqlite:///{tmp_path}/tr.db"
    engine = create_engine(url)
    monkeypatch.setattr(session, "_engine", engine)
    monkeypatch.setattr(session, "_SessionLocal", sessionmaker(bind=engine, autoflush=False))
    yield engine
    engine.dispose()


@pytest.fixture
def client(client):
    client.app.dependency_overrides.pop(session.get_db)
    return client


@pytest.fixture
def db_session(engine):
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        yield db


@pytest.fixture
def captures(monkeypatch, engine):
    settings = {
        "POSTHOG_TELEMETRY_ENABLED": "true",
        "POSTHOG_API_KEY": "phc_disposable_test",
        "BILLING_STUB_MODE": "false",
        "BILLING_ENABLED": "false",
        "BILLING_SERVICE_ID": "relay",
        "BILLING_WEBHOOK_SECRET": _WEBHOOK_SECRET,
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    received = []
    actual_send = httpx.Client.send

    def send(client, request, **kwargs):
        if str(request.url) != _CAPTURE:
            return actual_send(client, request, **kwargs)
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"status": 1}, request=request)

    # mock: external boundary — capture outgoing PostHog payloads without network calls.
    monkeypatch.setattr(httpx.Client, "send", send)
    yield received
    _drain()
    get_settings.cache_clear()


def _drain():
    with httpx.Client(timeout=3.0, trust_env=False) as client:
        while posthog_service.process_outbox(client) == 32:
            pass


def _auth(user_id):
    return {"Authorization": f"Bearer {security.create_access_token(str(user_id))}"}


def _register(client, campaign=None, *, discard_signup_in=None):
    admin = client.post(
        "/auth/login",
        json={"email": "bootstrap@example.com", "password": "super-secret"},
    )
    assert admin.status_code == 200, admin.text
    result = client.post(
        "/auth/register",
        headers={"Authorization": f"Bearer {admin.json()['access_token']}"},
        json={
            "email": "notes-owner@example.com",
            "password": "some-password",
            "utm_campaign": campaign,
        },
    )
    assert result.status_code == 201, result.text
    if discard_signup_in is not None:
        _drain()
        discard_signup_in.clear()
    return result.json()["id"]


def _user(db, email):
    user = models.User(email=email, password_hash="")
    db.add(user)
    db.commit()
    return user.id


def _create_share(client, user_id, path="private-note.md", **fields):
    response = client.post(
        "/shares",
        headers=_auth(user_id)
        | {"User-Agent": "private-user-agent", "X-Forwarded-For": "192.0.2.50"},
        json={"path": path, "kind": "doc"} | fields,
    )
    assert response.status_code == 201, response.text
    _drain()
    return response.json()["id"]


def _member(client, owner_id, member_id, share_id):
    result = client.post(
        f"/shares/{share_id}/members",
        headers=_auth(owner_id),
        json={"user_id": str(member_id), "role": "viewer"},
    )
    assert result.status_code == 201, result.text
    _drain()


def _event(capture, user_id, **extra):
    assert set(capture) == {"api_key", "event", "properties", "uuid", "timestamp"}
    assert uuid.UUID(capture["uuid"]).version == 4
    assert datetime.fromisoformat(capture["timestamp"]).utcoffset() == timedelta(0)
    assert capture["api_key"] == "phc_disposable_test"
    props = capture["properties"]
    assert set(props) == _COMMON_PROPERTIES | extra.keys()
    assert props["distinct_id"] == str(user_id)
    assert props["service_id"] == "team-relay"
    assert props["$process_person_profile"] is False
    assert props["$geoip_disable"] is True
    assert props["is_test"] in (True, False) and isinstance(props["is_test"], bool)
    for key, value in extra.items():
        assert props[key] == value
    return props


@pytest.mark.parametrize("second_member_via_invite", [False, True])
def test_activation_both_member_paths(client, db_session, captures, second_member_via_invite):
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    owner = db_session.get(models.User, uuid.UUID(owner_id))
    owner.casdoor_id = "private-casdoor-subject"
    db_session.commit()
    assert owner.utm_campaign == "localsync"
    share_id = _create_share(client, owner_id)
    _create_share(client, owner_id, "another-note.md")
    assert len(captures) == 1

    first = _user(db_session, "first-member@example.com")
    second = _user(db_session, "second-member@example.com")
    _member(client, owner_id, first, share_id)
    assert len(captures) == 1
    if second_member_via_invite:
        invite = client.post(f"/shares/{share_id}/invites", headers=_auth(owner_id), json={})
        assert invite.status_code == 201, invite.text
        target = f"/invite/{invite.json()['token']}/redeem"
        for _ in range(2):
            redeemed = client.post(target, headers=_auth(second))
            assert redeemed.status_code == 200, redeemed.text
            _drain()
    else:
        _member(client, owner_id, second, share_id)
        _member(client, owner_id, second, share_id)
    assert [row["event"] for row in captures] == ["saas_account_activated"] * 2
    for row, step in zip(captures, ("first_share", "second_member"), strict=True):
        props = _event(row, owner_id, activation_step=step)
        assert props["utm_campaign"] == "localsync"
        assert props["storefront"] == "global"
        assert props["plan_tier"] == "free"
        assert props["is_test"] is False
    serialized = json.dumps(captures)
    for private in (
        owner.email,
        owner.casdoor_id,
        str(first),
        str(second),
        share_id,
        "private-note.md",
        "192.0.2.50",
        "private-user-agent",
    ):
        assert private not in serialized


def test_signup_does_not_require_a_share(client, captures):
    owner_id = _register(client, "localsync")
    _drain()

    assert [row["event"] for row in captures] == ["signup"]
    assert _event(captures[0], owner_id)["utm_campaign"] == "localsync"


@pytest.mark.parametrize("failure", ["500", "timeout"])
def test_failed_capture_is_retried_with_same_event_uuid(
    client, db_session, captures, monkeypatch, failure
):
    owner_id = uuid.UUID(_register(client))
    attempts = []

    def capture(_client, request, **kwargs):
        attempts.append(json.loads(request.content))
        if len(attempts) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("capture timed out", request=request)
            return httpx.Response(500, request=request)
        return httpx.Response(200, request=request)

    # mock: external PostHog HTTP boundary.
    monkeypatch.setattr(httpx.Client, "send", capture)
    _drain()
    job = db_session.scalar(select(models.SaaSTelemetryOutbox))
    assert job is not None and job.attempts == 1
    state = db_session.scalar(select(models.SaaSTelemetryState))
    assert state is None or "signup" not in state.data
    _drain()
    assert len(attempts) == 1

    job.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    _drain()
    db_session.expire_all()

    assert attempts[0] == attempts[1]
    assert _event(attempts[1], owner_id)["utm_campaign"] == "none"
    assert db_session.scalar(select(models.SaaSTelemetryOutbox)) is None
    assert db_session.scalar(select(models.SaaSTelemetryState)).data["signup"] is True

    posthog_service.track_signup(db_session, owner_id)
    db_session.commit()
    _drain()
    assert len(attempts) == 2


def test_active_sync_days_require_content_changes(client, captures, monkeypatch):
    from app.api.routers import shares

    owner_id = _register(client, "user@example.com", discard_signup_in=captures)
    share_id = _create_share(client, owner_id, kind="folder")
    assert captures[0]["properties"]["utm_campaign"] == "none"
    captures.clear()
    headers = _auth(owner_id)
    start = datetime.now(timezone.utc).replace(hour=12)
    # mock: external object storage boundary.
    monkeypatch.setattr(shares, "_put_sync_object", lambda *args: None)

    token = client.post(
        "/tokens/relay",
        headers=headers,
        json={"share_id": share_id, "doc_id": share_id, "mode": "read"},
    )
    assert token.status_code == 200, token.text
    _drain()
    assert captures == []

    def write(body, condition):
        result = client.put(
            f"/v1/shares/{share_id}/sync-write",
            params={"path": "entry.md"},
            headers=headers | {"Content-Type": "text/markdown"} | condition,
            content=body,
        )
        assert result.status_code in (200, 201), result.text
        _drain()

    precondition = {"If-None-Match": "*"}
    for day in range(31):
        # mock: clock — simulate different UTC dates without waiting a month.
        monkeypatch.setattr(security, "utcnow", lambda day=day: start + timedelta(days=day))
        if day == 1:
            write(b"another change on day zero", precondition)
            assert len(captures) == 1
            continue
        body = f"day {day}".encode()
        write(body, precondition)
        precondition = {"If-Match": hashlib.sha256(body).hexdigest()}
        if day == 0:
            write(b"another change on day zero", precondition)
            precondition = {"If-Match": hashlib.sha256(b"another change on day zero").hexdigest()}
        if day == 6:
            assert len(captures) == 1
        if day == 29:
            assert len(captures) == 2

    assert [row["event"] for row in captures] == ["saas_usage_milestone"] * 3
    for row, bucket in zip(captures, (1, 7, 30), strict=True):
        _event(row, owner_id, milestone_type="active_sync_days", count_bucket=bucket)


def test_published_folder_sync_records_a_changed_day(client, captures, monkeypatch):
    monkeypatch.setenv("WEB_PUBLISH_DOMAIN", "docs.test.com")
    get_settings.cache_clear()
    owner_id = _register(client, discard_signup_in=captures)
    _create_share(
        client,
        owner_id,
        kind="folder",
        web_published=True,
        web_slug="relay-changes",
    )
    captures.clear()
    response = client.post(
        "/v1/web/shares/relay-changes/files",
        params={"path": "entry.md"},
        headers=_auth(owner_id),
        json={"content": "first content"},
    )
    assert response.status_code == 200, response.text
    _drain()
    assert [row["event"] for row in captures] == ["saas_usage_milestone"]
    _event(captures[0], owner_id, milestone_type="active_sync_days", count_bucket=1)


@pytest.mark.parametrize("use_patch_and_invite", [False, True])
def test_quota_thresholds_and_storage_buckets(
    client, db_session, captures, monkeypatch, use_patch_and_invite
):
    from app.clients import storage_client

    owner_id = _register(client, discard_signup_in=captures)
    shares = [
        _create_share(client, owner_id, f"published-{n}.md", web_published=True) for n in range(3)
    ]
    for n in range(3):
        _member(client, owner_id, _user(db_session, f"member-{n}@example.com"), shares[0])
    captures.clear()

    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("MINIO_ACCESS_KEY", "fake-minio")
    get_settings.cache_clear()

    max_storage = 100 * 1024**2
    size = max_storage * 8 // 10
    actual_send = httpx.AsyncClient.send

    async def billing_send(client, request, **kwargs):
        if not request.url.path.startswith("/api/v1/entitlements/"):
            return await actual_send(client, request, **kwargs)
        return httpx.Response(
            200,
            json={
                "plan": "Relay Builder",
                "entitlements": {
                    "max_shares": {"limit": 5},
                    "max_web_published": {"limit": 5},
                    "max_members_per_share": {"limit": 5},
                    "max_storage_bytes": {"limit": max_storage},
                    "allowed_web_visibility": {"allowed": ["private"]},
                },
            },
            request=request,
        )

    # mock: external boundary — use the real billing client against a fixture response.
    monkeypatch.setattr(httpx.AsyncClient, "send", billing_send)
    # mock: external boundary — supply the object store's measured size for one prefix.
    monkeypatch.setattr(
        storage_client,
        "get_objects_size",
        lambda prefix: size if prefix == f"{shares[0]}/" else 0,
    )
    headers = _auth(owner_id)
    fourth = _create_share(client, owner_id, "fourth.md", web_published=not use_patch_and_invite)
    if use_patch_and_invite:
        published = client.patch(f"/shares/{fourth}", json={"web_published": True}, headers=headers)
        assert published.status_code == 200, published.text
        _drain()
    assert [
        (row["properties"]["quota_type"], row["properties"]["threshold_pct"]) for row in captures
    ] == [("max_shares", 80), ("max_web_published", 80)]
    _create_share(client, owner_id, "fifth.md", web_published=True)
    assert len(captures) == 2
    blocked_share = client.post(
        "/shares", json={"path": "sixth.md", "kind": "doc"}, headers=headers
    )
    assert blocked_share.status_code == 403, blocked_share.text
    # The creation path checks max_shares first. Exercise publication separately.
    unpublished = client.patch(
        f"/shares/{shares[1]}", json={"web_published": False}, headers=headers
    )
    assert unpublished.status_code == 200, unpublished.text
    published = client.patch(f"/shares/{shares[1]}", json={"web_published": True}, headers=headers)
    assert published.status_code == 200, published.text
    # A sixth owned share predates enabling limits (possible after a plan change).
    old_share = models.Share(
        kind=models.ShareKind.DOC,
        path="old.md",
        owner_user_id=uuid.UUID(owner_id),
        visibility=models.ShareVisibility.PRIVATE,
    )
    db_session.add(old_share)
    db_session.commit()
    blocked_publish = client.patch(
        f"/shares/{old_share.id}", json={"web_published": True}, headers=headers
    )
    assert blocked_publish.status_code == 403, blocked_publish.text

    fourth_member = _user(db_session, "fourth@example.com")
    invalid_member = client.post(
        f"/shares/{shares[0]}/members",
        json={"user_id": str(uuid.uuid4()), "role": "viewer"},
        headers=headers,
    )
    assert invalid_member.status_code == 404, invalid_member.text
    _drain()
    assert all(row["properties"]["quota_type"] != "max_members_per_share" for row in captures)
    if use_patch_and_invite:
        invite = client.post(f"/shares/{shares[0]}/invites", headers=headers, json={})
        assert invite.status_code == 201, invite.text
        redeemed = client.post(
            f"/invite/{invite.json()['token']}/redeem", headers=_auth(fourth_member)
        )
        assert redeemed.status_code == 200, redeemed.text
        _drain()
    else:
        _member(client, owner_id, fourth_member, shares[0])
    _event(captures[-1], owner_id, quota_type="max_members_per_share", threshold_pct=80)
    before_fifth_member = len(captures)
    fifth_member = _user(db_session, "fifth@example.com")
    _member(client, owner_id, fifth_member, shares[0])
    assert len(captures) == before_fifth_member
    sixth = _user(db_session, "sixth@example.com")
    blocked_member = client.post(
        f"/shares/{shares[0]}/members",
        json={"user_id": str(sixth), "role": "viewer"},
        headers=headers,
    )
    assert blocked_member.status_code == 403, blocked_member.text
    plan = client.get("/v1/billing/plan", headers=headers)
    assert plan.status_code == 200 and plan.json()["usage"]["storage"]["current"] == size
    _drain()
    size = max_storage
    from app.services import usage_service

    usage_service._storage_cache.pop(owner_id)
    plan = client.get("/v1/billing/plan", headers=headers)
    assert plan.status_code == 200 and plan.json()["usage"]["storage"]["current"] == size
    _drain()

    observed_quotas = []
    buckets = []
    for row in captures:
        props = row["properties"]
        assert props["plan_tier"] == "builder"
        if row["event"] == "saas_quota_hit":
            key = props["quota_type"]
            threshold = props["threshold_pct"]
            _event(row, owner_id, quota_type=key, threshold_pct=threshold)
            observed_quotas.append((key, threshold))
        else:
            assert row["event"] == "saas_usage_milestone"
            bucket = props["count_bucket"]
            _event(row, owner_id, milestone_type="storage_bucket", count_bucket=bucket)
            buckets.append(bucket)
    assert sorted(observed_quotas) == sorted(
        (key, pct)
        for key in ("max_shares", "max_members_per_share", "max_web_published", "max_storage_bytes")
        for pct in (80, 100)
    )
    assert buckets == ["lt_100_mib", "100_mib_to_1_gib"]


def _signed_webhook(client, body, event_id):
    raw = json.dumps(body)
    ts = str(int(time.time()))
    signature = hmac.new(
        _WEBHOOK_SECRET.encode(), f"{ts}.{raw}".encode(), hashlib.sha256
    ).hexdigest()
    result = client.post(
        "/v1/billing/webhooks",
        content=raw,
        headers={
            "X-Webhook-Signature": signature,
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Id": event_id,
        },
    )
    assert result.status_code == 200, result.text
    _drain()
    return result.json()


@pytest.mark.parametrize(
    "billing_fields", [{"plan": "Relay Builder"}, {"product_id": "prod_relay_ru_team"}]
)
def test_b2b_lifecycle_resolves_tier_without_entitlements_cache(
    client, captures, monkeypatch, billing_fields
):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    subscription_id = "private-subscription"
    actual_send = httpx.AsyncClient.send
    billing_reads = []

    async def billing_send(client, request, **kwargs):
        if request.url.path != f"/api/v1/subscriptions/{subscription_id}":
            return await actual_send(client, request, **kwargs)
        billing_reads.append(request.method)
        return httpx.Response(200, json={"id": subscription_id, **billing_fields}, request=request)

    # mock: external Billing read for an activation without product information.
    monkeypatch.setattr(httpx.AsyncClient, "send", billing_send)
    event_id = "minimal-b2b-activation"
    _signed_webhook(
        client,
        {
            "id": event_id,
            "source": "b2b_invoice",
            "event": "subscription.activated",
            "data": {"user_id": owner_id, "subscription_id": subscription_id},
            "metadata": {"test_grant": True},
        },
        event_id,
    )
    assert len(captures) == 1
    props = _event(
        captures[0],
        owner_id,
        from_state="free",
        to_state="active",
        reason_code="subscription_started",
    )
    assert (props["plan_tier"], props["is_test"], props["utm_campaign"]) == (
        "builder",
        True,
        "localsync",
    )
    assert billing_reads == ["GET"]
    assert subscription_id not in json.dumps(captures)


def test_lifecycle_does_not_inherit_grant_or_apply_late_event_from_previous_subscription(
    client, captures, monkeypatch
):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)

    def notify(suffix, subscription_id, action, **extra):
        _signed_webhook(
            client,
            {
                "event": f"subscription.{action}",
                "data": {"user_id": owner_id, "subscription_id": subscription_id, **extra},
            },
            f"rotation-{suffix}",
        )

    notify(
        "start-a",
        "private-a",
        "activated",
        product_id="prod_relay_builder",
        metadata={"test_grant": True},
    )
    notify("expire-a", "private-a", "expired", product_id="prod_relay_builder")
    notify("start-b", "private-b", "activated", product_id="prod_relay_pro")
    notify("late-a", "private-a", "cancelled", product_id="prod_relay_builder")
    notify("cancel-b", "private-b", "cancelled", product_id="prod_relay_pro")
    assert [
        (p["from_state"], p["to_state"], p["plan_tier"], p["is_test"])
        for p in (capture["properties"] for capture in captures)
    ] == [
        ("free", "active", "builder", True),
        ("active", "expired", "builder", True),
        ("free", "active", "builder", False),
        ("active", "cancelled", "builder", False),
    ]


def test_paid_checkout_waits_for_activation_without_replacing_subscription_scope(
    client, captures, monkeypatch
):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    previous = {
        "user_id": owner_id,
        "subscription_id": "previous-subscription",
        "product_id": "prod_relay_builder",
        "metadata": {"test_grant": True},
    }
    replacement = {
        "user_id": owner_id,
        "subscription_id": "new-subscription",
        "product_id": "prod_relay_pro",
    }
    _signed_webhook(client, {"event": "subscription.activated", "data": previous}, "prior-active")
    _signed_webhook(
        client,
        {"event": "subscription.created", "data": replacement | {"status": "created"}},
        "checkout-created",
    )
    assert len(captures) == 1
    _signed_webhook(client, {"event": "subscription.cancelled", "data": previous}, "prior-ended")
    assert captures[-1]["properties"]["to_state"] == "cancelled"
    _signed_webhook(
        client,
        {"event": "subscription.activated", "data": replacement | {"status": "active"}},
        "checkout-paid",
    )
    assert len(captures) == 3
    props = _event(
        captures[-1],
        owner_id,
        from_state="free",
        to_state="active",
        reason_code="subscription_started",
    )
    assert (props["plan_tier"], props["is_test"]) == ("builder", False)


@pytest.mark.parametrize(("status", "state"), [("active", "active"), ("trialing", "trial")])
def test_lifecycle_created_with_immediate_access(client, captures, monkeypatch, status, state):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    owner_id = _register(client, discard_signup_in=captures)
    data = {
        "user_id": owner_id,
        "subscription_id": "immediate-subscription",
        "product_id": "prod_relay_free",
        "status": status,
    }
    for action in ("created", "activated"):
        _signed_webhook(client, {"event": f"subscription.{action}", "data": data}, action)
    assert len(captures) == 1
    _event(
        captures[0], owner_id, from_state="free", to_state=state, reason_code="subscription_started"
    )


@pytest.mark.parametrize("has_subscription_snapshot", [False, True])
def test_first_share_distinguishes_no_subscription_from_missing_assignment(
    client, captures, monkeypatch, has_subscription_snapshot
):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    data = {
        "user_id": owner_id,
        "subscription_id": "expired-test-grant",
        "product_id": "prod_relay_builder",
        "metadata": {"test_grant": True},
    }
    for action in ("activated", "expired"):
        _signed_webhook(client, {"event": f"subscription.{action}", "data": data}, action)
    actual_send = httpx.AsyncClient.send

    async def billing_send(client, request, **kwargs):
        if not request.url.path.startswith("/api/v1/entitlements/"):
            return await actual_send(client, request, **kwargs)
        result = {"plan": "free", "entitlements": {"max_shares": {"limit": 5}}}
        if has_subscription_snapshot:
            result.update(subscription=None, subscription_id=None)
        return httpx.Response(200, json=result, request=request)

    # mock: standard Billing response at the entitlement HTTP boundary.
    monkeypatch.setattr(httpx.AsyncClient, "send", billing_send)
    _create_share(client, owner_id)
    assert [row["event"] for row in captures] == ["saas_lifecycle_changed"] * 2 + [
        "saas_account_activated"
    ]
    props = _event(captures[-1], owner_id, activation_step="first_share")
    assert (props["plan_tier"], props["is_test"]) == ("free", not has_subscription_snapshot)


@pytest.mark.parametrize("b2b", [False, True])
def test_signed_billing_lifecycle_and_test_grant(client, captures, monkeypatch, b2b):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("BILLING_SERVICE_ID", "relay-ru")
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    data = {
        "user_id": owner_id,
        "product_id": "prod_relay_builder",
        "subscription_id": "private-billing-id",
    }
    transitions = [
        ("subscription.activated", {}, "free", "active", "subscription_started"),
        (
            "subscription.updated",
            {"cancel_at_period_end": True},
            "active",
            "cancel_scheduled",
            "cancellation_scheduled",
        ),
        (
            "subscription.updated",
            {"cancel_at_period_end": False},
            "cancel_scheduled",
            "active",
            "cancellation_reversed",
        ),
        ("subscription.payment_failed", {}, "active", "past_due", "renewal_failed"),
        ("subscription.cancelled", {}, "past_due", "cancelled", "subscription_cancelled"),
        ("subscription.expired", {}, "cancelled", "expired", "subscription_expired"),
    ]
    for idx, (event_type, extra, from_state, to_state, reason) in enumerate(transitions):
        event_id = f"synthetic-{idx}"
        payload = {"event": event_type, "data": data | extra}
        if idx == 0:
            payload["metadata"] = {"test_grant": True, "email": "billing-private@example.com"}
            if b2b:
                payload |= {"id": event_id, "source": "b2b_invoice"}
        _signed_webhook(client, payload, event_id)
        _signed_webhook(client, payload, event_id)
        assert len(captures) == idx + 1
        assert captures[-1]["event"] == "saas_lifecycle_changed"
        props = _event(
            captures[-1], owner_id, from_state=from_state, to_state=to_state, reason_code=reason
        )
        assert (
            props["storefront"],
            props["plan_tier"],
            props["utm_campaign"],
            props["is_test"],
        ) == ("ru", "builder", "localsync", True)
        assert "private" not in json.dumps(captures[-1])


@pytest.mark.parametrize(
    ("service_id", "storefront", "product_id"),
    [
        ("relay", "global", "prod_relay_pro"),
        ("relay", "global", "prod_relay_builder"),
        ("relay-ru", "ru", "prod_relay_ru_team"),
    ],
)
@pytest.mark.parametrize(("action", "test_grant"), [("created", True), ("activated", False)])
def test_billing_subscription_marker_contract(
    client, captures, monkeypatch, service_id, storefront, product_id, action, test_grant
):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    monkeypatch.setenv("BILLING_SERVICE_ID", service_id)
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    data = {
        "user_id": owner_id,
        "subscription_id": "private-billing-subscription",
        "service_id": service_id,
        "product_id": product_id,
        "status": "active",
        "metadata": {"test_grant": test_grant},
    }
    _signed_webhook(client, {"event": f"subscription.{action}", "data": data}, "billing-marker")
    assert [row["event"] for row in captures] == ["saas_lifecycle_changed"]
    props = _event(
        captures[0],
        owner_id,
        from_state="free",
        to_state="active",
        reason_code="subscription_started",
    )
    assert (props["storefront"], props["plan_tier"], props["utm_campaign"]) == (
        storefront,
        "builder",
        "localsync",
    )
    assert props["is_test"] is test_grant


@pytest.mark.parametrize(
    ("flag", "key"),
    [("false", "phc_disposable_test"), ("true", ""), ("true", " ")],
)
def test_disabled_and_empty_key_send_nothing(client, db_session, captures, monkeypatch, flag, key):
    monkeypatch.setenv("POSTHOG_TELEMETRY_ENABLED", flag)
    monkeypatch.setenv("POSTHOG_API_KEY", key)
    get_settings.cache_clear()
    owner_id = _register(client, "localsync", discard_signup_in=captures)
    share_id = _create_share(client, owner_id)
    assert (
        client.post(
            "/tokens/relay",
            headers=_auth(owner_id),
            json={"share_id": share_id, "doc_id": share_id, "mode": "read"},
        ).status_code
        == 200
    )
    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    _signed_webhook(
        client, {"event": "subscription.activated", "data": {"user_id": owner_id}}, "disabled"
    )
    assert captures == []
    assert db_session.scalar(select(models.SaaSTelemetryState)) is None


@pytest.mark.parametrize(
    ("storefront", "issuer", "entry_path", "start"),
    [
        ("relay", "login.entire.vc", "/connect", "authorize"),
        ("relay-ru", "login.prototypes.ventures", "/account/", "login"),
    ],
)
def test_oauth_stores_only_allowlisted_signup_attribution(
    client, db_session, monkeypatch, captures, storefront, issuer, entry_path, start
):
    from app.schemas.oauth import OAuthUserInfo

    monkeypatch.setenv("BILLING_SERVICE_ID", storefront)
    monkeypatch.setenv("OAUTH_STATE_SECRET", "disposable-state-secret")
    get_settings.cache_clear()
    provider = models.OAuthProvider(
        name="casdoor",
        provider_type=models.OAuthProviderType.OIDC,
        issuer_url=f"https://{issuer}",
        client_id="test-client",
        client_secret_encrypted="disposable",
        enabled=True,
        auto_register=True,
    )
    db_session.add(provider)
    db_session.commit()

    tags = {"utm_campaign": "localsync", "utm_source": "webpublish", "utm_medium": "referral"}
    page = client.get(entry_path, params=tags, follow_redirects=False)
    if start == "login":
        assert page.status_code == 303, page.text
        url = page.headers["location"]
    else:
        assert page.status_code == 200, page.text
        link = re.search(r'href="([^"]*?/v1/auth/oauth/casdoor/authorize[^"]*)"', page.text)
        assert link
        url = unescape(link[1])
    outgoing = client.get(url, follow_redirects=False)
    assert outgoing.status_code == 302, outgoing.text
    assert urlsplit(outgoing.headers["location"]).hostname == issuer
    state = parse_qs(urlsplit(outgoing.headers["location"]).query)["state"][0]
    assert re.fullmatch(r"signup\.[A-Za-z0-9_-]{43}", state)
    state_key = hashlib.sha256(state.encode()).hexdigest()
    stored = db_session.get(models.OAuthSignupState, state_key)
    assert stored is not None and stored.provider_name == "casdoor"
    assert {key: json.loads(stored.payload)[key] for key in tags} == tags

    wrong_provider = client.get(
        "/v1/auth/oauth/another/callback", params={"state": state, "code": "fixture"}
    )
    assert wrong_provider.status_code == 400

    async def token_response(*args, **kwargs):
        return {"access_token": "fixture-oauth-token"}

    async def user_info(*args, **kwargs):
        return OAuthUserInfo(sub="private-subject", email="oauth-owner@example.com")

    # mock: external boundary — OIDC token endpoint and IdP profile.
    monkeypatch.setattr(oauth_service, "exchange_code_for_tokens", token_response)
    monkeypatch.setattr(oauth_service, "get_user_info", user_info)
    client.cookies.clear()
    result = client.get(
        "/v1/auth/oauth/casdoor/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert result.status_code == 302, result.text
    replay = client.get(
        "/v1/auth/oauth/casdoor/callback",
        params={"state": state, "code": "fixture"},
        follow_redirects=False,
    )
    assert replay.status_code == 400
    assert db_session.get(models.OAuthSignupState, state_key, populate_existing=True) is None
    user = db_session.scalar(
        select(models.User).where(models.User.email == "oauth-owner@example.com")
    )
    assert user is not None
    assert {key: getattr(user, key) for key in tags} == tags
    _drain()
    assert [row["event"] for row in captures] == ["signup"]
    assert (
        _event(captures[0], user.id, utm_source="webpublish", utm_medium="referral")["utm_campaign"]
        == "localsync"
    )

    expiring = client.get(url, follow_redirects=False)
    expired_state = parse_qs(urlsplit(expiring.headers["location"]).query)["state"][0]
    expired = db_session.get(
        models.OAuthSignupState, hashlib.sha256(expired_state.encode()).hexdigest()
    )
    expired.expires_at = security.utcnow() - timedelta(seconds=1)
    db_session.commit()
    assert (
        client.get(
            "/v1/auth/oauth/casdoor/callback", params={"state": expired_state, "code": "fixture"}
        ).status_code
        == 400
    )

    rejected = client.get(
        "/v1/auth/oauth/casdoor/authorize",
        params={"redirect_uri": "http://localhost/callback"}
        | dict.fromkeys(tags, "private@example.com"),
        headers={"Accept": "application/json"},
    )
    assert rejected.status_code == 200, rejected.text
    rejected_state = oauth_service.decode_state(rejected.json()["state"])
    assert rejected_state.model_dump(include=set(tags)) == dict.fromkeys(tags)
    client.get(
        "/v1/auth/oauth/casdoor/callback",
        params={"state": rejected.json()["state"], "code": "fixture"},
    ).raise_for_status()
    db_session.refresh(user)
    assert {key: getattr(user, key) for key in tags} == tags
    _drain()
    assert len(captures) == 1


@pytest.mark.parametrize("method", ["password", "oauth", "revoked_oauth"])
def test_invite_signup_and_own_paid_carry_share_id(
    client, db_session, monkeypatch, captures, method
):
    from app.schemas.oauth import OAuthUserInfo

    owner_id = _register(client, discard_signup_in=captures)
    share_id = _create_share(client, owner_id)
    invite = client.post(f"/shares/{share_id}/invites", headers=_auth(owner_id), json={})
    assert invite.status_code == 201, invite.text
    token = invite.json()["token"]
    email = "invitee@example.com"
    captures.clear()

    if method != "password":
        monkeypatch.setenv("OAUTH_ENABLED", "true")
        get_settings.cache_clear()
        db_session.add(
            models.OAuthProvider(
                name="casdoor",
                provider_type=models.OAuthProviderType.OIDC,
                issuer_url="https://login.entire.vc",
                client_id="test-client",
                client_secret_encrypted="disposable",
                enabled=True,
                auto_register=True,
            )
        )
        db_session.commit()

        async def token_response(*args, **kwargs):
            return {"access_token": "fixture-oauth-token"}

        async def user_info(*args, **kwargs):
            return OAuthUserInfo(sub="private-subject", email=email)

        # mock: external OIDC token and profile endpoints.
        monkeypatch.setattr(oauth_service, "exchange_code_for_tokens", token_response)
        monkeypatch.setattr(oauth_service, "get_user_info", user_info)
        page = client.get(f"/invite/{token}/page")
        link = re.search(r'href="([^"]*?/v1/auth/oauth/casdoor/authorize[^"]*)"', page.text)
        assert link
        outgoing = client.get(unescape(link[1]), follow_redirects=False)
        assert outgoing.status_code == 302
        state = parse_qs(urlsplit(outgoing.headers["location"]).query)["state"][0]
        result = client.get(
            "/v1/auth/oauth/casdoor/callback",
            params={"state": state, "code": "fixture"},
            follow_redirects=False,
        )
        assert result.status_code == 302, result.text
        user = db_session.scalar(select(models.User).where(models.User.email == email))
        assert user is not None and user.invited_by_share_id is None
        assert (
            db_session.scalar(
                select(models.ShareMember).where(models.ShareMember.user_id == user.id)
            )
            is None
        )
        _drain()
        assert [row["event"] for row in captures] == ["signup"]
        _event(captures[0], user.id)
        if method == "revoked_oauth":
            invite_row = db_session.scalar(
                select(models.ShareInvite).where(models.ShareInvite.token == token)
            )
            invite_row.revoked_at = security.utcnow()
            db_session.commit()
        form = {}
    else:
        form = {
            "action": "register",
            "email": email,
            "password": "password123",
            "confirm_password": "password123",
        }

    accepted = client.post(f"/invite/{token}/accept", data=form, follow_redirects=False)
    revoked = method == "revoked_oauth"
    assert accepted.status_code == (302 if revoked else 200), accepted.text
    user = db_session.scalar(select(models.User).where(models.User.email == email))
    db_session.refresh(user)
    expected_share = None if revoked else share_id
    assert (str(user.invited_by_share_id) if user.invited_by_share_id else None) == expected_share
    membership = db_session.scalar(
        select(models.ShareMember).where(models.ShareMember.user_id == user.id)
    )
    assert (membership is None) == revoked
    _drain()
    signup = next(row for row in captures if row["event"] == "signup")
    _event(signup, user.id, **({"invited_by_share_id": share_id} if method == "password" else {}))
    attributed = [row for row in captures if row["event"] == "invite_accepted"]
    if revoked:
        assert attributed == []
    else:
        assert len(attributed) == 1
        _event(attributed[0], user.id, invited_by_share_id=share_id)
        if method == "oauth":
            assert client.post(f"/invite/{token}/accept", data={}).status_code == 200
            _drain()
            assert sum(row["event"] == "invite_accepted" for row in captures) == 1
    assert token not in json.dumps(captures)

    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    _signed_webhook(
        client,
        {
            "event": "subscription.activated",
            "data": {"user_id": str(user.id), "subscription_id": "test-sub", "plan": "builder"},
        },
        "invitee-own-paid",
    )
    paid = next(row for row in captures if row["event"] == "saas_lifecycle_changed")
    assert (
        _event(
            paid,
            user.id,
            from_state="free",
            to_state="active",
            reason_code="subscription_started",
            **({"invited_by_share_id": expected_share} if expected_share else {}),
        )["plan_tier"]
        == "builder"
    )


@pytest.mark.parametrize(
    ("storefront", "question", "answer"),
    [
        ("relay", "How did you hear about Team Relay?", "ai_mcp"),
        ("relay-ru", "Откуда вы узнали о Team Relay?", "skip"),
    ],
)
def test_signup_attribution_survey(
    client, db_session, monkeypatch, captures, storefront, question, answer
):
    monkeypatch.setenv("BILLING_SERVICE_ID", storefront)
    get_settings.cache_clear()
    user_id = _register(client, discard_signup_in=captures)
    assert (
        client.post("/account/sra", data={"answer": answer, "csrf_token": "none"}).status_code
        == 401
    )
    client.cookies.set(
        "user_session", security.create_access_token(user_id), domain="testserver.local"
    )
    page = client.get("/account/")
    assert question in page.text
    if storefront == "relay-ru":
        assert "Приглашение / ссылка" in page.text
    css = client.get("/static/css/account-sra.css").text
    assert "light-dark(" not in css and "color-scheme: light dark" not in css
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    assert (
        client.post("/account/sra", data={"answer": answer, "csrf_token": "wrong"}).status_code
        == 403
    )
    assert (
        client.post(
            "/account/sra", data={"answer": "private@example.com", "csrf_token": csrf}
        ).status_code
        == 400
    )
    result = client.post(
        "/account/sra",
        data={"answer": answer, "csrf_token": csrf, "comment": "private@example.com"},
    )
    assert result.status_code == 200 and result.history[0].status_code == 303
    assert question not in result.text
    duplicate = client.post("/account/sra", data={"answer": "other", "csrf_token": csrf})
    assert duplicate.status_code == 200 and question not in duplicate.text
    assert db_session.get(models.User, uuid.UUID(user_id)).sra_answer == answer
    _drain()
    if answer == "skip":
        assert captures == []
    else:
        assert [row["event"] for row in captures] == ["sra_answered"]
        _event(captures[0], user_id, sra_category=answer)
        assert "private@example.com" not in json.dumps(captures)
