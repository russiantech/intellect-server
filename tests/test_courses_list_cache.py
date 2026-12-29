from app.enums import CourseStatus
from tests.conftest import H

L = "/api/v1/courses/"


def test_listing_is_shared_but_enrollment_is_per_user(client, make):
    creator = make.user("creator"); c1 = make.course(creator, title="Alpha")
    a, b = make.user("student"), make.user("student")
    make.enroll(a, c1)
    anon = client.get(L).json()["items"][0]
    assert anon["is_enrolled"] is False
    assert client.get(L, headers=H(a)).json()["items"][0]["is_enrolled"] is True     # served from cache, overlaid
    assert client.get(L, headers=H(b)).json()["items"][0]["is_enrolled"] is False
    assert client.get(L).json()["items"][0]["is_enrolled"] is False                  # no leakage back to anonymous


def test_drafts_are_not_exposed_or_cached_for_the_public(client, make):
    creator = make.user("creator"); other = make.user("student")
    make.course(creator, title="Live one"); draft = make.course(creator, title="Secret draft", status=CourseStatus.draft)
    titles = lambda r: [i["title"] for i in r.json()["items"]]
    assert titles(client.get(L, params={"status": "draft"})) == ["Live one"]
    assert titles(client.get(L, params={"status": "draft"}, headers=H(other))) == ["Live one"]
    assert titles(client.get(L, params={"status": "draft", "creator_id": creator.id}, headers=H(creator))) == ["Secret draft"]
    assert "Secret draft" not in titles(client.get(L))
