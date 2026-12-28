from app.models import Certificate
from tests.conftest import H

C = "/api/v1/certificates"


def _cert(db, course, student, issuer=None, number="ILT-TEST-1"):
    c = Certificate(cert_number=number, user_id=student.id, course_id=course.id, issued_by_id=issuer.id if issuer else None)
    db.add(c); db.commit()
    return c


def test_certificate_pdf_access_rules(client, make, db):
    creator = make.user("creator")
    course = make.course(creator)
    st, stranger, admin = make.user("student"), make.user("student"), make.user("admin")
    cert = _cert(db, course, st, creator)
    for u in (st, creator, admin):
        r = client.get(f"{C}/{cert.id}/pdf", headers=H(u))
        assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content[:4] == b"%PDF"
    assert client.get(f"{C}/{cert.id}/pdf", headers=H(stranger)).status_code == 404
    assert client.get(f"{C}/{cert.id}/pdf").status_code in (401, 403)
    other_creator = make.user("creator")
    assert client.get(f"{C}/{cert.id}/pdf", headers=H(other_creator)).status_code == 404


def test_revoked_certificate_not_downloadable_by_holder_but_visible_as_invalid(client, make, db):
    from app.models.courses import CertStatus
    creator = make.user("creator"); course = make.course(creator); st = make.user("student")
    cert = _cert(db, course, st, creator, "ILT-REV-1")
    cert.status = CertStatus.revoked; db.commit()
    assert client.get(f"{C}/{cert.id}/pdf", headers=H(st)).status_code == 400
    v = client.get(f"{C}/verify/ILT-REV-1").json()
    assert v["valid"] is False


def test_public_verify_exposes_no_private_data(client, make, db):
    creator = make.user("creator"); course = make.course(creator, title="Python 101"); st = make.user("student")
    _cert(db, course, st, creator, "ILT-OK-1")
    v = client.get(f"{C}/verify/ILT-OK-1").json()
    assert v["valid"] is True and v["title"] == "Python 101" and v["holder"]
    assert "email" not in str(v) and "user_id" not in v
    assert client.get(f"{C}/verify/NOPE").status_code == 404
