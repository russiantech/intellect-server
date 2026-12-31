# """
# app/api/v1/lesson_assessments.py
# =================================
# Lesson-level assessment routes (classwork, homework, exams).

# All routes are prefixed /lesson-assessments.

# Endpoints
# ---------
# Student
#   GET  /lesson/{lesson_id}                    – list active assessments for a lesson
#   GET  /{assessment_id}                       – get assessment (strips answers)
#   POST /{assessment_id}/submit                – submit answers
#   GET  /submissions/my                        – student's own submissions
#   GET  /submissions/{submission_id}           – detail view of one submission

# AI grading
#   POST /submissions/{submission_id}/ai-grade  – AI grades open-ended questions

# Tutor / Admin
#   POST /submissions/{submission_id}/tutor-grade – tutor override
#   GET  /course/{course_id}/submissions         – all submissions for a course

# Creator / Admin CRUD
#   POST /                                      – create assessment
#   PUT  /{assessment_id}                       – update settings (replaces questions)
#   DELETE /{assessment_id}                     – soft-delete
#   POST /{assessment_id}/ai-generate-questions – AI-generate questions
# """

# from __future__ import annotations

# import logging
# import os
# import random
# from datetime import datetime, timezone
# from typing import Optional

# from fastapi import APIRouter, Depends, HTTPException, Query
# from sqlalchemy.orm import Session

# from app.api.deps.auth import (
#     get_current_user,
#     require_tutor_or_admin,
#     require_creator_or_admin,
# )
# from app.core.config import get_app_config
# from app.db.database import get_db
# from app.enums import SubmissionStatus, QuizQuestionType
# from app.models import Course, Enrollment, Lesson, User
# from app.models.quizzes import (
#     LessonAssessment,
#     LessonAssessmentQuestion,
#     LessonAssessmentSubmission,
# )
# from app.schemas.lesson_assessments import (
#     LessonAssessmentCreate,
#     LessonAssessmentUpdate,
#     LessonAssessmentSubmit,
#     LessonTutorGradeRequest,
# )
# from app.services.ai_grading import (
#     grade_question_batch,
#     generate_assessment_questions,
# )
# from app.services.quiz_grading import auto_grade_assessment

# router = APIRouter(prefix="/lesson-assessments", tags=["Lesson Assessments"])
# logger = logging.getLogger(__name__)


# # ══════════════════════════════════════════════════════════════════
# #  Serialisation helpers
# # ══════════════════════════════════════════════════════════════════

# def _serialize_assessment(a: LessonAssessment, include_answers: bool = False) -> dict:
#     questions = []
#     for q in a.questions:
#         qd: dict = {
#             "id":             q.id,
#             "body":           q.body,
#             "question_type":  q.question_type,
#             "marks":          q.marks,
#             "partial_credit": q.partial_credit,
#             "order_index":    q.order_index,
#         }
#         if include_answers:
#             qd["options"]        = q.options or []
#             qd["correct_answer"] = q.correct_answer
#             qd["explanation"]    = q.explanation
#         else:
#             raw = q.options or []
#             qd["options"] = [{"text": o["text"]} for o in raw]
#         questions.append(qd)

#     return {
#         "id":                  a.id,
#         "title":               a.title,
#         "instructions":        a.instructions,
#         "assessment_type":     a.assessment_type,
#         "lesson_id":           a.lesson_id,
#         "course_id":           a.course_id,
#         "total_marks":         a.total_marks,
#         "pass_mark":           a.pass_mark,
#         "max_attempts":        a.max_attempts,
#         "time_limit_minutes":  a.time_limit_minutes,
#         "due_date":            a.due_date,
#         "shuffle_questions":   a.shuffle_questions,
#         "show_answers_after":  a.show_answers_after,
#         "is_auto_graded":      a.is_auto_graded,
#         "is_active":           a.is_active,
#         "questions":           questions,
#         "questions_count":     len(questions),
#     }


# def _serialize_submission(sub: LessonAssessmentSubmission, show_detail: bool = True) -> dict:
#     return {
#         "id":             sub.id,
#         "assessment_id":  sub.assessment_id,
#         "user_id":        sub.user_id,
#         "score":          sub.score,
#         "max_score":      sub.max_score,
#         "percentage":     sub.percentage,
#         "passed":         sub.passed,
#         "status":         sub.status,
#         "attempt_number": sub.attempt_number,
#         "ai_feedback":    sub.ai_feedback,
#         "tutor_feedback": sub.tutor_feedback,
#         "submitted_at":   sub.submitted_at,
#         "graded_at":      sub.graded_at,
#         "result_detail":  sub.result_detail if show_detail else None,
#     }


# # ══════════════════════════════════════════════════════════════════
# #  Access helpers
# # ══════════════════════════════════════════════════════════════════

# def _is_staff(assessment: LessonAssessment, user: User, db: Session) -> bool:
#     if user.is_admin():
#         return True
#     course = db.query(Course).filter(Course.id == assessment.course_id).first()
#     return bool(course and course.creator_id == user.id)


# def _get_api_key(cfg) -> str:
#     return getattr(cfg.ai_config, "anthropic_api_key", "") or os.environ.get("ANTHROPIC_API_KEY", "")


# # ══════════════════════════════════════════════════════════════════
# #  Student Routes
# # ══════════════════════════════════════════════════════════════════

# @router.get("/lesson/{lesson_id}", summary="List assessments for a lesson (student)")
# async def get_lesson_assessments(
#     lesson_id: int,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     """Return active assessments for the given lesson (answers stripped for students)."""
#     lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
#     if not lesson:
#         raise HTTPException(404, "Lesson not found")

#     assessments = (
#         db.query(LessonAssessment)
#         .filter(
#             LessonAssessment.lesson_id == lesson_id,
#             LessonAssessment.is_active == True,
#         )
#         .all()
#     )

#     is_privileged = user.is_admin() or user.has_role("tutor")
#     return [_serialize_assessment(a, include_answers=is_privileged) for a in assessments]


# @router.get("/{assessment_id}", summary="Get assessment detail (student)")
# async def get_assessment(
#     assessment_id: int,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == assessment_id).first()
#     if not a:
#         raise HTTPException(404, "Assessment not found")
#     is_privileged = _is_staff(a, user, db)
#     data = _serialize_assessment(a, include_answers=is_privileged)
#     if a.shuffle_questions and not is_privileged:
#         random.shuffle(data["questions"])
#     return data


# @router.post("/{assessment_id}/submit", status_code=201, summary="Submit assessment answers")
# async def submit_assessment(
#     assessment_id: int,
#     payload: LessonAssessmentSubmit,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     """
#     Accept answers, auto-grade MCQ/T-F/fill_blank, optionally trigger AI
#     grading for open-ended questions if is_auto_graded=True.
#     """
#     a = db.query(LessonAssessment).filter(
#         LessonAssessment.id == assessment_id,
#         LessonAssessment.is_active == True,
#     ).first()
#     if not a:
#         raise HTTPException(404, "Assessment not found")

#     # Check attempt limit
#     prev_count = db.query(LessonAssessmentSubmission).filter(
#         LessonAssessmentSubmission.assessment_id == assessment_id,
#         LessonAssessmentSubmission.user_id == user.id,
#     ).count()
#     if prev_count >= a.max_attempts:
#         raise HTTPException(403, f"Maximum attempts ({a.max_attempts}) reached.")

