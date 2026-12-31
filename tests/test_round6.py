import json
from datetime import datetime, timedelta, timezone

from app.models import Lesson
from tests.conftest import H

M = "/api/v1/messages"
LA = "/api/v1/lesson-assessments"


# ───────────────────────── Chat ─────────────────────────

def test_contacts_scopes_and_send_rules(client, make):
    admin = make.user("admin", name="Ada Admin")
    creator = make.user("creator", name="Chidi Teacher")
    course = make.course(creator)
    mine, stranger, other_student = make.user("student", name="Mia Learner"), make.user("student", name="Zed Stranger"), make.user("student", name="Mia Other")
    make.enroll(mine, course)

    # student: sees instructors + admins, not other students
    r = client.get(f"{M}/contacts", params={"q": "Chidi"}, headers=H(mine)).json()
    assert [c["id"] for c in r] == [creator.id] and r[0]["primary_role"]
    assert client.get(f"{M}/contacts", params={"q": "Zed"}, headers=H(mine)).json() == []
    assert client.get(f"{M}/contacts", params={"q": "C"}, headers=H(mine)).json() == []          # < 2 letters
    sugg = {c["id"] for c in client.get(f"{M}/contacts", headers=H(mine)).json()}
    assert creator.id in sugg and admin.id in sugg and stranger.id not in sugg

    # creator: sees own learners by search, but not unrelated students
    assert [c["id"] for c in client.get(f"{M}/contacts", params={"q": "Mia"}, headers=H(creator)).json()] == [mine.id]

    # admin: must search, finds anyone
    assert client.get(f"{M}/contacts", headers=H(admin)).json() == []
    assert {c["id"] for c in client.get(f"{M}/contacts", params={"q": "Mia"}, headers=H(admin)).json()} == {mine.id, other_student.id}

    # deep-link resolve
    assert client.get(f"{M}/contacts", params={"user_id": creator.id}, headers=H(mine)).json()[0]["id"] == creator.id
    assert client.get(f"{M}/contacts", params={"user_id": stranger.id}, headers=H(mine)).json() == []

    # sending
    assert client.post(f"{M}/", json={"recipient_id": creator.id, "body": "hi"}, headers=H(mine)).status_code == 201
    assert client.post(f"{M}/", json={"recipient_id": stranger.id, "body": "hi"}, headers=H(mine)).status_code == 403
    # a reply to someone who messaged you is always allowed
    assert client.post(f"{M}/", json={"recipient_id": mine.id, "body": "hello"}, headers=H(creator)).status_code == 201
    assert client.post(f"{M}/", json={"recipient_id": mine.id, "body": "hi"}, headers=H(stranger)).status_code == 403


# ───────────────────── Assessments ─────────────────────

def _setup(make, db):
    creator = make.user("creator")
    course = make.course(creator)
    lesson = Lesson(title="L1", course_id=course.id)
    db.add(lesson); db.commit()
    return creator, course, lesson


def _q(body="2+2?", qt="mcq", marks=2, **kw):
    base = {"body": body, "question_type": qt, "marks": marks}
    if qt == "mcq":
        base["options"] = kw.pop("options", [{"text": "3", "is_correct": False}, {"text": "4", "is_correct": True}])
    base.update(kw)
    return base


def _create(client, creator, course, lesson, questions=None, **kw):
    body = {"title": "Quiz 1", "assessment_type": "quiz", "course_id": course.id, "lesson_id": lesson.id,
            "pass_mark": 50, "max_attempts": 2, "questions": questions or [], **kw}
    return client.post(f"{LA}/", json=body, headers=H(creator))


