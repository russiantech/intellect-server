import hashlib, hmac, json
from datetime import datetime, timedelta, timezone

import pytest

from app.models.payments import Payment, PaymentStatus
from app.services import payouts as svc
from tests.conftest import H

P = "/api/v1/creator"


class PlanGateway:
    def __init__(self):
        self.status, self.amount_override, self.inits = "success", None, []

    async def initialize(self, email, amount, reference, callback_url, metadata, currency="NGN"):
        self.inits.append((email, amount, reference, callback_url, metadata, currency))
        return {"authorization_url": "https://checkout.paystack.com/x", "reference": reference}

    async def verify(self, reference):
        amt = self.amount_override if self.amount_override is not None else self.inits[-1][1]
        return {"status": self.status, "id": 99, "amount": int(amt * 100), "currency": self.inits[-1][5]}


@pytest.fixture()
def gw(client):
    g = PlanGateway()
    client.app.dependency_overrides[svc.get_gateway] = lambda: g
    yield g
    client.app.dependency_overrides.pop(svc.get_gateway, None)


def _checkout(client, user, plan="pro", period="monthly"):
    return client.post(f"{P}/plan/checkout", json={"plan": plan, "period": period}, headers=H(user))


def test_catalog_listed(client, make):
    u = make.user("creator")
    r = client.get(f"{P}/plan", headers=H(u))
    assert r.status_code == 200
    cat = {c["plan"]: c for c in r.json()["catalog"]}
    assert cat["pro"]["prices"]["monthly"] == 5000 and cat["organisation"]["available"]


def test_checkout_verify_activates_pro(client, make, db, gw):
    u = make.user("creator")
    r = _checkout(client, u)
    assert r.status_code == 200, r.text
    ref = r.json()["reference"]
    assert gw.inits[0][3].endswith("/creator/plan")
    # Not active until paid
    gw.status = "ongoing"
    assert client.get(f"{P}/plan", headers=H(u)).json()["plan"] == "free"
    gw.status = "success"
    v = client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    assert v.status_code == 200 and v.json()["plan"]["plan"] == "pro"
    assert "live_sessions" in v.json()["plan"]["features"]
    # Verify twice does not stack
    db.expire_all()
    first = db.get(type(u), u.id).creator_plan_expires_at
    client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    db.expire_all()
    assert db.get(type(u), u.id).creator_plan_expires_at == first


def test_unpaid_does_not_activate(client, make, gw):
    u = make.user("creator")
    ref = _checkout(client, u).json()["reference"]
    gw.status = "abandoned"
    v = client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    assert v.status_code == 200 and v.json()["paid"] is False
    assert client.get(f"{P}/plan", headers=H(u)).json()["plan"] == "free"


def test_amount_mismatch_blocks_activation(client, make, gw):
    u = make.user("creator")
    ref = _checkout(client, u).json()["reference"]
    gw.amount_override = 100
    assert client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u)).status_code == 409
    assert client.get(f"{P}/plan", headers=H(u)).json()["plan"] == "free"


def test_renewal_extends_and_upgrade_resets(client, make, db, gw):
    u = make.user("creator")
    for _ in range(2):
        ref = _checkout(client, u).json()["reference"]
        client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    db.expire_all()
    exp = db.get(type(u), u.id).creator_plan_expires_at.replace(tzinfo=timezone.utc)
    assert exp > datetime.now(timezone.utc) + timedelta(days=59)
    ref = _checkout(client, u, "organisation", "yearly").json()["reference"]
    client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    db.expire_all()
    row = db.get(type(u), u.id)
    assert row.creator_plan == "organisation"
    assert row.creator_plan_expires_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) + timedelta(days=364)


def test_cannot_verify_someone_elses_payment(client, make, gw):
    a, b = make.user("creator"), make.user("creator")
    ref = _checkout(client, a).json()["reference"]
    assert client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(b)).status_code == 404


def test_bad_inputs_and_unpriced_plan(client, make, db, gw):
    u = make.user("creator")
    admin = make.user("admin")
    assert _checkout(client, u, "free").status_code == 400
    assert _checkout(client, u, "pro", "weekly").status_code == 400
    r = client.put("/api/v1/payouts/admin/settings", json={"plan_pro_monthly": 0}, headers=H(admin))
    assert r.status_code == 200
    assert _checkout(client, u, "pro", "monthly").status_code == 400
    assert _checkout(client, u, "pro", "yearly").status_code == 200


def test_admin_can_change_price(client, make, gw):
    u, admin = make.user("creator"), make.user("admin")
    client.put("/api/v1/payouts/admin/settings", json={"plan_pro_monthly": 7500}, headers=H(admin))
    r = _checkout(client, u)
    assert r.json()["amount"] == 7500


def test_webhook_activates_and_is_excluded_from_earnings(client, make, db, gw, monkeypatch):
    from app.core.config import get_app_config
    monkeypatch.setattr(get_app_config().payments_config.paystack, "secret_key", "sk_test_x", raising=False)
    u = make.user("creator")
    ref = _checkout(client, u).json()["reference"]
    body = json.dumps({"event": "charge.success", "data": {"reference": ref, "id": 5, "amount": 500000}}).encode()
    secret = get_app_config().payments_config.paystack.secret_key
    sig = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    r = client.post("/api/v1/payments/webhook/paystack", content=body, headers={"x-paystack-signature": sig})
    assert r.status_code == 200, r.text
    assert client.get(f"{P}/plan", headers=H(u)).json()["plan"] == "pro"
    pay = db.query(Payment).filter(Payment.tx_ref == ref).one()
    assert pay.tx_status == PaymentStatus.successful and pay.creator_amount is None
    assert svc.balance(db, u)["total_earned"] == 0


def test_plan_page_reconciles_paid_but_unconfirmed_payment(client, make, gw):
    u = make.user("creator")
    _checkout(client, u)
    assert client.get(f"{P}/plan", headers=H(u)).json()["plan"] == "pro"


def test_usd_checkout_uses_usd_price_and_currency(client, make, gw):
    u = make.user("creator")
    r = client.post(f"{P}/plan/checkout", json={"plan": "pro", "period": "monthly", "currency": "USD"}, headers=H(u))
    assert r.status_code == 200 and r.json()["currency"] == "USD" and r.json()["amount"] == 5
    assert gw.inits[-1][5] == "USD"
    v = client.post(f"{P}/plan/verify", json={"reference": r.json()["reference"]}, headers=H(u))
    assert v.json()["plan"]["plan"] == "pro"
    assert client.post(f"{P}/plan/checkout", json={"plan": "pro", "currency": "EUR"}, headers=H(u)).status_code == 400
    cat = client.get(f"{P}/plan", headers=H(u)).json()["catalog"][0]
    assert cat["prices_by_currency"]["USD"]["monthly"] == 5 and cat["prices"]["monthly"] == 5000
