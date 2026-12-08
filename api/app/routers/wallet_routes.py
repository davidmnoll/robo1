"""Wallet, Test Faucet, Stripe Top-Ups, Subscriptions, Customer Portal & Webhook Endpoints."""

from __future__ import annotations

from datetime import datetime
import secrets
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import (
    DEFAULT_SUBSCRIPTION_PLAN_ID,
    SUBSCRIPTION_PLANS,
    TOPUP_PRESETS_CENTS,
)
from app.models import (
    BillingSession,
    LobbyBillingConfig,
    User,
    UserSubscription,
    UserWallet,
    WalletTransaction,
)


class WalletTopUpIn(BaseModel):
    amount_cents: int = Field(..., ge=500, le=500000)
    currency: str = "usd"


class WalletTopUpSimConfirmIn(BaseModel):
    checkout_session_id: str
    amount_cents: int = Field(..., ge=500, le=500000)


class SubscriptionCheckoutIn(BaseModel):
    plan_id: str = DEFAULT_SUBSCRIPTION_PLAN_ID


class SubscriptionCancelIn(BaseModel):
    at_period_end: bool = True


def create_wallet_router(gw: Any) -> APIRouter:
    router = APIRouter(tags=["wallet-billing"])

    @router.get("/api/billing/plans")
    async def get_billing_plans_endpoint(
        _current_user: User = Depends(gw.get_current_user),
    ) -> dict[str, Any]:
        plan = SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID]
        return {
            "billing_mode": gw.stripe_gateway.billing_mode,
            "stripe_mode": gw.stripe_gateway.mode,
            "faucet_enabled": gw.stripe_gateway.is_test_mode,
            "faucet_amount_cents": int(gw.settings.test_faucet_amount_cents),
            "plan": plan,
            "plans": [plan],
            "topup_presets_cents": list(TOPUP_PRESETS_CENTS),
        }

    @router.get("/api/billing/wallet")
    async def get_user_wallet_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        tx_res = await session.execute(
            select(WalletTransaction)
            .where(WalletTransaction.user_id == current_user.id)
            .order_by(WalletTransaction.id.desc())
            .limit(30)
        )
        sub_res = await session.execute(
            select(UserSubscription)
            .where(UserSubscription.user_id == current_user.id)
            .where(UserSubscription.status.in_(["active", "past_due", "incomplete"]))
            .order_by(UserSubscription.id.desc())
            .limit(5)
        )
        subs = sub_res.scalars().all()
        active_sub = next((s for s in subs if s.status == "active"), None)
        plan = SUBSCRIPTION_PLANS[DEFAULT_SUBSCRIPTION_PLAN_ID]
        return {
            "wallet": gw._wallet_to_dict(wallet),
            "has_active_subscription": active_sub is not None,
            "active_subscription": gw._subscription_to_dict(active_sub) if active_sub else None,
            "subscriptions": [gw._subscription_to_dict(s) for s in subs],
            "plan": plan,
            "plans": [plan],
            "topup_presets_cents": list(TOPUP_PRESETS_CENTS),
            "transactions": [gw._wallet_tx_to_dict(t) for t in tx_res.scalars().all()],
        }

    @router.post("/api/billing/wallet/faucet")
    async def claim_test_faucet_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        if not gw.stripe_gateway.is_test_mode:
            raise HTTPException(
                status_code=403,
                detail="Test faucet is disabled in production mode. Use Stripe top-ups or subscriptions.",
            )
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        amt = max(100, int(gw.settings.test_faucet_amount_cents))
        wallet.faucet_claimed_at = datetime.utcnow()
        await gw._credit_wallet(
            session,
            wallet,
            amount_cents=amt,
            tx_type="faucet_grant",
            description=f"Test-mode faucet refill (+${amt / 100:.2f})",
            reference_id=f"faucet:manual:{current_user.id}:{secrets.token_hex(4)}",
        )
        await session.commit()
        await session.refresh(wallet)
        return {"wallet": gw._wallet_to_dict(wallet), "added_cents": amt}

    @router.post("/api/billing/wallet/topup", status_code=201)
    async def create_wallet_topup_endpoint(
        payload: WalletTopUpIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        gw._require_payments_configured()
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        if payload.currency.lower() != wallet.currency:
            raise HTTPException(status_code=400, detail="Top-up must use the wallet currency")
        cust_id = await gw.stripe_gateway.ensure_customer(
            user_id=current_user.id,
            user_email=current_user.email,
            existing_customer_id=wallet.stripe_customer_id,
        )
        if cust_id != wallet.stripe_customer_id:
            wallet.stripe_customer_id = cust_id
            await session.commit()

        checkout = await gw.stripe_gateway.create_topup_checkout_session(
            user_id=current_user.id,
            user_email=current_user.email,
            amount_cents=payload.amount_cents,
            currency=wallet.currency,
            customer_id=cust_id,
        )
        return {"wallet": gw._wallet_to_dict(wallet), "checkout": checkout}

    @router.post("/api/billing/wallet/topup/simulate-confirm")
    async def simulate_confirm_wallet_topup_endpoint(
        payload: WalletTopUpSimConfirmIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        if not gw.stripe_gateway.allows_simulation:
            raise HTTPException(
                status_code=403,
                detail="Simulated top-up confirmation is only available in test mode without Stripe keys",
            )
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        credited = await gw._credit_wallet(
            session,
            wallet,
            amount_cents=payload.amount_cents,
            tx_type="top_up",
            description=f"Wallet top-up (+${payload.amount_cents / 100:.2f})",
            reference_id=f"topup:{payload.checkout_session_id}",
        )
        await session.commit()
        await session.refresh(wallet)
        return {"wallet": gw._wallet_to_dict(wallet), "credited": credited}

    @router.post("/api/billing/subscriptions/checkout", status_code=201)
    async def create_subscription_checkout_endpoint(
        payload: SubscriptionCheckoutIn,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        plan_id = payload.plan_id.strip().lower()
        plan = SUBSCRIPTION_PLANS.get(plan_id)
        if not plan:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown subscription plan '{plan_id}'. Valid plans: {', '.join(SUBSCRIPTION_PLANS.keys())}",
            )
        gw._require_payments_configured()
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        cust_id = await gw.stripe_gateway.ensure_customer(
            user_id=current_user.id,
            user_email=current_user.email,
            existing_customer_id=wallet.stripe_customer_id,
        )
        if cust_id != wallet.stripe_customer_id:
            wallet.stripe_customer_id = cust_id

        checkout = await gw.stripe_gateway.create_subscription_checkout_session(
            user_id=current_user.id,
            user_email=current_user.email,
            plan=plan,
            customer_id=cust_id,
        )
        sub = UserSubscription(
            user_id=current_user.id,
            plan_id=plan_id,
            status="incomplete",
            stripe_customer_id=cust_id,
            stripe_subscription_id=checkout.get("stripe_subscription_id"),
            stripe_checkout_session_id=checkout["checkout_session_id"],
            stripe_price_id=checkout.get("stripe_price_id") or "",
            monthly_price_cents=int(plan["monthly_price_cents"]),
            monthly_credit_cents=int(plan["monthly_credit_cents"]),
            currency=plan["currency"],
        )
        session.add(sub)
        await session.commit()
        await session.refresh(sub)
        return {"subscription": gw._subscription_to_dict(sub), "checkout": checkout}

    @router.post("/api/billing/subscriptions/{sub_id}/simulate-confirm")
    async def simulate_confirm_subscription_endpoint(
        sub_id: int,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        if not gw.stripe_gateway.allows_simulation:
            raise HTTPException(
                status_code=403,
                detail="Simulated subscription confirmation is only available in test mode without Stripe keys",
            )
        sub = await session.get(UserSubscription, sub_id)
        if not sub or sub.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Subscription not found")
        wallet = await gw._activate_subscription_and_credit(session, sub)
        return {"subscription": gw._subscription_to_dict(sub), "wallet": gw._wallet_to_dict(wallet)}

    @router.post("/api/billing/subscriptions/{sub_id}/cancel")
    async def cancel_subscription_endpoint(
        sub_id: int,
        payload: Optional[SubscriptionCancelIn] = None,
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        sub = await session.get(UserSubscription, sub_id)
        if not sub or sub.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Subscription not found")
        at_period_end = payload.at_period_end if payload is not None else True
        res = await gw.stripe_gateway.cancel_subscription(sub.stripe_subscription_id, at_period_end=at_period_end)
        sub.cancel_at_period_end = bool(res.get("cancel_at_period_end", at_period_end))
        if not at_period_end or res.get("status") == "canceled":
            sub.status = "canceled"
        sub.updated_at = datetime.utcnow()
        await session.commit()
        await session.refresh(sub)
        return {"subscription": gw._subscription_to_dict(sub), "stripe": res}

    @router.post("/api/billing/portal")
    async def create_billing_portal_endpoint(
        current_user: User = Depends(gw.get_current_user),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        wallet = await gw._get_or_create_wallet(session, current_user.id)
        cust_id = await gw.stripe_gateway.ensure_customer(
            user_id=current_user.id,
            user_email=current_user.email,
            existing_customer_id=wallet.stripe_customer_id,
        )
        if cust_id != wallet.stripe_customer_id:
            wallet.stripe_customer_id = cust_id
            await session.commit()
        return await gw.stripe_gateway.create_billing_portal_session(cust_id)

    @router.post("/api/stripe/webhook")
    async def stripe_webhook_endpoint(
        request: Request,
        stripe_signature: str = Header(default="", alias="Stripe-Signature"),
        session: AsyncSession = Depends(gw.get_session),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        try:
            event = gw.stripe_gateway.verify_webhook_event(raw_body, stripe_signature)
        except Exception as exc:
            gw.logger.warning("Stripe webhook signature verification failed: %s", exc)
            raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature") from exc

        ev_type = event.get("type") or ""
        obj = (event.get("data") or {}).get("object") or {}

        if ev_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            cs_id = obj.get("id") or ""
            meta = obj.get("metadata") or {}
            kind = (meta.get("kind") or "").strip().lower()

            if kind == "wallet_topup":
                uid = int(meta.get("user_id") or 0)
                amt = int(obj.get("amount_total") or 0)
                if obj.get("payment_status") != "paid":
                    return {"received": True, "credited": False}
                if not cs_id or not uid or amt <= 0 or amt != int(meta.get("amount_cents") or 0):
                    raise HTTPException(status_code=400, detail="Unexpected wallet top-up amount")
                if uid and amt > 0:
                    wallet = await session.scalar(select(UserWallet).where(UserWallet.user_id == uid))
                    if not wallet or not wallet.stripe_customer_id or wallet.stripe_customer_id != obj.get("customer"):
                        return {"received": True, "credited": False}
                    if obj.get("currency") != wallet.currency or meta.get("currency") != wallet.currency:
                        raise HTTPException(status_code=400, detail="Unexpected wallet top-up currency")
                    credited = await gw._credit_wallet(
                        session,
                        wallet,
                        amount_cents=amt,
                        tx_type="top_up",
                        description=f"Stripe wallet top-up (+${amt / 100:.2f})",
                        reference_id=f"topup:{cs_id}",
                    )
                    await session.commit()
                    return {"received": True, "kind": "wallet_topup", "user_id": uid, "credited": credited}

            if kind == "subscription":
                sub_res = await session.execute(
                    select(UserSubscription).where(UserSubscription.stripe_checkout_session_id == cs_id)
                )
                sub = sub_res.scalar_one_or_none()
                if sub is None and meta.get("user_id") and meta.get("plan_id") in SUBSCRIPTION_PLANS:
                    wallet = await session.scalar(select(UserWallet).where(UserWallet.user_id == int(meta["user_id"])))
                    if not wallet or not wallet.stripe_customer_id or wallet.stripe_customer_id != obj.get("customer"):
                        return {"received": True, "credited": False}
                    plan = SUBSCRIPTION_PLANS[meta["plan_id"]]
                    sub = UserSubscription(
                        user_id=int(meta["user_id"]),
                        plan_id=meta["plan_id"],
                        status="incomplete",
                        stripe_customer_id=str(obj.get("customer") or ""),
                        stripe_subscription_id=str(obj.get("subscription") or ""),
                        stripe_checkout_session_id=cs_id,
                        monthly_price_cents=int(plan["monthly_price_cents"]),
                        monthly_credit_cents=int(plan["monthly_credit_cents"]),
                        currency=plan["currency"],
                    )
                    session.add(sub)
                    await session.flush()
                if sub is not None:
                    init_inv = str(obj.get("invoice") or "")
                    await gw._activate_subscription_and_credit(
                        session,
                        sub,
                        stripe_subscription_id=str(obj.get("subscription") or sub.stripe_subscription_id or ""),
                        invoice_ref=f"invoice:{init_inv}" if init_inv else f"sub_checkout:{cs_id}",
                    )
                    return {"received": True, "kind": "subscription", "subscription_id": sub.id, "status": sub.status}

            bs: Optional[BillingSession] = None
            if meta.get("billing_session_id"):
                try:
                    bs = await session.get(BillingSession, int(meta["billing_session_id"]))
                except (ValueError, TypeError):
                    bs = None
            if bs is None and cs_id:
                res = await session.execute(
                    select(BillingSession).where(BillingSession.stripe_checkout_session_id == cs_id)
                )
                bs = res.scalar_one_or_none()
            if bs is not None and cs_id == bs.stripe_checkout_session_id:
                if obj.get("payment_status") != "paid" and bs.capture_method != "manual":
                    return {"received": True, "activated_session_id": None}
                amt = int(obj.get("amount_total") or 0)
                if amt != bs.quoted_cents or obj.get("currency") != bs.currency or not obj.get("payment_intent"):
                    raise HTTPException(status_code=400, detail="Unexpected reservation payment")
                await gw.confirm_booking_payment(session, bs, amt, str(obj["payment_intent"]))
                gw.logger.info(
                    "Stripe webhook updated billing session %s -> %s (lobby=%s, bot=%s)",
                    bs.id, bs.status, bs.lobby_id, bs.bot_namespace,
                )
                return {
                    "received": True,
                    "session_id": bs.id,
                    "status": bs.status,
                    "activated_session_id": bs.id if bs.status == "active" else None,
                }

        elif ev_type == "invoice.paid":
            inv_id = str(obj.get("id") or "")
            stripe_sub_id = str(obj.get("subscription") or "")
            billing_reason = str(obj.get("billing_reason") or "").strip().lower()
            if stripe_sub_id:
                sres = await session.execute(
                    select(UserSubscription).where(UserSubscription.stripe_subscription_id == stripe_sub_id)
                )
                sub = sres.scalar_one_or_none()
                if sub is not None:
                    if billing_reason == "subscription_create" and sub.stripe_checkout_session_id:
                        existing_init = await session.execute(
                            select(WalletTransaction.id)
                            .where(WalletTransaction.user_id == sub.user_id)
                            .where(WalletTransaction.reference_id == f"sub_checkout:{sub.stripe_checkout_session_id}")
                            .limit(1)
                        )
                        if existing_init.scalar_one_or_none() is not None:
                            return {
                                "received": True,
                                "event_type": "invoice.paid",
                                "subscription_id": sub.id,
                                "credited": False,
                                "reason": "already_credited_via_checkout",
                            }
                    await gw._activate_subscription_and_credit(
                        session,
                        sub,
                        stripe_subscription_id=stripe_sub_id,
                        invoice_ref=f"invoice:{inv_id}" if inv_id else None,
                    )
                    return {"received": True, "event_type": "invoice.paid", "subscription_id": sub.id}

        elif ev_type in ("customer.subscription.updated", "customer.subscription.deleted"):
            stripe_sub_id = str(obj.get("id") or "")
            if stripe_sub_id:
                sres = await session.execute(
                    select(UserSubscription).where(UserSubscription.stripe_subscription_id == stripe_sub_id)
                )
                sub = sres.scalar_one_or_none()
                if sub is not None:
                    sub.status = "canceled" if ev_type == "customer.subscription.deleted" else str(obj.get("status") or sub.status)
                    sub.cancel_at_period_end = bool(obj.get("cancel_at_period_end", sub.cancel_at_period_end))
                    if obj.get("current_period_start"):
                        sub.current_period_start = datetime.utcfromtimestamp(int(obj["current_period_start"]))
                    if obj.get("current_period_end"):
                        sub.current_period_end = datetime.utcfromtimestamp(int(obj["current_period_end"]))
                    sub.updated_at = datetime.utcnow()
                    await session.commit()
                    return {"received": True, "event_type": ev_type, "subscription_id": sub.id, "status": sub.status}

        elif ev_type == "account.updated":
            acct_id = obj.get("id")
            if acct_id:
                res = await session.execute(
                    select(LobbyBillingConfig).where(LobbyBillingConfig.stripe_account_id == acct_id)
                )
                cfg = res.scalar_one_or_none()
                if cfg is not None:
                    cfg.stripe_onboarding_complete = bool(obj.get("charges_enabled") or obj.get("details_submitted"))
                    cfg.updated_at = datetime.utcnow()
                    await session.commit()
                    completed = await gw._count_completed_transactions(session, cfg.lobby_id)
                    gw._emit_lobby_billing_proof(cfg, cfg.lobby_id, completed_transactions=completed)
                    return {"received": True, "updated_lobby_id": cfg.lobby_id}

        return {"received": True, "event_type": ev_type}

    return router