def test_questions_persist_across_reload_with_add_update_delete(client, make, db):
    creator, course, lesson = _setup(make, db)
    r = _create(client, creator, course, lesson, [_q(), _q("Sky is blue", "true_false", 1, correct_answer="True")])
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["total_marks"] == 3 and a["questions_count"] == 2
    aid = a["id"]

    # add one more, via the per-question endpoint
    r = client.post(f"{LA}/{aid}/questions", json=_q("Name a prime", "short_answer", 4, correct_answer="2"), headers=H(creator))
    assert r.status_code == 201 and r.json()["total_marks"] == 7

    # "refresh": a brand new GET as the creator shows everything, with answers
    got = client.get(f"{LA}/{aid}", headers=H(creator)).json()
    assert [q["body"] for q in got["questions"]] == ["2+2?", "Sky is blue", "Name a prime"]
    assert got["questions"][0]["options"][1]["is_correct"] is True and got["questions"][1]["correct_answer"] == "true"

    # update one question
    q0 = got["questions"][0]["id"]
    body = _q("What is 3+3?", marks=5, options=[{"text": "6", "is_correct": True}, {"text": "7", "is_correct": False}])
    r = client.put(f"{LA}/{aid}/questions/{q0}", json=body, headers=H(creator))
    assert r.status_code == 200
    after = client.get(f"{LA}/{aid}", headers=H(creator)).json()
    assert after["questions"][0]["body"] == "What is 3+3?" and after["questions"][0]["id"] == q0 and after["total_marks"] == 10

    # delete one
    q1 = after["questions"][1]["id"]
    assert client.delete(f"{LA}/{aid}/questions/{q1}", headers=H(creator)).status_code == 200
    final = client.get(f"{LA}/{aid}", headers=H(creator)).json()
    assert [q["body"] for q in final["questions"]] == ["What is 3+3?", "Name a prime"] and final["total_marks"] == 9


def test_bulk_update_via_put_assessment_syncs_questions_and_reorders(client, make, db):
    creator, course, lesson = _setup(make, db)
    a = _create(client, creator, course, lesson, [_q("A"), _q("B"), _q("C")]).json()
    ids = {q["body"]: q["id"] for q in a["questions"]}
    payload = {"title": "Renamed", "questions": [
        {**_q("C"), "id": ids["C"]},                    # moved first
        {**_q("A edited", marks=3), "id": ids["A"]},     # edited
        _q("D new"),                                     # created; B omitted -> deleted
    ]}
    r = client.put(f"{LA}/{a['id']}", json=payload, headers=H(creator))
    assert r.status_code == 200, r.text
    got = client.get(f"{LA}/{a['id']}", headers=H(creator)).json()
    assert got["title"] == "Renamed"
    assert [q["body"] for q in got["questions"]] == ["C", "A edited", "D new"]
    assert got["questions"][0]["id"] == ids["C"] and ids["B"] not in {q["id"] for q in got["questions"]}
    assert got["total_marks"] == 2 + 3 + 2
    # foreign question ids are rejected
    bad = client.put(f"{LA}/{a['id']}", json={"questions": [{**_q("X"), "id": 999999}]}, headers=H(creator))
    assert bad.status_code == 422


def test_question_validation(client, make, db):
    creator, course, lesson = _setup(make, db)
    aid = _create(client, creator, course, lesson).json()["id"]
    def add(q):
        return client.post(f"{LA}/{aid}/questions", json=q, headers=H(creator))
    assert add(_q(body="  ")).status_code == 422
    assert add(_q(options=[{"text": "only", "is_correct": True}])).status_code == 422
    assert add(_q(options=[{"text": "a"}, {"text": "b"}])).status_code == 422                 # no correct
    assert add(_q(options=[{"text": "a", "is_correct": True}, {"text": "b", "is_correct": True}])).status_code == 422
    assert add(_q(qt="true_false", correct_answer="maybe")).status_code == 422
    assert add(_q(qt="fill_blank")).status_code == 422
    assert add(_q(marks=0)).status_code == 422
    r = add(_q())
    assert r.status_code == 201 and r.json()["questions_count"] == 1       # nothing partial was saved by the failures


