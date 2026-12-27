"""URL utility functions for handling reverse proxy scenarios."""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from fastapi import Request

from app.core.config import get_settings

ACCOUNT_B2B_URL = "/account/billing?tab=b2b"
ACCOUNT_OAUTH_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def sanitize_account_return_path(raw: str | None) -> str | None:
    """Allow only local, known account pages after browser login."""
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return None
    if "\\" in raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return None
    if raw in (ACCOUNT_B2B_URL, "/account/?tab=b2b"):
        return ACCOUNT_B2B_URL if get_settings().billing_service_id == "relay-ru" else None
    parsed = urlsplit(raw)
    if parsed.path not in ("/account", "/account/", "/account/tokens"):
        return None
    path = "/account/" if parsed.path == "/account" else parsed.path
    return f"{path}?{parsed.query}" if parsed.query else path


def get_base_url(request: Request) -> str:
    """Get the externally-reachable base URL for building links (invites, etc).

    Deliberately does NOT trust X-Forwarded-Proto/X-Forwarded-Host/Host from
    the request: those are client-supplied and, if this path is reachable
    without going through a proxy that overwrites them, an attacker could
    point a victim's invite email at an attacker-controlled domain (the
    classic Host-header-injection / password-reset-poisoning pattern) —
    semgrep's directly-returned-format-string finding on the old header-built
    f-string flagged exactly this. Same fix already used in shares.py for the
    same reason: settings.control_plane_public_url is a fixed,
    deploy-time-configured value nothing in the request can steer.

    Args:
        request: FastAPI request object (kept for call-site compatibility and
            as the request.base_url fallback below).

    Returns:
        Base URL with no trailing slash (e.g. "https://cp.example.com").
    """
    settings = get_settings()
    if settings.control_plane_public_url:
        return settings.control_plane_public_url.rstrip("/")

    # No public URL configured — fall back to what uvicorn saw directly
    # (correct only when not behind a reverse proxy).
    return str(request.base_url).rstrip("/")


def build_invite_oauth_urls(base_url: str, token: str, oauth_provider_name: str) -> dict[str, str]:
    """Build the invite-page + OAuth authorize/callback URLs for a given invite token.

    `token` is a raw, unvalidated URL path parameter by the time it reaches
    here (get_invite_public_info() returns is_valid=False rather than 404ing
    on an unknown token), so it's attacker-influenced. base_url is trusted
    (get_base_url()), but quote() the token before re-embedding it in a URL
    path/query segment so it can't smuggle in an extra `&`/`#`/`/` and desync
    the query string oauth_authorize_url nests it inside (semgrep var-in-href
    on invite.html's oauth_authorize_url link).

    Returns: {"invite_page_url", "oauth_callback_url", "oauth_authorize_url"}.
    """
    safe_token = quote(token, safe="")
    invite_page_url = f"{base_url}/invite/{safe_token}/page"
    oauth_callback_url = f"{base_url}/v1/auth/oauth/{oauth_provider_name}/callback"
    oauth_authorize_url = (
        f"{base_url}/v1/auth/oauth/{oauth_provider_name}/authorize"
        f"?redirect_uri={quote(oauth_callback_url, safe='')}"
        f"&return_url={quote(invite_page_url, safe='')}"
    )
    return {
        "invite_page_url": invite_page_url,
        "oauth_callback_url": oauth_callback_url,
        "oauth_authorize_url": oauth_authorize_url,
    }


def build_admin_oauth_urls(base_url: str, oauth_provider_name: str) -> dict[str, str]:
    """Build the OAuth authorize/callback/return URLs for the admin-ui login page.

    Same shape as build_invite_oauth_urls(): the API's existing
    /v1/auth/oauth/{provider}/callback does the token exchange and sets the
    invite_token cookie, then redirects to return_url. Here return_url points
    at /admin-ui/login/oauth/complete, which turns that cookie into an admin
    session (or bounces to the 2FA step) — see admin_ui.py.

    Returns: {"oauth_authorize_url"}.
    """
    oauth_callback_url = f"{base_url}/v1/auth/oauth/{oauth_provider_name}/callback"
    admin_return_url = f"{base_url}/admin-ui/login/oauth/complete"
    oauth_authorize_url = (
        f"{base_url}/v1/auth/oauth/{oauth_provider_name}/authorize"
        f"?redirect_uri={quote(oauth_callback_url, safe='')}"
        f"&return_url={quote(admin_return_url, safe='')}"
    )
    return {"oauth_authorize_url": oauth_authorize_url}


def build_connect_oauth_return_url(base_url: str, next_path: str) -> str:
    return f"{base_url}/connect/oauth/complete?next={quote(next_path, safe='')}"


def build_connect_oauth_url(
    base_url: str,
    oauth_provider_name: str,
    next_path: str,
) -> str:
    """Build the OAuth authorize URL for /connect or /account/tokens login.

    `next_path` must already be sanitized to a relative /connect or /account path.
    All query parameters are percent-encoded with quote() so nothing can break out
    of the href or query string.
    """
    safe_provider = quote(oauth_provider_name, safe="")
    oauth_callback_url = f"{base_url}/v1/auth/oauth/{safe_provider}/callback"
    connect_return_url = build_connect_oauth_return_url(base_url, next_path)
    return (
        f"{base_url}/v1/auth/oauth/{safe_provider}/authorize"
        f"?redirect_uri={quote(oauth_callback_url, safe='')}"
        f"&return_url={quote(connect_return_url, safe='')}"
    )
