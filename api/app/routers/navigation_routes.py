"""Station map publication and durable, human-observed waypoint goals."""
from datetime import datetime, timedelta
import hashlib
import json
import math
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import select, update

from app.landmark_sensor import marker_png, marker_value, MIN_SPAN
from app.models import NavigationMap, WalkingTask
from app.navigation import follow_waypoint, route

Name = Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=48)]
Coordinate = Annotated[float, Field(ge=-100000,le=100000,allow_inf_nan=False)]


class LandmarkMap(BaseModel):
    points: Annotated[dict[Name,tuple[Coordinate,Coordinate]], Field(min_length=2,max_length=128)]
    links: Annotated[list[tuple[Name,Name]], Field(min_length=1,max_length=512)]

    @model_validator(mode="after")
    def check_links(self):
        for a,b in self.links:
            if a not in self.points or b not in self.points or self.points[a] == self.points[b]:
                raise ValueError("Each walkable link needs two distinct mapped landmarks")
        return self


class MapSegment(LandmarkMap):
    base_revision: str


def stitch(existing, segment):
    points=existing["points"]
    anchors=sorted(points.keys() & segment.points.keys())
    if len(anchors)<2:
        raise ValueError("Stitching needs two shared, named landmarks")
    origin=anchors[0]
    other=max(anchors,key=lambda n:math.dist(points[n],points[origin]))
    a,b=points[origin],points[other]
    c,d=segment.points[origin],segment.points[other]
    if min(math.dist(a,b),math.dist(c,d))<.5:
        raise ValueError("Shared landmarks must be at least half a metre apart")
    angle=math.atan2(b[1]-a[1],b[0]-a[0])-math.atan2(d[1]-c[1],d[0]-c[0])
    cos,sin=math.cos(angle),math.sin(angle)
    merged=dict(points)
    for name,(x,y) in segment.points.items():
        x,y=x-c[0],y-c[1]
        mapped=(a[0]+cos*x-sin*y,a[1]+sin*x+cos*y)
        if name in points and math.dist(points[name],mapped)>.25:
            raise ValueError("Shared landmarks disagree on position or scale")
        merged.setdefault(name,mapped)
    links={tuple(sorted(edge)) for edge in [*existing["links"],*segment.links]}
    return LandmarkMap(points=merged,links=sorted(links))


class Goal(BaseModel):
    destination: Name
    map_revision: str
    on_blocked: Literal["pause","error"] = "pause"
    on_disconnect: Literal["pause","cancel"] = "pause"


def pause(task, reason):
    task.state = "cancelled" if reason == "disconnected" and task.on_disconnect == "cancel" else "paused"
    task.reason, task.connection, task.lease_until = reason, None, None


def expire(task):
    if task.state == "active" and task.lease_until <= datetime.utcnow():
        pause(task,"disconnected")


def describe(task):
    outcome = task.state if task.state in ("succeeded", "error", "cancelled") else "open"
    attempt = {"id": task.epoch, "lease_until": task.lease_until.isoformat() + "Z"} if task.state == "active" else None
    return {"outcome": outcome, "attempt": attempt, "desired":{"sensor":"station_camera","landmark":task.destination,"min_span_px":MIN_SPAN},
            **{field:getattr(task,field) for field in (
        "id","station_id","map_revision","destination","on_disconnect","on_blocked","state","reason","last_landmark","next_landmark","evidence")}}


def compare_camera(task, readings, attempt=None):
    """Goal discharge depends only on observed data and the pinned predicate."""
    if task.state not in ("waiting", "active", "paused"):
        return False
    values={marker_value(task.station_id,task.map_revision,n):n for n in task.layout["points"]}
    target=marker_value(task.station_id,task.map_revision,task.destination)
    for value,span in sorted(readings,key=lambda r:-r[1]):
        if value in values and span>=MIN_SPAN:
            where=values[value]
            if where!=task.last_landmark:
                task.heading_at=None
            task.last_landmark,task.localized_at=where,datetime.utcnow()
            break
    for value,span in readings:
        if value==target and span>=MIN_SPAN:
            task.evidence={"sensor":"station_camera","landmark":task.destination,"span_px":span,
                           "observed_at":datetime.utcnow().isoformat()+"Z","attempt":attempt}
            task.state,task.reason,task.connection,task.lease_until="succeeded",None,None,None
            task.next_landmark=None
            return True
    return False