def test_students_never_see_answers_and_must_be_enrolled(client, make, db):
    creator, course, lesson = _setup(make, db)
    a = _create(client, creator, course, lesson, [_q(), _q("Sky blue", "true_false", 1, correct_answer="true")]).json()
    enrolled, outsider = make.user("student"), make.user("student")
    make.enroll(enrolled, course)
    # creator hits the lesson list FIRST (this used to poison the cache for students)
    staff = client.get(f"{LA}/lesson/{lesson.id}", headers=H(creator)).json()
    assert staff[0]["questions"][0]["options"][1]["is_correct"] is True
    stu = client.get(f"{LA}/lesson/{lesson.id}", headers=H(enrolled)).json()
    raw = json.dumps(stu)
    assert "is_correct" not in raw and "correct_answer" not in raw and "explanation" not in raw
    assert stu[0]["my"]["can_attempt"] is True and stu[0]["my"]["attempts_remaining"] == 2
    assert client.get(f"{LA}/lesson/{lesson.id}", headers=H(outsider)).json() == []
    assert client.get(f"{LA}/{a['id']}", headers=H(outsider)).status_code == 403
    assert client.post(f"{LA}/{a['id']}/submit", json={"answers": []}, headers=H(outsider)).status_code == 403
    d = client.get(f"{LA}/{a['id']}", headers=H(enrolled)).json()
    assert "is_correct" not in json.dumps(d)
    # edits are visible to students straight away (cache invalidated)
    client.post(f"{LA}/{a['id']}/questions", json=_q("Third", marks=1), headers=H(creator))
    assert client.get(f"{LA}/{a['id']}", headers=H(enrolled)).json()["questions_count"] == 3
    # other creators cannot edit
    other = make.user("creator")
    assert client.put(f"{LA}/{a['id']}", json={"title": "x"}, headers=H(other)).status_code == 403
    assert client.post(f"{LA}/{a['id']}/questions", json=_q(), headers=H(other)).status_code == 403


def test_take_score_track_and_attempt_limits(client, make, db):
    creator, course, lesson = _setup(make, db)
    a = _create(client, creator, course, lesson,
                [_q(marks=2), _q("Sky blue", "true_false", 1, correct_answer="true"),
                 _q("Pick primes", "multi_select", 2, options=[{"text": "2", "is_correct": True}, {"text": "3", "is_correct": True}, {"text": "4", "is_correct": False}]),
                 _q("Capital of France ___", "fill_blank", 1, correct_answer="Paris")], pass_mark=60).json()
    qs = {q["body"]: q["id"] for q in a["questions"]}
    s = make.user("student"); make.enroll(s, course)
    ans = lambda m: {"answers": [{"question_id": qs[k], "response": v} for k, v in m.items()]}

    r = client.post(f"{LA}/{a['id']}/submit", json=ans({"2+2?": "4", "Sky blue": "True", "Pick primes": "2,3", "Capital of France ___": "paris"}), headers=H(s))
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["score"] == 6 and j["max_score"] == 6 and j["percentage"] == 100 and j["passed"] is True and j["attempt_number"] == 1
    assert j["status"] == "returned" and j["assessment_title"] == "Quiz 1"

    r2 = client.post(f"{LA}/{a['id']}/submit", json=ans({"2+2?": "3", "Sky blue": "True"}), headers=H(s))
    assert r2.status_code == 201 and r2.json()["score"] == 1 and r2.json()["passed"] is False
    assert client.post(f"{LA}/{a['id']}/submit", json=ans({}), headers=H(s)).status_code == 403     # max 2 attempts

    mine = client.get(f"{LA}/submissions/my", headers=H(s)).json()
    assert len(mine) == 2 and mine[0]["assessment_title"] == "Quiz 1" and {m["attempt_number"] for m in mine} == {1, 2}
    assert client.get(f"{LA}/submissions/my", params={"course_id": course.id, "assessment_type": "quiz"}, headers=H(s)).status_code == 200
    summ = client.get(f"{LA}/{a['id']}", headers=H(s)).json()["my"]
    assert summ["attempts_used"] == 2 and summ["best_percentage"] == 100 and summ["can_attempt"] is False

    # the creator can see the roster with names; another student cannot see someone else's result
    roster = client.get(f"{LA}/course/{course.id}/submissions", headers=H(creator)).json()
    assert len(roster) == 2 and roster[0]["student_name"]
    other = make.user("student"); make.enroll(other, course)
    assert client.get(f"{LA}/submissions/{j['id']}", headers=H(other)).status_code == 403
    assert client.get(f"{LA}/course/{course.id}/submissions", headers=H(other)).status_code == 403


