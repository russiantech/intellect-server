"""Instructor calendar events (class timetable entries, office hours, deadlines, exams, activities…).

Live video sessions stay in `schedules` (join links, attendance); the calendar feed merges both.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base
from app.models.base import TimestampMixin


class CalendarEvent(Base, TimestampMixin):
    __tablename__ = "calendar_events"
    __table_args__ = (Index("ix_calendar_events_start", "starts_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    title:       Mapped[str]           = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    event_type:  Mapped[str]           = mapped_column(String(30), default="class", server_default="class", nullable=False)

    starts_at: Mapped[datetime]           = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at:   Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    all_day:   Mapped[bool]               = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    timezone:  Mapped[str]                = mapped_column(String(64), default="UTC", server_default="UTC", nullable=False)

    location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    url:      Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    color:    Mapped[Optional[str]] = mapped_column(String(9),   nullable=True)

    # who can see it: enrolled (students of course_id) | public (any signed-in user) | private (creator only)
    audience: Mapped[str] = mapped_column(String(20), default="enrolled", server_default="enrolled", nullable=False)

    course_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id", ondelete="CASCADE"), nullable=True, index=True)
    lesson_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True)
    created_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # none | daily | weekly | biweekly | monthly ; weekly/biweekly may list weekdays "0,2,4" (Mon=0)
    recurrence:       Mapped[str]                = mapped_column(String(20), default="none", server_default="none", nullable=False)
    recurrence_days:  Mapped[Optional[str]]      = mapped_column(String(20), nullable=True)
    recurrence_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    course = relationship("Course", lazy="joined", foreign_keys=[course_id])
    lesson = relationship("Lesson", lazy="joined", foreign_keys=[lesson_id])
