import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import secrets
import struct
import time as _time
import urllib.parse
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from enum import Enum
from typing import Annotated, Any, Dict, Literal, Optional, Set, TypeVar

import numpy as np
from aiortc import AudioStreamTrack, MediaStreamTrack, RTCDataChannel, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import SessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.contrib.media import MediaBlackhole, MediaRelay
from av import AudioFrame, AudioResampler

from app.scan_matching import align_scan
from app.billing import (
    BILLING_DIMENSIONS,
    DEFAULT_SUBSCRIPTION_PLAN_ID,
    SUBSCRIPTION_PLANS,
    TOPUP_PRESETS_CENTS,
    StripeGateway,
    VALID_BOOKING_MODES,
    evaluate_rate_card,
    normalize_rate_card,
    summarize_rate_card,
)
from app.streaming import (
    STREAMING_PLATFORMS,
    SecretVault,
    StreamRelayManager,
    TwitchOAuthClient,
    mask_secret,
    post_discord_go_live,
    validate_destination_input,
)
from app.media_graph import (
    MediaGraphManager,
    VALID_PIPE_LAYOUTS,
    build_default_lobby_graph,
    validate_and_resolve_lobby_graph,
)
from fastapi.responses import RedirectResponse
from app.capabilities import (
    AUDIO_ROUTE_CREATE,
    AUDIO_ROUTE_MANIFEST,
    BILLING_RATES,
    BILLING_RATES_MANIFEST,
    Broker,
    CapabilityBundle,
    GAME_COLLECT,
    GAME_COLLECT_MANIFEST,
    GAME_DROP_NOTE,
    GAME_DROP_NOTE_MANIFEST,
    GAME_NEARBY_NOTE,
    GAME_NEARBY_NOTE_MANIFEST,
    GAME_SCORE,
    GAME_SCORE_MANIFEST,
    PLAYER_ENTITY_MANIFEST,
    PLAYERS_COLLECTION,
    ROBOTS_BRIDGE,
    ROBOTS_BRIDGE_MANIFEST,
    RoleDef,
    SERVICE_PUBLISH,
    SERVICE_PUBLISH_MANIFEST,
    SERVICE_TEMPLATES,
    SERVICES_COLLECTION,
    SIM_RENDERER,
    SIM_RENDERER_MANIFEST,
    SPAWN_MANIFEST,
    SPAWN_PLAYER,
    STREAM_NODE_MANIFESTS,
    WORLD_ELEMENT_CREATE,
    WORLD_ELEMENT_CREATE_MANIFEST,
    WORLD_ELEMENT_MANIFEST,
    WORLD_ELEMENTS_COLLECTION,
    cap_path,
    extract_bot_manifest_ports,
    lobby_cap_path,
    lobby_prefix,
    lobby_root_path,
    lobby_service_path,
    make_lobby_manifest,
    role_audio_path,
)
from app.station_feed import StationFeed, video_only
from app.virtual_world import MOVE_SPEED, TURN_SPEED, RaycastCameraTrack, VirtualWorld
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from jose import JWTError, jwt
with contextlib.suppress(ImportError):
    import bcrypt as _bcrypt

    if _bcrypt and not hasattr(_bcrypt, "__about__"):
        # bcrypt 4.2+ removed the __about__ module attribute, but passlib<1.8 still
        # expects it when selecting a backend. Provide a shim exposing __version__.
        class _About:  # minimalist shim for Passlib's version probe
            def __init__(self, version: str):
                self.__version__ = version

        version = getattr(_bcrypt, "__version__", "0")
        _bcrypt.__about__ = _About(version)
    if _bcrypt and hasattr(_bcrypt, "hashpw"):
        _orig_hashpw = _bcrypt.hashpw

        def _hashpw_with_trunc(secret: bytes, config: bytes) -> bytes:
            try:
                return _orig_hashpw(secret, config)
            except ValueError as exc:
                if "longer than 72 bytes" not in str(exc):
                    raise
                return _orig_hashpw(secret[:72], config)

        _bcrypt.hashpw = _hashpw_with_trunc
from passlib.context import CryptContext
from pydantic import BaseModel, Field, ValidationError, constr, field_validator
from pydantic_settings import BaseSettings
from sqlalchemy import JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint, delete, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, relationship, selectinload


IdentifierStr = constr(min_length=3)


class SeedUserConfig(BaseModel):
    email: IdentifierStr
    password: constr(min_length=1, max_length=32)


class SeedLobbyConfig(BaseModel):
    name: str
    description: Optional[str] = None
    access_key: Optional[str] = None
    owner_email: IdentifierStr
    is_public: bool = False


class SeedBotConfig(BaseModel):
    name: str
    ros_namespace: str
    lobby_name: str
    owner_email: IdentifierStr
    description: Optional[str] = None


class Settings(BaseSettings):
    gateway_name: str = Field("gateway-1", alias="GATEWAY_NAME")
    cors_allow_origins: list[str] = Field(default_factory=lambda: ["*"], alias="CORS_ALLOW_ORIGINS")
    database_url: str = Field("postgresql+asyncpg://robot:robot@localhost:5432/robotarena", alias="DATABASE_URL")
    secret_key: str = Field("super-secret-key", alias="SECRET_KEY")
    access_token_expire_minutes: int = Field(60, alias="ACCESS_TOKEN_EXPIRE_MINUTES")
    seed_users_json: Optional[str] = Field(None, alias="SEED_USERS_JSON")
    seed_lobbies_json: Optional[str] = Field(None, alias="SEED_LOBBIES_JSON")
    seed_bots_json: Optional[str] = Field(None, alias="SEED_BOTS_JSON")
    heartbeat_timeout_seconds: int = Field(30, alias="HEARTBEAT_TIMEOUT_SECONDS")
    command_retention_seconds: int = Field(120, alias="COMMAND_RETENTION_SECONDS")
    stun_server: str = Field("", alias="STUN_SERVER")
    # SLAM map tuning: downsample factor for a lower-resolution map, and how
    # often (in scans, ~0.1s each at 10Hz) to broadcast a map update.
    slam_map_downsample: int = Field(4, alias="SLAM_MAP_DOWNSAMPLE")
    slam_map_update_interval: int = Field(3, alias="SLAM_MAP_UPDATE_INTERVAL")
    # Stripe Connect Platform billing integration (test mode with $20 faucet vs production mode)
    billing_mode: str = Field("test", alias="BILLING_MODE")
    stripe_secret_key: str = Field("", alias="STRIPE_SECRET_KEY")
    stripe_publishable_key: str = Field("", alias="STRIPE_PUBLISHABLE_KEY")
    stripe_webhook_secret: str = Field("", alias="STRIPE_WEBHOOK_SECRET")
    stripe_test_secret_key: str = Field("", alias="STRIPE_TEST_SECRET_KEY")
    stripe_test_publishable_key: str = Field("", alias="STRIPE_TEST_PUBLISHABLE_KEY")
    stripe_test_webhook_secret: str = Field("", alias="STRIPE_TEST_WEBHOOK_SECRET")
    stripe_platform_fee_percent: float = Field(10.0, alias="STRIPE_PLATFORM_FEE_PERCENT")
    station_login_page: str = Field("",alias="STATION_LOGIN_PAGE")
    stripe_public_base_url: str = Field("http://localhost:3000", alias="STRIPE_PUBLIC_BASE_URL")
    billing_approval_unlock_threshold: int = Field(5, alias="BILLING_APPROVAL_UNLOCK_THRESHOLD")
    billing_pending_approval_ttl_minutes: int = Field(30, alias="BILLING_PENDING_APPROVAL_TTL_MINUTES")
    billing_reaper_interval_seconds: int = Field(10, alias="BILLING_REAPER_INTERVAL_SECONDS")
    billing_auto_extend_minutes: float = Field(5.0, alias="BILLING_AUTO_EXTEND_MINUTES")
    billing_warning_threshold_seconds: int = Field(120, alias="BILLING_WARNING_THRESHOLD_SECONDS")
    test_faucet_amount_cents: int = Field(2000, alias="TEST_FAUCET_AMOUNT_CENTS")
    test_faucet_auto_grant: bool = Field(True, alias="TEST_FAUCET_AUTO_GRANT")
    stripe_price_id_on_demand: str = Field("", alias="STRIPE_PRICE_ID_ON_DEMAND")
    stream_key_encryption_key: str = Field("", alias="STREAM_KEY_ENCRYPTION_KEY")
    twitch_client_id: str = Field("", alias="TWITCH_CLIENT_ID")
    twitch_client_secret: str = Field("", alias="TWITCH_CLIENT_SECRET")
    twitch_redirect_uri: str = Field("", alias="TWITCH_REDIRECT_URI")
    max_concurrent_relays_per_user: int = Field(1, alias="MAX_CONCURRENT_RELAYS_PER_USER")
    stream_relay_dry_run: bool = Field(False, alias="STREAM_RELAY_DRY_RUN")


settings = Settings()
secret_vault = SecretVault(settings.stream_key_encryption_key or settings.secret_key)
twitch_oauth = TwitchOAuthClient(
    client_id=settings.twitch_client_id,
    client_secret=settings.twitch_client_secret,
    redirect_uri=settings.twitch_redirect_uri,
    state_secret=settings.secret_key,
)
stream_relay_manager = StreamRelayManager(
    max_per_user=settings.max_concurrent_relays_per_user,
    dry_run=settings.stream_relay_dry_run,
)
media_graph = MediaGraphManager()
stripe_gateway = StripeGateway(
    billing_mode=settings.billing_mode,
    secret_key=settings.stripe_secret_key,
    publishable_key=settings.stripe_publishable_key,
    webhook_secret=settings.stripe_webhook_secret,
    test_secret_key=settings.stripe_test_secret_key,
    test_publishable_key=settings.stripe_test_publishable_key,
    test_webhook_secret=settings.stripe_test_webhook_secret,
    platform_fee_percent=settings.stripe_platform_fee_percent,
    public_base_url=settings.stripe_public_base_url,
    price_ids={
        DEFAULT_SUBSCRIPTION_PLAN_ID: settings.stripe_price_id_on_demand,
    },
)
SeedModelT = TypeVar("SeedModelT", bound=BaseModel)


from app.models import (
    Base,
    BillingSession,
    Bot,
    CapabilityFact,
    ChatMessage,
    Lobby,
    LobbyBillingConfig,
    LobbyMembership,
    LobbyInvite,
    RestrictedLobbyService,
    LobbyMediaGraph,
    MediaPipe,
    PipeInputOffer,
    RobotCommand,
    SlamPoseGraph,
    StreamDestination,
    StreamRelaySession,
    User,
    UserSubscription,
    UserWallet,
    VirtualPlayer,
    VirtualWorldElement,
    WalletTransaction,
)

engine = create_async_engine(settings.database_url, echo=False, future=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALGORITHM = "HS256"


# Fast in-memory summary cache for LobbyOut (kept in sync with LobbyBillingConfig)
lobby_billing_summaries: Dict[int, dict[str, Any]] = {}


async def get_session() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gateway")
active_robot_streams: Dict[str, set[str]] = defaultdict(set)
robot_heartbeats: Dict[str, datetime] = {}

# SFU state
media_relay = MediaRelay()
# Incoming video track from forwarder per robot (Hop 1)
robot_incoming_tracks: Dict[str, MediaStreamTrack] = {}
# Incoming audio track from forwarder per robot (Hop 1)
robot_incoming_audio_tracks: Dict[str, MediaStreamTrack] = {}
# Multi-stream named ports per robot: (robot_namespace, port_id) -> MediaStreamTrack
# e.g. ("bot_a", "video/main"), ("bot_a", "video/cam_2"), ("bot_a", "audio/mic_1"), ("bot_a", "audio/mic_2")
robot_named_video_tracks: Dict[tuple[str, str], MediaStreamTrack] = {}
robot_named_audio_tracks: Dict[tuple[str, str], MediaStreamTrack] = {}
# Lobby-private resolved routing tables (lobby_id -> resolved_routes dict; NOT published to CapabilityBroker)
lobby_resolved_routes: Dict[int, dict[str, Any]] = {}
# Incoming audio track from browser per user (Hop 2) - key: user_pc_key
# These are the actual MediaStreamTracks that can be relayed via MediaRelay
user_incoming_audio_tracks: Dict[str, MediaStreamTrack] = {}
# Hop 1 PeerConnection from forwarder per robot
robot_forwarder_pcs: Dict[str, RTCPeerConnection] = {}
# Hop 2 PeerConnections (one per browser viewer) per robot
robot_browser_pcs: Dict[str, list[RTCPeerConnection]] = defaultdict(list)
# Event set when forwarder track arrives (for browser waiters)
robot_track_ready: Dict[str, asyncio.Event] = {}
robot_audio_track_ready: Dict[str, asyncio.Event] = {}
command_subscribers: Dict[str, set[WebSocket]] = defaultdict(set)
websocket_robot_map: Dict[int, set[str]] = {}
# Internal bridge websockets (for sending start_stream/stop_stream)
bridge_websockets: set[WebSocket] = set()
world_editor_sockets: set[WebSocket] = set()
# Per-lobby bridge / desktop virtual host websockets (lobby_id -> set of websockets)
lobby_bridge_websockets: Dict[int, set[WebSocket]] = defaultdict(set)
command_ws_lock = asyncio.Lock()
# Track which lobbies have active ros-bridge connections
connected_lobby_ids: set[int] = set()
# Telemetry subscribers - maps robot_id to set of websockets
telemetry_subscribers: Dict[str, set[WebSocket]] = defaultdict(set)
telemetry_ws_lock = asyncio.Lock()
# Latest telemetry per robot for initial state on connect
latest_telemetry: Dict[str, Dict[str, Any]] = {}
# Lobby status subscribers (browser clients)
lobby_status_subscribers: set[WebSocket] = set()
lobby_status_lock = asyncio.Lock()
# Chat subscribers - maps lobby_id to set of WebSockets
chat_subscribers: Dict[int, set[WebSocket]] = defaultdict(set)
chat_lock = asyncio.Lock()


# Browser audio relay tracks - for forwarding browser mic audio to ros-bridge (Hop 1)
browser_audio_relay_tracks: Dict[str, "BrowserAudioRelayTrack"] = {}

# Active browser audio forwarding tasks (key: "robot_id:user_email")
browser_audio_forward_tasks: Dict[str, asyncio.Task] = {}

# Track browser PCs by user for renegotiation (key: "robot_id:user_email")
browser_user_pcs: Dict[str, RTCPeerConnection] = {}
# Locks for serializing signaling operations per user (key: "robot_id:user_email")
user_signaling_locks: Dict[str, asyncio.Lock] = {}
# Robot audio broadcasters - consumes Hop1 audio and broadcasts to Hop2 subscribers
robot_audio_broadcasters: Dict[str, "RobotAudioBroadcaster"] = {}

# Internal "virtual lobby" game state (server-generated frames when offline).
# One VirtualWorld per lobby_id; a namespace->world map for control routing.
active_virtual_worlds: Dict[int, VirtualWorld] = {}       # lobby_id -> world
virtual_ns_world: Dict[str, VirtualWorld] = {}            # player namespace -> world
virtual_world_lock = asyncio.Lock()                       # serialize world setup/teardown

# Data channels for control and telemetry relay
# Hop1: ros-bridge <-> API
hop1_telemetry_channels: Dict[str, RTCDataChannel] = {}  # robot_id -> channel from ros-bridge
hop1_control_channels: Dict[str, RTCDataChannel] = {}    # robot_id -> channel to ros-bridge
hop1_scan_channels: Dict[str, RTCDataChannel] = {}        # robot_id -> scan channel from ros-bridge
hop1_slam_map_channels: Dict[str, RTCDataChannel] = {}    # robot_id -> slam_toolbox map channel from ros-bridge
# Robots whose map comes from server-side slam_toolbox (Design B); suppresses the
# built-in SlamProcessor broadcast so browsers don't get two competing maps.
slam_toolbox_robots: Set[str] = set()
# Hop2: API <-> Browser(s)
hop2_telemetry_channels: Dict[str, list[RTCDataChannel]] = defaultdict(list)  # robot_id -> list of channels to browsers
hop2_control_channels: Dict[str, list[RTCDataChannel]] = defaultdict(list)    # robot_id -> list of channels from browsers
hop2_map_channels: Dict[str, list[RTCDataChannel]] = defaultdict(list)        # robot_id -> list of map channels to browsers

# Audio routing preferences per user (key: "robot_id:user_email")
# Value: {"to_group": bool, "to_robot": bool}
user_audio_routing: Dict[str, dict] = {}

# Connected users per robot (for counting total streamers)
# Key: robot_id, Value: set of user_pc_keys
connected_streamers: Dict[str, set] = defaultdict(set)


# ── Capability broker (goal/proof envelopes on "cap" data channels) ──
# Speaker voting lives here now as the broker's vote resolver; the legacy
# speaker_votes/broadcast_speaker_state path is gone.

async def _persist_confirmed_gain(robot_id: str, value: float) -> None:
    """Store the bridge-confirmed speaker gain as the durable actual."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            Bot.__table__.update()
            .where(Bot.ros_namespace == robot_id)
            .where(Bot.is_deleted == False)  # noqa: E712
            .values(volume=max(0.0, min(1.0, value)))
        )
        await session.commit()


async def _load_confirmed_gain(robot_id: str) -> float:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Bot.volume)
            .where(Bot.ros_namespace == robot_id)
            .where(Bot.is_deleted == False)  # noqa: E712
            .limit(1)
        )
        value = result.scalar_one_or_none()
    return 1.0 if value is None else float(value)


_cap_persist_lock = asyncio.Lock()


async def _persist_capability_fact(path: str, fact: Optional[dict], head: str) -> None:
    try:
        async with _cap_persist_lock:
            async with AsyncSessionLocal() as session:
                existing = await session.get(CapabilityFact, path)
                if fact is None:
                    if existing is not None:
                        await session.delete(existing)
                        await session.commit()
                    return
                encoded = json.dumps(fact)
                if existing is None:
                    session.add(CapabilityFact(path=path, fact_json=encoded, chain_head=head or ""))
                else:
                    existing.fact_json = encoded
                    existing.chain_head = head or ""
                await session.commit()
    except Exception:
        logger.exception("cap: failed to persist fact for %s", path)


async def _load_capability_facts() -> list[tuple[str, dict, str]]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(CapabilityFact))
        rows = result.scalars().all()
        restricted_paths = {lobby_service_path(r.lobby_id, r.service_id) for r in
                            await session.scalars(select(RestrictedLobbyService))}
    out: list[tuple[str, dict, str]] = []
    for row in rows:
        try:
            if row.path in restricted_paths:
                continue
            fact = json.loads(row.fact_json)
            if "/billing/reservations/" in row.path and isinstance(fact.get("value"), dict):
                fact["value"] = {"status": fact["value"].get("status")}
            out.append((row.path, fact, row.chain_head or ""))
        except Exception:
            logger.warning("cap: skipping corrupt persisted fact at %s", row.path)
    return out


def _on_audio_routes_changed(lobby_id: int, active_routes: Dict[str, dict]) -> None:
    """SFU audio actuator: reflect resolved lobby:<L>/audio/routes/* proofs into user_audio_routing."""
    # Recompute routing state for all pilots attached to this lobby
    pilot_prefix = f"lobby:{lobby_id}/role/pilot/"
    bot_prefix = f"lobby:{lobby_id}/role/bot/"

    # Find every pilot instance currently declaring an audio/produce endpoint in this lobby
    lobby_pilots: set[str] = set()
    for fact_path in list(capability_broker.facts.keys()):
        if fact_path.startswith(pilot_prefix) and fact_path.endswith("/audio/produce"):
            inst = fact_path[len(pilot_prefix): -len("/audio/produce")]
            if inst != "group":
                lobby_pilots.add(inst)

    next_routing: Dict[str, dict] = {
        inst: {"to_group": False, "to_robot": False, "routes": []}
        for inst in lobby_pilots
    }

    for route in active_routes.values():
        prod = route.get("producer", "")
        cons = route.get("consumer", "")
        if not prod.startswith(pilot_prefix) or not prod.endswith("/audio/produce"):
            continue
        inst = prod[len(pilot_prefix): -len("/audio/produce")]
        entry = next_routing.setdefault(inst, {"to_group": False, "to_robot": False, "routes": []})
        entry["routes"].append(route)
        if cons.startswith(pilot_prefix):
            entry["to_group"] = True
            entry.setdefault("listeners", set()).add(cons[len(pilot_prefix):-len("/audio/consume")])
        elif cons.startswith(bot_prefix):
            entry["to_robot"] = True

    for inst, previous in list(user_audio_routing.items()):
        if previous.get("lobby_id") == lobby_id and inst not in next_routing:
            del user_audio_routing[inst]
            for relay in browser_audio_relay_tracks.values():
                relay.remove_source(inst)

    for inst, routing in next_routing.items():
        routing["lobby_id"] = lobby_id
        if user_audio_routing.get(inst, {}).get("to_robot") and not routing["to_robot"]:
            for relay in browser_audio_relay_tracks.values():
                relay.remove_source(inst)
        user_audio_routing[inst] = routing


capability_broker = Broker(
    get_connected=lambda robot_id: connected_streamers[robot_id],
    persist_gain=_persist_confirmed_gain,
    load_gain=_load_confirmed_gain,
    persist_fact=_persist_capability_fact,
    load_facts=_load_capability_facts,
    on_audio_routes_changed=_on_audio_routes_changed,
)

# Control channels per user (for server-initiated renegotiation)
# Key: user_pc_key, Value: RTCDataChannel
user_control_channels: Dict[str, RTCDataChannel] = {}

# Track which user pairs have been introduced (to avoid reconnect loops)
# Key: robot_id, Value: set of frozenset({user_key_a, user_key_b}) pairs
introduced_user_pairs: Dict[str, set] = defaultdict(set)

# Track last renegotiation request time per user (rate limiting)
# Key: user_pc_key, Value: timestamp
last_renegotiation_request: Dict[str, float] = {}
RENEGOTIATION_COOLDOWN = 10.0  # seconds

# Pending renegotiations (waiting for answer from browser)
# Key: user_pc_key, Value: asyncio.Future
pending_renegotiations: Dict[str, asyncio.Future] = {}

# SLAM processors per robot
slam_processors: Dict[str, "SlamProcessor"] = {}


class SlamProcessor:
    """Simple occupancy grid SLAM processor.

    Accumulates laser scans and builds an occupancy grid map.
    Uses scan matching for pose estimation (simplified ICP-like approach).
    """

    def __init__(
        self,
        robot_id: str,
        map_size: int = 200,
        resolution: float = 0.05,
        downsample: int = 4,
        map_update_interval: int = 3,
    ):
        self.robot_id = robot_id
        self.map_size = map_size  # Grid cells
        self.resolution = resolution  # Meters per cell (internal/fine grid)
        self.map_width = map_size
        self.map_height = map_size

        # Lower the resolution of the broadcast map by aggregating fine cells into
        # coarse blocks of `downsample` x `downsample`. Scan points are also
        # aggregated to one representative per coarse cell so we don't integrate
        # every lidar point. downsample=1 disables aggregation.
        self.downsample = max(1, int(downsample))

        # Emit a map update every N scans (~N*0.1s at 10Hz). Lower = more frequent.
        self.map_update_interval = max(1, int(map_update_interval))

        # Occupancy grid: -1 = unknown, 0 = free, 100 = occupied
        self.grid = np.full((map_size, map_size), -1, dtype=np.int16)

        # Robot pose (x, y, theta) in meters/radians - starts at center of map
        self.pose = np.array([map_size * resolution / 2, map_size * resolution / 2, 0.0])

        # Origin of map in world coordinates
        self.origin_x = 0.0
        self.origin_y = 0.0

        # Scan counter for periodic map updates
        self.reference_scan = None
        self.last_scan_stamp = None
        self.scan_count = 0
        self.last_map_update = 0

        logger.info(
            "SlamProcessor created for %s: %dx%d grid, %.2fm res, downsample=%d "
            "(->%.2fm), update every %d scans",
            robot_id, map_size, map_size, resolution, self.downsample,
            resolution * self.downsample, self.map_update_interval,
        )

    def process_scan(self, scan_data: dict) -> Optional[dict]:
        """Process a laser scan and update the map.

        Returns map update dict if map changed significantly, None otherwise.
        """
        try:
            # Decode ranges from base64 float32 array
            ranges_b64 = scan_data.get("ranges", "")
            ranges_bytes = base64.b64decode(ranges_b64)
            ranges = np.frombuffer(ranges_bytes, dtype=np.float32)

            angle_min = scan_data.get("angle_min", -np.pi)
            angle_max = scan_data.get("angle_max", np.pi)
            angle_increment = scan_data.get("angle_increment", 0.01)
            range_min = scan_data.get("range_min", 0.1)
            range_max = scan_data.get("range_max", 12.0)

            self.scan_count += 1

            # Convert scan to points in robot frame
            # Generate angles array matching ranges length exactly
            n_ranges = len(ranges)
            if angle_increment > 0 and n_ranges > 0:
                angles = angle_min + np.arange(n_ranges) * angle_increment
            else:
                angles = np.linspace(angle_min, angle_max, n_ranges)
            valid = (ranges >= range_min) & (ranges <= range_max) & np.isfinite(ranges)

            if not np.any(valid):
                return None

            # Points in robot frame
            x_robot = ranges[valid] * np.cos(angles[valid])
            y_robot = ranges[valid] * np.sin(angles[valid])

            stamp = scan_data.get("timestamp")
            if stamp is not None and self.last_scan_stamp is not None and stamp <= self.last_scan_stamp:
                return None
            hits = ranges[valid] < range_max
            cloud = np.column_stack((x_robot[hits], y_robot[hits]))
            if len(cloud) < 12:
                return None
            cloud = cloud[np.linspace(0, len(cloud)-1, min(96, len(cloud)), dtype=int)]
            if self.reference_scan is not None:
                match = align_scan(cloud, self.reference_scan)
                if match is None:
                    return None
                (dx, dy), turn = match
                c, s = np.cos(self.pose[2]), np.sin(self.pose[2])
                self.pose += (c*dx-s*dy, s*dx+c*dy, turn)
            self.reference_scan = cloud
            self.last_scan_stamp = stamp
            x_robot, y_robot = x_robot[hits], y_robot[hits]
            # Transform to world frame using current pose
            cos_theta = np.cos(self.pose[2])
            sin_theta = np.sin(self.pose[2])
            x_world = self.pose[0] + x_robot * cos_theta - y_robot * sin_theta
            y_world = self.pose[1] + x_robot * sin_theta + y_robot * cos_theta

            # Aggregate points: keep one representative per coarse cell so we don't
            # integrate every lidar return (cheaper ray-tracing, lower-res map).
            if self.downsample > 1 and x_world.size > 0:
                cell_size = self.resolution * self.downsample
                cells = np.stack(
                    [np.floor(x_world / cell_size), np.floor(y_world / cell_size)],
                    axis=1,
                )
                _, keep = np.unique(cells, axis=0, return_index=True)
                x_world, y_world = x_world[keep], y_world[keep]

            # Update occupancy grid
            self._update_grid(x_world, y_world)

            # Send map update every `map_update_interval` scans (~0.1s each at 10Hz)
            if self.scan_count - self.last_map_update >= self.map_update_interval:
                self.last_map_update = self.scan_count
                return self._get_map_update()

            return None

        except Exception as e:
            logger.warning("SlamProcessor error for %s: %s", self.robot_id, e)
            return None

    def _update_grid(self, x_points: np.ndarray, y_points: np.ndarray) -> None:
        """Update occupancy grid with obstacle points."""
        # Convert world coordinates to grid cells
        grid_x = ((x_points - self.origin_x) / self.resolution).astype(int)
        grid_y = ((y_points - self.origin_y) / self.resolution).astype(int)

        # Robot position in grid
        robot_gx = int((self.pose[0] - self.origin_x) / self.resolution)
        robot_gy = int((self.pose[1] - self.origin_y) / self.resolution)

        # Mark cells along rays as free (simplified ray tracing)
        for gx, gy in zip(grid_x, grid_y):
            if 0 <= gx < self.map_width and 0 <= gy < self.map_height:
                # Mark endpoint as occupied (clamp to int8 range)
                current = int(self.grid[gy, gx])
                if current >= 0:
                    self.grid[gy, gx] = min(100, current + 20)
                else:
                    self.grid[gy, gx] = 100

                # Simple ray tracing: mark cells between robot and obstacle as free
                dx = abs(gx - robot_gx)
                dy = abs(gy - robot_gy)
                steps = max(dx, dy)
                if steps > 0:
                    x_step = (gx - robot_gx) / steps
                    y_step = (gy - robot_gy) / steps
                    for i in range(int(steps)):
                        cx = int(robot_gx + i * x_step)
                        cy = int(robot_gy + i * y_step)
                        if 0 <= cx < self.map_width and 0 <= cy < self.map_height:
                            curr = int(self.grid[cy, cx])
                            if curr < 50:  # Don't clear if strongly occupied
                                self.grid[cy, cx] = max(0, curr - 5) if curr >= 0 else 0

    @staticmethod
    def downsample_grid(grid: np.ndarray, factor: int) -> np.ndarray:
        """Aggregate an occupancy grid into coarse blocks of `factor` x `factor`.

        Block priority is occupied (100) > free (0) > unknown (-1): an obstacle
        anywhere in a block marks the whole block occupied (conservative for a
        minimap). Since occupied > free > unknown numerically, a block-max does
        exactly this. Reusable for any occupancy grid (e.g. slam_toolbox output).
        """
        if factor <= 1:
            return grid
        h, w = grid.shape
        # Crop to a whole multiple of `factor` so the reshape is exact.
        h2, w2 = (h // factor) * factor, (w // factor) * factor
        if h2 == 0 or w2 == 0:
            return grid
        cropped = grid[:h2, :w2]
        blocks = cropped.reshape(h2 // factor, factor, w2 // factor, factor)
        return blocks.max(axis=(1, 3))

    def _get_map_update(self) -> dict:
        """Generate map update message for browsers (downsampled / lower-res)."""
        out_grid = self.downsample_grid(self.grid, self.downsample)
        out_h, out_w = out_grid.shape
        out_resolution = self.resolution * self.downsample

        # Convert grid to uint8: -1 -> 0 (unknown), 0 -> 1 (free), 100 -> 101 (occupied)
        # Clamp values to valid range before converting
        grid_clamped = np.clip(out_grid.flatten(), -1, 100)
        grid_uint8 = (grid_clamped + 1).astype(np.uint8)
        map_b64 = base64.b64encode(grid_uint8.tobytes()).decode('ascii')

        return {
            "type": "map_update",
            "width": out_w,
            "height": out_h,
            "resolution": out_resolution,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "robot_x": self.pose[0],
            "robot_y": self.pose[1],
            "robot_theta": self.pose[2],
            "data": map_b64,
        }


class RobotAudioBroadcaster:
    """Consumes audio from Hop1 source track and broadcasts to multiple Hop2 relay tracks.

    This bypasses MediaRelay which has known issues with audio tracks.
    """

    def __init__(self, source_track: MediaStreamTrack, robot_id: str) -> None:
        self.source_track = source_track
        self.robot_id = robot_id
        self._subscribers: list[asyncio.Queue] = []
        self._running = False
        self._task: asyncio.Task | None = None
        self._frame_count = 0
        logger.info("RobotAudioBroadcaster created for %s", robot_id)

    def start(self) -> None:
        """Start the consumer task."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._consume_loop())
            logger.info("RobotAudioBroadcaster started for %s", self.robot_id)

    def stop(self) -> None:
        """Stop the consumer task."""
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        # Signal all subscribers to stop
        for q in self._subscribers:
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        logger.info("RobotAudioBroadcaster stopped for %s", self.robot_id)

    def subscribe(self) -> asyncio.Queue:
        """Create a new subscriber queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._subscribers.append(q)
        logger.info("RobotAudioBroadcaster: new subscriber for %s (total=%d)",
                    self.robot_id, len(self._subscribers))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Remove a subscriber queue."""
        if q in self._subscribers:
            self._subscribers.remove(q)
            logger.info("RobotAudioBroadcaster: removed subscriber for %s (total=%d)",
                        self.robot_id, len(self._subscribers))

    async def _consume_loop(self) -> None:
        """Continuously read from source track and broadcast to subscribers."""
        logger.info("RobotAudioBroadcaster: starting consume loop for %s, track state=%s",
                    self.robot_id, getattr(self.source_track, 'readyState', 'unknown'))
        try:
            while self._running:
                # Check track state
                state = getattr(self.source_track, 'readyState', 'unknown')
                if state != 'live':
                    logger.warning("RobotAudioBroadcaster: track not live for %s (state=%s), waiting...",
                                   self.robot_id, state)
                    await asyncio.sleep(0.1)
                    continue
                try:
                    # Use timeout to detect if recv() is blocking forever
                    try:
                        frame = await asyncio.wait_for(self.source_track.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        logger.warning("RobotAudioBroadcaster: recv() timed out for %s (no frames in 5s), track state=%s",
                                       self.robot_id, getattr(self.source_track, 'readyState', 'unknown'))
                        continue
                    self._frame_count += 1

                    if self._frame_count <= 3 or self._frame_count % 100 == 0:
                        logger.info("RobotAudioBroadcaster: frame %d for %s, subscribers=%d",
                                    self._frame_count, self.robot_id, len(self._subscribers))

                    # Broadcast to all subscribers
                    for q in self._subscribers:
                        try:
                            q.put_nowait(frame)
                        except asyncio.QueueFull:
                            # Drop oldest frame and add new one
                            try:
                                q.get_nowait()
                                q.put_nowait(frame)
                            except (asyncio.QueueEmpty, asyncio.QueueFull):
                                pass
                except Exception as e:
                    if self._running:
                        import traceback
                        logger.error("RobotAudioBroadcaster: error for %s: %s (type=%s)",
                                     self.robot_id, e, type(e).__name__)
                        logger.error("RobotAudioBroadcaster traceback: %s", traceback.format_exc())
                    break
        finally:
            logger.info("RobotAudioBroadcaster: consume loop ended for %s", self.robot_id)


class RobotAudioRelayTrack(AudioStreamTrack):
    """Relay track that receives audio from a broadcaster queue and sends to browser."""

    kind = "audio"

    def __init__(self, queue: asyncio.Queue, robot_id: str) -> None:
        super().__init__()
        self._queue = queue
        self.robot_id = robot_id
        self._frame_count = 0
        self._pts = 0
        logger.info("RobotAudioRelayTrack created for %s", robot_id)

    async def recv(self) -> AudioFrame:
        """Get next frame from the queue."""
        frame = await self._queue.get()

        if frame is None:
            raise Exception("Audio stream ended")

        self._frame_count += 1

        # Update pts for this consumer's timeline
        frame.pts = self._pts
        self._pts += frame.samples

        if self._frame_count <= 3 or self._frame_count % 100 == 0:
            logger.info("RobotAudioRelayTrack: frame %d for %s", self._frame_count, self.robot_id)

        return frame


class Hop1AudioTrack(AudioStreamTrack):
    """Wraps the incoming audio track from Hop1 to log RMS and forward frames.

    This sits between the raw WebRTC track and consumers (MediaRelay or direct).
    Used to verify audio is actually arriving at the API server from ros-bridge.
    """

    kind = "audio"

    def __init__(self, source_track: MediaStreamTrack, robot_id: str) -> None:
        super().__init__()
        self.source_track = source_track
        self.robot_id = robot_id
        self._frame_count = 0
        logger.info("Hop1AudioTrack created for %s (wrapping incoming Hop1 audio)", robot_id)

    async def recv(self) -> AudioFrame:
        """Get frame from source, extract mono from stereo to fix Opus duplication."""
        frame = await self.source_track.recv()
        self._frame_count += 1

        # Convert to numpy
        arr = frame.to_ndarray()

        # Log format for debugging
        if self._frame_count <= 5 or self._frame_count % 100 == 0:
            try:
                rms = np.sqrt(np.mean(arr.astype(np.float32)**2))
                logger.info("Hop1AudioTrack: frame %d for %s - shape=%s, rms=%.1f, samples=%d, rate=%d",
                            self._frame_count, self.robot_id, arr.shape, rms, frame.samples, frame.sample_rate)
            except Exception as e:
                logger.warning("Hop1AudioTrack: couldn't compute RMS for %s: %s", self.robot_id, e)

        # Extract mono from stereo to undo Opus duplication
        # ros-bridge sends interleaved stereo (L,R,L,R), extract left channel
        samples = arr.flatten()
        if len(samples) > frame.samples:
            # Interleaved stereo - extract left channel
            samples = samples[::2]

        # Create mono frame for downstream
        mono_frame = AudioFrame.from_ndarray(
            samples.reshape(1, -1).astype(np.int16), format="s16", layout="mono"
        )
        mono_frame.sample_rate = frame.sample_rate
        mono_frame.pts = frame.pts

        return mono_frame


class AudioLoggingTrack(AudioStreamTrack):
    """Wrapper that logs RMS of audio frames from MediaRelay for debugging."""

    kind = "audio"

    def __init__(self, source_track: MediaStreamTrack, robot_id: str) -> None:
        super().__init__()
        self.source_track = source_track
        self.robot_id = robot_id
        self._frame_count = 0
        logger.info("AudioLoggingTrack created for %s (wrapping MediaRelay output)", robot_id)

    async def recv(self) -> AudioFrame:
        """Forward frame from source and log RMS."""
        if self._frame_count == 0:
            logger.info("AudioLoggingTrack: recv() called first time for %s", self.robot_id)
        frame = await self.source_track.recv()
        if self._frame_count == 0:
            logger.info("AudioLoggingTrack: got first frame for %s", self.robot_id)
        self._frame_count += 1

        # Log RMS for first few frames and every 100th
        if self._frame_count <= 5 or self._frame_count % 100 == 0:
            try:
                arr = frame.to_ndarray()
                rms = np.sqrt(np.mean(arr.astype(np.float32)**2))
                logger.info("AudioLoggingTrack: frame %d for %s - rms=%.1f, samples=%d, rate=%d",
                            self._frame_count, self.robot_id, rms, frame.samples, frame.sample_rate)
            except Exception as e:
                logger.warning("AudioLoggingTrack: couldn't compute RMS for %s: %s", self.robot_id, e)

        return frame


class BrowserAudioRelayTrack(AudioStreamTrack):
    """Paced 48 kHz robot speaker mix, with a bounded jitter buffer per rider."""

    SAMPLES_PER_FRAME = 960

    def __init__(self, robot_id: str) -> None:
        super().__init__()
        self.robot_id = robot_id
        self._queues: dict[str, deque] = {}
        self._resamplers: dict[str, AudioResampler] = {}
        self._pts = 0
        self._deadline = 0.0
        self._push_count = 0

    def remove_source(self, user_key: str) -> None:
        self._queues.pop(user_key, None)
        self._resamplers.pop(user_key, None)

    def push_frame(self, user_key: str, frame: AudioFrame) -> None:
        if user_key not in self._queues:
            self._queues[user_key] = deque(maxlen=4)
            self._resamplers[user_key] = AudioResampler(
                format="s16", layout="mono", rate=48000, frame_size=self.SAMPLES_PER_FRAME
            )
        for chunk in self._resamplers[user_key].resample(frame):
            self._queues[user_key].append(chunk.to_ndarray()[0])
        self._push_count += 1

    async def recv(self) -> AudioFrame:
        loop = asyncio.get_running_loop()
        period = self.SAMPLES_PER_FRAME / 48000
        self._deadline = max(self._deadline + period, loop.time())
        await asyncio.sleep(max(0, self._deadline - loop.time()))
        chunks = [queue.popleft() for queue in self._queues.values() if queue]
        mixed = np.mean(chunks, axis=0).astype(np.int16) if chunks else np.zeros(self.SAMPLES_PER_FRAME, dtype=np.int16)
        frame = AudioFrame.from_ndarray(mixed.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = 48000
        frame.time_base = Fraction(1, 48000)
        frame.pts = self._pts
        self._pts += self.SAMPLES_PER_FRAME
        return frame

    def stop(self) -> None:
        self._queues.clear()
        self._resamplers.clear()
        super().stop()


class GroupAudioMixer:
    """Mixes audio from multiple users for group calling.

    Each user's audio frames are stored in a per-user buffer.
    When mixed audio is requested, all users' recent frames are combined.
    """

    SAMPLES_PER_FRAME = 960  # 20ms at 48kHz
    MAX_BUFFER_FRAMES = 5   # Keep last 100ms of audio per user

    def __init__(self, robot_id: str) -> None:
        self.robot_id = robot_id
        # user_key -> list of recent audio frames (as numpy arrays)
        self._user_buffers: Dict[str, list[np.ndarray]] = defaultdict(list)
        self._lock = asyncio.Lock()
        self._push_count = 0
        logger.info("GroupAudioMixer created for %s", robot_id)

    def push_frame(self, user_key: str, frame: AudioFrame) -> None:
        """Push an audio frame from a user to the mixer."""
        try:
            arr = frame.to_ndarray()
            # Convert to mono if needed
            # aiortc AudioFrame.to_ndarray() can return different formats:
            # - (2, N): planar stereo - 2 channels, N samples each
            # - (1, N): mono - 1 channel, N samples
            # - (1, N*2): interleaved stereo - 1 row with L,R,L,R,... samples
            # - (N,): 1D mono array
            if len(arr.shape) == 1:
                # Already 1D mono audio
                samples = arr.astype(np.int16)
            elif arr.shape[0] == 2:
                # Planar stereo (2, N): take left channel
                samples = arr[0].astype(np.int16)
            elif arr.shape[0] == 1 and arr.shape[1] > frame.samples:
                # Interleaved stereo (1, N*2): extract left channel (every other sample)
                samples = arr.flatten()[::2].astype(np.int16)
            else:
                # Mono (1, N) or unknown - flatten
                samples = arr.flatten().astype(np.int16)

            # Store in user's buffer
            self._user_buffers[user_key].append(samples)
            # Keep only recent frames
            while len(self._user_buffers[user_key]) > self.MAX_BUFFER_FRAMES:
                self._user_buffers[user_key].pop(0)

            self._push_count += 1
            if self._push_count % 100 == 1:
                # Log RMS of pushed audio to debug silent audio issues
                rms = np.sqrt(np.mean(samples.astype(np.float32)**2))
                logger.info("GroupAudioMixer %s: push %d from %s, active_users=%d, rms=%.1f, samples=%d, buffer_sizes=%s",
                           self.robot_id, self._push_count, user_key, len(self._user_buffers),
                           rms, len(samples), {k: len(v) for k, v in self._user_buffers.items()})
        except Exception as e:
            logger.warning("GroupAudioMixer push error for %s: %s", self.robot_id, e)

    def get_mixed_frame(self, exclude_user: str = None) -> np.ndarray:
        """Get mixed audio from all users, optionally excluding one user.

        Returns a mono int16 numpy array of SAMPLES_PER_FRAME samples.
        """
        mixed = np.zeros(self.SAMPLES_PER_FRAME, dtype=np.float32)
        contributing_users = 0

        for user_key, frames in self._user_buffers.items():
            if exclude_user and user_key == exclude_user:
                continue
            if not frames:
                continue
            # Use the most recent frame from this user
            frame_data = frames[-1]
            # Pad or truncate to SAMPLES_PER_FRAME
            if len(frame_data) >= self.SAMPLES_PER_FRAME:
                mixed += frame_data[:self.SAMPLES_PER_FRAME].astype(np.float32)
            else:
                mixed[:len(frame_data)] += frame_data.astype(np.float32)
            contributing_users += 1

        # Normalize if multiple users to avoid clipping
        if contributing_users > 1:
            mixed = mixed / contributing_users

        # Clip to int16 range and convert
        mixed = np.clip(mixed, -32768, 32767).astype(np.int16)
        return mixed

    def remove_user(self, user_key: str) -> None:
        """Remove a user's audio buffer when they disconnect."""
        self._user_buffers.pop(user_key, None)
        logger.info("GroupAudioMixer %s: removed user %s, remaining=%d",
                   self.robot_id, user_key, len(self._user_buffers))

    def has_audio(self, exclude_user: str = None) -> bool:
        """Check if there's any audio to mix (excluding a specific user)."""
        for user_key, frames in self._user_buffers.items():
            if exclude_user and user_key == exclude_user:
                continue
            if frames:
                return True
        return False


class UserAudioBroadcaster:
    """Broadcasts a single user's audio to multiple subscriber queues.

    Each user who sends audio (to_group=True) has their own broadcaster.
    Other users subscribe to receive that user's audio as a separate track.
    """

    def __init__(self, user_key: str, robot_id: str) -> None:
        self.user_key = user_key
        self.robot_id = robot_id
        self._subscribers: list[asyncio.Queue] = []
        self._frame_count = 0
        logger.info("UserAudioBroadcaster created for %s on %s", user_key, robot_id)

    def push_frame(self, frame: AudioFrame) -> None:
        """Push a frame to all subscribers."""
        self._frame_count += 1
        if self._frame_count % 100 == 1:  # More frequent logging for debugging
            logger.info("UserAudioBroadcaster %s: frame %d, subscribers=%d",
                       self.user_key, self._frame_count, len(self._subscribers))

        for q in self._subscribers:
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                # Drop oldest frame and add new one
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    def subscribe(self) -> asyncio.Queue:
        """Create a new subscriber queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._subscribers.append(q)
        logger.info("UserAudioBroadcaster %s: new subscriber (total=%d)",
                    self.user_key, len(self._subscribers))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Remove a subscriber queue."""
        if q in self._subscribers:
            self._subscribers.remove(q)
            logger.info("UserAudioBroadcaster %s: removed subscriber (total=%d)",
                        self.user_key, len(self._subscribers))

    def stop(self) -> None:
        """Signal all subscribers to stop."""
        for q in self._subscribers:
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
        logger.info("UserAudioBroadcaster %s: stopped", self.user_key)


class GroupAudioSlotTrack(AudioStreamTrack):
    """Audio slot track that can be connected to different broadcasters dynamically.

    Created during initial connection to ensure aiortc starts consuming it.
    Queue can be swapped later when users connect.
    """

    kind = "audio"

    def __init__(self, slot_index: int, target_user_key: str) -> None:
        super().__init__()
        self.slot_index = slot_index
        self.target_user_key = target_user_key
        self._queue: Optional[asyncio.Queue] = None
        self._source_user_key: Optional[str] = None
        self._frame_count = 0
        self._pts = 0
        self._recv_calls = 0
        self._silence_count = 0
        logger.info("GroupAudioSlotTrack slot %d created for %s", slot_index, target_user_key)

    def connect_broadcaster(self, queue: asyncio.Queue, source_user_key: str) -> None:
        """Connect this slot to a broadcaster's queue."""
        self._queue = queue
        self._source_user_key = source_user_key
        logger.info("GroupAudioSlotTrack slot %d connected: %s -> %s",
                   self.slot_index, source_user_key, self.target_user_key)

    def disconnect(self) -> None:
        """Disconnect from current broadcaster."""
        if self._source_user_key:
            logger.info("GroupAudioSlotTrack slot %d disconnected from %s",
                       self.slot_index, self._source_user_key)
        self._queue = None
        self._source_user_key = None

    async def recv(self) -> AudioFrame:
        """Get next frame from connected queue, or return silence."""
        self._recv_calls += 1

        if self._recv_calls <= 5 or self._recv_calls % 500 == 0:
            logger.info("GroupAudioSlotTrack slot %d (%s->%s): recv() call %d, connected=%s",
                       self.slot_index, self._source_user_key or "none", self.target_user_key,
                       self._recv_calls, self._queue is not None)

        if self._queue is not None:
            try:
                frame = await asyncio.wait_for(self._queue.get(), timeout=0.02)
                if frame is not None:
                    self._frame_count += 1
                    frame.pts = self._pts
                    self._pts += frame.samples
                    if self._frame_count % 100 == 1:
                        logger.info("GroupAudioSlotTrack slot %d: frame %d from %s",
                                   self.slot_index, self._frame_count, self._source_user_key)
                    return frame
            except asyncio.TimeoutError:
                pass

        # Return silence
        self._silence_count += 1
        frame = AudioFrame.from_ndarray(
            np.zeros((1, 1920), dtype=np.int16), format="s16", layout="stereo"
        )
        frame.sample_rate = 48000
        frame.pts = self._pts
        self._pts += 960
        return frame


class UserAudioRelayTrack(AudioStreamTrack):
    """Relay track that receives audio from a UserAudioBroadcaster queue."""

    kind = "audio"

    def __init__(self, queue: asyncio.Queue, source_user_key: str, target_user_key: str) -> None:
        super().__init__()
        self._queue = queue
        self.source_user_key = source_user_key
        self.target_user_key = target_user_key
        self._frame_count = 0
        self._pts = 0
        self._silence_frame = None
        self._recv_calls = 0
        self._silence_count = 0
        logger.info("UserAudioRelayTrack created: %s -> %s (queue=%s)",
                    source_user_key, target_user_key, id(queue))

    async def recv(self) -> AudioFrame:
        """Get next frame from the queue, or return silence if queue is empty."""
        self._recv_calls += 1

        # Log first few recv calls to confirm aiortc is calling us
        if self._recv_calls <= 5 or self._recv_calls % 500 == 0:
            logger.info("UserAudioRelayTrack %s->%s: recv() call %d, queue_size=%d",
                       self.source_user_key, self.target_user_key,
                       self._recv_calls, self._queue.qsize())

        try:
            # Non-blocking get with timeout to avoid blocking forever
            frame = await asyncio.wait_for(self._queue.get(), timeout=0.05)

            if frame is None:
                raise Exception("Audio stream ended")

            self._frame_count += 1

            # Update pts for this consumer's timeline
            frame.pts = self._pts
            self._pts += frame.samples

            if self._frame_count % 100 == 1:  # More frequent logging for debugging
                logger.info("UserAudioRelayTrack %s->%s: received frame %d",
                           self.source_user_key, self.target_user_key, self._frame_count)

            return frame
        except asyncio.TimeoutError:
            # No frame available, return silence
            self._silence_count += 1
            if self._silence_count <= 5 or self._silence_count % 500 == 0:
                logger.info("UserAudioRelayTrack %s->%s: silence %d (no frames in queue)",
                           self.source_user_key, self.target_user_key, self._silence_count)

            if self._silence_frame is None:
                # Create a silence frame (960 samples of stereo silence at 48kHz)
                silence = np.zeros((1, 1920), dtype=np.int16)
                self._silence_frame = AudioFrame.from_ndarray(silence, format="s16", layout="stereo")
                self._silence_frame.sample_rate = 48000

            frame = AudioFrame.from_ndarray(
                np.zeros((1, 1920), dtype=np.int16), format="s16", layout="stereo"
            )
            frame.sample_rate = 48000
            frame.pts = self._pts
            self._pts += 960
            return frame


# Per-user audio broadcasters (key: user_pc_key like "rosmaster1:user@email.com:client_id")
user_audio_broadcasters: Dict[str, UserAudioBroadcaster] = {}

# Per-user audio slot tracks (key: user_pc_key, value: list of GroupAudioSlotTrack)
# These are created during initial connection and can be connected to broadcasters later
user_audio_slots: Dict[str, list] = {}

NUM_GROUP_AUDIO_SLOTS = 4  # Number of audio slots per user (for hearing up to 4 other users)


def get_or_create_user_broadcaster(user_key: str, robot_id: str) -> UserAudioBroadcaster:
    """Get or create a UserAudioBroadcaster for a user."""
    if user_key not in user_audio_broadcasters:
        user_audio_broadcasters[user_key] = UserAudioBroadcaster(user_key, robot_id)
    return user_audio_broadcasters[user_key]


def get_other_user_broadcasters(robot_id: str, exclude_user_key: str) -> list[UserAudioBroadcaster]:
    """Get all user broadcasters for a robot, excluding a specific user."""
    result = []
    for key, broadcaster in user_audio_broadcasters.items():
        if broadcaster.robot_id == robot_id and key != exclude_user_key:
            result.append(broadcaster)
    return result


# Pending audio tracks to add during browser-initiated renegotiation
# Key: user_pc_key, Value: list of UserAudioBroadcaster
pending_audio_tracks: Dict[str, list] = {}


def queue_track_for_user(target_user_key: str, broadcaster: UserAudioBroadcaster) -> None:
    """Queue a new audio track to be added to a user's PC during browser-initiated renegotiation."""
    if target_user_key not in pending_audio_tracks:
        pending_audio_tracks[target_user_key] = []
    pending_audio_tracks[target_user_key].append(broadcaster)
    logger.info("Queued audio track %s for user %s (total pending: %d)",
               broadcaster.user_key, target_user_key, len(pending_audio_tracks[target_user_key]))


def notify_browser_to_reconnect(target_user_key: str) -> bool:
    """Tell browser to reconnect to get new audio tracks (simpler than renegotiation)."""
    control_channel = user_control_channels.get(target_user_key)
    if not control_channel or control_channel.readyState != "open":
        logger.warning("Cannot notify %s to reconnect: control channel not open", target_user_key)
        return False

    msg = json.dumps({"type": "reconnect_needed", "reason": "new_audio_tracks"})
    control_channel.send(msg)
    logger.info("Notified %s to reconnect for new audio tracks", target_user_key)
    return True


def request_browser_renegotiation(target_user_key: str) -> bool:
    """Ask browser to send a new offer for renegotiation (browser-initiated).

    This avoids ICE role conflicts by keeping the browser as the offerer.
    The server will add pending tracks when processing the browser's offer.
    """
    import time

    # Rate limit: don't send requests too frequently to the same user
    now = time.time()
    last_request = last_renegotiation_request.get(target_user_key, 0)
    if now - last_request < RENEGOTIATION_COOLDOWN:
        logger.info("Skipping renegotiation request to %s: cooldown (%.1fs remaining)",
                   target_user_key, RENEGOTIATION_COOLDOWN - (now - last_request))
        return True  # Return True to stop retries - track is queued, will be added later

    # Check control channel is ready
    control_channel = user_control_channels.get(target_user_key)
    if not control_channel or control_channel.readyState != "open":
        logger.warning("Cannot request renegotiation from %s: control channel not open", target_user_key)
        return False

    # Check target user's PC is connected and in stable signaling state
    target_pc = browser_user_pcs.get(target_user_key)
    if not target_pc:
        logger.warning("Cannot request renegotiation from %s: no PC", target_user_key)
        return False
    if target_pc.connectionState != "connected":
        logger.warning("Cannot request renegotiation from %s: PC not connected (state=%s)",
                      target_user_key, target_pc.connectionState)
        return False
    if target_pc.signalingState != "stable":
        logger.warning("Cannot request renegotiation from %s: signaling not stable (state=%s)",
                      target_user_key, target_pc.signalingState)
        return False

    # Update last request time
    last_renegotiation_request[target_user_key] = now

    # Tell browser how many new transceivers to create
    pending_count = len(pending_relayed_audio.get(target_user_key, []))
    msg = json.dumps({
        "type": "renegotiate_request",
        "reason": "new_audio_tracks",
        "new_track_count": pending_count
    })
    control_channel.send(msg)
    logger.info("Requested renegotiation from %s for %d new audio tracks", target_user_key, pending_count)
    return True


def add_pending_tracks_to_pc(user_pc_key: str, pc: RTCPeerConnection) -> int:
    """Add any pending audio tracks to a PC. Called when browser sends renegotiation offer."""
    broadcasters = pending_audio_tracks.pop(user_pc_key, [])
    if broadcasters:
        logger.info("Processing %d pending tracks for %s", len(broadcasters), user_pc_key)

    # Find available audio transceivers (recvonly without sender track = browser wants to receive)
    available_transceivers = []
    for trans in pc.getTransceivers():
        if trans.kind == "audio" and trans.sender.track is None:
            available_transceivers.append(trans)
    logger.info("Found %d available audio transceivers for %s", len(available_transceivers), user_pc_key)

    added = 0
    for broadcaster in broadcasters:
        try:
            queue = broadcaster.subscribe()
            relay_track = UserAudioRelayTrack(queue, broadcaster.user_key, user_pc_key)

            if available_transceivers:
                # Bind to existing transceiver
                trans = available_transceivers.pop(0)
                trans.sender.replaceTrack(relay_track)
                # Change direction to sendonly so we send to browser
                trans.direction = "sendonly"
                logger.info("Bound pending track %s -> %s to transceiver (broadcaster has %d subscribers, track_id=%s)",
                           broadcaster.user_key, user_pc_key,
                           len(broadcaster._subscribers), relay_track.id)
            else:
                # Fallback: add new track (creates new transceiver)
                pc.addTrack(relay_track)
                logger.info("Added pending track %s -> %s (new transceiver, broadcaster has %d subscribers, track_id=%s)",
                           broadcaster.user_key, user_pc_key,
                           len(broadcaster._subscribers), relay_track.id)
            added += 1
        except Exception as e:
            logger.error("Failed to add pending track %s -> %s: %s",
                        broadcaster.user_key, user_pc_key, e)
    return added


def add_pending_tracks_to_pc_simple(user_pc_key: str, pc: RTCPeerConnection) -> int:
    """Add pending audio tracks using simple addTrack (before setRemoteDescription)."""
    broadcasters = pending_audio_tracks.pop(user_pc_key, [])
    if broadcasters:
        logger.info("Processing %d pending tracks (simple) for %s", len(broadcasters), user_pc_key)

    added = 0
    for broadcaster in broadcasters:
        try:
            queue = broadcaster.subscribe()
            relay_track = UserAudioRelayTrack(queue, broadcaster.user_key, user_pc_key)
            pc.addTrack(relay_track)
            logger.info("Added pending track (simple) %s -> %s (broadcaster has %d subscribers, track_id=%s)",
                       broadcaster.user_key, user_pc_key,
                       len(broadcaster._subscribers), relay_track.id)
            added += 1
        except Exception as e:
            logger.error("Failed to add pending track %s -> %s: %s",
                        broadcaster.user_key, user_pc_key, e)
    return added


async def queue_new_user_audio_for_existing_users(robot_id: str, new_user_key: str) -> None:
    """Connect new user's audio broadcaster to existing users' audio slots."""
    new_broadcaster = user_audio_broadcasters.get(new_user_key)
    if not new_broadcaster:
        logger.warning("No broadcaster for new user %s", new_user_key)
        return

    # Find all other users connected to this robot
    other_users = [
        key for key in browser_user_pcs.keys()
        if key.startswith(f"{robot_id}:") and key != new_user_key
    ]

    # Connect new user's broadcaster to existing users' available audio slots
    connected_count = 0
    for user_key in other_users:
        slots = user_audio_slots.get(user_key, [])
        # Find an empty slot
        for slot in slots:
            if slot._queue is None:
                # Subscribe to the new broadcaster and connect to this slot
                queue = new_broadcaster.subscribe()
                slot.connect_broadcaster(queue, new_user_key)
                connected_count += 1
                break  # Only need one slot per user
        else:
            logger.warning("No available audio slots for user %s to hear %s", user_key, new_user_key)

    if connected_count > 0:
        logger.info("Connected %s's audio to %d existing users' slots", new_user_key, connected_count)
    else:
        logger.info("No existing users to connect %s's audio to", new_user_key)


async def request_renegotiation_with_retry(user_key: str, max_retries: int = 5) -> None:
    """Request browser renegotiation with retry logic."""
    for attempt in range(max_retries):
        if request_browser_renegotiation(user_key):
            return  # Success
        # Wait before retry, with exponential backoff
        delay = 0.5 * (2 ** attempt)  # 0.5s, 1s, 2s, 4s, 8s
        logger.info("Renegotiation request to %s failed (attempt %d/%d), retrying in %.1fs",
                   user_key, attempt + 1, max_retries, delay)
        await asyncio.sleep(delay)
        # Check if user is still connected
        if user_key not in browser_user_pcs:
            logger.info("User %s disconnected, cancelling renegotiation retry", user_key)
            return
    logger.warning("Failed to request renegotiation from %s after %d attempts", user_key, max_retries)


async def add_existing_users_audio_to_new_user(robot_id: str, new_user_key: str) -> None:
    """No longer needed - existing users' audio is now added during initial connection."""
    # Existing users' audio tracks are added during initial connection (pc.addTrack)
    # This function is kept for compatibility but does nothing
    logger.info("Existing users' audio already added during initial connection for %s", new_user_key)


# Track relayed user audio subscriptions per connection: {target_user_key: {source_user_key: relayed_track}}
user_audio_relays: Dict[str, Dict[str, MediaStreamTrack]] = {}
# Track pending relayed audio tracks to add during renegotiation
pending_relayed_audio: Dict[str, list] = {}  # {target_user_key: [(source_user_key, relayed_track)]}


class GroupVoiceTrack(AudioStreamTrack):
    """Apply the rider's current group route at the last hop to each listener."""

    def __init__(self, source: MediaStreamTrack, user_key: str, listener_key: str) -> None:
        super().__init__()
        self._listener_key = listener_key
        self._mic = source
        self._user_key = user_key
        self._subscription = media_relay.subscribe(source, buffered=False)

    async def recv(self) -> AudioFrame:
        frame = await self._subscription.recv()
        listeners = user_audio_routing.get(self._user_key, {}).get("listeners", ())
        if (user_incoming_audio_tracks.get(self._user_key) is self._mic
                and ("group" in listeners or self._listener_key in listeners)):
            return frame
        silence = AudioFrame(format=frame.format.name, layout=frame.layout.name, samples=frame.samples)
        for plane in silence.planes:
            plane.update(bytes(plane.buffer_size))
        silence.sample_rate = frame.sample_rate
        silence.pts = frame.pts
        silence.time_base = frame.time_base
        return silence

    def stop(self) -> None:
        self._subscription.stop()
        super().stop()


async def relay_new_user_audio_to_existing_users(robot_id: str, new_user_key: str) -> None:
    """Relay new user's audio to existing users via MediaRelay + browser-initiated renegotiation.

    This is the proper approach using aiortc's MediaRelay:
    1. Get the actual incoming audio track from the new user
    2. Use media_relay.subscribe() to create relayed copies (aiortc properly consumes these)
    3. Add relayed tracks to existing users' PCs
    4. Request browser-initiated renegotiation from each existing user
    """
    # Get the new user's incoming audio track
    source_track = user_incoming_audio_tracks.get(new_user_key)
    if not source_track:
        logger.warning("No incoming audio track for new user %s", new_user_key)
        return

    # Find all other users connected to this robot
    other_users = [
        key for key in browser_user_pcs.keys()
        if key != new_user_key and key in user_audio_broadcasters
        and user_audio_broadcasters[key].robot_id == robot_id
    ]

    if not other_users:
        logger.info("No other users to relay %s's audio to", new_user_key)
        return

    logger.info("Relaying %s's audio to %d existing users via MediaRelay", new_user_key, len(other_users))

    for target_user_key in other_users:
        target_pc = browser_user_pcs.get(target_user_key)
        if not target_pc:
            logger.warning("No PC for target user %s", target_user_key)
            continue

        # Check if we already have a relay for this source->target pair
        if target_user_key not in user_audio_relays:
            user_audio_relays[target_user_key] = {}
        if new_user_key in user_audio_relays[target_user_key]:
            logger.info("Already have relay %s -> %s, skipping", new_user_key, target_user_key)
            continue

        try:
            # Create a relayed copy via MediaRelay (this is what makes aiortc properly consume the track)
            relayed_track = GroupVoiceTrack(source_track, new_user_key, target_user_key)
            user_audio_relays[target_user_key][new_user_key] = relayed_track
            logger.info("Created MediaRelay subscription: %s -> %s (track_id=%s)",
                       new_user_key, target_user_key, relayed_track.id)

            # Queue this track to be added during renegotiation
            if target_user_key not in pending_relayed_audio:
                pending_relayed_audio[target_user_key] = []
            pending_relayed_audio[target_user_key].append((new_user_key, relayed_track))

            # Request browser-initiated renegotiation
            asyncio.ensure_future(request_renegotiation_with_retry(target_user_key))

        except Exception as e:
            logger.error("Failed to create MediaRelay subscription %s -> %s: %s",
                        new_user_key, target_user_key, e)


def add_pending_relayed_audio_to_pc(user_pc_key: str, pc: RTCPeerConnection, offer_sdp: str) -> int:
    """Add pending relayed audio tracks to a PC during renegotiation.

    Called AFTER setRemoteDescription when browser sends a renegotiation offer.
    Browser added recvonly transceivers - we find those with empty senders and
    use replaceTrack() to attach our audio tracks.
    """
    pending = pending_relayed_audio.pop(user_pc_key, [])
    if not pending:
        return 0

    logger.info("Adding %d pending relayed audio tracks for %s", len(pending), user_pc_key)

    # Find audio transceivers with empty senders (browser's recvonly transceivers)
    # After setRemoteDescription, these exist but have no track on the sender
    offered = {
        section.rtp.muxId: section.direction or "sendrecv"
        for section in SessionDescription.parse(offer_sdp).media
        if section.kind == "audio" and section.port
    }
    available_transceivers = []
    for trans in pc.getTransceivers():
        if trans.sender.track is None and offered.get(trans.mid) in ("recvonly", "sendrecv"):
            available_transceivers.append(trans)
            logger.info("Found available audio transceiver: direction=%s, mid=%s",
                       trans.direction, trans.mid)

    if len(available_transceivers) < len(pending):
        logger.warning("Not enough transceivers: have %d, need %d",
                      len(available_transceivers), len(pending))

    added = 0
    for i, (source_user_key, relayed_track) in enumerate(pending):
        if i >= len(available_transceivers):
            logger.warning("No transceiver available for track from %s", source_user_key)
            # Put it back for next renegotiation
            if user_pc_key not in pending_relayed_audio:
                pending_relayed_audio[user_pc_key] = []
            pending_relayed_audio[user_pc_key].append((source_user_key, relayed_track))
            continue

        trans = available_transceivers[i]
        try:
            # Use replaceTrack on the sender - this attaches our track to the
            # transceiver the browser created
            trans.sender.replaceTrack(relayed_track)
            # Set direction to sendonly so aiortc will actually send frames
            # Browser's recvonly means we (server) should send
            trans.direction = "sendrecv" if offered[trans.mid] == "sendrecv" else "sendonly"
            logger.info("Attached relayed audio track %s -> %s via replaceTrack (mid=%s, track_id=%s, dir=%s)",
                       source_user_key, user_pc_key, trans.mid, relayed_track.id, trans.direction)
            added += 1
        except Exception as e:
            logger.error("Failed to attach relayed audio track %s -> %s: %s",
                        source_user_key, user_pc_key, e)
    return added


class GroupAudioRelayTrack(AudioStreamTrack):
    """Relay track that provides mixed group audio to a specific user.

    Pulls mixed audio from GroupAudioMixer, excluding the receiving user's own audio.
    """

    kind = "audio"
    SAMPLES_PER_FRAME = 960

    def __init__(self, mixer: GroupAudioMixer, user_key: str, sample_rate: int = 48000) -> None:
        super().__init__()
        self.mixer = mixer
        self.user_key = user_key
        self.sample_rate = sample_rate
        self._pts = 0
        self._running = True
        self._recv_count = 0
        logger.info("GroupAudioRelayTrack created for user %s on robot %s",
                   user_key, mixer.robot_id)

    async def recv(self) -> AudioFrame:
        """Get the next mixed audio frame (excluding self)."""
        if not self._running:
            raise Exception("Track stopped")

        # Small delay to allow frames to accumulate
        await asyncio.sleep(0.02)  # 20ms

        self._recv_count += 1

        # Get mixed audio excluding our own
        mixed = self.mixer.get_mixed_frame(exclude_user=self.user_key)

        # Create stereo frame (duplicate mono to both channels)
        stereo = np.empty(len(mixed) * 2, dtype=np.int16)
        stereo[0::2] = mixed
        stereo[1::2] = mixed

        frame = AudioFrame.from_ndarray(stereo.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = self.sample_rate
        frame.time_base = Fraction(1, self.sample_rate)
        frame.pts = self._pts
        self._pts += self.SAMPLES_PER_FRAME

        if self._recv_count % 500 == 1:
            rms = np.sqrt(np.mean(mixed.astype(np.float32)**2))
            has_audio = self.mixer.has_audio(exclude_user=self.user_key)
            logger.info("GroupAudioRelayTrack recv %d for %s: rms=%.1f, has_other_audio=%s",
                       self._recv_count, self.user_key, rms, has_audio)

        return frame

    def stop(self) -> None:
        """Stop the relay track."""
        self._running = False
        super().stop()


class MixedAudioTrack(AudioStreamTrack):
    """Mixes robot audio with group audio (other users) into a single track.

    This allows sending both robot audio and group call audio to the browser
    without needing a second audio track (which breaks SDP negotiation).
    """

    kind = "audio"
    SAMPLES_PER_FRAME = 960

    def __init__(
        self,
        robot_track: MediaStreamTrack,
        mixer: GroupAudioMixer,
        user_key: str,
        sample_rate: int = 48000,
    ) -> None:
        super().__init__()
        self.robot_track = robot_track
        self.mixer = mixer
        self.user_key = user_key
        self.sample_rate = sample_rate
        self._pts = 0
        self._running = True
        self._recv_count = 0
        logger.info("MixedAudioTrack created for user %s on robot %s",
                   user_key, mixer.robot_id)

    async def recv(self) -> AudioFrame:
        """Get the next mixed audio frame (robot + group, excluding self)."""
        if not self._running:
            raise Exception("Track stopped")

        self._recv_count += 1

        # Get robot audio frame
        try:
            robot_frame = await self.robot_track.recv()
            robot_arr = robot_frame.to_ndarray()
            # Convert to mono if stereo
            if robot_arr.shape[0] > 1:
                # Planar stereo (2, N): take left channel
                robot_samples = robot_arr[0].astype(np.float32)
            else:
                # Mono or other format - flatten and truncate below
                robot_samples = robot_arr.flatten().astype(np.float32)
            # Ensure correct length
            if len(robot_samples) > self.SAMPLES_PER_FRAME:
                robot_samples = robot_samples[:self.SAMPLES_PER_FRAME]
            elif len(robot_samples) < self.SAMPLES_PER_FRAME:
                robot_samples = np.pad(robot_samples, (0, self.SAMPLES_PER_FRAME - len(robot_samples)))
        except Exception as e:
            # If robot track fails, use silence
            if self._recv_count % 500 == 1:
                logger.warning("MixedAudioTrack: robot track error: %s", e)
            robot_samples = np.zeros(self.SAMPLES_PER_FRAME, dtype=np.float32)

        # Get group audio (other users, excluding self)
        group_samples = self.mixer.get_mixed_frame(exclude_user=self.user_key).astype(np.float32)

        # Mix: average if both have audio, otherwise use whichever has audio
        robot_rms = np.sqrt(np.mean(robot_samples**2))
        group_rms = np.sqrt(np.mean(group_samples**2))

        if robot_rms > 100 and group_rms > 100:
            # Both have audio - mix them (average)
            mixed = (robot_samples + group_samples) / 2
        elif group_rms > 100:
            # Only group audio
            mixed = group_samples
        else:
            # Only robot audio (or silence)
            mixed = robot_samples

        # Clip and convert to int16
        mixed = np.clip(mixed, -32768, 32767).astype(np.int16)

        # Create stereo frame
        stereo = np.empty(len(mixed) * 2, dtype=np.int16)
        stereo[0::2] = mixed
        stereo[1::2] = mixed

        frame = AudioFrame.from_ndarray(stereo.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = self.sample_rate
        frame.pts = self._pts
        self._pts += self.SAMPLES_PER_FRAME

        if self._recv_count % 100 == 1:
            has_group = self.mixer.has_audio(exclude_user=self.user_key)
            active_users = list(self.mixer._user_buffers.keys())
            # Log RMS per user in buffer to debug silent audio
            user_rms = {}
            for uk, frames in self.mixer._user_buffers.items():
                if frames:
                    u_rms = np.sqrt(np.mean(frames[-1].astype(np.float32)**2))
                    user_rms[uk] = f"{u_rms:.1f}"
            logger.info("MixedAudioTrack recv %d for %s: robot_rms=%.1f, group_rms=%.1f, has_group=%s, active_users=%s, user_rms=%s, exclude=%s",
                       self._recv_count, self.user_key, robot_rms, group_rms, has_group, active_users, user_rms, self.user_key)

        return frame

    def stop(self) -> None:
        """Stop the mixed track."""
        self._running = False
        super().stop()


# Group audio mixers per robot
group_audio_mixers: Dict[str, GroupAudioMixer] = {}


def get_or_create_group_mixer(robot_id: str) -> GroupAudioMixer:
    """Get or create a group audio mixer for a robot."""
    if robot_id not in group_audio_mixers:
        group_audio_mixers[robot_id] = GroupAudioMixer(robot_id)
    return group_audio_mixers[robot_id]


class ControlAggregator:
    """Aggregates control commands from multiple users and sends averaged commands.

    Each user's most recent command is stored. Periodically, all commands are
    averaged and sent to the robot. Opposing inputs cancel out.
    """

    SEND_INTERVAL = 0.05  # 20Hz - send averaged command every 50ms
    STALE_TIMEOUT = 0.2   # Commands older than 200ms are ignored

    def __init__(self, robot_id: str) -> None:
        self.robot_id = robot_id
        # user_key -> (timestamp, parsed command)
        self._user_commands: Dict[str, tuple[float, dict]] = {}
        self._running = False
        self._task: asyncio.Task | None = None
        self._send_count = 0
        self._remote_input_active = False
        self.driver_seat = RobotControls(robot_id, self.stop_driver)
        logger.info("ControlAggregator created for %s", robot_id)

    def start(self) -> None:
        """Start the aggregation loop."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._send_loop())
            logger.info("ControlAggregator started for %s", self.robot_id)

    def stop(self) -> None:
        """Stop the aggregation loop."""
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        logger.info("ControlAggregator stopped for %s", self.robot_id)

    def push_command(self, user_key: str, message: str) -> None:
        """Store a control command from a user.

        Joy commands are stored for averaging. Other commands (like camera_ptz)
        are forwarded immediately since they shouldn't be averaged.
        """
        try:
            cmd = json.loads(message)

            world = virtual_ns_world.get(self.robot_id)
            if world and cmd.get("type") in ("aim_point", "aim_hold", "aim_cancel"):
                player = world.players.get(self.robot_id)
                if player and cmd["type"] == "aim_point":
                    coords = cmd.get("point")
                    if cmd.get("map_id") == f"station-{world.lobby_id}" and isinstance(coords,list) and len(coords)==2 and all(type(v) in (int,float) and abs(v)<=100000 for v in coords):
                        if world.plan_to(self.robot_id,user_key,tuple(coords)):
                            player.target_lease=cmd.get("lease")
                        return
                    if world.aim_at_view(self.robot_id, user_key, cmd.get("u"), cmd.get("v")):
                        player.target_lease=cmd.get("lease")
                elif player and player.target and cmd["type"] == "aim_cancel" and player.target_writer == user_key:
                    player.target, player.route, player.navigation_status = None, (), "cancelled"
                elif player and cmd["type"]=="aim_hold" and cmd.get("lease")==player.target_lease and player.target_writer == user_key and player.target_until > _time.monotonic():
                    player.target_until = _time.monotonic() + 0.4
                return

            # Non-joy commands (camera_ptz, etc.) should be forwarded immediately
            if cmd.get("type") != "joy":
                channel = hop1_control_channels.get(self.robot_id)
                if channel and channel.readyState == "open":
                    channel.send(message)
                    logger.debug("ControlAggregator: forwarded %s command for %s",
                                cmd.get("type"), self.robot_id)

                world = virtual_ns_world.get(self.robot_id)
                if cmd.get("type") == "camera_ptz" and world is not None:
                    world.move_camera(self.robot_id, cmd.get("pan_delta", 0), cmd.get("tilt_delta", 0))

                # Broadcast camera_ptz to other users (for ghost joystick display)
                if cmd.get("type") == "camera_ptz":
                    broadcast_msg = json.dumps({
                        "type": "camera_control",
                        "pan_delta": cmd.get("pan_delta", 0),
                        "tilt_delta": cmd.get("tilt_delta", 0),
                        "user": user_key,
                    })
                    for browser_channel in hop2_control_channels.get(self.robot_id, []):
                        if browser_channel.readyState == "open":
                            try:
                                browser_channel.send(broadcast_msg)
                            except Exception as e:
                                logger.warning("Broadcast camera control error: %s", e)
                return

            # Store joy commands for averaging
            self._user_commands[user_key] = (_time.monotonic(), cmd)
        except json.JSONDecodeError:
            logger.warning("ControlAggregator: invalid JSON from %s", user_key)

    def push_sim_velocity(self, session, world, linear, angular):
        # Drop the input on simulator replacement, even during its watchdog interval.
        self._user_commands[session] = (_time.monotonic(), {
            "type": "joy", "axes": [0, linear / MOVE_SPEED, 0, angular / TURN_SPEED, 0, 0],
            "_sim_world": world})

    def stop_driver(self, session):
        self.remove_user(session)
        self.push_command(session, '{"type":"aim_cancel"}')
        self._remote_input_active = True
        self._send_averaged_command()

    def remove_user(self, user_key: str) -> None:
        """Remove a user's commands when they disconnect."""
        self._user_commands.pop(user_key, None)
        world = virtual_ns_world.get(self.robot_id)
        player = world.players.get(self.robot_id) if world else None
        if player and player.target and player.target_writer == user_key:
            player.target, player.route, player.navigation_status = None, (), "paused"
        logger.info("ControlAggregator %s: removed user %s", self.robot_id, user_key)

    async def _send_loop(self) -> None:
        """Periodically compute averaged command and send to robot."""
        while self._running:
            try:
                await asyncio.sleep(self.SEND_INTERVAL)
                self._send_averaged_command()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("ControlAggregator send loop error: %s", e)

    def _send_averaged_command(self) -> None:
        """Compute averaged command from all users and send to robot."""
        now = _time.monotonic()
        valid_commands = []

        # Collect non-stale commands
        for user_key, (timestamp, cmd) in list(self._user_commands.items()):
            if (now - timestamp > self.STALE_TIMEOUT or
                    ("_sim_world" in cmd and cmd["_sim_world"] is not virtual_ns_world.get(self.robot_id))):
                # Remove stale command
                self._user_commands.pop(user_key, None)
            elif cmd.get("type") == "joy":
                valid_commands.append(cmd)

        if not valid_commands and not self._remote_input_active:
            # Ensure server-side virtual world player stops when commands go stale
            world = virtual_ns_world.get(self.robot_id)
            if world is not None:
                world.set_command(self.robot_id, 0.0, 0.0)
            return  # No active commands

        # Average the axes
        num_users = len(valid_commands)
        averaged_axes = [0.0] * 6
        for cmd in valid_commands:
            axes = cmd.get("axes", [])
            for i in range(min(len(axes), 6)):
                averaged_axes[i] += axes[i]

        # Divide by number of users (averaging)
        if num_users:
            averaged_axes = [a / num_users for a in averaged_axes]

        # For buttons, use OR (any user pressing counts)
        merged_buttons = [0] * 12
        for cmd in valid_commands:
            buttons = cmd.get("buttons", [])
            for i in range(min(len(buttons), 12)):
                if buttons[i]:
                    merged_buttons[i] = 1

        # Create averaged command
        averaged_cmd = {
            "type": "joy",
            "axes": averaged_axes,
            "buttons": merged_buttons,
            "timestamp": int(_time.time() * 1000),
            "users": num_users,  # Include for debugging
        }

        # Drive server-side virtual world directly when active, otherwise relay over Hop 1
        world = virtual_ns_world.get(self.robot_id)
        if world is not None:
            world.set_command_from_joy(self.robot_id, averaged_axes)
        else:
            channel = hop1_control_channels.get(self.robot_id)
            if channel and channel.readyState == "open":
                try:
                    channel.send(json.dumps(averaged_cmd))
                    # Send one neutral update on loss of the final active input.
                    self._remote_input_active = any(averaged_axes) or any(merged_buttons)
                    self._send_count += 1
                    if self._send_count % 100 == 1:
                        logger.info("ControlAggregator %s: sent cmd #%d (users=%d, axes=%.2f,%.2f)",
                                   self.robot_id, self._send_count, num_users,
                                   averaged_axes[1], averaged_axes[3])
                except Exception as e:
                    logger.warning("ControlAggregator send error: %s", e)

        # Broadcast aggregated state to all browsers (for ghost joystick display)
        if num_users > 1:
            broadcast_msg = json.dumps({
                "type": "aggregated_control",
                "axes": averaged_axes,
                "users": num_users,
            })
            for browser_channel in hop2_control_channels.get(self.robot_id, []):
                try:
                    if browser_channel.readyState == "open":
                        browser_channel.send(broadcast_msg)
                except Exception:
                    pass


# Control aggregators per robot
control_aggregators: Dict[str, ControlAggregator] = {}


def get_or_create_control_aggregator(robot_id: str) -> ControlAggregator:
    """Get or create a control aggregator for a robot."""
    if robot_id not in control_aggregators:
        agg = ControlAggregator(robot_id)
        agg.start()
        control_aggregators[robot_id] = agg
    return control_aggregators[robot_id]


# STUN whitelist: maps IP -> expiry timestamp
stun_whitelist: Dict[str, float] = {}
STUN_WHITELIST_TTL = 3600  # 1 hour

# STUN protocol constants
_STUN_MAGIC_COOKIE = 0x2112A442
_STUN_BINDING_REQUEST = 0x0001
_STUN_BINDING_RESPONSE = 0x0101
_STUN_ATTR_XOR_MAPPED_ADDRESS = 0x0020
_STUN_HEADER_SIZE = 20


def allow_stun_ip(ip: str) -> None:
    """Add an IP to the STUN whitelist with TTL."""
    if ip and ip not in ("unknown", "127.0.0.1", "::1"):
        stun_whitelist[ip] = _time.time() + STUN_WHITELIST_TTL


def _get_client_ip(request: Request) -> str:
    """Extract real client IP, respecting X-Forwarded-For from reverse proxy."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        # First IP in the chain is the original client
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    if request.client:
        return request.client.host
    return ""


def _cleanup_stun_whitelist() -> None:
    now = _time.time()
    expired = [ip for ip, exp in stun_whitelist.items() if exp < now]
    for ip in expired:
        stun_whitelist.pop(ip, None)


class StunProtocol(asyncio.DatagramProtocol):
    """Minimal STUN server that only responds to whitelisted IPs."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        client_ip, client_port = addr[0], addr[1]

        # Check whitelist
        if client_ip not in stun_whitelist or stun_whitelist[client_ip] < _time.time():
            return  # silently drop

        # Validate STUN binding request
        if len(data) < _STUN_HEADER_SIZE:
            return
        msg_type, msg_len, magic = struct.unpack_from("!HHI", data, 0)
        if msg_type != _STUN_BINDING_REQUEST or magic != _STUN_MAGIC_COOKIE:
            return
        transaction_id = data[8:20]

        # Build XOR-MAPPED-ADDRESS attribute (IPv4)
        xor_port = client_port ^ (_STUN_MAGIC_COOKIE >> 16)
        ip_parts = [int(p) for p in client_ip.split(".")]
        ip_int = (ip_parts[0] << 24) | (ip_parts[1] << 16) | (ip_parts[2] << 8) | ip_parts[3]
        xor_ip = ip_int ^ _STUN_MAGIC_COOKIE
        attr_value = struct.pack("!xBHI", 0x01, xor_port, xor_ip)  # family=IPv4
        attr = struct.pack("!HH", _STUN_ATTR_XOR_MAPPED_ADDRESS, len(attr_value)) + attr_value

        # Build response
        resp_header = struct.pack("!HHI", _STUN_BINDING_RESPONSE, len(attr), _STUN_MAGIC_COOKIE)
        resp = resp_header + transaction_id + attr
        self.transport.sendto(resp, addr)


app = FastAPI(title="Robo1 API", version="0.1.0")
cors_allow_origins = [*settings.cors_allow_origins, "tauri://localhost", "https://tauri.localhost", "http://tauri.localhost"]
allow_credentials = True
if "*" in cors_allow_origins:
    # Wildcard origins are incompatible with credentialed requests per the CORS spec.
    allow_credentials = False
    cors_allow_origins = ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_allow_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=allow_credentials,
)


class TwistCommand(BaseModel):
    linear_x: float = 0.0
    linear_y: float = 0.0
    linear_z: float = 0.0
    angular_x: float = 0.0
    angular_y: float = 0.0
    angular_z: float = 0.0


class WebRTCOffer(BaseModel):
    device_id: str | None = Field(None,max_length=64)
    sdp: str
    type: str
    client_id: str | None = None  # Unique per browser/device, allows same user on multiple devices


class TelemetryPayload(BaseModel):
    linear_speed: float = 0.0
    angular_speed: float = 0.0
    timestamp: float | None = None


class PoseGraphPayload(BaseModel):
    """slam_toolbox serialized pose graph, base64-encoded, from the bridge."""
    posegraph_b64: str
    data_b64: str
    robot_namespace: str | None = None
    resolution: float | None = None


class UserOut(BaseModel):
    id: int
    email: IdentifierStr


class TokenResponse(BaseModel):
    access_token: str
    token_type: str
    user: UserOut


class RegisterRequest(BaseModel):
    email: Annotated[str, Field(min_length=3, description="Username (min 3 characters)")]
    password: Annotated[str, Field(min_length=6, max_length=72, description="Password (6-72 characters)")]

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        if len(v) < 3:
            raise ValueError("Username must be at least 3 characters")
        return v

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if len(v) < 6:
            raise ValueError("Password must be at least 6 characters")
        if len(v) > 72:
            # 72 is bcrypt's hard limit; anything longer is silently truncated.
            raise ValueError("Password must be at most 72 characters")
        return v


class LoginRequest(BaseModel):
    email: IdentifierStr
    password: constr(min_length=1, max_length=72)


class LobbyOnlineRequest(BaseModel):
    access_key: constr(min_length=1, max_length=255)


# Game styles that are server-simulated "virtual" lobbies (is_virtual=True).
# "remote" = robots/frames handled by an external machine (relay); not virtual.
SERVER_MAP = "server_raycast"


from urllib.parse import urlsplit
from app.driver_seat import DRIVE, RobotControls
from app.station_options import Website, save_website, role_state
from app.table_workflow import compatible as workflow_compatible
from app.models import StationWorkflow, RobotEquipment, StationOptions, StationBookingPage


class LobbyCreate(BaseModel):
    robot_preset: bool = False
    website: Optional[Website] = None
    name: Optional[constr(min_length=1, strip_whitespace=True)] = None
    description: Optional[str] = None
    is_public: bool = False
    game_style: str = "remote"
    allow_spawn_players: bool = True


class LobbyUpdate(BaseModel):
    website: Optional[Website] = None
    name: Optional[constr(min_length=1, strip_whitespace=True)] = None
    description: Optional[str] = None
    is_public: Optional[bool] = None
    game_style: Optional[str] = None
    allow_spawn_players: Optional[bool] = None


class BotCreate(BaseModel):
    lobby_id: int
    name: constr(min_length=1, strip_whitespace=True)
    ros_namespace: constr(min_length=1, strip_whitespace=True)
    description: Optional[str] = None
    # NOTE: volume is not writable over REST — it is the durable *confirmed*
    # speaker gain, written only when the bridge proves an applied value
    # (see capabilities.py). Set it via a goal on bot:<ns>/audio/gain.


class BotUpdate(BaseModel):
    name: Optional[constr(min_length=1, strip_whitespace=True)] = None
    ros_namespace: Optional[constr(min_length=1, strip_whitespace=True)] = None
    description: Optional[str] = None


AudienceRole = Literal["joiner", "viewer", "pilot"]
ALL_SERVICE_ROLES = ("joiner", "viewer", "pilot")


class LobbyMemberIn(BaseModel):
    email: IdentifierStr
    role: Literal["viewer", "pilot", "editor", "host"]


class LobbyServicePublishIn(BaseModel):
    audience: list[AudienceRole] = Field(default_factory=lambda: list(ALL_SERVICE_ROLES))
    service_id: Optional[str] = None
    service_type: constr(min_length=1, strip_whitespace=True)
    title: Optional[str] = ""
    description: Optional[str] = ""
    params: dict[str, Any] = Field(default_factory=dict)
    requires: Optional[list[str]] = None
    active: bool = True


class LobbyServiceUpdateIn(BaseModel):
    audience: Optional[list[AudienceRole]] = None
    service_type: Optional[constr(min_length=1, strip_whitespace=True)] = None
    title: Optional[str] = None
    description: Optional[str] = None
    params: Optional[dict[str, Any]] = None
    requires: Optional[list[str]] = None
    active: Optional[bool] = None


class LobbyOut(BaseModel):
    id: int
    name: str
    description: Optional[str]
    access_key: Optional[str]
    owner_email: IdentifierStr
    created_at: datetime
    is_public: bool
    is_virtual: bool
    game_style: str
    game_listeners: list[str]
    robot_preset: bool = False
    can_host: bool = False
    car_access: Optional[dict] = None
    is_deleted: bool
    is_owner: bool
    bot_count: int
    bot_namespaces: list[str]  # List of ros_namespace for status updates
    ros_connected: bool  # True if any bot in lobby has active ROS bridge connection
    published_capabilities: list[dict[str, Any]] = []
    matching_capabilities: list[dict[str, Any]] = []
    closest_distance_km: Optional[float] = None
    billing_summary: Optional[dict[str, Any]] = None
    availability_summary: Optional[dict[str, Any]] = None


class BotOut(BaseModel):
    id: int
    name: str
    ros_namespace: str
    description: Optional[str]
    volume: float
    lobby_id: int
    lobby_name: str
    owner_email: IdentifierStr
    created_at: datetime
    is_deleted: bool
    active_streamers: list[str]


class LobbyDetailOut(LobbyOut):
    rover: Optional[str] = None
    booking_page: Optional[dict] = None
    website: Optional[Website] = None
    studio_presentation: Optional[str] = None
    can_edit_settings: bool = False
    guest_room_enabled: bool = False
    bots: list[BotOut]
    virtual_players: list["VirtualPlayerOut"] = []
    ui_controls: list[dict[str, Any]] = []


class RobotCommandOut(BaseModel):
    id: int
    robot_namespace: str
    linear_x: float
    linear_y: float
    linear_z: float
    angular_x: float
    angular_y: float
    angular_z: float
    status: str
    requested_by: Optional[str]
    message: Optional[str]
    created_at: datetime
    claimed_at: Optional[datetime]
    completed_at: Optional[datetime]


class RobotCommandDelivery(BaseModel):
    command: Optional[RobotCommandOut]


class RobotCommandComplete(BaseModel):
    status: Optional[str] = None
    message: Optional[str] = None


class ChatMessageCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)


class ChatMessageOut(BaseModel):
    id: int
    lobby_id: int
    user_id: Optional[str]
    user_name: Optional[str]
    message_type: str
    content: str
    created_at: datetime


class VirtualWorldElementCreate(BaseModel):
    element_type: constr(min_length=1, max_length=32)
    x: float
    y: float
    z: float = 0.0
    width: Optional[float] = None
    height: Optional[float] = None
    depth: Optional[float] = None
    rotation: float = 0.0
    data: Optional[str] = None


class VirtualWorldElementOut(BaseModel):
    id: int
    lobby_id: int
    element_type: str
    x: float
    y: float
    z: float
    width: Optional[float]
    height: Optional[float]
    depth: Optional[float]
    rotation: float
    data: Optional[str]
    created_at: datetime
    created_by: Optional[str]


class VirtualPlayerCreate(BaseModel):
    name: constr(min_length=1, max_length=255)
    x: float = 0.0
    y: float = 0.0
    z: float = 0.5
    yaw: float = 0.0
    color: str = "#3b82f6"


class VirtualPlayerOut(BaseModel):
    id: int
    lobby_id: int
    namespace: str
    name: str
    x: float
    y: float
    z: float
    yaw: float
    color: str
    created_at: datetime
    is_deleted: bool


# Rebuild LobbyDetailOut to resolve forward reference to VirtualPlayerOut
LobbyDetailOut.model_rebuild()


class VirtualWorldOut(BaseModel):
    elements: list[VirtualWorldElementOut]
    players: list[VirtualPlayerOut]


async def get_current_user(
    authorization: str = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
    except JWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid token") from exc
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid token payload")
    user = await session.get(User, int(user_id))
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user


async def get_optional_current_user(
    authorization: str = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Optional[User]:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            return None
        return await session.get(User, int(user_id))
    except Exception:
        return None


@app.post("/api/auth/register", response_model=TokenResponse)
async def register_user(
    payload: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    email = payload.email.lower()
    existing = await session.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already registered")
    user = User(email=email, password_hash=hash_password(payload.password))
    session.add(user)
    await session.commit()
    await session.refresh(user)
    # Auto-provision user wallet (seeds $20 test faucet automatically in test mode)
    await _get_or_create_wallet(session, user.id)
    allow_stun_ip(_get_client_ip(request))
    return create_token_response(user)


@app.post("/api/auth/login", response_model=TokenResponse)
async def login_user(
    payload: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    email = payload.email.lower()
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    allow_stun_ip(_get_client_ip(request))
    return create_token_response(user)


@app.post("/api/auth/logout")
async def logout_user() -> dict[str, str]:
    # Stateless JWT logout; clients discard the token.
    return {"status": "ok"}


def _parse_iso_timestamp(raw: Optional[str]) -> Optional[datetime]:
    if not raw or raw.strip().lower() == "now":
        return None
    raw_ts = raw.strip()
    if raw_ts.endswith("Z"):
        raw_ts = raw_ts[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw_ts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid available_at ISO timestamp: {exc}") from exc


def _lobby_matches_text(lobby_out: LobbyOut, needle: str) -> bool:
    haystack_parts = [
        lobby_out.name or "",
        lobby_out.description or "",
        lobby_out.owner_email or "",
        lobby_out.game_style or "",
    ]
    if lobby_out.is_virtual:
        haystack_parts.append("play virtual game")
    for svc in lobby_out.published_capabilities:
        stype = str(svc.get("service_type") or "")
        haystack_parts.append(stype)
        if stype in ("delivery", "inspection"):
            haystack_parts.append("work")
        elif stype == "fpv_exploration":
            haystack_parts.append("explore")
        elif stype == "training":
            haystack_parts.append("train")
        haystack_parts.append(str(svc.get("title") or ""))
        haystack_parts.append(str(svc.get("description") or ""))
        geo = (svc.get("params") or {}).get("geo_range") if isinstance(svc.get("params"), dict) else None
        if isinstance(geo, dict) and geo.get("region"):
            haystack_parts.append(str(geo["region"]))
    return needle in " ".join(haystack_parts).lower()


@app.get("/api/stations/hostable")
@app.get("/api/desktop/lobbies")
async def desktop_lobbies(current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    editable = select(LobbyMembership.lobby_id).where(
        LobbyMembership.user_id == current_user.id, LobbyMembership.role.in_(("editor","host")))
    rows = await session.execute(select(Lobby.id, Lobby.name, Lobby.game_style).where(
        Lobby.is_deleted.is_(False), or_(Lobby.owner_id == current_user.id, Lobby.id.in_(editable)),
        Lobby.game_style == "remote").order_by(Lobby.name, Lobby.id))
    return [dict(row._mapping) for row in rows]


@app.get("/api/lobbies")
async def list_lobbies(
    q: Optional[str] = None,
    service_type: Optional[str] = None,
    match_mode: str = "all",
    region: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    max_distance_km: Optional[float] = None,
    min_cargo_kg: Optional[float] = None,
    min_cargo_length_cm: Optional[float] = None,
    min_cargo_width_cm: Optional[float] = None,
    min_cargo_height_cm: Optional[float] = None,
    available_at: Optional[str] = None,
    require_available: bool = False,
    ready_only: bool = False,
    has_capability: bool = False,
    pricing: Optional[str] = None,  # free | paid
    booking_mode: Optional[str] = None,  # hybrid | reserved | on_demand
    available_now: bool = False,
    max_rate_cents: Optional[int] = None,
    sort: str = "relevance",  # relevance | price_asc | price_desc | availability
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _, riders = await occupants(session,current_user.id)
    stmt = (
        select(Lobby)
            .options(selectinload(Lobby.owner), selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
            .where(Lobby.is_deleted.is_(False))
            .where(lobby_visibility(current_user.id,riders))
            .order_by(Lobby.created_at.desc())
    )
    result = await session.execute(stmt)
    lobbies = result.scalars().all()
    access = await station_access(session, riders, lobbies)
    items = [lobby_to_out(lobby, current_user) for lobby in lobbies]
    memberships = dict((await session.execute(select(LobbyMembership.lobby_id, LobbyMembership.role).where(
        LobbyMembership.user_id == current_user.id))).all())
    for item in items:
        item.can_host = item.game_style == "remote" and (item.is_owner or memberships.get(item.id) in ("host","editor"))
        item.car_access = {**access[item.id],"can_manage":item.is_owner or memberships.get(item.id) == "editor"}

    # Batch-compute live bot availability & effective rate metadata for search cards
    now_utc = datetime.utcnow()
    lobby_ids = [item.id for item in items]
    busy_by_lobby_bot: Dict[tuple[int, str], datetime] = {}
    if lobby_ids:
        occ_res = await session.execute(
            select(BillingSession)
            .where(BillingSession.lobby_id.in_(lobby_ids))
            .where(BillingSession.status.in_(["active", "scheduled", "pending_approval"]))
        )
        for obs in occ_res.scalars().all():
            w_start = obs.scheduled_start or obs.started_at or obs.created_at
            if obs.scheduled_end is not None:
                w_end = obs.scheduled_end
            elif w_start is not None:
                w_end = w_start + timedelta(minutes=float(obs.authorized_minutes or 15.0))
            else:
                continue
            if w_start is not None and w_start <= now_utc < w_end:
                key = (obs.lobby_id, obs.bot_namespace)
                prev = busy_by_lobby_bot.get(key)
                if prev is None or w_end > prev:
                    busy_by_lobby_bot[key] = w_end

    lobby_map = {l.id: l for l in lobbies}
    for item in items:
        lob = lobby_map.get(item.id)
        all_bot_ns: list[str] = list(item.bot_namespaces or [])
        if lob and lob.is_virtual:
            for vp in (lob.virtual_players or []):
                if vp.namespace not in all_bot_ns:
                    all_bot_ns.append(vp.namespace)
        bsum = item.billing_summary or {}
        is_paid = bool(bsum.get("enabled")) and (
            (bsum.get("min_rate_per_min_cents") or 0) > 0
            or (bsum.get("min_rate_per_hour_cents") or 0) > 0
            or (bsum.get("min_session_flat_cents") or 0) > 0
        )
        bm = bsum.get("booking_mode") or "hybrid"
        # Compute effective per-minute rate (in cents) for sorting & filtering
        eff_rate_cents: Optional[int] = None
        if is_paid:
            if bsum.get("min_rate_per_min_cents"):
                eff_rate_cents = int(bsum["min_rate_per_min_cents"])
            elif bsum.get("min_rate_per_hour_cents"):
                eff_rate_cents = max(1, int(round(int(bsum["min_rate_per_hour_cents"]) / 60.0)))
            elif bsum.get("min_session_flat_cents"):
                eff_rate_cents = int(bsum["min_session_flat_cents"])
        else:
            eff_rate_cents = 0

        total_bots = len(all_bot_ns)
        busy_ends: list[datetime] = []
        avail_count = 0
        for ns in all_bot_ns:
            b_end = busy_by_lobby_bot.get((item.id, ns))
            if b_end is None:
                avail_count += 1
            else:
                busy_ends.append(b_end)
        # Virtual spawnable lobbies with 0 bots still allow spawning right away
        can_spawn = bool(lob and "spawn_player" in (lob.game_listeners or []))
        is_avail_now = (avail_count > 0) or (total_bots == 0 and (can_spawn or not is_paid))
        if bm == "reserved" and is_paid:
            is_avail_now = False
        next_avail = min(busy_ends).isoformat() + "Z" if (not is_avail_now and busy_ends) else None
        item.availability_summary = {
            "available_now": is_avail_now,
            "total_bots": total_bots,
            "available_bots": avail_count,
            "next_available_at": next_avail,
            "is_paid": is_paid,
            "effective_rate_per_min_cents": eff_rate_cents,
            "currency": bsum.get("currency") or "usd",
            "booking_mode": bm,
        }

    # Parse optional multi-value capability types (e.g. "delivery,inspection")
    req_types = [t.strip().lower() for t in (service_type or "").split(",") if t.strip()]
    has_param_filters = any([
        bool(req_types),
        bool(region and region.strip()),
        lat is not None and lng is not None,
        min_cargo_kg is not None,
        min_cargo_length_cm is not None,
        min_cargo_width_cm is not None,
        min_cargo_height_cm is not None,
        require_available,
        ready_only,
        has_capability,
    ])

    if has_param_filters:
        parsed_at = _parse_iso_timestamp(available_at)
        allowed_ids = {item.id for item in items}
        common_kwargs: dict[str, Any] = dict(
            allowed_lobby_ids=allowed_ids,
            lat=lat,
            lng=lng,
            max_distance_km=max_distance_km,
            region=region,
            min_cargo_kg=min_cargo_kg,
            min_cargo_length_cm=min_cargo_length_cm,
            min_cargo_width_cm=min_cargo_width_cm,
            min_cargo_height_cm=min_cargo_height_cm,
            available_at=parsed_at,
            require_available=require_available,
            ready_only=ready_only,
        )
        matched_by_lobby: Dict[int, list[dict[str, Any]]] = defaultdict(list)
        if req_types:
            types_per_lobby: Dict[int, set[str]] = defaultdict(set)
            seen_paths: Dict[int, set[str]] = defaultdict(set)
            for stype in req_types:
                for svc in capability_broker.query_services(service_type=stype, **common_kwargs):
                    lid = svc["lobby_id"]
                    types_per_lobby[lid].add(stype)
                    if svc["path"] not in seen_paths[lid]:
                        seen_paths[lid].add(svc["path"])
                        matched_by_lobby[lid].append(svc)
            mode = (match_mode or "all").strip().lower()
            if mode == "all" and len(req_types) > 1:
                req_set = set(req_types)
                qualifying_ids = {lid for lid, got in types_per_lobby.items() if req_set <= got}
            else:
                qualifying_ids = set(matched_by_lobby.keys())
        else:
            for svc in capability_broker.query_services(**common_kwargs):
                matched_by_lobby[svc["lobby_id"]].append(svc)
            qualifying_ids = set(matched_by_lobby.keys())

        filtered_items: list[LobbyOut] = []
        for item in items:
            if item.id not in qualifying_ids:
                continue
            svcs = matched_by_lobby[item.id]
            item.matching_capabilities = svcs
            dists = [s["distance_km"] for s in svcs if s.get("distance_km") is not None]
            item.closest_distance_km = min(dists) if dists else None
            filtered_items.append(item)
        items = filtered_items

    if q and q.strip():
        needle = q.strip().lower()
        items = [item for item in items if _lobby_matches_text(item, needle)]

    # Apply pricing, booking_mode, max_rate_cents, and live availability filters
    pricing_norm = (pricing or "").strip().lower()
    if pricing_norm == "free":
        items = [i for i in items if not (i.availability_summary or {}).get("is_paid")]
    elif pricing_norm == "paid":
        items = [i for i in items if (i.availability_summary or {}).get("is_paid")]

    bm_norm = (booking_mode or "").strip().lower()
    if bm_norm in VALID_BOOKING_MODES:
        items = [i for i in items if (i.availability_summary or {}).get("booking_mode") == bm_norm]

    if available_now:
        items = [i for i in items if (i.availability_summary or {}).get("available_now")]

    if max_rate_cents is not None:
        items = [
            i for i in items
            if ((i.availability_summary or {}).get("effective_rate_per_min_cents") or 0) <= max_rate_cents
        ]

    sort_norm = (sort or "relevance").strip().lower()
    if sort_norm == "price_asc":
        items.sort(key=lambda i: (
            int((i.availability_summary or {}).get("effective_rate_per_min_cents") or 0),
            0 if (i.availability_summary or {}).get("available_now") else 1,
            -i.id,
        ))
    elif sort_norm == "price_desc":
        items.sort(key=lambda i: (
            -int((i.availability_summary or {}).get("effective_rate_per_min_cents") or 0),
            0 if (i.availability_summary or {}).get("available_now") else 1,
            -i.id,
        ))
    elif sort_norm == "availability":
        items.sort(key=lambda i: (
            0 if (i.availability_summary or {}).get("available_now") else 1,
            -((i.availability_summary or {}).get("available_bots") or 0),
            -i.id,
        ))
    elif lat is not None and lng is not None:
        items.sort(key=lambda item: (item.closest_distance_km if item.closest_distance_km is not None else 1e9, -item.id))

    return {"items": items, "total": len(items)}


@app.post("/api/lobbies", response_model=LobbyOut)
async def create_lobby(
    payload: LobbyCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> LobbyOut:
    access_key = secrets.token_urlsafe(16)
    style = await hosting_style(session, current_user.id, payload.game_style)
    name=payload.name or (urlsplit(payload.website.url).hostname if style=="website" and payload.website else None)
    if not name: raise HTTPException(422,"Enter a station name or website URL.")
    is_virtual = style == SERVER_MAP
    # Seed the hardcoded spawn_player listener for virtual games when allowed.
    listeners = ["spawn_player"] if (is_virtual and payload.allow_spawn_players) else []
    if payload.robot_preset and style not in ("remote", SERVER_MAP):
        raise HTTPException(422, "Choose remote hosting or the server simulator for a robot station")
    lobby = Lobby(
        name=name,
        ros_host="internal",
        ros_port=0,
        description=payload.description,
        access_key=access_key,
        owner_id=current_user.id,
        is_public=payload.is_public,
        is_virtual=is_virtual,
        game_style=style,
        game_listeners=listeners,
        robot_preset=payload.robot_preset,
    )
    session.add(lobby)
    await session.flush()
    await save_website(session,lobby,payload.website)
    if lobby.is_public:
        session.add(LobbyInvite(lobby_id=lobby.id, code=secrets.token_urlsafe(24)))
    await session.commit()
    await session.refresh(lobby)
    lobby.owner = current_user
    # Ensure relationships are hydrated before serialization to avoid lazy-load errors
    await session.refresh(lobby, attribute_names=["owner", "bots"])
    await _sync_lobby_spawn_capability(
        lobby.id,
        bool(is_virtual and "spawn_player" in listeners),
        is_virtual=is_virtual,
        lobby_name=lobby.name,
    )
    return lobby_to_out(lobby, current_user)


def lobby_visibility(user_id: int, riders=None):
    riders = riders or [user_id]
    hosted = [((LobbyMembership.lobby_id==sid) & (LobbyMembership.user_id==uid))
              for sid,uid in desktop_host_users.items() if uid in riders]
    editor_stations = select(LobbyMembership.lobby_id).where(LobbyMembership.role.in_(("editor","host")),or_(*hosted)) if hosted else None
    return or_(Lobby.is_public.is_(True), Lobby.owner_id.in_(riders), Lobby.id.in_(editor_stations) if hosted else False,
               Lobby.id.in_(select(LobbyMembership.lobby_id).where(LobbyMembership.user_id == user_id)))


async def can_view_station(db, station, uid):
    if station.is_public or await lobby_role(db,station,uid) != "joiner":
        return True
    _, riders = await occupants(db,uid)
    return await host_rides_here(db,station,riders)


async def lobby_role(session: AsyncSession, lobby: Lobby, user_id: int) -> str:
    if lobby.owner_id == user_id:
        return "owner"
    membership = await session.get(LobbyMembership, (lobby.id, user_id))
    return membership.role if membership else "joiner"


async def require_settings_editor(session: AsyncSession, lobby: Lobby, user_id: int):
    if await lobby_role(session, lobby, user_id) not in ("owner", "editor"):
        raise HTTPException(status_code=403, detail="Lobby editor access required")


async def role_services(session: AsyncSession, lobby_id: int, role: str, *, management: bool = False) -> list[dict]:
    editable = role in ("owner", "editor")
    public = capability_broker.list_lobby_services(lobby_id)
    restricted = await session.scalars(select(RestrictedLobbyService).where(RestrictedLobbyService.lobby_id == lobby_id))
    items = [{**item, "audience": list(ALL_SERVICE_ROLES)} for item in public]
    items.extend({**row.service, "audience": row.audience} for row in restricted if editable or role in row.audience)
    if management and editable:
        return items
    return [{key: item.get(key) for key in ("service_id", "service_type", "title", "description", "ready")}
            for item in items if item.get("active", True)]


async def owner_lobby(session: AsyncSession, lobby_id: int, user_id: int):
    lobby = await session.scalar(select(Lobby).where(Lobby.id == lobby_id).with_for_update())
    if not lobby or lobby.is_deleted:
        raise HTTPException(404, "Lobby not found")
    if lobby.owner_id != user_id:
        raise HTTPException(403, "Only the owner can assign lobby roles")
    return lobby


@app.get("/api/lobbies/{lobby_id}/members")
async def lobby_members(lobby_id: int, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await owner_lobby(session, lobby_id, current_user.id)
    rows = await session.execute(select(User.id, User.email, LobbyMembership.role)
        .join(LobbyMembership, User.id == LobbyMembership.user_id)
        .where(LobbyMembership.lobby_id == lobby_id).order_by(User.email))
    return [dict(row._mapping) for row in rows]


@app.put("/api/lobbies/{lobby_id}/members")
async def assign_lobby_role(lobby_id: int, payload: LobbyMemberIn, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await owner_lobby(session, lobby_id, current_user.id)
    member = await session.scalar(select(User).where(User.email == payload.email.strip().lower()))
    if not member:
        raise HTTPException(404, "Account not found")
    if member.id == current_user.id:
        raise HTTPException(400, "The lobby owner already has access")
    existing = await session.get(LobbyMembership, (lobby_id, member.id))
    if existing:
        existing.role = payload.role
    else:
        session.add(LobbyMembership(lobby_id=lobby_id, user_id=member.id, role=payload.role))
    await session.commit()
    await send_lobby_event(lobby_id, {"type": "lobby_role_changed", "lobby_id": lobby_id}, owner_and_user=member.id)
    return {"id": member.id, "role": payload.role}


@app.delete("/api/lobbies/{lobby_id}/members/{member_id}")
async def revoke_lobby_role(lobby_id: int, member_id: int, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await owner_lobby(session, lobby_id, current_user.id)
    await session.execute(delete(LobbyMembership).where(LobbyMembership.lobby_id == lobby_id, LobbyMembership.user_id == member_id))
    await session.commit()
    await send_lobby_event(lobby_id, {"type": "lobby_role_changed", "lobby_id": lobby_id}, owner_and_user=member_id)
    return {"removed": member_id}


@app.get("/api/lobbies/{lobby_id}", response_model=LobbyDetailOut)
async def get_lobby_detail(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> LobbyDetailOut:
    stmt = (
        select(Lobby)
        .options(
            selectinload(Lobby.owner),
            selectinload(Lobby.bots).selectinload(Bot.lobby),
            selectinload(Lobby.virtual_players),
        )
        .where(Lobby.id == lobby_id)
    )
    result = await session.execute(stmt)
    lobby = result.scalar_one_or_none()
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")
    if lobby.id not in lobby_resolved_routes:
        gres = await session.execute(select(LobbyMediaGraph).where(LobbyMediaGraph.lobby_id == lobby.id))
        rec = gres.scalar_one_or_none()
        if rec and isinstance(rec.resolved_routes_json, dict):
            lobby_resolved_routes[lobby.id] = dict(rec.resolved_routes_json)
    detail = lobby_detail_to_out(lobby, current_user)
    _, riders = await occupants(session,current_user.id)
    options=await session.get(StationOptions,lobby_id)
    equipment = await session.get(RobotEquipment, lobby_id) if lobby.robot_preset else None
    detail.rover = equipment.rover if equipment else None
    detail.website = Website(**options.website) if options and options.website and lobby.game_style=="website" else None
    detail.studio_presentation = table_rooms.presentations.get(lobby_id)
    detail.car_access = (await station_access(session,riders,[lobby]))[lobby.id]
    role = await lobby_role(session, lobby, current_user.id)
    detail.can_edit_settings = role in ("owner", "editor")
    detail.can_host = lobby.game_style == "remote" and role in ("owner", "editor", "host")
    page = await session.get(StationBookingPage, lobby_id)
    if page and (detail.can_edit_settings or (lobby.is_public and page.settings.get("enabled"))):
        detail.booking_page = page.settings
    detail.guest_room_enabled = await session.get(LobbyInvite, lobby_id) is not None
    detail.published_capabilities = await role_services(session, lobby_id, role)
    return detail


# Cameras belong to a particular live bridge connection. Only editors see ROS topic names.
station_cameras = {}


class EquipmentChoice(BaseModel):
    rover: str = Field(max_length=255)
    camera: str = Field(max_length=255)


async def equipment_station(db, sid, user):
    station = await db.get(Lobby, sid)
    if not station or station.is_deleted or not station.robot_preset:
        raise HTTPException(404, "Robot station unavailable")
    await require_settings_editor(db, station, user.id)


@app.get("/api/lobbies/{sid}/equipment")
async def get_equipment(sid: int, user=Depends(get_current_user), db=Depends(get_session)):
    await equipment_station(db, sid, user)
    row = await db.get(RobotEquipment, sid)
    cameras = sorted({topic for ws in lobby_bridge_websockets.get(sid, ())
                     for topic in station_cameras.get(ws, ())})
    return {"rover": row.rover if row else "", "camera": row.camera if row else "", "cameras": cameras}


@app.put("/api/lobbies/{sid}/equipment")
async def set_equipment(sid: int, choice: EquipmentChoice, user=Depends(get_current_user), db=Depends(get_session)):
    current = await get_equipment(sid, user, db)
    rover = await db.scalar(select(Bot.id).where(Bot.lobby_id == sid, Bot.ros_namespace == choice.rover,
                                                  Bot.is_deleted.is_(False)).limit(1))
    if not rover or (choice.camera and choice.camera != current["camera"] and choice.camera not in current["cameras"]):
        raise HTTPException(422, "Choose equipment from this station")
    await db.merge(RobotEquipment(station_id=sid, rover=choice.rover, camera=choice.camera))
    await db.commit()
    for ws in tuple(lobby_bridge_websockets.get(sid, ())):
        if ws in station_cameras:
            try:
                await ws.send_json({"type": "station_feed_select", "camera": choice.camera})
            except (RuntimeError, OSError):
                pass
    return {"rover": choice.rover, "camera": choice.camera}


@app.patch("/api/lobbies/{lobby_id}", response_model=LobbyOut)
async def update_lobby(
    lobby_id: int,
    payload: LobbyUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> LobbyOut:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can update")
    if payload.name is not None:
        lobby.name = payload.name.strip()
    if payload.description is not None:
        lobby.description = payload.description
    if payload.is_public is not None and not await session.get(LobbyInvite, lobby_id):
        lobby.is_public = payload.is_public
    if payload.game_style is not None:
        if lobby.robot_preset and payload.game_style not in ("remote", SERVER_MAP):
            raise HTTPException(422, "Choose remote hosting or the server simulator for a robot station")
        if payload.game_style != lobby.game_style:
            lobby.game_style = await hosting_style(session, current_user.id, payload.game_style)
        lobby.is_virtual = lobby.game_style == SERVER_MAP
    if payload.game_style is not None or payload.website is not None:
        await save_website(session,lobby,payload.website)
    if payload.allow_spawn_players is not None:
        listeners = list(lobby.game_listeners or [])
        if payload.allow_spawn_players and "spawn_player" not in listeners:
            listeners.append("spawn_player")
        elif not payload.allow_spawn_players:
            listeners = [name for name in listeners if name != "spawn_player"]
        lobby.game_listeners = listeners
    await session.commit()
    await session.refresh(lobby)
    await session.refresh(lobby, attribute_names=["owner", "bots"])
    await _sync_lobby_spawn_capability(
        lobby.id,
        bool("spawn_player" in (lobby.game_listeners or [])),
        is_virtual=lobby.is_virtual,
        lobby_name=lobby.name,
    )
    return lobby_to_out(lobby, current_user)


@app.delete("/api/lobbies/{lobby_id}")
async def delete_lobby(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can delete")
    lobby.is_deleted = True
    await session.refresh(lobby, attribute_names=["bots"])
    for bot in lobby.bots:
        bot.is_deleted = True
    await session.commit()
    for svc in capability_broker.list_lobby_services(lobby_id):
        capability_broker.remove_lobby_service(lobby_id, svc["service_id"])
    return {"status": "deleted"}


# -----------------------------------------------------------------------------
# Lobby-Published Capabilities & Parameterized Discovery Endpoints
# -----------------------------------------------------------------------------


@app.get("/api/capabilities/templates")
async def get_service_capability_templates(
    _current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Return built-in lobby capability templates (delivery, inspection, fpv_exploration, custom)."""
    return {"templates": SERVICE_TEMPLATES}


@app.get("/api/capabilities/services")
async def discover_lobby_service_capabilities(
    service_type: Optional[str] = None,
    lobby_id: Optional[int] = None,
    region: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    max_distance_km: Optional[float] = None,
    min_cargo_kg: Optional[float] = None,
    min_cargo_length_cm: Optional[float] = None,
    min_cargo_width_cm: Optional[float] = None,
    min_cargo_height_cm: Optional[float] = None,
    available_at: Optional[str] = None,
    require_available: bool = False,
    ready_only: bool = False,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Discover parameterized capabilities published by accessible lobbies."""
    _, riders = await occupants(session,current_user.id)
    stmt = (
        select(Lobby)
        .where(Lobby.is_deleted.is_(False))
        .where(lobby_visibility(current_user.id,riders))
    )
    if lobby_id is not None:
        stmt = stmt.where(Lobby.id == lobby_id)
    res = await session.execute(stmt)
    lobbies = res.scalars().all()
    lobby_map = {l.id: l for l in lobbies}

    parsed_at: Optional[datetime] = None
    if available_at and available_at.strip().lower() != "now":
        try:
            raw_ts = available_at.strip()
            if raw_ts.endswith("Z"):
                raw_ts = raw_ts[:-1] + "+00:00"
            parsed_at = datetime.fromisoformat(raw_ts)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid available_at ISO timestamp: {exc}") from exc

    matches = capability_broker.query_services(
        allowed_lobby_ids=set(lobby_map.keys()),
        lobby_id=lobby_id,
        service_type=service_type,
        lat=lat,
        lng=lng,
        max_distance_km=max_distance_km,
        region=region,
        min_cargo_kg=min_cargo_kg,
        min_cargo_length_cm=min_cargo_length_cm,
        min_cargo_width_cm=min_cargo_width_cm,
        min_cargo_height_cm=min_cargo_height_cm,
        available_at=parsed_at,
        require_available=require_available,
        ready_only=ready_only,
    )
    enriched = []
    for item in matches:
        lob = lobby_map.get(item["lobby_id"])
        if not lob:
            continue
        enriched.append({
            **item,
            "lobby_name": lob.name,
            "is_virtual": bool(lob.is_virtual),
            "is_public": bool(lob.is_public),
            "is_owner": lob.owner_id == current_user.id,
            "ros_connected": lob.id in connected_lobby_ids,
        })
    return {"services": enriched, "count": len(enriched)}


@app.get("/api/lobbies/{lobby_id}/capabilities")
async def list_lobby_capabilities_endpoint(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    management: bool = False,
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")
    if management:
        await require_settings_editor(session, lobby, current_user.id)
    services = await role_services(session, lobby_id, await lobby_role(session, lobby, current_user.id), management=management)
    seat = table_rooms.host_seats.get(lobby_id)
    return {"lobby_id": lobby_id, "services": services, "host_capabilities": seat.capabilities if seat else []}


async def store_lobby_service(session, lobby, sid, fields, audience):
    restricted = await session.get(RestrictedLobbyService, (lobby.id, sid))
    audience = sorted(set(audience))
    if set(audience) == set(ALL_SERVICE_ROLES):
        if restricted:
            await session.delete(restricted)
            await session.commit()
        capability_broker.publish_lobby_service(lobby.id, sid, **fields)
        item = next(item for item in capability_broker.list_lobby_services(lobby.id) if item["service_id"] == sid)
    else:
        item = {**fields, "service_id": sid, "lobby_id": lobby.id, "path": lobby_service_path(lobby.id, sid)}
        if restricted:
            restricted.service, restricted.audience = item, audience
        else:
            session.add(RestrictedLobbyService(lobby_id=lobby.id, service_id=sid, service=item, audience=audience))
        await session.commit()
        capability_broker.remove_lobby_service(lobby.id, sid)
    await send_lobby_event(lobby.id, {"type": "lobby_services_changed", "lobby_id": lobby.id})
    return {**item, "audience": audience}


async def settings_lobby(session, lobby_id, user_id):
    lobby = await session.scalar(select(Lobby).where(Lobby.id == lobby_id).with_for_update())
    if not lobby or lobby.is_deleted:
        raise HTTPException(404, "Lobby not found")
    await require_settings_editor(session, lobby, user_id)
    return lobby


@app.post("/api/lobbies/{lobby_id}/capabilities", status_code=201)
async def publish_lobby_capability_endpoint(lobby_id: int, payload: LobbyServicePublishIn, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    lobby = await settings_lobby(session, lobby_id, current_user.id)
    _ensure_lobby_core_capabilities(lobby_id, bool("spawn_player" in (lobby.game_listeners or [])), is_virtual=lobby.is_virtual, lobby_name=lobby.name)
    sid = re.sub(r"[^a-zA-Z0-9_.-]+", "_", payload.service_id or f"{payload.service_type}_{secrets.token_hex(3)}").strip("_") or "service"
    fields = payload.model_dump(exclude={"audience", "service_id"})
    return await store_lobby_service(session, lobby, sid, fields, payload.audience)


@app.patch("/api/lobbies/{lobby_id}/capabilities/{service_id}")
async def update_lobby_capability_endpoint(lobby_id: int, service_id: str, payload: LobbyServiceUpdateIn, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    lobby = await settings_lobby(session, lobby_id, current_user.id)
    current = next((s for s in await role_services(session, lobby_id, "editor", management=True) if s["service_id"] == service_id), None)
    if not current:
        raise HTTPException(404, "Published capability not found")
    fields = {key: current.get(key) for key in ("service_type", "title", "description", "params", "requires", "active")}
    fields.update(payload.model_dump(exclude_none=True, exclude={"audience", "params"}))
    fields["params"] = {**(fields["params"] or {}), **(payload.params or {})}
    return await store_lobby_service(session, lobby, service_id, fields, current["audience"] if payload.audience is None else payload.audience)


@app.delete("/api/lobbies/{lobby_id}/capabilities/{service_id}")
async def delete_lobby_capability_endpoint(lobby_id: int, service_id: str, current_user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    await settings_lobby(session, lobby_id, current_user.id)
    restricted = await session.get(RestrictedLobbyService, (lobby_id, service_id))
    if restricted:
        await session.delete(restricted)
        await session.commit()
    elif not capability_broker.remove_lobby_service(lobby_id, service_id):
        raise HTTPException(404, "Published capability not found")
    await send_lobby_event(lobby_id, {"type": "lobby_services_changed", "lobby_id": lobby_id})
    return {"status": "deleted", "service_id": service_id}


# -----------------------------------------------------------------------------
# Stripe Multi-Dimensional Billing Endpoints & Capability Proofs
# -----------------------------------------------------------------------------


class RateRuleIn(BaseModel):
    id: Optional[str] = None
    dimension: str = "time_minute"
    unit_price_cents: int = Field(0, ge=0)
    bot_namespace: str = "*"
    label: Optional[str] = ""
    granularity: str = "second"
    conditions: dict[str, Any] = Field(default_factory=dict)


class LobbyBillingUpdateIn(BaseModel):
    enabled: bool = False
    currency: str = "usd"
    booking_mode: Optional[str] = None  # hybrid | reserved | on_demand
    require_reservation_approval: Optional[bool] = None
    rate_card: list[RateRuleIn] = Field(default_factory=list)


class BillingQuoteIn(BaseModel):
    bot_namespace: str = "*"
    duration_minutes: float = Field(15.0, ge=0.0)
    booking_type: str = "on_demand"  # on_demand | reserved
    scheduled_start: Optional[str] = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    at: Optional[str] = None


class BillingCheckoutIn(BaseModel):
    bot_namespace: str
    duration_minutes: float = Field(15.0, gt=0.0, le=1440.0)
    booking_type: str = "on_demand"  # on_demand | reserved
    payment_source: str = "stripe"  # stripe | wallet
    scheduled_start: Optional[str] = None
    auto_extend: Optional[bool] = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class BillingSessionExtendIn(BaseModel):
    duration_minutes: float = Field(5.0, ge=1.0, le=240.0)


class BillingSessionMetricsIn(BaseModel):
    distance_km: Optional[float] = Field(None, ge=0.0)
    energy_kwh: Optional[float] = Field(None, ge=0.0)
    cargo_kg: Optional[float] = Field(None, ge=0.0)
    instructions: Optional[float] = Field(None, ge=0.0)
    location: Optional[str] = None
    mode: str = "add"  # add | set


class WalletTopUpIn(BaseModel):
    amount_cents: int = Field(..., ge=100, le=1000000)
    currency: str = "usd"


class WalletTopUpSimConfirmIn(BaseModel):
    checkout_session_id: str
    amount_cents: int = Field(..., ge=100, le=1000000)


class SubscriptionCheckoutIn(BaseModel):
    plan_id: str = DEFAULT_SUBSCRIPTION_PLAN_ID


class SubscriptionCancelIn(BaseModel):
    at_period_end: bool = True


class BillingSessionEndIn(BaseModel):
    duration_seconds: Optional[float] = Field(None, ge=0.0)
    metrics: dict[str, Any] = Field(default_factory=dict)


class BillingRejectIn(BaseModel):
    reason: Optional[str] = ""


async def _count_completed_transactions(session: AsyncSession, lobby_id: int) -> int:
    """Count completed successful paid transactions for a lobby (used to unlock approval toggle)."""
    res = await session.execute(
        select(BillingSession.id)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.status == "completed")
        .where(BillingSession.billed_cents > 0)
    )
    return len(res.scalars().all())


def _to_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _session_time_window(bs: BillingSession) -> Optional[tuple[datetime, datetime]]:
    """Return the UTC-naive [start, end] time window occupied by a billing session."""
    if bs.scheduled_start is not None and bs.scheduled_end is not None:
        return (bs.scheduled_start, bs.scheduled_end)
    if bs.started_at is not None and bs.authorized_minutes:
        return (bs.started_at, bs.started_at + timedelta(minutes=float(bs.authorized_minutes)))
    if bs.status == "pending_approval" and bs.created_at is not None and bs.authorized_minutes:
        return (bs.created_at, bs.created_at + timedelta(minutes=float(bs.authorized_minutes)))
    return None


CHECKOUT_HOLD = timedelta(minutes=30)


async def _lock_booking_calendar(session: AsyncSession, lobby_id: int) -> None:
    # Serialize calendar writes even when no reservation exists yet. A no-op
    # update also obtains a write lock on SQLite, unlike SELECT FOR UPDATE.
    await session.execute(update(Lobby).where(Lobby.id == lobby_id).values(id=Lobby.id))


async def _get_occupying_sessions(
    session: AsyncSession,
    lobby_id: int,
    bot_namespace: str,
    *, settle_elapsed: bool = True,
) -> list[tuple[BillingSession, datetime, datetime]]:
    """Return all currently live, scheduled, or pending-approval windows for a bot."""
    now = datetime.utcnow()
    res = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.bot_namespace == bot_namespace)
        .where(BillingSession.status.in_(["pending_payment", "pending_approval", "scheduled", "active"]))
        .order_by(BillingSession.scheduled_start.asc(), BillingSession.id.asc())
    )
    occupied: list[tuple[BillingSession, datetime, datetime]] = []
    for bs in res.scalars().all():
        if bs.status == "pending_payment" and bs.created_at + CHECKOUT_HOLD <= now:
            continue
        win = _session_time_window(bs)
        if not win:
            continue
        w_start, w_end = win
        if w_end <= now:
            if settle_elapsed and bs.status in ("active", "scheduled"):
                await _settle_billing_session(
                    session, bs, override_duration_seconds=float(bs.authorized_minutes or 0) * 60.0
                )
            continue
        occupied.append((bs, w_start, w_end))
    return occupied


async def _compute_bot_availability(
    session: AsyncSession,
    lobby_id: int,
    bot_namespace: str,
    booking_mode: str,
    current_user_id: Optional[int] = None,
) -> dict[str, Any]:
    """Compute real-time on-demand availability and reserved time blocks for a bot."""
    now = datetime.utcnow()
    occupied = await _get_occupying_sessions(session, lobby_id, bot_namespace)
    available_now = True
    current_blocker: Optional[tuple[BillingSession, datetime, datetime]] = None
    next_start: Optional[datetime] = None

    blocks = []
    for bs, w_start, w_end in occupied:
        blocks.append({
            "id": bs.id,
            "bot_namespace": bs.bot_namespace,
            "booking_type": bs.booking_type or "on_demand",
            "status": bs.status,
            "start": w_start.isoformat() + "Z",
            "end": w_end.isoformat() + "Z",
            "is_mine": (current_user_id is not None and bs.user_id == current_user_id),
        })
        if w_start <= now < w_end:
            available_now = False
            current_blocker = (bs, w_start, w_end)
        elif w_start > now:
            if next_start is None or w_start < next_start:
                next_start = w_start

    max_on_demand_minutes: Optional[float] = None
    if not available_now:
        max_on_demand_minutes = 0.0
    elif next_start is not None:
        max_on_demand_minutes = round(max(0.0, (next_start - now).total_seconds() / 60.0), 1)

    return {
        "lobby_id": lobby_id,
        "bot_namespace": bot_namespace,
        "booking_mode": booking_mode,
        "on_demand_allowed": booking_mode in ("hybrid", "on_demand"),
        "reserved_allowed": booking_mode in ("hybrid", "reserved"),
        "available_now": available_now and booking_mode in ("hybrid", "on_demand"),
        "busy_until": (current_blocker[2].isoformat() + "Z") if current_blocker else None,
        "next_reservation_start": (next_start.isoformat() + "Z") if next_start else None,
        "max_on_demand_minutes": max_on_demand_minutes,
        "reserved_blocks": blocks,
    }


def _public_lobby_pricing(config: dict[str, Any]) -> dict[str, Any]:
    summary = config["summary"]
    public_summary = {key: summary[key] for key in (
        "enabled", "currency", "booking_mode", "require_reservation_approval",
        "min_rate_per_min_cents", "min_rate_per_hour_cents", "min_session_flat_cents",
    )}
    public_summary["bot_rates"] = {
        namespace: [
            {"dimension": rate["dimension"], "unit_price_cents": rate["unit_price_cents"]}
            for rate in rates if rate["dimension"] in ("time_minute", "time_hour", "session_flat")
        ]
        for namespace, rates in summary["bot_rates"].items()
    } if config["enabled"] else {}
    return {**{key: config[key] for key in (
        "lobby_id", "enabled", "currency", "booking_mode", "require_reservation_approval",
    )}, "summary": public_summary}


def _billing_config_to_dict(
    cfg: Optional[LobbyBillingConfig],
    lobby_id: int,
    completed_transactions: int = 0,
) -> dict[str, Any]:
    enabled = bool(cfg.enabled) if cfg else False
    require_approval = bool(cfg.require_reservation_approval) if cfg else True
    booking_mode = (cfg.booking_mode or "hybrid") if cfg else "hybrid"
    if booking_mode not in VALID_BOOKING_MODES:
        booking_mode = "hybrid"
    currency = (cfg.currency or "usd").lower() if cfg else "usd"
    rate_card = normalize_rate_card(list(cfg.rate_card_json or [])) if cfg else []
    acct_id = cfg.stripe_account_id if cfg else None
    onboarding = bool(cfg.stripe_onboarding_complete) if cfg else False
    threshold = int(settings.billing_approval_unlock_threshold)
    can_disable = completed_transactions >= threshold
    summary = summarize_rate_card(
        enabled=enabled,
        currency=currency,
        rate_card=rate_card,
        stripe_mode=stripe_gateway.mode,
        stripe_account_ready=onboarding,
        require_reservation_approval=require_approval,
        completed_transactions=completed_transactions,
        approval_unlock_threshold=threshold,
        platform_fee_percent=stripe_gateway.platform_fee_percent,
        booking_mode=booking_mode,
    )
    return {
        "lobby_id": lobby_id,
        "enabled": enabled,
        "booking_mode": booking_mode,
        "valid_booking_modes": list(VALID_BOOKING_MODES),
        "require_reservation_approval": require_approval,
        "completed_transactions": completed_transactions,
        "approval_unlock_threshold": threshold,
        "can_disable_approval": can_disable,
        "remaining_for_unlock": max(0, threshold - completed_transactions),
        "platform_fee_percent": stripe_gateway.platform_fee_percent,
        "currency": currency,
        "stripe_account_id": acct_id,
        "stripe_onboarding_complete": onboarding,
        "stripe_mode": stripe_gateway.mode,
        "publishable_key": stripe_gateway.publishable_key,
        "rate_card": rate_card,
        "summary": summary,
    }


# In-memory live telemetry accumulator keyed by (bot_namespace, user_email) for active paid sessions
active_session_telemetry: Dict[tuple[str, str], dict[str, Any]] = {}


def record_live_billing_command(bot_namespace: str, user_email: str, count: float = 1.0) -> None:
    """Increment live instruction counter for a user's active control stream on a bot."""
    if not bot_namespace or not user_email:
        return
    key = (bot_namespace, user_email)
    bucket = active_session_telemetry.setdefault(key, {"instructions": 0.0, "distance_km": 0.0, "energy_kwh": 0.0})
    bucket["instructions"] = round(float(bucket.get("instructions") or 0.0) + float(count), 4)


def record_live_billing_telemetry(bot_namespace: str, raw_message: str) -> None:
    """Extract lightweight distance/energy/cargo deltas from robot telemetry JSON and credit active streamers."""
    # Find active streamers currently on this bot (key format: "{robot_id}:{email}:{client_id}")
    streamers = connected_streamers.get(bot_namespace)
    if not streamers:
        return
    try:
        data = json.loads(raw_message)
    except Exception:
        return
    if not isinstance(data, dict):
        return

    # Extract optional pose/position (x, y in meters), energy_kwh/battery, cargo_kg
    pose = data.get("pose") or data.get("position") or (data.get("odom") or {}).get("position")
    px = py = None
    if isinstance(pose, dict) and pose.get("x") is not None and pose.get("y") is not None:
        try:
            px, py = float(pose["x"]), float(pose["y"])
        except (TypeError, ValueError):
            px = py = None
    elif data.get("x") is not None and data.get("y") is not None:
        try:
            px, py = float(data["x"]), float(data["y"])
        except (TypeError, ValueError):
            px = py = None

    energy_delta = data.get("energy_kwh_delta")
    energy_total = data.get("energy_kwh")
    cargo_val = data.get("cargo_kg") if data.get("cargo_kg") is not None else data.get("payload_kg")

    seen_emails: set[str] = set()
    for user_pc_key in list(streamers):
        parts = user_pc_key.split(":")
        if len(parts) < 2:
            continue
        email = parts[1]
        if not email or email in seen_emails:
            continue
        seen_emails.add(email)
        key = (bot_namespace, email)
        bucket = active_session_telemetry.setdefault(key, {"instructions": 0.0, "distance_km": 0.0, "energy_kwh": 0.0})
        if px is not None and py is not None:
            last_xy = bucket.get("_last_xy")
            if last_xy is not None:
                dx = px - last_xy[0]
                dy = py - last_xy[1]
                step_m = (dx * dx + dy * dy) ** 0.5
                # Guard against teleport spikes (>50m in a single telemetry packet)
                if 0.001 <= step_m <= 50.0:
                    bucket["distance_km"] = round(float(bucket.get("distance_km") or 0.0) + (step_m / 1000.0), 6)
            bucket["_last_xy"] = (px, py)
        if energy_delta is not None:
            try:
                ed = max(0.0, float(energy_delta))
                bucket["energy_kwh"] = round(float(bucket.get("energy_kwh") or 0.0) + ed, 6)
            except (TypeError, ValueError):
                pass
        elif energy_total is not None:
            try:
                bucket["energy_kwh"] = max(float(bucket.get("energy_kwh") or 0.0), float(energy_total))
            except (TypeError, ValueError):
                pass
        if cargo_val is not None:
            try:
                bucket["cargo_kg"] = max(float(bucket.get("cargo_kg") or 0.0), max(0.0, float(cargo_val)))
            except (TypeError, ValueError):
                pass


def _merge_live_telemetry_metrics(
    base_metrics: Optional[dict[str, Any]],
    bot_namespace: str,
    user_email: str,
    *,
    consume: bool = False,
) -> dict[str, Any]:
    merged = dict(base_metrics or {})
    key = (bot_namespace, user_email)
    bucket = active_session_telemetry.pop(key, None) if consume else active_session_telemetry.get(key)
    if bucket:
        for k in ("instructions", "distance_km", "energy_kwh"):
            v = float(bucket.get(k) or 0.0)
            if v > 0:
                merged[k] = round(float(merged.get(k) or 0.0) + v, 4)
        if bucket.get("cargo_kg") is not None:
            merged["cargo_kg"] = max(float(merged.get("cargo_kg") or 0.0), float(bucket["cargo_kg"]))
    return merged


def _billing_session_to_dict(s: BillingSession, *, management: bool = False) -> dict[str, Any]:
    expires_at = None
    remaining_seconds = None
    if s.status == "active":
        exp_dt = s.scheduled_end
        if exp_dt is None and s.started_at is not None and s.authorized_minutes:
            exp_dt = s.started_at + timedelta(minutes=float(s.authorized_minutes))
        if exp_dt is not None:
            expires_at = exp_dt.isoformat() + "Z"
            remaining_seconds = round(max(0.0, (exp_dt - datetime.utcnow()).total_seconds()), 1)
    return {
        "id": s.id,
        "lobby_id": s.lobby_id,
        "bot_namespace": s.bot_namespace,
        "user_id": s.user_id,
        "user_email": s.user_email,
        "status": s.status,
        "booking_type": s.booking_type or "on_demand",
        "payment_source": s.payment_source or "stripe",
        "capture_method": s.capture_method or "manual",
        "authorized_minutes": s.authorized_minutes,
        "scheduled_start": (s.scheduled_start.isoformat() + "Z") if s.scheduled_start else None,
        "scheduled_end": (s.scheduled_end.isoformat() + "Z") if s.scheduled_end else None,
        "started_at": (s.started_at.isoformat() + "Z") if s.started_at else None,
        "ended_at": (s.ended_at.isoformat() + "Z") if s.ended_at else None,
        "expires_at": expires_at,
        "remaining_seconds": remaining_seconds,
        "approved_at": (s.approved_at.isoformat() + "Z") if s.approved_at else None,
        "approved_by_user_id": s.approved_by_user_id,
        "rejection_reason": s.rejection_reason,
        "duration_seconds": s.duration_seconds,
        "quoted_cents": s.quoted_cents,
        "billed_cents": s.billed_cents,
        "platform_fee_cents": s.platform_fee_cents or 0,
        "owner_payout_cents": s.owner_payout_cents or 0,
        "owner_payout_status": s.owner_payout_status or "none",
        "stripe_transfer_id": s.stripe_transfer_id,
        "auto_extend": bool(s.auto_extend),
        "warning_sent_at": (s.warning_sent_at.isoformat() + "Z") if s.warning_sent_at else None,
        "currency": s.currency,
        **({"rate_snapshot": s.rate_snapshot_json or []} if management else {}),
        "usage_metrics": (
            _merge_live_telemetry_metrics(s.usage_metrics_json, s.bot_namespace, s.user_email, consume=False)
            if s.status == "active"
            else (s.usage_metrics_json or {})
        ),
        "breakdown": s.breakdown_json or [],
        "stripe_checkout_session_id": s.stripe_checkout_session_id,
        "stripe_payment_intent_id": s.stripe_payment_intent_id,
        "created_at": (s.created_at.isoformat() + "Z") if s.created_at else None,
    }


def _emit_reservation_proof(bs: BillingSession) -> None:
    """Emit live capability proof for reservation state changes so owners & guests update in real time."""
    capability_broker.emit_proof(
        lobby_cap_path(bs.lobby_id, f"billing/reservations/{bs.id}"),
        {"value": {"status": bs.status}},
    )


def _emit_lobby_billing_proof(
    cfg: Optional[LobbyBillingConfig],
    lobby_id: int,
    completed_transactions: int = 0,
) -> dict[str, Any]:
    data = _billing_config_to_dict(cfg, lobby_id, completed_transactions=completed_transactions)
    pricing = _public_lobby_pricing(data)
    lobby_billing_summaries[lobby_id] = pricing["summary"]
    capability_broker.emit_proof(
        lobby_cap_path(lobby_id, BILLING_RATES),
        {"manifest": BILLING_RATES_MANIFEST, "value": pricing},
    )
    return data


async def _sync_all_lobby_billing_proofs() -> None:
    """Hydrate lobby billing rate-card cache & capability proofs from DB on startup."""
    async with AsyncSessionLocal() as session:
        res = await session.execute(select(LobbyBillingConfig))
        configs = res.scalars().all()
        for cfg in configs:
            completed = await _count_completed_transactions(session, cfg.lobby_id)
            _emit_lobby_billing_proof(cfg, cfg.lobby_id, completed_transactions=completed)


async def _get_or_create_billing_config(session: AsyncSession, lobby_id: int) -> LobbyBillingConfig:
    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    if cfg is None:
        cfg = LobbyBillingConfig(
            lobby_id=lobby_id,
            enabled=False,
            require_reservation_approval=True,
            booking_mode="hybrid",
            currency="usd",
            rate_card_json=[],
        )
        session.add(cfg)
        await session.flush()
    return cfg


async def _find_active_billing_session(
    session: AsyncSession,
    lobby_id: int,
    bot_namespace: str,
    user_id: int,
) -> Optional[BillingSession]:
    """Return an active (or now-live scheduled) billing session for (lobby, bot, user)."""
    now = datetime.utcnow()
    res = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.bot_namespace == bot_namespace)
        .where(BillingSession.user_id == user_id)
        .where(BillingSession.status.in_(["active", "scheduled"]))
        .order_by(BillingSession.id.desc())
    )
    for bs in res.scalars().all():
        if bs.status == "scheduled":
            if bs.scheduled_start is not None and bs.scheduled_end is not None:
                if now >= bs.scheduled_end:
                    await _settle_billing_session(
                        session, bs, override_duration_seconds=float(bs.authorized_minutes or 0) * 60.0
                    )
                    continue
                if bs.scheduled_start <= now < bs.scheduled_end:
                    bs.status = "active"
                    bs.started_at = bs.started_at or now
                    await session.commit()
                    await session.refresh(bs)
                    _emit_reservation_proof(bs)
                    return bs
            continue
        # status == "active"
        exp_dt = bs.scheduled_end
        if exp_dt is None and bs.started_at is not None and bs.authorized_minutes:
            exp_dt = bs.started_at + timedelta(minutes=float(bs.authorized_minutes))
        if exp_dt is not None and now > exp_dt:
            await _settle_billing_session(
                session, bs, override_duration_seconds=float(bs.authorized_minutes or 0) * 60.0
            )
            continue
        return bs
    return None


async def _find_upcoming_scheduled_session(
    session: AsyncSession,
    lobby_id: int,
    bot_namespace: str,
    user_id: int,
) -> Optional[BillingSession]:
    now = datetime.utcnow()
    res = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.bot_namespace == bot_namespace)
        .where(BillingSession.user_id == user_id)
        .where(BillingSession.status == "scheduled")
        .where(BillingSession.scheduled_start > now)
        .order_by(BillingSession.scheduled_start.asc())
        .limit(1)
    )
    return res.scalar_one_or_none()


async def _find_pending_approval_session(
    session: AsyncSession,
    lobby_id: int,
    bot_namespace: str,
    user_id: int,
) -> Optional[BillingSession]:
    res = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.bot_namespace == bot_namespace)
        .where(BillingSession.user_id == user_id)
        .where(BillingSession.status == "pending_approval")
        .order_by(BillingSession.id.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


async def _settle_billing_session(
    session: AsyncSession,
    bs: BillingSession,
    *,
    override_duration_seconds: Optional[float] = None,
    extra_metrics: Optional[dict[str, Any]] = None,
) -> BillingSession:
    """Finalize elapsed duration and compute multi-dimensional settlement amount."""
    now = datetime.utcnow()
    if override_duration_seconds is not None:
        elapsed = float(override_duration_seconds)
    elif bs.started_at is not None:
        elapsed = max(0.0, (now - bs.started_at).total_seconds())
    else:
        elapsed = float(bs.duration_seconds or 0.0)

    merged_metrics = _merge_live_telemetry_metrics(
        bs.usage_metrics_json, bs.bot_namespace, bs.user_email, consume=True
    )
    if extra_metrics:
        merged_metrics.update(extra_metrics)

    quote = evaluate_rate_card(
        list(bs.rate_snapshot_json or []),
        bot_namespace=bs.bot_namespace,
        duration_seconds=elapsed,
        currency=bs.currency,
        metrics=merged_metrics,
    )
    bs.ended_at = now
    bs.duration_seconds = round(elapsed, 2)
    bs.usage_metrics_json = merged_metrics
    bs.breakdown_json = quote["line_items"]
    prev_billed = int(bs.billed_cents or 0)
    bs.billed_cents = int(quote["total_cents"])

    # Never bill more than was collected. The prepaid amount is what the user
    # authorized; usage-based overage beyond it is not auto-charged, so it is capped
    # here and owner payouts can never exceed money actually received.
    if bs.billed_cents > prev_billed:
        logger.warning(
            "Billing session %s: metered usage %s exceeds prepaid %s; capping at prepaid amount",
            bs.id, bs.billed_cents, prev_billed,
        )
        bs.billed_cents = prev_billed

    bs.platform_fee_cents = stripe_gateway.compute_platform_fee_cents(bs.billed_cents)
    bs.status = "completed"

    # If paid from wallet and actual settled cost is less than prepaid amount, refund unused difference
    if (bs.payment_source or "stripe") == "wallet" and prev_billed > bs.billed_cents:
        refund_cents = prev_billed - bs.billed_cents
        wallet = await _get_or_create_wallet(session, bs.user_id)
        await _credit_wallet(
            session,
            wallet,
            amount_cents=refund_cents,
            tx_type="session_refund",
            description=f"Unused prepaid time refund for {bs.bot_namespace} (session #{bs.id})",
            reference_id=f"refund:session:{bs.id}",
        )

    cfg_res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == bs.lobby_id)
    )
    cfg = cfg_res.scalar_one_or_none()

    # Settle creator payout: card sessions route via transfer_data; wallet sessions transfer via Connect API
    owner_net_cents = max(0, bs.billed_cents - bs.platform_fee_cents)
    if bs.billed_cents > 0 and owner_net_cents > 0:
        bs.owner_payout_cents = owner_net_cents
        if (bs.payment_source or "stripe") == "wallet":
            if bs.owner_payout_status != "transferred":
                acct_id = (cfg.stripe_account_id or "").strip() if cfg else ""
                if acct_id:
                    try:
                        tr = await stripe_gateway.create_connect_transfer(
                            destination_account_id=acct_id,
                            amount_cents=owner_net_cents,
                            currency=bs.currency,
                            billing_session_id=bs.id,
                            transfer_group=f"lobby_{bs.lobby_id}",
                            metadata={
                                "lobby_id": str(bs.lobby_id),
                                "bot_namespace": bs.bot_namespace,
                                "payment_source": "wallet",
                            },
                        )
                        bs.stripe_transfer_id = tr.get("transfer_id")
                        bs.owner_payout_status = tr.get("status") or "transferred"
                    except Exception as exc:
                        logger.warning("Connect transfer failed for billing session %s: %s", bs.id, exc)
                        bs.owner_payout_status = "failed"
                else:
                    bs.owner_payout_status = "pending_connect"
        else:
            bs.owner_payout_status = (
                "settled_via_checkout" if (cfg and cfg.stripe_account_id) else "platform_retained"
            )
    else:
        bs.owner_payout_cents = 0
        bs.owner_payout_status = "none"

    await session.commit()
    await session.refresh(bs)

    # Refresh lobby billing proof so completed_transactions & approval unlock status update live!
    completed = await _count_completed_transactions(session, bs.lobby_id)
    if cfg is not None:
        _emit_lobby_billing_proof(cfg, bs.lobby_id, completed_transactions=completed)
    _emit_reservation_proof(bs)
    return bs


@app.get("/api/billing/dimensions")
async def get_billing_dimensions(
    _current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Return supported billing dimensions (core time+bot & extensible future dimensions)."""
    return {
        "dimensions": BILLING_DIMENSIONS,
        "stripe_mode": stripe_gateway.mode,
        "publishable_key": stripe_gateway.publishable_key,
        "platform_fee_percent": stripe_gateway.platform_fee_percent,
        "approval_unlock_threshold": int(settings.billing_approval_unlock_threshold),
    }


@app.get("/api/lobbies/{lobby_id}/billing")
async def get_lobby_billing_endpoint(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    management: bool = False,
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")

    if management:
        await require_settings_editor(session, lobby, current_user.id)

    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    completed = await _count_completed_transactions(session, lobby_id)
    data = _billing_config_to_dict(cfg, lobby_id, completed_transactions=completed)
    if not management:
        return _public_lobby_pricing(data)
    data["dimensions"] = BILLING_DIMENSIONS
    if lobby.owner_id != current_user.id:
        data.pop("stripe_account_id", None)
        return data
    sres = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .order_by(BillingSession.id.desc())
        .limit(25)
    )
    rows = sres.scalars().all()
    all_sessions = [_billing_session_to_dict(s, management=True) for s in rows]
    data["recent_sessions"] = all_sessions
    data["pending_approvals"] = [s for s in all_sessions if s["status"] == "pending_approval"]
    # Aggregate creator earnings across all completed sessions for this lobby
    comp_res = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.status == "completed")
    )
    comp_rows = comp_res.scalars().all()
    gross_cents = sum(int(r.billed_cents or 0) for r in comp_rows)
    fee_cents = sum(int(r.platform_fee_cents or 0) for r in comp_rows)
    net_cents = sum(
        int(r.owner_payout_cents or max(0, int(r.billed_cents or 0) - int(r.platform_fee_cents or 0)))
        for r in comp_rows
    )
    transferred_cents = sum(
        int(r.owner_payout_cents or 0)
        for r in comp_rows
        if r.owner_payout_status in ("transferred", "settled_via_checkout")
    )
    pending_connect_cents = sum(
        int(r.owner_payout_cents or 0)
        for r in comp_rows
        if r.owner_payout_status == "pending_connect"
    )
    data["earnings"] = {
        "currency": (cfg.currency if cfg else "usd") or "usd",
        "completed_sessions": len(comp_rows),
        "gross_cents": gross_cents,
        "platform_fee_cents": fee_cents,
        "net_payout_cents": net_cents,
        "transferred_cents": transferred_cents,
        "pending_connect_cents": pending_connect_cents,
    }
    return data


@app.put("/api/lobbies/{lobby_id}/billing")
async def update_lobby_billing_endpoint(
    lobby_id: int,
    payload: LobbyBillingUpdateIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    await require_settings_editor(session, lobby, current_user.id)

    cfg = await _get_or_create_billing_config(session, lobby_id)
    completed = await _count_completed_transactions(session, lobby_id)
    threshold = int(settings.billing_approval_unlock_threshold)

    if payload.require_reservation_approval is not None:
        if payload.require_reservation_approval is False and completed < threshold:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Manual reservation approval is locked ON until at least {threshold} "
                    f"successful paid transactions are completed ({completed}/{threshold} completed)."
                ),
            )
        cfg.require_reservation_approval = bool(payload.require_reservation_approval)

    if payload.booking_mode is not None:
        bm = payload.booking_mode.strip().lower()
        if bm not in VALID_BOOKING_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid booking_mode '{bm}'. Must be one of: {', '.join(VALID_BOOKING_MODES)}",
            )
        cfg.booking_mode = bm

    cfg.enabled = bool(payload.enabled)
    cfg.currency = (payload.currency or "usd").strip().lower()[:8] or "usd"
    cfg.rate_card_json = normalize_rate_card([r.model_dump() for r in payload.rate_card])
    cfg.updated_at = datetime.utcnow()
    await session.commit()
    await session.refresh(cfg)
    data = _emit_lobby_billing_proof(cfg, lobby_id, completed_transactions=completed)
    data["dimensions"] = BILLING_DIMENSIONS
    if lobby.owner_id != current_user.id:
        data.pop("stripe_account_id", None)
    return data


@app.post("/api/lobbies/{lobby_id}/billing/connect")
async def connect_lobby_stripe_endpoint(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can connect Stripe payouts")
    _require_payments_configured()

    cfg = await _get_or_create_billing_config(session, lobby_id)
    result = await stripe_gateway.create_connect_onboarding(
        owner_email=current_user.email,
        lobby_id=lobby_id,
        existing_account_id=cfg.stripe_account_id,
    )
    cfg.stripe_account_id = result["stripe_account_id"]
    if result.get("onboarding_complete"):
        cfg.stripe_onboarding_complete = True
    cfg.updated_at = datetime.utcnow()
    await session.commit()
    await session.refresh(cfg)
    completed = await _count_completed_transactions(session, lobby_id)
    _emit_lobby_billing_proof(cfg, lobby_id, completed_transactions=completed)
    return result


@app.post("/api/lobbies/{lobby_id}/billing/dashboard-link")
async def create_stripe_dashboard_link_endpoint(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can access payout dashboard")
    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    if not cfg or not cfg.stripe_account_id:
        raise HTTPException(status_code=400, detail="Connect a Stripe payout account first")
    return await stripe_gateway.create_connect_login_link(cfg.stripe_account_id)


@app.get("/api/lobbies/{lobby_id}/billing/availability")
async def get_bot_availability_endpoint(
    lobby_id: int,
    bot_namespace: str,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return on-demand availability and reserved time blocks for a bot in a lobby."""
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")

    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    booking_mode = (cfg.booking_mode or "hybrid") if cfg else "hybrid"
    avail = await _compute_bot_availability(
        session, lobby_id, bot_namespace, booking_mode, current_user_id=current_user.id
    )
    has_sub = await _has_active_subscription(session, current_user.id)
    avail["has_active_subscription"] = has_sub
    avail["on_demand_requires_subscription"] = True
    avail["subscription_plan"] = SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID]
    return avail


@app.get("/api/lobbies/{lobby_id}/bots/{bot_namespace}/reserve-info")
async def get_shareable_bot_reserve_info_endpoint(
    lobby_id: int,
    bot_namespace: str,
    current_user: Optional[User] = Depends(get_optional_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Public/shareable reservation landing info for a specific lobby & bot.

    Accessible without login for public lobbies so anyone with a share link (`#reserve/<lobbyId>/<botNs>`)
    can inspect capabilities, live availability, and pre-paid price breakdown before signing in to pay.
    """
    stmt = (
        select(Lobby)
        .options(
            selectinload(Lobby.owner),
            selectinload(Lobby.bots),
            selectinload(Lobby.virtual_players),
        )
        .where(Lobby.id == lobby_id)
    )
    lobby = (await session.execute(stmt)).scalar_one_or_none()
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not lobby.is_public and (not current_user or not await can_view_station(session,lobby,current_user.id)):
        raise HTTPException(status_code=403, detail="This lobby is private; sign in as owner to access.")

    # Resolve physical bot, virtual player, or virtual spawn target
    bot_info: Optional[dict[str, Any]] = None
    if bot_namespace == "__spawn__" and lobby.is_virtual:
        bot_info = {
            "name": "New Virtual Character",
            "ros_namespace": "__spawn__",
            "description": f"Spawn a new player in {lobby.name}",
            "is_virtual": True,
            "connected": True,
        }
    else:
        for b in (lobby.bots or []):
            if not b.is_deleted and b.ros_namespace == bot_namespace:
                bot_info = {
                    "id": b.id,
                    "name": b.name,
                    "ros_namespace": b.ros_namespace,
                    "description": b.description or "",
                    "is_virtual": False,
                    "connected": b.ros_namespace in robot_forwarder_pcs,
                }
                break
        if bot_info is None:
            for vp in (lobby.virtual_players or []):
                if vp.namespace == bot_namespace:
                    bot_info = {
                        "id": vp.id,
                        "name": vp.name,
                        "ros_namespace": vp.namespace,
                        "description": f"Virtual character in {lobby.name}",
                        "is_virtual": True,
                        "connected": True,
                    }
                    break
    if bot_info is None:
        raise HTTPException(status_code=404, detail=f"Bot '{bot_namespace}' not found in lobby {lobby_id}")

    cfg_res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = cfg_res.scalar_one_or_none()
    completed = await _count_completed_transactions(session, lobby_id)
    billing_dict = _billing_config_to_dict(cfg, lobby_id, completed_transactions=completed)
    billing_dict.pop("stripe_account_id", None)
    booking_mode = billing_dict.get("booking_mode") or "hybrid"
    rate_card = list(billing_dict.get("rate_card") or [])
    currency = billing_dict.get("currency") or "usd"
    billing_enabled = bool(billing_dict.get("enabled"))

    sample_quotes: dict[str, Any] = {}
    for mins in (5, 15, 30, 60):
        if billing_enabled:
            sample_quotes[str(mins)] = evaluate_rate_card(
                rate_card,
                bot_namespace=bot_namespace,
                duration_seconds=mins * 60.0,
                currency=currency,
            )
        else:
            sample_quotes[str(mins)] = {"total_cents": 0, "currency": currency, "line_items": []}

    avail = await _compute_bot_availability(
        session,
        lobby_id,
        bot_namespace,
        booking_mode,
        current_user_id=current_user.id if current_user else None,
    )
    pubs = capability_broker.query_services(allowed_lobby_ids={lobby_id})

    user_ctx: dict[str, Any] = {
        "authenticated": current_user is not None,
        "is_owner": bool(current_user and lobby.owner_id == current_user.id),
        "has_active_subscription": False,
        "wallet": None,
    }
    if current_user is not None:
        user_ctx["has_active_subscription"] = await _has_active_subscription(session, current_user.id)
        wallet = await _get_or_create_wallet(session, current_user.id)
        user_ctx["wallet"] = _wallet_to_dict(wallet)

    booking_page = await session.get(StationBookingPage, lobby_id)
    guest_booking = bool(lobby.is_public and booking_page and booking_page.settings.get("enabled")
                         and booking_page.settings.get("robot") == bot_namespace)
    return {
        "guest_booking": guest_booking,
        "lobby": {
            "id": lobby.id,
            "name": lobby.name,
            "description": lobby.description or "",
            "is_public": lobby.is_public,
            "is_virtual": lobby.is_virtual,
            "game_style": lobby.game_style,
            "owner_email": lobby.owner.email if lobby.owner else "",
            "published_capabilities": pubs,
        },
        "bot": bot_info,
        "billing": _public_lobby_pricing(billing_dict),
        "sample_quotes": sample_quotes,
        "availability": avail,
        "subscription_plan": SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID],
        "user": user_ctx,
    }


@app.post("/api/lobbies/{lobby_id}/billing/quote")
async def quote_lobby_billing_endpoint(
    lobby_id: int,
    payload: BillingQuoteIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")

    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    if not cfg or not cfg.enabled:
        return {
            "lobby_id": lobby_id,
            "billing_enabled": False,
            "require_reservation_approval": False,
            "bot_namespace": payload.bot_namespace,
            "duration_seconds": round(payload.duration_minutes * 60.0, 2),
            "currency": (cfg.currency if cfg else "usd"),
            "total_cents": 0,
            "platform_fee_cents": 0,
            "line_items": [],
        }

    eval_at = _parse_iso_timestamp(payload.at)
    quote = evaluate_rate_card(
        list(cfg.rate_card_json or []),
        bot_namespace=payload.bot_namespace,
        duration_seconds=payload.duration_minutes * 60.0,
        currency=cfg.currency,
        metrics=payload.metrics,
        at=eval_at,
    )
    return {
        "lobby_id": lobby_id,
        "billing_enabled": True,
        "require_reservation_approval": bool(cfg.require_reservation_approval),
        "platform_fee_cents": stripe_gateway.compute_platform_fee_cents(int(quote["total_cents"])),
        **quote,
    }


@app.post("/api/lobbies/{lobby_id}/billing/checkout", status_code=201)
async def create_billing_checkout_endpoint(
    lobby_id: int,
    payload: BillingCheckoutIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _create_booking(lobby_id, payload, current_user, session)


async def _create_booking(lobby_id, payload, current_user, session, *, guest_key=None):
    user_id = current_user.id if current_user else None
    user_email = current_user.email if current_user else ""
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not (lobby.is_public if guest_key else await can_view_station(session, lobby, user_id)):
        raise HTTPException(status_code=403, detail="Lobby is private")

    res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id)
    )
    cfg = res.scalar_one_or_none()
    if not cfg or not cfg.enabled:
        raise HTTPException(status_code=400, detail="Billing is not enabled for this lobby")

    booking_mode = (cfg.booking_mode or "hybrid").strip().lower()
    req_booking_type = (payload.booking_type or "on_demand").strip().lower()
    if req_booking_type not in ("on_demand", "reserved"):
        raise HTTPException(status_code=400, detail="booking_type must be 'on_demand' or 'reserved'")

    if booking_mode == "reserved" and req_booking_type != "reserved":
        raise HTTPException(
            status_code=400,
            detail="This lobby only accepts scheduled time-block reservations (booking_mode='reserved').",
        )
    if booking_mode == "on_demand" and req_booking_type != "on_demand":
        raise HTTPException(
            status_code=400,
            detail="This lobby only accepts on-demand sessions (booking_mode='on_demand').",
        )

    now = datetime.utcnow()
    if req_booking_type == "reserved":
        if not payload.scheduled_start:
            raise HTTPException(status_code=400, detail="scheduled_start ISO timestamp is required for reserved time blocks")
        parsed_start = _parse_iso_timestamp(payload.scheduled_start)
        if parsed_start is None:
            raise HTTPException(status_code=400, detail="Invalid scheduled_start timestamp")
        req_start = _to_utc_naive(parsed_start)
        if req_start < now - timedelta(minutes=2):
            raise HTTPException(status_code=400, detail="scheduled_start cannot be in the past")
        req_end = req_start + timedelta(minutes=float(payload.duration_minutes))
    else:
        req_start = now
        req_end = now + timedelta(minutes=float(payload.duration_minutes))

    # Check against all existing active, scheduled, or pending-approval time blocks for this bot
    await _lock_booking_calendar(session, lobby_id)
    occupied = await _get_occupying_sessions(session, lobby_id, payload.bot_namespace, settle_elapsed=False)
    conflicts = [
        {
            "session_id": occ_bs.id,
            "booking_type": occ_bs.booking_type,
            "status": occ_bs.status,
            "start": w_start.isoformat() + "Z",
            "end": w_end.isoformat() + "Z",
        }
        for occ_bs, w_start, w_end in occupied
        if req_start < w_end and req_end > w_start
    ]
    if conflicts:
        avail = await _compute_bot_availability(
            session, lobby_id, payload.bot_namespace, booking_mode, current_user_id=user_id
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    "Requested time block overlaps an existing reservation."
                    if req_booking_type == "reserved"
                    else "Bot is reserved during part or all of the requested on-demand window."
                ),
                "conflicts": conflicts,
                "max_on_demand_minutes": avail["max_on_demand_minutes"],
                "next_reservation_start": avail["next_reservation_start"],
            },
        )

    rate_snapshot = normalize_rate_card(list(cfg.rate_card_json or []))
    quote_at = req_start.replace(tzinfo=timezone.utc)
    quote = evaluate_rate_card(
        rate_snapshot,
        bot_namespace=payload.bot_namespace,
        duration_seconds=payload.duration_minutes * 60.0,
        currency=cfg.currency,
        metrics=payload.metrics,
        at=quote_at,
    )
    if quote["total_cents"] <= 0:
        raise HTTPException(status_code=400, detail="Computed quote is $0; no payment required for this bot/duration")

    # On-demand usage requires an active subscription; unsubscribed users book individual pre-paid reservations.
    if req_booking_type == "on_demand":
        if not await _has_active_subscription(session, current_user.id):
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "subscription_required",
                    "message": (
                        "On-demand usage requires an active On-Demand Membership subscription. "
                        "Subscribe for instant on-demand access, or create an individual pre-paid reservation."
                    ),
                    "plan": SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID],
                },
            )

    require_approval = bool(cfg.require_reservation_approval)
    capture_method = "manual" if require_approval else "automatic"
    fee_cents = stripe_gateway.compute_platform_fee_cents(int(quote["total_cents"]))
    pay_source = (payload.payment_source or "stripe").strip().lower()
    if pay_source not in ("stripe", "wallet"):
        raise HTTPException(status_code=400, detail="payment_source must be 'stripe' or 'wallet'")

    default_auto_extend = (req_booking_type == "on_demand" and pay_source == "wallet")
    use_auto_extend = bool(payload.auto_extend) if payload.auto_extend is not None else default_auto_extend

    bs = BillingSession(
        lobby_id=lobby_id,
        bot_namespace=payload.bot_namespace,
        user_id=user_id,
        user_email=user_email,
        guest_key_hash=guest_key.digest if guest_key else None,
        status="pending_payment",
        booking_type=req_booking_type,
        payment_source=pay_source,
        capture_method=capture_method,
        authorized_minutes=payload.duration_minutes,
        scheduled_start=req_start,
        scheduled_end=req_end,
        quoted_cents=int(quote["total_cents"]),
        billed_cents=0,
        platform_fee_cents=fee_cents,
        auto_extend=use_auto_extend,
        currency=quote["currency"],
        rate_snapshot_json=rate_snapshot,
        usage_metrics_json=dict(payload.metrics or {}),
        breakdown_json=quote["line_items"],
    )

    if pay_source == "wallet":
        wallet = await _get_or_create_wallet(session, current_user.id, commit_creation=False)
        if wallet.currency != bs.currency:
            raise HTTPException(status_code=400, detail="Wallet and booking currencies must match")
        avail_cents = int(wallet.balance_cents) - int(wallet.held_cents)
        if avail_cents < int(quote["total_cents"]):
            raise HTTPException(
                status_code=402,
                detail={
                    "message": "Insufficient wallet balance",
                    "required_cents": int(quote["total_cents"]),
                    "available_cents": avail_cents,
                },
            )
        session.add(bs)
        await session.flush()
        if require_approval:
            wallet.held_cents = int(wallet.held_cents) + int(quote["total_cents"])
            wallet.updated_at = datetime.utcnow()
            bs.status = "pending_approval"
            session.add(WalletTransaction(
                user_id=current_user.id,
                tx_type="reservation_hold",
                amount_cents=0,
                balance_after_cents=wallet.balance_cents,
                currency=wallet.currency,
                description=f"Held ${quote['total_cents']/100:.2f} for {payload.bot_namespace} reservation #{bs.id}",
                reference_id=f"hold:session:{bs.id}",
            ))
        else:
            wallet.balance_cents = int(wallet.balance_cents) - int(quote["total_cents"])
            wallet.updated_at = datetime.utcnow()
            _activate_or_schedule_session(bs, int(quote["total_cents"]))
            session.add(WalletTransaction(
                user_id=current_user.id,
                tx_type="reservation_capture",
                amount_cents=-int(quote["total_cents"]),
                balance_after_cents=wallet.balance_cents,
                currency=wallet.currency,
                description=f"Prepaid {payload.bot_namespace} session #{bs.id} ({payload.duration_minutes}m)",
                reference_id=f"capture:session:{bs.id}",
            ))
        await session.commit()
        await session.refresh(bs)
        await session.refresh(wallet)
        _emit_reservation_proof(bs)
        return {
            "session": _billing_session_to_dict(bs),
            "quote": quote,
            "wallet": _wallet_to_dict(wallet),
            "checkout": {"mode": "wallet", "payment_source": "wallet", "capture_method": capture_method},
            "require_reservation_approval": require_approval,
        }

    _require_payments_configured()
    session.add(bs)
    await session.flush()

    checkout = await stripe_gateway.create_checkout_session(
        billing_session_id=bs.id,
        lobby_id=lobby_id,
        lobby_name=lobby.name,
        bot_namespace=payload.bot_namespace,
        user_email=user_email,
        quote=quote,
        destination_account_id=cfg.stripe_account_id,
        capture_method=capture_method,
        return_fragment=guest_key.fragment(bs.id) if guest_key else None,
    )
    if guest_key:
        bs.guest_checkout_url = checkout["checkout_url"]
    bs.stripe_checkout_session_id = checkout["checkout_session_id"]
    bs.stripe_payment_intent_id = checkout.get("payment_intent_id")
    await session.commit()
    await session.refresh(bs)

    return {
        "session": _billing_session_to_dict(bs),
        "quote": quote,
        "checkout": checkout,
        "require_reservation_approval": require_approval,
    }


def _activate_or_schedule_session(bs: BillingSession, amount_cents: Optional[int] = None) -> None:
    """Set an authorized+approved session to `scheduled` (future block) or `active` (now)."""
    now = datetime.utcnow()
    bs.billed_cents = int(amount_cents) if amount_cents is not None else bs.quoted_cents
    bs.platform_fee_cents = stripe_gateway.compute_platform_fee_cents(bs.billed_cents)
    if bs.booking_type == "reserved" and bs.scheduled_start is not None and bs.scheduled_start > now:
        bs.status = "scheduled"
        bs.started_at = None
    else:
        bs.status = "active"
        bs.started_at = now
        if bs.booking_type != "reserved":
            bs.scheduled_start = now
            bs.scheduled_end = now + timedelta(minutes=float(bs.authorized_minutes or 15.0))


def _apply_payment_authorized(bs: BillingSession, amount_cents: Optional[int] = None) -> None:
    """Advance a `pending_payment` session after Stripe checkout completes.

    If `capture_method == "manual"` (owner approval enabled), holds the authorization
    in `pending_approval`; otherwise activates/schedules immediately.
    """
    if bs.capture_method == "manual":
        bs.status = "pending_approval"
        bs.billed_cents = 0
    else:
        _activate_or_schedule_session(bs, amount_cents)


async def confirm_booking_payment(session: AsyncSession, bs: BillingSession, amount: int,
                                  payment_intent: str) -> None:
    await _lock_booking_calendar(session, bs.lobby_id)
    await session.refresh(bs)
    if bs.status in ("active", "scheduled", "pending_approval", "completed", "payment_reversed"):
        return
    now = datetime.utcnow()
    start = bs.scheduled_start if bs.booking_type == "reserved" else now
    end = start + timedelta(minutes=bs.authorized_minutes)
    occupied = await _get_occupying_sessions(session, bs.lobby_id, bs.bot_namespace, settle_elapsed=False)
    unavailable = any(other.id != bs.id and start < stop and end > begin for other, begin, stop in occupied)
    if bs.status != "pending_payment" or bs.created_at + CHECKOUT_HOLD <= now or end <= now or unavailable:
        if payment_intent and not stripe_gateway.allows_simulation:
            await stripe_gateway.reverse_booking_payment(payment_intent, bs.id)
        bs.status = "payment_reversed"
        bs.rejection_reason = "Checkout expired or reservation window unavailable"
    else:
        _apply_payment_authorized(bs, amount)
    bs.stripe_payment_intent_id = payment_intent or bs.stripe_payment_intent_id
    await session.commit()
    _emit_reservation_proof(bs)


@app.post("/api/billing/sessions/{session_id}/simulate-confirm")
async def simulate_confirm_billing_session(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Local dev/test checkout confirmation (strictly disabled when STRIPE_SECRET_KEY is set)."""
    if not stripe_gateway.allows_simulation:
        raise HTTPException(
            status_code=403,
            detail="Simulated confirmation is only available in test mode without Stripe keys",
        )
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    if bs.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your billing session")
    if bs.status == "pending_payment":
        await confirm_booking_payment(session, bs, bs.quoted_cents, bs.stripe_payment_intent_id or "")
    return {"session": _billing_session_to_dict(bs)}


@app.post("/api/billing/sessions/{session_id}/approve")
async def approve_billing_reservation_endpoint(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Lobby owner approves a pending reservation request, capturing the held Stripe authorization."""
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    lobby = await session.get(Lobby, bs.lobby_id)
    if not lobby or lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can approve reservations")
    await _lock_booking_calendar(session, bs.lobby_id)
    await session.refresh(bs)
    if bs.status != "pending_approval":
        raise HTTPException(
            status_code=400,
            detail=f"Reservation is not awaiting approval (current status: {bs.status})",
        )

    now = datetime.utcnow()
    start = bs.scheduled_start if bs.booking_type == "reserved" else now
    end = start + timedelta(minutes=bs.authorized_minutes)
    occupied = await _get_occupying_sessions(session, bs.lobby_id, bs.bot_namespace, settle_elapsed=False)
    if end <= now or any(other.id != bs.id and start < stop and end > begin for other, begin, stop in occupied):
        raise HTTPException(status_code=409, detail="Reservation window is no longer available")

    if (bs.payment_source or "stripe") == "wallet":
        wallet = await _get_or_create_wallet(session, bs.user_id)
        wallet.held_cents = max(0, int(wallet.held_cents) - int(bs.quoted_cents))
        wallet.balance_cents = max(0, int(wallet.balance_cents) - int(bs.quoted_cents))
        wallet.updated_at = datetime.utcnow()
        session.add(WalletTransaction(
            user_id=bs.user_id,
            tx_type="reservation_capture",
            amount_cents=-int(bs.quoted_cents),
            balance_after_cents=wallet.balance_cents,
            currency=wallet.currency,
            description=f"Captured approved reservation #{bs.id} for {bs.bot_namespace}",
            reference_id=f"capture:session:{bs.id}",
        ))
        capture_res = {"mode": "wallet", "status": "succeeded", "captured": True}
    else:
        capture_res = await stripe_gateway.capture_payment_intent(
            bs.stripe_payment_intent_id,
            amount_to_capture=bs.quoted_cents,
        )
    now = datetime.utcnow()
    bs.approved_at = now
    bs.approved_by_user_id = current_user.id
    _activate_or_schedule_session(bs, bs.quoted_cents)
    await session.commit()
    await session.refresh(bs)
    _emit_reservation_proof(bs)
    await broadcast_billing_event("approved", bs)
    return {"session": _billing_session_to_dict(bs), "capture": capture_res}


@app.post("/api/billing/sessions/{session_id}/reject")
async def reject_billing_reservation_endpoint(
    session_id: int,
    payload: Optional[BillingRejectIn] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Lobby owner declines a pending reservation request, releasing the held authorization."""
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    lobby = await session.get(Lobby, bs.lobby_id)
    if not lobby or lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can reject reservations")
    if bs.status not in ("pending_approval", "pending_payment"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reject reservation in status '{bs.status}'",
        )

    if (bs.payment_source or "stripe") == "wallet" and bs.status == "pending_approval":
        wallet = await _get_or_create_wallet(session, bs.user_id)
        wallet.held_cents = max(0, int(wallet.held_cents) - int(bs.quoted_cents))
        wallet.updated_at = datetime.utcnow()
        session.add(WalletTransaction(
            user_id=bs.user_id,
            tx_type="reservation_release",
            amount_cents=0,
            balance_after_cents=wallet.balance_cents,
            currency=wallet.currency,
            description=f"Released hold for declined reservation #{bs.id} ({bs.bot_namespace})",
            reference_id=f"release:session:{bs.id}",
        ))
        cancel_res = {"mode": "wallet", "status": "canceled", "released": True}
    else:
        cancel_res = await stripe_gateway.cancel_payment_intent(bs.stripe_payment_intent_id)
    bs.status = "rejected"
    bs.ended_at = datetime.utcnow()
    bs.billed_cents = 0
    bs.rejection_reason = (payload.reason if payload else "") or "Declined by lobby owner"
    await session.commit()
    await session.refresh(bs)
    _emit_reservation_proof(bs)
    await broadcast_billing_event("rejected", bs, {"reason": bs.rejection_reason})
    return {"session": _billing_session_to_dict(bs), "release": cancel_res}


@app.post("/api/billing/sessions/{session_id}/end")
async def end_billing_session_endpoint(
    session_id: int,
    payload: Optional[BillingSessionEndIn] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    lobby = await session.get(Lobby, bs.lobby_id)
    if bs.user_id != current_user.id and (not lobby or lobby.owner_id != current_user.id):
        raise HTTPException(status_code=403, detail="Not authorized to end this billing session")
    if bs.status == "completed":
        return {"session": _billing_session_to_dict(bs)}
    if bs.status != "active":
        raise HTTPException(status_code=400, detail=f"Only active sessions can be completed (status: {bs.status})")
    # The paying user must not be able to declare their own usage: overrides are
    # honoured only from the lobby owner; otherwise the server-metered values apply.
    is_lobby_owner = bool(lobby and lobby.owner_id == current_user.id)
    bs = await _settle_billing_session(
        session,
        bs,
        override_duration_seconds=(payload.duration_seconds if (payload and is_lobby_owner) else None),
        extra_metrics=(payload.metrics if (payload and is_lobby_owner) else None),
    )
    return {"session": _billing_session_to_dict(bs)}


@app.get("/api/billing/sessions")
async def list_billing_sessions_endpoint(
    lobby_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if lobby_id is not None:
        lobby = await session.get(Lobby, lobby_id)
        if not lobby or lobby.is_deleted:
            raise HTTPException(status_code=404, detail="Lobby not found")
        if lobby.owner_id == current_user.id:
            stmt = select(BillingSession).where(BillingSession.lobby_id == lobby_id)
        else:
            stmt = (
                select(BillingSession)
                .where(BillingSession.lobby_id == lobby_id)
                .where(BillingSession.user_id == current_user.id)
            )
    else:
        stmt = select(BillingSession).where(BillingSession.user_id == current_user.id)
    res = await session.execute(stmt.order_by(BillingSession.id.desc()).limit(50))
    return {"sessions": [_billing_session_to_dict(s) for s in res.scalars().all()]}


async def broadcast_billing_event(
    event: str,
    bs: BillingSession,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """Broadcast real-time billing lifecycle updates (approved, rejected, promoted_active,
    expiring_soon, extended, auto_extended, expired, expired_unapproved) over lobby WS."""
    payload: dict[str, Any] = {
        "type": "billing_session_event",
        "event": event,
        "lobby_id": bs.lobby_id,
        "bot_namespace": bs.bot_namespace,
        "user_email": bs.user_email,
        "session": _billing_session_to_dict(bs),
    }
    if extra:
        payload.update(extra)
    await send_lobby_event(bs.lobby_id, payload, owner_and_user=bs.user_id, owner_only=bs.user_id is None)



async def _disconnect_user_bot_streams(
    bot_namespace: str,
    user_email: str,
    reason: str = "Pre-paid session time expired",
) -> int:
    """Close active WebRTC PeerConnections for a user on a specific bot when their paid session expires."""
    prefix = f"{bot_namespace}:{user_email}:"
    closed = 0
    for key in list(browser_user_pcs.keys()):
        if not key.startswith(prefix):
            continue
        pc = browser_user_pcs.pop(key, None)
        if pc is None:
            continue
        pcs_list = robot_browser_pcs.get(bot_namespace, [])
        if pc in pcs_list:
            pcs_list.remove(pc)
        try:
            await pc.close()
        except Exception:
            pass
        closed += 1
        logger.info("Billing cutoff: closed WebRTC PC %s (%s)", key, reason)
    return closed


async def _extend_active_session_from_wallet(
    session: AsyncSession,
    bs: BillingSession,
    add_minutes: float,
    *,
    auto: bool = False,
) -> tuple[BillingSession, int]:
    """Extend an active paid session by `add_minutes` using the user's wallet balance.
    Checks overlap conflicts, computes marginal rate, deducts wallet, updates scheduled_end."""
    await _lock_booking_calendar(session, bs.lobby_id)
    await session.refresh(bs)
    if bs.status != "active":
        raise HTTPException(status_code=409, detail="Session is no longer active")
    now = datetime.utcnow()
    old_end = bs.scheduled_end or ((bs.started_at or now) + timedelta(minutes=float(bs.authorized_minutes or 15.0)))
    base_end = max(old_end, now)
    new_end = base_end + timedelta(minutes=float(add_minutes))

    # Check if another user/reservation occupies [base_end, new_end]
    occupied = await _get_occupying_sessions(session, bs.lobby_id, bs.bot_namespace, settle_elapsed=False)
    conflicts = [
        occ_bs.id
        for occ_bs, w_start, w_end in occupied
        if occ_bs.id != bs.id and base_end < w_end and new_end > w_start
    ]
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail="Cannot extend session: another reservation begins during the requested extension window.",
        )

    old_mins = float(bs.authorized_minutes or 0.0)
    new_mins = old_mins + float(add_minutes)
    rate_snapshot = list(bs.rate_snapshot_json or [])
    q_old = evaluate_rate_card(
        rate_snapshot,
        bot_namespace=bs.bot_namespace,
        duration_seconds=old_mins * 60.0,
        currency=bs.currency,
        metrics=bs.usage_metrics_json or {},
    )
    q_new = evaluate_rate_card(
        rate_snapshot,
        bot_namespace=bs.bot_namespace,
        duration_seconds=new_mins * 60.0,
        currency=bs.currency,
        metrics=bs.usage_metrics_json or {},
    )
    delta_cents = max(0, int(q_new["total_cents"]) - int(q_old["total_cents"]))
    if delta_cents > 0:
        wallet = await _get_or_create_wallet(session, bs.user_id, commit_creation=False)
        if wallet.currency != bs.currency:
            raise HTTPException(status_code=400, detail="Wallet and booking currencies must match")
        avail = int(wallet.balance_cents) - int(wallet.held_cents)
        if avail < delta_cents:
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "insufficient_wallet_balance",
                    "message": "Insufficient wallet balance to extend session.",
                    "required_cents": delta_cents,
                    "available_cents": avail,
                },
            )
        wallet.balance_cents = int(wallet.balance_cents) - delta_cents
        wallet.updated_at = now
        session.add(WalletTransaction(
            user_id=bs.user_id,
            tx_type="session_extend",
            amount_cents=-delta_cents,
            balance_after_cents=wallet.balance_cents,
            currency=wallet.currency,
            description=(
                f"{'Auto-extended' if auto else 'Extended'} session #{bs.id} ({bs.bot_namespace}) "
                f"+{int(round(add_minutes))} min"
            ),
            reference_id=f"extend:session:{bs.id}:{secrets.token_hex(4)}",
        ))

    bs.authorized_minutes = new_mins
    bs.scheduled_end = new_end
    bs.quoted_cents = int(bs.quoted_cents or 0) + delta_cents
    bs.billed_cents = int(bs.billed_cents or 0) + delta_cents
    bs.platform_fee_cents = stripe_gateway.compute_platform_fee_cents(bs.billed_cents)
    bs.warning_sent_at = None  # Reset so a fresh 2-minute warning fires before new end
    await session.commit()
    await session.refresh(bs)
    _emit_reservation_proof(bs)
    return bs, delta_cents


@app.post("/api/billing/sessions/{session_id}/extend")
async def extend_billing_session_endpoint(
    session_id: int,
    payload: Optional[BillingSessionExtendIn] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Extend an active paid session from the user's wallet balance without disconnecting."""
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    if bs.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the session owner can extend this session")
    if bs.status != "active":
        raise HTTPException(status_code=400, detail=f"Only active sessions can be extended (status: {bs.status})")

    add_mins = float(payload.duration_minutes) if payload is not None else 5.0
    bs, delta_cents = await _extend_active_session_from_wallet(session, bs, add_mins, auto=False)
    await broadcast_billing_event("extended", bs, {"added_minutes": add_mins, "charged_cents": delta_cents})
    wallet = await _get_or_create_wallet(session, current_user.id)
    return {
        "session": _billing_session_to_dict(bs),
        "added_minutes": add_mins,
        "charged_cents": delta_cents,
        "wallet": _wallet_to_dict(wallet),
    }


@app.post("/api/billing/sessions/{session_id}/metrics")
async def report_billing_session_metrics_endpoint(
    session_id: int,
    payload: BillingSessionMetricsIn,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Report live multi-dimensional usage metrics (distance_km, energy_kwh, cargo_kg, instructions, location)
    for an active billing session and return the updated live estimate."""
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    lobby = await session.get(Lobby, bs.lobby_id)
    if not lobby or lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can report usage metrics for a session")
    if bs.status != "active":
        raise HTTPException(status_code=400, detail=f"Session is not active (status: {bs.status})")

    metrics = _merge_live_telemetry_metrics(bs.usage_metrics_json, bs.bot_namespace, bs.user_email, consume=True)
    mode = (payload.mode or "add").strip().lower()
    for field in ("distance_km", "energy_kwh", "cargo_kg", "instructions"):
        val = getattr(payload, field)
        if val is not None:
            if mode == "set":
                metrics[field] = round(float(val), 4)
            else:
                metrics[field] = round(float(metrics.get(field) or 0.0) + float(val), 4)
    if payload.location is not None:
        metrics["location"] = payload.location

    bs.usage_metrics_json = metrics
    elapsed = max(0.0, (datetime.utcnow() - (bs.started_at or bs.created_at)).total_seconds())
    live_quote = evaluate_rate_card(
        list(bs.rate_snapshot_json or []),
        bot_namespace=bs.bot_namespace,
        duration_seconds=elapsed,
        currency=bs.currency,
        metrics=metrics,
    )
    bs.breakdown_json = live_quote["line_items"]
    await session.commit()
    await session.refresh(bs)
    return {
        "session": _billing_session_to_dict(bs),
        "usage_metrics": metrics,
        "live_estimated_cents": int(live_quote["total_cents"]),
        "live_breakdown": live_quote["line_items"],
    }


@app.get("/api/billing/sessions/{session_id}/live")
async def get_billing_session_live_metrics_endpoint(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return live merged telemetry usage metrics & estimated cost for an active session (for teleop HUD)."""
    bs = await session.get(BillingSession, session_id)
    if not bs:
        raise HTTPException(status_code=404, detail="Billing session not found")
    lobby = await session.get(Lobby, bs.lobby_id)
    if bs.user_id != current_user.id and (not lobby or lobby.owner_id != current_user.id):
        raise HTTPException(status_code=403, detail="Not authorized")
    metrics = (
        _merge_live_telemetry_metrics(bs.usage_metrics_json, bs.bot_namespace, bs.user_email, consume=False)
        if bs.status == "active"
        else dict(bs.usage_metrics_json or {})
    )
    elapsed = (
        max(0.0, (datetime.utcnow() - (bs.started_at or bs.created_at)).total_seconds())
        if bs.status == "active"
        else float(bs.duration_seconds or 0.0)
    )
    live_quote = evaluate_rate_card(
        list(bs.rate_snapshot_json or []),
        bot_namespace=bs.bot_namespace,
        duration_seconds=elapsed,
        currency=bs.currency,
        metrics=metrics,
    )
    return {
        "session": _billing_session_to_dict(bs),
        "usage_metrics": metrics,
        "elapsed_seconds": round(elapsed, 1),
        "live_estimated_cents": int(live_quote["total_cents"]),
        "live_breakdown": live_quote["line_items"],
    }


@app.get("/api/billing/earnings")
async def get_owner_earnings_endpoint(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return creator earnings and Connect payout status across all lobbies owned by the current user."""
    lres = await session.execute(
        select(Lobby).where(Lobby.owner_id == current_user.id).where(Lobby.is_deleted == False)  # noqa: E712
    )
    lobbies = lres.scalars().all()
    lobby_ids = [l.id for l in lobbies]
    if not lobby_ids:
        return {
            "completed_sessions": 0,
            "gross_cents": 0,
            "platform_fee_cents": 0,
            "net_payout_cents": 0,
            "transferred_cents": 0,
            "pending_connect_cents": 0,
            "recent_payouts": [],
        }
    sres = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id.in_(lobby_ids))
        .where(BillingSession.status == "completed")
        .order_by(BillingSession.id.desc())
        .limit(100)
    )
    rows = sres.scalars().all()
    gross = sum(int(r.billed_cents or 0) for r in rows)
    fees = sum(int(r.platform_fee_cents or 0) for r in rows)
    net = sum(int(r.owner_payout_cents or max(0, int(r.billed_cents or 0) - int(r.platform_fee_cents or 0))) for r in rows)
    transferred = sum(
        int(r.owner_payout_cents or 0)
        for r in rows
        if r.owner_payout_status in ("transferred", "settled_via_checkout")
    )
    pending_connect = sum(
        int(r.owner_payout_cents or 0)
        for r in rows
        if r.owner_payout_status == "pending_connect"
    )
    return {
        "completed_sessions": len(rows),
        "gross_cents": gross,
        "platform_fee_cents": fees,
        "net_payout_cents": net,
        "transferred_cents": transferred,
        "pending_connect_cents": pending_connect,
        "recent_payouts": [_billing_session_to_dict(r) for r in rows[:25]],
    }


@app.post("/api/lobbies/{lobby_id}/billing/settle-pending-payouts")
async def settle_pending_connect_payouts_endpoint(
    lobby_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Transfer any completed wallet-funded earnings held as `pending_connect` once Stripe Connect is linked."""
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can settle payouts")
    cfg_res = await session.execute(select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lobby_id))
    cfg = cfg_res.scalar_one_or_none()
    if not cfg or not cfg.stripe_account_id:
        raise HTTPException(status_code=400, detail="Connect a Stripe payout account first")

    sres = await session.execute(
        select(BillingSession)
        .where(BillingSession.lobby_id == lobby_id)
        .where(BillingSession.status == "completed")
        .where(BillingSession.owner_payout_status.in_(["pending_connect", "failed"]))
    )
    pending_rows = sres.scalars().all()
    settled_count = 0
    settled_cents = 0
    for bs in pending_rows:
        amt = int(bs.owner_payout_cents or max(0, int(bs.billed_cents or 0) - int(bs.platform_fee_cents or 0)))
        if amt <= 0:
            bs.owner_payout_status = "none"
            continue
        try:
            tr = await stripe_gateway.create_connect_transfer(
                destination_account_id=cfg.stripe_account_id,
                amount_cents=amt,
                currency=bs.currency,
                billing_session_id=bs.id,
                transfer_group=f"lobby_{lobby_id}",
                metadata={"lobby_id": str(lobby_id), "bot_namespace": bs.bot_namespace, "settled_retry": "true"},
            )
            bs.stripe_transfer_id = tr.get("transfer_id")
            bs.owner_payout_cents = amt
            bs.owner_payout_status = tr.get("status") or "transferred"
            settled_count += 1
            settled_cents += amt
        except Exception as exc:
            logger.warning("Pending payout retry failed for session %s: %s", bs.id, exc)
            bs.owner_payout_status = "failed"
    await session.commit()
    return {"settled_count": settled_count, "settled_cents": settled_cents}


async def run_billing_lifecycle_tick(now: Optional[datetime] = None) -> dict[str, int]:
    """Single pass of the billing lifecycle reaper:
    1. Expire stale `pending_approval` holds (releasing Stripe PI or wallet hold).
    2. Auto-promote `scheduled` reservations to `active` at `scheduled_start`.
    3. Broadcast a one-time 2-minute expiry warning for `active` sessions.
    4. Auto-extend eligible subscribed on-demand sessions OR settle + disconnect expired active sessions.
    """
    now_dt = now or datetime.utcnow()
    stats = {
        "expired_pending": 0,
        "promoted_active": 0,
        "warnings_sent": 0,
        "auto_extended": 0,
        "expired_active": 0,
        "streams_disconnected": 0,
    }
    ttl_delta = timedelta(minutes=max(1, int(settings.billing_pending_approval_ttl_minutes)))
    warn_secs = max(15, int(settings.billing_warning_threshold_seconds))
    auto_ext_mins = max(1.0, float(settings.billing_auto_extend_minutes))

    async with AsyncSessionLocal() as session:
        await session.execute(update(BillingSession).where(
            BillingSession.status == "pending_payment", BillingSession.created_at <= now_dt - CHECKOUT_HOLD
        ).values(status="checkout_expired"))
        await session.commit()
        # 1. Expire stale pending_approval holds
        p_res = await session.execute(
            select(BillingSession).where(BillingSession.status == "pending_approval")
        )
        for bs in p_res.scalars().all():
            is_stale = False
            if bs.booking_type == "reserved":
                if bs.scheduled_end and now_dt >= bs.scheduled_end:
                    is_stale = True
                elif bs.scheduled_start and now_dt >= bs.scheduled_start + timedelta(minutes=2):
                    is_stale = True
            if bs.created_at and now_dt >= bs.created_at + ttl_delta:
                is_stale = True
            if not is_stale:
                continue

            if (bs.payment_source or "stripe") == "wallet":
                wallet = await _get_or_create_wallet(session, bs.user_id)
                wallet.held_cents = max(0, int(wallet.held_cents) - int(bs.quoted_cents))
                wallet.updated_at = now_dt
                session.add(WalletTransaction(
                    user_id=bs.user_id,
                    tx_type="reservation_release",
                    amount_cents=0,
                    balance_after_cents=wallet.balance_cents,
                    currency=wallet.currency,
                    description=f"Auto-expired unapproved reservation hold #{bs.id} ({bs.bot_namespace})",
                    reference_id=f"expire_release:session:{bs.id}",
                ))
            else:
                try:
                    await stripe_gateway.cancel_payment_intent(bs.stripe_payment_intent_id)
                except Exception as exc:
                    logger.warning("Reaper failed canceling PI for pending session %s: %s", bs.id, exc)
            bs.status = "expired"
            bs.ended_at = now_dt
            bs.billed_cents = 0
            bs.rejection_reason = "Reservation approval expired before start"
            await session.commit()
            await session.refresh(bs)
            _emit_reservation_proof(bs)
            await broadcast_billing_event("expired_unapproved", bs, {"reason": bs.rejection_reason})
            stats["expired_pending"] += 1

        # 2. Auto-promote scheduled reservations to active when their window opens
        sch_res = await session.execute(
            select(BillingSession).where(BillingSession.status == "scheduled")
        )
        for bs in sch_res.scalars().all():
            if bs.scheduled_start is None or now_dt < bs.scheduled_start:
                continue
            if bs.scheduled_end is not None and now_dt >= bs.scheduled_end:
                # Entire reserved slot elapsed without starting; settle it cleanly
                dur = max(0.0, (bs.scheduled_end - bs.scheduled_start).total_seconds())
                bs.started_at = bs.scheduled_start
                await _settle_billing_session(session, bs, override_duration_seconds=dur)
                await broadcast_billing_event("expired", bs, {"reason": "Reserved window elapsed"})
                stats["expired_active"] += 1
            else:
                bs.status = "active"
                bs.started_at = bs.scheduled_start
                await session.commit()
                await session.refresh(bs)
                _emit_reservation_proof(bs)
                await broadcast_billing_event("promoted_active", bs)
                stats["promoted_active"] += 1

        # 3 & 4. Check active sessions for 2-min warning, auto-extend, or expiration + stream cutoff
        act_res = await session.execute(
            select(BillingSession).where(BillingSession.status == "active")
        )
        for bs in act_res.scalars().all():
            exp_dt = bs.scheduled_end
            if exp_dt is None and bs.started_at is not None and bs.authorized_minutes:
                exp_dt = bs.started_at + timedelta(minutes=float(bs.authorized_minutes))
            if exp_dt is None:
                continue
            rem_secs = (exp_dt - now_dt).total_seconds()

            if 0 < rem_secs <= warn_secs and bs.warning_sent_at is None:
                bs.warning_sent_at = now_dt
                await session.commit()
                await session.refresh(bs)
                await broadcast_billing_event(
                    "expiring_soon",
                    bs,
                    {
                        "remaining_seconds": round(rem_secs, 1),
                        "auto_extend": bool(bs.auto_extend),
                    },
                )
                stats["warnings_sent"] += 1
            elif rem_secs <= 0:
                # Try auto-extend for eligible subscribed on-demand wallet sessions
                extended = False
                if (
                    bs.auto_extend
                    and (bs.booking_type or "on_demand") == "on_demand"
                    and await _has_active_subscription(session, bs.user_id)
                ):
                    try:
                        bs, charged = await _extend_active_session_from_wallet(
                            session, bs, auto_ext_mins, auto=True
                        )
                        await broadcast_billing_event(
                            "auto_extended",
                            bs,
                            {"added_minutes": auto_ext_mins, "charged_cents": charged},
                        )
                        stats["auto_extended"] += 1
                        extended = True
                    except HTTPException:
                        extended = False

                if not extended:
                    elapsed = max(0.0, (exp_dt - (bs.started_at or bs.created_at or now_dt)).total_seconds())
                    await _settle_billing_session(session, bs, override_duration_seconds=elapsed)
                    closed = await _disconnect_user_bot_streams(
                        bs.bot_namespace,
                        bs.user_email,
                        reason="Pre-paid session time expired",
                    )
                    stats["streams_disconnected"] += closed
                    stats["expired_active"] += 1
                    await broadcast_billing_event(
                        "expired",
                        bs,
                        {"reason": "Pre-paid session time expired", "disconnected_streams": closed},
                    )

        # 5. Expire & settle active MediaPipes past their prepaid expires_at window
        pipe_res = await session.execute(
            select(MediaPipe).where(MediaPipe.status == "active")
        )
        expired_pipes = 0
        for mp in pipe_res.scalars().all():
            if mp.expires_at is not None and now_dt >= mp.expires_at:
                dur = max(0.0, (mp.expires_at - (mp.started_at or mp.created_at or now_dt)).total_seconds())
                await _settle_media_pipe(session, mp, final_status="expired", override_duration_seconds=dur)
                await _disconnect_user_bot_streams(f"pipe:{mp.id}", mp.creator_email, reason="Media pipe expired")
                expired_pipes += 1
        stats["expired_pipes"] = expired_pipes
    return stats


# -----------------------------------------------------------------------------
# User Wallet, Test-Mode $20 Faucet, Production Top-Ups & Subscriptions
# -----------------------------------------------------------------------------


def _wallet_to_dict(w: UserWallet) -> dict[str, Any]:
    bal = int(w.balance_cents or 0)
    held = int(w.held_cents or 0)
    return {
        "user_id": w.user_id,
        "balance_cents": bal,
        "held_cents": held,
        "available_cents": max(0, bal - held),
        "currency": (w.currency or "usd").lower(),
        "billing_mode": stripe_gateway.billing_mode,
        "stripe_mode": stripe_gateway.mode,
        "faucet_enabled": stripe_gateway.is_test_mode,
        "faucet_amount_cents": int(settings.test_faucet_amount_cents),
        "faucet_claimed_at": (w.faucet_claimed_at.isoformat() + "Z") if w.faucet_claimed_at else None,
        "has_stripe_customer": bool(w.stripe_customer_id),
    }


def _wallet_tx_to_dict(t: WalletTransaction) -> dict[str, Any]:
    return {
        "id": t.id,
        "tx_type": t.tx_type,
        "amount_cents": t.amount_cents,
        "balance_after_cents": t.balance_after_cents,
        "currency": t.currency,
        "description": t.description,
        "reference_id": t.reference_id,
        "created_at": (t.created_at.isoformat() + "Z") if t.created_at else None,
    }


def _subscription_to_dict(sub: UserSubscription) -> dict[str, Any]:
    plan = SUBSCRIPTION_PLANS.get(sub.plan_id, {})
    return {
        "id": sub.id,
        "user_id": sub.user_id,
        "plan_id": sub.plan_id,
        "plan_name": plan.get("name", sub.plan_id),
        "status": sub.status,
        "monthly_price_cents": sub.monthly_price_cents,
        "monthly_credit_cents": sub.monthly_credit_cents,
        "currency": sub.currency,
        "stripe_subscription_id": sub.stripe_subscription_id,
        "current_period_start": (sub.current_period_start.isoformat() + "Z") if sub.current_period_start else None,
        "current_period_end": (sub.current_period_end.isoformat() + "Z") if sub.current_period_end else None,
        "cancel_at_period_end": bool(sub.cancel_at_period_end),
        "created_at": (sub.created_at.isoformat() + "Z") if sub.created_at else None,
    }


async def _credit_wallet(
    session: AsyncSession,
    wallet: UserWallet,
    *,
    amount_cents: int,
    tx_type: str,
    description: str,
    reference_id: str = "",
) -> bool:
    """Idempotently credit `amount_cents` to `wallet` and append an immutable ledger entry."""
    if amount_cents <= 0:
        return False
    if reference_id:
        existing = await session.execute(
            select(WalletTransaction.id)
            .where(WalletTransaction.user_id == wallet.user_id)
            .where(WalletTransaction.reference_id == reference_id)
            .limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            return False
    wallet.balance_cents = int(wallet.balance_cents or 0) + int(amount_cents)
    wallet.updated_at = datetime.utcnow()
    session.add(WalletTransaction(
        user_id=wallet.user_id,
        tx_type=tx_type,
        amount_cents=int(amount_cents),
        balance_after_cents=wallet.balance_cents,
        currency=wallet.currency or "usd",
        description=description,
        reference_id=reference_id,
    ))
    return True


async def _get_or_create_wallet(session: AsyncSession, user_id: int, *, commit_creation: bool = True) -> UserWallet:
    """Fetch or create a user's wallet, auto-granting the $20 test faucet in test mode."""
    res = await session.execute(select(UserWallet).where(UserWallet.user_id == user_id))
    wallet = res.scalar_one_or_none()
    changed = False
    if wallet is None:
        wallet = UserWallet(user_id=user_id, balance_cents=0, held_cents=0, currency="usd")
        session.add(wallet)
        await session.flush()
        changed = True
    if stripe_gateway.is_test_mode and settings.test_faucet_auto_grant and wallet.faucet_claimed_at is None:
        faucet_amt = max(0, int(settings.test_faucet_amount_cents))
        if faucet_amt > 0:
            wallet.faucet_claimed_at = datetime.utcnow()
            await _credit_wallet(
                session,
                wallet,
                amount_cents=faucet_amt,
                tx_type="faucet_grant",
                description=f"Test-mode welcome faucet (+${faucet_amt / 100:.2f})",
                reference_id=f"faucet:welcome:{user_id}",
            )
            changed = True
    if changed and commit_creation:
        await session.commit()
    else:
        await session.flush()
    # Lock the wallet row for the rest of the caller's transaction (no-op on SQLite)
    # and reload it, so concurrent checkouts/extends/credits cannot both pass a
    # balance check against the same stale balance.
    locked = await session.execute(
        select(UserWallet)
        .where(UserWallet.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return locked.scalar_one()


async def _activate_subscription_and_credit(
    session: AsyncSession,
    sub: UserSubscription,
    *,
    stripe_subscription_id: Optional[str] = None,
    invoice_ref: Optional[str] = None,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
) -> UserWallet:
    now = datetime.utcnow()
    sub.status = "active"
    if stripe_subscription_id:
        sub.stripe_subscription_id = stripe_subscription_id
    sub.current_period_start = period_start or now
    sub.current_period_end = period_end or (now + timedelta(days=30))
    sub.updated_at = now
    wallet = await _get_or_create_wallet(session, sub.user_id)
    ref = invoice_ref or f"sub_credit:{sub.id}:{sub.current_period_start.strftime('%Y%m')}"
    await _credit_wallet(
        session,
        wallet,
        amount_cents=int(sub.monthly_credit_cents),
        tx_type="subscription_credit",
        description=f"{SUBSCRIPTION_PLANS.get(sub.plan_id, {}).get('name', sub.plan_id)} subscription monthly credits",
        reference_id=ref,
    )
    await session.commit()
    await session.refresh(sub)
    await session.refresh(wallet)
    return wallet


def _require_payments_configured() -> None:
    """Refuse to start a payment flow when production billing has no Stripe key.

    Without this, production mode silently fell back to simulated checkouts.
    """
    if stripe_gateway.payments_unavailable:
        raise HTTPException(
            status_code=503,
            detail="Payments are not configured on this server (BILLING_MODE=production without Stripe keys).",
        )


async def _has_active_subscription(session: AsyncSession, user_id: int) -> bool:
    res = await session.execute(
        select(UserSubscription.id)
        .where(UserSubscription.user_id == user_id)
        .where(UserSubscription.status == "active")
        .limit(1)
    )
    return res.scalar_one_or_none() is not None


import sys
from app.routers.wallet_routes import create_wallet_router
from app.routers.streaming_routes import create_streaming_router
from app.routers.media_pipes_routes import create_media_pipes_router, settle_media_pipe


async def _require_active_subscription(
    session: AsyncSession,
    user_id: int,
    feature: str = "Live streaming integrations",
) -> None:
    if not await _has_active_subscription(session, user_id):
        raise HTTPException(
            status_code=402,
            detail={
                "code": "subscription_required",
                "message": (
                    f"{feature} require an active On-Demand Membership subscription "
                    "to prevent abuse. Subscribe to unlock Twitch, YouTube, Kick, RTMP & Discord broadcasting."
                ),
                "plan": SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID],
            },
        )


async def _settle_media_pipe(
    session: AsyncSession,
    pipe: MediaPipe,
    *,
    final_status: str = "stopped",
    override_duration_seconds: Optional[float] = None,
) -> dict[str, Any]:
    return await settle_media_pipe(
        sys.modules[__name__],
        session,
        pipe,
        final_status=final_status,
        override_duration_seconds=override_duration_seconds,
    )


from app.routers.car_routes import car_router, occupants, station_access, admit, desktop_host_users, host_rides_here
from app.models import StationEntryRule
from app.routers.station_sso import station_sso_router
app.include_router(station_sso_router(sys.modules[__name__]))
app.include_router(car_router(sys.modules[__name__]))
from app.routers import navigation_routes
app.include_router(navigation_routes.walking_router(sys.modules[__name__]))
from app import language_tasks
from app.routers.table_routes import HostSeat, TableRooms, create_table_router
table_rooms = TableRooms()
app.include_router(create_table_router(sys.modules[__name__], table_rooms))
from app.routers.public_bookings import booking_router, migrate_guest_bookings
app.include_router(booking_router(sys.modules[__name__]))
app.include_router(create_wallet_router(sys.modules[__name__]))
app.include_router(create_streaming_router(sys.modules[__name__]))
app.include_router(create_media_pipes_router(sys.modules[__name__]))


# -----------------------------------------------------------------------------
# Chat Message Endpoints
# -----------------------------------------------------------------------------


@app.get("/api/lobbies/{lobby_id}/messages")
async def get_lobby_messages(
    lobby_id: int,
    limit: int = 50,
    before: Optional[datetime] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Get chat messages for a lobby."""
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")
    await admit(session,current_user.id,lobby)

    query = (
        select(ChatMessage)
        .where(ChatMessage.lobby_id == lobby_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(min(limit, 100))
    )
    if before:
        query = query.where(ChatMessage.created_at < before)

    result = await session.execute(query)
    messages = result.scalars().all()

    return {
        "items": [
            ChatMessageOut(
                id=msg.id,
                lobby_id=msg.lobby_id,
                user_id=msg.user_id,
                user_name=msg.user_name,
                message_type=msg.message_type,
                content=msg.content,
                created_at=msg.created_at,
            )
            for msg in reversed(messages)  # Return oldest first for display
        ]
    }


@app.post("/api/lobbies/{lobby_id}/messages", response_model=ChatMessageOut)
async def create_lobby_message(
    lobby_id: int,
    payload: ChatMessageCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ChatMessageOut:
    """Create a new chat message in a lobby."""
    lobby = await session.get(Lobby, lobby_id)
    if not lobby or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if not await can_view_station(session,lobby,current_user.id):
        raise HTTPException(status_code=403, detail="Lobby is private")
    await admit(session,current_user.id,lobby)

    message = ChatMessage(
        lobby_id=lobby_id,
        user_id=str(current_user.id),
        user_name=current_user.email,
        message_type="text",
        content=payload.content.strip(),
    )
    session.add(message)
    await session.commit()
    await session.refresh(message)

    # Broadcast to WebSocket subscribers
    await broadcast_chat_message(lobby_id, message)

    return ChatMessageOut(
        id=message.id,
        lobby_id=message.lobby_id,
        user_id=message.user_id,
        user_name=message.user_name,
        message_type=message.message_type,
        content=message.content,
        created_at=message.created_at,
    )


async def create_virtual_player_ws(lobby_id: int, name: str, color: str) -> Optional[VirtualPlayer]:
    """Create a virtual player via WebSocket request."""
    try:
        async with AsyncSessionLocal() as session:
            # Verify lobby exists
            lobby = await session.get(Lobby, lobby_id)
            if not lobby or lobby.is_deleted:
                return None

            # Generate unique namespace
            namespace = f"virtual_{secrets.token_hex(8)}"

            # Random spawn on create (persisted; loaded as-is on future connects)
            spawn_x, spawn_y, spawn_yaw = await _random_spawn_for_lobby(session, lobby_id)

            player = VirtualPlayer(
                lobby_id=lobby_id,
                namespace=namespace,
                name=name.strip() if name else "Player",
                x=spawn_x,
                y=spawn_y,
                z=0.5,
                yaw=spawn_yaw,
                color=color if color else "#3b82f6",
            )
            session.add(player)
            await session.commit()
            await session.refresh(player)
            return player
    except Exception as e:
        logger.error("Failed to create virtual player: %s", e)
        return None


async def delete_virtual_player_ws(namespace: str, expected_lobby_id: Optional[int] = None) -> Optional[int]:
    """Delete a virtual player via WebSocket request. Returns lobby_id if successful."""
    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(VirtualPlayer)
                .where(VirtualPlayer.namespace == namespace)
                .where(VirtualPlayer.is_deleted.is_(False))
            )
            player = result.scalar_one_or_none()
            if not player or (expected_lobby_id is not None and player.lobby_id != expected_lobby_id):
                return None

            lobby_id = player.lobby_id
            player.is_deleted = True
            await session.commit()
            return lobby_id
    except Exception as e:
        logger.error("Failed to delete virtual player: %s", e)
        return None


async def _broadcast_to_lobby_and_hosts(
    lobby_id: int,
    message: dict,
    exclude_ws: Optional[WebSocket] = None,
) -> None:
    """Broadcast a virtual-world event to both browser subscribers and connected desktop hosts for lobby_id."""
    await send_lobby_event(lobby_id, message, exclude_ws=exclude_ws)

    async with command_ws_lock:
        host_sockets = list(lobby_bridge_websockets.get(lobby_id, set()))
    dead_hosts = []
    for ws in host_sockets:
        if ws is exclude_ws:
            continue
        try:
            await ws.send_json(message)
        except Exception:
            dead_hosts.append(ws)
    if dead_hosts:
        async with command_ws_lock:
            for ws in dead_hosts:
                lobby_bridge_websockets[lobby_id].discard(ws)
                bridge_websockets.discard(ws)


async def notify_virtual_player_created(lobby_id: int, player: VirtualPlayer) -> None:
    """Notify browser clients and connected desktop hosts about a new virtual player."""
    # Keep any running server-side VirtualWorld in sync
    world = active_virtual_worlds.get(lobby_id)
    if world is not None:
        world.add_player(player.namespace, player.x, player.y, player.yaw, player.color)

    message = {
        "type": "virtual_player_created",
        "lobby_id": lobby_id,
        "player": {
            "id": player.id,
            "namespace": player.namespace,
            "name": player.name,
            "x": player.x,
            "y": player.y,
            "z": player.z,
            "yaw": player.yaw,
            "color": player.color,
        },
    }
    await _broadcast_to_lobby_and_hosts(lobby_id, message)


async def notify_virtual_player_deleted(lobby_id: int, namespace: str) -> None:
    """Notify browser clients and connected desktop hosts about a deleted virtual player."""
    world = active_virtual_worlds.get(lobby_id)
    if world is not None:
        world.remove_player(namespace)

    message = {
        "type": "virtual_player_deleted",
        "lobby_id": lobby_id,
        "namespace": namespace,
    }
    await _broadcast_to_lobby_and_hosts(lobby_id, message)


# -----------------------------------------------------------------------------
# Virtual World WebSocket Helper Functions
# -----------------------------------------------------------------------------


async def send_world_state(websocket: WebSocket, lobby_id: int) -> None:
    """Send full world state to a client."""
    async with AsyncSessionLocal() as session:
        elements_result = await session.execute(
            select(VirtualWorldElement)
            .where(VirtualWorldElement.lobby_id == lobby_id)
            .order_by(VirtualWorldElement.created_at)
        )
        elements = elements_result.scalars().all()

        players_result = await session.execute(
            select(VirtualPlayer)
            .where(VirtualPlayer.lobby_id == lobby_id)
            .where(VirtualPlayer.is_deleted.is_(False))
            .order_by(VirtualPlayer.created_at)
        )
        players = players_result.scalars().all()

    message = {
        "type": "world_state",
        "lobby_id": lobby_id,
        "elements": [
            {
                "id": e.id,
                "element_type": e.element_type,
                "x": e.x,
                "y": e.y,
                "z": e.z,
                "width": e.width,
                "height": e.height,
                "depth": e.depth,
                "rotation": e.rotation,
                "data": e.data,
            }
            for e in elements
        ],
        "players": [
            {
                "id": p.id,
                "namespace": p.namespace,
                "name": p.name,
                "x": p.x,
                "y": p.y,
                "z": p.z,
                "yaw": p.yaw,
                "color": p.color,
            }
            for p in players
        ],
    }
    await websocket.send_json(message)


async def create_virtual_element(lobby_id: int, message: dict) -> Optional[VirtualWorldElement]:
    """Create a new virtual world element from WebSocket message."""
    try:
        async with AsyncSessionLocal() as session:
            element = VirtualWorldElement(
                lobby_id=lobby_id,
                element_type=message.get("element_type", "wall"),
                x=float(message.get("x", 0)),
                y=float(message.get("y", 0)),
                z=float(message.get("z", 0)),
                width=message.get("width"),
                height=message.get("height"),
                depth=message.get("depth"),
                rotation=float(message.get("rotation", 0)),
                data=message.get("data"),
                created_by=message.get("created_by"),
            )
            session.add(element)
            await session.commit()
            await session.refresh(element)
            return element
    except Exception as e:
        logger.error("Failed to create virtual element: %s", e)
        return None


async def update_virtual_element(lobby_id: int, message: dict) -> Optional[VirtualWorldElement]:
    """Update an existing virtual world element."""
    element_id = message.get("element_id")
    if not element_id:
        return None

    try:
        async with AsyncSessionLocal() as session:
            element = await session.get(VirtualWorldElement, element_id)
            if not element or element.lobby_id != lobby_id:
                return None

            if "x" in message:
                element.x = float(message["x"])
            if "y" in message:
                element.y = float(message["y"])
            if "z" in message:
                element.z = float(message["z"])
            if "width" in message:
                element.width = message["width"]
            if "height" in message:
                element.height = message["height"]
            if "depth" in message:
                element.depth = message["depth"]
            if "rotation" in message:
                element.rotation = float(message["rotation"])
            if "data" in message:
                element.data = message["data"]

            await session.commit()
            await session.refresh(element)
            return element
    except Exception as e:
        logger.error("Failed to update virtual element: %s", e)
        return None


async def remove_virtual_element(lobby_id: int, element_id: int) -> bool:
    """Remove a virtual world element."""
    if not element_id:
        return False

    try:
        async with AsyncSessionLocal() as session:
            element = await session.get(VirtualWorldElement, element_id)
            if not element or element.lobby_id != lobby_id:
                return False

            await session.delete(element)
            await session.commit()
            return True
    except Exception as e:
        logger.error("Failed to remove virtual element: %s", e)
        return False


async def broadcast_world_element_change(
    lobby_id: int,
    change_type: str,
    element: VirtualWorldElement,
    exclude_ws: Optional[WebSocket] = None,
) -> None:
    """Broadcast element change to all lobby subscribers and connected desktop hosts."""
    message = {
        "type": change_type,
        "lobby_id": lobby_id,
        "element": {
            "id": element.id,
            "element_type": element.element_type,
            "x": element.x,
            "y": element.y,
            "z": element.z,
            "width": element.width,
            "height": element.height,
            "depth": element.depth,
            "rotation": element.rotation,
            "data": element.data,
        },
    }
    await _broadcast_to_lobby_and_hosts(lobby_id, message, exclude_ws=exclude_ws)


async def broadcast_world_element_removed(
    lobby_id: int,
    element_id: int,
    exclude_ws: Optional[WebSocket] = None,
) -> None:
    """Broadcast element removal to all lobby subscribers and connected desktop hosts."""
    message = {
        "type": "element_removed",
        "lobby_id": lobby_id,
        "element_id": element_id,
    }
    await _broadcast_to_lobby_and_hosts(lobby_id, message, exclude_ws=exclude_ws)


async def update_virtual_player_state(
    lobby_id: int,
    message: dict,
    exclude_ws: Optional[WebSocket] = None,
) -> None:
    """Update virtual player position and broadcast to subscribers."""
    namespace = message.get("namespace")
    if not namespace:
        return

    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(VirtualPlayer)
                .where(VirtualPlayer.namespace == namespace)
                .where(VirtualPlayer.lobby_id == lobby_id)
                .where(VirtualPlayer.is_deleted.is_(False))
            )
            player = result.scalar_one_or_none()
            if not player:
                return

            if "x" in message and message["x"] is not None:
                player.x = float(message["x"])
            if "y" in message and message["y"] is not None:
                player.y = float(message["y"])
            if "z" in message and message["z"] is not None:
                player.z = float(message["z"])
            if "yaw" in message and message["yaw"] is not None:
                player.yaw = float(message["yaw"])

            await session.commit()

        # Broadcast player state to lobby subscribers and other desktop hosts
        state_message = {
            "type": "player_state",
            "lobby_id": lobby_id,
            "namespace": namespace,
            "x": message.get("x"),
            "y": message.get("y"),
            "z": message.get("z"),
            "yaw": message.get("yaw"),
        }
        await _broadcast_to_lobby_and_hosts(lobby_id, state_message, exclude_ws=exclude_ws)
    except Exception as e:
        logger.error("Failed to update virtual player state: %s", e)


# --- Internal virtual-lobby game: lifecycle helpers ------------------------
VIRTUAL_SPAWN_HALF_EXTENT = 6.0  # players spawn within [-6, 6] world units


# Active root CapabilityBundle instances per lobby (`lobby:<id>`)
lobby_bundles: Dict[int, CapabilityBundle] = {}


def _ensure_lobby_core_capabilities(
    lobby_id: int,
    spawn_enabled: bool,
    is_virtual: Optional[bool] = None,
    lobby_name: Optional[str] = None,
) -> None:
    """Express `lobby:<id>` itself as a root composite capability bundled from sub-handlers."""
    root = lobby_root_path(lobby_id)
    existing_val = (capability_broker.facts.get(root) or {}).get("value")
    if is_virtual is None:
        if isinstance(existing_val, dict) and "is_virtual" in existing_val:
            is_virtual = bool(existing_val["is_virtual"])
        else:
            is_virtual = bool(spawn_enabled)

    bundle = lobby_bundles.get(lobby_id)
    if bundle is None:
        bundle = CapabilityBundle(capability_broker, root)
        lobby_bundles[lobby_id] = bundle

    root_val: dict = {
        "lobby_id": lobby_id,
        "is_virtual": is_virtual,
    }
    if lobby_name:
        root_val["name"] = lobby_name
    elif isinstance(existing_val, dict) and existing_val.get("name"):
        root_val["name"] = existing_val["name"]

    # Declare/update root composite lobby:<id> manifest (requires sub-capabilities)
    bundle.declare_root(
        make_lobby_manifest(is_virtual=is_virtual, allow_spawn=spawn_enabled),
        value=root_val,
    )

    # Always ensure audio/route and service/publish sub-capabilities are registered
    if "manifest" not in (capability_broker.facts.get(lobby_cap_path(lobby_id, AUDIO_ROUTE_CREATE)) or {}):
        bundle.add_subhandler(AUDIO_ROUTE_CREATE, AUDIO_ROUTE_MANIFEST)
    if "manifest" not in (capability_broker.facts.get(lobby_cap_path(lobby_id, SERVICE_PUBLISH)) or {}):
        bundle.add_subhandler(SERVICE_PUBLISH, SERVICE_PUBLISH_MANIFEST)

    if is_virtual or spawn_enabled:
        if "manifest" not in (capability_broker.facts.get(lobby_cap_path(lobby_id, WORLD_ELEMENT_CREATE)) or {}):
            bundle.add_subhandler(WORLD_ELEMENT_CREATE, WORLD_ELEMENT_CREATE_MANIFEST)
        capability_broker.set_lobby_capability(
            lobby_id,
            SPAWN_PLAYER,
            SPAWN_MANIFEST if spawn_enabled else None,
        )
        # Ensure a simulation renderer is present (API raycast fallback if no desktop host owns it)
        if lobby_cap_path(lobby_id, SIM_RENDERER) not in capability_broker.facts:
            bundle.add_subhandler(SIM_RENDERER, SIM_RENDERER_MANIFEST, value={"active": False})
    else:
        # Robot lobbies don't spawn virtual players; robots/bridge is proved only when a bridge connects
        if lobby_cap_path(lobby_id, SPAWN_PLAYER) in capability_broker.facts:
            capability_broker.set_lobby_capability(lobby_id, SPAWN_PLAYER, None)


async def _sync_lobby_spawn_capability(
    lobby_id: int,
    enabled: bool,
    is_virtual: Optional[bool] = None,
    lobby_name: Optional[str] = None,
) -> None:
    """Declare or retract lobby:<id>/player/spawn (and root lobby bundle) in the broker."""
    _ensure_lobby_core_capabilities(lobby_id, enabled, is_virtual=is_virtual, lobby_name=lobby_name)


async def _sync_all_lobby_spawn_capabilities() -> None:
    """Populate lobby root capability bundles from DB on startup."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Lobby).where(Lobby.is_deleted.is_(False)))
        lobbies = result.scalars().all()
    for lobby in lobbies:
        enabled = bool("spawn_player" in (lobby.game_listeners or []))
        _ensure_lobby_core_capabilities(
            lobby.id,
            enabled,
            is_virtual=lobby.is_virtual,
            lobby_name=lobby.name,
        )


def _element_to_dict(element: VirtualWorldElement) -> dict:
    return {
        "id": element.id,
        "element_type": element.element_type,
        "x": element.x,
        "y": element.y,
        "z": element.z,
        "width": element.width,
        "height": element.height,
        "depth": element.depth,
        "rotation": element.rotation,
        "data": element.data,
    }


async def _handle_spawn_player_cap_goal(lobby_id: int, writer: str, body: Any, goal_hash: str) -> None:
    """Capability provider for lobby:<id>/player/spawn (LINEAR + FRESH + STRUCT)."""
    if not isinstance(body, dict):
        body = {}
    name = str(body.get("name") or "Player")
    color = str(body.get("color") or "#3b82f6")
    player = await create_virtual_player_ws(lobby_id, name, color)
    if not player:
        logger.warning("cap: spawn_player goal failed for lobby %s", lobby_id)
        return
    player_dict = {
        "id": player.id,
        "namespace": player.namespace,
        "name": player.name,
        "x": player.x,
        "y": player.y,
        "z": player.z,
        "yaw": player.yaw,
        "color": player.color,
    }
    # Emit FRESH spawn witness (for provenance matching) AND persistent player entity fact
    capability_broker.make_lobby_proof(
        lobby_id,
        f"player/spawns/{player.namespace}",
        {
            "value": player_dict,
            "provenance": {"goal": goal_hash, "writer": writer},
        },
    )
    capability_broker.make_lobby_proof(
        lobby_id,
        f"{PLAYERS_COLLECTION}/{player.namespace}",
        {
            "manifest": PLAYER_ENTITY_MANIFEST,
            "value": player_dict,
            "provenance": {"goal": goal_hash, "writer": writer},
        },
    )
    await notify_virtual_player_created(lobby_id, player)
    logger.info("cap: spawned virtual player %s in lobby %d (goal=%s)", player.namespace, lobby_id, goal_hash[:12])


async def _handle_player_mutate_cap_goal(path: str, writer: str, body: Any, goal_hash: str) -> None:
    """Capability provider for lobby:<id>/players/<ns> (update pose or tombstone to delete)."""
    parts = path.split("/")
    if len(parts) < 3 or not parts[0].startswith("lobby:"):
        return
    lobby_id = int(parts[0][len("lobby:"):])
    namespace = parts[2]
    if not isinstance(body, dict):
        return
    if body.get("tombstone"):
        deleted_lobby = await delete_virtual_player_ws(namespace, lobby_id)
        if deleted_lobby == lobby_id:
            capability_broker.emit_proof(
                path,
                {"tombstone": True, "provenance": {"goal": goal_hash, "writer": writer}},
            )
            await notify_virtual_player_deleted(lobby_id, namespace)
            logger.info("cap: deleted virtual player %s in lobby %d", namespace, lobby_id)
    else:
        await update_virtual_player_state(lobby_id, {**body, "namespace": namespace})
        capability_broker.emit_proof(
            path,
            {"value": {"namespace": namespace, **body}, "provenance": {"goal": goal_hash, "writer": writer}},
        )


async def _handle_world_element_create_cap_goal(lobby_id: int, writer: str, body: Any, goal_hash: str) -> None:
    """Capability provider for lobby:<id>/world/element/create (LINEAR + FRESH + STRUCT)."""
    if not isinstance(body, dict):
        return
    element = await create_virtual_element(lobby_id, {**body, "created_by": writer})
    if not element:
        return
    await _sync_active_virtual_world_elements(lobby_id)
    el_dict = _element_to_dict(element)
    capability_broker.make_lobby_proof(
        lobby_id,
        f"{WORLD_ELEMENTS_COLLECTION}/{element.id}",
        {
            "manifest": WORLD_ELEMENT_MANIFEST,
            "value": el_dict,
            "provenance": {"goal": goal_hash, "writer": writer},
        },
    )
    await broadcast_world_element_change(lobby_id, "element_added", element)


async def _handle_world_element_mutate_cap_goal(path: str, writer: str, body: Any, goal_hash: str) -> None:
    """Capability provider for lobby:<id>/world/elements/<id> (patch or tombstone)."""
    parts = path.split("/")
    if len(parts) < 4 or not parts[0].startswith("lobby:"):
        return
    lobby_id = int(parts[0][len("lobby:"):])
    try:
        element_id = int(parts[3])
    except ValueError:
        return
    if not isinstance(body, dict):
        return
    if body.get("tombstone"):
        if await remove_virtual_element(lobby_id, element_id):
            await _sync_active_virtual_world_elements(lobby_id)
            capability_broker.emit_proof(
                path,
                {"tombstone": True, "provenance": {"goal": goal_hash, "writer": writer}},
            )
            await broadcast_world_element_removed(lobby_id, element_id)
    else:
        element = await update_virtual_element(lobby_id, {"element_id": element_id, **body})
        if element:
            await _sync_active_virtual_world_elements(lobby_id)
            capability_broker.emit_proof(
                path,
                {
                    "value": _element_to_dict(element),
                    "provenance": {"goal": goal_hash, "writer": writer},
                },
            )
            await broadcast_world_element_change(lobby_id, "element_updated", element)


capability_broker.register_lobby_provider(SPAWN_PLAYER, _handle_spawn_player_cap_goal)
capability_broker.register_lobby_provider(WORLD_ELEMENT_CREATE, _handle_world_element_create_cap_goal)
capability_broker.register_provider(f"lobby:*/{WORLD_ELEMENTS_COLLECTION}/*", _handle_world_element_mutate_cap_goal)
capability_broker.register_provider(f"lobby:*/{PLAYERS_COLLECTION}/*", _handle_player_mutate_cap_goal)


async def _load_wall_dicts(session: AsyncSession, lobby_id: int) -> list[dict]:
    """Load a lobby's world elements as plain dicts for VirtualWorld."""
    result = await session.execute(
        select(VirtualWorldElement).where(VirtualWorldElement.lobby_id == lobby_id)
    )
    return [
        {
            "id": e.id,
            "element_type": e.element_type,
            "x": e.x,
            "y": e.y,
            "width": e.width,
            "height": e.height,
            "rotation": e.rotation,
            "data": e.data,
        }
        for e in result.scalars().all()
    ]


async def _handle_virtual_fruit_collected_db(lobby_id: int, element_id: Optional[int]) -> None:
    """Remove a collected fruit element from DB and notify subscribers."""
    if element_id is not None and element_id > 0:
        if await remove_virtual_element(lobby_id, element_id):
            await broadcast_world_element_removed(lobby_id, element_id)


def _make_virtual_world_for_lobby(lobby_id: int) -> VirtualWorld:
    """Construct a server-side VirtualWorld wired to capabilities + telemetry."""

    def _on_fruit(lid: int, ns: str, element_id: Optional[int], new_score: int) -> None:
        capability_broker.emit_local_proof(
            ns,
            GAME_SCORE,
            {
                "value": new_score,
                "citation": {"collected_element_id": element_id, "kind": "fruit"},
            },
        )
        if element_id is not None and element_id > 0:
            asyncio.ensure_future(_handle_virtual_fruit_collected_db(lid, element_id))

    def _on_nearby_note(ns: str, text_val: Optional[str], element_id: Optional[int]) -> None:
        evidence: dict = {"value": {"text": text_val} if text_val else None}
        if element_id is not None:
            evidence["citation"] = {"element_id": element_id}
        capability_broker.emit_local_proof(ns, GAME_NEARBY_NOTE, evidence)

    editor_sends: dict[tuple[WebSocket, str], asyncio.Task] = {}

    async def send_pose(ws: WebSocket, pose: dict) -> None:
        try:
            await asyncio.wait_for(ws.send_json(pose), timeout=1)
        except (TimeoutError, WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            editor_sends.pop((ws, pose["namespace"]), None)

    def _on_telemetry(ns: str, tel: dict) -> None:
        _relay_telemetry_to_browsers(ns, json.dumps(tel))
        pose = {**tel, "type": "player_state", "lobby_id": lobby_id, "namespace": ns, "z": 0}
        for ws in lobby_bridge_websockets.get(lobby_id, set()) & world_editor_sockets:
            if (ws, ns) not in editor_sends:
                editor_sends[(ws, ns)] = asyncio.create_task(send_pose(ws, pose))

    return VirtualWorld(
        lobby_id,
        on_fruit_collected=_on_fruit,
        on_telemetry=_on_telemetry,
        on_nearby_note_changed=_on_nearby_note,
    )


async def _handle_virtual_game_cap_goal(
    world: VirtualWorld,
    robot_id: str,
    path: str,
    writer: str,
    body: Any,
    goal_hash: str,
) -> None:
    """Local capability provider for server-side VirtualWorld gameplay actions."""
    if path == cap_path(robot_id, GAME_COLLECT):
        res = world.collect_nearest_fruit(robot_id, max_dist=1.8)
        if res is not None:
            el_id, new_score = res
            witness_id = str(el_id) if el_id is not None else goal_hash[:12]
            capability_broker.emit_local_proof(
                robot_id,
                f"game/collects/{witness_id}",
                {
                    "value": {"collected": True, "element_id": el_id, "score": new_score},
                    "provenance": {"goal": goal_hash, "writer": writer},
                },
            )
        else:
            p = world.players.get(robot_id)
            capability_broker.emit_local_proof(
                robot_id,
                f"game/collects/{goal_hash[:12]}",
                {
                    "value": {"collected": False, "score": p.score if p else 0},
                    "provenance": {"goal": goal_hash, "writer": writer},
                },
            )
    elif path == cap_path(robot_id, GAME_DROP_NOTE):
        p = world.players.get(robot_id)
        if p is None:
            return
        note_text = ""
        if isinstance(body, dict):
            note_text = str(body.get("text") or "").strip()
        elif isinstance(body, str):
            note_text = body.strip()
        if not note_text:
            note_text = "Note"
        element = await create_virtual_element(
            world.lobby_id,
            {
                "element_type": "note",
                "x": p.x,
                "y": p.y,
                "z": 0.5,
                "width": 0.5,
                "height": 0.5,
                "rotation": 0.0,
                "data": json.dumps({"text": note_text}),
                "created_by": writer,
            },
        )
        if element is not None:
            await _sync_active_virtual_world_elements(world.lobby_id)
            await broadcast_world_element_change(world.lobby_id, "element_added", element)
            capability_broker.emit_local_proof(
                robot_id,
                f"game/drop_notes/{element.id}",
                {
                    "value": {"element_id": element.id, "text": note_text, "x": element.x, "y": element.y},
                    "provenance": {"goal": goal_hash, "writer": writer},
                },
            )


def _register_virtual_game_capabilities(world: VirtualWorld, robot_id: str) -> None:
    """Register local capability provider and declare gameplay manifests for a virtual player."""
    p = world.players.get(robot_id)

    async def _provider(path: str, writer: str, body: Any, goal_hash: str) -> None:
        await _handle_virtual_game_cap_goal(world, robot_id, path, writer, body, goal_hash)

    map_id = world.spatial_map()["map_id"]
    manifest = {"mode": "PERSISTENT", "key": "CONST", "readOnly": True}
    capability_broker.declare_local_capability(robot_id, "navigation/map", manifest, world.spatial_map())
    capability_broker.declare_local_capability(robot_id, "ui/minimap",
        {**manifest, "requires": [cap_path(robot_id, "navigation/map")]},
        {"map_id": map_id, "requested": True})
    capability_broker.declare_local_capability(robot_id, "navigation/waypoint",
        {**manifest, "requires": [cap_path(robot_id, "navigation/map")]},
        {"map_id": map_id, "inputs": ["map", "camera"]})
    dependencies = ("camera/stream", "motion/drive", "perception/scene_depth", "perception/object_detection")
    status = {"mode": "PERSISTENT", "key": "CONST", "schema": {"type": "BOOL"}, "readOnly": True}
    for suffix in dependencies:
        capability_broker.declare_local_capability(robot_id, suffix, status, True)
    capability_broker.declare_local_capability(robot_id, "navigation/aim_point", {
        **status, "description": "Drive to a point in the camera view",
        "requires": [cap_path(robot_id, suffix) for suffix in dependencies],
    }, {"ready": True})
    capability_broker.register_local_provider(robot_id, _provider)
    capability_broker.declare_local_capability(
        robot_id, GAME_SCORE, GAME_SCORE_MANIFEST, p.score if p else 0
    )
    capability_broker.declare_local_capability(
        robot_id,
        GAME_NEARBY_NOTE,
        GAME_NEARBY_NOTE_MANIFEST,
        {"text": p.nearby_note} if (p and p.nearby_note) else None,
    )
    capability_broker.declare_local_capability(
        robot_id, GAME_COLLECT, GAME_COLLECT_MANIFEST, None
    )
    capability_broker.declare_local_capability(
        robot_id, GAME_DROP_NOTE, GAME_DROP_NOTE_MANIFEST, None
    )


async def _sync_active_virtual_world_elements(lobby_id: int) -> None:
    """Refresh walls/props in a running server-side VirtualWorld after DB edits."""
    world = active_virtual_worlds.get(lobby_id)
    if world is None:
        return
    async with AsyncSessionLocal() as session:
        elements = await _load_wall_dicts(session, lobby_id)
    world.set_walls_from_elements(elements, use_default_if_empty=False)
    for ns in world.players:
        capability_broker.emit_local_proof(ns, "navigation/map", {"value": world.spatial_map()})


async def _random_spawn_for_lobby(session: AsyncSession, lobby_id: int) -> tuple[float, float, float]:
    """Pick a random (x, y, yaw) that isn't inside a wall. Used on player create."""
    tmp = VirtualWorld(lobby_id)
    tmp.set_walls_from_elements(await _load_wall_dicts(session, lobby_id), use_default_if_empty=False)
    for _ in range(30):
        x = float(np.random.uniform(-VIRTUAL_SPAWN_HALF_EXTENT, VIRTUAL_SPAWN_HALF_EXTENT))
        y = float(np.random.uniform(-VIRTUAL_SPAWN_HALF_EXTENT, VIRTUAL_SPAWN_HALF_EXTENT))
        if not tmp._blocked(x, y):
            return x, y, float(np.random.uniform(-np.pi, np.pi))
    return 0.0, 0.0, 0.0


async def owner_render_membership(session: AsyncSession, owner_id: int) -> bool:
    subscription = await session.scalar(select(UserSubscription.id).where(
        UserSubscription.user_id == owner_id, UserSubscription.plan_id == DEFAULT_SUBSCRIPTION_PLAN_ID,
        UserSubscription.status == "active", or_(UserSubscription.current_period_end.is_(None),
        UserSubscription.current_period_end > datetime.utcnow())).limit(1))
    return subscription is not None


async def hosting_style(session, owner_id, value):
    if value=="website": return value
    if value in ("remote", "dom", "screen", "ros", "raycast"):
        return "remote"  # Also accept payloads from earlier dashboard versions.
    if value != SERVER_MAP:
        raise HTTPException(422, "Unknown lobby hosting option")
    if not await owner_render_membership(session, owner_id):
        raise HTTPException(402, RENDER_MEMBERSHIP_MESSAGE)
    return SERVER_MAP


async def can_render_lobby(session: AsyncSession, lobby_id: int) -> bool:
    lobby = await session.get(Lobby, lobby_id)
    return bool(lobby and not lobby.is_deleted and lobby.game_style == SERVER_MAP and
                await owner_render_membership(session, lobby.owner_id))


RENDER_MEMBERSHIP_MESSAGE = ("Server rendering requires the lobby owner's active On-Demand Membership. "
                             "You can render player cameras in desktop Map Studio for free.")


async def expire_unsubscribed_renderers():
    if not virtual_ns_world:
        return
    async with AsyncSessionLocal() as session:
        for lid in {w.lobby_id for w in virtual_ns_world.values()}:
            if not await can_render_lobby(session, lid):
                for ns, world in list(virtual_ns_world.items()):
                    if world.lobby_id == lid:
                        await teardown_virtual_source(ns)


async def ensure_virtual_source(robot_id: str) -> bool:
    """If robot_id is a virtual player and no external host is connected, start server-side rendering.

    Registers a server-generated camera track into robot_incoming_tracks so the
    existing Hop 2 relay path streams it like a forwarder. Returns True when a
    virtual source is active for this namespace. A connected desktop virtual-lobby
    host or real forwarder track always takes precedence over the internal game.
    """
    existing_world = virtual_ns_world.get(robot_id)
    if existing_world:
        async with AsyncSessionLocal() as session:
            if await can_render_lobby(session, existing_world.lobby_id):
                return True
        await teardown_virtual_source(robot_id)
        raise HTTPException(status_code=402, detail=RENDER_MEMBERSHIP_MESSAGE)
    if robot_id in robot_incoming_tracks:
        return False
    async with virtual_world_lock:
        if robot_id in virtual_ns_world:
            return True
        if robot_id in robot_incoming_tracks:
            return False
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(VirtualPlayer).where(
                    VirtualPlayer.namespace == robot_id,
                    VirtualPlayer.is_deleted.is_(False),
                )
            )
            player = result.scalar_one_or_none()
            if player is None:
                return False
            lobby_id = player.lobby_id

            # If an external desktop host / bridge is connected for this lobby,
            # let it produce the Hop 1 WebRTC track instead of hijacking with raycast.
            async with command_ws_lock:
                has_external_host = bool(lobby_bridge_websockets.get(lobby_id, set()) - world_editor_sockets)
            if has_external_host:
                logger.info(
                    "External host connected for lobby %s; deferring %s stream to desktop host",
                    lobby_id,
                    robot_id,
                )
                return False

            lobby = await session.get(Lobby, lobby_id)
            if not lobby or lobby.game_style != SERVER_MAP:
                return False
            if not await can_render_lobby(session, lobby_id):
                raise HTTPException(status_code=402, detail=RENDER_MEMBERSHIP_MESSAGE)

            world = active_virtual_worlds.get(lobby_id)
            if world is None:
                world = _make_virtual_world_for_lobby(lobby_id)
                world.set_walls_from_elements(
                    await _load_wall_dicts(session, lobby_id),
                    use_default_if_empty=False,
                )
                # Load all active players in this lobby so players can see each other
                all_players_res = await session.execute(
                    select(VirtualPlayer).where(
                        VirtualPlayer.lobby_id == lobby_id,
                        VirtualPlayer.is_deleted.is_(False),
                    )
                )
                for vp in all_players_res.scalars().all():
                    world.add_player(vp.namespace, vp.x, vp.y, vp.yaw, vp.color)
                world.start()
                active_virtual_worlds[lobby_id] = world
                logger.info("VirtualWorld started for lobby %s (%d walls, %d players)",
                            lobby_id, len(world.walls), len(world.players))
            world.add_player(robot_id, player.x, player.y, player.yaw, player.color)
            world.active_streams.add(robot_id)
        # No robot audio track: virtual bots are silent; browser group audio is unaffected.
        robot_incoming_tracks[robot_id] = RaycastCameraTrack(world, robot_id)
        virtual_ns_world[robot_id] = world
        capability_broker.emit_proof(lobby_cap_path(lobby_id, SIM_RENDERER), {
            "manifest": SIM_RENDERER_MANIFEST, "value": {"provider":"api_raycast", "active":True}})
        _register_virtual_game_capabilities(world, robot_id)
        logger.info("Virtual source active for %s (lobby %s)", robot_id, world.lobby_id)
        return True


async def teardown_virtual_source(robot_id: str) -> None:
    """Persist a virtual player's pose and stop its world if no streams remain."""
    async with virtual_world_lock:
        world = virtual_ns_world.pop(robot_id, None)
        if world is None:
            return
        world.set_command(robot_id, 0.0, 0.0)
        snap = world.snapshot_player(robot_id)
        world.active_streams.discard(robot_id)
        track = robot_incoming_tracks.get(robot_id)
        if isinstance(track, RaycastCameraTrack):
            track.stop()
            robot_incoming_tracks.pop(robot_id, None)
        capability_broker.clear_local_provider(robot_id)
        lobby_id = world.lobby_id
        if not world.active_streams:
            world.stop()
            active_virtual_worlds.pop(lobby_id, None)
            logger.info("VirtualWorld stopped for lobby %s", lobby_id)
    if snap is not None:
        x, y, yaw = snap
        await update_virtual_player_state(lobby_id, {"namespace": robot_id, "x": x, "y": y, "yaw": yaw})
        logger.info("Persisted virtual player %s pose (%.2f, %.2f, %.2f)", robot_id, x, y, yaw)


@app.get("/api/bots")
async def list_bots(
    lobby_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    query = (
        select(Bot)
        .options(selectinload(Bot.lobby).selectinload(Lobby.owner))
        .order_by(Bot.created_at.desc())
        .where(Bot.is_deleted.is_(False))
        .where(Bot.lobby.has(Lobby.is_deleted.is_(False)))
    )
    if lobby_id is not None:
        query = query.where(Bot.lobby_id == lobby_id)
    result = await session.execute(query)
    bots = result.scalars().all()
    return {"items": [bot_to_out(bot) for bot in bots]}


@app.post("/api/bots", response_model=BotOut)
async def create_bot(
    payload: BotCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BotOut:
    lobby_result = await session.execute(
        select(Lobby).options(selectinload(Lobby.owner)).where(Lobby.id == payload.lobby_id)
    )
    lobby = lobby_result.scalar_one_or_none()
    if not lobby:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can register bots")
    normalized_namespace = payload.ros_namespace.strip()
    existing = await session.execute(
        select(Bot).where(Bot.ros_namespace == normalized_namespace, Bot.lobby_id == lobby.id)
    )
    bot = existing.scalar_one_or_none()
    if bot and not bot.is_deleted:
        raise HTTPException(status_code=400, detail="ROS namespace already registered in this lobby")
    if bot and bot.is_deleted:
        bot.name = payload.name.strip()
        bot.description = payload.description
        bot.lobby_id = lobby.id
        bot.is_deleted = False
    else:
        bot = Bot(
            name=payload.name.strip(),
            ros_namespace=normalized_namespace,
            description=payload.description,
            lobby_id=lobby.id,
        )
        session.add(bot)
    await session.commit()
    await session.refresh(bot)
    bot.lobby = lobby
    return bot_to_out(bot)


@app.patch("/api/bots/{bot_id}", response_model=BotOut)
async def update_bot(
    bot_id: int,
    payload: BotUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BotOut:
    bot = await session.get(Bot, bot_id)
    if not bot or bot.is_deleted:
        raise HTTPException(status_code=404, detail="Bot not found")
    lobby = await session.get(Lobby, bot.lobby_id)
    if not lobby or lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can update bots")
    if payload.name is not None:
        bot.name = payload.name.strip()
    if payload.description is not None:
        bot.description = payload.description
    if payload.ros_namespace is not None:
        new_ns = payload.ros_namespace.strip()
        if new_ns != bot.ros_namespace:
            existing = await session.execute(
                select(Bot).where(Bot.ros_namespace == new_ns, Bot.lobby_id == bot.lobby_id)
            )
            ns_bot = existing.scalar_one_or_none()
            if ns_bot and ns_bot.id != bot.id:
                raise HTTPException(status_code=400, detail="ROS namespace already registered in this lobby")
            bot.ros_namespace = new_ns
    await session.commit()
    await session.refresh(bot)
    bot.lobby = lobby
    return bot_to_out(bot)


@app.delete("/api/bots/{bot_id}")
async def delete_bot(
    bot_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    bot = await session.get(Bot, bot_id)
    if not bot or bot.is_deleted:
        raise HTTPException(status_code=404, detail="Bot not found")
    lobby = await session.get(Lobby, bot.lobby_id)
    if not lobby or lobby.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the lobby owner can delete bots")
    bot.is_deleted = True
    await session.commit()
    return {"status": "deleted"}


@app.post("/api/internal/lobbies/{lobby_name}/online")
async def register_lobby_online(
    lobby_name: str,
    payload: LobbyOnlineRequest,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(Lobby).options(selectinload(Lobby.bots)).where(Lobby.name == lobby_name)
    result = await session.execute(stmt)
    lobby = result.scalar_one_or_none()
    if lobby is None or lobby.is_deleted:
        raise HTTPException(status_code=404, detail="Lobby not found")
    if lobby.access_key != payload.access_key:
        raise HTTPException(status_code=403, detail="Invalid lobby key")
    for bot in lobby.bots:
        update_robot_heartbeat(bot.ros_namespace)
    return {"status": "acknowledged", "lobby": lobby_name}


def user_to_out(user: User) -> UserOut:
    return UserOut(id=user.id, email=user.email)


def create_token_response(user: User) -> TokenResponse:
    token = create_access_token({"sub": str(user.id)})
    return TokenResponse(access_token=token, token_type="bearer", user=user_to_out(user))


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return pwd_context.verify(password, password_hash)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + (
        expires_delta
        if expires_delta
        else timedelta(minutes=settings.access_token_expire_minutes)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.secret_key, algorithm=ALGORITHM)


def lobby_to_out(lobby: Lobby, current_user: User) -> LobbyOut:
    owner_email = lobby.owner.email if lobby.owner else ""
    key = lobby.access_key if lobby.owner_id == current_user.id else None
    bots = getattr(lobby, "bots", []) or []
    active_bots = [bot for bot in bots if not getattr(bot, "is_deleted", False)]
    bot_count = len(active_bots)
    bot_namespaces = [bot.ros_namespace for bot in active_bots]
    is_owner = lobby.owner_id == current_user.id
    # Check if this lobby has an active ros-bridge command websocket connection
    ros_connected = lobby.id in connected_lobby_ids
    return LobbyOut(
        id=lobby.id,
        name=lobby.name,
        description=lobby.description,
        access_key=key,
        owner_email=owner_email,
        created_at=lobby.created_at,
        is_public=bool(lobby.is_public),
        is_virtual=bool(getattr(lobby, "is_virtual", False)),
        robot_preset=bool(lobby.robot_preset),
        game_style=getattr(lobby, "game_style", "remote") or "remote",
        game_listeners=list(getattr(lobby, "game_listeners", []) or []),
        is_deleted=bool(lobby.is_deleted),
        is_owner=is_owner,
        bot_count=bot_count,
        bot_namespaces=bot_namespaces,
        ros_connected=ros_connected,
        published_capabilities=capability_broker.list_lobby_services(lobby.id),
        billing_summary=lobby_billing_summaries.get(lobby.id),
    )


def lobby_detail_to_out(lobby: Lobby, current_user: User) -> LobbyDetailOut:
    base = lobby_to_out(lobby, current_user)
    bots = [bot_to_out(bot) for bot in getattr(lobby, "bots", []) if not bot.is_deleted]
    virtual_players = [
        virtual_player_to_out(vp)
        for vp in getattr(lobby, "virtual_players", [])
        if not vp.is_deleted
    ]
    data = base.model_dump()
    data["bots"] = bots
    data["virtual_players"] = virtual_players
    data["ui_controls"] = list((lobby_resolved_routes.get(lobby.id) or {}).get("ui_controls") or [])
    return LobbyDetailOut(**data)


def virtual_player_to_out(player: VirtualPlayer) -> VirtualPlayerOut:
    return VirtualPlayerOut(
        id=player.id,
        lobby_id=player.lobby_id,
        namespace=player.namespace,
        name=player.name,
        x=player.x,
        y=player.y,
        z=player.z,
        yaw=player.yaw,
        color=player.color,
        created_at=player.created_at,
        is_deleted=bool(player.is_deleted),
    )


def virtual_element_to_out(element: VirtualWorldElement) -> VirtualWorldElementOut:
    return VirtualWorldElementOut(
        id=element.id,
        lobby_id=element.lobby_id,
        element_type=element.element_type,
        x=element.x,
        y=element.y,
        z=element.z,
        width=element.width,
        height=element.height,
        depth=element.depth,
        rotation=element.rotation,
        data=element.data,
        created_at=element.created_at,
        created_by=element.created_by,
    )


def bot_to_out(bot: Bot) -> BotOut:
    lobby = bot.lobby
    owner_email = lobby.owner.email if lobby and lobby.owner else ""
    lobby_name = lobby.name if lobby else ""
    active = sorted(active_robot_streams.get(bot.ros_namespace, set()))
    return BotOut(
        id=bot.id,
        name=bot.name,
        ros_namespace=bot.ros_namespace,
        description=bot.description,
        volume=bot.volume if bot.volume is not None else 1.0,
        lobby_id=bot.lobby_id,
        lobby_name=lobby_name,
        owner_email=owner_email,
        created_at=bot.created_at,
        is_deleted=bool(bot.is_deleted),
        active_streamers=active,
    )


def robot_command_to_out(command: RobotCommand) -> RobotCommandOut:
    return RobotCommandOut(
        id=command.id,
        robot_namespace=command.robot_namespace,
        linear_x=command.linear_x,
        linear_y=command.linear_y,
        linear_z=command.linear_z,
        angular_x=command.angular_x,
        angular_y=command.angular_y,
        angular_z=command.angular_z,
        status=command.status,
        requested_by=command.requested_by,
        message=command.message,
        created_at=command.created_at,
        claimed_at=command.claimed_at,
        completed_at=command.completed_at,
    )


async def cleanup_completed_commands(session: AsyncSession, robot_id: str) -> None:
    cutoff = datetime.utcnow() - timedelta(seconds=settings.command_retention_seconds)
    await session.execute(
        delete(RobotCommand)
        .where(RobotCommand.robot_namespace == robot_id)
        .where(RobotCommand.status == "completed")
        .where(RobotCommand.completed_at.isnot(None))
        .where(RobotCommand.completed_at < cutoff)
    )


async def register_robot_ws(websocket: WebSocket, robots: list[str]) -> None:
    if not robots:
        return
    async with command_ws_lock:
        ws_id = id(websocket)
        entry = websocket_robot_map.setdefault(ws_id, set())
        for robot in robots:
            command_subscribers[robot].add(websocket)
            entry.add(robot)


async def unregister_robot_ws(websocket: WebSocket) -> None:
    ws_id = id(websocket)
    async with command_ws_lock:
        subscribed = websocket_robot_map.pop(ws_id, set())
        for robot in subscribed:
            sockets = command_subscribers.get(robot)
            if not sockets:
                continue
            sockets.discard(websocket)
            if not sockets:
                command_subscribers.pop(robot, None)
        bridge_websockets.discard(websocket)
        world_editor_sockets.discard(websocket)
        for lid, sockets in list(lobby_bridge_websockets.items()):
            sockets.discard(websocket)
            if not sockets:
                lobby_bridge_websockets.pop(lid, None)


async def notify_bridge_stream(robot_id: str, active: bool) -> None:
    """Send start_stream/stop_stream to all connected bridge websockets."""
    msg_type = "start_stream" if active else "stop_stream"
    payload = {"type": msg_type, "robot": robot_id}
    lobby_id = await get_lobby_id_for_robot(robot_id)
    async with command_ws_lock:
        sockets = list(lobby_bridge_websockets.get(lobby_id, set()) - world_editor_sockets)
    for ws in sockets:
        try:
            await ws.send_json(payload)
        except Exception:
            pass


async def broadcast_robot_command(command: RobotCommand) -> None:
    payload = {
        "type": "command",
        "robot": command.robot_namespace,
        "command": robot_command_to_out(command).model_dump(mode="json"),
    }
    logger.info("Broadcasting command %s to %s subscribers", command.id, command.robot_namespace)
    async with command_ws_lock:
        sockets = list(command_subscribers.get(command.robot_namespace, set()))
    for websocket in sockets:
        peer = websocket.client or ("unknown", 0)
        try:
            await websocket.send_json(payload)
        except RuntimeError:
            # websocket likely closed; cleanup asynchronously
            logger.warning("Websocket runtime error for %s:%s; unregistering", peer[0], peer[1])
            await unregister_robot_ws(websocket)
        except Exception as exc:
            logger.warning("Websocket send error for %s:%s: %s", peer[0], peer[1], exc)
            await unregister_robot_ws(websocket)


async def send_pending_commands_to_connection(websocket: WebSocket, robots: list[str]) -> None:
    if not robots:
        return
    async with AsyncSessionLocal() as session:
        for robot in robots:
            result = await session.execute(
                select(RobotCommand)
                .where(RobotCommand.robot_namespace == robot)
                .where(RobotCommand.status == "pending")
                .order_by(RobotCommand.created_at.asc())
            )
            for command in result.scalars():
                await websocket.send_json(
                    {
                        "type": "command",
                        "robot": robot,
                        "command": robot_command_to_out(command).model_dump(mode="json"),
                    }
                )


def parse_seed_entries(raw: Optional[str], model: type[SeedModelT], label: str) -> list[SeedModelT]:
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse %s: %s", label, exc)
        return []
    if not isinstance(payload, list):
        logger.error("%s must be a JSON list", label)
        return []
    entries: list[SeedModelT] = []
    for idx, item in enumerate(payload):
        try:
            entries.append(model.model_validate(item))
        except ValidationError as exc:
            logger.error("Invalid %s entry #%s: %s", label, idx, exc)
    return entries


async def require_internal_api_key(provided: str, session: Optional[AsyncSession] = None) -> int:
    """Validate lobby access key. Returns lobby_id."""
    provided_key = (provided or "").strip()
    if not provided_key:
        raise HTTPException(status_code=403, detail="missing lobby key")
    owns_session = False
    if session is None:
        session = AsyncSessionLocal()
        owns_session = True
    try:
        stmt = select(Lobby.id).where(Lobby.access_key == provided_key).where(Lobby.is_deleted.is_(False))
        result = await session.execute(stmt)
        lobby_id = result.scalar_one_or_none()
        if lobby_id is None:
            raise HTTPException(status_code=403, detail="invalid lobby key")
        return lobby_id
    finally:
        if owns_session and session is not None:
            await session.close()


def update_robot_heartbeat(robot_id: str) -> None:
    robot_heartbeats[robot_id] = datetime.utcnow()


def seed_users_config() -> list[SeedUserConfig]:
    return parse_seed_entries(settings.seed_users_json, SeedUserConfig, "SEED_USERS_JSON")


def seed_lobbies_config() -> list[SeedLobbyConfig]:
    return parse_seed_entries(settings.seed_lobbies_json, SeedLobbyConfig, "SEED_LOBBIES_JSON")


def seed_bots_config() -> list[SeedBotConfig]:
    return parse_seed_entries(settings.seed_bots_json, SeedBotConfig, "SEED_BOTS_JSON")


async def prepare_database(max_attempts: int = 60, delay: int = 5) -> None:
    attempt = 0
    while True:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                if conn.dialect.name == "postgresql":
                    await conn.execute(text("ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS robot_preset BOOLEAN NOT NULL DEFAULT false"))
                    await conn.execute(
                        text(
                            "ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS is_public BOOLEAN NOT NULL DEFAULT false"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT false"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS is_virtual BOOLEAN NOT NULL DEFAULT false"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE bots ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT false"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE bots ADD COLUMN IF NOT EXISTS volume FLOAT NOT NULL DEFAULT 1.0"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS game_style VARCHAR(32) NOT NULL DEFAULT 'remote'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobbies ADD COLUMN IF NOT EXISTS game_listeners JSON NOT NULL DEFAULT '[]'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobby_billing_configs ADD COLUMN IF NOT EXISTS require_reservation_approval BOOLEAN NOT NULL DEFAULT true"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS capture_method VARCHAR(16) NOT NULL DEFAULT 'manual'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMP NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS approved_by_user_id INTEGER NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS rejection_reason TEXT NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS platform_fee_cents INTEGER NOT NULL DEFAULT 0"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE lobby_billing_configs ADD COLUMN IF NOT EXISTS booking_mode VARCHAR(32) NOT NULL DEFAULT 'hybrid'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS booking_type VARCHAR(16) NOT NULL DEFAULT 'on_demand'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS scheduled_start TIMESTAMP NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS scheduled_end TIMESTAMP NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS payment_source VARCHAR(16) NOT NULL DEFAULT 'stripe'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS owner_payout_cents INTEGER NOT NULL DEFAULT 0"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS owner_payout_status VARCHAR(32) NOT NULL DEFAULT 'none'"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS stripe_transfer_id VARCHAR(128) NULL"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS auto_extend BOOLEAN NOT NULL DEFAULT FALSE"
                        )
                    )
                    await conn.execute(
                        text(
                            "ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS warning_sent_at TIMESTAMP NULL"
                        )
                    )
                elif conn.dialect.name == "sqlite":
                    for tbl, col_name, col_def in (
                        ("lobbies", "robot_preset", "BOOLEAN NOT NULL DEFAULT 0"),
                        ("lobby_billing_configs", "require_reservation_approval", "BOOLEAN NOT NULL DEFAULT 1"),
                        ("lobby_billing_configs", "booking_mode", "VARCHAR(32) NOT NULL DEFAULT 'hybrid'"),
                        ("billing_sessions", "booking_type", "VARCHAR(16) NOT NULL DEFAULT 'on_demand'"),
                        ("billing_sessions", "payment_source", "VARCHAR(16) NOT NULL DEFAULT 'stripe'"),
                        ("billing_sessions", "scheduled_start", "DATETIME NULL"),
                        ("billing_sessions", "scheduled_end", "DATETIME NULL"),
                        ("billing_sessions", "capture_method", "VARCHAR(16) NOT NULL DEFAULT 'manual'"),
                        ("billing_sessions", "approved_at", "DATETIME NULL"),
                        ("billing_sessions", "approved_by_user_id", "INTEGER NULL"),
                        ("billing_sessions", "rejection_reason", "TEXT NULL"),
                        ("billing_sessions", "platform_fee_cents", "INTEGER NOT NULL DEFAULT 0"),
                        ("billing_sessions", "owner_payout_cents", "INTEGER NOT NULL DEFAULT 0"),
                        ("billing_sessions", "owner_payout_status", "VARCHAR(32) NOT NULL DEFAULT 'none'"),
                        ("billing_sessions", "stripe_transfer_id", "VARCHAR(128) NULL"),
                        ("billing_sessions", "auto_extend", "BOOLEAN NOT NULL DEFAULT 0"),
                        ("billing_sessions", "warning_sent_at", "DATETIME NULL"),
                    ):
                        cols_res = await conn.execute(text(f"PRAGMA table_info({tbl})"))
                        existing_cols = {row[1] for row in cols_res.fetchall()}
                        if existing_cols and col_name not in existing_cols:
                            await conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}"))
                await migrate_guest_bookings(conn)
                # Legacy maps could use either a desktop or an automatic gateway fallback.
                # Server hosting now requires an explicit owner choice, including for subscribers.
                await conn.execute(text("""UPDATE lobbies SET game_style='remote', is_virtual=false
                    WHERE game_style IN ('raycast','dom','ros','screen') OR (game_style='remote' AND is_virtual=true)"""))
            logger.info("Database connection established after %s attempt(s)", attempt + 1)
            break
        except Exception as exc:  # pragma: no cover - startup diagnostics
            attempt += 1
            if attempt >= max_attempts:
                logger.error("Database preparation failed after %s attempts: %s", attempt, exc)
                raise
            logger.warning(
                "Database connection attempt %s/%s failed: %s; retrying in %ss",
                attempt,
                max_attempts,
                exc,
                delay,
            )
            await asyncio.sleep(delay)


async def apply_seed_data() -> None:
    users = seed_users_config()
    lobbies = seed_lobbies_config()
    bots = seed_bots_config()
    if not users and not lobbies and not bots:
        logger.debug("No seed data provided")
        return
    async with AsyncSessionLocal() as session:
        user_cache: dict[str, User] = {}
        lobby_cache: dict[str, Lobby] = {}
        for entry in users:
            email = entry.email.lower()
            result = await session.execute(select(User).where(User.email == email))
            user = result.scalar_one_or_none()
            pwd_hash = hash_password(entry.password)
            if not user:
                user = User(email=email, password_hash=pwd_hash)
                session.add(user)
                await session.flush()
                logger.info("Seeded user %s", email)
            elif not verify_password(entry.password, user.password_hash):
                user.password_hash = pwd_hash
                logger.info("Updated password for seed user %s", email)
            user_cache[email] = user
        for entry in lobbies:
            owner_email = entry.owner_email.lower()
            owner = user_cache.get(owner_email)
            if owner is None:
                owner = (
                    await session.execute(select(User).where(User.email == owner_email))
                ).scalar_one_or_none()
            if owner is None:
                logger.warning(
                    "Skipping seed lobby %s because owner %s does not exist",
                    entry.name,
                    owner_email,
                )
                continue
            desired_key = entry.access_key or secrets.token_urlsafe(16)
            result = await session.execute(select(Lobby).where(Lobby.name == entry.name))
            lobby = result.scalar_one_or_none()
            if not lobby:
                lobby = Lobby(
                    name=entry.name,
                    description=entry.description,
                    access_key=desired_key,
                    owner_id=owner.id,
                    ros_host="internal",
                    ros_port=0,
                    is_public=entry.is_public,
                )
                session.add(lobby)
                logger.info("Seeded lobby %s", entry.name)
            else:
                changed = False
                if lobby.owner_id != owner.id:
                    lobby.owner_id = owner.id
                    changed = True
                if lobby.description != entry.description:
                    lobby.description = entry.description
                    changed = True
                if lobby.is_public != entry.is_public:
                    lobby.is_public = entry.is_public
                    changed = True
                if lobby.is_deleted:
                    lobby.is_deleted = False
                    changed = True
                if desired_key and lobby.access_key != desired_key:
                    lobby.access_key = desired_key
                    changed = True
                if changed:
                    logger.info("Synchronized seed lobby %s", entry.name)
            lobby_cache[entry.name.lower()] = lobby
        for entry in bots:
            owner_email = entry.owner_email.lower()
            owner = user_cache.get(owner_email)
            if owner is None:
                owner = (
                    await session.execute(select(User).where(User.email == owner_email))
                ).scalar_one_or_none()
            if owner is None:
                logger.warning(
                    "Skipping seed bot %s because owner %s does not exist",
                    entry.name,
                    owner_email,
                )
                continue
            lobby_key = entry.lobby_name.lower()
            lobby = lobby_cache.get(lobby_key)
            if lobby is None:
                lobby = (
                    await session.execute(
                        select(Lobby).options(selectinload(Lobby.owner)).where(Lobby.name == entry.lobby_name)
                    )
                ).scalar_one_or_none()
                if lobby:
                    lobby_cache[lobby_key] = lobby
            if lobby is None:
                logger.warning(
                    "Skipping seed bot %s because lobby %s does not exist",
                    entry.name,
                    entry.lobby_name,
                )
                continue
            if lobby.owner_id != owner.id:
                lobby.owner_id = owner.id
                logger.info("Assigned lobby %s to owner %s for bot seeding", lobby.name, owner.email)
            namespace = entry.ros_namespace.strip()
            result = await session.execute(
                select(Bot).where(Bot.ros_namespace == namespace, Bot.lobby_id == lobby.id)
            )
            bot = result.scalar_one_or_none()
            if not bot:
                bot = Bot(
                    name=entry.name.strip(),
                    ros_namespace=namespace,
                    description=entry.description,
                    lobby_id=lobby.id,
                )
                session.add(bot)
                logger.info("Seeded bot %s", entry.name)
            else:
                changed = False
                normalized_name = entry.name.strip()
                if bot.name != normalized_name:
                    bot.name = normalized_name
                    changed = True
                if bot.description != entry.description:
                    bot.description = entry.description
                    changed = True
                if bot.lobby_id != lobby.id:
                    bot.lobby_id = lobby.id
                    changed = True
                if bot.is_deleted:
                    bot.is_deleted = False
                    changed = True
                if changed:
                    logger.info("Synchronized seed bot %s", entry.name)
        await session.commit()


async def ensure_default_lobby() -> None:
    """Create a default lobby if none exist, with a generated access key."""
    async with AsyncSessionLocal() as session:
        # Check if any non-deleted lobbies exist
        result = await session.execute(
            select(Lobby).where(Lobby.is_deleted.is_(False)).limit(1)
        )
        if result.scalar_one_or_none() is not None:
            return  # Lobbies exist, nothing to do

        # Need a user to own the default lobby
        user_result = await session.execute(select(User).limit(1))
        owner = user_result.scalar_one_or_none()
        if owner is None:
            logger.warning(
                "No users exist, cannot create default lobby. "
                "Create a user first or provide SEED_USERS_JSON."
            )
            return

        access_key = secrets.token_urlsafe(16)
        lobby = Lobby(
            name="default",
            description="Auto-created default lobby",
            access_key=access_key,
            owner_id=owner.id,
            ros_host="internal",
            ros_port=0,
            is_public=True,
        )
        session.add(lobby)
        await session.commit()
        logger.info("=" * 60)
        logger.info("Created default lobby with access key: %s", access_key)
        logger.info("Set LOBBY_KEY=%s on your robot/bridge to connect", access_key)
        logger.info("=" * 60)


def _audit_runtime_configuration() -> list[str]:
    """Validate security & billing configuration without leaking any secret values."""
    warnings: list[str] = []
    is_prod = not stripe_gateway.is_test_mode
    if settings.secret_key in ("", "super-secret-key", "change-me", "dev-secret", "secret"):
        warnings.append("SECRET_KEY is using a weak/default value; set a high-entropy SECRET_KEY in production.")
    if is_prod and not stripe_gateway.is_live_configured:
        warnings.append("BILLING_MODE=production but no Stripe secret key is configured; payment endpoints return 503.")
    if is_prod and not stripe_gateway.webhook_secret:
        warnings.append("BILLING_MODE=production without STRIPE_WEBHOOK_SECRET; webhooks will reject unsigned events.")
    if stripe_gateway.is_live_configured and not settings.stripe_price_id_on_demand:
        warnings.append("STRIPE_PRICE_ID_ON_DEMAND is unset; subscription checkout will use inline price_data.")
    if is_prod and not settings.stream_key_encryption_key:
        warnings.append("STREAM_KEY_ENCRYPTION_KEY is unset; stream keys are encrypted via derived JWT_SECRET.")
    return warnings


@app.on_event("startup")
async def startup_event() -> None:
    if not stripe_gateway.is_test_mode and not stripe_gateway.production_ready:
        raise RuntimeError("Production billing requires Stripe keys matching the configured mode and a webhook signing secret")
    cfg_warnings = _audit_runtime_configuration()
    for w in cfg_warnings:
        logger.warning("Startup config check: %s", w)
    logger.info(
        "Gateway starting (billing_mode=%s, stripe_mode=%s, live_stripe=%s, on_demand_price=%s)",
        stripe_gateway.billing_mode,
        stripe_gateway.mode,
        stripe_gateway.is_live_configured,
        bool(settings.stripe_price_id_on_demand),
    )
    await prepare_database()
    await apply_seed_data()
    await ensure_default_lobby()
    await capability_broker.hydrate_from_store()
    await _sync_all_lobby_spawn_capabilities()
    await _sync_all_lobby_billing_proofs()
    capability_broker.refresh_all_readiness()

    # Start STUN server on UDP 3478
    loop = asyncio.get_event_loop()
    try:
        transport, _protocol = await loop.create_datagram_endpoint(
            StunProtocol, local_addr=("0.0.0.0", 3478)
        )
        app.state.stun_transport = transport
        logger.info("STUN server listening on UDP 3478")
    except OSError as exc:
        logger.warning("Failed to start STUN server: %s", exc)
        app.state.stun_transport = None

    # Periodic whitelist cleanup
    async def _cleanup_loop() -> None:
        while True:
            await asyncio.sleep(300)
            _cleanup_stun_whitelist()

    app.state.stun_cleanup_task = asyncio.create_task(_cleanup_loop())

    # Periodic cleanup of stale WebRTC connections and data structures
    async def _webrtc_cleanup_loop() -> None:
        while True:
            await asyncio.sleep(60)  # Check every minute
            try:
                cleaned = 0
                # Clean up closed browser peer connections
                for robot_id in list(robot_browser_pcs.keys()):
                    pcs = robot_browser_pcs.get(robot_id, [])
                    alive = []
                    for pc in pcs:
                        if pc.connectionState in ("connected", "connecting", "new"):
                            alive.append(pc)
                        else:
                            cleaned += 1
                            try:
                                await pc.close()
                            except:
                                pass
                    if alive:
                        robot_browser_pcs[robot_id] = alive
                    else:
                        robot_browser_pcs.pop(robot_id, None)

                # Clean up closed hop2 data channels
                for robot_id in list(hop2_telemetry_channels.keys()):
                    channels = hop2_telemetry_channels.get(robot_id, [])
                    alive = [c for c in channels if c.readyState == "open"]
                    if alive:
                        hop2_telemetry_channels[robot_id] = alive
                    else:
                        hop2_telemetry_channels.pop(robot_id, None)

                for robot_id in list(hop2_control_channels.keys()):
                    channels = hop2_control_channels.get(robot_id, [])
                    alive = [c for c in channels if c.readyState == "open"]
                    if alive:
                        hop2_control_channels[robot_id] = alive
                    else:
                        hop2_control_channels.pop(robot_id, None)

                for robot_id in list(hop2_map_channels.keys()):
                    channels = hop2_map_channels.get(robot_id, [])
                    alive = [c for c in channels if c.readyState == "open"]
                    if alive:
                        hop2_map_channels[robot_id] = alive
                    else:
                        hop2_map_channels.pop(robot_id, None)

                # Clean up stale browser_user_pcs
                for key in list(browser_user_pcs.keys()):
                    pc = browser_user_pcs.get(key)
                    if pc and pc.connectionState not in ("connected", "connecting", "new"):
                        browser_user_pcs.pop(key, None)
                        cleaned += 1

                if cleaned > 0:
                    logger.info("WebRTC cleanup: removed %d stale connections", cleaned)
            except Exception as e:
                logger.warning("WebRTC cleanup error: %s", e)

    app.state.webrtc_cleanup_task = asyncio.create_task(_webrtc_cleanup_loop())

    # Periodic billing lifecycle reaper (expire stale holds, promote scheduled slots, warn & cut off expired sessions)
    async def _billing_reaper_loop() -> None:
        interval = max(2, int(settings.billing_reaper_interval_seconds))
        while True:
            await asyncio.sleep(interval)
            try:
                await expire_unsubscribed_renderers()
                stats = await run_billing_lifecycle_tick()
                if any(stats.values()):
                    logger.info("Billing reaper tick: %s", stats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Billing reaper tick error: %s", exc)

    app.state.billing_reaper_task = asyncio.create_task(_billing_reaper_loop())


@app.on_event("shutdown")
async def shutdown_event() -> None:
    for peer in list(table_rooms.peers.values()):
        await table_rooms.close(peer)
    # Stop STUN server
    if hasattr(app.state, "stun_transport") and app.state.stun_transport:
        app.state.stun_transport.close()
    if hasattr(app.state, "stun_cleanup_task"):
        app.state.stun_cleanup_task.cancel()
    if hasattr(app.state, "webrtc_cleanup_task"):
        app.state.webrtc_cleanup_task.cancel()
    if hasattr(app.state, "billing_reaper_task"):
        app.state.billing_reaper_task.cancel()
    await stream_relay_manager.stop_all()
    media_graph.stop_all(
        unregister_output_track=lambda ns: robot_incoming_tracks.pop(ns, None),
        unregister_audio_track=lambda ns: robot_incoming_audio_tracks.pop(ns, None),
    )
    # Close all SFU peer connections
    for pc in robot_forwarder_pcs.values():
        await pc.close()
    robot_forwarder_pcs.clear()
    for pcs in robot_browser_pcs.values():
        for pc in pcs:
            await pc.close()
    robot_browser_pcs.clear()
    robot_incoming_tracks.clear()
    robot_incoming_audio_tracks.clear()


@app.get("/api/health")
async def health() -> dict[str, Any]:
    now = datetime.utcnow()
    timeout = timedelta(seconds=settings.heartbeat_timeout_seconds)
    active = [robot for robot, ts in robot_heartbeats.items() if now - ts < timeout]
    return {
        "status": "ok",
        "ros_connected": bool(active),
        "gateway": settings.gateway_name,
        "active_robots": active,
    }


@app.get("/api/health/ready")
async def health_ready(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Production readiness probe: verifies DB connectivity, billing/streaming config & live media counts."""
    try:
        await session.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        logger.error("Readiness check DB failure: %s", exc)
        raise HTTPException(status_code=503, detail={"status": "not_ready", "db_ok": False}) from exc

    if not stripe_gateway.is_test_mode and not stripe_gateway.production_ready:
        raise HTTPException(status_code=503, detail="Production billing configuration incomplete")
    return {
        "status": "ready",
        "db_ok": db_ok,
        "gateway": settings.gateway_name,
        "billing": {
            "mode": stripe_gateway.billing_mode,
            "stripe_mode": stripe_gateway.mode,
            "stripe_configured": stripe_gateway.is_live_configured,
            "webhook_secret_configured": bool(stripe_gateway.webhook_secret),
            "on_demand_price_configured": bool(settings.stripe_price_id_on_demand),
            "faucet_enabled": stripe_gateway.is_test_mode,
        },
        "streaming": {
            "twitch_oauth_configured": twitch_oauth.is_configured,
            "relay_dry_run": bool(settings.stream_relay_dry_run),
            "max_relays_per_user": stream_relay_manager.max_per_user,
        },
        "runtime": {
            "connected_robots": len(robot_forwarder_pcs),
            "browser_pcs": sum(len(v) for v in robot_browser_pcs.values()),
            "active_rtmp_relays": len(getattr(stream_relay_manager, "_relays", {})),
            "active_media_pipes": len(getattr(media_graph, "_pipes", {})),
            "active_lobby_compositors": len(getattr(media_graph, "_local_compositors", {})),
            "active_lobby_audio_mixers": len(getattr(media_graph, "_local_audio_mixers", {})),
            "capability_facts": len(capability_broker.facts),
        },
        "warnings": _audit_runtime_configuration(),
    }


@app.get("/api/debug/memory")
async def debug_memory() -> dict[str, Any]:
    """Debug endpoint to track memory usage and data structure sizes."""
    import gc
    import sys

    # Force garbage collection
    gc.collect()

    # Get sizes of global data structures
    structures = {
        "robot_heartbeats": len(robot_heartbeats),
        "robot_incoming_tracks": len(robot_incoming_tracks),
        "robot_incoming_audio_tracks": len(robot_incoming_audio_tracks),
        "robot_forwarder_pcs": len(robot_forwarder_pcs),
        "robot_browser_pcs": {k: len(v) for k, v in robot_browser_pcs.items()},
        "robot_track_ready": len(robot_track_ready),
        "websocket_robot_map": {k: len(v) for k, v in websocket_robot_map.items()},
        "telemetry_subscribers": {k: len(v) for k, v in telemetry_subscribers.items()},
        "latest_telemetry": len(latest_telemetry),
        "chat_subscribers": {k: len(v) for k, v in chat_subscribers.items()},
        "browser_audio_relay_tracks": len(browser_audio_relay_tracks),
        "browser_audio_forward_tasks": len(browser_audio_forward_tasks),
        "browser_user_pcs": len(browser_user_pcs),
        "robot_audio_broadcasters": len(robot_audio_broadcasters),
        "hop1_telemetry_channels": len(hop1_telemetry_channels),
        "hop1_control_channels": len(hop1_control_channels),
        "hop1_scan_channels": len(hop1_scan_channels),
        "hop2_telemetry_channels": {k: len(v) for k, v in hop2_telemetry_channels.items()},
        "hop2_control_channels": {k: len(v) for k, v in hop2_control_channels.items()},
        "hop2_map_channels": {k: len(v) for k, v in hop2_map_channels.items()},
        "group_audio_mixers": len(group_audio_mixers),
        "control_aggregators": len(control_aggregators),
        "active_robot_streams": {k: len(v) for k, v in active_robot_streams.items()},
        "connected_lobby_ids": len(connected_lobby_ids),
        "lobby_status_subscribers": len(lobby_status_subscribers),
        "command_subscribers": {k: len(v) for k, v in command_subscribers.items()},
    }

    # Get process memory info
    try:
        import resource
        rusage = resource.getrusage(resource.RUSAGE_SELF)
        memory_mb = rusage.ru_maxrss / 1024  # Convert KB to MB on Linux
    except:
        memory_mb = 0

    return {
        "memory_mb": round(memory_mb, 2),
        "gc_counts": gc.get_count(),
        "structures": structures,
    }


def _get_ice_servers() -> dict[str, Any]:
    """Return ICE server config pointing to our own STUN server."""
    stun_host = settings.stun_server
    if stun_host:
        return {"iceServers": [{"urls": f"stun:{stun_host}"}]}
    return {"iceServers": [{"urls": "stun:stun.l.google.com:19302"}]}


@app.get("/api/ice-servers")
async def get_ice_servers(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Return ICE server config; also whitelists the caller for STUN."""
    allow_stun_ip(_get_client_ip(request))
    return _get_ice_servers()


@app.get("/api/internal/ice-servers")
async def get_internal_ice_servers(
    request: Request,
    x_api_key: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return ICE server config for internal bridge clients; whitelists the caller."""
    await require_internal_api_key(x_api_key, session)
    allow_stun_ip(_get_client_ip(request))
    return _get_ice_servers()


class SimulatorVelocityAccepted(BaseModel):
    status: Literal["accepted"]
    robot_namespace: str


@app.post("/api/robots/{robot_id}/cmd_vel", response_model=RobotCommandOut | SimulatorVelocityAccepted)
async def send_cmd_vel(
    robot_id: str,
    cmd: TwistCommand,
    x_drive_session: str = Header(default=""),
    x_drive_grant: str = Header(default=""),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RobotCommandOut | SimulatorVelocityAccepted:
    namespace = robot_id.strip()
    if not namespace:
        raise HTTPException(status_code=400, detail="robot namespace required")
    # Retired robot records still reserve their namespace against the legacy command queue.
    owners = select(Bot.lobby_id).where(Bot.ros_namespace == namespace).union(
        select(VirtualPlayer.lobby_id).where(VirtualPlayer.namespace == namespace, VirtualPlayer.is_deleted.is_(False)))
    stations = (await session.scalars(select(Lobby).where(Lobby.id.in_(owners), Lobby.is_deleted.is_(False)))).all()
    if len(stations) > 1:
        raise HTTPException(409, "Rover namespace is ambiguous")
    if (stations and stations[0].robot_preset) or x_drive_session or x_drive_grant:
        station = stations[0] if stations else None
        agg = control_aggregators.get(namespace)
        seat = agg.driver_seat if agg else None
        attachment = seat.sessions.get(x_drive_session) if seat else None
        if not station or not station.robot_preset or not attachment or attachment.account != current_user.id:
            raise HTTPException(403, "A current station drive grant is required")
        selected = await session.get(RobotEquipment, station.id)
        if ((selected and selected.rover != namespace)
                or not await station_stream_access(station.id, current_user.id)
                or attachment.visit != await current_robot_visit(session, station.id, current_user.id)
                or "driver" not in await station_control_roles(session, station.id, current_user.id, attachment.device)
                or not seat.permits_command(x_drive_session, "cmd_vel", x_drive_grant)):
            raise HTTPException(403, "A current station drive grant is required")
        if not await can_render_lobby(session, station.id):
            raise HTTPException(409, "Velocity in physical units requires an active server simulator")
        if not seat.permits_command(x_drive_session, "cmd_vel", x_drive_grant):
            raise HTTPException(403, "The drive grant has expired")
        world = virtual_ns_world.get(namespace)
        if not world or world.lobby_id != station.id or namespace not in world.players:
            raise HTTPException(409, "Velocity in physical units requires a supported simulator adapter")
        if (any((cmd.linear_y, cmd.linear_z, cmd.angular_x, cmd.angular_y))
                or not abs(cmd.linear_x) <= MOVE_SPEED or not abs(cmd.angular_z) <= TURN_SPEED):
            raise HTTPException(422, "Velocity exceeds the simulator's planar drive limits")
        agg.push_sim_velocity(x_drive_session, world, cmd.linear_x, cmd.angular_z)
        record_live_billing_command(namespace, current_user.email, 1.0)
        return SimulatorVelocityAccepted(status="accepted", robot_namespace=namespace)
    command = RobotCommand(
        robot_namespace=namespace,
        linear_x=cmd.linear_x,
        linear_y=cmd.linear_y,
        linear_z=cmd.linear_z,
        angular_x=cmd.angular_x,
        angular_y=cmd.angular_y,
        angular_z=cmd.angular_z,
        requested_by=current_user.email,
    )
    session.add(command)
    await session.commit()
    await session.refresh(command)
    await cleanup_completed_commands(session, namespace)
    await broadcast_robot_command(command)
    return robot_command_to_out(command)


@app.post("/api/internal/telemetry/{robot_id}")
async def ingest_telemetry(
    robot_id: str,
    payload: TelemetryPayload,
    x_api_key: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    await require_internal_api_key(x_api_key, session)
    update_robot_heartbeat(robot_id)
    # Store latest telemetry
    telemetry_data = {
        "linear_speed": payload.linear_speed,
        "angular_speed": payload.angular_speed,
        "timestamp": payload.timestamp,
    }
    latest_telemetry[robot_id] = telemetry_data
    # Broadcast to subscribers
    await broadcast_telemetry(robot_id, telemetry_data)
    return {"robot": robot_id, "status": "ok"}


@app.post("/api/internal/slam/pose-graph")
async def upload_pose_graph(
    payload: PoseGraphPayload,
    x_api_key: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Persist a lobby's slam_toolbox pose graph (upsert). The api key scopes the lobby."""
    lobby_id = await require_internal_api_key(x_api_key, session)
    try:
        posegraph_bytes = base64.b64decode(payload.posegraph_b64)
        data_bytes = base64.b64decode(payload.data_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid base64 pose graph")
    if not posegraph_bytes or not data_bytes:
        raise HTTPException(status_code=400, detail="empty pose graph")

    existing = (
        await session.execute(
            select(SlamPoseGraph).where(SlamPoseGraph.lobby_id == lobby_id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.posegraph = posegraph_bytes
        existing.data = data_bytes
        existing.robot_namespace = payload.robot_namespace
        existing.resolution = payload.resolution
    else:
        session.add(
            SlamPoseGraph(
                lobby_id=lobby_id,
                robot_namespace=payload.robot_namespace,
                posegraph=posegraph_bytes,
                data=data_bytes,
                resolution=payload.resolution,
            )
        )
    await session.commit()
    total = len(posegraph_bytes) + len(data_bytes)
    logger.info("Stored slam pose graph for lobby %s (%d bytes)", lobby_id, total)
    return {"lobby_id": lobby_id, "status": "ok", "bytes": total}


@app.get("/api/internal/slam/pose-graph")
async def download_pose_graph(
    x_api_key: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return a lobby's stored pose graph so the bridge can deserialize/continue it."""
    lobby_id = await require_internal_api_key(x_api_key, session)
    row = (
        await session.execute(
            select(SlamPoseGraph).where(SlamPoseGraph.lobby_id == lobby_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="no pose graph for lobby")
    return {
        "lobby_id": lobby_id,
        "robot_namespace": row.robot_namespace,
        "resolution": row.resolution,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "posegraph_b64": base64.b64encode(row.posegraph).decode("ascii"),
        "data_b64": base64.b64encode(row.data).decode("ascii"),
    }


async def broadcast_telemetry(robot_id: str, data: Dict[str, Any]) -> None:
    """Broadcast telemetry to all subscribed websockets."""
    payload = {"type": "telemetry", "robot": robot_id, **data}
    async with telemetry_ws_lock:
        sockets = list(telemetry_subscribers.get(robot_id, set()))
    for websocket in sockets:
        try:
            await websocket.send_json(payload)
        except Exception:
            async with telemetry_ws_lock:
                telemetry_subscribers[robot_id].discard(websocket)




station_feeds: dict[int, StationFeed] = {}


@app.websocket("/api/lobbies/{lobby_id}/feed")
async def watch_station_feed(websocket: WebSocket, lobby_id: int):
    await websocket.accept()
    peer = track = feed = None
    try:
        identity = await authenticate_socket(websocket)
        if identity is None:
            return
        user_id, expires = identity
        if not await station_stream_access(lobby_id, user_id):
            await websocket.close(code=1008)
            return
        feed = station_feeds.get(lobby_id)
        offer = await asyncio.wait_for(websocket.receive_json(), 12)
        if not feed or not isinstance(offer, dict) or not video_only(offer.get("sdp")):
            await websocket.close(code=1003)
            return
        peer = RTCPeerConnection()
        await peer.setRemoteDescription(RTCSessionDescription(type="offer", sdp=offer["sdp"]))
        desired=offer.get("goal",{})
        if not isinstance(desired,dict):
            raise ValueError("Invalid video goal")
        track = await feed.subscribe(websocket,desired)
        transceiver = peer.getTransceivers()[0]
        transceiver.direction = "sendonly"
        transceiver.sender.replaceTrack(track)
        await peer.setLocalDescription(await peer.createAnswer())
        await websocket.send_json({"type": "answer", "sdp": peer.localDescription.sdp})
        while _time.time() < expires and await station_stream_access(lobby_id, user_id):
            try:
                query = await asyncio.wait_for(websocket.receive_json(), timeout=8)
                if query != {"type":"playback_status"}:
                    break
                await websocket.send_json(track.progress())
            except asyncio.TimeoutError:
                if peer.connectionState in ("failed", "closed"):
                    break
    except (WebSocketDisconnect, HTTPException, RuntimeError, ValueError, asyncio.TimeoutError):
        pass
    finally:
        if track:
            track.stop()
        if feed:
            await feed.release(websocket)
        if peer:
            await peer.close()
        try:
            await websocket.close()
        except (RuntimeError, OSError, WebSocketDisconnect):
            pass


@app.websocket("/api/internal/ws/lobbies")
async def robot_command_bridge(websocket: WebSocket) -> None:
    api_key = websocket.query_params.get("api_key") or websocket.headers.get("x-api-key", "")
    account_id = None
    host_only = False
    if websocket.query_params.get("desktop") == "1":
        await websocket.accept()
        try:
            auth = await asyncio.wait_for(websocket.receive_json(), timeout=8)
            lobby_id = int(auth["lobby"])
            async with AsyncSessionLocal() as session:
                account = await get_current_user("Bearer " + auth["token"], session)
                lobby = await session.get(Lobby, lobby_id)
                role = await lobby_role(session, lobby, account.id) if lobby and not lobby.is_deleted else None
                if role not in ("owner","editor","host"):
                    raise ValueError("Host permission required")
                host_only = role == "host"
                if lobby.game_style != "remote":
                    raise ValueError("Lobby type changed")
                account_id = account.id
                expires = jwt.decode(auth["token"], settings.secret_key, algorithms=[ALGORITHM])["exp"]
        except (HTTPException, ValueError, TypeError, KeyError, asyncio.TimeoutError, WebSocketDisconnect):
            try:
                await websocket.close(code=1008)
            except RuntimeError:
                pass
            return
    else:
        async with AsyncSessionLocal() as session:
            lobby_id = await require_internal_api_key(api_key or "", session)
            lobby = await session.get(Lobby, lobby_id)
            if not lobby or lobby.game_style != "remote":
                await websocket.close(code=1008)
                return
        await websocket.accept()
    peer = websocket.client or ("unknown", 0)
    # Use forwarded header if behind reverse proxy, else direct peer IP
    ws_forwarded = websocket.headers.get("x-forwarded-for")
    ws_client_ip = ws_forwarded.split(",")[0].strip() if ws_forwarded else peer[0]
    allow_stun_ip(ws_client_ip)
    logger.info("Command websocket connected from %s:%s (lobby_id=%s)", ws_client_ip, peer[1], lobby_id)
    # Mark lobby as online and register bridge websocket for lobby-scoped events
    robot_preset = lobby.robot_preset
    host_conn_id = "host:" + secrets.token_urlsafe(18)

    async def _send_host_cap(wire: str) -> None:
        try:
            await websocket.send_json({"type": "cap", "lobby_id": lobby_id, "message": wire})
        except Exception:
            pass

    desktop_client = account_id is not None or websocket.query_params.get("studio") == "1"
    online = False

    async def mark_online():
        nonlocal online
        if online:
            return
        async with command_ws_lock:
            bridge_websockets.add(websocket)
            lobby_bridge_websockets[lobby_id].add(websocket)
        online = True
        connected_lobby_ids.add(lobby_id)
        await broadcast_lobby_connection(lobby_id, True)

    if not desktop_client:
        await mark_online()

    async def monitor_editor():
        while True:
            await asyncio.sleep(5)
            async with AsyncSessionLocal() as session:
                current = await session.get(Lobby, lobby_id)
                if (_time.time() >= expires or not current or current.is_deleted or current.game_style != "remote" or
                        await lobby_role(session, current, account_id) not in (("owner","editor","host") if host_only else ("owner","editor"))):
                    await websocket.close(code=1008)
                    return
    monitor = asyncio.create_task(monitor_editor()) if account_id is not None else None
    desktop_mode = None
    walking_connection = secrets.token_hex(16)
    floor_map = None
    floor_owner = None
    floor_sample_at = -10.0
    announced_capabilities = {}

    async def occupy_host_seat(presentation, capabilities):
        if account_id is None:
            car = f"station-{lobby_id}"
        else:
            async with AsyncSessionLocal() as session:
                driver, _ = await occupants(session, account_id)
            car = f"user-{driver}"
        seat = HostSeat(car, host_conn_id, tuple(sorted(capabilities)))
        table_rooms.activate(lobby_id, websocket, presentation, account_id, seat)
        capability_broker.attach_role(lobby_id, "host", car, host_conn_id, fulfills=list(seat.capabilities))
        return seat

    def announce_host_capability(capability, transport, **settings):
        value = {"transport":transport, **settings}
        if announced_capabilities.get(capability) == value:
            return
        path = lobby_cap_path(lobby_id, capability)
        manifest = {"mode":"PERSISTENT","key":"CONST","readOnly":True}
        if capability in ("ui/minimap","navigation/waypoint"):
            manifest["requires"] = [lobby_cap_path(lobby_id,"navigation/map")]
        capability_broker.emit_proof(path, {"manifest":manifest, "value":value},
                                     owner_conn=host_conn_id)
        announced_capabilities[capability] = value

    used_walking = False
    camera_challenge = None
    last_challenge = -10.
    desktop_streams = {}
    pending_host_goals = set()
    try:
        while True:
            message = await websocket.receive_json()
            msg_type = message.get("type")
            if msg_type == "join_station":
                offered = message.get("capabilities")
                if (message.get("role") != "host" or not isinstance(offered, list) or not offered
                        or not all(isinstance(cap, str) and cap in (
                            language_tasks.CAPABILITY, "video/produce", "guidance/receive") for cap in offered)
                        or ("guidance/receive" in offered and "video/produce" not in offered)):
                    await websocket.send_json({"type": "studio_error", "detail": "Unsupported host role or capabilities."})
                    continue
                msg_type = "register_studio"
                message["declared_host_capabilities"] = offered
                message["presentation"] = "guide" if "video/produce" in offered else "tasks"
            registration = msg_type in ("register_studio", "register_virtual_host")
            if host_only and not desktop_mode and (msg_type != "register_studio" or message.get("replace_host")):
                await websocket.send_json({"type":"studio_error","detail":"This seat only grants hosting."})
                continue
            if desktop_mode == "tasks" and msg_type != language_tasks.CAPABILITY:
                continue
            if msg_type == language_tasks.CAPABILITY:
                if desktop_mode and table_rooms.hosts.get(lobby_id) is websocket:
                    async with AsyncSessionLocal() as session:
                        await language_tasks.exchange(session, table_rooms, lobby_id, message, host=websocket)
                continue
            if desktop_mode:
                if desktop_mode != "editor" and table_rooms.hosts.get(lobby_id) is not websocket:
                    continue
                if registration:
                    continue
                if desktop_mode == "guide" and msg_type not in ("table_update","station_feed","station_feed_answer","walking_task","floor_view"):
                    continue
                if desktop_mode in ("board", "screen") and msg_type != "table_update":
                    continue
            elif desktop_client and not registration:
                continue
            if account_id is not None:
                allowed = ({"register_virtual_host", "get_world_state", "cap", "webrtc_offer", "player_state", "register_virtual_players", "add_element", "update_element", "remove_element"}
                           | {"register_studio", "table_update"})
                if desktop_mode == "guide":
                    allowed.update(("station_feed","station_feed_answer","walking_task","floor_view"))
                if msg_type not in allowed:
                    continue
            if msg_type == "floor_view" and desktop_mode == "guide":
                recipient = table_rooms.peers.get(message.get("peer")) if isinstance(message.get("peer"), str) else None
                if not recipient or recipient.lid != lobby_id or not recipient.attached or recipient.guest:
                    continue
                now = _time.monotonic()
                if message.get("action") == "sample" and now-floor_sample_at >= .30:
                    from app.floor_camera import FloorCameraMap
                    if floor_map is None:
                        floor_map = FloorCameraMap()
                    if floor_owner != recipient.key:
                        floor_map.goal = floor_map.outcome = None
                        floor_owner = recipient.key
                    floor_sample_at = now
                    await asyncio.to_thread(floor_map.observe, message.get("pixels"))
                elif (message.get("action") == "pick" and floor_map and now-floor_sample_at < 1.5
                      and recipient.key == floor_owner and message.get("map_id") == floor_map.id):
                    if message.get("input") == "map":
                        placed = floor_map.pick_map(message.get("u"), message.get("v"))
                    else:
                        placed = await asyncio.to_thread(floor_map.pick, message.get("pixels"), message.get("u"), message.get("v"))
                    if not placed:
                        table_rooms.send(recipient, {"type":"floor_unavailable"})
                        continue
                elif message.get("action") in ("release","unlocalized") and floor_owner == recipient.key:
                    if floor_map:
                        floor_map.pose = None
                        if message.get("action") == "release":
                            floor_map.goal = floor_map.outcome = None
                    table_rooms.send(recipient, {"type":"floor_unavailable"})
                    continue
                else:
                    continue
                observation = {**floor_map.snapshot(), "minimap_requested":True, "waypoint_inputs":["camera","map"]}
                if observation["position"] is not None:
                    announce_host_capability("navigation/map","floor_view")
                    announce_host_capability("ui/minimap","floor_view",requested=True)
                    announce_host_capability("navigation/waypoint","floor_view",inputs=["camera","map"])
                table_rooms.send(recipient, {"type":"floor_view", **observation})
                await websocket.send_json({"type":"floor_cue", "peer":recipient.key,
                                           "request":message.get("request"), "cue":observation["cue"]})
                continue
            if msg_type == "walking_task" and desktop_mode == "guide":
                used_walking = True
                try:
                    action=message.get("action")
                    readings=None
                    if action in ("sample","verify"):
                        from app.landmark_sensor import measurement
                        expected=camera_challenge
                        if (not expected or expected[:4]!=(message.get("nonce"),message.get("task"),message.get("epoch"),action)
                                or _time.monotonic()-last_challenge>2.5):
                            continue
                        camera_challenge=None
                        readings=await asyncio.to_thread(measurement,message.get("pixels"))
                    async with AsyncSessionLocal() as db:
                        result = await navigation_routes.host_action(db,lobby_id,walking_connection,message,readings)
                    if ((action in ("accept","heartbeat") and result["state"]=="active" and result["epoch"])
                            or (action=="inspect" and result["state"] in ("waiting","active","paused"))):
                        if _time.monotonic()-last_challenge>=.9 or action=="inspect":
                            last_challenge=_time.monotonic()
                            nonce=secrets.token_hex(12)
                            camera_challenge=(nonce,result["id"],result["epoch"],"verify" if action=="inspect" else "sample")
                            result["capture"]=nonce
                    await websocket.send_json({"type":"walking_task","request":message.get("request"),**result})
                except ValueError as exc:
                    await websocket.send_json({"type":"walking_error","request":message.get("request"),"detail":str(exc)})
                continue
            if msg_type == "station_cameras":
                topics = message.get("topics")
                if robot_preset and isinstance(topics, list):
                    station_cameras[websocket] = {t for t in topics[:256] if isinstance(t, str) and t.startswith("/") and len(t) <= 255}
                    async with AsyncSessionLocal() as db:
                        selected = await db.get(RobotEquipment, lobby_id)
                    if selected:
                        await websocket.send_json({"type":"station_feed_select", "camera":selected.camera})
                continue
            if msg_type == "station_feed":
                current = station_feeds.get(lobby_id)
                path = lobby_cap_path(lobby_id, "video/feed")
                if table_rooms.presentations.get(lobby_id) == "guide" and table_rooms.hosts.get(lobby_id) is not websocket:
                    continue
                if message.get("available") is True and current is None:
                    station_feeds[lobby_id] = StationFeed(websocket)
                    capability_broker.emit_proof(path, {
                        "manifest": {"mode":"PERSISTENT", "key":"CONST", "schema":{"type":"BOOL"},
                                     "readOnly":True, "description":"Station video feed"},
                        "value": True}, owner_conn=host_conn_id)
                elif message.get("available") is False and current and current.host is websocket:
                    station_feeds.pop(lobby_id)
                    capability_broker.emit_proof(path, {"tombstone":True})
                    await current.close()
                continue
            if msg_type == "station_feed_answer":
                current = station_feeds.get(lobby_id)
                if current and current.host is websocket:
                    await current.answer(message)
                continue
            if msg_type == "register_robots":
                robots = [value.strip() for value in message.get("robots", []) if value.strip()]
                async with command_ws_lock:
                    bridge_websockets.add(websocket)
                    lobby_bridge_websockets[lobby_id].add(websocket)
                for robot in robots:
                    update_robot_heartbeat(robot)
                    capability_broker.attach_role(
                        lobby_id, "bot", robot, f"bot:{robot}", fulfills=["video/produce"]
                    )
                capability_broker.attach_role(
                    lobby_id, "bot", host_conn_id, host_conn_id, fulfills=["video/produce"]
                )
                # Ensure root lobby:<id> exists and prove robots/bridge owned by this bridge WS
                if lobby_root_path(lobby_id) not in capability_broker.facts:
                    _ensure_lobby_core_capabilities(lobby_id, False, is_virtual=False)
                capability_broker.emit_proof(
                    lobby_cap_path(lobby_id, ROBOTS_BRIDGE),
                    {
                        "manifest": ROBOTS_BRIDGE_MANIFEST,
                        "value": {"connected": True, "robots": robots},
                    },
                    owner_conn=host_conn_id,
                )
                # Auto-create Bot entries for new robot namespaces (scoped to this lobby)
                if robots:
                    async with AsyncSessionLocal() as session:
                        for ns in robots:
                            existing = await session.execute(
                                select(Bot.id).where(
                                    Bot.ros_namespace == ns,
                                    Bot.lobby_id == lobby_id,
                                )
                            )
                            if existing.scalar_one_or_none() is None:
                                bot = Bot(
                                    name=ns.strip("/").replace("/", "_"),
                                    ros_namespace=ns,
                                    lobby_id=lobby_id,
                                )
                                session.add(bot)
                                logger.info("Auto-created bot '%s' in lobby %s", ns, lobby_id)
                            else:
                                # Un-delete if previously soft-deleted
                                await session.execute(
                                    Bot.__table__.update()
                                    .where(Bot.ros_namespace == ns)
                                    .where(Bot.lobby_id == lobby_id)
                                    .values(is_deleted=False)
                                )
                        await session.commit()
                # Tell the bridge which robots currently have active viewers
                for robot in robots:
                    if active_robot_streams.get(robot):
                        await websocket.send_json({"type": "start_stream", "robot": robot})
                await websocket.send_json({"type": "registered", "robots": robots})
                logger.info("Bridge %s:%s registered robots: %s", peer[0], peer[1], robots)
            elif msg_type == "register_studio":
                presentation = message.get("presentation", "board")
                async with table_rooms.registration(lobby_id):
                    async with AsyncSessionLocal() as session:
                        lobby = await session.get(Lobby, lobby_id)
                        published = await session.get(StationWorkflow, lobby_id)
                        if account_id is not None and (not lobby or await lobby_role(session, lobby, account_id)
                                not in ("owner", "editor", "host")):
                            await websocket.close(code=1008)
                            return
                    if presentation not in ("board", "screen", "guide", "tasks") or not lobby or lobby.is_deleted or lobby.game_style != "remote":
                        error = {"detail": "Choose a remote lobby for desktop hosting."}
                    elif presentation == "guide" and (account_id is None or lobby_id in station_feeds):
                        error = {"detail":"Guided camera needs host permission and a free station feed."}
                    elif published and not workflow_compatible(published.publication, presentation, message.get("workflows")):
                        if message.get("request_workflow") is True:
                            await websocket.send_json({"type":"workflow_offer", "workflow":published.publication})
                            continue
                        error = {"detail": "This host does not support the published workflow."}
                    else:
                        error = await table_rooms.attach(lobby_id, websocket, presentation, account_id, message)
                if error:
                    await websocket.send_json({"type": "studio_error", **error})
                else:
                    desktop_mode = presentation
                    await mark_online()
                    capabilities = {"guide":{"video/produce","guidance/receive"}, "board":{"dom/render"},
                                    "screen":{"screen/share"}, "tasks":set()}[presentation]
                    offered = message.get("capabilities")
                    if (isinstance(offered, list) and language_tasks.CAPABILITY in offered) or presentation == "tasks":
                        capabilities.add(language_tasks.CAPABILITY)
                    if message.get("type") == "join_station":
                        capabilities = set(message["declared_host_capabilities"])
                    seat = await occupy_host_seat(presentation, capabilities)
                    await websocket.send_json({"type": "studio_ready", "lobby_id": lobby_id, "seat":seat.describe(),
                                               "workflow": published.publication if published else None})
                    if language_tasks.CAPABILITY in capabilities:
                        announce_host_capability(language_tasks.CAPABILITY, "table", evidence="host_assertion_and_unanimous_confirmation")
                        async with AsyncSessionLocal() as session:
                            await language_tasks.exchange(session, table_rooms, lobby_id, {"action":"sync"}, host=websocket)
                    for participant in list(table_rooms.peers.values()):
                        if participant.lid == lobby_id and participant.channel:
                            await table_rooms.host_event(participant, "sync")
            elif msg_type == "table_update":
                if table_rooms.hosts.get(lobby_id) is not websocket:
                    continue
                frame = message.get("frame")
                if not isinstance(frame, dict) or frame.get("type") not in ("snapshot", "patch", "screen_frame", "screen_access", "guide_tick", "navigation/map", "ui/minimap", "navigation/waypoint") or len(json.dumps(frame)) >= 60000:
                    continue
                if frame["type"] in ("navigation/map","ui/minimap","navigation/waypoint"):
                    if desktop_mode != "board" or not isinstance(frame.get("map_id"), str) or not 0 < len(frame["map_id"]) <= 80:
                        continue
                    if frame["type"] == "navigation/waypoint" and (not isinstance(frame.get("inputs"),list)
                            or any(source != "map" for source in frame["inputs"])):
                        continue
                    if frame["type"] == "ui/minimap" and type(frame.get("requested")) is not bool:
                        continue
                    announce_host_capability(frame["type"], "table")
                for recipient in list(table_rooms.peers.values()):
                    if recipient.lid != lobby_id or not recipient.attached:
                        continue
                    match = recipient.key == message.get("peer") if "peer" in message else recipient.car["id"] == message.get("car")
                    if match and (frame["type"] != "screen_frame" or (recipient.channel and recipient.channel.bufferedAmount < 100000)):
                        if frame["type"] in ("navigation/map","ui/minimap","navigation/waypoint"):
                            recipient.spatial[frame["type"]] = frame
                        table_rooms.send(recipient, frame)
            elif msg_type == "register_virtual_host":
                async with AsyncSessionLocal() as session:
                    map_lobby = await session.get(Lobby, lobby_id)
                    if not map_lobby or map_lobby.game_style != "remote":
                        await websocket.send_json({"type":"studio_error","detail":"Choose a remote lobby for desktop hosting."})
                        continue
                render_video = message.get("render_video", True) is not False
                if render_video:
                    async with table_rooms.registration(lobby_id):
                        async with AsyncSessionLocal() as session:
                            published = await session.get(StationWorkflow, lobby_id)
                        error = ({"detail": "This station requires its published table workflow."} if published else
                                 await table_rooms.attach(lobby_id, websocket, "map", account_id, message))
                    if error:
                        await websocket.send_json({"type":"studio_error", **error})
                        continue
                    desktop_mode = "map"
                else:
                    desktop_mode = "editor"
                await mark_online()
                async with command_ws_lock:
                    if not render_video:
                        world_editor_sockets.add(websocket)
                    bridge_websockets.add(websocket)
                    lobby_bridge_websockets[lobby_id].add(websocket)
                # Ensure the lobby allows spawning virtual players while desktop host is connected
                async with AsyncSessionLocal() as session:
                    lobby_obj = await session.get(Lobby, lobby_id)
                    if lobby_obj and not lobby_obj.is_deleted:
                        listeners = list(lobby_obj.game_listeners or [])
                        changed = False
                        if "spawn_player" not in listeners:
                            listeners.append("spawn_player")
                            lobby_obj.game_listeners = listeners
                            changed = True
                        if changed:
                            await session.commit()
                    vp_res = await session.execute(
                        select(VirtualPlayer).where(
                            VirtualPlayer.lobby_id == lobby_id,
                            VirtualPlayer.is_deleted.is_(False),
                        )
                    )
                    vps = vp_res.scalars().all()
                await _sync_lobby_spawn_capability(
                    lobby_id,
                    True,
                    is_virtual=False,
                    lobby_name=lobby_obj.name if lobby_obj else None,
                )
                capability_broker.attach_role(
                    lobby_id, "world_host", host_conn_id, host_conn_id, fulfills=["sim/host"]
                )
                if render_video:
                    capability_broker.emit_proof(
                        lobby_cap_path(lobby_id, SIM_RENDERER),
                        {
                            "manifest": SIM_RENDERER_MANIFEST,
                            "value": {"provider": "desktop_3d", "active": True},
                        },
                        owner_conn=host_conn_id,
                    )
                capability_broker.subscribe(
                    f"{host_conn_id}:lobby:{lobby_id}",
                    lobby_prefix(lobby_id),
                    _send_host_cap,
                    replay=True,
                )
                # If any virtual players already have active viewers, tell the desktop host to stream
                for vp in vps:
                    if render_video and active_robot_streams.get(vp.namespace):
                        await websocket.send_json({"type": "start_stream", "robot": vp.namespace})
                await websocket.send_json({"type":"registered_virtual_host" if render_video else "registered_virtual_editor", "lobby_id":lobby_id})
                if render_video:
                    await occupy_host_seat("map", {"sim/host","video/produce"})
                    for participant in list(table_rooms.peers.values()):
                        if participant.lid == lobby_id and participant.channel:
                            await table_rooms.host_event(participant, "sync")
                logger.info("Desktop virtual host connected for lobby %s", lobby_id)
            elif msg_type == "attach_role":
                # Generic role attachment (supports multi-agent obligation fulfillment, e.g. binaural_bot)
                role_name = str(message.get("role") or "bot")
                if role_name == "host":
                    await websocket.send_json({"type": "studio_error", "detail": "Join the station to occupy its host seat."})
                    continue
                instance = str(message.get("instance") or host_conn_id)
                fulfills = list(message.get("fulfills") or [])
                capability_broker.attach_role(lobby_id, role_name, instance, host_conn_id, fulfills=fulfills)
                capability_broker.subscribe(
                    f"{host_conn_id}:lobby:{lobby_id}",
                    lobby_prefix(lobby_id),
                    _send_host_cap,
                    replay=False,
                )
                await websocket.send_json({
                    "type": "role_attached",
                    "lobby_id": lobby_id,
                    "role": role_name,
                    "instance": instance,
                    "fulfills": fulfills,
                })
            elif msg_type == "cap":
                # Unified capability envelope from desktop host / bridge / sub-agent:
                # supports both `verb == "goal"` and `verb == "proof"` (dynamic handler advertisement)
                wire = message.get("message")
                if isinstance(wire, str):
                    try:
                        parsed = json.loads(wire)
                        verb = parsed.get("verb") if isinstance(parsed, dict) else None
                    except Exception:
                        verb = None
                    if verb == "proof":
                        admitted, reason = capability_broker.admit_proof(
                            host_conn_id, wire, goal_sink=_send_host_cap
                        )
                    else:
                        admitted, reason = capability_broker.admit_goal(host_conn_id, wire, pending=pending_host_goals)
                    if not admitted:
                        await websocket.send_json({"type": "error", "error": f"cap rejected: {reason}"})
            elif msg_type == "subscribe":
                robots = [value.strip() for value in message.get("robots", []) if value.strip()]
                await register_robot_ws(websocket, robots)
                for robot in robots:
                    update_robot_heartbeat(robot)
                await send_pending_commands_to_connection(websocket, robots)
                await websocket.send_json({"type": "subscribed", "robots": robots})
                logger.info("Registered websocket %s:%s for robots: %s", peer[0], peer[1], robots)
            elif msg_type == "heartbeat":
                robots = [value.strip() for value in message.get("robots", []) if value.strip()]
                if not robots:
                    async with command_ws_lock:
                        robots = list(websocket_robot_map.get(id(websocket), []))
                for robot in robots:
                    update_robot_heartbeat(robot)
                await websocket.send_json({"type": "heartbeat", "robots": robots, "status": "ok"})
            elif msg_type == "complete":
                robot = (message.get("robot") or "").strip()
                command_id = message.get("command_id")
                status = message.get("status") or "completed"
                ack_payload = {"type": "ack", "command_id": command_id, "status": status}
                if not command_id or not robot:
                    ack_payload["error"] = "command_id and robot required"
                    await websocket.send_json(ack_payload)
                    continue
                async with AsyncSessionLocal() as session:
                    command = await session.get(RobotCommand, command_id)
                    if not command or command.robot_namespace != robot:
                        ack_payload["error"] = "command not found"
                        await websocket.send_json(ack_payload)
                        continue
                    command.status = status
                    command.message = message.get("message")
                    command.completed_at = datetime.utcnow()
                    await session.commit()
                    await cleanup_completed_commands(session, robot)
                ack_payload["recorded"] = True
                await websocket.send_json(ack_payload)
            elif msg_type == "webrtc_offer":
                # Forwarder is sending us its Hop 1 offer
                if desktop_mode != "editor":
                    await handle_forwarder_offer(websocket, message, lobby_id,
                                                 desktop_streams if desktop_mode == "map" else None)
            # Virtual World message handlers
            elif msg_type == "register_virtual_players":
                # Tauri host registering virtual players (auto-create like robots)
                players_data = message.get("players", [])
                created_players = []
                async with AsyncSessionLocal() as session:
                    for p_data in players_data:
                        namespace = p_data.get("namespace", f"virtual_{secrets.token_hex(8)}")
                        name = p_data.get("name", namespace)
                        color = p_data.get("color", "#3b82f6")
                        # Check if already exists
                        existing = await session.execute(
                            select(VirtualPlayer.id).where(
                                VirtualPlayer.namespace == namespace,
                                VirtualPlayer.lobby_id == lobby_id,
                            )
                        )
                        if existing.scalar_one_or_none() is None:
                            sx, sy, syaw = await _random_spawn_for_lobby(session, lobby_id)
                            player = VirtualPlayer(
                                lobby_id=lobby_id,
                                namespace=namespace,
                                name=name,
                                x=sx,
                                y=sy,
                                yaw=syaw,
                                color=color,
                            )
                            session.add(player)
                            await session.flush()
                            await session.refresh(player)
                            created_players.append(player)
                            logger.info("Auto-created virtual player '%s' in lobby %s", namespace, lobby_id)
                        else:
                            # Un-delete if previously soft-deleted
                            await session.execute(
                                VirtualPlayer.__table__.update()
                                .where(VirtualPlayer.namespace == namespace)
                                .where(VirtualPlayer.lobby_id == lobby_id)
                                .values(is_deleted=False)
                            )
                    await session.commit()
                # Notify about created players
                for player in created_players:
                    await notify_virtual_player_created(lobby_id, player)
                await websocket.send_json({"type": "registered", "virtual_players": [p.namespace for p in created_players]})
            elif msg_type == "get_world_state":
                # Send full world state to the requesting client
                await send_world_state(websocket, lobby_id)
            elif msg_type == "add_element":
                # Tauri host adding a world element
                element = await create_virtual_element(lobby_id, message)
                if element:
                    await _sync_active_virtual_world_elements(lobby_id)
                    await broadcast_world_element_change(lobby_id, "element_added", element, exclude_ws=websocket)
                    await websocket.send_json({"type": "ack", "msg_type": "add_element", "element_id": element.id})
            elif msg_type == "update_element":
                # Tauri host updating a world element
                element = await update_virtual_element(lobby_id, message)
                if element:
                    await _sync_active_virtual_world_elements(lobby_id)
                    await broadcast_world_element_change(lobby_id, "element_updated", element, exclude_ws=websocket)
                    await websocket.send_json({"type": "ack", "msg_type": "update_element", "element_id": element.id})
                else:
                    await websocket.send_json({"type": "error", "error": "element not found"})
            elif msg_type == "remove_element":
                # Tauri host removing a world element
                element_id = message.get("element_id")
                if await remove_virtual_element(lobby_id, element_id):
                    await _sync_active_virtual_world_elements(lobby_id)
                    await broadcast_world_element_removed(lobby_id, element_id, exclude_ws=websocket)
                    await websocket.send_json({"type": "ack", "msg_type": "remove_element", "element_id": element_id})
                else:
                    await websocket.send_json({"type": "error", "error": "element not found"})
            elif msg_type == "player_state":
                # Virtual player position/state updates from Tauri host
                await update_virtual_player_state(lobby_id, message, exclude_ws=websocket)
            else:
                await websocket.send_json({"type": "error", "error": "unknown message", "payload": message})
    except WebSocketDisconnect:
        pass
    finally:
        if used_walking:
            async with AsyncSessionLocal() as db:
                await navigation_routes.end_connection(db,walking_connection)
        station_cameras.pop(websocket, None)
        feed = station_feeds.get(lobby_id)
        if feed and feed.host is websocket:
            station_feeds.pop(lobby_id)
            await feed.close()
        if monitor:
            monitor.cancel()
        table_rooms.detach(lobby_id, websocket)
        if pending_host_goals:
            await asyncio.gather(*pending_host_goals, return_exceptions=True)
        capability_broker.unsubscribe_prefix(f"{host_conn_id}:")
        capability_broker.detach_conn(host_conn_id)
        for namespace, stream in desktop_streams.items():
            if robot_forwarder_pcs.get(namespace) is stream:
                _send_reconnect_to_browsers(namespace, "desktop_host_disconnected")
                await stream.close()
        was_editor = websocket in world_editor_sockets
        await unregister_robot_ws(websocket)
        async with command_ws_lock:
            still_connected = bool(lobby_bridge_websockets.get(lobby_id))
        if online and not still_connected:
            connected_lobby_ids.discard(lobby_id)
            await broadcast_lobby_connection(lobby_id, False)
            # Live handoff back to API-server raycast if browsers are currently
            # streaming virtual players in this lobby.
        if online and not was_editor and not (lobby_bridge_websockets.get(lobby_id, set()) - world_editor_sockets):
            await _handoff_virtual_players_to_server(lobby_id)
        table_rooms.finish(lobby_id, websocket)


def _send_reconnect_to_browsers(robot_id: str, reason: str) -> None:
    """Ask active browser viewers on Hop 2 to reconnect cleanly (e.g. host handoff)."""
    payload = json.dumps({"type": "reconnect_needed", "reason": reason})
    for ch in list(hop2_control_channels.get(robot_id, [])):
        try:
            if ch.readyState == "open":
                ch.send(payload)
        except Exception:
            pass


async def _handoff_virtual_players_to_server(lobby_id: int) -> None:
    """When the last desktop host disconnects, tell active virtual-player viewers to reconnect."""
    try:
        async with AsyncSessionLocal() as session:
            lobby_obj = await session.get(Lobby, lobby_id)
            if not lobby_obj or lobby_obj.is_deleted:
                return
            vp_res = await session.execute(
                select(VirtualPlayer).where(
                    VirtualPlayer.lobby_id == lobby_id,
                    VirtualPlayer.is_deleted.is_(False),
                )
            )
            vps = vp_res.scalars().all()
            eligible = await can_render_lobby(session, lobby_id)
    except Exception:
        return

    # Restore API-server raycast renderer proof when no desktop host owns sim/renderer
    if eligible and lobby_cap_path(lobby_id, SIM_RENDERER) not in capability_broker.facts:
        capability_broker.emit_proof(
            lobby_cap_path(lobby_id, SIM_RENDERER),
            {
                "manifest": SIM_RENDERER_MANIFEST,
                "value": {"provider": "api_raycast", "active": eligible},
            },
        )

    for vp in vps:
        ns = vp.namespace
        if robot_browser_pcs.get(ns):
            logger.info("Live handoff: desktop host left lobby %s, failing %s over to API raycast", lobby_id, ns)
            _send_reconnect_to_browsers(ns, "desktop_host_disconnected")
        old_pc = robot_forwarder_pcs.get(ns)
        if old_pc:
            robot_incoming_tracks.pop(ns, None)
            # Brief yield so SCTP flushes reconnect_needed before Hop 1 teardown closes Hop 2 PCs
            await asyncio.sleep(0.15)
            try:
                await old_pc.close()
            except Exception:
                pass


async def broadcast_lobby_connection(lobby_id: int, connected: bool) -> None:
    """Broadcast lobby connection status change to all subscribers."""
    message = {"type": "lobby_status", "lobby_id": lobby_id, "connected": connected}
    await send_lobby_event(lobby_id, message)



async def broadcast_lobby_status(robot: str, connected: bool) -> None:
    """Broadcast robot connection status change to all lobby subscribers."""
    message = {"type": "robot_status", "robot": robot, "connected": connected}
    lobby_id = await get_lobby_id_for_robot(robot)
    if lobby_id is not None:
        await send_lobby_event(lobby_id, message)



async def broadcast_chat_message(lobby_id: int, message: "ChatMessage") -> None:
    """Broadcast a chat message to all subscribers of a lobby."""
    payload = {
        "type": "chat_message",
        "lobby_id": lobby_id,
        "message": {
            "id": message.id,
            "lobby_id": message.lobby_id,
            "user_id": message.user_id,
            "user_name": message.user_name,
            "message_type": message.message_type,
            "content": message.content,
            "created_at": message.created_at.isoformat(),
        },
    }
    table_rooms.chat(lobby_id, payload["message"])
    async with chat_lock:
        dead = []
        for ws in chat_subscribers.get(lobby_id, set()):
            if not await visible_lobby(lobby_id, ws.state.user_id):
                dead.append(ws)
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            chat_subscribers[lobby_id].discard(ws)
        if not chat_subscribers.get(lobby_id):
            chat_subscribers.pop(lobby_id, None)


async def create_system_message(lobby_id: int, content: str) -> None:
    """Create and broadcast a system message for a lobby."""
    async with AsyncSessionLocal() as session:
        message = ChatMessage(
            lobby_id=lobby_id,
            user_id=None,
            user_name=None,
            message_type="system",
            content=content,
        )
        session.add(message)
        await session.commit()
        await session.refresh(message)
        await broadcast_chat_message(lobby_id, message)


async def get_lobby_id_for_robot(robot_namespace: str) -> Optional[int]:
    """Get the lobby_id for a physical robot or virtual player by its namespace."""
    async with AsyncSessionLocal() as session:
        owners = await session.scalars(
            select(Bot.lobby_id).where(Bot.ros_namespace == robot_namespace, Bot.is_deleted.is_(False))
            .union(select(VirtualPlayer.lobby_id).where(
                VirtualPlayer.namespace == robot_namespace, VirtualPlayer.is_deleted.is_(False)
            ))
        )
        lobby_ids = owners.all()
        return lobby_ids[0] if len(lobby_ids) == 1 else None



async def notify_robot_connected(robot_namespace: str) -> None:
    """Send a system message when a robot connects."""
    lobby_id = await get_lobby_id_for_robot(robot_namespace)
    if lobby_id:
        # Get bot name for a friendlier message
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Bot.name)
                .where(Bot.ros_namespace == robot_namespace)
                .where(Bot.is_deleted.is_(False))
                .limit(1)
            )
            row = result.first()
            bot_name = row[0] if row else robot_namespace
        await create_system_message(lobby_id, f"{bot_name} connected")


async def notify_robot_disconnected(robot_namespace: str) -> None:
    """Send a system message when a robot disconnects."""
    lobby_id = await get_lobby_id_for_robot(robot_namespace)
    if lobby_id:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Bot.name)
                .where(Bot.ros_namespace == robot_namespace)
                .where(Bot.is_deleted.is_(False))
                .limit(1)
            )
            row = result.first()
            bot_name = row[0] if row else robot_namespace
        await create_system_message(lobby_id, f"{bot_name} disconnected")


async def notify_streaming_started(robot_namespace: str, user_email: str) -> None:
    """Send a system message when a user starts streaming a robot."""
    lobby_id = await get_lobby_id_for_robot(robot_namespace)
    if lobby_id:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Bot.name)
                .where(Bot.ros_namespace == robot_namespace)
                .where(Bot.is_deleted.is_(False))
                .limit(1)
            )
            row = result.first()
            bot_name = row[0] if row else robot_namespace
        await create_system_message(lobby_id, f"{user_email} started streaming {bot_name}")


async def notify_streaming_stopped(robot_namespace: str, user_email: str) -> None:
    """Send a system message when a user stops streaming a robot."""
    lobby_id = await get_lobby_id_for_robot(robot_namespace)
    if lobby_id:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Bot.name)
                .where(Bot.ros_namespace == robot_namespace)
                .where(Bot.is_deleted.is_(False))
                .limit(1)
            )
            row = result.first()
            bot_name = row[0] if row else robot_namespace
        await create_system_message(lobby_id, f"{user_email} stopped streaming {bot_name}")


async def station_control_roles(db, station, user, device):
    from app.table_workflow import station_groups
    from app.routers.car_routes import car_groups, group_state
    from app.models import CarLayout
    driver, ids = await occupants(db, user)
    plan = car_groups(await station_groups(db, station), await db.get(Lobby, station), await db.get(CarLayout, driver))
    groups = await group_state(db, driver, ids, station, plan, device) if plan else []
    dedicated = next((g for g in groups if g.get("split_control") and g["mine"] and g["occupant"] == user), None)
    allowed = set()
    for role, binding in DRIVE["controls"].items():
        if dedicated and role != dedicated["split_control"]:
            continue
        matches = [g for g in groups if (g["distinct_session"] or g.get("split_control"))
                   and binding["capability"] in g["capabilities"]]
        if not matches or any(g["mine"] and g["occupant"] == user for g in matches):
            allowed.add(role)
    return allowed


drive_assignment_lock = asyncio.Lock()


def holds_other_drive_control(visit, user, device, split):
    for room in RobotControls.stations:
        for role, occupant in room.occupants.items():
            attachment = room.sessions.get(occupant.session)
            if (role != split and attachment and attachment.visit == visit and
                    attachment.account == user and attachment.device == device):
                return True
    return False


async def refresh_drive_assignments(station, visit, *, release=None):
    # A grant is checked synchronously for every packet. Refresh the live grants
    # before acknowledging a layout change, without disconnecting either video peer.
    async with drive_assignment_lock:
        async with AsyncSessionLocal() as db:
            for room in list(RobotControls.stations):
                if release:
                    held = room.occupants.get(release)
                    if held and held.visit == visit:
                        if held.session:
                            room.release(held.session, release)
                        else:
                            if held.timeout:
                                held.timeout.cancel()
                            room.forget(release)
                for session, attachment in tuple(room.sessions.items()):
                    if attachment.visit == visit and isinstance(attachment.account, int):
                        allowed = await station_control_roles(db, station, attachment.account, attachment.device)
                        room.update_allowed(session, allowed)


async def current_robot_visit(db, station, user):
    from app.models import StationVisit
    driver, _ = await occupants(db, user)
    visit = await db.get(StationVisit, driver)
    return visit.visit_id if visit and visit.station_id == station else None


async def station_stream_access(lid,uid):
    if not await visible_lobby(lid,uid):
        return False
    async with AsyncSessionLocal() as db:
        options=await db.get(StationOptions,lid)
        if not options or not options.roles:
            return True
        driver,ids=await occupants(db,uid)
        return bool((await role_state(db,driver,ids,lid))["ready"])


async def visible_lobby(lobby_id: int, user_id: int) -> Optional[Lobby]:
    async with AsyncSessionLocal() as session:
        lobby = await session.get(Lobby, lobby_id)
        if lobby and not lobby.is_deleted:
            try:
                await admit(session, user_id, lobby)
            except HTTPException:
                return None
            return lobby
    return None


async def send_lobby_event(lobby_id: int, message: dict, *, owner_and_user: Optional[int] = None,
                           exclude_ws: Optional[WebSocket] = None, owner_only: bool = False) -> None:
    if not lobby_status_subscribers:
        return
    async with AsyncSessionLocal() as session:
        lobby = await session.get(Lobby, lobby_id)
        if not lobby or lobby.is_deleted:
            return
        for ws in tuple(lobby_status_subscribers):
            user_id = ws.state.user_id
            allowed = user_id == lobby.owner_id or (not owner_only and (
                user_id == owner_and_user if owner_and_user is not None else await can_view_station(session,lobby,user_id)
            ))
            if allowed and ws is not exclude_ws:
                try:
                    await ws.send_json(message)
                except Exception:
                    lobby_status_subscribers.discard(ws)


async def authenticate_socket(websocket: WebSocket) -> Optional[tuple[int, float]]:
    try:
        message = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if not isinstance(message, dict) or message.get("type") != "authenticate":
            raise ValueError("Authentication required")
        token = str(message.get("token") or "")
        async with AsyncSessionLocal() as session:
            user = await get_current_user(f"Bearer {token}", session)
        expires = float(jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])["exp"])
        websocket.state.user_id = user.id
        return user.id, expires
    except (HTTPException, ValueError, TypeError, KeyError, JWTError, asyncio.TimeoutError):
        await websocket.close(code=1008)
    except WebSocketDisconnect:
        pass
    return None


@app.websocket("/api/ws/lobby-status")
async def lobby_status_ws(websocket: WebSocket) -> None:
    """WebSocket for browser clients to receive lobby/robot status updates and chat."""
    await websocket.accept()
    identity = await authenticate_socket(websocket)
    if identity is None:
        return
    user_id, expires = identity
    async with AsyncSessionLocal() as session:
        _, riders = await occupants(session,user_id)
        visible_ids = set(await session.scalars(select(Lobby.id).where(
            Lobby.is_deleted.is_(False), lobby_visibility(user_id,riders)
        )))
    connected_robots = [r for r in tuple(robot_forwarder_pcs) if await get_lobby_id_for_robot(r) in visible_ids]
    await websocket.send_json({"type": "connected_lobbies", "lobby_ids": list(connected_lobby_ids & visible_ids)})
    await websocket.send_json({"type": "connected_robots", "robots": connected_robots})
    lobby_status_subscribers.add(websocket)
    # Track which lobbies this websocket is subscribed to for chat & capabilities
    subscribed_lobbies: set[int] = set()
    ws_conn_id = f"ws:{id(websocket)}"

    async def _send_ws_cap(lid: int, wire: str) -> None:
        try:
            if await visible_lobby(lid, user_id):
                await websocket.send_json({"type": "cap", "lobby_id": lid, "message": wire})
        except Exception:
            pass

    try:
        while True:
            text = await asyncio.wait_for(websocket.receive_text(), max(0, expires - datetime.now(timezone.utc).timestamp()))
            try:
                data = json.loads(text)
                msg_type = data.get("type")
                lobby_id = data.get("lobby_id")

                if msg_type == "delete_virtual_player":
                    lobby_id = await get_lobby_id_for_robot(str(data.get("namespace") or ""))
                if not lobby_id:
                    continue
                lobby_obj = await visible_lobby(int(lobby_id), user_id)
                if not lobby_obj or (msg_type == "delete_virtual_player" and lobby_obj.owner_id != user_id):
                    await websocket.send_json({"type": "error", "error": "Lobby access denied"})
                    continue

                if msg_type == "subscribe_chat" and lobby_id:
                    lobby_id = int(lobby_id)
                    async with chat_lock:
                        chat_subscribers[lobby_id].add(websocket)
                    subscribed_lobbies.add(lobby_id)
                    logger.debug("WS subscribed to chat for lobby %d", lobby_id)

                elif msg_type == "unsubscribe_chat" and lobby_id:
                    lobby_id = int(lobby_id)
                    async with chat_lock:
                        chat_subscribers[lobby_id].discard(websocket)
                        if not chat_subscribers[lobby_id]:
                            chat_subscribers.pop(lobby_id, None)
                    subscribed_lobbies.discard(lobby_id)
                    logger.debug("WS unsubscribed from chat for lobby %d", lobby_id)

                elif msg_type == "subscribe_lobby_caps" and lobby_id:
                    lobby_id = int(lobby_id)
                    req_role = str(data.get("role") or "pilot")
                    if req_role not in ("pilot", "viewer"):
                        req_role = "pilot"
                    is_owner = lobby_obj.owner_id == user_id
                    if lobby_obj and not lobby_obj.is_deleted:
                        enabled = bool(
                            "spawn_player" in (lobby_obj.game_listeners or [])
                        )
                        _ensure_lobby_core_capabilities(
                            lobby_id,
                            enabled,
                            is_virtual=lobby_obj.is_virtual,
                            lobby_name=lobby_obj.name,
                        )

                    capability_broker.attach_role(lobby_id, req_role, ws_conn_id, ws_conn_id)
                    if is_owner:
                        capability_broker.attach_role(lobby_id, "lobby_owner", ws_conn_id, ws_conn_id)

                    capability_broker.subscribe(
                        f"{ws_conn_id}:lobby:{lobby_id}",
                        lobby_prefix(lobby_id),
                        lambda wire, lid=lobby_id: _send_ws_cap(lid, wire),
                        replay=True,
                    )

                elif msg_type == "cap" and lobby_id:
                    lobby_id = int(lobby_id)
                    wire = data.get("message")
                    if isinstance(wire, str):
                        try:
                            parsed = json.loads(wire)
                            verb = parsed.get("verb") if isinstance(parsed, dict) else None
                        except (ValueError, TypeError):
                            continue
                        path = parsed.get("path") if isinstance(parsed, dict) else None
                        if not isinstance(path, str) or not (path == f"lobby:{lobby_id}" or path.startswith(lobby_prefix(lobby_id))):
                            await websocket.send_json({"type": "error", "error": "Capability outside lobby"})
                            continue
                        if verb == "proof":
                            admitted, reason = capability_broker.admit_proof(
                                ws_conn_id,
                                wire,
                                goal_sink=lambda w, lid=lobby_id: _send_ws_cap(lid, w),
                            )
                        else:
                            admitted, reason = capability_broker.admit_goal(ws_conn_id, wire)
                        if not admitted:
                            await websocket.send_json({
                                "type": "error",
                                "error": f"Lobby capability rejected: {reason}",
                            })

                elif msg_type == "request_virtual_player" and lobby_id:
                    # Browser requesting a new virtual player
                    lobby_id = int(lobby_id)
                    name = data.get("name", "Player")
                    color = data.get("color", "#3b82f6")
                    player = await create_virtual_player_ws(lobby_id, name, color)
                    if player:
                        await notify_virtual_player_created(lobby_id, player)
                        logger.info("Created virtual player %s in lobby %d", player.namespace, lobby_id)
                    else:
                        await websocket.send_json({"type": "error", "error": "Failed to create virtual player"})

                elif msg_type == "delete_virtual_player":
                    # Browser requesting to delete a virtual player
                    namespace = data.get("namespace")
                    if namespace:
                        lobby_id = await delete_virtual_player_ws(namespace, lobby_id)
                        if lobby_id:
                            await notify_virtual_player_deleted(lobby_id, namespace)
                            logger.info("Deleted virtual player %s", namespace)
                        else:
                            await websocket.send_json({"type": "error", "error": "Virtual player not found"})

            except (json.JSONDecodeError, ValueError):
                pass  # Ignore invalid messages
    except asyncio.TimeoutError:
        await websocket.close(code=1008)
    except WebSocketDisconnect:
        pass
    finally:
        capability_broker.unsubscribe_prefix(f"{ws_conn_id}:")
        capability_broker.detach_conn(ws_conn_id)
        async with lobby_status_lock:
            lobby_status_subscribers.discard(websocket)
        # Clean up chat subscriptions
        async with chat_lock:
            for lobby_id in subscribed_lobbies:
                chat_subscribers[lobby_id].discard(websocket)
                if not chat_subscribers[lobby_id]:
                    chat_subscribers.pop(lobby_id, None)


@app.websocket("/api/ws/{robot_id}")
async def websocket_proxy(websocket: WebSocket, robot_id: str) -> None:
    await websocket.accept()
    identity = await authenticate_socket(websocket)
    if identity is None:
        return
    user_id, expires = identity
    lobby_id = await get_lobby_id_for_robot(robot_id)
    if lobby_id is None or not await station_stream_access(lobby_id, user_id):
        await websocket.close(code=1008)
        return
    # Subscribe to telemetry for this robot
    async with telemetry_ws_lock:
        telemetry_subscribers[robot_id].add(websocket)
    # Send current telemetry state if available
    current_telemetry = latest_telemetry.get(robot_id)
    if current_telemetry:
        await websocket.send_json({
            "type": "telemetry",
            "robot": robot_id,
            **current_telemetry
        })
    else:
        await websocket.send_json({
            "type": "telemetry",
            "robot": robot_id,
            "linear_speed": 0.0,
            "angular_speed": 0.0,
            "message": "Waiting for robot telemetry..."
        })
    try:
        while True:
            data = await asyncio.wait_for(websocket.receive_text(), max(0, expires - datetime.now(timezone.utc).timestamp()))
            logger.debug("Received WS payload for %s: %s", robot_id, data)
    except asyncio.TimeoutError:
        await websocket.close(code=1008)
    except WebSocketDisconnect:
        logger.info("Client disconnected from %s WS", robot_id)
    finally:
        async with telemetry_ws_lock:
            telemetry_subscribers[robot_id].discard(websocket)
            if not telemetry_subscribers[robot_id]:
                telemetry_subscribers.pop(robot_id, None)


def clear_forwarder_tracks(robot: str) -> None:
    robot_incoming_tracks.pop(robot, None)
    robot_incoming_audio_tracks.pop(robot, None)
    for tracks in (robot_named_video_tracks, robot_named_audio_tracks):
        for key in [key for key in tracks if key[0] == robot]:
            del tracks[key]


async def handle_forwarder_offer(ws: WebSocket, message: dict, lobby_id: int, owned_streams=None) -> None:
    """Hop 1: accept the forwarder's WebRTC offer, store the incoming track.

    Bidirectional: receives video + robot audio, sends browser audio.
    Also handles data channels for telemetry (receive) and control (send).
    """
    robot = (message.get("robot") or "").strip()
    sdp = message.get("sdp", "")
    offer_type = message.get("offer_type", "offer")

    if not robot or not sdp:
        await ws.send_json({"type": "webrtc_answer", "robot": robot, "error": "missing robot or sdp"})
        return

    if await get_lobby_id_for_robot(robot) != lobby_id:
        await ws.send_json({"type": "webrtc_answer", "error": "Robot does not belong to this lobby"})
        return

    # If a server-side internal virtual world track was running for this player,
    # tear it down cleanly so the external forwarder / desktop host takes over.
    handoff_from_virtual = robot in virtual_ns_world
    if handoff_from_virtual:
        await teardown_virtual_source(robot)

    # Tear down any existing Hop 1 PC for this robot (reconnect case)
    old_pc = robot_forwarder_pcs.get(robot)
    if old_pc:
        await old_pc.close()
    clear_forwarder_tracks(robot)

    # Clean up old browser audio relay track
    old_relay = browser_audio_relay_tracks.pop(robot, None)
    if old_relay:
        old_relay.stop()

    # Clean up old data channels
    hop1_telemetry_channels.pop(robot, None)
    hop1_control_channels.pop(robot, None)
    hop1_scan_channels.pop(robot, None)
    slam_processors.pop(robot, None)
    hop1_slam_map_channels.pop(robot, None)
    slam_toolbox_robots.discard(robot)

    pc = RTCPeerConnection()
    robot_forwarder_pcs[robot] = pc
    if owned_streams is not None:
        owned_streams[robot] = pc
    asyncio.create_task(broadcast_lobby_status(robot, True))
    asyncio.create_task(notify_robot_connected(robot))

    # Attach this robot/forwarder as a `bot` role in its lobby and declare its
    # typed audio produce/consume endpoints (consumer policy = unanimous vote).
    bot_lobby_id = await get_lobby_id_for_robot(robot)
    if bot_lobby_id is not None:
        bot_conn = f"bot:{robot}"
        capability_broker.attach_role(bot_lobby_id, "bot", robot, bot_conn, fulfills=["video/produce"])
        capability_broker.declare_audio_endpoint(
            bot_lobby_id,
            "bot",
            robot,
            "produce",
            channels="mono",
            active=True,
            allow=[f"lobby:{bot_lobby_id}/role/pilot/*"],
            owner_conn=bot_conn,
        )
        capability_broker.declare_audio_endpoint(
            bot_lobby_id,
            "bot",
            robot,
            "consume",
            channels="mono",
            active=True,
            policy=f"unanimous_vote:{robot}",
            owner_conn=bot_conn,
        )

    # Keep decoding live inputs even before a viewer subscribes. Otherwise
    # aiortc queues every decoded frame until the first consumer reads it.
    idle_sink = MediaBlackhole()

    @pc.on("track")
    def on_track(track: MediaStreamTrack) -> None:
        logger.info("SFU: received %s track from forwarder for %s", track.kind, robot)
        if track.kind == "video":
            idle_sink.addTrack(media_relay.subscribe(track, buffered=False))
            existing_v_ports = [p for (r, p) in robot_named_video_tracks.keys() if r == robot]
            if not existing_v_ports:
                robot_incoming_tracks[robot] = track
                robot_named_video_tracks[(robot, "video/main")] = track
            else:
                port_name = f"video/cam_{len(existing_v_ports) + 1}"
                robot_named_video_tracks[(robot, port_name)] = track
                logger.info("SFU: stored additional video stream %s on %s", port_name, robot)
            logger.info("SFU: stored video track for %s (id=%s, type=%s, readyState=%s)",
                        robot, track.id, type(track).__name__, getattr(track, 'readyState', 'unknown'))
            evt = robot_track_ready.get(robot)
            if evt:
                evt.set()
            if handoff_from_virtual and robot_browser_pcs.get(robot):
                logger.info("Live handoff: desktop host ready for %s, requesting browser reconnect", robot)
                _send_reconnect_to_browsers(robot, "desktop_host_connected")
        elif track.kind == "audio":
            # Wrap with Hop1AudioTrack to log RMS values & support multi-audio ports per bot
            wrapped_track = Hop1AudioTrack(track, robot)
            idle_sink.addTrack(media_relay.subscribe(wrapped_track, buffered=False))
            existing_a_ports = [p for (r, p) in robot_named_audio_tracks.keys() if r == robot and p != "audio/main"]
            if not existing_a_ports:
                robot_incoming_audio_tracks[robot] = wrapped_track
                robot_named_audio_tracks[(robot, "audio/main")] = wrapped_track
                robot_named_audio_tracks[(robot, "audio/mic_1")] = wrapped_track
            else:
                port_name = f"audio/mic_{len(existing_a_ports) + 1}"
                robot_named_audio_tracks[(robot, port_name)] = wrapped_track
                logger.info("SFU: stored additional audio stream %s on %s", port_name, robot)
            logger.info("SFU: stored audio track for %s (wrapped with Hop1AudioTrack)", robot)

            # Set audio track ready event
            audio_evt = robot_audio_track_ready.get(robot)
            if audio_evt:
                audio_evt.set()

    @pc.on("datachannel")
    def on_datachannel(channel: RTCDataChannel) -> None:
        """Handle incoming data channels from ros-bridge (telemetry, map)."""
        logger.info("SFU Hop1: received data channel '%s' from ros-bridge for %s", channel.label, robot)
        if channel.label == "telemetry":
            hop1_telemetry_channels[robot] = channel

            @channel.on("message")
            def on_telemetry_message(message: str) -> None:
                _relay_telemetry_to_browsers(robot, message)

            @channel.on("open")
            def on_open() -> None:
                logger.info("SFU Hop1: telemetry data channel open for %s", robot)

            @channel.on("close")
            def on_close() -> None:
                logger.info("SFU Hop1: telemetry data channel closed for %s", robot)
                hop1_telemetry_channels.pop(robot, None)

        elif channel.label == "scan":
            hop1_scan_channels[robot] = channel
            logger.info("SFU Hop1: scan channel received for %s, state=%s", robot, channel.readyState)

            # Create SLAM processor for this robot if not exists
            if robot not in slam_processors:
                slam_processors[robot] = SlamProcessor(
                    robot,
                    downsample=settings.slam_map_downsample,
                    map_update_interval=settings.slam_map_update_interval,
                )
                logger.info("SFU Hop1: created SlamProcessor for %s", robot)

            # Create the handler once with closure over robot
            scan_count = [0]

            @channel.on("message")
            def on_scan_message(message: str) -> None:
                scan_count[0] += 1
                if scan_count[0] <= 3 or scan_count[0] % 100 == 0:
                    logger.info("SFU Hop1: received scan message %d for %s (len=%d)",
                                scan_count[0], robot, len(message))
                try:
                    scan_data = json.loads(message)
                    supplied = capability_broker.facts.get(cap_path(robot, "navigation/map"), {}).get("value")
                    if isinstance(supplied, dict) and supplied.get("map_id") and supplied.get("transport") != "map":
                        return
                    processor = slam_processors.get(robot)
                    if processor and robot not in slam_toolbox_robots:
                        map_update = processor.process_scan(scan_data)
                        # If slam_toolbox is providing this robot's map (Design B),
                        # let it win — don't also broadcast the fallback grid.
                        if map_update and robot not in slam_toolbox_robots:
                            logger.info("SFU Hop1: sending map update for %s (scan %d)", robot, processor.scan_count)
                            _relay_map_to_browsers(robot, json.dumps(map_update))
                    elif not processor:
                        logger.warning("SFU Hop1: no SLAM processor for %s", robot)
                except Exception as e:
                    logger.warning("SFU Hop1: scan processing error for %s: %s", robot, e, exc_info=True)

            @channel.on("open")
            def on_scan_open() -> None:
                logger.info("SFU Hop1: scan data channel open for %s", robot)

            @channel.on("close")
            def on_scan_close() -> None:
                logger.info("SFU Hop1: scan data channel closed for %s", robot)
                hop1_scan_channels.pop(robot, None)

        elif channel.label == "slam_map":
            # Map produced by server-side slam_toolbox (in ros-bridge). Relay it
            # straight to browsers. The ros-bridge opens this channel for every
            # robot even when slam_toolbox produces nothing, so only mark the
            # robot as slam_toolbox-managed (which mutes the scan-based fallback
            # SlamProcessor) once an actual map message arrives.
            hop1_slam_map_channels[robot] = channel
            logger.info("SFU Hop1: slam_map channel received for %s", robot)

            @channel.on("message")
            def on_slam_map_message(message: str) -> None:
                if robot not in slam_toolbox_robots:
                    slam_toolbox_robots.add(robot)
                    logger.info("SFU Hop1: slam_toolbox map active for %s, muting fallback", robot)
                _relay_map_to_browsers(robot, message)

            @channel.on("open")
            def on_slam_map_open() -> None:
                logger.info("SFU Hop1: slam_map data channel open for %s", robot)

            @channel.on("close")
            def on_slam_map_close() -> None:
                logger.info("SFU Hop1: slam_map data channel closed for %s", robot)
                hop1_slam_map_channels.pop(robot, None)
                slam_toolbox_robots.discard(robot)

    @pc.on("connectionstatechange")
    async def on_state() -> None:
        state = pc.connectionState
        logger.info("SFU Hop1 state for %s: %s", robot, state)
        if state in ("failed", "closed", "disconnected"):
            await idle_sink.stop()
            if robot_forwarder_pcs.get(robot) is not pc:
                return
            clear_forwarder_tracks(robot)
            robot_forwarder_pcs.pop(robot, None)
            asyncio.create_task(broadcast_lobby_status(robot, False))
            asyncio.create_task(notify_robot_disconnected(robot))
            # Clean up browser audio relay (browser->robot direction)
            relay = browser_audio_relay_tracks.pop(robot, None)
            if relay:
                relay.stop()
            # Clean up data channels
            hop1_telemetry_channels.pop(robot, None)
            hop1_control_channels.pop(robot, None)
            capability_broker.hop1_closed(robot)
            capability_broker.detach_conn(f"bot:{robot}")
            hop1_scan_channels.pop(robot, None)
            hop2_telemetry_channels.pop(robot, None)
            hop2_control_channels.pop(robot, None)
            hop2_map_channels.pop(robot, None)
            # Clean up group audio mixer and control aggregator for this robot
            mixer = group_audio_mixers.pop(robot, None)
            agg = control_aggregators.pop(robot, None)
            if agg:
                agg.stop()
            # Close all Hop 2 PCs for this robot
            browser_pcs = robot_browser_pcs.pop(robot, [])
            for bpc in browser_pcs:
                await bpc.close()
            await pc.close()

    # First set remote description to know what transceivers are available
    offer = RTCSessionDescription(sdp=sdp, type=offer_type)

    await pc.setRemoteDescription(offer)
    await idle_sink.start()

    # Create browser audio relay track to send browser mic audio to ros-bridge
    # only if the incoming offer includes an audio transceiver (video-only hosts
    # such as the desktop virtual lobby omit audio to keep SDP m-lines matched).
    has_audio_m_line = any(t.kind == "audio" for t in pc.getTransceivers())
    if has_audio_m_line:
        browser_relay = BrowserAudioRelayTrack(robot)
        browser_audio_relay_tracks[robot] = browser_relay

        # Check PC state first to avoid race with ICE failure
        if pc.connectionState in ("closed", "failed"):
            logger.warning("SFU Hop1: PC already closed/failed for %s, aborting", robot)
            return
        pc.addTrack(browser_relay)
        logger.info("SFU Hop1: added browser audio relay for %s", robot)
    else:
        logger.info("SFU Hop1: video-only offer for %s (skipping browser audio relay)", robot)

    # Create control data channel to send commands to ros-bridge
    control_channel = pc.createDataChannel("control", ordered=False)
    hop1_control_channels[robot] = control_channel

    @control_channel.on("open")
    def on_control_open() -> None:
        logger.info("SFU Hop1: control data channel open for %s", robot)

    @control_channel.on("close")
    def on_control_close() -> None:
        logger.info("SFU Hop1: control data channel closed for %s", robot)
        hop1_control_channels.pop(robot, None)

    # Create capability data channel (goal/proof envelopes; ordered+reliable —
    # prev-chains rely on it far less than joy traffic relies on latency)
    cap_channel = pc.createDataChannel("cap")
    capability_broker.hop1_open(robot, cap_channel)

    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)

    await ws.send_json({
        "type": "webrtc_answer",
        "robot": robot,
        "sdp": pc.localDescription.sdp,
        "answer_type": pc.localDescription.type,
    })
    logger.info("SFU: sent Hop1 answer for %s", robot)


@app.post("/api/robots/{robot_id}/webrtc")
async def start_webrtc(
    robot_id: str,
    offer: WebRTCOffer,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Hop 2: relay the forwarder's track to this browser viewer.

    Bidirectional: sends video + robot audio, receives browser audio.
    Also handles data channels for telemetry (send) and control (receive).
    Supports renegotiation (e.g., when browser adds mic track).
    """
    if not robot_id.startswith("pipe:"):
        lobby_id = await get_lobby_id_for_robot(robot_id)
        if lobby_id is None or not await station_stream_access(lobby_id, current_user.id):
            raise HTTPException(status_code=403, detail="Robot access denied")
    # Check if this is a renegotiation (user already has a PC for this robot)
    # Include client_id to allow same user on multiple devices
    client_id = offer.client_id or "default"
    user_pc_key = f"{robot_id}:{current_user.email}:{client_id}"

    # Get or create a lock for this user to serialize signaling operations
    if user_pc_key not in user_signaling_locks:
        user_signaling_locks[user_pc_key] = asyncio.Lock()
    signaling_lock = user_signaling_locks[user_pc_key]

    # Try to acquire lock with timeout - if another request is processing, wait briefly
    try:
        async with asyncio.timeout(5.0):
            await signaling_lock.acquire()
    except asyncio.TimeoutError:
        logger.warning("SFU Hop2: signaling lock timeout for %s", user_pc_key)
        raise HTTPException(status_code=409, detail="Signaling busy, try again")

    try:
        return await _handle_browser_offer_inner(robot_id, offer, current_user, user_pc_key)
    finally:
        signaling_lock.release()


async def _handle_browser_offer_inner(
    robot_id: str,
    offer: WebRTCOffer,
    current_user: User,
    user_pc_key: str,
) -> dict[str, str]:
    """Inner implementation of browser offer handling (called with lock held)."""
    existing_pc = browser_user_pcs.get(user_pc_key)
    logger.info("SFU Hop2: offer for %s (user=%s, existing_pc=%s, state=%s, sig=%s)",
                robot_id, current_user.email, existing_pc is not None,
                existing_pc.connectionState if existing_pc else "none",
                existing_pc.signalingState if existing_pc else "none")

    # Only renegotiate if PC is fully connected and in stable signaling state
    if existing_pc and existing_pc.connectionState == "connected":
        # Check signaling state - can only accept offer in "stable" state
        if existing_pc.signalingState != "stable":
            # PC is stuck in non-stable state (previous renegotiation might have failed)
            # Close it and proceed to create a new one
            logger.warning("SFU Hop2: closing stuck PC for %s (signaling state=%s, will create new)",
                          user_pc_key, existing_pc.signalingState)
            browser_user_pcs.pop(user_pc_key, None)
            pcs = robot_browser_pcs.get(robot_id, [])
            if existing_pc in pcs:
                pcs.remove(existing_pc)
            try:
                await existing_pc.close()
            except Exception:
                pass
            existing_pc = None  # Fall through to new PC creation

    if existing_pc and existing_pc.connectionState == "connected":
        # Renegotiation: reuse existing PC (signaling state is stable)
        logger.info("SFU Hop2: renegotiating for %s (user=%s)", robot_id, current_user.email)
        pc = existing_pc
        try:
            # First set remote description to parse browser's offer and create transceivers
            await pc.setRemoteDescription(RTCSessionDescription(sdp=offer.sdp, type=offer.type))

            # Now bind pending relayed audio tracks to the transceivers browser created
            added_relayed = add_pending_relayed_audio_to_pc(user_pc_key, pc, offer.sdp)
            if added_relayed > 0:
                logger.info("SFU Hop2: bound %d pending relayed audio tracks during renegotiation for %s",
                           added_relayed, user_pc_key)

            # Log transceiver state after binding
            for i, trans in enumerate(pc.getTransceivers()):
                logger.info("SFU Hop2: transceiver %d - kind=%s, direction=%s, sender.track=%s",
                           i, trans.kind, trans.direction,
                           trans.sender.track.id if trans.sender.track else None)

            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        except Exception as e:
            logger.error("SFU Hop2: renegotiation failed for %s: %s", user_pc_key, e)
            # If renegotiation fails, close the stale PC and let client reconnect
            browser_user_pcs.pop(user_pc_key, None)
            pcs = robot_browser_pcs.get(robot_id, [])
            if existing_pc in pcs:
                pcs.remove(existing_pc)
            try:
                await existing_pc.close()
            except Exception:
                pass
            raise HTTPException(status_code=503, detail="Renegotiation failed, please reconnect")

    # Clean up existing PC if it exists but isn't connected
    if existing_pc:
        logger.info("SFU Hop2: closing stale PC for %s (state=%s)", user_pc_key, existing_pc.connectionState)
        browser_user_pcs.pop(user_pc_key, None)
        pcs = robot_browser_pcs.get(robot_id, [])
        if existing_pc in pcs:
            pcs.remove(existing_pc)
        await existing_pc.close()

    # Enforce user-gated ownership for composed MediaPipe outputs (`pipe:<id>`)
    if robot_id.startswith("pipe:"):
        try:
            pid = int(robot_id.split(":", 1)[1])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid pipe namespace") from exc
        async with AsyncSessionLocal() as pipe_db:
            mp = await pipe_db.get(MediaPipe, pid)
            if not mp or mp.creator_user_id != current_user.id:
                raise HTTPException(status_code=403, detail="Not authorized to view this media pipe")
            if mp.status != "active":
                raise HTTPException(status_code=409, detail=f"Media pipe is not active (status: {mp.status})")

    # Enforce lobby billing for non-owner streamers when billing is enabled
    active_billing_session_dict: Optional[dict[str, Any]] = None
    drive_visit = None
    billing_lobby_id = await get_lobby_id_for_robot(robot_id)
    if billing_lobby_id is not None:
        async with AsyncSessionLocal() as billing_db:
            b_lobby = await billing_db.get(Lobby, billing_lobby_id)
            if b_lobby and b_lobby.robot_preset:
                selected = await billing_db.get(RobotEquipment, billing_lobby_id)
                if selected and selected.rover != robot_id:
                    raise HTTPException(403, "This rover is not selected for the station")
                drive_visit = await current_robot_visit(billing_db, billing_lobby_id, current_user.id)
                if drive_visit is None:
                    raise HTTPException(403, "Visit this station before connecting to its rover")
            if b_lobby and not b_lobby.is_deleted and b_lobby.owner_id != current_user.id:
                cfg_res = await billing_db.execute(
                    select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == billing_lobby_id)
                )
                b_cfg = cfg_res.scalar_one_or_none()
                if b_cfg and b_cfg.enabled:
                    # First check if ANOTHER user holds an exclusive active reserved block right now
                    now_utc = datetime.utcnow()
                    occ_now = await _get_occupying_sessions(billing_db, billing_lobby_id, robot_id)
                    for occ_bs, w_start, w_end in occ_now:
                        if (
                            occ_bs.user_id != current_user.id
                            and occ_bs.status in ("active", "scheduled")
                            and occ_bs.booking_type == "reserved"
                            and w_start <= now_utc < w_end
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "message": "This bot is currently reserved by another user",
                                    "status": "reserved_by_other",
                                    "reserved_until": w_end.isoformat() + "Z",
                                },
                            )

                    sample_quote = evaluate_rate_card(
                        list(b_cfg.rate_card_json or []),
                        bot_namespace=robot_id,
                        duration_seconds=900.0,  # 15-minute reference quote
                        currency=b_cfg.currency,
                    )
                    if sample_quote["total_cents"] > 0:
                        active_bs = await _find_active_billing_session(
                            billing_db, billing_lobby_id, robot_id, current_user.id
                        )
                        if active_bs is not None:
                            active_billing_session_dict = _billing_session_to_dict(active_bs)
                        if active_bs is None:
                            upcoming_bs = await _find_upcoming_scheduled_session(
                                billing_db, billing_lobby_id, robot_id, current_user.id
                            )
                            if upcoming_bs is not None:
                                raise HTTPException(
                                    status_code=409,
                                    detail={
                                        "message": "Your reserved time block has not started yet",
                                        "status": "scheduled",
                                        "session_id": upcoming_bs.id,
                                        "scheduled_start": upcoming_bs.scheduled_start.isoformat() + "Z",
                                        "scheduled_end": upcoming_bs.scheduled_end.isoformat() + "Z",
                                    },
                                )
                            pending_bs = await _find_pending_approval_session(
                                billing_db, billing_lobby_id, robot_id, current_user.id
                            )
                            if pending_bs is not None:
                                raise HTTPException(
                                    status_code=402,
                                    detail={
                                        "message": "Reservation payment authorized and awaiting lobby owner approval",
                                        "status": "pending_approval",
                                        "session_id": pending_bs.id,
                                        "lobby_id": billing_lobby_id,
                                        "bot_namespace": robot_id,
                                    },
                                )
                            raise HTTPException(
                                status_code=402,
                                detail={
                                    "message": "Payment required to stream this bot",
                                    "status": "payment_required",
                                    "booking_mode": b_cfg.booking_mode or "hybrid",
                                    "require_reservation_approval": bool(b_cfg.require_reservation_approval),
                                    "lobby_id": billing_lobby_id,
                                    "bot_namespace": robot_id,
                                    "quote": sample_quote,
                                },
                            )
                        if active_bs.started_at is None:
                            active_bs.started_at = datetime.utcnow()
                            await billing_db.commit()

    # Internal virtual lobby: if this namespace is a virtual player and no real
    # forwarder/desktop host is producing, generate the first-person view server-side.
    await ensure_virtual_source(robot_id)

    # Track active viewers and trigger stream start if first viewer or no track yet
    was_empty = not active_robot_streams.get(robot_id)
    active_robot_streams[robot_id].add(current_user.email)
    asyncio.create_task(notify_streaming_started(robot_id, current_user.email))
    if was_empty or robot_id not in robot_incoming_tracks:
        await notify_bridge_stream(robot_id, True)

    # Resolve lobby-private media graph video & audio overrides (e.g. internal compositor or bot audio/mic_2!)
    lobby_routes = lobby_resolved_routes.get(billing_lobby_id) if billing_lobby_id is not None else None
    routed_video_track: Optional[MediaStreamTrack] = None
    if lobby_routes:
        uvr = lobby_routes.get("user_video_route") or {}
        if uvr.get("type") == "compositor" and uvr.get("output_namespace"):
            routed_video_track = robot_incoming_tracks.get(uvr["output_namespace"])
        elif (lobby_routes.get("bot_video_overrides") or {}).get(robot_id):
            v_port = lobby_routes["bot_video_overrides"][robot_id]
            routed_video_track = robot_named_video_tracks.get((robot_id, v_port))

    # Wait for forwarder track if not yet available
    incoming_track = routed_video_track or robot_incoming_tracks.get(robot_id)
    if not incoming_track:
        evt = robot_track_ready.setdefault(robot_id, asyncio.Event())
        evt.clear()
        # Re-check after clear in case track arrived right before clear()
        incoming_track = robot_incoming_tracks.get(robot_id)
        if not incoming_track:
            try:
                await asyncio.wait_for(evt.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                active_robot_streams[robot_id].discard(current_user.email)
                raise HTTPException(status_code=503, detail="Video stream not available yet")
            incoming_track = robot_incoming_tracks.get(robot_id)
            if not incoming_track:
                active_robot_streams[robot_id].discard(current_user.email)
                raise HTTPException(status_code=503, detail="Video stream not available")

    # Create a relayed copy of the video track for this browser (no re-encoding)
    relayed_video_track = media_relay.subscribe(incoming_track, buffered=False)

    # Use MediaRelay for audio — honoring lobby-private audio mixer & multi-audio port routing!
    incoming_audio_track = None
    if lobby_routes:
        uar = lobby_routes.get("user_audio_route") or {}
        if uar.get("type") == "audio_mixer" and uar.get("output_namespace"):
            incoming_audio_track = robot_incoming_audio_tracks.get(uar["output_namespace"])
        if incoming_audio_track is None:
            a_port = (lobby_routes.get("bot_audio_overrides") or {}).get(robot_id)
            if a_port:
                incoming_audio_track = robot_named_audio_tracks.get((robot_id, a_port))
        if incoming_audio_track is None and uar.get("bot_namespace") and uar.get("port"):
            incoming_audio_track = robot_named_audio_tracks.get((uar["bot_namespace"], uar["port"]))
    if incoming_audio_track is None:
        incoming_audio_track = robot_incoming_audio_tracks.get(robot_id)
    relayed_audio_track = None
    if incoming_audio_track:
        relayed_audio_track = media_relay.subscribe(incoming_audio_track, buffered=False)
        logger.info("SFU Hop2: subscribed audio via MediaRelay for %s", robot_id)
    else:
        logger.warning("SFU Hop2: no audio track for %s", robot_id)

    pc = RTCPeerConnection()
    robot_browser_pcs[robot_id].append(pc)
    browser_user_pcs[user_pc_key] = pc  # Track PC by user for renegotiation
    logger.info("SFU Hop2: stored PC for key=%s, total_user_pcs=%d", user_pc_key, len(browser_user_pcs))

    # Resolve lobby and attach this browser streamer to its `pilot` role instance
    # with typed audio/produce & audio/consume endpoints and standard route bindings.
    stream_lobby_id = await get_lobby_id_for_robot(robot_id) or 0
    capability_broker.attach_role(stream_lobby_id, "pilot", user_pc_key, user_pc_key)
    pilot_prod_path = capability_broker.declare_audio_endpoint(
        stream_lobby_id,
        "pilot",
        user_pc_key,
        "produce",
        channels="mono",
        active=False,
        allow=[],
        owner_conn=user_pc_key,
    )
    capability_broker.declare_audio_endpoint(
        stream_lobby_id,
        "pilot",
        user_pc_key,
        "consume",
        channels="stereo",
        active=True,
        policy="allow_role:pilot",
        owner_conn=user_pc_key,
    )
    # Ensure lobby group-voice consumer and robot speaker consumer endpoints exist
    group_cons_path = role_audio_path(stream_lobby_id, "pilot", "group", "consume")
    if group_cons_path not in capability_broker.facts:
        capability_broker.declare_audio_endpoint(
            stream_lobby_id,
            "pilot",
            "group",
            "consume",
            channels="stereo",
            active=True,
            policy="allow_role:pilot",
        )
    bot_cons_path = role_audio_path(stream_lobby_id, "bot", robot_id, "consume")
    if bot_cons_path not in capability_broker.facts:
        capability_broker.declare_audio_endpoint(
            stream_lobby_id,
            "bot",
            robot_id,
            "consume",
            channels="mono",
            active=True,
            policy=f"unanimous_vote:{robot_id}",
        )
    capability_broker.set_audio_route(
        stream_lobby_id,
        f"group:{user_pc_key}",
        pilot_prod_path,
        group_cons_path,
        channel_map="mono->stereo",
        writer="server",
    )
    capability_broker.set_audio_route(
        stream_lobby_id,
        f"robot:{user_pc_key}",
        pilot_prod_path,
        bot_cons_path,
        channel_map="mono->mono",
        writer="server",
    )

    @pc.on("track")
    def on_browser_track(track: MediaStreamTrack) -> None:
        """Handle incoming audio track from browser mic."""
        logger.info("SFU Hop2: received track kind=%s for %s (user=%s, id=%s)",
                   track.kind, robot_id, current_user.email, track.id)
        if track.kind == "audio":
            logger.info("SFU Hop2: starting audio forwarding for %s (user=%s)", robot_id, current_user.email)
            # Store the actual track for MediaRelay (for group audio to other users)
            user_incoming_audio_tracks[user_pc_key] = track
            logger.info("SFU Hop2: stored user audio track for %s (id=%s)", user_pc_key, track.id)

            # Cancel any existing forwarding task for this user
            old_task = browser_audio_forward_tasks.pop(user_pc_key, None)
            if old_task and not old_task.done():
                logger.info("SFU Hop2: cancelling old audio forward task for %s", user_pc_key)
                old_task.cancel()
            # Start new forwarding task (pass user_key for group audio)
            task = asyncio.ensure_future(_forward_browser_audio(robot_id, track, user_pc_key))
            browser_audio_forward_tasks[user_pc_key] = task

            # Relay this user's audio to existing users via browser-initiated renegotiation
            asyncio.ensure_future(relay_new_user_audio_to_existing_users(robot_id, user_pc_key))

    driver_seat = get_or_create_control_aggregator(robot_id).driver_seat if drive_visit else None
    # The connection handle is private to this authenticated peer. A reconnect
    # uses the session's resume credential and receives a fresh command grant.
    drive_session = secrets.token_urlsafe(24)

    @pc.on("datachannel")
    def on_browser_datachannel(channel: RTCDataChannel) -> None:
        """Handle incoming data channels from browser (control commands)."""
        logger.info("SFU Hop2: received data channel '%s' from browser for %s (user=%s, state=%s)",
                    channel.label, robot_id, current_user.email, channel.readyState)
        if channel.label == "cap":
            capability_broker.browser_open(
                robot_id,
                user_pc_key,
                channel,
                lobby_id=stream_lobby_id,
                role_name="pilot",
            )
        elif channel.label == "driver" and driver_seat:
            if not driver_seat.attach(drive_session, current_user.id, drive_visit, channel, set(), offer.device_id):
                channel.close()
                return

            ready = asyncio.create_task(refresh_drive_assignments(stream_lobby_id, drive_visit))

            @channel.on("message")
            async def on_driver_action(message):
                await ready
                try:
                    action = json.loads(message)
                except (ValueError, TypeError):
                    return
                if not isinstance(action, dict):
                    return
                role = action.get("role")
                if role == "both":
                    if action.get("type") == "claim":
                        driver_seat.claim_both(drive_session, action.get("acknowledged", []))
                    elif action.get("type") == "release":
                        for held in driver_seat.roles:
                            driver_seat.release(drive_session, held)
                    driver_seat.notify()
                    return
                if role not in driver_seat.roles:
                    driver_seat.notify()
                    return
                if action.get("type") == "claim":
                    acknowledged = action.get("acknowledged", [])
                    if isinstance(acknowledged, list):
                        driver_seat.claim(drive_session, role, acknowledged=acknowledged)
                elif action.get("type") == "resume" and isinstance(action.get("resume"), str):
                    driver_seat.claim(drive_session, role, resume=action["resume"])
                elif action.get("type") == "release":
                    driver_seat.release(drive_session, role)
                driver_seat.notify()

            @channel.on("close")
            def on_driver_close():
                driver_seat.detach(drive_session)

        elif channel.label == "control":
            hop2_control_channels[robot_id].append(channel)
            # Store channel for this user (for server-initiated renegotiation)
            user_control_channels[user_pc_key] = channel
            # Get control aggregator for multi-user command averaging
            aggregator = get_or_create_control_aggregator(robot_id)

            # Track this user as a connected streamer immediately
            # (channel may already be open when received, so on_open might not fire)
            if user_pc_key not in connected_streamers[robot_id]:
                connected_streamers[robot_id].add(user_pc_key)
                logger.info("SFU Hop2: added %s to connected_streamers (now %d)",
                           user_pc_key, len(connected_streamers[robot_id]))
                # Connected set feeds the speaker-vote unanimity rule
                capability_broker.streamers_changed(robot_id)

            @channel.on("message")
            def on_control_message(message: str) -> None:
                """Handle control messages: joystick commands, audio routing, speaker votes, and renegotiation."""
                try:
                    data = json.loads(message)
                    if not isinstance(data, dict):
                        return
                    if data.get("type") == "audio_routing":
                        # Legacy compatibility: translate {to_group, to_robot} into a capability
                        # update on this pilot's audio/produce endpoint so SFU routing goes through
                        # the unified audio route resolver.
                        to_group = bool(data.get("to_group", False))
                        to_robot = bool(data.get("to_robot", False))
                        allow_targets: list[str] = []
                        if to_group:
                            allow_targets.append(f"lobby:{stream_lobby_id}/role/pilot/*")
                        if to_robot:
                            allow_targets.append(f"lobby:{stream_lobby_id}/role/bot/{robot_id}/audio/consume")
                        capability_broker.emit_proof(
                            pilot_prod_path,
                            {
                                "value": {
                                    "channels": "mono",
                                    "sample_rate": 48000,
                                    "active": bool(to_group or to_robot),
                                    "allow": allow_targets,
                                }
                            },
                        )
                        capability_broker.resolve_audio_routes(stream_lobby_id)
                        logger.info("Audio routing (via cap) for %s: to_group=%s, to_robot=%s",
                                   user_pc_key, to_group, to_robot)
                        return
                    if data.get("type") == "renegotiation_answer":
                        # Handle renegotiation answer from browser
                        logger.info("Received renegotiation answer from %s", user_pc_key)
                        future = pending_renegotiations.get(user_pc_key)
                        if future and not future.done():
                            future.set_result({
                                "sdp": data.get("sdp"),
                                "type": data.get("sdp_type", "answer"),
                            })
                        return
                except (ValueError, TypeError):
                    return
                if driver_seat:
                    command = data.get("type")
                    if command == "cmd_vel" or not driver_seat.permits_command(drive_session, command, data.pop("driver_grant", None)):
                        return
                    message = json.dumps(data)
                # Route joystick & control commands through ControlAggregator
                # (handles multi-user averaging for both real/desktop hosts and server-side VirtualWorld)
                record_live_billing_command(robot_id, current_user.email, 1.0)
                aggregator.push_command(drive_session if driver_seat else user_pc_key, message)

            @channel.on("open")
            def on_open() -> None:
                logger.info("SFU Hop2: control data channel open event for %s (user=%s)", robot_id, current_user.email)
                # Ensure user is tracked (redundant but safe)
                if user_pc_key not in connected_streamers[robot_id]:
                    connected_streamers[robot_id].add(user_pc_key)
                    capability_broker.streamers_changed(robot_id)

            @channel.on("close")
            def on_close() -> None:
                logger.info("SFU Hop2: control data channel closed for %s (user=%s)", robot_id, current_user.email)
                if channel in hop2_control_channels.get(robot_id, []):
                    hop2_control_channels[robot_id].remove(channel)
                # Remove user's control channel reference
                user_control_channels.pop(user_pc_key, None)
                if driver_seat:
                    driver_seat.detach(drive_session)
                # Remove user from aggregator
                aggregator.remove_user(user_pc_key)
                # Remove user from connected streamers; the broker retracts
                # their connection-scoped facts (votes) and re-resolves
                connected_streamers[robot_id].discard(user_pc_key)
                capability_broker.streamers_changed(robot_id)

    # Track if we've already handled the "connected" state for this PC
    async def review_stream_entry():
        while pc.connectionState == "connected":
            await asyncio.sleep(10)
            if drive_visit:
                async with AsyncSessionLocal() as db:
                    selected = await db.get(RobotEquipment, stream_lobby_id)
                    if (selected and selected.rover != robot_id) or drive_visit != await current_robot_visit(db, stream_lobby_id, current_user.id):
                        await pc.close()
                        return
                await refresh_drive_assignments(stream_lobby_id, drive_visit)
            if pc.connectionState == "connected" and not await station_stream_access(stream_lobby_id, current_user.id):
                await pc.close()
                return

    entry_task = None
    pc_connected_handled = False
    pc_id = id(pc)  # Unique ID for this PC for logging

    @pc.on("connectionstatechange")
    async def on_state() -> None:
        nonlocal pc_connected_handled, entry_task
        state = pc.connectionState
        logger.info("SFU Hop2 state for %s (pc=%d): %s (pcs=%d, handled=%s, pairs=%s)",
                    user_pc_key, pc_id, state, len(robot_browser_pcs.get(robot_id, [])),
                    pc_connected_handled, list(introduced_user_pairs.get(robot_id, set())))
        if state == "connected" and not pc_connected_handled:
            pc_connected_handled = True
            if stream_lobby_id:
                entry_task = asyncio.create_task(review_stream_entry())
            logger.info("SFU Hop2: FIRST connected for %s (pc=%d), will queue audio",
                       user_pc_key, pc_id)
            # New user fully connected - existing users' audio is added during initial connection
            # via MediaRelay. New user's audio is relayed to existing users when they enable mic
            # (handled in on_browser_track via relay_new_user_audio_to_existing_users)
            pass
        elif state == "connected" and pc_connected_handled:
            logger.info("SFU Hop2: repeated connected for %s (pc=%d), skipping", user_pc_key, pc_id)
        elif state in ("failed", "closed", "disconnected"):
            if driver_seat:
                driver_seat.detach(drive_session)
            if entry_task and entry_task is not asyncio.current_task():
                entry_task.cancel()
            pcs = robot_browser_pcs.get(robot_id, [])
            if pc in pcs:
                pcs.remove(pc)
                logger.info("SFU Hop2: removed pc, remaining=%d", len(pcs))
            # Clean up user PC tracking, audio forward task, and role/audio route attachments
            browser_user_pcs.pop(user_pc_key, None)
            user_control_channels.pop(user_pc_key, None)
            capability_broker.remove_audio_route(stream_lobby_id, f"group:{user_pc_key}")
            capability_broker.remove_audio_route(stream_lobby_id, f"robot:{user_pc_key}")
            capability_broker.detach_conn(user_pc_key)
            user_audio_routing.pop(user_pc_key, None)
            user_incoming_audio_tracks.pop(user_pc_key, None)
            old_task = browser_audio_forward_tasks.pop(user_pc_key, None)
            if old_task and not old_task.done():
                old_task.cancel()
            # Note: data channels are cleaned up in their on_close handlers
            await pc.close()
            # Clean up user's audio broadcaster after a delay (allows for reconnection)
            # If user reconnects within 5s, their broadcaster will be reused
            async def delayed_broadcaster_cleanup():
                await asyncio.sleep(5.0)
                # Only stop if user hasn't reconnected (no new PC with same key)
                if user_pc_key not in browser_user_pcs:
                    broadcaster = user_audio_broadcasters.pop(user_pc_key, None)
                    if broadcaster:
                        broadcaster.stop()
                        logger.info("Cleaned up broadcaster for %s after delay", user_pc_key)
                    # Clean up audio slots
                    slots = user_audio_slots.pop(user_pc_key, None)
                    if slots:
                        logger.info("Cleaned up %d audio slots for %s", len(slots), user_pc_key)
                    # Clean up user's incoming audio track
                    user_incoming_audio_tracks.pop(user_pc_key, None)
                    # Clean up relayed tracks for this user
                    user_audio_relays.pop(user_pc_key, None)
                    # Clean up pending relayed audio for this user
                    pending_relayed_audio.pop(user_pc_key, None)
                    # Clean up relayed tracks where this user is the source
                    for target_key in list(user_audio_relays.keys()):
                        if user_pc_key in user_audio_relays.get(target_key, {}):
                            user_audio_relays[target_key].pop(user_pc_key, None)
                    logger.info("Cleaned up audio relays for %s", user_pc_key)
                    # Clean up introduced pairs for this user so fresh connections work
                    pairs_to_remove = [p for p in introduced_user_pairs[robot_id] if user_pc_key in p]
                    for pair in pairs_to_remove:
                        introduced_user_pairs[robot_id].discard(pair)
                    if pairs_to_remove:
                        logger.info("Cleaned up %d introduced pairs for %s", len(pairs_to_remove), user_pc_key)
            asyncio.create_task(delayed_broadcaster_cleanup())
            # Clean up user from group audio mixer and control aggregator
            mixer = group_audio_mixers.get(robot_id)
            if mixer:
                mixer.remove_user(user_pc_key)
            agg = control_aggregators.get(robot_id)
            if agg:
                agg.remove_user(user_pc_key)
            # Release the streaming lock for this user immediately
            other_sessions = any(key.startswith(f"{robot_id}:{current_user.email}:") for key in browser_user_pcs)
            if not other_sessions:
                active_robot_streams[robot_id].discard(current_user.email)
                asyncio.create_task(notify_streaming_stopped(robot_id, current_user.email))
            logger.info("SFU Hop2: released stream lock for %s (user=%s), remaining viewers=%s",
                        robot_id, current_user.email, active_robot_streams.get(robot_id))
            # Stop robot stream if no more viewers
            remaining = robot_browser_pcs.get(robot_id)
            if not remaining:
                logger.info("SFU Hop2: no viewers for %s, stopping robot stream", robot_id)
                await notify_bridge_stream(robot_id, False)
                # Internal virtual lobby: persist final pose and stop the sim.
                await teardown_virtual_source(robot_id)

    pc.addTrack(relayed_video_track)

    # Add robot audio track (pass-through from ros-bridge)
    if relayed_audio_track:
        pc.addTrack(relayed_audio_track)
        logger.info("SFU Hop2: added robot audio track for %s (user=%s)", robot_id, current_user.email)
    else:
        logger.warning("SFU Hop2: no robot audio track for %s", robot_id)

    # Create this user's audio broadcaster (for when they send audio to group)
    get_or_create_user_broadcaster(user_pc_key, robot_id)

    # Add existing users' audio tracks via MediaRelay (proper approach that aiortc consumes)
    # Find other users who have incoming audio tracks for this robot
    other_user_audio_tracks = [
        (key, track) for key, track in user_incoming_audio_tracks.items()
        if key != user_pc_key and key in user_audio_broadcasters
        and user_audio_broadcasters[key].robot_id == robot_id
    ]
    logger.info("SFU Hop2: found %d other users with audio tracks for %s", len(other_user_audio_tracks), user_pc_key)

    # Initialize relay tracking for this user
    if user_pc_key not in user_audio_relays:
        user_audio_relays[user_pc_key] = {}

    # Add relayed audio tracks for each existing user (up to NUM_GROUP_AUDIO_SLOTS)
    for source_user_key, source_track in other_user_audio_tracks[:NUM_GROUP_AUDIO_SLOTS]:
        try:
            # Create a relayed copy via MediaRelay
            relayed_track = GroupVoiceTrack(source_track, source_user_key, user_pc_key)
            user_audio_relays[user_pc_key][source_user_key] = relayed_track
            pc.addTrack(relayed_track)
            logger.info("SFU Hop2: added relayed audio track %s -> %s (track_id=%s)",
                       source_user_key, user_pc_key, relayed_track.id)
        except Exception as e:
            logger.error("SFU Hop2: failed to add relayed audio track %s -> %s: %s",
                        source_user_key, user_pc_key, e)

    # Create telemetry data channel to send to browser
    telemetry_channel = pc.createDataChannel("telemetry", ordered=False)
    hop2_telemetry_channels[robot_id].append(telemetry_channel)

    @telemetry_channel.on("open")
    def on_telemetry_open() -> None:
        logger.info("SFU Hop2: telemetry data channel open for %s (user=%s)", robot_id, current_user.email)

    @telemetry_channel.on("close")
    def on_telemetry_close() -> None:
        logger.info("SFU Hop2: telemetry data channel closed for %s (user=%s)", robot_id, current_user.email)
        if telemetry_channel in hop2_telemetry_channels.get(robot_id, []):
            hop2_telemetry_channels[robot_id].remove(telemetry_channel)

    # Create map data channel to send SLAM minimap to browser
    map_channel = pc.createDataChannel("map", ordered=False)
    hop2_map_channels[robot_id].append(map_channel)

    @map_channel.on("open")
    def on_map_open() -> None:
        logger.info("SFU Hop2: map data channel open for %s (user=%s)", robot_id, current_user.email)

    @map_channel.on("close")
    def on_map_close() -> None:
        logger.info("SFU Hop2: map data channel closed for %s (user=%s)", robot_id, current_user.email)
        if map_channel in hop2_map_channels.get(robot_id, []):
            hop2_map_channels[robot_id].remove(map_channel)

    browser_offer = RTCSessionDescription(sdp=offer.sdp, type=offer.type)
    await pc.setRemoteDescription(browser_offer)
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)

    resp_payload: dict[str, Any] = {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
    if active_billing_session_dict is not None:
        resp_payload["billing_session"] = active_billing_session_dict
    return resp_payload


def _relay_telemetry_to_browsers(robot_id: str, message: str) -> None:
    """Relay telemetry from ros-bridge to all connected browsers via data channels."""
    record_live_billing_telemetry(robot_id, message)
    channels = hop2_telemetry_channels.get(robot_id, [])
    if not channels:
        return
    # Log occasionally
    if not hasattr(_relay_telemetry_to_browsers, "_count"):
        _relay_telemetry_to_browsers._count = {}
    _relay_telemetry_to_browsers._count[robot_id] = _relay_telemetry_to_browsers._count.get(robot_id, 0) + 1
    if _relay_telemetry_to_browsers._count[robot_id] % 100 == 1:
        logger.info("DC relay telemetry %d for %s to %d browsers",
                    _relay_telemetry_to_browsers._count[robot_id], robot_id, len(channels))
    # Send to all browser channels
    for channel in channels:
        if channel.readyState == "open":
            try:
                channel.send(message)
            except Exception as e:
                logger.debug("Failed to relay telemetry to browser for %s: %s", robot_id, e)


def _relay_map_to_browsers(robot_id: str, message: str) -> None:
    """Relay map data from ros-bridge to all connected browsers via data channels."""
    for suffix in ("navigation/map","ui/minimap"):
        path = cap_path(robot_id, suffix)
        if path not in capability_broker.facts:
            manifest = {"mode":"PERSISTENT","key":"CONST","readOnly":True}
            value = {"transport":"map","format":"occupancy_grid"}
            if suffix == "ui/minimap":
                manifest["requires"] = [cap_path(robot_id, "navigation/map")]
                value["requested"] = True
            capability_broker.emit_proof(path, {"manifest":manifest,"value":value}, owner_conn=f"bot:{robot_id}")
    channels = hop2_map_channels.get(robot_id, [])
    if not channels:
        return
    # Log occasionally
    if not hasattr(_relay_map_to_browsers, "_count"):
        _relay_map_to_browsers._count = {}
    _relay_map_to_browsers._count[robot_id] = _relay_map_to_browsers._count.get(robot_id, 0) + 1
    if _relay_map_to_browsers._count[robot_id] % 10 == 1:
        logger.info("DC relay map %d for %s to %d browsers",
                    _relay_map_to_browsers._count[robot_id], robot_id, len(channels))
    # Send to all browser channels
    for channel in channels:
        if channel.readyState == "open":
            try:
                channel.send(message)
            except Exception as e:
                logger.debug("Failed to relay map to browser for %s: %s", robot_id, e)


def _relay_control_to_robot(robot_id: str, message: str) -> None:
    """Relay control command from browser to ros-bridge via data channel."""
    channel = hop1_control_channels.get(robot_id)
    if not channel or channel.readyState != "open":
        logger.debug("No control channel for %s, dropping command", robot_id)
        return
    try:
        channel.send(message)
        # Log occasionally
        if not hasattr(_relay_control_to_robot, "_count"):
            _relay_control_to_robot._count = {}
        _relay_control_to_robot._count[robot_id] = _relay_control_to_robot._count.get(robot_id, 0) + 1
        if _relay_control_to_robot._count[robot_id] % 50 == 1:
            logger.info("DC relay control %d for %s", _relay_control_to_robot._count[robot_id], robot_id)
    except Exception as e:
        logger.warning("Failed to relay control to robot %s: %s", robot_id, e)


async def _forward_browser_audio(robot_id: str, track: MediaStreamTrack, user_key: str) -> None:
    """Take a separate subscription so robot and group outputs receive the same input."""
    subscription = media_relay.subscribe(track, buffered=True)
    try:
        while True:
            frame = await subscription.recv()
            routing = user_audio_routing.get(user_key, {})
            relay = browser_audio_relay_tracks.get(robot_id)
            if relay and routing.get("to_robot"):
                relay.push_frame(user_key, frame)
            broadcaster = user_audio_broadcasters.get(user_key)
            if broadcaster and routing.get("to_group"):
                broadcaster.push_frame(frame)
    except MediaStreamError:
        pass
    finally:
        subscription.stop()
        if user_incoming_audio_tracks.get(user_key) is track:
            relay = browser_audio_relay_tracks.get(robot_id)
            if relay:
                relay.remove_source(user_key)
