# Production release tasks

## Release blockers

- [ ] **Enforce private-lobby access on browser WebSockets.** Authenticate the connection and authorize lobby access before subscribing to chat or capabilities, replaying data, or granting a pilot or viewer role. Verify that signed-out users and users from another lobby receive no private data or roles, and that authorized users can still connect. [WebSocket handlers](api/app/main.py#L7982)
- [ ] **Scope robot media offers to the authenticated bridge’s lobby.** Check robot ownership before closing an existing connection or changing stream state. Verify that a bridge from another lobby cannot interrupt the current stream and that the authorized bridge can reconnect. [Bridge dispatch](api/app/main.py#L7671) · [Media offer handler](api/app/main.py#L8164)
- [x] **Render user-supplied dashboard values as text.** Replace unsafe HTML interpolation in lobby and robot cards and review the remaining dynamic templates. Verify that names and descriptions containing HTML display literally in search results, lobby details, and management views. [Lobby cards](web/public/index.html#L1708) · [Robot cards](web/public/index.html#L4080)
- [x] **Validate wallet top-ups before posting credit.** Set the checkout currency from the wallet and verify paid status, currency, and amount against the expected top-up before crediting it. Test unpaid, mismatched, successful, and duplicate confirmations. [Checkout creation](api/app/billing.py#L758) · [Wallet webhook](api/app/routers/wallet_routes.py#L292)
- [x] **Prevent overlapping paid reservations.** Claim each robot’s time slot atomically, expire unpaid holds, and handle payment confirmations that arrive after a hold expires. Verify that two overlapping checkouts on PostgreSQL produce at most one confirmed reservation and that any payment for an unavailable slot is reconciled. [Availability query](api/app/main.py#L3188) · [Payment confirmation](api/app/routers/wallet_routes.py#L351)
- [x] **Require production billing configuration before serving paid traffic.** Set production mode before the first API container starts. Make the deployment check require the expected billing mode, configured Stripe credentials and webhook secret, and a disabled test faucet. Verify fresh-VM startup and missing-credential behavior. [VM startup](terraform/templates/startup.sh.tmpl#L41) · [Billing settings](api/app/main.py#L167) · [Readiness probe](api/app/main.py#L7199) · [Deployment check](.github/workflows/terraform.yml#L234)

## Release verification

- [x] **Verify the release commit from a clean checkout.** Include the required new API modules and routers, dashboard CSS and JavaScript, and virtual-lobby simulation module. Build both frontends and start the API from the exact commit intended for deployment.
- [ ] **Rehearse the database upgrade.** Run startup and migrations against a staging copy of the existing production PostgreSQL schema and verify existing users, lobbies, and robots remain accessible.
- [ ] **Exercise the signed-in browser flows.** Check home, search, lobby details, chat, lobby management, and robot controls on desktop and mobile layouts.
- [ ] **Exercise Stripe end to end in test mode.** Use Stripe-issued events to verify wallet top-ups and robot reservations, including retries and delayed confirmations, and reconcile the resulting wallet and booking records.
- [ ] **Verify live robot media in staging.** Connect a bridge and browser, check video and audio, and reconnect the authorized bridge while confirming that other lobbies’ streams stay available.
