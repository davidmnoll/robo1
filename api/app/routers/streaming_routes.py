"""Subscription-gated streaming integration endpoints (Twitch OAuth, RTMP/RTMPS, Discord webhooks)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.billing import DEFAULT_SUBSCRIPTION_PLAN_ID, SUBSCRIPTION_PLANS
from app.models import Lobby, MediaPipe, StreamDestination, StreamRelaySession, User
from app.streaming import (
    STREAMING_PLATFORMS,
    mask_secret,
    post_discord_go_live,
    validate_destination_input,
)


class StreamDestinationCreateIn(BaseModel):
    platform: str  # twitch | youtube | kick | custom_rtmp | discord_webhook
    label: str = ""
    ingest_url: str = ""
    secret: str = ""  # Stream key or Discord webhook URL


class StreamRelayStartIn(BaseModel):
    lobby_id: int
    bot_namespace: str
    destination_id: int
    title: str = ""
    discord_destination_id: Optional[int] = None


class DiscordAnnounceIn(BaseModel):
    lobby_id: int
    bot_namespace: str
    destination_id: int
    title: str = ""
    twitch_url: str = ""


def create_streaming_router(gw: Any) -> APIRouter:
    router = APIRouter(tags=["streaming"])

    def _dest_to_dict(d: StreamDestination) -> dict[str, Any]:
        spec = STREAMING_PLATFORMS.get(d.platform, {})
        return {
            "id": d.id,
            "platform": d.platform,
            "platform_name": spec.get("name", d.platform),
            "kind": spec.get("kind", "rtmp"),
            "label": d.label or spec.get("name", d.platform),
            "ingest_url": d.ingest_url,
            "secret_hint": d.secret_hint,
            "external_account_id": d.external_account_id,
            "external_username": d.external_username,
            "oauth_connected": bool(d.encrypted_oauth_access_token),
            "created_at": (d.created_at.isoformat() + "Z") if d.created_at else None,
        }

    def _relay_to_dict(r: StreamRelaySession) -> dict[str, Any]:
        live_h = gw.stream_relay_manager.get(r.id)
        return {
            "id": r.id,
            "user_id": r.user_id,
            "lobby_id": r.lobby_id,
            "bot_namespace": r.bot_namespace,
            "destination_id": r.destination_id,
            "platform": r.platform,
            "title": r.title,
            "status": live_h.status if live_h else r.status,
            "relay_mode": live_h.mode if live_h else r.relay_mode,
            "frames_pushed": live_h.frames_pushed if live_h else r.frames_pushed,
            "fps": live_h.fps if live_h else 0.0,
            "error_message": (live_h.error_message if live_h else r.error_message) or "",
            "started_at": (r.started_at.isoformat() + "Z") if r.started_at else None,
            "ended_at": (r.ended_at.isoformat() + "Z") if r.ended_at else None,
        }

    @router.get("/api/streaming/platforms")
    async def get_streaming_platforms_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        has_sub = await gw._has_active_subscription(session, current_user.id)
        return {
            "platforms": list(STREAMING_PLATFORMS.values()),
            "has_active_subscription": has_sub,
            "subscription_plan": SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID],
            "twitch_oauth_configured": gw.twitch_oauth.is_configured,
            "max_concurrent_relays": gw.stream_relay_manager.max_per_user,
        }

    @router.get("/api/streaming/destinations")
    async def list_stream_destinations_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        has_sub = await gw._has_active_subscription(session, current_user.id)
        res = await session.execute(
            select(StreamDestination)
            .where(StreamDestination.user_id == current_user.id)
            .order_by(StreamDestination.id.desc())
        )
        return {
            "has_active_subscription": has_sub,
            "destinations": [_dest_to_dict(d) for d in res.scalars().all()],
        }

    @router.post("/api/streaming/destinations", status_code=201)
    async def create_stream_destination_endpoint(
        payload: StreamDestinationCreateIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        await gw._require_active_subscription(session, current_user.id, "Saving streaming destinations")
        plat = (payload.platform or "").strip().lower()
        try:
            norm_url, norm_secret = validate_destination_input(plat, payload.ingest_url, payload.secret)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        spec = STREAMING_PLATFORMS[plat]
        dest = StreamDestination(
            user_id=current_user.id,
            platform=plat,
            label=(payload.label or "").strip() or spec["name"],
            ingest_url=norm_url,
            encrypted_secret=gw.secret_vault.encrypt(norm_secret),
            secret_hint=mask_secret(norm_secret, plat),
        )
        session.add(dest)
        await session.commit()
        await session.refresh(dest)
        return {"destination": _dest_to_dict(dest)}

    @router.delete("/api/streaming/destinations/{dest_id}")
    async def delete_stream_destination_endpoint(
        dest_id: int,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        dest = await session.get(StreamDestination, dest_id)
        if not dest or dest.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Stream destination not found")
        await session.delete(dest)
        await session.commit()
        return {"deleted": True, "id": dest_id}

    @router.get("/api/streaming/oauth/twitch/start")
    async def start_twitch_oauth_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        await gw._require_active_subscription(session, current_user.id, "Twitch OAuth linking")
        if not gw.twitch_oauth.is_configured:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Twitch OAuth is not configured on this server (set TWITCH_CLIENT_ID, "
                    "TWITCH_CLIENT_SECRET, and TWITCH_REDIRECT_URI). You can still connect Twitch via Stream Key."
                ),
            )
        auth_url, _state = gw.twitch_oauth.build_authorize_url(current_user.id)
        return {"authorize_url": auth_url, "platform": "twitch"}

    @router.get("/api/streaming/oauth/twitch/callback")
    async def twitch_oauth_callback_endpoint(
        code: str = "",
        state: str = "",
        error: str = "",
        session: AsyncSession = Depends(gw.get_session),
    ) -> RedirectResponse:
        base_url = gw.settings.stripe_public_base_url.rstrip("/")
        if error or not code or not state:
            return RedirectResponse(f"{base_url}/?twitch=error#home", status_code=302)
        try:
            user_id = gw.twitch_oauth.verify_signed_state(state)
        except ValueError:
            return RedirectResponse(f"{base_url}/?twitch=invalid_state#home", status_code=302)

        if not await gw._has_active_subscription(session, user_id):
            return RedirectResponse(f"{base_url}/?twitch=subscription_required#home", status_code=302)

        try:
            tok_data = await gw.twitch_oauth.exchange_code(code)
            access_token = str(tok_data.get("access_token") or "")
            refresh_token = str(tok_data.get("refresh_token") or "")
            if not access_token:
                raise RuntimeError("Missing access_token from Twitch")
            profile = await gw.twitch_oauth.fetch_broadcaster_and_stream_key(access_token)
        except Exception as exc:
            gw.logger.warning("Twitch OAuth callback failed for user %s: %s", user_id, exc)
            return RedirectResponse(f"{base_url}/?twitch=error#home", status_code=302)

        res = await session.execute(
            select(StreamDestination)
            .where(StreamDestination.user_id == user_id)
            .where(StreamDestination.platform == "twitch")
            .where(StreamDestination.external_account_id == profile["broadcaster_id"])
            .limit(1)
        )
        dest = res.scalar_one_or_none()
        if dest is None:
            dest = StreamDestination(
                user_id=user_id,
                platform="twitch",
                label=f"Twitch (@{profile['display_name']})",
                ingest_url=STREAMING_PLATFORMS["twitch"]["default_ingest_url"],
                external_account_id=profile["broadcaster_id"],
                external_username=profile["login"],
            )
            session.add(dest)
        dest.external_username = profile["login"]
        dest.encrypted_secret = gw.secret_vault.encrypt(profile["stream_key"])
        dest.secret_hint = mask_secret(profile["stream_key"], "twitch")
        dest.encrypted_oauth_access_token = gw.secret_vault.encrypt(access_token)
        dest.encrypted_oauth_refresh_token = gw.secret_vault.encrypt(refresh_token) if refresh_token else None
        dest.updated_at = datetime.utcnow()
        await session.commit()
        return RedirectResponse(f"{base_url}/?twitch=connected#home", status_code=302)

    @router.post("/api/streaming/relays/start", status_code=201)
    async def start_stream_relay_endpoint(
        payload: StreamRelayStartIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        await gw._require_active_subscription(session, current_user.id, "Bot viewpoint broadcasting")

        lobby: Optional[Lobby] = None
        bot_name: Optional[str] = None
        if payload.bot_namespace.startswith("pipe:"):
            try:
                pid = int(payload.bot_namespace.split(":", 1)[1])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid pipe namespace") from exc
            mp = await session.get(MediaPipe, pid)
            if not mp or mp.creator_user_id != current_user.id:
                raise HTTPException(status_code=404, detail="Media pipe not found")
            if mp.status != "active":
                raise HTTPException(status_code=400, detail=f"Media pipe is not active (status: {mp.status})")
            bot_name = mp.name or f"Composite Pipe #{mp.id}"
        else:
            stmt = (
                select(Lobby)
                .options(selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
                .where(Lobby.id == payload.lobby_id)
            )
            lobby = (await session.execute(stmt)).scalar_one_or_none()
            if not lobby or lobby.is_deleted:
                raise HTTPException(status_code=404, detail="Lobby not found")
            if not lobby.is_public and lobby.owner_id != current_user.id:
                raise HTTPException(status_code=403, detail="Lobby is private")

            for b in (lobby.bots or []):
                if not b.is_deleted and b.ros_namespace == payload.bot_namespace:
                    bot_name = b.name
                    break
            if bot_name is None:
                for vp in (lobby.virtual_players or []):
                    if vp.namespace == payload.bot_namespace:
                        bot_name = vp.name
                        break
            if bot_name is None:
                raise HTTPException(status_code=404, detail=f"Bot '{payload.bot_namespace}' not found in lobby {payload.lobby_id}")

        dest = await session.get(StreamDestination, payload.destination_id)
        if not dest or dest.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Stream destination not found")
        spec = STREAMING_PLATFORMS.get(dest.platform, {})
        if spec.get("kind") != "rtmp":
            raise HTTPException(status_code=400, detail="Selected destination is not an RTMP/RTMPS video destination")

        stream_key = gw.secret_vault.decrypt(dest.encrypted_secret)
        ingest_url = dest.ingest_url or spec.get("default_ingest_url", "")
        lobby_label = lobby.name if lobby is not None else "Composite Pipe"
        title = (payload.title or "").strip() or f"{bot_name} Live in {lobby_label}"

        video_track = None
        try:
            if lobby is not None and lobby.is_virtual:
                await gw.ensure_virtual_source(payload.bot_namespace)
            incoming = gw.robot_incoming_tracks.get(payload.bot_namespace)
            if incoming is not None:
                video_track = gw.media_relay.subscribe(incoming)
        except Exception as exc:
            gw.logger.debug("Could not tap live video track for %s (falling back to relay): %s", payload.bot_namespace, exc)

        if dest.platform == "twitch" and dest.encrypted_oauth_access_token and dest.external_account_id:
            try:
                tok = gw.secret_vault.decrypt(dest.encrypted_oauth_access_token)
                await gw.twitch_oauth.update_channel_title(tok, dest.external_account_id, title)
            except Exception:
                pass

        rec = StreamRelaySession(
            user_id=current_user.id,
            lobby_id=payload.lobby_id,
            bot_namespace=payload.bot_namespace,
            destination_id=dest.id,
            platform=dest.platform,
            title=title,
            status="live",
            relay_mode="simulated",
        )
        session.add(rec)
        await session.commit()
        await session.refresh(rec)

        async def _persist_ended(handle: Any) -> None:
            async with gw.AsyncSessionLocal() as db:
                row = await db.get(StreamRelaySession, handle.relay_id)
                if row:
                    row.status = handle.status
                    row.frames_pushed = int(handle.frames_pushed)
                    row.error_message = handle.error_message or None
                    row.ended_at = datetime.utcnow()
                    await db.commit()

        try:
            handle = await gw.stream_relay_manager.start_relay(
                relay_id=rec.id,
                user_id=current_user.id,
                lobby_id=payload.lobby_id,
                bot_namespace=payload.bot_namespace,
                destination_id=dest.id,
                platform=dest.platform,
                ingest_url=ingest_url,
                stream_key=stream_key,
                title=title,
                video_track=video_track,
                on_ended=_persist_ended,
            )
        except RuntimeError as exc:
            rec.status = "error"
            rec.error_message = str(exc)
            rec.ended_at = datetime.utcnow()
            await session.commit()
            raise HTTPException(status_code=429, detail=str(exc)) from exc

        rec.relay_mode = handle.mode
        await session.commit()
        await session.refresh(rec)

        discord_result = None
        if payload.discord_destination_id:
            d_dest = await session.get(StreamDestination, payload.discord_destination_id)
            if d_dest and d_dest.user_id == current_user.id and d_dest.platform == "discord_webhook":
                base_url = gw.settings.stripe_public_base_url.rstrip("/")
                wh_url = gw.secret_vault.decrypt(d_dest.encrypted_secret)
                twitch_url = f"https://twitch.tv/{dest.external_username}" if (dest.platform == "twitch" and dest.external_username) else ""
                try:
                    discord_result = await post_discord_go_live(
                        wh_url,
                        lobby_name=lobby_label,
                        bot_name=bot_name,
                        bot_namespace=payload.bot_namespace,
                        watch_url=f"{base_url}/#watch/{payload.lobby_id}/{urllib.parse.quote(payload.bot_namespace)}",
                        reserve_url=f"{base_url}/#reserve/{payload.lobby_id}/{urllib.parse.quote(payload.bot_namespace)}",
                        title=title,
                        broadcaster_email=current_user.email,
                        twitch_url=twitch_url,
                        dry_run=gw.settings.stream_relay_dry_run,
                    )
                except Exception as exc:
                    discord_result = {"delivered": False, "error": str(exc)}

        return {
            "relay": _relay_to_dict(rec),
            "destination": _dest_to_dict(dest),
            "discord_announcement": discord_result,
        }

    @router.post("/api/streaming/relays/{relay_id}/stop")
    async def stop_stream_relay_endpoint(
        relay_id: int,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        rec = await session.get(StreamRelaySession, relay_id)
        if not rec or rec.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Stream relay not found")
        handle = await gw.stream_relay_manager.stop_relay(relay_id)
        rec.status = "stopped"
        if handle is not None:
            rec.frames_pushed = int(handle.frames_pushed)
        rec.ended_at = datetime.utcnow()
        await session.commit()
        await session.refresh(rec)
        return {"relay": _relay_to_dict(rec)}

    @router.get("/api/streaming/relays")
    async def list_stream_relays_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        res = await session.execute(
            select(StreamRelaySession)
            .where(StreamRelaySession.user_id == current_user.id)
            .order_by(StreamRelaySession.id.desc())
            .limit(20)
        )
        return {"relays": [_relay_to_dict(r) for r in res.scalars().all()]}

    @router.post("/api/streaming/discord/announce")
    async def announce_discord_viewpoint_endpoint(
        payload: DiscordAnnounceIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        await gw._require_active_subscription(session, current_user.id, "Discord Go-Live announcements")
        dest = await session.get(StreamDestination, payload.destination_id)
        if not dest or dest.user_id != current_user.id or dest.platform != "discord_webhook":
            raise HTTPException(status_code=404, detail="Discord webhook destination not found")
        stmt = (
            select(Lobby)
            .options(selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
            .where(Lobby.id == payload.lobby_id)
        )
        lobby = (await session.execute(stmt)).scalar_one_or_none()
        if not lobby or lobby.is_deleted:
            raise HTTPException(status_code=404, detail="Lobby not found")
        if not lobby.is_public and lobby.owner_id != current_user.id:
            raise HTTPException(status_code=403, detail="Lobby is private")

        bot_name = payload.bot_namespace
        for b in (lobby.bots or []):
            if not b.is_deleted and b.ros_namespace == payload.bot_namespace:
                bot_name = b.name
                break
        for vp in (lobby.virtual_players or []):
            if vp.namespace == payload.bot_namespace:
                bot_name = vp.name
                break

        wh_url = gw.secret_vault.decrypt(dest.encrypted_secret)
        base_url = gw.settings.stripe_public_base_url.rstrip("/")
        try:
            res = await post_discord_go_live(
                wh_url,
                lobby_name=lobby.name,
                bot_name=bot_name,
                bot_namespace=payload.bot_namespace,
                watch_url=f"{base_url}/#watch/{lobby.id}/{urllib.parse.quote(payload.bot_namespace)}",
                reserve_url=f"{base_url}/#reserve/{lobby.id}/{urllib.parse.quote(payload.bot_namespace)}",
                title=(payload.title or "").strip(),
                broadcaster_email=current_user.email,
                twitch_url=(payload.twitch_url or "").strip(),
                dry_run=gw.settings.stream_relay_dry_run,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Discord webhook delivery failed: {exc}") from exc
        return {"announcement": res, "destination": _dest_to_dict(dest)}

    return router