#     # Check due date
#     if a.due_date and datetime.now(timezone.utc) > a.due_date:
#         raise HTTPException(400, "Submission deadline has passed.")

#     answer_map = {ans.question_id: ans.response for ans in payload.answers}
#     score, max_score, detail = auto_grade_assessment(a, answer_map)

#     needs_open = any(row["is_correct"] is None for row in detail)

#     if a.show_answers_after:
#         q_map = {q.id: q for q in a.questions}
#         for row in detail:
#             q = q_map.get(row["question_id"])
#             if q:
#                 row["correct_answer"] = q.correct_answer
#                 row["explanation"]    = q.explanation

#     percentage = round(score / max_score * 100, 1) if max_score else 0.0
#     passed     = percentage >= a.pass_mark

#     # Inline AI grading for open-ended if auto-graded
#     if needs_open and a.is_auto_graded:
#         cfg     = get_app_config()
#         api_key = _get_api_key(cfg)
#         q_map   = {q.id: q for q in a.questions}
#         items   = [
#             {
#                 "question_id":   row["question_id"],
#                 "question_type": row["question_type"],
#                 "body":          row["body"],
#                 "max_points":    row["max_points"],
#                 "response":      row["response"],
#                 "correct_answer": q_map[row["question_id"]].correct_answer
#                                   if row["question_id"] in q_map else None,
#             }
#             for row in detail
#             if row["is_correct"] is None
#         ]
#         ai_results = grade_question_batch(
#             items=items,
#             quiz_title=a.title,
#             pass_score=a.pass_mark / a.total_marks * 100 if a.total_marks else 70,
#             api_key=api_key,
#         )
#         ai_map = {r["question_id"]: r for r in ai_results}
#         for row in detail:
#             ai = ai_map.get(row["question_id"])
#             if ai:
#                 row["points_earned"] = ai["points_earned"]
#                 row["is_correct"]    = ai["is_correct"]
#                 row["ai_feedback"]   = ai.get("feedback", "")
#                 score               += ai["points_earned"]

#         percentage = round(score / max_score * 100, 1) if max_score else 0.0
#         passed     = percentage >= a.pass_mark
#         status     = SubmissionStatus.ai_graded
#     else:
#         status = SubmissionStatus.reviewing if needs_open else SubmissionStatus.returned

#     sub = LessonAssessmentSubmission(
#         assessment_id=assessment_id,
#         user_id=user.id,
#         answers=answer_map,
#         score=score,
#         max_score=max_score,
#         percentage=percentage,
#         passed=passed,
#         result_detail=detail,
#         status=status,
#         attempt_number=prev_count + 1,
#         submitted_at=datetime.now(timezone.utc),
#         graded_at=datetime.now(timezone.utc) if not needs_open else None,
#     )
#     db.add(sub)
#     db.commit()
#     db.refresh(sub)
#     return _serialize_submission(sub, show_detail=a.show_answers_after)


# @router.get("/submissions/my", summary="My submissions")
# async def my_submissions(
#     course_id: Optional[int] = None,
#     assessment_type: Optional[str] = None,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     q = db.query(LessonAssessmentSubmission).filter(
#         LessonAssessmentSubmission.user_id == user.id
#     )
#     if course_id:
#         q = q.join(LessonAssessmentSubmission.assessment).filter(
#             LessonAssessment.course_id == course_id
#         )
#     if assessment_type:
#         q = q.join(LessonAssessmentSubmission.assessment).filter(
#             LessonAssessment.assessment_type == assessment_type
#         )
#     subs = q.order_by(LessonAssessmentSubmission.submitted_at.desc()).all()
#     return [_serialize_submission(s, show_detail=False) for s in subs]


# @router.get("/submissions/{submission_id}", summary="Get submission detail")
# async def get_submission(
#     submission_id: int,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     sub = db.query(LessonAssessmentSubmission).filter(
#         LessonAssessmentSubmission.id == submission_id
#     ).first()
#     if not sub:
#         raise HTTPException(404, "Submission not found")
#     a        = db.query(LessonAssessment).filter(LessonAssessment.id == sub.assessment_id).first()
#     is_owner = sub.user_id == user.id
#     is_staff = _is_staff(a, user, db)
#     if not is_owner and not is_staff:
#         raise HTTPException(403, "Access denied")
#     show = is_staff or (a.show_answers_after and sub.status in (
#         SubmissionStatus.ai_graded, SubmissionStatus.returned
#     ))
#     return _serialize_submission(sub, show_detail=show)


# # ══════════════════════════════════════════════════════════════════
# #  AI Grading
# # ══════════════════════════════════════════════════════════════════

# @router.post("/submissions/{submission_id}/ai-grade", summary="AI-grade open-ended answers")
# async def ai_grade_submission(
#     submission_id: int,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     """
#     (Re-)run AI grading on all unanswered open-ended questions.
#     Only owner or staff can trigger.
#     """
#     sub = db.query(LessonAssessmentSubmission).filter(
#         LessonAssessmentSubmission.id == submission_id
#     ).first()
#     if not sub:
#         raise HTTPException(404, "Submission not found")
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == sub.assessment_id).first()
#     is_owner = sub.user_id == user.id
#     if not is_owner and not _is_staff(a, user, db):
#         raise HTTPException(403, "Access denied")

#     detail = sub.result_detail or []
#     q_map  = {q.id: q for q in a.questions}
#     pending = [
#         row for row in detail
#         if row.get("is_correct") is None
#     ]
#     if not pending:
#         return {"message": "No questions require AI grading", "submission": _serialize_submission(sub)}

#     cfg     = get_app_config()
#     api_key = _get_api_key(cfg)
#     items   = [
#         {
#             "question_id":   row["question_id"],
#             "question_type": row["question_type"],
#             "body":          row["body"],
#             "max_points":    row["max_points"],
#             "response":      row["response"],
#             "correct_answer": q_map[row["question_id"]].correct_answer
#                               if row["question_id"] in q_map else None,
#         }
#         for row in pending
#     ]

#     ai_results = grade_question_batch(
#         items=items,
#         quiz_title=a.title,
#         pass_score=a.pass_mark / a.total_marks * 100 if a.total_marks else 70,
#         api_key=api_key,
#     )
#     if not ai_results:
#         raise HTTPException(502, "AI grading unavailable — please grade manually")

#     ai_map      = {r["question_id"]: r for r in ai_results}
#     extra_score = 0.0
#     for row in detail:
#         ai = ai_map.get(row["question_id"])
#         if ai:
#             row["points_earned"] = ai["points_earned"]
#             row["is_correct"]    = ai["is_correct"]
#             row["ai_feedback"]   = ai.get("feedback", "")
#             extra_score         += ai["points_earned"]

#     new_score  = (sub.score or 0.0) + extra_score
#     new_pct    = round(new_score / (sub.max_score or 1) * 100, 1)
#     sub.result_detail = detail
#     sub.score         = new_score
#     sub.percentage    = new_pct
#     sub.passed        = new_pct >= a.pass_mark
#     sub.status        = SubmissionStatus.ai_graded
#     sub.graded_at     = datetime.now(timezone.utc)
#     db.commit()
#     db.refresh(sub)
#     return _serialize_submission(sub)


# # ══════════════════════════════════════════════════════════════════
# #  Tutor / Admin Routes
# # ══════════════════════════════════════════════════════════════════

