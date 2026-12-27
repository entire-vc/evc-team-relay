"""Cloud email branding follows the deployment, including worker-produced mail."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.api.routers import auth
from app.core.config import get_settings
from app.db.models import EmailQueue, EmailStatus, Share, ShareKind, ShareVisibility, User
from app.services import lifecycle_service
from app.services.email_service import EmailService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "configured_locale", "locale", "brand", "logo", "invite", "t1", "t2", "reply_to"),
    [
        (
            "cp.tr.entire.vc",
            "ru",
            "en",
            "Entire VC",
            "https://cp.tr.entire.vc/static/img/logo-tr-en-v.png",
            "Accept Invitation",
            "Ready to share your first Obsidian folder?",
            "2 quick ways to unlock Team Relay",
            "support@entire.vc",
        ),
        (
            "cp.teamrelay.ru",
            "en",
            "ru",
            "Prototypes",
            "https://teamrelay.ru/apple-touch-icon.png",
            "Принять приглашение",
            "Готовы расшарить первую папку в Obsidian?",
            "Два сценария Team Relay",
            "to@teamrelay.ru",
        ),
    ],
)
async def test_invite_and_lifecycle_follow_host(
    db_session, monkeypatch, host, configured_locale, locale, brand, logo, invite, t1, t2, reply_to
):
    settings = get_settings().model_copy(
        update={
            "control_plane_public_url": f"https://{host}" if locale == "en" else "",
            "relay_public_url": "wss://tr.entire.vc" if locale == "en" else "wss://r.teamrelay.ru",
            "email_locale": configured_locale,
            "email_enabled": True,
        }
    )
    service = EmailService(settings)
    monkeypatch.setattr(lifecycle_service, "get_settings", lambda: settings)
    monkeypatch.setattr(lifecycle_service, "get_email_service", lambda: service)
    monkeypatch.setattr(lifecycle_service.argus_service, "is_suppressed", lambda _: False)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=10)
    user = User(
        email="reader@example.com", password_hash="test-hash", created_at=now - timedelta(days=9)
    )
    db_session.add(user)
    db_session.commit()
    assert await service.send_invite_notification(
        db_session,
        user.email,
        "sender@example.com",
        "R&D <plan>",
        "doc",
        "editor",
        f"https://{host}/invite/real-token?a=1&b=2",
        now + timedelta(days=1),
    )
    assert await service.send_member_added(
        db_session, user.email, user.id, "sender@example.com", "R&D <plan>", "editor"
    )
    assert await service.send_security_new_session(
        db_session, user.email, user.id, None, None, None
    )
    assert lifecycle_service.process_t1_no_share_24h(db_session, cutoff) == 1
    db_session.add(
        Share(
            owner_user_id=user.id,
            kind=ShareKind.FOLDER,
            visibility=ShareVisibility.PRIVATE,
            path="Shared",
            created_at=now - timedelta(days=8),
        )
    )
    db_session.commit()
    assert lifecycle_service.process_t2_inactive_after_share(db_session, cutoff) == 1
    rows = [
        db_session.query(EmailQueue).filter_by(email_type=kind).one()
        for kind in (
            "invite_notification",
            "member_added",
            "security_new_session",
            "lifecycle_no_share_24h",
            "lifecycle_inactive_after_share",
        )
    ]
    invite_row, added_row, security_row, t1_row, t2_row = rows
    for row in rows:
        assert f'<html lang="{locale}">' in row.body_html
        assert f"Team Relay by {brand}" in row.body_html
        assert f'src="{logo}"' in row.body_html
        assert "data:image" not in row.body_html
    assert invite in invite_row.body_html
    assert "R&amp;D &lt;plan&gt;" in invite_row.body_html
    assert f'href="https://{host}/invite/real-token?a=1&amp;b=2"' in invite_row.body_html
    assert "/invite/real-token?a=1&b=2" in invite_row.body_text
    assert ("Document" if locale == "en" else "Документ") in invite_row.body_html
    assert invite not in added_row.body_html
    assert ("Unknown device" if locale == "en" else "Неизвестное устройство") in (
        security_row.body_html
    )
    assert f"https://{host}/account/" in security_row.body_html
    assert t1_row.subject == t1
    assert t2_row.subject == t2
    unsubscribe_token = lifecycle_service.make_unsubscribe_token(
        user.id, settings.lifecycle_unsubscribe_secret
    )
    for row in (t1_row, t2_row):
        assert f"https://{host}/api/v1/public/unsubscribe/lifecycle?user=" in row.body_html
        assert f"token={unsubscribe_token}" in row.body_text
    with patch.object(service, "_send_smtp", return_value=True) as smtp:
        for row in rows:
            assert await service.process_queued_email(db_session, row)
    domain = reply_to.split("@")[1]
    assert smtp.call_args.args[0]["From"] == f"Team Relay <noreply@{domain}>"
    assert smtp.call_args.args[0]["Reply-To"] == reply_to


@pytest.mark.parametrize("host", ["cp.tr.entire.vc", "cp.teamrelay.ru"])
def test_hosted_auth_emails_use_the_public_https_origin(client, monkeypatch, host):
    settings = get_settings().model_copy(
        update={"control_plane_public_url": f"https://{host}", "email_enabled": True}
    )
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    credentials = {"email": "bootstrap@example.com", "password": "super-secret"}
    login = client.post("/auth/login", json=credentials)
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    with patch.object(EmailService, "_send_smtp", return_value=True) as smtp:
        reset = client.post("/auth/password-reset/request", json={"email": credentials["email"]})
        verify = client.post("/auth/email/verify/request", headers=headers)

    assert reset.status_code == verify.status_code == 200
    assert smtp.call_count == 2
    for call, path in zip(smtp.call_args_list, ("/auth/password-reset/", "/auth/email/verify/")):
        plain, html = call.args[0].get_payload()
        assert f"https://{host}{path}".encode() in plain.get_payload(decode=True)
        assert f'href="https://{host}{path}'.encode() in html.get_payload(decode=True)


@pytest.mark.parametrize(
    "reset_url",
    [
        "http://cp.tr.entire.vc/auth/password-reset/example",
        "https://cp.teamrelay.ru/auth/password-reset/example",
        "https://external.example/auth/password-reset/example",
        "https://user@cp.tr.entire.vc/auth/password-reset/example",
    ],
)
def test_hosted_email_rejects_reset_links_outside_its_https_deployment(reset_url):
    settings = get_settings().model_copy(
        update={"control_plane_public_url": "https://cp.tr.entire.vc"}
    )
    service = EmailService(settings)

    assert service.render_template("password-reset", {"reset_url": reset_url}) == (None, None)


@pytest.mark.asyncio
async def test_legacy_cloud_queue_is_kept_for_recovery_and_never_sent(db_session):
    settings = get_settings().model_copy(
        update={"control_plane_public_url": "https://cp.tr.entire.vc", "email_enabled": True}
    )
    service = EmailService(settings)
    row = service.queue_email(
        db_session,
        "reader@example.com",
        "Русская тема",
        "Русский текст",
        '<html lang="ru">Русский текст</html>',
        "member_added",
    )
    with patch.object(service, "_send_smtp") as smtp:
        assert not await service.process_queued_email(db_session, row)
    smtp.assert_not_called()
    assert row.status == EmailStatus.FAILED
    assert row.attempt_count == 0
    assert row.body_text == "Русский текст"
