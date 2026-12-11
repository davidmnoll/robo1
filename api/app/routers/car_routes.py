"""Social cars coordinate station selection without delegating account permissions."""
from app.models import StationWorkflow, StationSeatPlan, CarSessionClaim, CarLayout, StationOptions, StationVisit
from app.table_workflow import excess_session_seats, resolve_groups, station_groups, station_group_map
from app.workflow_publication import Version
from app.driver_seat import DRIVE
from app.station_options import new_visit, role_state
import asyncio
from hashlib import sha256
import time
import secrets
from datetime import datetime, timedelta
from typing import Literal
from fastapi import APIRouter, Depends, Header, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import select, delete, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.models import (User, Lobby, LobbyMembership, Friendship, CarPassenger,
                        CarInvitation, CarNavigation, CarProposal, DeviceReport, StationEntryRule)

DEVICE = {"camera", "microphone", "gamepad"}
REQUIREMENTS = DEVICE | {"owner", "editor", "pilot", "viewer"}
REPORT_LIFETIME = timedelta(seconds=90)
# Only authenticated, currently connected clients count toward distinct-session rules.
live_sessions = {}


class FriendRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)


class DeviceInput(BaseModel):
    device_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    capabilities: list[Literal["camera", "microphone", "gamepad"]] = Field(max_length=3)
    # Earlier dashboard versions already implement the table turn handler.
    handlers: list[Version] = Field(default_factory=lambda:["TakeTurn@1"], max_length=32)


class RoleChoice(BaseModel):
    role: str | None = Field(None,max_length=48)
    visit: str = Field(max_length=64)


class SeatGroup(BaseModel):
    name: str = Field(min_length=1,max_length=48)
    capabilities: list[Literal["driver","camera_control","camera","microphone","gamepad"]] = Field(default_factory=list,max_length=5)
    distinct_session: bool = False


class SessionChoice(BaseModel):
    device_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    seat: str = Field(max_length=48)
    release: bool = False
    acknowledge: bool = False


class Requirements(BaseModel):
    groups: list[SeatGroup] | None = Field(None,max_length=16)
    roles: list[str] | None = Field(None,max_length=16)
    requirements: list[str] = Field(max_length=7)


class LayoutChoice(BaseModel):
    driver_id: int
    separate_control: Literal["driver", "camera"] | None


class Navigation(BaseModel):
    driver_id: int
    browse: str = Field(default="", max_length=512)
    station_id: int | None = None
    ballot: str | None = Field(default=None, max_length=40)


async def serialize(db):
    # Keep invitation acceptance, seat changes and navigation atomic across API workers.
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(72621108)"))
    else:
        await db.execute(text("UPDATE car_navigation SET revision=revision WHERE driver_id=-1"))


async def occupants(db, uid):
    passenger = await db.get(CarPassenger, uid)
    driver = passenger.driver_id if passenger else uid
    passengers = await db.scalars(select(CarPassenger.user_id).where(CarPassenger.driver_id == driver).order_by(CarPassenger.user_id))
    return driver, [driver, *passengers]


# Registered desktop hosts live on the same gateway as their WebRTC rooms.
desktop_host_users: dict[int, int] = {}

async def host_rides_here(db, station, ids):
    if station.owner_id in ids:
        return True
    host = desktop_host_users.get(station.id)
    if host not in ids:
        return False
    member = await db.get(LobbyMembership,(station.id,host))
    return bool(member and member.role in ("host","editor"))


def car_groups(plan, station, layout):
    if not station.robot_preset or not layout or not layout.separate_control:
        return plan
    binding = DRIVE["controls"][layout.separate_control]
    if any(g["distinct_session"] and binding["capability"] in g["capabilities"] for g in plan):
        return plan
    shared = DRIVE["session_defaults"]
    field = binding["session_input"]
    primary = shared.get(field) or next((other for other, root in shared.items() if root == field), None)
    if not primary:
        return plan
    # Internal claim keys cannot collide with a station editor's custom seat label.
    key = "@drive/" + field
    while any(g["name"] == key for g in plan):
        key += "_"
    return [*plan, {"name":key, "label":"Camera operator" if layout.separate_control == "camera" else "Driver",
                    "workflow_input":field, "split_control":layout.separate_control, "default_input":primary,
                    "distinct_session":False, "capabilities":[binding["capability"]]}]


