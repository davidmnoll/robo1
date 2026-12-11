# Capability migration inventory and acceptance gates

The shared [composition specification and fixtures](../shared/composition/README.md) establish the target contract. Each row below identifies an existing integration boundary and the evidence needed to retire its independent dispatch or permission logic. A row stays open until it passes through its normal user or device entry point.

| Integration boundary today | Migration and retirement check |
|---|---|
| [Broker, bundles and role grants](../api/app/capabilities.py), [shared protocol](../shared/capability.proto), [Python](../shared/protocol.py) and [TypeScript](../shared/protocol.ts) message definitions | Add versioned signature discovery, definition validation, scoped invocation and evidence correlation at the broker. Run identical positive and negative wire vectors against each transport adapter. Preserve durable facts, FRESH provenance, votes and tombstones across upgrade. |
| [Robot media and control gateway](../api/app/main.py), [driver and camera grants](../api/app/driver_seat.py) | Bind **Drive** to both stream control grants atomically. Validate current authority at the receiving boundary. Exercise browser control, REST velocity, stale grants, handoff and reconnect. Remove parallel command switches only after every supported path reaches that boundary. |
| [Car admission and equipment claims](../api/app/routers/car_routes.py), [station visits](../api/app/station_options.py), [persisted models](../api/app/models.py) | Map existing defaults, split seats, named session groups and device requirements to typed obligations. Compare admission and claim decisions on existing car layouts. Verify device loss, two clients on one account, duplicate claims, and reconnect. Retire duplicate role and capability vocabularies after stored rows and older clients round-trip. |
| [Web dashboard](../web/public/index.html), [car editor](../web/public/js/cars.js), [website stations](../web/public/js/websiteStation.js), [station SSO](../api/app/routers/station_sso.py) | Render preset actions and editor obligations from the same published definition. Verify a solo rider can use a preset without opening an editor, a group can vote, and a website receives only its authorized visit-scoped identity. |
| [Desktop table host](../virtual-lobby/src/games/TableHost.ts), [table routing](../api/app/routers/table_routes.py), [table client](../web/public/js/tableRoom.js) | Adapt host actions and DOM updates to a visit-scoped game protocol. Keep the rules, queue and scorecards on the game host. Test reconnect with a saved game and two same-account sessions playing distinct turns. A browser cannot pick the authenticated writer of a turn. |
| [Desktop host](../virtual-lobby/src/main.ts), [screen sharing](../virtual-lobby/src/ScreenStudio.ts), [Map Studio](../virtual-lobby/src/Simulation.ts) | Run one executor per hosted station window. Preserve simultaneous hosting and play, collaborative screen-input policy, and on-demand streams. Closing or replacing the host must fence its old executor before a replacement dispatches work. |
| [Native device integration](../virtual-lobby/src/DeviceNode.ts), [native ROS](../virtual-lobby/src-tauri/src/ros.rs), [device CLI](../device-cli/src/main.rs) | Share contract/version vectors across web, desktop, iOS, Android and CLI. Exercise local ROS, supported Bluetooth/network transports, device loss and cancellation. Existing host credentials remain scoped to the selected station. |
| [ROS bridge](../ros-bridge/camera_forwarder.py), [Rosmaster controller](../bots/rosmaster-a1_pi/rosmaster_robot/controller.py), [sim controllers](../sim/controllers), [API preflight world](../api/app/virtual_world.py) | Give adapters the same units, frame identities, command and outcome signatures. Record which outcomes each backend can actually prove. Run the inspection fixture through a recording adapter first, then a simulator, then supervised hardware. Verify physical stop and device-specific limits before enabling real motion. |
| [Station feed](../api/app/station_feed.py), [media graph](../api/app/media_graph.py), [media pipes](../api/app/routers/media_pipes_routes.py), [external stream routes](../api/app/routers/streaming_routes.py) | Express resource acquisition and release as handles with provider and visit indices. Verify two viewers share an upstream, disconnect releases only their subscription, audio routing/muting survives migration, and cancellation closes the correct external relay. |
| [Guest bookings](../api/app/routers/public_bookings.py), [billing](../api/app/billing.py), [wallet routes](../api/app/routers/wallet_routes.py) | Bind guest operations to the reservation, rover, expiry and grant. Use stable effect IDs for metered usage. Exercise guest and signed-in contention, webhook replay, expired access, and one charge for one executed effect. |
| Spanning all hosts and clients | Add durable run state, a provider invocation journal, definition distribution, restart reconciliation, and a support/version handshake. Test interruption at each persistence/send boundary, including replacement of a live host. A transport-level acknowledgement alone cannot retire a physical command. |

