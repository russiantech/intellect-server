from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.models.payments import Payment, PaymentStatus, Payout, PayoutAccount
from app.services import payouts as svc
from tests.conftest import H

P = "/api/v1/payouts"


class FakeGateway:
    def __init__(self):
        self.transfers, self.fail = [], False
        self.refunds, self.fail_refund = [], False

    async def banks(self):
        return [{"name": "Test Bank", "code": "058"}]

    async def resolve_account(self, n, c):
        return "ADA LOVELACE"

    async def create_recipient(self, name, n, c):
        return "RCP_test"

    async def refund(self, ref, amount=None):
        if self.fail_refund:
            raise HTTPException(400, "Refund rejected")
        self.refunds.append(ref)
        return {}

    async def transfer(self, amount, recipient, reference, reason):
        if self.fail:
            raise HTTPException(400, "Insufficient balance")
        self.transfers.append((amount, reference))
        return {"transfer_code": "TRF_1", "status": "pending"}


@pytest.fixture()
def gw(client):
    g = FakeGateway()
    client.app.dependency_overrides[svc.get_gateway] = lambda: g
    yield g
    client.app.dependency_overrides.pop(svc.get_gateway, None)


def _sale(db, buyer, course, amount, days_ago, ref, status=PaymentStatus.successful, window=None):
    p = Payment(tx_ref=ref, amount=amount / 0.7, creator_amount=amount, platform_amount=amount / 0.7 - amount,
                tx_status=status, currency="NGN", user_id=buyer.id, course_id=course.id,
                refund_window_days=window,
                created_at=datetime.now(timezone.utc) - timedelta(days=days_ago))
    db.add(p); db.commit()
    return p


def _account(client, user, **over):
    body = {"bank_code": "058", "bank_name": "Test Bank", "account_number": "0123456789"}
    body.update(over)
    return client.put(f"{P}/account", json=body, headers=H(user))


def _creator_with_sales(make, db, *sales):
    c = make.user("creator")
    course = make.course(c)
    buyer = make.user("student")
    for i, (amt, days, kw) in enumerate(sales):
        _sale(db, buyer, course, amt, days, f"r{c.id}-{i}", **kw)
    return c, course


def test_balance_splits_pending_vs_cleared_using_snapshotted_window(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (10000, 10, {}), (4000, 2, {}), (6000, 2, {"window": 0}), (3000, 20, {"status": PaymentStatus.refunded}))
    b = client.get(f"{P}/summary", headers=H(c)).json()["balance"]
    assert b["total_earned"] == 20000          # refunded sale excluded
    assert b["available"] == 16000             # 10000 (older than 7d) + 6000 (creator set no-refund window)
    assert b["pending_clearance"] == 4000 and b["next_clearance_at"]


def test_cannot_withdraw_without_verified_account(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}))
    r = client.post(f"{P}/withdraw", json={}, headers=H(c))
    assert r.status_code == 400 and "bank account" in r.json()["detail"]


def test_withdraw_moves_available_to_in_progress_and_blocks_overdraw(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}), (9000, 1, {}))
    assert _account(client, c).status_code == 200
    r = client.post(f"{P}/withdraw", json={"amount": 25000}, headers=H(c))
    assert r.status_code == 400                                   # only 20000 cleared
    r = client.post(f"{P}/withdraw", json={"amount": 1000}, headers=H(c))
    assert r.status_code == 400 and "Minimum" in r.json()["detail"]
    r = client.post(f"{P}/withdraw", json={"amount": 12000}, headers=H(c))
    assert r.status_code == 201 and r.json()["status"] == "processing"
    assert gw.transfers[0][0] == 12000
    s = client.get(f"{P}/summary", headers=H(c)).json()
    assert s["balance"]["available"] == 8000 and s["balance"]["in_progress"] == 12000
    # second request while one is in flight is refused (no double-spend)
    assert client.post(f"{P}/withdraw", json={"amount": 6000}, headers=H(c)).status_code == 409


def test_failed_transfer_releases_funds(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}))
    _account(client, c)
    gw.fail = True
    assert client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c)).status_code == 400
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["available"] == 20000


def test_bank_change_cooldown_and_freeze(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}))
    _account(client, c)
    _account(client, c, account_number="0999999999")            # change -> cooldown
    r = client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c))
    assert r.status_code == 400 and "changed recently" in r.json()["detail"]
    acct = db.query(PayoutAccount).filter_by(user_id=c.id).first()
    acct.bank_changed_at = datetime.now(timezone.utc) - timedelta(hours=49); db.commit()
    assert client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c)).status_code == 201
    admin = make.user("admin")
    po = db.query(Payout).first(); po.status = "paid"; db.commit()
    assert client.post(f"{P}/admin/accounts/{c.id}/freeze", json={"frozen": True, "reason": "review"}, headers=H(admin)).status_code == 200
    assert "paused" in client.post(f"{P}/withdraw", json={"amount": 6000}, headers=H(c)).json()["detail"]


def test_high_refund_rate_holds_payout_for_admin(client, make, db, gw):
    sales = [(5000, 30, {})] * 5 + [(5000, 30, {"status": PaymentStatus.refunded})]
    c, _ = _creator_with_sales(make, db, *sales)
    _account(client, c)
    r = client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c))
    assert r.status_code == 201 and r.json()["status"] == "held" and "Refund rate" in r.json()["hold_reason"]
    assert gw.transfers == []
    admin = make.user("admin")
    pid = r.json()["id"]
    assert client.post(f"{P}/admin/{pid}/approve", headers=H(c)).status_code == 403
    ok = client.post(f"{P}/admin/{pid}/approve", headers=H(admin))
    assert ok.status_code == 200 and ok.json()["status"] == "processing" and len(gw.transfers) == 1


