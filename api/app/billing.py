"""Multi-dimensional lobby billing engine & Stripe Connect / Checkout gateway.

Designed so lobby owners can bill by time + bot today, while seamlessly extending
to arbitrary rate-schedule dimensions (location, energy usage, cargo weight/size,
instruction counts, time-of-day windows, service type) without schema migrations.

Rate card shape (stored as JSON in LobbyBillingConfig.rate_card_json and emitted
as a read-only capability fact at `lobby:<id>/billing/rates`):
[
  {
    "id": "rule_default_time",
    "dimension": "time_minute",      # time_minute | time_hour | session_flat | energy_kwh | cargo_kg | distance_km | instructions | <custom>
    "unit_price_cents": 25,          # integer cents per unit
    "bot_namespace": "*",            # "*" (lobby default) or specific bot/player namespace
    "label": "Standard Teleop",
    "granularity": "second",         # for time_* dimensions: "second" (prorated) or "unit" (ceil to whole minute/hour)
    "conditions": {                  # optional extensible matchers for multi-dimensional pricing
      "location": "san francisco",   # substring match against metrics["location"]
      "service_type": "delivery",    # exact match against metrics["service_type"]
      "days": ["mon", "tue"],        # weekday schedule
      "start_hour": "09:00",         # schedule window start
      "end_hour": "17:00",           # schedule window end
      "timezone": "UTC",
      "min_cargo_kg": 0.0,
      "max_cargo_kg": 100.0,
      "min_energy_kwh": 0.0,
      "max_energy_kwh": 100.0
    }
  }
]

Specificity resolution:
For each billing dimension present in the rate card, all rules whose `bot_namespace`
and `conditions` match the current usage context are ranked by:
  (bot_specific: 1 if exact bot else 0, condition_count: len(conditions))
and the highest-specificity rule wins for that dimension. Multiple dimensions
(e.g. `session_flat` + `time_minute` + `cargo_kg`) sum into an itemized breakdown.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.capabilities import check_availability_window

logger = logging.getLogger("robot-gateway.billing")

try:
    import stripe as _stripe_sdk  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    _stripe_sdk = None


BILLING_DIMENSIONS: Dict[str, dict] = {
    "time_minute": {
        "label": "Time (per minute)",
        "unit": "minute",
        "phase": "core",
        "description": "Charge per minute of active session time",
    },
    "time_hour": {
        "label": "Time (per hour)",
        "unit": "hour",
        "phase": "core",
        "description": "Charge per hour of active session time",
    },
    "session_flat": {
        "label": "Flat Session / Bot Fee",
        "unit": "session",
        "phase": "core",
        "description": "One-time fee per session on this bot or lobby",
    },
    "energy_kwh": {
        "label": "Energy Usage (per kWh)",
        "unit": "kWh",
        "phase": "extensible",
        "description": "Charge based on robot energy consumption",
    },
    "cargo_kg": {
        "label": "Cargo Weight (per kg)",
        "unit": "kg",
        "phase": "extensible",
        "description": "Charge scaled by cargo mass carried",
    },
    "distance_km": {
        "label": "Distance Traveled (per km)",
        "unit": "km",
        "phase": "extensible",
        "description": "Charge per kilometer traveled",
    },
    "instructions": {
        "label": "Instructions / Commands (per unit)",
        "unit": "instruction",
        "phase": "extensible",
        "description": "Charge per high-level task or instruction executed",
    },
}


def normalize_rate_rule(raw: dict, idx: int = 0) -> dict:
    """Validate and normalize a single rate rule dict into canonical form."""
    dim = str(raw.get("dimension") or "time_minute").strip().lower()
    if not dim:
        dim = "time_minute"
    unit_cents = max(0, int(round(float(raw.get("unit_price_cents", 0)))))
    bot_ns = str(raw.get("bot_namespace") or "*").strip() or "*"
    label = str(raw.get("label") or "").strip()
    if not label:
        dim_meta = BILLING_DIMENSIONS.get(dim)
        dim_label = dim_meta["label"] if dim_meta else dim
        label = f"{dim_label} ({bot_ns})" if bot_ns != "*" else dim_label
    granularity = str(raw.get("granularity") or "second").strip().lower()
    if granularity not in ("second", "unit"):
        granularity = "second"
    conds = raw.get("conditions")
    if not isinstance(conds, dict):
        conds = {}
    rule_id = str(raw.get("id") or "").strip() or f"rule_{idx + 1}_{secrets.token_hex(3)}"
    return {
        "id": rule_id,
        "dimension": dim,
        "unit_price_cents": unit_cents,
        "bot_namespace": bot_ns,
        "label": label,
        "granularity": granularity,
        "conditions": conds,
    }


def normalize_rate_card(rules: List[dict]) -> List[dict]:
    return [normalize_rate_rule(r, i) for i, r in enumerate(rules or []) if isinstance(r, dict)]


def _conditions_match(
    conditions: dict,
    metrics: dict,
    at: Optional[datetime] = None,
) -> Tuple[bool, int]:
    """Check whether a rule's extensible `conditions` match the current usage context.

    Returns (matched, specificity_score).
    """
    if not conditions:
        return True, 0
    score = 0

    # Time-of-day / day-of-week schedule condition
    if any(k in conditions for k in ("days", "start_hour", "end_hour", "start_utc", "end_utc")):
        ok, _detail = check_availability_window(conditions, at=at)
        if not ok:
            return False, 0
        score += 1

    # Location / region substring match
    if conditions.get("location") or conditions.get("region"):
        want = str(conditions.get("location") or conditions.get("region")).strip().lower()
        got = str(metrics.get("location") or metrics.get("region") or "").strip().lower()
        if not got or want not in got:
            return False, 0
        score += 1

    # Service type match (e.g. delivery vs inspection vs fpv_exploration)
    if conditions.get("service_type"):
        want = str(conditions["service_type"]).strip().lower()
        got = str(metrics.get("service_type") or "").strip().lower()
        if got != want:
            return False, 0
        score += 1

    # Numeric threshold conditions (cargo, energy, distance, instructions, etc.)
    for cond_key, metric_key, is_min in (
        ("min_cargo_kg", "cargo_kg", True),
        ("max_cargo_kg", "cargo_kg", False),
        ("min_energy_kwh", "energy_kwh", True),
        ("max_energy_kwh", "energy_kwh", False),
        ("min_distance_km", "distance_km", True),
        ("max_distance_km", "distance_km", False),
        ("min_instructions", "instructions", True),
        ("max_instructions", "instructions", False),
    ):
        if cond_key in conditions and conditions[cond_key] is not None:
            raw_val = metrics.get(metric_key)
            if raw_val is None:
                return False, 0
            val = float(raw_val)
            bound = float(conditions[cond_key])
            if is_min and val < bound:
                return False, 0
            if not is_min and val > bound:
                return False, 0
            score += 1

    return True, score


def _dimension_quantity(
    dimension: str,
    granularity: str,
    duration_seconds: float,
    metrics: dict,
) -> float:
    """Compute billable quantity for a given dimension."""
    dur = max(0.0, float(duration_seconds))
    if dimension == "time_minute":
        if dur <= 0:
            return 0.0
        mins = dur / 60.0
        return float(math.ceil(mins)) if granularity == "unit" else round(mins, 4)
    if dimension == "time_hour":
        if dur <= 0:
            return 0.0
        hrs = dur / 3600.0
        return float(math.ceil(hrs)) if granularity == "unit" else round(hrs, 4)
    if dimension == "session_flat":
        return 1.0
    # Extensible numeric dimensions (energy_kwh, cargo_kg, distance_km, instructions, or custom)
    raw = metrics.get(dimension)
    if raw is None:
        return 0.0
    return max(0.0, float(raw))


def evaluate_rate_card(
    rate_card: List[dict],
    *,
    bot_namespace: str = "*",
    duration_seconds: float = 0.0,
    currency: str = "usd",
    metrics: Optional[dict] = None,
    at: Optional[datetime] = None,
) -> dict:
    """Evaluate a multi-dimensional rate card for a bot + duration + extensible metrics.

    Returns an itemized quote/settlement dictionary with `total_cents`, `currency`,
    `line_items`, and `matched_rules`.
    """
    usage_metrics = dict(metrics or {})
    norm_rules = normalize_rate_card(rate_card)
    eval_time = at if at is not None else datetime.now(timezone.utc)

    # Pick the single most specific matching rule per dimension
    best_by_dim: Dict[str, Tuple[Tuple[int, int, int], dict]] = {}
    for idx, rule in enumerate(norm_rules):
        rule_bot = rule["bot_namespace"]
        if rule_bot != "*" and rule_bot != bot_namespace:
            continue
        cond_ok, cond_score = _conditions_match(rule.get("conditions") or {}, usage_metrics, at=eval_time)
        if not cond_ok:
            continue
        bot_score = 1 if (rule_bot != "*" and rule_bot == bot_namespace) else 0
        rank = (bot_score, cond_score, idx)
        dim = rule["dimension"]
        if dim not in best_by_dim or rank > best_by_dim[dim][0]:
            best_by_dim[dim] = (rank, rule)

    line_items: List[dict] = []
    total_cents = 0
    for dim, (_rank, rule) in sorted(best_by_dim.items()):
        qty = _dimension_quantity(dim, rule["granularity"], duration_seconds, usage_metrics)
        if qty <= 0:
            continue
        unit_cents = int(rule["unit_price_cents"])
        subtotal = int(round(qty * unit_cents))
        total_cents += subtotal
        dim_meta = BILLING_DIMENSIONS.get(dim, {})
        line_items.append({
            "rule_id": rule["id"],
            "dimension": dim,
            "unit": dim_meta.get("unit", dim),
            "label": rule["label"],
            "bot_namespace": rule["bot_namespace"],
            "quantity": qty,
            "unit_price_cents": unit_cents,
            "subtotal_cents": subtotal,
            "conditions": rule.get("conditions") or {},
        })

    return {
        "bot_namespace": bot_namespace,
        "duration_seconds": round(max(0.0, float(duration_seconds)), 2),
        "currency": (currency or "usd").lower(),
        "total_cents": total_cents,
        "line_items": line_items,
        "metrics": usage_metrics,
    }


VALID_BOOKING_MODES = ("hybrid", "reserved", "on_demand")

TOPUP_PRESETS_CENTS: List[int] = [500, 1000, 2000, 5000, 10000]

DEFAULT_SUBSCRIPTION_PLAN_ID = "on_demand"

SUBSCRIPTION_PLANS: Dict[str, dict] = {
    "on_demand": {
        "id": "on_demand",
        "name": "On-Demand Membership",
        "monthly_price_cents": 2000,
        "monthly_credit_cents": 2000,
        "currency": "usd",
        "description": "Includes gateway rendering for your map lobbies, instant on-demand robot sessions, and $20/mo in usage credits (top up anytime). Unsubscribed users can book individual pre-paid reservations.",
    },
}


def summarize_rate_card(
    enabled: bool,
    currency: str,
    rate_card: List[dict],
    stripe_mode: str = "simulated",
    stripe_account_ready: bool = False,
    require_reservation_approval: bool = True,
    completed_transactions: int = 0,
    approval_unlock_threshold: int = 5,
    platform_fee_percent: float = 0.0,
    booking_mode: str = "hybrid",
) -> dict:
    """Produce a compact billing summary for LobbyOut & capability cards."""
    norm = normalize_rate_card(rate_card)
    per_min_rates = [r["unit_price_cents"] for r in norm if r["dimension"] == "time_minute"]
    per_hr_rates = [r["unit_price_cents"] for r in norm if r["dimension"] == "time_hour"]
    flat_rates = [r["unit_price_cents"] for r in norm if r["dimension"] == "session_flat"]
    bot_overrides: Dict[str, List[dict]] = {}
    for r in norm:
        bot_overrides.setdefault(r["bot_namespace"], []).append({
            "dimension": r["dimension"],
            "unit_price_cents": r["unit_price_cents"],
            "label": r["label"],
        })
    can_disable = completed_transactions >= approval_unlock_threshold
    bm = booking_mode if booking_mode in VALID_BOOKING_MODES else "hybrid"
    return {
        "enabled": bool(enabled),
        "currency": (currency or "usd").lower(),
        "booking_mode": bm,
        "rules_count": len(norm),
        "min_rate_per_min_cents": min(per_min_rates) if per_min_rates else None,
        "min_rate_per_hour_cents": min(per_hr_rates) if per_hr_rates else None,
        "min_session_flat_cents": min(flat_rates) if flat_rates else None,
        "dimensions": sorted({r["dimension"] for r in norm}),
        "bot_rates": bot_overrides,
        "stripe_mode": stripe_mode,
        "stripe_account_ready": bool(stripe_account_ready),
        "require_reservation_approval": bool(require_reservation_approval),
        "completed_transactions": int(completed_transactions),
        "approval_unlock_threshold": int(approval_unlock_threshold),
        "can_disable_approval": bool(can_disable),
        "platform_fee_percent": float(platform_fee_percent),
    }


# ── Stripe Connect Platform / Checkout / Capture / Webhook Gateway ───

class StripeGateway:
    """Thin async wrapper around Stripe Connect Platform (Express accounts, destination
    charges, manual authorize-then-capture, wallet top-ups, recurring subscriptions,
    and Billing Customer Portal) supporting both Test Mode and Production Mode."""

    def __init__(
        self,
        *,
        billing_mode: str = "test",
        secret_key: str = "",
        publishable_key: str = "",
        webhook_secret: str = "",
        test_secret_key: str = "",
        test_publishable_key: str = "",
        test_webhook_secret: str = "",
        platform_fee_percent: float = 10.0,
        public_base_url: str = "http://localhost:3000",
        price_ids: Optional[Dict[str, str]] = None,
    ) -> None:
        raw_mode = (billing_mode or "test").strip().lower()
        if raw_mode not in ("prod", "production", "live", "test", "sandbox"):
            raise ValueError("Unknown BILLING_MODE")
        self.billing_mode = raw_mode if raw_mode in ("test", "sandbox") else "production"
        self.prod_secret_key = (secret_key or "").strip()
        self.prod_publishable_key = (publishable_key or "").strip()
        self.prod_webhook_secret = (webhook_secret or "").strip()
        self.test_secret_key = (test_secret_key or "").strip()
        self.test_publishable_key = (test_publishable_key or "").strip()
        self.test_webhook_secret = (test_webhook_secret or "").strip()
        self.platform_fee_percent = max(0.0, min(50.0, float(platform_fee_percent or 0.0)))
        self.public_base_url = (public_base_url or "http://localhost:3000").rstrip("/")
        self.dashboard_url = self.public_base_url if self.public_base_url.endswith(".html") else self.public_base_url + "/"
        self.price_ids: Dict[str, str] = {k: v.strip() for k, v in (price_ids or {}).items() if v and v.strip()}

        # Active effective credentials based on billing_mode
        if self.billing_mode == "test":
            # In test mode, prefer STRIPE_TEST_* vars; fall back to STRIPE_* ONLY if not a live key
            fallback_sk = "" if self.prod_secret_key.startswith("sk_live_") else self.prod_secret_key
            fallback_pk = "" if self.prod_publishable_key.startswith("pk_live_") else self.prod_publishable_key
            self.secret_key = self.test_secret_key or fallback_sk
            self.publishable_key = self.test_publishable_key or fallback_pk
            self.webhook_secret = self.test_webhook_secret or self.prod_webhook_secret
        elif self.billing_mode == "sandbox":
            self.secret_key = self.test_secret_key
            self.publishable_key = self.test_publishable_key
            self.webhook_secret = self.test_webhook_secret
        else:
            self.secret_key = self.prod_secret_key
            self.publishable_key = self.prod_publishable_key
            self.webhook_secret = self.prod_webhook_secret

    @property
    def is_test_mode(self) -> bool:
        return self.billing_mode == "test"

    @property
    def is_live_configured(self) -> bool:
        return bool(self.secret_key and _stripe_sdk is not None)

    @property
    def production_ready(self) -> bool:
        if self.billing_mode == "sandbox":
            return (self.is_live_configured and self.secret_key.startswith(("sk_test_", "rk_test_"))
                    and self.publishable_key.startswith("pk_test_") and self.webhook_secret.startswith("whsec_"))
        return (
            not self.is_test_mode and self.is_live_configured
            and self.secret_key.startswith(("sk_live_", "rk_live_"))
            and self.publishable_key.startswith("pk_live_")
            and self.webhook_secret.startswith("whsec_")
        )

    @property
    def allows_simulation(self) -> bool:
        """Simulated (no-Stripe) payments are a local/test convenience only.

        They are never allowed in production billing mode: there, a missing Stripe
        key means payments are unavailable, not free.
        """
        return self.is_test_mode and not self.is_live_configured

    @property
    def payments_unavailable(self) -> bool:
        """True when production billing is requested but Stripe is not configured."""
        return not self.is_test_mode and not self.is_live_configured

    @property
    def mode(self) -> str:
        if not self.is_live_configured:
            return "simulated"
        if self.billing_mode in ("sandbox", "test"):
            return "test"
        return "live" if self.secret_key.startswith("sk_live_") else "test"

    def compute_platform_fee_cents(self, total_cents: int) -> int:
        if total_cents <= 0 or self.platform_fee_percent <= 0:
            return 0
        return int(round(total_cents * (self.platform_fee_percent / 100.0)))

    def _client(self) -> Any:
        assert _stripe_sdk is not None
        _stripe_sdk.api_key = self.secret_key
        return _stripe_sdk

    async def create_connect_onboarding(
        self,
        *,
        owner_email: str,
        lobby_id: int,
        existing_account_id: Optional[str] = None,
    ) -> dict:
        """Create (or resume) a Stripe Connect Express connected account under the platform."""
        if not self.is_live_configured:
            acct_id = existing_account_id or f"acct_sim_{lobby_id}_{secrets.token_hex(4)}"
            return {
                "mode": "simulated",
                "stripe_account_id": acct_id,
                "onboarding_complete": True,
                "onboarding_url": None,
                "message": "Stripe Platform simulated mode active (set STRIPE_SECRET_KEY to enable live Stripe Connect)",
            }

        def _call() -> dict:
            sdk = self._client()
            acct_id = existing_account_id
            if not acct_id:
                acct = sdk.Account.create(
                    type="express",
                    email=owner_email,
                    metadata={"lobby_id": str(lobby_id)},
                    capabilities={
                        "card_payments": {"requested": True},
                        "transfers": {"requested": True},
                    },
                )
                acct_id = acct["id"]
            link = sdk.AccountLink.create(
                account=acct_id,
                refresh_url=f"{self.dashboard_url}#home",
                return_url=f"{self.dashboard_url}#home?stripe_connect=return&lobby_id={lobby_id}",
                type="account_onboarding",
            )
            return {
                "mode": self.mode,
                "stripe_account_id": acct_id,
                "onboarding_complete": False,
                "onboarding_url": link["url"],
            }

        return await asyncio.to_thread(_call)

    async def create_connect_login_link(self, account_id: str) -> dict:
        """Create a Stripe Connect Express Dashboard login link for a lobby owner."""
        if not self.is_live_configured or account_id.startswith("acct_sim_"):
            return {
                "mode": "simulated",
                "stripe_account_id": account_id,
                "dashboard_url": None,
                "message": "Simulated Stripe Connect account — set STRIPE_SECRET_KEY for a live Express Dashboard link",
            }

        def _call() -> dict:
            sdk = self._client()
            link = sdk.Account.create_login_link(account_id)
            return {
                "mode": self.mode,
                "stripe_account_id": account_id,
                "dashboard_url": link["url"],
            }

        return await asyncio.to_thread(_call)

    async def create_checkout_session(
        self,
        *,
        billing_session_id: int,
        lobby_id: int,
        lobby_name: str,
        bot_namespace: str,
        user_email: str,
        quote: dict,
        destination_account_id: Optional[str] = None,
        capture_method: str = "manual",
        return_fragment: Optional[str] = None,
    ) -> dict:
        """Create a Stripe Platform Checkout Session with destination charge + optional manual capture.

        When `capture_method == "manual"` (owner approval enabled), Stripe authorizes and holds
        the funds at checkout without capturing until the lobby owner explicitly approves.
        """
        total_cents = int(quote.get("total_cents", 0))
        currency = str(quote.get("currency") or "usd").lower()
        line_items = list(quote.get("line_items") or [])
        cap_method = "manual" if capture_method == "manual" else "automatic"
        fee_cents = self.compute_platform_fee_cents(total_cents)

        if not self.is_live_configured:
            cs_id = f"cs_sim_{billing_session_id}_{secrets.token_hex(6)}"
            pi_id = f"pi_sim_{billing_session_id}_{secrets.token_hex(6)}"
            return {
                "mode": "simulated",
                "checkout_session_id": cs_id,
                "payment_intent_id": pi_id,
                "checkout_url": None,
                "publishable_key": "",
                "capture_method": cap_method,
                "platform_fee_cents": fee_cents,
                "destination_account_id": destination_account_id,
            }

        def _call() -> dict:
            sdk = self._client()
            stripe_items = []
            for item in line_items:
                sub = int(item.get("subtotal_cents", 0))
                if sub <= 0:
                    continue
                stripe_items.append({
                    "price_data": {
                        "currency": currency,
                        "unit_amount": sub,
                        "product_data": {
                            "name": f"{lobby_name}: {item['label']}",
                            "description": f"Bot {bot_namespace} • {item['quantity']} {item['unit']}(s) @ ${item['unit_price_cents']/100:.2f}",
                        },
                    },
                    "quantity": 1,
                })
            if not stripe_items:
                stripe_items.append({
                    "price_data": {
                        "currency": currency,
                        "unit_amount": max(50, total_cents),
                        "product_data": {"name": f"{lobby_name} ({bot_namespace}) session"},
                    },
                    "quantity": 1,
                })

            pi_data: dict[str, Any] = {
                "capture_method": cap_method,
                "metadata": {
                    "billing_session_id": str(billing_session_id),
                    "lobby_id": str(lobby_id),
                    "bot_namespace": bot_namespace,
                },
            }
            if destination_account_id and not destination_account_id.startswith("acct_sim_"):
                pi_data["transfer_data"] = {"destination": destination_account_id}
                if fee_cents > 0:
                    pi_data["application_fee_amount"] = fee_cents

            guest_return = None
            if return_fragment:
                site_root = self.dashboard_url.rsplit("/", 1)[0]
                guest_return = f"{site_root}/booking.html#{return_fragment}"
            params: dict[str, Any] = {
                "mode": "payment",
                "customer_email": user_email if "@" in user_email else None,
                "line_items": stripe_items,
                "payment_intent_data": pi_data,
                "metadata": {
                    "billing_session_id": str(billing_session_id),
                    "lobby_id": str(lobby_id),
                    "bot_namespace": bot_namespace,
                    "capture_method": cap_method,
                },
                "success_url": guest_return or f"{self.dashboard_url}#home?checkout=success&billing_session={billing_session_id}&lobby_id={lobby_id}",
                "cancel_url": guest_return or f"{self.dashboard_url}#home?checkout=cancel&billing_session={billing_session_id}&lobby_id={lobby_id}",
            }
            if params["customer_email"] is None:
                params.pop("customer_email")

            sess = sdk.checkout.Session.create(**params)
            return {
                "mode": self.mode,
                "checkout_session_id": sess["id"],
                "payment_intent_id": getattr(sess, "payment_intent", None),
                "checkout_url": getattr(sess, "url", None),
                "publishable_key": self.publishable_key,
                "capture_method": cap_method,
                "platform_fee_cents": fee_cents,
                "destination_account_id": destination_account_id,
            }

        return await asyncio.to_thread(_call)

    async def capture_payment_intent(
        self,
        payment_intent_id: Optional[str],
        *,
        amount_to_capture: Optional[int] = None,
    ) -> dict:
        """Capture an authorized manual-capture PaymentIntent once the lobby owner approves."""
        if not payment_intent_id or not self.is_live_configured or payment_intent_id.startswith("pi_sim_"):
            return {
                "mode": "simulated",
                "payment_intent_id": payment_intent_id,
                "status": "succeeded",
                "captured": True,
            }

        def _call() -> dict:
            sdk = self._client()
            kwargs: dict[str, Any] = {}
            if amount_to_capture is not None and amount_to_capture > 0:
                kwargs["amount_to_capture"] = int(amount_to_capture)
            pi = sdk.PaymentIntent.capture(payment_intent_id, **kwargs)
            return {
                "mode": self.mode,
                "payment_intent_id": pi["id"],
                "status": pi["status"],
                "captured": pi["status"] == "succeeded",
            }

        return await asyncio.to_thread(_call)

    async def cancel_payment_intent(
        self,
        payment_intent_id: Optional[str],
        *,
        cancellation_reason: str = "requested_by_customer",
    ) -> dict:
        """Cancel/release an authorized PaymentIntent when a lobby owner rejects a reservation."""
        if not payment_intent_id or not self.is_live_configured or payment_intent_id.startswith("pi_sim_"):
            return {
                "mode": "simulated",
                "payment_intent_id": payment_intent_id,
                "status": "canceled",
                "released": True,
            }

        def _call() -> dict:
            sdk = self._client()
            pi = sdk.PaymentIntent.cancel(payment_intent_id, cancellation_reason=cancellation_reason)
            return {
                "mode": self.mode,
                "payment_intent_id": pi["id"],
                "status": pi["status"],
                "released": pi["status"] == "canceled",
            }

        return await asyncio.to_thread(_call)

    async def reverse_booking_payment(self, intent_id: str, session_id: int) -> None:
        """Release an expired authorization or refund a captured destination charge."""
        def reverse() -> None:
            sdk = self._client()
            intent = sdk.PaymentIntent.retrieve(intent_id)
            key = f"booking-reversal-{session_id}-{intent_id}"
            if intent.status == "succeeded":
                options = {}
                if getattr(intent, "transfer_data", None):
                    options["reverse_transfer"] = True
                if getattr(intent, "application_fee_amount", None):
                    options["refund_application_fee"] = True
                sdk.Refund.create(payment_intent=intent_id, idempotency_key=key, **options)
            elif intent.status != "canceled":
                sdk.PaymentIntent.cancel(intent_id, idempotency_key=key)

        await asyncio.to_thread(reverse)

    async def create_connect_transfer(
        self,
        *,
        destination_account_id: str,
        amount_cents: int,
        currency: str = "usd",
        billing_session_id: int,
        transfer_group: str = "",
        metadata: Optional[Dict[str, str]] = None,
    ) -> dict:
        """Transfer net owner payout from platform balance to a lobby owner's Stripe Connect account
        for wallet-funded sessions (card-funded sessions settle automatically via transfer_data)."""
        amt = int(amount_cents)
        cur = (currency or "usd").lower()
        if amt <= 0:
            return {"mode": self.mode, "transfer_id": None, "amount_cents": 0, "status": "none"}
        if not destination_account_id:
            return {"mode": self.mode, "transfer_id": None, "amount_cents": amt, "status": "pending_connect"}
        if not self.is_live_configured or destination_account_id.startswith("acct_sim_"):
            return {
                "mode": "simulated",
                "transfer_id": f"tr_sim_{billing_session_id}_{secrets.token_hex(5)}",
                "amount_cents": amt,
                "currency": cur,
                "destination_account_id": destination_account_id,
                "status": "transferred",
            }

        def _call() -> dict:
            sdk = self._client()
            params: dict[str, Any] = {
                "amount": amt,
                "currency": cur,
                "destination": destination_account_id,
                "metadata": {"billing_session_id": str(billing_session_id), **(metadata or {})},
            }
            if transfer_group:
                params["transfer_group"] = transfer_group
            tr = sdk.Transfer.create(
                idempotency_key=f"{self.billing_mode}_wallet_payout_session_{billing_session_id}" if self.billing_mode == "sandbox" else f"wallet_payout_session_{billing_session_id}",
                **params,
            )
            return {
                "mode": self.mode,
                "transfer_id": tr["id"],
                "amount_cents": amt,
                "currency": cur,
                "destination_account_id": destination_account_id,
                "status": "transferred",
            }

        return await asyncio.to_thread(_call)

    async def ensure_customer(
        self,
        *,
        user_id: int,
        user_email: str,
        existing_customer_id: Optional[str] = None,
    ) -> str:
        """Ensure a Stripe Customer exists for wallet top-ups, subscriptions, and Billing Portal."""
        if existing_customer_id:
            if not self.is_live_configured or not existing_customer_id.startswith("cus_sim_"):
                return existing_customer_id
        if not self.is_live_configured:
            return existing_customer_id or f"cus_sim_{user_id}_{secrets.token_hex(4)}"

        def _call() -> str:
            sdk = self._client()
            kwargs: dict[str, Any] = {"metadata": {"user_id": str(user_id)}}
            if "@" in user_email:
                kwargs["email"] = user_email
            cus = sdk.Customer.create(**kwargs)
            return str(cus["id"])

        return await asyncio.to_thread(_call)

    async def create_topup_checkout_session(
        self,
        *,
        user_id: int,
        user_email: str,
        amount_cents: int,
        currency: str = "usd",
        customer_id: Optional[str] = None,
    ) -> dict:
        """Create a Stripe Checkout Session to top up a user's wallet balance."""
        cur = (currency or "usd").lower()
        amt = max(100, int(amount_cents))
        if not self.is_live_configured:
            cs_id = f"cs_sim_topup_{user_id}_{secrets.token_hex(6)}"
            return {
                "mode": "simulated",
                "checkout_session_id": cs_id,
                "checkout_url": None,
                "amount_cents": amt,
                "currency": cur,
                "publishable_key": "",
            }

        def _call() -> dict:
            sdk = self._client()
            params: dict[str, Any] = {
                "mode": "payment",
                "line_items": [
                    {
                        "price_data": {
                            "currency": cur,
                            "unit_amount": amt,
                            "product_data": {
                                "name": f"Robot Arena Wallet Top-Up (${amt / 100:.2f})",
                                "description": "Prepaid credits for reserving robots and virtual worlds",
                            },
                        },
                        "quantity": 1,
                    }
                ],
                "metadata": {
                    "kind": "wallet_topup",
                    "user_id": str(user_id),
                    "amount_cents": str(amt),
                    "currency": cur,
                },
                "success_url": f"{self.dashboard_url}?wallet_topup=success#home",
                "cancel_url": f"{self.dashboard_url}?wallet_topup=cancel#home",
            }
            if customer_id and not customer_id.startswith("cus_sim_"):
                params["customer"] = customer_id
            elif "@" in user_email:
                params["customer_email"] = user_email
            sess = sdk.checkout.Session.create(**params)
            return {
                "mode": self.mode,
                "checkout_session_id": sess["id"],
                "checkout_url": getattr(sess, "url", None),
                "amount_cents": amt,
                "currency": cur,
                "publishable_key": self.publishable_key,
            }

        return await asyncio.to_thread(_call)

    async def create_subscription_checkout_session(
        self,
        *,
        user_id: int,
        user_email: str,
        plan: dict,
        customer_id: Optional[str] = None,
    ) -> dict:
        """Create a Stripe Checkout Session (`mode='subscription'`) for a recurring monthly plan."""
        plan_id = str(plan["id"])
        cur = str(plan.get("currency") or "usd").lower()
        price_cents = int(plan["monthly_price_cents"])
        credit_cents = int(plan["monthly_credit_cents"])
        configured_price_id = self.price_ids.get(plan_id)

        if not self.is_live_configured:
            cs_id = f"cs_sim_sub_{user_id}_{plan_id}_{secrets.token_hex(5)}"
            sub_id = f"sub_sim_{user_id}_{plan_id}_{secrets.token_hex(5)}"
            return {
                "mode": "simulated",
                "checkout_session_id": cs_id,
                "stripe_subscription_id": sub_id,
                "stripe_price_id": configured_price_id or f"price_sim_{plan_id}",
                "checkout_url": None,
                "publishable_key": "",
            }

        def _call() -> dict:
            sdk = self._client()
            if configured_price_id:
                line_item: dict[str, Any] = {"price": configured_price_id, "quantity": 1}
            else:
                line_item = {
                    "price_data": {
                        "currency": cur,
                        "unit_amount": price_cents,
                        "recurring": {"interval": "month"},
                        "product_data": {
                            "name": f"Robot Arena {plan['name']} Plan",
                            "description": plan.get("description") or f"${credit_cents / 100:.2f}/mo in credits",
                        },
                    },
                    "quantity": 1,
                }
            params: dict[str, Any] = {
                "mode": "subscription",
                "line_items": [line_item],
                "metadata": {
                    "kind": "subscription",
                    "user_id": str(user_id),
                    "plan_id": plan_id,
                },
                "subscription_data": {
                    "metadata": {
                        "user_id": str(user_id),
                        "plan_id": plan_id,
                    }
                },
                "success_url": f"{self.dashboard_url}?subscription=success&plan={plan_id}#home",
                "cancel_url": f"{self.dashboard_url}?subscription=cancel#home",
            }
            if customer_id and not customer_id.startswith("cus_sim_"):
                params["customer"] = customer_id
            elif "@" in user_email:
                params["customer_email"] = user_email
            sess = sdk.checkout.Session.create(**params)
            return {
                "mode": self.mode,
                "checkout_session_id": sess["id"],
                "stripe_subscription_id": getattr(sess, "subscription", None),
                "stripe_price_id": configured_price_id or "",
                "checkout_url": getattr(sess, "url", None),
                "publishable_key": self.publishable_key,
            }

        return await asyncio.to_thread(_call)

    async def cancel_subscription(
        self,
        stripe_subscription_id: Optional[str],
        *,
        at_period_end: bool = True,
    ) -> dict:
        if not stripe_subscription_id or not self.is_live_configured or stripe_subscription_id.startswith("sub_sim_"):
            return {
                "mode": "simulated",
                "stripe_subscription_id": stripe_subscription_id,
                "cancel_at_period_end": at_period_end,
                "status": "active" if at_period_end else "canceled",
            }

        def _call() -> dict:
            sdk = self._client()
            if at_period_end:
                sub = sdk.Subscription.modify(stripe_subscription_id, cancel_at_period_end=True)
            else:
                sub = sdk.Subscription.cancel(stripe_subscription_id)
            return {
                "mode": self.mode,
                "stripe_subscription_id": sub["id"],
                "cancel_at_period_end": bool(getattr(sub, "cancel_at_period_end", False)),
                "status": sub["status"],
            }

        return await asyncio.to_thread(_call)

    async def create_billing_portal_session(self, customer_id: str) -> dict:
        if not self.is_live_configured or not customer_id or customer_id.startswith("cus_sim_"):
            return {
                "mode": "simulated",
                "portal_url": None,
                "message": "Simulated mode — configure Stripe keys to open the live Stripe Customer Portal",
            }

        def _call() -> dict:
            sdk = self._client()
            portal = sdk.billing_portal.Session.create(
                customer=customer_id,
                return_url=f"{self.dashboard_url}#home",
            )
            return {"mode": self.mode, "portal_url": portal["url"]}

        return await asyncio.to_thread(_call)

    def verify_webhook_event(self, payload: bytes, sig_header: str) -> dict:
        """Verify Stripe-Signature HMAC-SHA256 header and parse the webhook event."""
        if self.webhook_secret:
            if _stripe_sdk is not None:
                event = _stripe_sdk.Webhook.construct_event(
                    payload=payload,
                    sig_header=sig_header,
                    secret=self.webhook_secret,
                )
                if hasattr(event, "to_dict_recursive"):
                    return event.to_dict_recursive()
                if hasattr(event, "to_dict"):
                    return event.to_dict()
                return dict(event)
            # Pure-Python fallback matching Stripe's v1 HMAC-SHA256 spec
            if not verify_stripe_signature_hmac(payload, sig_header, self.webhook_secret):
                raise ValueError("Invalid Stripe webhook signature")
            return json.loads(payload.decode("utf-8"))
        # No webhook secret configured: accept unsigned events only in pure
        # simulated test mode (local dev). Anywhere else, fail closed.
        if not self.allows_simulation:
            raise ValueError("Stripe webhook secret is not configured; refusing unsigned event")
        return json.loads(payload.decode("utf-8"))


def verify_stripe_signature_hmac(
    payload: bytes,
    sig_header: str,
    secret: str,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify Stripe `Stripe-Signature: t=...,v1=...` header using HMAC-SHA256."""
    if not sig_header or not secret:
        return False
    ts = None
    sigs: List[str] = []
    for part in sig_header.split(","):
        part = part.strip()
        if part.startswith("t="):
            ts = part[2:]
        elif part.startswith("v1="):
            sigs.append(part[3:])
    if not ts or not sigs:
        return False
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    if tolerance_seconds > 0 and abs(int(time.time()) - ts_int) > tolerance_seconds:
        return False
    signed_payload = f"{ts}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)
