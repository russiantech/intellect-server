"""
Revenue split — single source of truth for courses AND learning paths.

Resolution order (identical for both):
  1. item.creator_pct / item.platform_pct when an admin set an override on it
  2. BrandConfig defaults (default_creator_pct / default_platform_pct)
  3. 70 / 30 when no BrandConfig row exists
Works on any object exposing ``creator_pct`` / ``platform_pct`` (Course, LearningPath).
"""
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from app.models.misc import BrandConfig


def get_revenue_split(item: Optional[object], db: Session) -> Tuple[float, float]:
    brand = db.query(BrandConfig).filter(BrandConfig.id == 1).first()
    default_creator = brand.default_creator_pct if brand else 70.0
    default_platform = brand.default_platform_pct if brand else 30.0

    pct = getattr(item, "creator_pct", None) if item is not None else None
    if pct is not None:
        # `or` (not `is None`) deliberately mirrors the original course behaviour
        return pct, (getattr(item, "platform_pct", None) or (100 - pct))
    return default_creator, default_platform
