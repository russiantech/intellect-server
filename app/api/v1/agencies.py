"""
Public agency / organisation profiles (read-only, unauthenticated).

Only partnerships an admin has explicitly marked ``is_public`` *and* whose status is
``active`` are exposed. Contact email/phone, pricing, contract dates, student counts
and student lists are never returned.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.performance.cache_config import cache
from app.db.database import get_db
from app.enums import CourseStatus
from app.models.misc import Partnership, PartnershipStatus
from app.utils.helpers import _absolute_url
from app.utils.public_cards import course_cards

router = APIRouter(prefix="/agencies", tags=["Agencies (public)"])
_TTL = 600


def _public_query(db: Session):
    return db.query(Partnership).filter(
        Partnership.is_public == True,  # noqa: E712
        Partnership.status == PartnershipStatus.active,
        Partnership.slug.isnot(None),
    )


def _card(p: Partnership) -> dict:
    live_courses = [c for c in p.courses if c.status == CourseStatus.published and c.is_active and not c.is_deleted]
    return {
        "name": p.org_name, "slug": p.slug,
        "logo": _absolute_url(p.org_logo, "partners"),
        "about": (p.about or "")[:240] or None,
        "website": p.website,
        "courses_count": len(live_courses),
    }


@router.get("")
async def list_agencies(
    page: int = Query(1, ge=1), per_page: int = Query(24, ge=1, le=60),
    search: Optional[str] = None, db: Session = Depends(get_db),
):
    key = cache.make_key("agencies:list", page, per_page, search)
    hit = cache.get(key)
    if hit is not None:
        return hit
    q = _public_query(db)
    if search:
        q = q.filter(Partnership.org_name.ilike(f"%{search}%"))
    total = q.count()
    rows = q.order_by(Partnership.org_name.asc()).offset((page - 1) * per_page).limit(per_page).all()
    result = {"items": [_card(p) for p in rows], "total": total, "page": page,
              "per_page": per_page, "pages": (total + per_page - 1) // per_page}
    cache.set(key, result, ttl=_TTL)
    return result


@router.get("/{slug}")
async def get_agency(slug: str, db: Session = Depends(get_db)):
    key = f"agencies:detail:{slug.lower()}"
    hit = cache.get(key)
    if hit is not None:
        return hit
    p = _public_query(db).filter(Partnership.slug == slug).first()
    if not p:
        raise HTTPException(status_code=404, detail="Agency not found")
    live = [c for c in p.courses if c.status == CourseStatus.published and c.is_active and not c.is_deleted]
    result = {
        **_card(p),
        "about": p.about,
        "courses": course_cards(db, live),
        "paths": [
            {"id": pa.id, "title": pa.title, "slug": pa.slug}
            for pa in p.paths if getattr(pa, "is_active", True) and not getattr(pa, "is_deleted", False)
        ],
        "since": p.created_at,
    }
    cache.set(key, result, ttl=_TTL)
    return result
