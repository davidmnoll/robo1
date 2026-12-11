"""Station workflow publication, discovery, and car seat resolution."""
import json
from pathlib import Path

from fastapi import HTTPException
from app.workflow_publication import Preset, pin, session_handlers, validate_publication
from app.driver_seat import DRIVE
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models import StationWorkflow, StationSeatPlan

folder = Path(__file__).with_name("workflows")
graphs = [json.loads((folder / name).read_text()) for name in ("table_parent.json", "table.json")]
bundle = {"protocol": 1, "entry": graphs[0]["implements"],
          "definitions": {g["implements"]: g for g in graphs}}
catalog = json.loads((folder / "contracts.json").read_text())
bundle["contracts"] = {name:catalog[name] for name in (*bundle["definitions"], "TakeTurn@1")}
PUBLICATION = pin(bundle)
legacy_drive = json.loads((folder / "drive.json").read_text())


def resolve_publication(body):
    if isinstance(body, Preset):
        return PUBLICATION
    return validate_publication(body, {**catalog, **legacy_drive["contracts"], **DRIVE["contracts"]},
                                {**bundle["definitions"], **legacy_drive["definitions"], **DRIVE["definitions"]})


def compatible(publication, presentation, supported):
    return (presentation == "board" and isinstance(supported, list)
            and publication["digest"] in supported)


def session_inputs(publication):
    entry = publication["entry"]
    return [name for name, kind, *_ in publication["contracts"][entry]["inputs"]
            if kind == "Session"]


def resolve_groups(configured, publication):
    if not publication:
        return configured
    # Older plans identify seats by display name. Bind them in their original
    # order so claims, custom device requirements and saved scorecards survive.
    defaults = publication.get("session_defaults", {})
    inputs = iter(field for field in session_inputs(publication) if field not in defaults)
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
    for field, primary in defaults.items():
        label = field.capitalize()
        while label.casefold() in names:
            label += " seat"
        names.add(label.casefold())
        groups.append({"name":label, "capabilities":[], "distinct_session":False,
                       "workflow_input":field, "default_input":primary})
    handlers = session_handlers(publication)
    automatic = publication.get("interchangeable_sessions", [])
    if publication.get("digest") == PUBLICATION["digest"]:
        automatic = session_inputs(publication)
    eligible = [g for g in groups if g.get("workflow_input") in automatic]
    same_requirements = len({frozenset(g["capabilities"]) for g in eligible}) == 1
    auto_enabled = same_requirements and (not configured or "interchangeable_sessions" in publication)
    for group in groups:
        field = group.get("workflow_input")
        if handlers.get(field):
            group["handlers"] = sorted(handlers[field])
        if field in automatic and auto_enabled:
            group["automatic"] = True
    return groups


def excess_session_seats(groups):
    return (any("workflow_input" in g and g["distinct_session"] for g in groups)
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


async def publish(db, station, rooms, publication=PUBLICATION):
    async with rooms.registration(station.id):
        row = await db.get(StationWorkflow, station.id)
        if row:
            if row.publication["digest"] != publication["digest"]:
                raise HTTPException(409, "This station already pins a different workflow.")
            return row.publication
        if station.robot_preset:
            raise HTTPException(409, "This robot station uses the Drive workflow.")
        if station.game_style != "remote" or station.id in rooms.leases or any(p.lid == station.id for p in rooms.peers.values()):
            raise HTTPException(409, "Stop hosting this remote station before publishing.")
        plan = await db.get(StationSeatPlan, station.id)
        resolved = resolve_groups(plan.groups if plan else [], publication)
        if excess_session_seats(resolved):
            raise HTTPException(409, "Review the extra session seats before publishing this workflow.")
        if len(resolved) > 16:
            raise HTTPException(409, "The workflow seats would exceed the station limit of 16 groups.")
        db.add(StationWorkflow(station_id=station.id, publication=publication))
        sid = station.id
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            winner = await db.get(StationWorkflow, sid)
            if not winner:
                raise
            if winner.publication["digest"] != publication["digest"]:
                raise HTTPException(409, "This station already pins a different workflow.")
            return winner.publication
        return publication
