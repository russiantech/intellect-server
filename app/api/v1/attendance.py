"""
# app/api/v1/attendance.py
# ========================
# Schedule and attendance routes.  All routes prefixed /attendance.

app/api/v1/attendance.py  v2
========================
• Schedule read caching with per-course / per-schedule keys
• Invalidation on all schedule mutations
• N+1 eliminated in attendance summary via bulk aggregation

"""

from __future__ import annotations

import logging
import os
import secrets
import uuid
import string
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from app.schemas.courses import normalize_web_url, safe_web_url
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, or_

from app.api.deps.auth import (
    get_current_user,
    require_tutor_or_admin,
    require_creator_or_admin,
)
from app.db.database import get_db
from app.enums import AttendanceStatus
from app.models import Course, Enrollment, User, LearningPath
from app.models.payments import PathEnrollment
from app.models.misc import Notification
from app.models.association_tables import schedule_invitees
from app.core.entitlements import require_feature
from app.models.quizzes import AttendanceCheckInCode, AttendanceRecord, Schedule
from app.schemas.projects import AttendanceMarkRequest, AttendanceSelfCheckIn
from app.core.performance.cache_config import cache
from app.utils.helpers import _to_cacheable

router = APIRouter(prefix="/attendance", tags=["Attendance"])
logger = logging.getLogger(__name__)

_CODE_CHARS = string.ascii_uppercase + string.digits


_AUDIENCES = ("enrolled", "all", "selected")


class ScheduleCreate(BaseModel):
    title:           str
    description:     Optional[str]      = None
    course_id:       Optional[int]      = None
    tutor_id:        Optional[int]      = None
    start_time:      datetime
    end_time:        datetime
    meeting_link:    Optional[str]      = None
    recording_url:   Optional[str]      = None
    in_app:          bool               = False   # premium: host inside Intellect
    is_recurring:    bool               = False
    recurrence_rule: Optional[str]      = None
    path_id:         Optional[int]      = None
    audience:        Optional[str]      = None   # enrolled | all | selected (default: enrolled if tied to a course/path, else all)
    recording_visible: bool             = True
    invitee_ids:     list[int]          = []
    invitee_usernames: list[str]        = []   # convenience: resolved to ids

    @field_validator("audience")
    @classmethod
    def _aud(cls, v):
        if v is not None and v not in _AUDIENCES:
            raise ValueError("audience must be enrolled, all or selected")
        return v

    @field_validator("meeting_link", "recording_url", mode="before")
    @classmethod
    def _clean_url(cls, v):
        return normalize_web_url(v)


class ScheduleUpdate(BaseModel):
    title:           Optional[str]      = None
    description:     Optional[str]      = None
    start_time:      Optional[datetime] = None
    end_time:        Optional[datetime] = None
    meeting_link:    Optional[str]      = None
    recording_url:   Optional[str]      = None
    is_recurring:    Optional[bool]     = None
    recurrence_rule: Optional[str]      = None
    audience:        Optional[str]      = None
    recording_visible: Optional[bool]   = None
    invitee_ids:     Optional[list[int]] = None
    invitee_usernames: Optional[list[str]] = None

    @field_validator("audience")
    @classmethod
    def _aud(cls, v):
        if v is not None and v not in _AUDIENCES:
            raise ValueError("audience must be enrolled, all or selected")
        return v

    @field_validator("meeting_link", "recording_url", mode="before")
    @classmethod
    def _clean_url(cls, v):
        return normalize_web_url(v)


def _serialize_schedule(s: Schedule) -> dict:
    return {
        "id":             s.id,
        "title":          s.title,
        "description":    s.description,
        "course_id":      s.course_id,
        "course_title":   s.course.title if s.course else None,
        "course_slug":    s.course.slug if s.course else None,
        "path_id":        s.path_id,
        "path_title":     s.path.title if s.path else None,
        "tutor_id":       s.tutor_id,
        "created_by_id":  s.created_by_id,
        "audience":       s.audience or "enrolled",
        "recording_visible": bool(s.recording_visible),
        "start_time":     s.start_time,
        "end_time":       s.end_time,
        "meeting_link":   safe_web_url(s.meeting_link),
        "recording_url":  safe_web_url(s.recording_url),
        "link_invalid":   bool(s.meeting_link and not safe_web_url(s.meeting_link)),
        "in_app":         bool(s.room_name),   # room name itself is never listed
        "is_recurring":   s.is_recurring,
        "recurrence_rule": s.recurrence_rule,
        "created_at":     s.created_at,
    }