def supports_seat(group, capabilities):
    needed = (set(group["capabilities"]) & DEVICE) | set(group.get("handlers", ()))
    return needed <= capabilities


async def group_state(db, driver, ids, sid, groups, device_id=None, *, host_sessions=False, preview=False, assign=False):
    recent = await db.scalars(select(DeviceReport).where(DeviceReport.user_id.in_(ids),
                              DeviceReport.updated_at > datetime.utcnow()-REPORT_LIFETIME))
    devices = {(r.user_id,r.device_id):set(r.capabilities) for r in recent}
    claims = {r.seat:r for r in await db.scalars(select(CarSessionClaim).where(
        CarSessionClaim.driver_id==driver, CarSessionClaim.station_id==sid, CarSessionClaim.user_id.in_(ids)))}
    # Pick one device per distinct person only when the whole remaining group fits.
    # More than one live device for the same rider requires an explicit seat choice.
    candidates = {}
    if preview or assign:
        used = {claim.user_id for claim in claims.values()}
        open_seats = [g for g in groups if g.get("automatic") and g["name"] not in claims]
        riders = [uid for uid in ids if uid not in used]
        if open_seats and len(riders) == len(open_seats):
            for group, uid in zip(open_seats, riders):
                choices = [device for (user,device), caps in devices.items() if user == uid
                           and (user,device) in live_sessions and supports_seat(group, caps)]
                if len(choices) != 1:
                    candidates.clear()
                    break
                candidates[group["name"]] = CarSessionClaim(driver_id=driver, station_id=sid,
                    seat=group["name"], user_id=uid, device_id=choices[0])
            if assign:
                db.add_all(candidates.values())
            claims.update(candidates)
    result = []
    for group in groups:
        claim = claims.get(group["name"])
        key = (claim.user_id, claim.device_id) if claim else None
        occupant = claim.user_id if key in live_sessions and key in devices and supports_seat(group, devices[key]) else None
        result.append({**group, "occupant":occupant, "mine":bool(occupant and claim.device_id==device_id),
                       "available":not (set(group["capabilities"]) & DEVICE or group.get("handlers")) or any(supports_seat(group,caps) for caps in devices.values())})
        if host_sessions and occupant:
            # A host can identify a session without receiving the credential used to claim it.
            result[-1]["session"] = sha256(f"{sid}/{driver}/{claim.device_id}".encode()).hexdigest()
    by_input = {g["workflow_input"]:g for g in result if "workflow_input" in g}
    for group in result:
        if group.get("default_input") and group.get("handlers") and not group["occupant"]:
            primary = by_input.get(group["default_input"])
            if primary and primary["occupant"]:
                claim = claims[primary["name"]]
                group["available"] = supports_seat(group, devices[claim.user_id,claim.device_id])
    return result


