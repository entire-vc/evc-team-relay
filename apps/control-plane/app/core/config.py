from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import AnyUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    project_name: str = "Relay Control Plane (Lite)"
    api_version: str = "0.1.0"
    database_url: str = Field(default="sqlite+pysqlite:///./control-plane.db")
    database_pool_timeout_seconds: float = Field(
        default=5.0, gt=0, description="Maximum PostgreSQL connection-pool wait in seconds"
    )

    # Team Relay RU contact intake. Enable only on the local deployment.
    contact_intake_enabled: bool = False

    # Server identity (for multi-server plugin support)
    server_name: str = Field(default="Relay Server", description="Display name for this server")
    server_id: str | None = Field(
        default=None, description="Unique server ID. If not set, derived from relay_key_id"
    )

    # Debug mode for detailed error messages (set DEBUG_MODE=true in .env for development)
    debug_mode: bool = Field(default=False)

    # Logging configuration
    log_level: str = Field(default="INFO", description="Log level (DEBUG, INFO, WARNING, ERROR)")
    log_format: str = Field(default="json", description="Log format: 'json' or 'text'")

    jwt_secret: str = Field(default="dev-secret-change-me")
    jwt_algorithm: str = Field(default="HS256")
    access_token_expire_minutes: int = Field(default=60)
    refresh_token_expire_days: int = Field(default=30)

    relay_public_url: AnyUrl = Field(default="wss://relay.localhost")
    control_plane_public_url: str = Field(
        default="http://localhost:8000",
        description=(
            "Externally-reachable base URL of this control-plane API (e.g. "
            "https://cp.tr.entire.vc). Used to build the absolute base_url "
            "returned by POST /shares/{id}/file-token, since uvicorn runs "
            "without --proxy-headers and Request.base_url would otherwise "
            "reflect the internal container address, not the public one."
        ),
    )
    # TR-22: relay-token is a stateless CWT with no jti/revocation-list — remove_member
    # cannot invalidate an already-issued token, so this TTL is the entire exposure
    # window during which a removed member can still write to the CRDT doc. Keep this
    # short; relay-server enforces exp per-message (not just at connect), confirmed in
    # ghcr.io/entire-vc/evc-relay-server (crates/y-sweet-core/src/doc_connection.rs
    # DocConnection::send + crates/relay/src/server.rs handle_socket), so shrinking this
    # value directly shrinks the write-after-removal window.
    relay_token_ttl_minutes: int = Field(default=5)

    # TR-36: session.created fires (and notify_session_created queues a
    # "New login to your account" email) on every login, including a
    # reconnect-loop client hammering /auth/login — observed 10 emails to one
    # user in 2 minutes. This bounds how often that email fires per
    # (user, device) pair; the underlying UserSession row is still created
    # every time, only the notification is suppressed.
    security_new_session_email_suppression_hours: int = Field(default=24)

    # CORS settings
    cors_allowed_origins: str = Field(
        default="https://cp.tr.entire.vc",
        description=(
            "Comma-separated list of allowed CORS origins. "
            "Set to '*' only for local development (never in production)."
        ),
    )

    # Proxies whose X-Forwarded-For we believe (app/core/http.get_client_ip).
    # Default = loopback + private ranges: the docker network Caddy sits on and
    # an edge proxy reaching this host over a private network.
    trusted_proxy_cidrs: str = Field(
        default="127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7",
        description=(
            "Comma-separated CIDRs of reverse proxies allowed to set X-Forwarded-For. "
            "The client IP is the right-most X-Forwarded-For hop outside these ranges."
        ),
    )

    # Relay Ed25519 authentication
    relay_private_key: str | None = Field(
        default=None, description="Ed25519 private key in PEM format for signing relay tokens"
    )
    relay_key_id: str = Field(default="relay_cp_dev", description="Key ID for JWT kid header")
    relay_audience: str | None = Field(
        default=None,
        description=(
            "Expected 'aud' claim relay-server validates CWT tokens against — must equal "
            "[server].url in relay.toml exactly (e.g. https://tr.entire.vc). NOT the same "
            "value as relay_public_url: that one is the client-facing WebSocket URL and "
            "typically carries a wss:// scheme and a /doc/ws path, which the aud claim must "
            "NOT include. If unset, derived from relay_public_url's host as "
            "'https://{host}' (see Settings.effective_relay_audience) — correct for the "
            "standard deploy where relay.toml's [server].url is 'https://{DOMAIN_BASE}'. "
            "Set explicitly if your relay.toml uses a different [server].url."
        ),
    )
    relay_token_issuer: str = Field(
        default="relay-server",
        description=(
            "'iss' claim on issued CWT tokens. relay-server (ghcr.io/entire-vc/"
            "evc-relay-server, crates/y-sweet-core/src/auth.rs VALID_ISSUERS) only accepts "
            "a short allowlist of issuer names. The default below is in it; the semantically "
            "accurate 'relay-control-plane' is NOT. Keep the default until the allowlist is "
            "extended; do not hardcode 'relay-control-plane' in code."
        ),
    )

    @property
    def effective_relay_audience(self) -> str:
        """The 'aud' claim to embed in issued CWT tokens.

        Explicit relay_audience wins. Otherwise derived from relay_public_url's
        host, dropping the scheme/path/query relay_public_url carries for WS
        clients (e.g. 'wss://tr.entire.vc/doc/ws' -> 'https://tr.entire.vc') —
        matching the standard relay.toml [server].url convention.
        """
        if self.relay_audience:
            return self.relay_audience
        host = urlsplit(str(self.relay_public_url)).netloc
        return f"https://{host}"

    @property
    def control_plane_public_url_warning(self) -> str | None:
        """Startup warning text when CONTROL_PLANE_PUBLIC_URL was left at its placeholder.

        Fires only when the value still equals the code default AND relay_public_url
        points at a non-local host: that combination means a real (non-localhost)
        deployment that forgot the variable, so POST /shares/{id}/file-token hands
        clients http://localhost:8000 as base_url, attachments never transfer, and
        WebSocket sync still looks healthy. A localhost relay_public_url means the
        localhost default is deliberate (dev / single-machine install): no warning.
        Returns None otherwise. Never raises; the caller only logs.
        """
        placeholder = type(self).model_fields["control_plane_public_url"].default
        if (self.control_plane_public_url or "").strip() != placeholder:
            return None
        host = (urlsplit(str(self.relay_public_url)).hostname or "").lower()
        if (
            not host
            or host == "localhost"
            or host.endswith(".localhost")
            or host in ("0.0.0.0", "::1")
            or host.startswith("127.")
        ):
            return None
        return (
            f"CONTROL_PLANE_PUBLIC_URL is not set (still the placeholder {placeholder}) "
            f"while RELAY_PUBLIC_URL points at {host}. File attachment transfer will "
            "break: the base_url returned by POST /shares/{id}/file-token will be the "
            "placeholder, while WebSocket sync keeps looking healthy. Set "
            "CONTROL_PLANE_PUBLIC_URL to this control-plane's public https URL "
            "(e.g. https://cp.example.com)."
        )

    def relay_doc_ws_url(self, doc_id: str) -> str:
        """Per-doc client-connect URL for the non-deprecated relay-server route.

        relay-server's crates/relay/src/server.rs logs a deprecation warning
        on every connection through /doc/ws/:doc_id (the route relay_public_url
        used to point clients at as a static, doc-independent prefix) and
        recommends /d/:doc_id/ws/:doc_id2 instead — a route that requires the
        SAME doc_id to appear in both path segments
        (handle_socket_upgrade_full_path rejects a mismatch with 400). Both
        routes share identical token verification (verify_socket_token) and
        identical downstream connection handling, so this is a pure URL-shape
        change, not a new interaction pattern.

        The client-side YSweetProvider (obsidian-plugin src/client/provider.ts)
        builds its final WS URL as f"{returned_url}/{doc_id}" (roomname is the
        doc_id token.docId is keyed on) — so returning
        "{scheme}://{host}/d/{doc_id}/ws" here makes the client land on
        .../d/{doc_id}/ws/{doc_id}, satisfying the doubled-doc_id route.
        This matches the ws_url relay-server's own POST /doc/:doc_id/auth
        would compute (generate_context_aware_urls) for the same doc_id —
        we don't call that endpoint (it requires a relay-server *server*
        token via verify_server_token, a different credential than the
        per-user CWT control-plane already mints), we just replicate the
        URL shape it documents as canonical.

        Scheme/host are taken from relay_public_url, dropping whatever path
        it carries (historically a static "/doc/ws" suffix) — so existing
        deployments don't need to change their env var; only the path this
        method returns changes.
        """
        parsed = urlsplit(str(self.relay_public_url))
        return f"{parsed.scheme}://{parsed.netloc}/d/{doc_id}/ws"

    bootstrap_admin_email: str | None = Field(default=None)
    bootstrap_admin_password: str | None = Field(default=None)

    # OAuth/OIDC settings (simple single provider via env vars)
    account_password_login_enabled: bool = Field(
        default=False, description="Offer password sign-in on account pages"
    )
    oauth_state_secret: str | None = Field(
        default=None,
        description=(
            "HMAC-SHA256 secret for signing OAuth state parameters. "
            "Required when oauth_enabled=True. "
            'Generate with: python -c "import secrets; print(secrets.token_hex(32))"'
        ),
    )
    oauth_enabled: bool = Field(default=False, description="Enable OAuth authentication")
    oauth_provider_name: str = Field(
        default="casdoor", description="OAuth provider name (e.g., 'casdoor', 'keycloak')"
    )
    oauth_issuer_url: str | None = Field(
        default=None, description="OAuth issuer URL (e.g., https://casdoor.example.com)"
    )
    oauth_client_id: str | None = Field(default=None, description="OAuth client ID")
    oauth_client_secret: str | None = Field(default=None, description="OAuth client secret")
    oauth_auto_register: bool = Field(
        default=True, description="Auto-create user account on first OAuth login"
    )
    oauth_scopes: str = Field(
        default="openid profile email",
        description="OAuth scopes to request (space-separated)",
    )
    oidc_allowed_owner: str | None = Field(
        default=None,
        description="Comma-separated allowed OIDC owner claims. Empty disables the check.",
    )
    oauth_link_existing_by_email: bool = Field(
        default=False,
        description=(
            "Link an OAuth identity to an existing local account whose email "
            "matches, when that identity has no link yet. Off by default: the "
            "login is refused with 409. When on, linking additionally requires "
            "email_verified=true in the validated id_token. Enable only if the "
            "identity provider does not let users mark their own email verified."
        ),
    )
    oauth_admin_groups: str | None = Field(
        default=None,
        description="Comma-separated list of IAM groups that grant admin role",
    )
    oauth_default_role: str = Field(
        default="user",
        description="Default role for new OAuth users ('user' or 'admin')",
    )
    oauth_sync_user_info: bool = Field(
        default=True,
        description="Sync user name/avatar from IAM on each login",
    )

    # SMTP settings for email delivery
    smtp_host: str | None = Field(default=None, description="SMTP server hostname")
    smtp_port: int = Field(default=587, description="SMTP server port")
    smtp_user: str | None = Field(default=None, description="SMTP username")
    smtp_password: str | None = Field(default=None, description="SMTP password")
    smtp_use_tls: bool = Field(default=True, description="Use TLS for SMTP connection")
    email_from: str = Field(
        default="noreply@relay.local", description="From address for system emails"
    )
    email_reply_to: str | None = Field(
        default=None, description="Reply-to address for system emails"
    )
    email_enabled: bool = Field(
        default=False, description="Enable email sending (if False, logs to console)"
    )
    extra_suppressed_email_patterns: list[str] = Field(
        default_factory=list,
        description="Additional case-insensitive email globs to exclude from delivery and sync",
    )
    email_locale: str = Field(
        default="en",
        description=(
            "Language of system emails (subjects, bodies, dates): 'en' or 'ru'. "
            "Templates missing in the chosen locale fall back to English."
        ),
    )
    password_reset_expire_hours: int = Field(
        default=1, description="Password reset token expiration (hours)"
    )
    email_verification_expire_hours: int = Field(
        default=24, description="Email verification token expiration (hours)"
    )
    require_email_verification: bool = Field(
        default=False,
        description="Block relay token issuance for users with unverified email",
    )

    # Billing integration (enterprise edition)
    billing_enabled: bool = Field(default=False, description="Enable billing integration")
    billing_stub_mode: bool = Field(
        default=True, description="Use local stub instead of Billing Service"
    )
    billing_base_url: str = Field(default="https://billing.entire.vc/api/v1")
    billing_service_token: str = Field(default="")
    billing_signing_key_pem: str = Field(
        default="",
        description=(
            "Ed25519 private key (PEM) used to sign short-lived scoped service JWTs "
            "for the Billing Service. When set together with billing_signing_key_id, "
            "it replaces the shared billing_service_token. The key never leaves relay; "
            "only the public key is registered in billing."
        ),
    )
    billing_signing_key_id: str = Field(
        default="", description="kid registered in billing for billing_signing_key_pem"
    )
    billing_service_id: str = Field(
        default="relay",
        description=(
            "service_id this instance identifies as to the Billing Service. "
            "The international deployment must keep the default 'relay' -- "
            "only a self-hosted deployment with its own catalog (e.g. the RU "
            "instance's 'relay-ru') overrides it."
        ),
    )
    billing_webhook_secret: str = Field(default="")
    billing_grace_period_days: int = Field(default=7)
    billing_return_url: str = Field(default="", description="Return URL after checkout")
    billing_web_checkout_enabled: bool = Field(
        default=False, description="Enable account checkout only after instance payment approval"
    )
    billing_web_ru_auto_renew_enabled: bool = Field(
        default=False, description="Offer explicit card auto-renewal in Team Relay RU checkout"
    )
    billing_tochka_prelive_enabled: bool = Field(
        default=False, description="Enable the restricted Tochka prelive checkout option"
    )
    billing_tochka_prelive_allowed_cp_sub: str = Field(
        default="", description="CP user UUID allowed to use the Tochka prelive option"
    )
    # Offer §13.3: delete a user's share data N days after their subscription
    # cancels/expires, unless they resubscribe first. Off by default — this
    # is an irreversible destructive action on user data and must be turned
    # on deliberately per deployment after review, not inherited from
    # billing_enabled.
    billing_cancellation_data_deletion_enabled: bool = Field(
        default=False,
        description="Delete cancelled users' share data after the retention window (offer §13.3)",
    )
    billing_cancellation_data_deletion_days: int = Field(default=30)

    # Web publishing settings
    web_publish_domain: str | None = Field(
        default=None,
        description="Domain for web publishing. If not set, web publishing is disabled.",
    )
    web_frame_ancestors: str | None = Field(
        default=None,
        description=(
            "Space-separated origins for CSP frame-ancestors on PRIVATE share responses. "
            "Example: 'https://app.example.com https://app-dev.example.com'"
        ),
    )

    @property
    def web_publish_enabled(self) -> bool:
        """Check if web publishing is enabled."""
        return bool(self.web_publish_domain)

    # Listmonk email list sync
    listmonk_url: str | None = Field(
        default=None, description="Listmonk base URL (e.g. https://lists.example.com)"
    )
    listmonk_api_user: str = Field(default="api", description="Listmonk API username")
    listmonk_api_password: str | None = Field(default=None, description="Listmonk API password")
    listmonk_relay_token: SecretStr | None = Field(
        default=None, description="Bearer token for the Relay Listmonk subscriber endpoint"
    )
    listmonk_list_id: int = Field(default=8, description="Listmonk list ID for team-relay-users")
    listmonk_sync_interval: int = Field(
        default=300, description="Listmonk sync poll interval in seconds"
    )

    @property
    def listmonk_enabled(self) -> bool:
        if self.listmonk_relay_token:
            return bool(self.listmonk_url and urlsplit(self.listmonk_url).scheme == "https")
        return bool(self.listmonk_url and self.listmonk_api_password)

    # MinIO / S3 settings for asset storage
    minio_endpoint: str = Field(default="localhost:9000", description="MinIO endpoint")
    minio_access_key: str = Field(default="minioadmin", description="MinIO access key")
    minio_secret_key: str = Field(default="minioadmin", description="MinIO secret key")
    minio_secure: bool = Field(default=False, description="Use TLS for MinIO")
    minio_bucket: str = Field(default="relay-assets", description="MinIO bucket name")
    minio_connect_timeout_seconds: float = Field(
        default=2.0, gt=0, description="MinIO connect timeout for request-path calls"
    )
    minio_read_timeout_seconds: float = Field(
        default=8.0,
        gt=0,
        description=(
            "MinIO per-read timeout for request-path calls. A stalled store fails the "
            "request with 504 after this long instead of holding it for minutes"
        ),
    )
    metrics_minio_interval_seconds: int = Field(
        default=900,
        ge=1,
        description=(
            "How often metrics_worker walks the MinIO bucket to compute its size "
            "(O(objects), so much rarer than the 60 s DB gauges). Checked once per 60 s "
            "cycle, so the effective resolution is 60 s"
        ),
    )

    # Lifecycle email nudge engine
    lifecycle_enabled: bool = Field(
        default=False, description="Feature flag — activate after E2E smoke"
    )
    lifecycle_launch_date: str | None = Field(
        default=None,
        description="ISO datetime cutoff; only users registered on/after this date are nudged",
    )
    lifecycle_worker_interval: int = Field(default=3600, description="Poll interval seconds")
    lifecycle_from_name: str | None = Field(default=None, description="From-name (lead persona)")
    lifecycle_from_email: str | None = Field(default=None, description="From-address (lead email)")
    lifecycle_unsubscribe_secret: str = Field(
        default="change-me-in-prod",
        description="HMAC-SHA256 key for unsubscribe tokens",
    )

    # Agent key limits
    agent_key_max_per_share: int = Field(default=20, description="Max active agent keys per share")
    agent_key_creation_rate_per_hour: int = Field(
        default=10, description="Max agent key creations per user per hour"
    )
    agent_key_default_ttl_days: int = Field(
        default=90,
        description=(
            "Default expiry applied when a caller omits expires_at at key creation "
            "(TR-45) — matches the prod-DB-password rotation cadence used elsewhere."
        ),
    )
    agent_key_lenient_read_grace: bool = Field(
        default=True,
        description=(
            "Phase-1 migration switch for the unified read-scope policy (#b69d73fb, "
            "ADR-0001). While true, a write-only key is still admitted through a read "
            "gate — as it always was on /files, /assets and share metadata — and each "
            "such call is logged as a WARNING naming the key. Set false to enforce the "
            "literal policy on every read route. Withdraw only once the WARNING has "
            "been quiet for a full window and the keys it named carry 'read'."
        ),
    )
    invite_default_ttl_days: int = Field(
        default=30,
        description=(
            "Default expiry applied when a caller omits/nulls expires_in_days at "
            "invite creation (TR security-tail follow-up to TR-45) — the schema's "
            "own default of 7 only fires when the field is absent from the request "
            "body; a caller that sends an explicit null bypasses it and the invite "
            "was left with no expiry at all."
        ),
    )

    # Data retention (TR-48): email_queue/webhook_deliveries accumulate PII
    # (recipient addresses, full HTML bodies, webhook payloads) with no purge —
    # rows older than this are hard-deleted by the background retention worker.
    data_retention_days: int = Field(
        default=90,
        description="Age (days) past which email_queue/webhook_deliveries rows are purged",
    )

    # Argus CRM integration (S7: contact dedup + cross-product suppression-read)
    posthog_telemetry_enabled: bool = False
    posthog_api_key: SecretStr = Field(default=SecretStr(""))
    posthog_host: str = "https://eu.i.posthog.com"

    argus_enabled: bool = Field(default=False, description="Enable Argus CRM integration")
    argus_api_url: str = Field(default="http://argus-api:8000", description="Argus API base URL")
    argus_timeout_seconds: float = Field(default=5.0, description="Argus API request timeout")
    argus_service_key: str | None = Field(
        default=None, description="X-Argus-Service-Key for M2M auth"
    )

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
