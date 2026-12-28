"""
Creator tools: plan status, self-issued certificates, and (premium) learning paths.

Design rules
  * Additive only — new routes under /creator; admin routes are untouched.
  * Every mutation is scoped to the caller's own courses / paths.
  * Premium gating goes through app.core.entitlements (HTTP 402 + machine-readable code).
"""
import logging
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from slugify import slugify
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.deps.auth import require_creator_or_admin
from app.core.entitlements import describe, require_feature
from app.core.performance.cache_config import cache
from app.db.database import get_db
from app.enums import CertStatus
from datetime import datetime, timezone

from app.models import Certificate, Course, Enrollment, LearningPath, User
from app.models.misc import Partnership, PartnerStudent, PathCollabRequest
from app.models.payments import PathEnrollment
from app.services.revenue import get_revenue_split
from app.schemas import SuccessResponse

router = APIRouter(prefix="/creator", tags=["Creator"])
logger = logging.getLogger(__name__)


# ── Plan ──────────────────────────────────────────────────────────────────────
@router.get("/plan")
async def my_plan(user: User = Depends(require_creator_or_admin)):
    return describe(user)


# ── Certificates ──────────────────────────────────────────────────────────────
class IssueCertificate(BaseModel):
    course_id: int
    user_id: Optional[int] = None
    email: Optional[str] = None


def _can_issue_for(user: User, course: Course, student: User, db: Session) -> bool:
    if user.is_admin() or course.creator_id == user.id:
        return True
    # Partner organisations may certify their own enrolled students on partner courses.
    p = db.query(Partnership).filter(Partnership.partner_user_id == user.id).first()
    if p and any(c.id == course.id for c in p.courses):
        return db.query(PartnerStudent).filter(
            PartnerStudent.partnership_id == p.id, PartnerStudent.user_id == student.id
        ).first() is not None
    return False


def _cert_dict(c: Certificate) -> dict:
    return {
        "id": c.id, "cert_number": c.cert_number, "status": c.status, "issued_at": c.issued_at,
        "course_id": c.course_id,
        "student": {"id": c.user.id, "name": c.user.name, "username": c.user.username} if c.user else None,
    }


