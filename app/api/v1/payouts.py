"""Creator payouts: bank account, balance, withdrawals, and admin oversight."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps.auth import require_admin, require_creator_or_admin
from app.core.performance.cache_config import cache
from app.db.database import get_db
from app.models import User, Enrollment
from app.models.payments import (EnrollmentStatus, PathEnrollment, Payment, PaymentStatus, Payout,
                                 PayoutAccount, PlatformSetting)
from app.services import payouts as svc

router = APIRouter(prefix="/payouts", tags=["Payouts"])
logger = logging.getLogger(__name__)


class AccountIn(BaseModel):
    bank_code: str = Field(..., min_length=2, max_length=20)
    bank_name: str = Field(..., min_length=2, max_length=120)
    account_number: str = Field(..., pattern=r"^\d{10}$")


class AutoIn(BaseModel):
    auto_payout: bool


class WithdrawIn(BaseModel):
    amount: Optional[float] = Field(None, gt=0)


class FreezeIn(BaseModel):
    frozen: bool
    reason: Optional[str] = Field(None, max_length=300)


class RejectIn(BaseModel):
    reason: Optional[str] = Field(None, max_length=300)


def _acct(a: Optional[PayoutAccount]) -> Optional[dict]:
    if not a:
        return None
    return {"bank_name": a.bank_name, "bank_code": a.bank_code, "account_name": a.account_name,
            "account_number_masked": "······" + a.account_number[-4:], "is_verified": a.is_verified,
            "auto_payout": a.auto_payout, "frozen": a.frozen,
            "bank_changed_at": a.bank_changed_at.isoformat() if a.bank_changed_at else None}


def _payout(p: Payout) -> dict:
    return {"id": p.id, "amount": p.amount, "currency": p.currency, "status": p.status, "source": p.source,
            "reference": p.reference, "bank": p.bank_snapshot, "hold_reason": p.hold_reason,
            "failure_reason": p.failure_reason, "created_at": p.created_at.isoformat() if p.created_at else None,
            "paid_at": p.paid_at.isoformat() if p.paid_at else None}


@router.get("/banks")
async def banks(user: User = Depends(require_creator_or_admin), gw=Depends(svc.get_gateway)):
    hit = cache.get("payouts:banks")
    if hit is None:
        hit = await gw.banks()
        cache.set("payouts:banks", hit, ttl=86400)
    return hit


@router.post("/account/resolve")
async def resolve(payload: AccountIn, user: User = Depends(require_creator_or_admin), gw=Depends(svc.get_gateway)):
    return {"account_name": await gw.resolve_account(payload.account_number, payload.bank_code)}


@router.put("/account")
async def save_account(
    payload: AccountIn, user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db), gw=Depends(svc.get_gateway),
):
    """Verify with the bank, then save. Changing an existing account starts a withdrawal cooldown."""
    name = await gw.resolve_account(payload.account_number, payload.bank_code)
    code = await gw.create_recipient(name, payload.account_number, payload.bank_code)
    a = db.query(PayoutAccount).filter(PayoutAccount.user_id == user.id).first()
    if a is None:
        a = PayoutAccount(user_id=user.id, bank_name=payload.bank_name, bank_code=payload.bank_code,
                          account_number=payload.account_number, account_name=name, recipient_code=code, is_verified=True)
        db.add(a)
    else:
        if (a.bank_code, a.account_number) != (payload.bank_code, payload.account_number):
            a.bank_changed_at = datetime.now(timezone.utc)
        a.bank_name, a.bank_code, a.account_number = payload.bank_name, payload.bank_code, payload.account_number
        a.account_name, a.recipient_code, a.is_verified = name, code, True
    db.commit()
    return _acct(a)


@router.patch("/account")
async def set_auto(payload: AutoIn, user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    a = db.query(PayoutAccount).filter(PayoutAccount.user_id == user.id).first()
    if not a:
        raise HTTPException(400, "Add a bank account first")
    a.auto_payout = payload.auto_payout
    db.commit()
    return _acct(a)


@router.get("/summary")
async def summary(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    a = db.query(PayoutAccount).filter(PayoutAccount.user_id == user.id).first()
    cfg = svc.settings(db)
    recent = db.query(Payout).filter(Payout.user_id == user.id).order_by(Payout.id.desc()).limit(20).all()
    return {
        "balance": svc.balance(db, user), "account": _acct(a),
        "can_withdraw_blocker": svc.account_problem(a, db),
        "min_amount": cfg["min_amount"], "default_refund_days": cfg["default_refund_days"],
        "payouts": [_payout(p) for p in recent],
    }


@router.post("/withdraw", status_code=201)
async def withdraw(
    payload: WithdrawIn, user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db), gw=Depends(svc.get_gateway),
):
    p = await svc.request_payout(db, user, gw, amount=payload.amount, source="manual")
    return _payout(p)


# ── Admin ────────────────────────────────────────────────────────────────────
@router.get("/admin/list")
async def admin_list(
    status: Optional[str] = Query(None), page: int = Query(1, ge=1),
    admin: User = Depends(require_admin), db: Session = Depends(get_db),
):
    q = db.query(Payout, User).join(User, User.id == Payout.user_id)
    if status:
        q = q.filter(Payout.status == status)
    rows = q.order_by(Payout.id.desc()).offset((page - 1) * 50).limit(50).all()
    return [{**_payout(p), "user": {"id": u.id, "name": u.name, "username": u.username},
             "refund_rate": round(svc.refund_rate(db, u)[0], 4)} for p, u in rows]


@router.post("/admin/{payout_id}/approve")
async def admin_approve(payout_id: int, admin: User = Depends(require_admin),
                        db: Session = Depends(get_db), gw=Depends(svc.get_gateway)):
    p = db.query(Payout).filter(Payout.id == payout_id).first()
    if not p:
        raise HTTPException(404, "Payout not found")
    if p.status != "held":
        raise HTTPException(409, f"Payout is {p.status}")
    a = db.query(PayoutAccount).filter(PayoutAccount.user_id == p.user_id).first()
    problem = svc.account_problem(a, db)
    if problem:
        raise HTTPException(400, problem)
    p.decided_by_id = admin.id
    p.status = "processing"
    db.commit()
    return _payout(await svc._send(db, p, a, gw))


@router.post("/admin/{payout_id}/reject")
async def admin_reject(payout_id: int, payload: RejectIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    p = db.query(Payout).filter(Payout.id == payout_id).first()
    if not p:
        raise HTTPException(404, "Payout not found")
    if p.status != "held":
        raise HTTPException(409, f"Payout is {p.status}")
    p.status, p.decided_by_id, p.failure_reason = "rejected", admin.id, (payload.reason or "Rejected by admin")
    db.commit()
    return _payout(p)


@router.post("/admin/accounts/{user_id}/freeze")
async def admin_freeze(user_id: int, payload: FreezeIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    a = db.query(PayoutAccount).filter(PayoutAccount.user_id == user_id).first()
    if not a:
        raise HTTPException(404, "No payout account for this user")
    a.frozen, a.frozen_reason = payload.frozen, (payload.reason if payload.frozen else None)
    db.commit()
    return _acct(a)


@router.post("/admin/run-auto")
async def admin_run_auto(admin: User = Depends(require_admin), db: Session = Depends(get_db), gw=Depends(svc.get_gateway)):
    return await svc.run_auto_payouts(db, gw)


# ── Admin: configurable rules ────────────────────────────────────────────────
class SettingsIn(BaseModel):
    default_refund_days: Optional[int] = Field(None, ge=0, le=30)
    min_amount: Optional[float] = Field(None, ge=0)
    bank_cooldown_hours: Optional[int] = Field(None, ge=0, le=720)
    max_refund_rate: Optional[float] = Field(None, ge=0, le=1)
    new_creator_days: Optional[int] = Field(None, ge=0, le=365)
    new_creator_limit: Optional[float] = Field(None, ge=0)
    auto_payouts_enabled: Optional[bool] = None
    auto_payouts_interval_minutes: Optional[int] = Field(None, ge=15, le=10080)
    plan_pro_monthly: Optional[float] = Field(None, ge=0, le=10_000_000)
    plan_pro_yearly: Optional[float] = Field(None, ge=0, le=100_000_000)
    plan_organisation_monthly: Optional[float] = Field(None, ge=0, le=10_000_000)
    plan_organisation_yearly: Optional[float] = Field(None, ge=0, le=100_000_000)
    plan_pro_monthly_usd: Optional[float] = Field(None, ge=0, le=100_000)
    plan_pro_yearly_usd: Optional[float] = Field(None, ge=0, le=1_000_000)
    plan_organisation_monthly_usd: Optional[float] = Field(None, ge=0, le=100_000)
    plan_organisation_yearly_usd: Optional[float] = Field(None, ge=0, le=1_000_000)


@router.get("/admin/settings")
async def admin_get_settings(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return svc.settings(db)


@router.put("/admin/settings")
async def admin_put_settings(payload: SettingsIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    for key, val in payload.model_dump(exclude_none=True).items():
        raw = str(val).lower() if isinstance(val, bool) else str(val)
        row = db.query(PlatformSetting).filter(PlatformSetting.key == key).first()
        if row:
            row.value, row.updated_by_id = raw, admin.id
        else:
            db.add(PlatformSetting(key=key, value=raw, updated_by_id=admin.id))
    db.commit()
    return svc.settings(db)


# ── Admin: refunds ───────────────────────────────────────────────────────────
class RefundIn(BaseModel):
    reason: Optional[str] = Field(None, max_length=300)
    gateway_refund: bool = False     # also return the money to the buyer through Paystack
    force: bool = False              # refund even though the creator's refund period has ended


def _item_title(p: Payment) -> str:
    return (p.course.title if p.course_id and p.course else (p.path.title if p.path_id and p.path else "—"))


@router.get("/admin/payments")
async def admin_payments(
    status: str = Query("successful"), page: int = Query(1, ge=1),
    admin: User = Depends(require_admin), db: Session = Depends(get_db),
):
    cfg = svc.settings(db)
    now = datetime.now(timezone.utc)
    try:
        st = PaymentStatus(status)
    except ValueError:
        raise HTTPException(422, "Invalid status")
    rows = db.query(Payment, User).join(User, User.id == Payment.user_id).filter(
        Payment.tx_status == st, Payment.creator_amount.isnot(None),
    ).order_by(Payment.id.desc()).offset((page - 1) * 50).limit(50).all()
    out = []
    for p, u in rows:
        until = svc._aware(p.created_at) + timedelta(days=svc.refund_days(p, cfg))
        out.append({"id": p.id, "ref": p.tx_ref, "amount": p.amount, "currency": p.currency, "status": p.tx_status.value
                    if hasattr(p.tx_status, "value") else p.tx_status, "item": _item_title(p),
                    "buyer": {"id": u.id, "name": u.name, "username": u.username},
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "refundable_until": until.isoformat(), "within_window": now <= until})
    return out


@router.post("/admin/payments/{payment_id}/refund")
async def admin_refund(
    payment_id: int, payload: RefundIn,
    admin: User = Depends(require_admin), db: Session = Depends(get_db), gw=Depends(svc.get_gateway),
):
    """Mark a sale refunded: it leaves the creator's earnings, the buyer's access is ended, and (optionally)
    the money goes back to the buyer through Paystack. Honours the creator's refund period unless `force`."""
    p = db.query(Payment).filter(Payment.id == payment_id).first()
    if not p:
        raise HTTPException(404, "Payment not found")
    if p.tx_status == PaymentStatus.refunded:
        raise HTTPException(409, "Already refunded")
    if p.tx_status != PaymentStatus.successful:
        raise HTTPException(409, "Only successful payments can be refunded")
    cfg = svc.settings(db)
    until = svc._aware(p.created_at) + timedelta(days=svc.refund_days(p, cfg))
    if datetime.now(timezone.utc) > until and not payload.force:
        raise HTTPException(400, f"The refund period ended on {until:%Y-%m-%d}. Use force to override")
    if payload.gateway_refund:
        if not p.tx_ref:
            raise HTTPException(400, "No gateway reference on this payment")
        await gw.refund(p.tx_ref)          # raises (and changes nothing) if the gateway refuses
    p.tx_status = PaymentStatus.refunded
    meta = dict(p.metadata_json or {})
    meta["refund"] = {"by": admin.id, "reason": payload.reason, "at": datetime.now(timezone.utc).isoformat(),
                      "gateway": payload.gateway_refund, "forced": payload.force}
    p.metadata_json = meta
    # End access unless another successful payment still covers it (e.g. subscription renewals).
    def _still_paid(**kw) -> bool:
        conds = [getattr(Payment, k) == v for k, v in kw.items()]
        return db.query(Payment.id).filter(Payment.user_id == p.user_id, Payment.id != p.id,
                                           Payment.tx_status == PaymentStatus.successful, *conds).first() is not None
    if p.course_id and not _still_paid(course_id=p.course_id):
        for e in db.query(Enrollment).filter(Enrollment.user_id == p.user_id, Enrollment.course_id == p.course_id):
            e.status = EnrollmentStatus.dropped
    if p.path_id and not _still_paid(path_id=p.path_id):
        for pe in db.query(PathEnrollment).filter(PathEnrollment.user_id == p.user_id, PathEnrollment.path_id == p.path_id):
            pe.status = EnrollmentStatus.dropped
            for e in pe.course_enrollments:
                e.status = EnrollmentStatus.dropped
    db.commit()
    return {"id": p.id, "status": "refunded"}
