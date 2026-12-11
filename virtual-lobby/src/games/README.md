# Desktop DOM games

Yahtzee is the first desktop-hosted game. Choose **DOM game (Yahtzee)** when creating the lobby, then connect Virtual Lobby with its lobby key. Open **Play Yahtzee** in the web dashboard. Under **Edit Lobby → Lobby access**, save a public or password-protected invitation and copy its link. Guests enter a display name. They can use voice and lobby chat without an account.

## Game logic

`Yahtzee.ts` defines a serializable game state, an action reducer, and a view for each participant. The reducer verifies whose turn it is and what moves are legal before updating state. The view returns keyed text and button nodes with stable IDs. Each participant receives their own view, so a spectator can see the dice without receiving enabled scoring buttons.

`TableHost.ts` owns the state and revision counter. It persists accepted moves on the desktop, compares each participant's new view with their previous view, and sends changed nodes, removed IDs, and ordering changes. For another game, start with its state, reducer, and per-player render function. Keep dice rolls, scoring, and turn validation on the host.

## Transport

The browser uses an ordered, reliable WebRTC data channel to the gateway. The gateway attaches the authenticated participant identity and relays events to the desktop over its existing lobby WebSocket. Desktop updates return along the same path. The browser renders a small set of supported elements using text content. Game scripts and HTML never cross the connection.

A click carries the button ID and last displayed revision. The host sends a snapshot on join, reconnect, or revision mismatch. Lobby audio is mixed at the gateway with each listener's own voice excluded. Voice and chat continue if the game host disconnects. The scorecard resumes when the same desktop profile reconnects. **New game** on the host clears the scorecard and seats.

Two distinct-session seats play the bundled [PlayRound@1 definition](../../../api/app/workflows/table.json). A scored category completes one turn. The host stores the graph position and its typed move evidence alongside the version 2 scorecard. The gateway supplies a station- and car-scoped identifier for each live seat claim. Reconnecting the table channel with the same car session preserves that binding. Closing the car session releases the claim. A replacement session can explicitly reclaim a seat and continue its scorecard.

Run the two-session trial from `api` with `PYTHONPATH=. .venv/bin/python tests/table_trial.py` and Node 26. It uses a temporary local database, two WebRTC clients, and the desktop TableHost running in a separate Node process. It restarts the host after the first score, reconnects the second client, and reads the two session-indexed moves from the persisted round. Run `node --test virtual-lobby/tests/yahtzee.test.mjs` from the repository root for older scorecards and game rules.

A station editor can publish **PlayTable@1** from the desktop Yahtzee hosting screen while the host is disconnected. Publishing supplies the Red and Blue session seats from the workflow inputs. Existing seat names, device requirements, and valid claims carry over in their configured order. The editor endpoint is `PUT /api/stations/{id}/workflow` with `{"entry":"PlayTable@1"}`. Signed-in users with station visibility can discover the immutable publication with GET on the same URL. It contains the parent, its PlayRound@1 child, and the three contract signatures. Host registration negotiates the SHA-256 digest of that bundle. Existing stations remain on their previous hosting path until publication.

Both moves and the parent result are saved with the scorecard. The active player can stop a pending round; the host owner can then start a new game. The host also accepts a published parent that calls the bundled two-seat round. The parent maps its named session inputs to the first and second turns. The gateway supplies those bindings for the visit, so changing the roster order or the rider who clicks Sit does not change who plays first. Run the trial with `--custom --reverse-inputs` to exercise this with a reordered declaration, a host restart and two sessions on one account. For a deployed-gateway trial, run the same Python command with `--dev` using `ROBO1_TRIAL_USER` and `ROBO1_TRIAL_PASSWORD` for a dedicated idle account. The trial creates and removes its own private station.
