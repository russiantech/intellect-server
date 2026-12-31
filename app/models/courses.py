# """
# Intellect LMS — Course, Lesson, Topic, Content, Category, Tag Models
# """

# v2
"""
Intellect LMS — Course, Lesson, Topic, Content, Category, Tag Models

Changes vs previous version
────────────────────────────
Course
  + instructor_led_fee   Float   — extra fee when student opts into instructor-led mode
                                   0.0 = feature disabled for this course
                                   Admin sets per course; students toggle on CourseDetail
  + access_period_days   Integer — how many days of access one pay-as-you-go payment buys
                                   Only meaningful when payment_type = pay_as_you_go
                                   Default 30; admin overrides per course

LearningPath
  + instructor_led_fee   Float   — same semantics as Course.instructor_led_fee
  + access_period_days   Integer — same semantics as Course.access_period_days

SubscriptionPlan
  + is_deleted           Boolean — soft-delete flag (was missing; router uses it)

TopicContent
  - duplicate body column removed (was silently shadowed by SQLAlchemy — safe to drop)

LearningPath
  + is_active, is_deleted  — routers reference these; they come from TimestampMixin only
                             if TimestampMixin defines them.  Added explicitly here for
                             clarity and to guarantee they exist on the table.
"""

from datetime import datetime
from typing import Optional, List
from sqlalchemy import (
    Integer, Numeric, String, Text, Boolean, Float, DateTime,
    ForeignKey,
)
from sqlalchemy.orm import relationship, Mapped, mapped_column
from sqlalchemy import Enum as SAEnum, func, text

from app.enums import (
    CourseStatus, CourseLevel, ContentType, PaymentType,
    SubscriptionInterval, CertStatus,
)
from app.models.association_tables import (
    course_tag_assoc, path_category_assoc, course_category_assoc,
    path_course_assoc, user_topic_progress,
)
from app.db.database import Base
from app.models.base import TimestampMixin
from app.models.quizzes import LessonAssessment


# ─────────────────────────────────────────────
#  CATEGORY
# ─────────────────────────────────────────────

class Category(Base, TimestampMixin):
    __tablename__ = "categories"

    id:          Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:       Mapped[str]           = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(500))
    image:       Mapped[Optional[str]] = mapped_column(String(500))
    icon:        Mapped[Optional[str]] = mapped_column(String(100))
    slug:        Mapped[Optional[str]] = mapped_column(String(150), unique=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    courses: Mapped[List["Course"]] = relationship(
        "Course", secondary=course_category_assoc, back_populates="categories",
    )


# ─────────────────────────────────────────────
#  TAG
# ─────────────────────────────────────────────

class Tag(Base, TimestampMixin):
    __tablename__ = "tags"

    id:   Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)

    courses: Mapped[List["Course"]] = relationship(
        "Course", secondary=course_tag_assoc, back_populates="tags",
    )


# ─────────────────────────────────────────────
#  SUBSCRIPTION PLAN
# ─────────────────────────────────────────────

class SubscriptionPlan(Base, TimestampMixin):
    """
    Paystack subscription plans linked to a course or learning path.
    One course can have multiple plans (e.g. monthly + yearly).
    """
    __tablename__ = "subscription_plans"

    id:                  Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    name:                Mapped[str]           = mapped_column(String(200), nullable=False)
    paystack_plan_code:  Mapped[Optional[str]] = mapped_column(String(100), unique=True)   # PLN_xxx from Paystack
    interval:            Mapped[str]           = mapped_column(SAEnum(SubscriptionInterval), nullable=False)
    amount:              Mapped[float]         = mapped_column(Float, nullable=False)
    currency:            Mapped[str]           = mapped_column(String(10), default="NGN")
    course_id:           Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id"), nullable=True)
    path_id:             Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id"), nullable=True)
    is_active:           Mapped[bool]          = mapped_column(Boolean, default=True)
    is_deleted:          Mapped[bool]          = mapped_column(Boolean, default=False)   # ← added; router uses this


