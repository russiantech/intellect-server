"""
Shared fixtures: a real FastAPI app wired to the real v1 router, backed by an in-memory
SQLite database. Auth is stubbed by an ``X-Test-User: <id>`` header so tests exercise the
real route logic, permissions and serialisers (not mocks of them).
"""
import os

os.environ.setdefault("APP_AUTH_JWT_SECRET_KEY", "test_secret_test_secret_test_secret_1")
os.environ.setdefault("LOG_DIR", "/tmp/intellect_test_logs")

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import auth as auth_deps
from app.api.v1_router import v1_router
from app.db.database import Base, get_db
from app.enums import CourseStatus
from app.models import Course, Enrollment, Role, User
from app.models.misc import Partnership, PartnershipStatus


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)          # also proves the schema has no index collisions
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    s = Session()
    yield s
    s.close()
    engine.dispose()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(v1_router)

    def _db():
        yield db

    async def _user(x_test_user: str = Header(None)):
        if not x_test_user:
            raise HTTPException(401, "Not authenticated")
        u = db.query(User).filter(User.id == int(x_test_user)).first()
        if not u:
            raise HTTPException(401, "Invalid token")
        return u

    async def _optional(x_test_user: str = Header(None)):
        return db.query(User).filter(User.id == int(x_test_user)).first() if x_test_user else None

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[auth_deps.get_current_user] = _user
    app.dependency_overrides[auth_deps.optional_user] = _optional
    return TestClient(app)


class Factory:
    def __init__(self, db):
        self.db = db
        self._n = 0

    def role(self, name):
        r = self.db.query(Role).filter(Role.name == name).first()
        if not r:
            r = Role(name=name, description=name)
            self.db.add(r)
            self.db.flush()
        return r

    def user(self, *roles, plan="free", verified=True, **kw):
        self._n += 1
        u = User(
            name=kw.pop("name", f"User {self._n}"), username=kw.pop("username", f"user{self._n}"),
            email=f"user{self._n}@example.com", password_hash="x", email_verified=verified,
            creator_plan=plan, **kw,
        )
        for r in roles:
            u.roles.append(self.role(r))
        if "creator" in roles:
            u.is_creator = True
            u.creator_approved = True
        self.db.add(u)
        self.db.commit()
        return u

    def course(self, creator=None, status=CourseStatus.published, **kw):
        self._n += 1
        c = Course(title=kw.pop("title", f"Course {self._n}"), slug=kw.pop("slug", f"course-{self._n}"),
                   status=status, creator_id=creator.id if creator else None, **kw)
        self.db.add(c)
        self.db.commit()
        return c

    def enroll(self, user, course):
        e = Enrollment(user_id=user.id, course_id=course.id)
        self.db.add(e)
        self.db.commit()
        return e

    def partnership(self, **kw):
        p = Partnership(org_name=kw.pop("org_name", "Acme Academy"), org_email="secret@acme.test",
                        org_phone="+234000", status=kw.pop("status", PartnershipStatus.active), **kw)
        self.db.add(p)
        self.db.commit()
        return p


@pytest.fixture()
def make(db):
    return Factory(db)


def H(user):
    return {"X-Test-User": str(user.id)}


@pytest.fixture(autouse=True)
def _clear_app_cache():
    """Process-wide cache must not leak between tests (ids repeat on each fresh in-memory DB)."""
    from app.core.performance.cache_config import cache
    for prefix in ("community:", "recs:", "paths:", "attendance:", "agencies:", "courses:", "meta:", "creator:", "assessments:"):
        cache.invalidate(prefix)
    yield
