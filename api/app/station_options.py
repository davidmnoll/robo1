"""Station launch configuration and roles claimed by riders during one visit."""
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import delete

from app.models import StationOptions, StationVisit, StationAuthorization


def web_url(value):
    if not value or len(value)>2048 or any(ord(c)<33 or ord(c)==127 or c=="\\" for c in value):
        raise ValueError("Enter a valid HTTPS address.")
    address=urlsplit(value)
    if (address.scheme!="https" and not (address.scheme=="http" and address.hostname in ("localhost","127.0.0.1","::1"))) or not address.hostname or address.username is not None or address.password is not None:
        raise ValueError("Use HTTPS, or HTTP on localhost.")
    if any(c in address.netloc for c in "{}%"): raise ValueError("Use a literal website hostname.")
    _ = address.port
    return value


class Website(BaseModel):
    url: str
    embed: bool = False
    callback: str = ""

    @field_validator("url")
    @classmethod
    def check_url(cls,v):
        return web_url(v)

    @field_validator("callback")
    @classmethod
    def check_callback(cls,v,info):
        if v:
            callback=urlsplit(web_url(v))
            site=urlsplit(info.data.get("url",""))
            if (callback.scheme,callback.netloc)!=(site.scheme,site.netloc) or callback.fragment or callback.query:
                raise ValueError("Use an exact callback on the website’s origin, without a query or fragment.")
        return v


async def save_website(db, station, website):
    row=await db.get(StationOptions,station.id)
    data=website.model_dump() if website and station.game_style=="website" else None
    if station.game_style=="website" and not data and not (row and row.website):
        raise HTTPException(422,"Enter the website URL.")
    if not row and data:
        db.add(StationOptions(station_id=station.id,website=data))
    elif row and (data or station.game_style!="website") and row.website!=data:
        row.website=data
        await db.execute(delete(StationAuthorization).where(StationAuthorization.station_id==station.id))


def new_visit(driver,station):
    return StationVisit(driver_id=driver,station_id=station,visit_id=secrets.token_urlsafe(24),claims={})


async def role_state(db, driver, ids, sid):
    options=await db.get(StationOptions,sid)
    roles=options.roles if options else []
    visit=await db.get(StationVisit,driver)
    claims={role:uid for role,uid in (visit.claims if visit and visit.station_id==sid else {}).items()
            if role in roles and uid in ids}
    return {"roles":roles,"claims":claims,"ready":len(claims)==len(roles)}