def test_due_date_inactive_and_open_answers_flow_to_manual_grading(client, make, db, monkeypatch):
    creator, course, lesson = _setup(make, db)
    s = make.user("student"); make.enroll(s, course)
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    late = _create(client, creator, course, lesson, [_q()], due_date=past).json()
    assert client.post(f"{LA}/{late['id']}/submit", json={"answers": []}, headers=H(s)).status_code == 400
    assert client.get(f"{LA}/{late['id']}", headers=H(s)).json()["my"]["past_due"] is True

    # no AI configured in tests: essay stays for the tutor, never silently zero-graded as "passed/failed"
    monkeypatch.setattr("app.api.v1.lesson_assessments.grade_question_batch", lambda **k: [])
    a = _create(client, creator, course, lesson, [_q(), _q("Explain X", "essay", 8)], pass_mark=50).json()
    qs = {q["body"]: q["id"] for q in a["questions"]}
    r = client.post(f"{LA}/{a['id']}/submit", json={"answers": [{"question_id": qs["2+2?"], "response": "4"}, {"question_id": qs["Explain X"], "response": "because"}]}, headers=H(s)).json()
    assert r["status"] == "reviewing" and r["passed"] is None and r["score"] == 2
    # creator grades manually (this endpoint used to 404 from the client)
    g = client.post(f"{LA}/submissions/{r['id']}/tutor-grade",
                    json={"answers": [{"question_id": qs["Explain X"], "score": 6, "feedback": "good"}], "overall_feedback": "nice"}, headers=H(creator))
    assert g.status_code == 200, g.text
    gj = g.json()
    assert gj["score"] == 8 and gj["percentage"] == 80 and gj["passed"] is True and gj["status"] == "returned" and gj["tutor_feedback"] == "nice"
    assert client.post(f"{LA}/submissions/{r['id']}/tutor-grade", json={"answers": []}, headers=H(s)).status_code == 403

    # soft delete hides it from students but keeps history
    assert client.delete(f"{LA}/{a['id']}", headers=H(creator)).status_code == 200
    assert client.get(f"{LA}/{a['id']}", headers=H(s)).status_code == 404
    assert len(client.get(f"{LA}/submissions/my", headers=H(s)).json()) == 1


def test_ai_generate_can_persist_and_is_normalised(client, make, db, monkeypatch):
    creator, course, lesson = _setup(make, db)
    a = _create(client, creator, course, lesson, [_q()]).json()
    drafts = [
        {"body": "Capital of Nigeria?", "question_type": "mcq", "options": [{"text": "Abuja", "is_correct": True}, {"text": "Lagos", "is_correct": False}], "marks": 1},
        {"body": "broken mcq", "question_type": "mcq", "options": [{"text": "x"}], "marks": 1},        # unusable: dropped
        {"body": "Water boils at 100C", "question_type": "true_false", "correct_answer": "True", "marks": 1},
    ]
    monkeypatch.setattr("app.api.v1.lesson_assessments.generate_assessment_questions", lambda **k: drafts)
    r = client.post(f"{LA}/{a['id']}/ai-generate-questions", params={"count": 5, "save": "true"}, headers=H(creator))
    assert r.status_code == 200 and r.json()["count"] == 2 and r.json()["saved"] is True
    got = client.get(f"{LA}/{a['id']}", headers=H(creator)).json()
    assert got["questions_count"] == 3 and got["total_marks"] == 4
    # preview mode doesn't save
    r = client.post(f"{LA}/{a['id']}/ai-generate-questions", headers=H(creator))
    assert r.json()["saved"] is False and client.get(f"{LA}/{a['id']}", headers=H(creator)).json()["questions_count"] == 3
    # AI totally down -> clear message
    monkeypatch.setattr("app.api.v1.lesson_assessments.generate_assessment_questions", lambda **k: [])
    r = client.post(f"{LA}/{a['id']}/ai-generate-questions", headers=H(creator))
    assert r.status_code == 502 and "manually" in r.json()["detail"]
    assert client.post(f"{LA}/{a['id']}/ai-generate-questions", headers=H(make.user("creator"))).status_code == 403


