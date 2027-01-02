"""Enrolment tracking shared by admins and the people who publish courses/paths.

* how each learner enrolled (`source`: free, paid, admin, path) and how they take it (`learning_mode`:
  self_paced or instructor_led), for courses and for learning paths;
* one paginated, filterable listing used by the admin and creator screens;
* the instructor notification sent when someone enrols instructor-led, or upgrades to it later.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.models import Course, Enrollment, LearningPath, PathEnrollment, User
from app.models.payments import Payment, PaymentStatus
from app.services.notify import notify

MODES = ("self_paced", "instructor_led")
SOURCES = ("free", "paid", "admin", "path")


def _who(u: User) -> str:
    return u.name or u.username or u.email


def mark_instructor_led(db: Session, row, *, notify_student: bool = True) -> bool:
    """Switch an Enrollment/PathEnrollment to instructor-led. True when it changed (so callers notify once)."""
    if row.learning_mode == "instructor_led":
        return False
    row.learning_mode = "instructor_led"
    row.instructor_led_since = datetime.now(timezone.utc)
    return True


def announce_instructor_led(db: Session, student_id: int, *, course: Optional[Course] = None,
                            path: Optional[LearningPath] = None, upgraded: bool = False) -> None:
    """Tell the instructor(s) to reach out and agree a schedule, and tell the student what happens next."""
    student = db.query(User).filter(User.id == student_id).first()
    if not student or not (course or path):
        return
    item = course or path
    kind = "course" if course else "learning path"
    owner_id = course.creator_id if course else path.owner_id
    verb = "upgraded to instructor-led" if upgraded else "enrolled as instructor-led"
    link = "/creator/enrollments?mode=instructor_led" + (f"&course_id={course.id}" if course else f"&path_id={path.id}")
    if owner_id and owner_id != student.id:
        notify(db, owner_id, event="enrollment.instructor_led", kind="info",
               title="New instructor-led student",
               body=f'{_who(student)} {verb} on "{item.title}". Please reach out to agree a schedule that works for them, and make sure they are included in your sessions.',
               details=[(kind.capitalize(), item.title), ("Student", _who(student)), ("Email", student.email)],
               link=link, cta="View student", sms=f'Intellect: {_who(student)} joined "{item.title[:50]}" instructor-led. Please schedule a time with them.')
    notify(db, student.id, event="enrollment.instructor_led_confirmed", kind="success",
           title="Instructor-led support confirmed",
           body=f'You have instructor-led support on "{item.title}". Your instructor will contact you to agree a schedule; you can also message them on the platform.',
           details=[(kind.capitalize(), item.title)], link="/sessions", email=False)
    if path:
        # the instructors of the courses inside the path need to know too
        for c in path.courses:
            if c.creator_id and c.creator_id not in (owner_id, student.id):
                notify(db, c.creator_id, event="enrollment.instructor_led", kind="info", title="New instructor-led student",
                       body=f'{_who(student)} joined the learning path "{path.title}" instructor-led, which includes your course "{c.title}". Please include them in your schedule.',
                       details=[("Course", c.title), ("Path", path.title), ("Student", _who(student))],
                       link=f"/creator/enrollments?mode=instructor_led&course_id={c.id}", cta="View student")


# ── listing ────────────────────────────────────────────────────────────────

def _user_dict(u: Optional[User], uid: int) -> dict:
    if not u:
        return {"id": uid}
    return {"id": u.id, "name": u.name, "email": u.email, "username": u.username, "image": u.image}


def _like(term: str) -> str:
    return "%" + term.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _summary(q_base, model) -> dict:
    rows = dict(q_base.with_entities(model.learning_mode, func.count(model.id)).group_by(model.learning_mode).all())
    return {"total": sum(rows.values()), "instructor_led": rows.get("instructor_led", 0), "self_paced": rows.get("self_paced", 0)}


def _apply_common(q, model, *, user_id, status, learning_mode, source, search):
    if user_id:
        q = q.filter(model.user_id == user_id)
    if status:
        q = q.filter(model.status == status)
    if source:
        q = q.filter(model.source == source)
    if search:
        like = _like(search)
        q = q.filter(model.user_id.in_(db_user_ids(like)))
    return q


def db_user_ids(like: str):
    from sqlalchemy import select
    return select(User.id).where(or_(User.name.ilike(like, escape="\\"), User.email.ilike(like, escape="\\"), User.username.ilike(like, escape="\\")))


def list_course_enrollments(db: Session, *, creator_id: Optional[int] = None, course_id: Optional[int] = None,
                            user_id: Optional[int] = None, status: Optional[str] = None, learning_mode: Optional[str] = None,
                            source: Optional[str] = None, search: Optional[str] = None, page: int = 1, per_page: int = 20) -> dict:
    q = db.query(Enrollment).join(Course, Course.id == Enrollment.course_id)
    if creator_id is not None:
        q = q.filter(Course.creator_id == creator_id)
    if course_id:
        q = q.filter(Enrollment.course_id == course_id)
    q = _apply_common(q, Enrollment, user_id=user_id, status=status, learning_mode=None, source=source, search=search)
    summary = _summary(q, Enrollment)                       # counts ignore the mode filter so the chips stay meaningful
    if learning_mode:
        q = q.filter(Enrollment.learning_mode == learning_mode)
    total = q.count()
    rows = (q.options(joinedload(Enrollment.course).joinedload(Course.creator))
            .order_by(Enrollment.created_at.desc(), Enrollment.id.desc()).offset((page - 1) * per_page).limit(per_page).all())
    users = {u.id: u for u in db.query(User).filter(User.id.in_({e.user_id for e in rows} or [-1]))}
    return {
        "items": [{
            "id": e.id, "user": _user_dict(users.get(e.user_id), e.user_id),
            "course": {"id": e.course.id, "title": e.course.title, "slug": e.course.slug, "thumbnail": e.course.thumbnail,
                       "creator_name": e.course.creator.name if e.course.creator else None,
                       "instructor_led_fee": e.course.instructor_led_fee} if e.course else None,
            "status": getattr(e.status, "value", str(e.status)), "progress_pct": e.progress_pct,
            "completed_topics": e.completed_topics, "admin_assigned": e.admin_assigned,
            "learning_mode": e.learning_mode, "instructor_led_since": e.instructor_led_since,
            "source": e.source or ("admin" if e.admin_assigned else "path" if e.path_enrollment_id else None),
            "via_path": bool(e.path_enrollment_id), "created_at": e.created_at, "completed_at": e.completed_at,
            "topics_accessed_this_week": e.topics_accessed_this_week, "topics_accessed_this_month": e.topics_accessed_this_month,
        } for e in rows],
        "total": total, "page": page, "per_page": per_page, "pages": (total + per_page - 1) // per_page, "summary": summary,
    }


def list_path_enrollments(db: Session, *, creator_id: Optional[int] = None, path_id: Optional[int] = None,
                          user_id: Optional[int] = None, status: Optional[str] = None, learning_mode: Optional[str] = None,
                          source: Optional[str] = None, search: Optional[str] = None, page: int = 1, per_page: int = 20) -> dict:
    q = db.query(PathEnrollment).join(LearningPath, LearningPath.id == PathEnrollment.path_id)
    if creator_id is not None:
        q = q.filter(LearningPath.owner_id == creator_id)
    if path_id:
        q = q.filter(PathEnrollment.path_id == path_id)
    q = _apply_common(q, PathEnrollment, user_id=user_id, status=status, learning_mode=None, source=source, search=search)
    summary = _summary(q, PathEnrollment)
    if learning_mode:
        q = q.filter(PathEnrollment.learning_mode == learning_mode)
    total = q.count()
    rows = (q.options(joinedload(PathEnrollment.path)).order_by(PathEnrollment.created_at.desc(), PathEnrollment.id.desc())
            .offset((page - 1) * per_page).limit(per_page).all())
    users = {u.id: u for u in db.query(User).filter(User.id.in_({e.user_id for e in rows} or [-1]))}
    return {
        "items": [{
            "id": pe.id, "user": _user_dict(users.get(pe.user_id), pe.user_id),
            "path": {"id": pe.path.id, "title": pe.path.title, "slug": pe.path.slug, "thumbnail": pe.path.thumbnail,
                     "courses_count": len(pe.path.courses or []), "instructor_led_fee": pe.path.instructor_led_fee} if pe.path else None,
            "status": getattr(pe.status, "value", str(pe.status)), "progress_pct": pe.progress_pct,
            "learning_mode": pe.learning_mode, "instructor_led_since": pe.instructor_led_since, "source": pe.source,
            "created_at": pe.created_at, "completed_at": pe.completed_at,
        } for pe in rows],
        "total": total, "page": page, "per_page": per_page, "pages": (total + per_page - 1) // per_page, "summary": summary,
    }


# ── What a payment bought ────────────────────────────────────────────────────
PURCHASE_LABELS = {
    "enrolment_self_paced": "Enrolment · self-paced",
    "enrolment_instructor_led": "Enrolment + instructor-led",
    "instructor_led_upgrade": "Instructor-led added later",
    "unrecorded": "Enrolment (mode not recorded)",
}


def payment_purchase(p) -> dict:
    """Classify one payment from the facts stored with it. Payments made before the mode was stored are
    reported as 'unrecorded' rather than guessed."""
    meta = p.metadata_json or {}
    if not isinstance(meta, dict) or "instructor_led" not in meta:
        return {"purchase_type": "unrecorded", "purchase_label": PURCHASE_LABELS["unrecorded"],
                "instructor_led": None, "instructor_led_amount": None}
    led = bool(meta.get("instructor_led"))
    amt = float(meta.get("instructor_led_amount") or 0)
    kind = "instructor_led_upgrade" if (led and meta.get("upgrade")) else "enrolment_instructor_led" if led else "enrolment_self_paced"
    return {"purchase_type": kind, "purchase_label": PURCHASE_LABELS[kind], "instructor_led": led,
            "instructor_led_amount": amt if led else 0.0}


def infer_instructor_led_from_payments(db: Session, apply: bool = False) -> dict:
    """Best-effort repair for enrolments bought before the mode was stored.

    Only uses hard evidence: a successful one-time payment without stored mode whose amount is at least the
    item's fee plus its instructor-led fee (a self-paced sale can never reach that). Dry-run by default."""
    found = []
    pays = (db.query(Payment).filter(Payment.tx_status == PaymentStatus.successful)
            .filter(Payment.payment_type == "one_time").all())
    for p in pays:
        meta = p.metadata_json if isinstance(p.metadata_json, dict) else {}
        if "instructor_led" in meta:
            continue
        item = p.course if p.course_id else p.path
        ilt = float(getattr(item, "instructor_led_fee", 0) or 0) if item else 0
        fee = float(getattr(item, "fee", 0) or 0) if item else 0
        if ilt <= 0 or float(p.amount or 0) < fee + ilt:
            continue
        row = (db.query(Enrollment).filter(Enrollment.user_id == p.user_id, Enrollment.course_id == p.course_id).first()
               if p.course_id else
               db.query(PathEnrollment).filter(PathEnrollment.user_id == p.user_id, PathEnrollment.path_id == p.path_id).first())
        if row is None or row.learning_mode == "instructor_led":
            continue
        found.append({"payment_id": p.id, "user_id": p.user_id, "course_id": p.course_id, "path_id": p.path_id,
                      "amount": float(p.amount or 0), "expected_minimum": fee + ilt})
        if apply:
            mark_instructor_led(db, row)
            row.instructor_led_since = p.created_at
            meta = dict(meta); meta.update({"instructor_led": True, "instructor_led_amount": ilt, "inferred": True})
            p.metadata_json = meta
    if apply:
        db.commit()
    return {"applied": apply, "count": len(found), "items": found}
