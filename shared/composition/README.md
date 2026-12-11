# Capability composition protocol v1 proposal

**Status:** executable contract for review. The Python model exercises deterministic decisions offline, and the dev inspection trial exercises the same model over the station broker. Production clients and providers still speak the existing protocol. The fixtures below are the acceptance criteria for introducing a production executor.

A station publishes a versioned capability signature. A primitive supplies a handler for it. A composition supplies a graph with an entry step for the same signature. Callers bind a provider, submit typed inputs, and observe evidence for one declared outcome. Publishing a composition confers no authority over its dependencies. [Current wire envelope](../capability.proto) · [Migration inventory](../../docs/capability-migration.md)

## Value dependencies

The executable fragment supports finite, named nominal types indexed by earlier resource identities. There is no arbitrary expression evaluation. For example, the following result binds a photo for the chosen target, then an approval for that particular photo.

```text
Inspect : Π(target : Target).
    inspected(Σ(photo : Photo(target)). Approval(photo))
  | blocked(Obstacle(target))
```

The product describes a family of operations indexed by an input. An outcome tag selects a branch. The sum packages a witness and the fields that depend on it. Arrival, capture, and review are effects performed by calling providers. Their evidence is what allows execution to continue.

### Serialized definitions

* The key in the contract catalog names the operation and its immutable version. Inputs and each outcome payload are ordered lists of fields. A field is `[name, nominalType, ...indexNames]`. An index refers to a previously bound field or input. A runtime value carries its type, resource ID, and ordered index IDs. Production providers must use canonical, scoped identities and authenticate the evidence. A typed string alone conveys no authority.
* A definition names the contract it `implements`, its `entry`, and its `steps`. Each step has a `call`, either a named provider slot or a session-valued `provider_input`, and an argument mapping from callee fields to in-scope variables.
* An `on` branch binds the selected outcome fields to local names and either continues with `next` or returns a tagged result. The checker validates argument and result indices on every reachable branch and demands an arm for every declared outcome. Binding a fresh photo invalidates earlier values that depended on the old photo.
* A loop re-enters a named step with a fresh invocation identity. Retake is an explicit review outcome. An interrupted call never implicitly loops. Production publication must also specify a run expiry and an effect budget for loops.
* `distinct` contains pairs of session inputs that must differ. The station binds these from authenticated, live attachments. Two sessions on one account can satisfy the constraint. Refresh or a new connection may reclaim an existing seat only under that seat's reconnect policy. The account, car visit, session, and invocation have separate identities.

[Contract catalog](../../api/app/workflows/contracts.json) · [Inspection definition](inspection.json) · [Table definition](../../api/app/workflows/table.json)

## Execution and wire integration

1. The publisher checks the complete definition and pins its content plus referenced contract versions. The production registry must also pin referenced composite definitions, reject recursive call cycles, and negotiate protocol support with providers. A run has one authoritative executor identified by station, visit, run ID and executor epoch. Remote stations execute on their host. API-hosted stations execute on the gateway.
2. Before dispatch, resolve a live provider and verify the current session grant, station and visit scope, applicable limits and available budget. The production executor persists the step intent and a stable invocation ID before sending. The same invocation ID is the provider's deduplication key. A composite used as a child inherits the parent deadline, authority limits and cancellation scope.
3. Use the existing `CapMessage` goal/proof envelope. A proposed invocation goal on a registered operation path carries definition version, run and invocation IDs, and typed arguments in the body. Store these in the existing constraint payload at integration time. The provider proves progress or a terminal outcome with typed fields and provenance linking to the admitted goal. The adapter derives provider identity from its authenticated connection. The executor checks that identity, run, pending invocation, outcome and indices before advancing. An acknowledgement of receipt can update progress. Arrival requires separate evidence. The existing per-writer `prev` chain continues to order evidence on its path.
4. Persist accepted evidence, new bindings and the next program position atomically. Duplicate and late deliveries leave state unchanged. On restart, restore the pinned version and query the provider about the pending invocation. If the provider cannot determine whether a physical action occurred, mark the run as needing reconciliation and stop automatic progress. The reference model demonstrates restoring a waiting checkpoint without dispatching a second call. The dev trial below uses SQLite checkpoints with compare-and-swap and a separate recording-provider journal. Production host replacement and physical-effect reconciliation remain open.
5. Cancellation makes subsequent successful outcomes ineligible to advance the run. Send a cancellation for the active invocation, persist the stopping state and require matching stop evidence. If confirmation is unavailable, expose “stop unconfirmed” and keep the run blocked. Local E-stop, manual override and the motor watchdog apply even if the executor is offline. A fresh grant and explicit action are required to resume after takeover.

