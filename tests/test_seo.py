import json
import re

from app.enums import CourseStatus
from app.models.misc import Feedback
from tests.conftest import H


def _ld(html):
    return [json.loads(x) for x in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


def _mount_seo(client):
    from app.api import seo, seo_render
    client.app.include_router(seo.seo_router)
    client.app.include_router(seo_render.router)
    seo._cache.update({"at": 0.0, "xml": ""})
    seo_render._cache.clear()


def test_course_prerender_has_meta_and_jsonld(client, make, db):
    _mount_seo(client)
    c = make.user("creator", username="ada", name="Ada L")
    course = make.course(c, slug="py-101", title="Python 101", short_description="Learn <b>Python</b> fast", fee=5000)
    r = client.get("/seo/render/courses/py-101")
    assert r.status_code == 200
    html = r.text
    assert "<title>Python 101 | Intellect</title>" in html
    assert 'rel="canonical"' in html and "/courses/py-101" in html
    assert "<b>" not in html.split("</head>")[0]                      # html stripped from meta
    course_ld = _ld(html)[0]
    assert course_ld["@type"] == "Course" and course_ld["offers"]["price"] == "5000"
    assert "aggregateRating" not in course_ld                        # no reviews -> no rating

    db.add(Feedback(rating=4, user_id=c.id, course_id=course.id))
    db.add(Feedback(rating=5, user_id=c.id + 0, course_id=course.id))
    db.commit()
    from app.api import seo_render
    seo_render._cache.clear()
    rating = _ld(client.get("/seo/render/courses/py-101").text)[0]["aggregateRating"]
    assert rating["ratingValue"] == "4.5" and rating["ratingCount"] == 2


def test_unpublished_and_unknown_are_404(client, make):
    _mount_seo(client)
    make.course(None, slug="draft", status=CourseStatus.draft)
    assert client.get("/seo/render/courses/draft").status_code == 404
    assert client.get("/seo/render/courses/nope").status_code == 404


def test_script_breakout_is_escaped(client, make):
    _mount_seo(client)
    make.course(None, slug="xss", title="</script><script>alert(1)</script>")
    html = client.get("/seo/render/courses/xss").text
    assert "<script>alert(1)" not in html


def test_sitemap_and_robots(client, make):
    _mount_seo(client)
    make.course(None, slug="live-one")
    make.course(None, slug="hidden", status=CourseStatus.draft)
    x = client.get("/sitemap.xml").text
    assert "/courses/live-one" in x and "/courses/hidden" not in x
    robots = client.get("/robots.txt").text
    assert "Disallow: /admin" in robots and "Sitemap:" in robots
