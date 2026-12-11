# Website stations

Choose **Website** in the station editor and paste an HTTPS URL. A name is optional. Riders vote for the station as usual, then use **Open** to launch it in their browser. On desktop this uses the system default browser, including the site's existing login in that browser profile.

**Show inside station** enables a sandboxed iframe. Sites that prohibit framing or require access to first-party cookies can use the **Open** link. Robo1 does not proxy the website, share browser cookies, or synchronize tabs. A game with a room URL can include the literal placeholder `{car}` in its path or query. Each rider gets the same opaque room value for that visit. Treat this value as a room identifier, never as proof of identity.

Owners and editors can list game roles under station entry requirements, one per line. Each role has one slot per car. Each rider can claim one slot, switch to an available slot or release their slot. All listed roles must be filled before launch. Extra riders may participate without a role. These choices never grant station management permissions.

## Sign in with Robo1

The station owner can register an exact same-origin HTTPS callback in **Game sign-in**. Its client ID is `station-<numeric station ID>`. Implement OAuth 2.0 authorization code with S256 PKCE as a public client. API paths below are relative to the station's gateway origin. Exchange the code and read the profile from the game's backend. A browser-only integration also needs its origin allowed by the gateway's CORS configuration.

1. On the game site, generate and retain a random state and PKCE verifier in the user's login session. Compute the base64url-encoded SHA-256 challenge without padding.
2. Navigate the browser to `/api/station-sso/authorize` with `client_id`, `redirect_uri`, `response_type=code`, `scope=profile`, `state`, `code_challenge_method=S256`, and `code_challenge`. Use a top-level browser window for consent.
3. The rider signs into Robo1 if needed and approves sharing their game identity, station, car and role. Verify the returned state against the saved value, including on cancellation. Handle `error=access_denied`.
4. Within 60 seconds, POST a URL-encoded form to `/api/station-sso/token` with `grant_type=authorization_code`, `client_id`, the exact `redirect_uri`, `code`, and `code_verifier`. Codes are single use.
5. Call `GET /api/station-sso/profile` with the returned bearer token. The JSON fields are `sub` (a game-specific account identifier), `station` (station ID), `car` (the shared visit identifier), and `role` (claimed name or null). Establish the website's own session using the verified subject. The token expires after ten minutes and the profile endpoint rechecks station access and role readiness. Recheck the profile for decisions that depend on current car membership or roles.

The provider exposes an OAuth profile endpoint. Games requiring OpenID Connect discovery or ID tokens need a compatible adapter. Set `STATION_LOGIN_PAGE` to the trusted dashboard URL for custom hosting. The default uses the deployment's configured public frontend URL. Plain HTTP is supported on loopback addresses for development.
