"""Signature management for certificates (own signature + platform signer)."""
import base64
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps.auth import require_admin, require_creator_or_admin
from app.db.database import get_db
from app.models import User
from app.services import signatures as svc

router = APIRouter(prefix="/signature", tags=["Signature"])


def _state(user: User, db: Session) -> dict:
    out = {"has_signature": bool(user.signature_b64),
           "data_url": f"data:image/png;base64,{user.signature_b64}" if user.signature_b64 else None}
    if user.is_admin():
        signer, title = svc.platform_signer(db)
        out["platform"] = {"signer_id": signer.id if signer else None,
                           "signer_name": (signer.name or signer.username) if signer else None,
                           "title": title,
                           "is_signer": bool(signer and signer.id == user.id)}
    return out


@router.get("/me")
async def my_signature(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    return _state(user, db)


@router.put("/me")
async def upload_signature(file: UploadFile = File(...), user: User = Depends(require_creator_or_admin),
                           db: Session = Depends(get_db)):
    user.signature_b64 = svc.process_signature(await file.read())
    # First admin to upload becomes the platform signer automatically.
    if user.is_admin():
        signer, _ = svc.platform_signer(db)
        if signer is None:
            svc.set_platform_signer(db, user, user.id, None)
    db.commit()
    db.refresh(user)
    return _state(user, db)


@router.delete("/me")
async def delete_signature(user: User = Depends(require_creator_or_admin), db: Session = Depends(get_db)):
    user.signature_b64 = None
    db.commit()
    return _state(user, db)


class PlatformIn(BaseModel):
    signer_id: Optional[int] = None
    title: Optional[str] = Field(None, max_length=80)


@router.put("/platform")
async def set_platform(payload: PlatformIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    svc.set_platform_signer(db, admin, payload.signer_id, payload.title)
    return _state(admin, db)
