# Production release tasks

## Release blockers

- [x] **Enforce private-lobby access on browser WebSockets.** Authenticate the connection and authorize lobby access before subscribing to chat or capabilities, replaying data, or granting a pilot or viewer role. Verify that signed-out users and users from another lobby receive no private data or roles, and that authorized users can still connect. [WebSocket handlers](api/app/main.py#L7982)
- [x] **Scope robot media offers to the authenticated bridge’s lobby.** Check robot ownership before closing an existing connection or changing stream state. Verify that a bridge from another lobby cannot interrupt the current stream and that the authorized bridge can reconnect. [Bridge dispatch](api/app/main.py#L7671) · [Media offer handler](api/app/main.py#L8164)
- [x] **Render user-supplied dashboard values as text.** Replace unsafe HTML interpolation in lobby and robot cards and review the remaining dynamic templates. Verify that names and descriptions containing HTML display literally in search results, lobby details, and management views. [Lobby cards](web/public/index.html#L1708) · [Robot cards](web/public/index.html#L4080)
- [x] **Validate wallet top-ups before posting credit.** Set the checkout currency from the wallet and verify paid status, currency, and amount against the expected top-up before crediting it. Test unpaid, mismatched, successful, and duplicate confirmations. [Checkout creation](api/app/billing.py#L758) · [Wallet webhook](api/app/routers/wallet_routes.py#L292)
- [x] **Prevent overlapping paid reservations.** Claim each robot’s time slot atomically, expire unpaid holds, and handle payment confirmations that arrive after a hold expires. Verify that two overlapping checkouts on PostgreSQL produce at most one confirmed reservation and that any payment for an unavailable slot is reconciled. [Availability query](api/app/main.py#L3188) · [Payment confirmation](api/app/routers/wallet_routes.py#L351)
- [x] **Require production billing configuration before serving paid traffic.** Set production mode before the first API container starts. Make the deployment check require the expected billing mode, configured Stripe credentials and webhook secret, and a disabled test faucet. Verify fresh-VM startup and missing-credential behavior. [VM startup](terraform/templates/startup.sh.tmpl#L41) · [Billing settings](api/app/main.py#L167) · [Readiness probe](api/app/main.py#L7199) · [Deployment check](.github/workflows/terraform.yml#L234)

## Release verification

- [x] **Verify the release commit from a clean checkout.** Include the required new API modules and routers, dashboard CSS and JavaScript, and virtual-lobby simulation module. Build both frontends and start the API from the exact commit intended for deployment.
- [x] **Rehearse the database upgrade.** On dev PostgreSQL, the schema built from main (cbf9f83) upgraded twice and preserved the seeded user, lobby, and robot. The dev rollout also retained its six pre-existing rows in each of those tables.
- [x] **Exercise the signed-in browser flows.** On dev release `a8d94b9`, isolated Chrome profiles reloaded the signed-in home page and exercised search, lobby detail, management, and chat at 1200 px and 390 px. The mobile billing editor fit the viewport. After returning from management, two Chrome clients each displayed the same chat message once. Robot controls opened and the stream played through the public gateway.
- [x] **Exercise Stripe end to end in test mode.** Use Stripe-issued events to verify wallet top-ups and robot reservations, including retries and delayed confirmations, and reconcile the resulting wallet and booking records. Stripe sandbox webhooks credited a USD 5 top-up, scheduled a USD 5 automatic-capture test reservation, and refunded an expired hold in full. Regression tests covered duplicate delivery.
- [x] **Verify live robot media in staging.** Chrome decoded 640×480 video and a generated audio tone from a simulated bridge through the public dev gateway. During a reconnect, the second lobby’s Chrome viewer advanced from 16 to 138 decoded frames. The reconnected primary stream delivered both video and audio again. With both bridges still sending, gateway resident memory held at 226 MiB at each 30-second sample for two minutes.

## Production configuration

- [x] **Configure production for the selected Stripe sandbox.** Production uses the test API keys, a dedicated signing secret, and a disabled faucet. A signed test payment credited USD 5 and returned to the production dashboard. Live billing requires separate live credentials and reconciliation of sandbox balances before switching.
- [x] **Verify the desktop editor and web pilot in the same dev lobby.** The native editor connected with its saved, masked key. In Desktop Map Studio, Chrome drove Map Camera 2.4 meters, tilted its camera 27°, and displayed a newly placed wall while streaming. The gateway rendered the video from the shared map.

## Lobby permissions

- [x] Move capability configuration and billing settings into Edit Lobby and require owner or assigned editor permission on the API. Keep role assignment and Stripe payout access owner-only.
- [x] Add per-capability audiences for joiners, viewers, and pilots. Verify with five separate Chrome accounts that an editor can publish and save rates, that changing the audience updates open lobby windows, and that revoking an editor removes access.

## Desktop-hosted DOM lobby

- [x] Host Yahtzee rules, seat ownership, scoring, and the saved scorecard on the desktop. Verify thirteen-round play, bonus scoring, a held die, and turn handoff.
- [x] Send actions and board updates over an ordered WebRTC data channel. Verify two guest clients, reconnect, shared chat, and delivery of a generated voice tone.
- [x] Let owners and assigned editors manage public guest invitations with an optional password. Verify password denial, lobby-scoped guest access, and invite revocation.

## Unified desktop hosting

- [x] Put Map Studio, Yahtzee, ROS 2, and screen or window sharing in one desktop lobby-type picker.
- [x] Let owners and editors sign in and choose a lobby without a host key. Build a separate dev app with local, dev, and production environments.
- [x] Connect to rosbridge or launch native ROS 2 without Docker. Verify topic discovery and a live message in the packaged macOS app.
- [x] Share a screen or window and support individual control grants on a VNC source. Verify two Chrome guests can send mouse and keyboard input, then revoke one and stop sharing.
- [x] Require the lobby owner's active On-Demand Membership for server-rendered map cameras. Keep desktop rendering available by default and stop gateway rendering when membership expires.

- [x] Model desktop and robot hosts as remote lobbies. The desktop chooses its activity, and the gateway negotiates a board or screen presentation with viewers. Offer an explicitly server-hosted map only to subscribed owners and keep remote lobbies remote when their desktop disconnects.

## Dependent capability composition

- [x] Specify the dependent product and sum fragment, invocation lifecycle, session binding and migration gates. Exercise offline inspection and two-session table definitions against the same reference interpreter, including use of a composed provider as a child.
- [x] Run inspection through the dev broker with a recording provider, durable checkpoints, provider deduplication, restart reconciliation and cancellation acknowledgement.
- [x] Run the game composition on the desktop host and verify two live sessions, reconnect and saved-game compatibility.
- [x] Publish PlayTable@1 on dev, run its pinned PlayRound@1 child with two authenticated sessions, resume after host restart, reject a downgraded host and an unclaimed session, and restore cancellation.
- [x] Derive table seats from the pinned publication for the station picker, car editor, gateway and host. Verify custom names and existing claims survive publication and two Chrome sessions can fill a new station without manual seat configuration.
- [x] Deploy dev API images on the existing VM and check public readiness after dashboard installation. Verified Terraform planned no VM change, the running and boot images matched, and the Google certificate serial survived the release.
- [x] Preserve and restore the dev Caddy certificate and ACME account across VM replacement. Verified a trusted HTTPS handshake from an isolated Caddy instance using the Secret Manager backup.
- [x] Run the Drive preset through the shared workflow interpreter. Verified atomic motion and camera grants, immediate camera handoff, simulator REST velocity, input expiry and reconnect on the deployed dev image. Verified the controls in two Chrome sessions.
- [x] Transfer desktop hosting only after the previous window releases the station. Verified a live Yahtzee handoff, Map Studio and screen host replacement, rejection of stale edits and takeover requests, concurrent hosting at another station, and the desktop confirmation UI against dev.
- [x] Publish finite remote workflow bundles from the station editor, validate and pin their definitions, and negotiate a compatible host. Verified RelayPractice through the public dev editor, two authenticated seats, restart and cancellation.
- [x] Derive combined, split and distinct session assignments from published workflow inputs. Verify the car editor and live rover grants with two same-account Chrome sessions, remote host input bindings, and the strict two-player game.
- [x] Bind desktop table turns to the named sessions in the published child invocation. Verify reversed input order, two same-account riders, host restart, exactly one completed round, and cancellation against the dev gateway.
- [x] Bind multiplayer capability handlers to named session inputs through nested calls. Automatically seat two friends on unanimous arrival at a published Yahtzee station, preserve explicit assignments, and verify session-specific turns and reconnect.
- [ ] Migrate and retire each remaining entry point using the [migration inventory](docs/capability-migration.md).

## Durable task sessions

- [ ] Prototype the [task API and SDK contract](shared/composition/README.md#proposed-public-sessions-and-task-api) for create, join, assign, status, events and cancellation. Use a phone inspection with human confirmation as the first end-to-end task.
- [ ] Compare Temporal with the checkpoint executor for a long-lived task. Verify disconnect, reauthorization, worker restart, duplicate delivery, and cancellation before enabling physical effects.

## Guided phone camera

- [x] Host the foreground phone camera from a remote station editor, relay live FPV, and let the phone holder select a rider for walking and camera cues. Exercise selection, key release, disconnect, and track shutdown with two browser clients.
- [ ] Verify camera prompts, background shutdown and guidance latency on a physical iPhone and Android phone.
- [x] Replace a rider’s previous open waypoint when they submit a new destination at the same station.
- [x] Use a server-decoded destination marker to settle durable phone waypoint goals independently of route attempts. Fence competing attempts and expose the observation and outcome to the rider.
- [x] Compare simulated pose with the goal after obstacle-aware routing and compare station video frames with the viewer’s requested dimensions.
- [x] Stitch overlapping downward phone-camera views into a session floor map, place a waypoint from the live video, and compare the observed camera position with that target.
- [x] Allow games to supply authored spatial maps, request ui/minimap separately, and opt into map or camera waypoint interactions.
- [ ] Verify phone floor mapping on physical devices and add obstacle observations and metric calibration.

## Car layouts and station sessions

- [x] Give robot stations a combined Drive action, optional separate camera and drive controls, and a session-specific reconnect grant. Verify two Chrome sessions on one account, explicit handoff, a stopped drive after disconnect, and continuous video using a test camera.
- [x] Add a car editor for splitting and merging controls. Let station editors suggest capability groups and require separate connected sessions for selected seats. Verify one account can fill two game seats from two sessions, a second claim from one session is rejected, and a disconnected session releases its seat.
- [x] Carry the car visit and the distinct player identities to the desktop game host. Keep each rider’s scorecard and turn within the car’s table.

## Stations, cars, and the desktop client

- [x] Open the shared web dashboard and station editor by default in the desktop app. Allow signed-in owners and editors to start and stop a remote host from the editor and keep hosting while browsing.
- [x] Offer Map Studio, Yahtzee, ROS 2, and screen or window sharing in the desktop editor. Keep the dev environment selector and generate shareable web invitations.
- [x] Add mutual friends, car invitations, solo cars, and shared station search and selection.
- [x] Evaluate station roles and reported cameras, microphones, and gamepads across the car. Preserve individual editing rights and check private station admission (host sponsorship added below).
- [x] Verify a web passenger can sit down, start Yahtzee, and roll dice while the desktop host browses. Recheck active room and robot stream access as the car changes.

## Station host windows and car voting

- [x] Open each desktop host in a separate editor window, keep the main window available to play, and scope native ROS processes to their host windows.
- [x] Let riders invite friends, browse independently, and suggest replacement destinations. Count each rider once and require unanimous approval before the car travels. Reset the vote when its membership changes.
- [x] Attach the car and authenticated rider identities to station sessions through WebRTC. Deliver car arrival and departure to the host and let station logic send views to an individual rider or an entire car.
- [x] Verify two concurrent hosts, solo self-play, counterproposals, stale and duplicate approvals, and the original shared-seat Yahtzee prototype (superseded below).

## Mid-game departures and reconnects

- [x] Keep eligible riders at their approved station after a passenger leaves. Recheck station requirements and cancel pending votes when the roster changes.
- [x] Restore the car’s Yahtzee seat, scorecard, dice, and holds on refresh. Let the desktop host skip an absent car and let it resume before the match finishes.
- [x] Play a two-car game through thirteen categories in Chrome with a mid-turn refresh, passenger departure, and disconnected opponent.

## One car per Yahtzee table

- [x] Give each rider an individual scorecard and turn. Support a solo game and keep other cars in arrival order until the table is available.
- [x] Keep queued players off the active board, show the completed scorecard after promotion, and allow a disconnected car 30 seconds to return before handing its table to a waiting car.
- [x] Let a car discover and enter a private station when a rider owns it or is its signed-in desktop host. Keep station editing and keys scoped to the individual account.
- [x] Verify a private three-car playtest with the owner as a passenger, two riders completing 26 turns, and two solo cars advancing in order.

## Website stations and rider roles

- [x] Create a website station from its URL, open it in the rider's browser or embed it, and support a shared room URL for each car visit.
- [x] Let owners and editors define required play roles and riders claim, switch, or release a slot. Wait for all required roles before admitting the car.
- [x] Support consent-based Robo1 game sign-in with PKCE, scoped game identities, car visits, and role lookup.
- [x] Verify two-rider contention, browser session reuse, shared room launch, one-time code exchange, and role release in Chrome.
- [x] Verify the packaged macOS client opens the car's room in the default browser. Hide robot controls on website stations.

## Mobile ROS hosts and device CLI

- [x] Open the native ROS host from the remote station editor on iOS and Android. Keep the gateway connection independent of local DDS discovery.
- [x] Add an embedded ROS 2 publisher/subscriber for Wi-Fi and hotspot networks and a BLE notification adapter for mobile and desktop.
- [x] Add a standalone device CLI for ROS publishing, listening, and direct server hosting. Verify communication between native ROS participants and live readings in a Chrome rider session.
- [x] Build and inspect the iOS simulator and ARM64 Android dev packages, including their native libraries and network and Bluetooth permission declarations.
- [ ] Verify multicast discovery over a physical phone hotspot and readings from a physical BLE peripheral on both platforms.
- [x] Verify the phone-sized editor handoff and return path against a real gateway. Build CLI binaries for Linux ARM64, Linux x64, and Apple silicon.
- [x] Connect the release CLI to the deployed dev gateway over TLS and verify both the initial and next device reading reach a browser rider.

## Mobile store beta

- [x] Brand the web, desktop, iOS and Android clients as Robo1. Verified macOS bundles, mobile and store beta builds, and the dev web rollout.

- [x] Build the first ARM64 Android release bundle locally for `app.robo1.app`, sign it with the dedicated Robo1 upload key, validate the bundle and signature, and configure GitHub Actions with the same key.
- [ ] Upload version code 1000 to the Robo1 internal testing track and verify Play Console accepts it.
- [x] Configure Apple signing and upload the first signed iPhone beta for `app.robo1.app` to TestFlight from GitHub Actions.
- [x] Upload iPhone build 0.1.0.15 to TestFlight with the iOS 27.1 SDK and iOS 15.0 deployment target. Verify both values in the archive before upload.
- [x] Fix the login page's extra viewport-height scroll and verify the layout at 390 × 667 and 390 × 844 in Chrome.

## First-time robot setup

- [ ] Let the owner select a robot and pair over SSH. Verify a fingerprint from a setup QR code when available, or offer explicit first-use trust. Remember the host key and require re-pairing if it changes.
- [ ] Use owner-provided credentials or an existing SSH key to read the running ROS service configuration. Suggest the domain, verify discovery with a participant or topic, and keep manual entry for ambiguous results.
- [ ] Test on a freshly powered robot. Host a private station, join from a second account in a car, verify a changing sensor reading, and check recovery after locking and unlocking the phone.

## Public domains

- [x] Serve the production dashboard and API at `www.robo1.app` and development at `dev.robo1.app`. Use the respective dashboard origin for checkout and sign-in returns.

## Audio routing and first paid pilot

- [x] Exercise two simulated station inputs and two riders over WebRTC, including group mute transitions, robot speaker voting and simultaneous talkback. Reproduced on the dev API image in isolation. The listener measured approximately 5,000 PCM amplitude units with group routing both off and on. Zero sampled robot output frames contained both rider tones before encoding.
- [x] Enforce group mute on forwarded rider tracks for initial subscriptions and renegotiation. Verify that a rider sending robot-only audio is inaudible to every other rider before, during and after speaker votes.
- [x] Mix concurrent rider talkback into one paced robot speaker stream. Verify both steady tones coexist in the same outgoing PCM frames and remain audible after Opus decoding.
- [x] Create the one-robot paid pilot and fleet expansion plan in `commercializaiton/README.md`.

## Public station booking pages

- [ ] Set up Postmark integration for transactional email. Verify the sending domain and test delivery of a guest’s reservation confirmation and session link.

- [x] Let station editors publish a location, daily hours, a bookable robot and an optional video preview.
- [x] Support account-free Stripe reservations and a private session link that opens WebRTC driving during the paid slot.

## Agent cars and station equipment (brainstorm)

- [ ] Prototype a read-only monitoring session in Webots. Give an agent a car seat, an owner, a station-scoped observation grant, a spending limit and an expiry. Keep the existing shared feed live while the session is active. Record monitoring compute and external delivery separately.
- [ ] Trial a separate, revocable drive grant in simulation. An operator taking control should cancel the agent’s outstanding command, and handing control back should require an explicit action.
- [ ] Model a station-resident car for its robots and human operators. Let the rover expose drive inputs and camera, audio and telemetry outputs. Let an attached PTZ module expose just its camera controls and stream. Prototype one parent/child connection and track usage once per service, with the customer as payer and the station operator as payee.

## Simulator adapters and real-hardware acceptance

- [x] Route Shift+I/K to camera-native zoom when the ROS camera advertises it. Keep the software crop available for future use.
- [x] Cover native zoom step sizes, both lens limits, relative zoom and unsupported cameras in the hardware-free Rosmaster tests.
- [ ] Verify optical lens travel in both directions on the fitted Rosmaster camera with the updated robot package and bridge.

- [x] Stream the Webots ceiling camera through the station-level `video/feed` capability. Two Chrome sessions decoded 640×512 video on dev from one on-demand ROS subscription. Leaving one session kept the other playing, and leaving both released the subscription.
- [x] Publish the fixed Webots ceiling camera on `/camera/image_raw`. Verify timestamped 640×512 images of the apartment and both TurtleBots from the dev ROS bridge.
- [x] Implement **Move to here** as a spatial navigation goal. Resolve the marked camera point to a waypoint in a stable map frame. Plan around obstructions and replan if the path changes. Stop within the configured arrival tolerance and report arrival only after stopping. Verify in simulation that the robot reaches a marked point behind an obstacle, retains the same target when the camera turns, and stops with a blocked outcome when no safe route exists. Webots acceptance measured a 0.61 m detour, a 5.8 cm final error and zero wheel commands at arrival and on enclosure. [Repeat the apartment trial](sim/README.md#webots-waypoint-acceptance-trial).
- [x] Verify capability-driven camera waypoints and Shift sprint on dev. In Webots Apartment, Chrome received 320×240 video, right-click drove at 0.14 m/s, W cruised at 0.143 m/s, Shift+W reached 0.22 m/s, and Space stopped the robot. Alt+W, emulated left-stick press and touch dispatched waypoint commands.
- [x] Run Webots Apartment as a private dev station, verify browser camera and wheel control, and share its Linux GUI locally through authenticated macOS Screen Sharing.
- [x] Document a repeatable camera-based cruise and turn calibration trial in `sim/README.md`.
- [ ] Measure the same calibration course on the physical rover and save the validated gains for its camera setup.

- [x] Exercise the production Rosmaster joystick and motor callbacks with a recording driver. Verify command loss, normal release and restart, input limits, and wall-clock jumps. Run `python3 -m unittest discover -s bots/rosmaster-a1_pi/tests -v`.
- [x] Measure end-to-end command loss on the guest drive page through WebRTC, the ROS 2 bridge, DDS and the Rosmaster controller. Five of six baseline Chrome disconnects exceeded 500 ms. After the gateway sent neutral on input expiry, ten alternating forward/reverse trials reached motor zero in 337–386 ms. See `api/tests/drive_disconnect/README.md`.
- [ ] Repeat on the physical Rosmaster and measure wheel motion through a complete stop. Verify bridge WebRTC negotiation with the installed ROS/Python dependency versions.

- [ ] After public station booking pages, bridge Map Studio, Webots (`sim/worlds/turtlebot_apartment.wbt`), Gazebo and Isaac Sim through Robo1's transport, control, capability and billing interfaces. Keep `api/app/virtual_world.py` as a lightweight pre-flight and smoke-test backend.
- [ ] Define one sim/real contract for the Rosmaster and all simulator adapters. Specify `linear_mps` and `angular_rps`, camera pan/tilt units, frames of reference, axes/signs, camera resolution/aspect options and frame timestamps. Expose supported hardware and limits through `GET /api/lobbies/{id}/capabilities`; verify the same client against each backend by changing only the station ID.
- [ ] Gate real-hardware script control on verified bridge-side motor zero within 300–500 ms of command loss, speed and acceleration clamps, browser/local human override and a priority E-stop. Exercise disconnects, stale commands and conflicting inputs in simulation and on supervised hardware.

## Unified robot control API (sim-to-real)

- [ ] Expose a scoped token-authenticated robot control API and minimal Python client that works identically across simulated and physical lobbies by switching `lobby_id`. Include latest camera frame + telemetry observation, velocity/controller actuation with a mandatory dead-man timeout, discrete commands, and capability discovery.
- [ ] Enforce server- and bridge-side safety overrides so a human pilot or local operator stop always supersedes API commands, with configurable speed clamps.
- [ ] Record timestamped video and state/action logs (`.mp4` + `.jsonl`) per API session so users can export evaluation runs.
- [ ] Verify one unmodified Python script completes the same navigation task on a simulated lobby and on the physical Rosmaster A1 lobby by changing only `lobby_id`.