# @router.post("/submissions/{submission_id}/tutor-grade", summary="Tutor override / review")
# async def tutor_grade_submission(
#     submission_id: int,
#     payload: LessonTutorGradeRequest,
#     user: User = Depends(get_current_user),
#     db: Session = Depends(get_db),
# ):
#     sub = db.query(LessonAssessmentSubmission).filter(
#         LessonAssessmentSubmission.id == submission_id
#     ).first()
#     if not sub:
#         raise HTTPException(404, "Submission not found")
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == sub.assessment_id).first()
#     if not _is_staff(a, user, db):
#         raise HTTPException(403, "Access denied")

#     if payload.answers:
#         detail = sub.result_detail or []
#         q_override = {item.question_id: item for item in payload.answers}
#         for row in detail:
#             override = q_override.get(row["question_id"])
#             if override:
#                 row["points_earned"]  = override.score
#                 row["tutor_feedback"] = override.feedback or ""
#                 row["is_correct"]     = override.score >= row["max_points"]
#         sub.result_detail = detail
#         sub.score         = sum(r.get("points_earned", 0.0) for r in detail)
#     elif payload.score_override is not None:
#         sub.score = payload.score_override

#     if sub.score is not None and sub.max_score:
#         sub.percentage = round(sub.score / sub.max_score * 100, 1)
#         sub.passed     = sub.percentage >= a.pass_mark

#     sub.tutor_feedback = payload.overall_feedback
#     sub.graded_by_id   = user.id
#     sub.status         = SubmissionStatus.returned
#     sub.graded_at      = datetime.now(timezone.utc)
#     db.commit()
#     db.refresh(sub)
#     return _serialize_submission(sub)


# @router.get("/course/{course_id}/submissions", summary="All submissions for a course (staff)")
# async def get_course_submissions(
#     course_id: int,
#     assessment_type: Optional[str] = None,
#     status: Optional[str] = None,
#     user: User = Depends(require_tutor_or_admin),
#     db: Session = Depends(get_db),
# ):
#     q = db.query(LessonAssessmentSubmission).join(
#         LessonAssessment,
#         LessonAssessmentSubmission.assessment_id == LessonAssessment.id,
#     ).filter(LessonAssessment.course_id == course_id)

#     if assessment_type:
#         q = q.filter(LessonAssessment.assessment_type == assessment_type)
#     if status:
#         q = q.filter(LessonAssessmentSubmission.status == status)

#     subs = q.order_by(LessonAssessmentSubmission.submitted_at.desc()).all()
#     return [_serialize_submission(s) for s in subs]


# # ══════════════════════════════════════════════════════════════════
# #  Creator / Admin CRUD
# # ══════════════════════════════════════════════════════════════════

# @router.post("/", status_code=201, summary="Create assessment (creator/admin)")
# async def create_assessment(
#     payload: LessonAssessmentCreate,
#     user: User = Depends(require_creator_or_admin),
#     db: Session = Depends(get_db),
# ):
#     course = db.query(Course).filter(Course.id == payload.course_id).first()
#     if not course:
#         raise HTTPException(404, "Course not found")
#     if not user.is_admin() and course.creator_id != user.id:
#         raise HTTPException(403, "Access denied")

#     a = LessonAssessment(
#         title=payload.title,
#         instructions=payload.instructions,
#         assessment_type=payload.assessment_type,
#         lesson_id=payload.lesson_id,
#         course_id=payload.course_id,
#         total_marks=payload.total_marks,
#         pass_mark=payload.pass_mark,
#         max_attempts=payload.max_attempts,
#         time_limit_minutes=payload.time_limit_minutes,
#         due_date=payload.due_date,
#         shuffle_questions=payload.shuffle_questions,
#         show_answers_after=payload.show_answers_after,
#         is_auto_graded=payload.is_auto_graded,
#     )
#     db.add(a)
#     db.flush()

#     for i, q in enumerate(payload.questions):
#         opts = (
#             [{"text": o.text, "is_correct": o.is_correct} for o in q.options]
#             if q.options else None
#         )
#         db.add(LessonAssessmentQuestion(
#             assessment_id=a.id,
#             body=q.body,
#             question_type=q.question_type,
#             options=opts,
#             correct_answer=q.correct_answer,
#             explanation=q.explanation,
#             marks=q.marks,
#             partial_credit=q.partial_credit,
#             order_index=q.order_index if q.order_index is not None else i,
#         ))

#     db.commit()
#     db.refresh(a)
#     return _serialize_assessment(a, include_answers=True)


# @router.put("/{assessment_id}", summary="Update assessment (creator/admin)")
# async def update_assessment(
#     assessment_id: int,
#     payload: LessonAssessmentUpdate,
#     user: User = Depends(require_creator_or_admin),
#     db: Session = Depends(get_db),
# ):
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == assessment_id).first()
#     if not a:
#         raise HTTPException(404, "Assessment not found")
#     if not _is_staff(a, user, db):
#         raise HTTPException(403, "Access denied")

#     for k, v in payload.model_dump(exclude_none=True).items():
#         setattr(a, k, v)
#     db.commit()
#     return _serialize_assessment(a, include_answers=True)


# @router.delete("/{assessment_id}", summary="Delete assessment (creator/admin)")
# async def delete_assessment(
#     assessment_id: int,
#     user: User = Depends(require_creator_or_admin),
#     db: Session = Depends(get_db),
# ):
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == assessment_id).first()
#     if not a:
#         raise HTTPException(404, "Assessment not found")
#     if not _is_staff(a, user, db):
#         raise HTTPException(403, "Access denied")
#     a.is_active = False
#     db.commit()
#     return {"message": "Assessment deactivated"}


# @router.post("/{assessment_id}/ai-generate-questions",
#              summary="AI-generate assessment questions (creator/admin)")
# async def ai_generate_questions(
#     assessment_id: int,
#     count: int = Query(10, ge=1, le=30),
#     question_types: str = Query("mcq,short_answer,essay"),
#     user: User = Depends(require_creator_or_admin),
#     db: Session = Depends(get_db),
# ):
#     """Generate draft questions for an assessment. Nothing is persisted here."""
#     a = db.query(LessonAssessment).filter(LessonAssessment.id == assessment_id).first()
#     if not a:
#         raise HTTPException(404, "Assessment not found")

#     lesson = db.query(Lesson).filter(Lesson.id == a.lesson_id).first()
#     lesson_title = lesson.title if lesson else a.title

#     cfg     = get_app_config()
#     api_key = _get_api_key(cfg)

#     questions = generate_assessment_questions(
#         lesson_title=lesson_title,
#         assessment_type=a.assessment_type,
#         count=count,
#         question_types=question_types,
#         api_key=api_key,
#     )
#     if not questions:
#         raise HTTPException(502, "AI generation failed — add questions manually")
#     return {"questions": questions, "count": len(questions)}




