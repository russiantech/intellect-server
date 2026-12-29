"""Certificate signatures: image cleaning and signer selection."""
import base64
from io import BytesIO
from typing import Optional, Tuple

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import User
from app.models.payments import PlatformSetting

MAX_UPLOAD = 2 * 1024 * 1024
MAX_SIZE = (600, 200)
KEY_SIGNER = "certificate_signer_user_id"
KEY_TITLE = "certificate_signer_title"
DEFAULT_TITLE = "Director"


def process_signature(raw: bytes) -> str:
    """Validate an uploaded image and return a trimmed, transparent-background PNG as base64."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    if not raw or len(raw) > MAX_UPLOAD:
        raise HTTPException(400, "Signature image must be under 2 MB")
    try:
        im = Image.open(BytesIO(raw))
        if im.format not in ("PNG", "JPEG"):
            raise HTTPException(400, "Use a PNG or JPEG image")
        im = ImageOps.exif_transpose(im).convert("RGBA")
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(400, "That file is not a valid image")
    if im.width * im.height > 25_000_000:
        raise HTTPException(400, "Image is too large")

    alpha = im.getchannel("A")
    if alpha.getextrema()[0] == 255:
        # Opaque scan/photo: turn paper-white into transparency, keep the ink.
        grey = ImageOps.autocontrast(im.convert("L"), cutoff=1)
        new_alpha = grey.point(lambda v: 0 if v > 225 else min(255, int((225 - v) * 255 / 160)))
        ink = Image.new("RGBA", im.size, (20, 24, 40, 0))
        ink.putalpha(new_alpha)
        im = ink
    bbox = im.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
    if not bbox:
        raise HTTPException(400, "No signature found in the image — use dark ink on a light background")
    im = im.crop(bbox)
    im.thumbnail(MAX_SIZE)
    out = BytesIO()
    im.save(out, "PNG", optimize=True)
    return base64.b64encode(out.getvalue()).decode()


def to_bytes(b64: Optional[str]) -> Optional[bytes]:
    try:
        return base64.b64decode(b64) if b64 else None
    except Exception:
        return None


def _get(db: Session, key: str) -> Optional[str]:
    row = db.query(PlatformSetting).filter(PlatformSetting.key == key).first()
    return row.value if row else None


def _set(db: Session, key: str, value: str, by: int) -> None:
    row = db.query(PlatformSetting).filter(PlatformSetting.key == key).first()
    if row:
        row.value, row.updated_by_id = value, by
    else:
        db.add(PlatformSetting(key=key, value=value, updated_by_id=by))


def platform_signer(db: Session) -> Tuple[Optional[User], str]:
    """The admin whose signature signs certificates on behalf of the platform, plus their title."""
    title = _get(db, KEY_TITLE) or DEFAULT_TITLE
    uid = _get(db, KEY_SIGNER)
    if uid and str(uid).isdigit():
        u = db.query(User).filter(User.id == int(uid)).first()
        if u and u.signature_b64:
            return u, title
    return None, title


def set_platform_signer(db: Session, admin: User, user_id: Optional[int], title: Optional[str]) -> None:
    if title is not None:
        _set(db, KEY_TITLE, title.strip()[:80] or DEFAULT_TITLE, admin.id)
    if user_id is not None:
        u = db.query(User).filter(User.id == user_id).first()
        if not u or not u.is_admin():
            raise HTTPException(400, "The platform signer must be an administrator")
        if not u.signature_b64:
            raise HTTPException(400, "That administrator has not uploaded a signature yet")
        _set(db, KEY_SIGNER, str(u.id), admin.id)
    db.commit()
