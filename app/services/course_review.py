"""Automated course review.

Runs a fixed set of rule-based checks over a course (description, media, curriculum, content, pricing) and, when an
AI provider is configured, one extra pass that looks for misleading claims. It never changes anything by itself: the
caller decides what to do with the report (show it, block a submission, auto-approve).

Severity:
  blocker  the course is not publishable (missing basics). The creator must fix it before submitting.
  flag     something looks wrong or misleading. An admin must look; never auto-approved.
  warning  quality advice. Shown to the creator and the admin, does not stop anything.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List
from urllib.parse import urlparse

from sqlalchemy.orm import Session, joinedload

from app.models import Course, Lesson, Topic
from app.models.quizzes import LessonAssessment

logger = logging.getLogger(__name__)

PLACEHOLDERS = re.compile(r"^\s*(test|testing|untitled|new (lesson|topic|course)|lesson \d*|topic \d*|asdf+|lorem ipsum.*|todo|tbd|xxx+)\s*$", re.I)
MIN_DESCRIPTION, MIN_SHORT, MIN_TITLE = 100, 20, 8
FILE_TYPES = {"video", "pdf", "image", "ppt", "doc", "audio"}


def _issue(sev: str, code: str, message: str, where: str = "") -> Dict[str, str]:
    return {"severity": sev, "code": code, "message": message, "where": where}


def _plain(html: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _content_problem(c) -> str | None:
    t = getattr(c.content_type, "value", c.content_type)
    if t in FILE_TYPES:
        if not (c.file_path or c.url):
            return "has no uploaded file"
        if c.file_size_bytes is not None and c.file_size_bytes <= 0:
            return "is an empty file"
    elif t == "link":
        u = urlparse(c.url or "")
        if u.scheme not in ("http", "https") or not u.netloc:
            return "has no valid link"
    elif t == "text":
        if len(_plain(c.body)) < 20:
            return "has almost no text"
    return None


def static_checks(course: Course, db: Session) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    title = (course.title or "").strip()
    if len(title) < MIN_TITLE or PLACEHOLDERS.match(title):
        out.append(_issue("blocker", "title", "Give the course a clear, descriptive title.", "Details"))
    desc = _plain(course.description)
    if len(desc) < MIN_DESCRIPTION:
        out.append(_issue("blocker", "description", f"The description is too short ({len(desc)} characters). Explain what the course covers and who it is for (at least {MIN_DESCRIPTION}).", "Details"))
    if len(_plain(course.short_description)) < MIN_SHORT:
        out.append(_issue("warning", "short_description", "Add a one or two sentence summary; it appears on course cards and in search.", "Details"))
    if not course.thumbnail:
        out.append(_issue("blocker", "thumbnail", "Upload a course thumbnail.", "Media"))
    if not course.preview_video:
        out.append(_issue("warning", "preview_video", "A short preview video helps students decide to enrol.", "Media"))
    if not _plain(course.what_you_learn):
        out.append(_issue("warning", "outcomes", "List what students will learn.", "Details"))
    if not course.categories:
        out.append(_issue("warning", "category", "Choose at least one category so students can find the course.", "Details"))
    if (course.fee or 0) < 0:
        out.append(_issue("blocker", "price", "The price cannot be negative.", "Pricing"))

    lessons = db.query(Lesson).options(joinedload(Lesson.topics).joinedload(Topic.contents)).filter(
        Lesson.course_id == course.id).order_by(Lesson.order_index).all()
    if not lessons:
        out.append(_issue("blocker", "lessons", "Add at least one lesson.", "Curriculum"))
    kinds, total_contents = set(), 0
    for l in lessons:
        if PLACEHOLDERS.match(l.title or ""):
            out.append(_issue("warning", "lesson_title", f'Lesson "{l.title}" needs a meaningful title.', "Curriculum"))
        if not l.topics:
            out.append(_issue("blocker", "lesson_empty", f'Lesson "{l.title}" has no topics.', "Curriculum"))
        for t in l.topics:
            if PLACEHOLDERS.match(t.title or ""):
                out.append(_issue("warning", "topic_title", f'Topic "{t.title}" in "{l.title}" needs a meaningful title.', "Curriculum"))
            if not t.contents:
                out.append(_issue("blocker", "topic_empty", f'Topic "{t.title}" in "{l.title}" has no content.', "Curriculum"))
            for c in t.contents:
                total_contents += 1
                kinds.add(getattr(c.content_type, "value", c.content_type))
                prob = _content_problem(c)
                if prob:
                    out.append(_issue("blocker", "content_invalid", f'Content "{c.title or c.content_type}" in topic "{t.title}" {prob}.', "Curriculum"))
    if total_contents and len(kinds) == 1:
        out.append(_issue("warning", "single_format", "All the content is one format. Mixing video, reading material and exercises keeps students engaged.", "Curriculum"))
    has_assessment = db.query(LessonAssessment.id).filter(LessonAssessment.course_id == course.id).first() is not None
    if not has_assessment and "quiz" not in kinds:
        out.append(_issue("warning", "assessment", "No assessment yet. Optional, but recommended so students can check their progress.", "Assessments"))
    return out


def ai_checks(course: Course, db: Session) -> List[Dict[str, str]]:
    """One optional pass for misleading or unsafe claims. Returns [] if no provider is configured or the call fails."""
    try:
        from app.services import ai_providers
        if not ai_providers.build_chain():
            return []
        topics = [t.title for t in db.query(Topic).filter(Topic.course_id == course.id).order_by(Topic.id).limit(60)]
        prompt = (
            "You review online-course listings for a learning platform. Using ONLY the data below, report concrete problems: "
            "claims the curriculum does not support, guaranteed income/results, impersonation, plagiarism hints, "
            "offensive or unsafe material, or a description unrelated to the topics. Do not comment on style. "
            'Reply with JSON: {"flags": [{"message": "..."}]}; use an empty list when nothing is wrong.\n\n'
            f"Title: {course.title}\nSummary: {course.short_description}\nDescription: {_plain(course.description)[:2500]}\n"
            f"What students learn: {_plain(course.what_you_learn)[:800]}\nPrice: {course.fee}\nTopics: {topics}"
        )
        data, _ = ai_providers.complete_json(prompt, max_tokens=500, expect=dict)
        return [_issue("flag", "ai", str(f.get("message", ""))[:300], "Review") for f in (data.get("flags") or [])[:5] if f.get("message")]
    except Exception as e:  # the review must never fail because the AI is down
        logger.info("AI course check skipped: %s", e)
        return []


def review_course(course: Course, db: Session, use_ai: bool = True) -> Dict[str, Any]:
    issues = static_checks(course, db) + (ai_checks(course, db) if use_ai else [])
    count = lambda s: sum(1 for i in issues if i["severity"] == s)
    blockers, flags, warnings = count("blocker"), count("flag"), count("warning")
    verdict = "fail" if blockers else ("review" if flags else "pass")
    return {"verdict": verdict, "blockers": blockers, "flags": flags, "warnings": warnings,
            "ready": blockers == 0, "auto_approvable": verdict == "pass", "issues": issues}
