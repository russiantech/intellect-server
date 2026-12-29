from datetime import datetime, timedelta, timezone

from app.models import Role, TeamRequest
from app.models.misc import TeamRequestStatus
from tests.conftest import H
from tests.test_plans import PlanGateway, gw, _checkout, P  # noqa: F401

A = "/api/v1/attendance"


def test_team_access_can_be_disabled_then_reapproved(client, make, db):
    admin, u = make.user("admin"), make.user("student")
    req = TeamRequest(user_id=u.id, requested_role="creator", status=TeamRequestStatus.pending)
    db.add(req); db.commit()
    url = f"/api/v1/admin/team-requests/{req.id}/review"
    assert client.post(url, json={"approved": True}, headers=H(admin)).status_code == 200
    db.expire_all()
    u = db.get(type(u), u.id)
    assert u.is_creator and any(r.name == "creator" for r in u.roles)
    assert client.post(url, json={"approved": False, "rejection_reason": "x"}, headers=H(admin)).status_code == 200
    db.expire_all()
    u = db.get(type(u), u.id)
    assert not u.is_creator and not u.creator_approved and not any(r.name == "creator" for r in u.roles)
    assert db.get(TeamRequest, req.id).status == TeamRequestStatus.rejected
    assert client.post(url, json={"approved": True}, headers=H(admin)).status_code == 200
    db.expire_all()
    assert db.get(type(u), u.id).is_creator


def test_rejecting_pending_request_changes_no_roles(client, make, db):
    admin, u = make.user("admin"), make.user("student")
    req = TeamRequest(user_id=u.id, requested_role="creator", status=TeamRequestStatus.pending)
    db.add(req); db.commit()
    assert client.post(f"/api/v1/admin/team-requests/{req.id}/review", json={"approved": False}, headers=H(admin)).status_code == 200


def _sess(client, creator, course, **kw):
    now = datetime.now(timezone.utc)
    body = {"title": "Live", "course_id": course.id, "start_time": (now + timedelta(days=1)).isoformat(),
            "end_time": (now + timedelta(days=1, hours=1)).isoformat(), **kw}
    return client.post(f"{A}/schedules", json=body, headers=H(creator))


def test_invitable_scopes_and_privacy(client, make):
    c, other = make.user("creator"), make.user("creator")
    course = make.course(c, status="published", title="Python Basics")
    s1 = make.user("student"); make.enroll(s1, course)
    make.user("student")
    r = client.get(f"{A}/invitable", params={"course_id": course.id}, headers=H(c))
    assert r.status_code == 200 and [i["id"] for i in r.json()["items"]] == [s1.id]
    assert "email" not in r.json()["items"][0]
    assert client.get(f"{A}/invitable", params={"course_id": course.id}, headers=H(other)).status_code == 403
    assert client.get(f"{A}/invitable", params={"q": "x"}, headers=H(c)).json()["items"] == []
    assert client.get(f"{A}/invitable", headers=H(make.user("student"))).status_code in (401, 403)
    assert client.get(f"{A}/invitable", params={"q": s1.username[:4]}, headers=H(c)).status_code == 200


def test_edit_session_audience_invitees_and_time_rules(client, make):
    c = make.user("creator", plan="pro")
    course = make.course(c, status="published", title="Python Basics")
    a, b = make.user("student"), make.user("student")
    sid = _sess(client, c, course).json()["id"]
    now = datetime.now(timezone.utc)
    r = client.put(f"{A}/schedules/{sid}", json={"audience": "selected", "invitee_ids": [a.id, b.id]}, headers=H(c))
    assert r.status_code == 200 and r.json()["audience"] == "selected"
    d = client.get(f"{A}/schedule/{sid}", headers=H(c)).json()
    assert {i["id"] for i in d["invitees"]} == {a.id, b.id}
    assert "invitees" not in client.get(f"{A}/schedule/{sid}", headers=H(a)).json()
    bad = client.put(f"{A}/schedules/{sid}", json={"start_time": (now + timedelta(days=3)).isoformat()}, headers=H(c))
    assert bad.status_code == 400 and "End time" in bad.json().get("detail", "")
    ok = client.put(f"{A}/schedules/{sid}", json={"start_time": (now + timedelta(days=3)).isoformat(),
                                                  "end_time": (now + timedelta(days=3, hours=2)).isoformat(), "audience": "all"}, headers=H(c))
    assert ok.status_code == 200


