from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import DataError, IntegrityError, OperationalError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.routers import (
    account_b2b,
    account_ui,
    admin,
    admin_ui,
    agent_keys,
    auth,
    billing,
    billing_webhooks,
    connect_ui,
    contact,
    dashboard,
    device_auth,
    health,
    invites,
    keys,
    metrics,
    oauth,
    server,
    shares,
    tokens,
    unsubscribe,
    users,
    web,
    webhooks,
)
from app.api.routers.admin_ui import AdminAuthRedirect
from app.core import security
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.ratelimit import rate_limit_key
from app.db.session import get_sessionmaker
from app.middleware import errors, logging
from app.middleware.metrics import PrometheusMiddleware
from app.services import auth_service, device_auth_service, posthog_service
from app.services.billing_service import (
    BillingEntitlementsUnavailable,
    LimitExceededError,
    VisibilityNotAllowedError,
)
from app.workers import metrics_worker, retention_worker

# Rate limiter configuration
limiter = Limiter(key_func=rate_limit_key)


tags_metadata = [
    {"name": "meta", "description": "Health and metadata endpoints"},
    {"name": "auth", "description": "Authentication and session APIs"},
    {"name": "oauth", "description": "OAuth/OIDC authentication"},
    {"name": "users", "description": "User search and lookup"},
    {"name": "admin", "description": "Administrative endpoints"},
    {"name": "dashboard", "description": "Dashboard statistics and insights"},
    {"name": "shares", "description": "Share metadata management"},
    {"name": "invites", "description": "Share invite link management and redemption"},
    {"name": "tokens", "description": "Token issuance for relay access"},
    {"name": "keys", "description": "Public key distribution for JWT verification"},
    {"name": "webhooks", "description": "Webhook management for event notifications"},
    {"name": "web", "description": "Web publishing public API"},
]


