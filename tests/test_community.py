from app.models import Category
from tests.conftest import H

C = "/api/v1/community"
R = "/api/v1/recommendations/courses"


def test_only_enrolled_learners_can_like_and_review(client, make):
    creator = make.user("creator")
    course = make.course(creator)
    st, out = make.user("student"), make.user("student")
    make.enroll(st, course)
    assert client.post(f"{C}/courses/{course.id}/like", headers=H(out)).status_code == 403
    assert client.post(f"{C}/courses/{course.id}/comments", json={"rating": 5, "comment": "hi"}, headers=H(out)).status_code == 403
    assert client.post(f"{C}/courses/{course.id}/like", headers=H(st)).json() == {"liked": True, "like_count": 1}
    assert client.post(f"{C}/courses/{course.id}/like", headers=H(st)).json() == {"liked": False, "like_count": 0}


def test_reviews_publish_immediately_edit_in_place_and_admin_can_delete(client, make):
    course = make.course(make.user("creator"))
    st = make.user("student"); make.enroll(st, course)
    r = client.post(f"{C}/courses/{course.id}/comments", json={"rating": 4, "comment": "  Clear and practical  "}, headers=H(st))
    assert r.status_code == 201
    client.post(f"{C}/courses/{course.id}/comments", json={"rating": 5, "comment": "Even better on week 2"}, headers=H(st))
    pub = client.get(f"{C}/courses/{course.id}/comments").json()          # anonymous can read
    assert pub["total"] == 1 and pub["items"][0]["comment"] == "Even better on week 2"
    assert "email" not in str(pub)
    eng = client.get(f"{C}/courses/{course.id}").json()
    assert eng["avg_rating"] == 5.0 and eng["feedback_count"] == 1 and eng["enrolled_count"] == 1 and eng["like_count"] == 0
    cid = pub["items"][0]["id"]
    other = make.user("student")
    assert client.delete(f"{C}/comments/{cid}", headers=H(other)).status_code == 404
    admin = make.user("admin")
    assert client.delete(f"{C}/comments/{cid}", headers=H(admin)).status_code == 200
    eng = client.get(f"{C}/courses/{course.id}").json()
    assert eng["avg_rating"] is None and eng["feedback_count"] == 0     # deleted reviews stop counting


def test_rating_validation_and_unpublished_course_hidden(client, make):
    from app.enums import CourseStatus
    st = make.user("student")
    draft = make.course(make.user("creator"), status=CourseStatus.draft)
    assert client.get(f"{C}/courses/{draft.id}").status_code == 404
    course = make.course(make.user("creator")); make.enroll(st, course)
    assert client.post(f"{C}/courses/{course.id}/comments", json={"rating": 9}, headers=H(st)).status_code == 422


def test_recommendations_prefer_related_courses_and_exclude_taken(client, make, db):
    creator = make.user("creator")
    py, web = Category(title="Python", slug="python"), Category(title="Design", slug="design")
    db.add_all([py, web]); db.commit()
    taken = make.course(creator, title="Python Basics"); taken.categories = [py]
    related = make.course(creator, title="Advanced Python"); related.categories = [py]
    popular_other = make.course(creator, title="Logo Design"); popular_other.categories = [web]
    db.commit()
    me = make.user("student"); make.enroll(me, taken)
    for _ in range(3):
        u = make.user("student"); make.enroll(u, popular_other)
    recs = client.get(R, headers=H(me)).json()
    titles = [c["title"] for c in recs]
    assert "Python Basics" not in titles
    assert titles[0] == "Advanced Python" and recs[0]["reason"].startswith("Similar to")
    assert set(titles) == {"Advanced Python", "Logo Design"}


def test_recommendations_for_anonymous_are_popularity_based_and_similar_to_works(client, make, db):
    creator = make.user("creator")
    a, b = make.course(creator, title="Alpha"), make.course(creator, title="Beta")
    for _ in range(2):
        make.enroll(make.user("student"), b)
    anon = client.get(R).json()
    assert anon[0]["title"] == "Beta" and anon[0]["enrolled_count"] == 2
    sim = client.get(R, params={"similar_to": a.id}).json()
    assert [c["title"] for c in sim] == ["Beta"]