# ─────────────────────────────────────────────
#  COURSE
# ─────────────────────────────────────────────

class Course(Base, TimestampMixin):
    __tablename__ = "courses"

    # ── Identity ─────────────────────────────────────────────────────────────
    id:                Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:             Mapped[str]           = mapped_column(String(255), unique=True, nullable=False)
    slug:              Mapped[Optional[str]] = mapped_column(String(300), unique=True)
    description:       Mapped[Optional[str]] = mapped_column(Text)
    short_description: Mapped[Optional[str]] = mapped_column(String(500))

    # ── Media ────────────────────────────────────────────────────────────────
    thumbnail:     Mapped[Optional[str]] = mapped_column(String(500))
    preview_video: Mapped[Optional[str]] = mapped_column(String(1000))

    # ── Pricing ──────────────────────────────────────────────────────────────
    fee:                      Mapped[float]         = mapped_column(Float, default=0.0)
    payment_type:             Mapped[str]           = mapped_column(SAEnum(PaymentType), default=PaymentType.one_time)
    subscription_interval:    Mapped[Optional[str]] = mapped_column(SAEnum(SubscriptionInterval), nullable=True)
    subscription_installments: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # 
        # ── Multi-model pricing (fee-based; no single payment_type lock-in) ──────
    # Each model is enabled when its fee > 0.
    # subscription_enabled / pay_as_you_go_enabled / installment_enabled are
    # soft flags kept for UI state; the backend _build_payment_types() ignores
    # them and uses fee > 0 as the canonical gate.
 
    subscription_fee:      Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    subscription_enabled:  Mapped[bool]            = mapped_column(Boolean, default=False)
 
    pay_as_you_go_fee:     Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pay_as_you_go_enabled: Mapped[bool]            = mapped_column(Boolean, default=False)
 
    # Installment / payment-plan support
    installment_enabled:   Mapped[bool]            = mapped_column(Boolean, default=False)
    installment_count:     Mapped[Optional[int]]   = mapped_column(Integer, nullable=True)   # total instalments
    installment_fee:       Mapped[Optional[float]] = mapped_column(Float, nullable=True)     # per-instalment fee
    
    # ── Instructor-led mode ───────────────────────────────────────────────────
    # When > 0 the CourseDetail page shows a toggle that students can opt into.
    # If toggled, this fee is added on top of the base fee at payment time.
    # Set to 0.0 (default) to disable the feature for this course.
    # Admin controls this per course; fee varies by course/difficulty level.
    instructor_led_fee: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # ── Pay-as-you-go: access window ─────────────────────────────────────────
    # How many days of access one pay-as-you-go payment purchases.
    # Ignored for one_time and subscription payment types.
    # Combined with weekly_topic_limit / monthly_topic_limit to control
    # consumption: student buys N days, throttle limits how many topics
    # they can unlock per week/month within that window.
    access_period_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)

    # ── Content throttle ─────────────────────────────────────────────────────
    throttle_enabled:    Mapped[bool]          = mapped_column(Boolean, default=False)
    weekly_topic_limit:  Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    monthly_topic_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # ── Metadata ──────────────────────────────────────────────────────────────
    lang:           Mapped[str]           = mapped_column(String(20), default="en")
    duration_weeks: Mapped[Optional[int]] = mapped_column(Integer)
    level:          Mapped[str]           = mapped_column(SAEnum(CourseLevel), default=CourseLevel.beginner)
    status:         Mapped[str]           = mapped_column(SAEnum(CourseStatus), default=CourseStatus.draft, nullable=False)
    views:          Mapped[int]           = mapped_column(Integer, default=0)
    featured:       Mapped[bool]          = mapped_column(Boolean, default=False)
    requirements:   Mapped[Optional[str]] = mapped_column(Text)
    what_you_learn: Mapped[Optional[str]] = mapped_column(Text)

    # ── Revenue split (override platform default) ─────────────────────────────
    creator_pct:  Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Days after purchase during which the creator offers refunds; earnings clear after this. NULL = platform default.
    refund_window_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    platform_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # ── Approval ─────────────────────────────────────────────────────────────
    approved_by_id:   Mapped[Optional[int]]      = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    approved_at:      Mapped[Optional[datetime]]  = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[Optional[str]]       = mapped_column(Text, nullable=True)
    # Latest automated review (JSON) and when the course was last (re)submitted for review
    review_report:       Mapped[Optional[str]]      = mapped_column(Text, nullable=True)
    review_submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # ── Owner ────────────────────────────────────────────────────────────────
    creator_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)

    # ── Relationships ─────────────────────────────────────────────────────────
    creator:     Mapped[Optional["User"]] = relationship("User", back_populates="courses_created", foreign_keys=[creator_id])
    approved_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[approved_by_id])

    categories: Mapped[List["Category"]] = relationship(
        "Category", secondary=course_category_assoc, back_populates="courses",
    )
    tags: Mapped[List["Tag"]] = relationship(
        "Tag", secondary=course_tag_assoc, back_populates="courses",
    )
    lessons: Mapped[List["Lesson"]] = relationship(
        "Lesson", back_populates="course",
        cascade="all, delete-orphan",
        order_by="Lesson.order_index",
    )
    topics:         Mapped[List["Topic"]]          = relationship("Topic",         back_populates="course")
    enrollments:    Mapped[List["Enrollment"]]      = relationship("Enrollment",    back_populates="course")
    feedbacks:      Mapped[List["Feedback"]]        = relationship("Feedback",      back_populates="course")
    payments:       Mapped[List["Payment"]]         = relationship("Payment",       back_populates="course")
    certificates:   Mapped[List["Certificate"]]     = relationship("Certificate",   back_populates="course")
    tutor_assignments: Mapped[List["TutorAssignment"]] = relationship(
        "TutorAssignment",
        foreign_keys="TutorAssignment.course_id",
        back_populates="course"
        )
    
    # instructor_assignments: Mapped[List["InstructorAssignment"]] = relationship(
    #     "InstructorAssignment",
    #     foreign_keys="InstructorAssignment.course_id",
    #     back_populates="course",
    # )
    schedules:      Mapped[List["Schedule"]]        = relationship(
        "Schedule", back_populates="course", cascade="all, delete-orphan",
    )
    discounts:      Mapped[List["Discount"]]        = relationship("Discount",      back_populates="course")
    learning_paths: Mapped[List["LearningPath"]]    = relationship(
        "LearningPath", secondary=path_course_assoc, back_populates="courses",
    )
    subscription_plans: Mapped[List["SubscriptionPlan"]] = relationship(
        "SubscriptionPlan", foreign_keys=[SubscriptionPlan.course_id],
    )


