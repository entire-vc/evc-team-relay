from __future__ import annotations

import os
import socket
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.db import models
from app.db import session as session_module

PATH = "/v1/contact"
ORIGIN = {"Origin": "https://teamrelay.ru"}
PG_URL = os.environ.get("PG_TEST_DATABASE_URL") or os.environ.get("FAULT_TEST_DATABASE_URL")


def payload() -> dict:
    return {
        "site": "teamrelay.ru",
        "form": "organization",
        "form_id": "contact_organization",
        "intent": "organization",
        "request_id": str(uuid.uuid4()),
        "name": "Тестовое имя",
        "email": "QA@example.com",
        "website": "",
        "message": "Тестовое обращение",
        "company": "Тестовая организация",
        "page": "https://teamrelay.ru/contact/",
        "cta": "Страница обращения",
        "lang": "ru",
        "consent": {"personal_data": True, "policy": "/privacy/", "version": "24.09.2026"},
        "attribution": {"utm_source": "test", "ym_client_id": "1234"},
    }


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "contact_intake_enabled", True)


@pytest.fixture
def outbound_attempts(monkeypatch):
    attempts = []

    def reject(_socket, address):
        attempts.append(address)
        raise AssertionError("Unexpected outbound connection")

    monkeypatch.setattr(socket.socket, "connect", reject)
    return attempts


def test_contact_defaults_to_disabled_before_parsing(client, outbound_attempts):
    response = client.post(PATH, content=b"invalid JSON")
    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "contact_unavailable"}
    assert response.headers["Cache-Control"] == "no-store"
    assert client.get(PATH, params={"request_id": str(uuid.uuid4())}).status_code == 503
    assert outbound_attempts == []


def test_contact_rejects_bad_origin_media_and_json(client, enabled):
    form = payload()
    response = client.post(PATH, json=form)
    assert response.status_code == 403
    assert response.json() == {"ok": False, "error": "origin_not_allowed"}
    response = client.post(PATH, data={"site": "teamrelay.ru"}, headers=ORIGIN)
    assert response.status_code == 415
    assert response.json() == {"ok": False, "error": "json_required"}
    response = client.post(
        PATH, content=b"[" * (16 * 1024 + 1), headers={**ORIGIN, "Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json() == {"error": "invalid json"}


@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        ({"email": "not-an-email"}, "invalid_field", "email"),
        ({"intent": "sales"}, "invalid_intent", "intent"),
        ({"form_id": "contact_support"}, "invalid_field", "form_id"),
        ({"consent": {"personal_data": "true"}}, "consent_required", "consent"),
        ({"page": "https://teamrelay.ru@elsewhere.example/"}, "invalid_field", "page"),
        ({"name": "Private marker\x00"}, "invalid_field", "name"),
    ],
)
def test_contact_validation_keeps_submitted_values_out_of_response(
    client, enabled, changes, code, field
):
    response = client.post(PATH, json=payload() | changes, headers=ORIGIN)
    assert response.status_code == 400
    assert response.json() == {"ok": False, "error": code, "field": field}


def test_contact_limits_post_attempts_per_client_address(client, enabled):
    trap = payload() | {"website": "filled"}
    for _ in range(10):
        response = client.post(PATH, json=trap, headers={**ORIGIN, "X-Forwarded-For": "192.0.2.1"})
        assert response.status_code == 200
        assert response.json() == {
            "ok": False,
            "request_id": trap["request_id"],
            "status": "failed",
            "error": "delivery_failed",
        }
    response = client.post(PATH, json=trap, headers={**ORIGIN, "X-Forwarded-For": "192.0.2.1"})
    assert response.status_code == 429
    assert response.json() == {"error": "too many requests"}
    assert (
        client.post(PATH, json=trap, headers={**ORIGIN, "X-Forwarded-For": "192.0.2.2"}).status_code
        == 200
    )


@pytest.fixture
def migrated_contact_db(client, monkeypatch):
    # The migration adds an independent table. Isolate that delta in its own
    # schema so this test can run alongside the other throwaway-PG suites.
    schema = f"contact_test_{uuid.uuid4().hex}"
    admin = create_engine(PG_URL)
    pg = create_engine(PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        monkeypatch.setattr(get_settings(), "database_url", PG_URL)
        monkeypatch.setenv("PGOPTIONS", f"-csearch_path={schema}")
        config = Config("alembic.ini")
        # Alembic's log config replaces pytest's root handlers unless omitted.
        config.config_file_name = None
        config.set_main_option("script_location", "app/db/migrations")
        command.stamp(config, "202612260001")
        # This isolated schema contains only the contact migration's tables.
        command.upgrade(config, "202612270001")
        sessions = sessionmaker(pg)
        monkeypatch.setattr(session_module, "_SessionLocal", sessions)
        yield sessions, config
    finally:
        pg.dispose()
        with admin.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.dispose()


@pytest.mark.skipif(not PG_URL, reason="no disposable PostgreSQL test database configured")
def test_contact_commits_once_and_fails_closed_when_storage_is_unavailable(
    client, enabled, migrated_contact_db, outbound_attempts, caplog
):
    sessions, config = migrated_contact_db
    form = payload()
    request_id = uuid.UUID(form["request_id"])

    assert client.post(PATH, headers=ORIGIN, json=form | {"consent": None}).status_code == 400
    rejected = payload() | {"website": "https://example.com"}
    assert client.post(PATH, headers=ORIGIN, json=rejected).json()["status"] == "failed"
    assert (
        client.get(PATH, headers=ORIGIN, params={"request_id": rejected["request_id"]}).status_code
        == 404
    )

    # Competing requests with one client-generated key share a durable receipt.
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, replay = pool.map(lambda _: client.post(PATH, headers=ORIGIN, json=form), range(2))
    assert first.status_code == replay.status_code == 200
    receipt = first.json()
    assert (
        receipt
        == replay.json()
        == {
            "ok": True,
            "request_id": str(request_id),
            "status": "accepted",
            "crm_id": receipt["crm_id"],
        }
    )
    assert (
        client.get(PATH, headers=ORIGIN, params={"request_id": str(request_id)}).json() == receipt
    )
    # Optional analytics consent may be withdrawn between attempts.
    assert client.post(PATH, headers=ORIGIN, json=form | {"attribution": None}).json() == receipt
    changed = client.post(PATH, headers=ORIGIN, json=form | {"message": "Изменённое обращение"})
    assert changed.status_code == 409
    assert changed.json() == {"ok": False, "error": "request_id_conflict"}

    with sessions() as db:
        submission = db.scalars(select(models.ContactSubmission)).one()
        assert submission.request_id == request_id
        assert submission.id == uuid.UUID(receipt["crm_id"])
        assert submission.payload["email"] == "qa@example.com"
        assert submission.payload["message"] == form["message"]
        assert submission.payload["consent"] == form["consent"]
        assert "attribution" not in submission.payload

    command.downgrade(config, "202612260001")
    caplog.clear()
    response = client.post(PATH, json=form, headers=ORIGIN)
    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "contact_unavailable"}
    assert form["message"] not in caplog.text
    assert form["email"].lower() not in caplog.text.lower()
    assert outbound_attempts == []