async def station_access(db, ids, stations):
    if not stations:
        return {}
    station_ids = [s.id for s in stations]
    roles = {(sid, uid): role for sid, uid, role in (await db.execute(select(
        LobbyMembership.lobby_id, LobbyMembership.user_id, LobbyMembership.role).where(
        LobbyMembership.user_id.in_(ids), LobbyMembership.lobby_id.in_(station_ids))))}
    rules = dict((await db.execute(select(StationEntryRule.station_id, StationEntryRule.requirements)
                                  .where(StationEntryRule.station_id.in_(station_ids)))).all())
    seats = dict((await db.execute(select(StationOptions.station_id,StationOptions.roles)
                      .where(StationOptions.station_id.in_(station_ids)))).all())
    plans = await station_group_map(db, station_ids)
    layout = await db.get(CarLayout, ids[0])
    visit = await db.get(StationVisit, ids[0])
    devices = set()
    if any(rules.values()) or plans:
        reports = await db.scalars(select(DeviceReport.capabilities).where(DeviceReport.user_id.in_(ids),
                                    DeviceReport.updated_at > datetime.utcnow()-REPORT_LIFETIME))
        for report in reports:
            devices.update(report)
    result = {}
    for station in stations:
        member_roles = {"owner" if uid == station.owner_id else roles.get((station.id, uid), "joiner") for uid in ids}
        host = desktop_host_users.get(station.id)
        sponsored = station.owner_id in ids or roles.get((station.id,host)) in ("editor","host")
        private = not station.is_public and not sponsored and "joiner" in member_roles
        missing = sorted(set(rules.get(station.id, [])) - member_roles - devices)
        short = len(seats.get(station.id,[]) or [])-len(ids)
        plan = car_groups(plans.get(station.id, []), station, layout)
        if not private and excess_session_seats(plan):
            result[station.id] = {"allowed":False, "open_groups":[], "missing_devices":[],
                                  "reason":"An editor needs to update this station’s session seats."}
            continue
        groups = await group_state(db, ids[0], ids, station.id, plan, preview=not visit or visit.station_id!=station.id) if plan and not private else []
        unmet = [g["name"] for g in groups if (not g["occupant"] if g["distinct_session"] else not g["available"])]
        result[station.id] = {"allowed": not (private or missing or unmet or short>0 or station.is_deleted),
                              "open_groups":unmet,
                              "missing_devices": sorted(set(missing) & DEVICE) if not private else [],
                              "reason": "A rider needs access to this private station." if private else
                              ("Car needs " + ", ".join(missing) if missing else "Open seats: " + ", ".join(unmet) if unmet else f"Car needs {short} more rider(s) to fill the station roles." if short>0 else "")}
    return result


async def admit(db, uid, station):
    _, ids = await occupants(db, uid)
    access = (await station_access(db, ids, [station]))[station.id]
    if not access["allowed"]:
        raise HTTPException(403, access["reason"] or "Station unavailable")


async def reset_trip(db, drivers):
    await db.execute(delete(CarSessionClaim).where(CarSessionClaim.driver_id.in_(drivers)))
    await db.execute(delete(StationVisit).where(StationVisit.driver_id.in_(drivers)))
    await db.execute(delete(CarProposal).where(CarProposal.driver_id.in_(drivers)))
    await db.execute(delete(CarNavigation).where(CarNavigation.driver_id.in_(drivers)))


async def passenger_departed(db, driver):
    await db.execute(delete(CarProposal).where(CarProposal.driver_id == driver))
    nav = await db.get(CarNavigation, driver)
    if nav and nav.station_id:
        station = await db.get(Lobby, nav.station_id)
        _, remaining = await occupants(db, driver)
        if not station or not (await station_access(db, remaining, [station]))[station.id]["allowed"]:
            await db.delete(nav)
            await db.execute(delete(StationVisit).where(StationVisit.driver_id==driver))
        else:
            visit=await db.get(StationVisit,driver)
            if visit: visit.claims={r:u for r,u in visit.claims.items() if u in remaining}


def pair(a,b):
    return tuple(sorted((a,b)))


