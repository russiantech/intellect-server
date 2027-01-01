"""
Intellect LMS — Payment, Enrollment, Discount Models
"""
from datetime import datetime, timezone
from typing import Optional, List
from sqlalchemy import (
    Integer, String, Text, Boolean, Float, DateTime,
    ForeignKey, JSON, UniqueConstraint
)
from sqlalchemy.orm import relationship, Mapped, mapped_column
from sqlalchemy.sql import func
from sqlalchemy import Enum as SAEnum, text
import enum

from app.db.database import Base
from app.models.base import TimestampMixin


class PaymentStatus(str, enum.Enum):
    pending = "pending"
    successful = "successful"
    failed = "failed"
    refunded = "refunded"


class EnrollmentStatus(str, enum.Enum):
    active = "active"
    completed = "completed"
    dropped = "dropped"
    suspended = "suspended"


class Payment(Base, TimestampMixin):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tx_id: Mapped[Optional[str]] = mapped_column(String(200))
    tx_ref: Mapped[Optional[str]] = mapped_column(String(200), unique=True)
    tx_status: Mapped[str] = mapped_column(SAEnum(PaymentStatus), default=PaymentStatus.pending)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="NGN")
    provider: Mapped[Optional[str]] = mapped_column(String(50))
    payment_type: Mapped[str] = mapped_column(String(30), default="one_time")
    installment_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Subscription fields
    subscription_code: Mapped[Optional[str]] = mapped_column(String(200))  # Paystack SUB_xxx
    subscription_token: Mapped[Optional[str]] = mapped_column(String(500))  # email token for mgmt
    paystack_plan_code: Mapped[Optional[str]] = mapped_column(String(100))   # PLN_xxx
    next_payment_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Revenue split
    creator_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    platform_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    refund_window_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # snapshot at purchase
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    course_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id"), nullable=True)
    path_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id"), nullable=True)
    partnership_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("partnerships.id"), nullable=True)
    metadata_json: Mapped[Optional[dict]] = mapped_column(JSON)
    user: Mapped["User"] = relationship("User", back_populates="payments")
    course: Mapped[Optional["Course"]] = relationship("Course", back_populates="payments")
    path: Mapped[Optional["LearningPath"]] = relationship("LearningPath", foreign_keys="Payment.path_id")


