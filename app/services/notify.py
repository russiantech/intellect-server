"""
One place to tell people things.

    notify(db, user_or_users, event="course.approved", title=..., body=..., link="/creator/courses",
           kind="success", details=[("Course", "Algebra")], note="...", cta="View course",
           sms="Your course was approved")

* In-app: a `Notification` row (always, unless `in_app=False`).
* Email: the shared, plain professional template `notification.html` (no emoji), unless `email=False`.
* SMS: only when a provider is configured (SMS_PROVIDER=termii + TERMII_API_KEY + TERMII_SENDER_ID), the user has a
  phone number and `sms=` text was given.

Email/SMS are dispatched only AFTER the surrounding database transaction commits (and dropped on rollback), on a
small thread pool, so a failing mail provider never breaks or slows the request. Every failure is logged, never raised.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable, List, Optional, Sequence, Tuple, Union

import httpx
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.enums.core import NotificationType
from app.models import Notification, User

logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="notify")
_PENDING = "pending_notify"

Details = Sequence[Tuple[str, str]]


# ── SMS ──────────────────────────────────────────────────────────────────────
def sms_enabled() -> bool:
    return (os.getenv("SMS_PROVIDER", "").lower() == "termii" and bool(os.getenv("TERMII_API_KEY"))
            and bool(os.getenv("TERMII_SENDER_ID")))


def _e164(phone: str) -> Optional[str]:
    d = "".join(ch for ch in (phone or "") if ch.isdigit())
    if not d:
        return None
    if d.startswith("234"):
        return d
    if d.startswith("0") and len(d) == 11:
        return "234" + d[1:]
    return d if len(d) >= 11 else None


def send_sms(phone: str, text: str) -> bool:
    if not sms_enabled():
        return False
    to = _e164(phone)
    if not to:
        return False
    try:
        r = httpx.post(os.getenv("TERMII_BASE_URL", "https://api.ng.termii.com") + "/api/sms/send", timeout=15, json={
            "to": to, "from": os.getenv("TERMII_SENDER_ID"), "sms": text[:300], "type": "plain",
            "channel": os.getenv("TERMII_CHANNEL", "generic"), "api_key": os.getenv("TERMII_API_KEY")})
        ok = r.status_code < 300
        if not ok:
            logger.warning("SMS provider returned %s: %s", r.status_code, r.text[:200])
        return ok
    except Exception as e:  # network etc.
        logger.warning("SMS send failed: %s", e)
        return False


# ── Email ────────────────────────────────────────────────────────────────────
def _frontend(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    if path.startswith("http"):
        return path
    from app.core.config import get_app_config
    return get_app_config().hosting_config.frontend_url.rstrip("/") + "/" + path.lstrip("/")


def render_email(*, name: str, heading: str, paragraphs: List[str], details: Optional[Details] = None,
                 note: Optional[str] = None, cta_label: Optional[str] = None, cta_url: Optional[str] = None,
                 eyebrow: Optional[str] = None) -> str:
    from app.services.email_service import _base_ctx, _render
    return _render("notification.html", {
        **_base_ctx(), "name": name or "there", "heading": heading, "paragraphs": paragraphs,
        "details": list(details or []), "note": note, "cta_label": cta_label, "cta_url": cta_url, "eyebrow": eyebrow,
        "fallback_body": "\n".join(paragraphs)})


def _deliver(job: dict) -> None:
    try:
        from app.services.email_service import _images, send_email
        if job.get("email_to"):
            send_email(job["email_to"], job["subject"], job["html"], inline_images=_images())
        if job.get("sms_to") and job.get("sms"):
            send_sms(job["sms_to"], job["sms"])
    except Exception as e:
        logger.error("notification delivery failed: %s", e, exc_info=True)


@event.listens_for(Session, "after_commit")
def _flush_pending(session: Session) -> None:
    jobs = session.info.pop(_PENDING, None)
    for job in jobs or []:
        _pool.submit(_deliver, job)


@event.listens_for(Session, "after_rollback")
def _drop_pending(session: Session) -> None:
    session.info.pop(_PENDING, None)


# ── Public API ───────────────────────────────────────────────────────────────
_KINDS = {"info": NotificationType.info, "success": NotificationType.success,
          "warning": NotificationType.warning, "error": NotificationType.error}


def notify(
    db: Session,
    recipients: Union[User, int, Iterable[Union[User, int]]],
    *,
    event: str,
    title: str,
    body: str,
    link: Optional[str] = None,
    kind: str = "info",
    details: Optional[Details] = None,
    note: Optional[str] = None,
    cta: Optional[str] = None,
    email: bool = True,
    in_app: bool = True,
    sms: Optional[str] = None,
    eyebrow: Optional[str] = None,
) -> int:
    """Queue a notification for one or many users. Returns the number of people addressed."""
    if isinstance(recipients, (User, int)):
        recipients = [recipients]
    seen, users = set(), []
    for r in recipients:
        u = r if isinstance(r, User) else db.query(User).filter(User.id == r).first()
        if u is not None and u.id not in seen and getattr(u, "is_active", True):
            seen.add(u.id)
            users.append(u)

    for u in users:
        if in_app:
            db.add(Notification(user_id=u.id, title=title[:255], body=body, link=link,
                                notification_type=_KINDS.get(kind, NotificationType.info)))
        job = {}
        if email and u.email:
            job.update(email_to=u.email, subject=title, html=render_email(
                name=(u.name or u.username or "").split(" ")[0], heading=title, paragraphs=[body], details=details,
                note=note, cta_label=cta, cta_url=_frontend(link) if cta else None, eyebrow=eyebrow))
        if sms and u.phone and sms_enabled():
            job.update(sms_to=u.phone, sms=sms)
        if job:
            db.info.setdefault(_PENDING, []).append(job)
    return len(users)


def admin_ids(db: Session) -> List[int]:
    """Active administrators (super_admin included)."""
    return [u.id for u in db.query(User).filter(User.is_active == True).all() if u.is_admin()]  # noqa: E712
