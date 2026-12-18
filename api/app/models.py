"""SQLAlchemy ORM models for the Robo1 Gateway."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    lobbies = relationship("Lobby", back_populates="owner", cascade="all, delete-orphan")


class Lobby(Base):
    __tablename__ = "lobbies"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    ros_host = Column(String(255), nullable=False)
    ros_port = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)
    access_key = Column(String(255), nullable=False, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    is_public = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_virtual = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_deleted = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Virtual-lobby game style ("remote" = external robots, "raycast", "dom"…)
    game_style = Column(String(32), nullable=False, default="remote", server_default=text("'remote'"))
    robot_preset = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Active event listeners registered with the game (e.g. ["spawn_player"]).
    game_listeners = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))

    owner = relationship("User", back_populates="lobbies")
    bots = relationship("Bot", back_populates="lobby", cascade="all, delete-orphan")
    chat_messages = relationship("ChatMessage", back_populates="lobby", cascade="all, delete-orphan")
    virtual_elements = relationship("VirtualWorldElement", back_populates="lobby", cascade="all, delete-orphan")
    virtual_players = relationship("VirtualPlayer", back_populates="lobby", cascade="all, delete-orphan")


class LobbyMembership(Base):
    __tablename__ = "lobby_memberships"

    lobby_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    role = Column(String(16), nullable=False)


class RestrictedLobbyService(Base):
    __tablename__ = "restricted_lobby_services"

    lobby_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    service_id = Column(String(255), primary_key=True)
    audience = Column(JSON, nullable=False)
    service = Column(JSON, nullable=False)


class Bot(Base):
    __tablename__ = "bots"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    ros_namespace = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)
    volume = Column(Float, nullable=False, default=1.0, server_default=text("1.0"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    lobby_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False)
    is_deleted = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    lobby = relationship("Lobby", back_populates="bots")


class SlamPoseGraph(Base):
    """Persisted slam_toolbox pose graph for a lobby."""

    __tablename__ = "slam_pose_graphs"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    robot_namespace = Column(String(255), nullable=True, index=True)
    posegraph = Column(LargeBinary, nullable=False)
    data = Column(LargeBinary, nullable=False)
    resolution = Column(Float, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    lobby = relationship("Lobby")

    __table_args__ = (UniqueConstraint("lobby_id", name="uq_slam_pose_graph_lobby"),)


class RobotCommand(Base):
    __tablename__ = "robot_commands"

    id = Column(Integer, primary_key=True, index=True)
    robot_namespace = Column(String(255), nullable=False, index=True)
    linear_x = Column(Float, nullable=False, default=0.0)
    linear_y = Column(Float, nullable=False, default=0.0)
    linear_z = Column(Float, nullable=False, default=0.0)
    angular_x = Column(Float, nullable=False, default=0.0)
    angular_y = Column(Float, nullable=False, default=0.0)
    angular_z = Column(Float, nullable=False, default=0.0)
    status = Column(String(32), nullable=False, default="pending")
    requested_by = Column(String(255), nullable=True)
    message = Column(String(512), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    claimed_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    user_id = Column(String(255), nullable=True)  # null for system messages
    user_name = Column(String(255), nullable=True)
    message_type = Column(String(32), default="text")  # "text" or "system"
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    lobby = relationship("Lobby", back_populates="chat_messages")


class VirtualWorldElement(Base):
    """Static elements in the virtual world: walls, fruits, notes, etc."""

    __tablename__ = "virtual_world_elements"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    element_type = Column(String(32), nullable=False)  # "wall", "fruit", "note"
    x = Column(Float, nullable=False)
    y = Column(Float, nullable=False)
    z = Column(Float, nullable=False, default=0.0)
    width = Column(Float, nullable=True)
    height = Column(Float, nullable=True)
    depth = Column(Float, nullable=True)
    rotation = Column(Float, nullable=False, default=0.0)
    data = Column(Text, nullable=True)  # JSON for element-specific data
    created_at = Column(DateTime, default=datetime.utcnow)
    created_by = Column(String(255), nullable=True)

    lobby = relationship("Lobby", back_populates="virtual_elements")


class VirtualPlayer(Base):
    """Virtual players (cubes) that can be spawned and controlled in the virtual world."""

    __tablename__ = "virtual_players"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    namespace = Column(String(255), nullable=False, unique=True, index=True)
    name = Column(String(255), nullable=False)
    x = Column(Float, nullable=False, default=0.0)
    y = Column(Float, nullable=False, default=0.0)
    z = Column(Float, nullable=False, default=0.5)
    yaw = Column(Float, nullable=False, default=0.0)
    color = Column(String(7), nullable=False, default="#3b82f6")
    created_at = Column(DateTime, default=datetime.utcnow)
    is_deleted = Column(Boolean, nullable=False, default=False)

    lobby = relationship("Lobby", back_populates="virtual_players")


class CapabilityFact(Base):
    """Durable store for capability proof facts and provider chain heads."""

    __tablename__ = "capability_facts"

    path = Column(String(512), primary_key=True)
    fact_json = Column(Text, nullable=False)
    chain_head = Column(String(128), nullable=False, default="")
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class LobbyBillingConfig(Base):
    """Per-lobby Stripe Connect Platform & multi-dimensional rate card configuration."""

    __tablename__ = "lobby_billing_configs"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    enabled = Column(Boolean, nullable=False, default=False)
    require_reservation_approval = Column(Boolean, nullable=False, default=True)
    booking_mode = Column(String(32), nullable=False, default="hybrid")  # hybrid | reserved | on_demand
    currency = Column(String(8), nullable=False, default="usd")
    stripe_account_id = Column(String(128), nullable=True)
    stripe_onboarding_complete = Column(Boolean, nullable=False, default=False)
    rate_card_json = Column(JSON, nullable=False, default=list)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class BillingSession(Base):
    """Metered / prepaid reservation billing session for a user streaming or using a bot in a lobby."""

    __tablename__ = "billing_sessions"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id", ondelete="CASCADE"), nullable=False, index=True)
    bot_namespace = Column(String(255), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    guest_key_hash = Column(String(64), nullable=True)
    guest_checkout_url = Column(Text, nullable=True)
    user_email = Column(String(255), nullable=False, default="")
    status = Column(String(32), nullable=False, default="pending_payment", index=True)
    booking_type = Column(String(16), nullable=False, default="on_demand")  # on_demand | reserved
    payment_source = Column(String(16), nullable=False, default="stripe")  # stripe | wallet
    capture_method = Column(String(16), nullable=False, default="manual")
    authorized_minutes = Column(Float, nullable=False, default=15.0)
    scheduled_start = Column(DateTime, nullable=True, index=True)
    scheduled_end = Column(DateTime, nullable=True, index=True)
    started_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)
    approved_at = Column(DateTime, nullable=True)
    approved_by_user_id = Column(Integer, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    duration_seconds = Column(Float, nullable=False, default=0.0)
    quoted_cents = Column(Integer, nullable=False, default=0)
    billed_cents = Column(Integer, nullable=False, default=0)
    platform_fee_cents = Column(Integer, nullable=False, default=0)
    owner_payout_cents = Column(Integer, nullable=False, default=0)
    owner_payout_status = Column(String(32), nullable=False, default="none")
    stripe_transfer_id = Column(String(128), nullable=True)
    auto_extend = Column(Boolean, nullable=False, default=False)
    warning_sent_at = Column(DateTime, nullable=True)
    currency = Column(String(8), nullable=False, default="usd")
    rate_snapshot_json = Column(JSON, nullable=False, default=list)
    usage_metrics_json = Column(JSON, nullable=False, default=dict)
    breakdown_json = Column(JSON, nullable=False, default=list)
    stripe_checkout_session_id = Column(String(255), nullable=True, index=True)
    stripe_payment_intent_id = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class UserWallet(Base):
    """Per-user prepaid credit wallet (auto-seeded with $20 faucet in test mode; topped up via Stripe in prod)."""

    __tablename__ = "user_wallets"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    balance_cents = Column(Integer, nullable=False, default=0)
    held_cents = Column(Integer, nullable=False, default=0)
    currency = Column(String(8), nullable=False, default="usd")
    stripe_customer_id = Column(String(128), nullable=True, index=True)
    faucet_claimed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class WalletTransaction(Base):
    """Immutable audit ledger of wallet faucet grants, Stripe top-ups, subscription credits, holds & captures."""

    __tablename__ = "wallet_transactions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    tx_type = Column(String(32), nullable=False, index=True)
    amount_cents = Column(Integer, nullable=False)
    balance_after_cents = Column(Integer, nullable=False)
    currency = Column(String(8), nullable=False, default="usd")
    description = Column(Text, nullable=False, default="")
    reference_id = Column(String(255), nullable=False, default="", index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class UserSubscription(Base):
    """Recurring Stripe monthly subscription granting monthly wallet credits & platform perks."""

    __tablename__ = "user_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_id = Column(String(32), nullable=False)
    status = Column(String(32), nullable=False, default="incomplete", index=True)
    stripe_customer_id = Column(String(128), nullable=True)
    stripe_subscription_id = Column(String(128), nullable=True, index=True)
    stripe_checkout_session_id = Column(String(255), nullable=True, index=True)
    stripe_price_id = Column(String(128), nullable=True)
    monthly_price_cents = Column(Integer, nullable=False, default=0)
    monthly_credit_cents = Column(Integer, nullable=False, default=0)
    currency = Column(String(8), nullable=False, default="usd")
    current_period_start = Column(DateTime, nullable=True)
    current_period_end = Column(DateTime, nullable=True)
    cancel_at_period_end = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class StreamDestination(Base):
    """Encrypted outbound broadcast destination (Twitch/YouTube/Kick/Custom RTMP or Discord Webhook)."""

    __tablename__ = "stream_destinations"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(32), nullable=False, index=True)
    label = Column(String(128), nullable=False, default="")
    ingest_url = Column(String(512), nullable=False, default="")
    encrypted_secret = Column(Text, nullable=False, default="")
    secret_hint = Column(String(128), nullable=False, default="")
    external_account_id = Column(String(128), nullable=True)
    external_username = Column(String(128), nullable=True)
    encrypted_oauth_access_token = Column(Text, nullable=True)
    encrypted_oauth_refresh_token = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class StreamRelaySession(Base):
    """Audit & live state record for outbound RTMP/RTMPS bot-viewpoint broadcasts."""

    __tablename__ = "stream_relay_sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id", ondelete="CASCADE"), nullable=False, index=True)
    bot_namespace = Column(String(255), nullable=False, index=True)
    destination_id = Column(Integer, ForeignKey("stream_destinations.id", ondelete="SET NULL"), nullable=True)
    platform = Column(String(32), nullable=False)
    title = Column(String(200), nullable=False, default="")
    status = Column(String(32), nullable=False, default="live", index=True)
    relay_mode = Column(String(32), nullable=False, default="simulated")
    frames_pushed = Column(Integer, nullable=False, default=0)
    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    ended_at = Column(DateTime, nullable=True)


class MediaPipe(Base):
    """Composable stream pipe initialized by CapabilityBroker combining 1..4 bot/stream video inputs."""

    __tablename__ = "media_pipes"

    id = Column(Integer, primary_key=True, index=True)
    creator_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    creator_email = Column(String(255), nullable=False, default="")
    name = Column(String(160), nullable=False, default="")
    layout = Column(String(32), nullable=False, default="side_by_side")
    duration_minutes = Column(Float, nullable=False, default=15.0)
    status = Column(String(32), nullable=False, default="pending_offers", index=True)
    started_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True, index=True)
    ended_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PipeInputOffer(Base):
    """Per-input metered negotiable offer for piping a bot/stream (possibly cross-lobby) into a MediaPipe."""

    __tablename__ = "pipe_input_offers"

    id = Column(Integer, primary_key=True, index=True)
    pipe_id = Column(Integer, ForeignKey("media_pipes.id", ondelete="CASCADE"), nullable=False, index=True)
    slot_index = Column(Integer, nullable=False, default=0)
    creator_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    creator_email = Column(String(255), nullable=False, default="")
    source_lobby_id = Column(Integer, ForeignKey("lobbies.id", ondelete="CASCADE"), nullable=False, index=True)
    source_bot_namespace = Column(String(255), nullable=False, index=True)
    recipient_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_email = Column(String(255), nullable=False, default="")
    source_rate_cents_per_min = Column(Integer, nullable=False, default=0)
    offered_rate_cents_per_min = Column(Integer, nullable=False, default=0)
    duration_minutes = Column(Float, nullable=False, default=15.0)
    quoted_cents = Column(Integer, nullable=False, default=0)
    billed_cents = Column(Integer, nullable=False, default=0)
    platform_fee_cents = Column(Integer, nullable=False, default=0)
    recipient_payout_cents = Column(Integer, nullable=False, default=0)
    payout_status = Column(String(32), nullable=False, default="none")
    stripe_transfer_id = Column(String(128), nullable=True)
    currency = Column(String(8), nullable=False, default="usd")
    negotiation_mode = Column(String(32), nullable=False, default="inbox_pending")
    status = Column(String(32), nullable=False, default="pending_offer", index=True)
    rejection_reason = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class LobbyMediaGraph(Base):
    """Lobby-private visual stream/routing patchbay graph (NOT published to the global Capability Broker)."""

    __tablename__ = "lobby_media_graphs"

    id = Column(Integer, primary_key=True, index=True)
    lobby_id = Column(Integer, ForeignKey("lobbies.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    graph_json = Column(JSON, nullable=False, default=dict)
    resolved_routes_json = Column(JSON, nullable=False, default=dict)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class LobbyInvite(Base):
    __tablename__ = "lobby_invites"

    lobby_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    code = Column(String(64), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=True)


class Friendship(Base):
    __tablename__ = "friendships"
    low_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    high_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    requested_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    accepted = Column(Boolean, nullable=False, default=False)


class CarPassenger(Base):
    __tablename__ = "car_passengers"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    driver_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)


class CarLayout(Base):
    __tablename__ = "car_layouts"
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    separate_control = Column(String(16), nullable=True)
    preparing_station = Column(Integer, ForeignKey("lobbies.id"), nullable=True)
    device_seats = Column(JSON, nullable=False, default=list)


class CarInvitation(Base):
    __tablename__ = "car_invitations"
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)


class CarNavigation(Base):
    __tablename__ = "car_navigation"
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    browse = Column(String(512), nullable=False, default="")
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=True)
    revision = Column(Integer, nullable=False, default=0)


class CarProposal(Base):
    __tablename__ = "car_station_proposals"
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    ballot = Column(String(40), nullable=False)
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False)
    proposed_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    approvals = Column(JSON, nullable=False)


class DeviceReport(Base):
    __tablename__ = "car_device_reports"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    device_id = Column(String(64), primary_key=True)
    capabilities = Column(JSON, nullable=False)
    updated_at = Column(DateTime, nullable=False, index=True)


class StationEntryRule(Base):
    __tablename__ = "station_entry_rules"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    requirements = Column(JSON, nullable=False)

class StationWorkflow(Base):
    __tablename__ = "station_workflows"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    publication = Column(JSON, nullable=False)


class StationSeatPlan(Base):
    __tablename__ = "station_seat_plans"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    groups = Column(JSON, nullable=False, default=list)


class CarSessionClaim(Base):
    __tablename__ = "car_session_claims"
    __table_args__ = (UniqueConstraint("driver_id","station_id","user_id","device_id"),)
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    seat = Column(String(48), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    device_id = Column(String(64), nullable=False)


class StationOptions(Base):
    __tablename__ = "station_options"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    website = Column(JSON, nullable=True)
    roles = Column(JSON, nullable=False, default=list)


class StationVisit(Base):
    __tablename__ = "station_visits"
    driver_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False)
    visit_id = Column(String(64), nullable=False)
    claims = Column(JSON, nullable=False, default=dict)


class StationAuthorization(Base):
    __tablename__ = "station_authorizations"
    request_id = Column(String(64), primary_key=True)
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False)
    callback = Column(String(2048), nullable=False)
    challenge = Column(String(43), nullable=False)
    state = Column(String(512), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    visit_id = Column(String(64), nullable=True)
    code_hash = Column(String(64), nullable=True, unique=True)
    token_hash = Column(String(64), nullable=True, unique=True)
    expires = Column(DateTime, nullable=False,index=True)


class RobotEquipment(Base):
    __tablename__ = "robot_equipment"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    rover = Column(String(255), nullable=False)
    camera = Column(String(255), nullable=False)


class StationBookingPage(Base):
    __tablename__ = "station_booking_pages"

    lobby_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    settings = Column(JSON, nullable=False)


class NavigationMap(Base):
    __tablename__ = "navigation_maps"
    station_id = Column(Integer, ForeignKey("lobbies.id"), primary_key=True)
    revision = Column(String(64), nullable=False)
    layout = Column(JSON, nullable=False)


class WalkingTask(Base):
    __tablename__ = "walking_tasks"
    id = Column(String(36), primary_key=True)
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    map_revision = Column(String(64), nullable=False)
    layout = Column(JSON, nullable=False)
    destination = Column(String(48), nullable=False)
    on_disconnect = Column(String(12), nullable=False)
    on_blocked = Column(String(12), nullable=False, default="pause")
    epoch = Column(String(36))
    attempt_started = Column(DateTime)
    evidence = Column(JSON)
    request_key = Column(String(80), nullable=False)
    __table_args__ = (UniqueConstraint("station_id","owner_id","request_key"),)
    state = Column(String(16), nullable=False, default="waiting")
    reason = Column(String(40))
    last_landmark = Column(String(48))
    localized_at = Column(DateTime)
    heading = Column(Float)
    heading_at = Column(DateTime)
    next_landmark = Column(String(48))
    closed_links = Column(JSON, nullable=False, default=list)
    connection = Column(String(40), index=True)
    lease_until = Column(DateTime)


class LanguageTask(Base):
    __tablename__ = "station_language_tasks"
    id = Column(String(36), primary_key=True)
    station_id = Column(Integer, ForeignKey("lobbies.id"), nullable=False, index=True)
    description = Column(Text, nullable=False)
    creator = Column(String(64), nullable=False)
    voters = Column(JSON, nullable=False)
    approvals = Column(JSON, nullable=False)
    phase = Column(String(16), nullable=False)
    revision = Column(Integer, nullable=False)
    created = Column(DateTime, nullable=False, default=datetime.utcnow)