def build_app() -> FastAPI:
    settings = get_settings()

    # Configure structured logging
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    logger = get_logger(__name__)
    logger.info(
        "Starting Control Plane",
        extra={"version": settings.api_version, "log_format": settings.log_format},
    )

    app = FastAPI(
        title=settings.project_name,
        version=settings.api_version,
        openapi_tags=tags_metadata,
        description="""
## Relay Control Plane API

Self-hosted control plane for managing document collaboration and sharing via Relay.

### Features

* **Authentication** - JWT-based authentication with login/logout
* **User Management** - Admin endpoints for user CRUD operations
* **Share Management** - Create and manage document/folder shares with visibility controls
* **Access Control** - Role-based permissions (owner, editor, viewer)
* **Token Issuance** - Generate relay tokens for secure document access
* **Audit Logging** - Comprehensive activity tracking
* **Dashboard** - Statistics and insights for admins and users
* **Rate Limiting** - Protection against abuse (10 login attempts/min, 30 tokens/min)
* **Health Checks** - Kubernetes-compatible liveness/readiness probes

### Authentication

Most endpoints require authentication via JWT token in the `Authorization` header:

```
Authorization: Bearer <your-jwt-token>
```

Get a token by calling `POST /auth/login` with valid credentials.
        """,
        contact={
            "name": "Relay Control Plane",
            "url": "https://github.com/entire-vc/evc-team-relay",
        },
        license_info={
            "name": "BSL 1.1",
            "url": "https://github.com/entire-vc/evc-team-relay/blob/main/LICENSE",
        },
    )

    # Add rate limiter state
    app.state.limiter = limiter
    app.state.contact_limiter = MovingWindowRateLimiter(MemoryStorage())

    # Add middlewares (order matters - first added = outermost)
    app.add_middleware(PrometheusMiddleware)  # Metrics collection
    app.add_middleware(logging.RequestLoggingMiddleware)
    cors_origins = [o.strip() for o in settings.cors_allowed_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register exception handlers (order matters - most specific first)
    # Admin UI auth redirect (must be before generic handlers)
    async def admin_auth_redirect_handler(request, exc):
        return RedirectResponse("/admin-ui/login", status_code=302)

    app.add_exception_handler(AdminAuthRedirect, admin_auth_redirect_handler)
    app.add_exception_handler(StarletteHTTPException, errors.http_exception_handler)
    app.add_exception_handler(RequestValidationError, errors.validation_exception_handler)
    # Specific database errors before generic SQLAlchemyError
    app.add_exception_handler(IntegrityError, errors.integrity_error_handler)
    app.add_exception_handler(DataError, errors.data_error_handler)
    app.add_exception_handler(OperationalError, errors.operational_error_handler)
    app.add_exception_handler(SQLAlchemyError, errors.database_exception_handler)
    app.add_exception_handler(Exception, errors.general_exception_handler)
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    async def billing_entitlements_unavailable(request, exc):
        return await errors.http_exception_handler(
            request, StarletteHTTPException(status_code=503, detail=exc.message)
        )

    app.add_exception_handler(BillingEntitlementsUnavailable, billing_entitlements_unavailable)
    app.add_exception_handler(LimitExceededError, errors.limit_exceeded_handler)
    app.add_exception_handler(VisibilityNotAllowedError, errors.visibility_not_allowed_handler)

    # Mount static files for admin UI
    app.mount("/static", StaticFiles(directory="app/static"), name="static")

    # Prometheus metrics endpoint (no auth, no versioning)
    app.include_router(metrics.router)

    # Billing callback page (SSR, public — no /v1 prefix, matches plugin deep-link)
    app.include_router(billing.callback_router)

    # User-facing Device Flow /connect and /account/tokens pages (SSR, no /v1 prefix)
    app.include_router(connect_ui.router)
    app.include_router(account_ui.router)
    app.include_router(account_b2b.router)

    # Register v1 API routers
    app.include_router(contact.router)
    app.include_router(health.router, prefix="/v1")
    app.include_router(server.router, prefix="/v1")
    app.include_router(auth.router, prefix="/v1")
    app.include_router(device_auth.router, prefix="/v1")  # RFC 8628 Device Authorization Flow
    app.include_router(oauth.router, prefix="/v1")  # OAuth/OIDC authentication
    app.include_router(users.router, prefix="/v1")
    app.include_router(admin.router, prefix="/v1")
    app.include_router(admin_ui.router, prefix="/v1")  # Admin web UI
    app.include_router(dashboard.router, prefix="/v1")
    app.include_router(shares.router, prefix="/v1")
    app.include_router(invites.router, prefix="/v1")  # Share invite management (authenticated)
    app.include_router(invites.public_router, prefix="/v1")  # Public invite redemption
    app.include_router(tokens.router, prefix="/v1")
    app.include_router(keys.router, prefix="/v1")
    app.include_router(billing.router, prefix="/v1")  # Billing API (enterprise edition)
    app.include_router(web.router)  # Web publishing public API (prefix included)
    app.include_router(agent_keys.router)  # Agent key management (prefix included)
    app.include_router(agent_keys.self_router)  # Agent key self-revoke (prefix included)
    app.include_router(webhooks.router)  # Webhooks API (prefix included)
    app.include_router(webhooks.admin_router)  # Admin webhooks API (prefix included)
    app.include_router(billing_webhooks.router)  # Billing Service webhooks (prefix included)
    app.include_router(unsubscribe.router)  # Lifecycle email one-click unsubscribe (public)

    # Legacy routes (backward compatibility) - proxy to /v1 with deprecation warning
    app.include_router(health.router, deprecated=True)
    app.include_router(server.router, deprecated=True)
    app.include_router(auth.router, deprecated=True)
    app.include_router(oauth.router, deprecated=True)  # OAuth also available without /v1
    app.include_router(users.router, deprecated=True)
    app.include_router(admin.router, deprecated=True)
    app.include_router(admin_ui.router, deprecated=True)
    app.include_router(dashboard.router, deprecated=True)
    app.include_router(shares.router, deprecated=True)
    app.include_router(invites.router, deprecated=True)
    app.include_router(invites.public_router, deprecated=True)
    app.include_router(tokens.router, deprecated=True)
    app.include_router(keys.router, deprecated=True)

    @app.on_event("startup")
    def _bootstrap_admin() -> None:
        session_maker = get_sessionmaker()
        session = session_maker()
        try:
            auth_service.bootstrap_admin_if_needed(session)
        finally:
            session.close()

    @app.on_event("startup")
    def _validate_oauth_config() -> None:
        """Validate OAuth configuration on startup."""
        settings = get_settings()
        if settings.oauth_enabled:
            errors = []
            if not settings.oauth_issuer_url:
                errors.append("OAUTH_ISSUER_URL is required when OAuth is enabled")
            if not settings.oauth_client_id:
                errors.append("OAUTH_CLIENT_ID is required when OAuth is enabled")
            if not settings.oauth_client_secret:
                errors.append("OAUTH_CLIENT_SECRET is required when OAuth is enabled")
            if settings.oauth_default_role not in ("user", "admin"):
                errors.append(
                    f"OAUTH_DEFAULT_ROLE must be 'user' or 'admin', "
                    f"got '{settings.oauth_default_role}'"
                )
            if errors:
                error_msg = "OAuth configuration errors:\n  - " + "\n  - ".join(errors)
                logger.error(error_msg)
                raise ValueError(error_msg)
            logger.info(
                "OAuth enabled: provider=%s, issuer=%s, scopes=%s, auto_register=%s, "
                "admin_groups=%s",
                settings.oauth_provider_name,
                settings.oauth_issuer_url,
                settings.oauth_scopes,
                settings.oauth_auto_register,
                settings.oauth_admin_groups,
            )

    @app.on_event("startup")
    def _validate_oauth_state_secret() -> None:
        """Require OAUTH_STATE_SECRET when OAuth is enabled."""
        settings = get_settings()
        if settings.oauth_enabled and not settings.oauth_state_secret:
            raise ValueError(
                "OAUTH_STATE_SECRET is required when OAuth is enabled. "
                'Generate with: python -c "import secrets; print(secrets.token_hex(32))"'
            )

    @app.on_event("startup")
    def _validate_secrets() -> None:
        """H7: Fail-closed on known-insecure default credentials."""
        settings = get_settings()
        bad_jwt = ("dev-secret-change-me", "")
        if settings.jwt_secret in bad_jwt:
            raise RuntimeError(
                "JWT_SECRET is set to an insecure default. "
                "Generate a random value and set it in the environment: "
                'python -c "import secrets; print(secrets.token_hex(32))"'
            )
        # Only enforce MinIO credential check in production (non-SQLite) deployments.
        # SQLite is only used in tests and local development.
        is_sqlite = "sqlite" in settings.database_url
        if not is_sqlite:
            bad_minio = ("minioadmin", "")
            if settings.minio_secret_key in bad_minio:
                raise RuntimeError(
                    "MINIO_SECRET_KEY is set to the insecure default 'minioadmin'. "
                    "Change it before running in production."
                )
            if settings.minio_access_key in bad_minio:
                raise RuntimeError(
                    "MINIO_ACCESS_KEY is set to the insecure default 'minioadmin'. "
                    "Change it before running in production."
                )

    @app.on_event("startup")
    def _warn_control_plane_public_url() -> None:
        """Warn once (never fail) when CONTROL_PLANE_PUBLIC_URL is left at its placeholder."""
        message = get_settings().control_plane_public_url_warning
        if message:
            logger.warning(message)

    @app.on_event("startup")
    def _validate_billing_config() -> None:
        """M-16: require a Billing Service token once billing leaves stub mode."""
        settings = get_settings()
        if settings.billing_enabled and not settings.billing_stub_mode:
            scoped = settings.billing_signing_key_pem and settings.billing_signing_key_id
            if not scoped and not settings.billing_service_token:
                raise ValueError(
                    "BILLING_SIGNING_KEY_PEM + BILLING_SIGNING_KEY_ID (or legacy "
                    "BILLING_SERVICE_TOKEN) are required when billing is enabled "
                    "and stub mode is disabled."
                )

    @app.on_event("startup")
    def _bootstrap_relay_keys() -> None:
        """Load or generate Ed25519 keypair for relay token signing."""
        settings = get_settings()
        private_key, public_key, key_id = security.load_or_generate_relay_keypair(settings)
        # Store in app state for access during requests
        app.state.relay_private_key = private_key
        app.state.relay_public_key = public_key
        app.state.relay_key_id = key_id

    @app.on_event("startup")
    async def _start_telemetry_outbox() -> None:
        if posthog_service.enabled():
            app.state.telemetry_task = asyncio.create_task(posthog_service.run_outbox())

    @app.on_event("shutdown")
    async def _stop_telemetry_outbox() -> None:
        task = getattr(app.state, "telemetry_task", None)
        if task is not None:
            task.cancel()

    @app.on_event("startup")
    async def _start_metrics_collector() -> None:
        """Launch background metrics collection loop (60 s interval)."""
        app.state.metrics_task = asyncio.create_task(metrics_worker.run_metrics_collector())

    @app.on_event("shutdown")
    async def _stop_metrics_collector() -> None:
        """Cancel background metrics collection loop on shutdown."""
        task = getattr(app.state, "metrics_task", None)
        if task is not None:
            task.cancel()

    @app.on_event("startup")
    async def _start_retention_cleanup() -> None:
        """Launch background data-retention cleanup loop (24h interval, TR-48)."""
        app.state.retention_task = asyncio.create_task(retention_worker.run_retention_cleanup())

    @app.on_event("shutdown")
    async def _stop_retention_cleanup() -> None:
        """Cancel background retention cleanup loop on shutdown."""
        task = getattr(app.state, "retention_task", None)
        if task is not None:
            task.cancel()

    @app.on_event("startup")
    async def _start_device_auth_sweeper() -> None:
        """Launch background device-auth sweeper loop (60s interval)."""
        app.state.device_auth_sweeper_task = asyncio.create_task(
            device_auth_service.run_device_auth_sweeper()
        )

    @app.on_event("shutdown")
    async def _stop_device_auth_sweeper() -> None:
        """Cancel background device-auth sweeper loop on shutdown."""
        task = getattr(app.state, "device_auth_sweeper_task", None)
        if task is not None:
            task.cancel()

    return app


app = build_app()
