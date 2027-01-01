# app/api/v1/courses.py

import copy
import logging
import os
import time
import uuid
from typing import Optional

from pydantic import BaseModel

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from slugify import slugify
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, joinedload, subqueryload

from app.api.deps.auth import (
    get_current_user,
    get_current_verified_user,
    optional_user,
    require_admin,
    require_creator_or_admin,
)

from app.core.performance.cache_config import cache
from app.services.storage import create_signed_url

from app.services.storage import upload_file, delete_file
from app.core.config import get_app_config
from app.db.database import get_db
from app.models import (
    Category,
    Course,
    Enrollment,
    Feedback,
    Lesson,
    LessonAssessment,
    Quiz,
    Tag,
    Topic,
    TopicContent,
    TutorAssignment,
    User,
)
from app.schemas import (
    ContentReorderItem,
    CourseApproval,
    CourseCreate,
    CourseUpdate,
    FeedbackCreate,
    LessonCreate,
    LessonUpdate,
    SuccessResponse,
    TopicCreate,
    TopicTextContentCreate,
    TopicUpdate,
)
from app.schemas import ContentType as CT
from app.schemas import CourseStatus
from app.services.email_service import send_course_approved_email, send_course_rejected_email
from app.utils.helpers import _to_cacheable, _invalidate_course_caches
from app.utils.courses import (
    ALLOWED_MEDIA,
    _absolute_url,
    _course_dict,
    _make_content_token_url,
    _make_slug,
    _mini_user,
    _verify_content_token,
)


router = APIRouter(prefix="/courses", tags=["Courses"])
logger = logging.getLogger(__name__)



# ── Secure content serving ────────────────────────────────────────────────────
# v3 — entitlement via the signed token; downloads only when the instructor allows them
_VIEWABLE_INLINE = {"video", "audio", "pdf", "image"}


def _office_ok(mime) -> bool:
    from app.services import office_preview as op
    return op.available() and op.is_previewable(mime)
_SIGNED_CACHE: dict = {}          # content_id -> (expires_epoch, signed_url); saves a storage round-trip per range request


def _is_course_staff(db: Session, user: Optional[User], course) -> bool:
    """Admin, the course owner, or a tutor approved for the course."""
    if user is None:
        return False
    if user.is_admin() or (course is not None and course.creator_id == user.id):
        return True
    if course is not None and user.has_role("tutor"):
        from app.models.misc import TutorAssignment
        from app.enums.core import TutorAssignmentStatus
        return db.query(TutorAssignment.id).filter(
            TutorAssignment.tutor_id == user.id, TutorAssignment.course_id == course.id,
            TutorAssignment.status == TutorAssignmentStatus.approved,
        ).first() is not None
    return False


def _can_open_topic(db: Session, user: Optional[User], topic) -> bool:
    if topic.is_free_preview:
        return True
    if user is None:
        return False
    if _is_course_staff(db, user, topic.course):
        return True
    return db.query(Enrollment.id).filter(Enrollment.user_id == user.id, Enrollment.course_id == topic.course_id).first() is not None


@router.get("/serve/{token}")
async def serve_content(token: str, request: Request, db: Session = Depends(get_db)):
    content_id, user_id = _verify_content_token(token)

    tc = db.query(TopicContent).filter(TopicContent.id == content_id).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Content not found")
    topic = db.query(Topic).filter(Topic.id == tc.topic_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    user = db.query(User).filter(User.id == user_id).first() if user_id else None
    if not _can_open_topic(db, user, topic):
        raise HTTPException(status_code=403, detail="Access denied")

    if tc.body is not None:
        return {"content_type": "text", "title": tc.title, "body": tc.body}
    if not tc.file_path:
        raise HTTPException(status_code=404, detail="No file attached to this content")

    # Download policy. Staff can always fetch; everyone else only what the instructor allowed.
    staff = _is_course_staff(db, user, topic.course)
    ctype = str(getattr(tc.content_type, "value", tc.content_type))
    wants_download = request.query_params.get("dl") == "1"
    if not staff and not tc.allow_download and (wants_download or ctype not in _VIEWABLE_INLINE):
        raise HTTPException(status_code=403, detail="The instructor has not allowed downloading this file")

    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}

    # Cloud-stored content: file_path is the provider URL — sign + redirect (5 min).
    if tc.file_path.startswith("http"):
        now = time.time()
        hit = _SIGNED_CACHE.get(tc.id)
        if hit and hit[0] > now:
            signed = hit[1]
        else:
            signed = create_signed_url(tc.file_path, folder="courses/content", expires_in=300)
            if len(_SIGNED_CACHE) > 2000:
                _SIGNED_CACHE.clear()
            _SIGNED_CACHE[tc.id] = (now + 240, signed)
        return RedirectResponse(url=signed, status_code=302, headers=headers)

    # Legacy local-disk rows only (pre-migration)
    cfg = get_app_config()
    file_path = os.path.join(cfg.storage_config.filesystem_base_path, "courses", "content", tc.file_path)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found on server")
    return FileResponse(
        path=file_path, media_type=tc.mime_type or "application/octet-stream", filename=tc.title or tc.file_path,
        content_disposition_type="attachment" if wants_download else "inline",
        headers={**headers, "Pragma": "no-cache", "X-Frame-Options": "SAMEORIGIN"},
    )


# ── Topic content ─────────────────────────────────────────────────────────────