## Robot Drive preset

The robot preset publishes the built-in `Drive@2` bundle at `GET /api/stations/{id}/workflow`. The driver data channel includes its digest, the command-to-role bindings, the peer's session ID and its current grants. The camera input defaults to the driver session. Claiming both controls is atomic. In the car editor the owner can split either control, and a second session can claim it. Changing the layout updates permissions on connected peers while their video continues. Releasing a role invalidates that grant immediately. Resuming a disconnected seat rotates its grant.

On a server-simulated robot station, send a planar Twist to `POST /api/robots/{namespace}/cmd_vel` with the account bearer token, `X-Drive-Session` and `X-Drive-Grant` from the active driver. An accepted command expires after 200 ms unless refreshed. The simulator accepts linear X in world units per second and angular Z in radians per second. The physical adapter still needs calibration and supervised stop verification before it can take velocity commands on this route.

Run `PYTHONPATH=api api/.venv/bin/python api/tests/drive_workflow_trial.py` to exercise the HTTP and WebRTC entry points with two peers and an isolated station database.

## Desktop host replacement

A signed-in station editor can select **Take over hosting** when another updated desktop window holds the station. The gateway binds that confirmation to the current host connection, stops delivering rider actions to it, and waits for the connection, its map streams, and its pending gateway mutations to finish before admitting the replacement. Other stations continue to host independently. A host running an older build must disconnect first. Yahtzee saves remain on the hosting computer.

## Rollout order

1. **Contract review.** Run the shared fixtures and compare them with the existing broker, drive, seat and Yahtzee suites. Agree on identities, outcomes, cancellation and reconciliation before adding network handlers.
2. **One real vertical slice on dev.** Route the inspection through the broker to a recording provider. Reconnect a real browser, restart the executor during capture, and replay evidence. Compare legacy and new decisions in shadow mode using recorded inputs. Only one path may dispatch effects.
3. **A second host and protocol.** Run the table fixture on the desktop host, including two live sessions on one account. Publish a composition and invoke it as a child capability from another definition. Exercise incompatible versions and a host downgrade.
4. **Migrate each inventory row.** Keep legacy messages as adapters until usage, conformance results and stored-data upgrades establish parity. Switch the authoritative dispatcher per station and version. On rollback, drain or reconcile active runs before returning authority to the earlier dispatcher.
5. **Retire old paths.** Require tests for discovery, authorization, invocation, cancellation, accounting and client UX across every supported entry point. Remove obsolete handlers only after they have no independent side effects or callers that still need them. Keep platform or hardware acceptance explicitly open wherever it has not been exercised.

### Joining as the station host

A remote station owner assigns **Host** in the station member editor. Owners and editors can also host. The grant belongs to the account at that station. The occupied seat belongs to a connected session and identifies its current car at join time. Disconnecting releases the seat. A delegated host can operate a station and receive tasks. Station settings and billing still require editor or owner access.

A browser connects to `/api/internal/ws/lobbies?desktop=1`, authenticates with the existing `{lobby, token}` message, then sends:

```json
{"type":"join_station","role":"host","capabilities":["task/human_language"]}
```

The `studio_ready` response includes the seat's role, car, session and capabilities. Camera hosts also offer `video/produce` and optionally `guidance/receive`. Existing desktop registrations use the same seat lease. A station key identifies a machine host.

Riders use the ordered WebRTC table channel. The host receives task events on its authenticated socket. Both send frames of type `task/human_language`. Send `sync` to read the feed, or `propose` from a rider with a UUID and a description. Each connected rider session at proposal time gets one vote. The proposer approves automatically. The host can send `assert` on an assigned task. Every original voter must then approve completion. One rejection reopens the assigned task. Send the task ID and its last observed revision with every vote, assertion or withdrawal. A disconnected voter can return during the same car visit, or the host or proposer can withdraw the task.
