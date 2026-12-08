"""OAuth authorization-code login scoped to one website station and car visit."""
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jose import jwt, JWTError
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app.models import CarNavigation, Lobby, StationAuthorization, StationOptions, StationVisit
from app.routers.car_routes import admit, occupants, serialize
from app.station_options import role_state

NO_CACHE={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class ConsentRequest(BaseModel):
    ticket:str=Field(max_length=12000)


class Consent(ConsentRequest):
    approve:bool


async def registration(db,sid,callback):
    options=await db.get(StationOptions,sid)
    station=await db.get(Lobby,sid)
    if not station or station.is_deleted or station.game_style!="website" or not options or not options.website or not callback or options.website["callback"]!=callback:
        raise HTTPException(400,"Unknown website client or callback.")
    return station


async def context(db,sid,uid,old_visit=None):
    driver,ids=await occupants(db,uid)
    visit=await db.get(StationVisit,driver)
    nav=await db.get(CarNavigation,driver)
    if not visit or not nav or nav.station_id!=sid or visit.station_id!=sid or (old_visit and old_visit!=visit.visit_id):
        raise HTTPException(403,"Join this station with your car first.")
    await admit(db,uid,await db.get(Lobby,sid))
    roles=await role_state(db,driver,ids,sid)
    if not roles["ready"]: raise HTTPException(409,"Fill the required station roles first.")
    return visit,next((role for role,member in roles["claims"].items() if member==uid),None)


def station_sso_router(gw):
    router=APIRouter(prefix="/api/station-sso")

    def ticket_data(ticket):
        try:
            return jwt.decode(ticket,gw.settings.secret_key,algorithms=["HS256"],audience="station-consent")
        except JWTError:
            raise HTTPException(400,"The sign-in request has expired.")

    @router.get("/authorize")
    async def authorize(client_id:str,redirect_uri:str,response_type:str,state:str,code_challenge:str,
                        code_challenge_method:str,scope:str="profile",db=Depends(gw.get_session)):
        if (not re.fullmatch(r"station-[1-9][0-9]{0,8}",client_id) or response_type!="code" or
                code_challenge_method!="S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43}",code_challenge)
                or not 1<=len(state)<=512 or scope!="profile"):
            raise HTTPException(400,"Invalid authorization request.")
        sid=int(client_id[8:])
        await registration(db,sid,redirect_uri)
        ticket=jwt.encode({"aud":"station-consent","sid":sid,"callback":redirect_uri,"state":state,
                           "challenge":code_challenge,"exp":datetime.now(timezone.utc)+timedelta(minutes=5)},
                          gw.settings.secret_key,algorithm="HS256")
        dashboard=gw.settings.station_login_page or gw.settings.stripe_public_base_url
        return RedirectResponse(dashboard+("&" if "?" in dashboard else "?")+urlencode({"station_signin":ticket}),303,headers=NO_CACHE)

    @router.post("/request")
    async def inspect_request(body:ConsentRequest,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        data=ticket_data(body.ticket)
        await registration(db,data["sid"],data["callback"])
        callback=urlsplit(data["callback"])
        return JSONResponse({"origin":f"{callback.scheme}://{callback.netloc}"},headers=NO_CACHE)

    @router.post("/consent")
    async def consent(body:Consent,user=Depends(gw.get_current_user),db=Depends(gw.get_session)):
        data=ticket_data(body.ticket)
        sid=data["sid"];callback=data["callback"]
        await registration(db,sid,callback)
        query={"state":data["state"]}
        if body.approve:
            await serialize(db)
            visit,_=await context(db,sid,user.id)
            code=secrets.token_urlsafe(32)
            now=datetime.utcnow()
            await db.execute(delete(StationAuthorization).where(StationAuthorization.expires<now))
            db.add(StationAuthorization(request_id=secrets.token_hex(16),station_id=sid,callback=callback,
                state=data["state"],challenge=data["challenge"],user_id=user.id,visit_id=visit.visit_id,
                code_hash=digest(code),expires=now+timedelta(seconds=60)))
            await db.commit()
            query["code"]=code
        else: query["error"]="access_denied"
        return JSONResponse({"redirect":callback+"?"+urlencode(query)},headers=NO_CACHE)

    @router.post("/token")
    async def token(request:Request,db=Depends(gw.get_session)):
        if request.headers.get("content-type","").split(";")[0]!="application/x-www-form-urlencoded":
            raise HTTPException(415,"Use a form-encoded token request.")
        raw=bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw)>8192: raise HTTPException(413,"Request too large.")
        try:
            fields=parse_qs(raw.decode("ascii"),strict_parsing=True,max_num_fields=8)
            if any(len(v)!=1 for v in fields.values()): raise ValueError()
            form={k:v[0] for k,v in fields.items()}
        except ValueError: raise HTTPException(400,"Invalid token request.")
        await serialize(db)
        row=await db.scalar(select(StationAuthorization).where(StationAuthorization.code_hash==digest(form.get("code",""))))
        verifier=form.get("code_verifier","")
        invalid=JSONResponse({"error":"invalid_grant"},400,headers=NO_CACHE)
        if not row or row.expires<=datetime.utcnow() or form.get("grant_type")!="authorization_code" or form.get("client_id")!=f"station-{row.station_id}" or form.get("redirect_uri")!=row.callback or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}",verifier):
            return invalid
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if not secrets.compare_digest(row.challenge,challenge): return invalid
        await registration(db,row.station_id,row.callback)
        await context(db,row.station_id,row.user_id,row.visit_id)
        access=secrets.token_urlsafe(40)
        row.code_hash=None;row.token_hash=digest(access);row.expires=datetime.utcnow()+timedelta(minutes=10)
        await db.commit()
        return JSONResponse({"access_token":access,"token_type":"Bearer","scope":"profile","expires_in":600},headers=NO_CACHE)

    @router.get("/profile")
    async def profile(authorization:str=Header(default=""),db=Depends(gw.get_session)):
        kind,_,token=authorization.partition(" ")
        row=await db.scalar(select(StationAuthorization).where(StationAuthorization.token_hash==digest(token)))
        if kind.lower()!="bearer" or not row or row.expires<=datetime.utcnow(): raise HTTPException(401,"Invalid game access token.")
        await registration(db,row.station_id,row.callback)
        visit,role=await context(db,row.station_id,row.user_id,row.visit_id)
        sub=hmac.new(gw.settings.secret_key.encode(),f"website:{row.station_id}:{row.callback}:{row.user_id}".encode(),hashlib.sha256).hexdigest()
        return JSONResponse({"sub":sub,"station":row.station_id,"car":visit.visit_id,"role":role},headers=NO_CACHE)
    return router
