"""First-party interest signals used to personalise recommendations (what a visitor viewed, clicked or searched on the site)."""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.db.database import Base


class InterestEvent(Base):
    __tablename__ = "interest_events"
    __table_args__ = (
        Index("ix_interest_user_created", "user_id", "created_at"),
        Index("ix_interest_anon_created", "anon_id", "created_at"),
    )

    id:          Mapped[int]           = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id:     Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    anon_id:     Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    event_type:  Mapped[str]           = mapped_column(String(20), nullable=False)   # view | click | search | like | checkout
    course_id:   Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("courses.id", ondelete="CASCADE"), nullable=True)
    path_id:     Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("learning_paths.id", ondelete="CASCADE"), nullable=True)
    category_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("categories.id", ondelete="CASCADE"), nullable=True)
    query:       Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    weight:      Mapped[float]         = mapped_column(Float, default=1.0, nullable=False)
    created_at:  Mapped[datetime]      = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
