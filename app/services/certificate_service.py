"""
Certificate PDF Generator
Uses reportlab to create professional PDF certificates
"""
import os
import uuid
from io import BytesIO
from datetime import datetime
from typing import Optional
import logging

logger = logging.getLogger(__name__)


PRIMARY = "#5826ee"
ACCENT = "#f38207"
INK = "#1f1b3a"
MUTED = "#6b6880"
LOGO_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "images", "logos", "favicon.png")


def _faded_logo(alpha: float):
    """Logo with its opacity scaled down (watermark). Returns an ImageReader or None."""
    try:
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        im = Image.open(LOGO_PATH).convert("RGBA")
        im.putalpha(im.getchannel("A").point(lambda v: int(v * alpha)))
        buf = BytesIO()
        im.save(buf, "PNG")
        buf.seek(0)
        return ImageReader(buf)
    except Exception as e:  # branding must never block certificate generation
        logger.warning("Certificate logo unavailable: %s", e)
        return None


def generate_certificate_pdf(
    student_name: str,
    course_title: str,
    cert_number: str,
    issued_date: Optional[datetime] = None,
    instructor_name: Optional[str] = None,
    platform_name: str = "Intellect",
    output_dir: str = "./uploads/certificates",
    instructor_signature: Optional[bytes] = None,
    platform_signer_name: Optional[str] = None,
    platform_signer_title: Optional[str] = None,
    platform_signature: Optional[bytes] = None,
    verify_url: Optional[str] = None,
    is_path: bool = False,
) -> Optional[str]:
    """
    Generate a branded PDF certificate and save to disk.
    Returns the filename (relative to output_dir), or None on failure.
    Signatures are optional PNG bytes; a plain line is drawn when absent.
    """
    try:
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        os.makedirs(output_dir, exist_ok=True)
        filename = f"cert_{cert_number.lower().replace('-', '_')}.pdf"
        filepath = os.path.join(output_dir, filename)
        issued_date = issued_date or datetime.utcnow()

        W, H = landscape(A4)
        c = canvas.Canvas(filepath, pagesize=landscape(A4))
        c.setTitle(f"Certificate - {course_title}")
        c.setAuthor(platform_name)
        hexc = colors.HexColor

        # Light background and thin brand frame
        c.setFillColor(hexc("#fcfbff"))
        c.rect(0, 0, W, H, fill=1, stroke=0)
        c.setStrokeColor(hexc(PRIMARY))
        c.setLineWidth(1.2)
        c.rect(12*mm, 12*mm, W - 24*mm, H - 24*mm, fill=0, stroke=1)
        c.setStrokeColor(hexc("#d9d0fb"))
        c.setLineWidth(0.6)
        c.rect(15*mm, 15*mm, W - 30*mm, H - 30*mm, fill=0, stroke=1)
        # Accent corner bars
        c.setFillColor(hexc(ACCENT))
        c.rect(12*mm, H - 12*mm - 1.2*mm, 28*mm, 1.2*mm, fill=1, stroke=0)
        c.rect(W - 40*mm, 12*mm, 28*mm, 1.2*mm, fill=1, stroke=0)

        # Watermark (very light logo, centred)
        wm = _faded_logo(0.07)
        if wm:
            size = 120*mm
            c.drawImage(wm, (W - size) / 2, (H - size) / 2 - 4*mm, size, size, mask="auto")

        # Header: logo + wordmark
        try:
            c.drawImage(ImageReader(LOGO_PATH), W/2 - 34*mm, H - 38*mm, 11*mm, 11*mm, mask="auto")
        except Exception:
            pass
        c.setFont("Helvetica-Bold", 20)
        c.setFillColor(hexc(PRIMARY))
        c.drawString(W/2 - 20*mm, H - 35*mm, platform_name)

        c.setFont("Helvetica", 9)
        c.setFillColor(hexc(ACCENT))
        c.drawCentredString(W/2, H - 54*mm, "C E R T I F I C A T E   O F   C O M P L E T I O N")

        c.setFont("Helvetica", 12)
        c.setFillColor(hexc(MUTED))
        c.drawCentredString(W/2, H - 72*mm, "This is to certify that")

        name_size = 34 if len(student_name) <= 28 else 26
        c.setFont("Helvetica-Bold", name_size)
        c.setFillColor(hexc(INK))
        c.drawCentredString(W/2, H - 90*mm, student_name)
        nw = min(c.stringWidth(student_name, "Helvetica-Bold", name_size) + 16*mm, W - 80*mm)
        c.setStrokeColor(hexc(PRIMARY))
        c.setLineWidth(0.8)
        c.line(W/2 - nw/2, H - 95*mm, W/2 + nw/2, H - 95*mm)

        c.setFont("Helvetica", 12)
        c.setFillColor(hexc(MUTED))
        c.drawCentredString(W/2, H - 107*mm, "has successfully completed the learning path" if is_path else "has successfully completed")

        title = course_title if len(course_title) <= 60 else course_title[:57] + "..."
        c.setFont("Helvetica-Bold", 20 if len(title) <= 40 else 16)
        c.setFillColor(hexc(PRIMARY))
        c.drawCentredString(W/2, H - 121*mm, title)

        # Signature row
        base_y = 42*mm
        cols = [W * 0.22, W * 0.50, W * 0.78]
        line_w = 58*mm
        c.setStrokeColor(hexc("#b9aef0"))
        c.setLineWidth(0.8)
        for cx in cols:
            c.line(cx - line_w/2, base_y, cx + line_w/2, base_y)

        def sign(cx, data):
            if not data:
                return
            try:
                img = ImageReader(BytesIO(data))
                iw, ih = img.getSize()
                scale = min((line_w - 6*mm) / iw, 16*mm / ih)
                w, h = iw * scale, ih * scale
                c.drawImage(img, cx - w/2, base_y + 1.5*mm, w, h, mask="auto")
            except Exception as e:
                logger.warning("Signature skipped: %s", e)

        sign(cols[1], instructor_signature)
        sign(cols[2], platform_signature)

        c.setFont("Helvetica-Bold", 10)
        c.setFillColor(hexc(INK))
        c.drawCentredString(cols[0], base_y + 3*mm, issued_date.strftime("%d %B %Y"))
        c.drawCentredString(cols[1], base_y - 5*mm, instructor_name or platform_name)
        c.drawCentredString(cols[2], base_y - 5*mm, platform_signer_name or platform_name)
        c.setFont("Helvetica", 8.5)
        c.setFillColor(hexc(MUTED))
        c.drawCentredString(cols[0], base_y - 5*mm, "Date of issue")
        c.drawCentredString(cols[1], base_y - 10*mm, "Path curator" if is_path else "Instructor")
        c.drawCentredString(cols[2], base_y - 10*mm, f"{platform_signer_title or 'Director'}, {platform_name}")

        # Footer: id + verification
        c.setFont("Helvetica", 7.5)
        c.setFillColor(hexc(MUTED))
        foot = f"Certificate ID: {cert_number}"
        if verify_url:
            foot += f"   ·   Verify at {verify_url}"
        c.drawCentredString(W/2, 20*mm, foot)

        c.save()
        logger.info(f"Certificate PDF generated: {filepath}")
        return filename

    except ImportError:
        logger.warning("reportlab not installed — skipping PDF generation. Run: pip install reportlab")
        return None
    except Exception as e:
        logger.error(f"Certificate generation failed: {e}")
        return None


def generate_cert_number() -> str:
    """Generate a unique certificate number."""
    import random, string
    prefix = "ILT"
    random_part = ''.join(random.choices(string.ascii_uppercase + string.digits, k=12))
    return f"{prefix}-{random_part}"
