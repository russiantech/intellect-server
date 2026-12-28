from datetime import datetime, timedelta, timezone

from app.enums import CourseStatus
from tests.conftest import H


def _sched(course_id=None, **kw):
    now = datetime.now(timezone.utc)
    return {"title": "Live class", "start_time": (now + timedelta(days=1)).isoformat(),
            "end_time": (now + timedelta(days=1, hours=1)).isoformat(), "course_id": course_id, **kw}


# ── schedules: recording url + in-app live rooms ─────────────────────────────
def test_schedule_urls_are_normalised_and_unsafe_ones_rejected(client, make):
    c = make.user("creator")
    course = make.course(c)
    r = client.post("/api/v1/attendance/schedules", headers=H(c),
                    json=_sched(course.id, meeting_link="meet.google.com/abc", recording_url="https://x.io/rec"))
    assert r.status_code == 201
    assert r.json()["meeting_link"] == "https://meet.google.com/abc"
    assert r.json()["recording_url"] == "https://x.io/rec"
    bad = client.post("/api/v1/attendance/schedules", headers=H(c),
                      json=_sched(course.id, recording_url="javascript:alert(1)"))
    assert bad.status_code == 422


def test_in_app_live_requires_pro_and_room_is_enrolment_gated(client, make):
    free, pro = make.user("creator"), make.user("creator", plan="pro")
    course = make.course(pro)
    assert client.post("/api/v1/attendance/schedules", headers=H(free), json=_sched(None, in_app=True)).status_code == 402

    r = client.post("/api/v1/attendance/schedules", headers=H(pro), json=_sched(course.id, in_app=True))
    assert r.status_code == 201
    sid = r.json()["id"]
    assert r.json()["in_app"] is True and "room_name" not in r.json()     # secret never listed

    enrolled, stranger = make.user("student"), make.user("student")
    make.enroll(enrolled, course)
    ok = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(enrolled))
    assert ok.status_code == 200 and ok.json()["room"].startswith("intellect-") and ok.json()["is_moderator"] is False
    assert client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(stranger)).status_code == 403
    assert client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(pro)).json()["is_moderator"] is True
    assert client.get(f"/api/v1/attendance/schedules/{sid}/room").status_code == 401


def test_external_link_sessions_still_free(client, make):
    """Backward compatibility: ordinary schedules were never premium."""
    c = make.user("creator")
    course = make.course(c)
    assert client.post("/api/v1/attendance/schedules", headers=H(c),
                       json=_sched(course.id, meeting_link="https://zoom.us/j/1")).status_code == 201


# ── public creator courses ───────────────────────────────────────────────────
def test_public_profile_courses_only_published(client, make):
    c = make.user("creator", username="ada")
    pub = make.course(c, title="Public one")
    make.course(c, status=CourseStatus.draft, title="Hidden draft")
    body = client.get("/api/v1/users/public/ada/courses").json()
    assert [x["id"] for x in body["items"]] == [pub.id]
    assert body["items"][0]["avg_rating"] is None            # no fabricated ratings


def test_students_expose_no_courses_and_unknown_is_404(client, make):
    make.user("student", username="stu")
    assert client.get("/api/v1/users/public/stu/courses").json()["items"] == []
    assert client.get("/api/v1/users/public/nobody/courses").status_code == 404


def test_course_detail_carries_creator_with_username(client, make):
    c = make.user("creator", username="grace")
    course = make.course(c, slug="py-101")
    r = client.get("/api/v1/courses/py-101")
    assert r.status_code == 200
    assert r.json()["creator"]["username"] == "grace"


# ── agencies ────────────────────────────────────────────────────────────────
def test_agency_private_by_default_then_public_without_leaking_contacts(client, make, db):
    admin = make.user("admin")
    p = make.partnership()
    assert client.get("/api/v1/agencies").json()["items"] == []

    r = client.put(f"/api/v1/partnerships/{p.id}", headers=H(admin),
                   json={"is_public": True, "about": "We train teams.", "website": "acme.test"})
    assert r.status_code == 200
    db.refresh(p)
    assert p.slug == "acme-academy" and p.website == "https://acme.test"

    listing = client.get("/api/v1/agencies").json()
    assert [a["slug"] for a in listing["items"]] == ["acme-academy"]
    detail = client.get("/api/v1/agencies/acme-academy")
    assert detail.status_code == 200
    text = detail.text
    assert "secret@acme.test" not in text and "+234000" not in text and "price_per_student" not in text