# ─────────────────────────────────────────────
#  LESSON
# ─────────────────────────────────────────────

class Lesson(Base, TimestampMixin):
    __tablename__ = "lessons"

    id:          Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:       Mapped[str]           = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    order_index: Mapped[int]           = mapped_column(Integer, default=0)
    slug:        Mapped[Optional[str]] = mapped_column(String(300))
    course_id:   Mapped[int]           = mapped_column(Integer, ForeignKey("courses.id"), nullable=False)

    course:  Mapped["Course"]              = relationship("Course",  back_populates="lessons")
    topics:  Mapped[List["Topic"]]         = relationship(
        "Topic", back_populates="lesson",
        cascade="all, delete-orphan",
        order_by="Topic.order_index",
    )
    assessments: Mapped[List["LessonAssessment"]] = relationship(
        "LessonAssessment", back_populates="lesson", cascade="all, delete-orphan",
    )


# ─────────────────────────────────────────────
#  TOPIC
# ─────────────────────────────────────────────

class Topic(Base, TimestampMixin):
    __tablename__ = "topics"

    id:               Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:            Mapped[str]           = mapped_column(String(255), nullable=False)
    description:      Mapped[Optional[str]] = mapped_column(Text)
    order_index:      Mapped[int]           = mapped_column(Integer, default=0)
    slug:             Mapped[Optional[str]] = mapped_column(String(300))
    duration_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    is_free_preview:  Mapped[bool]          = mapped_column(Boolean, default=False)
    lesson_id:        Mapped[int]           = mapped_column(Integer, ForeignKey("lessons.id"), nullable=False)
    course_id:        Mapped[int]           = mapped_column(Integer, ForeignKey("courses.id"), nullable=False)

    lesson:   Mapped["Lesson"]              = relationship("Lesson",  back_populates="topics")
    course:   Mapped["Course"]              = relationship("Course",  back_populates="topics")
    contents: Mapped[List["TopicContent"]]  = relationship(
        "TopicContent", back_populates="topic",
        cascade="all, delete-orphan",
        order_by="TopicContent.order_index",
    )
    completed_by: Mapped[List["User"]] = relationship(
        "User", secondary=user_topic_progress, back_populates="topic_progress",
    )
    quizzes: Mapped[Optional["Quiz"]] = relationship(
        "Quiz", back_populates="topic",
        cascade="all, delete-orphan",
        uselist=False,
    )


