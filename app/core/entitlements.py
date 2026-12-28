"""
Creator entitlements — one place that answers "may this user use premium feature X?".

Plans are assigned server-side (admin action today; a billing webhook can call the
same setter later). Payment processing is intentionally untouched here.
Admins always have every feature. Expired plans fall back to ``free``.
"""
from datetime import datetime, timezone
from typing import Dict, FrozenSet

from fastapi import HTTPException, status

PLANS = ("free", "pro", "organisation")

FEATURES: Dict[str, FrozenSet[str]] = {
    "free":         frozenset({"issue_certificates"}),
    "pro":          frozenset({"issue_certificates", "live_sessions"}),
    "organisation": frozenset({"issue_certificates", "live_sessions", "learning_paths"}),
}


def effective_plan(user) -> str:
    if user.is_admin():
        return "organisation"
    plan = getattr(user, "creator_plan", None) or "free"
    if plan not in PLANS:
        return "free"
    exp = getattr(user, "creator_plan_expires_at", None)
    if plan != "free" and exp is not None:
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            return "free"
    return plan


def has_feature(user, feature: str) -> bool:
    return feature in FEATURES[effective_plan(user)]


def require_feature(user, feature: str) -> None:
    if not has_feature(user, feature):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={"code": "plan_required", "feature": feature,
                    "message": "This feature is part of a premium creator plan."},
        )


def describe(user) -> dict:
    plan = effective_plan(user)
    return {
        "plan": plan,
        "features": sorted(FEATURES[plan]),
        "expires_at": getattr(user, "creator_plan_expires_at", None),
    }