# v3
"""
app/api/v1/lesson_assessments.py  v3
=====================================
• Questions persist: create / update / delete / reorder (per question or bulk sync via PUT).
• Staff (admin, tutor, the course's creator) see answers; students never do. Caches are split by
  audience and only the answer-free student view is cached.
• Students must be enrolled to read / take an assessment; attempts, due date and pass mark are enforced.
• pass_mark is a percentage; total_marks always equals the sum of question marks.
• AI work runs in a worker thread and falls back across models (see app/services/ai_providers.py).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import random
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session, joinedload, subqueryload

from app.api.deps.auth import (
    get_current_user,
    require_creator_or_admin,
)
from app.core.config import get_app_config
from app.db.database import get_db
from app.enums import SubmissionStatus, QuizQuestionType
from app.models import Course, Enrollment, Lesson, User
from app.models.payments import EnrollmentStatus
from app.models.quizzes import (
    LessonAssessment,
    LessonAssessmentQuestion,
    LessonAssessmentSubmission,
)
from app.schemas.lesson_assessments import (
    LessonAssessmentCreate,
    LessonAssessmentQuestionCreate,
    LessonAssessmentUpdate,
    LessonAssessmentSubmit,
    LessonQuestionsSync,
    LessonTutorGradeRequest,
)
from app.services.ai_grading import (
    grade_question_batch,
    generate_assessment_questions,
)
from app.services.quiz_grading import auto_grade_assessment
from app.core.performance.cache_config import cache
from app.utils.helpers import _to_cacheable

router = APIRouter(prefix="/lesson-assessments", tags=["Lesson Assessments"])
logger = logging.getLogger(__name__)

MAX_RESPONSE_CHARS = 20000
OPEN_TYPES = (QuizQuestionType.short_answer, QuizQuestionType.essay, QuizQuestionType.file_upload)


# ══════════════════════════════════════════════════════════════════
#  Helpers
# ══════════════════════════════════════════════════════════════════

def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Naive datetimes (SQLite, some drivers) are treated as UTC so comparisons never raise."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _qtype(v) -> str:
    return v.value if hasattr(v, "value") else str(v)


def _serialize_question(q: LessonAssessmentQuestion, include_answers: bool) -> dict:
    qd: dict = {
        "id":             q.id,
        "body":           q.body,
        "question_type":  _qtype(q.question_type),
        "marks":          q.marks,
        "partial_credit": q.partial_credit,
        "order_index":    q.order_index,
    }
    raw = q.options or []
    if include_answers:
        qd["options"]        = raw
        qd["correct_answer"] = q.correct_answer
        qd["explanation"]    = q.explanation
    else:
        qd["options"] = [{"text": o.get("text", "")} for o in raw]
    return qd


def _serialize_assessment(a: LessonAssessment, include_answers: bool = False) -> dict:
    questions = [_serialize_question(q, include_answers)
                 for q in sorted(a.questions, key=lambda x: (x.order_index or 0, x.id))]
    return {
        "id":                  a.id,
        "title":               a.title,
        "instructions":        a.instructions,
        "assessment_type":     _qtype(a.assessment_type),
        "lesson_id":           a.lesson_id,
        "course_id":           a.course_id,
        "total_marks":         a.total_marks,
        "pass_mark":           a.pass_mark,          # percentage
        "max_attempts":        a.max_attempts,
        "time_limit_minutes":  a.time_limit_minutes,
        "due_date":            a.due_date,
        "shuffle_questions":   a.shuffle_questions,
        "show_answers_after":  a.show_answers_after,
        "is_auto_graded":      a.is_auto_graded,
        "is_active":           a.is_active,
        "questions":           questions,
        "questions_count":     len(questions),
    }


def _serialize_submission(sub: LessonAssessmentSubmission, show_detail: bool = True,
                          assessment: Optional[LessonAssessment] = None, student: Optional[User] = None) -> dict:
    out = {
        "id":             sub.id,
        "assessment_id":  sub.assessment_id,
        "user_id":        sub.user_id,
        "score":          sub.score,
        "max_score":      sub.max_score,
        "percentage":     sub.percentage,
        "passed":         sub.passed,
        "status":         _qtype(sub.status),
        "attempt_number": sub.attempt_number,
        "ai_feedback":    sub.ai_feedback,
        "tutor_feedback": sub.tutor_feedback,
        "submitted_at":   sub.submitted_at,
        "graded_at":      sub.graded_at,
        "result_detail":  sub.result_detail if show_detail else None,
    }
    if assessment is not None:
        out.update({
            "assessment_title": assessment.title,
            "assessment_type":  _qtype(assessment.assessment_type),
            "course_id":        assessment.course_id,
            "lesson_id":        assessment.lesson_id,
            "pass_mark":        assessment.pass_mark,
            "total_marks":      assessment.total_marks,
        })
    if student is not None:
        out["student_name"] = student.name or student.username
        out["student_email"] = student.email
    return out


def _course_creator_id(course_id: int, db: Session) -> Optional[int]:
    row = db.query(Course.creator_id).filter(Course.id == course_id).first()
    return row[0] if row else None


def _is_staff(assessment: LessonAssessment, user: User, db: Session) -> bool:
    """Admin or the creator of the assessment's course."""
    if user.is_admin():
        return True
    return _course_creator_id(assessment.course_id, db) == user.id


def _tutor_course_ids(user: User, db: Session) -> set:
    """Courses a tutor is approved to teach (via tutor assignments)."""
    if not user.has_role("tutor"):
        return set()
    from app.models.misc import TutorAssignment
    from app.enums.core import TutorAssignmentStatus
    rows = db.query(TutorAssignment.course_id).filter(
        TutorAssignment.tutor_id == user.id,
        TutorAssignment.status == TutorAssignmentStatus.approved,
        TutorAssignment.course_id.isnot(None),
    ).all()
    return {r[0] for r in rows}


def _can_manage_course(course_id: int, user: User, db: Session) -> bool:
    """Admin, the course creator, or a tutor approved for the course: may see answers and grade."""
    if user.is_admin() or _course_creator_id(course_id, db) == user.id:
        return True
    return course_id in _tutor_course_ids(user, db)


def _can_review(assessment: LessonAssessment, user: User, db: Session) -> bool:
    return _can_manage_course(assessment.course_id, user, db)


def _is_enrolled(user: User, course_id: int, db: Session) -> bool:
    return db.query(Enrollment.id).filter(
        Enrollment.user_id == user.id,
        Enrollment.course_id == course_id,
        Enrollment.status.in_([EnrollmentStatus.active, EnrollmentStatus.completed]),
    ).first() is not None


def _get_api_key(cfg) -> str:
    return getattr(cfg.ai_config, "anthropic_api_key", "") or os.environ.get("ANTHROPIC_API_KEY", "")


def _invalidate_assessment_caches(assessment: LessonAssessment):
    if assessment.lesson_id:
        cache.invalidate(f"assessments:lesson:{assessment.lesson_id}:")
    cache.invalidate(f"assessments:detail:{assessment.id}:")


def _get_assessment(db: Session, assessment_id: int) -> LessonAssessment:
    a = db.query(LessonAssessment).options(
        subqueryload(LessonAssessment.questions),
    ).filter(LessonAssessment.id == assessment_id).first()
    if not a:
        raise HTTPException(404, "Assessment not found")
    return a


# ── Question validation / normalisation ──────────────────────────

