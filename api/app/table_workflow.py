"""Immutable station publication of the first supported desktop workflow bundle."""
import hashlib
import json
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel
from typing import Literal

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


async def publish(db, station, rooms):
    async with rooms.registration:
        row = await db.get(StationWorkflow, station.id)
        if row:
            return row.publication
        if station.game_style != "remote" or station.id in rooms.hosts or any(p.lid == station.id for p in rooms.peers.values()):
            raise HTTPException(409, "Stop hosting this remote station before publishing.")
        plan = await db.get(StationSeatPlan, station.id)
        if not plan or sum(bool(g.get("distinct_session")) for g in plan.groups) != 2:
            raise HTTPException(409, "Configure two distinct-session seats before publishing.")
        db.add(StationWorkflow(station_id=station.id, publication=PUBLICATION))
        await db.commit()
        return PUBLICATION
