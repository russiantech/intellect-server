"""
app/api/seo.py — crawler-facing endpoints: /sitemap.xml and /robots.txt

* Only *public, published* content is listed (no drafts, soft-deleted rows or
  private/admin routes), and nothing is invented: <lastmod> comes from the
  row's real ``updated_at`` value.
* URLs are built from ``hosting_config.frontend_url`` because the sitemap must
  describe the public site, not the API host. Serve these two files from the
  frontend origin by proxying them (see client/vercel.json rewrites).
* Result is cached in-process for 1 hour; sitemaps are fetched rarely.
"""

import time
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from app.core.config import get_app_config
from app.db.database import get_db
from app.enums import CourseStatus
from app.models.courses import Category, Course, LearningPath
from app.models.users import Role, User

seo_router = APIRouter(tags=["SEO"], include_in_schema=False)

_TTL = 3600
_PUBLIC_INSTRUCTOR_ROLES = {"tutor", "creator", "instructor"}
_cache: dict = {"at": 0.0, "xml": ""}

# Static, indexable pages. Auth/dashboard routes are intentionally absent.
_STATIC_PAGES: List[Tuple[str, str, str]] = [
    ("/", "daily", "1.0"),
    ("/explore", "daily", "0.9"),
    ("/paths", "weekly", "0.8"),
    ("/instructors", "weekly", "0.7"),
    ("/agencies", "weekly", "0.6"),
    ("/about", "monthly", "0.5"),
    ("/terms", "yearly", "0.3"),
    ("/privacy", "yearly", "0.3"),
]


def _base() -> str:
    return get_app_config().hosting_config.frontend_url.rstrip("/")


def _entry(loc: str, lastmod=None, freq: Optional[str] = None, prio: Optional[str] = None) -> str:
    parts = [f"<loc>{escape(loc)}</loc>"]
    if lastmod:
        parts.append(f"<lastmod>{lastmod.date().isoformat()}</lastmod>")
    if freq:
        parts.append(f"<changefreq>{freq}</changefreq>")
    if prio:
        parts.append(f"<priority>{prio}</priority>")
    return "<url>" + "".join(parts) + "</url>"


def _build(db: Session) -> str:
    base = _base()
    out = [_entry(base + p, None, f, pr) for p, f, pr in _STATIC_PAGES]

    for slug, upd in (
        db.query(Course.slug, Course.updated_at)
        .filter(
            Course.status == CourseStatus.published,
            Course.is_active == True,  # noqa: E712
            Course.is_deleted == False,  # noqa: E712
            Course.slug.isnot(None),
        )
        .all()
    ):
        out.append(_entry(f"{base}/courses/{slug}", upd, "weekly", "0.9"))

    for slug, upd in (
        db.query(LearningPath.slug, LearningPath.updated_at)
        .filter(
            LearningPath.is_active == True,  # noqa: E712
            LearningPath.is_deleted == False,  # noqa: E712
            LearningPath.slug.isnot(None),
        )
        .all()
    ):
        out.append(_entry(f"{base}/paths/{slug}", upd, "weekly", "0.8"))

    for username, upd in (
        db.query(User.username, User.updated_at)
        .join(User.roles)
        .filter(User.is_active == True, Role.name.in_(_PUBLIC_INSTRUCTOR_ROLES))  # noqa: E712
        .group_by(User.id)
        .all()
    ):
        out.append(_entry(f"{base}/instructors/{username}", upd, "weekly", "0.6"))

    from app.models.misc import Partnership, PartnershipStatus
    for slug, upd in (
        db.query(Partnership.slug, Partnership.updated_at)
        .filter(Partnership.is_public == True, Partnership.status == PartnershipStatus.active,  # noqa: E712
                Partnership.slug.isnot(None))
        .all()
    ):
        out.append(_entry(f"{base}/agencies/{slug}", upd, "weekly", "0.6"))

    # Category landing pages are query-driven on the SPA (/explore?category=slug)
    for slug, upd in (
        db.query(Category.slug, Category.updated_at)
        .filter(Category.is_active == True, Category.is_deleted == False, Category.slug.isnot(None))  # noqa: E712
        .all()
    ):
        out.append(_entry(f"{base}/explore?category={slug}", upd, "weekly", "0.6"))

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(out)
        + "\n</urlset>\n"
    )


@seo_router.get("/sitemap.xml")
def sitemap(db: Session = Depends(get_db)):
    if time.time() - _cache["at"] > _TTL or not _cache["xml"]:
        _cache["xml"] = _build(db)
        _cache["at"] = time.time()
    return Response(
        _cache["xml"],
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@seo_router.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin",
        "Disallow: /creator",
        "Disallow: /tutor",
        "Disallow: /partner",
        "Disallow: /learn/",
        "Disallow: /auth/",
        "Disallow: /my-",
        "Disallow: /profile/edit",
        "",
        f"Sitemap: {_base()}/sitemap.xml",
        "",
    ])
    return PlainTextResponse(body, headers={"Cache-Control": "public, max-age=3600"})
