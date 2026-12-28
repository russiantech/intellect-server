"""
Course recommender (no external model, no per-request cost).

Score = content similarity (shared categories/tags with what the learner took)
      + collaborative signal (what other learners of those courses also took)
      + popularity (recent enrolments) + smoothed rating.
Cold start (anonymous / no history) falls back to popularity + rating.
Every pick carries a plain-language reason, built only from real data.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Course, Enrollment
from app.models.association_tables import course_category_assoc, course_tag_assoc
from app.models.misc import Feedback
from app.utils.public_cards import course_cards, published_courses_query

PRIOR_RATING, PRIOR_WEIGHT = 4.0, 5   # Bayesian smoothing so one 5-star review doesn't win


def _links(db: Session, table, col, course_ids):
    out = defaultdict(set)
    if not course_ids:
        return out
    for cid, x in db.query(table.c.course_id, table.c[col]).filter(table.c.course_id.in_(course_ids)):
        out[cid].add(x)
    return out


def recommend(db: Session, user_id: Optional[int], limit: int = 8, similar_to: Optional[int] = None) -> List[dict]:
    limit = max(1, min(limit, 24))
    taken = set()
    seeds = []
    if similar_to:
        seeds = [similar_to]
        taken = {similar_to}
    elif user_id:
        seeds = [r[0] for r in db.query(Enrollment.course_id).filter(Enrollment.user_id == user_id)]
        taken = set(seeds)

    cands = published_courses_query(db).filter(~Course.id.in_(taken or [-1])).all()
    if not cands:
        return []
    ids = [c.id for c in cands]

    since = datetime.now(timezone.utc) - timedelta(days=30)
    recent = dict(db.query(Enrollment.course_id, func.count(Enrollment.id))
                  .filter(Enrollment.course_id.in_(ids), Enrollment.created_at >= since).group_by(Enrollment.course_id))
    total = dict(db.query(Enrollment.course_id, func.count(Enrollment.id))
                 .filter(Enrollment.course_id.in_(ids)).group_by(Enrollment.course_id))
    rating = {cid: (float(a), int(n)) for cid, a, n in db.query(
        Feedback.course_id, func.avg(Feedback.rating), func.count(Feedback.id))
        .filter(Feedback.course_id.in_(ids)).group_by(Feedback.course_id)}
    max_pop = max([recent.get(i, 0) * 2 + total.get(i, 0) for i in ids] or [1]) or 1

    cat_c, tag_c = Counter(), Counter()
    cat_by, tag_by = _links(db, course_category_assoc, "category_id", ids + seeds), _links(db, course_tag_assoc, "tag_id", ids + seeds)
    for s in seeds:
        cat_c.update(cat_by.get(s, ()))
        tag_c.update(tag_by.get(s, ()))

    collab = Counter()
    if seeds:
        peers = [r[0] for r in db.query(Enrollment.user_id).filter(
            Enrollment.course_id.in_(seeds), Enrollment.user_id != (user_id or -1)).distinct().limit(500)]
        if peers:
            for cid, n in db.query(Enrollment.course_id, func.count(Enrollment.id)).filter(
                    Enrollment.user_id.in_(peers), Enrollment.course_id.in_(ids)).group_by(Enrollment.course_id):
                collab[cid] = n
    max_collab = max(collab.values(), default=1)

    seed_titles = {c.id: c.title for c in db.query(Course.id, Course.title).filter(Course.id.in_(seeds[:50]))} if seeds else {}
    scored = []
    for c in cands:
        cats, tags = cat_by.get(c.id, set()), tag_by.get(c.id, set())
        content = (sum(cat_c[x] for x in cats) * 1.0 + sum(tag_c[x] for x in tags) * 0.5) / (1 + len(seeds))
        content = min(1.0, content)
        pop = (recent.get(c.id, 0) * 2 + total.get(c.id, 0)) / max_pop
        a, n = rating.get(c.id, (0.0, 0))
        smooth = ((a * n) + PRIOR_RATING * PRIOR_WEIGHT) / (n + PRIOR_WEIGHT) if n else PRIOR_RATING
        rate = (smooth - 1) / 4
        col = collab.get(c.id, 0) / max_collab
        score = 3.0 * content + 2.0 * col + 1.2 * pop + 0.8 * rate + (0.2 if c.featured else 0)
        if seeds:
            if content > 0:
                shared = next((s for s in seeds if (cat_by.get(s, set()) & cats) or (tag_by.get(s, set()) & tags)), None)
                reason = f"Similar to {seed_titles[shared]}" if shared in seed_titles else "Matches your interests"
            elif col > 0:
                reason = "Learners of your courses also took this"
            else:
                reason = "Popular on Intellect"
        else:
            reason = "Trending now" if recent.get(c.id, 0) else "Popular on Intellect"
        scored.append((score, c, reason))
    scored.sort(key=lambda t: (-t[0], t[1].id))
    top = scored[:limit]
    cards = course_cards(db, [c for _, c, _ in top])
    for card, (_, _, reason) in zip(cards, top):
        card["reason"] = reason
        card["enrolled_count"] = total.get(card["id"], 0)
    return cards
