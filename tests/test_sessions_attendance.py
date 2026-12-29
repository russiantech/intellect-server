from datetime import datetime, timedelta, timezone

from tests.conftest import H

A = "/api/v1/attendance"


def _body(**kw):
    t = datetime.now(timezone.utc) + timedelta(days=1)
    d = {"title": "Live Q&A", "start_time": t.isoformat(), "end_time": (t + timedelta(hours=1)).isoformat(),
         "meeting_link": "https://meet.example.com/x", "recording_url": "https://rec.example.com/y"}
    d.update(kw)
    return d


def test_tutor_can_mark_attendance_for_course_roster(client, make):
    creator = make.user("creator")
    course = make.course(creator)
    s1, s2, outsider = make.user("student"), make.user("student"), make.user("student")
    make.enroll(s1, course); make.enroll(s2, course)
    sid = client.post(f"{A}/schedules", json=_body(course_id=course.id), headers=H(creator)).json()["id"]

    roster = client.get(f"{A}/schedule/{sid}/roster", headers=H(creator)).json()
    assert {u["id"] for u in roster["students"]} == {s1.id, s2.id}

    recs = [{"user_id": s1.id, "status": "present"}, {"user_id": s2.id, "status": "absent"}]
    r = client.post(f"{A}/schedule/{sid}/mark", json={"schedule_id": sid, "records": recs}, headers=H(creator))
    assert r.status_code == 200, r.text
    after = {u["id"]: u["status"] for u in client.get(f"{A}/schedule/{sid}/roster", headers=H(creator)).json()["students"]}
    assert after == {s1.id: "present", s2.id: "absent"}
    # re-saving updates, doesn't duplicate
    recs[1]["status"] = "late"
    assert client.post(f"{A}/schedule/{sid}/mark", json={"schedule_id": sid, "records": recs}, headers=H(creator)).status_code == 200
    # outsiders / bad statuses rejected; students can't mark
    bad = [{"user_id": outsider.id, "status": "present"}]
    assert client.post(f"{A}/schedule/{sid}/mark", json={"schedule_id": sid, "records": bad}, headers=H(creator)).status_code == 400
    bad = [{"user_id": s1.id, "status": "banana"}]
    assert client.post(f"{A}/schedule/{sid}/mark", json={"schedule_id": sid, "records": bad}, headers=H(creator)).status_code == 422
    assert client.post(f"{A}/schedule/{sid}/mark", json={"schedule_id": sid, "records": recs}, headers=H(s1)).status_code == 403


def test_admin_legacy_attendance_route_no_longer_500s(client, make):
    admin, creator = make.user("admin"), make.user("creator")
    course = make.course(creator)
    st = make.user("student"); make.enroll(st, course)
    sid = client.post(f"{A}/schedules", json=_body(course_id=course.id), headers=H(creator)).json()["id"]
    r = client.post(f"/api/v1/admin/schedules/{sid}/attendance", json={"schedule_id": sid, "student_ids": [st.id], "present": True}, headers=H(admin))
    assert r.status_code == 200, r.text


def test_standalone_session_audiences(client, make):
    host = make.user("creator")
    guest, stranger = make.user("student"), make.user("student")
    # selected requires invitees; enrolled needs a scope
    assert client.post(f"{A}/schedules", json=_body(audience="selected"), headers=H(host)).status_code == 400
    assert client.post(f"{A}/schedules", json=_body(audience="enrolled"), headers=H(host)).status_code == 400
    sel = client.post(f"{A}/schedules", json=_body(audience="selected", invitee_ids=[guest.id]), headers=H(host)).json()
    open_ = client.post(f"{A}/schedules", json=_body(audience="all", title="Open house"), headers=H(host)).json()

    assert client.get(f"{A}/schedule/{sel['id']}", headers=H(guest)).json()["meeting_link"]
    assert client.get(f"{A}/schedule/{sel['id']}", headers=H(stranger)).status_code == 404
    assert client.get(f"{A}/schedule/{open_['id']}", headers=H(stranger)).json()["meeting_link"]
    mine = {x["id"] for x in client.get(f"{A}/sessions/mine", headers=H(stranger)).json()}
    assert mine == {open_["id"]}
    assert {x["id"] for x in client.get(f"{A}/sessions/mine", headers=H(guest)).json()} == {sel["id"], open_["id"]}


