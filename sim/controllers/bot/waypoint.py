"""Short, renewable camera waypoints for a Webots differential-drive rover."""
import math
import queue
import time


class Waypoint:
    def __init__(self, depth, gps, attitude):
        self.depth = depth
        self.gps = gps
        self.attitude = attitude
        self.events = queue.Queue(maxsize=32)
        self.target = None
        self.lease = None
        self.expires = 0.0

    def update(self, manual):
        now = time.monotonic()
        x, y, _ = self.gps.getValues()
        yaw = self.attitude.getRollPitchYaw()[2]
        pose_ready = all(map(math.isfinite, (x, y, yaw)))
        while not self.events.empty():
            received, cmd = self.events.get_nowait()
            lease = cmd.get("lease")
            if cmd.get("type") == "aim_cancel":
                self.target = None
            elif now - received < 0.4 and isinstance(lease, str) and 0 < len(lease) <= 64:
                if cmd["type"] == "aim_point":
                    self.target = None
                    u, v = cmd.get("u"), cmd.get("v")
                    if not pose_ready or not all(type(k) in (int, float) and 0 <= k <= 1 for k in (u, v)):
                        continue
                    w, h = self.depth.getWidth(), self.depth.getHeight()
                    z = self.depth.getRangeImage()[min(h-1, int(v*h))*w + min(w-1, int(u*w))]
                    if not math.isfinite(z) or not 0.35 < z < 6:
                        continue
                    side = (1-2*u) * math.tan(self.depth.getFov()/2) * z
                    bearing = yaw + math.atan2(side, z)
                    distance = math.hypot(side, z) - 0.3
                    self.target = (x + distance*math.cos(bearing), y + distance*math.sin(bearing))
                    self.lease, self.expires = lease, received + 0.4
                elif self.target and self.lease == lease and received < self.expires:
                    self.expires = received + 0.4
        if manual or not pose_ready or now >= self.expires:
            self.target = None
        if self.target is None:
            return None
        dx, dy = self.target[0] - x, self.target[1] - y
        distance = math.hypot(dx, dy)
        if distance < 0.06:
            self.target = None
            return (0, 0)
        error = math.remainder(math.atan2(dy, dx) - yaw, 2*math.pi)
        turn = max(-0.9, min(0.9, 2*error))
        speed = min(0.14, distance) if abs(error) < 0.17 else 0
        if speed:
            w, h = self.depth.getWidth(), self.depth.getHeight()
            depths = self.depth.getRangeImage()
            corridor = [depths[row*w+col] for row in range(h//2, 2*h//3, 4)
                        for col in range(w//3, 2*w//3, 4)]
            if any(math.isnan(d) or d < 0.25 for d in corridor):
                self.target = None
                return (0, 0)
        return ((speed - 0.08*turn)/0.033, (speed + 0.08*turn)/0.033)
