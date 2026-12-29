import base64
from io import BytesIO

from PIL import Image, ImageDraw

from app.services import signatures as svc
from tests.conftest import H

S = "/api/v1/signature"


def _sig_png(opaque=True):
    im = Image.new("RGB" if opaque else "RGBA", (500, 200), "white" if opaque else (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.line([(40, 150), (150, 40), (250, 160), (420, 60)], fill=(10, 10, 60), width=6)
    b = BytesIO(); im.save(b, "PNG"); return b.getvalue()


def _up(client, user, data, name="s.png", ctype="image/png"):
    return client.put(f"{S}/me", files={"file": (name, data, ctype)}, headers=H(user))


def test_upload_makes_background_transparent(client, make):
    u = make.user("creator")
    r = _up(client, u, _sig_png())
    assert r.status_code == 200 and r.json()["has_signature"]
    img = Image.open(BytesIO(base64.b64decode(r.json()["data_url"].split(",")[1])))
    assert img.mode == "RGBA" and img.getchannel("A").getextrema()[0] == 0
    assert img.width <= 600 and img.height <= 200


def test_rejects_bad_files(client, make):
    u = make.user("creator")
    assert _up(client, u, b"not an image").status_code == 400
    blank = BytesIO(); Image.new("RGB", (100, 50), "white").save(blank, "PNG")
    assert _up(client, u, blank.getvalue()).status_code == 400
    assert _up(client, u, b"x" * (svc.MAX_UPLOAD + 1)).status_code == 400


def test_delete_and_privacy(client, make):
    a, b = make.user("creator"), make.user("creator")
    _up(client, a, _sig_png())
    assert client.get(f"{S}/me", headers=H(b)).json()["has_signature"] is False
    assert client.delete(f"{S}/me", headers=H(a)).json()["has_signature"] is False


def test_students_cannot_upload(client, make):
    s = make.user("student")
    assert _up(client, s, _sig_png()).status_code in (401, 403)


def test_first_admin_becomes_platform_signer_and_title_editable(client, make):
    admin = make.user("admin")
    r = _up(client, admin, _sig_png())
    assert r.json()["platform"]["is_signer"] is True
    r = client.put(f"{S}/platform", json={"title": "Chief Executive"}, headers=H(admin))
    assert r.json()["platform"]["title"] == "Chief Executive"
    other = make.user("admin")
    assert client.put(f"{S}/platform", json={"signer_id": other.id}, headers=H(admin)).status_code == 400
    creator = make.user("creator")
    assert client.put(f"{S}/platform", json={"title": "x"}, headers=H(creator)).status_code == 403


def test_certificate_pdf_has_signatures(client, make, db):
    from app.services.certificate_service import generate_certificate_pdf
    import tempfile, pathlib
    png = base64.b64decode(svc.process_signature(_sig_png()))
    with tempfile.TemporaryDirectory() as d:
        f = generate_certificate_pdf("Ada Lovelace", "Intro to Python", "ILT-TEST00000001", output_dir=d,
                                     instructor_name="Grace Hopper", instructor_signature=png,
                                     platform_signature=png, platform_signer_name="Edet", platform_signer_title="Director",
                                     verify_url="https://x.test/verify/ILT-TEST00000001")
        data = (pathlib.Path(d) / f).read_bytes()
        plain = generate_certificate_pdf("Ada", "Intro", "ILT-TEST00000002", output_dir=d)
    assert data.startswith(b"%PDF") and plain
    assert len(data) > 5000
