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
