"""Unified Capability Broker — single goal/proof engine with Role mediation,
multi-agent obligations, world mutations, and parameterized audio routing.

Schema: shared/capability.proto (protojson on the wire, transport-agnostic over
WebRTC "cap" data channels and WebSocket {"type": "cap"} frames).

One envelope, two verbs:
  {"path": ..., "verb": "goal",  "body": ..., "prev": <hash|"">}
  {"path": ..., "verb": "proof", "body": <evidence>, "prev": <hash|"">}

Core concepts:
- Transport-agnostic pub/sub: any WebSocket or DataChannel subscribes to a
  path prefix and receives replayed + live proofs.
- Roles as mediating membranes: users, bots, and desktop hosts attach to role
  instances (`lobby:<L>/role/<role>/<inst>/members/<conn>`). Multiple agents
  may attach to the same role instance to satisfy its obligations collectively.
  Every incoming `goal` is grant-checked against the sender's attached roles.
- Parameterized audio routing: endpoints declare typed `audio/produce` and
  `audio/consume` capabilities (channels: mono/stereo/left/right, scope/policy).
  `lobby:<L>/audio/routes/<id>` is a composed capability resolved from producer
  consent + consumer policy (role match, allow list, or unanimous vote) +
  channel format compatibility. The SFU acts purely as an actuator on active
  route proofs.
- Virtual world mutations (`world/element/create`, `world/elements/<id>`,
  `player/spawn`, `players/<ns>`) and gameplay interactions (`game/score`,
  `game/nearby_note`, `game/collect`, `game/drop_note`) run through the exact
  same broker, prev-chains, and durable store.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import inspect
import json
import logging
import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("robot-gateway.capabilities")

# ── Standard capability path suffixes ────────────────────────────────
GAIN = "audio/gain"
MUTED = "audio/muted"
SPEAKER_ENABLED = "audio/speaker/enabled"
SPEAKER_VOTE = "audio/speaker/vote"

# Lobby-scoped capabilities
SPAWN_PLAYER = "player/spawn"
WORLD_ELEMENT_CREATE = "world/element/create"
WORLD_ELEMENTS_COLLECTION = "world/elements"
PLAYERS_COLLECTION = "players"
AUDIO_ROUTE_CREATE = "audio/route"
AUDIO_ROUTES_COLLECTION = "audio/routes"
SERVICE_PUBLISH = "service/publish"
SERVICES_COLLECTION = "services"
BILLING_RATES = "billing/rates"
SIM_RENDERER = "sim/renderer"
ROBOTS_BRIDGE = "robots/bridge"

# Virtual-world gameplay capabilities (bot:<ns>/game/...)
GAME_SCORE = "game/score"
GAME_NEARBY_NOTE = "game/nearby_note"
GAME_COLLECT = "game/collect"
GAME_DROP_NOTE = "game/drop_note"

# ── Standard manifests (shared/capability.proto shapes) ──────────────
VOTE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "PEER",
    "schema": {"type": "BOOL"},
    "readOnly": False,
    "description": "Vote to enable the robot speaker (unanimous)",
}

SPAWN_MANIFEST = {
    "mode": "LINEAR",
    "key": "FRESH",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "name": "STRING",
            "color": "STRING",
        },
    },
    "readOnly": False,
    "description": "Spawn a virtual player in this lobby",
}

WORLD_ELEMENT_CREATE_MANIFEST = {
    "mode": "LINEAR",
    "key": "FRESH",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "element_type": "STRING",
            "x": "FLOAT",
            "y": "FLOAT",
            "z": "FLOAT",
            "width": "FLOAT",
            "height": "FLOAT",
            "depth": "FLOAT",
            "rotation": "FLOAT",
            "data": "STRING",
        },
    },
    "readOnly": False,
    "description": "Create a virtual world element",
}

WORLD_ELEMENT_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT"},
    "readOnly": False,
    "description": "Virtual world element (patch or tombstone)",
}

PLAYER_ENTITY_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT"},
    "readOnly": False,
    "description": "Virtual player entity (state or tombstone)",
}

AUDIO_PRODUCE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "channels": "STRING",
            "sample_rate": "FLOAT",
            "active": "BOOL",
            "allow": "LIST",
        },
    },
    "ports": [
        {
            "id": "audio/out",
            "label": "Audio Out",
            "kind": "audio",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        }
    ],
    "readOnly": False,
    "description": "Audio producer endpoint",
}

AUDIO_CONSUME_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "channels": "STRING",
            "sample_rate": "FLOAT",
            "active": "BOOL",
            "policy": "STRING",
        },
    },
    "ports": [
        {
            "id": "audio/in",
            "label": "Audio In",
            "kind": "audio",
            "direction": "in",
            "required": False,
            "cardinality": "enumerable",
            "min_inputs": 0,
            "max_inputs": 8,
        }
    ],
    "readOnly": False,
    "description": "Audio consumer endpoint (supports multiple mixed audio inputs)",
}

VIDEO_COMPOSITOR_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"layout": "STRING"}},
    "ports": [
        {
            "id": "video_in",
            "label": "Video Inputs",
            "kind": "video",
            "direction": "in",
            "required": True,
            "cardinality": "enumerable",
            "min_inputs": 1,
            "max_inputs": 4,
        },
        {
            "id": "video/out",
            "label": "Composed Video",
            "kind": "video",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        },
    ],
    "readOnly": False,
    "description": "Combines 1..4 video input streams (side_by_side, pip, grid_2x2, passthrough)",
}

AUDIO_MIXER_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"mode": "STRING", "selected_input": "STRING"}},
    "ports": [
        {
            "id": "audio_in",
            "label": "Audio Streams",
            "kind": "audio",
            "direction": "in",
            "required": False,
            "cardinality": "enumerable",
            "min_inputs": 1,
            "max_inputs": 8,
        },
        {
            "id": "audio/out",
            "label": "Mixed Audio",
            "kind": "audio",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        },
    ],
    "readOnly": False,
    "description": "Combines (mixes) or selects among multiple enumerable audio input streams",
}

UI_CONTROL_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"widget": "STRING", "icon": "STRING", "label": "STRING"}},
    "ports": [
        {
            "id": "ui/out",
            "label": "UI Input Stream",
            "kind": "data",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        }
    ],
    "readOnly": False,
    "description": "Custom teleop UI control (icon button, toggle, slider, or d-pad) emitting an input stream",
}

USER_TELEOP_SINK_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT"},
    "ports": [
        {
            "id": "video/main",
            "label": "Main Video",
            "kind": "video",
            "direction": "in",
            "required": True,
            "cardinality": "single",
        },
        {
            "id": "audio/main",
            "label": "Main Audio",
            "kind": "audio",
            "direction": "in",
            "required": False,
            "cardinality": "enumerable",
            "min_inputs": 0,
            "max_inputs": 4,
        },
        {
            "id": "data/telemetry",
            "label": "HUD Telemetry",
            "kind": "data",
            "direction": "in",
            "required": False,
            "cardinality": "enumerable",
            "min_inputs": 0,
            "max_inputs": 8,
        },
        {
            "id": "audio/mic",
            "label": "User Mic",
            "kind": "audio",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        },
        {
            "id": "data/control",
            "label": "Default Move/Look",
            "kind": "data",
            "direction": "out",
            "required": False,
            "cardinality": "single",
        },
    ],
    "readOnly": False,
    "description": "User teleop UI endpoints (main video/audio/HUD sinks + mic/control outputs)",
}

STREAM_NODE_MANIFESTS: Dict[str, dict] = {
    "compositor": VIDEO_COMPOSITOR_MANIFEST,
    "audio_mixer": AUDIO_MIXER_MANIFEST,
    "ui_control": UI_CONTROL_MANIFEST,
    "user_sink": USER_TELEOP_SINK_MANIFEST,
}


def extract_bot_manifest_ports(broker: "Broker", bot_namespace: str) -> tuple[List[dict], List[dict]]:
    """Inspect declared capability manifests for `bot:<bot_namespace>/*` and derive typed
    input/output topic ports (with required/optional & single/enumerable metadata)."""
    prefix = f"bot:{bot_namespace}/"
    in_ports: List[dict] = []
    out_ports: List[dict] = []
    seen_in: set[str] = set()
    seen_out: set[str] = set()

    for path, fact in list(broker.facts.items()):
        if not path.startswith(prefix):
            continue
        suffix = path[len(prefix):]
        manifest = fact.get("manifest") or {}
        if not isinstance(manifest, dict):
            continue
        # 1. Explicit manifest `ports` array (highest precedence)
        explicit_ports = manifest.get("ports")
        if isinstance(explicit_ports, list) and explicit_ports:
            for p in explicit_ports:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                port_obj = {
                    "id": str(p["id"]),
                    "label": str(p.get("label") or p["id"]),
                    "kind": str(p.get("kind") or "data"),
                    "direction": str(p.get("direction") or "in"),
                    "required": bool(p.get("required", False)),
                    "cardinality": str(p.get("cardinality") or "single"),
                    "min_inputs": int(p.get("min_inputs", 1 if p.get("required") else 0)),
                    "max_inputs": int(p.get("max_inputs", 1 if p.get("cardinality", "single") == "single" else 8)),
                    "cap_path": suffix,
                    "value_type": str((manifest.get("schema") or {}).get("type") or "STRUCT"),
                }
                if port_obj["direction"] == "out":
                    if port_obj["id"] not in seen_out:
                        seen_out.add(port_obj["id"])
                        out_ports.append(port_obj)
                else:
                    if port_obj["id"] not in seen_in:
                        seen_in.add(port_obj["id"])
                        in_ports.append(port_obj)
            continue

        # 2. Infer topic port from capability schema & readOnly flag
        schema = manifest.get("schema") or {}
        val_type = str(schema.get("type") or "STRUCT").upper()
        read_only = bool(manifest.get("readOnly", False))
        desc = str(manifest.get("description") or suffix)
        port_id = f"cap:{suffix}"
        port_obj = {
            "id": port_id,
            "label": desc if len(desc) <= 22 else suffix.split("/")[-1],
            "kind": "data",
            "direction": "out" if read_only else "in",
            "required": False,
            "cardinality": "single",
            "min_inputs": 0,
            "max_inputs": 1,
            "cap_path": suffix,
            "value_type": val_type,
            "schema": schema,
        }
        if read_only:
            if port_id not in seen_out:
                seen_out.add(port_id)
                out_ports.append(port_obj)
        else:
            if port_id not in seen_in:
                seen_in.add(port_id)
                in_ports.append(port_obj)

    return in_ports, out_ports

AUDIO_ROUTE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "FRESH",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "route_id": "STRING",
            "producer": "STRING",
            "consumer": "STRING",
            "channel_map": "STRING",
            "gain": "FLOAT",
        },
    },
    "readOnly": False,
    "description": "Parameterized audio route binding",
}

ROLE_READY_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "BOOL"},
    "readOnly": True,
    "description": "Role instance obligation readiness",
}

GAME_SCORE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "FLOAT", "min": 0, "max": 9999},
    "readOnly": True,
    "description": "Score",
}

GAME_NEARBY_NOTE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"text": "STRING"}},
    "readOnly": True,
    "description": "Nearby note",
}

GAME_COLLECT_MANIFEST = {
    "mode": "LINEAR",
    "key": "FRESH",
    "schema": {"type": "BOOL"},
    "readOnly": False,
    "description": "Collect nearby fruit",
}

GAME_DROP_NOTE_MANIFEST = {
    "mode": "LINEAR",
    "key": "FRESH",
    "schema": {"type": "STRUCT", "fields": {"text": "STRING"}},
    "readOnly": False,
    "description": "Drop a note here",
}

SIM_RENDERER_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"provider": "STRING", "active": "BOOL"}},
    "readOnly": True,
    "description": "Simulation frame renderer",
}

ROBOTS_BRIDGE_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {"type": "STRUCT", "fields": {"connected": "BOOL", "robots": "LIST"}},
    "readOnly": True,
    "description": "External ROS robot bridge",
}

BILLING_RATES_MANIFEST = {
    "mode": "PERSISTENT",
    "key": "CONST",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "enabled": "BOOL",
            "currency": "STRING",
            "rate_card": "LIST",
            "summary": "STRUCT",
        },
    },
    "readOnly": True,
    "description": "Lobby multi-dimensional billing rate card",
}

SERVICE_PUBLISH_MANIFEST = {
    "mode": "LINEAR",
    "key": "FRESH",
    "schema": {
        "type": "STRUCT",
        "fields": {
            "service_id": "STRING",
            "service_type": "STRING",
            "title": "STRING",
            "description": "STRING",
            "params": "STRUCT",
            "requires": "LIST",
        },
    },
    "readOnly": False,
    "description": "Publish a parameterized lobby capability (delivery, inspection, fpv_exploration, etc.)",
}

SERVICE_TEMPLATES: Dict[str, dict] = {
    "delivery": {
        "label": "Delivery",
        "description": "Transport cargo within a geographic range and schedule",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": 5.0},
            "cargo": {
                "max_weight_kg": 5.0,
                "max_length_cm": 40.0,
                "max_width_cm": 30.0,
                "max_height_cm": 30.0,
                "enclosed": True,
            },
            "availability": {
                "always_available": True,
                "days": ["mon", "tue", "wed", "thu", "fri"],
                "start_hour": "09:00",
                "end_hour": "17:00",
                "timezone": "UTC",
            },
        },
    },
    "inspection": {
        "label": "Inspection",
        "description": "Remote visual/sensor inspection over a site or area",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": 1.0},
            "sensors": {"camera": True, "thermal": False, "lidar": False, "indoor": True, "outdoor": True},
            "availability": {
                "always_available": True,
                "days": ["mon", "tue", "wed", "thu", "fri"],
                "start_hour": "08:00",
                "end_hour": "18:00",
                "timezone": "UTC",
            },
        },
    },
    "fpv_exploration": {
        "label": "FPV Exploration",
        "description": "Interactive first-person teleoperation and exploration",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": 0.5},
            "media": {"video": True, "audio_channels": "mono", "max_duration_min": 60},
            "availability": {
                "always_available": True,
                "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                "start_hour": "00:00",
                "end_hour": "23:59",
                "timezone": "UTC",
            },
        },
    },
    "training": {
        "label": "Training",
        "description": "Teleoperation, simulation, or policy training environment",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": None},
            "availability": {"always_available": True, "timezone": "UTC"},
        },
    },
    "play": {
        "label": "Play",
        "description": "Interactive robot game, arena, or virtual world",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": None},
            "availability": {"always_available": True, "timezone": "UTC"},
        },
    },
    "custom": {
        "label": "Custom Capability",
        "description": "Custom parameterized lobby capability",
        "default_params": {
            "geo_range": {"region": "", "lat": None, "lng": None, "radius_km": None},
            "availability": {"always_available": True, "timezone": "UTC"},
        },
    },
}


def make_lobby_service_manifest(
    service_type: str,
    title: str = "",
    requires: Optional[List[str]] = None,
) -> dict:
    """Build a capability manifest for a lobby-published service (`lobby:<id>/services/<sid>`)."""
    return {
        "mode": "PERSISTENT",
        "key": "CONST",
        "schema": {
            "type": "STRUCT",
            "fields": {
                "service_id": "STRING",
                "service_type": "STRING",
                "title": "STRING",
                "description": "STRING",
                "params": "STRUCT",
                "active": "BOOL",
                "ready": "BOOL",
            },
        },
        "readOnly": False,
        "description": title or f"Lobby capability: {service_type}",
        "requires": list(requires or []),
    }


def make_lobby_manifest(is_virtual: bool, allow_spawn: bool = True) -> dict:
    """Build the recursive root capability manifest for a lobby (`lobby:<id>`)."""
    if is_virtual:
        reqs = [WORLD_ELEMENT_CREATE, AUDIO_ROUTE_CREATE, SIM_RENDERER]
        if allow_spawn:
            reqs.append(SPAWN_PLAYER)
        return {
            "mode": "PERSISTENT",
            "key": "CONST",
            "schema": {"type": "STRUCT"},
            "readOnly": True,
            "description": "Virtual lobby",
            "requires": reqs,
            "exports": [
                "sim/renderer", "world/*", "player/*", "players/*",
                "audio/*", "service/*", "services/*", "billing/*", "role/*",
            ],
        }
    return {
        "mode": "PERSISTENT",
        "key": "CONST",
        "schema": {"type": "STRUCT"},
        "readOnly": True,
        "description": "Robot lobby",
        "requires": [AUDIO_ROUTE_CREATE, ROBOTS_BRIDGE],
        "exports": ["robots/*", "audio/*", "service/*", "services/*", "billing/*", "role/*"],
    }


# ── Path helpers ─────────────────────────────────────────────────────

def wire_hash(wire: str) -> str:
    return hashlib.sha256(wire.encode("utf-8")).hexdigest()


def robot_prefix(robot: str) -> str:
    return f"bot:{robot}/"


def cap_path(robot: str, suffix: str) -> str:
    return f"bot:{robot}/{suffix}"


def lobby_root_path(lobby_id: int) -> str:
    return f"lobby:{lobby_id}"


def lobby_prefix(lobby_id: int) -> str:
    return f"lobby:{lobby_id}/"


def lobby_cap_path(lobby_id: int, suffix: str) -> str:
    return f"lobby:{lobby_id}/{suffix}"


def lobby_service_path(lobby_id: int, service_id: str) -> str:
    return f"lobby:{lobby_id}/{SERVICES_COLLECTION}/{service_id}"


def role_instance_prefix(lobby_id: int, role_name: str, instance: str) -> str:
    return f"lobby:{lobby_id}/role/{role_name}/{instance}/"


def role_audio_path(lobby_id: int, role_name: str, instance: str, direction: str) -> str:
    return f"lobby:{lobby_id}/role/{role_name}/{instance}/audio/{direction}"


def _path_matches_prefix(path: str, prefix: str) -> bool:
    """Match a capability path against a subscription prefix (including exact root node)."""
    if path.startswith(prefix):
        return True
    if prefix.endswith("/") and path == prefix[:-1]:
        return True
    return False


def _ancestor_paths(path: str) -> List[str]:
    """Return ancestor paths bottom-up, e.g. 'a/b/c' -> ['a/b', 'a']."""
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]


def _resolve_req_path(parent_path: str, req: str) -> str:
    """Resolve a Manifest.requires entry (either absolute `lobby:*`/`bot:*` or relative child)."""
    if req.startswith("lobby:") or req.startswith("bot:"):
        return req
    return f"{parent_path}/{req}"


_LOBBY_PATH_RE = re.compile(r"^lobby:(\d+)(?:/|$)")
_SERVICE_SETTINGS_PATH = re.compile(r"^lobby:\d+/(?:services/|service/publish$)")
_LOBBY_SERVICE_RE = re.compile(r"^lobby:(\d+)/services/([^/]+)$")
_ROLE_SUB_RE = re.compile(r"^lobby:(\d+)/role/([^/]+)/([^/]+)/(.+)$")
_ROLE_AUDIO_RE = re.compile(r"^lobby:(\d+)/role/([^/]+)/([^/]+)/audio/(produce|consume)$")


# ── Lobby service parameter matching (geo range, cargo, schedule) ────

_WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in kilometers between two WGS-84 coordinates."""
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _parse_hour_minutes(raw: Any, default_minutes: int) -> int:
    """Parse 'HH:MM' or numeric hour (e.g. 9 or 9.5) into minutes since midnight."""
    if raw is None or raw == "":
        return default_minutes
    if isinstance(raw, (int, float)):
        return max(0, min(24 * 60, int(round(float(raw) * 60))))
    s = str(raw).strip()
    if ":" in s:
        parts = s.split(":", 1)
        try:
            return max(0, min(24 * 60, int(parts[0]) * 60 + int(parts[1])))
        except ValueError:
            return default_minutes
    try:
        return max(0, min(24 * 60, int(round(float(s) * 60))))
    except ValueError:
        return default_minutes