def test_suspended_agency_hidden(client, make, db):
    from app.models.misc import PartnershipStatus
    p = make.partnership(is_public=True, slug="gone", status=PartnershipStatus.suspended)
    assert client.get("/api/v1/agencies/gone").status_code == 404


# ── admin categories ─────────────────────────────────────────────────────────
def test_admin_category_crud_and_duplicate_guard(client, make):
    admin, student = make.user("admin"), make.user("student")
    assert client.post("/api/v1/admin/categories", headers=H(student), json={"title": "X"}).status_code == 403

    a = client.post("/api/v1/admin/categories", headers=H(admin), json={"title": "Data Science"})
    assert a.status_code == 201
    b = client.post("/api/v1/admin/categories", headers=H(admin), json={"title": "Design"}).json()
    dup = client.put(f"/api/v1/admin/categories/{b['id']}", headers=H(admin), json={"title": "Data Science"})
    assert dup.status_code == 400
    assert client.put(f"/api/v1/admin/categories/{b['id']}", headers=H(admin), json={"title": "UX Design"}).status_code == 200
    assert client.delete(f"/api/v1/admin/categories/{b['id']}", headers=H(admin)).status_code == 200
    listing = client.get("/api/v1/admin/categories?active_only=false", headers=H(admin)).json()
    assert {c["title"]: c["is_active"] for c in listing}["UX Design"] is False
    assert client.post(f"/api/v1/admin/categories/{b['id']}/restore", headers=H(admin)).status_code == 200


def test_admin_sets_creator_plan(client, make, db):
    admin, c = make.user("admin"), make.user("creator")
    assert client.put(f"/api/v1/admin/users/{c.id}/creator-plan", headers=H(admin), json={"plan": "gold"}).status_code == 400
    assert client.put(f"/api/v1/admin/users/{c.id}/creator-plan", headers=H(admin), json={"plan": "pro"}).status_code == 200
    db.refresh(c)
    assert c.creator_plan == "pro"
    assert client.put(f"/api/v1/admin/users/{c.id}/creator-plan", headers=H(c), json={"plan": "organisation"}).status_code == 403


# ── becoming a creator ───────────────────────────────────────────────────────
def test_student_can_apply_once_and_not_for_odd_roles(client, make):
    s = make.user("student")
    ok = client.post("/api/v1/creator/request-creator", headers=H(s),
                     json={"requested_role": "creator", "motivation": "I teach Python"})
    assert ok.status_code == 200
    assert client.post("/api/v1/creator/request-creator", headers=H(s),
                       json={"requested_role": "creator", "motivation": "again"}).status_code == 400
    assert client.post("/api/v1/creator/request-creator", headers=H(s),
                       json={"requested_role": "admin"}).status_code == 400
    assert client.get("/api/v1/creator/my-requests", headers=H(s)).json()[0]["status"] == "pending"


def test_course_schedule_links_hidden_from_non_enrolled(client, make):
    owner, learner, stranger = make.user("creator"), make.user("student"), make.user("student")
    course = make.course(owner)
    make.enroll(learner, course)
    client.post("/api/v1/attendance/schedules", headers=H(owner),
                json=_sched(course.id, meeting_link="https://zoom.us/j/99", recording_url="https://x.io/r"))
    url = f"/api/v1/attendance/course/{course.id}/schedules"
    seen = lambda u: client.get(url, headers=H(u)).json()[0]
    assert seen(owner)["meeting_link"] == "https://zoom.us/j/99"
    assert seen(learner)["recording_url"] == "https://x.io/r"
    s = seen(stranger)
    assert s["meeting_link"] is None and s["recording_url"] is None and s["title"] == "Live class"
