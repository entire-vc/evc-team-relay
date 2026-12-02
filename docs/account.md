# Browser account

`/account/` provides plan, subscription status, usage, the available plan catalog,
and the latest 20 recorded subscription events. It uses the existing browser
session and the configured OAuth provider, including its two-factor flow.
Opening the account never creates an agent key. Key management remains at
`/account/tokens`, and device authorization remains at `/connect`.

The account reads the same billing services as the Obsidian API. Prices, currency,
periods, and limits come from the instance catalog. `BILLING_SERVICE_ID=relay-ru`
selects the Russian interface; the default `relay` uses the English interface.
The configured instance logo and icon are reused. A catalog failure is displayed
as an error while successfully fetched usage remains visible.

Subscription history consists of verified webhook audit events for the current
identity, with a timestamp and event label. It is not an invoice or charge ledger.
Webhook payloads, identifiers, and other users' events are never returned.

## Checkout gate

Account checkout is disabled by default. Reading the account does not require
payment approval. `BILLING_WEB_CHECKOUT_ENABLED=true` enables the browser entry
point only when billing is enabled, stub mode is disabled, and
`CONTROL_PLANE_PUBLIC_URL` is configured. Enable it separately for each instance
only after the applicable provider, terms, recurring-payment behavior, and money
operation permissions have been approved. Catalog availability is not approval.

The server validates the selected product and price against the active catalog
for its service. It supplies the authenticated identity and a stable retry key to
the existing subscription API. The browser cannot supply a charge amount or
return destination. Existing plugin checkout retains `BILLING_RETURN_URL`.
Browser checkout returns to the configured public URL at
`/account/?checkout=returned` instead.

The return query is informational. It never activates a subscription and does
not trust a `status=success` or subscription identifier from the browser. It
invalidates the current user's cached entitlements and reads the authoritative
billing state again. Activation and duplicate-notification handling remain in
the existing authenticated webhook and billing services. The account does not
infer automatic renewal from a monthly or yearly catalog period.

## Verification and rollback

Run the focused account, device authorization, and billing tests through the
repository's required test limiter. Check both instance configurations at 1440
and 393 pixels, including sign-in, session expiration, logout, catalog failure,
month/year prices, and subscription-history isolation. On an approved payment
path also verify return and authoritative confirmation, with a replayed signed
notification producing one event.

There is no schema migration. To withdraw account checkout, disable
`BILLING_WEB_CHECKOUT_ENABLED` and deploy through the instance's existing CI job.
To withdraw the account itself, deploy the previously verified control-plane
artifact or a reviewed revert through the same deployment route. Keep the
existing OAuth configuration and billing catalog intact.