def observe(task, landmark, heading, blocked):
    layout = task.layout
    if landmark not in layout["points"] or type(heading) not in (float,int) or not 0 <= heading < 360:
        raise ValueError("Confirm a mapped landmark and a heading in degrees")
    if landmark != task.last_landmark or not task.localized_at or (datetime.utcnow()-task.localized_at).total_seconds()>8:
        raise ValueError("Show the current landmark marker before confirming your heading")
    task.heading,task.heading_at=heading,datetime.utcnow()
    if blocked:
        if landmark != task.last_landmark or not task.next_landmark:
            raise ValueError("Return to the last confirmed landmark before marking its link blocked")
        edge = sorted((landmark,task.next_landmark))
        if edge not in task.closed_links:
            task.closed_links = [*task.closed_links,edge]
    task.last_landmark = landmark
    if landmark == task.destination:
        task.next_landmark,task.reason = None,"waiting_for_destination_marker"
        return [0.]*6
    adjacency = {point:[] for point in layout["points"]}
    for a,b in layout["links"]:
        if sorted((a,b)) not in task.closed_links:
            adjacency[a].append(b)
            adjacency[b].append(a)
    points = layout["points"]
    legs = route(landmark,task.destination,adjacency.__getitem__,lambda a,b:math.dist(points[a],points[b]))
    if not legs:
        task.next_landmark = None
        pause(task,"blocked")
        if task.on_blocked=="error":
            task.state="error"
        return [0.]*6
    task.reason = None
    task.next_landmark = legs[0]
    # Map +X is east, +Y north; a compass heading is clockwise from north.
    axes,_ = follow_waypoint(points[landmark],math.radians(90-heading),points[legs[0]],tolerance=0)
    # The phone renders qualitative cues, including for small steering corrections.
    return [math.copysign(1,v) if v else 0. for v in axes]


async def host_action(db, station, connection, msg, readings=None):
    from app.routers.car_routes import serialize
    await serialize(db)
    task = await db.get(WalkingTask,msg.get("task")) if isinstance(msg.get("task"),str) else None
    if not task or task.station_id != station:
        raise ValueError("Unknown station task")
    expire(task)
    action = msg.get("action")
    axes = [0.]*6
    if action in ("inspect","verify") and task.state in ("waiting","active","paused"):
        if action=="verify" and readings is not None:
            compare_camera(task,readings)
    elif action == "accept":
        if task.state not in ("waiting","paused"):
            raise ValueError("Task cannot be accepted in its current state")
        current_map=await db.get(NavigationMap,station)
        if not current_map or current_map.revision!=task.map_revision:
            raise ValueError("Map revision changed. Submit a goal on the current map.")
        task.epoch=str(uuid4())
        task.attempt_started=datetime.utcnow()
        task.localized_at,task.heading_at,task.next_landmark=None,None,None
        old = await db.scalar(select(WalkingTask).where(WalkingTask.connection==connection))
        if old:
            pause(old,"replaced")
        task.state,task.reason,task.connection = "active",None,connection
        task.lease_until = datetime.utcnow()+timedelta(seconds=5)
    elif task.state=="active" and (task.connection!=connection or task.epoch!=msg.get("epoch")):
        raise ValueError("This attempt no longer owns the goal")
    elif task.state == "active":
        current_map=await db.get(NavigationMap,station)
        if not current_map or current_map.revision!=task.map_revision:
            pause(task,"map_changed")
        elif action=="sample" and readings is not None:
            compare_camera(task,readings,attempt=task.epoch)
        elif action == "observe":
            axes = observe(task,msg.get("landmark"),msg.get("heading"),msg.get("blocked") is True)
        elif action == "heartbeat" and (datetime.utcnow() - (task.localized_at or task.attempt_started)).total_seconds() > (8 if task.localized_at else 30):
            pause(task,"localization_lost")
        elif action == "heartbeat" and task.heading_at and (datetime.utcnow()-task.heading_at).total_seconds()<2 and task.next_landmark:
            points=task.layout["points"]
            command,_=follow_waypoint(points[task.last_landmark],math.radians(90-task.heading),points[task.next_landmark],tolerance=0)
            axes=[math.copysign(1,v) if v else 0. for v in command]
        elif action == "pause":
            pause(task,"holder_paused")
        elif action != "heartbeat":
            raise ValueError("Unknown task action")
        if task.state == "active":
            task.lease_until = datetime.utcnow()+timedelta(seconds=5)
    await db.commit()
    return {**describe(task),"epoch":task.epoch if task.connection==connection else None,"axes":axes,"action":action}


async def end_connection(db, connection):
    from app.routers.car_routes import serialize
    await serialize(db)
    for task in await db.scalars(select(WalkingTask).where(WalkingTask.connection==connection)):
        pause(task,"disconnected")
    await db.commit()


