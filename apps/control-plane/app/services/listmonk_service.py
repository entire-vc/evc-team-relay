"""Listmonk subscriber sync service for team-relay-users list.

Syncs TR users to Listmonk list 8 (team-relay-users). Runs two modes:
- Event-driven: polls users.created_at cursor for new registrations.
- Nightly reconcile: full backfill of all active users.

Test recipients and users with lifecycle_emails = false are skipped.
A missing preference row is treated as opt-in. Attributes stored per
subscriber: casdoor (bool), registered_at (ISO), has_share (bool).
"""

from __future__ import annotations

from datetime import datetime
from itertools import groupby
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services.email_suppression import is_suppressed_test_email

logger = get_logger(__name__)


def _sql_string_literal(value: str) -> str:
    """Escape `value` for safe embedding in a single-quoted Postgres string literal.

    Listmonk's GET /api/subscribers `query` param is a raw Postgres SQL
    WHERE-clause fragment executed server-side against Listmonk's own DB —
    not a parameterized filter. As of this writing there is no `email=`
    param or dedicated get-by-email endpoint (confirmed against listmonk's
    own API docs and an open, unresolved upstream issue asking for exactly
    that: knadh/listmonk#2311), so a raw SQL fragment is the only way to
    look up a subscriber by email through this API. A bare `'` is valid in
    an RFC 5321 local-part (`o'brien@x.com` is a legal email) and breaks
    out of the string literal, so every value interpolated into `query`
    MUST go through this escape.
    """
    return value.replace("'", "''")


_USERS_QUERY = text(
    """
    SELECT DISTINCT ON (u.id)
        u.id::text,
        u.email,
        u.created_at AS registered_at,
        (u.casdoor_id IS NOT NULL OR oa.user_id IS NOT NULL) AS casdoor,
        EXISTS(
            SELECT 1 FROM shares s WHERE s.owner_user_id = u.id
        ) AS has_share,
        COALESCE(oa.name, split_part(u.email, '@', 1)) AS name,
        COALESCE(pref.lifecycle_emails, true) AS lifecycle_emails
    FROM users u
    LEFT JOIN user_oauth_accounts oa ON oa.user_id = u.id
    LEFT JOIN user_email_preferences pref ON pref.user_id = u.id
    WHERE u.is_active = true
    ORDER BY u.id, oa.created_at DESC NULLS LAST
    """
)

_NEW_USERS_SINCE_QUERY = text(
    """
    SELECT DISTINCT ON (u.created_at, u.id)
        u.id::text,
        u.email,
        u.created_at AS registered_at,
        (u.casdoor_id IS NOT NULL OR oa.user_id IS NOT NULL) AS casdoor,
        EXISTS(
            SELECT 1 FROM shares s WHERE s.owner_user_id = u.id
        ) AS has_share,
        COALESCE(oa.name, split_part(u.email, '@', 1)) AS name,
        COALESCE(pref.lifecycle_emails, true) AS lifecycle_emails
    FROM users u
    LEFT JOIN user_oauth_accounts oa ON oa.user_id = u.id
    LEFT JOIN user_email_preferences pref ON pref.user_id = u.id
    WHERE u.is_active = true AND u.created_at > :since
    ORDER BY u.created_at, u.id, oa.created_at DESC NULLS LAST
    """
)


