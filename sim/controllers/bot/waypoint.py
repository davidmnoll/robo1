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
        x, y, height = self.gps.getValues()
        roll, pitch, yaw = self.attitude.getRollPitchYaw()
        pose_ready = all(map(math.isfinite, (x, y, height, roll, pitch, yaw)))
        while not self.events.empty():
            received, cmd = self.events.get_nowait()
            lease = cmd.get("lease")
            if cmd.get("type") == "aim_cancel":
                self.target = None
            elif now - received < 0.4 and isinstance(lease, str) and 0 < len(lease) <= 64:
                if cmd["type"] == "aim_point":
                    u, v = cmd.get("u"), cmd.get("v")
                    if not pose_ready or not all(type(k) in (int, float) and 0 <= k <= 1 for k in (u, v)):
                        continue
                    w, h = self.depth.getWidth(), self.depth.getHeight()
                    z = self.depth.getRangeImage()[min(h-1, int(v*h))*w + min(w-1, int(u*w))]
                    # Both apartment cameras share this mount and optical axis with their depth image.
                    f = math.tan(self.depth.getFov()/2)
                    left, up = (1-2*u)*f, (1-2*v)*h/w*f
                    cr, sr = math.cos(roll), math.sin(roll)
                    cp, sp = math.cos(pitch), math.sin(pitch)
                    vertical = sr*left + cr*up
                    ray_z = -sp + cp*vertical
                    mount_z = height - sp*.03 + cp*cr*.22
                    if ray_z >= 0:
                        continue
                    floor_depth = -mount_z/ray_z
                    if not (.08 < floor_depth < 6 and math.isfinite(z) and abs(z-floor_depth) <= max(.04,.04*floor_depth)):
                        continue
                    forward = cp*.03 + sp*cr*.22 + floor_depth*(cp+sp*vertical)
                    side = -sr*.22 + floor_depth*(cr*left-sr*up)
                    self.target = (x + forward*math.cos(yaw)-side*math.sin(yaw),
                                   y + forward*math.sin(yaw)+side*math.cos(yaw))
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
