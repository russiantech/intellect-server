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

from app.models import Course, Enrollment, LearningPath, PathEnrollment
from app.models.interest import InterestEvent
from app.models.courses import Category
from app.models.association_tables import course_category_assoc, course_tag_assoc
from app.models.misc import Feedback
from app.utils.public_cards import course_cards, published_courses_query

PRIOR_RATING, PRIOR_WEIGHT = 4.0, 5
EVENT_WEIGHT = {"view": 1.0, "click": 2.0, "search": 1.5, "like": 3.0, "checkout": 4.0}
HALF_LIFE_DAYS, WINDOW_DAYS = 14.0, 60


def interest_profile(db: Session, user_id: Optional[int], anon_id: Optional[str]) -> dict:
    """What this person has been looking at on the site: decayed weights per course, category and search term."""
    conds = []
    if user_id:
        conds.append(InterestEvent.user_id == user_id)
    if anon_id:
        conds.append(InterestEvent.anon_id == anon_id)
    prof = {"courses": Counter(), "paths": Counter(), "categories": Counter(), "terms": Counter(), "events": 0}
    if not conds:
        return prof
    from sqlalchemy import or_
    now = datetime.now(timezone.utc)
    rows = (db.query(InterestEvent).filter(or_(*conds), InterestEvent.created_at >= now - timedelta(days=WINDOW_DAYS))
            .order_by(InterestEvent.id.desc()).limit(400).all())
    for e in rows:
        at = e.created_at if e.created_at.tzinfo else e.created_at.replace(tzinfo=timezone.utc)
        w = EVENT_WEIGHT.get(e.event_type, 1.0) * 0.5 ** (max(0.0, (now - at).total_seconds() / 86400) / HALF_LIFE_DAYS)
        prof["events"] += 1
        if e.course_id: prof["courses"][e.course_id] += w
        if e.path_id: prof["paths"][e.path_id] += w
        if e.category_id: prof["categories"][e.category_id] += w
        if e.query:
            for t in set(e.query.lower().split()):
                if len(t) >= 3: prof["terms"][t] += w
    return prof   # Bayesian smoothing so one 5-star review doesn't win


def _links(db: Session, table, col, course_ids):
    out = defaultdict(set)
    if not course_ids:
        return out
    for cid, x in db.query(table.c.course_id, table.c[col]).filter(table.c.course_id.in_(course_ids)):
        out[cid].add(x)
    return out


def recommend(db: Session, user_id: Optional[int], limit: int = 8, similar_to: Optional[int] = None,
              anon_id: Optional[str] = None) -> List[dict]:
    limit = max(1, min(limit, 24))
    taken = set()
    seeds = []
    if similar_to:
        seeds = [similar_to]
        taken = {similar_to}
    elif user_id:
        seeds = [r[0] for r in db.query(Enrollment.course_id).filter(Enrollment.user_id == user_id)]
        taken = set(seeds)

    # Browsing signals personalise the list for people with little or no enrolment history (and refine it for others).
    prof = interest_profile(db, user_id, anon_id) if not similar_to else None
    if prof and not prof["events"]:
        prof = None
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

    # fold browsing interest into the same category/tag weights (scaled so a few real views count like a course taken)
    interest_cat, interest_terms = Counter(), {}
    if prof:
        viewed = [cid for cid, _ in prof["courses"].most_common(15)]
        v_cat, v_tag = _links(db, course_category_assoc, "category_id", viewed), _links(db, course_tag_assoc, "tag_id", viewed)
        for cid in viewed:
            w = min(prof["courses"][cid], 4.0) / 2.0
            for x in v_cat.get(cid, ()): interest_cat[x] += w
            for x in v_tag.get(cid, ()): tag_c[x] += w * 0.5
        for cat, w in prof["categories"].items():
            interest_cat[cat] += min(w, 4.0) / 2.0
        for x, w in interest_cat.items():
            cat_c[x] += w
        interest_terms = {t: min(w, 3.0) for t, w in prof["terms"].most_common(8)}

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
        term_hit = 0.0
        if interest_terms:
            hay = f"{c.title} {c.short_description or ''}".lower()
            term_hit = sum(w for t, w in interest_terms.items() if t in hay) / 3.0
            score += min(1.5, term_hit)
        if not seeds and prof and (content > 0 or term_hit > 0):
            reason = "Matches what you have been exploring" if content > 0 else "Matches your recent searches"
        elif seeds:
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


