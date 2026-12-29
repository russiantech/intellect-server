"""Creator plan billing: price catalog, checkout metadata and idempotent activation.

Plan payments are ordinary ``Payment`` rows tagged ``metadata_json.type == "creator_plan"``
with ``creator_amount`` left NULL, so they never count towards any creator's earnings or
payouts (see ``services.payouts.balance``). The whole amount is platform revenue.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.core.entitlements import FEATURES, effective_plan
from app.models import User
from app.models.payments import Payment, PaymentStatus
from app.services import payouts

PLAN_TYPE = "creator_plan"
PERIOD_DAYS = {"monthly": 30, "yearly": 365}
SELLABLE = ("pro", "organisation")
LABELS = {"pro": "Pro", "organisation": "Organisation"}
BLURBS = {
    "pro": "Run live sessions for your learners.",
    "organisation": "Everything in Pro, plus learning paths.",
}


CURRENCIES = ("NGN", "USD")


def price(cfg: dict, plan: str, period: str, currency: str = "NGN") -> float:
    suffix = "_usd" if currency == "USD" else ""
    return float(cfg.get(f"plan_{plan}_{period}{suffix}") or 0)


def catalog(db: Session) -> list:
    cfg = payouts.settings(db)
    out = []
    for plan in SELLABLE:
        by_cur = {cur: {p: price(cfg, plan, p, cur) for p in PERIOD_DAYS} for cur in CURRENCIES}
        out.append({
            "plan": plan, "label": LABELS[plan], "blurb": BLURBS[plan],
            "features": sorted(FEATURES[plan]),
            "prices": by_cur["NGN"],                 # kept for older clients
            "prices_by_currency": by_cur,
            "available": any(v > 0 for cur in by_cur.values() for v in cur.values()),
        })
    return out


def is_plan_payment(p: Payment) -> bool:
    return isinstance(p.metadata_json, dict) and p.metadata_json.get("type") == PLAN_TYPE


def activate(db: Session, payment: Payment, paid_amount: Optional[float] = None) -> bool:
    """Grant/extend the plan for a successful plan payment. Idempotent. Returns True if applied now.

    ``paid_amount`` (NGN, from the gateway) must match what we charged, else nothing is granted.
    """
    meta = dict(payment.metadata_json or {})
    if meta.get("type") != PLAN_TYPE or meta.get("activated"):
        return False
    # Paystack can add its fee on top when the account passes fees to the customer, so
    # paying MORE than the price is fine; paying less never is.
    if paid_amount is not None and float(paid_amount) + 0.5 < float(payment.amount):
        return False
    plan, days = meta.get("plan"), int(meta.get("days") or 0)
    user = db.query(User).filter(User.id == payment.user_id).first()
    if plan not in SELLABLE or days <= 0 or not user:
        return False
    now = datetime.now(timezone.utc)
    start = now
    exp = user.creator_plan_expires_at
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    # Renewing the same live plan stacks time; switching plans starts from now.
    if user.creator_plan == plan and exp and exp > now and effective_plan(user) == plan:
        start = exp
    user.creator_plan = plan
    user.creator_plan_expires_at = start + timedelta(days=days)
    payment.tx_status = PaymentStatus.successful
    meta["activated"] = True
    payment.metadata_json = meta
    return True