def test_admin_reject_returns_funds(client, make, db, gw):
    sales = [(5000, 30, {})] * 5 + [(5000, 30, {"status": PaymentStatus.refunded})]
    c, _ = _creator_with_sales(make, db, *sales)
    _account(client, c)
    pid = client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c)).json()["id"]
    admin = make.user("admin")
    assert client.post(f"{P}/admin/{pid}/reject", json={"reason": "fraud check"}, headers=H(admin)).json()["status"] == "rejected"
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["available"] == 25000


def test_auto_payout_pays_opted_in_creators_once(client, make, db, gw):
    a, _ = _creator_with_sales(make, db, (20000, 30, {}))
    b, _ = _creator_with_sales(make, db, (20000, 30, {}))
    for u in (a, b):
        _account(client, u)
    client.patch(f"{P}/account", json={"auto_payout": True}, headers=H(a))      # only A opts in
    admin = make.user("admin")
    assert client.post(f"{P}/admin/run-auto", headers=H(admin)).json()["paid"] == 1
    assert [t[0] for t in gw.transfers] == [20000]
    assert client.post(f"{P}/admin/run-auto", headers=H(admin)).json()["paid"] == 0   # idempotent


def test_students_and_strangers_cannot_use_payouts(client, make, gw):
    s = make.user("student")
    assert client.get(f"{P}/summary", headers=H(s)).status_code == 403
    c = make.user("creator")
    assert client.get(f"{P}/admin/list", headers=H(c)).status_code == 403


# ── admin settings + refunds ────────────────────────────────────────────────
def test_admin_settings_override_env_defaults_and_apply(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 2, {}))          # 2 days old: pending under the 7-day default
    admin = make.user("admin")
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["available"] == 0
    assert client.put(f"{P}/admin/settings", json={"default_refund_days": 1, "min_amount": 1000}, headers=H(c)).status_code == 403
    s = client.put(f"{P}/admin/settings", json={"default_refund_days": 1, "min_amount": 1000, "auto_payouts_enabled": True}, headers=H(admin)).json()
    assert s["default_refund_days"] == 1 and s["min_amount"] == 1000 and s["auto_payouts_enabled"] is True
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["available"] == 20000
    assert client.put(f"{P}/admin/settings", json={"max_refund_rate": 5}, headers=H(admin)).status_code == 422


def test_admin_refund_removes_earnings_and_access_and_respects_window(client, make, db, gw):
    c, course = _creator_with_sales(make, db, (10000, 1, {}), (10000, 20, {}))
    buyer = db.query(Payment).first().user_id
    from app.models import Enrollment, User
    make.enroll(db.get(User, buyer), course)
    admin = make.user("admin")
    pays = {p["created_at"]: p for p in client.get(f"{P}/admin/payments", headers=H(admin)).json()}
    recent, old = sorted(pays.values(), key=lambda p: p["created_at"], reverse=True)
    assert recent["within_window"] and not old["within_window"]
    assert client.post(f"{P}/admin/payments/{recent['id']}/refund", json={}, headers=H(c)).status_code == 403
    r = client.post(f"{P}/admin/payments/{old['id']}/refund", json={}, headers=H(admin))
    assert r.status_code == 400 and "refund period ended" in r.json()["detail"]
    r = client.post(f"{P}/admin/payments/{recent['id']}/refund", json={"reason": "duplicate", "gateway_refund": True}, headers=H(admin))
    assert r.status_code == 200 and gw.refunds == ["r%s-0" % c.id]
    assert client.post(f"{P}/admin/payments/{recent['id']}/refund", json={}, headers=H(admin)).status_code == 409
    db.expire_all()
    assert db.query(Enrollment).filter_by(user_id=buyer).first().status.value == "active"   # older paid sale still covers access
    b = client.get(f"{P}/summary", headers=H(c)).json()["balance"]
    assert b["total_earned"] == 10000
    # forced refund past the window works
    assert client.post(f"{P}/admin/payments/{old['id']}/refund", json={"force": True}, headers=H(admin)).status_code == 200
    db.expire_all()
    assert db.query(Enrollment).filter_by(user_id=buyer).first().status.value == "dropped"   # nothing paid remains


def test_refund_after_payout_shows_amount_owed_back(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}))
    _account(client, c)
    client.post(f"{P}/withdraw", json={}, headers=H(c))
    admin = make.user("admin")
    pid = client.get(f"{P}/admin/payments", headers=H(admin)).json()[0]["id"]
    assert client.post(f"{P}/admin/payments/{pid}/refund", json={"force": True}, headers=H(admin)).status_code == 200
    b = client.get(f"{P}/summary", headers=H(c)).json()["balance"]
    assert b["available"] == 0 and b["owed_back"] == 20000


def test_refund_gateway_failure_changes_nothing(client, make, db, gw):
    c, _ = _creator_with_sales(make, db, (10000, 1, {}))
    admin = make.user("admin")
    pid = client.get(f"{P}/admin/payments", headers=H(admin)).json()[0]["id"]
    gw.fail_refund = True
    assert client.post(f"{P}/admin/payments/{pid}/refund", json={"gateway_refund": True}, headers=H(admin)).status_code == 400
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["total_earned"] == 10000
