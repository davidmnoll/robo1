"""Server-side "internal lobby" virtual game.

When a virtual lobby has no external host/forwarder producing a WebRTC track,
the API server itself becomes the producer: it simulates a 2D world and renders
a first-person raycast view per virtual player, streamed to the browser over
the existing Hop 2 path. Joystick commands from the browser's `control`
datachannel drive each player's pose in the shared world.

This module is deliberately self-contained: it holds only in-memory state and
rendering. All DB load/persist and WebRTC wiring live in main.py, which calls
into these classes. Coordinates match the Tauri `Editor2D` convention: world
units on the XY ground plane (+X right, +Y up, yaw=0 faces +X, +yaw is CCW/left),
walls are `width` x `height` rectangles centered at `(x, y)` rotated by
`rotation` radians; player pose is `(x, y, yaw)`.
"""

from __future__ import annotations

import asyncio
import fractions
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from app.navigation import follow_waypoint, obstacle_route

import numpy as np
from aiortc.mediastreams import MediaStreamError
from aiortc import VideoStreamTrack
from av import VideoFrame

logger = logging.getLogger("gateway.virtual_world")

# --- Rendering / simulation tuning -----------------------------------------
FRAME_W = 320
FRAME_H = 240
FOV = math.radians(70.0)
MAX_DEPTH = 40.0            # world units; rays beyond this hit nothing
TICK_HZ = 30.0              # simulation integration rate
RENDER_FPS = 20.0           # camera track frame rate
MOVE_SPEED = 3.0            # world units / second at full stick
TURN_SPEED = 2.4            # radians / second at full stick
PLAYER_RADIUS = 0.3         # collision radius against walls
FRUIT_PICKUP_DIST = 0.75    # pickup distance for fruit elements
NOTE_READ_DIST = 1.3        # proximity radius to read note elements
WALL_SCREEN_SCALE = 1.0     # projected wall height multiplier

# Browser joystick axis convention (web/public/index.html):
#   axes[1] = forward (+1) / backward (-1)   [W/S, Up/Down, left touch stick Y]
#   axes[3] = turn left (+1) / right (-1)    [A/D, Left/Right, left touch stick X]
# In standard XY (+X right, +Y up), turning left increases yaw (CCW).
AXIS_LINEAR = 1
AXIS_ANGULAR = 3
INVERT_LINEAR = False
INVERT_ANGULAR = False

# Precomputed ray camera offsets across columns (cam_x in [-1, 1] left -> right)
_TAN_HALF_FOV = math.tan(FOV / 2.0)
_COL_CAM_X = (2.0 * (np.arange(FRAME_W, dtype=np.float64) + 0.5) / FRAME_W) - 1.0
# Screen-left (cam_x = -1) looks to the LEFT of yaw (+FOV/2 in CCW XY coordinates)
_COL_REL_ANGLES = -np.arctan(_COL_CAM_X * _TAN_HALF_FOV)
_COL_COS_REL = np.cos(_COL_REL_ANGLES)