def test_recording_visibility_is_controlled_by_scheduler(client, make):
    creator = make.user("creator")
    course = make.course(creator)
    st = make.user("student"); make.enroll(st, course)
    sid = client.post(f"{A}/schedules", json=_body(course_id=course.id, recording_visible=False), headers=H(creator)).json()["id"]
    seen = client.get(f"{A}/schedule/{sid}", headers=H(st)).json()
    assert seen["meeting_link"] and seen["recording_url"] is None
    assert client.get(f"{A}/schedule/{sid}", headers=H(creator)).json()["recording_url"]
    client.put(f"{A}/schedules/{sid}", json={"recording_visible": True}, headers=H(creator))
    assert client.get(f"{A}/schedule/{sid}", headers=H(st)).json()["recording_url"]
    lst = client.get(f"{A}/course/{course.id}/schedules", headers=H(st)).json()
    assert lst[0]["recording_url"]


def test_path_session_reaches_path_enrollees_and_informs_them(client, make, db):
    from app.models import LearningPath
    from app.models.payments import PathEnrollment
    from app.models.misc import Notification
    owner = make.user("creator", plan="organisation")
    p = LearningPath(title="Track", slug="track", owner_id=owner.id, is_approved=True)
    db.add(p); db.commit()
    st, other = make.user("student"), make.user("student")
    db.add(PathEnrollment(user_id=st.id, path_id=p.id)); db.commit()
    r = client.post(f"{A}/schedules", json=_body(path_id=p.id), headers=H(owner))
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert client.get(f"{A}/schedule/{sid}", headers=H(st)).json()["meeting_link"]
    assert client.get(f"{A}/schedule/{sid}", headers=H(other)).json()["meeting_link"] is None
    assert [x["id"] for x in client.get(f"{A}/path/{p.id}/schedules", headers=H(st)).json()] == [sid]
    assert db.query(Notification).filter(Notification.user_id == st.id).count() == 1
    # someone else's path is off-limits
    thief = make.user("creator")
    assert client.post(f"{A}/schedules", json=_body(path_id=p.id), headers=H(thief)).status_code == 403


def test_broken_stored_links_are_hidden_and_titles_returned(client, make, db):
    from app.models import Schedule
    creator = make.user("creator"); course = make.course(creator, title="Intro to Hacking")
    st = make.user("student"); make.enroll(st, course)
    sid = client.post(f"{A}/schedules", json=_body(course_id=course.id), headers=H(creator)).json()["id"]
    row = db.get(Schedule, sid); row.meeting_link = "/api/v1/users/profile"; row.recording_url = "api/v1/x"; db.commit()
    d = client.get(f"{A}/schedule/{sid}", headers=H(st)).json()
    assert d["meeting_link"] is None and d["recording_url"] is None and d["link_invalid"] is True
    assert d["course_title"] == "Intro to Hacking"
    adm = client.get("/api/v1/admin/schedules", headers=H(st)).json()
    assert adm[0]["course_title"] == "Intro to Hacking" and adm[0]["meeting_link"] is None
    mine = client.get(f"{A}/sessions/mine", headers=H(st)).json()
    assert mine[0]["course_title"] == "Intro to Hacking"


def test_staff_can_edit_session_and_students_cannot(client, make):
    creator, st = make.user("creator"), make.user("student")
    course = make.course(creator); make.enroll(st, course)
    sid = client.post(f"{A}/schedules", json=_body(course_id=course.id), headers=H(creator)).json()["id"]
    r = client.put(f"{A}/schedules/{sid}", json={"title": "Renamed", "meeting_link": "meet.example.com/new"}, headers=H(creator))
    assert r.status_code == 200 and r.json()["title"] == "Renamed" and r.json()["meeting_link"] == "https://meet.example.com/new"
    assert client.put(f"{A}/schedules/{sid}", json={"title": "x"}, headers=H(st)).status_code == 403