def _serialize_record(r: AttendanceRecord) -> dict:
    return {
        "id":            r.id,
        "schedule_id":   r.schedule_id,
        "user_id":       r.user_id,
        "status":        r.status,
        "check_in_time": r.check_in_time,
        "note":          r.note,
        "marked_by_id":  r.marked_by_id,
        "created_at":    r.created_at,
    }


def _is_schedule_staff(schedule: Schedule, user: User, db: Session) -> bool:
    """Admins, the assigned tutor, whoever created it, the course creator, the path owner."""
    if user.is_admin():
        return True
    if schedule.tutor_id == user.id or schedule.created_by_id == user.id:
        return True
    if schedule.course_id:
        course = db.query(Course).filter(Course.id == schedule.course_id).first()
        if course and course.creator_id == user.id:
            return True
    if schedule.path_id:
        path = db.query(LearningPath).filter(LearningPath.id == schedule.path_id).first()
        if path and path.owner_id == user.id:
            return True
    return False


def _is_invitee(s: Schedule, user: User, db: Session) -> bool:
    return db.query(schedule_invitees.c.user_id).filter(
        schedule_invitees.c.schedule_id == s.id, schedule_invitees.c.user_id == user.id).first() is not None


def _is_enrolled_in_scope(s: Schedule, user: User, db: Session) -> bool:
    if s.course_id and db.query(Enrollment.id).filter(
            Enrollment.user_id == user.id, Enrollment.course_id == s.course_id).first():
        return True
    if s.path_id and db.query(PathEnrollment.id).filter(
            PathEnrollment.user_id == user.id, PathEnrollment.path_id == s.path_id).first():
        return True
    return False


def _can_access(s: Schedule, user: User, db: Session) -> bool:
    """May this user see the join link / recording of the session?"""
    if _is_schedule_staff(s, user, db) or _is_invitee(s, user, db):
        return True
    aud = s.audience or "enrolled"
    if aud == "all":
        return True
    if aud == "enrolled":
        return _is_enrolled_in_scope(s, user, db)
    return False


def _present(s: Schedule, staff: bool, accessible: bool) -> dict:
    d = _serialize_schedule(s)
    d["can_manage"] = staff
    if not accessible:
        d["meeting_link"] = None
        d["recording_url"] = None
    elif not staff and not s.recording_visible:
        d["recording_url"] = None
    return d


def _roster_ids(s: Schedule, db: Session) -> Optional[set]:
    """User ids who belong to the session's audience. None means 'anyone' (audience=all)."""
    if s.audience == "all":
        return None
    ids = {r[0] for r in db.query(schedule_invitees.c.user_id).filter(schedule_invitees.c.schedule_id == s.id)}
    if (s.audience or "enrolled") == "enrolled":
        if s.course_id:
            ids |= {r[0] for r in db.query(Enrollment.user_id).filter(Enrollment.course_id == s.course_id)}
        if s.path_id:
            ids |= {r[0] for r in db.query(PathEnrollment.user_id).filter(PathEnrollment.path_id == s.path_id)}
    return ids


def _resolve_invitees(db: Session, ids, usernames) -> list:
    out = set(ids or [])
    names = [u.strip().lstrip('@') for u in (usernames or []) if u and u.strip()]
    if names:
        found = {r.username.lower(): r.id for r in db.query(User.id, User.username).filter(User.username.in_(names))}
        missing = [n for n in names if n.lower() not in found and n not in found]
        if missing:
            raise HTTPException(400, f"Unknown username(s): {', '.join(missing[:5])}")
        out |= {r.id for r in db.query(User.id).filter(User.username.in_(names))}
    return sorted(out)