def test_tutor_scope_and_staff_submission_feed(client, make, db):
    from app.models.misc import TutorAssignment
    from app.enums.core import TutorAssignmentStatus
    creator, course, lesson = _setup(make, db)
    a = _create(client, creator, course, lesson, [_q("Explain", "essay", 5)], pass_mark=40).json()
    s = make.user("student"); make.enroll(s, course)
    sub = client.post(f"{LA}/{a['id']}/submit", json={"answers": [{"question_id": a["questions"][0]["id"], "response": "x"}]}, headers=H(s))
    assert sub.status_code == 201
    tutor = make.user("tutor")
    # an unassigned tutor is not staff for this course: no answers, no submissions, no grading
    assert client.get(f"{LA}/{a['id']}", headers=H(tutor)).status_code == 403
    assert client.get(f"{LA}/staff/submissions", headers=H(tutor)).status_code == 403
    assert client.post(f"{LA}/submissions/{sub.json()['id']}/tutor-grade", json={"score_override": 5}, headers=H(tutor)).status_code == 403
    db.add(TutorAssignment(tutor_id=tutor.id, course_id=course.id, status=TutorAssignmentStatus.approved)); db.commit()
    feed = client.get(f"{LA}/staff/submissions", params={"status": "reviewing"}, headers=H(tutor)).json()
    assert len(feed) == 1 and feed[0]["student_name"] and feed[0]["assessment_title"]
    assert "correct_answer" in client.get(f"{LA}/{a['id']}", headers=H(tutor)).json()["questions"][0]
    g = client.post(f"{LA}/submissions/{sub.json()['id']}/tutor-grade", json={"score_override": 5, "overall_feedback": "ok"}, headers=H(tutor))
    assert g.status_code == 200 and g.json()["passed"] is True
    assert len(client.get(f"{LA}/staff/submissions", headers=H(creator)).json()) == 1
    assert client.get(f"{LA}/staff/submissions", headers=H(make.user("student"))).status_code == 403
    assert len(client.get(f"{LA}/staff/submissions", headers=H(make.user("admin"))).json()) == 1


def test_created_assessment_is_found_by_students_and_in_available_list(client, make, db):
    creator, course, lesson = _setup(make, db)
    s = make.user("student"); make.enroll(s, course)
    # student looked at the lesson BEFORE the assessment existed
    assert client.get(f"{LA}/lesson/{lesson.id}", headers=H(s)).json() == []
    assert client.get(f"{LA}/available", headers=H(s)).json() == []
    a = _create(client, creator, course, lesson, [_q()]).json()
    again = client.get(f"{LA}/lesson/{lesson.id}", headers=H(s)).json()
    assert [x["id"] for x in again] == [a["id"]]
    av = client.get(f"{LA}/available", headers=H(s)).json()
    assert [x["id"] for x in av] == [a["id"]] and av[0]["course_title"] and av[0]["my"]["can_attempt"] is True
    assert "questions" not in av[0]
    assert client.get(f"{LA}/available", headers=H(make.user("student"))).json() == []
    _create(client, creator, course, lesson, [])          # empty ones are not offered
    assert [x["id"] for x in client.get(f"{LA}/available", headers=H(s)).json()] == [a["id"]]
    client.delete(f"{LA}/{a['id']}", headers=H(creator))
    assert client.get(f"{LA}/available", headers=H(s)).json() == []


# ───────────────────── Topic quiz ─────────────────────

Q = "/api/v1/quizzes"


def _topic(make, db, course):
    from app.models import Topic
    l = Lesson(title="QL", course_id=course.id)
    db.add(l); db.commit()
    t = Topic(title="T1", course_id=course.id, lesson_id=l.id)
    db.add(t); db.commit()
    return t