def _clean_question(q: LessonAssessmentQuestionCreate, position: int) -> dict:
    """Validate one question and normalise it to the exact shape the grader expects."""
    label = f"Question {position + 1}"
    body = (q.body or "").strip()
    if not body:
        raise HTTPException(422, f"{label}: the question text is required.")
    if q.marks is None or q.marks <= 0:
        raise HTTPException(422, f"{label}: marks must be greater than 0.")
    qt = q.question_type
    qts = _qtype(qt)
    out = {
        "body": body, "question_type": qt, "marks": float(q.marks),
        "partial_credit": bool(q.partial_credit), "options": None,
        "correct_answer": (q.correct_answer or "").strip() or None,
        "explanation": (q.explanation or "").strip() or None,
    }

    if qts in ("mcq", "multi_select"):
        opts, seen = [], set()
        for o in (q.options or []):
            t = (o.text or "").strip()
            if not t:
                continue
            if t.lower() in seen:
                raise HTTPException(422, f"{label}: duplicate option '{t}'.")
            seen.add(t.lower())
            opts.append({"text": t, "is_correct": bool(o.is_correct)})
        if len(opts) < 2:
            raise HTTPException(422, f"{label}: add at least two answer options.")
        correct = [o["text"] for o in opts if o["is_correct"]]
        if not correct:
            raise HTTPException(422, f"{label}: mark at least one option as correct.")
        if qts == "multi_select" and any("," in o["text"] for o in opts):
            raise HTTPException(422, f"{label}: options of a multiple-select question cannot contain commas.")
        if qts == "mcq" and len(correct) != 1:
            raise HTTPException(422, f"{label}: a single-answer question needs exactly one correct option.")
        out["options"] = opts
        out["correct_answer"] = correct[0] if qts == "mcq" else json.dumps(correct)
    elif qts == "true_false":
        ans = (out["correct_answer"] or "").lower()
        if ans not in ("true", "false"):
            raise HTTPException(422, f"{label}: choose True or False as the correct answer.")
        out["correct_answer"] = ans
        out["partial_credit"] = False
    elif qts == "fill_blank":
        if not out["correct_answer"]:
            raise HTTPException(422, f"{label}: enter the expected answer for the blank.")
    # short_answer / essay / file_upload: correct_answer is an optional model answer for the grader.
    return out


def _apply_question(q: LessonAssessmentQuestion, data: dict, order: int) -> None:
    q.body = data["body"]
    q.question_type = data["question_type"]
    q.options = data["options"]
    q.correct_answer = data["correct_answer"]
    q.explanation = data["explanation"]
    q.marks = data["marks"]
    q.partial_credit = data["partial_credit"]
    q.order_index = order


def _recalc_total(a: LessonAssessment) -> None:
    if a.questions:
        a.total_marks = round(sum(q.marks or 0 for q in a.questions), 2)


def _sync_questions(db: Session, a: LessonAssessment, items: List[LessonAssessmentQuestionCreate]) -> None:
    """Make the assessment's questions match `items` exactly (create / update by id / delete the rest)."""
    cleaned = [_clean_question(it, i) for i, it in enumerate(items)]   # validate everything first
    existing = {q.id: q for q in a.questions}
    keep = set()
    for i, (it, data) in enumerate(zip(items, cleaned)):
        if it.id is not None:
            q = existing.get(it.id)
            if q is None:
                raise HTTPException(422, f"Question {i + 1}: id {it.id} does not belong to this assessment.")
            _apply_question(q, data, i)
            keep.add(q.id)
        else:
            q = LessonAssessmentQuestion(assessment_id=a.id)
            _apply_question(q, data, i)
            db.add(q)
    for qid, q in existing.items():
        if qid not in keep:
            db.delete(q)
    db.flush()
    db.expire(a, ["questions"])
    _recalc_total(a)


# ── Student-facing summary ───────────────────────────────────────

def _attempt_summaries(db: Session, user: User, assessments: List[dict]) -> None:
    """Attach per-student attempt info to already-serialised (copied) student assessments."""
    ids = [a["id"] for a in assessments]
    subs = []
    if ids:
        subs = db.query(LessonAssessmentSubmission).filter(
            LessonAssessmentSubmission.user_id == user.id,
            LessonAssessmentSubmission.assessment_id.in_(ids),
        ).order_by(LessonAssessmentSubmission.attempt_number).all()
    by = {}
    for s in subs:
        by.setdefault(s.assessment_id, []).append(s)
    now = datetime.now(timezone.utc)
    for a in assessments:
        mine = by.get(a["id"], [])
        due = a.get("due_date")
        past_due = False
        if due:
            try:
                d = _aware(datetime.fromisoformat(str(due).replace("Z", "+00:00")))
                past_due = now > d
            except ValueError:
                past_due = False
        used = len(mine)
        best = max((s.percentage or 0 for s in mine), default=None)
        last = mine[-1] if mine else None
        a["my"] = {
            "attempts_used": used,
            "attempts_remaining": max(0, (a.get("max_attempts") or 1) - used),
            "best_percentage": best,
            "passed": any(s.passed for s in mine) if mine else None,
            "past_due": past_due,
            "can_attempt": used < (a.get("max_attempts") or 1) and not past_due,
            "last_submission": ({"id": last.id, "status": _qtype(last.status), "percentage": last.percentage,
                                 "passed": last.passed, "submitted_at": last.submitted_at} if last else None),
        }


def _student_view(a: LessonAssessment) -> dict:
    """The cached, answer-free representation (one cache entry shared by all students)."""
    return _to_cacheable(_serialize_assessment(a, include_answers=False))


# ══════════════════════════════════════════════════════════════════
#  Read routes
# ══════════════════════════════════════════════════════════════════

