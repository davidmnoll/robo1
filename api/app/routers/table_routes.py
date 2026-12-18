"""Lobby-scoped invitations and the ordered WebRTC channel to desktop game hosts."""
import asyncio
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from uuid import UUID
from app import language_tasks
from collections import deque
from types import SimpleNamespace
from typing import Literal
from weakref import WeakValueDictionary

from aiortc import RTCPeerConnection, RTCSessionDescription
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from jose import JWTError, jwt
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.models import Lobby, LobbyInvite, User, ChatMessage, CarNavigation
from app.station_options import role_state
from app.table_workflow import resolve_publication, excess_session_seats, publish, station_groups
from app.models import StationWorkflow, StationOptions, StationVisit
from app.routers.car_routes import occupants, desktop_host_users, group_state


from app.workflow_publication import Preset, WorkflowBundle


class Access(BaseModel):
    mode: Literal["private", "public", "password"]
    password: str = Field(default="", max_length=128)


class Guest(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    password: str = Field(default="", max_length=128)


class Offer(BaseModel):
    task_session: UUID | None = None
    device_id: str | None = Field(None, max_length=64)
    sdp: str = Field(min_length=1, max_length=100000)


async def station_car(db, uid, lid):
    driver, ids = await occupants(db, uid)
    nav = await db.get(CarNavigation, driver)
    if not nav or nav.station_id != lid:
        return None
    state=await role_state(db,driver,ids,lid)
    if not state["ready"]: return None
    assigned={uid:role for role,uid in state["claims"].items()}
    names = dict((await db.execute(select(User.id, User.email).where(User.id.in_(ids)))).all())
    visit = await db.get(StationVisit, driver)
    required = await station_groups(db,lid)
    groups = await group_state(db,driver,ids,lid,required,host_sessions=True) if required else []
    players = [g for g in groups if g["distinct_session"] or (g.get("default_input") and g["occupant"])]
    if any(not g["occupant"] for g in players) or any(not g["available"] for g in groups):
        return None
    if excess_session_seats(required):
        return None
    if any("workflow_input" in g for g in players) and (not visit or visit.station_id != lid):
        return None
    if players:
        members = [{"player":"seat-"+g["name"], "name":names[g["occupant"]]+" · "+g["name"], "role":g["name"], "session":g["session"],
                    **({"workflow_input":g["workflow_input"]} if "workflow_input" in g else {})} for g in players]
    else:
        members = [{"player":f"user-{i}", "name":names[i], **({"role":assigned[i]} if i in assigned else {})} for i in ids]
    bindings = {g["workflow_input"]:g["session"] for g in players if "workflow_input" in g}
    for g in groups:
        if g.get("default_input") and not g["occupant"]:
            bindings[g["workflow_input"]] = bindings[g["default_input"]]
    handlers = {}
    for group in groups:
        field = group.get("workflow_input")
        if field in bindings:
            for operation in group.get("handlers", ()):
                handlers.setdefault(operation, {})[field] = bindings[field]
    return {"workflow_handlers":handlers, "workflow_sessions":bindings, "id": f"user-{driver}", "visit": visit.visit_id if visit and visit.station_id == lid else None, "members":members}


async def table_player(db, car, uid, lid, device_id):
    if not any(m["player"].startswith("seat-") for m in car["members"]):
        return f"user-{uid}"
    driver, ids = await occupants(db,uid)
    required = await station_groups(db,lid)
    for g in await group_state(db,driver,ids,lid,required,device_id):
        if (g["distinct_session"] or g.get("default_input")) and g["mine"] and g["occupant"]==uid:
            return "seat-"+g["name"]
    return None


@dataclass(frozen=True)
class HostSeat:
    car_id: str
    session: str
    capabilities: tuple[str, ...]

    def describe(self):
        return {"role":"host", "car":self.car_id, "session":self.session, "capabilities":self.capabilities}


class TableRooms:
    def __init__(self):
        self._locks = WeakValueDictionary()
        self.leases = {}
        self.hosts = {}
        self.host_seats = {}
        self.presentations = {}
        self.peers = {}
        self.mixers = {}

    def registration(self, lid):
        return self._locks.setdefault(lid, asyncio.Lock())

    def send(self, peer, message):
        if peer.channel and peer.channel.readyState == "open":
            peer.channel.send(json.dumps(message))

    async def host_event(self, peer, event, **fields):
        host = self.hosts.get(peer.lid)
        if host and peer.dom:
            try:
                if event == "sync":
                    if not peer.attached:
                        first = not any(p.attached and p.lid == peer.lid and p.car["id"] == peer.car["id"]
                                        for p in self.peers.values())
                        peer.attached = True
                        if first:
                            await host.send_json({"type":"car_attach", "car":peer.car})
                    self.send(peer, {"type":"presentation", "view":self.presentations.get(peer.lid,"board"),
                                     "capabilities":self.host_seats[peer.lid].capabilities})
                if not peer.attached:
                    return
                await host.send_json(dict(type="table_event", peer=peer.key, player=peer.player, car=peer.car,
                                          name=peer.name, event=event, guest=peer.guest, **fields))
                if event == "leave" and not any(p.attached and p.lid == peer.lid and p.car["id"] == peer.car["id"]
                                                for p in self.peers.values()):
                    await host.send_json({"type":"car_detach", "car":peer.car})
            except (RuntimeError, OSError):
                # The socket handler releases the lease after its resources have drained.
                return

    async def attach(self, lid, ws, presentation, account, registration):
        # Caller holds the station lock across compatibility checks and retirement.
        lease = self.leases.get(lid)
        expected = registration.get("replace_host")
        if expected is not None and (not lease or expected != lease.id or account is None):
            return {"detail": "The active host changed. Connect again."}
        if lease:
            if not expected:
                conflict = {"detail": "Another desktop is hosting this station."}
                if account is not None and lease.cooperative and self.hosts.get(lid) is lease.socket and not lease.retiring:
                    conflict["replace_host"] = lease.id
                return conflict
            if not lease.cooperative or lease.retiring:
                return {"detail": "Stop the previous host window before connecting."}
            lease.retiring = True
            self.detach(lid, lease.socket)
            try:
                await lease.socket.send_json({"type": "studio_retire"})
                await asyncio.wait_for(lease.closed.wait(), timeout=10)
            except (RuntimeError, OSError, asyncio.TimeoutError):
                return {"detail": "Waiting for the previous host to stop. Connect again."}
        self.leases[lid] = SimpleNamespace(id=secrets.token_urlsafe(24), socket=ws, closed=asyncio.Event(),
                                           retiring=False, cooperative=registration.get("host_protocol") == 1)
        return None

    def activate(self, lid, ws, presentation, account, seat):
        self.host_seats[lid] = seat
        self.hosts[lid] = ws
        if account is not None:
            desktop_host_users[lid] = account
        self.presentations[lid] = presentation

    def finish(self, lid, ws):
        lease = self.leases.get(lid)
        if lease and lease.socket is ws:
            self.detach(lid, ws)
            del self.leases[lid]
            lease.closed.set()

    def detach(self, lid, ws):
        if self.hosts.get(lid) is ws:
            del self.hosts[lid]
            self.host_seats.pop(lid, None)
            desktop_host_users.pop(lid,None)
            self.presentations.pop(lid,None)
            for peer in self.peers.values():
                if peer.lid == lid and peer.dom:
                    peer.attached = False
                    peer.spatial.clear()
                    self.send(peer, {"type": "waiting"})

    async def close(self, peer):
        if self.peers.pop(peer.key, None) is None:
            return
        if peer.expiry:
            peer.expiry.cancel()
        for task in peer.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        mixer = self.mixers.get(peer.lid)
        if mixer:
            mixer.remove_user(peer.key)
            if not any(p.lid == peer.lid for p in self.peers.values()):
                self.mixers.pop(peer.lid, None)
        try:
            await self.host_event(peer, "leave")
        finally:
            await peer.pc.close()

    def chat(self, lid, payload):
        for peer in self.peers.values():
            if peer.lid == lid:
                self.send(peer, {"type": "chat", "message": payload})


def create_table_router(gw, rooms):
    router = APIRouter()
    attempts = {}

    @router.put("/api/stations/{lid}/workflow")
    async def publish_workflow(lid: int, body: WorkflowBundle | Preset, user=Depends(gw.get_current_user),
                               db: AsyncSession = Depends(gw.get_session)):
        station = await gw.settings_lobby(db, lid, user.id)
        return await publish(db, station, rooms, resolve_publication(body))

    @router.get("/api/stations/{lid}/workflow")
    async def discover_workflow(lid: int, user=Depends(gw.get_current_user),
                                db: AsyncSession = Depends(gw.get_session)):
        station = await db.get(Lobby, lid)
        if not station or station.is_deleted or not await gw.can_view_station(db, station, user.id):
            raise HTTPException(404, "Station unavailable")
        row = await db.get(StationWorkflow, lid)
        return row.publication if row else (gw.DRIVE if station.robot_preset else None)

    def settings(lobby, invite):
        return {"mode": ("password" if invite.password_hash else "public") if invite else
                ("public" if lobby.is_public else "private"), "code": invite.code if invite else None}

    @router.get("/api/lobbies/{lid}/guest-access")
    async def get_access(lid: int, user: User = Depends(gw.get_current_user), db: AsyncSession = Depends(gw.get_session)):
        lobby = await gw.settings_lobby(db, lid, user.id)
        return settings(lobby, await db.get(LobbyInvite, lid))

    @router.put("/api/lobbies/{lid}/guest-access")
    async def save_access(lid: int, body: Access, user: User = Depends(gw.get_current_user), db: AsyncSession = Depends(gw.get_session)):
        lobby = await gw.settings_lobby(db, lid, user.id)
        invite = await db.get(LobbyInvite, lid)
        # Password-protected lobbies use private membership checks on all account APIs.
        lobby.is_public = body.mode == "public"
        if body.mode == "private":
            if invite:
                await db.delete(invite)
            invite = None
        else:
            if body.mode == "password" and not body.password and not (invite and invite.password_hash):
                raise HTTPException(422, "Enter a password")
            if not invite:
                invite = LobbyInvite(lobby_id=lid, code=secrets.token_urlsafe(24))
                db.add(invite)
            if body.mode == "password" and body.password:
                digest = hashlib.sha256(body.password.encode()).hexdigest()
                invite.password_hash = await run_in_threadpool(gw.pwd_context.hash, digest)
                invite.code = secrets.token_urlsafe(24)
            elif body.mode == "public":
                invite.password_hash = None
        await db.commit()
        for peer in list(rooms.peers.values()):
            if peer.lid == lid and (peer.guest or not await gw.visible_lobby(lid, peer.account)):
                await rooms.close(peer)
        return settings(lobby, invite)

    async def find_invite(db, code):
        row = (await db.execute(select(LobbyInvite, Lobby).join(Lobby, Lobby.id == LobbyInvite.lobby_id)
                                .where(LobbyInvite.code == code, Lobby.is_deleted.is_(False)))).first()
        if not row:
            raise HTTPException(404, "This invitation is no longer available")
        return row

    @router.get("/api/invites/{code}")
    async def describe(code: str, db: AsyncSession = Depends(gw.get_session)):
        invite, lobby = await find_invite(db, code)
        return {"name": lobby.name, "password_required": bool(invite.password_hash)}

    @router.post("/api/invites/{code}/join")
    async def join(code: str, body: Guest, request: Request, db: AsyncSession = Depends(gw.get_session)):
        invite, lobby = await find_invite(db, code)
        rule = await db.get(gw.StationEntryRule, lobby.id)
        options=await db.get(StationOptions,lobby.id)
        required = await station_groups(db,lobby.id)
        if required or (rule and rule.requirements) or (options and options.roles):
            raise HTTPException(403, "Sign in with an eligible car to enter this station.")
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "Enter a display name")
        if invite.password_hash:
            key = (code, request.client.host)
            now = time.monotonic()
            for old in [k for k,v in attempts.items() if v[-1] < now-60]:
                del attempts[old]
            recent = attempts.setdefault(key, deque(maxlen=10))
            if len(recent) == 10 and recent[0] > now-60:
                raise HTTPException(429, "Try again in a minute")
            recent.append(now)
            digest = hashlib.sha256(body.password.encode()).hexdigest()
            if not await run_in_threadpool(gw.pwd_context.verify, digest, invite.password_hash):
                raise HTTPException(403, "Incorrect lobby password")
        gw.allow_stun_ip(gw._get_client_ip(request))
        claims = {"kind":"lobby_guest", "invite":code, "lid":lobby.id, "player":"guest-"+secrets.token_hex(12),
                  "name":name, "exp":int(time.time())+4*3600}
        return {"token":jwt.encode(claims, gw.settings.secret_key, algorithm=gw.ALGORITHM),
                "id":lobby.id, "name":lobby.name, "style":lobby.game_style, **gw._get_ice_servers()}

    @router.post("/api/lobbies/{lid}/table/offer")
    async def offer(lid: int, body: Offer, request: Request, authorization: str = Header(default=""),
                    db: AsyncSession = Depends(gw.get_session)):
        try:
            token = authorization.split(" ", 1)[1]
            claims = jwt.decode(token, gw.settings.secret_key, algorithms=[gw.ALGORITHM])
        except (IndexError, JWTError):
            raise HTTPException(401, "Sign in or rejoin the invitation")
        lobby = await db.get(Lobby, lid)
        if not lobby or lobby.is_deleted:
            raise HTTPException(404, "Lobby unavailable")
        guest = claims.get("kind") == "lobby_guest"
        account = None
        if guest:
            invite = await db.get(LobbyInvite, lid)
            if not invite or claims.get("lid") != lid or claims.get("invite") != invite.code:
                raise HTTPException(403, "Invitation expired")
            rule = await db.get(gw.StationEntryRule,lid)
            options=await db.get(StationOptions,lid)
            required = await station_groups(db,lid)
            if required or (rule and rule.requirements) or (options and options.roles):
                raise HTTPException(403,"This station requires an eligible car.")
            player, name = claims["player"], claims["name"]
            car = {"id":player, "members":[{"player":player,"name":name}]}
        else:
            user = await gw.get_current_user(authorization, db)
            if not await gw.visible_lobby(lid, user.id):
                raise HTTPException(403, "Lobby is private")
            car = await station_car(db,user.id,lid)
            if not car: raise HTTPException(403,"Choose this station with your car first.")
            player = await table_player(db,car,user.id,lid,body.device_id)
            if not player: raise HTTPException(403,"Claim a seat for this session in My car")
            account, name = user.id, next(m["name"] for m in car["members"] if m["player"]==player)
        if sum(p.lid == lid for p in rooms.peers.values()) >= 32:
            raise HTTPException(429, "Lobby is full")
        gw.allow_stun_ip(gw._get_client_ip(request))
        pc = RTCPeerConnection()
        key = secrets.token_urlsafe(12)
        peer = SimpleNamespace(pc=pc, key=key, lid=lid, guest=guest, account=account, player=player, name=name,
                               car=car, attached=False, spatial={}, dom=lobby.game_style=="remote", channel=None, tasks=[], expiry=None)
        peer.voter = language_tasks.voter_id(account if account is not None else player,
                                            car.get("visit"), body.task_session or key)
        rooms.peers[key] = peer
        mixer = rooms.mixers.get(lid)
        if mixer is None:
            mixer = rooms.mixers[lid] = gw.GroupAudioMixer(f"table-{lid}")
        pc.addTrack(gw.GroupAudioRelayTrack(mixer, key))

        @pc.on("track")
        def track_arrived(track):
            if track.kind == "audio":
                async def pump():
                    try:
                        while True:
                            mixer.push_frame(key, await track.recv())
                    finally:
                        mixer.remove_user(key)
                peer.tasks.append(asyncio.create_task(pump()))

        @pc.on("connectionstatechange")
        async def changed():
            if pc.connectionState in ("failed", "closed"):
                await rooms.close(peer)

        async def refresh_car():
            async with gw.AsyncSessionLocal() as session:
                current = await station_car(session, account, lid)
                if current and player != await table_player(session,current,account,lid,body.device_id):
                    return False
            if not current or current["id"] != peer.car["id"] or current.get("visit") != peer.car.get("visit"):
                return False
            if current != peer.car:
                if not await gw.visible_lobby(lid, account):
                    return False
                peer.car = current
                await rooms.host_event(peer, "roster")
            return True

        queue = asyncio.Queue(maxsize=32)
        async def process():
            last_floor_pick = 0.0
            last_chat = 0.0
            while True:
                msg = await queue.get()
                kind = msg.get("type")
                if not guest and not await refresh_car():
                    await rooms.close(peer)
                    return
                if kind == language_tasks.CAPABILITY:
                    async with gw.AsyncSessionLocal() as session:
                        await language_tasks.exchange(session, rooms, lid, msg, peer=peer)
                elif kind == "sync":
                    if lid in rooms.hosts:
                        await rooms.host_event(peer, "sync")
                    elif peer.dom:
                        rooms.send(peer, {"type":"waiting"})
                elif kind == "waypoint" and not guest:
                    control = peer.spatial.get("navigation/waypoint", {})
                    point = msg.get("point")
                    if (rooms.presentations.get(lid) == "board" and msg.get("input") == "map"
                            and "map" in (control.get("inputs") or [])
                            and msg.get("map_id") == control.get("map_id") == peer.spatial.get("navigation/map", {}).get("map_id")
                            and isinstance(point,list) and len(point)==2
                            and all(type(n) in (float,int) and abs(n)<=1e6 for n in point)):
                        await rooms.host_event(peer,"waypoint",input="map",map_id=control["map_id"],point=point)
                elif kind == "floor_pick" and not guest and rooms.presentations.get(lid) == "guide":
                    now = time.monotonic()
                    pixels = msg.get("pixels")
                    if (now-last_floor_pick >= .3 and ((isinstance(pixels,str) and len(pixels)==36864) or msg.get("input")=="map")
                            and isinstance(msg.get("map_id"),str) and len(msg["map_id"])<=64
                            and all(type(msg.get(k)) in (int,float) and (abs(msg[k])<=1000 if msg.get("input")=="map" else 0<=msg[k]<=1) for k in ("u","v"))):
                        last_floor_pick = now
                        await rooms.host_event(peer, "floor_pick", input="map" if msg.get("input")=="map" else "camera", pixels=pixels, u=msg["u"], v=msg["v"], map_id=msg["map_id"])
                elif kind == "joy" and not guest and rooms.presentations.get(lid) == "guide":
                    axes, tick = msg.get("axes"), msg.get("tick")
                    camera = msg.get("camera")
                    if not isinstance(camera,dict) or camera.get("type") != "camera_ptz":
                        continue
                    pan, tilt = camera.get("pan_delta"), camera.get("tilt_delta")
                    if (isinstance(axes,list) and len(axes)==6 and type(tick) is int
                            and all(type(v) in (float,int) and -1 <= v <= 1 for v in [*axes,pan,tilt])):
                        await rooms.host_event(peer, "joy", axes=axes, tick=tick,
                            camera={"type":"camera_ptz","pan_delta":pan,"tilt_delta":tilt})
                elif kind == "screen_input" and rooms.presentations.get(lid) == "screen" and isinstance(msg.get("input"), dict):
                    await rooms.host_event(peer, "screen_input", input=msg["input"])
                elif kind == "action" and isinstance(msg.get("id"), str) and isinstance(msg.get("revision"), int):
                    await rooms.host_event(peer, "action", action=msg["id"][:80], revision=msg["revision"])
                elif kind == "chat" and isinstance(msg.get("text"), str) and msg["text"].strip():
                    now = time.monotonic()
                    if now - last_chat < 0.5:
                        continue
                    last_chat = now
                    async with gw.AsyncSessionLocal() as session:
                        line = ChatMessage(lobby_id=lid, user_id=player if guest else str(account),
                                           user_name=name+" (guest)" if guest else name,
                                           message_type="text", content=msg["text"].strip()[:1000])
                        session.add(line)
                        await session.commit()
                        await session.refresh(line)
                        await gw.broadcast_chat_message(lid, line)

        @pc.on("datachannel")
        def channel_arrived(channel):
            if channel.label != "table" or peer.channel:
                channel.close()
                return
            peer.channel = channel
            peer.tasks.append(asyncio.create_task(process()))
            @channel.on("message")
            def received(raw):
                if isinstance(raw, str) and len(raw) <= 38000 and not queue.full():
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        return
                    if isinstance(msg, dict) and (len(raw)<=4096 or (msg.get("type")=="floor_pick" and queue.qsize()<2)):
                        queue.put_nowait(msg)
            @channel.on("close")
            def closed():
                asyncio.create_task(rooms.close(peer))
        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=body.sdp, type="offer"))
            await pc.setLocalDescription(await pc.createAnswer())
            peer.expiry = asyncio.get_running_loop().call_later(max(0,claims["exp"]-time.time()),
                                                                 lambda: asyncio.create_task(rooms.close(peer)))
            async def abandon_unconnected():
                await asyncio.sleep(45)
                if not peer.channel:
                    asyncio.create_task(rooms.close(peer))
            peer.tasks.append(asyncio.create_task(abandon_unconnected()))
            async def review_entry():
                while True:
                    await asyncio.sleep(10)
                    if guest:
                        async with gw.AsyncSessionLocal() as session:
                            rule = await session.get(gw.StationEntryRule, lid)
                            current_invite = await session.get(LobbyInvite, lid)
                            options=await session.get(StationOptions,lid)
                            allowed = not await station_groups(session,lid) and not (options and options.roles) and current_invite and current_invite.code == claims["invite"] and not (rule and rule.requirements)
                    else:
                        allowed = await refresh_car() and await gw.visible_lobby(lid, account)
                    if not allowed:
                        await rooms.close(peer)
                        return
            peer.tasks.append(asyncio.create_task(review_entry()))
            return {"sdp":pc.localDescription.sdp, "type":"answer"}
        except Exception:
            await rooms.close(peer)
            raise HTTPException(400, "Could not negotiate the lobby connection")
    return router