def test_topic_quiz_create_edit_reload_and_take(client, make, db):
    creator = make.user("creator"); course = make.course(creator)
    topic = _topic(make, db, course)
    body = {"title": "Check", "pass_score": 60, "max_attempts": 2, "show_correct_after": True, "shuffle_questions": False,
            "questions": [_q(), _q("Sky blue", "true_false", 1, correct_answer="True")]}
    r = client.post(f"{Q}/topic/{topic.id}", json=body, headers=H(creator))
    assert r.status_code == 201, r.text
    qid = r.json()["id"]
    # editor view returns answers + settings under the names the server uses
    m = client.get(f"{Q}/topic/{topic.id}/manage", headers=H(creator)).json()["quiz"]
    assert m["pass_score"] == 60 and m["max_attempts"] == 2 and m["questions"][0]["options"][1]["is_correct"] is True
    # editing keeps correct answers and persists after "refresh"
    m["questions"].append(_q("Third", "fill_blank", 1, correct_answer="x"))
    body2 = {**body, "title": "Check v2", "questions": m["questions"]}
    assert client.put(f"{Q}/{qid}", json=body2, headers=H(creator)).status_code == 200
    again = client.get(f"{Q}/topic/{topic.id}/manage", headers=H(creator)).json()["quiz"]
    assert again["title"] == "Check v2" and len(again["questions"]) == 3 and again["questions"][0]["options"][1]["is_correct"] is True
    # bad question -> 422 and nothing is lost
    bad = {**body2, "questions": [_q(options=[{"text": "a"}, {"text": "b"}])]}
    assert client.put(f"{Q}/{qid}", json=bad, headers=H(creator)).status_code == 422
    assert len(client.get(f"{Q}/topic/{topic.id}/manage", headers=H(creator)).json()["quiz"]["questions"]) == 3
    # student: no answers, can take it, gets scored
    s = make.user("student"); make.enroll(s, course)
    sv = client.get(f"{Q}/topic/{topic.id}", headers=H(s)).json()["quiz"]
    assert "is_correct" not in json.dumps(sv) and "correct_answer" not in json.dumps(sv)
    ids = {x["body"]: x["id"] for x in again["questions"]}
    att = client.post(f"{Q}/{qid}/attempt", json={"answers": [
        {"question_id": ids["2+2?"], "response": "4"}, {"question_id": ids["Sky blue"], "response": "true"},
        {"question_id": ids["Third"], "response": "X"}]}, headers=H(s))
    assert att.status_code == 201, att.text
    assert att.json()["pct"] == 100 and att.json()["passed"] is True
    # another creator cannot read the editor view
    assert client.get(f"{Q}/topic/{topic.id}/manage", headers=H(make.user("creator"))).status_code == 403


def test_multi_select_accepts_json_and_comma_answers():
    from app.services.quiz_grading import _parse_multi
    assert _parse_multi('["2","3"]') == {"2", "3"} and _parse_multi("2, 3") == {"2", "3"} and _parse_multi("") == set()


# ───────────────────── Calendar ─────────────────────

C = "/api/v1/calendar"
UTC = timezone.utc


def _ev(course=None, lesson=None, **kw):
    d = {"title": "Algebra class", "event_type": "class", "starts_at": "2027-01-04T17:00:00Z", "ends_at": "2027-01-04T18:30:00Z",
         "timezone": "Africa/Lagos", "audience": "enrolled", "course_id": course.id if course else None,
         "lesson_id": lesson.id if lesson else None}
    d.update(kw)
    return d


def _feed(client, user, start="2027-01-01T00:00:00Z", end="2027-02-01T00:00:00Z", **params):
    r = client.get(C, params={"start": start, "end": end, **params}, headers=H(user))
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_calendar_visibility_and_course_lesson_link(client, make, db):
    creator, course, lesson = _setup(make, db)
    stud, outsider = make.user("student"), make.user("student")
    make.enroll(stud, course)
    r = client.post(f"{C}/events", json=_ev(course, lesson, location="Room 4", url="meet.example.com/abc"), headers=H(creator))
    assert r.status_code == 201, r.text
    assert r.json()["lesson_title"] == "L1" and r.json()["url"].startswith("http")
    client.post(f"{C}/events", json=_ev(None, None, title="Mine only", audience="private", starts_at="2027-01-05T09:00:00Z", ends_at=None), headers=H(creator))
    client.post(f"{C}/events", json=_ev(None, None, title="Open house", audience="public", event_type="announcement", starts_at="2027-01-06T09:00:00Z", ends_at=None), headers=H(creator))

    assert {i["title"] for i in _feed(client, creator)} == {"Algebra class", "Mine only", "Open house"}
    seen = _feed(client, stud)
    assert {i["title"] for i in seen} == {"Algebra class", "Open house"}
    assert seen[0]["course_title"] and seen[0]["can_manage"] is False and seen[0]["lesson_title"] == "L1"
    assert {i["title"] for i in _feed(client, outsider)} == {"Open house"}
    assert [i["title"] for i in _feed(client, stud, course_id=course.id)] == ["Algebra class"]
    # outside the window nothing shows
    assert _feed(client, stud, start="2027-03-01T00:00:00Z", end="2027-03-10T00:00:00Z") == []