@router.get("/lesson/{lesson_id}", summary="List assessments for a lesson")
async def get_lesson_assessments(
    lesson_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(404, "Lesson not found")

    if _can_manage_course(lesson.course_id, user, db):   # staff view: includes answers, never cached
        rows = (
            db.query(LessonAssessment)
            .options(subqueryload(LessonAssessment.questions))
            .filter(LessonAssessment.lesson_id == lesson_id, LessonAssessment.is_active == True)  # noqa: E712
            .order_by(LessonAssessment.id).all()
        )
        return [_serialize_assessment(a, include_answers=True) for a in rows]

    if not _is_enrolled(user, lesson.course_id, db):
        return []

    # Not cached on purpose: the app runs several worker processes with in-process caches, so a cached
    # list would keep serving "no assessments" to some workers after a creator adds one.
    rows = (
        db.query(LessonAssessment)
        .options(subqueryload(LessonAssessment.questions))
        .filter(LessonAssessment.lesson_id == lesson_id, LessonAssessment.is_active == True)  # noqa: E712
        .order_by(LessonAssessment.id).all()
    )
    data = [_student_view(a) for a in rows]
    for a in data:
        if a.get("shuffle_questions"):
            random.shuffle(a["questions"])
    _attempt_summaries(db, user, data)
    return data


@router.get("/available", summary="Assessments in my enrolled courses (taken or not)")
async def available_assessments(
    course_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    enrolled = {r[0] for r in db.query(Enrollment.course_id).filter(
        Enrollment.user_id == user.id,
        Enrollment.status.in_([EnrollmentStatus.active, EnrollmentStatus.completed]),
    ).all()}
    if course_id:
        enrolled &= {course_id}
    if not enrolled:
        return []
    rows = (
        db.query(LessonAssessment, Course.title, Lesson.title)
        .join(Course, Course.id == LessonAssessment.course_id)
        .outerjoin(Lesson, Lesson.id == LessonAssessment.lesson_id)
        .options(subqueryload(LessonAssessment.questions))
        .filter(LessonAssessment.course_id.in_(enrolled), LessonAssessment.is_active == True)  # noqa: E712
        .order_by(LessonAssessment.due_date.is_(None), LessonAssessment.due_date, LessonAssessment.id)
        .all()
    )
    out = []
    for a, course_title, lesson_title in rows:
        if not a.questions:
            continue                       # nothing to take yet
        d = _student_view(a)
        d.pop("questions", None)           # list view: no question bodies
        d["course_title"] = course_title
        d["lesson_title"] = lesson_title
        out.append(d)
    _attempt_summaries(db, user, out)
    return out


@router.get("/submissions/my", summary="My submissions")
async def my_submissions(
    course_id: Optional[int] = None,
    assessment_id: Optional[int] = None,
    assessment_type: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = (
        db.query(LessonAssessmentSubmission)
        .join(LessonAssessment, LessonAssessmentSubmission.assessment_id == LessonAssessment.id)
        .options(joinedload(LessonAssessmentSubmission.assessment))
        .filter(LessonAssessmentSubmission.user_id == user.id)
    )
    if course_id:
        q = q.filter(LessonAssessment.course_id == course_id)
    if assessment_id:
        q = q.filter(LessonAssessmentSubmission.assessment_id == assessment_id)
    if assessment_type:
        q = q.filter(LessonAssessment.assessment_type == assessment_type)
    subs = q.order_by(LessonAssessmentSubmission.submitted_at.desc()).limit(500).all()
    return [_serialize_submission(s, show_detail=False, assessment=s.assessment) for s in subs]


@router.get("/submissions/{submission_id}", summary="Get submission detail")
async def get_submission(
    submission_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sub = db.query(LessonAssessmentSubmission).filter(
        LessonAssessmentSubmission.id == submission_id
    ).first()
    if not sub:
        raise HTTPException(404, "Submission not found")
    a = _get_assessment(db, sub.assessment_id)
    is_owner = sub.user_id == user.id
    reviewer = _can_review(a, user, db)
    if not is_owner and not reviewer:
        raise HTTPException(403, "Access denied")
    show = reviewer or (a.show_answers_after and sub.status in (
        SubmissionStatus.ai_graded, SubmissionStatus.returned
    ))
    student = db.query(User).filter(User.id == sub.user_id).first() if reviewer else None
    return _serialize_submission(sub, show_detail=show, assessment=a, student=student)


@router.get("/staff/submissions", summary="Submissions across every course I can grade (staff)")
async def staff_submissions(
    status: Optional[str] = None,
    course_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = (
        db.query(LessonAssessmentSubmission, User)
        .join(LessonAssessment, LessonAssessmentSubmission.assessment_id == LessonAssessment.id)
        .join(User, User.id == LessonAssessmentSubmission.user_id)
        .options(joinedload(LessonAssessmentSubmission.assessment))
    )
    if not user.is_admin():
        mine = {r[0] for r in db.query(Course.id).filter(Course.creator_id == user.id).all()} | _tutor_course_ids(user, db)
        if not mine:
            raise HTTPException(403, "Tutor, course creator or Admin access required")
        q = q.filter(LessonAssessment.course_id.in_(mine))
    if course_id:
        q = q.filter(LessonAssessment.course_id == course_id)
    if status:
        q = q.filter(LessonAssessmentSubmission.status == status)
    rows = q.order_by(LessonAssessmentSubmission.submitted_at.desc()).limit(500).all()
    return [_serialize_submission(s, assessment=s.assessment, student=u) for s, u in rows]


@router.get("/course/{course_id}/submissions", summary="All submissions for a course (staff)")
async def get_course_submissions(
    course_id: int,
    assessment_id: Optional[int] = None,
    assessment_type: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _can_manage_course(course_id, user, db):
        raise HTTPException(403, "Tutor, course creator or Admin access required")
    q = (
        db.query(LessonAssessmentSubmission, User)
        .join(LessonAssessment, LessonAssessmentSubmission.assessment_id == LessonAssessment.id)
        .join(User, User.id == LessonAssessmentSubmission.user_id)
        .options(joinedload(LessonAssessmentSubmission.assessment))
        .filter(LessonAssessment.course_id == course_id)
    )
    if assessment_id:
        q = q.filter(LessonAssessmentSubmission.assessment_id == assessment_id)
    if assessment_type:
        q = q.filter(LessonAssessment.assessment_type == assessment_type)
    if status:
        q = q.filter(LessonAssessmentSubmission.status == status)
    rows = q.order_by(LessonAssessmentSubmission.submitted_at.desc()).limit(1000).all()
    return [_serialize_submission(s, assessment=s.assessment, student=u) for s, u in rows]


@router.get("/{assessment_id}", summary="Get assessment detail")
async def get_assessment(
    assessment_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    a = _get_assessment(db, assessment_id)
    if _can_review(a, user, db):                  # staff view: answers included, never cached
        return _serialize_assessment(a, include_answers=True)

    if not a.is_active:
        raise HTTPException(404, "Assessment not found")
    if not _is_enrolled(user, a.course_id, db):
        raise HTTPException(403, "Enroll in this course to take this assessment.")

    data = _student_view(a)
    if data.get("shuffle_questions"):
        random.shuffle(data["questions"])
    _attempt_summaries(db, user, [data])
    return data


# ══════════════════════════════════════════════════════════════════
#  Submit
# ══════════════════════════════════════════════════════════════════

def _open_items(detail: list, q_map: dict) -> list:
    return [
        {
            "question_id":   row["question_id"],
            "question_type": _qtype(row["question_type"]),
            "body":          row["body"],
            "max_points":    row["max_points"],
            "response":      row["response"],
            "correct_answer": q_map[row["question_id"]].correct_answer if row["question_id"] in q_map else None,
        }
        for row in detail if row["is_correct"] is None
    ]


def _normalise_detail(detail: list) -> list:
    for row in detail:
        row["question_type"] = _qtype(row["question_type"])
    return detail


@router.post("/{assessment_id}/submit", status_code=201, summary="Submit assessment answers")
async def submit_assessment(
    assessment_id: int,
    payload: LessonAssessmentSubmit,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.assessment_id is not None and payload.assessment_id != assessment_id:
        raise HTTPException(400, "assessment_id does not match the URL.")
    a = _get_assessment(db, assessment_id)
    if not a.is_active:
        raise HTTPException(404, "Assessment not found")
    if not a.questions:
        raise HTTPException(400, "This assessment has no questions yet.")
    if not _is_enrolled(user, a.course_id, db) and not _is_staff(a, user, db):
        raise HTTPException(403, "Enroll in this course to take this assessment.")

    prev_count = db.query(LessonAssessmentSubmission).filter(
        LessonAssessmentSubmission.assessment_id == assessment_id,
        LessonAssessmentSubmission.user_id == user.id,
    ).count()
    if prev_count >= (a.max_attempts or 1):
        raise HTTPException(403, f"Maximum attempts ({a.max_attempts}) reached.")

    if a.due_date and datetime.now(timezone.utc) > _aware(a.due_date):
        raise HTTPException(400, "Submission deadline has passed.")

    valid_ids = {q.id for q in a.questions}
    answer_map = {ans.question_id: (ans.response or "")[:MAX_RESPONSE_CHARS]
                  for ans in payload.answers if ans.question_id in valid_ids}
    score, max_score, detail = auto_grade_assessment(a, answer_map)
    _normalise_detail(detail)
    q_map = {q.id: q for q in a.questions}

    open_rows = [r for r in detail if r["is_correct"] is None]
    if open_rows and a.is_auto_graded:
        items = [i for i in _open_items(detail, q_map) if (i["response"] or "").strip()]
        # blank answers to open questions are simply 0 — no need to spend AI credit on them
        for row in detail:
            if row["is_correct"] is None and not (row["response"] or "").strip():
                row["is_correct"] = False
        ai_results = []
        if items:
            ai_results = await run_in_threadpool(
                grade_question_batch, items=items, quiz_title=a.title,
                pass_score=a.pass_mark, api_key=_get_api_key(get_app_config()),
            )
        ai_map = {r.get("question_id"): r for r in ai_results or []}
        for row in detail:
            ai = ai_map.get(row["question_id"])
            if ai and row["is_correct"] is None and ai.get("is_correct") is not None:
                pts = max(0.0, min(float(ai.get("points_earned", 0) or 0), float(row["max_points"])))
                row["points_earned"] = pts
                row["is_correct"]    = bool(ai["is_correct"])
                row["ai_feedback"]   = ai.get("feedback", "")
                score               += pts

    still_open = any(row["is_correct"] is None for row in detail)
    if a.show_answers_after:
        for row in detail:
            q = q_map.get(row["question_id"])
            if q:
                row["correct_answer"] = q.correct_answer
                row["explanation"]    = q.explanation

    percentage = round(score / max_score * 100, 1) if max_score else 0.0
    passed     = None if still_open else percentage >= a.pass_mark
    if still_open:
        status = SubmissionStatus.reviewing
    elif open_rows and a.is_auto_graded:
        status = SubmissionStatus.ai_graded
    else:
        status = SubmissionStatus.returned
    now = datetime.now(timezone.utc)

    sub = LessonAssessmentSubmission(
        assessment_id=assessment_id,
        user_id=user.id,
        answers=answer_map,
        score=score,
        max_score=max_score,
        percentage=percentage,
        passed=passed,
        result_detail=detail,
        status=status,
        attempt_number=prev_count + 1,
        submitted_at=now,
        graded_at=None if still_open else now,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return _serialize_submission(sub, show_detail=a.show_answers_after, assessment=a)


# ══════════════════════════════════════════════════════════════════
#  AI grading & tutor grading
# ══════════════════════════════════════════════════════════════════

@router.post("/submissions/{submission_id}/ai-grade", summary="AI-grade open-ended answers")
async def ai_grade_submission(
    submission_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sub = db.query(LessonAssessmentSubmission).filter(
        LessonAssessmentSubmission.id == submission_id
    ).first()
    if not sub:
        raise HTTPException(404, "Submission not found")
    a = _get_assessment(db, sub.assessment_id)
    if sub.user_id != user.id and not _can_review(a, user, db):
        raise HTTPException(403, "Access denied")

    detail  = _normalise_detail(list(sub.result_detail or []))
    q_map   = {q.id: q for q in a.questions}
    pending = [row for row in detail if row.get("is_correct") is None]
    if not pending:
        return {"message": "No questions require AI grading", "submission": _serialize_submission(sub, assessment=a)}

    items = _open_items(detail, q_map)
    ai_results = await run_in_threadpool(
        grade_question_batch, items=items, quiz_title=a.title,
        pass_score=a.pass_mark, api_key=_get_api_key(get_app_config()),
    )
    ai_map = {r.get("question_id"): r for r in ai_results or [] if r.get("is_correct") is not None}
    if not ai_map:
        raise HTTPException(502, "AI grading is unavailable right now — please grade manually or try again shortly.")

    extra = 0.0
    for row in detail:
        ai = ai_map.get(row["question_id"]) if row.get("is_correct") is None else None
        if ai:
            pts = max(0.0, min(float(ai.get("points_earned", 0) or 0), float(row["max_points"])))
            row["points_earned"] = pts
            row["is_correct"]    = bool(ai["is_correct"])
            row["ai_feedback"]   = ai.get("feedback", "")
            extra += pts

    sub.result_detail = detail
    sub.score         = (sub.score or 0.0) + extra
    sub.percentage    = round(sub.score / (sub.max_score or 1) * 100, 1)
    if any(r.get("is_correct") is None for r in detail):
        sub.status = SubmissionStatus.reviewing
        sub.passed = None
    else:
        sub.status = SubmissionStatus.ai_graded
        sub.passed = sub.percentage >= a.pass_mark
        sub.graded_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(sub)
    return _serialize_submission(sub, assessment=a)


@router.post("/submissions/{submission_id}/tutor-grade", summary="Tutor override / review")
async def tutor_grade_submission(
    submission_id: int,
    payload: LessonTutorGradeRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sub = db.query(LessonAssessmentSubmission).filter(
        LessonAssessmentSubmission.id == submission_id
    ).first()
    if not sub:
        raise HTTPException(404, "Submission not found")
    a = _get_assessment(db, sub.assessment_id)
    if not _can_review(a, user, db):
        raise HTTPException(403, "Access denied")

    if payload.answers:
        detail = _normalise_detail(list(sub.result_detail or []))
        overrides = {item.question_id: item for item in payload.answers}
        for row in detail:
            o = overrides.get(row["question_id"])
            if o:
                pts = max(0.0, min(float(o.score), float(row["max_points"])))
                row["points_earned"]  = pts
                row["tutor_feedback"] = o.feedback or ""
                row["is_correct"]     = pts >= row["max_points"]
        # any open row the tutor did not mark counts as 0 so the submission can be finalised
        for row in detail:
            if row.get("is_correct") is None:
                row["is_correct"] = False
        sub.result_detail = detail
        sub.score = round(sum(r.get("points_earned", 0.0) or 0.0 for r in detail), 2)
    elif payload.score_override is not None:
        sub.score = max(0.0, min(float(payload.score_override), float(sub.max_score or payload.score_override)))

    if sub.score is not None and sub.max_score:
        sub.percentage = round(sub.score / sub.max_score * 100, 1)
        sub.passed     = sub.percentage >= a.pass_mark

    sub.tutor_feedback = payload.overall_feedback
    sub.graded_by_id   = user.id
    sub.status         = SubmissionStatus.returned
    sub.graded_at      = datetime.now(timezone.utc)
    db.commit()
    db.refresh(sub)
    return _serialize_submission(sub, assessment=a)


# ══════════════════════════════════════════════════════════════════
#  Creator / Admin CRUD
# ══════════════════════════════════════════════════════════════════

@router.post("/", status_code=201, summary="Create assessment (creator/admin)")
async def create_assessment(
    payload: LessonAssessmentCreate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    course = db.query(Course).filter(Course.id == payload.course_id).first()
    if not course:
        raise HTTPException(404, "Course not found")
    if not user.is_admin() and course.creator_id != user.id:
        raise HTTPException(403, "Access denied")
    if not (payload.title or "").strip():
        raise HTTPException(422, "Title is required.")
    if payload.lesson_id is not None:
        lesson = db.query(Lesson).filter(Lesson.id == payload.lesson_id).first()
        if not lesson or lesson.course_id != payload.course_id:
            raise HTTPException(422, "That lesson does not belong to this course.")

    a = LessonAssessment(
        title=payload.title.strip(),
        instructions=payload.instructions,
        assessment_type=payload.assessment_type,
        lesson_id=payload.lesson_id,
        course_id=payload.course_id,
        total_marks=payload.total_marks,
        pass_mark=payload.pass_mark,
        max_attempts=payload.max_attempts,
        time_limit_minutes=payload.time_limit_minutes or None,
        due_date=payload.due_date,
        shuffle_questions=payload.shuffle_questions,
        show_answers_after=payload.show_answers_after,
        is_auto_graded=payload.is_auto_graded,
    )
    db.add(a)
    db.flush()
    if payload.questions:
        _sync_questions(db, a, payload.questions)
    db.commit()
    db.refresh(a)
    _invalidate_assessment_caches(a)
    return _serialize_assessment(a, include_answers=True)


_NULLABLE_UPDATE_FIELDS = {"instructions", "due_date", "time_limit_minutes"}


@router.put("/{assessment_id}", summary="Update assessment (creator/admin)")
async def update_assessment(
    assessment_id: int,
    payload: LessonAssessmentUpdate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _get_assessment(db, assessment_id)
    if not _is_staff(a, user, db):
        raise HTTPException(403, "Access denied")

    data = payload.model_dump(exclude_unset=True)
    questions = payload.questions if "questions" in data else None
    data.pop("questions", None)
    for k, v in data.items():
        if v is None and k not in _NULLABLE_UPDATE_FIELDS:
            continue
        if k == "title" and not str(v).strip():
            raise HTTPException(422, "Title cannot be empty.")
        if k == "time_limit_minutes" and not v:
            v = None
        setattr(a, k, v)
    if questions is not None:
        _sync_questions(db, a, questions)
    elif "total_marks" in data:
        _recalc_total(a)          # marks always follow the questions when there are any
    db.commit()
    db.refresh(a)
    _invalidate_assessment_caches(a)
    return _serialize_assessment(a, include_answers=True)


@router.delete("/{assessment_id}", summary="Delete assessment (creator/admin)")
async def delete_assessment(
    assessment_id: int,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = db.query(LessonAssessment).filter(LessonAssessment.id == assessment_id).first()
    if not a:
        raise HTTPException(404, "Assessment not found")
    if not _is_staff(a, user, db):
        raise HTTPException(403, "Access denied")
    a.is_active = False           # soft delete: submissions and grades are kept
    db.commit()
    _invalidate_assessment_caches(a)
    return {"message": "Assessment deactivated"}


# ── Per-question endpoints ───────────────────────────────────────

def _staff_assessment(db: Session, assessment_id: int, user: User) -> LessonAssessment:
    a = _get_assessment(db, assessment_id)
    if not _is_staff(a, user, db):
        raise HTTPException(403, "Access denied")
    return a


def _items_from(a: LessonAssessment) -> List[LessonAssessmentQuestionCreate]:
    from app.schemas.lesson_assessments import LessonAssessmentOptionCreate
    return [
        LessonAssessmentQuestionCreate(
            id=q.id, body=q.body, question_type=q.question_type,
            options=[LessonAssessmentOptionCreate(**o) for o in (q.options or [])] or None,
            correct_answer=q.correct_answer, explanation=q.explanation, marks=q.marks,
            partial_credit=q.partial_credit, order_index=q.order_index,
        )
        for q in sorted(a.questions, key=lambda x: (x.order_index or 0, x.id))
    ]


def _finish(db: Session, a: LessonAssessment) -> dict:
    db.commit()
    db.refresh(a)
    _invalidate_assessment_caches(a)
    return _serialize_assessment(a, include_answers=True)


@router.put("/{assessment_id}/questions", summary="Replace / reorder the full question list (creator/admin)")
async def sync_questions(
    assessment_id: int,
    payload: LessonQuestionsSync,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _staff_assessment(db, assessment_id, user)
    _sync_questions(db, a, payload.questions)
    return _finish(db, a)


@router.post("/{assessment_id}/questions", status_code=201, summary="Add a question (creator/admin)")
async def add_question(
    assessment_id: int,
    payload: LessonAssessmentQuestionCreate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _staff_assessment(db, assessment_id, user)
    payload.id = None
    items = _items_from(a) + [payload]
    _sync_questions(db, a, items)
    return _finish(db, a)


@router.put("/{assessment_id}/questions/{question_id}", summary="Update a question (creator/admin)")
async def update_question(
    assessment_id: int,
    question_id: int,
    payload: LessonAssessmentQuestionCreate,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _staff_assessment(db, assessment_id, user)
    if question_id not in {q.id for q in a.questions}:
        raise HTTPException(404, "Question not found")
    payload.id = question_id
    items = [payload if it.id == question_id else it for it in _items_from(a)]
    _sync_questions(db, a, items)
    return _finish(db, a)


@router.delete("/{assessment_id}/questions/{question_id}", summary="Delete a question (creator/admin)")
async def delete_question(
    assessment_id: int,
    question_id: int,
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _staff_assessment(db, assessment_id, user)
    if question_id not in {q.id for q in a.questions}:
        raise HTTPException(404, "Question not found")
    _sync_questions(db, a, [it for it in _items_from(a) if it.id != question_id])
    if not a.questions:
        a.total_marks = 0.0
    return _finish(db, a)


# ── AI question generation ───────────────────────────────────────

def _coerce_generated(raw: dict) -> Optional[dict]:
    """Turn a model's draft question into the exact create-payload shape, or None if unusable."""
    try:
        qt = QuizQuestionType(str(raw.get("question_type", "")).strip())
    except ValueError:
        return None
    opts = [{"text": str(o.get("text", "")).strip(), "is_correct": bool(o.get("is_correct"))}
            for o in (raw.get("options") or []) if isinstance(o, dict)]
    ca = raw.get("correct_answer")
    ca = None if ca is None else str(ca)
    try:
        marks = float(raw.get("marks") or 1.0)
    except (TypeError, ValueError):
        marks = 1.0
    cand = {"body": str(raw.get("body", "")), "question_type": qt.value, "marks": marks if marks > 0 else 1.0,
            "options": opts or None, "correct_answer": ca, "explanation": raw.get("explanation")}
    if qt == QuizQuestionType.mcq and opts and not any(o["is_correct"] for o in opts) and ca:
        for o in opts:
            o["is_correct"] = o["text"].lower() == ca.strip().lower()
    if qt == QuizQuestionType.true_false and ca:
        cand["correct_answer"] = ca.strip().lower()
    try:
        item = LessonAssessmentQuestionCreate(**cand)
        _clean_question(item, 0)
    except Exception:
        return None
    return cand


@router.post("/{assessment_id}/ai-generate-questions",
             summary="AI-generate assessment questions (creator/admin)")
async def ai_generate_questions(
    assessment_id: int,
    count: int = Query(10, ge=1, le=30),
    question_types: str = Query("mcq,short_answer,essay"),
    save: bool = Query(False, description="Append the generated questions to the assessment immediately"),
    user: User = Depends(require_creator_or_admin),
    db: Session = Depends(get_db),
):
    a = _staff_assessment(db, assessment_id, user)
    lesson = db.query(Lesson).filter(Lesson.id == a.lesson_id).first() if a.lesson_id else None
    lesson_title = lesson.title if lesson else a.title
    a_type = _qtype(a.assessment_type)
    api_key = _get_api_key(get_app_config())

    drafts = await run_in_threadpool(
        generate_assessment_questions, lesson_title=lesson_title, assessment_type=a_type,
        count=count, question_types=question_types, api_key=api_key,
    )
    questions = [c for c in (_coerce_generated(d) for d in drafts or []) if c]
    if not questions:
        raise HTTPException(502, "AI could not generate usable questions right now — please try again shortly or add questions manually.")
    questions = questions[:count]

    if not save:
        return {"questions": questions, "count": len(questions), "saved": False}
    items = _items_from(a) + [LessonAssessmentQuestionCreate(**q) for q in questions]
    _sync_questions(db, a, items)
    out = _finish(db, a)
    return {"questions": out["questions"], "count": len(questions), "saved": True, "assessment": out}