class ListmonkService:
    def __init__(self) -> None:
        self._settings = get_settings()
        self._client: httpx.AsyncClient | None = None

    def _client_or_raise(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("ListmonkService not started — call start() first")
        return self._client

    async def start(self) -> None:
        settings = self._settings
        if not settings.listmonk_enabled:
            logger.warning("Listmonk sync disabled by configuration")
            return
        auth = None
        if not settings.listmonk_relay_token:
            auth = (settings.listmonk_api_user, settings.listmonk_api_password)
        self._client = httpx.AsyncClient(
            base_url=settings.listmonk_url,
            auth=auth,
            timeout=15.0,
        )

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Core subscriber upsert
    # ------------------------------------------------------------------

    async def upsert_subscriber(
        self,
        email: str,
        name: str,
        casdoor: bool,
        registered_at: datetime,
        has_share: bool,
        lifecycle_emails_on: bool,
    ) -> bool:
        """Upsert one subscriber into the Listmonk list.

        Returns True if synced, False if excluded by recipient policy or Listmonk consent.
        Raises on failed or unverifiable writes so the worker can retry them.
        """
        if not lifecycle_emails_on:
            logger.debug("Skipping %s — lifecycle_emails=false", email)
            return False

        # Listmonk stores/matches emails lowercase internally. A mixed-case
        # registration email (e.g. MixedCase.User@Example.com) POSTs fine the
        # first time, but every subsequent sync gets a 409 (already exists)
        # whose exact-case lookup in _update_existing() never matches the
        # lowercased row — attribs/list membership silently stop updating,
        # forever. Normalize once, here, so the same
        # value flows through the POST, the 409 lookup, and the PUT.
        email = email.strip().lower()

        settings = self._settings
        if is_suppressed_test_email(email, settings.extra_suppressed_email_patterns):
            return False

        client = self._client_or_raise()
        attribs: dict[str, Any] = {
            "casdoor": casdoor,
            "registered_at": registered_at.isoformat(),
            "has_share": has_share,
        }
        if token := settings.listmonk_relay_token:
            response = await client.post(
                "/api/relay/v1/subscribers",
                headers={"Authorization": f"Bearer {token.get_secret_value()}"},
                json={"email": email, "name": name, **attribs},
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise RuntimeError("Relay Listmonk subscriber write did not return HTTP 200")
            data = response.json()
            result = data.get("result") if isinstance(data, dict) else None
            if result == "synced":
                return True
            if result in ("unsubscribed", "blocklisted", "disabled"):
                return False
            raise RuntimeError("Relay Listmonk subscriber write returned an unknown result")

        payload = {
            "email": email,
            "name": name,
            "status": "enabled",
            "lists": [settings.listmonk_list_id],
            "attribs": attribs,
            "preconfirm_subscriptions": True,
        }

        resp = await client.post("/api/subscribers", json=payload)

        if resp.status_code == 409:
            return await self._sync_existing_membership(client, email)

        resp.raise_for_status()
        self._verify_membership(resp)
        return True

    async def _find_subscriber(self, client: httpx.AsyncClient, email: str) -> dict:
        search = await client.get(
            "/api/subscribers",
            params={"query": f"subscribers.email = '{_sql_string_literal(email)}'", "per_page": 1},
        )
        search.raise_for_status()
        results = search.json().get("data", {}).get("results", [])
        if not results:
            raise RuntimeError("Listmonk returned 409 but the subscriber lookup was empty")
        return results[0]

    def _target_membership(self, subscriber: dict) -> dict | None:
        return next(
            (item for item in subscriber["lists"] if item["id"] == self._settings.listmonk_list_id),
            None,
        )

    def _verify_membership(self, response: httpx.Response) -> None:
        # Listmonk can return 200 after filtering unpermitted list IDs out of a write.
        if self._target_membership(response.json()["data"]) is None:
            raise RuntimeError("Listmonk write did not retain the target list membership")

    async def _sync_existing_membership(self, client: httpx.AsyncClient, email: str) -> bool:
        sub = await self._find_subscriber(client, email)
        if sub["status"] != "enabled":
            return False
        membership = self._target_membership(sub)
        if membership is not None:
            return membership["subscription_status"] != "unsubscribed"

        # Updating the subscriber resource can replace lists hidden from this
        # account. Add-by-query inserts only the target membership and leaves
        # any existing status intact if it appeared after the lookup.
        resp = await client.put(
            "/api/subscribers/query/lists",
            json={
                "query": f"subscribers.id = {int(sub['id'])} AND subscribers.status = 'enabled'",
                "action": "add",
                "target_list_ids": [self._settings.listmonk_list_id],
                "status": "confirmed",
            },
        )
        resp.raise_for_status()
        sub = await self._find_subscriber(client, email)
        if sub["status"] != "enabled":
            return False
        membership = self._target_membership(sub)
        if membership is None:
            raise RuntimeError("Listmonk write did not retain the target list membership")
        return membership["subscription_status"] != "unsubscribed"

    # ------------------------------------------------------------------
    # Batch sync methods called by the worker
    # ------------------------------------------------------------------

    async def sync_new_users(self, db: Session, since: datetime) -> tuple[int, datetime | None]:
        """Sync users created after `since`. Returns (synced_count, max_created_at).

        Rows are ordered by registration time. An entire timestamp group
        must finish before the cursor can advance to it because the next
        poll uses a strict timestamp comparison. Continue attempting newer
        rows after a failure while keeping them eligible for replay.
        """
        rows = db.execute(_NEW_USERS_SINCE_QUERY, {"since": since}).fetchall()
        if not rows:
            return 0, None

        synced = 0
        max_ts: datetime | None = None
        failed = False

        for registered_at, group in groupby(rows, key=lambda row: row.registered_at):
            for row in group:
                try:
                    ok = await self.upsert_subscriber(
                        email=row.email,
                        name=row.name,
                        casdoor=bool(row.casdoor),
                        registered_at=registered_at,
                        has_share=bool(row.has_share),
                        lifecycle_emails_on=bool(row.lifecycle_emails),
                    )
                    synced += int(ok)
                except Exception:
                    logger.exception("Failed to upsert subscriber %s", row.email)
                    failed = True
            if not failed:
                max_ts = registered_at

        return synced, max_ts

    async def backfill_all(self, db: Session) -> int:
        """Full reconcile — upsert every active user. Returns count synced."""
        rows = db.execute(_USERS_QUERY).fetchall()
        synced = 0
        skipped = 0
        failed = 0

        for row in rows:
            try:
                ok = await self.upsert_subscriber(
                    email=row.email,
                    name=row.name,
                    casdoor=bool(row.casdoor),
                    registered_at=row.registered_at,
                    has_share=bool(row.has_share),
                    lifecycle_emails_on=bool(row.lifecycle_emails),
                )
                if ok:
                    synced += 1
                else:
                    skipped += 1
            except Exception:
                logger.exception("Failed to upsert subscriber %s", row.email)
                failed += 1

        logger.info(
            "Backfill complete: synced=%d skipped=%d failed=%d total=%d",
            synced,
            skipped,
            failed,
            len(rows),
        )
        return synced

    async def get_list_subscriber_count(self) -> int | None:
        """Return current subscriber count from Listmonk API for acceptance check."""
        if self._settings.listmonk_relay_token:
            # The worker token only grants access to the Relay subscriber endpoint.
            return None
        client = self._client_or_raise()
        resp = await client.get(f"/api/lists/{self._settings.listmonk_list_id}")
        if resp.status_code != 200:
            return None
        data = resp.json().get("data", {})
        return data.get("subscriber_count")


def get_listmonk_service() -> ListmonkService:
    return ListmonkService()