def test_calendar_validation_and_permissions(client, make, db):
    creator, course, lesson = _setup(make, db)
    other_creator = make.user("creator"); other_course = make.course(other_creator)
    stud = make.user("student"); make.enroll(stud, course)
    assert client.post(f"{C}/events", json=_ev(course), headers=H(stud)).status_code == 403
    assert client.post(f"{C}/events", json=_ev(other_course), headers=H(creator)).status_code == 403
    assert client.post(f"{C}/events", json=_ev(course, ends_at="2027-01-04T16:00:00Z"), headers=H(creator)).status_code == 422
    assert client.post(f"{C}/events", json=_ev(None), headers=H(creator)).status_code == 422                 # enrolled needs a course
    assert client.post(f"{C}/events", json=_ev(course, title="  "), headers=H(creator)).status_code == 422
    assert client.post(f"{C}/events", json=_ev(course, event_type="party"), headers=H(creator)).status_code == 422
    assert client.post(f"{C}/events", json=_ev(course, timezone="Mars/Base"), headers=H(creator)).status_code == 422
    assert client.post(f"{C}/events", json=_ev(course, color="red"), headers=H(creator)).status_code == 422
    foreign_lesson = Lesson(title="X", course_id=other_course.id); db.add(foreign_lesson); db.commit()
    assert client.post(f"{C}/events", json=_ev(course, foreign_lesson), headers=H(creator)).status_code == 422
    assert client.get(C, params={"start": "2027-01-01T00:00:00Z", "end": "2029-01-01T00:00:00Z"}, headers=H(stud)).status_code == 422
    assert client.get(C, params={"start": "2027-02-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"}, headers=H(stud)).status_code == 422

    ev = client.post(f"{C}/events", json=_ev(course), headers=H(creator)).json()
    assert client.put(f"{C}/events/{ev['id']}", json=_ev(course, title="x"), headers=H(other_creator)).status_code == 403
    assert client.delete(f"{C}/events/{ev['id']}", headers=H(stud)).status_code == 403
    up = client.put(f"{C}/events/{ev['id']}", json=_ev(course, title="Renamed", starts_at="2027-01-04T10:00:00Z", ends_at="2027-01-04T11:00:00Z"), headers=H(creator))
    assert up.status_code == 200 and _feed(client, stud)[0]["title"] == "Renamed"
    assert client.delete(f"{C}/events/{ev['id']}", headers=H(creator)).status_code == 200
    assert _feed(client, stud) == [] and client.get(f"{C}/events/{ev['id']}", headers=H(creator)).status_code == 404