For example, an inspection capture can use the following proposed goal body. The enclosing path selects the camera provider. The broker supplies the writer identity, visit grant and hash of the received wire bytes.

```json
{"op":"invoke","contract":"Capture@1","run":"inspection-7","invocation":"inspection-7/2","args":{"target":{"type":"Target","id":"meter-7","indices":[]},"arrival":{"type":"Arrival","id":"a1","indices":["meter-7"]}}}
```

The corresponding proof body can carry the terminal evidence below. The executor accepts it only from the bound camera, for the pending authorized invocation. Both the goal and outcome payloads ride inside the existing path/verb/body/prev envelope.

```json
{"value":{"contract":"Capture@1","run":"inspection-7","invocation":"inspection-7/2","outcome":"captured","fields":{"photo":{"type":"Photo","id":"p1","indices":["meter-7"]}}},"provenance":{"goal":"<hash of admitted goal>","writer":"<authenticated caller>"}}
```

The first wire integration should use the broker's existing LINEAR/FRESH goal admission and evidence machinery. Resource indices belong in typed evidence. Raw video, audio and low-latency joystick updates stay on negotiated streams. Opening, binding, authorizing and closing those streams are capability operations. Parallel join, race, and distributed cancellation need additional conformance cases before publication supports them.

## Try the fixtures

From the repository root, run:

```sh
python3 -m unittest discover -s shared/composition -v
```

The offline inspection checks blocked navigation, retake, stale evidence, dependent resource identity, reconnect, and takeover. The table plays one turn per distinct session and checks the expected writer, grant and turn after reconnect. Account authentication and real game rules have separate existing regression suites. No hardware, simulator, database or credentials are needed for the reference command.

An authoring UI should edit the same serialized definition used here. Connecting **Arrived** to **Capture** offers the bound target and arrival as inputs. Selecting **Retake** connects back to capture. A station visitor sees **Inspect meter**, progress, the requested review, and **Stop**. Assigning both drive and camera to one session remains the ordinary rover preset.

## Dev broker recovery trial

Run the command below with the private dev station owner's `ROBO1_USERNAME`, `ROBO1_PASSWORD` and `LOBBY_ID` in the environment. It uses the API virtual environment and connects to dev.robo1.app. Webots and the robot can stay offline.

```sh
api/.venv/bin/python shared/composition/inspection_trial.py
```

The recording host publishes three temporary, run-specific capability paths. The executor uses a separate authenticated connection. Each proof signs its path, the hash of the exact request, and the result with the trial provider's pinned Ed25519 key. The existing broker enforces station access and goal grants. An executor checkpoint and an independent provider journal live in separate local SQLite files for the trial's lifetime.

The supervisor kills the executor after the provider commits a one-pixel image and before it sends capture evidence. A new executor queries the same invocation, finishes review and checks the photo identity and count. A second run withholds stop acknowledgement while the supervisor checks the durable stopping state. An unknown invocation leaves the executor waiting for reconciliation. The fixture's image bytes and terminal outcome commit in one transaction. A physical device needs its own recovery mechanism for effects outside the journal transaction.

This exercises the host-side inspection protocol. Station clients still need a published definition registry, session-scoped grants and provider binding before they can run user-authored workflows.

### Publishing a remote workflow

In a remote station's editor, open **Capability workflow**, choose a protocol-v1 JSON bundle and select **Publish workflow**. Use a fresh station when trying a different version. The API accepts the same bundle at `PUT /api/stations/{id}/workflow`. Readers with station access can retrieve the pinned bundle and SHA-256 digest with GET. Publishing identical content is idempotent. Existing Yahtzee editors can still submit `{"entry":"PlayTable@1"}`.

A bundle supplies `protocol`, `entry`, `definitions` and `contracts`. Include every reachable contract and composite definition. An operation with only a signature needs a provider on the host. Built-in operation versions retain their original signatures and definitions. Remote publication currently accepts finite graphs. Primary entry session inputs must be pairwise distinct. An optional `session_defaults` mapping lets another input use its primary session until a second device claims that role. A caller must preserve the distinct-session requirements of its children.

[RelayPractice@1](examples/relay-practice.json) accepts a course and two sessions, Starter and Finisher. It invokes the existing two-turn round and returns the Finisher's move as evidence. The gateway derives the seats from the uploaded definition. The desktop Yahtzee host supports single-round compositions with compatible input bindings and its exact child definition. Other protocols can use their own board host. Hosts must advertise the digest they can execute before receiving any rider actions.

