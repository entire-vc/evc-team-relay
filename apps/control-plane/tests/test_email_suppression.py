from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest

from app.core.config import Settings
from app.db.models import EmailQueue, EmailStatus, LifecycleState, User
from app.services.email_service import EmailService
from app.services.email_suppression import is_suppressed_test_email
from app.services.lifecycle_service import _queue_and_mark_sent
from app.services.listmonk_service import ListmonkService


@pytest.fixture(
    params=[
        ("smoke-test-1@example.com", True),
        ("  SMOKE-TEST-OUTREACH@example.com  ", True),
        ("person@example.invalid", True),
        ("person@another.invalid", True),
        ("qa-partner@example.com", False),
        ("smoke-testing@example.com", False),
        ("person@example.invalid.com", False),
    ],
)
def recipient(request):
    return request.param


def test_queue_excludes_test_addresses(db_session, recipient):
    address, suppressed = recipient
    queued = EmailService().queue_email(
        db_session, address, "Subject", "body", "<p>body</p>", "security_new_session"
    )
    assert (queued is None) is suppressed
    assert db_session.query(EmailQueue).count() == (0 if suppressed else 1)


@pytest.mark.asyncio
async def test_direct_and_queued_smtp_suppress_test_addresses(db_session, recipient):
    address, suppressed = recipient
    service = EmailService(Settings(email_enabled=True, smtp_host="smtp.example.com"))
    # This row was queued by the previous version and claimed by the worker.
    now = datetime.now(timezone.utc)
    legacy = EmailQueue(
        to_email=address,
        subject="Subject",
        body_text="body",
        body_html="<p>body</p>",
        email_type="member_added",
        status=EmailStatus.SENDING,
        claimed_at=now,
        next_retry_at=now,
        attempt_count=2,
    )
    db_session.add(legacy)
    db_session.commit()

    # mock: external boundary — SMTP transport.
    with patch("smtplib.SMTP") as smtp:
        assert await service.send_email(address, "Subject", "body") is (not suppressed)
        assert await service.process_queued_email(db_session, legacy) is (not suppressed)

    assert smtp.return_value.send_message.call_count == (0 if suppressed else 2)
    db_session.refresh(legacy)
    assert legacy.status == (EmailStatus.FAILED if suppressed else EmailStatus.SENT)
    assert legacy.claimed_at is None
    assert legacy.next_retry_at is None
    assert legacy.attempt_count == (2 if suppressed else 3)
    assert (legacy.sent_at is None) is suppressed


def test_lifecycle_records_only_queued_emails_as_sent(db_session, recipient):
    address, suppressed = recipient
    user = User(email=address, password_hash="unused")
    db_session.add(user)
    db_session.commit()

    queued = _queue_and_mark_sent(
        db_session,
        EmailService(),
        user.id,
        "no_share_24h",
        address,
        "Subject",
        "body",
        "<p>body</p>",
        "lifecycle_no_share_24h",
    )

    assert queued is (not suppressed)
    assert db_session.query(EmailQueue).count() == (0 if suppressed else 1)
    state = db_session.query(LifecycleState).filter_by(user_id=user.id).one()
    assert state.state == ("suppressed" if suppressed else "sent")
    assert (state.sent_at is None) is suppressed


@pytest.mark.asyncio
async def test_listmonk_sync_excludes_test_addresses(recipient):
    address, suppressed = recipient
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"data": {"lists": [{"id": 8}]}})

    service = ListmonkService()
    async with httpx.AsyncClient(
        base_url="https://listmonk.example.com", transport=httpx.MockTransport(handle)
    ) as client:
        service._client = client
        synced = await service.upsert_subscriber(
            email=address,
            name="Subscriber",
            casdoor=False,
            registered_at=datetime.now(timezone.utc),
            has_share=False,
            lifecycle_emails_on=True,
        )

    assert synced is (not suppressed)
    assert len(requests) == (0 if suppressed else 1)
    if not suppressed:
        assert requests[0].url.path == "/api/subscribers"
        assert json.loads(requests[0].content)["lists"] == [8]


def test_configured_patterns_extend_defaults(monkeypatch):
    monkeypatch.setenv("EXTRA_SUPPRESSED_EMAIL_PATTERNS", '["  Seed-*@example.com  "]')
    patterns = Settings().extra_suppressed_email_patterns

    assert is_suppressed_test_email("SEED-1@example.com", patterns)
    assert is_suppressed_test_email("smoke-test-notifications@example.com", patterns)
    assert not is_suppressed_test_email("customer@example.com", patterns)