def test_calendar_recurrence_and_timezone(client, make, db):
    creator, course, lesson = _setup(make, db)
    stud = make.user("student"); make.enroll(stud, course)
    # Mondays + Wednesdays 18:00 Lagos (= 17:00Z), starting Mon 4 Jan 2027, until 20 Jan
    r = client.post(f"{C}/events", json=_ev(course, recurrence="weekly", recurrence_days=[0, 2], recurrence_until="2027-01-20T23:59:00Z"), headers=H(creator))
    assert r.status_code == 201, r.text
    days = [i["start"][:10] for i in _feed(client, stud)]
    assert days == ["2027-01-04", "2027-01-06", "2027-01-11", "2027-01-13", "2027-01-18", "2027-01-20"]
    assert all(i["start"][11:16] == "17:00" for i in _feed(client, stud))
    # window that starts mid-series
    assert [i["start"][:10] for i in _feed(client, stud, start="2027-01-12T00:00:00Z", end="2027-01-15T00:00:00Z")] == ["2027-01-13"]

    c2 = client.post(f"{C}/events", json=_ev(course, title="Daily", recurrence="daily", recurrence_until="2027-01-07T00:00:00Z", starts_at="2027-01-05T08:00:00Z", ends_at=None), headers=H(creator)).json()
    assert len([i for i in _feed(client, stud) if i["title"] == "Daily"]) == 3
    client.delete(f"{C}/events/{c2['id']}", headers=H(creator))
    bi = client.post(f"{C}/events", json=_ev(course, title="Bi", recurrence="biweekly", starts_at="2027-01-04T09:00:00Z", ends_at=None, timezone="UTC"), headers=H(creator)).json()
    assert [i["start"][:10] for i in _feed(client, stud) if i["title"] == "Bi"] == ["2027-01-04", "2027-01-18"]
    client.delete(f"{C}/events/{bi['id']}", headers=H(creator))
    mo = client.post(f"{C}/events", json=_ev(course, title="Mo", recurrence="monthly", starts_at="2027-01-15T09:00:00Z", ends_at=None, timezone="UTC"), headers=H(creator)).json()
    got = [i["start"][:10] for i in _feed(client, stud, start="2027-01-01T00:00:00Z", end="2027-04-01T00:00:00Z") if i["title"] == "Mo"]
    assert got == ["2027-01-15", "2027-02-15", "2027-03-15"]


def test_calendar_merges_sessions_and_due_dates_and_exports_ics(client, make, db):
    from app.models.quizzes import Schedule
    creator, course, lesson = _setup(make, db)
    stud = make.user("student"); make.enroll(stud, course)
    sched = Schedule(title="Live Q&A", start_time=datetime(2027, 1, 10, 15, tzinfo=UTC), end_time=datetime(2027, 1, 10, 16, tzinfo=UTC),
                     course_id=course.id, created_by_id=creator.id, audience="enrolled")
    db.add(sched); db.commit()
    a = _create(client, creator, course, lesson, [_q()], due_date="2027-01-12T22:59:59+00:00").json()
    items = _feed(client, stud)
    by = {i["source"]: i for i in items}
    assert by["session"]["link"] == f"/sessions/{sched.id}" and by["session"]["course_title"]
    assert by["assessment"]["title"] == "Due: Quiz 1" and by["assessment"]["link"] == f"/my-assessments/{a['id']}/take"
    # creator sees them too, as read-only previews without a take link
    cb = {i["source"]: i for i in _feed(client, creator)}
    assert cb["session"]["can_manage"] is True and cb["assessment"]["link"] is None
    # strangers see neither
    assert _feed(client, make.user("student")) == []
    ics = client.get(f"{C}/export.ics", headers=H(stud))
    assert ics.status_code == 200 and ics.headers["content-type"].startswith("text/calendar")
    # export window is "now + 90 days" so 2027 items may fall outside; the structure must still be valid
    assert ics.text.startswith("BEGIN:VCALENDAR") and ics.text.strip().endswith("END:VCALENDAR")
    up = client.get(f"{C}/upcoming", headers=H(stud))
    assert up.status_code == 200 and isinstance(up.json(), list)
    meta = client.get(f"{C}/meta", headers=H(creator)).json()
    assert meta["courses"][0]["lessons"][0]["title"] == "L1"
    assert client.get(f"{C}/meta", headers=H(stud)).status_code == 403


def test_calendar_ics_and_upcoming_contain_near_future_event(client, make, db):
    creator, course, lesson = _setup(make, db)
    stud = make.user("student"); make.enroll(stud, course)
    soon = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    r = client.post(f"{C}/events", json=_ev(course, title="Soon; with, chars", starts_at=soon.isoformat(), ends_at=(soon + timedelta(hours=1)).isoformat(), location="Hall A"), headers=H(creator))
    assert r.status_code == 201
    ics = client.get(f"{C}/export.ics", headers=H(stud)).text
    assert "BEGIN:VEVENT" in ics and "SUMMARY:Soon\\; with\\, chars" in ics and "LOCATION:Hall A" in ics
    assert soon.strftime("%Y%m%dT%H%M%SZ") in ics
    up = client.get(f"{C}/upcoming", params={"limit": 3}, headers=H(stud)).json()
    assert [u["title"] for u in up] == ["Soon; with, chars"]
