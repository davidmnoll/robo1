"""Short, renewable camera waypoints for a Webots differential-drive rover."""
from collections import deque
import heapq
import math
import queue
import time


class LocalGrid:
    """Observed apartment floor, in GPS metres. Inflate lidar returns for the rover footprint."""
    cell = 0.10

    def __init__(self):
        self.free = set()
        self.occupied = set()

    def index(self, x, y):
        return round(x / self.cell), round(y / self.cell)

    @staticmethod
    def line(a, b):
        dx, dy = b[0]-a[0], b[1]-a[1]
        steps = max(abs(dx), abs(dy))
        for i in range(steps + 1):
            yield (round(a[0] + dx*i/max(steps,1)), round(a[1] + dy*i/max(steps,1)))

    def scan(self, lidar, x, y, yaw):
        ranges = lidar.getRangeImage()
        if not ranges or sum(math.isfinite(r) and r > .12 for r in ranges)<8:
            return False
        start = self.index(x,y)
        seen, hits = set(), set()
        fov, limit = lidar.getFov(), min(4., lidar.getMaxRange())
        for i in range(0,len(ranges), max(1,len(ranges)//240)):
            r = ranges[i]
            if math.isnan(r) or r <= .12:
                continue
            angle = yaw + fov*(.5-(i+.5)/len(ranges))
            dist = min(r,limit)
            end = self.index(x+dist*math.cos(angle),y+dist*math.sin(angle))
            seen.update(self.line(start,end))
            if r < limit:
                hits.add(end)
        self.occupied.difference_update(seen)
        self.occupied.update(hits)
        self.free.update(seen)
        return True

    def plan(self, position, target):
        start, end = self.index(*position), self.index(*target)
        # Two cells of clearance account for body radius and scan discretization.
        blocked = {(x+i,y+j) for x,y in self.occupied for i in range(-2,3) for j in range(-2,3)}
        allowed = self.free - blocked
        if start not in allowed or end not in allowed:
            return None

        def clear(a,b):
            prev = a
            for cell in self.line(a,b):
                if cell not in allowed or (cell[0],prev[1]) not in allowed or (prev[0],cell[1]) not in allowed:
                    return False
                prev = cell
            return True

        if clear(start,end):
            return [target]
        pending = [(math.dist(start,end),0.,start)]
        costs, parent = {start:0.}, {}
        while pending:
            _, cost, node = heapq.heappop(pending)
            if cost != costs[node]:
                continue
            if node == end:
                path = [end]
                while path[-1] != start:
                    path.append(parent[path[-1]])
                path.reverse()
                next_cell = path[1]
                for cell in path[2:]:
                    if not clear(start,cell):
                        break
                    next_cell = cell
                return [(next_cell[0]*self.cell,next_cell[1]*self.cell),target]
            for dx,dy in ((1,0),(-1,0),(0,1),(0,-1),(1,1),(1,-1),(-1,1),(-1,-1)):
                other = node[0]+dx, node[1]+dy
                if other not in allowed or (node[0]+dx,node[1]) not in allowed or (node[0],node[1]+dy) not in allowed:
                    continue
                step = cost + math.hypot(dx,dy)
                if step < costs.get(other,math.inf):
                    costs[other], parent[other] = step, node
                    heapq.heappush(pending,(step+math.dist(other,end),step,other))
        return None


class Waypoint:
    def __init__(self, depth, gps, attitude, lidar=None):
        self.lidar = lidar
        self.grid = LocalGrid()
        self.route = []
        self.tick = 0
        self.state = "idle"
        self.destination = None
        self.projection = None
        self.depth = depth
        self.gps = gps
        self.attitude = attitude
        self.events = queue.Queue(maxsize=32)
        self.target = None
        self.lease = None
        self.accepted_leases = deque(maxlen=64)
        self.expires = 0.0

    def update(self, manual):
        now = time.monotonic()
        x, y, height = self.gps.getValues()
        roll, pitch, yaw = self.attitude.getRollPitchYaw()
        pose_ready = all(map(math.isfinite, (x, y, height, roll, pitch, yaw)))
        self.tick += 1
        while not self.events.empty():
            received, cmd = self.events.get_nowait()
            lease = cmd.get("lease")
            if cmd.get("type") == "aim_cancel":
                self.target = None
                self.state = "cancelled"
            elif cmd.get("type") == "aim_hold":
                # Chain by receipt time. A slow physics tick can drain several timely renewals together.
                if self.target and self.lease == lease and received < self.expires:
                    self.expires = received + 0.4
            elif now - received < 0.4 and isinstance(lease, str) and 0 < len(lease) <= 64:
                if cmd["type"] == "aim_point":
                    if lease in self.accepted_leases:
                        continue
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
                    self.projection = {"floor_m":round(floor_depth,3), "depth_m":round(z,3) if math.isfinite(z) else None}
                    if not (.08 < floor_depth < 6 and math.isfinite(z) and abs(z-floor_depth) <= max(.04,.04*floor_depth)):
                        continue
                    forward = cp*.03 + sp*cr*.22 + floor_depth*(cp+sp*vertical)
                    side = -sr*.22 + floor_depth*(cr*left-sr*up)
                    self.target = (x + forward*math.cos(yaw)-side*math.sin(yaw),
                                   y + forward*math.sin(yaw)+side*math.cos(yaw))
                    self.accepted_leases.append(lease)
                    self.destination = self.target
                    self.route = []
                    self.state = "active"
                    self.lease, self.expires = lease, received + 0.4
        if self.target and (manual or not pose_ready or now >= self.expires):
            self.state = "manual_override" if manual else "paused"
            self.target = None
        if self.target is None:
            return None
        if math.dist((x,y),self.target) < 0.06:
            self.state = "stopping"
            if self.gps.getSpeed() < .015:
                self.state = "arrived"
                self.target = None
            return (0, 0)
        if not self.route or self.tick % 4 == 0:
            if self.lidar is None or not self.grid.scan(self.lidar,x,y,yaw):
                self.state, self.target = "blocked", None
                return (0,0)
            self.route = self.grid.plan((x,y),self.target)
            if not self.route:
                self.state, self.target = "blocked", None
                return (0,0)
        dx,dy = self.route[0][0]-x,self.route[0][1]-y
        distance = math.hypot(dx,dy)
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
                self.state = "blocked"
                return (0, 0)
        return ((speed - 0.08*turn)/0.033, (speed + 0.08*turn)/0.033)
