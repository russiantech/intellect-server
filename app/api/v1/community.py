"""Course popularity, likes, learner comments, and recommendations."""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.deps.auth import get_current_user, optional_user
from app.core.performance.cache_config import cache
from app.db.database import get_db
from app.models import Course, Enrollment, User
from app.models.association_tables import course_likes
from app.models.misc import Feedback
from app.services.recommender import recommend
from app.utils.public_cards import published_courses_query

router = APIRouter(tags=["Community"])
logger = logging.getLogger(__name__)


class CommentIn(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=1000)


def _course(db: Session, course_id: int) -> Course:
    c = published_courses_query(db).filter(Course.id == course_id).first()
    if not c:
        raise HTTPException(404, "Course not found")
    return c


def _enrolled(db: Session, user: User, course_id: int) -> bool:
    return db.query(Enrollment.id).filter(Enrollment.user_id == user.id, Enrollment.course_id == course_id).first() is not None


def _likes(db: Session, course_id: int) -> int:
    return db.query(func.count()).select_from(course_likes).filter(course_likes.c.course_id == course_id).scalar() or 0


@router.get("/community/courses/{course_id}")
async def engagement(course_id: int, user: Optional[User] = Depends(optional_user), db: Session = Depends(get_db)):
    """Public popularity numbers. Only real counts; rating is null until real feedback exists."""
    key = f"community:{course_id}:stats"
    base = cache.get(key)
    if base is None:
        _course(db, course_id)
        avg, n = db.query(func.avg(Feedback.rating), func.count(Feedback.id)).filter(Feedback.course_id == course_id).one()
        base = {
            "enrolled_count": db.query(func.count(Enrollment.id)).filter(Enrollment.course_id == course_id).scalar() or 0,
            "like_count": _likes(db, course_id),
            "avg_rating": round(float(avg), 1) if n else None, "feedback_count": int(n),
        }
        cache.set(key, base, ttl=60)
    liked = enrolled = False
    if user:
        liked = db.query(course_likes.c.user_id).filter(course_likes.c.user_id == user.id, course_likes.c.course_id == course_id).first() is not None
        enrolled = _enrolled(db, user, course_id)
    return {**base, "liked_by_me": liked, "can_engage": enrolled}


@router.post("/community/courses/{course_id}/like")
async def toggle_like(course_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _course(db, course_id)
    if not _enrolled(db, user, course_id):
        raise HTTPException(403, "Only enrolled learners can like a course")
    row = db.query(course_likes.c.user_id).filter(course_likes.c.user_id == user.id, course_likes.c.course_id == course_id).first()
    if row:
        db.execute(course_likes.delete().where(course_likes.c.user_id == user.id, course_likes.c.course_id == course_id))
        liked = False
    else:
        db.execute(course_likes.insert().values(user_id=user.id, course_id=course_id))
        liked = True
    db.commit()
    cache.invalidate(f"community:{course_id}:")
    return {"liked": liked, "like_count": _likes(db, course_id)}


@router.get("/community/courses/{course_id}/comments")
async def list_comments(
    course_id: int, page: int = Query(1, ge=1), per_page: int = Query(10, ge=1, le=50),
    user: Optional[User] = Depends(optional_user), db: Session = Depends(get_db),
):
    key = f"community:{course_id}:comments:{page}:{per_page}"
    data = cache.get(key)
    if data is None:
        _course(db, course_id)
        q = db.query(Feedback, User).join(User, User.id == Feedback.user_id).filter(
            Feedback.course_id == course_id, Feedback.comment.isnot(None), Feedback.comment != "")
        total = q.count()
        rows = q.order_by(Feedback.id.desc()).offset((page - 1) * per_page).limit(per_page).all()
        data = {"total": total, "items": [{
            "id": f.id, "rating": f.rating, "comment": f.comment, "_uid": u.id,
            "created_at": f.created_at.isoformat() if f.created_at else None,
            "author": {"name": u.name or u.username, "username": u.username, "image": u.image},
        } for f, u in rows]}
        cache.set(key, data, ttl=60)
    return {"total": data["total"], "items": [
        {**{k: v for k, v in i.items() if k != "_uid"}, "mine": bool(user and user.id == i["_uid"])} for i in data["items"]]}


@router.post("/community/courses/{course_id}/comments", status_code=201)
async def post_comment(course_id: int, payload: CommentIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Enrolled learners only. Published immediately; one review per learner (posting again edits it)."""
    _course(db, course_id)
    if not _enrolled(db, user, course_id):
        raise HTTPException(403, "Only enrolled learners can review this course")
    text = (payload.comment or "").strip() or None
    f = db.query(Feedback).filter(Feedback.user_id == user.id, Feedback.course_id == course_id).first()
    if f:
        f.rating, f.comment = payload.rating, text
    else:
        f = Feedback(user_id=user.id, course_id=course_id, rating=payload.rating, comment=text)
        db.add(f)
    db.commit()
    cache.invalidate(f"community:{course_id}:")
    return {"id": f.id, "rating": f.rating, "comment": f.comment}


@router.delete("/community/comments/{feedback_id}")
async def delete_comment(feedback_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    f = db.query(Feedback).filter(Feedback.id == feedback_id).first()
    if not f or (f.user_id != user.id and not user.is_admin()):
        raise HTTPException(404, "Comment not found")
    course_id = f.course_id
    db.delete(f)
    db.commit()
    cache.invalidate(f"community:{course_id}:")
    return {"message": "Deleted"}


@router.get("/recommendations/courses")
async def recommended(
    limit: int = Query(8, ge=1, le=24), similar_to: Optional[int] = Query(None),
    user: Optional[User] = Depends(optional_user), db: Session = Depends(get_db),
):
    key = f"recs:{user.id if user else 'anon'}:{similar_to or 0}:{limit}"
    hit = cache.get(key)
    if hit is None:
        hit = recommend(db, user.id if user else None, limit=limit, similar_to=similar_to)
        cache.set(key, hit, ttl=300)
    return hit