@router.post("/certificates", status_code=201)
async def issue_certificate(
    payload: IssueCertificate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    """Issue a certificate for an enrolled student of a course you own (or certify as a partner)."""
    require_feature(user, "issue_certificates")
    course = db.query(Course).filter(Course.id == payload.course_id, Course.is_deleted == False).first()  # noqa: E712
    if not course:
        raise HTTPException(404, "Course not found")

    student = None
    if payload.user_id:
        student = db.query(User).filter(User.id == payload.user_id).first()
    elif payload.email:
        student = db.query(User).filter(User.email == payload.email.strip().lower()).first()
    if not student:
        raise HTTPException(404, "Student not found")

    if not _can_issue_for(user, course, student, db):
        raise HTTPException(403, "You can only certify students of your own courses")

    enrolled = db.query(Enrollment.id).filter(
        Enrollment.user_id == student.id, Enrollment.course_id == course.id
    ).first()
    in_partner = db.query(PartnerStudent.id).filter(PartnerStudent.user_id == student.id).first() \
        if not enrolled else None
    if not enrolled and not in_partner:
        raise HTTPException(400, "That user is not enrolled in this course")

    existing = db.query(Certificate).filter(
        Certificate.user_id == student.id, Certificate.course_id == course.id,
        Certificate.status == CertStatus.issued,
    ).first()
    if existing:
        raise HTTPException(409, "An active certificate already exists for this student and course")

    cert = Certificate(
        cert_number=f"ILT-{uuid.uuid4().hex[:12].upper()}",
        user_id=student.id, course_id=course.id,
        issued_by_id=user.id, status=CertStatus.issued,
    )
    db.add(cert)
    db.commit()
    db.refresh(cert)
    return _cert_dict(cert)


@router.get("/certificates")
async def my_issued_certificates(
    user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    own_courses = db.query(Course.id).filter(Course.creator_id == user.id)
    q = db.query(Certificate).filter(
        or_(Certificate.issued_by_id == user.id, Certificate.course_id.in_(own_courses))
    ).order_by(Certificate.issued_at.desc()).limit(200)
    return [_cert_dict(c) for c in q.all()]


@router.post("/certificates/{cert_id}/revoke")
async def revoke_issued_certificate(
    cert_id: int, user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
    if not cert:
        raise HTTPException(404, "Certificate not found")
    owns = cert.issued_by_id == user.id or (cert.course and cert.course.creator_id == user.id)
    if not (owns or user.is_admin()):
        raise HTTPException(403, "Access denied")
    cert.status = CertStatus.revoked
    db.commit()
    return SuccessResponse(message="Certificate revoked")


# ── Learning paths (premium: organisation plan) ───────────────────────────────
class PathIn(BaseModel):
    title: str = Field(..., min_length=3, max_length=255)
    description: Optional[str] = None
    fee: float = Field(0.0, ge=0)
    duration_weeks: Optional[int] = Field(None, ge=1)
    what_you_achieve: Optional[str] = None
    issues_certificate: bool = True
    course_ids: List[int] = Field(default_factory=list)


class PathPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=3, max_length=255)
    description: Optional[str] = None
    fee: Optional[float] = Field(None, ge=0)
    duration_weeks: Optional[int] = Field(None, ge=1)
    what_you_achieve: Optional[str] = None
    issues_certificate: Optional[bool] = None
    is_active: Optional[bool] = None   # enable / disable (enabling needs admin approval first)
    course_ids: Optional[List[int]] = None


def _own_courses(db: Session, user: User, ids: List[int], keep: Optional[List[int]] = None) -> List[Course]:
    """Courses the caller may put in a path: their own, plus (on update) ones already in it
    (those arrived via an approved collaboration). Anyone else's course needs /collab."""
    if not ids:
        return []
    q = db.query(Course).filter(Course.id.in_(ids), Course.is_deleted == False)  # noqa: E712
    if not user.is_admin():
        q = q.filter(or_(Course.creator_id == user.id, Course.id.in_(keep or [-1])))
    found = q.all()
    missing = set(ids) - {c.id for c in found}
    if missing:
        raise HTTPException(
            400,
            f"You can only add your own courses directly; request a collaboration for others. Not allowed/not found: {sorted(missing)}",
        )
    return found


def _path_dict(p: LearningPath, db: Optional[Session] = None) -> dict:
    out = {
        "id": p.id, "title": p.title, "slug": p.slug, "description": p.description,
        "fee": p.fee, "duration_weeks": p.duration_weeks, "is_active": p.is_active,
        "is_approved": p.is_approved, "owner_id": p.owner_id,
        "courses": [
            {"id": c.id, "title": c.title, "slug": c.slug, "creator_id": c.creator_id,
             "collaborative": bool(p.owner_id and c.creator_id != p.owner_id)}
            for c in p.courses
        ],
        "pending_review": not p.is_approved,
    }
    if db is not None:
        cp, pp = get_revenue_split(p, db)
        out["creator_pct"], out["platform_pct"] = cp, pp
        out["enrollments"] = db.query(PathEnrollment).filter(PathEnrollment.path_id == p.id).count()
        out["pending_collab"] = db.query(PathCollabRequest).filter(
            PathCollabRequest.path_id == p.id, PathCollabRequest.status == "pending").count()
    return out


def _owned_path(db: Session, user: User, path_id: int) -> LearningPath:
    p = db.query(LearningPath).filter(LearningPath.id == path_id, LearningPath.is_deleted == False).first()  # noqa: E712
    if not p or (p.owner_id != user.id and not user.is_admin()):
        raise HTTPException(404, "Learning path not found")
    return p


def _unique_path_slug(db: Session, title: str) -> str:
    base = slugify(title)[:280] or "path"
    slug, n = base, 2
    while db.query(LearningPath.id).filter(LearningPath.slug == slug).first():
        slug, n = f"{base}-{n}", n + 1
    return slug


@router.get("/paths")
async def my_paths(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    require_feature(user, "learning_paths")
    rows = db.query(LearningPath).filter(
        LearningPath.owner_id == user.id, LearningPath.is_deleted == False  # noqa: E712
    ).all()
    return [_path_dict(p, db) for p in rows]


@router.post("/paths", status_code=201)
async def create_my_path(
    payload: PathIn, user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    """Created inactive: an admin reviews it (same trust model as course approval)."""
    require_feature(user, "learning_paths")
    if db.query(LearningPath.id).filter(LearningPath.title == payload.title).first():
        raise HTTPException(400, "A learning path with that title already exists")
    courses = _own_courses(db, user, payload.course_ids)
    p = LearningPath(
        title=payload.title, description=payload.description, fee=payload.fee,
        duration_weeks=payload.duration_weeks, what_you_achieve=payload.what_you_achieve,
        issues_certificate=payload.issues_certificate,
        slug=_unique_path_slug(db, payload.title), owner_id=user.id, is_active=False,
        is_approved=bool(user.is_admin()),
    )
    p.courses = courses
    db.add(p)
    db.commit()
    db.refresh(p)
    cache.invalidate("paths:")
    return _path_dict(p, db)


@router.put("/paths/{path_id}")
async def update_my_path(
    path_id: int, payload: PathPatch,
    user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    require_feature(user, "learning_paths")
    p = _owned_path(db, user, path_id)
    data = payload.model_dump(exclude_unset=True, exclude={"course_ids"})
    if "title" in data and data["title"] != p.title:
        if db.query(LearningPath.id).filter(LearningPath.title == data["title"], LearningPath.id != p.id).first():
            raise HTTPException(400, "A learning path with that title already exists")
    if data.get("is_active") and not (p.is_approved or user.is_admin()):
        raise HTTPException(403, "This path is awaiting admin approval and can't be enabled yet")
    for k, v in data.items():
        setattr(p, k, v)
    if payload.course_ids is not None:
        p.courses = _own_courses(db, user, payload.course_ids, keep=[c.id for c in p.courses])
    db.commit()
    cache.invalidate("paths:")
    return _path_dict(p, db)


class ApprovalIn(BaseModel):
    approved: bool


@router.post("/paths/{path_id}/approval")
async def approve_path(
    path_id: int, payload: ApprovalIn,
    user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    """Admin regulates creator paths: approving lets the owner enable it; revoking disables it."""
    if not user.is_admin():
        raise HTTPException(403, "Admin only")
    p = db.query(LearningPath).filter(LearningPath.id == path_id, LearningPath.is_deleted == False).first()  # noqa: E712
    if not p:
        raise HTTPException(404, "Learning path not found")
    p.is_approved = payload.approved
    if payload.approved:
        p.is_active = True
    else:
        p.is_active = False
    db.commit()
    cache.invalidate("paths:")
    return _path_dict(p, db)


# ── Collaboration: courses from other owners ─────────────────────────────────
class CollabIn(BaseModel):
    course_id: int


class CollabDecision(BaseModel):
    approve: bool


def _collab_dict(r: PathCollabRequest) -> dict:
    return {
        "id": r.id, "status": r.status, "created_at": r.created_at.isoformat() if r.created_at else None,
        "path": {"id": r.path.id, "title": r.path.title, "owner_id": r.path.owner_id},
        "course": {"id": r.course.id, "title": r.course.title, "creator_id": r.course.creator_id},
        "requested_by_id": r.requested_by_id,
    }


@router.post("/paths/{path_id}/collab", status_code=201)
async def request_collab(
    path_id: int, payload: CollabIn,
    user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    """Ask to add someone else's published course to your path. Their owner (or an admin) approves."""
    require_feature(user, "learning_paths")
    p = _owned_path(db, user, path_id)
    c = db.query(Course).filter(
        Course.id == payload.course_id, Course.is_deleted == False, Course.is_active == True,  # noqa: E712
    ).first()
    if not c:
        raise HTTPException(404, "Course not found")
    if c.creator_id == user.id or user.is_admin():
        raise HTTPException(400, "You can add this course directly")
    if c in p.courses:
        raise HTTPException(409, "Course is already in this path")
    if db.query(PathCollabRequest.id).filter(
        PathCollabRequest.path_id == p.id, PathCollabRequest.course_id == c.id,
        PathCollabRequest.status == "pending").first():
        raise HTTPException(409, "A request for this course is already pending")
    r = PathCollabRequest(path_id=p.id, course_id=c.id, requested_by_id=user.id)
    db.add(r)
    db.commit()
    db.refresh(r)
    return _collab_dict(r)


@router.get("/collab")
async def my_collab(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    """incoming: requests on courses I own (admin: all pending); outgoing: requests I made."""
    q_in = db.query(PathCollabRequest).join(Course, Course.id == PathCollabRequest.course_id)
    if not user.is_admin():
        q_in = q_in.filter(Course.creator_id == user.id)
    incoming = q_in.order_by(PathCollabRequest.id.desc()).limit(100).all()
    outgoing = db.query(PathCollabRequest).filter(
        PathCollabRequest.requested_by_id == user.id).order_by(PathCollabRequest.id.desc()).limit(100).all()
    return {"incoming": [_collab_dict(r) for r in incoming], "outgoing": [_collab_dict(r) for r in outgoing]}


@router.post("/collab/{request_id}/decision")
async def decide_collab(
    request_id: int, payload: CollabDecision,
    user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db),
):
    r = db.query(PathCollabRequest).filter(PathCollabRequest.id == request_id).first()
    if not r or (r.course.creator_id != user.id and not user.is_admin()):
        raise HTTPException(404, "Request not found")
    if r.status != "pending":
        raise HTTPException(409, f"Request already {r.status}")
    r.status = "approved" if payload.approve else "rejected"
    r.decided_by_id = user.id
    r.decided_at = datetime.now(timezone.utc)
    if payload.approve and r.course not in r.path.courses:
        r.path.courses.append(r.course)
    db.commit()
    cache.invalidate("paths:")
    return _collab_dict(r)