# Precomputed background gradient (ceiling + floor)
def _build_background() -> np.ndarray:
    bg = np.empty((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    half = FRAME_H // 2
    # Ceiling gradient: darker near horizon, slightly slate near top
    ceil_t = np.linspace(1.0, 0.0, half, dtype=np.float32)[:, None, None]
    ceil_top = np.array([22.0, 26.0, 42.0], dtype=np.float32)
    ceil_mid = np.array([14.0, 17.0, 26.0], dtype=np.float32)
    bg[:half, :, :] = (ceil_mid + (ceil_top - ceil_mid) * ceil_t).astype(np.uint8)
    # Floor gradient: darker near horizon, lighter near bottom
    floor_t = np.linspace(0.0, 1.0, FRAME_H - half, dtype=np.float32)[:, None, None]
    floor_mid = np.array([26.0, 30.0, 38.0], dtype=np.float32)
    floor_bot = np.array([56.0, 62.0, 74.0], dtype=np.float32)
    bg[half:, :, :] = (floor_mid + (floor_bot - floor_mid) * floor_t).astype(np.uint8)
    return bg


_BACKGROUND = _build_background()


def default_arena_elements() -> List[dict]:
    """Starter arena used when a virtual lobby has no custom walls yet."""
    return [
        # Outer 16x16 room walls
        {"element_type": "wall", "x": 0.0, "y": 8.0, "width": 16.5, "height": 0.5, "rotation": 0.0},
        {"element_type": "wall", "x": 0.0, "y": -8.0, "width": 16.5, "height": 0.5, "rotation": 0.0},
        {"element_type": "wall", "x": 8.0, "y": 0.0, "width": 0.5, "height": 16.5, "rotation": 0.0},
        {"element_type": "wall", "x": -8.0, "y": 0.0, "width": 0.5, "height": 16.5, "rotation": 0.0},
        # Four interior pillars / landmarks so orientation and motion are unmistakable
        {"element_type": "wall", "x": 3.5, "y": 3.5, "width": 1.2, "height": 1.2, "rotation": 0.0},
        {"element_type": "wall", "x": -3.5, "y": 3.5, "width": 1.2, "height": 1.2, "rotation": 0.0},
        {"element_type": "wall", "x": 3.5, "y": -3.5, "width": 1.2, "height": 1.2, "rotation": 0.0},
        {"element_type": "wall", "x": -3.5, "y": -3.5, "width": 1.2, "height": 1.2, "rotation": 0.0},
        # A couple of starter landmarks (fruit + note)
        {"element_type": "fruit", "x": 0.0, "y": 3.0, "width": 0.5, "height": 0.5, "rotation": 0.0},
        {
            "element_type": "note",
            "x": 0.0,
            "y": -3.0,
            "width": 0.5,
            "height": 0.5,
            "rotation": 0.0,
            "data": json.dumps({"text": "Welcome to the virtual arena! Collect amber fruits to score."}),
        },
    ]


@dataclass
class Wall:
    """An oriented rectangle on the XY ground plane."""

    cx: float
    cy: float
    hw: float  # half-width  (x extent in local frame)
    hh: float  # half-height (y extent in local frame)
    rot: float  # radians

    def __post_init__(self) -> None:
        self._cos = math.cos(self.rot)
        self._sin = math.sin(self.rot)

    def to_local(self, px: float, py: float) -> Tuple[float, float]:
        """Transform a world point into this wall's local (axis-aligned) frame."""
        dx = px - self.cx
        dy = py - self.cy
        # rotate by -rot
        lx = dx * self._cos + dy * self._sin
        ly = -dx * self._sin + dy * self._cos
        return lx, ly

    def contains(self, px: float, py: float, pad: float = 0.0) -> bool:
        lx, ly = self.to_local(px, py)
        return abs(lx) <= self.hw + pad and abs(ly) <= self.hh + pad

    def ray_distance(self, ox: float, oy: float, dx: float, dy: float) -> Optional[float]:
        """Nearest positive intersection distance of ray (o, d) with this box."""
        ldx = dx * self._cos + dy * self._sin
        ldy = -dx * self._sin + dy * self._cos
        lox, loy = self.to_local(ox, oy)

        tmin = -math.inf
        tmax = math.inf
        for lo, ld, half in ((lox, ldx, self.hw), (loy, ldy, self.hh)):
            if abs(ld) < 1e-9:
                if lo < -half or lo > half:
                    return None
                continue
            t1 = (-half - lo) / ld
            t2 = (half - lo) / ld
            if t1 > t2:
                t1, t2 = t2, t1
            tmin = max(tmin, t1)
            tmax = min(tmax, t2)
            if tmin > tmax:
                return None
        if tmax < 0:
            return None
        return tmin if tmin > 0 else tmax


def _parse_note_text(data: Optional[str]) -> str:
    if not data:
        return ""
    try:
        parsed = json.loads(data)
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
            return parsed["text"]
    except (ValueError, TypeError):
        pass
    return str(data)


@dataclass
class Prop:
    """Non-wall billboard element (fruit, note, etc.)."""

    kind: str
    x: float
    y: float
    element_id: Optional[int] = None
    text: str = ""


@dataclass
class PlayerState:
    ns: str
    x: float = 0.0
    y: float = 0.0
    yaw: float = 0.0
    color: str = "#3b82f6"
    # commanded velocities, normalized to [-1, 1], set from joystick
    lin: float = 0.0
    ang: float = 0.0
    camera_pan: float = 0.0
    camera_tilt: float = 0.0
    score: int = 0
    target: Optional[Tuple[float, float]] = None
    route: tuple = ()
    navigation_status: str = "idle"
    target_writer: str = ""
    target_lease: str | None = None
    target_until: float = 0.0
    nearby_note: Optional[str] = None


def _hex_to_rgb(color: str) -> Tuple[int, int, int]:
    c = (color or "#3b82f6").lstrip("#")
    if len(c) != 6:
        return (59, 130, 246)
    try:
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    except ValueError:
        return (59, 130, 246)


class VirtualWorld:
    """In-memory authoritative world for one lobby: walls + props + player poses.

    Lifecycle is owned by main.py: create, `set_walls_from_elements`,
    `add_player`, run the integration loop via `start()`, and `stop()` when the
    last viewer leaves. Poses are read back out (via `snapshot_player`) so
    main.py can persist them.
    """

    def __init__(
        self,
        lobby_id: int,
        on_fruit_collected: Optional[Callable[[int, str, Optional[int], int], None]] = None,
        on_telemetry: Optional[Callable[[str, dict], None]] = None,
        on_nearby_note_changed: Optional[Callable[[str, Optional[str], Optional[int]], None]] = None,
    ) -> None:
        self.lobby_id = lobby_id
        self.walls: List[Wall] = []
        self.props: List[Prop] = []
        self.players: Dict[str, PlayerState] = {}
        self.active_streams: set[str] = set()
        self.on_fruit_collected = on_fruit_collected
        self.on_telemetry = on_telemetry
        self.on_nearby_note_changed = on_nearby_note_changed
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        # Cached vectorized wall arrays for fast raycasting
        self._wall_arrays: Optional[Tuple[np.ndarray, ...]] = None

    def _rebuild_wall_arrays(self) -> None:
        for player in self.players.values():
            if player.target:
                self.plan_to(player.ns, player.target_writer, player.target, renew=False)
        if not self.walls:
            self._wall_arrays = None
            return
        self._wall_arrays = (
            np.array([w.cx for w in self.walls], dtype=np.float64),
            np.array([w.cy for w in self.walls], dtype=np.float64),
            np.array([w.hw for w in self.walls], dtype=np.float64),
            np.array([w.hh for w in self.walls], dtype=np.float64),
            np.array([w._cos for w in self.walls], dtype=np.float64),
            np.array([w._sin for w in self.walls], dtype=np.float64),
        )

    # -- world / player mutation --------------------------------------------
    def set_walls(self, walls: List[Wall]) -> None:
        self.walls = walls
        self._rebuild_wall_arrays()

    def set_walls_from_elements(self, elements: List[dict], use_default_if_empty: bool = False) -> None:
        """Build wall & prop lists from VirtualWorldElement-shaped dicts."""
        source = elements if elements else (default_arena_elements() if use_default_if_empty else [])
        walls: List[Wall] = []
        props: List[Prop] = []
        for el in source:
            etype = el.get("element_type") or "wall"
            if etype == "wall":
                w = float(el.get("width") or 1.0)
                h = float(el.get("height") or 1.0)
                walls.append(
                    Wall(
                        cx=float(el.get("x", 0.0)),
                        cy=float(el.get("y", 0.0)),
                        hw=max(w, 0.05) / 2.0,
                        hh=max(h, 0.05) / 2.0,
                        rot=float(el.get("rotation", 0.0)),
                    )
                )
            else:
                el_id = el.get("id")
                props.append(
                    Prop(
                        kind=etype,
                        x=float(el.get("x", 0.0)),
                        y=float(el.get("y", 0.0)),
                        element_id=int(el_id) if isinstance(el_id, int) else None,
                        text=_parse_note_text(el.get("data")) if etype == "note" else "",
                    )
                )
        self.walls = walls
        self.props = props
        self._rebuild_wall_arrays()

    def add_player(self, ns: str, x: float, y: float, yaw: float, color: str) -> PlayerState:
        existing = self.players.get(ns)
        if existing is not None:
            existing.color = color
            return existing
        p = PlayerState(ns=ns, x=x, y=y, yaw=yaw, color=color)
        self.players[ns] = p
        return p

    def move_camera(self, namespace: str, pan: float, tilt: float) -> None:
        player = self.players.get(namespace)
        if player is None or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (pan, tilt)):
            return
        player.camera_pan = max(-90, min(90, player.camera_pan + pan))
        player.camera_tilt = max(-75, min(75, player.camera_tilt + tilt))

    def remove_player(self, ns: str) -> None:
        self.players.pop(ns, None)
        self.active_streams.discard(ns)

    def aim_at_view(self, ns: str, writer: str, u: float, v: float) -> bool:
        """Resolve a visible floor pixel into the station coordinate frame."""
        p = self.players.get(ns)
        if not p or not all(type(k) in (int, float) and 0 <= k <= 1 for k in (u, v)):
            return False
        col = min(FRAME_W - 1, int(u * FRAME_W))
        depth, _ = _cast_all_rays(self, p.x, p.y, p.yaw + math.radians(p.camera_pan))
        rel = _COL_REL_ANGLES[col]
        row = v - 0.5 - math.sin(math.radians(p.camera_tilt)) / 2
        wall = depth[col]
        floor = WALL_SCREEN_SCALE / (2 * row * math.cos(rel)) if row > 0 else math.inf
        pixel_row = (row + 0.5) * FRAME_H
        sprite_depth = min((z for left, right, top, bottom, z, _ in _visible_sprite_bounds(self, p)
                            if left <= col < right and top <= pixel_row < bottom), default=math.inf)
        if not 0.1 < floor <= 12 or floor >= wall or sprite_depth < floor * math.cos(rel):
            return False
        distance = floor
        yaw = p.yaw + math.radians(p.camera_pan) + rel
        dx, dy = math.cos(yaw), math.sin(yaw)
        return self.plan_to(ns, writer, (p.x + dx * distance, p.y + dy * distance))

    def spatial_map(self):
        polygons = []
        for wall in self.walls:
            corners = []
            for x, y in ((-wall.hw, -wall.hh), (wall.hw, -wall.hh),
                         (wall.hw, wall.hh), (-wall.hw, wall.hh)):
                corners.append([wall.cx + x * wall._cos - y * wall._sin,
                                wall.cy + x * wall._sin + y * wall._cos])
            polygons.append(corners)
        return {"map_id": f"station-{self.lobby_id}", "units": "m", "polygons": polygons}

    def plan_to(self, ns, writer, target, renew=True):
        p = self.players[ns]
        legs = obstacle_route((p.x,p.y), target, self.walls, PLAYER_RADIUS)
        p.target_writer = writer
        p.route = tuple(legs or ())
        p.target = target if legs else None
        p.navigation_status = "active" if legs else "blocked"
        if not legs:
            return False
        if renew:
            p.target_until = time.monotonic() + .4
        return True

    def set_command(self, ns: str, lin: float, ang: float) -> None:
        p = self.players.get(ns)
        if p is None:
            return
        if (lin or ang) and p.target:
            p.target = None
            p.navigation_status = "manual_override"
            p.route = ()
        p.lin = max(-1.0, min(1.0, float(lin)))
        p.ang = max(-1.0, min(1.0, float(ang)))

    def set_command_from_joy(self, ns: str, axes: List[float]) -> None:
        """Map a browser gamepad `axes` array to this player's velocities."""
        def ax(i: int) -> float:
            return float(axes[i]) if axes and len(axes) > i else 0.0

        lin = ax(AXIS_LINEAR) * (-1.0 if INVERT_LINEAR else 1.0)
        ang = ax(AXIS_ANGULAR) * (-1.0 if INVERT_ANGULAR else 1.0)
        self.set_command(ns, lin, ang)

    def snapshot_player(self, ns: str) -> Optional[Tuple[float, float, float]]:
        p = self.players.get(ns)
        return (p.x, p.y, p.yaw) if p else None

    def _blocked(self, x: float, y: float) -> bool:
        return any(w.contains(x, y, pad=PLAYER_RADIUS) for w in self.walls)

    def player_telemetry(self, ns: str, fruit_collected: bool = False) -> Optional[dict]:
        p = self.players.get(ns)
        if p is None:
            return None
        payload: dict = {
            "type": "telemetry",
            "linear_speed": round(p.lin * MOVE_SPEED, 3),
            "angular_speed": round(p.ang * TURN_SPEED, 3),
            "camera_pan": p.camera_pan,
            "camera_tilt": p.camera_tilt,
            "x": round(p.x, 2),
            "y": round(p.y, 2),
            "yaw": round(p.yaw, 2),
            "score": p.score,
            "nearby_note": p.nearby_note,
            "navigation": {"state":p.navigation_status,"map_id":f"station-{self.lobby_id}",
                           "goal":p.target,"next":p.route[0] if p.route else None},
        }
        if fruit_collected:
            payload["fruit_collected"] = True
        return payload

    def collect_nearest_fruit(self, ns: str, max_dist: float = 1.6) -> Optional[Tuple[Optional[int], int]]:
        """Collect the nearest fruit within `max_dist` of player `ns`.

        Returns (element_id, new_score) if a fruit was collected, else None.
        """
        p = self.players.get(ns)
        if p is None:
            return None
        best_prop: Optional[Prop] = None
        best_d = max_dist
        for prop in self.props:
            if prop.kind != "fruit":
                continue
            d = math.hypot(prop.x - p.x, prop.y - p.y)
            if d <= best_d:
                best_d = d
                best_prop = prop
        if best_prop is None:
            return None
        self.props = [pr for pr in self.props if pr is not best_prop]
        p.score += 1
        if self.on_fruit_collected:
            self.on_fruit_collected(self.lobby_id, ns, best_prop.element_id, p.score)
        return (best_prop.element_id, p.score)

    def tick(self, dt: float) -> None:
        collected: List[Tuple[str, Prop]] = []
        for p in self.players.values():
            lin, ang = p.lin, p.ang
            if p.target:
                lin = ang = 0
                if math.dist((p.x,p.y),p.target)<=.1:
                    p.navigation_status, p.target, p.route = "arrived", None, ()
                elif time.monotonic() >= p.target_until:
                    p.navigation_status, p.target, p.route = "paused", None, ()
                else:
                    axes, arrived = follow_waypoint((p.x,p.y),p.yaw,p.route[0])
                    if arrived:
                        p.route = p.route[1:]
                        if not p.route:
                            self.plan_to(p.ns,p.target_writer,p.target,renew=False)
                    else:
                        lin, ang = axes[AXIS_LINEAR], axes[AXIS_ANGULAR]
                        step = lin * MOVE_SPEED * dt
                        if self._blocked(p.x + math.cos(p.yaw)*step, p.y + math.sin(p.yaw)*step):
                            p.navigation_status, p.target, p.route = "blocked", None, ()
                            lin = ang = 0
            if ang:
                p.yaw += ang * TURN_SPEED * dt
                p.yaw = (p.yaw + math.pi) % (2 * math.pi) - math.pi
            if lin:
                step = lin * MOVE_SPEED * dt
                nx = p.x + math.cos(p.yaw) * step
                ny = p.y + math.sin(p.yaw) * step
                # simple slide: try full move, then axis-only fallbacks
                if not self._blocked(nx, ny):
                    p.x, p.y = nx, ny
                elif not self._blocked(nx, p.y):
                    p.x = nx
                elif not self._blocked(p.x, ny):
                    p.y = ny

            # Check fruit pickups and nearby notes
            closest_note: Optional[str] = None
            closest_note_id: Optional[int] = None
            closest_note_dist = NOTE_READ_DIST
            for prop in self.props:
                d = math.hypot(prop.x - p.x, prop.y - p.y)
                if prop.kind == "fruit" and d <= FRUIT_PICKUP_DIST:
                    collected.append((p.ns, prop))
                elif prop.kind == "note" and prop.text and d <= closest_note_dist:
                    closest_note_dist = d
                    closest_note = prop.text
                    closest_note_id = prop.element_id
            if closest_note != p.nearby_note:
                p.nearby_note = closest_note
                if self.on_nearby_note_changed:
                    self.on_nearby_note_changed(p.ns, closest_note, closest_note_id)

        if collected:
            removed_props = set()
            for ns, prop in collected:
                if id(prop) in removed_props:
                    continue
                removed_props.add(id(prop))
                p = self.players.get(ns)
                if p is not None:
                    p.score += 1
                    if self.on_fruit_collected:
                        self.on_fruit_collected(self.lobby_id, ns, prop.element_id, p.score)
                    if self.on_telemetry:
                        tel = self.player_telemetry(ns, fruit_collected=True)
                        if tel:
                            self.on_telemetry(ns, tel)
            self.props = [pr for pr in self.props if id(pr) not in removed_props]

    # -- integration loop ----------------------------------------------------
    async def run(self) -> None:
        self._stop.clear()
        dt = 1.0 / TICK_HZ
        loop = asyncio.get_event_loop()
        next_t = loop.time()
        tel_tick = 0
        try:
            while not self._stop.is_set():
                self.tick(dt)
                tel_tick += 1
                if self.on_telemetry and tel_tick >= 6:  # ~5 Hz telemetry
                    tel_tick = 0
                    for ns in list(self.active_streams):
                        tel = self.player_telemetry(ns)
                        if tel:
                            self.on_telemetry(ns, tel)
                next_t += dt
                delay = next_t - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                else:
                    next_t = loop.time()
        except asyncio.CancelledError:
            pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self.run())

    def stop(self) -> None:
        self._stop.set()
        if self._task and not self._task.done():
            self._task.cancel()


