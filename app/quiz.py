"""Per-chunk quiz generation (2-4 items, MCQ + short-answer mix).

Guardrails (from plan):
- Strictly grounded in the chunk: never introduce outside facts.
- Return FEWER items rather than invent filler for thin content.
- MCQ: 4 options, distractors wrong in an instructive way. Options are
  shuffled before storing, since models favour one slot for the answer.
- Short-answer: grading_criteria as 2-4 key points (not a model answer).
- Difficulty tagged recall|application|synthesis (feeds scheduler).
- Idempotent: generation_key = chunk_id + attempt. A retried call after a
  timeout returns existing rows instead of duplicating them, and
  a QuizAttempt row marks each attempt done even when it yielded no items.
- Model output is untrusted: a malformed item is dropped, not the chunk.
"""

from __future__ import annotations

import random

from sqlalchemy import or_
from sqlmodel import Session, select

from app.extract import strip_nul
from app.llm import LLMClient
from app.llm_schemas import QuizReply
from app.models import QuizAttempt, QuizItem

SYSTEM = """You write quiz questions testing study material the lecturer covered.
Rules:
- Base EVERY question strictly on the provided chunk. Never introduce facts not in it.
- Return 2-4 items, mixing "mcq" and "short_answer" by what suits the content.
  Return FEWER items rather than filler for thin content (title slides, references -> 0-1).
- MCQ: exactly 4 options; distractors must be plausible and wrong in an instructive way.
- Short-answer: "grading_criteria" lists 2-4 key points an answer must hit (not a full model answer).
- Tag each item "difficulty": recall (facts), application (use the concept), synthesis (connect ideas).
- "explanation" briefly justifies the answer, grounded in the chunk. Never refer to an
  option by its letter or position ("B", "the second option"): options are shown shuffled.
- Return JSON: {"items": [{"question": ..., "question_type": "mcq"|"short_answer",
  "options": [...4 strings, mcq only...], "correct_answer": <option index 0-3 for mcq, reference text for short_answer>,
  "grading_criteria": "...", "explanation": "...", "difficulty": "recall"|"application"|"synthesis"}]}"""


def _key_matches(column, key: str):
    """Match bare key or key:<suffix> — but NOT key-prefix collisions.

    Old code used ``LIKE '{key}%'`` so attempt=1 matched attempt=10.
    Requiring the ':' delimiter fixes it while staying backward compatible
    with both single-item rows (bare key) and multi-item rows (key:i).
    """
    return or_(column == key, column.like(f"{key}:%"))


def _shuffle_options(item: dict, rng: random.Random) -> dict:
    """Shuffle an MCQ's options and point correct_answer at its new slot.
    Permutes indices, not values, so duplicate option text can't misroute it."""
    if item["question_type"] != "mcq":
        return item
    order = list(range(len(item["options"])))
    rng.shuffle(order)
    return dict(item, options=[item["options"][i] for i in order],
                correct_answer=str(order.index(int(item["correct_answer"]))))


def _clean_item(item: dict) -> dict | None:
    """Drop NULs from LLM-generated text: Postgres text columns reject them.

    Returns None when a required field is blank after cleaning, or when
    cleaned MCQ options are duplicates.
    """
    cleaned = dict(item)
    for key in ("question", "correct_answer", "grading_criteria", "explanation", "difficulty"):
        value = cleaned.get(key)
        if isinstance(value, str):
            cleaned[key] = strip_nul(value)
    options = cleaned.get("options")
    if isinstance(options, list):
        cleaned["options"] = [strip_nul(o).strip() if isinstance(o, str) else o for o in options]

    question = cleaned.get("question")
    if not isinstance(question, str) or not question.strip():
        return None
    qtype = cleaned.get("question_type")
    if qtype == "mcq":
        opts = cleaned.get("options")
        if not isinstance(opts, list) or len(opts) != 4:
            return None
        if any(not isinstance(o, str) or not o.strip() for o in opts):
            return None
        if len(set(opts)) != len(opts):
            return None
        answer = cleaned.get("correct_answer")
        if not isinstance(answer, str) or not answer.strip():
            return None
    elif qtype == "short_answer":
        answer = cleaned.get("correct_answer")
        if not isinstance(answer, str) or not answer.strip():
            return None
        criteria = cleaned.get("grading_criteria")
        if not isinstance(criteria, str) or not criteria.strip():
            return None
    return cleaned


def generate_for_chunk(
    session: Session, chunk, llm: LLMClient, attempt: int = 1,
    rng: random.Random | None = None,
) -> list[QuizItem]:
    """Generate quiz items for one chunk. Idempotent per (chunk, attempt)."""
    key = f"{chunk.id}:{attempt}"
    existing = session.exec(
        select(QuizItem).where(
            QuizItem.chunk_id == chunk.id, _key_matches(QuizItem.generation_key, key)
        )
    ).all()
    if existing or session.get(QuizAttempt, (chunk.id, attempt)) is not None:
        return list(existing)
    data = llm.complete_json(
        SYSTEM, f"Write quiz questions for this study material:\n\n{chunk.content}",
        required_key="items",
    )
    rng = rng or random.Random()
    cleaned_items = []
    for item in QuizReply.model_validate(data).items:
        cleaned = _clean_item(_shuffle_options(item.model_dump(), rng))
        if cleaned is not None:
            cleaned_items.append(cleaned)
    valid = cleaned_items[:4]
    created = []
    single = len(valid) <= 1
    for i, item in enumerate(valid):
        row = QuizItem(chunk_id=chunk.id, **item,
                       generation_key=key if single else f"{key}:{i}")
        session.add(row)
        created.append(row)
    session.add(QuizAttempt(chunk_id=chunk.id, attempt=attempt))
    session.commit()
    return created


def chunk_needs_quiz(session: Session, chunk_id, attempt: int = 1) -> bool:
    if session.get(QuizAttempt, (chunk_id, attempt)) is not None:
        return False  # tried, even if nothing was quizzable
    key = f"{chunk_id}:{attempt}"
    return not session.exec(
        select(QuizItem).where(
            QuizItem.chunk_id == chunk_id,
            _key_matches(QuizItem.generation_key, key),
        )
    ).first()
