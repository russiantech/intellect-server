# v2
import functools
import logging
from typing import Optional
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload, subqueryload
from sqlalchemy import func, or_

from app.db.database import get_db
from app.models import Course, Enrollment, Payment, User, TeamRequest, LearningPath
from app.models.payments import PaymentStatus, PathEnrollment
from app.models.misc import TeamRequestStatus
from app.schemas import TeamRequestCreate, SuccessResponse
from app.api.deps.auth import get_current_verified_user, require_creator_or_admin
from app.core.performance.cache_config import cache

router = APIRouter(prefix="/creator", tags=["Creator"])
logger = logging.getLogger(__name__)


@router.post("/request-creator")
async def request_creator_role(
    payload: TeamRequestCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    if payload.requested_role not in ("creator", "tutor"):
        raise HTTPException(status_code=400, detail="Unsupported role requested")
    if user.has_role(payload.requested_role):
        raise HTTPException(status_code=400, detail=f"You already have the {payload.requested_role} role")
    existing = db.query(TeamRequest).filter(
        TeamRequest.user_id == user.id,
        TeamRequest.requested_role == payload.requested_role,
        TeamRequest.status == TeamRequestStatus.pending,
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="You already have a pending request for this role")

    req = TeamRequest(
        user_id=user.id,
        requested_role=payload.requested_role,
        motivation=payload.motivation,
        portfolio_url=payload.portfolio_url,
    )
    db.add(req)
    db.commit()
    return SuccessResponse(message="Request submitted. You'll be notified once reviewed.")


@router.get("/my-requests")
async def my_team_requests(
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    requests = db.query(TeamRequest).filter(TeamRequest.user_id == user.id).all()
    return [
        {
            "id": r.id, "requested_role": r.requested_role,
            "status": r.status, "motivation": r.motivation,
            "portfolio_url": r.portfolio_url,
            "rejection_reason": r.rejection_reason,
            "created_at": r.created_at, "reviewed_at": r.reviewed_at,
        }
        for r in requests
    ]


def user_cached(name: str, ttl: int = 30):
    """Short per-user response cache for dashboard reads (each is several DB round-trips).
    Keyed by user id + query params, so one creator never sees another's data."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            u = kw.get("user")
            if u is None:
                return await fn(*a, **kw)
            params = {k: v for k, v in kw.items() if k not in ("user", "db")}
            key = cache.make_key(f"creator:{name}:{u.id}", **params)
            hit = cache.get(key)
            if hit is not None:
                return hit
            res = await fn(*a, **kw)
            cache.set(key, res, ttl)
            return res
        return wrapper
    return deco


@router.get("/my-courses")
@user_cached("courses")
async def creator_courses(
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
):
    q = db.query(Course).options(
        subqueryload(Course.enrollments),
        subqueryload(Course.feedbacks),
    ).filter(Course.creator_id == user.id, Course.is_active == True)

    total = q.count()
    courses = q.order_by(Course.created_at.desc()).offset((page - 1) * per_page).limit(per_page).all()

    return {
        "items": [
            {
                "id": c.id, "title": c.title, "slug": c.slug,
                "thumbnail": c.thumbnail, "status": c.status,
                "fee": c.fee, "level": c.level,
                "enrollments": len(c.enrollments),
                "avg_rating": round(
                    sum(f.rating for f in c.feedbacks) / len(c.feedbacks), 1
                ) if c.feedbacks else None,
                "creator_pct": c.creator_pct, "platform_pct": c.platform_pct,
                "created_at": c.created_at,
            }
            for c in courses
        ],
        "total": total, "page": page, "per_page": per_page,
        "pages": (total + per_page - 1) // per_page,
    }


@router.get("/analytics")
@user_cached("analytics")
async def creator_analytics(
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    # Get creator course IDs efficiently
    my_course_ids = [
        row[0] for row in
        db.query(Course.id).filter(Course.creator_id == user.id).all()
    ]

    total_enrollments = 0
    total_earnings = 0.0
    month_earnings = 0.0

    # Paths the creator owns earn through the same Payment.creator_amount ledger as courses.
    my_path_ids = [row[0] for row in db.query(LearningPath.id).filter(LearningPath.owner_id == user.id).all()]
    if my_path_ids:
        total_enrollments += db.query(PathEnrollment).filter(PathEnrollment.path_id.in_(my_path_ids)).count()
        total_earnings += db.query(func.sum(Payment.creator_amount)).filter(
            Payment.path_id.in_(my_path_ids), Payment.tx_status == PaymentStatus.successful,
        ).scalar() or 0.0
        month_earnings += db.query(func.sum(Payment.creator_amount)).filter(
            Payment.path_id.in_(my_path_ids), Payment.tx_status == PaymentStatus.successful,
            Payment.created_at >= month_start,
        ).scalar() or 0.0

    if my_course_ids:
        total_enrollments = db.query(Enrollment).filter(
            Enrollment.course_id.in_(my_course_ids),
        ).count()

        total_earnings = db.query(func.sum(Payment.creator_amount)).filter(
            Payment.course_id.in_(my_course_ids),
            Payment.tx_status == PaymentStatus.successful,
        ).scalar() or 0.0

        month_earnings = db.query(func.sum(Payment.creator_amount)).filter(
            Payment.course_id.in_(my_course_ids),
            Payment.tx_status == PaymentStatus.successful,
            Payment.created_at >= month_start,
        ).scalar() or 0.0

        # Top courses: subqueries to avoid cross-join inflation
        enroll_sub = (
            db.query(Enrollment.course_id, func.count(Enrollment.id).label("cnt"))
            .filter(Enrollment.course_id.in_(my_course_ids[:5]))
            .group_by(Enrollment.course_id)
            .subquery()
        )
        payment_sub = (
            db.query(Payment.course_id, func.coalesce(func.sum(Payment.creator_amount), 0.0).label("amt"))
            .filter(
                Payment.course_id.in_(my_course_ids[:5]),
                Payment.tx_status == PaymentStatus.successful,
            )
            .group_by(Payment.course_id)
            .subquery()
        )

        top_courses_data = (
            db.query(
                Course,
                func.coalesce(enroll_sub.c.cnt, 0).label("enroll_count"),
                func.coalesce(payment_sub.c.amt, 0.0).label("total_earnings"),
            )
            .outerjoin(enroll_sub, enroll_sub.c.course_id == Course.id)
            .outerjoin(payment_sub, payment_sub.c.course_id == Course.id)
            .filter(Course.id.in_(my_course_ids[:5]))
            .all()
        )

        top_courses = [
            {
                "id": c.id, "title": c.title, "slug": c.slug,
                "enrollments": enroll_count,
                "earnings": earnings,
                "status": c.status,
            }
            for c, enroll_count, earnings in top_courses_data
        ]
    else:
        top_courses = []

    # Weekly enrollment trend: single bulk query instead of 7 individual queries
    trend = []
    if my_course_ids:
        start_date = (now - timedelta(days=6)).date()
        date_counts = dict(
            db.query(
                func.date(Enrollment.created_at),
                func.count(Enrollment.id)
            )
            .filter(
                Enrollment.course_id.in_(my_course_ids),
                func.date(Enrollment.created_at) >= start_date,
            )
            .group_by(func.date(Enrollment.created_at))
            .all()
        )

        for i in range(6, -1, -1):
            day = now - timedelta(days=i)
            trend.append({
                "date": day.strftime("%Y-%m-%d"),
                "enrollments": date_counts.get(day.date(), 0),
            })
    else:
        for i in range(6, -1, -1):
            day = now - timedelta(days=i)
            trend.append({"date": day.strftime("%Y-%m-%d"), "enrollments": 0})

    return {
        "total_courses": len(my_course_ids),
        "total_enrollments": total_enrollments,
        "total_earnings": round(total_earnings, 2),
        "pending_earnings": 0.0,
        "this_month_earnings": round(month_earnings, 2),
        "top_courses": top_courses,
        "enrollment_trend": trend,
    }


@router.get("/students")
async def creator_students(
    course_id: Optional[int] = None,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    my_course_ids = [c.id for c in db.query(Course).filter(Course.creator_id == user.id).all()]

    q = db.query(Enrollment).filter(Enrollment.course_id.in_(my_course_ids))
    if course_id and course_id in my_course_ids:
        q = q.filter(Enrollment.course_id == course_id)

    enrollments = q.options(
        joinedload(Enrollment.user), joinedload(Enrollment.course),
    ).all()

    return [
        {
            "enrollment_id": e.id,
            "student": {
                "id": e.user.id, "name": e.user.name,
                "username": e.user.username, "email": e.user.email,
                "image": e.user.image,
            } if e.user else None,
            "course": {"id": e.course.id, "title": e.course.title} if e.course else None,
            "progress_pct": e.progress_pct, "status": e.status,
            "enrolled_at": e.created_at,
        }
        for e in enrollments
    ]


@router.get("/enrollments/courses")
async def creator_course_enrollments(
    course_id: Optional[int] = None,
    status: Optional[str] = None,
    learning_mode: Optional[str] = Query(None, pattern="^(self_paced|instructor_led)$"),
    source: Optional[str] = Query(None, pattern="^(free|paid|admin|path)$"),
    search: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    """Enrolments on the caller's own courses, with how each learner enrolled and whether they are instructor-led."""
    from app.services.enrollment_tracker import list_course_enrollments
    return list_course_enrollments(db, creator_id=user.id, course_id=course_id, status=status, learning_mode=learning_mode,
                                   source=source, search=search, page=page, per_page=per_page)


@router.get("/enrollments/paths")
async def creator_path_enrollments(
    path_id: Optional[int] = None,
    status: Optional[str] = None,
    learning_mode: Optional[str] = Query(None, pattern="^(self_paced|instructor_led)$"),
    source: Optional[str] = Query(None, pattern="^(free|paid|admin|path)$"),
    search: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    """Enrolments on the caller's own learning paths."""
    from app.services.enrollment_tracker import list_path_enrollments
    return list_path_enrollments(db, creator_id=user.id, path_id=path_id, status=status, learning_mode=learning_mode,
                                 source=source, search=search, page=page, per_page=per_page)


@router.get("/enrollments/options")
async def creator_enrollment_filters(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    """Course and path pickers for the filters (id + title only)."""
    from app.models import LearningPath
    return {
        "courses": [{"id": i, "title": t} for i, t in db.query(Course.id, Course.title).filter(Course.creator_id == user.id).order_by(Course.title).limit(500)],
        "paths": [{"id": i, "title": t} for i, t in db.query(LearningPath.id, LearningPath.title).filter(LearningPath.owner_id == user.id).order_by(LearningPath.title).limit(500)],
    }


@router.get("/earnings")
@user_cached("earnings")
async def creator_earnings(
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    purchase_type: Optional[str] = Query(None, description="enrolment_self_paced | enrolment_instructor_led | instructor_led_upgrade | unrecorded"),
    course_id: Optional[int] = None,
    path_id: Optional[int] = None,
    search: Optional[str] = Query(None, max_length=100),
):
    my_course_ids = [c.id for c in db.query(Course).filter(Course.creator_id == user.id).all()]
    my_path_ids = [row[0] for row in db.query(LearningPath.id).filter(LearningPath.owner_id == user.id).all()]
    if not my_course_ids and not my_path_ids:
        return {"payments": [], "total": 0, "count": 0, "page": 1, "pages": 0, "per_page": per_page, "summary": {}}

    payments = db.query(Payment).filter(
        or_(Payment.course_id.in_(my_course_ids), Payment.path_id.in_(my_path_ids)),
        Payment.tx_status == PaymentStatus.successful,
    ).options(joinedload(Payment.course), joinedload(Payment.path)).order_by(Payment.created_at.desc()).all()

    from app.services.enrollment_tracker import payment_purchase
    rows = []
    for p in payments:
        info = payment_purchase(p)
        rows.append((p, info))
    summary: dict = {}
    for p, info in rows:
        b = summary.setdefault(info["purchase_type"], {"count": 0, "creator_amount": 0.0})
        b["count"] += 1
        b["creator_amount"] = round(b["creator_amount"] + float(p.creator_amount or 0), 2)
    if course_id:
        rows = [r for r in rows if r[0].course_id == course_id]
    if path_id:
        rows = [r for r in rows if r[0].path_id == path_id]
    if purchase_type:
        rows = [r for r in rows if r[1]["purchase_type"] == purchase_type]
    if search and search.strip():
        q = search.strip().lower()
        rows = [r for r in rows if q in ((r[0].course.title if r[0].course else "") + " " + (r[0].path.title if r[0].path else "")).lower()]
    count = len(rows)
    chunk = rows[(page - 1) * per_page: page * per_page]
    return {
        "payments": [
            {
                "id": p.id, "amount": p.amount, "creator_amount": p.creator_amount,
                "platform_amount": p.platform_amount, "currency": p.currency,
                "course": {"id": p.course.id, "title": p.course.title} if p.course else None,
                "path": {"id": p.path.id, "title": p.path.title} if p.path else None,
                "created_at": p.created_at, **info,
            }
            for p, info in chunk
        ],
        "total": round(sum(p.creator_amount or 0 for p in payments), 2),   # all-time earnings, unaffected by filters
        "count": count, "page": page, "per_page": per_page, "pages": (count + per_page - 1) // per_page,
        "summary": summary,
    }