Run the full two-session example with `PYTHONPATH=api api/.venv/bin/python api/tests/table_trial.py --custom`.

### Multiplayer session providers

A step with `"provider_input":"red"` invokes the operation on the session bound to `red`. Its named arguments independently specify the participants and resources the operation acts on. For example, `TakeTurn@1(table, player=red)` returns move evidence indexed by that table and player. A parent can bind its own `starter` input to the child's `red`. The gateway follows those bindings through nested definitions to discover which operations each incoming session must handle. Session values produced during execution are resolved at their workflow step.

Clients report versioned `handlers` with their ordinary car device report. A report describes what that session can handle. The accepted car visit and current workflow step determine who can act. The gateway supplies hosts with `car.workflow_handlers[operation][input]`, containing the assigned session identifier, and rechecks the sender on incoming actions.

For a custom workflow, add `"interchangeable_sessions":["starter","finisher"]` to the published bundle when either participant can do either job. Those primary inputs must require the same versioned handlers. With matching seat requirements, one eligible session per rider, and enough riders to fill the open seats exactly, unanimous station selection assigns the seats. Explicit claims take precedence. The built-in two-player table offers this by default for its generated seats. Different roles, extra devices, and additional sessions from the same account can use the car editor.

### Proposed public sessions and task API

The guided-camera station implements a first durable task API with leased attempts and camera-observed outcomes. See [Walking to a station landmark](../../docs/waypoint-goals.md) for its current endpoints. The session-wide design below also covers future handlers.

A durable task session groups authorized participants and their tasks under one stable ID. Each participant can attach a phone, desktop client or agent through an authenticated connection. Station visits, media subscriptions and control grants have their own lifetimes. Losing the assigned phone pauses an active walking task and clears its live guidance grant. The task ID and goal remain available to authorized clients.

The first proposed Python and TypeScript clients would wrap the same HTTP operations:

| Operation | Contract |
|---|---|
| Create or join | Create a station-scoped task session, or join its existing ID with an authorized account or scoped invitation. Joining grants only the role specified by the station. |
| Submit | Provide a published capability version, typed arguments, desired outcome and participant bindings. Persist the pinned definition and return a stable task ID. Scope an idempotency key to the caller and session; a matching retry returns the original ID. |
| Read or follow | Retrieve current status, the participant or evidence being awaited, and terminal results. A cursor permits resuming event delivery after a client restarts. Check authorization on every read. |
| Cancel | Record the request, fence further dispatch and ask the active provider to stop. Report acknowledgement or an unconfirmed stop. |
| Provide evidence | Authenticate the bound provider and validate its invocation ID, outcome, typed fields and resource indices. Duplicate evidence has no additional effect. |

For a first test, the task asks a phone holder to show a named object. The holder may accept, decline, or disconnect. The requester confirms the object is visible to complete the task. A video frame arriving or a joystick cue being delivered is insufficient evidence. Persist task state and the confirmation with their authors. Recording camera contents would require a separate explicit operation and retention policy.

For an assigned walking goal, the API server owns the guidance loop. The caller submits a destination and completion condition. After the holder accepts, the server resolves a fresh display grant for that phone, evaluates the latest localized observations, and sends a short-lived walking or camera cue. The phone displays the suggestion and reports observations or a human response. The server decides the next cue and verifies arrival against the goal. Each cue carries the task, participant binding, grant epoch, sequence and expiry. The phone drops expired or superseded cues. Old cues are never replayed to a reconnecting phone.

When the server detects loss of the assigned phone connection or its heartbeat lease expires, persist an active-to-paused transition with reason `participant_disconnected`, invalidate the cue grant, and fence pending dispatches from that execution epoch. The phone independently clears its last cue on disconnect or expiry. Paused tasks issue no new cues. A client polling the API sees the paused state, reason and last confirmed progress. Losing a status viewer has no effect on execution. Late disconnect events from a replaced connection cannot pause its successor, and a disconnect cannot reopen a terminal task.

Loss of localization and manual takeover also pause the task, with distinct reasons. Reconnecting only makes the participant available. An explicit resume after fresh consent, reauthorization and a new pose creates a new execution epoch and replans for the original destination. An authorized caller can cancel while paused. The same durable task ID spans these transitions.

Evaluate Temporal behind this API with one workflow ID per task and ordinary database records for session membership. Test waiting overnight, worker restart, duplicate submission, cancellation while offline, and provider replacement. Keep effects idempotent at the provider. Keep WebRTC frames and high-frequency joystick samples off workflow history. Compare recovery and operational cost with the existing checkpoint implementation before choosing the production backend.
