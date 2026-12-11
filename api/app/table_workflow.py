"""Immutable station publication of the first supported desktop workflow bundle."""
import hashlib
import json
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel
from typing import Literal
from sqlalchemy import select

from app.models import StationWorkflow, StationSeatPlan

folder = Path(__file__).with_name("workflows")
graphs = [json.loads((folder / name).read_text()) for name in ("table_parent.json", "table.json")]
bundle = {"protocol": 1, "entry": graphs[0]["implements"],
          "definitions": {g["implements"]: g for g in graphs}}
catalog = json.loads((folder / "contracts.json").read_text())
bundle["contracts"] = {name:catalog[name] for name in (*bundle["definitions"], "TakeTurn@1")}
PUBLICATION = {**bundle, "digest": hashlib.sha256(json.dumps(bundle, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()}


class PublishTable(BaseModel):
    entry: Literal["PlayTable@1"]


def compatible(publication, presentation, supported):
    return (presentation == "board" and isinstance(supported, list)
            and publication["digest"] in supported)


def session_inputs(publication):
    entry = publication["entry"]
    distinct = {name for pair in publication["definitions"][entry]["distinct"] for name in pair}
    return [name for name, kind, *_ in publication["contracts"][entry]["inputs"]
            if kind == "Session" and name in distinct]


def resolve_groups(configured, publication):
    if not publication:
        return configured
    # Older plans identify seats by display name. Bind them in their original
    # order so claims, custom device requirements and saved scorecards survive.
    inputs = iter(session_inputs(publication))
    groups = []
    names = {g["name"].casefold() for g in configured}
    for group in configured:
        field = next(inputs, None) if group["distinct_session"] else None
        groups.append({**group, "capabilities":group.get("capabilities", []),
                       **({"workflow_input":field} if field else {})})
    for field in inputs:
        label = field.capitalize()
        while label.casefold() in names:
            label += " seat"
        names.add(label.casefold())
        groups.append({"name":label, "capabilities":[], "distinct_session":True, "workflow_input":field})
    return groups


def excess_session_seats(groups):
    return (any("workflow_input" in g for g in groups)
            and any(g["distinct_session"] and "workflow_input" not in g for g in groups))


async def station_groups(db, sid):
    plan = await db.get(StationSeatPlan, sid)
    workflow = await db.get(StationWorkflow, sid)
    return resolve_groups(plan.groups if plan else [], workflow.publication if workflow else None)


async def station_group_map(db, ids):
    plans = dict((await db.execute(select(StationSeatPlan.station_id, StationSeatPlan.groups)
                                   .where(StationSeatPlan.station_id.in_(ids)))).all())
    for sid, publication in await db.execute(select(StationWorkflow.station_id, StationWorkflow.publication)
                                             .where(StationWorkflow.station_id.in_(ids))):
        plans[sid] = resolve_groups(plans.get(sid, []), publication)
    return plans


async def publish(db, station, rooms):
    async with rooms.registration(station.id):
        row = await db.get(StationWorkflow, station.id)
        if row:
            return row.publication
        if station.robot_preset:
            raise HTTPException(409, "This robot station uses the Drive workflow.")
        if station.game_style != "remote" or station.id in rooms.leases or any(p.lid == station.id for p in rooms.peers.values()):
            raise HTTPException(409, "Stop hosting this remote station before publishing.")
        plan = await db.get(StationSeatPlan, station.id)
        resolved = resolve_groups(plan.groups if plan else [], PUBLICATION)
        if excess_session_seats(resolved):
            raise HTTPException(409, "This workflow supports two separate sessions. Review the existing seats before publishing.")
        if len(resolved) > 16:
            raise HTTPException(409, "The workflow seats would exceed the station limit of 16 groups.")
        db.add(StationWorkflow(station_id=station.id, publication=PUBLICATION))
        await db.commit()
        return PUBLICATION