# ─────────────────────────────────────────────
#  TOPIC CONTENT
# ─────────────────────────────────────────────

class TopicContent(Base, TimestampMixin):
    """
    A single piece of content attached to a topic.
    content_type drives how the frontend renders it.

    File-based content (video, pdf, image, audio, ppt, doc):
        file_path  — bare filename stored on disk; served via signed token URL
        mime_type  — original MIME type
        file_size_bytes — for display / quota checks
        duration_seconds — for video / audio

    Text / article content:
        body       — rich HTML or Markdown; returned inline in the API response
        file_path is null for text content

    url:
        Legacy field kept for backwards compatibility.
        New code always generates signed token URLs at query time;
        this column is no longer written to.
    """
    __tablename__ = "topic_contents"

    id:               Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:            Mapped[Optional[str]] = mapped_column(String(255))
    content_type:     Mapped[str]           = mapped_column(SAEnum(ContentType), nullable=False)

    # ── File-based ───────────────────────────────────────────────────────────
    file_path:        Mapped[Optional[str]] = mapped_column(String(1000))
    mime_type:        Mapped[Optional[str]] = mapped_column(String(100))
    file_size_bytes:  Mapped[Optional[int]] = mapped_column(Integer)
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer)

    # ── Text / article ───────────────────────────────────────────────────────
    # NOTE: was defined twice in previous model (duplicate mapped_column).
    # SQLAlchemy used the last definition silently.  Fixed: defined exactly once.
    body:             Mapped[Optional[str]] = mapped_column(Text)

    # ── Legacy / computed ────────────────────────────────────────────────────
    url:              Mapped[Optional[str]] = mapped_column(String(1000))

    # ── Ordering ─────────────────────────────────────────────────────────────
    order_index:      Mapped[int]           = mapped_column(Integer, default=0)

    # Content stays inside the platform unless the instructor explicitly allows downloads.
    allow_download:   Mapped[bool]          = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)

    # ── Foreign key ──────────────────────────────────────────────────────────
    topic_id: Mapped[int]    = mapped_column(Integer, ForeignKey("topics.id"), nullable=False)
    topic:    Mapped["Topic"] = relationship("Topic", back_populates="contents")


# ─────────────────────────────────────────────
#  LEARNING PATH
# ─────────────────────────────────────────────

