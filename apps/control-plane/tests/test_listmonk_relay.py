"""Verify the Relay Listmonk HTTP contract at the transport boundary."""

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.core.config import get_settings
from app.services.listmonk_service import ListmonkService


@pytest.fixture
def relay_settings(monkeypatch):
    monkeypatch.setenv("LISTMONK_URL", "https://lists.example.com")
    monkeypatch.setenv("LISTMONK_RELAY_TOKEN", "test-relay-token")
    monkeypatch.delenv("LISTMONK_API_PASSWORD", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "reply", "expected"),
    [
        (200, {"result": "synced"}, True),
        (200, {"result": "unsubscribed"}, False),
        (200, {"result": "blocklisted"}, False),
        (200, {"result": "disabled"}, False),
        (200, {"result": "pending"}, RuntimeError),
        (200, [], RuntimeError),
        (200, None, ValueError),
        (202, {"result": "synced"}, RuntimeError),
        (403, {"result": "synced"}, httpx.HTTPStatusError),
        (409, {"result": "synced"}, httpx.HTTPStatusError),
        (None, None, httpx.ReadTimeout),
    ],
)
async def test_relay_upsert(relay_settings, monkeypatch, status_code, reply, expected):
    requests = []

    # mock: external boundary — capture real HTTPX requests and supply Listmonk responses.
    async def send(_transport, request):
        requests.append(request)
        if status_code is None:
            raise httpx.ReadTimeout("Listmonk timed out", request=request)
        if reply is None:
            return httpx.Response(status_code, content=b"invalid JSON")
        return httpx.Response(status_code, json=reply)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    service = ListmonkService()
    await service.start()
    try:
        registered_at = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
        assert (
            await service.upsert_subscriber(
                "smoke-test-public-export@example.com", "QA", True, registered_at, False, True
            )
            is False
        )
        assert (
            await service.upsert_subscriber(
                "opt-out@example.com", "Opted out", True, registered_at, False, False
            )
            is False
        )
        assert await service.get_list_subscriber_count() is None

        args = (" MixedCase.User@EXAMPLE.com ", "User", True, registered_at, False, True)
        if isinstance(expected, bool):
            assert await service.upsert_subscriber(*args) is expected
        else:
            with pytest.raises(expected):
                await service.upsert_subscriber(*args)
    finally:
        await service.stop()

    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://lists.example.com/api/relay/v1/subscribers"
    assert request.headers["Authorization"] == "Bearer test-relay-token"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "email": "mixedcase.user@example.com",
        "name": "User",
        "casdoor": True,
        "registered_at": "2026-12-29T12:00:00+00:00",
        "has_share": False,
    }


def test_relay_requires_https_even_with_legacy_credentials(relay_settings, monkeypatch):
    monkeypatch.setenv("LISTMONK_URL", "http://lists.example.com")
    monkeypatch.setenv("LISTMONK_API_PASSWORD", "test-legacy-password")
    assert get_settings().listmonk_enabled is False