async def describe_layout(db, driver, ids, station_id, device_id=None):
    layout = await db.get(CarLayout, driver)
    separate = layout.separate_control if layout else None
    target = (layout.preparing_station if layout else None) or station_id
    station = await db.get(Lobby, target) if target else None
    reports = (await db.scalars(select(DeviceReport).where(
        DeviceReport.user_id.in_(ids), DeviceReport.updated_at > datetime.utcnow()-REPORT_LIFETIME
    ).order_by(DeviceReport.updated_at.desc(), DeviceReport.device_id))).all()
    devices = {cap for report in reports for cap in report.capabilities if cap in DEVICE}
    groups = []
    needed = set()
    if station and not station.is_deleted:
        access = (await station_access(db, ids, [station]))[station.id]
        rule = await db.get(StationEntryRule, target)
        required = set(rule.requirements if rule else []) & DEVICE
        if access["allowed"] or access["missing_devices"] or access["open_groups"]:
            required_groups = car_groups(await station_groups(db, target), station, layout)
            if required_groups:
                groups = await group_state(db, driver, ids, target, required_groups, device_id)
            needed = set(access["missing_devices"])
            if layout and layout.preparing_station == target:
                needed.update(set(layout.device_seats or []) & required)
    seats = [{"id":"main", "controls":[role for role in DRIVE["controls"] if role != separate]}]
    if separate:
        seats.append({"id":separate, "controls":[separate]})
    return {"seats":seats, "separate_control":separate,
            "devices":sorted(devices), "station":station.name if needed or groups else None, "target":target, "groups":groups,
            "device_seats":[{"capability":cap, "connected":cap in devices} for cap in sorted(needed)]}


