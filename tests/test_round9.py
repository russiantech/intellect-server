"""Round 9: manual payout disbursement, audit trail and notifications."""
import pytest
from fastapi import HTTPException

from app.models import Notification
from app.models.payments import Payout, PayoutEvent
from app.services import payouts as svc
from tests.conftest import H
from tests.test_payouts import FakeGateway, _account, _creator_with_sales

P = "/api/v1/payouts"


class StarterGateway(FakeGateway):
    async def transfer(self, amount, recipient, reference, reason):
        raise HTTPException(400, "You cannot initiate third party payouts as a starter business")


@pytest.fixture()
def sgw(client):
    g = StarterGateway()
    client.app.dependency_overrides[svc.get_gateway] = lambda: g
    yield g
    client.app.dependency_overrides.pop(svc.get_gateway, None)


def _queued(client, make, db):
    c, _ = _creator_with_sales(make, db, (20000, 30, {}))
    _account(client, c)
    r = client.post(f"{P}/withdraw", json={"amount": 12000}, headers=H(c))
    return c, r


def test_starter_business_error_queues_for_manual_payout(client, make, db, sgw):
    c, r = _queued(client, make, db)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "awaiting_manual" and r.json()["disbursement_mode"] == "manual"
    b = client.get(f"{P}/summary", headers=H(c)).json()["balance"]
    assert b["available"] == 8000 and b["in_progress"] == 12000      # funds stay committed
    assert db.query(Notification).filter(Notification.user_id == c.id).count() >= 1


def test_manual_confirm_autogenerates_reference_and_comment(client, make, db, sgw):
    c, r = _queued(client, make, db)
    admin, pid = make.user("admin"), r.json()["id"]
    lst = client.get(f"{P}/admin/list?status=manual", headers=H(admin)).json()
    assert lst[0]["bank_details"]["account_number"] == "0123456789"
    assert client.post(f"{P}/admin/{pid}/manual/start", json={}, headers=H(admin)).json()["status"] == "manual_processing"
    r = client.post(f"{P}/admin/{pid}/manual/confirm", json={"channel": "bank_transfer"}, headers=H(admin))
    j = r.json()
    assert r.status_code == 200 and j["status"] == "paid" and j["channel"] == "bank_transfer"
    assert j["channel_reference"].startswith(f"MAN-{pid}-") and "bank transfer" in j["admin_comment"].lower()
    ev = client.get(f"{P}/admin/{pid}/events", headers=H(admin)).json()
    assert [e["action"] for e in ev][-1] == "manual_paid"
    b = client.get(f"{P}/summary", headers=H(c)).json()["balance"]
    assert b["in_progress"] == 0 and b["available"] == 8000
    assert client.post(f"{P}/admin/{pid}/manual/confirm", json={"channel": "cash"}, headers=H(admin)).status_code == 409


def test_manual_confirm_keeps_provided_details_and_validates_channel(client, make, db, sgw):
    c, r = _queued(client, make, db)
    admin, pid = make.user("admin"), r.json()["id"]
    bad = client.post(f"{P}/admin/{pid}/manual/confirm", json={"channel": "carrier_pigeon"}, headers=H(admin))
    assert bad.status_code == 422
    ok = client.post(f"{P}/admin/{pid}/manual/confirm",
                     json={"channel": "ussd", "reference": "USSD-998", "comment": "Paid via GTB *737#"}, headers=H(admin)).json()
    assert ok["channel_reference"] == "USSD-998" and ok["admin_comment"] == "Paid via GTB *737#"


def test_manual_fail_releases_funds(client, make, db, sgw):
    c, r = _queued(client, make, db)
    admin, pid = make.user("admin"), r.json()["id"]
    j = client.post(f"{P}/admin/{pid}/manual/fail", json={"reason": "Account name mismatch"}, headers=H(admin)).json()
    assert j["status"] == "failed"
    assert client.get(f"{P}/summary", headers=H(c)).json()["balance"]["available"] == 20000


def test_manual_endpoints_are_admin_only(client, make, db, sgw):
    c, r = _queued(client, make, db)
    pid = r.json()["id"]
    for path, body in (("manual/start", {}), ("manual/confirm", {"channel": "cash"}), ("manual/fail", {})):
        assert client.post(f"{P}/admin/{pid}/{path}", json=body, headers=H(c)).status_code in (401, 403)
    assert client.get(f"{P}/admin/{pid}/events", headers=H(c)).status_code in (401, 403)


def test_manual_mode_queues_everything_without_calling_gateway(client, make, db, gw=None):
    g = FakeGateway()
    client.app.dependency_overrides[svc.get_gateway] = lambda: g
    try:
        admin = make.user("admin")
        assert client.put(f"{P}/admin/settings", json={"payout_mode": "manual"}, headers=H(admin)).status_code == 200
        c, r = _queued(client, make, db)
        assert r.json()["status"] == "awaiting_manual" and g.transfers == []
    finally:
        client.app.dependency_overrides.pop(svc.get_gateway, None)