def walking_router(gw):
    router = APIRouter(prefix="/api/stations/{sid}/navigation")

    async def access(db,sid,user):
        if not await gw.visible_lobby(sid,user.id):
            raise HTTPException(403,"Station access required")

    @router.put("/map")
    async def publish(sid:int, body:LandmarkMap,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await gw.settings_lobby(db,sid,user.id)
        layout=body.model_dump(mode="json")
        revision=hashlib.sha256(json.dumps(layout,sort_keys=True).encode()).hexdigest()
        await db.merge(NavigationMap(station_id=sid,revision=revision,layout=layout))
        await db.commit()
        return {"revision":revision}

    @router.post("/map/segments")
    async def add_segment(sid:int, body:MapSegment,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        from app.routers.car_routes import serialize
        await serialize(db)
        await gw.settings_lobby(db,sid,user.id)
        item=await db.get(NavigationMap,sid)
        if not item or item.revision!=body.base_revision:
            raise HTTPException(409,"Reload the base map before stitching")
        try:
            merged=stitch(item.layout,body)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        return await publish(sid,merged,user,db)

    @router.get("/map")
    async def get_map(sid:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        await access(db,sid,user)
        item=await db.get(NavigationMap,sid)
        if not item:
            raise HTTPException(404,"Publish a landmark map first")
        return {"revision":item.revision,**item.layout}

    @router.get("/marker")
    async def marker(sid:int, landmark:str,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        item=await get_map(sid,user,db)
        if landmark not in item["points"]:
            raise HTTPException(404,"Unknown landmark")
        return Response(marker_png(marker_value(sid,item["revision"],landmark)),media_type="image/png")

    @router.post("/tasks",status_code=201)
    async def submit(sid:int,body:Goal,key:Annotated[str|None,Header(alias="Idempotency-Key",max_length=80)]=None,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        from app.routers.car_routes import serialize
        await serialize(db)
        await access(db,sid,user)
        if not await gw.current_robot_visit(db,sid,user.id):
            await gw.settings_lobby(db,sid,user.id)
        key=key or str(uuid4())
        existing=await db.scalar(select(WalkingTask).where(WalkingTask.station_id==sid,WalkingTask.owner_id==user.id,WalkingTask.request_key==key))
        if existing:
            if any(getattr(existing,k)!=v for k,v in body.model_dump().items()):
                raise HTTPException(409,"Idempotency key already used for another goal")
            expire(existing)
            await db.commit()
            return describe(existing)
        item=await db.get(NavigationMap,sid)
        if not item or item.revision!=body.map_revision or body.destination not in item.layout["points"]:
            raise HTTPException(409,"Select a destination on the current station map")
        await db.execute(
            update(WalkingTask)
            .where(WalkingTask.station_id == sid, WalkingTask.owner_id == user.id,
                   WalkingTask.state.in_(("waiting", "active", "paused")))
            .values(state="cancelled", reason="replaced", connection=None, lease_until=None,
                    next_landmark=None)
        )
        task=WalkingTask(id=str(uuid4()),station_id=sid,owner_id=user.id,layout=item.layout,
                         map_revision=item.revision, request_key=key, on_blocked=body.on_blocked, destination=body.destination,on_disconnect=body.on_disconnect)
        db.add(task)
        await db.commit()
        return describe(task)

    async def owned(db,sid,tid,user):
        from app.routers.car_routes import serialize
        await serialize(db)
        task=await db.get(WalkingTask,tid)
        if not task or task.station_id!=sid:
            raise HTTPException(404,"Task unavailable")
        if task.owner_id!=user.id:
            await gw.settings_lobby(db,sid,user.id)
        expire(task)
        return task

    @router.get("/tasks/{tid}")
    async def status(sid:int,tid:str,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        task=await owned(db,sid,tid,user)
        await db.commit()
        return describe(task)

    @router.post("/tasks/{tid}/cancel")
    async def cancel(sid:int,tid:str,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        task=await owned(db,sid,tid,user)
        if task.state not in ("cancelled","succeeded","error"):
            task.state,task.reason,task.connection,task.lease_until="cancelled","requested",None,None
        await db.commit()
        return describe(task)

    @router.get("/tasks")
    async def pending(sid:int,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        from app.routers.car_routes import serialize
        await serialize(db)
        await gw.settings_lobby(db,sid,user.id)
        rows=list(await db.scalars(select(WalkingTask).where(WalkingTask.station_id==sid,
                      WalkingTask.state.in_(["waiting","active","paused"])).limit(100)))
        for task in rows:
            expire(task)
        await db.commit()
        return [{**describe(t),"landmarks":list(t.layout["points"])} for t in rows if t.state!="cancelled"]

    return router