def car_router(gw):
    router = APIRouter(prefix="/api")

    @router.websocket("/car/session")
    async def car_session(ws: WebSocket):
        await ws.accept()
        identity = await gw.authenticate_socket(ws)
        if not identity:
            return
        uid, expires = identity
        key = (uid, secrets.token_urlsafe(24))
        live_sessions[key] = ws
        try:
            await ws.send_json({"id":key[1]})
            while time.time() < expires:
                await asyncio.wait_for(ws.receive_text(), min(65, expires-time.time()))
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        finally:
            live_sessions.pop(key,None)
            async with gw.AsyncSessionLocal.begin() as db:
                driver, _ = await occupants(db, uid)
                current = await db.get(StationVisit, driver)
                visit = (current.station_id, current.visit_id) if current else None
                await db.execute(delete(CarSessionClaim).where(CarSessionClaim.user_id==uid,CarSessionClaim.device_id==key[1]))
            if visit:
                await gw.refresh_drive_assignments(*visit)
            try:
                await ws.close()
            except (RuntimeError, WebSocketDisconnect):
                pass

    @router.put("/car/layout")
    async def edit_layout(body: LayoutChoice, user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
        await serialize(db)
        driver, _ = await occupants(db, user.id)
        if driver != user.id or driver != body.driver_id:
            raise HTTPException(403, "Only the car owner can change its seats")
        row = await db.get(CarLayout, driver)
        if row is None:
            row = CarLayout(driver_id=driver, device_seats=[])
            db.add(row)
        previous = row.separate_control
        release = None
        visit = await db.get(StationVisit, driver)
        if previous and previous != body.separate_control and visit:
            station = await db.get(Lobby, visit.station_id)
            if station:
                for g in car_groups(await station_groups(db, station.id), station, row):
                    if g.get("split_control") == previous:
                        release = previous
                        await db.execute(delete(CarSessionClaim).where(CarSessionClaim.driver_id==driver,
                            CarSessionClaim.station_id==station.id, CarSessionClaim.seat==g["name"]))
        row.separate_control = body.separate_control
        await db.commit()
        if visit and previous != body.separate_control:
            await gw.refresh_drive_assignments(visit.station_id, visit.visit_id, release=release)
        return {"ok":True}

    @router.post("/car/prepare/{sid}")
    async def prepare_seats(sid: int, user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
        await serialize(db)
        driver, ids = await occupants(db, user.id)
        station = await db.get(Lobby, sid)
        if not station or station.is_deleted:
            raise HTTPException(404, "Station unavailable")
        access = (await station_access(db, ids, [station]))[sid]
        if not access["missing_devices"] and not access["open_groups"]:
            raise HTTPException(409, "No device seats are needed for this station")
        row = await db.get(CarLayout, driver)
        if row is None:
            row = CarLayout(driver_id=driver, device_seats=[])
            db.add(row)
        prior = row.device_seats if row.preparing_station == sid else []
        row.device_seats = sorted(set(prior) | set(access["missing_devices"]))
        if row.preparing_station != sid:
            await db.execute(delete(CarSessionClaim).where(CarSessionClaim.driver_id==driver, CarSessionClaim.station_id!=sid))
        row.preparing_station = sid
        await db.commit()
        return {"ok":True}

    @router.put("/car/seats/{sid}")
    async def choose_seat(sid:int, body:SessionChoice, user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
        await serialize(db)
        driver, ids = await occupants(db,user.id)
        layout = await db.get(CarLayout,driver)
        visit = await db.get(StationVisit,driver)
        if not (layout and layout.preparing_station==sid or visit and visit.station_id==sid):
            raise HTTPException(409,"Choose the station first")
        station = await db.get(Lobby, sid)
        groups = car_groups(await station_groups(db,sid), station, layout)
        group = next((g for g in groups if g["name"]==body.seat and (g["distinct_session"] or g.get("default_input"))),None)
        if not group:
            raise HTTPException(422,"Unknown session seat")
        claim = await db.get(CarSessionClaim,(driver,sid,body.seat))
        if body.release:
            if claim and (claim.user_id,claim.device_id)==(user.id,body.device_id):
                await db.delete(claim)
        else:
            report = await db.get(DeviceReport,(user.id,body.device_id))
            if (user.id,body.device_id) not in live_sessions or not report or report.updated_at <= datetime.utcnow()-REPORT_LIFETIME or not supports_seat(group,set(report.capabilities)):
                raise HTTPException(409,"Connect a session with the required capabilities")
            if group.get("split_control") and visit and gw.holds_other_drive_control(
                    visit.visit_id, user.id, body.device_id, group["split_control"]):
                raise HTTPException(409, "Use a separate session for this control or merge it into the main seat")
            statuses = await group_state(db,driver,ids,sid,groups,body.device_id)
            occupied = next(g for g in statuses if g["name"]==body.seat)
            if occupied["occupant"] and not occupied["mine"]:
                raise HTTPException(409,"This seat is occupied")
            other_seat = await db.scalar(select(CarSessionClaim.seat).where(CarSessionClaim.driver_id==driver,
                CarSessionClaim.station_id==sid, CarSessionClaim.user_id==user.id, CarSessionClaim.device_id==body.device_id,
                CarSessionClaim.seat!=body.seat))
            if other_seat:
                raise HTTPException(409,"This seat needs a separate session")
            if not body.acknowledge and any(g["occupant"]==user.id and not g["mine"] for g in statuses):
                raise HTTPException(409,"Confirm the additional seat on this account")
            await db.merge(CarSessionClaim(driver_id=driver,station_id=sid,seat=body.seat,user_id=user.id,device_id=body.device_id))
        await db.commit()
        if station.robot_preset and visit and visit.station_id == sid:
            await gw.refresh_drive_assignments(sid, visit.visit_id)
        return {"ok":True}

    @router.get("/car")
    async def state(user=Depends(gw.get_current_user), db=Depends(gw.get_session), device_id: str | None = Header(None,alias="X-Car-Session")):
        driver, ids = await occupants(db,user.id)
        relationships = (await db.scalars(select(Friendship).where(or_(Friendship.low_id==user.id,Friendship.high_id==user.id)))).all()
        invites = list(await db.scalars(select(CarInvitation.driver_id).where(CarInvitation.user_id==user.id)))
        invited = list(await db.scalars(select(CarInvitation.user_id).where(CarInvitation.driver_id==driver)))
        people = set(ids+invites+invited)
        friends = []
        for r in relationships:
            other = r.high_id if r.low_id==user.id else r.low_id
            people.add(other)
            friends.append({"id":other,"status":"friend" if r.accepted else "sent" if r.requested_by==user.id else "received"})
        names = dict((await db.execute(select(User.id,User.email).where(User.id.in_(people)))).all())
        nav = await db.get(CarNavigation,driver)
        destination = None
        if nav and nav.station_id:
            station = await db.get(Lobby,nav.station_id)
            if station and (await station_access(db,ids,[station]))[station.id]["allowed"]:
                destination=station.id
        proposal = await db.get(CarProposal, driver)
        pending = None
        if proposal:
            candidate = await db.get(Lobby, proposal.station_id)
            if candidate and not candidate.is_deleted:
                pending = {"ballot":proposal.ballot, "station":candidate.id, "name":candidate.name,
                           "by":proposal.proposed_by, "approvals":proposal.approvals}
        roles=await role_state(db,driver,ids,destination) if destination else None
        visit=await db.get(StationVisit,driver) if destination else None
        return {"layout":await describe_layout(db,driver,ids,nav.station_id if nav else None,device_id),"station_roles":roles,"visit":visit.visit_id if visit and visit.station_id==destination else None,"proposal":pending,"me":user.id,"driver":driver,"members":[{"id":i,"name":names[i]} for i in ids],
                "friends":[{**f,"name":names[f["id"]]} for f in friends],
                "invites":[{"id":i,"name":names[i]} for i in invites],"invited":invited,
                "station":destination,"browse":nav.browse if nav else "", "revision":nav.revision if nav else 0}

    @router.post("/friends")
    async def request_friend(body:FriendRequest,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        target=await db.scalar(select(User).where(User.email==body.username.strip().lower()))
        if not target or target.id==user.id: raise HTTPException(400,"Enter another account’s username.")
        key=pair(user.id,target.id)
        row=await db.get(Friendship,key)
        if not row: db.add(Friendship(low_id=key[0],high_id=key[1],requested_by=user.id))
        elif row.requested_by!=user.id: row.accepted=True
        await db.commit()
        return {"ok":True}

    @router.delete("/friends/{other}")
    async def remove(other:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        row=await db.get(Friendship,pair(user.id,other))
        if row: await db.delete(row)
        for driver,rider in [(user.id,other),(other,user.id)]:
            await db.execute(delete(CarInvitation).where(CarInvitation.driver_id==driver,CarInvitation.user_id==rider))
            removed = await db.execute(delete(CarPassenger).where(CarPassenger.driver_id==driver,CarPassenger.user_id==rider))
            if removed.rowcount:
                await reset_trip(db,[rider])
                await passenger_departed(db,driver)
        await db.commit()
        return {"ok":True}

    @router.post("/car/invite/{other}")
    async def invite(other:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        friendship=await db.get(Friendship,pair(user.id,other))
        driver,ids=await occupants(db,user.id)
        if not friendship or not friendship.accepted: raise HTTPException(403,"Invite an accepted friend.")
        if other not in ids and not await db.get(CarInvitation,(driver,other)): db.add(CarInvitation(driver_id=driver,user_id=other))
        await db.commit()
        return {"ok":True}

    @router.post("/car/join/{driver}")
    async def join(driver:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        invitation=await db.get(CarInvitation,(driver,user.id))
        _, riders = await occupants(db,driver)
        friend = await db.scalar(select(Friendship.low_id).where(Friendship.accepted.is_(True), or_(
            (Friendship.low_id==user.id) & Friendship.high_id.in_(riders),
            (Friendship.high_id==user.id) & Friendship.low_id.in_(riders))).limit(1))
        if not invitation or friend is None or await db.get(CarPassenger,driver):
            raise HTTPException(403,"This car invitation is no longer available.")
        if await db.scalar(select(CarPassenger.user_id).where(CarPassenger.driver_id==user.id).limit(1)):
            raise HTTPException(409,"End your current car ride before joining.")
        seat=await db.get(CarPassenger,user.id)
        previous_driver = seat.driver_id if seat else None
        await reset_trip(db,[driver,user.id])
        if seat: seat.driver_id=driver
        else: db.add(CarPassenger(user_id=user.id,driver_id=driver))
        if previous_driver:
            await db.flush()
            await passenger_departed(db,previous_driver)
        await db.delete(invitation)
        await db.execute(delete(CarInvitation).where(CarInvitation.driver_id==user.id))
        await db.commit()
        return {"ok":True}

    @router.delete("/car/invite/{driver}")
    async def decline(driver:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await db.execute(delete(CarInvitation).where(CarInvitation.driver_id==driver,CarInvitation.user_id==user.id))
        await db.commit()
        return {"ok":True}

    @router.post("/car/leave")
    async def leave(user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        old_driver,_ = await occupants(db,user.id)
        await reset_trip(db,[user.id])
        await db.execute(delete(CarPassenger).where(or_(CarPassenger.driver_id==user.id,CarPassenger.user_id==user.id)))
        await db.execute(delete(CarInvitation).where(CarInvitation.driver_id==user.id))
        if old_driver != user.id:
            await passenger_departed(db,old_driver)
        await db.commit()
        return {"ok":True}

    @router.put("/car/navigation")
    async def navigate(body:Navigation,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await serialize(db)
        driver,ids=await occupants(db,user.id)
        if body.driver_id!=driver: raise HTTPException(409,"Your car has changed.")
        if body.station_id is not None:
            station=await db.get(Lobby,body.station_id)
            if not station or station.is_deleted or (not station.is_public and not await host_rides_here(db,station,ids) and await gw.lobby_role(db,station,user.id)=="joiner"):
                raise HTTPException(404,"Station unavailable.")
            access=(await station_access(db,ids,[station]))[station.id]
            if not access["allowed"]: raise HTTPException(403,access["reason"])
        else:
            # Browsing is local. Older clients can still send their search route.
            return {"ok":True}
        proposal = await db.get(CarProposal, driver)
        if body.ballot and (not proposal or proposal.ballot != body.ballot or proposal.station_id != station.id):
            raise HTTPException(409,"The station suggestion has changed.")
        if not proposal:
            proposal = CarProposal(driver_id=driver)
            db.add(proposal)
        if proposal.station_id != station.id:
            proposal.station_id = station.id
            proposal.ballot = secrets.token_hex(16)
            proposal.proposed_by = user.id
            proposal.approvals = []
        proposal.approvals = sorted(set(proposal.approvals) | {user.id})
        if set(proposal.approvals) == set(ids):
            row=await db.get(CarNavigation,driver)
            if row is None:
                row=CarNavigation(driver_id=driver,revision=0);db.add(row)
            await db.execute(delete(StationVisit).where(StationVisit.driver_id==driver))
            await db.execute(delete(CarSessionClaim).where(CarSessionClaim.driver_id==driver, CarSessionClaim.station_id!=station.id))
            groups = await station_groups(db,station.id)
            if any(g.get("automatic") for g in groups):
                assigned = await group_state(db,driver,ids,station.id,groups,assign=True)
                if any(g["distinct_session"] and not g["occupant"] for g in assigned):
                    raise HTTPException(409,"A player disconnected. Choose the station again.")
            db.add(new_visit(driver,station.id))
            layout = await db.get(CarLayout, driver)
            if layout and layout.preparing_station != station.id:
                layout.preparing_station = None
                layout.device_seats = []
            row.station_id=station.id;row.browse="";row.revision+=1
            await db.flush()
            await db.delete(proposal)
        await db.commit()
        return {"ok":True}

    @router.put("/car/devices")
    async def devices(body:DeviceInput,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        values = {"capabilities":sorted({*body.capabilities, *body.handlers}), "updated_at":datetime.utcnow()}
        stmt = insert(DeviceReport).values(user_id=user.id, device_id=body.device_id, **values)
        await db.execute(stmt.on_conflict_do_update(index_elements=["user_id","device_id"],set_=values))
        await db.execute(delete(DeviceReport).where(DeviceReport.updated_at < datetime.utcnow()-REPORT_LIFETIME))
        await db.commit()
        return {"ok":True}

    @router.put("/stations/{sid}/my-role")
    async def claim(sid:int, body:RoleChoice, user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
        await serialize(db)
        driver,ids=await occupants(db,user.id)
        visit=await db.get(StationVisit,driver)
        nav=await db.get(CarNavigation,driver)
        if not nav or nav.station_id!=sid or not visit or visit.station_id!=sid or visit.visit_id!=body.visit:
            raise HTTPException(409,"Your station visit changed.")
        station=await db.get(Lobby,sid)
        await admit(db,user.id,station)
        current=await role_state(db,driver,ids,sid)
        if body.role is not None:
            if body.role not in current["roles"]: raise HTTPException(422,"Unknown station role.")
            if current["claims"].get(body.role,user.id)!=user.id: raise HTTPException(409,"Another rider claimed this role.")
        claims={r:u for r,u in current["claims"].items() if u!=user.id}
        if body.role: claims[body.role]=user.id
        visit.claims=claims
        await db.commit()
        return {"ok":True}

    @router.get("/stations/{sid}/entry")
    async def get_rule(sid:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await gw.settings_lobby(db,sid,user.id)
        row=await db.get(StationEntryRule,sid)
        options=await db.get(StationOptions,sid)
        return {"groups":await station_groups(db,sid),"requirements":row.requirements if row else [],"roles":options.roles if options else []}

    @router.put("/stations/{sid}/entry")
    async def set_rule(sid:int,body:Requirements,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await gw.settings_lobby(db,sid,user.id)
        await serialize(db)
        if set(body.requirements)-REQUIREMENTS: raise HTTPException(422,"Unknown station requirement.")
        row=await db.get(StationEntryRule,sid)
        if row is None:
            row=StationEntryRule(station_id=sid,requirements=[]);db.add(row)
        if body.roles is not None:
            roles=[r.strip() for r in body.roles]
            if any(not r or len(r)>48 for r in roles) or len({r.casefold() for r in roles})!=len(roles):
                raise HTTPException(422,"Use unique role names of 1 to 48 characters.")
            options=await db.get(StationOptions,sid)
            if not options:
                options=StationOptions(station_id=sid);db.add(options)
            options.roles=roles
            # Existing destinations from before visit tracking need a claimable visit.
            for driver in await db.scalars(select(CarNavigation.driver_id).where(CarNavigation.station_id==sid)):
                visit=await db.get(StationVisit,driver)
                if not visit: db.add(new_visit(driver,sid))
                else: visit.claims={r:u for r,u in visit.claims.items() if r in roles}
        if body.groups is not None:
            groups = [{**g.model_dump(),"name":g.name.strip()} for g in body.groups]
            if any(not g["name"] for g in groups) or len({g["name"].casefold() for g in groups}) != len(groups):
                raise HTTPException(422,"Use a unique name for each suggested seat")
            current = await station_groups(db, sid)
            required = sum("workflow_input" in group and group["distinct_session"] for group in current)
            if required and sum(group["distinct_session"] for group in groups) != required:
                raise HTTPException(422, f"The published workflow requires {required} separate session seats.")
            effective = [{k:v for k,v in group.items() if k in ("name","distinct_session","capabilities")} for group in current if not group.get("default_input")]
            if effective != groups:
                await db.merge(StationSeatPlan(station_id=sid,groups=groups))
                workflow = await db.get(StationWorkflow, sid)
                revised = resolve_groups(groups, workflow.publication if workflow else None)
                valid = {g["name"]:g for g in revised if g["distinct_session"]}
                changed = [g["name"] for g in current if g["distinct_session"] and valid.get(g["name"]) != g]
                if changed:
                    await db.execute(delete(CarSessionClaim).where(CarSessionClaim.station_id==sid,
                                                                  CarSessionClaim.seat.in_(changed)))
        row.requirements=sorted(set(body.requirements))
        await db.commit()
        return {"requirements":row.requirements}
    return router