def recommend_paths(db: Session, user_id: Optional[int], anon_id: Optional[str], limit: int = 6) -> List[dict]:
    """Learning paths ranked by overlap with the person's interests (via the courses inside each path), then popularity."""
    from app.models.association_tables import path_course_assoc
    limit = max(1, min(limit, 12))
    enrolled = {r[0] for r in db.query(PathEnrollment.path_id).filter(PathEnrollment.user_id == user_id)} if user_id else set()
    paths = db.query(LearningPath).filter(LearningPath.is_approved.is_(True), ~LearningPath.id.in_(enrolled or [-1])).limit(200).all()
    if not paths:
        return []
    pids = [p.id for p in paths]
    prof = interest_profile(db, user_id, anon_id)
    members = defaultdict(list)
    for pid, cid in db.query(path_course_assoc.c.path_id, path_course_assoc.c.course_id).filter(path_course_assoc.c.path_id.in_(pids)):
        members[pid].append(cid)
    all_cids = {c for v in members.values() for c in v}
    cats = _links(db, course_category_assoc, "category_id", list(all_cids | set(prof["courses"])))
    want = Counter()
    for cid, w in prof["courses"].items():
        for x in cats.get(cid, ()): want[x] += w
    for x, w in prof["categories"].items(): want[x] += w
    pop = dict(db.query(PathEnrollment.path_id, func.count(PathEnrollment.id)).filter(PathEnrollment.path_id.in_(pids)).group_by(PathEnrollment.path_id))
    max_pop = max(pop.values(), default=1)
    terms = [t for t, _ in prof["terms"].most_common(8)]
    scored = []
    for p in paths:
        match = sum(want[x] for cid in members.get(p.id, []) for x in cats.get(cid, ())) / (1 + len(members.get(p.id, [])))
        hay = f"{p.title} {p.description or ''}".lower()
        term = sum(1 for t in terms if t in hay)
        score = 2.0 * min(match, 3.0) + 0.7 * term + 1.0 * pop.get(p.id, 0) / max_pop + (1.0 if prof["paths"].get(p.id) else 0)
        reason = "Matches what you have been exploring" if (match > 0 or term) else ("Popular on Intellect")
        scored.append((score, p, reason))
    scored.sort(key=lambda t: (-t[0], t[1].id))
    return [{"id": p.id, "title": p.title, "slug": p.slug, "thumbnail": p.thumbnail,
             "description": (p.description or "")[:180], "fee": p.fee, "courses_count": len(members.get(p.id, [])),
             "reason": r} for _, p, r in scored[:limit]]


def ai_rerank(cards: List[dict], db: Session, prof: dict) -> List[dict]:
    """Optional: ask the AI chain to order the already-scored shortlist for this person. Any failure returns the input unchanged."""
    try:
        from app.services import ai_providers
        if len(cards) < 3 or not prof.get("events") or not ai_providers.build_chain():
            return cards
        names = {c.id: c.name for c in db.query(Category).filter(Category.id.in_(list(prof["categories"])[:10] or [-1]))}
        titles = {c.id: c.title for c in db.query(Course.id, Course.title).filter(Course.id.in_(list(prof["courses"])[:10] or [-1]))}
        summary = {
            "viewed_courses": [titles[i] for i, _ in prof["courses"].most_common(8) if i in titles],
            "categories": [names[i] for i, _ in prof["categories"].most_common(6) if i in names],
            "searches": [t for t, _ in prof["terms"].most_common(8)],
        }
        prompt = ("Order these course candidates for a learner based on their browsing. Use only the ids given. "
                  'Reply with JSON {"order":[ids best first]}.\n'
                  f"Learner interests: {summary}\nCandidates: {[{'id': c['id'], 'title': c['title']} for c in cards]}")
        data, _ = ai_providers.complete_json(prompt, max_tokens=300, expect=dict)
        order = [i for i in (data.get("order") or []) if isinstance(i, int)]
        by_id = {c["id"]: c for c in cards}
        ranked = [by_id[i] for i in dict.fromkeys(order) if i in by_id]
        if len(ranked) < len(cards) // 2:       # implausible answer: keep the rule-based order
            return cards
        return ranked + [c for c in cards if c["id"] not in {r["id"] for r in ranked}]
    except Exception:
        return cards