class LearningPath(Base, TimestampMixin):
    """
    An ordered collection of courses sold as a bundle.

    Instructor-led and pay-as-you-go semantics mirror the Course model:
    instructor_led_fee  — extra fee when student opts into instructor-led mode
    access_period_days  — days of access per pay-as-you-go payment on this path
    """

    __tablename__ = "learning_paths"

    # ── Core Info ────────────────────────────────────────────────────────────
    id:          Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    title:       Mapped[str]           = mapped_column(String(255), unique=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    thumbnail:   Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # Creator/organisation that owns this path (NULL = platform/admin path). Premium feature.
    owner_id:    Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Revenue-split override (same semantics as Course.creator_pct); NULL = brand default.
    creator_pct:  Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Days after purchase during which the creator offers refunds; earnings clear after this. NULL = platform default.
    refund_window_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    platform_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Admin approval gate for creator-owned paths. Existing/platform paths default to approved.
    is_approved: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    slug:        Mapped[Optional[str]] = mapped_column(String(300), unique=True, nullable=True)

    # ── Learning Details ─────────────────────────────────────────────────────
    duration_weeks:   Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    what_you_achieve: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # ── Pricing ──────────────────────────────────────────────────────────────
    fee: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    payment_type: Mapped[PaymentType] = mapped_column(
        SAEnum(PaymentType),
        default=PaymentType.one_time,
        nullable=False,
    )

    # ── Instructor-led / Subscription / Pay-as-you-go ───────────────────────
    instructor_led_fee: Mapped[float] = mapped_column(
        Numeric(12, 2),
        default=0.00,
        nullable=False,
    )

    subscription_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )

    subscription_interval: Mapped[str] = mapped_column(
        String(50),
        default="monthly",
        nullable=False,
    )

    subscription_fee: Mapped[Optional[float]] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    pay_as_you_go_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )

    pay_as_you_go_fee: Mapped[Optional[float]] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    access_period_days: Mapped[int] = mapped_column(
        Integer,
        default=30,
        nullable=False,
    )

    # ── Status / Soft Delete ─────────────────────────────────────────────────
    status: Mapped[CourseStatus] = mapped_column(
        SAEnum(CourseStatus),
        default=CourseStatus.published,
        nullable=False,
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )

    is_deleted: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )

    # ── Certificate ──────────────────────────────────────────────────────────
    issues_certificate: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )

    # ── Ownership ────────────────────────────────────────────────────────────
    created_by_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("users.id"),
        nullable=True,
    )

    # ── Relationships ────────────────────────────────────────────────────────
    courses: Mapped[List["Course"]] = relationship(
        "Course",
        secondary=path_course_assoc,
        back_populates="learning_paths",
    )

    path_enrollments: Mapped[List["PathEnrollment"]] = relationship(
        "PathEnrollment",
        back_populates="path",
    )

    subscription_plans: Mapped[List["SubscriptionPlan"]] = relationship(
        "SubscriptionPlan",
        foreign_keys=[SubscriptionPlan.path_id],
    )
    #
    categories: Mapped[List["Category"]] = relationship(
        "Category", secondary=path_category_assoc,
    )
 
    tutor_assignments: Mapped[List["TutorAssignment"]] = relationship(
        "TutorAssignment",
        foreign_keys="TutorAssignment.path_id",
        back_populates="path",
    )

# ─────────────────────────────────────────────
#  CERTIFICATE
# ─────────────────────────────────────────────

class Certificate(Base, TimestampMixin):
    __tablename__ = "certificates"

    id:          Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    cert_number: Mapped[str]           = mapped_column(String(100), unique=True, nullable=False)
    issued_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    cert_url:    Mapped[Optional[str]] = mapped_column(String(500))
    status:      Mapped[str]           = mapped_column(SAEnum(CertStatus), default=CertStatus.issued)
    issued_at:   Mapped[datetime]      = mapped_column(DateTime(timezone=True), server_default=func.now())

    user_id:   Mapped[int]           = mapped_column(Integer, ForeignKey("users.id"),          nullable=False)
    course_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id"),        nullable=True)
    path_id:   Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id"), nullable=True)

    user:   Mapped["User"]              = relationship("User",   back_populates="certificates", foreign_keys=[user_id])
    issued_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[issued_by_id])
    course: Mapped[Optional["Course"]]  = relationship("Course", back_populates="certificates")

