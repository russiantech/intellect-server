"""
Crawler prerender — /seo/render/{kind}/{key}

The React app is a client-rendered SPA, so crawlers and link-preview bots that do not
execute JavaScript see only the empty shell. The frontend host (see client/vercel.json)
rewrites *bot* user-agents for public content URLs to these endpoints, which return a
small, fully rendered HTML page with the same title/description/content a visitor sees:
meta + Open Graph + Twitter tags, canonical URL, JSON-LD, and readable body copy.

Rules (from the SEO brief):
  * Only published, active, non-deleted, public content is rendered; anything else -> 404.
  * Nothing is invented: ratings appear only when real feedback rows exist, instructor
    data is the public profile subset, prices are the stored price.
  * Responses are cached in-process for 15 minutes and sent with public cache headers.
"""
import json
import time
from html import escape
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_app_config
from app.db.database import get_db
from app.models.courses import Course, LearningPath
from app.models.misc import Feedback, Partnership, PartnershipStatus
from app.models.users import Role, User
from app.utils.helpers import _absolute_url
from app.utils.public_cards import published_courses_query

router = APIRouter(prefix="/seo/render", tags=["SEO"], include_in_schema=False)

SITE = "Intellect"
_TTL = 900
_PUBLIC_ROLES = {"tutor", "creator", "instructor"}
_cache: dict = {}


def _base() -> str:
    return get_app_config().hosting_config.frontend_url.rstrip("/")


def _strip(s: Optional[str], limit: int = 300) -> str:
    import re
    t = re.sub(r"<[^>]+>", " ", s or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= limit else t[: limit - 1].rsplit(" ", 1)[0] + "…"


def _ld(obj) -> str:
    # Escape every "<" (valid JSON \u003c) so user content can never open/close tags
    # or start an HTML comment inside the script element.
    return json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")


def _page(*, title: str, desc: str, path: str, image: Optional[str], og_type: str,
          schema: list, body: str, noindex: bool = False) -> str:
    url = _base() + path
    full_title = f"{title} | {SITE}"
    robots = "noindex, nofollow" if noindex else "index, follow, max-image-preview:large"
    img = f'<meta property="og:image" content="{escape(image)}"><meta name="twitter:image" content="{escape(image)}">' if image else ""
    ld = "".join(f'<script type="application/ld+json">{_ld(s)}</script>' for s in schema)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(full_title)}</title>