def _cast_all_rays(world: VirtualWorld, ox: float, oy: float, yaw: float) -> Tuple[np.ndarray, np.ndarray]:
    """Vectorized ray-box cast for all screen columns.

    Returns (distances[FRAME_W], hit_side[FRAME_W]) where hit_side is 0 for X-slab
    face and 1 for Y-slab face (gives crisp architectural shading on corners).
    """
    best_dist = np.full(FRAME_W, MAX_DEPTH, dtype=np.float64)
    best_side = np.zeros(FRAME_W, dtype=np.int8)

    arrays = world._wall_arrays
    if arrays is None:
        return best_dist, best_side

    cx, cy, hw, hh, wcos, wsin = arrays  # shape (N,)
    angles = yaw + _COL_REL_ANGLES        # shape (W,)
    dx = np.cos(angles)[None, :]          # (1, W)
    dy = np.sin(angles)[None, :]          # (1, W)

    # Transform origin and ray directions into each wall's local frame -> (N, W)
    rel_ox = ox - cx                      # (N,)
    rel_oy = oy - cy                      # (N,)
    lox = (rel_ox * wcos + rel_oy * wsin)[:, None]   # (N, 1)
    loy = (-rel_ox * wsin + rel_oy * wcos)[:, None]  # (N, 1)

    ldx = dx * wcos[:, None] + dy * wsin[:, None]    # (N, W)
    ldy = -dx * wsin[:, None] + dy * wcos[:, None]   # (N, W)

    eps = 1e-9
    hw_col = hw[:, None]
    hh_col = hh[:, None]

    # X-slab intersection
    par_x = np.abs(ldx) < eps
    safe_ldx = np.where(par_x, 1.0, ldx)
    tx1 = (-hw_col - lox) / safe_ldx
    tx2 = (hw_col - lox) / safe_ldx
    tx_min = np.where(par_x, np.where(np.abs(lox) <= hw_col, -np.inf, np.inf), np.minimum(tx1, tx2))
    tx_max = np.where(par_x, np.where(np.abs(lox) <= hw_col, np.inf, -np.inf), np.maximum(tx1, tx2))

    # Y-slab intersection
    par_y = np.abs(ldy) < eps
    safe_ldy = np.where(par_y, 1.0, ldy)
    ty1 = (-hh_col - loy) / safe_ldy
    ty2 = (hh_col - loy) / safe_ldy
    ty_min = np.where(par_y, np.where(np.abs(loy) <= hh_col, -np.inf, np.inf), np.minimum(ty1, ty2))
    ty_max = np.where(par_y, np.where(np.abs(loy) <= hh_col, np.inf, -np.inf), np.maximum(ty1, ty2))

    tmin = np.maximum(tx_min, ty_min)
    tmax = np.minimum(tx_max, ty_max)

    hit_mask = (tmax >= tmin) & (tmax > 0.0)
    dist = np.where(hit_mask, np.where(tmin > 0.0, tmin, tmax), MAX_DEPTH)
    side = (ty_min > tx_min).astype(np.int8)

    nearest_idx = np.argmin(dist, axis=0)            # (W,)
    cols = np.arange(FRAME_W)
    best_dist = dist[nearest_idx, cols]
    best_side = side[nearest_idx, cols]
    return best_dist, best_side


