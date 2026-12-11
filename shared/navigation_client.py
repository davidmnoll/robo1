"""Standard-library client for an authenticated Robo1 station's waypoint goals."""
import json
from urllib.request import Request, urlopen
from uuid import UUID, uuid4


class NavigationClient:
    def __init__(self, api_url, token, station_id):
        self.base = f"{api_url.rstrip('/')}/stations/{int(station_id)}/navigation"
        self.token = token

    def _request(self, path, method="GET", data=None, request_id=None):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if request_id:
            headers["Idempotency-Key"] = request_id
        body = json.dumps(data).encode() if data is not None else None
        request = Request(self.base + path, data=body, headers=headers, method=method)
        with urlopen(request, timeout=15) as response:
            return json.load(response)

    def map(self):
        return self._request("/map")

    def submit(self, destination, map_revision, *, request_id=None, on_blocked="pause", on_disconnect="pause"):
        goal = dict(destination=destination, map_revision=map_revision,
                    on_blocked=on_blocked, on_disconnect=on_disconnect)
        return self._request("/tasks", "POST", goal, request_id or str(uuid4()))

    def status(self, task_id):
        return self._request(f"/tasks/{UUID(task_id)}")

    def cancel(self, task_id):
        return self._request(f"/tasks/{UUID(task_id)}/cancel", "POST")
