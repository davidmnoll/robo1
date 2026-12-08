"""Composable Cross-Lobby Media Pipes, Negotiable Offer Protocol, and Lobby-Private Visual Patchbay Router."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.billing import evaluate_rate_card
from app.capabilities import STREAM_NODE_MANIFESTS, extract_bot_manifest_ports
from app.media_graph import (
    VALID_PIPE_LAYOUTS,
    build_default_lobby_graph,
    validate_and_resolve_lobby_graph,
)
from app.models import (
    BillingSession,
    Lobby,
    LobbyBillingConfig,
    LobbyMediaGraph,
    MediaPipe,
    PipeInputOffer,
    StreamRelaySession,
    User,
    WalletTransaction,
)


class PipeInputSpecIn(BaseModel):
    source_lobby_id: int
    source_bot_namespace: str
    offered_rate_cents_per_min: int = Field(0, ge=0, le=1000000)


class MediaPipeCreateIn(BaseModel):
    name: str = ""
    layout: str = "side_by_side"  # passthrough | side_by_side | pip | grid_2x2
    duration_minutes: float = Field(15.0, ge=1.0, le=480.0)
    inputs: list[PipeInputSpecIn] = Field(..., min_length=1, max_length=4)


class PipeStopIn(BaseModel):
    duration_seconds: Optional[float] = Field(None, ge=0.0)


class PipeOfferRejectIn(BaseModel):
    reason: Optional[str] = ""


def pipe_offer_to_dict(o: PipeInputOffer) -> dict[str, Any]:
    return {
        "id": o.id,
        "pipe_id": o.pipe_id,
        "slot_index": o.slot_index,
        "creator_user_id": o.creator_user_id,
        "creator_email": o.creator_email,
        "source_lobby_id": o.source_lobby_id,
        "source_bot_namespace": o.source_bot_namespace,
        "recipient_user_id": o.recipient_user_id,
        "recipient_email": o.recipient_email,
        "source_rate_cents_per_min": o.source_rate_cents_per_min,
        "offered_rate_cents_per_min": o.offered_rate_cents_per_min,
        "duration_minutes": o.duration_minutes,
        "quoted_cents": o.quoted_cents,
        "billed_cents": o.billed_cents,
        "platform_fee_cents": o.platform_fee_cents,
        "recipient_payout_cents": o.recipient_payout_cents,
        "payout_status": o.payout_status,
        "stripe_transfer_id": o.stripe_transfer_id,
        "currency": o.currency,
        "negotiation_mode": o.negotiation_mode,
        "status": o.status,
        "rejection_reason": o.rejection_reason,
        "started_at": (o.started_at.isoformat() + "Z") if o.started_at else None,
        "expires_at": (o.expires_at.isoformat() + "Z") if o.expires_at else None,
        "ended_at": (o.ended_at.isoformat() + "Z") if o.ended_at else None,
        "created_at": (o.created_at.isoformat() + "Z") if o.created_at else None,
    }


def pipe_to_dict(gw: Any, p: MediaPipe, offers: list[PipeInputOffer]) -> dict[str, Any]:
    inst = gw.media_graph.get(p.id)
    out_ns = f"pipe:{p.id}"
    cap_path = f"{out_ns}/video/produce"
    ready = bool(inst is not None and p.status == "active")
    return {
        "id": p.id,
        "output_namespace": out_ns,
        "capability_path": cap_path,
        "creator_user_id": p.creator_user_id,
        "creator_email": p.creator_email,
        "name": p.name or f"Composite Stream #{p.id}",
        "layout": p.layout,
        "duration_minutes": p.duration_minutes,
        "status": p.status,
        "ready": ready,
        "frames_emitted": inst.track.frames_emitted if inst else 0,
        "started_at": (p.started_at.isoformat() + "Z") if p.started_at else None,
        "expires_at": (p.expires_at.isoformat() + "Z") if p.expires_at else None,
        "ended_at": (p.ended_at.isoformat() + "Z") if p.ended_at else None,
        "created_at": (p.created_at.isoformat() + "Z") if p.created_at else None,
        "inputs": [pipe_offer_to_dict(o) for o in sorted(offers, key=lambda x: x.slot_index)],
    }


async def broadcast_pipe_offer_event(
    gw: Any,
    event: str,
    offer: PipeInputOffer,
    pipe_status: str = "",
) -> None:
    payload = {
        "type": "pipe_offer_event",
        "event": event,
        "lobby_id": offer.source_lobby_id,
        "pipe_id": offer.pipe_id,
        "pipe_status": pipe_status,
        "offer": pipe_offer_to_dict(offer),
    }
    async with gw.lobby_status_lock:
        dead = []
        for ws in tuple(gw.lobby_status_subscribers):
            if ws.state.user_id not in (offer.creator_user_id, offer.recipient_user_id):
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            gw.lobby_status_subscribers.discard(ws)


async def _resolve_source_rate_and_recipient(
    session: AsyncSession,
    source_lobby: Lobby,
    source_bot_namespace: str,
) -> tuple[int, str, int, str]:
    cfg_res = await session.execute(
        select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == source_lobby.id)
    )
    cfg = cfg_res.scalar_one_or_none()
    source_rate = 0
    currency = "usd"
    if cfg and cfg.enabled:
        currency = (cfg.currency or "usd").lower()
        q1 = evaluate_rate_card(
            list(cfg.rate_card_json or []),
            bot_namespace=source_bot_namespace,
            duration_seconds=60.0,
            currency=currency,
        )
        source_rate = int(q1.get("total_cents") or 0)

    recipient_id = source_lobby.owner_id
    recipient_email = source_lobby.owner.email if source_lobby.owner else ""

    rel_res = await session.execute(
        select(StreamRelaySession)
        .where(StreamRelaySession.lobby_id == source_lobby.id)
        .where(StreamRelaySession.bot_namespace == source_bot_namespace)
        .where(StreamRelaySession.status == "live")
        .order_by(StreamRelaySession.id.desc())
        .limit(1)
    )
    live_rel = rel_res.scalar_one_or_none()
    if live_rel is not None:
        u = await session.get(User, live_rel.user_id)
        if u is not None:
            recipient_id = u.id
            recipient_email = u.email
    else:
        bs_res = await session.execute(
            select(BillingSession)
            .where(BillingSession.lobby_id == source_lobby.id)
            .where(BillingSession.bot_namespace == source_bot_namespace)
            .where(BillingSession.status == "active")
            .order_by(BillingSession.id.desc())
            .limit(1)
        )
        act_bs = bs_res.scalar_one_or_none()
        if act_bs is not None:
            recipient_id = act_bs.user_id
            recipient_email = act_bs.user_email or recipient_email

    return source_rate, currency, recipient_id, recipient_email


async def sync_pipe_capability_and_media(
    gw: Any,
    session: AsyncSession,
    pipe: MediaPipe,
    offers: Optional[list[PipeInputOffer]] = None,
) -> dict[str, Any]:
    """Reconcile a MediaPipe's CapabilityBroker node and initialize/teardown its CompositeVideoTrack."""
    if offers is None:
        ores = await session.execute(
            select(PipeInputOffer).where(PipeInputOffer.pipe_id == pipe.id).order_by(PipeInputOffer.slot_index.asc())
        )
        offers = list(ores.scalars().all())

    cap_path = f"pipe:{pipe.id}/video/produce"
    req_paths = [
        f"{o.source_bot_namespace}/video/produce" if o.source_bot_namespace.startswith("pipe:") else f"bot:{o.source_bot_namespace}/video/produce"
        for o in offers
    ]
    pending_offers = [o for o in offers if o.status == "pending_offer"]
    rejected_offers = [o for o in offers if o.status in ("rejected", "expired")]
    all_active = bool(offers) and all(o.status == "active" for o in offers)

    if pipe.status in ("stopped", "expired", "rejected") or rejected_offers:
        gw.media_graph.deactivate_pipe(pipe.id, unregister_output_track=lambda ns: gw.robot_incoming_tracks.pop(ns, None))
        await gw.stream_relay_manager.stop_relays_for_bot(f"pipe:{pipe.id}")
        gw.capability_broker.emit_proof(
            cap_path,
            {
                "value": {
                    "pipe_id": pipe.id,
                    "status": pipe.status,
                    "ready": False,
                    "requires": req_paths,
                },
                "tombstone": pipe.status in ("stopped", "expired", "rejected"),
            },
        )
        return pipe_to_dict(gw, pipe, offers)

    if not all_active:
        pipe.status = "pending_offers"
        await session.commit()
        gw.capability_broker.emit_proof(
            cap_path,
            {
                "value": {
                    "pipe_id": pipe.id,
                    "layout": pipe.layout,
                    "status": "pending_offers",
                    "ready": False,
                    "requires": req_paths,
                    "pending_offer_ids": [o.id for o in pending_offers],
                },
                "citation": {
                    "ready": False,
                    "missing": [f"offer:{o.id} (lobby {o.source_lobby_id} inbox)" for o in pending_offers],
                },
            },
        )
        return pipe_to_dict(gw, pipe, offers)

    now = datetime.utcnow()
    if pipe.started_at is None:
        pipe.started_at = now
    exp_candidates = [o.expires_at for o in offers if o.expires_at is not None]
    pipe.expires_at = min(exp_candidates) if exp_candidates else (now + timedelta(minutes=float(pipe.duration_minutes)))
    pipe.status = "active"
    await session.commit()

    lobby_ids = {o.source_lobby_id for o in offers}
    lob_res = await session.execute(select(Lobby).where(Lobby.id.in_(lobby_ids)))
    lob_by_id = {l.id: l for l in lob_res.scalars().all()}

    async def _resolve_input_track(ns: str) -> Any:
        if ns.startswith("pipe:"):
            raw_t = gw.robot_incoming_tracks.get(ns)
            return gw.media_relay.subscribe(raw_t) if raw_t is not None else None
        for o in offers:
            if o.source_bot_namespace == ns:
                slob = lob_by_id.get(o.source_lobby_id)
                if slob and slob.is_virtual:
                    await gw.ensure_virtual_source(ns)
                break
        raw_t = gw.robot_incoming_tracks.get(ns)
        return gw.media_relay.subscribe(raw_t) if raw_t is not None else None

    if gw.media_graph.get(pipe.id) is None:
        await gw.media_graph.activate_pipe(
            pipe_id=pipe.id,
            layout=pipe.layout,
            input_namespaces=[o.source_bot_namespace for o in offers],
            resolve_track=_resolve_input_track,
            register_output_track=lambda ns, trk: gw.robot_incoming_tracks.__setitem__(ns, trk),
        )

    gw.capability_broker.emit_proof(
        cap_path,
        {
            "value": {
                "pipe_id": pipe.id,
                "output_namespace": f"pipe:{pipe.id}",
                "layout": pipe.layout,
                "status": "active",
                "ready": True,
                "requires": req_paths,
            },
            "citation": {"ready": True, "missing": []},
        },
    )
    return pipe_to_dict(gw, pipe, offers)


