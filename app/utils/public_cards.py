"""Privacy-safe serialisers + queries for public (unauthenticated) listings."""
from typing import Dict, Iterable, List

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.enums import CourseStatus
from app.models.courses import Course
from app.models.misc import Feedback
from app.utils.helpers import _absolute_url


def published_courses_query(db: Session):
    """Only courses a visitor may see: published, active, not deleted."""
    return db.query(Course).filter(
        Course.status == CourseStatus.published,
        Course.is_active == True,   # noqa: E712
        Course.is_deleted == False,  # noqa: E712
    )


def course_cards(db: Session, courses: Iterable[Course]) -> List[dict]:
    """Compact cards. Ratings come only from real feedback rows (never invented)."""
    courses = list(courses)
    stats: Dict[int, tuple] = {}
    ids = [c.id for c in courses]
    if ids:
        for cid, avg, n in (
            db.query(Feedback.course_id, func.avg(Feedback.rating), func.count(Feedback.id))
            .filter(Feedback.course_id.in_(ids))
            .group_by(Feedback.course_id)
            .all()
        ):
            stats[cid] = (round(float(avg), 1), int(n))
    out = []
    for c in courses:
        avg, n = stats.get(c.id, (None, 0))
        out.append({
            "id": c.id, "title": c.title, "slug": c.slug,
            "short_description": c.short_description,
            "thumbnail": _absolute_url(c.thumbnail),
            "fee": c.fee, "payment_type": c.payment_type,
            "level": c.level, "lang": c.lang, "duration_weeks": c.duration_weeks,
            "featured": c.featured,
            "avg_rating": avg, "rating_count": n,
        })
    return out
