"""Public, location-specific booking pages and reservation-scoped guest access."""
import asyncio
import hashlib
import json
import re
import secrets
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiortc import RTCPeerConnection, RTCSessionDescription
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select, text

from app.models import BillingSession, Lobby, LobbyBillingConfig, StationBookingPage, StationEntryRule, StationOptions
from app.table_workflow import station_groups
from app.station_options import web_url


async def migrate_guest_bookings(conn):
    if conn.dialect.name == "postgresql":
        await conn.execute(text("ALTER TABLE billing_sessions ALTER COLUMN user_id DROP NOT NULL"))
        await conn.execute(text("ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS guest_key_hash VARCHAR(64)"))
        await conn.execute(text("ALTER TABLE billing_sessions ADD COLUMN IF NOT EXISTS guest_checkout_url TEXT"))
    elif conn.dialect.name == "sqlite":
        columns = {row[1]: row for row in await conn.execute(text("PRAGMA table_info(billing_sessions)"))}
        if columns["user_id"][3]:
            # SQLite requires a table rebuild to relax a constraint. Preserve legacy columns and indexes.
            ddl = await conn.scalar(text("SELECT sql FROM sqlite_master WHERE name='billing_sessions'"))
            ddl, count = re.subn(r'(?i)(\buser_id\s+INTEGER)\s+NOT NULL', r'\1', ddl)
            if count != 1:
                raise RuntimeError("Unrecognized billing_sessions.user_id definition")
            indexes = list(await conn.scalars(text("SELECT sql FROM sqlite_master WHERE tbl_name='billing_sessions' AND type IN ('index','trigger') AND sql IS NOT NULL")))
            await conn.exec_driver_sql(ddl.replace("billing_sessions", "billing_sessions_guest_migration", 1))
            await conn.exec_driver_sql("INSERT INTO billing_sessions_guest_migration SELECT * FROM billing_sessions")
            await conn.exec_driver_sql("DROP TABLE billing_sessions")
            await conn.exec_driver_sql("ALTER TABLE billing_sessions_guest_migration RENAME TO billing_sessions")
            for statement in indexes:
                await conn.exec_driver_sql(statement)
        if "guest_key_hash" not in columns:
            await conn.exec_driver_sql("ALTER TABLE billing_sessions ADD COLUMN guest_key_hash VARCHAR(64)")

        if "guest_checkout_url" not in columns:
            await conn.exec_driver_sql("ALTER TABLE billing_sessions ADD COLUMN guest_checkout_url TEXT")


class Page(BaseModel):
    enabled: bool = False
    location: str = Field(default="", max_length=180)
    robot: str = Field(default="", max_length=255)
    timezone: str = "UTC"
    opens: int = Field(default=0, ge=0, le=23)
    closes: int = Field(default=24, ge=1, le=24)
    preview: str = ""

    @field_validator("preview")
    @classmethod
    def valid_preview(cls, value):
        return web_url(value) if value else ""

    @model_validator(mode="after")
    def valid_hours(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Choose a valid station time zone.")
        if self.opens >= self.closes:
            raise ValueError("Closing time must follow opening time.")
        if self.enabled and not (self.location.strip() and self.robot):
            raise ValueError("Choose a robot and enter its location.")
        return self


class Slot(BaseModel):
    start: datetime
    minutes: int = Field(ge=1, le=240)


class ReservationRequest(Slot):
    total_cents: int = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)


class Offer(BaseModel):
    sdp: str = Field(max_length=100000)
    type: Literal["offer"]


class GuestKey:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.digest = hashlib.sha256(self.token.encode()).hexdigest()

    def fragment(self, booking_id):
        return f"session/{booking_id}/{self.token}"