def _set_invitees(db: Session, s: Schedule, ids: list) -> None:
    ids = sorted({int(i) for i in ids})
    valid = [r[0] for r in db.query(User.id).filter(User.id.in_(ids))] if ids else []
    db.execute(schedule_invitees.delete().where(schedule_invitees.c.schedule_id == s.id))
    if valid:
        db.execute(schedule_invitees.insert(), [{"schedule_id": s.id, "user_id": i} for i in valid])


def _inform(db: Session, s: Schedule, ids, *, title: str) -> None:
    """Best-effort in-app notice to the audience (capped so a huge course can't stall the request)."""
    try:
        targets = list(ids or [])[:500]
        for uid in targets:
            db.add(Notification(user_id=uid, title=title, body=s.title, link="/sessions"))
        db.commit()
    except Exception:  # never fail the schedule because a notice failed
        db.rollback()
        logger.exception("schedule notification failed")


def _make_code() -> str:
    return "".join(secrets.choice(_CODE_CHARS) for _ in range(6))


def _invalidate_schedule_caches(schedule: Schedule):
    cache.invalidate(f"attendance:schedule:{schedule.id}")
    if schedule.course_id:
        cache.invalidate(f"attendance:schedules:{schedule.course_id}")


# ══════════════════════════════════════════════════════════════════
#  Student Routes
# ══════════════════════════════════════════════════════════════════