@router.get("/preview/{token}")
async def preview_content(token: str, db: Session = Depends(get_db)):
    """View-only PDF rendering of an Office/text file. Same entitlement as /serve; the original is never sent."""
    from fastapi.concurrency import run_in_threadpool
    from app.services import office_preview as op

    content_id, user_id = _verify_content_token(token)
    tc = db.query(TopicContent).filter(TopicContent.id == content_id).first()
    topic = db.query(Topic).filter(Topic.id == tc.topic_id).first() if tc else None
    if not tc or not topic or not tc.file_path:
        raise HTTPException(status_code=404, detail="Content not found")
    user = db.query(User).filter(User.id == user_id).first() if user_id else None
    if not _can_open_topic(db, user, topic):
        raise HTTPException(status_code=403, detail="Access denied")
    if not op.is_previewable(tc.mime_type):
        raise HTTPException(status_code=415, detail="This file type has no in-app preview")
    if not op.available():
        raise HTTPException(status_code=501, detail="In-app preview is not enabled on this server")

    if tc.file_path.startswith("http"):
        source = tc.file_path
        factory = lambda: create_signed_url(tc.file_path, folder="courses/content", expires_in=300)  # noqa: E731
    else:
        cfg = get_app_config()
        source = os.path.join(cfg.storage_config.filesystem_base_path, "courses", "content", tc.file_path)
        factory = None
        if not os.path.exists(source):
            raise HTTPException(status_code=404, detail="File not found on server")
    try:
        pdf = await run_in_threadpool(op.render_pdf, content_id=tc.id, size=tc.file_size_bytes,
                                      mime=tc.mime_type, source=source, signed_url_factory=factory)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return FileResponse(pdf, media_type="application/pdf", content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"})


@router.get("/{course_id}/topics/{topic_id}/content")
async def get_topic_content(
    course_id: int,
    topic_id: int,
    user: Optional[User] = Depends(optional_user),
    db: Session = Depends(get_db),
):
    """
    Content items of a topic. Free previews are open to anyone; otherwise the user must be enrolled,
    admin, the course owner or an approved tutor. Every file is delivered through a short-lived signed
    serve URL (never the raw storage URL).
    """
    topic = db.query(Topic).filter(Topic.id == topic_id, Topic.course_id == course_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    if not topic.is_free_preview:
        if user is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not _can_open_topic(db, user, topic):
            raise HTTPException(status_code=403, detail="Enrollment required")

    staff = _is_course_staff(db, user, topic.course)
    uid = user.id if user else 0

    def _item(c: TopicContent) -> dict:
        is_text = c.content_type == CT.text or (getattr(c, "body", None) is not None and not c.file_path)
        return {
            "id": c.id,
            "title": c.title,
            "content_type": c.content_type,
            "url": None if is_text else _make_content_token_url(c, uid),
            "body": getattr(c, "body", None) if is_text else None,
            "duration_seconds": getattr(c, "duration_seconds", None),
            "mime_type": c.mime_type,
            "file_size_bytes": c.file_size_bytes,
            "allow_download": bool(c.allow_download),
            "can_download": bool(c.allow_download or staff),
            "preview_url": (_make_content_token_url(c, uid).replace("/serve/", "/preview/")
                            if (not is_text and c.file_path and _office_ok(c.mime_type)) else None),
            "order_index": c.order_index,
        }

    return {
        "id": topic.id,
        "title": topic.title,
        "description": topic.description,
        "contents": [_item(c) for c in sorted(topic.contents, key=lambda x: x.order_index)],
    }


class ContentSettings(BaseModel):
    allow_download: Optional[bool] = None
    title: Optional[str] = None


@router.patch("/{course_id}/topics/{topic_id}/content/{content_id}/settings")
async def update_content_settings(
    course_id: int, topic_id: int, content_id: int, payload: ContentSettings,
    user: User = Depends(get_current_verified_user), db: Session = Depends(get_db),
):
    """Instructor switch: may students download this file? (default: no)."""
    tc = db.query(TopicContent).filter(TopicContent.id == content_id, TopicContent.topic_id == topic_id).first()
    topic = db.query(Topic).filter(Topic.id == topic_id, Topic.course_id == course_id).first()
    if not tc or not topic:
        raise HTTPException(status_code=404, detail="Content not found")
    if topic.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")
    if payload.allow_download is not None:
        tc.allow_download = payload.allow_download
    if payload.title is not None and payload.title.strip():
        tc.title = payload.title.strip()[:255]
    db.commit()
    _invalidate_course_caches(course_id, slug=topic.course.slug)
    return {"id": tc.id, "title": tc.title, "allow_download": bool(tc.allow_download)}


# ── Text content authoring ────────────────────────────────────────────────────

@router.post("/{course_id}/topics/{topic_id}/content/text", status_code=201)
async def add_text_content(
    course_id: int,
    topic_id: int,
    payload: TopicTextContentCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    """Store text/article content directly in the DB — no file upload required."""
    topic = db.query(Topic).filter(
        Topic.id == topic_id, Topic.course_id == course_id,
    ).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    course = topic.course
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    if not payload.title.strip() or not payload.body.strip():
        raise HTTPException(status_code=422, detail="Title and body are required")

    tc = TopicContent(
        title=payload.title.strip(),
        content_type=CT.text,
        body=payload.body,
        topic_id=topic_id,
        order_index=len(topic.contents),
    )
    db.add(tc)
    db.commit()
    db.refresh(tc)

    # Course structure changed — invalidate detail cache
    _invalidate_course_caches(course_id, slug=course.slug)

    return {
        "id": tc.id,
        "title": tc.title,
        "content_type": "text",
        "body": tc.body,
        "order_index": tc.order_index,
        "url": None,
    }


@router.patch("/{course_id}/topics/{topic_id}/content/{content_id}/text")
async def update_text_content(
    course_id: int,
    topic_id: int,
    content_id: int,
    payload: TopicTextContentCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    tc = db.query(TopicContent).filter(
        TopicContent.id == content_id,
        TopicContent.topic_id == topic_id,
    ).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Content not found")

    topic = db.query(Topic).filter(
        Topic.id == topic_id, Topic.course_id == course_id,
    ).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    course = db.query(Course).filter(Course.id == course_id).first()
    if not user.is_admin() and course.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    if payload.title is not None:
        tc.title = payload.title.strip()
    if payload.body is not None:
        tc.body = payload.body

    db.commit()
    db.refresh(tc)

    # Content body changed — detail cache is stale
    _invalidate_course_caches(course_id, slug=course.slug)

    return {
        "id": tc.id,
        "title": tc.title,
        "content_type": "text",
        "body": getattr(tc, "body", None),
        "url": None,
        "order_index": tc.order_index,
    }


# ── Reorder operations ────────────────────────────────────────────────────────

@router.put("/{course_id}/lessons/reorder")
async def reorder_lessons(
    course_id: int,
    items: list[ContentReorderItem],
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    """Bulk-update lesson order_index after drag-and-drop."""
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    id_map = {item.id: item.order_index for item in items}
    for lesson in db.query(Lesson).filter(
        Lesson.course_id == course_id, Lesson.id.in_(id_map.keys()),
    ).all():
        lesson.order_index = id_map[lesson.id]

    db.commit()

    # Lesson order is part of the cached course structure
    _invalidate_course_caches(course_id, slug=course.slug)
    return SuccessResponse(message="Lessons reordered")


@router.put("/{course_id}/lessons/{lesson_id}/topics/reorder")
async def reorder_topics(
    course_id: int,
    lesson_id: int,
    items: list[ContentReorderItem],
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    """Bulk-update topic order_index within a lesson after drag-and-drop."""
    lesson = db.query(Lesson).filter(
        Lesson.id == lesson_id, Lesson.course_id == course_id,
    ).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if lesson.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    id_map = {item.id: item.order_index for item in items}
    for topic in db.query(Topic).filter(
        Topic.lesson_id == lesson_id, Topic.id.in_(id_map.keys()),
    ).all():
        topic.order_index = id_map[topic.id]

    db.commit()

    _invalidate_course_caches(course_id, slug=lesson.course.slug)
    return SuccessResponse(message="Topics reordered")


@router.put("/{course_id}/topics/{topic_id}/content/reorder")
async def reorder_topic_content(
    course_id: int,
    topic_id: int,
    items: list[ContentReorderItem],
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    topic = db.query(Topic).filter(
        Topic.id == topic_id, Topic.course_id == course_id,
    ).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    course = db.query(Course).filter(Course.id == course_id).first()
    if not user.is_admin() and course.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    id_map = {item.id: item.order_index for item in items}
    for tc in topic.contents:
        if tc.id in id_map:
            tc.order_index = id_map[tc.id]

    db.commit()

    _invalidate_course_caches(course_id, slug=course.slug)
    return SuccessResponse(message="Content reordered")


# ── Assessments ───────────────────────────────────────────────────────────────

@router.get("/{course_id}/lessons/{lesson_id}/assessments")
async def get_lesson_assessments(
    course_id: int,
    lesson_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List assessments for a lesson with this user's latest submission status."""
    from app.models import Assessment, AssessmentSubmission

    assessments = db.query(Assessment).filter(
        Assessment.course_id == course_id,
        Assessment.lesson_id == lesson_id,
    ).all()

    result = []
    for a in assessments:
        sub = (
            db.query(AssessmentSubmission)
            .filter(
                AssessmentSubmission.assessment_id == a.id,
                AssessmentSubmission.user_id == user.id,
            )
            .order_by(AssessmentSubmission.attempt_number.desc())
            .first()
        )
        result.append({
            "id": a.id,
            "title": a.title,
            "assessment_type": a.assessment_type,
            "total_marks": a.total_marks,
            "pass_mark": a.pass_mark,
            "time_limit_minutes": a.time_limit_minutes,
            "due_date": a.due_date,
            "attempts_allowed": a.attempts_allowed,
            "questions_count": len(a.questions),
            "my_submission": {
                "id": sub.id,
                "status": sub.status,
                "score": sub.score,
                "percentage": sub.percentage,
                "passed": sub.passed,
                "attempt_number": sub.attempt_number,
                "submitted_at": sub.submitted_at,
            } if sub else None,
        })

    return result


def _overlay_enrollment(payload: dict, user: Optional[User], db: Session) -> dict:
    """Fill is_enrolled / progress_pct for a signed-in user on top of the shared cached listing."""
    if not user or not payload.get("items"):
        return payload
    ids = [i["id"] for i in payload["items"]]
    mine = {e.course_id: e for e in db.query(Enrollment).filter(
        Enrollment.user_id == user.id, Enrollment.course_id.in_(ids)).all()}
    items = []
    for i in payload["items"]:
        e = mine.get(i["id"])
        items.append({**i, "is_enrolled": e is not None, "progress_pct": e.progress_pct if e else 0.0})
    return {**payload, "items": items}


# ── PUBLIC BROWSE ─────────────────────────────────────────────────────────────
# v2
@router.get("/")
async def list_courses(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search: Optional[str] = None,
    category: Optional[str] = None,
    level: Optional[str] = None,
    payment_type: Optional[str] = None,
    featured: Optional[bool] = None,
    status: Optional[str] = "published",
    creator_id: Optional[int] = None,
    sort: Optional[str] = "newest",
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(optional_user),
):
    # Only the public (published) catalogue is open to everyone. Drafts/archived are visible to admins, or to
    # a creator looking at their own courses; anyone else is quietly shown the published catalogue.
    if status and status != "published":
        allowed = current_user is not None and (current_user.is_admin() or (creator_id and creator_id == current_user.id))
        if not allowed:
            status = "published"

    # ── Cache check ───────────────────────────────────────────────
    # The listing is identical for everyone except `is_enrolled` / `progress_pct`, so the shared
    # payload is cached once and those two fields are filled in per request for signed-in users.
    cache_key = cache.make_key(
        "courses:list",
        page, per_page, search, category, level,
        payment_type, featured, status, creator_id, sort,
    )
    shared = status in (None, "published")          # non-public views are never shared through the cache
    hit = cache.get(cache_key) if shared else None
    if hit is not None:
        return _overlay_enrollment(hit, current_user, db)

    # ── Build filtered query ──────────────────────────────────────
    # def _apply_filters(q):
    #     if status:
    #         q = q.filter(Course.status == status)
    #     if search:
    #         q = q.filter(or_(
    #             Course.title.ilike(f"%{search}%"),
    #             Course.description.ilike(f"%{search}%"),
    #         ))

    #     # if category:
    #     #     raw = [s.strip() for s in category.split(",") if s.strip()]
    #     #     if raw:
    #     #         try:
    #     #             cat_ids = [int(c) for c in raw]
                    
    #     #             # cat_sq = (
    #     #             #     db.query(Course.id)
    #     #             #     .join(Course.categories)
    #     #             #     .filter(Category.id.in_(cat_ids))
    #     #             #     .subquery()
    #     #             # )
                    
    #     #             # SAWarning: Coercing Subquery object into a select() for use in IN(); please pass a select() construct explicitly q = q.filter(Course.id.in_(cat_sq))
                    
    #     #             # v2
    #     #             # Option 2: Use scalar_subquery() (cleaner, 1.4+ compatible)
    #     #             cat_sq = (
    #     #                 db.query(Course.id)
    #     #                 .join(Course.categories)
    #     #                 .filter(Category.id.in_(cat_ids))
    #     #                 .scalar_subquery()
    #     #             )
    #     #             q = q.filter(Course.id.in_(cat_sq))

    #     #             q = q.filter(Course.id.in_(cat_sq))
    #     #         except ValueError:
    #     #             cat_sq = (
    #     #                 db.query(Course.id)
    #     #                 .join(Course.categories)
    #     #                 .filter(Category.id.in_(cat_ids))
    #     #                 .scalar_subquery()
    #     #             )
    #     #             q = q.filter(Course.id.in_(cat_sq))
                    
    #     if category:
    #         raw = [s.strip() for s in category.split(",") if s.strip()]

    #         if raw:
    #             category_ids = []
    #             category_slugs = []

    #             for value in raw:
    #                 try:
    #                     category_ids.append(int(value))
    #                 except ValueError:
    #                     category_slugs.append(value)

    #             category_filter = []

    #             if category_ids:
    #                 category_filter.append(Category.id.in_(category_ids))

    #             if category_slugs:
    #                 category_filter.append(Category.slug.in_(category_slugs))

    #             if category_filter:
    #                 cat_sq = (
    #                     db.query(Course.id)
    #                     .join(Course.categories)
    #                     .filter(or_(*category_filter))
    #                     .scalar_subquery()
    #                 )

    #                 q = q.filter(Course.id.in_(cat_sq))  
            
    #             if level:
    #                 raw_levels = [s.strip() for s in level.split(",") if s.strip()]
    #                 if raw_levels:
    #                     q = q.filter(Course.level.in_(raw_levels))
    #             if payment_type:
    #                 raw_types = [s.strip() for s in payment_type.split(",") if s.strip()]
    #                 if raw_types:
    #                     q = q.filter(Course.payment_type.in_(raw_types))
    #             if featured is not None:
    #                 q = q.filter(Course.featured == featured)
    #             if creator_id:
    #                 q = q.filter(Course.creator_id == creator_id)
    #             return q

    # v2
    def _apply_filters(q):
        if status:
            q = q.filter(Course.status == status)

        if search:
            q = q.filter(or_(
                Course.title.ilike(f"%{search}%"),
                Course.description.ilike(f"%{search}%"),
            ))

        if category:
            raw = [s.strip() for s in category.split(",") if s.strip()]
            ids, slugs = [], []
            for value in raw:
                try:
                    ids.append(int(value))
                except ValueError:
                    slugs.append(value)

            conditions = []
            if ids:
                conditions.append(Category.id.in_(ids))
            if slugs:
                conditions.append(Category.slug.in_(slugs))
            if conditions:
                q = q.filter(Course.categories.any(or_(*conditions)))

        if level:
            raw_levels = [s.strip() for s in level.split(",") if s.strip()]
            if raw_levels:
                q = q.filter(Course.level.in_(raw_levels))

        if payment_type:
            raw_types = [s.strip() for s in payment_type.split(",") if s.strip()]
            if raw_types:
                q = q.filter(Course.payment_type.in_(raw_types))

        if featured is not None:
            q = q.filter(Course.featured == featured)

        if creator_id:
            q = q.filter(Course.creator_id == creator_id)

        return q

    # ── Count ─────────────────────────────────────────────────────
    count_q = _apply_filters(db.query(Course.id))
    if sort == "rating":
        count_q = count_q.outerjoin(Course.feedbacks).group_by(Course.id)
    total = count_q.count()

    if total == 0:
        empty = {"items": [], "total": 0, "page": page, "per_page": per_page, "pages": 0}
        if shared:
            cache.set(cache_key, empty, ttl=300)
        return empty

    # ── Paginate ──────────────────────────────────────────────────
    if sort == "popular":
        page_q = _apply_filters(
            db.query(Course.id, Course.views)
        ).order_by(Course.views.desc(), Course.id)
    elif sort == "rating":
        avg_rating = func.coalesce(func.avg(Feedback.rating), 0).label("avg_rating")
        page_q = (
            _apply_filters(db.query(Course.id, avg_rating))
            .outerjoin(Course.feedbacks)
            .group_by(Course.id)
            .order_by(avg_rating.desc(), Course.id)
        )
    else:
        page_q = _apply_filters(
            db.query(Course.id, Course.created_at)
        ).order_by(Course.created_at.desc(), Course.id)

    rows = page_q.offset((page - 1) * per_page).limit(per_page).all()
    matching_ids = [r[0] for r in rows]

    if not matching_ids:
        partial = {
            "items": [], "total": total, "page": page,
            "per_page": per_page,
            "pages": (total + per_page - 1) // per_page,
        }
        if shared:
            cache.set(cache_key, partial, ttl=300)
        return partial

    # ── Fetch full objects with all relations in one query ─────────
    order_map = case({id_: idx for idx, id_ in enumerate(matching_ids)}, value=Course.id)
    courses = (
        db.query(Course)
        .options(
            subqueryload(Course.categories),
            subqueryload(Course.tags),
            joinedload(Course.creator),
            # lessons / enrollments / feedbacks are only ever *counted* in the listing: they are aggregated in
            # one query below instead of loading every row (big courses used to drag thousands of rows).
        )
        .filter(Course.id.in_(matching_ids))
        .order_by(order_map)
        .all()
    )

    # ── BULK PRE-COMPUTE STATS (eliminates N+1 in _course_dict) ───
    course_ids = matching_ids
    
    # Pre-compute user's enrollments for all courses in one dict
    enrollment_map = {}   # per-user fields are overlaid after caching (see _overlay_enrollment)
    
    # One round-trip for every per-course aggregate (lessons, topics, enrollments, rating, feedback count).
    from sqlalchemy import select
    _lc = select(func.count(Lesson.id)).where(Lesson.course_id == Course.id).correlate(Course).scalar_subquery()
    _tc = (select(func.count(Topic.id)).select_from(Topic).join(Lesson, Topic.lesson_id == Lesson.id)
           .where(Lesson.course_id == Course.id).correlate(Course).scalar_subquery())
    _ec = select(func.count(Enrollment.id)).where(Enrollment.course_id == Course.id).correlate(Course).scalar_subquery()
    _fa = select(func.avg(Feedback.rating)).where(Feedback.course_id == Course.id).correlate(Course).scalar_subquery()
    _fc = select(func.count(Feedback.id)).where(Feedback.course_id == Course.id).correlate(Course).scalar_subquery()
    agg_rows = db.query(Course.id, _lc, _tc, _ec, _fa, _fc).filter(Course.id.in_(course_ids)).all()
    lesson_counts = {r[0]: r[1] or 0 for r in agg_rows}
    topic_counts  = {r[0]: r[2] or 0 for r in agg_rows}
    enroll_counts = {r[0]: r[3] or 0 for r in agg_rows}
    feedback_stats = {r[0]: (round(float(r[4]), 1) if r[4] else None, r[5] or 0) for r in agg_rows}

    # ── Build response ────────────────────────────────────────────
    response = {
        "items": [
            _course_dict(
                c, 
                None,
                _enrollment_map=enrollment_map,
                _feedback_stats=feedback_stats,
                _topic_counts=topic_counts,
                _lesson_counts=lesson_counts,
                _enroll_counts=enroll_counts,
            ) 
            for c in courses
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page,
    }

    # ── Store the shared response in cache ────────────────────────
    if shared:
        cache.set(cache_key, _to_cacheable(response), ttl=600)

    return _overlay_enrollment(response, current_user, db)


@router.get("/meta/categories")
async def list_categories(db: Session = Depends(get_db)):
    """
    Active categories used to populate the browse filter.

    Cached for 30 minutes — categories change only on admin write.
    Invalidated by: admin category create/update/delete (in categories.py).
    """
    hit = cache.get("meta:categories")
    if hit is not None:
        return hit

    cats = db.query(Category).filter(Category.is_active == True).all()
    result = [
        {"id": c.id, "title": c.title, "slug": c.slug, "image": c.image, "icon": c.icon}
        for c in cats
    ]
    cache.set("meta:categories", result, ttl=1800)
    return result


@router.get("/meta/tags")
async def list_tags(db: Session = Depends(get_db)):
    """
    All active tags.

    Cached for 30 minutes — tags change only on admin write.
    Invalidated by: admin tag create/delete (in admin.py or categories.py).
    """
    hit = cache.get("meta:tags")
    if hit is not None:
        return hit

    tags = db.query(Tag).filter(Tag.is_active == True).all()
    result = [{"id": t.id, "name": t.name} for t in tags]
    cache.set("meta:tags", result, ttl=1800)
    return result


_VIEW_BUFFER: dict = {}
_VIEW_FLUSH_EVERY = 10       # hits
_VIEW_FLUSH_SECONDS = 60


def _count_view(db: Session, course_id: int) -> None:
    """Batch view-count writes: one UPDATE per N views instead of a write + commit on every page view."""
    import time
    pending, last = _VIEW_BUFFER.get(course_id, (0, time.monotonic()))
    pending += 1
    if pending >= _VIEW_FLUSH_EVERY or time.monotonic() - last >= _VIEW_FLUSH_SECONDS:
        _VIEW_BUFFER.pop(course_id, None)
        try:
            db.query(Course).filter(Course.id == course_id).update(
                {"views": Course.views + pending}, synchronize_session=False)
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("View count flush failed: %s", exc)
    else:
        _VIEW_BUFFER[course_id] = (pending, last)


@router.get("/{course_id_or_slug}")
async def get_course(
    course_id_or_slug: str,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(optional_user),
):
    """
    Full course detail including lessons, topics, feedbacks, and tutors.

    Cache strategy — two-layer approach:
      Layer 1 (cached, TTL 10 min): the anonymous course structure.
        Contains all structural data: lessons, topics, contents_count, quiz/assessment
        flags, feedbacks, tutors, creator. User-specific fields default to False/0.
        Keyed by course_id_or_slug so both /courses/42 and /courses/python-101
        hit the same cached struct if the slug matches the ID lookup.

      Layer 2 (always live): user-specific overlay.
        When a user is authenticated, we fetch their enrollment (1 query) and
        derive their completed topic IDs from the already-loaded topic_progress
        relation. These are overlaid onto a deep copy of the cached struct —
        no second full course load needed.

    View count:
      On cache hit: a lightweight single-column UPDATE by ID (no full load).
      On cache miss: incremented directly on the loaded ORM object.

    Invalidated by: course update, approve, thumbnail upload, lesson/topic reorder,
                    lesson/topic CRUD, text content add/edit, feedback submit.
    """
    struct_key = f"courses:detail:{course_id_or_slug}"
    course_struct = cache.get(struct_key)

    if course_struct is not None:
        # ── Cache hit ─────────────────────────────────────────────
        # Increment view count with a lightweight targeted UPDATE.
        _count_view(db, course_struct["id"])

        if current_user is None:
            return course_struct

        # Overlay user-specific data without reloading the full course
        result = copy.deepcopy(course_struct)

        enrollment = db.query(Enrollment).filter(
            Enrollment.user_id == current_user.id,
            Enrollment.course_id == course_struct["id"],
        ).first()
        result["is_enrolled"] = enrollment is not None
        result["progress_pct"] = enrollment.progress_pct if enrollment else 0.0
        result["learning_mode"] = (enrollment.learning_mode or "self_paced") if enrollment else None

        # completed_topic_ids from the user's already-loaded topic_progress relation
        if hasattr(current_user, "topic_progress") and current_user.topic_progress:
            completed_ids = {t.id for t in current_user.topic_progress}
            for lesson in result["lessons"]:
                for topic in lesson["topics"]:
                    topic["is_completed"] = topic["id"] in completed_ids

        return result

    # ── Cache miss: full load ─────────────────────────────────────
    base_q = db.query(Course).options(
        joinedload(Course.categories),
        joinedload(Course.tags),
        joinedload(Course.creator),
        joinedload(Course.enrollments),
        joinedload(Course.feedbacks).joinedload(Feedback.author),
        joinedload(Course.lessons)
            .joinedload(Lesson.topics)
            .joinedload(Topic.contents),
        joinedload(Course.tutor_assignments)
            .joinedload(TutorAssignment.tutor),
    )

    try:
        course = base_q.filter(Course.id == int(course_id_or_slug)).first()
    except ValueError:
        course = base_q.filter(Course.slug == course_id_or_slug).first()

    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    course.views += 1
    db.commit()

    # ── Bulk quiz / assessment presence (avoids N+1 per topic) ────
    all_topic_ids = [t.id for l in course.lessons for t in l.topics]
    all_lesson_ids = [l.id for l in course.lessons]

    topic_ids_with_quiz: set[int] = set()
    if all_topic_ids:
        topic_ids_with_quiz = {
            row.topic_id
            for row in db.query(Quiz.topic_id)
            .filter(Quiz.topic_id.in_(all_topic_ids), Quiz.is_active == True)
            .all()
        }

    lesson_ids_with_assessment: set[int] = set()
    if all_lesson_ids:
        lesson_ids_with_assessment = {
            row.lesson_id
            for row in db.query(LessonAssessment.lesson_id)
            .filter(
                LessonAssessment.lesson_id.in_(all_lesson_ids),
                LessonAssessment.is_active == True,
            )
            .all()
        }

    # ── Build anonymous struct (user=None → is_enrolled=False, progress=0) ──
    d = _course_dict(course, user=None)

    d["lessons"] = [
        {
            "id": lesson.id,
            "title": lesson.title,
            "description": lesson.description,
            "order_index": lesson.order_index,
            "slug": lesson.slug,
            "has_assessment": lesson.id in lesson_ids_with_assessment,
            "topics": [
                {
                    "id": topic.id,
                    "title": topic.title,
                    "order_index": topic.order_index,
                    "slug": topic.slug,
                    "duration_minutes": topic.duration_minutes,
                    "is_free_preview": topic.is_free_preview,
                    "is_completed": False,          # always False in cached struct
                    "has_quiz": topic.id in topic_ids_with_quiz,
                    "contents_count": len(topic.contents),
                }
                for topic in sorted(lesson.topics, key=lambda t: t.order_index)
            ],
        }
        for lesson in sorted(course.lessons, key=lambda l: l.order_index)
    ]

    d["feedbacks"] = [
        {
            "id": fb.id,
            "rating": fb.rating,
            "comment": fb.comment,
            "author": _mini_user(fb.author) if fb.author else None,
            "created_at": fb.created_at,
        }
        for fb in course.feedbacks
    ]

    d["tutors"] = [
        _mini_user(a.tutor)
        for a in course.tutor_assignments
        if a.tutor
    ]

    # ── Cache the anonymous struct ────────────────────────────────
    # _to_cacheable() converts datetimes/enums to strings so json.dumps
    # in RedisService doesn't raise on serialisation.
    cache.set(struct_key, _to_cacheable(d), ttl=600)

    if current_user is None:
        return d

    # ── Overlay user-specific data (authenticated path) ───────────
    result = copy.deepcopy(d)

    enrollment = next(
        (e for e in course.enrollments if e.user_id == current_user.id), None
    )
    result["is_enrolled"] = enrollment is not None
    result["progress_pct"] = enrollment.progress_pct if enrollment else 0.0
    result["learning_mode"] = (enrollment.learning_mode or "self_paced") if enrollment else None

    completed_topic_ids: set[int] = set()
    if hasattr(current_user, "topic_progress") and current_user.topic_progress:
        course_topic_ids = {t.id for l in course.lessons for t in l.topics}
        completed_topic_ids = {
            t.id for t in current_user.topic_progress if t.id in course_topic_ids
        }

    for lesson in result["lessons"]:
        for topic in lesson["topics"]:
            topic["is_completed"] = topic["id"] in completed_topic_ids

    return result


# ── CREATOR / ADMIN COURSE MANAGEMENT ────────────────────────────────────────

@router.post("/", status_code=201)
async def create_course(
    payload: CourseCreate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    slug = _make_slug(payload.title, db)
    course = Course(
        title=payload.title, slug=slug,
        description=payload.description,
        short_description=payload.short_description,
        fee=payload.fee, payment_type=payload.payment_type,
        subscription_interval=payload.subscription_interval,
        subscription_installments=payload.subscription_installments,
        lang=payload.lang, duration_weeks=payload.duration_weeks,
        level=payload.level, requirements=payload.requirements,
        what_you_learn=payload.what_you_learn,
        creator_id=user.id,
        status=CourseStatus.draft,
        throttle_enabled=payload.throttle_enabled,
        weekly_topic_limit=payload.weekly_topic_limit,
        monthly_topic_limit=payload.monthly_topic_limit,
    )
    if payload.category_ids:
        course.categories = db.query(Category).filter(
            Category.id.in_(payload.category_ids)
        ).all()
    if payload.tag_ids:
        course.tags = db.query(Tag).filter(Tag.id.in_(payload.tag_ids)).all()

    db.add(course)
    db.commit()
    db.refresh(course)

    # New course may appear in listing once published — bust listing cache now
    # so any pre-existing cached empty results don't persist.
    cache.invalidate("courses:list")

    return _course_dict(course, user)


@router.put("/{course_id}")
async def update_course(
    course_id: int,
    payload: CourseUpdate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if not user.is_admin() and course.creator_id != user.id:
        raise HTTPException(status_code=403, detail="Not your course")

    update_data = payload.model_dump(
        exclude_none=True,
        exclude={"category_ids", "tag_ids", "status"},
    )

    for field, val in update_data.items():
        setattr(course, field, val)

    if "title" in update_data:
        course.slug = _make_slug(payload.title, db, exclude_id=course_id)

    if payload.category_ids is not None:
        course.categories = db.query(Category).filter(
            Category.id.in_(payload.category_ids)
        ).all()

    if payload.tag_ids is not None:
        course.tags = db.query(Tag).filter(Tag.id.in_(payload.tag_ids)).all()

    if payload.status is not None:
        if user.is_admin():
            course.status = payload.status
        elif payload.status == CourseStatus.pending:
            course.status = CourseStatus.pending

    # Auto-derive feature flags from fee columns
    if "subscription_fee" in update_data and "subscription_enabled" not in update_data:
        course.subscription_enabled = bool(
            course.subscription_fee and float(course.subscription_fee) > 0
        )
    if "pay_as_you_go_fee" in update_data and "pay_as_you_go_enabled" not in update_data:
        course.pay_as_you_go_enabled = bool(
            course.pay_as_you_go_fee and float(course.pay_as_you_go_fee) > 0
        )
    if "installment_fee" in update_data and "installment_enabled" not in update_data:
        course.installment_enabled = bool(
            course.installment_fee
            and float(course.installment_fee) > 0
            and course.installment_count
            and int(course.installment_count) > 1
        )

    db.commit()
    db.refresh(course)

    # Invalidate both the detail cache (by ID and slug) and all listing caches
    _invalidate_course_caches(course_id, slug=course.slug)

    return _course_dict(course, user)


def _course_url(course) -> str:
    return f"{get_app_config().hosting_config.frontend_url}/courses/{course.slug}"


def _publish(course, approver_id) -> None:
    from datetime import datetime, timezone
    course.status = CourseStatus.published
    course.approved_by_id = approver_id
    course.approved_at = datetime.now(timezone.utc)
    course.rejection_reason = None


@router.get("/{course_id}/review-report")
async def course_review_report(course_id: int, user: User = Depends(get_current_verified_user), db: Session = Depends(get_db)):
    """Run the automated review now. Creators use it as a readiness check before submitting; admins see the same list."""
    from app.services.course_review import review_course
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Not your course")
    return review_course(course, db, use_ai=bool(user.is_admin()))


@router.post("/{course_id}/submit-for-approval")
async def submit_for_approval(
    course_id: int,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    """Submit (or re-submit) a course for review.

    Allowed from draft, rejected and pending. Re-submitting a pending course after more edits refreshes the request
    instead of being refused. The automated review runs first: missing basics are returned to the creator, anything
    suspicious goes to an admin, and a clean course is published straight away when auto-approval is on.
    """
    import json
    from datetime import datetime, timezone
    from app.services import payouts as _settings
    from app.services.course_review import review_course
    from app.services.notify import notify, admin_ids

    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Not your course")
    if course.status == CourseStatus.published:
        raise HTTPException(status_code=400, detail=f"This course is {course.status.value if hasattr(course.status, 'value') else course.status} and does not need approval")

    resubmission = course.status == CourseStatus.pending
    report = review_course(course, db)
    if report["blockers"]:
        raise HTTPException(status_code=422, detail={"message": "Fix these issues before submitting for review", "report": report})

    course.review_report = json.dumps(report)
    course.review_submitted_at = datetime.now(timezone.utc)
    link_admin = f"/admin/courses?review={course.id}"
    auto = bool(_settings.settings(db).get("course_auto_approve")) and report["auto_approvable"]
    if auto:
        _publish(course, None)
        notify(db, course.creator_id or user.id, event="course.auto_approved", kind="success",
               title="Your course is now live", body=f'"{course.title}" passed the automated review and has been published.',
               details=[("Course", course.title)], link=f"/courses/{course.slug}", cta="View course")
        notify(db, admin_ids(db), event="course.auto_approved_admin", title="Course auto-approved",
               body=f'"{course.title}" passed the automated review and was published.', email=False, link=link_admin)
        message = "Your course passed the review and is now live"
    else:
        course.status = CourseStatus.pending
        creator = course.creator or user
        notify(db, creator.id, event="course.submitted", title="Course submitted for review",
               body=f'"{course.title}" has been {"re-submitted" if resubmission else "submitted"} and is waiting for review. We will notify you of the outcome.',
               details=[("Course", course.title)], link="/creator/courses", email=True)
        issues = [i for i in report["issues"] if i["severity"] in ("flag", "warning")][:6]
        notify(db, admin_ids(db), event="course.review_requested",
               title="Course re-submitted for review" if resubmission else "Course awaiting review",
               body=f'"{course.title}" by {creator.name or creator.username} is waiting for review.'
                    + (f" Automated review: {report['flags']} flag(s), {report['warnings']} suggestion(s)." if report["flags"] or report["warnings"] else " Automated review found no issues."),
               details=[("Course", course.title), ("Creator", creator.name or creator.username), ("Automated review", report["verdict"])]
                       + [(i["severity"].capitalize(), i["message"]) for i in issues],
               link=link_admin, cta="Review course")
        message = "Course re-submitted for admin approval" if resubmission else "Course submitted for admin approval"
    db.commit()

    _invalidate_course_caches(course_id, slug=course.slug)
    return {"success": True, "message": message, "status": course.status.value if hasattr(course.status, "value") else course.status,
            "auto_approved": auto, "report": report}


@router.post("/{course_id}/approve", dependencies=[Depends(require_admin)])
async def approve_course(
    course_id: int,
    payload: CourseApproval,
    background_tasks: BackgroundTasks,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.services.notify import notify

    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    if payload.approved:
        _publish(course, admin.id)
        if course.creator:
            notify(db, course.creator.id, event="course.approved", kind="success", title="Your course has been approved",
                   body=f'"{course.title}" has been approved and is now live.', details=[("Course", course.title)],
                   link=f"/courses/{course.slug}", cta="View course", email=False, sms=f'Intellect: your course "{course.title[:60]}" is now live.')
            background_tasks.add_task(send_course_approved_email, course.creator.email, course.creator.name, course.title, _course_url(course))
    else:
        course.status = CourseStatus.rejected
        course.rejection_reason = payload.rejection_reason
        if course.creator:
            notify(db, course.creator.id, event="course.rejected", kind="error", title="Your course needs changes",
                   body=f'"{course.title}" was not approved.' + (f" Reason: {payload.rejection_reason}" if payload.rejection_reason else ""),
                   details=[("Course", course.title), ("Reason", payload.rejection_reason or "-")],
                   link=f"/creator/courses/{course.id}/edit", cta="Edit course", email=False)
            background_tasks.add_task(send_course_rejected_email, course.creator.email, course.creator.name, course.title, payload.rejection_reason or "")

    db.commit()

    # Approval changes status and approved_at — both cached; invalidate both
    _invalidate_course_caches(course_id, slug=course.slug)

    return SuccessResponse(
        message=f"Course {'approved' if payload.approved else 'rejected'} successfully"
    )


@router.delete("/{course_id}", dependencies=[Depends(require_admin)])
async def delete_course(course_id: int, db: Session = Depends(get_db)):
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    course.is_deleted = True
    course.is_active = False
    db.commit()

    _invalidate_course_caches(course_id, slug=course.slug)
    return SuccessResponse(message="Course deleted")


# ── MEDIA UPLOAD ──────────────────────────────────────────────────────────────

# @router.post("/{course_id}/upload-thumbnail")
# async def upload_thumbnail(
#     course_id: int,
#     file: UploadFile = File(...),
#     user: User = Depends(get_current_verified_user),
#     db: Session = Depends(get_db),
# ):
#     course = db.query(Course).filter(Course.id == course_id).first()
#     if not course:
#         raise HTTPException(status_code=404, detail="Course not found")
#     if course.creator_id != user.id and not user.is_admin():
#         raise HTTPException(status_code=403, detail="Access denied")

#     cfg = get_app_config()
#     upload_dir = os.path.join(
#         cfg.hosting_config.content_delivery.filesystem_base_path,
#         "courses", "thumbnails",
#     )
#     os.makedirs(upload_dir, exist_ok=True)

#     ext = file.filename.rsplit(".", 1)[-1].lower()
#     filename = f"{uuid.uuid4().hex}.{ext}"
#     content = await file.read()

#     with open(os.path.join(upload_dir, filename), "wb") as fh:
#         fh.write(content)

#     # Remove old file (non-fatal)
#     if course.thumbnail and not course.thumbnail.startswith("http"):
#         old_path = os.path.join(upload_dir, course.thumbnail)
#         try:
#             if os.path.isfile(old_path):
#                 os.remove(old_path)
#         except OSError:
#             pass

#     course.thumbnail = filename
#     db.commit()

#     # Thumbnail URL is part of the cached course struct
#     _invalidate_course_caches(course_id, slug=course.slug)

#     return {
#         "thumbnail": filename,
#         "url": _absolute_url(filename, "courses/thumbnails"),
#     }


@router.post("/{course_id}/upload-thumbnail")
async def upload_thumbnail(
    course_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    content = await file.read()
    url = upload_file(content, file.filename, folder="courses/thumbnails")

    if course.thumbnail:
        delete_file(course.thumbnail, folder="courses/thumbnails")

    course.thumbnail = url
    db.commit()
    _invalidate_course_caches(course_id, slug=course.slug)

    return {"thumbnail": url, "url": url}

# v2
@router.post("/{course_id}/topics/{topic_id}/upload-content")
async def upload_topic_content(
    course_id: int,
    topic_id: int,
    file: UploadFile = File(...),
    content_type_hint: Optional[str] = Query(None),
    allow_download: bool = Query(False),
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    topic = db.query(Topic).filter(Topic.id == topic_id, Topic.course_id == course_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    course = topic.course
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")
    if file.content_type not in ALLOWED_MEDIA:
        raise HTTPException(status_code=400, detail=f"File type not allowed: {file.content_type}")

    content = await file.read()
    cfg = get_app_config()
    max_bytes = cfg.storage_config.max_file_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(status_code=400, detail="File too large")

    url = upload_file(content, file.filename, folder="courses/content")

    mime = file.content_type
    from app.models.courses import ContentType as CT_model
    if "video" in mime: ct = CT_model.video
    elif "pdf" in mime: ct = CT_model.pdf
    elif "image" in mime: ct = CT_model.image
    elif "powerpoint" in mime or "presentation" in mime or mime == "application/vnd.oasis.opendocument.presentation": ct = CT_model.ppt
    elif "audio" in mime: ct = CT_model.audio
    else: ct = CT_model.doc

    tc = TopicContent(
        title=file.filename, content_type=ct,
        file_path=url, mime_type=mime,           # file_path now holds the URL
        file_size_bytes=len(content), allow_download=allow_download,
        topic_id=topic_id, order_index=len(topic.contents),
    )
    db.add(tc); db.commit(); db.refresh(tc)
    _invalidate_course_caches(course_id, slug=course.slug)

    return {
        "id": tc.id, "title": file.filename, "content_type": ct,
        "url": None, "mime_type": mime, "order_index": tc.order_index, "allow_download": bool(tc.allow_download),
    }

@router.delete("/{course_id}/topics/{topic_id}/content/{content_id}")
async def delete_topic_content(
    course_id: int, topic_id: int, content_id: int,
        user: User = Depends(get_current_verified_user),
        db: Session = Depends(get_db)):
    tc = db.query(TopicContent).filter(TopicContent.id == content_id, TopicContent.topic_id == topic_id).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Content not found")
    topic = db.query(Topic).filter(Topic.id == topic_id, Topic.course_id == course_id).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    if topic.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    if tc.file_path:
        delete_file(tc.file_path, folder="courses/content")

    db.delete(tc); db.commit()
    _invalidate_course_caches(course_id, slug=topic.course.slug)
    return SuccessResponse(message="Content deleted")


# ── LESSONS ───────────────────────────────────────────────────────────────────

@router.post("/{course_id}/lessons", status_code=201)
async def create_lesson(
    course_id: int,
    payload: LessonCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    lesson = Lesson(
        title=payload.title, description=payload.description,
        order_index=payload.order_index, course_id=course_id,
        slug=slugify(payload.title),
    )
    db.add(lesson)
    db.commit()
    db.refresh(lesson)

    _invalidate_course_caches(course_id, slug=course.slug)
    return {
        "id": lesson.id, "title": lesson.title,
        "order_index": lesson.order_index, "topics": [],
    }


@router.put("/{course_id}/lessons/{lesson_id}")
async def update_lesson(
    course_id: int,
    lesson_id: int,
    payload: LessonUpdate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    lesson = db.query(Lesson).filter(
        Lesson.id == lesson_id, Lesson.course_id == course_id,
    ).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if lesson.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(lesson, k, v)
    db.commit()

    _invalidate_course_caches(course_id, slug=lesson.course.slug)
    return {"id": lesson.id, "title": lesson.title}


@router.delete("/{course_id}/lessons/{lesson_id}")
async def delete_lesson(
    course_id: int,
    lesson_id: int,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    lesson = db.query(Lesson).filter(
        Lesson.id == lesson_id, Lesson.course_id == course_id,
    ).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if lesson.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    slug = lesson.course.slug
    db.delete(lesson)
    db.commit()

    _invalidate_course_caches(course_id, slug=slug)
    return SuccessResponse(message="Lesson deleted")


# ── TOPICS ────────────────────────────────────────────────────────────────────

@router.post("/{course_id}/topics", status_code=201)
async def create_topic(
    course_id: int,
    payload: TopicCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    lesson = db.query(Lesson).filter(
        Lesson.id == payload.lesson_id, Lesson.course_id == course_id,
    ).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if lesson.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    topic = Topic(
        title=payload.title, description=payload.description,
        order_index=payload.order_index, lesson_id=payload.lesson_id,
        course_id=course_id, duration_minutes=payload.duration_minutes,
        is_free_preview=payload.is_free_preview,
        slug=slugify(payload.title),
    )
    db.add(topic)
    db.commit()
    db.refresh(topic)

    _invalidate_course_caches(course_id, slug=lesson.course.slug)
    return {
        "id": topic.id, "title": topic.title,
        "order_index": topic.order_index,
        "is_free_preview": topic.is_free_preview,
        "duration_minutes": topic.duration_minutes,
    }


@router.put("/{course_id}/topics/{topic_id}")
async def update_topic(
    course_id: int,
    topic_id: int,
    payload: TopicUpdate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    topic = db.query(Topic).filter(
        Topic.id == topic_id, Topic.course_id == course_id,
    ).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    if topic.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(topic, k, v)
    db.commit()

    _invalidate_course_caches(course_id, slug=topic.course.slug)
    return {"id": topic.id, "title": topic.title}


@router.delete("/{course_id}/topics/{topic_id}")
async def delete_topic(
    course_id: int,
    topic_id: int,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    topic = db.query(Topic).filter(
        Topic.id == topic_id, Topic.course_id == course_id,
    ).first()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    if topic.course.creator_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")

    slug = topic.course.slug
    db.delete(topic)
    db.commit()

    _invalidate_course_caches(course_id, slug=slug)
    return SuccessResponse(message="Topic deleted")


# ── FEEDBACK ──────────────────────────────────────────────────────────────────

@router.post("/{course_id}/feedback")
async def submit_feedback(
    course_id: int,
    payload: FeedbackCreate,
    user: User = Depends(get_current_verified_user),
    db: Session = Depends(get_db),
):
    enrolled = db.query(Enrollment).filter(
        Enrollment.user_id == user.id,
        Enrollment.course_id == course_id,
    ).first()
    if not enrolled:
        raise HTTPException(
            status_code=403, detail="You must be enrolled to leave feedback"
        )

    course = db.query(Course).filter(Course.id == course_id).first()

    existing = db.query(Feedback).filter(
        Feedback.user_id == user.id, Feedback.course_id == course_id,
    ).first()
    if existing:
        existing.rating = payload.rating
        existing.comment = payload.comment
        db.commit()
        # Rating changed — cached avg_rating and feedbacks list are stale
        _invalidate_course_caches(course_id, slug=course.slug if course else None)
        return SuccessResponse(message="Feedback updated")

    db.add(Feedback(
        rating=payload.rating, comment=payload.comment,
        user_id=user.id, course_id=course_id,
    ))
    db.commit()

    # New feedback changes feedbacks list and avg_rating in the cached struct
    _invalidate_course_caches(course_id, slug=course.slug if course else None)
    return SuccessResponse(message="Feedback submitted")