def test_genuine_gateway_error_still_fails(client, make, db):
    g = FakeGateway(); g.fail = True
    client.app.dependency_overrides[svc.get_gateway] = lambda: g
    try:
        c, _ = _creator_with_sales(make, db, (20000, 30, {}))
        _account(client, c)
        assert client.post(f"{P}/withdraw", json={"amount": 10000}, headers=H(c)).status_code == 400
        assert db.query(PayoutEvent).count() >= 1
    finally:
        client.app.dependency_overrides.pop(svc.get_gateway, None)


# ── Notifications & course review ───────────────────────────────────────────
import json
from app.models import Lesson, Topic, TopicContent
from app.models.courses import CourseStatus
from app.services import notify as notify_mod


@pytest.fixture()
def jobs(monkeypatch):
    sent = []

    class Pool:
        def submit(self, fn, job):
            sent.append(job)

    monkeypatch.setattr(notify_mod, "_pool", Pool())
    return sent


def _complete_course(make, db, creator, **kw):
    c = make.course(creator, status=CourseStatus.draft, thumbnail="https://x.test/t.png",
                    description="A thorough introduction to building web APIs. " * 4,
                    short_description="Build real web APIs from scratch.", **kw)
    l = Lesson(title="Getting started with APIs", course_id=c.id, order_index=0); db.add(l); db.commit()
    t = Topic(title="What is an API", lesson_id=l.id, course_id=c.id, order_index=0); db.add(t); db.commit()
    db.add(TopicContent(title="Intro reading", content_type="text", body="x" * 80, topic_id=t.id, order_index=0)); db.commit()
    return c


def test_incomplete_course_cannot_be_submitted_and_report_lists_problems(client, make, db, jobs):
    cr = make.user("creator")
    c = make.course(cr, status=CourseStatus.draft, description="short")
    r = client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr))
    assert r.status_code == 422
    codes = {i["code"] for i in r.json()["detail"]["report"]["issues"]}
    assert {"description", "thumbnail", "lessons"} <= codes
    db.refresh(c)
    assert c.status == CourseStatus.draft


def test_submit_notifies_admins_and_creator_and_allows_resubmission_while_pending(client, make, db, jobs):
    cr, admin = make.user("creator"), make.user("admin")
    c = _complete_course(make, db, cr)
    r = client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr))
    assert r.status_code == 200 and r.json()["status"] == "pending" and not r.json()["auto_approved"]
    assert db.query(Notification).filter(Notification.user_id == admin.id).count() == 1
    assert db.query(Notification).filter(Notification.user_id == cr.id).count() == 1
    # re-submit before the admin has looked at it
    r2 = client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr))
    assert r2.status_code == 200 and "re-submitted" in r2.json()["message"]
    titles = [n.title for n in db.query(Notification).filter(Notification.user_id == admin.id)]
    assert "Course re-submitted for review" in titles
    assert any(j.get("email_to") for j in jobs)
    db.refresh(c)
    assert json.loads(c.review_report)["verdict"] in ("pass", "review")


def test_auto_approval_publishes_clean_course_only_when_enabled(client, make, db, jobs):
    cr, admin = make.user("creator"), make.user("admin")
    c = _complete_course(make, db, cr)
    client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr))
    db.refresh(c); assert c.status == CourseStatus.pending                    # off by default
    assert client.put(f"{P}/admin/settings", json={"course_auto_approve": True}, headers=H(admin)).status_code == 200
    r = client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr))
    assert r.json()["auto_approved"] is True
    db.refresh(c); assert c.status == CourseStatus.published and c.approved_at
    assert "Your course is now live" in [n.title for n in db.query(Notification).filter(Notification.user_id == cr.id)]


def test_admin_approve_and_reject_notify_creator(client, make, db, jobs):
    cr, admin = make.user("creator"), make.user("admin")
    a = make.course(cr, status=CourseStatus.pending, title="Approve me")
    b = make.course(cr, status=CourseStatus.pending, title="Reject me")
    assert client.post(f"/api/v1/courses/{a.id}/approve", json={"approved": True}, headers=H(admin)).status_code == 200
    assert client.post(f"/api/v1/courses/{b.id}/approve", json={"approved": False, "rejection_reason": "Thumbnail is misleading"}, headers=H(admin)).status_code == 200
    ns = {n.title: n for n in db.query(Notification).filter(Notification.user_id == cr.id)}
    assert ns["Your course has been approved"].notification_type.value == "success"
    assert "Thumbnail is misleading" in ns["Your course needs changes"].body