class Enrollment(Base, TimestampMixin):
    __tablename__ = "enrollments"
    __table_args__ = (UniqueConstraint("user_id", "course_id", name="uq_enrollment"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(SAEnum(EnrollmentStatus), default=EnrollmentStatus.active)
    completed_topics: Mapped[int] = mapped_column(Integer, default=0)
    progress_pct: Mapped[float] = mapped_column(Float, default=0.0)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    admin_assigned: Mapped[bool] = mapped_column(Boolean, default=False)
    # How the learner takes this: on their own, or with the instructor (adds the instructor-led fee).
    learning_mode: Mapped[str] = mapped_column(String(20), default="self_paced", server_default="self_paced", nullable=False)
    instructor_led_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # How the enrolment came about: free | paid | admin | path
    source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Throttle tracking: topics accessed this week/month
    topics_accessed_this_week: Mapped[int] = mapped_column(Integer, default=0)
    topics_accessed_this_month: Mapped[int] = mapped_column(Integer, default=0)
    throttle_week_reset: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    throttle_month_reset: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    course_id: Mapped[int] = mapped_column(Integer, ForeignKey("courses.id"), nullable=False)
    path_enrollment_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("path_enrollments.id"), nullable=True)
    user: Mapped["User"] = relationship("User", back_populates="enrollments", foreign_keys=[user_id])
    course: Mapped["Course"] = relationship("Course", back_populates="enrollments")
    path_enrollment: Mapped[Optional["PathEnrollment"]] = relationship("PathEnrollment", back_populates="course_enrollments")


class PathEnrollment(Base, TimestampMixin):
    __tablename__ = "path_enrollments"
    __table_args__ = (UniqueConstraint("user_id", "path_id", name="uq_path_enrollment"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    path_id: Mapped[int] = mapped_column(Integer, ForeignKey("learning_paths.id"), nullable=False)
    status: Mapped[str] = mapped_column(SAEnum(EnrollmentStatus), default=EnrollmentStatus.active)
    progress_pct: Mapped[float] = mapped_column(Float, default=0.0)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # How the learner takes this: on their own, or with the instructor (adds the instructor-led fee).
    learning_mode: Mapped[str] = mapped_column(String(20), default="self_paced", server_default="self_paced", nullable=False)
    instructor_led_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # How the enrolment came about: free | paid | admin | path
    source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # user: Mapped["User"] = relationship("User", back_populates="path")
    path: Mapped["LearningPath"] = relationship("LearningPath", back_populates="path_enrollments")
    course_enrollments: Mapped[List["Enrollment"]] = relationship("Enrollment", back_populates="path_enrollment")


class Discount(Base, TimestampMixin):
    __tablename__ = "discounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(500))
    discount_type: Mapped[str] = mapped_column(String(20), default="percentage")
    value: Mapped[float] = mapped_column(Float, nullable=False)
    max_uses: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    valid_from: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    applies_to: Mapped[str] = mapped_column(String(20), default="all")
    course_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id"), nullable=True)
    path_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id"), nullable=True)
    created_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    course: Mapped[Optional["Course"]] = relationship("Course", back_populates="discounts")
    # applies_to == "selected": any of these courses / paths (one code, many targets)
    targets: Mapped[List["DiscountTarget"]] = relationship("DiscountTarget", cascade="all, delete-orphan", lazy="selectin")


class DiscountTarget(Base):
    """One course OR one path a 'selected' discount applies to."""
    __tablename__ = "discount_targets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    discount_id: Mapped[int] = mapped_column(Integer, ForeignKey("discounts.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id", ondelete="CASCADE"), nullable=True, index=True)
    path_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id", ondelete="CASCADE"), nullable=True, index=True)


class PayoutAccount(Base, TimestampMixin):
    """A creator's verified bank account and payout preferences (one per user)."""
    __tablename__ = "payout_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    bank_name: Mapped[str] = mapped_column(String(120), nullable=False)
    bank_code: Mapped[str] = mapped_column(String(20), nullable=False)
    account_number: Mapped[str] = mapped_column(String(20), nullable=False)
    account_name: Mapped[str] = mapped_column(String(200), nullable=False)      # as resolved by the bank
    recipient_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    bank_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    auto_payout: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    frozen: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    frozen_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


class Payout(Base, TimestampMixin):
    """A withdrawal. Balance = cleared earnings minus payouts that are not failed/rejected/cancelled."""
    __tablename__ = "payouts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="NGN", nullable=False)
    # held (awaiting admin) | processing | paid | failed | rejected
    status: Mapped[str] = mapped_column(String(20), default="processing", nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(10), default="manual", nullable=False)   # manual | auto
    reference: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    transfer_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    hold_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    bank_snapshot: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    decided_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Manual disbursement / audit trail. status also takes: awaiting_manual | manual_processing
    disbursement_mode: Mapped[str] = mapped_column(String(10), default="gateway", server_default="gateway", nullable=False)  # gateway | manual
    channel: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)              # bank_transfer | ussd | mobile_money | cash | cheque | paystack_dashboard | other
    channel_reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)   # transfer/session id, receipt no., etc.
    admin_comment: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    processed_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class PayoutEvent(Base):
    """Append-only audit trail of everything that happens to a payout (who, what, when, how it was paid)."""
    __tablename__ = "payout_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payout_id: Mapped[int] = mapped_column(Integer, ForeignKey("payouts.id", ondelete="CASCADE"), nullable=False, index=True)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(40), nullable=False)          # requested | held | gateway_unavailable | manual_started | manual_paid | manual_failed | approved | rejected | paid | failed
    from_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    to_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    channel: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    comment: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class PlatformSetting(Base):
    """Admin-editable key/value overrides (e.g. payout rules). Env vars remain the defaults."""
    __tablename__ = "platform_settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), nullable=False)
    updated_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
