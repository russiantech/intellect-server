"""
Certificate API routes — download, generate PDF
"""
from pathlib import Path
from typing import Optional
import tempfile, os
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy.orm import Session, joinedload

from app.db.database import get_db
from app.models import Certificate, User, Course, LearningPath
from app.enums import CertStatus
from app.api.deps.auth import get_current_user, require_admin
from app.services.certificate_service import generate_certificate_pdf
from app.services.storage import upload_file
from app.core.config import get_app_config

router = APIRouter(prefix="/certificates", tags=["Certificates"])


# ── Additions: broader (still private) download access, streamed PDF, public verification ──
def _may_download(c: Certificate, user: User, db: Session) -> bool:
    """Holder, whoever issued it, the course creator / path owner, or an admin."""
    if user.is_admin() or c.user_id == user.id or c.issued_by_id == user.id:
        return True
    if c.course_id:
        course = db.query(Course).filter(Course.id == c.course_id).first()
        if course and course.creator_id == user.id:
            return True
    if c.path_id:
        p = db.query(LearningPath).filter(LearningPath.id == c.path_id).first()
        if p and p.owner_id == user.id:
            return True
    return False


def _cert_title(c: Certificate, db: Session) -> str:
    if c.course_id:
        course = db.query(Course).filter(Course.id == c.course_id).first()
        if course:
            return course.title
    if c.path_id:
        p = db.query(LearningPath).filter(LearningPath.id == c.path_id).first()
        if p:
            return p.title
    return "Course Completion"


def _file_name(title: str, cert_number: str) -> str:
    """`Certificate - <title>.pdf`, safe for headers and filesystems (falls back to the cert number)."""
    import re
    clean = re.sub(r"[^\w\s.-]", "", title or "", flags=re.UNICODE).strip()
    clean = re.sub(r"\s+", " ", clean)[:80].strip(" .")
    return f"Certificate - {clean}.pdf" if clean else f"Certificate_{cert_number}.pdf"


def _instructor_for(cert: Certificate, issuer: Optional[User], db: Session) -> Optional[User]:
    """Whose signature goes in the instructor slot: the issuer, else the course creator / path owner."""
    if issuer:
        return issuer
    if cert.course_id:
        c = db.query(Course).filter(Course.id == cert.course_id).first()
        return c.creator if c else None
    if cert.path_id:
        p = db.query(LearningPath).filter(LearningPath.id == cert.path_id).first()
        return db.query(User).filter(User.id == p.owner_id).first() if p and p.owner_id else None
    return None


def _signing_kwargs(cert: Certificate, instructor: Optional[User], db: Session) -> dict:
    """Signature images + verification link for the branded PDF (all optional)."""
    from app.services import signatures as sig
    signer, title = sig.platform_signer(db)
    cfg = get_app_config()
    front = cfg.hosting_config.frontend_url.rstrip("/")
    return {
        "instructor_signature": sig.to_bytes(instructor.signature_b64) if instructor else None,
        "platform_signature": sig.to_bytes(signer.signature_b64) if signer else None,
        "platform_signer_name": (signer.name or signer.username) if signer else None,
        "platform_signer_title": title,
        "verify_url": f"{front}/verify/{cert.cert_number}",
    }


def _content_disposition(name: str) -> str:
    from urllib.parse import quote
    ascii_name = name.encode("ascii", "ignore").decode() or "Certificate.pdf"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'