def booking_router(gw):
    def private_response(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(dependencies=[Depends(private_response)])
    peers = {}
    recent = {}

    async def check_guest_entry(db, lid):
        rule = await db.get(StationEntryRule, lid)
        options = await db.get(StationOptions, lid)
        groups = await station_groups(db,lid)
        if (rule and rule.requirements) or (options and options.roles) or groups:
            raise HTTPException(409, "This station requires an eligible car.")


    async def published(db, lid):
        station = await db.get(Lobby, lid)
        record = await db.get(StationBookingPage, lid)
        if not station or station.is_deleted or not station.is_public or not record or not record.settings["enabled"]:
            raise HTTPException(404, "Booking page unavailable")
        await check_guest_entry(db, lid)
        page = Page(**record.settings)
        if await gw.get_lobby_id_for_robot(page.robot) != lid:
            raise HTTPException(409, "The selected robot is unavailable")
        return station, page

    async def pricing(db, lid):
        cfg = await db.scalar(select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == lid))
        if not cfg or not cfg.enabled or cfg.booking_mode == "on_demand":
            raise HTTPException(409, "Enable reserved billing and set a rate for this robot.")
        return cfg

    @router.put("/api/lobbies/{lid}/booking-page")
    async def configure(lid: int, page: Page, user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
        await gw._lock_booking_calendar(db, lid)
        station = await db.get(Lobby, lid)
        if not station or station.is_deleted or await gw.lobby_role(db, station, user.id) not in ("owner", "editor"):
            raise HTTPException(403, "Station editor required")
        if page.enabled:
            if not station.is_public or await gw.get_lobby_id_for_robot(page.robot) != lid:
                raise HTTPException(422, "Choose a robot belonging to this public station.")
            await check_guest_entry(db, lid)
            await pricing(db, lid)
        row = await db.get(StationBookingPage, lid)
        if row:
            row.settings = page.model_dump()
        else:
            db.add(StationBookingPage(lobby_id=lid, settings=page.model_dump()))
        await db.commit()
        return page

    @router.get("/api/public/stations/{lid}")
    async def details(lid: int, db=Depends(gw.get_session)):
        station, page = await published(db, lid)
        cfg = await pricing(db, lid)
        busy = await gw._get_occupying_sessions(db, lid, page.robot, settle_elapsed=False)
        return {**page.model_dump(), "name": station.name, "description": station.description,
                "approval": cfg.require_reservation_approval,
                "busy": [{"start": a.isoformat()+"Z", "end": b.isoformat()+"Z"} for _, a, b in busy]}

    def check_slot(page, slot):
        if slot.start.utcoffset() is None:
            raise HTTPException(422, "Include the start time's UTC offset.")
        start = slot.start.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if start < now - timedelta(seconds=30) or start > now + timedelta(days=90):
            raise HTTPException(422, "Choose a start time within the next 90 days.")
        local = start.astimezone(ZoneInfo(page.timezone))
        end = (start + timedelta(minutes=slot.minutes)).astimezone(local.tzinfo)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        if local < midnight + timedelta(hours=page.opens) or end > midnight + timedelta(hours=page.closes):
            raise HTTPException(422, "Choose a time within station hours.")

    @router.post("/api/public/stations/{lid}/quote")
    async def quote(lid: int, slot: Slot, db=Depends(gw.get_session)):
        _, page = await published(db, lid)
        check_slot(page, slot)
        cfg = await pricing(db, lid)
        result = gw.evaluate_rate_card(cfg.rate_card_json or [], bot_namespace=page.robot,
            duration_seconds=slot.minutes*60, currency=cfg.currency, metrics={"location":page.location}, at=slot.start.astimezone(timezone.utc))
        return {"total_cents": result["total_cents"], "currency": result["currency"]}

    @router.post("/api/public/stations/{lid}/reserve")
    async def reserve(lid: int, slot: ReservationRequest, request: Request, db=Depends(gw.get_session)):
        now = time.monotonic()
        for key in [k for k, times in recent.items() if times[-1] <= now-1800]:
            del recent[key]
        attempts = recent.setdefault((lid, gw._get_client_ip(request)), deque(maxlen=6))
        if len(attempts) == 6 and attempts[0] > now-1800:
            raise HTTPException(429, "Too many checkout attempts. Try again later.")
        attempts.append(now)
        await gw._lock_booking_calendar(db, lid)
        _, page = await published(db, lid)
        check_slot(page, slot)
        expected = await quote(lid, slot, db)
        if expected != {"total_cents": slot.total_cents, "currency": slot.currency}:
            raise HTTPException(409, "The price changed. Review the updated quote.")
        key = GuestKey()
        payload = gw.BillingCheckoutIn(bot_namespace=page.robot, duration_minutes=slot.minutes,
            booking_type="reserved", scheduled_start=slot.start.isoformat(), auto_extend=False, metrics={"location":page.location})
        try:
            result = await gw._create_booking(lid, payload, None, db, guest_key=key)
        except HTTPException as exc:
            if exc.status_code == 409 and isinstance(exc.detail, dict):
                raise HTTPException(409, "That time is already reserved. Choose another slot.") from exc
            raise
        sid = result["session"]["id"]
        return {"fragment": key.fragment(sid)}

    async def reservation(sid, authorization, db):
        token = authorization.removeprefix("Bearer ")
        bs = await db.get(BillingSession, sid)
        if not bs or not bs.guest_key_hash or not secrets.compare_digest(
                bs.guest_key_hash, hashlib.sha256(token.encode()).hexdigest()):
            raise HTTPException(404, "Reservation link unavailable")
        return bs

    async def can_operate(db, bs):
        now = datetime.utcnow()
        if bs.status not in ("scheduled", "active") or not bs.scheduled_start <= now < bs.scheduled_end:
            return False
        try:
            _, page = await published(db, bs.lobby_id)
        except HTTPException:
            return False
        equipment = await db.get(gw.RobotEquipment, bs.lobby_id)
        return page.robot == bs.bot_namespace and (not equipment or equipment.rover == bs.bot_namespace)

    @router.get("/api/public/sessions/{sid}")
    async def status(sid: int, request: Request, authorization: str = Header(default=""), db=Depends(gw.get_session)):
        bs = await reservation(sid, authorization, db)
        station = await db.get(Lobby, bs.lobby_id)
        active = await can_operate(db, bs)
        if active:
            gw.allow_stun_ip(gw._get_client_ip(request))
        state = bs.status
        if state == "pending_payment" and bs.created_at + gw.CHECKOUT_HOLD <= datetime.utcnow():
            state = "expired"
        if state in ("scheduled", "active") and bs.scheduled_end <= datetime.utcnow():
            state = "completed"
        return {"name": station.name, "status": state, "operate": active, "remaining_seconds": max(0, (bs.scheduled_end-datetime.utcnow()).total_seconds()),
                "checkout": (bs.guest_checkout_url or ("simulated" if gw.stripe_gateway.allows_simulation else None)) if state == "pending_payment" else None,
                "start": bs.scheduled_start.isoformat()+"Z",
                "end": bs.scheduled_end.isoformat()+"Z", "ice": gw._get_ice_servers() if active else None}

    @router.post("/api/public/sessions/{sid}/simulate")
    async def simulate(sid: int, authorization: str = Header(default=""), db=Depends(gw.get_session)):
        bs = await reservation(sid, authorization, db)
        if not gw.stripe_gateway.allows_simulation:
            raise HTTPException(403, "Simulation unavailable")
        await gw.confirm_booking_payment(db, bs, bs.quoted_cents, bs.stripe_payment_intent_id or "")
        return {"status": bs.status}

    @router.post("/api/public/sessions/{sid}/offer")
    async def connect(sid: int, offer: Offer, authorization: str = Header(default=""), db=Depends(gw.get_session)):
        bs = await reservation(sid, authorization, db)
        if not await can_operate(db, bs):
            raise HTTPException(403, "This reservation is not open for operation.")
        robot = bs.bot_namespace
        await gw.ensure_virtual_source(robot)
        if robot not in gw.robot_incoming_tracks:
            ready = gw.robot_track_ready.setdefault(robot, asyncio.Event())
            ready.clear()
            await gw.notify_bridge_stream(robot, True)
            if robot not in gw.robot_incoming_tracks:
                try:
                    await asyncio.wait_for(ready.wait(), timeout=8)
                except asyncio.TimeoutError:
                    pass
        track = gw.robot_incoming_tracks.get(robot)
        if not track:
            raise HTTPException(503, "Waiting for the station camera. Try connecting again.")
        pc = RTCPeerConnection()
        key = f"booking-{sid}-{secrets.token_hex(6)}"
        agg = gw.get_or_create_control_aggregator(robot)
        station = await db.get(gw.Lobby, bs.lobby_id)
        seat = agg.driver_seat if station and station.robot_preset else None
        subscription = gw.media_relay.subscribe(track, buffered=False)
        pc.addTrack(subscription)
        gw.robot_browser_pcs[robot].append(pc)
        stop_at = bs.scheduled_end
        directions = {"forward": (0.5, 0), "reverse": (-0.5, 0), "left": (0, 0.5),
                      "right": (0, -0.5), "stop": (0, 0)}

        guest_grant = None
        neutral_timer = None

        def drive(direction):
            nonlocal neutral_timer
            if neutral_timer:
                neutral_timer.cancel()
            if seat and not seat.permits_command(key, "joy", guest_grant):
                return
            if direction != "stop":
                neutral_timer = asyncio.get_running_loop().call_later(.35, drive, "stop")
            linear, turn = directions[direction]
            agg.push_command(key, json.dumps({"type": "joy", "axes": [0,linear,0,turn,0,0], "buttons": []}))

        @pc.on("datachannel")
        def channel_open(channel):
            if channel.label != "drive":
                channel.close()
                return

            @channel.on("message")
            def control(command):
                if peers.get(sid) is pc and datetime.utcnow() < stop_at and isinstance(command, str) and command in directions:
                    drive(command)

        async def watch():
            try:
                while pc.connectionState != "closed":
                    remaining = (stop_at - datetime.utcnow()).total_seconds()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(remaining, 3))
                    async with gw.AsyncSessionLocal() as fresh:
                        current = await fresh.get(BillingSession, sid)
                        if not current or not await can_operate(fresh, current):
                            break
            finally:
                await pc.close()

        monitor = None

        @pc.on("connectionstatechange")
        async def state_changed():
            if pc.connectionState in ("failed", "disconnected"):
                await pc.close()
            if pc.connectionState == "closed":
                if monitor and monitor is not asyncio.current_task():
                    monitor.cancel()
                drive("stop")
                if seat:
                    seat.release(key, "driver")
                    seat.detach(key)
                subscription.stop()
                if peers.get(sid) is pc:
                    peers.pop(sid, None)
                pcs = gw.robot_browser_pcs[robot]
                if pc in pcs:
                    pcs.remove(pc)
                if not pcs:
                    await gw.notify_bridge_stream(robot, False)
                    await gw.teardown_virtual_source(robot)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(offer.sdp, offer.type))
            await pc.setLocalDescription(await pc.createAnswer())
            if not await can_operate(db, bs):
                raise HTTPException(403, "The reservation has ended.")
            if seat:
                seat.attach(key, f"booking-{sid}", key, None)
                if not seat.claim(key, "driver"):
                    raise HTTPException(409, "The rover already has a driver.")
                guest_grant = seat.occupants["driver"].grant
            previous = peers.get(sid)
            peers[sid] = pc
            if previous:
                await previous.close()
            monitor = asyncio.create_task(watch())
            return {"type": pc.localDescription.type, "sdp": pc.localDescription.sdp}
        except Exception:
            await pc.close()
            raise

    return router