def render_view(world: VirtualWorld, ns: str) -> np.ndarray:
    """Render a first-person raycast RGB frame (H, W, 3) uint8 for player `ns`."""
    buf = _BACKGROUND.copy()

    p = world.players.get(ns)
    if p is None:
        return buf

    dists, sides = _cast_all_rays(world, p.x, p.y, p.yaw + math.radians(p.camera_pan))
    # Fisheye correction so flat walls appear straight
    corrected = np.maximum(dists * _COL_COS_REL, 0.05)

    half_h = FRAME_H / 2.0
    line_hs = np.minimum(FRAME_H, (FRAME_H / corrected) * WALL_SCREEN_SCALE)
    tops = np.maximum(0, (half_h - line_hs / 2.0)).astype(np.int32)
    bottoms = np.minimum(FRAME_H, (half_h + line_hs / 2.0)).astype(np.int32)

    shades = np.clip(1.0 - corrected / MAX_DEPTH, 0.18, 1.0)
    # Slightly darken Y-slab faces for clear 3D corner contrast
    side_mult = np.where(sides == 1, 0.78, 1.0)
    final_shade = shades * side_mult

    wall_r = (118.0 * final_shade).astype(np.uint8)
    wall_g = (146.0 * final_shade).astype(np.uint8)
    wall_b = (184.0 * final_shade).astype(np.uint8)

    hit_cols = np.nonzero(dists < MAX_DEPTH)[0]
    for col in hit_cols:
        t = int(tops[col])
        b = int(bottoms[col])
        if b > t:
            buf[t:b, col, 0] = wall_r[col]
            buf[t:b, col, 1] = wall_g[col]
            buf[t:b, col, 2] = wall_b[col]

    _draw_billboards(world, ns, p, buf, corrected)
    if p.camera_tilt:
        offset = round(math.sin(math.radians(p.camera_tilt)) * FRAME_H / 2)
        rows = np.clip(np.arange(FRAME_H) - offset, 0, FRAME_H - 1)
        buf = buf[rows]
    return buf


