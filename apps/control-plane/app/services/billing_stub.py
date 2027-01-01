"""Local billing stub for development when Billing Service is not available."""

from __future__ import annotations

from typing import Any

from app.core.config import get_settings

STUB_PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "product_id": "prod_relay_free",
        "name": "Relay Free",
        "description": "For personal use",
        "price": None,
        "entitlements": {
            "max_shares": 3,
            "max_members_per_share": 3,
            "max_web_published": 1,
            "max_storage_bytes": 524288000,  # 500 MB
            "allowed_web_visibility": ["public"],
        },
    },
    "builder": {
        "product_id": "prod_relay_pro",
        "name": "Relay Builder",
        "description": "For creators and teams",
        "price": {"amount": 900, "currency": "USD", "period": "month"},
        "entitlements": {
            "max_shares": 10,
            "max_members_per_share": 10,
            "max_web_published": 5,
            "max_storage_bytes": 3221225472,  # 3 GB
            "allowed_web_visibility": ["public", "private"],
        },
    },
}


def _format_entitlement_value(value: Any) -> dict[str, Any]:
    """Format a raw entitlement value into the API response format.

    - list values → {"allowed": [...]}
    - numeric/None values → {"limit": N}
    """
    if isinstance(value, list):
        return {"allowed": value}
    return {"limit": value}


async def get_stub_entitlements(casdoor_id: str) -> dict[str, Any]:
    """Return Free plan entitlements for all users in stub mode."""
    free_plan = STUB_PLANS["free"]
    return {
        "plan": free_plan["name"],
        "subscription": None,
        "entitlements": {
            k: _format_entitlement_value(v) for k, v in free_plan["entitlements"].items()
        },
    }


async def get_stub_plans() -> list[dict[str, Any]]:
    """Return all available plans in stub mode.

    Shape matches the real Billing Service's GET /products response
    (evc-billing services/billing/app/api/products.py) field-for-field --
    the Obsidian plugin's AvailablePlan type is written against that
    contract and has no way to know at runtime it's actually talking to
    the stub. Previously this returned `product_id` (never `id`) and a
    singular `price` object instead of a `prices` array, so every plan's
    `.id` was `undefined` on the client and `plan.id === currentPlanId`
    (`undefined === undefined`) marked ALL cards "Current" at once
    (#b4a7e703; not a regression of #0689a244, a distinct client/server
    schema mismatch).
    """
    service_id = get_settings().billing_service_id
    plans = []
    for key, plan in STUB_PLANS.items():
        price = plan["price"]
        plans.append(
            {
                "id": plan["product_id"],
                "name": plan["name"],
                "service_id": service_id,
                "type": "subscription",
                "status": "active",
                "prices": [
                    {
                        "id": f"price_relay_{key}",
                        "amount": price["amount"] if price else 0,
                        "currency": price["currency"] if price else "USD",
                        "billing_period": price["period"] if price else "month",
                    }
                ],
                "entitlements": {
                    k: _format_entitlement_value(v) for k, v in plan["entitlements"].items()
                },
                "metadata": {},
            }
        )
    return plans


async def create_stub_checkout(casdoor_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Return stub checkout response (upgrade not available in stub mode)."""
    return {
        "checkout_url": "#stub-checkout-not-available",
        "subscription_id": None,
        "message": "Billing is in stub mode. Upgrade not available.",
    }


async def cancel_stub_subscription(casdoor_id: str) -> dict[str, Any]:
    """Return stub cancel response (cancellation not available in stub mode)."""
    return {
        "status": "not_available",
        "message": "Billing is in stub mode. Cancellation not available.",
    }


async def create_stub_portal_session(casdoor_id: str) -> dict[str, Any]:
    """Return stub portal session response."""
    return {
        "url": None,
        "message": "Billing is in stub mode. Portal not available.",
    }