def check_availability_window(
    availability: Optional[dict],
    at: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """Evaluate whether a service's time availability schedule covers `at` (defaults to now UTC)."""
    if not isinstance(availability, dict) or not availability:
        return True, "unrestricted"
    if availability.get("always_available"):
        return True, "always_available"

    now_utc = at if at is not None else datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    tz_name = str(availability.get("timezone") or "UTC").strip() or "UTC"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = timezone.utc
        tz_name = "UTC"

    local_dt = now_utc.astimezone(tz)
    day_code = _WEEKDAY_NAMES[local_dt.weekday()]
    days = availability.get("days")
    if isinstance(days, list) and days:
        norm_days = {str(d).strip().lower()[:3] for d in days if str(d).strip()}
        if norm_days and day_code not in norm_days:
            return False, f"outside days ({day_code} not in {sorted(norm_days)})"

    start_raw = availability.get("start_hour", availability.get("start_utc"))
    end_raw = availability.get("end_hour", availability.get("end_utc"))
    if start_raw is not None or end_raw is not None:
        start_m = _parse_hour_minutes(start_raw, 0)
        end_m = _parse_hour_minutes(end_raw, 24 * 60)
        cur_m = local_dt.hour * 60 + local_dt.minute
        if start_m <= end_m:
            in_window = start_m <= cur_m <= end_m
        else:
            # Overnight wrap-around (e.g. 22:00 -> 06:00)
            in_window = cur_m >= start_m or cur_m <= end_m
        if not in_window:
            return False, f"outside hours ({local_dt.strftime('%H:%M')} {tz_name})"

    return True, f"open ({day_code} {local_dt.strftime('%H:%M')} {tz_name})"


def check_service_match(
    service_value: dict,
    *,
    service_type: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    max_distance_km: Optional[float] = None,
    region: Optional[str] = None,
    min_cargo_kg: Optional[float] = None,
    min_cargo_length_cm: Optional[float] = None,
    min_cargo_width_cm: Optional[float] = None,
    min_cargo_height_cm: Optional[float] = None,
    available_at: Optional[datetime] = None,
    require_available: bool = False,
    ready_only: bool = False,
) -> Tuple[bool, dict]:
    """Evaluate a published lobby service capability against parameterized discovery filters."""
    params = service_value.get("params") if isinstance(service_value.get("params"), dict) else {}
    geo = params.get("geo_range") if isinstance(params.get("geo_range"), dict) else {}
    cargo = params.get("cargo") if isinstance(params.get("cargo"), dict) else {}
    availability = params.get("availability") if isinstance(params.get("availability"), dict) else {}

    avail_ok, avail_detail = check_availability_window(availability, available_at)
    details: dict = {
        "distance_km": None,
        "in_range": None,
        "available_now": avail_ok,
        "availability_detail": avail_detail,
    }

    if service_type:
        want_type = service_type.strip().lower()
        got_type = str(service_value.get("service_type") or "").strip().lower()
        if got_type != want_type:
            return False, details

    if ready_only and not bool(service_value.get("ready", True)):
        return False, details

    if service_value.get("active") is False and ready_only:
        return False, details

    if region:
        svc_region = str(geo.get("region") or "").lower()
        if region.strip().lower() not in svc_region:
            return False, details

    if lat is not None and lng is not None:
        svc_lat = geo.get("lat")
        svc_lng = geo.get("lng")
        if svc_lat is None or svc_lng is None:
            return False, details
        dist = round(haversine_km(float(lat), float(lng), float(svc_lat), float(svc_lng)), 3)
        details["distance_km"] = dist
        radius_km = geo.get("radius_km")
        if radius_km is not None:
            in_range = dist <= float(radius_km)
            details["in_range"] = in_range
            if not in_range:
                return False, details
        if max_distance_km is not None and dist > float(max_distance_km):
            details["in_range"] = False
            return False, details
        if details["in_range"] is None:
            details["in_range"] = True

    for req_val, cargo_key in (
        (min_cargo_kg, "max_weight_kg"),
        (min_cargo_length_cm, "max_length_cm"),
        (min_cargo_width_cm, "max_width_cm"),
        (min_cargo_height_cm, "max_height_cm"),
    ):
        if req_val is not None:
            cap_val = cargo.get(cargo_key)
            if cap_val is None or float(cap_val) < float(req_val):
                return False, details

    if require_available and not avail_ok:
        return False, details

    return True, details


# ── Role definitions & attachments ───────────────────────────────────

@dataclass
class RoleDef:
    name: str
    obligations: List[str] = field(default_factory=list)
    exports: List[str] = field(default_factory=list)
    # Glob patterns; `{lobby}` expands to the attached lobby_id, `{instance}` to the attached instance.
    grants: List[str] = field(default_factory=list)


@dataclass
class RoleAttachment:
    lobby_id: int
    role_name: str
    instance: str
    conn_id: str
    fulfills: List[str] = field(default_factory=list)


DEFAULT_ROLES: Dict[str, RoleDef] = {
    "host": RoleDef(name="host"),
    "pilot": RoleDef(
        name="pilot",
        obligations=[],
        exports=["audio/produce", "audio/consume", "control/produce"],
        grants=[
            "bot:*/audio/gain",
            "bot:*/audio/muted",
            "bot:*/audio/speaker/vote",
            "bot:*/game/*",
            "lobby:{lobby}/player/spawn",
            "lobby:{lobby}/role/pilot/{instance}/audio/*",
            "lobby:{lobby}/audio/route",
            "lobby:{lobby}/audio/routes/*",
        ],
    ),
    "viewer": RoleDef(
        name="viewer",
        obligations=[],
        exports=["audio/consume"],
        grants=[
            "lobby:{lobby}/role/viewer/{instance}/audio/consume",
        ],
    ),
    "world_host": RoleDef(
        name="world_host",
        obligations=["sim/host"],
        exports=[
            "sim/host",
            "video/produce",
            "world/*",
            "lobby:{lobby}/sim/renderer",
            "lobby:{lobby}/world/*",
            "lobby:{lobby}/services/*",
        ],
        grants=[
            "lobby:{lobby}/world/element/create",
            "lobby:{lobby}/world/elements/*",
            "lobby:{lobby}/player/spawn",
            "lobby:{lobby}/players/*",
            "lobby:{lobby}/service/publish",
            "lobby:{lobby}/services/*",
            "lobby:{lobby}/role/world_host/{instance}/audio/*",
            "lobby:{lobby}/audio/route",
            "lobby:{lobby}/audio/routes/*",
            "bot:*/game/*",
        ],
    ),
    "lobby_owner": RoleDef(
        name="lobby_owner",
        obligations=[],
        exports=[
            "lobby:{lobby}/world/*",
            "lobby:{lobby}/services/*",
        ],
        grants=[
            "lobby:{lobby}/player/spawn",
            "lobby:{lobby}/players/*",
            "lobby:{lobby}/world/element/create",
            "lobby:{lobby}/world/elements/*",
            "lobby:{lobby}/service/publish",
            "lobby:{lobby}/services/*",
            "lobby:{lobby}/audio/route",
            "lobby:{lobby}/audio/routes/*",
            "bot:*/audio/*",
            "bot:*/game/*",
            "lobby:{lobby}/role/*",
        ],
    ),
    "bot": RoleDef(
        name="bot",
        obligations=["video/produce"],
        exports=[
            "video/produce",
            "audio/produce",
            "audio/produce/*",
            "audio/consume",
            "control/consume",
            "arm/*",
            "sensor/*",
            "lobby:{lobby}/robots/bridge",
        ],
        grants=[
            "lobby:{lobby}/role/bot/{instance}/audio/*",
            "lobby:{lobby}/audio/route",
            "lobby:{lobby}/audio/routes/*",
        ],
    ),
    "binaural_bot": RoleDef(
        name="binaural_bot",
        obligations=["audio/produce/left", "audio/produce/right"],
        exports=[
            "audio/produce",
            "audio/produce/left",
            "audio/produce/right",
            "audio/produce/*",
        ],
        grants=[
            "lobby:{lobby}/role/binaural_bot/{instance}/audio/*",
            "lobby:{lobby}/audio/route",
            "lobby:{lobby}/audio/routes/*",
        ],
    ),
}


# ── Audio format compatibility ───────────────────────────────────────

VALID_AUDIO_CHANNELS = {"mono", "stereo", "left", "right"}

# Allowed explicit channel_map strings (or empty string for auto-derivation)
_COMPATIBLE_CHANNEL_MAPS: Dict[Tuple[str, str], List[str]] = {
    ("mono", "mono"): ["mono->mono"],
    ("mono", "stereo"): ["mono->stereo", "mono->left", "mono->right"],
    ("mono", "left"): ["mono->left"],
    ("mono", "right"): ["mono->right"],
    ("left", "left"): ["left->left"],
    ("left", "stereo"): ["left->left", "left->stereo"],
    ("left", "mono"): ["left->mono"],
    ("right", "right"): ["right->right"],
    ("right", "stereo"): ["right->right", "right->stereo"],
    ("right", "mono"): ["right->mono"],
    ("stereo", "stereo"): ["stereo->stereo", "left->left", "right->right"],
    ("stereo", "mono"): ["stereo->mono"],
    ("stereo", "left"): ["left->left", "stereo->left"],
    ("stereo", "right"): ["right->right", "stereo->right"],
}


def check_audio_format_compat(
    src_channels: str,
    dst_channels: str,
    requested_map: str = "",
) -> Tuple[bool, str, str]:
    """Check whether src_channels -> dst_channels is valid under requested_map.

    Returns (ok, resolved_map, reason).
    """
    src = (src_channels or "mono").lower()
    dst = (dst_channels or "mono").lower()
    if src not in VALID_AUDIO_CHANNELS or dst not in VALID_AUDIO_CHANNELS:
        return False, "", f"unsupported audio channels: {src} -> {dst}"
    allowed = _COMPATIBLE_CHANNEL_MAPS.get((src, dst))
    if not allowed:
        return False, "", f"incompatible channels: {src} cannot feed {dst}"
    if not requested_map:
        return True, allowed[0], "ok"
    if requested_map in allowed:
        return True, requested_map, "ok"
    return False, "", f"channel_map '{requested_map}' invalid for {src}->{dst} (allowed: {allowed})"


# ── Internal chain & subscription helpers ────────────────────────────

class _Chain:
    """Per-(path, writer) prev-chain state: head + recently seen hashes."""

    __slots__ = ("head", "seen")

    def __init__(self) -> None:
        self.head: str = ""
        self.seen: deque[str] = deque(maxlen=64)

    def restore(self, head: str) -> None:
        if head:
            self.head = head
            if head not in self.seen:
                self.seen.append(head)

    def admit(self, msg_hash: str, prev: str) -> bool:
        """True if this message becomes the new head (apply it)."""
        if msg_hash in self.seen:
            return False  # duplicate
        if prev and prev != self.head and prev in self.seen:
            return False  # stale: extends a superseded ancestor
        self.head = msg_hash
        self.seen.append(msg_hash)
        return True


@dataclass
class _Subscription:
    sub_id: str
    prefix: str
    send_fn: Callable[[str], Any]
    _pending: deque[Any] = field(default_factory=deque)
    _draining: bool = False

    def send(self, wire: str) -> None:
        try:
            res = self.send_fn(wire)
            if inspect.isawaitable(res):
                self._pending.append(res)
                if not self._draining:
                    self._draining = True
                    asyncio.ensure_future(self._drain())
        except Exception as exc:  # noqa: BLE001 — never let one subscriber break fan-out
            logger.warning("cap: subscriber send failed: %s", exc)

    async def _drain(self) -> None:
        try:
            while self._pending:
                coro = self._pending.popleft()
                try:
                    await coro
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cap: subscriber async send failed: %s", exc)
        finally:
            self._draining = False
            if self._pending:
                self._draining = True
                asyncio.ensure_future(self._drain())


@dataclass
class _AudioRouteSpec:
    lobby_id: int
    route_id: str
    producer: str
    consumer: str
    channel_map: str = ""
    gain: float = 1.0
    writer: str = "server"


def _is_durable_path(path: str) -> bool:
    """Ephemeral connection-scoped witnesses and live endpoints are not persisted."""
    if f"/{SPEAKER_VOTE}s/" in path:
        return False
    if "/members/" in path or path.endswith(("/ready", "/video/feed")):
        return False
    if "/audio/produce" in path or "/audio/consume" in path or "/audio/routes/" in path:
        return False
    if "/billing/" in path:
        return False
    if path.endswith(f"/{GAME_NEARBY_NOTE}") or path.endswith(f"/{SIM_RENDERER}") or path.endswith(f"/{ROBOTS_BRIDGE}"):
        return False
    if re.match(r"^lobby:\d+$", path):
        return False
    return True


def _dispatch_send(send_fn: Callable[[str], Any], wire: str) -> None:
    try:
        res = send_fn(wire)
        if inspect.isawaitable(res):
            asyncio.ensure_future(res)
    except Exception as exc:  # noqa: BLE001 — never let one subscriber break fan-out
        logger.warning("cap: subscriber send failed: %s", exc)


# ── Unified Capability Broker ────────────────────────────────────────

class Broker:
    def __init__(
        self,
        get_connected: Callable[[str], set],
        persist_gain: Callable[[str, float], Awaitable[None]],
        load_gain: Callable[[str], Awaitable[float]],
        persist_fact: Optional[Callable[[str, Optional[dict], str], Awaitable[None]]] = None,
        load_facts: Optional[Callable[[], Awaitable[List[Tuple[str, dict, str]]]]] = None,
        on_audio_routes_changed: Optional[Callable[[int, Dict[str, dict]], Any]] = None,
    ) -> None:
        self._get_connected = get_connected
        self._persist_gain = persist_gain
        self._load_gain = load_gain
        self._persist_fact = persist_fact
        self._load_facts = load_facts
        self._on_audio_routes_changed = on_audio_routes_changed

        # Single unified fact store across bot:* and lobby:* namespaces
        self.facts: Dict[str, dict] = {}
        self._goal_chains: Dict[tuple, _Chain] = defaultdict(_Chain)
        self._local_chains: Dict[str, _Chain] = defaultdict(_Chain)

        # Transport-agnostic subscriptions (sub_id -> _Subscription)
        self._subs: Dict[str, _Subscription] = {}

        # Hop 1 bridge channels (robot -> channel) & pattern providers
        self._hop1: Dict[str, Any] = {}
        self._hop2_sub_ids: Dict[Tuple[str, int], str] = {}  # (robot, id(ch)) -> sub_id
        # Pattern providers: list of (glob_pattern, async handler(path, writer, body, goal_hash))
        self._providers: List[Tuple[str, Callable[[str, str, Any, str], Awaitable[None]]]] = []
        # Robot-specific local providers (keyed by robot for clean clear_local_provider)
        self._local_providers: Dict[str, Callable[[str, str, Any, str], Awaitable[None]]] = {}

        # Speaker unanimity votes (robot -> writer -> True)
        self._votes: Dict[str, Dict[str, bool]] = defaultdict(dict)

        # Roles & attachments
        self.roles: Dict[str, RoleDef] = dict(DEFAULT_ROLES)
        # conn_id -> list[RoleAttachment]
        self._conn_attachments: Dict[str, List[RoleAttachment]] = defaultdict(list)
        # (lobby_id, role_name, instance) -> dict[conn_id, RoleAttachment]
        self._role_members: Dict[Tuple[int, str, str], Dict[str, RoleAttachment]] = defaultdict(dict)

        # Audio endpoints owned by connections (conn_id -> set[endpoint_path])
        self._conn_audio_endpoints: Dict[str, set[str]] = defaultdict(set)
        # Desired audio routes: lobby_id -> route_id -> _AudioRouteSpec
        self._audio_routes: Dict[int, Dict[str, _AudioRouteSpec]] = defaultdict(dict)
        # Last resolved active routes per lobby: lobby_id -> route_id -> route_value dict
        self.active_audio_routes: Dict[int, Dict[str, dict]] = defaultdict(dict)

        # Recursive sub-handler goal routing & connection-scoped proof ownership
        # exact_path -> (owner_conn_id, goal_sink_fn)
        self._path_sinks: Dict[str, Tuple[str, Callable[[str], Any]]] = {}
        # conn_id -> set[path] owned/advertised by this connection
        self._conn_owned_paths: Dict[str, set[str]] = defaultdict(set)
        # exact_path -> current owner ("server" or conn_id)
        self._path_owners: Dict[str, str] = {}
        # Cross-branch dependency index for Manifest.requires (target_path -> set[dependent_path])
        self._dep_parents: Dict[str, set[str]] = defaultdict(set)
        self._node_deps: Dict[str, set[str]] = defaultdict(set)

    # ── Durable store hydration ──────────────────────────────────────

    async def hydrate_from_store(self) -> None:
        if self._load_facts is None:
            return
        try:
            rows = await self._load_facts()
            for path, fact, head in rows:
                self.facts[path] = fact
                self._sync_dep_index(path)
                if head:
                    self._local_chains[path].restore(head)
            if rows:
                logger.info("cap: hydrated %d persisted capability facts", len(rows))
        except Exception:
            logger.exception("cap: failed to hydrate persisted facts")

    def _sync_dep_index(self, path: str) -> None:
        """Keep the cross-branch reverse dependency index in sync with `path`'s manifest.requires."""
        for old_target in self._node_deps.pop(path, set()):
            parents = self._dep_parents.get(old_target)
            if parents:
                parents.discard(path)
                if not parents:
                    self._dep_parents.pop(old_target, None)
        fact = self.facts.get(path)
        if not fact:
            return
        reqs = (fact.get("manifest") or {}).get("requires") or []
        if not reqs:
            return
        targets: set[str] = set()
        for req in reqs:
            target = _resolve_req_path(path, req)
            targets.add(target)
            self._dep_parents[target].add(path)
        self._node_deps[path] = targets

    def _schedule_persist(self, path: str, head: str) -> None:
        if self._persist_fact is None or not _is_durable_path(path):
            return
        fact = self.facts.get(path)
        snapshot = dict(fact) if fact is not None else None
        try:
            asyncio.ensure_future(self._persist_fact(path, snapshot, head))
        except RuntimeError:
            pass

    # ── Transport-agnostic pub/sub ───────────────────────────────────

    def subscribe(
        self,
        sub_id: str,
        prefix: str,
        send_fn: Callable[[str], Any],
        replay: bool = True,
    ) -> None:
        """Subscribe any transport (WebSocket or DataChannel) to proofs under `prefix`."""
        sub = _Subscription(sub_id=sub_id, prefix=prefix, send_fn=send_fn)
        self._subs[sub_id] = sub
        if replay:
            for path, fact in sorted(self.facts.items()):
                if _path_matches_prefix(path, prefix):
                    sub.send(self._make_proof_wire(path, dict(fact)))

    def unsubscribe(self, sub_id: str) -> None:
        self._subs.pop(sub_id, None)

    def unsubscribe_prefix(self, sub_id_prefix: str) -> None:
        for sid in [k for k in list(self._subs.keys()) if k.startswith(sub_id_prefix)]:
            self._subs.pop(sid, None)

    def register_provider(
        self,
        pattern: str,
        handler: Callable[[str, str, Any, str], Awaitable[None]],
    ) -> None:
        """Register an async goal provider for any capability path matching glob `pattern`."""
        # Replace existing provider for the exact same pattern
        self._providers = [(p, h) for (p, h) in self._providers if p != pattern]
        self._providers.append((pattern, handler))

    def unregister_provider(self, pattern: str) -> None:
        self._providers = [(p, h) for (p, h) in self._providers if p != pattern]

    # ── Role definitions, attachments, obligations & grant checks ────

    def register_role(self, role_def: RoleDef) -> None:
        self.roles[role_def.name] = role_def

    def attach_role(
        self,
        lobby_id: int,
        role_name: str,
        instance: str,
        conn_id: str,
        fulfills: Optional[List[str]] = None,
    ) -> RoleAttachment:
        """Attach an agent connection to a role instance and re-evaluate obligations."""
        att = RoleAttachment(
            lobby_id=lobby_id,
            role_name=role_name,
            instance=instance,
            conn_id=conn_id,
            fulfills=list(fulfills or []),
        )
        key = (lobby_id, role_name, instance)
        self._role_members[key][conn_id] = att
        existing = self._conn_attachments[conn_id]
        self._conn_attachments[conn_id] = [
            a for a in existing
            if not (a.lobby_id == lobby_id and a.role_name == role_name and a.instance == instance)
        ] + [att]

        member_path = f"{role_instance_prefix(lobby_id, role_name, instance)}members/{conn_id}"
        self.emit_proof(
            member_path,
            {
                "value": {
                    "role": role_name,
                    "instance": instance,
                    "conn_id": conn_id,
                    "fulfills": att.fulfills,
                }
            },
        )
        self._resolve_role_obligations(lobby_id, role_name, instance)
        self.resolve_audio_routes(lobby_id)
        return att

    def detach_role(self, lobby_id: int, role_name: str, instance: str, conn_id: str) -> None:
        key = (lobby_id, role_name, instance)
        removed = self._role_members.get(key, {}).pop(conn_id, None)
        if not self._role_members.get(key):
            self._role_members.pop(key, None)
        if conn_id in self._conn_attachments:
            self._conn_attachments[conn_id] = [
                a for a in self._conn_attachments[conn_id]
                if not (a.lobby_id == lobby_id and a.role_name == role_name and a.instance == instance)
            ]
            if not self._conn_attachments[conn_id]:
                self._conn_attachments.pop(conn_id, None)
        if removed is not None:
            member_path = f"{role_instance_prefix(lobby_id, role_name, instance)}members/{conn_id}"
            self.emit_proof(member_path, {"tombstone": True})
            self._resolve_role_obligations(lobby_id, role_name, instance)
            self.resolve_audio_routes(lobby_id)

    def detach_conn(self, conn_id: str) -> None:
        """Detach a disconnecting agent from all role instances & retract its owned paths."""
        affected_lobbies: set[int] = set()

        # Retract any sub-capabilities / dynamic handlers advertised by this connection FIRST
        # so recursive readiness propagates strictly bottom-up (leaf -> parent -> root).
        owned_paths = list(self._conn_owned_paths.pop(conn_id, set()))
        for owned_path in owned_paths:
            if self._path_sinks.get(owned_path, (None, None))[0] == conn_id:
                self._path_sinks.pop(owned_path, None)
            m = _LOBBY_PATH_RE.match(owned_path)
            if m:
                affected_lobbies.add(int(m.group(1)))
            if self._path_owners.get(owned_path) == conn_id and owned_path in self.facts:
                self._path_owners.pop(owned_path, None)
                self.emit_proof(owned_path, {"tombstone": True})

        # Retract audio endpoints owned by this connection
        endpoints = list(self._conn_audio_endpoints.pop(conn_id, set()))
        for ep_path in endpoints:
            m = _LOBBY_PATH_RE.match(ep_path)
            if m:
                affected_lobbies.add(int(m.group(1)))
            if self._path_owners.get(ep_path) in (None, conn_id):
                self.emit_proof(ep_path, {"tombstone": True})

        attachments = list(self._conn_attachments.pop(conn_id, []))
        for att in attachments:
            affected_lobbies.add(att.lobby_id)
            key = (att.lobby_id, att.role_name, att.instance)
            self._role_members.get(key, {}).pop(conn_id, None)
            if not self._role_members.get(key):
                self._role_members.pop(key, None)
            member_path = f"{role_instance_prefix(att.lobby_id, att.role_name, att.instance)}members/{conn_id}"
            self.emit_proof(member_path, {"tombstone": True})
            self._resolve_role_obligations(att.lobby_id, att.role_name, att.instance)

        for lid in affected_lobbies:
            self.resolve_audio_routes(lid)

    def _resolve_role_obligations(self, lobby_id: int, role_name: str, instance: str) -> bool:
        """Compose role readiness from all agents attached to this role instance."""
        role_def = self.roles.get(role_name)
        obligations = list(role_def.obligations) if role_def else []
        members = self._role_members.get((lobby_id, role_name, instance), {})

        fulfilled_by: Dict[str, List[str]] = {ob: [] for ob in obligations}
        for cid, att in members.items():
            for ob in att.fulfills:
                if ob in fulfilled_by:
                    fulfilled_by[ob].append(cid)

        # Ready iff at least one member is attached AND every declared obligation has >= 1 fulfiller
        ready = bool(members) and all(bool(fulfilled_by[ob]) for ob in obligations)
        ready_path = f"{role_instance_prefix(lobby_id, role_name, instance)}ready"
        evidence: dict = {
            "value": ready,
            "citation": {
                "role": role_name,
                "instance": instance,
                "members": sorted(members.keys()),
                "obligations": obligations,
                "fulfilled_by": {k: sorted(v) for k, v in fulfilled_by.items()},
            },
        }
        if "manifest" not in (self.facts.get(ready_path) or {}):
            evidence["manifest"] = ROLE_READY_MANIFEST
        self.emit_proof(ready_path, evidence)
        return ready

    def get_conn_attachments(self, conn_id: str) -> List[RoleAttachment]:
        return list(self._conn_attachments.get(conn_id, []))

    def is_permitted(self, writer: str, path: str) -> Tuple[bool, str]:
        """Enforce role-based grants (and target Manifest.grants) before admitting a goal."""
        if writer == "server":
            return True, "server"
        if _SERVICE_SETTINGS_PATH.match(path):
            return False, "Service settings require the authenticated lobby editor"

        attachments = self._conn_attachments.get(writer, [])
        if not attachments:
            return False, f"writer '{writer}' has no attached role"

        for att in attachments:
            role_def = self.roles.get(att.role_name)
            if not role_def:
                continue
            for grant in role_def.grants:
                expanded = grant.format(lobby=att.lobby_id, instance=att.instance)
                if fnmatch.fnmatch(path, expanded):
                    return True, f"granted by role '{att.role_name}' ({expanded})"

        # Dynamic manifest-level grants: allow roles explicitly listed in the capability's Manifest.grants
        target_manifest = (self.facts.get(path) or {}).get("manifest") or {}
        manifest_grants = target_manifest.get("grants") or []
        if manifest_grants:
            lm = _LOBBY_PATH_RE.match(path)
            target_lobby = int(lm.group(1)) if lm else None
            for att in attachments:
                if target_lobby is not None and att.lobby_id != target_lobby:
                    continue
                if att.role_name in manifest_grants or f"role:{att.role_name}" in manifest_grants or "*" in manifest_grants:
                    return True, f"granted by manifest to role '{att.role_name}'"

        role_names = sorted({a.role_name for a in attachments})
        return False, f"roles {role_names} lack grant for '{path}'"

    def is_export_permitted(self, writer: str, path: str) -> Tuple[bool, str]:
        """Enforce role-based exports (and ancestor composite Manifest.exports) before admitting a proof."""
        if writer == "server":
            return True, "server"
        if _SERVICE_SETTINGS_PATH.match(path):
            return False, "Service settings require the authenticated lobby editor"
        if writer.startswith("bot:") and path.startswith(f"{writer}/"):
            return True, "bridge_owner"

        attachments = self._conn_attachments.get(writer, [])
        if not attachments:
            return False, f"writer '{writer}' has no attached role"

        for att in attachments:
            role_prefix = role_instance_prefix(att.lobby_id, att.role_name, att.instance)
            # An attached agent may declare the role instance root node itself as a composite manifest
            if path == role_prefix.rstrip("/"):
                return True, f"role instance root for '{att.role_name}'"
            role_def = self.roles.get(att.role_name)
            if not role_def:
                continue
            for exp in role_def.exports:
                if exp.startswith("lobby:") or exp.startswith("bot:"):
                    pattern = exp.format(lobby=att.lobby_id, instance=att.instance)
                else:
                    pattern = f"{role_prefix}{exp}"
                if path == pattern or fnmatch.fnmatch(path, pattern):
                    return True, f"exported by role '{att.role_name}' ({pattern})"

        # Ancestor composite Manifest.exports: an agent owning a composite node may export its sub-paths
        owned = self._conn_owned_paths.get(writer, set())
        for anc in _ancestor_paths(path):
            if anc in owned:
                anc_manifest = (self.facts.get(anc) or {}).get("manifest") or {}
                rel = path[len(anc) + 1:]
                for exp in anc_manifest.get("exports") or []:
                    if rel == exp or fnmatch.fnmatch(rel, exp):
                        return True, f"exported by composite '{anc}' ({exp})"

        role_names = sorted({a.role_name for a in attachments})
        return False, f"roles {role_names} lack export permission for '{path}'"

    # ── Generic Proof Admission & Recursive Readiness Composition ────

    def admit_proof(
        self,
        writer: str,
        wire: str,
        goal_sink: Optional[Callable[[str], Any]] = None,
    ) -> Tuple[bool, str]:
        """Generic entry point for any agent/sub-agent to advertise manifests or proofs over any transport.

        If `body` includes `"manifest"` and `goal_sink` is provided, future goals targeting `path`
        are routed directly to `goal_sink`. Automatically syncs role obligations and propagates
        recursive `Manifest.requires` readiness up the ancestor tree.
        """
        try:
            msg = json.loads(wire)
        except Exception:
            return False, "invalid json"
        if msg.get("verb") != "proof":
            return False, "not a proof"
        path = msg.get("path") or ""
        if not path:
            return False, "missing path"

        allowed, exp_reason = self.is_export_permitted(writer, path)
        if not allowed:
            logger.warning("cap: DENIED proof for %s from %s (%s)", path, writer, exp_reason)
            return False, exp_reason

        body = msg.get("body")
        if not isinstance(body, dict):
            return False, "proof body must be an object"

        msg_hash = wire_hash(wire)
        if not self._local_chains[path].admit(msg_hash, msg.get("prev") or ""):
            return False, "duplicate or superseded"

        self._merge_fact(path, body)

        if body.get("tombstone"):
            if writer != "server":
                self._conn_owned_paths[writer].discard(path)
            if self._path_owners.get(path) == writer:
                self._path_owners.pop(path, None)
            if self._path_sinks.get(path, (None, None))[0] == writer:
                self._path_sinks.pop(path, None)
        else:
            self._path_owners[path] = writer
            if writer != "server":
                self._conn_owned_paths[writer].add(path)
            if "manifest" in body and goal_sink is not None:
                self._path_sinks[path] = (writer, goal_sink)

        self._schedule_persist(path, self._local_chains[path].head)
        self._fan_out_path(path, wire)

        # Propagate recursive readiness strictly bottom-up BEFORE syncing role/ready
        self._propagate_readiness(path)

        # Sync role obligation fulfillment when a role-attached sub-agent advertises/retracts an obligation path
        rm = _ROLE_SUB_RE.match(path)
        if rm:
            lid, role_name, instance, sub = int(rm.group(1)), rm.group(2), rm.group(3), rm.group(4)
            att = self._role_members.get((lid, role_name, instance), {}).get(writer)
            role_def = self.roles.get(role_name)
            if att is not None and role_def is not None and sub in role_def.obligations:
                changed = False
                if body.get("tombstone"):
                    if sub in att.fulfills:
                        att.fulfills.remove(sub)
                        changed = True
                else:
                    if sub not in att.fulfills:
                        att.fulfills.append(sub)
                        changed = True
                if changed:
                    member_path = f"{role_instance_prefix(lid, role_name, instance)}members/{writer}"
                    self.emit_proof(
                        member_path,
                        {
                            "value": {
                                "role": role_name,
                                "instance": instance,
                                "conn_id": writer,
                                "fulfills": list(att.fulfills),
                            }
                        },
                    )
                    self._resolve_role_obligations(lid, role_name, instance)

        audio_m = _ROLE_AUDIO_RE.match(path)
        if audio_m:
            self.resolve_audio_routes(int(audio_m.group(1)))

        return True, "ok"

    def _is_node_ready(
        self,
        path: str,
        _visiting: Optional[set[str]] = None,
    ) -> Tuple[bool, dict]:
        """Recursively evaluate readiness of a capability node from its manifest.requires
        (supports both relative child suffixes and absolute `lobby:*` / `bot:*` dependencies)."""
        visiting = set(_visiting or ())
        if path in visiting:
            return False, {"cycle": True}
        visiting.add(path)

        fact = self.facts.get(path)
        if not fact:
            return False, {"missing_node": True}
        val = fact.get("value")
        manifest = fact.get("manifest") or {}
        reqs = manifest.get("requires") or []
        if reqs:
            satisfied: List[str] = []
            missing: List[str] = []
            for req in reqs:
                dep_path = _resolve_req_path(path, req)
                dep_ready, _ = self._is_node_ready(dep_path, visiting)
                if dep_ready:
                    satisfied.append(req)
                else:
                    missing.append(req)
            explicitly_inactive = isinstance(val, dict) and val.get("active") is False
            citation: dict = {
                "requires": list(reqs),
                "satisfied": satisfied,
                "missing": missing,
            }
            if explicitly_inactive:
                citation["active"] = False
            return (len(missing) == 0 and not explicitly_inactive), citation

        # Leaf capability: ready if present and not explicitly inactive/disconnected/unready
        if isinstance(val, dict):
            if val.get("active") is False:
                return False, {"active": False}
            if val.get("connected") is False:
                return False, {"connected": False}
            if val.get("ready") is False:
                return False, {"ready": False}
        elif val is False and path.endswith("/ready"):
            return False, {"ready": False}
        return True, {}

    def _propagate_readiness(self, changed_path: str) -> None:
        """Walk bottom-up & across reverse `requires` links to recompute readiness on composites."""
        queue: deque[str] = deque([changed_path])
        queue.extend(_ancestor_paths(changed_path))
        queue.extend(sorted(self._dep_parents.get(changed_path, set())))
        visited: set[str] = set()

        while queue:
            node = queue.popleft()
            if node in visited:
                continue
            visited.add(node)

            fact = self.facts.get(node)
            if not fact:
                continue
            manifest = fact.get("manifest") or {}
            reqs = manifest.get("requires") or []
            if reqs:
                ready, citation = self._is_node_ready(node)
                cur_val = fact.get("value")
                if isinstance(cur_val, dict):
                    new_val = dict(cur_val)
                    new_val["ready"] = ready
                else:
                    new_val = {"ready": ready}
                if cur_val != new_val or fact.get("citation") != citation:
                    self.emit_proof(node, {"value": new_val, "citation": citation}, _propagate=False)

            for anc in _ancestor_paths(node):
                if anc not in visited:
                    queue.append(anc)
            for dep_parent in sorted(self._dep_parents.get(node, set())):
                if dep_parent not in visited:
                    queue.append(dep_parent)

    def refresh_all_readiness(self) -> None:
        """Re-evaluate readiness for all composite nodes (e.g. after startup hydration)."""
        for path, fact in list(self.facts.items()):
            if (fact.get("manifest") or {}).get("requires"):
                self._propagate_readiness(path)

    # ── Lobby-published parameterized service capabilities ───────────

    def publish_lobby_service(
        self,
        lobby_id: int,
        service_id: str,
        *,
        service_type: str,
        title: str = "",
        description: str = "",
        params: Optional[dict] = None,
        requires: Optional[List[str]] = None,
        active: bool = True,
        writer: str = "server",
        goal_hash: Optional[str] = None,
    ) -> dict:
        """Publish or update a parameterized lobby capability (`lobby:<id>/services/<sid>`)."""
        clean_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", service_id.strip()).strip("_") or "service"
        clean_type = re.sub(r"[^a-zA-Z0-9_.-]+", "_", service_type.strip().lower()).strip("_") or "custom"
        path = lobby_service_path(lobby_id, clean_id)
        reqs = list(requires) if requires is not None else [lobby_root_path(lobby_id)]
        manifest = make_lobby_service_manifest(clean_type, title=title or clean_type, requires=reqs)
        value: dict = {
            "service_id": clean_id,
            "lobby_id": lobby_id,
            "service_type": clean_type,
            "title": title or SERVICE_TEMPLATES.get(clean_type, {}).get("label") or clean_type,
            "description": description or "",
            "params": dict(params or {}),
            "active": bool(active),
        }
        evidence: dict = {"manifest": manifest, "value": value}
        if goal_hash:
            evidence["provenance"] = {"goal": goal_hash, "writer": writer}
        self.emit_proof(path, evidence)
        return dict(self.facts.get(path) or {})

    def remove_lobby_service(self, lobby_id: int, service_id: str) -> bool:
        path = lobby_service_path(lobby_id, service_id)
        if path not in self.facts:
            return False
        self.emit_proof(path, {"tombstone": True})
        return True

    def list_lobby_services(self, lobby_id: Optional[int] = None) -> List[dict]:
        """Return all published lobby service capability records (optionally scoped to one lobby)."""
        results: List[dict] = []
        for path, fact in sorted(self.facts.items()):
            m = _LOBBY_SERVICE_RE.match(path)
            if not m:
                continue
            lid = int(m.group(1))
            if lobby_id is not None and lid != lobby_id:
                continue
            sid = m.group(2)
            val = fact.get("value") if isinstance(fact.get("value"), dict) else {}
            manifest = fact.get("manifest") if isinstance(fact.get("manifest"), dict) else {}
            avail = (val.get("params") or {}).get("availability") if isinstance(val.get("params"), dict) else None
            avail_ok, avail_detail = check_availability_window(avail)
            results.append({
                "path": path,
                "lobby_id": lid,
                "service_id": val.get("service_id") or sid,
                "service_type": val.get("service_type") or "custom",
                "title": val.get("title") or sid,
                "description": val.get("description") or "",
                "params": val.get("params") or {},
                "requires": list(manifest.get("requires") or []),
                "active": bool(val.get("active", True)),
                "ready": bool(val.get("ready", True)),
                "citation": fact.get("citation"),
                "available_now": avail_ok,
                "availability_detail": avail_detail,
            })
        return results

    def query_services(
        self,
        *,
        allowed_lobby_ids: Optional[set[int]] = None,
        lobby_id: Optional[int] = None,
        service_type: Optional[str] = None,
        lat: Optional[float] = None,
        lng: Optional[float] = None,
        max_distance_km: Optional[float] = None,
        region: Optional[str] = None,
        min_cargo_kg: Optional[float] = None,
        min_cargo_length_cm: Optional[float] = None,
        min_cargo_width_cm: Optional[float] = None,
        min_cargo_height_cm: Optional[float] = None,
        available_at: Optional[datetime] = None,
        require_available: bool = False,
        ready_only: bool = False,
    ) -> List[dict]:
        """Discover lobby-published capabilities matching parameterized filters."""
        matched: List[dict] = []
        for item in self.list_lobby_services(lobby_id=lobby_id):
            if allowed_lobby_ids is not None and item["lobby_id"] not in allowed_lobby_ids:
                continue
            ok, details = check_service_match(
                item,
                service_type=service_type,
                lat=lat,
                lng=lng,
                max_distance_km=max_distance_km,
                region=region,
                min_cargo_kg=min_cargo_kg,
                min_cargo_length_cm=min_cargo_length_cm,
                min_cargo_width_cm=min_cargo_width_cm,
                min_cargo_height_cm=min_cargo_height_cm,
                available_at=available_at,
                require_available=require_available,
                ready_only=ready_only,
            )
            if not ok:
                continue
            enriched = dict(item)
            enriched.update(details)
            matched.append(enriched)
        if lat is not None and lng is not None:
            matched.sort(key=lambda r: (r["distance_km"] if r["distance_km"] is not None else 1e9, r["lobby_id"]))
        return matched

    # ── Parameterized audio produce / consume / route capabilities ───

    def declare_audio_endpoint(
        self,
        lobby_id: int,
        role_name: str,
        instance: str,
        direction: str,
        *,
        channels: str = "mono",
        sample_rate: int = 48000,
        active: bool = False,
        allow: Optional[List[str]] = None,
        policy: str = "allow_all",
        owner_conn: Optional[str] = None,
    ) -> str:
        """Declare a typed audio/produce or audio/consume capability on a role instance."""
        assert direction in ("produce", "consume")
        path = role_audio_path(lobby_id, role_name, instance, direction)
        manifest = AUDIO_PRODUCE_MANIFEST if direction == "produce" else AUDIO_CONSUME_MANIFEST
        value: dict = {
            "channels": channels,
            "sample_rate": sample_rate,
            "active": bool(active),
        }
        if direction == "produce":
            value["allow"] = list(allow if allow is not None else [])
        else:
            value["policy"] = policy
        if owner_conn:
            self._conn_audio_endpoints[owner_conn].add(path)
        self.emit_proof(path, {"manifest": manifest, "value": value}, owner_conn=owner_conn)
        self.resolve_audio_routes(lobby_id)
        return path

    def set_audio_route(
        self,
        lobby_id: int,
        route_id: str,
        producer: str,
        consumer: str,
        channel_map: str = "",
        gain: float = 1.0,
        writer: str = "server",
    ) -> dict:
        """Upsert a desired audio route binding and resolve its active state."""
        spec = _AudioRouteSpec(
            lobby_id=lobby_id,
            route_id=route_id,
            producer=producer,
            consumer=consumer,
            channel_map=channel_map,
            gain=max(0.0, min(2.0, float(gain))),
            writer=writer,
        )
        self._audio_routes[lobby_id][route_id] = spec
        self.resolve_audio_routes(lobby_id)
        path = lobby_cap_path(lobby_id, f"{AUDIO_ROUTES_COLLECTION}/{route_id}")
        return dict(self.facts.get(path) or {})

    def remove_audio_route(self, lobby_id: int, route_id: str) -> None:
        if route_id in self._audio_routes.get(lobby_id, {}):
            self._audio_routes[lobby_id].pop(route_id, None)
            path = lobby_cap_path(lobby_id, f"{AUDIO_ROUTES_COLLECTION}/{route_id}")
            self.emit_proof(path, {"tombstone": True})
            self.resolve_audio_routes(lobby_id)

    def _evaluate_consumer_policy(self, lobby_id: int, policy: str, producer_path: str) -> Tuple[bool, str]:
        """Evaluate a consumer audio endpoint's policy against a producer path."""
        pol = (policy or "allow_all").strip()
        if pol == "allow_all":
            return True, "allow_all"
        if pol.startswith("allow_role:"):
            req_role = pol.split(":", 1)[1].strip()
            prefix = f"lobby:{lobby_id}/role/{req_role}/"
            ok = producer_path.startswith(prefix)
            return ok, f"role_match({req_role})={ok}"
        if pol.startswith("allow_list:"):
            patterns = [p.strip() for p in pol.split(":", 1)[1].split(",") if p.strip()]
            ok = any(fnmatch.fnmatch(producer_path, pat) for pat in patterns)
            return ok, f"allow_list_match={ok}"
        if pol.startswith("unanimous_vote:"):
            robot_id = pol.split(":", 1)[1].strip()
            connected = set(self._get_connected(robot_id))
            voted = set(self._votes.get(robot_id, {}).keys())
            ok = bool(connected) and connected <= voted
            return ok, f"unanimous_vote({len(voted)}/{len(connected)})={ok}"
        return False, f"unknown policy '{pol}'"

    def resolve_audio_routes(self, lobby_id: int) -> Dict[str, dict]:
        """Re-evaluate all desired audio routes in `lobby_id` and notify the SFU actuator."""
        routes = self._audio_routes.get(lobby_id, {})
        active_map: Dict[str, dict] = {}

        for route_id, spec in list(routes.items()):
            prod_fact = self.facts.get(spec.producer)
            cons_fact = self.facts.get(spec.consumer)
            prod_val = (prod_fact or {}).get("value") if isinstance(prod_fact, dict) else None
            cons_val = (cons_fact or {}).get("value") if isinstance(cons_fact, dict) else None

            prod_exists = isinstance(prod_val, dict)
            cons_exists = isinstance(cons_val, dict)
            prod_active = bool(prod_val.get("active")) if prod_exists else False
            cons_active = bool(cons_val.get("active", True)) if cons_exists else False

            allow_list = list(prod_val.get("allow") or []) if prod_exists else []
            prod_allows = any(fnmatch.fnmatch(spec.consumer, pat) for pat in allow_list)

            policy = str(cons_val.get("policy") or "allow_all") if cons_exists else "missing"
            cons_ok, policy_reason = (
                self._evaluate_consumer_policy(lobby_id, policy, spec.producer)
                if cons_exists
                else (False, "consumer_missing")
            )

            if prod_exists and cons_exists:
                fmt_ok, resolved_map, fmt_reason = check_audio_format_compat(
                    str(prod_val.get("channels") or "mono"),
                    str(cons_val.get("channels") or "mono"),
                    spec.channel_map,
                )
            else:
                fmt_ok, resolved_map, fmt_reason = False, "", "endpoint_missing"

            is_active = prod_exists and cons_exists and prod_active and cons_active and prod_allows and cons_ok and fmt_ok

            route_val = {
                "route_id": route_id,
                "producer": spec.producer,
                "consumer": spec.consumer,
                "channel_map": resolved_map or spec.channel_map,
                "gain": spec.gain,
                "active": is_active,
            }
            citation = {
                "producer_active": prod_active,
                "producer_allows": prod_allows,
                "consumer_active": cons_active,
                "consumer_policy": policy,
                "consumer_satisfied": cons_ok,
                "policy_detail": policy_reason,
                "format_ok": fmt_ok,
                "format_detail": fmt_reason,
            }
            route_path = lobby_cap_path(lobby_id, f"{AUDIO_ROUTES_COLLECTION}/{route_id}")
            prev_val = (self.facts.get(route_path) or {}).get("value")
            prev_cit = (self.facts.get(route_path) or {}).get("citation")
            if prev_val != route_val or prev_cit != citation:
                evidence: dict = {"value": route_val, "citation": citation}
                if "manifest" not in (self.facts.get(route_path) or {}):
                    evidence["manifest"] = AUDIO_ROUTE_MANIFEST
                self.emit_proof(route_path, evidence)

            if is_active:
                active_map[route_id] = route_val

        self.active_audio_routes[lobby_id] = active_map
        if self._on_audio_routes_changed is not None:
            try:
                res = self._on_audio_routes_changed(lobby_id, dict(active_map))
                if inspect.isawaitable(res):
                    asyncio.ensure_future(res)
            except Exception:
                logger.exception("cap: audio route actuator callback failed for lobby %s", lobby_id)
        return active_map

    # ── Unified Goal Admission & Routing ─────────────────────────────

    def _has_writable_manifest(self, path: str) -> bool:
        """Check whether `path` has a writable exact or collection manifest."""
        exact = (self.facts.get(path) or {}).get("manifest")
        if exact is not None:
            return not bool(exact.get("readOnly"))

        # Check collection-level writable patterns (world/elements/<id>, players/<ns>, audio/routes/<id>, services/<sid>)
        m = _LOBBY_PATH_RE.match(path)
        if m:
            lid = int(m.group(1))
            rest = path[len(f"lobby:{lid}/"):]
            if rest.startswith(f"{WORLD_ELEMENTS_COLLECTION}/"):
                return True
            if rest.startswith(f"{PLAYERS_COLLECTION}/"):
                return True
            if rest.startswith(f"{AUDIO_ROUTES_COLLECTION}/"):
                return True
            if rest.startswith(f"{SERVICES_COLLECTION}/"):
                return True
        return False

    def admit_goal(self, writer: str, wire: str, *, pending=None) -> Tuple[bool, str]:
        """Single unified entry point for admitting ANY capability goal from ANY transport.

        Returns (admitted, reason).
        """
        try:
            msg = json.loads(wire)
        except Exception:
            return False, "invalid json"
        if msg.get("verb") != "goal":
            return False, "not a goal"
        path = msg.get("path") or ""
        if not path:
            return False, "missing path"

        if not self._has_writable_manifest(path):
            logger.info("cap: dropping goal for %s from %s (no writable manifest)", path, writer)
            return False, "no writable manifest"

        allowed, grant_reason = self.is_permitted(writer, path)
        if not allowed:
            logger.warning("cap: DENIED goal for %s from %s (%s)", path, writer, grant_reason)
            return False, grant_reason

        goal_hash = wire_hash(wire)
        if not self._goal_chains[(path, writer)].admit(goal_hash, msg.get("prev") or ""):
            return False, "duplicate or superseded"

        body = msg.get("body")

        # 1. Built-in speaker vote resolver
        if path.startswith("bot:") and path.endswith(f"/{SPEAKER_VOTE}"):
            robot = path[len("bot:"): -len(f"/{SPEAKER_VOTE}")]
            self._handle_vote_goal(robot, writer, body)
            return True, "ok"

        # 2. Sub-handler sink registered via admit_proof (per-path dynamic sub-agent routing)
        sink_entry = self._path_sinks.get(path)
        if sink_entry is not None:
            _owner, sink_fn = sink_entry
            _dispatch_send(sink_fn, wire)
            return True, f"subhandler:{_owner}"

        # 3. Built-in audio endpoint mutation (lobby:<L>/role/<r>/<inst>/audio/produce|consume)
        audio_m = _ROLE_AUDIO_RE.match(path)
        if audio_m:
            lid = int(audio_m.group(1))
            self._handle_audio_endpoint_goal(lid, path, writer, body, goal_hash)
            return True, "ok"

        # 4. Built-in audio route & lobby service publication/update/tombstone
        lm = _LOBBY_PATH_RE.match(path)
        if lm:
            lid = int(lm.group(1))
            rest = path[len(f"lobby:{lid}/"):]
            if rest == AUDIO_ROUTE_CREATE or rest.startswith(f"{AUDIO_ROUTES_COLLECTION}/"):
                self._handle_audio_route_goal(lid, rest, writer, body, goal_hash)
                return True, "ok"
            if rest == SERVICE_PUBLISH or rest.startswith(f"{SERVICES_COLLECTION}/"):
                self._handle_service_goal(lid, rest, writer, body, goal_hash)
                return True, "ok"

        def track_provider(coro):
            task = asyncio.ensure_future(coro)
            if pending is not None:
                pending.add(task)
                task.add_done_callback(pending.discard)

        # 5. Hop 1 external bridge / desktop host (if robot-scoped and bridged)
        if path.startswith("bot:"):
            robot = path[len("bot:"):].split("/", 1)[0]
            if robot in self._hop1:
                self._send(self._hop1[robot], wire)
                return True, "forwarded_hop1"
            if robot in self._local_providers:
                track_provider(self._local_providers[robot](path, writer, body, goal_hash))
                return True, "local_provider"

        # 6. Registered glob pattern providers (spawn_player, world/element/*, players/*, etc.)
        for pattern, handler in self._providers:
            if fnmatch.fnmatch(path, pattern):
                track_provider(handler(path, writer, body, goal_hash))
                return True, f"provider:{pattern}"

        logger.info("cap: no provider online for %s; goal dropped", path)
        return False, "no provider"

    def _handle_audio_endpoint_goal(
        self,
        lobby_id: int,
        path: str,
        writer: str,
        body: Any,
        goal_hash: str,
    ) -> None:
        if not isinstance(body, dict):
            return
        if body.get("tombstone"):
            self.emit_proof(path, {"tombstone": True})
            self.resolve_audio_routes(lobby_id)
            return
        cur = dict((self.facts.get(path) or {}).get("value") or {})
        for k in ("channels", "sample_rate", "active", "allow", "policy"):
            if k in body:
                cur[k] = body[k]
        self.emit_proof(
            path,
            {"value": cur, "provenance": {"goal": goal_hash, "writer": writer}},
        )
        self.resolve_audio_routes(lobby_id)

    def _handle_audio_route_goal(
        self,
        lobby_id: int,
        rest: str,
        writer: str,
        body: Any,
        goal_hash: str,
    ) -> None:
        if not isinstance(body, dict):
            return
        if rest.startswith(f"{AUDIO_ROUTES_COLLECTION}/"):
            route_id = rest[len(f"{AUDIO_ROUTES_COLLECTION}/"):]
        else:
            route_id = str(body.get("route_id") or goal_hash[:12])

        if body.get("tombstone"):
            self.remove_audio_route(lobby_id, route_id)
            return

        producer = str(body.get("producer") or "")
        consumer = str(body.get("consumer") or "")
        if not producer or not consumer:
            return
        channel_map = str(body.get("channel_map") or "")
        gain = float(body.get("gain", 1.0))
        self.set_audio_route(
            lobby_id,
            route_id,
            producer,
            consumer,
            channel_map=channel_map,
            gain=gain,
            writer=writer,
        )

    def _handle_service_goal(
        self,
        lobby_id: int,
        rest: str,
        writer: str,
        body: Any,
        goal_hash: str,
    ) -> None:
        if not isinstance(body, dict):
            return
        if rest.startswith(f"{SERVICES_COLLECTION}/"):
            service_id = rest[len(f"{SERVICES_COLLECTION}/"):]
        else:
            raw_id = body.get("service_id") or body.get("service_type") or goal_hash[:10]
            service_id = str(raw_id)
            # For FRESH service/publish without explicit service_id, append short hash to avoid collisions
            if not body.get("service_id"):
                service_id = f"{service_id}_{goal_hash[:6]}"

        if body.get("tombstone"):
            self.remove_lobby_service(lobby_id, service_id)
            return

        existing_fact = self.facts.get(lobby_service_path(lobby_id, service_id)) or {}
        existing_val = existing_fact.get("value") if isinstance(existing_fact.get("value"), dict) else {}
        existing_reqs = (existing_fact.get("manifest") or {}).get("requires")

        service_type = str(body.get("service_type") or existing_val.get("service_type") or "custom")
        title = str(body.get("title") if "title" in body else (existing_val.get("title") or ""))
        description = str(body.get("description") if "description" in body else (existing_val.get("description") or ""))
        if "params" in body and isinstance(body["params"], dict):
            merged_params = dict(existing_val.get("params") or {})
            merged_params.update(body["params"])
        else:
            merged_params = dict(existing_val.get("params") or {})
        active = bool(body.get("active")) if "active" in body else bool(existing_val.get("active", True))
        if "requires" in body and isinstance(body["requires"], list):
            requires = [str(r) for r in body["requires"] if str(r).strip()]
        elif existing_reqs is not None:
            requires = list(existing_reqs)
        else:
            requires = [lobby_root_path(lobby_id)]

        self.publish_lobby_service(
            lobby_id,
            service_id,
            service_type=service_type,
            title=title,
            description=description,
            params=merged_params,
            requires=requires,
            active=active,
            writer=writer,
            goal_hash=goal_hash,
        )

    # ── Hop 1 (bridge / desktop host) ────────────────────────────────

    def hop1_open(self, robot: str, channel: Any) -> None:
        self._hop1[robot] = channel

        @channel.on("message")
        def _on_message(message: str) -> None:
            try:
                self.handle_bridge_message(robot, message)
            except Exception:
                logger.exception("cap: bad bridge message for %s", robot)

        @channel.on("open")
        def _on_open() -> None:
            logger.info("cap: hop1 channel open for %s", robot)
            asyncio.ensure_future(self._seed_from_db(robot))

        @channel.on("close")
        def _on_close() -> None:
            if self._hop1.get(robot) is channel:
                self._hop1.pop(robot, None)

    def hop1_closed(self, robot: str) -> None:
        self._hop1.pop(robot, None)

    async def _seed_from_db(self, robot: str) -> None:
        try:
            gain = await self._load_gain(robot)
        except Exception:
            logger.exception("cap: failed to load gain for %s", robot)
            return
        if gain is not None:
            self.send_goal_to_bridge(robot, cap_path(robot, GAIN), gain)

    def handle_bridge_message(self, robot: str, wire: str) -> None:
        msg = json.loads(wire)
        if msg.get("verb") != "proof":
            return
        path = msg.get("path") or ""
        if not path.startswith(robot_prefix(robot)):
            logger.warning("cap: bridge proof for foreign path %s (robot %s)", path, robot)
            return
        msg_hash = wire_hash(wire)
        self._local_chains[path].admit(msg_hash, msg.get("prev") or "")
        evidence = msg.get("body") or {}
        self._merge_fact(path, evidence)
        self._schedule_persist(path, self._local_chains[path].head)
        if path == cap_path(robot, GAIN) and isinstance(evidence.get("value"), (int, float)):
            asyncio.ensure_future(self._persist_gain(robot, float(evidence["value"])))
        self._fan_out_path(path, wire)
        self._propagate_readiness(path)
        if path == cap_path(robot, SPEAKER_ENABLED) and "manifest" in evidence:
            self._declare_vote_capability(robot)

    # ── Local robot-scoped providers (server-side VirtualWorld) ──────

    def register_local_provider(
        self,
        robot: str,
        handler: Callable[[str, str, Any, str], Awaitable[None]],
    ) -> None:
        self._local_providers[robot] = handler

    def clear_local_provider(self, robot: str) -> None:
        self._local_providers.pop(robot, None)
        prefix = robot_prefix(robot)
        for path in [p for p in list(self.facts.keys()) if p.startswith(f"{prefix}game/")]:
            self.facts.pop(path, None)

    def declare_local_capability(
        self,
        robot: str,
        suffix: str,
        manifest: dict,
        value: Any = None,
    ) -> None:
        self.emit_proof(cap_path(robot, suffix), {"manifest": manifest, "value": value})

    def emit_local_proof(self, robot: str, suffix: str, evidence: dict) -> None:
        self.emit_proof(cap_path(robot, suffix), evidence)

    # ── Lobby-scoped convenience wrappers (built on unified engine) ──

    def register_lobby_provider(
        self,
        suffix: str,
        handler: Callable[[int, str, Any, str], Awaitable[None]],
    ) -> None:
        async def _wrapped(path: str, writer: str, body: Any, goal_hash: str) -> None:
            m = _LOBBY_PATH_RE.match(path)
            if not m:
                return
            await handler(int(m.group(1)), writer, body, goal_hash)

        self.register_provider(f"lobby:*/{suffix}", _wrapped)

    def set_lobby_capability(
        self,
        lobby_id: int,
        suffix: str,
        manifest: Optional[dict],
        value: Any = None,
    ) -> str:
        evidence = {"manifest": manifest, "value": value} if manifest is not None else {"tombstone": True}
        return self.emit_proof(lobby_cap_path(lobby_id, suffix), evidence)

    def make_lobby_proof(self, lobby_id: int, suffix: str, evidence: dict) -> str:
        return self.emit_proof(lobby_cap_path(lobby_id, suffix), evidence)

    def replay_lobby_facts(self, lobby_id: int) -> List[str]:
        prefix = lobby_prefix(lobby_id)
        wires: List[str] = []
        for path, fact in sorted(self.facts.items()):
            if _path_matches_prefix(path, prefix):
                wires.append(self._make_proof_wire(path, dict(fact)))
        return wires

    def handle_lobby_goal(self, lobby_id: int, writer: str, wire: str) -> bool:
        try:
            msg = json.loads(wire)
        except Exception:
            return False
        path = msg.get("path") or ""
        if not _path_matches_prefix(path, lobby_prefix(lobby_id)):
            return False
        admitted, _reason = self.admit_goal(writer, wire)
        return admitted

    # ── Hop 2 (browser WebRTC "cap" DataChannel) ─────────────────────

    def browser_open(
        self,
        robot: str,
        writer: str,
        channel: Any,
        lobby_id: Optional[int] = None,
        role_name: str = "pilot",
    ) -> None:
        sub_id = f"hop2:{robot}:{id(channel)}"
        self._hop2_sub_ids[(robot, id(channel))] = sub_id

        # Ensure this connection has an attached role (so grant enforcement is always active)
        if not self._conn_attachments.get(writer):
            self.attach_role(lobby_id or 0, role_name, writer, writer)

        def _send_ch(wire: str) -> None:
            self._send(channel, wire)

        def _on_ready() -> None:
            self.subscribe(sub_id, robot_prefix(robot), _send_ch, replay=True)
            if lobby_id is not None:
                self.subscribe(f"{sub_id}:lobby", lobby_prefix(lobby_id), _send_ch, replay=True)

        @channel.on("message")
        def _on_message(message: str) -> None:
            try:
                parsed = json.loads(message)
                verb = parsed.get("verb") if isinstance(parsed, dict) else None
                if verb == "proof":
                    self.admit_proof(writer, message, goal_sink=_send_ch)
                else:
                    self.admit_goal(writer, message)
            except Exception:
                logger.exception("cap: bad browser message from %s", writer)

        @channel.on("open")
        def _on_open() -> None:
            _on_ready()

        @channel.on("close")
        def _on_close() -> None:
            self.browser_closed(robot, writer, channel)

        if getattr(channel, "readyState", None) == "open":
            _on_ready()

    def browser_closed(self, robot: str, writer: str, channel: Any) -> None:
        sub_id = self._hop2_sub_ids.pop((robot, id(channel)), None)
        if sub_id:
            self.unsubscribe(sub_id)
            self.unsubscribe(f"{sub_id}:lobby")
        if self._votes[robot].pop(writer, None) is not None:
            self.emit_proof(cap_path(robot, f"{SPEAKER_VOTE}s/{writer}"), {"tombstone": True})
        self.detach_conn(writer)
        self._resolve_speaker(robot)

    def streamers_changed(self, robot: str) -> None:
        self._resolve_speaker(robot)

    # ── Vote resolver (composed capability) ──────────────────────────

    def _declare_vote_capability(self, robot: str) -> None:
        path = cap_path(robot, SPEAKER_VOTE)
        if "manifest" not in (self.facts.get(path) or {}):
            self.emit_proof(path, {"manifest": VOTE_MANIFEST, "value": None})
        self._resolve_speaker(robot)

    def _handle_vote_goal(self, robot: str, writer: str, body: Any) -> None:
        if body:
            self._votes[robot][writer] = True
        else:
            self._votes[robot].pop(writer, None)
        witness = cap_path(robot, f"{SPEAKER_VOTE}s/{writer}")
        self.emit_proof(witness, {"value": True} if body else {"tombstone": True})
        self._resolve_speaker(robot)

    def _resolve_speaker(self, robot: str) -> None:
        vote_path = cap_path(robot, SPEAKER_VOTE)
        connected = set(self._get_connected(robot))
        enabled = bool(connected) and connected <= set(self._votes[robot].keys())
        if "manifest" in (self.facts.get(vote_path) or {}):
            citation = {
                "votes": sorted(self._votes[robot].keys()),
                "connected": sorted(connected),
                "rule": "unanimous",
            }
            self.emit_proof(vote_path, {"value": enabled, "citation": citation})
            enabled_path = cap_path(robot, SPEAKER_ENABLED)
            current = (self.facts.get(enabled_path) or {}).get("value")
            if current is not None and bool(current) != enabled:
                self.send_goal_to_bridge(robot, enabled_path, enabled)

        # Re-resolve any lobby audio routes whose consumer uses `unanimous_vote:<robot>`
        for lid in list(self._audio_routes.keys()):
            self.resolve_audio_routes(lid)

    # ── Emission & fan-out ───────────────────────────────────────────

    def send_goal_to_bridge(self, robot: str, path: str, body: Any) -> None:
        channel = self._hop1.get(robot)
        if channel is None:
            logger.info("cap: no bridge channel for %s; server goal dropped", path)
            return
        chain = self._goal_chains[(path, "server")]
        wire = json.dumps({"path": path, "verb": "goal", "body": body, "prev": chain.head})
        chain.admit(wire_hash(wire), chain.head)
        self._send(channel, wire)

    def emit_proof(
        self,
        path: str,
        evidence: dict,
        *,
        _propagate: bool = True,
        owner_conn: Optional[str] = None,
    ) -> str:
        """Merge evidence into the unified fact store, persist if durable, and fan out."""
        self._merge_fact(path, evidence)
        if evidence.get("tombstone"):
            if owner_conn:
                self._conn_owned_paths[owner_conn].discard(path)
            self._path_owners.pop(path, None)
            if self._path_sinks.get(path, (None, None))[0] == owner_conn:
                self._path_sinks.pop(path, None)
        else:
            eff_owner = owner_conn or "server"
            self._path_owners[path] = eff_owner
            if owner_conn and owner_conn != "server":
                self._conn_owned_paths[owner_conn].add(path)
        wire = self._make_proof_wire(path, evidence)
        self._schedule_persist(path, self._local_chains[path].head)
        self._fan_out_path(path, wire)
        if _propagate:
            self._propagate_readiness(path)
        return wire

    def _make_proof_wire(self, path: str, evidence: dict) -> str:
        chain = self._local_chains[path]
        wire = json.dumps({"path": path, "verb": "proof", "body": evidence, "prev": chain.head})
        chain.admit(wire_hash(wire), chain.head)
        return wire

    def _merge_fact(self, path: str, evidence: dict) -> None:
        if evidence.get("tombstone"):
            self.facts.pop(path, None)
            self._sync_dep_index(path)
            return
        fact = self.facts.setdefault(path, {})
        for key in ("manifest", "value", "citation", "provenance"):
            if key in evidence:
                fact[key] = evidence[key]
        if "manifest" in evidence:
            self._sync_dep_index(path)

    def _fan_out_path(self, path: str, wire: str) -> None:
        for sub in list(self._subs.values()):
            if _path_matches_prefix(path, sub.prefix):
                sub.send(wire)

    @staticmethod
    def _send(channel: Any, wire: str) -> None:
        try:
            if getattr(channel, "readyState", None) == "open":
                channel.send(wire)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cap: send failed: %s", exc)


# ── Recursive Capability Bundle Helper ───────────────────────────────

class CapabilityBundle:
    """Helper for composing a root capability from registered sub-handlers.

    Example: a `lobby:<id>` bundle declares its root manifest with `requires: [...]`,
    then registers sub-handlers (`world/element/create`, `audio/route`, `player/spawn`,
    `sim/renderer`, `robots/bridge`). Readiness of the root capability is automatically
    derived and updated by the Broker whenever any sub-handler is added, updated, or retracted.
    """

    def __init__(self, broker: Broker, root_path: str, conn_id: str = "server") -> None:
        self.broker = broker
        self.root_path = root_path.rstrip("/")
        self.conn_id = conn_id
        self._subhandlers: Dict[str, Optional[Callable[[str, str, Any, str], Awaitable[None]]]] = {}
        self._root_manifest: Optional[dict] = None

    def declare_root(self, manifest: dict, value: Any = None) -> str:
        self._root_manifest = dict(manifest)
        val = dict(value) if isinstance(value, dict) else ({"value": value} if value is not None else {})
        return self.broker.emit_proof(
            self.root_path,
            {"manifest": self._root_manifest, "value": val},
            owner_conn=None if self.conn_id == "server" else self.conn_id,
        )

    def add_subhandler(
        self,
        suffix: str,
        manifest: dict,
        handler: Optional[Callable[[str, str, Any, str], Awaitable[None]]] = None,
        value: Any = None,
        owner_conn: Optional[str] = None,
    ) -> str:
        full_path = f"{self.root_path}/{suffix.lstrip('/')}"
        self._subhandlers[suffix] = handler
        if handler is not None:
            self.broker.register_provider(full_path, handler)
        eff_owner = owner_conn if owner_conn is not None else (None if self.conn_id == "server" else self.conn_id)
        return self.broker.emit_proof(
            full_path,
            {"manifest": manifest, "value": value},
            owner_conn=eff_owner,
        )

    def remove_subhandler(self, suffix: str) -> None:
        full_path = f"{self.root_path}/{suffix.lstrip('/')}"
        self._subhandlers.pop(suffix, None)
        self.broker.unregister_provider(full_path)
        self.broker.emit_proof(full_path, {"tombstone": True})

    def update_root_requires(self, requires: List[str], value: Optional[dict] = None) -> None:
        if self._root_manifest is None:
            return
        self._root_manifest["requires"] = list(requires)
        ev: dict = {"manifest": dict(self._root_manifest)}
        if value is not None:
            ev["value"] = value
        self.broker.emit_proof(self.root_path, ev)

    def close(self) -> None:
        for suffix in list(self._subhandlers.keys()):
            self.remove_subhandler(suffix)
        self.broker.emit_proof(self.root_path, {"tombstone": True})