def test_published_course_cannot_be_submitted(client, make, db, jobs):
    cr = make.user("creator")
    c = make.course(cr)
    assert client.post(f"/api/v1/courses/{c.id}/submit-for-approval", headers=H(cr)).status_code == 400


def test_email_template_is_professional_and_emoji_free():
    html = notify_mod.render_email(name="Ada", heading="Your course is live", paragraphs=["Well done."],
                                   details=[("Course", "Intro")], cta_label="Open", cta_url="https://x.test")
    assert "Your course is live" in html and "Intro" in html
    assert not any(ord(ch) > 0x2600 and ord(ch) not in (0x2019, 0x2014) for ch in html if ord(ch) > 0x2600 and ord(ch) < 0x1FFFF and ord(ch) >= 0x1F000 or 0x2600 <= ord(ch) <= 0x27BF)


def test_free_enrolment_notifies_student_and_creator(client, make, db, jobs):
    cr, st = make.user("creator"), make.user("student")
    c = make.course(cr, fee=0)
    r = client.post("/api/v1/enrollments/enroll", json={"course_id": c.id}, headers=H(st))
    assert r.status_code in (200, 201), r.text
    assert "You are enrolled" in [n.title for n in db.query(Notification).filter(Notification.user_id == st.id)]
    assert "New student enrolled" in [n.title for n in db.query(Notification).filter(Notification.user_id == cr.id)]


# ── Recommendations from tracked behaviour ──────────────────────────────────
from app.models import Category
from app.models.interest import InterestEvent
from app.services import recommender

R = "/api/v1/recommendations"


def _cat_course(make, db, creator, cat, **kw):
    c = make.course(creator, **kw)
    c.categories.append(cat); db.commit()
    return c


def test_tracking_then_recommending_anonymous_visitor(client, make, db):
    cr = make.user("creator")
    py, art = Category(title="Python", slug="python"), Category(title="Art", slug="art")
    db.add_all([py, art]); db.commit()
    a = _cat_course(make, db, cr, py, title="Python Basics")
    b = _cat_course(make, db, cr, py, title="Python Advanced")
    d = _cat_course(make, db, cr, art, title="Watercolour")
    anon = "anon_test_visitor_1"
    r = client.post(f"{R}/track", json={"anon_id": anon, "events": [
        {"type": "view", "course_id": a.id}, {"type": "click", "course_id": a.id}, {"type": "search", "query": "python"}]})
    assert r.status_code == 204
    recs = client.get(f"{R}/courses", params={"anon_id": anon, "limit": 3}).json()
    assert recs[0]["id"] in (a.id, b.id) and recs[-1]["id"] == d.id
    assert "exploring" in recs[0]["reason"] or "searches" in recs[0]["reason"]


def test_track_validates_and_dedupes_and_links_on_login(client, make, db):
    cr, st = make.user("creator"), make.user("student")
    c = make.course(cr)
    anon = "anon_test_visitor_2"
    body = {"anon_id": anon, "events": [{"type": "view", "course_id": c.id}, {"type": "view", "course_id": c.id},
                                         {"type": "bogus", "course_id": c.id}, {"type": "view"}]}
    assert client.post(f"{R}/track", json=body).status_code == 204
    assert db.query(InterestEvent).filter(InterestEvent.anon_id == anon).count() == 1
    assert client.post(f"{R}/track", json={"anon_id": "short"}).status_code == 422
    client.post(f"{R}/track", json={"anon_id": anon, "events": [{"type": "click", "course_id": c.id}]}, headers=H(st))
    assert db.query(InterestEvent).filter(InterestEvent.user_id == st.id).count() >= 1


from collections import Counter
PROF = {"events": 3, "categories": Counter(), "courses": Counter(), "terms": Counter({"python": 2.0})}


