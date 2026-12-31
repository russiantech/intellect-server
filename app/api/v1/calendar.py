"""
app/api/v1/calendar.py
======================
Configurable calendar.

* Instructors (creators, approved tutors, admins) add events: classes, office hours, deadlines, exams,
  activities … optionally tied to a course and lesson, one-off or recurring.
* Everyone gets ONE merged feed (`GET /calendar`): calendar events they may see + live sessions from
  `schedules` (join/attendance stay on the session page) + assessment due dates of their courses.
* `GET /calendar/export.ics` for Google/Apple/Outlook.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.api.deps.auth import get_current_user
from app.api.v1.attendance import _is_schedule_staff
from app.api.v1.lesson_assessments import _can_manage_course, _tutor_course_ids
from app.db.database import get_db
from app.models import Course, Enrollment, Lesson, User
from app.models.association_tables import schedule_invitees
from app.models.calendar import CalendarEvent
from app.models.payments import EnrollmentStatus, PathEnrollment
from app.models.quizzes import LessonAssessment, Schedule
from app.schemas.courses import normalize_web_url, safe_web_url

router = APIRouter(prefix="/calendar", tags=["Calendar"])
logger = logging.getLogger(__name__)

EVENT_TYPES = ("class", "office_hours", "deadline", "exam", "activity", "announcement", "other")
AUDIENCES = ("enrolled", "public", "private")
RECURRENCES = ("none", "daily", "weekly", "biweekly", "monthly")
MAX_WINDOW_DAYS = 400
MAX_OCCURRENCES = 800


# ══════════════════════════════════════════════════════════════════
#  Schemas
# ══════════════════════════════════════════════════════════════════

def _zone(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


class EventPayload(BaseModel):
    title:       str = Field(min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=5000)
    event_type:  str = "class"
    starts_at:   datetime
    ends_at:     Optional[datetime] = None
    all_day:     bool = False
    timezone:    str = "UTC"
    location:    Optional[str] = Field(default=None, max_length=255)
    url:         Optional[str] = None
    color:       Optional[str] = None
    audience:    str = "enrolled"
    course_id:   Optional[int] = None
    lesson_id:   Optional[int] = None
    recurrence:  str = "none"
    recurrence_days:  Optional[List[int]] = None
    recurrence_until: Optional[datetime] = None

    @field_validator("title")
    @classmethod
    def _title(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("Title is required")
        return v

    @field_validator("event_type")
    @classmethod
    def _type(cls, v):
        if v not in EVENT_TYPES:
            raise ValueError(f"event_type must be one of {', '.join(EVENT_TYPES)}")
        return v

    @field_validator("audience")
    @classmethod
    def _aud(cls, v):
        if v not in AUDIENCES:
            raise ValueError("audience must be enrolled, public or private")
        return v

    @field_validator("recurrence")
    @classmethod
    def _rec(cls, v):
        if v not in RECURRENCES:
            raise ValueError(f"recurrence must be one of {', '.join(RECURRENCES)}")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v):
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("Unknown time zone")
        return v

    @field_validator("color")
    @classmethod
    def _color(cls, v):
        if v in (None, ""):
            return None
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            raise ValueError("color must look like #5826ee")
        return v

    @field_validator("url", mode="before")
    @classmethod
    def _url(cls, v):
        return normalize_web_url(v) if v else None

    @field_validator("recurrence_days")
    @classmethod
    def _days(cls, v):
        if v is None:
            return v
        if any((not isinstance(d, int)) or d < 0 or d > 6 for d in v):
            raise ValueError("recurrence_days must be weekday numbers 0 (Mon) – 6 (Sun)")
        return sorted(set(v))

    @model_validator(mode="after")
    def _cross(self):
        tz = _zone(self.timezone)
        self.starts_at = _to_utc(self.starts_at, tz)
        if self.ends_at is not None:
            self.ends_at = _to_utc(self.ends_at, tz)
            if self.ends_at < self.starts_at:
                raise ValueError("The end must not be before the start")
        if self.recurrence_until is not None:
            self.recurrence_until = _to_utc(self.recurrence_until, tz)
            if self.recurrence_until < self.starts_at:
                raise ValueError("'Repeat until' must be after the start")
        if self.audience == "enrolled" and not self.course_id:
            raise ValueError("Choose a course for events shown to enrolled students (or make it public / private)")
        if self.lesson_id and not self.course_id:
            raise ValueError("A lesson needs its course")
        if self.recurrence not in ("weekly", "biweekly"):
            self.recurrence_days = None
        return self


def _to_utc(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ══════════════════════════════════════════════════════════════════
#  Recurrence expansion
# ══════════════════════════════════════════════════════════════════

def _occurrences(ev: CalendarEvent, win_start: datetime, win_end: datetime):
    """Yield (start, end|None) in UTC for every occurrence overlapping [win_start, win_end)."""
    start = _aware(ev.starts_at)
    end = _aware(ev.ends_at)
    dur = (end - start) if end else None

    def overlaps(s, e):
        return s < win_end and (e or s) >= win_start

    if ev.recurrence == "none":
        if overlaps(start, end):
            yield start, end
        return

    tz = _zone(ev.timezone)
    local0 = start.astimezone(tz)
    base_day = local0.date()
    until = _aware(ev.recurrence_until)
    last_day = min(until.astimezone(tz).date() if until else date.max,
                   (win_end.astimezone(tz).date()))
    first_day = max(base_day, (win_start - (dur or timedelta())).astimezone(tz).date() - timedelta(days=1))
    days = [int(x) for x in ev.recurrence_days.split(",") if x != ""] if ev.recurrence_days else [local0.weekday()]
    base_monday = base_day - timedelta(days=base_day.weekday())

    d, produced = first_day, 0
    while d <= last_day and produced < MAX_OCCURRENCES:
        ok = False
        if ev.recurrence == "daily":
            ok = True
        elif ev.recurrence == "weekly":
            ok = d.weekday() in days
        elif ev.recurrence == "biweekly":
            ok = d.weekday() in days and (((d - base_monday).days // 7) % 2 == 0)
        elif ev.recurrence == "monthly":
            ok = d.day == base_day.day
        if ok:
            s = datetime.combine(d, local0.timetz().replace(tzinfo=None), tzinfo=tz).astimezone(timezone.utc)
            e = (s + dur) if dur is not None else None
            if s >= start and overlaps(s, e):
                produced += 1
                yield s, e
        d += timedelta(days=1)


# ══════════════════════════════════════════════════════════════════
#  Access helpers
# ══════════════════════════════════════════════════════════════════

def _is_instructor(user: User) -> bool:
    return user.is_admin() or any(user.has_role(r) for r in ("creator", "tutor", "instructor"))


def _require_instructor(user: User = Depends(get_current_user)) -> User:
    if not _is_instructor(user):
        raise HTTPException(403, "Only instructors can manage calendar events")
    return user


def _can_manage_event(ev: CalendarEvent, user: User, db: Session) -> bool:
    if user.is_admin() or ev.created_by_id == user.id:
        return True
    return bool(ev.course_id and _can_manage_course(ev.course_id, user, db))


def _check_scope(p: EventPayload, user: User, db: Session) -> None:
    if p.course_id:
        course = db.query(Course).filter(Course.id == p.course_id).first()
        if not course:
            raise HTTPException(404, "Course not found")
        if not _can_manage_course(p.course_id, user, db):
            raise HTTPException(403, "You can only add events to your own courses")
    if p.lesson_id:
        lesson = db.query(Lesson).filter(Lesson.id == p.lesson_id).first()
        if not lesson or lesson.course_id != p.course_id:
            raise HTTPException(422, "That lesson does not belong to the chosen course")
    if p.audience == "public" and not (user.is_admin() or user.has_role("creator")):
        raise HTTPException(403, "Only creators and admins can publish public events")


def _apply(ev: CalendarEvent, p: EventPayload) -> None:
    ev.title, ev.description, ev.event_type = p.title, (p.description or None), p.event_type
    ev.starts_at, ev.ends_at, ev.all_day, ev.timezone = p.starts_at, p.ends_at, p.all_day, p.timezone
    ev.location, ev.url, ev.color = (p.location or None), p.url, p.color
    ev.audience, ev.course_id, ev.lesson_id = p.audience, p.course_id, p.lesson_id
    ev.recurrence = p.recurrence
    ev.recurrence_days = ",".join(str(d) for d in p.recurrence_days) if p.recurrence_days else None
    ev.recurrence_until = p.recurrence_until


def _event_dict(ev: CalendarEvent, start: datetime, end: Optional[datetime], can_manage: bool) -> dict:
    return {
        "key": f"event:{ev.id}:{start.isoformat()}",
        "source": "event",
        "id": ev.id,
        "title": ev.title,
        "description": ev.description,
        "event_type": ev.event_type,
        "start": start,
        "end": end,
        "all_day": ev.all_day,
        "timezone": ev.timezone,
        "location": ev.location,
        "url": safe_web_url(ev.url),
        "color": ev.color,
        "audience": ev.audience,
        "course_id": ev.course_id,
        "course_title": ev.course.title if ev.course else None,
        "lesson_id": ev.lesson_id,
        "lesson_title": ev.lesson.title if ev.lesson else None,
        "recurrence": ev.recurrence,
        "recurrence_days": [int(x) for x in ev.recurrence_days.split(",")] if ev.recurrence_days else [],
        "recurrence_until": ev.recurrence_until,
        "series_starts_at": ev.starts_at,
        "series_ends_at": ev.ends_at,
        "can_manage": can_manage,
        "link": None,
    }


# ══════════════════════════════════════════════════════════════════
#  Feed
# ══════════════════════════════════════════════════════════════════

def _window(start: Optional[datetime], end: Optional[datetime]):
    now = datetime.now(timezone.utc)
    s = _aware(start) or (now - timedelta(days=7))
    e = _aware(end) or (s + timedelta(days=67))
    if e <= s:
        raise HTTPException(422, "end must be after start")
    if (e - s).days > MAX_WINDOW_DAYS:
        raise HTTPException(422, f"The window cannot exceed {MAX_WINDOW_DAYS} days")
    return s, e


def build_feed(db: Session, user: User, win_start: datetime, win_end: datetime,
               course_id: Optional[int] = None) -> List[dict]:
    enrolled = {r[0] for r in db.query(Enrollment.course_id).filter(
        Enrollment.user_id == user.id,
        Enrollment.status.in_([EnrollmentStatus.active, EnrollmentStatus.completed]),
    ).all()}
    owned = {r[0] for r in db.query(Course.id).filter(Course.creator_id == user.id).all()}
    taught = _tutor_course_ids(user, db)
    mine = enrolled | owned | taught
    items: List[dict] = []

    # ── calendar events ──
    q = db.query(CalendarEvent).filter(CalendarEvent.is_deleted == False, CalendarEvent.is_active == True,  # noqa: E712
                                       CalendarEvent.starts_at < win_end)
    q = q.filter(or_(
        and_(CalendarEvent.recurrence == "none",
             or_(CalendarEvent.ends_at >= win_start,
                 and_(CalendarEvent.ends_at.is_(None), CalendarEvent.starts_at >= win_start))),
        and_(CalendarEvent.recurrence != "none",
             or_(CalendarEvent.recurrence_until.is_(None), CalendarEvent.recurrence_until >= win_start)),
    ))
    if not user.is_admin():
        conds = [CalendarEvent.created_by_id == user.id, CalendarEvent.audience == "public"]
        if mine:
            conds.append(and_(CalendarEvent.audience == "enrolled", CalendarEvent.course_id.in_(mine)))
        q = q.filter(or_(*conds))
    if course_id:
        q = q.filter(CalendarEvent.course_id == course_id)
    for ev in q.limit(1000).all():
        manage = _can_manage_event(ev, user, db)
        for s, e in _occurrences(ev, win_start, win_end):
            items.append(_event_dict(ev, s, e, manage))

    # ── live sessions (schedules) ──
    path_ids = [r[0] for r in db.query(PathEnrollment.path_id).filter(PathEnrollment.user_id == user.id)]
    invited = [r[0] for r in db.query(schedule_invitees.c.schedule_id).filter(schedule_invitees.c.user_id == user.id)]
    conds = [Schedule.audience == "all", Schedule.created_by_id == user.id, Schedule.tutor_id == user.id]
    if invited:
        conds.append(Schedule.id.in_(invited))
    if enrolled:
        conds.append((Schedule.audience == "enrolled") & Schedule.course_id.in_(enrolled))
    if path_ids:
        conds.append((Schedule.audience == "enrolled") & Schedule.path_id.in_(path_ids))
    sq = db.query(Schedule).filter(Schedule.start_time < win_end, Schedule.end_time >= win_start,
                                   Schedule.is_deleted == False)  # noqa: E712
    if not user.is_admin():
        sq = sq.filter(or_(*conds))
    if course_id:
        sq = sq.filter(Schedule.course_id == course_id)
    for s in sq.order_by(Schedule.start_time).limit(500).all():
        items.append({
            "key": f"session:{s.id}", "source": "session", "id": s.id, "title": s.title,
            "description": s.description, "event_type": "live_session",
            "start": _aware(s.start_time), "end": _aware(s.end_time), "all_day": False, "timezone": "UTC",
            "location": "Live session" if (s.room_name or s.meeting_link) else None, "url": None, "color": None,
            "audience": s.audience, "course_id": s.course_id, "course_title": s.course.title if s.course else None,
            "lesson_id": None, "lesson_title": None, "recurrence": "none", "recurrence_days": [],
            "recurrence_until": None, "series_starts_at": None, "series_ends_at": None,
            "can_manage": _is_schedule_staff(s, user, db), "link": f"/sessions/{s.id}",
        })

    # ── assessment due dates ──
    if mine:
        aq = db.query(LessonAssessment).filter(
            LessonAssessment.is_active == True, LessonAssessment.due_date.isnot(None),  # noqa: E712
            LessonAssessment.due_date >= win_start, LessonAssessment.due_date < win_end,
            LessonAssessment.course_id.in_(mine),
        )
        if course_id:
            aq = aq.filter(LessonAssessment.course_id == course_id)
        titles = {c.id: c.title for c in db.query(Course.id, Course.title).filter(Course.id.in_(mine)).all()}
        for a in aq.limit(500).all():
            managing = a.course_id in (owned | taught) or user.is_admin()
            due = _aware(a.due_date)
            items.append({
                "key": f"assessment:{a.id}", "source": "assessment", "id": a.id, "title": f"Due: {a.title}",
                "description": None, "event_type": "deadline", "start": due, "end": None, "all_day": False,
                "timezone": "UTC", "location": None, "url": None, "color": None, "audience": "enrolled",
                "course_id": a.course_id, "course_title": titles.get(a.course_id), "lesson_id": a.lesson_id,
                "lesson_title": None, "recurrence": "none", "recurrence_days": [], "recurrence_until": None,
                "series_starts_at": None, "series_ends_at": None, "can_manage": False,
                "link": None if managing else f"/my-assessments/{a.id}/take",
            })

    items.sort(key=lambda i: (i["start"], i["title"]))
    return items


@router.get("", summary="Merged calendar feed (events + live sessions + due dates)")
async def calendar_feed(
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    course_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    s, e = _window(start, end)
    return {"start": s, "end": e, "items": build_feed(db, user, s, e, course_id)}


@router.get("/upcoming", summary="Next few things on my calendar")
async def upcoming(
    limit: int = Query(6, ge=1, le=30),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    items = [i for i in build_feed(db, user, now, now + timedelta(days=45)) if (i["end"] or i["start"]) >= now]
    return items[:limit]


@router.get("/meta", summary="What I can schedule (courses + lessons) for the event form")
async def calendar_meta(user: User = Depends(_require_instructor), db: Session = Depends(get_db)):
    q = db.query(Course)
    if not user.is_admin():
        ids = {r[0] for r in db.query(Course.id).filter(Course.creator_id == user.id).all()} | _tutor_course_ids(user, db)
        if not ids:
            return {"event_types": EVENT_TYPES, "courses": []}
        q = q.filter(Course.id.in_(ids))
    courses = q.order_by(Course.title).limit(300).all()
    lessons = db.query(Lesson).filter(Lesson.course_id.in_([c.id for c in courses])).order_by(Lesson.order_index, Lesson.id).all() if courses else []
    by_course: dict = {}
    for l in lessons:
        by_course.setdefault(l.course_id, []).append({"id": l.id, "title": l.title})
    return {
        "event_types": EVENT_TYPES,
        "courses": [{"id": c.id, "title": c.title, "lessons": by_course.get(c.id, [])} for c in courses],
    }


# ══════════════════════════════════════════════════════════════════
#  CRUD
# ══════════════════════════════════════════════════════════════════

def _get_event(db: Session, event_id: int) -> CalendarEvent:
    ev = db.query(CalendarEvent).filter(CalendarEvent.id == event_id, CalendarEvent.is_deleted == False).first()  # noqa: E712
    if not ev:
        raise HTTPException(404, "Event not found")
    return ev


@router.post("/events", status_code=201, summary="Add an event (instructor)")
async def create_event(payload: EventPayload, user: User = Depends(_require_instructor), db: Session = Depends(get_db)):
    _check_scope(payload, user, db)
    ev = CalendarEvent(created_by_id=user.id)
    _apply(ev, payload)
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return _event_dict(ev, _aware(ev.starts_at), _aware(ev.ends_at), True)


@router.get("/events/{event_id}", summary="Get one event (series definition)")
async def get_event(event_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ev = _get_event(db, event_id)
    now = _aware(ev.starts_at)
    visible = [i for i in build_feed(db, user, now, now + timedelta(seconds=1)) if i["source"] == "event" and i["id"] == ev.id]
    if not visible and not _can_manage_event(ev, user, db):
        raise HTTPException(404, "Event not found")
    return _event_dict(ev, _aware(ev.starts_at), _aware(ev.ends_at), _can_manage_event(ev, user, db))


@router.put("/events/{event_id}", summary="Update an event / whole series (instructor)")
async def update_event(event_id: int, payload: EventPayload, user: User = Depends(_require_instructor), db: Session = Depends(get_db)):
    ev = _get_event(db, event_id)
    if not _can_manage_event(ev, user, db):
        raise HTTPException(403, "Access denied")
    _check_scope(payload, user, db)
    _apply(ev, payload)
    db.commit()
    db.refresh(ev)
    return _event_dict(ev, _aware(ev.starts_at), _aware(ev.ends_at), True)


@router.delete("/events/{event_id}", summary="Delete an event / whole series (instructor)")
async def delete_event(event_id: int, user: User = Depends(_require_instructor), db: Session = Depends(get_db)):
    ev = _get_event(db, event_id)
    if not _can_manage_event(ev, user, db):
        raise HTTPException(403, "Access denied")
    ev.is_deleted = True
    ev.is_active = False
    db.commit()
    return {"message": "Event deleted"}


# ══════════════════════════════════════════════════════════════════
#  iCalendar export
# ══════════════════════════════════════════════════════════════════

def _ics_text(v: Optional[str]) -> str:
    return (v or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def _ics_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@router.get("/export.ics", summary="Download my calendar (next 90 days) as .ics")
async def export_ics(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    items = build_feed(db, user, now - timedelta(days=1), now + timedelta(days=90))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Intellect LMS//Calendar//EN", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:Intellect"]
    for i in items:
        lines += ["BEGIN:VEVENT", f"UID:{i['key']}@intellect", f"DTSTAMP:{_ics_dt(now)}"]
        if i["all_day"]:
            d = i["start"].astimezone(_zone(i["timezone"])).date()
            lines += [f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}", f"DTEND;VALUE=DATE:{(d + timedelta(days=1)).strftime('%Y%m%d')}"]
        else:
            lines.append(f"DTSTART:{_ics_dt(i['start'])}")
            lines.append(f"DTEND:{_ics_dt(i['end'] or i['start'] + timedelta(hours=1))}")
        lines.append(f"SUMMARY:{_ics_text(i['title'])}")
        desc = " · ".join(x for x in [i.get("course_title"), i.get("lesson_title"), i.get("description")] if x)
        if desc:
            lines.append(f"DESCRIPTION:{_ics_text(desc)}")
        if i.get("location"):
            lines.append(f"LOCATION:{_ics_text(i['location'])}")
        if i.get("url"):
            lines.append(f"URL:{i['url']}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines) + "\r\n", media_type="text/calendar",
                    headers={"Content-Disposition": 'attachment; filename="intellect-calendar.ics"'})
