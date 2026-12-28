from app.models import LearningPath
from app.models.payments import Payment  # noqa: F401
from app.services.revenue import get_revenue_split
from tests.conftest import H

B = "/api/v1/creator"


def _org_path(client, make, **kw):
    org = make.user("creator", plan="organisation")
    mine = make.course(org)
    r = client.post(f"{B}/paths", json={"title": kw.get("title", "Path One"), "course_ids": [mine.id]}, headers=H(org))
    assert r.status_code == 201, r.text
    return org, mine, r.json()


def test_new_creator_path_is_unapproved_and_cannot_be_enabled(client, make):
    org, _, p = _org_path(client, make)
    assert p["is_approved"] is False and p["is_active"] is False
    r = client.put(f"{B}/paths/{p['id']}", json={"is_active": True}, headers=H(org))
    assert r.status_code == 403


def test_admin_approval_enables_and_owner_can_toggle(client, make):
    org, _, p = _org_path(client, make)
    admin = make.user("admin")
    assert client.post(f"{B}/paths/{p['id']}/approval", json={"approved": True}, headers=H(org)).status_code == 403
    r = client.post(f"{B}/paths/{p['id']}/approval", json={"approved": True}, headers=H(admin))
    assert r.status_code == 200 and r.json()["is_active"] is True
    off = client.put(f"{B}/paths/{p['id']}", json={"is_active": False}, headers=H(org)).json()
    assert off["is_active"] is False and off["is_approved"] is True
    on = client.put(f"{B}/paths/{p['id']}", json={"is_active": True}, headers=H(org))
    assert on.json()["is_active"] is True
    # revoking approval force-disables
    rev = client.post(f"{B}/paths/{p['id']}/approval", json={"approved": False}, headers=H(admin)).json()
    assert rev["is_active"] is False


def test_collab_flow_adds_foreign_course_only_after_owner_approves(client, make):
    org, mine, p = _org_path(client, make)
    other = make.user("creator")
    theirs = make.course(other)
    r = client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": theirs.id}, headers=H(org))
    assert r.status_code == 201
    rid = r.json()["id"]
    assert client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": theirs.id}, headers=H(org)).status_code == 409
    # not in the path yet; own-course route still refuses it
    assert client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": mine.id}, headers=H(org)).status_code == 400
    inbox = client.get(f"{B}/collab", headers=H(other)).json()
    assert [x["id"] for x in inbox["incoming"]] == [rid]
    # requester can't approve own request; a third party can't either
    assert client.post(f"{B}/collab/{rid}/decision", json={"approve": True}, headers=H(org)).status_code == 404
    third = make.user("creator")
    assert client.post(f"{B}/collab/{rid}/decision", json={"approve": True}, headers=H(third)).status_code == 404
    ok = client.post(f"{B}/collab/{rid}/decision", json={"approve": True}, headers=H(other))
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    paths = client.get(f"{B}/paths", headers=H(org)).json()
    ids = {c["id"]: c["collaborative"] for c in paths[0]["courses"]}
    assert ids == {mine.id: False, theirs.id: True}
    assert client.post(f"{B}/collab/{rid}/decision", json={"approve": False}, headers=H(other)).status_code == 409
    # owner editing the path keeps the collaborative course
    r = client.put(f"{B}/paths/{p['id']}", json={"course_ids": [mine.id, theirs.id]}, headers=H(org))
    assert r.status_code == 200 and len(r.json()["courses"]) == 2


def test_rejected_collab_does_not_add_and_can_be_retried(client, make):
    org, _, p = _org_path(client, make)
    other = make.user("creator")
    theirs = make.course(other)
    rid = client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": theirs.id}, headers=H(org)).json()["id"]
    assert client.post(f"{B}/collab/{rid}/decision", json={"approve": False}, headers=H(other)).json()["status"] == "rejected"
    assert len(client.get(f"{B}/paths", headers=H(org)).json()[0]["courses"]) == 1
    assert client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": theirs.id}, headers=H(org)).status_code == 201


def test_admin_can_decide_any_collab(client, make):
    org, _, p = _org_path(client, make)
    theirs = make.course(make.user("creator"))
    rid = client.post(f"{B}/paths/{p['id']}/collab", json={"course_id": theirs.id}, headers=H(org)).json()["id"]
    admin = make.user("admin")
    assert client.post(f"{B}/collab/{rid}/decision", json={"approve": True}, headers=H(admin)).status_code == 200


def test_path_split_override_vs_default(client, make, db):
    org, _, p = _org_path(client, make)
    row = db.query(LearningPath).get(p["id"])
    default = get_revenue_split(row, db)
    assert default == (70, 30) or sum(default) == 100
    row.creator_pct, row.platform_pct = 80, 20
    db.commit()
    assert get_revenue_split(row, db) == (80, 20)
    shown = client.get(f"{B}/paths", headers=H(org)).json()[0]
    assert (shown["creator_pct"], shown["platform_pct"]) == (80, 20)
    assert shown["enrollments"] == 0


def test_earnings_include_path_payments(client, make, db):
    from app.models.payments import Payment, PaymentStatus
    org, mine, p = _org_path(client, make)
    buyer = make.user("student")
    base = dict(tx_status=PaymentStatus.successful, currency="NGN", user_id=buyer.id)
    db.add(Payment(tx_ref="t-path", amount=1000, creator_amount=700, platform_amount=300, path_id=p["id"], **base))
    db.add(Payment(tx_ref="t-course", amount=500, creator_amount=350, platform_amount=150, course_id=mine.id, **base))
    db.commit()
    body = client.get(f"{B}/earnings", headers=H(org)).json()
    assert body["total"] == 1050
    assert {x["path"]["id"] for x in body["payments"] if x["path"]} == {p["id"]}
