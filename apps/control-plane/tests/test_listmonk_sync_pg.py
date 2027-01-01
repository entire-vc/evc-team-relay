"""Run the Listmonk worker against PostgreSQL with an HTTP-only stub."""

import json
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import User, UserEmailPreferences
from app.services.listmonk_service import ListmonkService
from app.workers import listmonk_sync_worker as worker

PG_URL = os.environ.get("FAULT_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.db_commit,
    pytest.mark.skipif(not PG_URL, reason="disposable PostgreSQL database not configured"),
]


@pytest.fixture
def engine(test_env):
    engine = create_engine(PG_URL)
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_mixed_backfill_and_restart_preserve_pending_rows_and_consents(engine):
    start = datetime(2026, 12, 28, 22, tzinfo=timezone.utc)
    same_timestamp = start + timedelta(seconds=2)
    last_timestamp = start + timedelta(seconds=4)
    contacts = {
        "unsubscribed@example.com": {
            "id": 100,
            "name": "Unsubscribed",
            "status": "enabled",
            "lists": [{"id": 8, "subscription_status": "unsubscribed"}],
            "attribs": {},
        },
    }
    failing = {"retry@example.com"}
    writes = []
    requests = []

    # mock: external boundary — Listmonk HTTP API and its unique email constraint.
    def listmonk(request):
        if request.url.path == "/api/lists/8":
            return httpx.Response(200, json={"data": {"subscriber_count": len(contacts)}})
        if request.method == "GET":
            email = request.url.params["query"].split("'")[1]
            return httpx.Response(200, json={"data": {"results": [contacts[email]]}})
        data = json.loads(request.content)
        email = data["email"]
        requests.append(email)
        if request.method == "POST":
            if email in failing:
                return httpx.Response(403)
            if email in contacts:
                return httpx.Response(409)
            contacts[email] = {
                **data,
                "id": 100 + len(contacts),
                "lists": [{"id": 8, "subscription_status": "confirmed"}],
            }
        else:
            writes.append(email)
            contacts[email].update(name=data["name"], attribs=data["attribs"])
        return httpx.Response(200, json={"data": contacts[email]})

    rows = [
        # IDs deliberately differ from registration order.
        (4, "early@example.com", start + timedelta(seconds=1)),
        (1, "success@example.com", same_timestamp),
        (2, "retry@example.com", same_timestamp),
        (3, "unsubscribed@example.com", start + timedelta(seconds=3)),
        (5, "smoke-test-public-export@example.com", last_timestamp),
        (6, "local-opt-out@example.com", last_timestamp),
    ]
    with Session(engine) as db:
        db.add_all(
            User(id=UUID(int=id_), email=email, password_hash="", created_at=timestamp)
            for id_, email, timestamp in rows
        )
        db.flush()
        db.add(UserEmailPreferences(user_id=UUID(int=6), lifecycle_emails=False))
        worker._set_setting(db, worker._CURSOR_KEY, start.isoformat())

    settings = worker.get_settings()
    async with httpx.AsyncClient(
        base_url="https://listmonk.example.com", transport=httpx.MockTransport(listmonk)
    ) as client:
        service = ListmonkService()
        service._client = client
        with Session(engine) as db:
            await worker._run_backfill_if_due(service, db)
            assert worker._get_setting(db, worker._CURSOR_KEY) == start.isoformat()

            await worker._run_incremental(service, db, settings)
            assert (
                worker._get_setting(db, worker._CURSOR_KEY)
                == (start + timedelta(seconds=1)).isoformat()
            )
            successful_id = contacts["success@example.com"]["id"]

        failing.clear()
        restarted_service = ListmonkService()
        restarted_service._client = client
        with Session(engine) as db:
            await worker._run_backfill_if_due(restarted_service, db)
            await worker._run_incremental(restarted_service, db, settings)
            assert worker._get_setting(db, worker._CURSOR_KEY) == last_timestamp.isoformat()
            count = len(requests)
            await worker._run_incremental(restarted_service, db, settings)
            assert len(requests) == count

    assert requests.count("success@example.com") > 1
    assert contacts["success@example.com"]["id"] == successful_id
    assert "retry@example.com" in contacts
    assert set(contacts) == {email for _, email, _ in rows[:4]}
    assert contacts["unsubscribed@example.com"]["lists"][0]["subscription_status"] == "unsubscribed"
    assert "unsubscribed@example.com" not in writes
    assert "smoke-test-public-export@example.com" not in requests
    assert "local-opt-out@example.com" not in requests


@pytest.mark.asyncio
async def test_relay_write_failure_keeps_cursor_and_retries_later_success(engine):
    start = datetime(2026, 12, 29, 22, tzinfo=timezone.utc)
    last_timestamp = start + timedelta(seconds=2)
    requests = []
    ready = False

    # mock: external boundary — Relay endpoint replies before and after the write recovers.
    def listmonk(request):
        assert request.url.path == "/api/relay/v1/subscribers"
        email = json.loads(request.content)["email"]
        requests.append(email)
        if email == "retry-relay@example.com" and not ready:
            return httpx.Response(503)
        return httpx.Response(200, json={"result": "synced"})

    with Session(engine) as db:
        db.add_all(
            [
                User(
                    id=UUID(int=7),
                    email="retry-relay@example.com",
                    password_hash="",
                    created_at=start + timedelta(seconds=1),
                ),
                User(
                    id=UUID(int=8),
                    email="later-relay@example.com",
                    password_hash="",
                    created_at=last_timestamp,
                ),
            ]
        )
        worker._set_setting(db, worker._CURSOR_KEY, start.isoformat())

    async with httpx.AsyncClient(
        base_url="https://listmonk.example.com", transport=httpx.MockTransport(listmonk)
    ) as client:
        service = ListmonkService()
        service._settings = service._settings.model_copy(
            update={"listmonk_relay_token": SecretStr("test-relay-token")}
        )
        service._client = client
        with Session(engine) as db:
            await worker._run_incremental(service, db, service._settings)
            assert worker._get_setting(db, worker._CURSOR_KEY) == start.isoformat()

        ready = True
        with Session(engine) as db:
            await worker._run_incremental(service, db, service._settings)
            assert worker._get_setting(db, worker._CURSOR_KEY) == last_timestamp.isoformat()
            await worker._run_incremental(service, db, service._settings)

    assert requests == ["retry-relay@example.com", "later-relay@example.com"] * 2