def _visible_sprite_bounds(world: VirtualWorld, me: PlayerState):
    """Projected bounds in draw order, used for rendering and camera hit testing."""
    sprites: List[Tuple[float, float, float, Tuple[int, int, int], float]] = []

    for prop in world.props:
        dx = prop.x - me.x
        dy = prop.y - me.y
        dist = math.hypot(dx, dy)
        if 0.2 <= dist < MAX_DEPTH:
            color = (245, 158, 11) if prop.kind == "fruit" else (59, 130, 246)
            sprites.append((dist, dx, dy, color, 0.35))

    for other in world.players.values():
        if other.ns == me.ns:
            continue
        dx = other.x - me.x
        dy = other.y - me.y
        dist = math.hypot(dx, dy)
        if 0.2 <= dist < MAX_DEPTH:
            sprites.append((dist, dx, dy, _hex_to_rgb(other.color), 0.55))

    if not sprites:
        return

    # Painter's algorithm: draw farthest sprites first
    sprites.sort(key=lambda s: s[0], reverse=True)
    half_h = FRAME_H / 2.0

    for dist, dx, dy, rgb, scale in sprites:
        rel = math.atan2(dy, dx) - me.yaw - math.radians(me.camera_pan)
        rel = (rel + math.pi) % (2 * math.pi) - math.pi
        if abs(rel) > FOV * 0.6:
            continue
        # Left (+rel) maps to negative cam_x (left side of screen)
        cam_x = -math.tan(rel) / _TAN_HALF_FOV
        col_center = int((cam_x + 1.0) / 2.0 * FRAME_W)
        perp_dist = max(dist * math.cos(rel), 0.1)
        size = int(min(FRAME_H, (FRAME_H / perp_dist) * scale))
        if size <= 0:
            continue
        top = int(max(0, half_h - size / 2.0))
        bottom = int(min(FRAME_H, half_h + size / 2.0))
        left = max(0, col_center - size // 2)
        right = min(FRAME_W, col_center + size // 2)
        if right <= left or bottom <= top:
            continue
        yield left, right, top, bottom, perp_dist, rgb


def _draw_billboards(
    world: VirtualWorld,
    ns: str,
    me: PlayerState,
    buf: np.ndarray,
    z_buf: np.ndarray,
) -> None:
    """Draw depth-tested billboards for props (fruits/notes) and other players."""
    for left, right, top, bottom, perp_dist, rgb in _visible_sprite_bounds(world, me):
        shade = max(0.3, 1.0 - perp_dist / MAX_DEPTH)
        shaded_rgb = (int(rgb[0] * shade), int(rgb[1] * shade), int(rgb[2] * shade))
        # Depth-test each column against the wall z-buffer
        vis = z_buf[left:right] > perp_dist
        if np.any(vis):
            cols = np.nonzero(vis)[0] + left
            buf[top:bottom, cols, :] = shaded_rgb


class RaycastCameraTrack(VideoStreamTrack):
    """A server-generated video track rendering player `ns`'s first-person view."""

    kind = "video"

    def __init__(self, world: VirtualWorld, ns: str) -> None:
        super().__init__()
        self.world = world
        self.ns = ns
        self._start_time: Optional[float] = None
        self._frame_count = 0
        self._time_base = fractions.Fraction(1, 90000)
        self._pts_step = int(90000 / RENDER_FPS)

    async def recv(self) -> VideoFrame:
        if self._start_time is None:
            self._start_time = time.monotonic()
        else:
            target = self._start_time + self._frame_count / RENDER_FPS
            wait = target - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

        if self.readyState != "live":
            raise MediaStreamError
        pts = self._frame_count * self._pts_step
        self._frame_count += 1

        arr = render_view(self.world, self.ns)
        frame = VideoFrame.from_ndarray(arr, format="rgb24")
        frame.pts = pts
        frame.time_base = self._time_base
        return frame