<meta name="description" content="{escape(desc)}">
<meta name="robots" content="{robots}">
<link rel="canonical" href="{escape(url)}">
<meta property="og:site_name" content="{SITE}"><meta property="og:type" content="{og_type}">
<meta property="og:title" content="{escape(full_title)}"><meta property="og:description" content="{escape(desc)}">
<meta property="og:url" content="{escape(url)}">{img}
<meta name="twitter:card" content="summary_large_image"><meta name="twitter:title" content="{escape(full_title)}">
<meta name="twitter:description" content="{escape(desc)}">
{ld}
</head><body><main>{body}<p><a href="{escape(url)}">Open on {SITE}</a></p></main></body></html>"""


def _crumbs(items):
    base = _base()
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": n, "item": base + p} for i, (n, p) in enumerate(items)]}


def _serve(key: str, build):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _TTL:
        html = hit[1]
    else:
        html = build()
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time(), html)
    return HTMLResponse(html, headers={"Cache-Control": "public, max-age=900"})


@router.get("/courses/{slug}")
def render_course(slug: str, db: Session = Depends(get_db)):
    def build():
        c = (published_courses_query(db).filter(Course.slug == slug)
             .options(joinedload(Course.creator), joinedload(Course.lessons), joinedload(Course.categories))
             .first())
        if not c:
            raise HTTPException(404, "Course not found")
        avg, n = db.query(func.avg(Feedback.rating), func.count(Feedback.id)).filter(Feedback.course_id == c.id).one()
        desc = _strip(c.short_description or c.description, 160) or f"Learn {c.title} on {SITE}."
        url = f"{_base()}/courses/{c.slug}"
        image = _absolute_url(c.thumbnail)
        schema = {
            "@context": "https://schema.org", "@type": "Course", "name": c.title, "url": url,
            "description": _strip(c.description or c.short_description, 500) or desc,
            "provider": {"@type": "Organization", "name": SITE, "sameAs": _base()},
        }
        if image:
            schema["image"] = image
        if c.creator and c.creator.name:
            schema["author"] = {"@type": "Person", "name": c.creator.name,
                                "url": f"{_base()}/instructors/{c.creator.username}"}
        if c.duration_weeks:
            schema["timeRequired"] = f"P{c.duration_weeks}W"
        if c.lang:
            schema["inLanguage"] = c.lang
        if c.level:
            schema["educationalLevel"] = str(getattr(c.level, "value", c.level))
        if c.categories:
            schema["about"] = [{"@type": "Thing", "name": k.title} for k in c.categories]
        if n and avg is not None:                       # real reviews only
            schema["aggregateRating"] = {"@type": "AggregateRating", "ratingValue": f"{float(avg):.1f}",
                                         "ratingCount": int(n), "bestRating": "5", "worstRating": "1"}
        free = (str(getattr(c.payment_type, "value", c.payment_type)) == "free") or not c.fee
        schema["offers"] = {"@type": "Offer", "price": "0" if free else str(c.fee), "priceCurrency": "NGN",
                            "availability": "https://schema.org/InStock", "url": url}
        lessons = "".join(f"<li>{escape(l.title)}</li>" for l in (c.lessons or [])[:40])
        body = (f"<h1>{escape(c.title)}</h1><p>{escape(desc)}</p>"
                + (f"<p>By {escape(c.creator.name)}</p>" if c.creator and c.creator.name else "")
                + (f"<h2>Curriculum</h2><ol>{lessons}</ol>" if lessons else ""))
        return _page(title=c.title, desc=desc, path=f"/courses/{c.slug}", image=image, og_type="website",
                     schema=[schema, _crumbs([("Home", "/"), ("Courses", "/explore"), (c.title, f"/courses/{c.slug}")])],
                     body=body)
    return _serve(f"course:{slug}", build)


@router.get("/paths/{slug}")
def render_path(slug: str, db: Session = Depends(get_db)):
    def build():
        p = (db.query(LearningPath).filter(LearningPath.slug == slug, LearningPath.is_active == True,  # noqa: E712
                                           LearningPath.is_deleted == False)  # noqa: E712
             .options(joinedload(LearningPath.courses)).first())
        if not p:
            raise HTTPException(404, "Learning path not found")
        desc = _strip(p.description, 160) or f"Follow the {p.title} learning path on {SITE}."
        url = f"{_base()}/paths/{p.slug}"
        courses = [c for c in p.courses if c.is_active and not c.is_deleted]
        schema = {"@context": "https://schema.org", "@type": "ItemList", "name": p.title, "url": url,
                  "itemListElement": [{"@type": "ListItem", "position": i + 1, "url": f"{_base()}/courses/{c.slug}",
                                       "name": c.title} for i, c in enumerate(courses)]}
        body = (f"<h1>{escape(p.title)}</h1><p>{escape(desc)}</p><ol>"
                + "".join(f"<li>{escape(c.title)}</li>" for c in courses) + "</ol>")
        return _page(title=p.title, desc=desc, path=f"/paths/{p.slug}", image=_absolute_url(p.thumbnail),
                     og_type="website", schema=[schema, _crumbs([("Home", "/"), ("Paths", "/paths"), (p.title, f"/paths/{p.slug}")])],
                     body=body)
    return _serve(f"path:{slug}", build)


@router.get("/instructors/{username}")
def render_instructor(username: str, db: Session = Depends(get_db)):
    def build():
        u = db.query(User).filter(User.username == username, User.is_active == True).first()  # noqa: E712
        if not u or not ({r.name for r in u.roles} & _PUBLIC_ROLES):
            raise HTTPException(404, "Profile not found")
        name = u.name or u.username
        desc = _strip(u.creator_bio or u.about, 160) or f"{name}{', ' + u.title if u.title else ''} — instructor on {SITE}."
        url = f"{_base()}/instructors/{u.username}"
        person = {"@context": "https://schema.org", "@type": "Person", "name": name, "url": url}
        if u.title:
            person["jobTitle"] = u.title
        img = _absolute_url(u.image, "avatars")
        if img:
            person["image"] = img
        body = f"<h1>{escape(name)}</h1>" + (f"<h2>{escape(u.title)}</h2>" if u.title else "") + f"<p>{escape(desc)}</p>"
        return _page(title=name, desc=desc, path=f"/instructors/{u.username}", image=img, og_type="profile",
                     schema=[person, _crumbs([("Home", "/"), ("Instructors", "/instructors"), (name, f"/instructors/{u.username}")])],
                     body=body)
    return _serve(f"instr:{username.lower()}", build)


@router.get("/agencies/{slug}")
def render_agency(slug: str, db: Session = Depends(get_db)):
    def build():
        p = db.query(Partnership).filter(Partnership.slug == slug, Partnership.is_public == True,  # noqa: E712
                                         Partnership.status == PartnershipStatus.active).first()
        if not p:
            raise HTTPException(404, "Agency not found")
        desc = _strip(p.about, 160) or f"{p.org_name} on {SITE}."
        url = f"{_base()}/agencies/{p.slug}"
        org = {"@context": "https://schema.org", "@type": "EducationalOrganization", "name": p.org_name, "url": url}
        logo = _absolute_url(p.org_logo, "partners")
        if logo:
            org["logo"] = logo
        if p.website:
            org["sameAs"] = [p.website]
        return _page(title=p.org_name, desc=desc, path=f"/agencies/{p.slug}", image=logo, og_type="website",
                     schema=[org, _crumbs([("Home", "/"), ("Agencies", "/agencies"), (p.org_name, f"/agencies/{p.slug}")])],
                     body=f"<h1>{escape(p.org_name)}</h1><p>{escape(desc)}</p>")
    return _serve(f"agency:{slug}", build)
