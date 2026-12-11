# Walking to a station landmark

An editor hosts a guided camera station on the phone and uploads a JSON map in **Waypoint tasks**. Coordinates are metres east and north. Each link identifies a walkable connection surveyed by the editor.

```json
{"points":{"Door":[0,0],"Hall":[2,0],"Desk":[2,3]},"links":[["Door","Hall"],["Hall","Desk"]]}
```

In the rider’s **Walking destination** panel, select each landmark and download its marker. Put the printed markers at the corresponding locations. Print new markers after changing the map. Select a destination and request a walk. To change it, choose a new destination and select **Replace waypoint**. Each rider has one current walking destination per station. Replacing it cancels their previous outstanding request and releases its attempt. The phone holder can accept the new destination. On the phone, accept the task, show the current marker and confirm the facing direction to receive a cue. If a link is obstructed, mark it blocked to request a different route. The map supplies the walkable links and the holder reports unexpected obstacles.

The goal succeeds when the API decodes the destination marker for this station and map revision, with all four sides measuring at least 64 pixels in a 320 × 240 camera sample. This establishes marker visibility at that image scale. It does not measure the holder’s distance in metres. The holder can also choose **Check marker** to test the goal independently of an attempt.

## Using the API

With a signed-in station rider or editor token, use the following routes under `/api/stations/{id}/navigation`.

| Request | Purpose |
| --- | --- |
| GET /map | Read landmark names, positions, links and revision. |
| PUT /map | Publish an editor’s map. |
| POST /map/segments | Stitch a surveyed segment using its points, links and base_revision. Include two shared named landmarks for alignment. |
| GET /marker?landmark=Desk | Download the current landmark PNG. |
| POST /tasks | Submit destination and map_revision. Supply an Idempotency-Key header to safely retry. |
| GET /tasks/{id} | Read the desired observation, measured evidence, current attempt and outcome. |
| POST /tasks/{id}/cancel | Cancel an outstanding request. |

Using the Python client from the repository root:

```python
from shared.navigation_client import NavigationClient

client = NavigationClient("https://dev.robo1.app/api", token, station_id)
task = client.submit("Desk", client.map()["revision"], request_id="walk-to-desk-001")
print(client.status(task["id"])["outcome"])
```

A five-second renewable lease gives one connection permission to issue cues for a goal. The API checks its epoch on each attempt message. Only a matching camera observation succeeds. With the default policies, losing the connection or exhausting the available routes pauses the attempt and keeps the goal open. Set `on_blocked` to `error` to make exhaustion a terminal error, or `on_disconnect` to `cancel` to abandon a disconnected task. Reaccepting a paused task starts a fresh attempt. Submitted goals and outcomes survive an API restart.

## Simulator and station video

In Map Studio the arrival predicate is a simulated position within 0.10 m of the selected map point. The controller checks this position each tick, including when intermediate waypoints remain.

For station video, an optional WebRTC offer field such as `"goal":{"mode":"first_frame","min_width":320,"min_height":240}` requests a finite goal. The relay compares the frame it receives against those dimensions. The default maintain mode keeps consuming frames until stopped. Send `{"type":"playback_status"}` over the feed signaling connection to inspect the track and frame measurements. These observations are from the relay. Measuring presentation on a viewer’s screen would require a receiver acknowledgement.

## Click a floor waypoint

In a guided-camera station, the holder selects a rider and holds the rear camera facing straight down over a textured floor, with the top of the phone pointing forward. Grant motion/orientation access if the phone requests it. The first usable view establishes the origin. Move slowly with overlap between views. The minimap appears when localization succeeds. The rider clicks or taps the **live video** to replace the current destination. Robo1 registers the clicked image against the map, so the point stays fixed as the camera moves. Guidance resumes after relocalization. The phone holder remains responsible for choosing a clear walking path.

The map covers a planar surface and uses the width of the first camera view as its unit. It stores visual features for up to 64 overlapping keyframes in host-session memory. Blank floors, large viewpoint changes, front cameras and unavailable orientation data prevent localization. The outline shows observed floor coverage. It does not certify obstacle clearance. The printed-landmark task above remains available for durable requests and surveyed routes.

Map Studio uses its authored world geometry. A floor click resolves to XY metres in the station frame. Clicking the sky, a wall or a visible object cannot place a floor waypoint. The minimap marks the current destination. Webots Apartment uses aligned camera and depth sensors, its known camera mount, GPS and attitude to check that the selected ray hits the floor. ROS stations can publish an existing occupancy map. The gateway can also register overlapping laser scans into its fallback grid when the station supplies scans without a map.

## Supplying a game's map and minimap

`navigation/map` identifies the coordinate frame and spatial model. `ui/minimap` supplies the presentation of that model. Both use the same stable `map_id`. Keep the ID stable across camera motion, and change it when replacing the coordinate system. The game can compute either capability from its own state. A board host can send these frames to an attached peer via the existing `table_update` message. Send current snapshots on the peer's `sync` event.

```json
{"type":"navigation/map","map_id":"track","units":"m","polygons":[[[0,0],[6,0],[6,4],[0,4]]]}
```

Web, desktop and mobile web UI sessions report the versioned handlers `RenderMinimap@1` and `PlaceWaypoint@1` to their car. Receiving a map alone keeps the minimap hidden. To request the built-in client widget, send `{"type":"ui/minimap","map_id":"track","requested":true}`. Send `requested:false` to hide it. The UI capability depends on the map.

For a custom minimap, publish separate polygons or a rendered RGBA image. For example, this one-pixel image covers a six-by-four-metre rectangle.

```json
{"type":"ui/minimap","requested":true,"map_id":"track","width":1,"height":1,"bounds":[0,0,6,4],"rgba":"AJlV/w==","position":[2,1],"goal":[5,3]}
```

Bounds are minimum X, minimum Y, maximum X, maximum Y. Image pixels run left to right and top to bottom. Supply up to 96 × 96 pixels in base64 RGBA. Both presentations accept optional position and goal coordinates. A driving host can publish the same payloads as bot-scoped capability values, with pose and waypoint telemetry referencing the same map ID. A board game retains control of its movement rules and can omit a waypoint entirely.


A board host can enable map clicks by publishing `{"type":"navigation/waypoint","map_id":"track","inputs":["map"]}` to the rider. A click then produces a `table_event` with `event:"waypoint"`, `input:"map"`, and a world-space `point:[x,y]`. The host decides how to use the point. A minimap without this capability is display-only. A driving provider can advertise `["camera"]`, `["map"]`, or both, according to the projections it implements. Camera clicks require an observed floor projection. The phone’s stitched map and the built-in virtual drive provider support both inputs.