async def settle_media_pipe(
    gw: Any,
    session: AsyncSession,
    pipe: MediaPipe,
    *,
    final_status: str = "stopped",
    override_duration_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Tear down a MediaPipe, meter actual duration per input, refund unused wallet balance to creator,
    and route net proceeds (minus platform fee) to each input's original streamer."""
    now = datetime.utcnow()
    ores = await session.execute(
        select(PipeInputOffer).where(PipeInputOffer.pipe_id == pipe.id).order_by(PipeInputOffer.slot_index.asc())
    )
    offers = list(ores.scalars().all())

    creator_wallet = await gw._get_or_create_wallet(session, pipe.creator_user_id)
    for o in offers:
        if o.status == "pending_offer":
            if o.quoted_cents > 0:
                creator_wallet.held_cents = max(0, int(creator_wallet.held_cents) - int(o.quoted_cents))
                creator_wallet.updated_at = now
                session.add(WalletTransaction(
                    user_id=pipe.creator_user_id,
                    tx_type="pipe_offer_release",
                    amount_cents=0,
                    balance_after_cents=creator_wallet.balance_cents,
                    currency=o.currency,
                    description=f"Released pipe #{pipe.id} offer hold for {o.source_bot_namespace}",
                    reference_id=f"pipe_release:offer:{o.id}",
                ))
            o.status = "expired" if final_status == "expired" else "rejected"
            o.ended_at = now
            continue

        if o.status != "active":
            continue

        o.status = "completed"
        o.ended_at = now
        if o.negotiation_mode == "self" or o.offered_rate_cents_per_min <= 0:
            o.billed_cents = 0
            o.recipient_payout_cents = 0
            o.payout_status = "none"
            continue

        if override_duration_seconds is not None:
            elapsed = max(0.0, float(override_duration_seconds))
        elif o.started_at is not None:
            elapsed = max(0.0, (now - o.started_at).total_seconds())
        else:
            elapsed = 0.0

        actual_cents = min(
            int(o.quoted_cents),
            max(1, int(round(float(o.offered_rate_cents_per_min) * (elapsed / 60.0)))),
        )
        prev_paid = int(o.billed_cents or o.quoted_cents)
        o.billed_cents = actual_cents
        o.platform_fee_cents = gw.stripe_gateway.compute_platform_fee_cents(actual_cents)
        net_proceeds = max(0, actual_cents - o.platform_fee_cents)
        o.recipient_payout_cents = net_proceeds

        if prev_paid > actual_cents:
            refund_cents = prev_paid - actual_cents
            await gw._credit_wallet(
                session,
                creator_wallet,
                amount_cents=refund_cents,
                tx_type="pipe_refund",
                description=f"Unused prepaid pipe #{pipe.id} refund ({o.source_bot_namespace})",
                reference_id=f"pipe_refund:offer:{o.id}",
            )

        if net_proceeds > 0:
            slob = await session.get(Lobby, o.source_lobby_id)
            cfg_res = await session.execute(
                select(LobbyBillingConfig).where(LobbyBillingConfig.lobby_id == o.source_lobby_id)
            )
            cfg = cfg_res.scalar_one_or_none()
            owner_has_connect = bool(
                slob
                and slob.owner_id == o.recipient_user_id
                and cfg
                and cfg.stripe_account_id
            )
            if owner_has_connect:
                try:
                    tr = await gw.stripe_gateway.create_connect_transfer(
                        destination_account_id=cfg.stripe_account_id,
                        amount_cents=net_proceeds,
                        currency=o.currency,
                        billing_session_id=900000 + o.id,
                        transfer_group=f"pipe_{pipe.id}",
                        metadata={"pipe_id": str(pipe.id), "offer_id": str(o.id), "kind": "cross_lobby_pipe"},
                    )
                    o.stripe_transfer_id = tr.get("transfer_id")
                    o.payout_status = tr.get("status") or "transferred"
                except Exception as exc:
                    gw.logger.warning("Pipe Connect transfer failed for offer %s: %s", o.id, exc)
                    o.payout_status = "failed"
            else:
                recip_wallet = await gw._get_or_create_wallet(session, o.recipient_user_id)
                await gw._credit_wallet(
                    session,
                    recip_wallet,
                    amount_cents=net_proceeds,
                    tx_type="pipe_proceeds",
                    description=f"Cross-lobby pipe #{pipe.id} proceeds for {o.source_bot_namespace}",
                    reference_id=f"pipe_proceeds:offer:{o.id}",
                )
                o.payout_status = "credited_wallet"

    pipe.status = final_status
    pipe.ended_at = now
    await session.commit()
    await session.refresh(pipe)
    return await sync_pipe_capability_and_media(gw, session, pipe, offers)


def _discover_lobby_bot_ports(gw: Any, lobby: Lobby) -> list[dict[str, Any]]:
    bots_meta: list[dict[str, Any]] = []
    for b in (lobby.bots or []):
        if b.is_deleted:
            continue
        ns = b.ros_namespace
        v_ports = sorted({p for (r, p) in gw.robot_named_video_tracks.keys() if r == ns}) or ["video/main"]
        a_ports = sorted({p for (r, p) in gw.robot_named_audio_tracks.keys() if r == ns and p != "audio/main"}) or ["audio/mic_1"]
        m_in, m_out = extract_bot_manifest_ports(gw.capability_broker, ns)
        bots_meta.append({
            "name": b.name,
            "namespace": ns,
            "is_virtual": False,
            "video_ports": v_ports,
            "audio_ports": a_ports,
            "manifest_in_ports": m_in,
            "manifest_out_ports": m_out,
        })
    for vp in (lobby.virtual_players or []):
        if getattr(vp, "is_deleted", False):
            continue
        ns = vp.namespace
        v_ports = sorted({p for (r, p) in gw.robot_named_video_tracks.keys() if r == ns}) or ["video/main"]
        a_ports = sorted({p for (r, p) in gw.robot_named_audio_tracks.keys() if r == ns and p != "audio/main"}) or ["audio/mic_1"]
        m_in, m_out = extract_bot_manifest_ports(gw.capability_broker, ns)
        bots_meta.append({
            "name": vp.name,
            "namespace": ns,
            "is_virtual": True,
            "video_ports": v_ports,
            "audio_ports": a_ports,
            "manifest_in_ports": m_in,
            "manifest_out_ports": m_out,
        })
    return bots_meta


async def _apply_lobby_private_media_graph(
    gw: Any,
    lobby: Lobby,
    resolved_routes: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    gw.lobby_resolved_routes[lobby.id] = resolved_routes
    gw.media_graph.deactivate_lobby_compositors(
        lobby.id,
        unregister_output_track=lambda ns: gw.robot_incoming_tracks.pop(ns, None),
    )
    gw.media_graph.deactivate_lobby_audio_mixers(
        lobby.id,
        unregister_output_track=lambda ns: gw.robot_incoming_audio_tracks.pop(ns, None),
    )

    async def _resolve_local_video_track(bot_ns: str, port_id: str) -> Any:
        if bot_ns.startswith(f"lobby:{lobby.id}:comp:"):
            raw = gw.robot_incoming_tracks.get(bot_ns)
            return gw.media_relay.subscribe(raw) if raw is not None else None
        if lobby.is_virtual:
            await gw.ensure_virtual_source(bot_ns)
        raw = gw.robot_named_video_tracks.get((bot_ns, port_id)) or gw.robot_incoming_tracks.get(bot_ns)
        return gw.media_relay.subscribe(raw) if raw is not None else None

    async def _resolve_local_audio_track(bot_ns: str, port_id: str) -> Any:
        if bot_ns.startswith(f"lobby:{lobby.id}:amix:"):
            raw = gw.robot_incoming_audio_tracks.get(bot_ns)
            return gw.media_relay.subscribe(raw) if raw is not None else None
        raw = gw.robot_named_audio_tracks.get((bot_ns, port_id)) or gw.robot_incoming_audio_tracks.get(bot_ns)
        return gw.media_relay.subscribe(raw) if raw is not None else None

    active_comps: list[dict[str, Any]] = []
    for comp in (resolved_routes.get("compositors") or []):
        if not comp.get("inputs"):
            continue
        inst = await gw.media_graph.activate_local_compositor(
            lobby_id=lobby.id,
            node_id=comp["node_id"],
            layout=comp["layout"],
            input_specs=list(comp["inputs"]),
            resolve_track=_resolve_local_video_track,
            register_output_track=lambda ns, trk: gw.robot_incoming_tracks.__setitem__(ns, trk),
        )
        active_comps.append({
            "node_id": comp["node_id"],
            "output_namespace": inst.output_namespace,
            "layout": inst.layout,
            "frames_emitted": inst.track.frames_emitted,
        })

    active_mixers: list[dict[str, Any]] = []
    for amix in (resolved_routes.get("audio_mixers") or []):
        if not amix.get("inputs"):
            continue
        inst = await gw.media_graph.activate_local_audio_mixer(
            lobby_id=lobby.id,
            node_id=amix["node_id"],
            mode=amix.get("mode") or "mix",
            selected_input=amix.get("selected_input"),
            input_specs=list(amix["inputs"]),
            resolve_track=_resolve_local_audio_track,
            register_output_track=lambda ns, trk: gw.robot_incoming_audio_tracks.__setitem__(ns, trk),
        )
        active_mixers.append({
            "node_id": amix["node_id"],
            "output_namespace": inst.output_namespace,
            "mode": inst.mode,
            "inputs": list(inst.input_namespaces),
            "frames_emitted": inst.track.frames_emitted,
        })
    return active_comps, active_mixers


def create_media_pipes_router(gw: Any) -> APIRouter:
    router = APIRouter(tags=["media-pipes"])

    @router.post("/api/pipes", status_code=201)
    async def create_media_pipe_endpoint(
        payload: MediaPipeCreateIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        await gw._require_active_subscription(session, current_user.id, "Composable stream pipes")
        layout = (payload.layout or "side_by_side").strip().lower()
        if layout not in VALID_PIPE_LAYOUTS:
            raise HTTPException(status_code=400, detail=f"Invalid layout '{layout}'. Valid: {', '.join(VALID_PIPE_LAYOUTS)}")

        prepared: list[dict[str, Any]] = []
        total_needed_cents = 0
        for idx, inp in enumerate(payload.inputs):
            stmt = (
                select(Lobby)
                .options(selectinload(Lobby.owner), selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
                .where(Lobby.id == inp.source_lobby_id)
            )
            slob = (await session.execute(stmt)).scalar_one_or_none()
            if not slob or slob.is_deleted:
                raise HTTPException(status_code=404, detail=f"Source lobby {inp.source_lobby_id} not found")
            if not slob.is_public and slob.owner_id != current_user.id:
                raise HTTPException(status_code=403, detail=f"Source lobby {inp.source_lobby_id} is private")

            bot_exists = any(
                (not b.is_deleted and b.ros_namespace == inp.source_bot_namespace)
                for b in (slob.bots or [])
            ) or any(vp.namespace == inp.source_bot_namespace for vp in (slob.virtual_players or []))
            if not bot_exists:
                raise HTTPException(
                    status_code=404,
                    detail=f"Bot '{inp.source_bot_namespace}' not found in lobby {inp.source_lobby_id}",
                )

            src_rate, currency, recip_id, recip_email = await _resolve_source_rate_and_recipient(
                session, slob, inp.source_bot_namespace
            )
            is_self = (slob.owner_id == current_user.id and recip_id == current_user.id)
            if is_self:
                neg_mode = "self"
                quoted = 0
                offered = 0
            else:
                offered = int(inp.offered_rate_cents_per_min)
                if offered <= 0:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Cross-lobby piping for '{inp.source_bot_namespace}' is metered and cannot be free. "
                            f"Submit an offered_rate_cents_per_min >= 1 (source rate: {src_rate} cents/min)."
                        ),
                    )
                quoted = max(1, int(round(offered * float(payload.duration_minutes))))
                total_needed_cents += quoted
                if src_rate > 0 and offered >= src_rate:
                    neg_mode = "auto_accepted"
                else:
                    neg_mode = "inbox_pending"

            prepared.append({
                "slot_index": idx,
                "source_lobby": slob,
                "source_bot_namespace": inp.source_bot_namespace,
                "recipient_user_id": recip_id,
                "recipient_email": recip_email,
                "source_rate": src_rate,
                "offered_rate": offered,
                "quoted_cents": quoted,
                "currency": currency,
                "negotiation_mode": neg_mode,
            })

        wallet = await gw._get_or_create_wallet(session, current_user.id)
        avail = int(wallet.balance_cents) - int(wallet.held_cents)
        if total_needed_cents > avail:
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "insufficient_wallet_balance",
                    "message": "Insufficient wallet balance to cover cross-lobby pipe offers.",
                    "required_cents": total_needed_cents,
                    "available_cents": avail,
                },
            )

        now = datetime.utcnow()
        pipe = MediaPipe(
            creator_user_id=current_user.id,
            creator_email=current_user.email,
            name=(payload.name or "").strip() or f"Composed {layout}",
            layout=layout,
            duration_minutes=float(payload.duration_minutes),
            status="pending_offers",
        )
        session.add(pipe)
        await session.flush()

        created_offers: list[PipeInputOffer] = []
        inbox_events: list[PipeInputOffer] = []
        for item in prepared:
            neg = item["negotiation_mode"]
            is_active = neg in ("self", "auto_accepted")
            offer = PipeInputOffer(
                pipe_id=pipe.id,
                slot_index=item["slot_index"],
                creator_user_id=current_user.id,
                creator_email=current_user.email,
                source_lobby_id=item["source_lobby"].id,
                source_bot_namespace=item["source_bot_namespace"],
                recipient_user_id=item["recipient_user_id"],
                recipient_email=item["recipient_email"],
                source_rate_cents_per_min=item["source_rate"],
                offered_rate_cents_per_min=item["offered_rate"],
                duration_minutes=float(payload.duration_minutes),
                quoted_cents=item["quoted_cents"],
                billed_cents=item["quoted_cents"] if neg == "auto_accepted" else 0,
                currency=item["currency"],
                negotiation_mode=neg,
                status="active" if is_active else "pending_offer",
                started_at=now if is_active else None,
                expires_at=(now + timedelta(minutes=float(payload.duration_minutes))) if is_active else None,
            )
            session.add(offer)
            await session.flush()
            created_offers.append(offer)

            if neg == "auto_accepted" and item["quoted_cents"] > 0:
                wallet.balance_cents = int(wallet.balance_cents) - item["quoted_cents"]
                wallet.updated_at = now
                session.add(WalletTransaction(
                    user_id=current_user.id,
                    tx_type="pipe_charge",
                    amount_cents=-item["quoted_cents"],
                    balance_after_cents=wallet.balance_cents,
                    currency=item["currency"],
                    description=f"Auto-accepted pipe #{pipe.id} input {item['source_bot_namespace']} ({item['offered_rate']}¢/min)",
                    reference_id=f"pipe_charge:offer:{offer.id}",
                ))
            elif neg == "inbox_pending" and item["quoted_cents"] > 0:
                wallet.held_cents = int(wallet.held_cents) + item["quoted_cents"]
                wallet.updated_at = now
                session.add(WalletTransaction(
                    user_id=current_user.id,
                    tx_type="pipe_offer_hold",
                    amount_cents=0,
                    balance_after_cents=wallet.balance_cents,
                    currency=item["currency"],
                    description=f"Held offer for pipe #{pipe.id} input {item['source_bot_namespace']} (pending lobby inbox)",
                    reference_id=f"pipe_hold:offer:{offer.id}",
                ))
                inbox_events.append(offer)

        await session.commit()
        pipe_dict = await sync_pipe_capability_and_media(gw, session, pipe, created_offers)
        for o in inbox_events:
            await broadcast_pipe_offer_event(gw, "new_offer", o, pipe_dict["status"])
        await session.refresh(wallet)
        return {"pipe": pipe_dict, "wallet": gw._wallet_to_dict(wallet)}

    @router.get("/api/pipes")
    async def list_media_pipes_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        pres = await session.execute(
            select(MediaPipe)
            .where(MediaPipe.creator_user_id == current_user.id)
            .order_by(MediaPipe.id.desc())
            .limit(25)
        )
        pipes = list(pres.scalars().all())
        pipe_ids = [p.id for p in pipes]
        offers_by_pipe: Dict[int, list[PipeInputOffer]] = defaultdict(list)
        if pipe_ids:
            ores = await session.execute(select(PipeInputOffer).where(PipeInputOffer.pipe_id.in_(pipe_ids)))
            for o in ores.scalars().all():
                offers_by_pipe[o.pipe_id].append(o)
        return {"pipes": [pipe_to_dict(gw, p, offers_by_pipe[p.id]) for p in pipes]}

    @router.post("/api/pipes/{pipe_id}/stop")
    async def stop_media_pipe_endpoint(
        pipe_id: int,
        payload: Optional[PipeStopIn] = None,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        pipe = await session.get(MediaPipe, pipe_id)
        if not pipe or pipe.creator_user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Media pipe not found")
        if pipe.status in ("stopped", "expired", "rejected"):
            ores = await session.execute(select(PipeInputOffer).where(PipeInputOffer.pipe_id == pipe.id))
            return {"pipe": pipe_to_dict(gw, pipe, list(ores.scalars().all()))}
        pipe_dict = await settle_media_pipe(
            gw,
            session,
            pipe,
            final_status="stopped",
            # Metered server-side: the creator is the payer and must not set their own duration.
            override_duration_seconds=None,
        )
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        return {"pipe": pipe_dict, "wallet": gw._wallet_to_dict(wallet)}

    @router.get("/api/lobbies/{lobby_id}/pipe-offers")
    async def list_lobby_pipe_offers_endpoint(
        lobby_id: int,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        lobby = await session.get(Lobby, lobby_id)
        if not lobby or lobby.is_deleted:
            raise HTTPException(status_code=404, detail="Lobby not found")
        if lobby.owner_id == current_user.id:
            stmt = select(PipeInputOffer).where(PipeInputOffer.source_lobby_id == lobby_id)
        else:
            stmt = (
                select(PipeInputOffer)
                .where(PipeInputOffer.source_lobby_id == lobby_id)
                .where(PipeInputOffer.recipient_user_id == current_user.id)
            )
        ores = await session.execute(stmt.order_by(PipeInputOffer.id.desc()).limit(50))
        rows = list(ores.scalars().all())
        return {
            "pending_offers": [pipe_offer_to_dict(o) for o in rows if o.status == "pending_offer"],
            "offers": [pipe_offer_to_dict(o) for o in rows],
        }

    @router.post("/api/pipes/offers/{offer_id}/accept")
    async def accept_pipe_offer_endpoint(
        offer_id: int,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        offer = await session.get(PipeInputOffer, offer_id)
        if not offer:
            raise HTTPException(status_code=404, detail="Pipe offer not found")
        slob = await session.get(Lobby, offer.source_lobby_id)
        if not slob or (slob.owner_id != current_user.id and offer.recipient_user_id != current_user.id):
            raise HTTPException(status_code=403, detail="Only the source lobby owner or original streamer can accept this offer")
        if offer.status != "pending_offer":
            raise HTTPException(status_code=400, detail=f"Offer cannot be accepted in status '{offer.status}'")

        now = datetime.utcnow()
        creator_wallet = await gw._get_or_create_wallet(session, offer.creator_user_id)
        creator_wallet.held_cents = max(0, int(creator_wallet.held_cents) - int(offer.quoted_cents))
        creator_wallet.balance_cents = max(0, int(creator_wallet.balance_cents) - int(offer.quoted_cents))
        creator_wallet.updated_at = now
        session.add(WalletTransaction(
            user_id=offer.creator_user_id,
            tx_type="pipe_capture",
            amount_cents=-int(offer.quoted_cents),
            balance_after_cents=creator_wallet.balance_cents,
            currency=offer.currency,
            description=f"Accepted pipe #{offer.pipe_id} offer for {offer.source_bot_namespace} ({offer.offered_rate_cents_per_min}¢/min)",
            reference_id=f"pipe_capture:offer:{offer.id}",
        ))
        offer.status = "active"
        offer.billed_cents = int(offer.quoted_cents)
        offer.started_at = now
        offer.expires_at = now + timedelta(minutes=float(offer.duration_minutes))
        await session.commit()
        await session.refresh(offer)

        pipe = await session.get(MediaPipe, offer.pipe_id)
        assert pipe is not None
        pipe_dict = await sync_pipe_capability_and_media(gw, session, pipe)
        await broadcast_pipe_offer_event(gw, "offer_accepted", offer, pipe_dict["status"])
        return {"offer": pipe_offer_to_dict(offer), "pipe": pipe_dict}

    @router.post("/api/pipes/offers/{offer_id}/reject")
    async def reject_pipe_offer_endpoint(
        offer_id: int,
        payload: Optional[PipeOfferRejectIn] = None,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        offer = await session.get(PipeInputOffer, offer_id)
        if not offer:
            raise HTTPException(status_code=404, detail="Pipe offer not found")
        slob = await session.get(Lobby, offer.source_lobby_id)
        if not slob or (slob.owner_id != current_user.id and offer.recipient_user_id != current_user.id):
            raise HTTPException(status_code=403, detail="Only the source lobby owner or original streamer can reject this offer")
        if offer.status != "pending_offer":
            raise HTTPException(status_code=400, detail=f"Offer cannot be rejected in status '{offer.status}'")

        now = datetime.utcnow()
        creator_wallet = await gw._get_or_create_wallet(session, offer.creator_user_id)
        creator_wallet.held_cents = max(0, int(creator_wallet.held_cents) - int(offer.quoted_cents))
        creator_wallet.updated_at = now
        session.add(WalletTransaction(
            user_id=offer.creator_user_id,
            tx_type="pipe_offer_release",
            amount_cents=0,
            balance_after_cents=creator_wallet.balance_cents,
            currency=offer.currency,
            description=f"Released rejected pipe #{offer.pipe_id} offer for {offer.source_bot_namespace}",
            reference_id=f"pipe_reject_release:offer:{offer.id}",
        ))
        offer.status = "rejected"
        offer.ended_at = now
        offer.rejection_reason = (payload.reason if payload else "") or "Offer declined by source lobby"

        pipe = await session.get(MediaPipe, offer.pipe_id)
        if pipe is not None and pipe.status == "pending_offers":
            pipe.status = "rejected"
            pipe.ended_at = now
        await session.commit()
        await session.refresh(offer)
        pipe_dict = await sync_pipe_capability_and_media(gw, session, pipe) if pipe else None
        await broadcast_pipe_offer_event(gw, "offer_rejected", offer, pipe.status if pipe else "rejected")
        return {"offer": pipe_offer_to_dict(offer), "pipe": pipe_dict}

    # ── Lobby-Private Visual Stream, Topic & Teleop UI Patchbay ──

    @router.get("/api/lobbies/{lobby_id}/media-graph")
    async def get_lobby_media_graph_endpoint(
        lobby_id: int,
        default_template: bool = False,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        stmt = (
            select(Lobby)
            .options(selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
            .where(Lobby.id == lobby_id)
        )
        lobby = (await session.execute(stmt)).scalar_one_or_none()
        if not lobby or lobby.is_deleted:
            raise HTTPException(status_code=404, detail="Lobby not found")
        if lobby.owner_id != current_user.id:
            raise HTTPException(status_code=403, detail="Only the lobby owner can view or edit the internal media graph")

        bots_meta = _discover_lobby_bot_ports(gw, lobby)
        gres = await session.execute(select(LobbyMediaGraph).where(LobbyMediaGraph.lobby_id == lobby_id))
        rec = gres.scalar_one_or_none()

        if default_template or rec is None or not rec.graph_json:
            graph = build_default_lobby_graph(lobby_id, bots_meta)
            resolved = {} if default_template else (gw.lobby_resolved_routes.get(lobby_id) or {})
        else:
            graph = dict(rec.graph_json)
            resolved = dict(rec.resolved_routes_json or gw.lobby_resolved_routes.get(lobby_id) or {})
            existing_bot_nodes = {n.get("bot_namespace"): n for n in (graph.get("nodes") or []) if n.get("type") == "bot"}
            for bm in bots_meta:
                ns = bm["namespace"]
                if ns in existing_bot_nodes:
                    node = existing_bot_nodes[ns]
                    out_ids = {p["id"] for p in (node.get("outputs") or [])}
                    in_ids = {p["id"] for p in (node.get("inputs") or [])}
                    for vp in bm["video_ports"]:
                        if vp not in out_ids:
                            out_ids.add(vp)
                            node.setdefault("outputs", []).append({"id": vp, "label": vp.split("/")[-1], "kind": "video", "required": False, "cardinality": "single"})
                    for ap in bm["audio_ports"]:
                        if ap not in out_ids:
                            out_ids.add(ap)
                            node.setdefault("outputs", []).append({"id": ap, "label": ap.split("/")[-1], "kind": "audio", "required": False, "cardinality": "single"})
                    for mp in (bm.get("manifest_out_ports") or []):
                        if mp["id"] not in out_ids:
                            out_ids.add(mp["id"])
                            node.setdefault("outputs", []).append(mp)
                    for mp in (bm.get("manifest_in_ports") or []):
                        if mp["id"] not in in_ids:
                            in_ids.add(mp["id"])
                            node.setdefault("inputs", []).append(mp)

        active_comps = []
        for comp in (resolved.get("compositors") or []):
            inst = gw.media_graph.get_local_compositor(comp.get("output_namespace", ""))
            if inst is not None:
                active_comps.append({
                    "node_id": comp["node_id"],
                    "output_namespace": inst.output_namespace,
                    "layout": inst.layout,
                    "frames_emitted": inst.track.frames_emitted,
                })

        active_mixers = []
        for amix in (resolved.get("audio_mixers") or []):
            inst = gw.media_graph.get_local_audio_mixer(amix.get("output_namespace", ""))
            if inst is not None:
                active_mixers.append({
                    "node_id": amix["node_id"],
                    "output_namespace": inst.output_namespace,
                    "mode": inst.mode,
                    "inputs": list(inst.input_namespaces),
                    "frames_emitted": inst.track.frames_emitted,
                })

        return {
            "lobby_id": lobby_id,
            "scope": "lobby_private",
            "published_to_broker": False,
            "bots": bots_meta,
            "stream_node_manifests": STREAM_NODE_MANIFESTS,
            "graph": graph,
            "resolved_routes": resolved,
            "active_compositors": active_comps,
            "active_audio_mixers": active_mixers,
        }

    @router.put("/api/lobbies/{lobby_id}/media-graph")
    async def save_lobby_media_graph_endpoint(
        lobby_id: int,
        payload: dict[str, Any],
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        stmt = (
            select(Lobby)
            .options(selectinload(Lobby.bots), selectinload(Lobby.virtual_players))
            .where(Lobby.id == lobby_id)
        )
        lobby = (await session.execute(stmt)).scalar_one_or_none()
        if not lobby or lobby.is_deleted:
            raise HTTPException(status_code=404, detail="Lobby not found")
        if lobby.owner_id != current_user.id:
            raise HTTPException(status_code=403, detail="Only the lobby owner can edit the internal media graph")

        bots_meta = _discover_lobby_bot_ports(gw, lobby)
        allowed_ns = {b["namespace"] for b in bots_meta}
        raw_graph = payload.get("graph") if isinstance(payload.get("graph"), dict) else payload

        try:
            norm_graph, resolved_routes = validate_and_resolve_lobby_graph(lobby_id, raw_graph, allowed_ns)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        gres = await session.execute(select(LobbyMediaGraph).where(LobbyMediaGraph.lobby_id == lobby_id))
        rec = gres.scalar_one_or_none()
        if rec is None:
            rec = LobbyMediaGraph(lobby_id=lobby_id, graph_json=norm_graph, resolved_routes_json=resolved_routes)
            session.add(rec)
        else:
            rec.graph_json = norm_graph
            rec.resolved_routes_json = resolved_routes
            rec.updated_at = datetime.utcnow()
        await session.commit()

        active_comps, active_mixers = await _apply_lobby_private_media_graph(gw, lobby, resolved_routes)
        return {
            "lobby_id": lobby_id,
            "scope": "lobby_private",
            "published_to_broker": False,
            "graph": norm_graph,
            "resolved_routes": resolved_routes,
            "active_compositors": active_comps,
            "active_audio_mixers": active_mixers,
        }

    return router
