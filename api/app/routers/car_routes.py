"""Social cars coordinate station selection without delegating account permissions."""
from app.models import StationOptions, StationVisit
from app.station_options import new_visit, role_state
import secrets
from datetime import datetime, timedelta
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, delete, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.models import (User, Lobby, LobbyMembership, Friendship, CarPassenger,
                        CarInvitation, CarNavigation, CarProposal, DeviceReport, StationEntryRule)

DEVICE = {"camera", "microphone", "gamepad"}
REQUIREMENTS = DEVICE | {"owner", "editor", "pilot", "viewer"}
REPORT_LIFETIME = timedelta(seconds=90)


class FriendRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)


class DeviceInput(BaseModel):
    device_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    capabilities: list[Literal["camera", "microphone", "gamepad"]] = Field(max_length=3)


class RoleChoice(BaseModel):
    role: str | None = Field(None,max_length=48)
    visit: str = Field(max_length=64)


class Requirements(BaseModel):
    roles: list[str] | None = Field(None,max_length=16)
    requirements: list[str] = Field(max_length=7)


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
    return bool(member and member.role=="editor")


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
    devices = set()
    if any(rules.values()):
        reports = await db.scalars(select(DeviceReport.capabilities).where(DeviceReport.user_id.in_(ids),
                                    DeviceReport.updated_at > datetime.utcnow()-REPORT_LIFETIME))
        for report in reports:
            devices.update(report)
    result = {}
    for station in stations:
        member_roles = {"owner" if uid == station.owner_id else roles.get((station.id, uid), "joiner") for uid in ids}
        host = desktop_host_users.get(station.id)
        sponsored = station.owner_id in ids or roles.get((station.id,host)) == "editor"
        private = not station.is_public and not sponsored and "joiner" in member_roles
        missing = sorted(set(rules.get(station.id, [])) - member_roles - devices)
        short = len(seats.get(station.id,[]) or [])-len(ids)
        result[station.id] = {"allowed": not (private or missing or short>0 or station.is_deleted),
                              "reason": "A rider needs access to this private station." if private else
                              ("Car needs " + ", ".join(missing) if missing else f"Car needs {short} more rider(s) to fill the station roles." if short>0 else "")}
    return result


async def admit(db, uid, station):
    _, ids = await occupants(db, uid)
    access = (await station_access(db, ids, [station]))[station.id]
    if not access["allowed"]:
        raise HTTPException(403, access["reason"] or "Station unavailable")


async def reset_trip(db, drivers):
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


def car_router(gw):
    router = APIRouter(prefix="/api")

    @router.get("/car")
    async def state(user=Depends(gw.get_current_user), db=Depends(gw.get_session)):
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
        return {"station_roles":roles,"visit":visit.visit_id if visit and visit.station_id==destination else None,"proposal":pending,"me":user.id,"driver":driver,"members":[{"id":i,"name":names[i]} for i in ids],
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
            db.add(new_visit(driver,station.id))
            row.station_id=station.id;row.browse="";row.revision+=1
            await db.flush()
            await db.delete(proposal)
        await db.commit()
        return {"ok":True}

    @router.put("/car/devices")
    async def devices(body:DeviceInput,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
        values = {"capabilities":sorted(set(body.capabilities)), "updated_at":datetime.utcnow()}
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
        return {"requirements":row.requirements if row else [],"roles":options.roles if options else []}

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
        row.requirements=sorted(set(body.requirements))
        await db.commit()
        return {"requirements":row.requirements}
    return router
