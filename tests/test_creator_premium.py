from datetime import datetime, timedelta, timezone

from tests.conftest import H


def test_plan_reflects_entitlements(client, make):
    free = make.user("creator")
    pro = make.user("creator", plan="pro")
    assert client.get("/api/v1/creator/plan", headers=H(free)).json()["plan"] == "free"
    body = client.get("/api/v1/creator/plan", headers=H(pro)).json()
    assert body["plan"] == "pro" and "live_sessions" in body["features"]


def test_expired_plan_falls_back_to_free(client, make, db):
    u = make.user("creator", plan="pro")
    u.creator_plan_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()
    assert client.get("/api/v1/creator/plan", headers=H(u)).json()["plan"] == "free"


def test_students_cannot_use_creator_routes(client, make):
    s = make.user("student")
    assert client.get("/api/v1/creator/plan", headers=H(s)).status_code == 403


# ── learning paths (organisation plan) ───────────────────────────────────────
def test_paths_require_organisation_plan(client, make):
    for plan in ("free", "pro"):
        u = make.user("creator", plan=plan)
        r = client.post("/api/v1/creator/paths", json={"title": "My Path"}, headers=H(u))
        assert r.status_code == 402
        assert r.json()["detail"]["code"] == "plan_required"


def test_org_creator_builds_path_with_only_own_courses(client, make):
    org = make.user("creator", plan="organisation")
    other = make.user("creator", plan="organisation")
    mine, theirs = make.course(org), make.course(other)

    r = client.post("/api/v1/creator/paths", json={"title": "Full Stack", "course_ids": [mine.id]}, headers=H(org))
    assert r.status_code == 201
    body = r.json()
    assert body["is_active"] is False and body["pending_review"] is True   # needs admin approval
    assert [c["id"] for c in body["courses"]] == [mine.id]

    bad = client.post("/api/v1/creator/paths", json={"title": "Sneaky", "course_ids": [theirs.id]}, headers=H(org))
    assert bad.status_code == 400

    # another creator cannot edit it
    r = client.put(f"/api/v1/creator/paths/{body['id']}", json={"title": "Hijacked"}, headers=H(other))
    assert r.status_code == 404


# ── certificates ─────────────────────────────────────────────────────────────
def test_creator_issues_certificate_to_enrolled_student(client, make):
    creator = make.user("creator")
    student = make.user("student")
    course = make.course(creator)
    make.enroll(student, course)

    r = client.post("/api/v1/creator/certificates", json={"course_id": course.id, "user_id": student.id}, headers=H(creator))
    assert r.status_code == 201 and r.json()["cert_number"].startswith("ILT-")

    dup = client.post("/api/v1/creator/certificates", json={"course_id": course.id, "user_id": student.id}, headers=H(creator))
    assert dup.status_code == 409

    mine = client.get("/api/v1/enrollments/certificates", headers=H(student)).json()
    assert len(mine) == 1 and mine[0]["course_id"] == course.id


def test_certificate_rules(client, make):
    creator, other = make.user("creator"), make.user("creator")
    student, stranger = make.user("student"), make.user("student")
    course = make.course(creator)
    make.enroll(student, course)

    # not the course owner
    r = client.post("/api/v1/creator/certificates", json={"course_id": course.id, "user_id": student.id}, headers=H(other))
    assert r.status_code == 403
    # student not enrolled
    r = client.post("/api/v1/creator/certificates", json={"course_id": course.id, "user_id": stranger.id}, headers=H(creator))
    assert r.status_code == 400


def test_revoke_only_by_issuer(client, make):
    creator, other = make.user("creator"), make.user("creator")
    student = make.user("student")
    course = make.course(creator)
    make.enroll(student, course)
    cid = client.post("/api/v1/creator/certificates", json={"course_id": course.id, "user_id": student.id}, headers=H(creator)).json()["id"]
    assert client.post(f"/api/v1/creator/certificates/{cid}/revoke", headers=H(other)).status_code == 403
    assert client.post(f"/api/v1/creator/certificates/{cid}/revoke", headers=H(creator)).status_code == 200
    assert client.get("/api/v1/enrollments/certificates", headers=H(student)).json() == []