def test_ai_failure_keeps_rule_based_order(client, make, db, monkeypatch):
    from app.services import ai_providers
    monkeypatch.setattr(ai_providers, "build_chain", lambda *a, **k: [object()])
    monkeypatch.setattr(ai_providers, "complete_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    cards = [{"id": i, "title": f"c{i}"} for i in range(4)]
    out = recommender.ai_rerank(cards, db, PROF)
    assert out == cards
    monkeypatch.setattr(ai_providers, "complete_json", lambda *a, **k: ({"order": [3, 2, 1, 0]}, "x"))
    assert [c["id"] for c in recommender.ai_rerank(cards, db, PROF)] == [3, 2, 1, 0]
    monkeypatch.setattr(ai_providers, "complete_json", lambda *a, **k: ({"order": [99]}, "x"))
    assert recommender.ai_rerank(cards, db, PROF) == cards


def test_path_recommendations_respond(client, make, db):
    assert client.get(f"{R}/paths", params={"anon_id": "anon_test_visitor_3"}).status_code == 200


# ── Users admin & discounts ─────────────────────────────────────────────────
def test_users_filter_stats_and_pause_toggle(client, make, db):
    admin, t, c, s_ = make.user("admin"), make.user("tutor"), make.user("creator"), make.user("student")
    r = client.get("/api/v1/users/", params={"role": "tutor"}, headers=H(admin)).json()
    assert [u["id"] for u in r["items"]] == [t.id]
    assert client.get("/api/v1/users/", params={"search": "%"}, headers=H(admin)).json()["total"] == 0   # wildcard is literal
    st = client.get("/api/v1/users/stats/summary", headers=H(admin)).json()
    assert st["roles"].get("student", 0) >= 1 and st["total"] >= 4
    r1 = client.post(f"/api/v1/users/{s_.id}/toggle-active", headers=H(admin)).json()
    assert r1["is_active"] is False and "paused" in r1["message"]
    assert client.get("/api/v1/users/", params={"active": "false"}, headers=H(admin)).json()["total"] == 1
    r2 = client.post(f"/api/v1/users/{s_.id}/toggle-active", headers=H(admin)).json()
    assert r2["is_active"] is True
    assert client.post(f"/api/v1/users/{admin.id}/toggle-active", headers=H(admin)).status_code == 400
    assert client.get("/api/v1/users/", headers=H(s_)).status_code in (401, 403)


def test_discount_can_be_edited(client, make, db):
    cr, other = make.user("creator"), make.user("creator")
    c1, c2 = make.course(cr), make.course(cr)
    body = {"code": "SAVE10", "discount_type": "percentage", "value": 10, "course_ids": [c1.id]}
    did = client.post("/api/v1/payments/discounts", json=body, headers=H(cr)).json()["data"]["id"]
    body.update(value=25, course_ids=[c1.id, c2.id], code="SAVE25", description="Launch")
    r = client.put(f"/api/v1/payments/discounts/{did}", json=body, headers=H(cr))
    assert r.status_code == 200 and r.json()["data"]["applies_to"] == "selected"
    lst = client.get("/api/v1/payments/discounts", params={"search": "save25"}, headers=H(cr)).json()["data"]["items"]
    assert lst[0]["value"] == 25 and lst[0]["course_ids"] == sorted([c1.id, c2.id])
    assert client.put(f"/api/v1/payments/discounts/{did}", json=body, headers=H(other)).status_code == 404
    body["course_ids"] = [make.course(other).id]
    assert client.put(f"/api/v1/payments/discounts/{did}", json=body, headers=H(cr)).status_code == 403


def test_admin_edit_user_guards(client, make, db):
    admin, st, _t = make.user("admin"), make.user("student"), make.user("tutor")
    r = client.put(f"/api/v1/users/{st.id}/admin", json={"name": "New Name", "roles": ["student", "tutor"]}, headers=H(admin))
    assert r.status_code == 200 and sorted(r.json()["roles"]) == ["student", "tutor"] and r.json()["name"] == "New Name"
    assert client.put(f"/api/v1/users/{st.id}/admin", json={"roles": ["admin"]}, headers=H(admin)).status_code == 403
    assert client.put(f"/api/v1/users/{admin.id}/admin", json={"is_active": False}, headers=H(admin)).status_code == 400
    assert client.put(f"/api/v1/users/{admin.id}/admin", json={"roles": ["student"]}, headers=H(admin)).status_code == 400
    assert client.put(f"/api/v1/users/{st.id}/admin", json={"roles": ["wizard"]}, headers=H(admin)).status_code == 400
    assert client.get(f"/api/v1/users/{st.id}", headers=H(admin)).json()["id"] == st.id


def test_admin_lists_accept_search_and_paging(client, make, db, sgw):
    admin = make.user("admin")
    c, r = _queued(client, make, db)
    pid = r.json()["id"]
    assert [p["id"] for p in client.get(f"{P}/admin/list", params={"search": c.email[:6]}, headers=H(admin)).json()] == [pid]
    assert client.get(f"{P}/admin/list", params={"search": "nobody-here"}, headers=H(admin)).json() == []
    assert client.get(f"{P}/admin/list", params={"page": 2}, headers=H(admin)).json() == []
    assert client.get("/api/v1/admin/certificates", params={"search": "zzz", "page": 1, "per_page": 10}, headers=H(admin)).status_code == 200
    flags = client.get(f"{P}/admin/list", headers=H(admin)).json()[0]
    assert flags["account_frozen"] is False
    client.post(f"{P}/admin/accounts/{c.id}/freeze", json={"frozen": True, "reason": "x"}, headers=H(admin))
    assert client.get(f"{P}/admin/list", headers=H(admin)).json()[0]["account_frozen"] is True
    client.post(f"{P}/admin/accounts/{c.id}/freeze", json={"frozen": False}, headers=H(admin))
    assert client.get(f"{P}/admin/list", headers=H(admin)).json()[0]["account_frozen"] is False