@router.get("/{cert_id}/pdf", summary="Download the certificate PDF (holder, issuer, creator or admin)")
async def certificate_pdf(cert_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Streams the PDF itself (no redirect), so the browser can save it from an authenticated request."""
    cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
    if not cert or not _may_download(cert, user, db):
        raise HTTPException(status_code=404, detail="Certificate not found")
    if cert.status != CertStatus.issued and not user.is_admin():
        raise HTTPException(status_code=400, detail="Certificate is not active")
    cfg = get_app_config()
    owner = db.query(User).filter(User.id == cert.user_id).first()
    issuer = db.query(User).filter(User.id == cert.issued_by_id).first() if cert.issued_by_id else None
    course = db.query(Course).filter(Course.id == cert.course_id).first() if cert.course_id else None
    teacher = _instructor_for(cert, issuer, db)
    instructor = (teacher.name or teacher.username) if teacher else None
    title = _cert_title(cert, db)
    with tempfile.TemporaryDirectory() as tmp_dir:
        filename = generate_certificate_pdf(
            student_name=owner.name or owner.username, course_title=title,
            cert_number=cert.cert_number, issued_date=cert.issued_at, instructor_name=instructor,
            platform_name=cfg.general_config.site_name, output_dir=tmp_dir,
            is_path=bool(cert.path_id and not cert.course_id),
            **_signing_kwargs(cert, teacher, db))
        if not filename:
            raise HTTPException(status_code=500, detail="PDF generation failed")
        data = (Path(tmp_dir) / filename).read_bytes()
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": _content_disposition(_file_name(title, cert.cert_number)), "Cache-Control": "private, no-store"})


@router.get("/verify/{cert_number}", summary="Public: confirm a certificate is genuine")
async def verify_certificate(cert_number: str, db: Session = Depends(get_db)):
    """Only what a verifier needs: holder name, what it was for, who issued it, when, and whether it is still valid."""
    c = db.query(Certificate).options(joinedload(Certificate.user), joinedload(Certificate.issued_by)).filter(
        Certificate.cert_number == cert_number).first()
    if not c:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return {
        "cert_number": c.cert_number, "valid": c.status == CertStatus.issued,
        "holder": (c.user.name or c.user.username) if c.user else None, "title": _cert_title(c, db),
        "issued_by": (c.issued_by.name or c.issued_by.username) if c.issued_by else get_app_config().general_config.site_name,
        "issued_at": c.issued_at,
    }


# @router.get("/{cert_id}/download")
# async def download_certificate(
#     cert_id: int,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     """Download a certificate as PDF. Generates if not already on disk."""
#     cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
#     if not cert:
#         raise HTTPException(status_code=404, detail="Certificate not found")

#     # Only owner or admin can download
#     if cert.user_id != user.id and not user.is_admin():
#         raise HTTPException(status_code=403, detail="Access denied")

#     if cert.status != CertStatus.issued:
#         raise HTTPException(status_code=400, detail="Certificate is not active")

#     cfg = get_app_config()
#     cert_dir = os.path.join(cfg.hosting_config.content_delivery.filesystem_base_path, "certificates")
#     os.makedirs(cert_dir, exist_ok=True)

#     # Check if PDF already exists
#     existing_filename = cert.cert_url.split("/")[-1] if cert.cert_url else None
#     existing_path = os.path.join(cert_dir, existing_filename) if existing_filename else None

#     if existing_path and os.path.exists(existing_path):
#         return FileResponse(
#             path=existing_path,
#             media_type="application/pdf",
#             filename=f"Certificate_{cert.cert_number}.pdf",
#         )

#     # Generate PDF
#     owner = db.query(User).filter(User.id == cert.user_id).first()
#     course = db.query(Course).filter(Course.id == cert.course_id).first() if cert.course_id else None

#     # Get instructor name
#     instructor_name = None
#     if course and course.creator:
#         instructor_name = course.creator.name

#     filename = generate_certificate_pdf(
#         student_name=owner.name or owner.username,
#         course_title=course.title if course else "Course Completion",
#         cert_number=cert.cert_number,
#         issued_date=cert.issued_at,
#         instructor_name=instructor_name,
#         platform_name=cfg.general_config.site_name,
#         output_dir=cert_dir,
#     )

#     if not filename:
#         # Fallback: return certificate info as JSON if PDF generation fails
#         raise HTTPException(
#             status_code=500,
#             detail="PDF generation failed. Install reportlab: pip install reportlab",
#         )

#     # Update cert URL in DB
#     cert_url = f"/uploads/certificates/{filename}"
#     cert.cert_url = cert_url
#     db.commit()

#     pdf_path = os.path.join(cert_dir, filename)
#     return FileResponse(
#         path=pdf_path,
#         media_type="application/pdf",
#         filename=f"Certificate_{cert.cert_number}.pdf",
#     )

# v2
@router.get("/{cert_id}/download")
async def download_certificate(cert_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")
    if cert.user_id != user.id and not user.is_admin():
        raise HTTPException(status_code=403, detail="Access denied")
    if cert.status != CertStatus.issued:
        raise HTTPException(status_code=400, detail="Certificate is not active")

    if cert.cert_url and cert.cert_url.startswith("http"):
        return RedirectResponse(url=cert.cert_url, status_code=302)

    cfg = get_app_config()
    owner = db.query(User).filter(User.id == cert.user_id).first()
    course = db.query(Course).filter(Course.id == cert.course_id).first() if cert.course_id else None
    instructor_name = course.creator.name if course and course.creator else None

    with tempfile.TemporaryDirectory() as tmp_dir:
        filename = generate_certificate_pdf(
            student_name=owner.name or owner.username,
            course_title=_cert_title(cert, db),
            is_path=bool(cert.path_id and not cert.course_id),
            cert_number=cert.cert_number,
            issued_date=cert.issued_at,
            instructor_name=instructor_name,
            platform_name=cfg.general_config.site_name,
            output_dir=tmp_dir,
            **_signing_kwargs(cert, course.creator if course else None, db),
        )
        if not filename:
            raise HTTPException(status_code=500, detail="PDF generation failed. Install reportlab: pip install reportlab")

        pdf_bytes = (Path(tmp_dir) / filename).read_bytes()

    url = upload_file(pdf_bytes, _file_name(_cert_title(cert, db), cert.cert_number), folder="certificates")
    cert.cert_url = url
    db.commit()

    return RedirectResponse(url=url, status_code=302)

@router.post("/{cert_id}/revoke", dependencies=[Depends(require_admin)])
async def revoke_certificate(cert_id: int, db: Session = Depends(get_db)):
    cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")
    cert.status = CertStatus.revoked
    db.commit()
    return {"message": "Certificate revoked"}


@router.post("/{cert_id}/reinstate", dependencies=[Depends(require_admin)])
async def reinstate_certificate(cert_id: int, db: Session = Depends(get_db)):
    cert = db.query(Certificate).filter(Certificate.id == cert_id).first()
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")
    cert.status = CertStatus.issued
    db.commit()
    return {"message": "Certificate reinstated"}