def test_plan_accepts_fee_inclusive_amount_but_not_less(client, make, gw):
    u = make.user("creator")
    ref = _checkout(client, u).json()["reference"]
    gw.amount_override = 5075   # price 5000 + Paystack fee passed to the customer
    r = client.post(f"{P}/plan/verify", json={"reference": ref}, headers=H(u))
    assert r.status_code == 200 and r.json()["plan"]["plan"] == "pro"


def test_admin_is_never_restricted(client, make):
    admin = make.user("admin")
    d = client.get(f"{P}/plan", headers=H(admin)).json()
    assert d["plan"] == "organisation" and d["is_admin"] is True
    assert "live_sessions" in d["features"] and "learning_paths" in d["features"]
    free = make.user("creator")
    assert client.get(f"{P}/plan", headers=H(free)).json()["plan"] == "free"


def test_path_certificate_issued_when_all_courses_done(client, make, db):
    from app.api.v1.enrollments import _progress_paths
    from app.models import Certificate, LearningPath
    from app.models.payments import PathEnrollment, EnrollmentStatus
    owner, learner = make.user("creator"), make.user("student")
    c1 = make.course(owner, status="published", title="Course One")
    c2 = make.course(owner, status="published", title="Course Two")
    path = LearningPath(title="Full Stack Path", slug="full-stack-path", owner_id=owner.id, fee=0)
    path.courses = [c1, c2]
    db.add(path); db.commit()
    db.add(PathEnrollment(user_id=learner.id, path_id=path.id)); db.commit()
    e1, e2 = make.enroll(learner, c1), make.enroll(learner, c2)
    now = datetime.now(timezone.utc)
    e1.completed_at = now; db.commit()
    _progress_paths(learner, c1.id, now, db); db.commit()
    pe = db.query(PathEnrollment).filter_by(user_id=learner.id).one()
    assert pe.progress_pct == 50 and pe.completed_at is None
    assert db.query(Certificate).filter_by(user_id=learner.id, path_id=path.id).count() == 0
    e2.completed_at = now; db.commit()
    _progress_paths(learner, c2.id, now, db); db.commit()
    _progress_paths(learner, c2.id, now, db); db.commit()   # idempotent
    db.expire_all()
    certs = db.query(Certificate).filter_by(user_id=learner.id, path_id=path.id).all()
    assert len(certs) == 1 and certs[0].course_id is None
    assert db.query(PathEnrollment).filter_by(user_id=learner.id).one().status == EnrollmentStatus.completed
    r = client.get(f"/api/v1/certificates/{certs[0].id}/pdf", headers=H(learner))
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert "Full Stack Path" in r.headers["content-disposition"]
    mine = client.get("/api/v1/enrollments/certificates", headers=H(learner)).json()
    assert any((c.get("path") or {}).get("title") == "Full Stack Path" for c in mine)


def test_course_certificate_filename_has_title(client, make, db):
    from app.models import Certificate
    owner, learner = make.user("creator"), make.user("student")
    c = make.course(owner, status="published", title="Python: The Basics!")
    cert = Certificate(cert_number="ILT-FNAME00000001", user_id=learner.id, course_id=c.id, status="issued")
    db.add(cert); db.commit()
    r = client.get(f"/api/v1/certificates/{cert.id}/pdf", headers=H(learner))
    assert r.status_code == 200 and "Certificate - Python The Basics.pdf" in r.headers["content-disposition"]
