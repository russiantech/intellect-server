"""Round 7 tests: live-room providers + recording link."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.conftest import H

LIVE_ENV = ["JAAS_APP_ID", "JAAS_KID", "JAAS_PRIVATE_KEY", "LIVE_JITSI_DOMAIN", "JITSI_APP_ID", "JITSI_APP_SECRET"]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in LIVE_ENV:
        monkeypatch.delenv(k, raising=False)


def _sched(course_id=None, **kw):
    now = datetime.now(timezone.utc)
    return {"title": "Live class", "start_time": (now + timedelta(days=1)).isoformat(),
            "end_time": (now + timedelta(days=1, hours=1)).isoformat(), "course_id": course_id, **kw}


def _room_setup(client, make):
    pro = make.user("creator", plan="pro")
    course = make.course(pro)
    sid = client.post("/api/v1/attendance/schedules", headers=H(pro), json=_sched(course.id, in_app=True)).json()["id"]
    student = make.user("student")
    make.enroll(student, course)
    return pro, student, sid


def test_public_jitsi_is_reported_not_embeddable(client, make):
    pro, student, sid = _room_setup(client, make)
    r = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(student)).json()
    assert r["mode"] == "public" and r["embeddable"] is False and r["jwt"] is None
    assert r["url"].startswith("https://meet.jit.si/intellect-")


def test_self_hosted_domain_with_and_without_token(client, make, monkeypatch):
    pro, student, sid = _room_setup(client, make)
    monkeypatch.setenv("LIVE_JITSI_DOMAIN", "meet.example.com")
    r = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(student)).json()
    assert r["mode"] == "self_hosted" and r["embeddable"] and r["jwt"] is None
    assert r["external_api_url"] == "https://meet.example.com/external_api.js"

    monkeypatch.setenv("JITSI_APP_ID", "intellect")
    monkeypatch.setenv("JITSI_APP_SECRET", "s" * 40)
    host = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(pro)).json()
    claims = jwt.decode(host["jwt"], "s" * 40, algorithms=["HS256"], audience="intellect")
    assert claims["context"]["user"]["moderator"] == "true" and claims["room"] == host["room"]
    stu = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(student)).json()
    assert jwt.decode(stu["jwt"], "s" * 40, algorithms=["HS256"], audience="intellect")["context"]["user"]["moderator"] == "false"


def test_jaas_rs256_token_and_recording_permission(client, make, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    pub = key.public_key()
    monkeypatch.setenv("JAAS_APP_ID", "vpaas-magic-cookie-abc")
    monkeypatch.setenv("JAAS_KID", "vpaas-magic-cookie-abc/key1")
    monkeypatch.setenv("JAAS_PRIVATE_KEY", pem.replace("\n", "\\n"))   # how it is stored in an .env file
    pro, student, sid = _room_setup(client, make)

    host = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(pro)).json()
    assert host["mode"] == "jaas" and host["domain"] == "8x8.vc" and host["room"].startswith("vpaas-magic-cookie-abc/")
    assert host["external_api_url"] == "https://8x8.vc/vpaas-magic-cookie-abc/external_api.js"
    hdr = jwt.get_unverified_header(host["jwt"])
    assert hdr["kid"] == "vpaas-magic-cookie-abc/key1" and hdr["alg"] == "RS256"
    c = jwt.decode(host["jwt"], pub, algorithms=["RS256"], audience="jitsi")
    assert c["sub"] == "vpaas-magic-cookie-abc" and c["context"]["user"]["moderator"] == "true"
    assert c["context"]["features"]["recording"] == "true"
    stu = client.get(f"/api/v1/attendance/schedules/{sid}/room", headers=H(student)).json()
    sc = jwt.decode(stu["jwt"], pub, algorithms=["RS256"], audience="jitsi")
    assert sc["context"]["user"]["moderator"] == "false" and sc["context"]["features"]["recording"] == "false"
    assert stu["can_record"] is False and host["can_record"] is True

    # recording link: host saves it, students cannot; students see it afterwards when allowed
    url = "https://8x8.vc/recordings/abc.mp4"
    assert client.post(f"/api/v1/attendance/schedules/{sid}/recording", headers=H(student), json={"url": url}).status_code == 403
    assert client.post(f"/api/v1/attendance/schedules/{sid}/recording", headers=H(pro), json={"url": "javascript:x"}).status_code == 422
    ok = client.post(f"/api/v1/attendance/schedules/{sid}/recording", headers=H(pro), json={"url": url})
    assert ok.status_code == 200 and ok.json()["recording_url"] == url
    mine = client.get("/api/v1/attendance/sessions/mine", headers=H(student)).json()
    rows = mine.get("items", mine) if isinstance(mine, dict) else mine
    assert any(x["id"] == sid and x["recording_url"] == url for x in rows)


# ── discounts: multi-course / path targeting, ownership ──────────────────────
from app.models import LearningPath


def _mkpath(db, owner, n):
    p = LearningPath(title=f"Path {n}", slug=f"path-{n}", owner_id=owner.id, fee=5000)
    db.add(p); db.commit()
    return p


def _validate(client, code, **kw):
    return client.post("/api/v1/payments/discounts/validate", json={"code": code, **kw}).json()["data"]


def test_one_code_many_courses_and_paths(client, make, db):
    cr = make.user("creator")
    c1, c2, c3 = (make.course(cr, fee=10000) for _ in range(3))
    path = _mkpath(db, cr, 1)
    r = client.post("/api/v1/payments/discounts", headers=H(cr), json={
        "code": "multi20", "discount_type": "percentage", "value": 20, "applies_to": "selected",
        "course_ids": [c1.id, c2.id], "path_ids": [path.id]})
    assert r.status_code == 201 and r.json()["data"]["applies_to"] == "selected"
    assert _validate(client, "MULTI20", course_id=c1.id)["final_price"] == 8000
    assert _validate(client, "multi20", course_id=c2.id)["valid"] is True
    assert _validate(client, "MULTI20", path_id=path.id)["final_price"] == 4000
    assert _validate(client, "MULTI20", course_id=c3.id)["valid"] is False     # not in the selection
    lst = client.get("/api/v1/payments/discounts", headers=H(cr)).json()["data"]["items"]
    assert lst[0]["course_ids"] == sorted([c1.id, c2.id]) and lst[0]["path_ids"] == [path.id]
    assert {c["title"] for c in lst[0]["courses"]} == {c1.title, c2.title}


def test_single_target_keeps_legacy_shape_and_creator_scope(client, make, db):
    a, b = make.user("creator"), make.user("creator")
    ca, cb = make.course(a, fee=1000), make.course(b, fee=1000)
    ok = client.post("/api/v1/payments/discounts", headers=H(a), json={"code": "ONE", "value": 100, "discount_type": "fixed", "applies_to": "course", "course_id": ca.id})
    assert ok.status_code == 201 and ok.json()["data"]["applies_to"] == "course"
    assert _validate(client, "ONE", course_id=ca.id)["final_price"] == 900
    # someone else's course, global codes, and other creators' lists are all off limits
    assert client.post("/api/v1/payments/discounts", headers=H(a), json={"code": "STEAL", "value": 10, "course_ids": [cb.id], "applies_to": "selected"}).status_code == 403
    assert client.post("/api/v1/payments/discounts", headers=H(a), json={"code": "GLOBAL", "value": 10}).status_code == 403
    assert client.get("/api/v1/payments/discounts", headers=H(b)).json()["data"]["items"] == []
    did = ok.json()["data"]["id"]
    assert client.delete(f"/api/v1/payments/discounts/{did}", headers=H(b)).status_code == 404
    assert client.delete(f"/api/v1/payments/discounts/{did}", headers=H(a)).status_code == 200
    assert _validate(client, "ONE", course_id=ca.id)["valid"] is False


def test_admin_global_code_and_validation(client, make):
    admin, stu = make.user("admin"), make.user("student")
    c = make.course(None, fee=2000)
    assert client.post("/api/v1/payments/discounts", headers=H(stu), json={"code": "XYZ", "value": 5}).status_code in (401, 403)
    assert client.post("/api/v1/payments/discounts", headers=H(admin), json={"code": "ALL10", "value": 10}).status_code == 201
    assert _validate(client, "all10", course_id=c.id)["final_price"] == 1800
    for bad in ({"code": "BAD1", "value": 150}, {"code": "BAD2", "value": 0}, {"code": "x", "value": 5},
                {"code": "BAD3", "value": 5, "discount_type": "weird"}, {"code": "BAD4", "value": 5, "max_uses": 0}):
        assert client.post("/api/v1/payments/discounts", headers=H(admin), json=bad).status_code == 422
    assert client.post("/api/v1/payments/discounts", headers=H(admin), json={"code": "all10", "value": 5}).status_code == 400


# ── lesson content: access, protection, download opt-in ──────────────────────
from app.models import Lesson, Topic
from app.models.courses import ContentType, TopicContent


def _content_setup(db, make, monkeypatch, free=False):
    monkeypatch.setattr("app.api.v1.courses.create_signed_url", lambda *a, **k: "https://cdn.example/signed?x=1")
    owner = make.user("creator")
    course = make.course(owner)
    lesson = Lesson(title="L1", course_id=course.id); db.add(lesson); db.commit()
    topic = Topic(title="T1", course_id=course.id, lesson_id=lesson.id, is_free_preview=free); db.add(topic); db.commit()
    video = TopicContent(title="v.mp4", content_type=ContentType.video, file_path="https://store.example/courses/content/v.mp4",
                         mime_type="video/mp4", topic_id=topic.id, order_index=0)
    deck = TopicContent(title="slides.pptx", content_type=ContentType.ppt, file_path="https://store.example/courses/content/s.pptx",
                        mime_type="application/vnd.ms-powerpoint", topic_id=topic.id, order_index=1)
    db.add_all([video, deck]); db.commit()
    return owner, course, topic, video, deck


def _path(url):
    return "/api/v1" + url.split("/api/v1", 1)[1]


def test_owner_sees_own_uploads_and_strangers_do_not(client, make, db, monkeypatch):
    owner, course, topic, video, deck = _content_setup(db, make, monkeypatch)
    url = f"/api/v1/courses/{course.id}/topics/{topic.id}/content"
    r = client.get(url, headers=H(owner))                      # not enrolled, but the owner: used to 403
    assert r.status_code == 200 and len(r.json()["contents"]) == 2
    assert all("store.example" not in (c["url"] or "") for c in r.json()["contents"])   # raw storage URL never exposed
    assert client.get(url, headers=H(make.user("student"))).status_code == 403
    assert client.get(url).status_code == 401
    stu = make.user("student"); make.enroll(stu, course)
    assert client.get(url, headers=H(stu)).status_code == 200


def test_download_is_blocked_unless_instructor_allows(client, make, db, monkeypatch):
    owner, course, topic, video, deck = _content_setup(db, make, monkeypatch)
    stu = make.user("student"); make.enroll(stu, course)
    items = {c["title"]: c for c in client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content", headers=H(stu)).json()["contents"]}
    assert items["v.mp4"]["can_download"] is False and items["v.mp4"]["allow_download"] is False

    play = client.get(_path(items["v.mp4"]["url"]), follow_redirects=False)           # streaming/viewing works
    assert play.status_code == 302 and play.headers["location"].startswith("https://cdn.example/")
    assert client.get(_path(items["v.mp4"]["url"]) + "?dl=1", follow_redirects=False).status_code == 403
    assert client.get(_path(items["slides.pptx"]["url"]), follow_redirects=False).status_code == 403   # not viewable inline

    other = make.user("creator")
    base = f"/api/v1/courses/{course.id}/topics/{topic.id}/content/{deck.id}/settings"
    assert client.patch(base, headers=H(other), json={"allow_download": True}).status_code == 403
    assert client.patch(base, headers=H(stu), json={"allow_download": True}).status_code == 403
    assert client.patch(base, headers=H(owner), json={"allow_download": True}).json()["allow_download"] is True

    fresh = {c["title"]: c for c in client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content", headers=H(stu)).json()["contents"]}
    assert fresh["slides.pptx"]["can_download"] is True
    assert client.get(_path(fresh["slides.pptx"]["url"]) + "?dl=1", follow_redirects=False).status_code == 302
    assert client.get(_path(fresh["v.mp4"]["url"]) + "?dl=1", follow_redirects=False).status_code == 403   # still locked
    # the owner can always fetch their own files
    own = {c["title"]: c for c in client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content", headers=H(owner)).json()["contents"]}
    assert client.get(_path(own["v.mp4"]["url"]) + "?dl=1", follow_redirects=False).status_code == 302


def test_free_preview_for_anonymous_uses_signed_serve_urls(client, make, db, monkeypatch):
    owner, course, topic, video, deck = _content_setup(db, make, monkeypatch, free=True)
    r = client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content")
    assert r.status_code == 200
    u = next(c["url"] for c in r.json()["contents"] if c["title"] == "v.mp4")
    assert "/courses/serve/" in u and "store.example" not in u
    assert client.get(_path(u), follow_redirects=False).status_code == 302


# ── in-app preview of office/text files (real LibreOffice conversion) ────────
import shutil as _shutil

needs_soffice = pytest.mark.skipif(not _shutil.which("soffice"), reason="LibreOffice not installed")


@needs_soffice
def test_office_preview_renders_pdf_and_respects_access(client, make, db, monkeypatch, tmp_path):
    from app.services import office_preview as op
    monkeypatch.setattr(op, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(op, "_fetch_source", lambda *a, **k: b"Week 1 notes\nVariables and expressions\n")
    owner, course, topic, video, deck = _content_setup(db, make, monkeypatch)
    note = TopicContent(title="notes.txt", content_type=ContentType.doc, file_path="https://store.example/courses/content/n.txt",
                        mime_type="text/plain", file_size_bytes=41, topic_id=topic.id, order_index=2)
    db.add(note); db.commit()
    stu = make.user("student"); make.enroll(stu, course)
    items = {c["title"]: c for c in client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content", headers=H(stu)).json()["contents"]}
    assert items["notes.txt"]["preview_url"] and "/courses/preview/" in items["notes.txt"]["preview_url"]
    assert items["slides.pptx"]["preview_url"]                                   # pptx previewable too
    assert items["v.mp4"]["preview_url"] is None                                 # media is streamed, not previewed

    r = client.get(_path(items["notes.txt"]["preview_url"]))
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
    assert (tmp_path / f"{note.id}_41.pdf").exists()                             # cached for next time
    assert client.get(_path(items["notes.txt"]["preview_url"])).status_code == 200
    # the raw original is still blocked for learners
    assert client.get(_path(items["notes.txt"]["url"]), follow_redirects=False).status_code == 403
    # no token / foreign token / unsupported type
    assert client.get("/api/v1/courses/preview/garbage").status_code in (400, 401, 403)
    assert client.get(_path(items["v.mp4"]["url"]).replace("/serve/", "/preview/")).status_code == 415


def test_preview_not_offered_without_engine(client, make, db, monkeypatch):
    from app.services import office_preview as op
    monkeypatch.setattr(op, "soffice_path", lambda: None)
    owner, course, topic, video, deck = _content_setup(db, make, monkeypatch)
    items = client.get(f"/api/v1/courses/{course.id}/topics/{topic.id}/content", headers=H(owner)).json()["contents"]
    assert all(c["preview_url"] is None for c in items)


# ── courses listing: same numbers, far fewer queries ─────────────────────────
def test_course_listing_counts_and_query_budget(client, make, db):
    from sqlalchemy import event
    from app.models import Feedback
    from app.core.performance.cache_config import cache
    owner = make.user("creator")
    course = make.course(owner)
    from app.models.courses import CourseStatus
    course.status = CourseStatus.published; db.commit()
    l1, l2 = Lesson(title="A", course_id=course.id), Lesson(title="B", course_id=course.id)
    db.add_all([l1, l2]); db.commit()
    db.add_all([Topic(title="t1", course_id=course.id, lesson_id=l1.id), Topic(title="t2", course_id=course.id, lesson_id=l1.id),
                Topic(title="t3", course_id=course.id, lesson_id=l2.id)])
    s1, s2 = make.user("student"), make.user("student")
    make.enroll(s1, course); make.enroll(s2, course)
    db.add_all([Feedback(course_id=course.id, user_id=s1.id, rating=4), Feedback(course_id=course.id, user_id=s2.id, rating=5)])
    db.commit()
    cache.invalidate("courses:")

    stmts = []
    eng = db.get_bind()
    listener = lambda conn, cur, stmt, *a: stmts.append(stmt)  # noqa: E731
    event.listen(eng, "before_cursor_execute", listener)
    try:
        r = client.get("/api/v1/courses/?per_page=10")
    finally:
        event.remove(eng, "before_cursor_execute", listener)
    assert r.status_code == 200
    item = next(i for i in r.json()["items"] if i["id"] == course.id)
    assert (item["lessons_count"], item["topics_count"], item["enrolled_count"], item["feedback_count"], item["avg_rating"]) == (2, 3, 2, 2, 4.5)
    # count + page + courses + categories + tags + one aggregate (+ optional-user lookups) — no per-row loading
    assert len(stmts) <= 9, f"{len(stmts)} queries: {stmts}"