@router.get("/schedule/{schedule_id}", summary="Get schedule detail")
async def get_schedule(
    schedule_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s:
        raise HTTPException(404, "Schedule not found")
    staff = _is_schedule_staff(s, user, db)
    accessible = staff or _can_access(s, user, db)
    if s.audience == "selected" and not accessible:
        raise HTTPException(404, "Schedule not found")   # invite-only sessions don't reveal themselves
    d = _present(s, staff, accessible)
    if staff:
        rows = db.query(User.id, User.name, User.username).join(
            schedule_invitees, schedule_invitees.c.user_id == User.id
        ).filter(schedule_invitees.c.schedule_id == s.id).order_by(User.name).limit(1000).all()
        d["invitees"] = [{"id": r.id, "name": r.name, "username": r.username} for r in rows]
    return d


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@router.get("/invitable", summary="People a session can be opened to (staff only)")
async def invitable_people(
    course_id: Optional[int] = None,
    path_id: Optional[int] = None,
    q: str = "",
    limit: int = 50,
    user: User  = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    """Course/path scope: learners enrolled there. Standalone: search any active user by name/username/email."""
    limit = max(1, min(limit, 200))
    query = db.query(User.id, User.name, User.username)
    if course_id:
        c = db.query(Course).filter(Course.id == course_id).first()
        if not c:
            raise HTTPException(404, "Course not found")
        if not user.is_admin() and c.creator_id != user.id:
            raise HTTPException(403, "Access denied")
        query = query.filter(User.id.in_(db.query(Enrollment.user_id).filter(Enrollment.course_id == course_id)))
    elif path_id:
        p = db.query(LearningPath).filter(LearningPath.id == path_id).first()
        if not p:
            raise HTTPException(404, "Path not found")
        if not user.is_admin() and p.owner_id != user.id:
            raise HTTPException(403, "Access denied")
        query = query.filter(User.id.in_(db.query(PathEnrollment.user_id).filter(PathEnrollment.path_id == path_id)))
    else:
        if len((q or "").strip()) < 2:
            return {"items": [], "total": 0, "scope": "search"}
        query = query.filter(User.is_active == True, User.is_deleted == False)  # noqa: E712
    term = (q or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(User.name.ilike(like), User.username.ilike(like), User.email.ilike(like)))
    total = query.count()
    rows = query.order_by(User.name).limit(limit).all()
    return {"items": [{"id": r.id, "name": r.name, "username": r.username} for r in rows],
            "total": total, "scope": "enrolled" if (course_id or path_id) else "search"}


@router.get("/schedules/{schedule_id}/room", summary="Join info for an in-app live session")
async def live_room(
    schedule_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Returns the embeddable room for an in-app session. Only staff of the session and
    learners enrolled in its course may fetch it (the room name acts as the secret).
    """
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s or not s.room_name:
        raise HTTPException(404, "Live room not found")

    staff = _is_schedule_staff(s, user, db)
    if not staff and not _can_access(s, user, db):
        raise HTTPException(403, "You don't have access to this session")

    from app.services.live_rooms import build_room
    cfg = build_room(room=s.room_name, user_id=user.id, display_name=user.name or user.username,
                     moderator=staff, end_time=s.end_time)
    public_url = f"https://{cfg['domain']}/{s.room_name}" if cfg["mode"] != "jaas" else None
    return {
        "provider": "jitsi",
        **cfg,
        "url": public_url,
        "display_name": user.name or user.username,
        "is_moderator": staff,
        "title": s.title,
        "start_time": s.start_time,
        "end_time": s.end_time,
        "recording_url": safe_web_url(s.recording_url) if staff else None,
    }


class RecordingLink(BaseModel):
    url: str

    @field_validator("url", mode="before")
    @classmethod
    def _clean(cls, v):
        v = normalize_web_url(v)
        if not v:
            raise ValueError("A valid http(s) recording link is required")
        return v


@router.post("/schedules/{schedule_id}/recording", summary="Save the recording link of a session (staff)")
async def save_recording_link(
    schedule_id: int,
    payload: RecordingLink,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Called automatically from the live room when the provider reports a recording link, or by hand."""
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s:
        raise HTTPException(404, "Session not found")
    if not (user.is_admin() or _is_schedule_staff(s, user, db)):
        raise HTTPException(403, "Only the session host can save a recording")
    s.recording_url = payload.url
    db.commit()
    if s.course_id:
        cache.invalidate(f"attendance:schedules:{s.course_id}")
    return {"ok": True, "recording_url": s.recording_url}


@router.post("/check-in", summary="Self check-in using OTP code")
async def self_check_in(
    payload: AttendanceSelfCheckIn,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)

    code_row = db.query(AttendanceCheckInCode).filter(
        AttendanceCheckInCode.code          == payload.check_in_code.upper().strip(),
        AttendanceCheckInCode.schedule_id   == payload.schedule_id,
        AttendanceCheckInCode.is_active     == True,
    ).first()

    if not code_row:
        raise HTTPException(400, "Invalid or expired check-in code.")
    if now > code_row.expires_at:
        code_row.is_active = False
        db.commit()
        raise HTTPException(400, "Check-in code has expired.")

    schedule = db.query(Schedule).filter(Schedule.id == payload.schedule_id).first()
    if not schedule:
        raise HTTPException(404, "Schedule not found")

    late_threshold = schedule.start_time + timedelta(minutes=15)
    status = AttendanceStatus.late if now > late_threshold else AttendanceStatus.present

    existing = db.query(AttendanceRecord).filter(
        AttendanceRecord.schedule_id == payload.schedule_id,
        AttendanceRecord.user_id     == user.id,
    ).first()

    if existing:
        existing.status        = status
        existing.check_in_time = now
        record = existing
    else:
        record = AttendanceRecord(
            schedule_id=payload.schedule_id,
            user_id=user.id,
            status=status,
            check_in_time=now,
        )
        db.add(record)

    db.commit()
    db.refresh(record)
    return _serialize_record(record)


@router.get("/my", summary="My attendance records")
async def my_attendance(
    course_id:   Optional[int] = None,
    schedule_id: Optional[int] = None,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(AttendanceRecord).filter(AttendanceRecord.user_id == user.id)
    if schedule_id:
        q = q.filter(AttendanceRecord.schedule_id == schedule_id)
    if course_id:
        q = q.join(Schedule, AttendanceRecord.schedule_id == Schedule.id).filter(
            Schedule.course_id == course_id
        )
    records = q.order_by(AttendanceRecord.check_in_time.desc()).all()
    return [_serialize_record(r) for r in records]


# ══════════════════════════════════════════════════════════════════
#  Tutor / Admin Routes
# ══════════════════════════════════════════════════════════════════

@router.post("/schedule/{schedule_id}/mark",
             summary="Bulk-mark attendance (tutor/admin)")
async def mark_attendance(
    schedule_id: int,
    payload: AttendanceMarkRequest,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    schedule = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(schedule, user, db):
        raise HTTPException(403, "Access denied")

    now     = datetime.now(timezone.utc)
    results = []
    allowed = _roster_ids(schedule, db)
    valid_status = {e.value for e in AttendanceStatus}
    for item in payload.records:
        if item.status not in valid_status:
            raise HTTPException(422, f"Invalid status '{item.status}'")
        if allowed is not None and item.user_id not in allowed:
            raise HTTPException(400, f"User {item.user_id} is not part of this session's audience")
        existing = db.query(AttendanceRecord).filter(
            AttendanceRecord.schedule_id == schedule_id,
            AttendanceRecord.user_id     == item.user_id,
        ).first()
        if existing:
            existing.status       = item.status
            existing.note         = item.note
            existing.marked_by_id = user.id
            if item.status == AttendanceStatus.present and not existing.check_in_time:
                existing.check_in_time = now
            results.append(existing)
        else:
            rec = AttendanceRecord(
                schedule_id=schedule_id,
                user_id=item.user_id,
                status=item.status,
                note=item.note,
                marked_by_id=user.id,
                check_in_time=now if item.status == AttendanceStatus.present else None,
            )
            db.add(rec)
            results.append(rec)

    db.commit()
    for r in results:
        db.refresh(r)
    return [_serialize_record(r) for r in results]


@router.get("/schedule/{schedule_id}/roster",
            summary="Audience of a session with current attendance (tutor/admin)")
async def get_schedule_roster(
    schedule_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(s, user, db):
        raise HTTPException(403, "Access denied")
    records = {r.user_id: r for r in db.query(AttendanceRecord).filter(AttendanceRecord.schedule_id == s.id)}
    ids = _roster_ids(s, db)
    ids = set(records) if ids is None else ids | set(records)
    users = db.query(User).filter(User.id.in_(ids)).order_by(User.name).limit(1000).all() if ids else []
    return {
        "schedule": _serialize_schedule(s),
        "audience_open": s.audience == "all",
        "students": [{
            "id": u.id, "name": u.name, "username": u.username,
            "status": records[u.id].status if u.id in records else None,
            "note": records[u.id].note if u.id in records else None,
        } for u in users],
    }


@router.get("/schedule/{schedule_id}/records",
            summary="List attendance for a session (tutor/admin)")
async def get_schedule_records(
    schedule_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    schedule = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(schedule, user, db):
        raise HTTPException(403, "Access denied")

    records = (
        db.query(AttendanceRecord)
        .filter(AttendanceRecord.schedule_id == schedule_id)
        .order_by(AttendanceRecord.user_id)
        .all()
    )
    return [_serialize_record(r) for r in records]


@router.post("/schedule/{schedule_id}/code",
             summary="Generate OTP check-in code (tutor/admin)")
async def generate_checkin_code(
    schedule_id: int,
    ttl_minutes: int = 30,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    schedule = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(schedule, user, db):
        raise HTTPException(403, "Access denied")

    db.query(AttendanceCheckInCode).filter(
        AttendanceCheckInCode.schedule_id == schedule_id,
        AttendanceCheckInCode.is_active   == True,
    ).update({"is_active": False})
    db.flush()

    for _ in range(5):
        code = _make_code()
        if not db.query(AttendanceCheckInCode).filter(
            AttendanceCheckInCode.code == code
        ).first():
            break

    now        = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=max(1, ttl_minutes))

    code_row = AttendanceCheckInCode(
        code=code,
        schedule_id=schedule_id,
        expires_at=expires_at,
        is_active=True,
    )
    db.add(code_row)
    db.commit()
    db.refresh(code_row)
    return {
        "code":        code_row.code,
        "schedule_id": schedule_id,
        "expires_at":  expires_at,
        "ttl_minutes": ttl_minutes,
    }


@router.get("/course/{course_id}/summary",
            summary="Per-student attendance summary for a course (tutor/admin)")
async def course_attendance_summary(
    course_id: int,
    user: User  = Depends(require_tutor_or_admin),
    db: Session = Depends(get_db),
):
    schedules    = db.query(Schedule).filter(Schedule.course_id == course_id).all()
    schedule_ids = [s.id for s in schedules]
    if not schedule_ids:
        return {"course_id": course_id, "total_sessions": 0, "records": []}

    # Bulk aggregation in one query instead of loading all records
    rows = (
        db.query(
            AttendanceRecord.user_id,
            AttendanceRecord.status,
            func.count(AttendanceRecord.id).label("cnt")
        )
        .filter(AttendanceRecord.schedule_id.in_(schedule_ids))
        .group_by(AttendanceRecord.user_id, AttendanceRecord.status)
        .all()
    )

    by_user: dict = defaultdict(lambda: {
        "present": 0, "late": 0, "absent": 0, "excused": 0
    })
    for row in rows:
        by_user[row.user_id][row.status] += row.cnt

    total = len(schedule_ids)
    summary = [
        {
            "user_id":        uid,
            "present":        counts["present"],
            "late":           counts["late"],
            "absent":         counts["absent"],
            "excused":        counts["excused"],
            "total_sessions": total,
            "attendance_pct": round(
                (counts["present"] + counts["late"]) / total * 100, 1
            ) if total else 0.0,
        }
        for uid, counts in by_user.items()
    ]
    return {"course_id": course_id, "total_sessions": total, "records": summary}


# ══════════════════════════════════════════════════════════════════
#  Creator / Admin CRUD — Schedules
# ══════════════════════════════════════════════════════════════════

@router.get("/course/{course_id}/schedules",
            summary="List schedules for a course")
async def list_course_schedules(
    course_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cache_key = f"attendance:schedules:{course_id}"
    result = cache.get(cache_key)
    if result is None:
        schedules = (
            db.query(Schedule)
            .filter(Schedule.course_id == course_id)
            .order_by(Schedule.start_time)
            .all()
        )
        result = _to_cacheable([_serialize_schedule(s) for s in schedules])
        cache.set(cache_key, result, ttl=300)

    # Join/recording links are course content. The cached list is user-independent, so access
    # filtering happens per request, after the cache.
    course = db.query(Course).filter(Course.id == course_id).first()
    staff = user.is_admin() or bool(course and course.creator_id == user.id) or any(
        r.get("tutor_id") == user.id or r.get("created_by_id") == user.id for r in result
    )
    if staff:
        return result
    enrolled = db.query(Enrollment.id).filter(
        Enrollment.user_id == user.id, Enrollment.course_id == course_id).first() is not None
    invited = {r[0] for r in db.query(schedule_invitees.c.schedule_id).filter(
        schedule_invitees.c.user_id == user.id)}
    out = []
    for r in result:
        aud = r.get("audience") or "enrolled"
        ok = r["id"] in invited or aud == "all" or (aud == "enrolled" and enrolled)
        if aud == "selected" and not ok:
            continue
        row = dict(r) if ok else {**r, "meeting_link": None, "recording_url": None}
        if ok and not r.get("recording_visible", True):
            row["recording_url"] = None
        out.append(row)
    return out


@router.get("/path/{path_id}/schedules", summary="List schedules for a learning path")
async def list_path_schedules(
    path_id: int,
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.query(Schedule).filter(Schedule.path_id == path_id).order_by(Schedule.start_time).all()
    out = []
    for s in rows:
        staff = _is_schedule_staff(s, user, db)
        ok = staff or _can_access(s, user, db)
        if s.audience == "selected" and not ok:
            continue
        out.append(_present(s, staff, ok))
    return _to_cacheable(out)


@router.get("/sessions/mine", summary="Every session I can see: upcoming and past (history + recordings)")
async def my_sessions(
    user: User  = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    course_ids = [r[0] for r in db.query(Enrollment.course_id).filter(Enrollment.user_id == user.id)]
    path_ids = [r[0] for r in db.query(PathEnrollment.path_id).filter(PathEnrollment.user_id == user.id)]
    invited = [r[0] for r in db.query(schedule_invitees.c.schedule_id).filter(schedule_invitees.c.user_id == user.id)]
    conds = [Schedule.audience == "all", Schedule.created_by_id == user.id, Schedule.tutor_id == user.id]
    if invited:
        conds.append(Schedule.id.in_(invited))
    if course_ids:
        conds.append((Schedule.audience == "enrolled") & Schedule.course_id.in_(course_ids))
    if path_ids:
        conds.append((Schedule.audience == "enrolled") & Schedule.path_id.in_(path_ids))
    q = db.query(Schedule)
    if not user.is_admin():
        q = q.filter(or_(*conds))
    rows = q.order_by(Schedule.start_time.desc()).limit(300).all()
    out = []
    for s in rows:
        staff = _is_schedule_staff(s, user, db)
        out.append(_present(s, staff, True))
    return _to_cacheable(out)


@router.post("/schedules", status_code=201,
             summary="Create schedule (creator/admin)")
async def create_schedule(
    payload: ScheduleCreate,
    user: User  = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    if payload.course_id:
        course = db.query(Course).filter(Course.id == payload.course_id).first()
        if not course:
            raise HTTPException(404, "Course not found")
        if not user.is_admin() and course.creator_id != user.id:
            raise HTTPException(403, "Access denied")
    if payload.path_id:
        path = db.query(LearningPath).filter(LearningPath.id == payload.path_id).first()
        if not path:
            raise HTTPException(404, "Learning path not found")
        if not user.is_admin() and path.owner_id != user.id:
            raise HTTPException(403, "Access denied")
    if _utc(payload.end_time) <= _utc(payload.start_time):
        raise HTTPException(400, "End time must be after the start time")
    audience = payload.audience or ("enrolled" if (payload.course_id or payload.path_id) else "all")
    if audience == "enrolled" and not (payload.course_id or payload.path_id):
        raise HTTPException(400, "A standalone session must be open to everyone or to selected people")
    invitee_ids = _resolve_invitees(db, payload.invitee_ids, payload.invitee_usernames)
    if audience == "selected" and not invitee_ids:
        raise HTTPException(400, "Choose at least one invitee")

    room_name = None
    if payload.in_app:
        require_feature(user, "live_sessions")
        room_name = f"intellect-{uuid.uuid4().hex[:20]}"

    s = Schedule(
        room_name=room_name,
        title=payload.title,
        description=payload.description,
        course_id=payload.course_id,
        tutor_id=payload.tutor_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        meeting_link=payload.meeting_link,
        recording_url=payload.recording_url,
        is_recurring=payload.is_recurring,
        recurrence_rule=payload.recurrence_rule,
        path_id=payload.path_id,
        created_by_id=user.id,
        audience=audience,
        recording_visible=payload.recording_visible,
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    if invitee_ids:
        _set_invitees(db, s, invitee_ids)
        db.commit()

    if payload.course_id:
        cache.invalidate(f"attendance:schedules:{payload.course_id}")

    audience_ids = _roster_ids(s, db)
    if audience_ids:
        _inform(db, s, audience_ids - {user.id}, title="New live session scheduled")

    return _serialize_schedule(s)


@router.put("/schedules/{schedule_id}",
            summary="Update schedule (creator/admin)")
async def update_schedule(
    schedule_id: int,
    payload: ScheduleUpdate,
    user: User  = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(s, user, db):
        raise HTTPException(403, "Access denied")
    data = payload.model_dump(exclude_none=True)
    ids_in = data.pop("invitee_ids", None)
    names_in = data.pop("invitee_usernames", None)
    invitees = _resolve_invitees(db, ids_in, names_in) if (ids_in is not None or names_in is not None) else None
    for k, v in data.items():
        setattr(s, k, v)
    if _utc(s.end_time) <= _utc(s.start_time):
        db.rollback()
        raise HTTPException(400, "End time must be after the start time")
    if s.audience == "enrolled" and not (s.course_id or s.path_id):
        db.rollback()
        raise HTTPException(400, "A standalone session must be open to everyone or to selected people")
    if invitees is not None:
        _set_invitees(db, s, invitees)
    db.commit()

    _invalidate_schedule_caches(s)
    return _serialize_schedule(s)


@router.delete("/schedules/{schedule_id}",
               summary="Delete schedule (creator/admin)")
async def delete_schedule(
    schedule_id: int,
    user: User  = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    s = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not s:
        raise HTTPException(404, "Schedule not found")
    if not _is_schedule_staff(s, user, db):
        raise HTTPException(403, "Access denied")
    db.delete(s)
    db.commit()
    _invalidate_schedule_caches(s)
    return {"message": "Schedule deleted"}

