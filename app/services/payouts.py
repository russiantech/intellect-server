"""
Creator payouts.

Money model (ledger only — Intellect collects via Paystack; this moves the creator's share out):
  earned    = Σ Payment.creator_amount for successful (not refunded) sales of the user's courses/paths
  cleared   = earned from sales older than that item's refund window (creator-set, default 7 days)
  committed = Σ payouts in status held / processing / paid   (failed + rejected return to the balance)
  available = max(0, cleared - committed)

Guardrails (all enforced server-side): verified bank account, 48h cooldown after a bank change,
minimum amount, admin freeze, and automatic holds for admin review on high refund rate or a
brand-new creator requesting a large sum.
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Protocol

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.models import Course, LearningPath, Payment, User
from app.models.payments import PaymentStatus, Payout, PayoutAccount, PlatformSetting

logger = logging.getLogger(__name__)

COMMITTED = ("held", "processing", "paid", "awaiting_manual", "manual_processing")
MANUAL_CHANNELS = {
    "bank_transfer": "Bank transfer", "ussd": "USSD", "mobile_money": "Mobile money", "cash": "Cash",
    "cheque": "Cheque", "paystack_dashboard": "Paystack dashboard", "other": "Other",
}
# Gateway refusals that mean "this account cannot send transfers by API (yet)", not "this payout is bad":
# the payout is routed to the manual disbursement queue instead of failing.
GATEWAY_UNAVAILABLE = ("starter business", "third party payout", "third-party payout", "transfers are disabled",
                       "transfer is not enabled", "not enabled for transfers")


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


# key -> (env var, default, type, human label). Admin overrides (DB) win over env, env over default.
SETTING_DEFS = {
    "default_refund_days":  ("PAYOUT_DEFAULT_REFUND_DAYS", 7, int),
    "min_amount":           ("PAYOUT_MIN_AMOUNT", 5000, float),
    "bank_cooldown_hours":  ("PAYOUT_BANK_COOLDOWN_HOURS", 48, int),
    "max_refund_rate":      ("PAYOUT_MAX_REFUND_RATE", 0.03, float),
    "new_creator_days":     ("PAYOUT_NEW_CREATOR_DAYS", 14, int),
    "new_creator_limit":    ("PAYOUT_NEW_CREATOR_LIMIT", 100000, float),
    "auto_payouts_enabled": ("AUTO_PAYOUTS_ENABLED", False, bool),
    "auto_payouts_interval_minutes": ("AUTO_PAYOUTS_INTERVAL_MINUTES", 360, int),
    # auto = send through the gateway; manual = every payout waits for an admin to pay it out-of-band
    "payout_mode":          ("PAYOUT_MODE", "auto", str),
    # Course review: when on, a submitted course is published automatically if the review agent finds no blocking issue
    "course_auto_approve":  ("COURSE_AUTO_APPROVE", False, bool),
    # Creator plan prices (NGN). 0 = not on sale.
    "plan_pro_monthly":          ("PLAN_PRO_MONTHLY", 5000, float),
    "plan_pro_yearly":           ("PLAN_PRO_YEARLY", 50000, float),
    "plan_organisation_monthly": ("PLAN_ORGANISATION_MONTHLY", 15000, float),
    "plan_organisation_yearly":  ("PLAN_ORGANISATION_YEARLY", 150000, float),
    # Same plans priced in US dollars for international creators. 0 = not offered in USD.
    "plan_pro_monthly_usd":          ("PLAN_PRO_MONTHLY_USD", 5, float),
    "plan_pro_yearly_usd":           ("PLAN_PRO_YEARLY_USD", 50, float),
    "plan_organisation_monthly_usd": ("PLAN_ORGANISATION_MONTHLY_USD", 15, float),
    "plan_organisation_yearly_usd":  ("PLAN_ORGANISATION_YEARLY_USD", 150, float),
}


def _cast(raw, typ):
    if typ is bool:
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return typ(float(raw)) if typ is int else typ(raw)


def settings(db: Optional[Session] = None) -> dict:
    """Effective payout rules. Pass `db` to include admin overrides."""
    out = {}
    for key, (env, default, typ) in SETTING_DEFS.items():
        try:
            out[key] = _cast(os.getenv(env, default), typ)
        except (ValueError, TypeError):
            out[key] = default
    if db is not None:
        for row in db.query(PlatformSetting).filter(PlatformSetting.key.in_(list(SETTING_DEFS))):
            try:
                out[row.key] = _cast(row.value, SETTING_DEFS[row.key][2])
            except (ValueError, TypeError):
                pass
    return out


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    if d is not None and d.tzinfo is None:
        return d.replace(tzinfo=timezone.utc)
    return d


# ── Gateway ──────────────────────────────────────────────────────────────────
class PayoutGateway(Protocol):
    async def banks(self) -> list: ...
    async def resolve_account(self, account_number: str, bank_code: str) -> str: ...
    async def create_recipient(self, name: str, account_number: str, bank_code: str) -> str: ...
    async def transfer(self, amount: float, recipient_code: str, reference: str, reason: str) -> dict: ...
    async def refund(self, transaction_ref: str, amount: Optional[float] = None) -> dict: ...


class PaystackGateway:
    def __init__(self):
        from app.core.config import get_app_config
        cfg = get_app_config().payments_config.paystack
        self.key, self.base, self.timeout = cfg.secret_key, cfg.base_url.rstrip("/"), cfg.timeout

    async def _call(self, method: str, path: str, **kw) -> dict:
        if not self.key:
            raise HTTPException(503, "Payouts are not configured")
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.request(method, f"{self.base}{path}", headers={"Authorization": f"Bearer {self.key}"}, **kw)
            data = r.json()
        except Exception as e:  # network / bad JSON
            logger.error("Paystack %s %s failed: %s", method, path, e)
            raise HTTPException(502, "Could not reach the payment gateway")
        if not data.get("status"):
            raise HTTPException(400, data.get("message") or "Payment gateway rejected the request")
        return data["data"]

    async def banks(self) -> list:
        rows = await self._call("GET", "/bank", params={"country": "nigeria", "perPage": 200})
        return [{"name": b["name"], "code": b["code"]} for b in rows]

    async def resolve_account(self, account_number: str, bank_code: str) -> str:
        d = await self._call("GET", "/bank/resolve", params={"account_number": account_number, "bank_code": bank_code})
        return d["account_name"]

    async def create_recipient(self, name: str, account_number: str, bank_code: str) -> str:
        d = await self._call("POST", "/transferrecipient", json={
            "type": "nuban", "name": name, "account_number": account_number, "bank_code": bank_code, "currency": "NGN"})
        return d["recipient_code"]

    async def transfer(self, amount: float, recipient_code: str, reference: str, reason: str) -> dict:
        return await self._call("POST", "/transfer", json={
            "source": "balance", "amount": int(round(amount * 100)), "recipient": recipient_code,
            "reference": reference, "reason": reason})


    async def initialize(self, email: str, amount: float, reference: str, callback_url: str, metadata: dict,
                         currency: str = "NGN") -> dict:
        return await self._call("POST", "/transaction/initialize", json={
            "email": email, "amount": int(round(amount * 100)), "reference": reference,
            "callback_url": callback_url, "metadata": metadata, "currency": currency,
        })

    async def verify(self, reference: str) -> dict:
        return await self._call("GET", f"/transaction/verify/{reference}")

    async def refund(self, transaction_ref: str, amount: Optional[float] = None) -> dict:
        body = {"transaction": transaction_ref}
        if amount:
            body["amount"] = int(round(amount * 100))
        return await self._call("POST", "/refund", json=body)


def get_gateway() -> PayoutGateway:
    return PaystackGateway()


# ── Balance ──────────────────────────────────────────────────────────────────
def refund_days(payment, cfg: Optional[dict] = None) -> int:
    """Window snapshotted on the payment at purchase; older rows use the platform default."""
    d = payment.refund_window_days
    return (cfg or settings())["default_refund_days"] if d is None else max(0, int(d))


def balance(db: Session, user: User) -> dict:
    now = datetime.now(timezone.utc)
    cfg = settings(db)
    course_ids = [r[0] for r in db.query(Course.id).filter(Course.creator_id == user.id)]
    path_ids = [r[0] for r in db.query(LearningPath.id).filter(LearningPath.owner_id == user.id)]
    earned = cleared = 0.0
    next_clear: Optional[datetime] = None
    if course_ids or path_ids:
        from sqlalchemy import or_
        rows = db.query(Payment).options(joinedload(Payment.course), joinedload(Payment.path)).filter(
            or_(Payment.course_id.in_(course_ids or [-1]), Payment.path_id.in_(path_ids or [-1])),
            Payment.tx_status == PaymentStatus.successful,
            Payment.creator_amount.isnot(None),
        ).all()
        for p in rows:
            amt = float(p.creator_amount or 0)
            earned += amt
            clears_at = _aware(p.created_at) + timedelta(days=refund_days(p, cfg))
            if clears_at <= now:
                cleared += amt
            elif next_clear is None or clears_at < next_clear:
                next_clear = clears_at
    committed = sum(float(r.amount) for r in db.query(Payout).filter(
        Payout.user_id == user.id, Payout.status.in_(COMMITTED)))
    paid = sum(float(r.amount) for r in db.query(Payout).filter(Payout.user_id == user.id, Payout.status == "paid"))
    in_flight = committed - paid
    return {
        "currency": "NGN",
        "total_earned": round(earned, 2),
        "pending_clearance": round(earned - cleared, 2),
        "next_clearance_at": next_clear.isoformat() if next_clear else None,
        "withdrawn": round(paid, 2),
        "in_progress": round(in_flight, 2),
        "available": round(max(0.0, cleared - committed), 2),
        # Positive when refunds hit money that was already paid out; recovered from future earnings.
        "owed_back": round(max(0.0, committed - cleared), 2),
    }


# ── Guardrails ───────────────────────────────────────────────────────────────
def refund_rate(db: Session, user: User) -> tuple:
    since = datetime.now(timezone.utc) - timedelta(days=90)
    course_ids = [r[0] for r in db.query(Course.id).filter(Course.creator_id == user.id)]
    path_ids = [r[0] for r in db.query(LearningPath.id).filter(LearningPath.owner_id == user.id)]
    if not course_ids and not path_ids:
        return 0.0, 0
    from sqlalchemy import or_
    rows = db.query(Payment.tx_status).filter(
        or_(Payment.course_id.in_(course_ids or [-1]), Payment.path_id.in_(path_ids or [-1])),
        Payment.tx_status.in_([PaymentStatus.successful, PaymentStatus.refunded]),
        Payment.created_at >= since).all()
    total = len(rows)
    refunded = sum(1 for r in rows if r[0] == PaymentStatus.refunded)
    return (refunded / total if total else 0.0), total


def hold_reason(db: Session, user: User, amount: float) -> Optional[str]:
    cfg = settings(db)
    rate, n = refund_rate(db, user)
    if n >= 5 and rate > cfg["max_refund_rate"]:
        return f"Refund rate {rate:.1%} over the last 90 days is above {cfg['max_refund_rate']:.0%}"
    created = _aware(user.created_at)
    if created and datetime.now(timezone.utc) - created < timedelta(days=cfg["new_creator_days"]) \
            and amount > cfg["new_creator_limit"]:
        return f"New account requesting more than {cfg['new_creator_limit']:,.0f}"
    return None


def account_problem(acct: Optional[PayoutAccount], db: Optional[Session] = None) -> Optional[str]:
    if not acct or not acct.is_verified:
        return "Add and verify a bank account before withdrawing"
    if acct.frozen:
        return "Payouts are paused on your account. Please contact support"
    cooldown = settings(db)["bank_cooldown_hours"]
    changed = _aware(acct.bank_changed_at)
    if changed and datetime.now(timezone.utc) < changed + timedelta(hours=cooldown):
        until = changed + timedelta(hours=cooldown)
        return f"Bank details changed recently; withdrawals resume {until:%Y-%m-%d %H:%M} UTC"
    return None


def _snapshot(a: PayoutAccount) -> str:
    return f"{a.bank_name} ····{a.account_number[-4:]} ({a.account_name})"[:300]


def log_event(db: Session, payout: Payout, action: str, *, actor: Optional[User] = None, from_status: Optional[str] = None,
              channel: Optional[str] = None, reference: Optional[str] = None, comment: Optional[str] = None) -> None:
    from app.models.payments import PayoutEvent
    db.add(PayoutEvent(payout_id=payout.id, actor_id=actor.id if actor else None, action=action, from_status=from_status,
                       to_status=payout.status, channel=channel, reference=reference, comment=(comment or None) and comment[:500]))


def to_manual_queue(db: Session, payout: Payout, why: str, actor: Optional[User] = None) -> Payout:
    prev = payout.status
    payout.status, payout.disbursement_mode, payout.hold_reason = "awaiting_manual", "manual", why[:300]
    log_event(db, payout, "gateway_unavailable" if "gateway" in why.lower() else "manual_queue", actor=actor, from_status=prev, comment=why)
    db.commit()
    return payout


async def _send(db: Session, payout: Payout, acct: PayoutAccount, gateway: PayoutGateway) -> Payout:
    """Hand a payout to the gateway. A failure releases the funds (status=failed); a gateway that simply cannot send
    transfers for this account (e.g. Paystack 'starter business') moves the payout to the manual disbursement queue."""
    if settings(db)["payout_mode"] == "manual":
        return to_manual_queue(db, payout, "Manual disbursement is enabled: an administrator will pay this out")
    prev = payout.status
    try:
        res = await gateway.transfer(payout.amount, acct.recipient_code, payout.reference, "Intellect creator payout")
        payout.transfer_code = (res or {}).get("transfer_code")
        if (res or {}).get("status") == "success":
            payout.status, payout.paid_at = "paid", datetime.now(timezone.utc)
        else:
            payout.status = "processing"
        log_event(db, payout, "gateway_sent", from_status=prev, reference=payout.transfer_code)
        db.commit()
    except HTTPException as e:
        detail = str(e.detail)
        if e.status_code < 500 and any(m in detail.lower() for m in GATEWAY_UNAVAILABLE):
            logger.warning("Gateway cannot send payout %s (%s): routing to manual disbursement", payout.id, detail)
            return to_manual_queue(db, payout, f"Gateway transfers unavailable ({detail[:150]}); awaiting manual disbursement")
        payout.status, payout.failure_reason = "failed", detail[:300]
        log_event(db, payout, "failed", from_status=prev, comment=detail)
        db.commit()
        raise
    return payout


async def request_payout(db: Session, user: User, gateway: PayoutGateway, amount: Optional[float] = None,
                         source: str = "manual") -> Payout:
    acct = db.query(PayoutAccount).filter(PayoutAccount.user_id == user.id).first()
    problem = account_problem(acct, db)
    if problem:
        raise HTTPException(400, problem)
    cfg = settings(db)
    avail = balance(db, user)["available"]
    amount = round(float(amount if amount is not None else avail), 2)
    if amount < cfg["min_amount"]:
        raise HTTPException(400, f"Minimum withdrawal is ₦{cfg['min_amount']:,.0f}")
    if amount > avail + 0.001:
        raise HTTPException(400, f"Only ₦{avail:,.2f} is available to withdraw")
    # one outstanding request at a time: prevents double-submits draining the same balance twice
    if db.query(Payout.id).filter(Payout.user_id == user.id, Payout.status.in_(("held", "processing"))).first():
        raise HTTPException(409, "You already have a payout in progress")

    reason = hold_reason(db, user, amount)
    payout = Payout(user_id=user.id, amount=amount, status="held" if reason else "processing", source=source,
                    reference=f"po-{uuid.uuid4().hex}", hold_reason=reason, bank_snapshot=_snapshot(acct))
    db.add(payout)
    db.flush()
    log_event(db, payout, "held" if reason else "requested", actor=user, comment=reason)
    from app.services.notify import admin_ids, notify
    notify(db, admin_ids(db), event="payout.requested", title="Payout request needs attention" if reason else "New payout request",
           body=f"{user.name or user.username} requested a payout of NGN {amount:,.2f}." + (f" Held for review: {reason}." if reason else ""),
           link="/admin/payouts", kind="warning" if reason else "info", cta="Review payouts", email=bool(reason),
           details=[("Creator", user.name or user.username), ("Amount", f"NGN {amount:,.2f}"), ("Reference", payout.reference)])
    db.commit()
    db.refresh(payout)
    if reason:
        return payout
    return await _send(db, payout, acct, gateway)


async def run_auto_payouts(db: Session, gateway: PayoutGateway) -> dict:
    """Pay out every opted-in creator whose cleared balance reached the minimum. Safe to run repeatedly."""
    out = {"paid": 0, "held": 0, "skipped": 0, "errors": 0}
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    accts = db.query(PayoutAccount).filter(PayoutAccount.auto_payout == True, PayoutAccount.is_verified == True,  # noqa: E712
                                           PayoutAccount.frozen == False).all()  # noqa: E712
    for acct in accts:
        user = db.query(User).filter(User.id == acct.user_id).first()
        if not user or account_problem(acct, db) or balance(db, user)["available"] < settings(db)["min_amount"]:
            out["skipped"] += 1
            continue
        if db.query(Payout.id).filter(Payout.user_id == user.id, Payout.created_at >= recent).first():
            out["skipped"] += 1
            continue
        try:
            p = await request_payout(db, user, gateway, source="auto")
            out["held" if p.status == "held" else "paid"] += 1
        except HTTPException as e:
            logger.warning("auto payout for user %s skipped: %s", user.id, e.detail)
            out["errors"] += 1
    return out
