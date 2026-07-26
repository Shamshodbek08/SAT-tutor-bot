import os
import io
import re
import json
import uuid
import base64
import random
import difflib
import logging
import requests
import imagehash
import pytesseract
from collections import Counter
from PIL import Image
from datetime import datetime, timedelta, timezone, time
from dotenv import load_dotenv
from telegram import (
    Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton,
    InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    TypeHandler,
    filters,
    ContextTypes,
)
from openai import OpenAI
from supabase import create_client, Client

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN  = os.getenv("TELEGRAM_BOT_TOKEN")
GITHUB_MODELS_KEY = os.getenv("GITHUB_MODELS_KEY")
SUPABASE_URL    = os.getenv("SUPABASE_URL")
SUPABASE_KEY    = os.getenv("SUPABASE_KEY")
TEACHER_ID      = int(os.getenv("TEACHER_TELEGRAM_ID", "0"))
SUPER_ADMIN_ID  = int(os.getenv("SUPER_ADMIN_ID", "0"))
HOMEWORK_ARCHIVE_GROUP_ID = int(os.getenv("HOMEWORK_ARCHIVE_GROUP_ID", "0"))

ai_client = OpenAI(
    api_key=GITHUB_MODELS_KEY,
    base_url="https://models.inference.ai.azure.com",
)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Tesseract isn't on PATH right after install on Windows — point at it directly.
for _tesseract_path in (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
):
    if os.path.exists(_tesseract_path):
        pytesseract.pytesseract.tesseract_cmd = _tesseract_path
        break

TASHKENT_TZ = timezone(timedelta(hours=5))  # Asia/Tashkent — fixed UTC+5, no DST
DAILY_QUESTION_LIMIT = 25
MESSAGE_COOLDOWN_SECONDS = 5
PHASH_DUPLICATE_THRESHOLD = 8            # Stage 1: max Hamming distance to flag as a close image match
OCR_DUPLICATE_SIMILARITY_THRESHOLD = 0.6  # Stage 2: min text-overlap ratio to confirm a true duplicate
QUESTION_BUCKET = "questions"  # Supabase Storage bucket — same one upload_questions.py uses for book images
# Text-duplicate check for question_text (see find_duplicate_bank_question): raw text
# similarity alone can't reliably separate "same question, reworded" from "same template,
# different numbers" — tested empirically, a genuinely different question scored HIGHER
# than a true duplicate. So the numbers in the question are the primary signal (must
# match as a set); text similarity is only a secondary confirmation once numbers already
# match, or the sole signal for the rare case where a question has no numbers at all.
TEXT_DUPLICATE_NUMBERLESS_THRESHOLD    = 0.92  # no numbers on either side — text alone must be near-identical
TEXT_DUPLICATE_CONFIRMATION_THRESHOLD  = 0.5   # numbers already matched — text just confirms same topic of wording

TEXT_MODEL   = "gpt-4o"
VISION_MODEL = "gpt-4o"

# Conversation states
REGISTERING_NAME            = 0
WAITING_FOR_MENU             = 2
WAITING_FOR_QUESTION         = 3
WAITING_FOR_ANSWER           = 4
TEACHER_REGISTERING_NAME     = 5
TEACHER_REGISTERING_GROUP    = 6
WAITING_FOR_SIMILAR_OFFER    = 7
WAITING_FOR_SIMILAR_ANSWER   = 8
WAITING_FOR_EXPLANATION_OFFER = 9
WAITING_FOR_MORE_OFFER       = 10
WAITING_FOR_QUALITY_REVIEW   = 11
WAITING_FOR_FLAG_REASON      = 12
SUPPORT_REGISTERING_NAME     = 13
JOIN_SELECT_GROUP            = 14
JOIN_ENTER_CODE              = 15
ADDLESSON_DATE               = 16
ADDLESSON_ITEMS              = 17
HOMEWORK_SELECT_LESSON       = 18
HOMEWORK_AWAITING_SUBMISSION = 19
ATTENDANCE_SELECT_PRESENT    = 20
ABSENCE_REASON_REPLY         = 21
PARTICIPATION_RATING_SELECT  = 22
PARTICIPATION_NOTE_REPLY     = 23

# Set in main() once the ConversationHandler is built. Needed so the attendance
# flow can push an ABSENT STUDENT (not the teacher currently interacting with the
# bot) into a dedicated state to capture their absence-reason reply — PTB has no
# public API for changing another user's conversation state, so this reaches into
# the handler's internal state dict directly. See notify_absent_students().
CONV_HANDLER = None

DB_ERROR_MSG = "⚠️ I'm having trouble connecting. Please try again in a moment."
SUPPORT_ONLY_MSG = "❌ Only the Super Admin can add Support members."
CANNOT_MODIFY_SUPER_ADMIN_MSG = "❌ This account cannot be modified."

SUPER_ADMIN_COMMANDS = (
    "👑 Super Admin Commands\n\n"
    "👥 Students\n"
    "/progress — all students' progress\n"
    "/progress [name] — one student's full history\n"
    "/students — full student list (approved only)\n"
    "/allusers — every user, any status\n"
    "/pending — manual join-review queue\n\n"
    "🚫 Moderation\n"
    "/block [student] — block a student (any group)\n"
    "/unblock [student] — unblock a student\n"
    "/unenroll [student] — remove a student from their group\n\n"
    "📚 Homework & Attendance\n"
    "/addlesson [group] — start a new lesson (homework + attendance)\n"
    "/homeworkreport [group] [date] — submission report for a lesson\n"
    "/attendance [student] — a student's absence history\n\n"
    "🛡️ Support\n"
    "/addsupport [ID] — add a Support member\n"
    "/removesupport [ID] — remove a Support member\n"
    "/supportlist — list all Support members\n\n"
    "👨‍🏫 Teachers\n"
    "/addteacher [ID] — add a teacher\n"
    "/removeteacher [ID] — remove a teacher\n"
    "/teachers — list all teachers\n\n"
    "📋 Groups\n"
    "/groups — list all groups\n"
    "/addgroup [name] — add a group\n"
    "/removegroup [name] — remove a group\n"
    "/setcode [group] [code] — set/change a group's join code\n"
    "/showcodes — list all groups' join codes\n\n"
    "🔧 Other\n"
    "/myrole — show your role"
)

SUPPORT_COMMANDS = (
    "🛡️ Support Commands\n\n"
    "👥 Students\n"
    "/progress — all students' progress\n"
    "/progress [name] — one student's full history\n"
    "/students — full student list (approved only)\n"
    "/allusers — every user, any status\n"
    "/pending — manual join-review queue\n\n"
    "🚫 Moderation\n"
    "/block [student] — block a student (any group)\n"
    "/unblock [student] — unblock a student\n"
    "/unenroll [student] — remove a student from their group\n\n"
    "📚 Homework & Attendance\n"
    "/addlesson [group] — start a new lesson (homework + attendance)\n"
    "/homeworkreport [group] [date] — submission report for a lesson\n"
    "/attendance [student] — a student's absence history\n\n"
    "🛡️ Support\n"
    "/supportlist — list all Support members\n\n"
    "👨‍🏫 Teachers\n"
    "/addteacher [ID] — add a teacher\n"
    "/removeteacher [ID] — remove a teacher\n"
    "/teachers — list all teachers\n\n"
    "📋 Groups\n"
    "/groups — list all groups\n"
    "/addgroup [name] — add a group\n"
    "/removegroup [name] — remove a group\n"
    "/setcode [group] [code] — set/change a group's join code\n"
    "/showcodes — list all groups' join codes\n\n"
    "🔧 Other\n"
    "/myrole — show your role"
)

TEACHER_COMMANDS = (
    "👨‍🏫 Teacher Commands\n\n"
    "/progress — your group's student progress\n"
    "/students — your group's students (approved only)\n"
    "/pending — join requests for your group\n\n"
    "🚫 Moderation\n"
    "/block [student] — block a student in your group\n"
    "/unblock [student] — unblock a student in your group\n"
    "/unenroll [student] — remove a student from your group\n\n"
    "📚 Homework & Attendance\n"
    "/addlesson — start a new lesson (homework + attendance)\n"
    "/homeworkreport [date] — submission report for a lesson\n"
    "/attendance [student] — a student's absence history\n\n"
    "🔧 Other\n"
    "/myrole — show your role"
)


# ── Database helpers ──────────────────────────────────────────────────────────

def db_get_student(telegram_id: int) -> dict | None:
    result = supabase.table("students").select("*").eq("telegram_id", telegram_id).execute()
    return result.data[0] if result.data else None


def db_register_student(telegram_id: int, full_name: str) -> None:
    supabase.table("students").insert({
        "telegram_id": telegram_id,
        "full_name": full_name,
    }).execute()


# ── Group join-code flow ──────────────────────────────────────────────────────

def db_get_group_join_code(group_name: str) -> str | None:
    result = supabase.table("groups").select("join_code").eq("group_name", group_name).execute()
    return result.data[0]["join_code"] if result.data else None


def db_get_teacher_by_group(group_name: str) -> dict | None:
    result = (
        supabase.table("teachers")
        .select("*")
        .eq("group_name", group_name)
        .not_.is_("full_name", "null")
        .execute()
    )
    return result.data[0] if result.data else None


def db_set_join_pending(telegram_id: int, pending_group: str, join_code_attempt: str) -> None:
    supabase.table("students").update({
        "registration_status": "pending",
        "pending_group": pending_group,
        "join_code_attempt": join_code_attempt,
    }).eq("telegram_id", telegram_id).execute()


def db_approve_join(telegram_id: int, group_name: str) -> None:
    supabase.table("students").update({
        "registration_status": "approved",
        "group_name": group_name,
        "pending_group": None,
        "join_code_attempt": None,
    }).eq("telegram_id", telegram_id).execute()


def db_reject_join(telegram_id: int) -> None:
    supabase.table("students").update({
        "registration_status": "rejected",
        "pending_group": None,
        "join_code_attempt": None,
    }).eq("telegram_id", telegram_id).execute()


def db_all_users_with_status() -> list:
    return supabase.table("students").select(
        "full_name, group_name, registration_status, telegram_id"
    ).order("group_name").execute().data


def db_pending_requests() -> list:
    return supabase.table("students").select(
        "full_name, telegram_id, pending_group, join_code_attempt"
    ).eq("registration_status", "pending").execute().data


def db_pending_requests_by_group(group_name: str) -> list:
    return supabase.table("students").select(
        "full_name, telegram_id, pending_group, join_code_attempt"
    ).eq("registration_status", "pending").eq("pending_group", group_name).execute().data


# ── Spam protection (new original questions only) ─────────────────────────────

def check_question_limit(student: dict) -> tuple[str, dict]:
    """
    Returns (status, updates):
      'cooldown' — sent too soon after the last accepted new-question message; ignore, no DB write
      'capped'   — daily original-question limit reached; still records last_message_at
      'ok'       — allowed; increments daily_question_count
    """
    now_utc = datetime.now(timezone.utc)
    last_message_at = student.get("last_message_at")
    if last_message_at:
        last_dt = datetime.fromisoformat(last_message_at)
        if (now_utc - last_dt).total_seconds() < MESSAGE_COOLDOWN_SECONDS:
            return "cooldown", {}

    today = datetime.now(TASHKENT_TZ).date()
    last_reset = student.get("last_reset_date")
    count = student.get("daily_question_count") or 0
    if last_reset != str(today):
        count = 0

    if count >= DAILY_QUESTION_LIMIT:
        return "capped", {"last_message_at": now_utc.isoformat(), "last_reset_date": str(today)}

    return "ok", {
        "daily_question_count": count + 1,
        "last_reset_date": str(today),
        "last_message_at": now_utc.isoformat(),
    }


def db_update_student_limits(telegram_id: int, updates: dict) -> None:
    supabase.table("students").update(updates).eq("telegram_id", telegram_id).execute()


def db_save_attempt(telegram_id: int, full_name: str, group_name: str,
                    question: str, topic: str, is_correct: bool, attempts: int,
                    subtopic: str | None = None, question_bank_id: int | None = None,
                    is_ai_generated: bool = False) -> None:
    supabase.table("question_attempts").insert({
        "telegram_id": telegram_id,
        "full_name": full_name,
        "group_name": group_name,
        "question": question,
        "topic": topic,
        "subtopic": subtopic,
        "question_bank_id": question_bank_id,
        "is_ai_generated": is_ai_generated,
        "is_correct": is_correct,
        "attempts": attempts,
    }).execute()


# ── Topic taxonomy helpers (live source of truth — never hardcode) ────────────

def db_get_topic_taxonomy() -> dict[str, list[str]]:
    """Maps each topic to its sorted list of subtopics, live from the DB."""
    result = supabase.table("topics_taxonomy").select("topic, subtopic").execute()
    taxonomy: dict[str, set[str]] = {}
    for row in result.data:
        taxonomy.setdefault(row["topic"], set()).add(row["subtopic"])
    return {topic: sorted(subs) for topic, subs in sorted(taxonomy.items())}


# ── Question bank helpers ─────────────────────────────────────────────────────

def is_duplicate_of_original(candidate: dict, original_phash: str, original_ocr_text: str | None) -> bool:
    """
    Two-stage duplicate check against the student's original photo:
    Stage 1 (fast filter) — perceptual-hash Hamming distance must be close.
    Stage 2 (confirmation) — OCR text must genuinely overlap, not just layout/length.
    Only excluded if BOTH stages agree; otherwise treated as a different question.
    """
    cand_phash = candidate.get("image_phash")
    if not cand_phash:
        return False

    try:
        distance = imagehash.hex_to_hash(original_phash) - imagehash.hex_to_hash(cand_phash)
    except Exception:
        return False

    if distance > PHASH_DUPLICATE_THRESHOLD:
        return False

    cand_text = (candidate.get("ocr_text") or "").lower()
    original_text = (original_ocr_text or "").lower()
    if not cand_text or not original_text:
        return False

    similarity = difflib.SequenceMatcher(None, original_text, cand_text).ratio()
    return similarity >= OCR_DUPLICATE_SIMILARITY_THRESHOLD


_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _is_same_question_text(text_a: str, text_b: str) -> bool:
    """
    Decides whether two question texts describe the same problem. Raw text-similarity
    ratios can't reliably do this alone in this domain — tested empirically, "If 3x+5=11,
    what is x?" scores HIGHER against "If 2x+3=7, what is x?" (a different question) than
    a true duplicate scores against its own reworded/reformatted version. The numbers in
    the question are what actually distinguish them, so they're the primary signal here;
    text similarity is a secondary confirmation (or the sole signal when neither text has
    any numbers to compare).
    """
    numbers_a = sorted(_NUMBER_RE.findall(text_a))
    numbers_b = sorted(_NUMBER_RE.findall(text_b))
    similarity = difflib.SequenceMatcher(None, text_a, text_b).ratio()

    if not numbers_a and not numbers_b:
        return similarity >= TEXT_DUPLICATE_NUMBERLESS_THRESHOLD

    return numbers_a == numbers_b and similarity >= TEXT_DUPLICATE_CONFIRMATION_THRESHOLD


def find_duplicate_bank_question(
    topic: str, subtopic: str, question_text: str | None,
    phash: str | None = None, ocr_text: str | None = None,
) -> dict | None:
    """
    Checks whether a question this close already exists in question_bank (same
    topic/subtopic), before banking a new original question — so the same problem
    submitted by many different students doesn't create a duplicate row every time.

    Always compares question_text (AI-transcribed if the submission was a photo, raw
    typed text otherwise) against every candidate's own question_text, falling back to
    the candidate's ocr_text when it has no question_text (true for book-sourced rows,
    which only ever store an image + its OCR reading). This alone catches duplicates
    across submission types — a typed question matching a book/photo question, or a
    photo matching a previously-typed question.

    If the new submission is itself a photo (phash given), additionally runs the
    existing phash+OCR two-stage image check for extra precision on genuine photo
    matches, on top of the text comparison above.
    """
    result = (
        supabase.table("question_bank")
        .select("*")
        .eq("topic", topic)
        .eq("subtopic", subtopic)
        .neq("review_status", "flagged")
        .execute()
    )

    text_norm = (question_text or "").strip().lower()

    for candidate in result.data:
        candidate_text = (candidate.get("question_text") or candidate.get("ocr_text") or "").strip().lower()
        if text_norm and candidate_text and _is_same_question_text(text_norm, candidate_text):
            return candidate

        if phash and is_duplicate_of_original(candidate, phash, ocr_text):
            return candidate

    return None


def find_similar_bank_question(
    topic: str, subtopic: str, difficulty: str | None, exclude_ids: list[int],
    original_phash: str | None = None, original_ocr_text: str | None = None,
) -> dict | None:
    """
    Picks a similar-question candidate from question_bank, in this priority order:
      1. same subtopic + approved + same difficulty
      2. same subtopic + pending  + same difficulty
      3. same subtopic + approved + any difficulty
      4. same subtopic + pending  + any difficulty
      5. same topic, any subtopic — approved preferred, else pending, no difficulty
         filter (today's existing fallback behavior, unchanged)
    Flagged, already-sent (exclude_ids), and — if the original was a photo —
    duplicate-of-original questions are excluded before any tiering, at every tier.
    One query total; everything past that is in-memory filtering.
    """
    result = (
        supabase.table("question_bank")
        .select("*")
        .eq("topic", topic)
        .neq("review_status", "flagged")
        .execute()
    )
    candidates = [r for r in result.data if r["id"] not in exclude_ids]
    if original_phash:
        candidates = [r for r in candidates if not is_duplicate_of_original(r, original_phash, original_ocr_text)]

    subtopic_candidates = [r for r in candidates if r["subtopic"] == subtopic]

    if difficulty:
        same_difficulty_tiers = [
            [r for r in subtopic_candidates if r["review_status"] == "approved" and r.get("difficulty") == difficulty],
            [r for r in subtopic_candidates if r["review_status"] == "pending" and r.get("difficulty") == difficulty],
        ]
        for tier in same_difficulty_tiers:
            if tier:
                return random.choice(tier)

    any_difficulty_tiers = [
        [r for r in subtopic_candidates if r["review_status"] == "approved"],
        [r for r in subtopic_candidates if r["review_status"] == "pending"],
    ]
    for tier in any_difficulty_tiers:
        if tier:
            return random.choice(tier)

    if not candidates:
        return None
    approved = [r for r in candidates if r["review_status"] == "approved"]
    pool = approved if approved else candidates
    return random.choice(pool)


def db_create_ai_generated_question(
    topic: str, subtopic: str, question_text: str, correct_answer: str,
    difficulty: str | None = None,
) -> dict:
    """Saves a freshly AI-generated fallback question into question_bank as 'pending' for review."""
    result = supabase.table("question_bank").insert({
        "topic": topic,
        "subtopic": subtopic,
        "question_text": question_text,
        "correct_answer": correct_answer,
        "difficulty": difficulty,
        "image_url": None,
        "source_book": "AI-generated",
        "review_status": "pending",
    }).execute()
    return result.data[0]


def db_create_student_question(
    topic: str, subtopic: str, question_text: str | None, correct_answer: str,
    cached_explanation: str, image_url: str | None,
    image_phash: str | None, ocr_text: str | None,
    difficulty: str | None = None,
) -> dict:
    """
    Saves a student's own validated original question into question_bank as 'pending'
    for review — same self-healing pipeline AI-generated fallback questions already use.
    cached_explanation is pre-filled from the same analysis call, so this question's
    explanation never needs a fresh AI call, from the moment it's created.
    """
    result = supabase.table("question_bank").insert({
        "topic": topic,
        "subtopic": subtopic,
        "question_text": question_text,
        "correct_answer": correct_answer,
        "cached_explanation": cached_explanation,
        "image_url": image_url,
        "image_phash": image_phash,
        "ocr_text": ocr_text,
        "difficulty": difficulty,
        "source_book": "Student-submitted",
        "review_status": "pending",
    }).execute()
    return result.data[0]


def db_mark_question_clean(question_bank_id: int, current_clean_count: int) -> None:
    new_count = current_clean_count + 1
    update = {"clean_use_count": new_count}
    if new_count >= 3:
        update["review_status"] = "approved"
    supabase.table("question_bank").update(update).eq("id", question_bank_id).execute()


def db_flag_question(question_bank_id: int, notes: str) -> None:
    supabase.table("question_bank").update({
        "review_status": "flagged",
        "flagged_notes": notes,
    }).eq("id", question_bank_id).execute()


def db_save_cached_explanation(question_bank_id: int, explanation: str) -> None:
    supabase.table("question_bank").update({
        "cached_explanation": explanation,
    }).eq("id", question_bank_id).execute()


def db_all_progress() -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(is_correct, topic)"
    ).order("group_name").execute().data


def db_progress_by_group(group_name: str) -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(is_correct, topic)"
    ).eq("group_name", group_name).execute().data


def db_student_progress(name: str) -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(question, topic, is_correct, attempts, created_at)"
    ).ilike("full_name", f"%{name}%").execute().data


def db_student_progress_in_group(name: str, group_name: str) -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(question, topic, is_correct, attempts, created_at)"
    ).ilike("full_name", f"%{name}%").eq("group_name", group_name).execute().data


def db_all_students() -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(is_correct)"
    ).eq("registration_status", "approved").order("group_name").execute().data


def db_students_by_group(group_name: str) -> list:
    return supabase.table("students").select(
        "full_name, group_name, question_attempts(is_correct)"
    ).eq("group_name", group_name).eq("registration_status", "approved").execute().data


def db_get_groups() -> list[str]:
    result = supabase.table("groups").select("group_name").order("created_at").execute()
    return [row["group_name"] for row in result.data]


def db_add_group(group_name: str) -> None:
    supabase.table("groups").insert({"group_name": group_name}).execute()


def db_remove_group(group_name: str) -> None:
    supabase.table("groups").delete().eq("group_name", group_name).execute()


def db_group_exists(group_name: str) -> bool:
    result = supabase.table("groups").select("id").eq("group_name", group_name).execute()
    return len(result.data) > 0


def db_set_join_code(group_name: str, code: str) -> None:
    supabase.table("groups").update({"join_code": code}).eq("group_name", group_name).execute()


def db_get_groups_with_codes() -> list[dict]:
    return supabase.table("groups").select("group_name, join_code").order("created_at").execute().data


# ── Homework system helpers ───────────────────────────────────────────────────

def db_create_lesson(group_name: str, lesson_date: str, created_by: int) -> dict:
    result = supabase.table("lessons").insert({
        "group_name": group_name,
        "lesson_date": lesson_date,
        "created_by": created_by,
    }).execute()
    return result.data[0]


def db_add_homework_item(lesson_id: int, item_number: int, description: str) -> None:
    supabase.table("homework_items").insert({
        "lesson_id": lesson_id,
        "item_number": item_number,
        "description": description,
    }).execute()


def db_get_lesson(lesson_id: int) -> dict | None:
    result = supabase.table("lessons").select("*").eq("id", lesson_id).execute()
    return result.data[0] if result.data else None


def db_get_lesson_by_group_and_date(group_name: str, lesson_date: str) -> dict | None:
    result = (
        supabase.table("lessons")
        .select("*")
        .eq("group_name", group_name)
        .eq("lesson_date", lesson_date)
        .order("created_at", desc=True)
        .execute()
    )
    return result.data[0] if result.data else None


def db_get_lessons_for_group(group_name: str) -> list[dict]:
    return (
        supabase.table("lessons")
        .select("id, lesson_date")
        .eq("group_name", group_name)
        .order("created_at", desc=True)
        .execute()
        .data
    )


def db_get_homework_items(lesson_id: int) -> list[dict]:
    return (
        supabase.table("homework_items")
        .select("*")
        .eq("lesson_id", lesson_id)
        .order("item_number")
        .execute()
        .data
    )


def db_get_submitted_item_ids(lesson_id: int, student_id: int) -> set[int]:
    item_ids = [it["id"] for it in db_get_homework_items(lesson_id)]
    if not item_ids:
        return set()
    result = (
        supabase.table("homework_submissions")
        .select("homework_item_id")
        .in_("homework_item_id", item_ids)
        .eq("student_id", student_id)
        .eq("status", "submitted")
        .execute()
    )
    return {row["homework_item_id"] for row in result.data}


def db_upsert_submission(homework_item_id: int, student_id: int, telegram_backup_ref: str | None) -> None:
    supabase.table("homework_submissions").upsert({
        "homework_item_id": homework_item_id,
        "student_id": student_id,
        "status": "submitted",
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "telegram_backup_ref": telegram_backup_ref,
    }, on_conflict="homework_item_id,student_id").execute()


def db_get_approved_students(group_name: str) -> list[dict]:
    return (
        supabase.table("students")
        .select("telegram_id, full_name")
        .eq("group_name", group_name)
        .eq("registration_status", "approved")
        .execute()
        .data
    )


# ── Attendance helpers ─────────────────────────────────────────────────────────

def db_upsert_attendance(lesson_id: int, student_id: int, status: str) -> dict:
    result = supabase.table("lesson_attendance").upsert({
        "lesson_id": lesson_id,
        "student_id": student_id,
        "status": status,
    }, on_conflict="lesson_id,student_id").execute()
    return result.data[0]


def db_save_absence_reason(attendance_id: int, reason: str) -> None:
    supabase.table("lesson_attendance").update({
        "absence_reason": reason,
        "reason_collected_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", attendance_id).execute()


def db_save_participation_rating(attendance_id: int, rating: str) -> None:
    supabase.table("lesson_attendance").update({
        "participation_rating": rating,
    }).eq("id", attendance_id).execute()


def db_save_participation_notes(attendance_id: int, notes: str) -> None:
    supabase.table("lesson_attendance").update({
        "additional_notes": notes,
    }).eq("id", attendance_id).execute()


def db_get_absences_for_student(student_id: int) -> list[dict]:
    result = (
        supabase.table("lesson_attendance")
        .select("absence_reason, lessons(lesson_date)")
        .eq("student_id", student_id)
        .eq("status", "absent")
        .execute()
    )
    rows = []
    for r in result.data:
        lesson = r.get("lessons") or {}
        rows.append({
            "lesson_date": lesson.get("lesson_date", "Unknown"),
            "absence_reason": r.get("absence_reason"),
        })
    return rows


def db_get_teacher(telegram_id: int) -> dict | None:
    result = supabase.table("teachers").select("*").eq("telegram_id", telegram_id).execute()
    return result.data[0] if result.data else None


def db_add_teacher(telegram_id: int, added_by: int) -> None:
    supabase.table("teachers").insert({
        "telegram_id": telegram_id,
        "added_by": added_by,
    }).execute()


def db_update_teacher_setup(telegram_id: int, full_name: str, group_name: str) -> None:
    supabase.table("teachers").update({
        "full_name": full_name,
        "group_name": group_name,
    }).eq("telegram_id", telegram_id).execute()


def db_remove_teacher(telegram_id: int) -> None:
    supabase.table("teachers").delete().eq("telegram_id", telegram_id).execute()


def db_all_teachers() -> list:
    return supabase.table("teachers").select("*").order("added_at").execute().data


# ── Support role helpers ──────────────────────────────────────────────────────

def db_get_support(telegram_id: int) -> dict | None:
    result = supabase.table("support").select("*").eq("telegram_id", telegram_id).execute()
    return result.data[0] if result.data else None


def db_add_support(telegram_id: int, added_by: int) -> None:
    supabase.table("support").insert({
        "telegram_id": telegram_id,
        "added_by": added_by,
    }).execute()


def db_update_support_setup(telegram_id: int, full_name: str) -> None:
    supabase.table("support").update({"full_name": full_name}).eq("telegram_id", telegram_id).execute()


def db_remove_support(telegram_id: int) -> None:
    supabase.table("support").delete().eq("telegram_id", telegram_id).execute()


def db_all_support() -> list:
    return supabase.table("support").select("*").order("added_at").execute().data


def get_caller_role(telegram_id: int) -> tuple[str, dict | None]:
    """Resolves permission level in order: Super Admin -> Support -> Teacher -> unknown."""
    if telegram_id == SUPER_ADMIN_ID:
        return "super_admin", None

    support = db_get_support(telegram_id)
    if support and support.get("full_name"):
        return "support", support

    teacher = db_get_teacher(telegram_id)
    if teacher and teacher.get("full_name"):
        return "teacher", teacher

    return "unknown", None


# ── Student moderation helpers ────────────────────────────────────────────────

def db_find_students_by_name(name: str, group_name: str | None = None) -> list[dict]:
    query = (
        supabase.table("students")
        .select("telegram_id, full_name, group_name, is_blocked")
        .ilike("full_name", f"%{name}%")
    )
    if group_name is not None:
        query = query.eq("group_name", group_name)
    return query.execute().data


def db_block_student(telegram_id: int) -> None:
    supabase.table("students").update({"is_blocked": True}).eq("telegram_id", telegram_id).execute()


def db_unblock_student(telegram_id: int) -> None:
    supabase.table("students").update({"is_blocked": False}).eq("telegram_id", telegram_id).execute()


def db_unenroll_student(telegram_id: int) -> None:
    supabase.table("students").update({
        "registration_status": "unregistered",
        "group_name": None,
    }).eq("telegram_id", telegram_id).execute()


# ── AI helpers ────────────────────────────────────────────────────────────────

def chat(messages: list, model: str = TEXT_MODEL, json_mode: bool = False) -> str:
    kwargs = {"model": model, "messages": messages}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    response = ai_client.chat.completions.create(**kwargs)
    return response.choices[0].message.content


def compute_image_fingerprint(image_bytes: bytes) -> tuple[str, str]:
    """Returns (perceptual_hash, ocr_text) for a photo, used for duplicate-question detection."""
    image = Image.open(io.BytesIO(image_bytes))
    phash = str(imagehash.phash(image))
    ocr_text = pytesseract.image_to_string(image).strip()
    return phash, ocr_text


def upload_student_photo(image_bytes: bytes) -> str | None:
    """Uploads a student's question photo to the same public Storage bucket book images use. Returns the public URL, or None on failure."""
    filename = f"student_{uuid.uuid4().hex}.jpg"
    try:
        supabase.storage.from_(QUESTION_BUCKET).upload(
            path=filename,
            file=image_bytes,
            file_options={"content-type": "image/jpeg"},
        )
    except Exception as e:
        logger.error(f"Error uploading student photo: {e}")
        return None
    return supabase.storage.from_(QUESTION_BUCKET).get_public_url(filename)


_VALID_DIFFICULTIES = ["Easy", "Medium", "Hard"]


def _normalize_difficulty(value: str | None) -> str | None:
    """Matches an AI-returned difficulty string to the exact Easy/Medium/Hard casing question_bank uses. The prompt constrains the AI to exactly these three values — this only fixes casing, no fuzzy matching."""
    if not value:
        return None
    value = value.strip()
    for d in _VALID_DIFFICULTIES:
        if d.lower() == value.lower():
            return d
    return None


def analyze_question(question_text: str | None, image_b64: str | None, taxonomy: dict[str, list[str]]) -> dict:
    """
    Single AI call that classifies, transcribes (if a photo), teaches, and solves the
    student's question all at once. taxonomy maps each topic to its list of subtopics.

    Returns a dict with keys:
      is_valid_question, is_sat_math_topic, topic, subtopic, difficulty,
      transcribed_question_text, guidance, correct_answer, full_solution
    topic/subtopic/difficulty/guidance/correct_answer/full_solution are only meaningful
    when both is_valid_question and is_sat_math_topic are true.
    """
    taxonomy_block = "\n".join(
        f"- {topic}\n" + "\n".join(f"    - {sub}" for sub in subs)
        for topic, subs in taxonomy.items()
    )

    system = f"""You are an expert SAT math tutor and classifier. Analyze the student's input and respond with a SINGLE JSON object only — no markdown, no code fences, no extra commentary.

SAT MATH TOPICS AND THEIR SUBTOPICS (the ONLY valid values for "topic" and "subtopic" — first pick the topic, then pick "subtopic" only from that topic's own list below it):
{taxonomy_block}

Return a JSON object with EXACTLY these fields:

"is_valid_question" (boolean): Can this input be understood as an actual attempted question at all? false for gibberish, random symbols/characters, empty input, or anything too garbled to interpret as a question of any kind.

"is_sat_math_topic" (boolean): Does this genuinely fit within one of the SAT Math topics listed above? false for EBRW/reading/writing questions, calculus, college-level math, or any other subject/level outside standard SAT Math scope — even if the input is perfectly well-formed. Only true if it matches one of the topics above.

"topic" (string or null): Only meaningful if both booleans above are true — the single closest-matching topic, copied EXACTLY verbatim from the list above. Otherwise null.

"subtopic" (string or null): Only meaningful if both booleans above are true — the single closest-matching subtopic, copied EXACTLY verbatim from the chosen topic's own subtopic list above. Otherwise null.

"difficulty" (string or null): Only meaningful if both booleans above are true — rate this specific question's difficulty as exactly one of "Easy", "Medium", or "Hard" (these three values only, this exact spelling/capitalization). Otherwise null.

"transcribed_question_text" (string or null): If the input was a photo, transcribe the question into plain text, including all answer choices if present. Use plain Unicode for math: x² not x^2, √ not \\sqrt, (3/2) not \\frac, π not \\pi, θ not \\theta — never LaTeX or dollar signs. If the input was already typed text (not a photo), this must be null.

"guidance" (string): Only meaningful if both booleans above are true, otherwise an empty string. Teach the student HOW to solve this TYPE of problem — do NOT solve their specific question:
- Identify the math concept or skill being tested.
- Teach the method using a SIMILAR EXAMPLE with COMPLETELY DIFFERENT numbers — never the student's actual numbers.
- List the steps the student should follow on their own question — but do NOT apply those steps to their question.
- NEVER compute, simplify, or show any arithmetic using the student's actual numbers.
- NEVER state or hint at the final answer. Do NOT end with a question.
- Formatting for Telegram: start with "📌 [CONCEPT NAME IN CAPS]", one blank line, a brief explanation (max 3 lines), then "🔢 EXAMPLE" with each step on its own line separated by blank lines, then "📋 STEPS FOR YOUR QUESTION" listing the steps (no calculations, no answer). Never more than 3 lines in a row without a blank line. Never LaTeX or dollar signs — use Unicode (θ π √ × ÷ ² ³ ≠ ≤ ≥ ∞ α β), fractions as plain text like (3/2), powers as superscripts like x².

"correct_answer" (string): Only meaningful if both booleans above are true, otherwise an empty string. The short-form final answer to the student's SPECIFIC question — a number, expression, or letter choice, never a full sentence.

"full_solution" (string): Only meaningful if both booleans above are true, otherwise an empty string. The complete step-by-step worked solution to the student's specific question, in this format:
"📋 FULL SOLUTION\\n\\n🔢 Step 1: ...\\n\\n🔢 Step 2: ...\\n\\n✅ Final answer: [same value as correct_answer]"
Same Unicode math formatting rules as above. Blank line between every step. Never more than 3 lines in a row without a blank line.

Output ONLY the JSON object, nothing else."""

    if image_b64:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": "Analyze this photo as instructed and return the JSON object."},
            ]},
        ]
        raw = chat(messages, model=VISION_MODEL, json_mode=True)
    else:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": f"Analyze this input as instructed and return the JSON object.\n\nInput: {question_text}"},
        ]
        raw = chat(messages, model=TEXT_MODEL, json_mode=True)

    data = json.loads(raw)

    topics = list(taxonomy.keys())
    topic = data.get("topic")
    if topic and topic not in taxonomy:
        close = difflib.get_close_matches(topic, topics, n=1, cutoff=0.6)
        topic = close[0] if close else (topics[0] if topics else topic)
    data["topic"] = topic

    subtopic = data.get("subtopic")
    valid_subtopics = taxonomy.get(topic, []) if topic else []
    if subtopic and subtopic not in valid_subtopics:
        close = difflib.get_close_matches(subtopic, valid_subtopics, n=1, cutoff=0.6)
        subtopic = close[0] if close else (valid_subtopics[0] if valid_subtopics else subtopic)
    data["subtopic"] = subtopic

    data["difficulty"] = _normalize_difficulty(data.get("difficulty"))

    return data


_INVALID_ANSWER_MARKERS = (
    "invalid", "cannot determine", "cannot be determined", "unable to",
    "not clear", "unclear", "cannot solve", "cannot be solved", "no valid",
    "not a valid", "cannot identify", "not enough information", "doesn't make sense",
    "does not make sense", "not a real", "nonsensical", "not possible to",
    "cannot answer", "can't determine", "can't be determined",
)


def looks_like_valid_answer(answer: str) -> bool:
    """
    Safety-net check on analyze_question()'s correct_answer field: a real SAT answer is
    short (a number, expression, or letter choice) — not a sentence. Catches the case
    where the model was handed something unsolvable and wrote an explanatory sentence in
    its place instead of a real answer, so it doesn't silently get treated as gradeable.
    """
    if not answer or not answer.strip():
        return False
    lowered = answer.strip().lower()
    if any(marker in lowered for marker in _INVALID_ANSWER_MARKERS):
        return False
    if len(answer.split()) > 8:
        return False
    return True


_ANSWER_PREFIX_RE = re.compile(
    r"^(?:the\s+answer\s+is\b|answer\s+is\b|answer\s*[:=]|it'?s\b)\s*",
    re.IGNORECASE,
)

_MIXED_NUMBER_RE = re.compile(r"^([+-]?)(\d+)\s+(\d+)/(\d+)$")
_FRACTION_RE = re.compile(r"^([+-]?\d+)/(\d+)$")
_PLAIN_NUMBER_RE = re.compile(r"^[+-]?(\d+\.\d+|\.\d+|\d+)$")

_ANSWER_TOLERANCE = 0.001


def _clean_answer(raw: str) -> str:
    """Strips whitespace, a leading filler prefix ('answer:', 'its', ...), and enclosing punctuation."""
    text = (raw or "").strip()
    text = _ANSWER_PREFIX_RE.sub("", text, count=1).strip()
    # Leading '.' is deliberately NOT stripped — it's a valid decimal start (e.g. ".5"),
    # only trailing punctuation like a sentence-ending period should be removed.
    text = text.lstrip(" ([{").rstrip(" )]}.,;:!?").strip()
    return text


def _try_parse_numeric(text: str) -> float | None:
    """Parses plain integers/decimals, negative numbers, simple fractions, and mixed numbers."""
    m = _MIXED_NUMBER_RE.match(text)
    if m:
        sign, whole, num, den = m.groups()
        den_val = int(den)
        if den_val == 0:
            return None
        value = int(whole) + int(num) / den_val
        return -value if sign == "-" else value

    m = _FRACTION_RE.match(text)
    if m:
        num, den = m.groups()
        den_val = int(den)
        if den_val == 0:
            return None
        return int(num) / den_val

    if _PLAIN_NUMBER_RE.match(text):
        return float(text)

    return None


def check_answer(question_text: str, correct_answer: str, student_answer: str) -> bool:
    """
    Fully deterministic — no API call. Handles the two answer shapes SAT questions
    actually come in: multiple-choice letters (A-D) and numeric values (including
    fractions/mixed numbers, compared by value with a small rounding tolerance).
    Anything else falls back to a normalized exact-text match.
    """
    cleaned_student = _clean_answer(student_answer)
    cleaned_correct = _clean_answer(correct_answer)

    if len(cleaned_student) == 1 and cleaned_student.upper() in ("A", "B", "C", "D"):
        return cleaned_student.upper() == cleaned_correct.upper()

    student_value = _try_parse_numeric(cleaned_student)
    correct_value = _try_parse_numeric(cleaned_correct)
    if student_value is not None and correct_value is not None:
        return abs(student_value - correct_value) < _ANSWER_TOLERANCE

    return cleaned_student.lower() == cleaned_correct.lower()


def generate_similar_question(topic: str, subtopic: str, difficulty: str | None = None) -> tuple[str, str, str, str | None]:
    """
    Generates a brand-new SAT-style question. If difficulty is given (the original
    question's difficulty), the AI is explicitly told to target that exact level, not
    just asked to rate whatever it happens to produce.
    Returns (question_text, correct_answer, solution_text, difficulty).
    """
    difficulty_instruction = (
        f'Target EXACTLY this difficulty level: "{difficulty}" — match the complexity of a real SAT question at that level.'
        if difficulty else
        "Write it at realistic SAT difficulty."
    )
    messages = [
        {"role": "system", "content": (
            f'You are an expert SAT math question writer. Write ONE new original SAT-style question '
            f'on the topic "{topic}", subtopic "{subtopic}". {difficulty_instruction}\n\n'
            "YOUR RESPONSE MUST use exactly this format:\n"
            "QUESTION: [the full question text, including answer choices if multiple choice]\n"
            "ANSWER: [the final answer only]\n"
            "DIFFICULTY: [Easy, Medium, or Hard — exactly one of these three words, rating the question you actually wrote]\n"
            "SOLUTION:\n"
            "📋 FULL SOLUTION\n\n"
            "🔢 Step 1: ...\n\n"
            "🔢 Step 2: ...\n\n"
            "✅ Final answer: [repeat the SAME answer]\n\n"
            "MATH FORMATTING — never use LaTeX or dollar signs:\n"
            "- Use Unicode: θ π √ × ÷ ² ³ ≠ ≤ ≥ ∞ α β\n"
            "- Fractions as plain text: (3/2) not \\frac{3}{2}\n"
            "- Powers as superscripts: x² not x^2\n"
            "- Roots as: √9 not \\sqrt{9}\n\n"
            "FORMATTING:\n"
            "- Blank line between every step\n"
            "- Never more than 3 lines in a row without a blank line"
        )},
        {"role": "user", "content": "Generate the question now."},
    ]
    raw = chat(messages).strip()
    q_match = re.search(r"QUESTION:\s*(.+?)\nANSWER:", raw, re.DOTALL)
    a_match = re.search(r"ANSWER:\s*(.+?)\nDIFFICULTY:", raw, re.DOTALL)
    d_match = re.search(r"DIFFICULTY:\s*(.+?)\nSOLUTION:", raw, re.DOTALL)
    s_match = re.search(r"SOLUTION:\s*(.+)", raw, re.DOTALL)
    question_text = q_match.group(1).strip() if q_match else raw
    correct_answer = a_match.group(1).strip() if a_match else ""
    result_difficulty = _normalize_difficulty(d_match.group(1).strip()) if d_match else None
    solution_text = s_match.group(1).strip() if s_match else ""
    return question_text, correct_answer, solution_text, result_difficulty


def get_text_explanation(question_text: str, correct_answer: str) -> str:
    """Generates a step-by-step explanation for a text-only question (no image), ending in the known answer."""
    messages = [
        {"role": "system", "content": (
            f"You are an expert SAT math tutor. The correct answer is: {correct_answer}. "
            "Provide a full step-by-step explanation that arrives at this exact answer, using this format:\n\n"
            "📋 FULL SOLUTION\n\n"
            "🔢 Step 1: ...\n\n"
            "🔢 Step 2: ...\n\n"
            f"✅ Final answer: {correct_answer}\n\n"
            "MATH FORMATTING — never use LaTeX or dollar signs. Use Unicode: θ π √ × ÷ ² ³ ≠ ≤ ≥ ∞ α β. "
            "Fractions as plain text like (3/2). Powers as x². Roots as √9.\n"
            "Blank line between every step. Never more than 3 lines in a row without a blank line."
        )},
        {"role": "user", "content": f"Question: {question_text}"},
    ]
    return chat(messages).strip()


def get_bank_explanation(image_url: str, correct_answer: str) -> str:
    """Downloads a question-bank image and generates a step-by-step explanation ending in the known answer."""
    resp = requests.get(image_url, timeout=15)
    resp.raise_for_status()
    image_b64 = base64.b64encode(resp.content).decode("utf-8")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": (
                    f"This is an SAT math question. The correct answer is: {correct_answer}. "
                    "Provide a full step-by-step explanation that arrives at this exact answer, using this format:\n\n"
                    "📋 FULL SOLUTION\n\n"
                    "🔢 Step 1: ...\n\n"
                    "🔢 Step 2: ...\n\n"
                    f"✅ Final answer: {correct_answer}\n\n"
                    "MATH FORMATTING — never use LaTeX or dollar signs. Use Unicode: θ π √ × ÷ ² ³ ≠ ≤ ≥ ∞ α β. "
                    "Fractions as plain text like (3/2). Powers as x². Roots as √9.\n"
                    "Blank line between every step. Never more than 3 lines in a row without a blank line."
                )},
            ],
        }
    ]
    return chat(messages, model=VISION_MODEL).strip()


# ── Keyboard helpers ──────────────────────────────────────────────────────────

def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        [[KeyboardButton("Solve a Problem")], [KeyboardButton("📚 Homework")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def yes_no_keyboard():
    return ReplyKeyboardMarkup(
        [[KeyboardButton("Yes"), KeyboardButton("No")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


QUALITY_ALL_GOOD = "✅ All good"
QUALITY_REPORT_ISSUE = "⚠️ Report an issue"


def quality_review_keyboard():
    return ReplyKeyboardMarkup(
        [[KeyboardButton(QUALITY_ALL_GOOD)], [KeyboardButton(QUALITY_REPORT_ISSUE)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def group_keyboard():
    try:
        groups = db_get_groups()
    except Exception:
        groups = []
    return ReplyKeyboardMarkup(
        [[KeyboardButton(g)] for g in groups],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


# ── Progress report helpers ───────────────────────────────────────────────────

def format_student_overview(students: list) -> str:
    if not students:
        return "No students found."

    # Group by group_name
    by_group: dict[str, list] = {}
    for s in students:
        g = s.get("group_name") or "Not enrolled"
        by_group.setdefault(g, []).append(s)

    lines = ["📊 Student Progress\n" + "─" * 30]
    for group, members in by_group.items():
        lines.append(f"\n📋 {group} ({len(members)} students)")
        for s in members:
            attempts = s.get("question_attempts", [])
            total = len(attempts)
            correct = sum(1 for a in attempts if a["is_correct"])
            pct = f"{round(correct/total*100)}%" if total else "—"
            lines.append(f"  👤 {s['full_name']} — {total}Q  ✅{correct}  ({pct})")
    return "\n".join(lines)


def format_student_detail(student: dict) -> str:
    attempts = student.get("question_attempts", [])
    total = len(attempts)
    correct = sum(1 for a in attempts if a["is_correct"])
    wrong = total - correct

    topic_fails: dict[str, int] = {}
    for a in attempts:
        if not a["is_correct"]:
            topic_fails[a["topic"]] = topic_fails.get(a["topic"], 0) + 1
    struggled = sorted(topic_fails, key=lambda t: topic_fails[t], reverse=True)[:3]

    lines = [
        f"📋 {student['full_name']} — {student.get('group_name') or 'Not enrolled'}",
        f"Total: {total} | ✅ Correct: {correct} | ❌ Wrong: {wrong}",
        f"Struggling with: {', '.join(struggled) if struggled else 'None'}",
        "",
        "── Last 10 attempts ──",
    ]
    for a in attempts[-10:]:
        status = "✅" if a["is_correct"] else "❌"
        q = a["question"][:55] + "…" if len(a["question"]) > 55 else a["question"]
        lines.append(f"{status} [{a['topic']}] {q}")
    return "\n".join(lines)


def format_students_list(students: list, header: str) -> str:
    if not students:
        return "No students found."
    lines = [header + "\n" + "─" * 30]
    for s in students:
        attempts = s.get("question_attempts", [])
        total = len(attempts)
        correct = sum(1 for a in attempts if a["is_correct"])
        pct = f"{round(correct/total*100)}%" if total else "—"
        lines.append(f"👤 {s['full_name']} ({s['group_name']}) — {total}Q  ✅{correct}  ({pct})")
    return "\n".join(lines)


# ── Global block gate — runs before ANY other handler, for ANY update type ────

async def global_block_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.id == SUPER_ADMIN_ID:
        return

    try:
        student = db_get_student(user.id)
    except Exception as e:
        logger.error(f"DB error in global block check: {e}")
        return  # fail-open — a DB hiccup shouldn't lock everyone out

    if not (student and student.get("is_blocked")):
        return

    text = "🚫 You've been restricted from using this bot. Contact your teacher for help."
    if update.callback_query:
        await update.callback_query.answer(text=text, show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(text)

    raise ApplicationHandlerStop()


# ── Conversation handlers ─────────────────────────────────────────────────────

async def handle_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id

    # ── Super Admin ──
    if telegram_id == SUPER_ADMIN_ID:
        await update.message.reply_text(
            f"👑 Welcome back, Boss!\n\n{SUPER_ADMIN_COMMANDS}",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    # ── Support check ──
    try:
        support = db_get_support(telegram_id)
    except Exception as e:
        logger.error(f"DB error checking support: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if support:
        if support.get("full_name"):
            # Returning Support
            first_name = support["full_name"].split()[0]
            await update.message.reply_text(
                f"Welcome back, {first_name}! 🛡️\n\n{SUPPORT_COMMANDS}",
                reply_markup=ReplyKeyboardRemove(),
            )
            return ConversationHandler.END
        else:
            # New Support — needs setup
            await update.message.reply_text(
                "🛡️ Welcome, Support! Quick setup first.\n\n"
                "What's your full name?"
            )
            return SUPPORT_REGISTERING_NAME

    # ── Teacher check ──
    try:
        teacher = db_get_teacher(telegram_id)
    except Exception as e:
        logger.error(f"DB error checking teacher: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if teacher:
        if teacher.get("full_name"):
            # Returning teacher
            first_name = teacher["full_name"].split()[0]
            await update.message.reply_text(
                f"👨‍🏫 Welcome back, {first_name}!\n\n{TEACHER_COMMANDS}",
                reply_markup=ReplyKeyboardRemove(),
            )
            return ConversationHandler.END
        else:
            # New teacher — needs setup
            await update.message.reply_text(
                "👨‍🏫 Welcome, Educator! Quick setup before we begin.\n\n"
                "What's your full name? (e.g. John Smith)"
            )
            return TEACHER_REGISTERING_NAME

    # ── Student check ──
    try:
        student = db_get_student(telegram_id)
    except Exception as e:
        logger.error(f"DB error on entry: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if student:
        first_name = student["full_name"].split()[0]
        await update.message.reply_text(
            f"Welcome back, {first_name}! What would you like to do?",
            reply_markup=main_menu_keyboard(),
        )
        return WAITING_FOR_MENU
    else:
        await update.message.reply_text(
            "👋 Welcome! Let's get you registered before we start.\n\n"
            "What is your full name? Please write it as:\nFirstname Lastname"
        )
        return REGISTERING_NAME


# ── Teacher onboarding ────────────────────────────────────────────────────────

async def teacher_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if len(name.split()) < 2:
        await update.message.reply_text(
            "Please enter both your first and last name.\nExample: John Smith"
        )
        return TEACHER_REGISTERING_NAME

    context.user_data["teacher_name"] = name
    await update.message.reply_text(
        f"Thanks, {name.split()[0]}! Which group do you teach?",
        reply_markup=group_keyboard(),
    )
    return TEACHER_REGISTERING_GROUP


async def teacher_receive_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    group = update.message.text.strip()

    try:
        groups = db_get_groups()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return TEACHER_REGISTERING_GROUP

    if group not in groups:
        await update.message.reply_text(
            "Please choose a group from the buttons shown.",
            reply_markup=group_keyboard(),
        )
        return TEACHER_REGISTERING_GROUP

    telegram_id = update.effective_user.id
    full_name = context.user_data["teacher_name"]

    try:
        db_update_teacher_setup(telegram_id, full_name, group)
    except Exception as e:
        logger.error(f"DB error saving teacher setup: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    first_name = full_name.split()[0]
    await update.message.reply_text(
        f"✅ All set, {first_name}! Here are your commands.\n\n{TEACHER_COMMANDS}",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


# ── Support onboarding ────────────────────────────────────────────────────────

async def support_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if len(name.split()) < 2:
        await update.message.reply_text(
            "Please enter both your first and last name.\nExample: John Smith"
        )
        return SUPPORT_REGISTERING_NAME

    telegram_id = update.effective_user.id
    try:
        db_update_support_setup(telegram_id, name)
    except Exception as e:
        logger.error(f"DB error saving support setup: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    first_name = name.split()[0]
    await update.message.reply_text(
        f"✅ All set, {first_name}! Here are your commands.\n\n{SUPPORT_COMMANDS}",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


# ── Student registration ──────────────────────────────────────────────────────

async def receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if len(name.split()) < 2:
        await update.message.reply_text(
            "Please enter both your first and last name.\nExample: John Smith"
        )
        return REGISTERING_NAME

    telegram_id = update.effective_user.id
    try:
        db_register_student(telegram_id, name)
    except Exception as e:
        logger.error(f"DB error registering student: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    first_name = name.split()[0]
    await update.message.reply_text(
        f"🎉 Welcome, {first_name}! You're all set to start tutoring right away.\n\n"
        "If you'd like to join a class group later (for progress tracking with your teacher), "
        "just send /join anytime.\n\nWhat would you like to do?",
        reply_markup=main_menu_keyboard(),
    )
    return WAITING_FOR_MENU


# ── /join — group enrollment via class code ───────────────────────────────────

async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    try:
        student = db_get_student(telegram_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if not student:
        await update.message.reply_text("Please send /start first to register.")
        return ConversationHandler.END

    status = student.get("registration_status", "unregistered")
    if status == "approved":
        await update.message.reply_text(f"You're already enrolled in {student.get('group_name')}.")
        return WAITING_FOR_MENU

    await update.message.reply_text(
        "Which group would you like to join?",
        reply_markup=group_keyboard(),
    )
    return JOIN_SELECT_GROUP


async def receive_join_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    group = update.message.text.strip()

    try:
        groups = db_get_groups()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return JOIN_SELECT_GROUP

    if group not in groups:
        await update.message.reply_text(
            "Please choose one of the groups shown below:",
            reply_markup=group_keyboard(),
        )
        return JOIN_SELECT_GROUP

    context.user_data["join_group"] = group
    await update.message.reply_text(
        "Enter your class code:",
        reply_markup=ReplyKeyboardRemove(),
    )
    return JOIN_ENTER_CODE


async def receive_join_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = update.message.text.strip()
    group = context.user_data.get("join_group")
    telegram_id = update.effective_user.id

    try:
        student = db_get_student(telegram_id)
        correct_code = db_get_group_join_code(group)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    full_name = student["full_name"] if student else "there"
    first_name = full_name.split()[0]

    if correct_code and code == correct_code:
        try:
            db_approve_join(telegram_id, group)
        except Exception as e:
            logger.error(f"DB error approving join: {e}")
            await update.message.reply_text(DB_ERROR_MSG)
            return ConversationHandler.END

        await update.message.reply_text(
            f"✅ You're all set, {first_name}! Enrolled in {group}.",
            reply_markup=main_menu_keyboard(),
        )
        return WAITING_FOR_MENU

    # Wrong code — send for manual review
    try:
        db_set_join_pending(telegram_id, group, code)
    except Exception as e:
        logger.error(f"DB error setting join pending: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    await update.message.reply_text(
        "That code didn't match. Your request has been sent for review — "
        "we'll let you know once it's approved. You can keep using the tutor in the meantime.",
        reply_markup=main_menu_keyboard(),
    )

    try:
        await notify_join_reviewers(context, telegram_id, full_name, group)
    except Exception as e:
        logger.error(f"Error notifying reviewers of join request: {e}")

    return WAITING_FOR_MENU


async def notify_join_reviewers(context: ContextTypes.DEFAULT_TYPE, telegram_id: int, full_name: str, group: str) -> None:
    try:
        chat = await context.bot.get_chat(telegram_id)
        username = f"@{chat.username}" if chat.username else "none"
    except Exception:
        username = "none"

    text = (
        "🔔 New group join request\n\n"
        f"Name: {full_name}\n"
        f"Username: {username}\n"
        f"Telegram ID: {telegram_id}\n"
        f"Requested group: {group}"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"joinreview:approve:{telegram_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"joinreview:reject:{telegram_id}"),
    ]])

    teacher = db_get_teacher_by_group(group)
    if teacher:
        recipients = [teacher["telegram_id"]]
    else:
        recipients = [s["telegram_id"] for s in db_all_support() if s.get("full_name")]
        recipients.append(SUPER_ADMIN_ID)

    for chat_id in recipients:
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)
        except Exception as e:
            logger.error(f"Error sending join review notice to {chat_id}: {e}")


async def handle_join_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    try:
        _, action, student_id_str = query.data.split(":")
        student_id = int(student_id_str)
    except Exception:
        return

    reviewer_id = update.effective_user.id
    try:
        role, role_row = get_caller_role(reviewer_id)
    except Exception:
        await query.edit_message_text("⚠️ Error checking your permissions.", reply_markup=None)
        return

    try:
        student = db_get_student(student_id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return

    if not student:
        await query.edit_message_text("⚠️ This student no longer exists.", reply_markup=None)
        return

    # Check "already resolved" FIRST — a stale button on a resolved request should never
    # show a permission error, even if the reviewer's own group no longer matches.
    if student.get("registration_status") != "pending":
        await query.edit_message_text(
            f"ℹ️ This request has already been handled (status: {student.get('registration_status')}).",
            reply_markup=None,
        )
        return

    pending_group = student.get("pending_group")

    if role == "teacher" and role_row.get("group_name") != pending_group:
        await query.edit_message_text("❌ You can only review requests for your own group.", reply_markup=None)
        return
    if role not in ("super_admin", "support", "teacher"):
        await query.edit_message_text("⛔ This action is not available.", reply_markup=None)
        return

    full_name = student.get("full_name", "Student")

    if action == "approve":
        try:
            db_approve_join(student_id, pending_group)
        except Exception as e:
            logger.error(f"DB error approving join via callback: {e}")
            await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
            return
        await query.edit_message_text(f"✅ Approved — {full_name} enrolled in {pending_group}.", reply_markup=None)
        try:
            await context.bot.send_message(
                chat_id=student_id,
                text=f"✅ You're all set! You've been approved and enrolled in {pending_group}.",
            )
        except Exception as e:
            logger.error(f"Error notifying student of approval: {e}")
    else:
        try:
            db_reject_join(student_id)
        except Exception as e:
            logger.error(f"DB error rejecting join via callback: {e}")
            await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
            return
        await query.edit_message_text(f"❌ Rejected — {full_name}'s request for {pending_group} was declined.", reply_markup=None)
        try:
            await context.bot.send_message(
                chat_id=student_id,
                text="Your group join request wasn't approved this time. You can try /join again anytime.",
            )
        except Exception as e:
            logger.error(f"Error notifying student of rejection: {e}")


# ── Homework system — /addlesson (Teacher own group, Support, Super Admin) ────

async def cmd_addlesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END
    if role not in ("super_admin", "support", "teacher"):
        await update.message.reply_text("⛔ This command is not available.")
        return ConversationHandler.END

    if role == "teacher":
        group = role_row.get("group_name")
        if not group:
            await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
            return ConversationHandler.END
    else:
        if not context.args:
            await update.message.reply_text("Usage: /addlesson [group name]")
            return ConversationHandler.END
        group = " ".join(context.args).strip()
        try:
            if not db_group_exists(group):
                await update.message.reply_text(f"⚠️ Group '{group}' not found.")
                return ConversationHandler.END
        except Exception:
            await update.message.reply_text(DB_ERROR_MSG)
            return ConversationHandler.END

    context.user_data["addlesson_group"] = group
    context.user_data["addlesson_items"] = []
    await update.message.reply_text("What is the lesson date? (e.g. 'July 7')")
    return ADDLESSON_DATE


async def receive_lesson_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    date_text = update.message.text.strip()
    context.user_data["addlesson_date"] = date_text
    await update.message.reply_text(
        "Enter homework items one per message. Type /done when finished."
    )
    return ADDLESSON_ITEMS


async def receive_lesson_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    items = context.user_data.setdefault("addlesson_items", [])
    items.append(text)
    await update.message.reply_text(f"Added item {len(items)}. Send the next one, or /done to finish.")
    return ADDLESSON_ITEMS


async def cmd_done_addlesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    items = context.user_data.get("addlesson_items", [])
    group = context.user_data.get("addlesson_group")
    date_text = context.user_data.get("addlesson_date")

    if not items:
        await update.message.reply_text("You haven't added any homework items yet. Send at least one, or /cancel.")
        return ADDLESSON_ITEMS

    telegram_id = update.effective_user.id
    try:
        lesson = db_create_lesson(group, date_text, telegram_id)
        for i, description in enumerate(items, start=1):
            db_add_homework_item(lesson["id"], i, description)
    except Exception as e:
        logger.error(f"DB error saving lesson: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    await update.message.reply_text(f"✅ Lesson for {date_text} saved with {len(items)} homework items.")

    context.user_data.pop("addlesson_group", None)
    context.user_data.pop("addlesson_date", None)
    context.user_data.pop("addlesson_items", None)

    return await start_attendance_flow(update, context, lesson)


# ── Attendance flow — right after /addlesson finishes ─────────────────────────

def build_attendance_keyboard(lesson_id: int, students: list[dict], present_ids: set[int]) -> InlineKeyboardMarkup:
    buttons = []
    for s in students:
        mark = "✅" if s["telegram_id"] in present_ids else "⬜"
        buttons.append([InlineKeyboardButton(
            f"{mark} {s['full_name']}",
            callback_data=f"attendtoggle:{lesson_id}:{s['telegram_id']}",
        )])
    buttons.append([InlineKeyboardButton("✅ Done", callback_data=f"attenddone:{lesson_id}")])
    return InlineKeyboardMarkup(buttons)


# Participation rating — collected one present student at a time, right after
# the present/absent checklist is submitted via "Done".
PARTICIPATION_OPTIONS = [
    ("distracted", "😴 Distracted"),
    ("okay",       "😐 Okay"),
    ("engaged",    "🙂 Engaged"),
    ("excellent",  "🤩 Excellent"),
]
_PARTICIPATION_LABELS = dict(PARTICIPATION_OPTIONS)


def participation_rating_keyboard(attendance_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"partrate:{attendance_id}:{code}")]
        for code, label in PARTICIPATION_OPTIONS
    ])


def participation_note_keyboard(attendance_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ Skip", callback_data=f"partskip:{attendance_id}")]])


async def start_attendance_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, lesson: dict) -> int:
    try:
        students = db_get_approved_students(lesson["group_name"])
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if not students:
        await update.message.reply_text("No approved students in this group yet — skipping attendance.")
        return ConversationHandler.END

    context.user_data["attendance_present_ids"] = set()

    await update.message.reply_text(
        "Who was PRESENT in this class? Tap each present student, then press Done.",
        reply_markup=build_attendance_keyboard(lesson["id"], students, set()),
    )
    return ATTENDANCE_SELECT_PRESENT


async def handle_attendance_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    try:
        _, lesson_id_str, student_id_str = query.data.split(":")
        lesson_id = int(lesson_id_str)
        student_id = int(student_id_str)
    except Exception:
        return ATTENDANCE_SELECT_PRESENT

    present_ids = context.user_data.setdefault("attendance_present_ids", set())
    if student_id in present_ids:
        present_ids.discard(student_id)
    else:
        present_ids.add(student_id)

    try:
        lesson = db_get_lesson(lesson_id)
        students = db_get_approved_students(lesson["group_name"]) if lesson else []
    except Exception:
        students = []

    await query.edit_message_reply_markup(reply_markup=build_attendance_keyboard(lesson_id, students, present_ids))
    return ATTENDANCE_SELECT_PRESENT


async def handle_attendance_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    try:
        _, lesson_id_str = query.data.split(":")
        lesson_id = int(lesson_id_str)
    except Exception:
        return ConversationHandler.END

    present_ids = context.user_data.get("attendance_present_ids", set())

    try:
        lesson = db_get_lesson(lesson_id)
        students = db_get_approved_students(lesson["group_name"]) if lesson else []
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return ConversationHandler.END

    present_count = 0
    present_entries = []  # (student, attendance_row)
    absent_entries = []   # (student, attendance_row)
    for s in students:
        status = "present" if s["telegram_id"] in present_ids else "absent"
        try:
            row = db_upsert_attendance(lesson_id, s["telegram_id"], status)
        except Exception as e:
            logger.error(f"DB error saving attendance for {s['telegram_id']}: {e}")
            continue
        if status == "present":
            present_count += 1
            present_entries.append((s, row))
        else:
            absent_entries.append((s, row))

    await query.edit_message_text(
        f"✅ Attendance saved — {present_count} present, {len(absent_entries)} absent.",
        reply_markup=None,
    )

    context.user_data.pop("attendance_present_ids", None)

    date_str = lesson["lesson_date"] if lesson else "the"
    await notify_absent_students(context, date_str, absent_entries)

    if not present_entries:
        return ConversationHandler.END

    context.user_data["participation_queue"] = [
        {"attendance_id": row["id"], "full_name": s["full_name"]}
        for s, row in present_entries
    ]
    return await send_next_participation_prompt(context, update.effective_chat.id)


async def notify_absent_students(context: ContextTypes.DEFAULT_TYPE, date_str: str, absent_entries: list) -> None:
    """Messages each absent student and pushes THEM (not the teacher) into
    ABSENCE_REASON_REPLY so their next reply is captured as the absence reason."""
    for student, attendance_row in absent_entries:
        student_id = student["telegram_id"]
        try:
            await context.bot.send_message(
                chat_id=student_id,
                text=f"👋 Your teacher noticed you missed the {date_str} class. Can you share why?",
            )
        except Exception as e:
            logger.error(f"Error sending absence follow-up to {student_id}: {e}")
            continue

        context.application.user_data[student_id]["absence_attendance_id"] = attendance_row["id"]
        if CONV_HANDLER is not None:
            CONV_HANDLER._conversations[(student_id, student_id)] = ABSENCE_REASON_REPLY


# ── Participation rating — one present student at a time, right after Done ────

async def send_next_participation_prompt(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    """Pops the next present student off the queue and asks for their rating.
    Ends the teacher's conversation once the queue is empty."""
    queue = context.user_data.get("participation_queue", [])
    if not queue:
        context.user_data.pop("participation_current", None)
        await context.bot.send_message(chat_id=chat_id, text="✅ Participation notes saved for all present students.")
        return ConversationHandler.END

    student = queue.pop(0)
    context.user_data["participation_current"] = student
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"How was {student['full_name']}'s participation?",
        reply_markup=participation_rating_keyboard(student["attendance_id"]),
    )
    return PARTICIPATION_RATING_SELECT


async def handle_participation_rating(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    try:
        _, attendance_id_str, code = query.data.split(":")
        attendance_id = int(attendance_id_str)
    except Exception:
        return PARTICIPATION_RATING_SELECT

    label = _PARTICIPATION_LABELS.get(code)
    if not label:
        return PARTICIPATION_RATING_SELECT

    try:
        db_save_participation_rating(attendance_id, label)
    except Exception as e:
        logger.error(f"DB error saving participation rating: {e}")

    student = context.user_data.get("participation_current", {})
    full_name = student.get("full_name", "this student")
    await query.edit_message_text(f"{label} — {full_name}", reply_markup=None)

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"Any additional thoughts on {full_name}? (optional)",
        reply_markup=participation_note_keyboard(attendance_id),
    )
    return PARTICIPATION_NOTE_REPLY


async def handle_participation_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    return await send_next_participation_prompt(context, update.effective_chat.id)


async def receive_participation_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message.text:
        await update.message.reply_text("Please send a short text note, or tap Skip above.")
        return PARTICIPATION_NOTE_REPLY

    student = context.user_data.get("participation_current", {})
    attendance_id = student.get("attendance_id")
    note = update.message.text.strip()

    if attendance_id:
        try:
            db_save_participation_notes(attendance_id, note)
        except Exception as e:
            logger.error(f"DB error saving participation note: {e}")

    await update.message.reply_text("Noted ✅")
    return await send_next_participation_prompt(context, update.effective_chat.id)


async def receive_absence_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message.text:
        await update.message.reply_text("Please reply with a short text description of why you were absent.")
        return ABSENCE_REASON_REPLY

    reason = update.message.text.strip()
    attendance_id = context.user_data.get("absence_attendance_id")

    if attendance_id:
        try:
            db_save_absence_reason(attendance_id, reason)
        except Exception as e:
            logger.error(f"DB error saving absence reason: {e}")

    context.user_data.pop("absence_attendance_id", None)
    await update.message.reply_text("Thanks for letting us know! 🙏", reply_markup=main_menu_keyboard())
    return WAITING_FOR_MENU


# ── Homework system — student submission flow ─────────────────────────────────

async def cmd_homework(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    try:
        student = db_get_student(telegram_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return ConversationHandler.END

    if not student:
        await update.message.reply_text("Please send /start first to register.")
        return ConversationHandler.END

    group = student.get("group_name")
    if not group:
        await update.message.reply_text(
            "You're not enrolled in a group yet, so there's no homework to show. Send /join to join a class."
        )
        return WAITING_FOR_MENU

    try:
        lessons = db_get_lessons_for_group(group)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return WAITING_FOR_MENU

    if not lessons:
        await update.message.reply_text("No homework has been posted for your group yet.")
        return WAITING_FOR_MENU

    buttons = [[InlineKeyboardButton(l["lesson_date"], callback_data=f"hwlesson:{l['id']}")] for l in lessons]
    await update.message.reply_text(
        "📚 Select a lesson to view its homework:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return HOMEWORK_SELECT_LESSON


async def receive_homework_lesson_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    try:
        _, lesson_id_str = query.data.split(":")
        lesson_id = int(lesson_id_str)
    except Exception:
        return HOMEWORK_SELECT_LESSON

    context.user_data["homework_lesson_id"] = lesson_id
    await query.edit_message_text("Loading homework...", reply_markup=None)
    return await advance_homework(update, context)


async def advance_homework(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Finds the student's next un-submitted item for the selected lesson and sends it,
    or finishes the lesson if everything is already submitted. Always re-checks the DB
    fresh, so revisiting a lesson correctly skips items already done."""
    telegram_id = update.effective_user.id
    lesson_id = context.user_data.get("homework_lesson_id")
    chat_id = update.effective_chat.id

    try:
        items = db_get_homework_items(lesson_id)
        submitted_ids = db_get_submitted_item_ids(lesson_id, telegram_id)
    except Exception:
        await context.bot.send_message(chat_id, DB_ERROR_MSG)
        return WAITING_FOR_MENU

    next_item = next((it for it in items if it["id"] not in submitted_ids), None)

    if not next_item:
        try:
            lesson = db_get_lesson(lesson_id)
        except Exception:
            lesson = None
        date_str = lesson["lesson_date"] if lesson else "this lesson"
        await context.bot.send_message(
            chat_id, f"🎉 All done for {date_str}! Great work.",
            reply_markup=main_menu_keyboard(),
        )
        context.user_data.pop("homework_lesson_id", None)
        context.user_data.pop("homework_current_item_id", None)
        context.user_data.pop("homework_current_item_number", None)
        context.user_data.pop("homework_current_item_description", None)
        return WAITING_FOR_MENU

    context.user_data["homework_current_item_id"] = next_item["id"]
    context.user_data["homework_current_item_number"] = next_item["item_number"]
    context.user_data["homework_current_item_description"] = next_item["description"]
    await context.bot.send_message(
        chat_id,
        f"📖 Item {next_item['item_number']}: {next_item['description']}\nSend your finished homework here 👇",
    )
    return HOMEWORK_AWAITING_SUBMISSION


def _archive_backup_ref(message_id: int) -> str:
    chat_id_str = str(HOMEWORK_ARCHIVE_GROUP_ID)
    if chat_id_str.startswith("-100"):
        internal_id = chat_id_str[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return str(message_id)


async def receive_homework_submission(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    item_id = context.user_data.get("homework_current_item_id")
    item_number = context.user_data.get("homework_current_item_number")
    item_description = context.user_data.get("homework_current_item_description")
    lesson_id = context.user_data.get("homework_lesson_id")

    try:
        student = db_get_student(telegram_id)
        lesson = db_get_lesson(lesson_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return HOMEWORK_AWAITING_SUBMISSION

    full_name = student["full_name"] if student else "Unknown"
    group = lesson["group_name"] if lesson else "Unknown"
    date_str = lesson["lesson_date"] if lesson else "Unknown"
    item_label = f"Item {item_number}: {item_description}" if item_description else f"Item {item_number}"
    caption = f"{full_name} — {group} — {date_str} — {item_label}"

    try:
        if update.message.photo:
            forwarded = await context.bot.send_photo(
                chat_id=HOMEWORK_ARCHIVE_GROUP_ID,
                photo=update.message.photo[-1].file_id,
                caption=caption,
            )
        elif update.message.text:
            forwarded = await context.bot.send_message(
                chat_id=HOMEWORK_ARCHIVE_GROUP_ID,
                text=f"{caption}\n\n{update.message.text}",
            )
        else:
            await update.message.reply_text("Please send a photo or text of your finished homework.")
            return HOMEWORK_AWAITING_SUBMISSION
    except Exception as e:
        logger.error(f"Error archiving homework submission: {e}")
        await update.message.reply_text("⚠️ Sorry, I had trouble saving that. Please try again.")
        return HOMEWORK_AWAITING_SUBMISSION

    backup_ref = _archive_backup_ref(forwarded.message_id)

    try:
        db_upsert_submission(item_id, telegram_id, backup_ref)
    except Exception as e:
        logger.error(f"DB error saving homework submission: {e}")
        await update.message.reply_text(DB_ERROR_MSG)
        return HOMEWORK_AWAITING_SUBMISSION

    return await advance_homework(update, context)


# ── Homework system — /homeworkreport (Teacher own group, Support, Super Admin) ─

def format_homework_report(lesson: dict, students: list[dict], submitted_ids: set[int]) -> str:
    submitted = [s["full_name"] for s in students if s["telegram_id"] in submitted_ids]
    not_submitted = [s["full_name"] for s in students if s["telegram_id"] not in submitted_ids]
    lines = [
        f"📚 Homework report — {lesson['group_name']} — {lesson['lesson_date']}\n" + "─" * 30,
        f"✅ Submitted ({len(submitted)}): {', '.join(submitted) if submitted else 'none'}",
        f"❌ Not submitted ({len(not_submitted)}): {', '.join(not_submitted) if not_submitted else 'none'}",
    ]
    return "\n".join(lines)


async def cmd_homeworkreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support", "teacher"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /homeworkreport [date]")
        return

    if role == "teacher":
        group = role_row.get("group_name")
        if not group:
            await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
            return
        date_text = " ".join(context.args).strip()
    else:
        # Support/Super Admin operate across all groups, so the group must be specified.
        if len(context.args) < 2:
            await update.message.reply_text("Usage: /homeworkreport [group] [date]")
            return
        group = context.args[0]
        date_text = " ".join(context.args[1:]).strip()

    try:
        lesson = db_get_lesson_by_group_and_date(group, date_text)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not lesson:
        await update.message.reply_text(f"⚠️ No lesson found for {group} on '{date_text}'.")
        return

    try:
        students = db_get_approved_students(group)
        submitted_ids = _lesson_submitted_student_ids(lesson["id"], students)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    text = format_homework_report(lesson, students, submitted_ids)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📩 Remind non-submitters", callback_data=f"hwremind:{lesson['id']}"),
    ]])
    await update.message.reply_text(text, reply_markup=keyboard)


def _lesson_submitted_student_ids(lesson_id: int, students: list[dict]) -> set[int]:
    """A student counts as 'submitted' for a lesson only once ALL of its items are submitted."""
    items = db_get_homework_items(lesson_id)
    item_ids = [it["id"] for it in items]
    if not item_ids:
        return set()

    result = (
        supabase.table("homework_submissions")
        .select("student_id, homework_item_id")
        .in_("homework_item_id", item_ids)
        .eq("status", "submitted")
        .execute()
    )
    per_student: dict[int, set[int]] = {}
    for row in result.data:
        per_student.setdefault(row["student_id"], set()).add(row["homework_item_id"])

    all_items = set(item_ids)
    return {sid for sid, done in per_student.items() if done >= all_items}


async def handle_homework_remind_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    try:
        _, lesson_id_str = query.data.split(":")
        lesson_id = int(lesson_id_str)
    except Exception:
        return

    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return
    if role not in ("super_admin", "support", "teacher"):
        await query.edit_message_text("⛔ This action is not available.", reply_markup=None)
        return

    try:
        lesson = db_get_lesson(lesson_id)
        if not lesson:
            await query.edit_message_text("⚠️ This lesson no longer exists.", reply_markup=None)
            return
        students = db_get_approved_students(lesson["group_name"])
        submitted_ids = _lesson_submitted_student_ids(lesson_id, students)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return

    non_submitters = [s for s in students if s["telegram_id"] not in submitted_ids]
    reminded = 0
    for s in non_submitters:
        try:
            await context.bot.send_message(
                chat_id=s["telegram_id"],
                text=(
                    f"👋 Your teacher noticed you haven't submitted homework for {lesson['lesson_date']} yet. "
                    "Please send it when ready!"
                ),
            )
            reminded += 1
        except Exception as e:
            logger.error(f"Error sending homework reminder to {s['telegram_id']}: {e}")

    await query.edit_message_text(
        f"📩 Reminder sent to {reminded} student(s) who haven't submitted yet.",
        reply_markup=None,
    )


# ── /attendance [student] (Teacher own group, Support, Super Admin) ──────────
# Reuses the same safe name-targeting pattern as /block, /unblock, /unenroll —
# this shows absence reasons, so an ambiguous match landing on the wrong
# student would leak another student's private data.

async def build_attendance_report_text(student: dict) -> str:
    try:
        absences = db_get_absences_for_student(student["telegram_id"])
    except Exception:
        return DB_ERROR_MSG

    lines = [
        f"📋 Attendance — {student['full_name']}\n" + "─" * 30,
        f"Total absences: {len(absences)}",
    ]
    if absences:
        lines.append("")
        for a in absences:
            reason = a["absence_reason"] or "No reason given"
            lines.append(f"❌ {a['lesson_date']} — {reason}")
    return "\n".join(lines)


async def cmd_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support", "teacher"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if role == "teacher" and not role_row.get("group_name"):
        await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /attendance [student name]")
        return

    name = " ".join(context.args)
    group_filter = role_row.get("group_name") if role == "teacher" else None

    try:
        matches = db_find_students_by_name(name, group_filter)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not matches:
        await update.message.reply_text(f"⚠️ No student found matching '{name}'.")
        return

    if len(matches) == 1:
        text = await build_attendance_report_text(matches[0])
        await update.message.reply_text(text)
        return

    buttons = [
        [InlineKeyboardButton(
            f"{s['full_name']} — {s.get('group_name') or 'no group'}",
            callback_data=f"attendreport:{s['telegram_id']}",
        )]
        for s in matches
    ]
    await update.message.reply_text("Select the student:", reply_markup=InlineKeyboardMarkup(buttons))


async def handle_attendance_report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    try:
        _, student_id_str = query.data.split(":")
        student_id = int(student_id_str)
    except Exception:
        return

    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return
    if role not in ("super_admin", "support", "teacher"):
        await query.edit_message_text("⛔ This action is not available.", reply_markup=None)
        return

    try:
        student = db_get_student(student_id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return
    if not student:
        await query.edit_message_text("⚠️ This student no longer exists.", reply_markup=None)
        return

    if role == "teacher" and student.get("group_name") != role_row.get("group_name"):
        await query.edit_message_text("❌ You can only view students in your own group.", reply_markup=None)
        return

    text = await build_attendance_report_text(student)
    await query.edit_message_text(text, reply_markup=None)


# ── Tutoring flow ─────────────────────────────────────────────────────────────

async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Please send your math problem (text or photo).",
        reply_markup=ReplyKeyboardRemove(),
    )
    return WAITING_FOR_QUESTION


async def receive_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    telegram_id = update.effective_user.id
    try:
        student = db_get_student(telegram_id)
    except Exception:
        student = None

    limit_updates = {}
    if student:
        status, limit_updates = check_question_limit(student)
        if status == "cooldown":
            return WAITING_FOR_QUESTION

        if status == "capped":
            if limit_updates:
                try:
                    db_update_student_limits(telegram_id, limit_updates)
                except Exception as e:
                    logger.error(f"DB error updating student limits: {e}")
            await update.message.reply_text(
                "You've reached your question limit for today. Come back tomorrow, or message your teacher if you need help sooner! 📚",
                reply_markup=main_menu_keyboard(),
            )
            return WAITING_FOR_MENU

        # status == "ok": don't persist the incremented daily_question_count yet — only a
        # confirmed, genuine question should consume a slot. The cooldown timestamp itself
        # is persisted either way (below) so rapid-fire spam is still throttled.

    image_b64 = None
    photo_bytes = None
    if update.message.photo:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()
        image_b64 = base64.b64encode(photo_bytes).decode("utf-8")

    await update.message.reply_text("🔍 Analyzing your question...")

    def persist_cooldown_only():
        """Keeps the anti-spam cooldown timestamp but does NOT consume a daily question slot."""
        if not student:
            return
        cooldown_only = {k: v for k, v in limit_updates.items() if k != "daily_question_count"}
        if cooldown_only:
            try:
                db_update_student_limits(telegram_id, cooldown_only)
            except Exception as e:
                logger.error(f"DB error updating student limits: {e}")

    try:
        taxonomy = db_get_topic_taxonomy()
        data = analyze_question(
            question_text=None if image_b64 else update.message.text,
            image_b64=image_b64,
            taxonomy=taxonomy,
        )

        if not data.get("is_valid_question"):
            persist_cooldown_only()
            await update.message.reply_text(
                "It seems you've included symbols or text that are difficult to interpret as a math question. "
                "Please send a clear photo or type your SAT math question clearly."
            )
            return WAITING_FOR_QUESTION

        if not data.get("is_sat_math_topic"):
            persist_cooldown_only()
            await update.message.reply_text(
                "📚 I can only help with SAT Math questions. This looks like it's outside that scope — "
                "try sending a Math question from topics like Algebra, Geometry, Trigonometry, Statistics, etc."
            )
            return WAITING_FOR_QUESTION

        correct_answer = data.get("correct_answer", "")
        if not looks_like_valid_answer(correct_answer):
            persist_cooldown_only()
            await update.message.reply_text(
                "It seems you've included symbols or text that are difficult to interpret as a math question. "
                "Please send a clear photo or type your SAT math question clearly."
            )
            return WAITING_FOR_QUESTION

        if student and limit_updates:
            try:
                db_update_student_limits(telegram_id, limit_updates)
            except Exception as e:
                logger.error(f"DB error updating student limits: {e}")

        if photo_bytes:
            try:
                original_phash, original_ocr_text = compute_image_fingerprint(bytes(photo_bytes))
            except Exception as e:
                logger.error(f"Error computing image fingerprint: {e}")
                original_phash, original_ocr_text = None, None
        else:
            original_phash, original_ocr_text = None, None

        question_text = data.get("transcribed_question_text") if image_b64 else update.message.text
        guidance = data.get("guidance", "")
        full_solution = data.get("full_solution", "")
        topic = data.get("topic")
        subtopic = data.get("subtopic")
        difficulty = data.get("difficulty")

        # Contribute this validated question to question_bank so future students can get
        # it as a "similar question" — pre-cached with the explanation already generated
        # above, so it never needs its own AI call. Best-effort: never blocks tutoring.
        banked_id = None
        try:
            duplicate = find_duplicate_bank_question(topic, subtopic, question_text, original_phash, original_ocr_text)
            if duplicate:
                banked_id = duplicate["id"]
                logger.info(f"Skipped banking duplicate question — matches existing question_bank id={banked_id}")
            else:
                bank_image_url = upload_student_photo(bytes(photo_bytes)) if photo_bytes else None
                banked_row = db_create_student_question(
                    topic, subtopic, question_text, correct_answer,
                    full_solution, bank_image_url, original_phash, original_ocr_text,
                    difficulty,
                )
                banked_id = banked_row["id"]
        except Exception as e:
            logger.error(f"DB error banking student question: {e}")

        context.user_data["question"] = question_text
        context.user_data["correct_answer"] = correct_answer
        context.user_data["solution"] = full_solution
        context.user_data["topic"] = topic
        context.user_data["subtopic"] = subtopic
        context.user_data["difficulty"] = difficulty
        context.user_data["original_image_phash"] = original_phash
        context.user_data["original_ocr_text"] = original_ocr_text
        # Never suggest a student's own just-submitted question back to them as "similar".
        context.user_data["sent_question_ids"] = [banked_id] if banked_id else []
        context.user_data["similar_count"] = 0
    except Exception as e:
        logger.error(f"AI error: {e}")
        await update.message.reply_text(
            "⚠️ Sorry, I had trouble analyzing that. Please try again.",
            reply_markup=main_menu_keyboard(),
        )
        return WAITING_FOR_MENU

    await update.message.reply_text(guidance)
    await update.message.reply_text("💬 What is your final answer?")
    return WAITING_FOR_ANSWER


async def receive_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    student_answer = update.message.text
    question     = context.user_data.get("question", "")
    correct_answer = context.user_data.get("correct_answer", "")
    solution     = context.user_data.get("solution", "")
    topic        = context.user_data.get("topic", "Unknown")
    subtopic     = context.user_data.get("subtopic")

    telegram_id = update.effective_user.id
    try:
        student = db_get_student(telegram_id)
    except Exception:
        student = None
    full_name  = student["full_name"]  if student else "Unknown"
    group_name = student["group_name"] if student else "Unknown"
    first_name = full_name.split()[0]

    await update.message.reply_text("⏳ Checking your answer...")

    try:
        is_correct = check_answer(question, correct_answer, student_answer)
    except Exception as e:
        logger.error(f"AI error during answer check: {e}")
        await update.message.reply_text("⚠️ Sorry, I had trouble checking that. Please try again.")
        return WAITING_FOR_ANSWER

    try:
        db_save_attempt(telegram_id, full_name, group_name, question, topic, is_correct, 1,
                         subtopic=subtopic, question_bank_id=None, is_ai_generated=False)
    except Exception as e:
        logger.error(f"DB error saving attempt: {e}")

    if is_correct:
        await update.message.reply_text(
            f"✅ Correct! Well done, {first_name}!\n\nThe answer is {correct_answer}. You applied the right method."
        )
    else:
        await update.message.reply_text(f"❌ Not quite.\n\n{solution}")

    await update.message.reply_text(
        "Would you like a similar question to further improve your skills? 📚",
        reply_markup=yes_no_keyboard(),
    )
    return WAITING_FOR_SIMILAR_OFFER


# ── Similar-question flow ─────────────────────────────────────────────────────

async def handle_similar_offer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip().lower()

    if choice == "no":
        await update.message.reply_text(
            "Great work today! Keep pushing — every question makes you better! 🎉",
            reply_markup=main_menu_keyboard(),
        )
        context.user_data.clear()
        return WAITING_FOR_MENU

    if choice != "yes":
        await update.message.reply_text("Please choose Yes or No.", reply_markup=yes_no_keyboard())
        return WAITING_FOR_SIMILAR_OFFER

    return await send_similar_question(update, context)


async def send_similar_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    topic    = context.user_data.get("topic")
    subtopic = context.user_data.get("subtopic")
    difficulty = context.user_data.get("difficulty")
    exclude_ids = context.user_data.get("sent_question_ids", [])
    original_phash = context.user_data.get("original_image_phash")
    original_ocr_text = context.user_data.get("original_ocr_text")

    row = find_similar_bank_question(topic, subtopic, difficulty, exclude_ids, original_phash, original_ocr_text)

    if not row:
        try:
            q_text, ans, _sol, gen_difficulty = generate_similar_question(topic, subtopic, difficulty)
            row = db_create_ai_generated_question(topic, subtopic, q_text, ans, gen_difficulty)
        except Exception as e:
            logger.error(f"AI error generating similar question: {e}")
            await update.message.reply_text(
                "⚠️ Sorry, I had trouble creating a question. Please try again.",
                reply_markup=main_menu_keyboard(),
            )
            context.user_data.clear()
            return WAITING_FOR_MENU

    context.user_data["similar_question_id"]     = row["id"]
    context.user_data["similar_topic"]           = row["topic"]
    context.user_data["similar_subtopic"]        = row["subtopic"]
    context.user_data["similar_correct_answer"]  = row["correct_answer"]
    context.user_data["similar_image_url"]       = row["image_url"]
    context.user_data["similar_question_text"]   = row["question_text"]
    context.user_data["similar_review_status"]   = row["review_status"]
    context.user_data["similar_clean_use_count"] = row["clean_use_count"]
    context.user_data["similar_is_ai_generated"] = (row["source_book"] == "AI-generated")
    context.user_data["similar_cached_explanation"] = row.get("cached_explanation")
    context.user_data["sent_question_ids"] = exclude_ids + [row["id"]]

    if row["image_url"]:
        await update.message.reply_photo(photo=row["image_url"])
    else:
        await update.message.reply_text(f"📝 PRACTICE QUESTION\n\n{row['question_text']}")

    await update.message.reply_text("What is your answer? 💬", reply_markup=ReplyKeyboardRemove())
    return WAITING_FOR_SIMILAR_ANSWER


async def receive_similar_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    student_answer = update.message.text
    topic          = context.user_data.get("similar_topic")
    subtopic       = context.user_data.get("similar_subtopic")
    correct_answer = context.user_data.get("similar_correct_answer", "")
    question_text  = context.user_data.get("similar_question_text")

    telegram_id = update.effective_user.id
    try:
        student = db_get_student(telegram_id)
    except Exception:
        student = None
    full_name  = student["full_name"]  if student else "Unknown"
    group_name = student["group_name"] if student else "Unknown"

    await update.message.reply_text("⏳ Checking your answer...")

    question_context = question_text or f"An SAT question on {topic} — {subtopic}."

    try:
        is_correct = check_answer(question_context, correct_answer, student_answer)
    except Exception as e:
        logger.error(f"AI error during similar-answer check: {e}")
        await update.message.reply_text("⚠️ Sorry, I had trouble checking that. Please try again.")
        return WAITING_FOR_SIMILAR_ANSWER

    question_bank_id = context.user_data.get("similar_question_id")
    is_ai_generated  = context.user_data.get("similar_is_ai_generated", False)
    question_record  = question_text or f"[Question bank #{question_bank_id}] {topic} — {subtopic}"

    try:
        db_save_attempt(telegram_id, full_name, group_name, question_record, topic, is_correct, 1,
                         subtopic=subtopic, question_bank_id=question_bank_id, is_ai_generated=is_ai_generated)
    except Exception as e:
        logger.error(f"DB error saving similar attempt: {e}")

    if is_correct:
        await update.message.reply_text("🎉 Excellent! That's correct!")
    else:
        await update.message.reply_text(f"❌ Not quite. The correct answer is {correct_answer}.")

    await update.message.reply_text(
        "Would you like an explanation for this question? 🔍",
        reply_markup=yes_no_keyboard(),
    )
    return WAITING_FOR_EXPLANATION_OFFER


async def handle_explanation_offer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip().lower()

    if choice == "yes":
        cached_explanation = context.user_data.get("similar_cached_explanation")
        if cached_explanation:
            await update.message.reply_text(cached_explanation)
        else:
            image_url = context.user_data.get("similar_image_url")
            correct_answer = context.user_data.get("similar_correct_answer", "")
            question_bank_id = context.user_data.get("similar_question_id")
            await update.message.reply_text("📝 Generating explanation...")
            try:
                if image_url:
                    explanation = get_bank_explanation(image_url, correct_answer)
                else:
                    explanation = get_text_explanation(
                        context.user_data.get("similar_question_text", ""), correct_answer
                    )
                try:
                    db_save_cached_explanation(question_bank_id, explanation)
                except Exception as e:
                    logger.error(f"DB error saving cached explanation: {e}")
                context.user_data["similar_cached_explanation"] = explanation
                await update.message.reply_text(explanation)
            except Exception as e:
                logger.error(f"AI error generating explanation: {e}")
                await update.message.reply_text("⚠️ Sorry, I couldn't generate an explanation right now.")
    elif choice != "no":
        await update.message.reply_text("Please choose Yes or No.", reply_markup=yes_no_keyboard())
        return WAITING_FOR_EXPLANATION_OFFER

    if context.user_data.get("similar_review_status") == "pending":
        await update.message.reply_text(
            "📝 This is a newly added question — did you notice anything off about it? "
            "(unclear wording, seems wrong, etc.)",
            reply_markup=quality_review_keyboard(),
        )
        return WAITING_FOR_QUALITY_REVIEW

    return await offer_more_or_end(update, context)


async def handle_quality_review(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip()
    question_bank_id = context.user_data.get("similar_question_id")

    if choice == QUALITY_ALL_GOOD:
        try:
            db_mark_question_clean(question_bank_id, context.user_data.get("similar_clean_use_count", 0))
        except Exception as e:
            logger.error(f"DB error marking question clean: {e}")
        return await offer_more_or_end(update, context)

    if choice == QUALITY_REPORT_ISSUE:
        await update.message.reply_text(
            "Please briefly describe what seemed off about the question.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return WAITING_FOR_FLAG_REASON

    await update.message.reply_text("Please choose one of the options below.", reply_markup=quality_review_keyboard())
    return WAITING_FOR_QUALITY_REVIEW


async def receive_flag_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    notes = update.message.text.strip()
    question_bank_id = context.user_data.get("similar_question_id")

    try:
        db_flag_question(question_bank_id, notes)
    except Exception as e:
        logger.error(f"DB error flagging question: {e}")

    await update.message.reply_text("Thanks for the feedback! We'll review this question. 🙏")
    return await offer_more_or_end(update, context)


async def offer_more_or_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["similar_count"] = context.user_data.get("similar_count", 0) + 1
    count = context.user_data["similar_count"]

    if count >= 3:
        await update.message.reply_text(
            "Amazing work today! You tackled 4 questions total — that's real progress! 🏆",
            reply_markup=main_menu_keyboard(),
        )
        context.user_data.clear()
        return WAITING_FOR_MENU

    await update.message.reply_text(
        "Want to try one more similar question? 💪",
        reply_markup=yes_no_keyboard(),
    )
    return WAITING_FOR_MORE_OFFER


async def handle_more_offer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip().lower()

    if choice == "no":
        await update.message.reply_text(
            "Great session! You're improving with every question! 🔥",
            reply_markup=main_menu_keyboard(),
        )
        context.user_data.clear()
        return WAITING_FOR_MENU

    if choice != "yes":
        await update.message.reply_text("Please choose Yes or No.", reply_markup=yes_no_keyboard())
        return WAITING_FOR_MORE_OFFER

    return await send_similar_question(update, context)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Cancelled. Send /start to begin again.")
    return ConversationHandler.END


# ── /progress command (role-aware) ────────────────────────────────────────────

async def progress_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id

    try:
        role, role_row = get_caller_role(telegram_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    # ── Super Admin / Support — full visibility across all groups ──
    if role in ("super_admin", "support"):
        if context.args:
            name = " ".join(context.args)
            try:
                results = db_student_progress(name)
            except Exception:
                await update.message.reply_text(DB_ERROR_MSG)
                return
            if not results:
                await update.message.reply_text(f"No student found matching '{name}'.")
                return
            await update.message.reply_text(format_student_detail(results[0]))
        else:
            try:
                results = db_all_progress()
            except Exception:
                await update.message.reply_text(DB_ERROR_MSG)
                return
            await update.message.reply_text(format_student_overview(results))
        return

    # ── Teacher ──
    if role == "teacher":
        teacher = role_row
        group = teacher.get("group_name")
        if not group:
            await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
            return
        if context.args:
            name = " ".join(context.args)
            try:
                results = db_student_progress_in_group(name, group)
            except Exception:
                await update.message.reply_text(DB_ERROR_MSG)
                return
            if not results:
                await update.message.reply_text(f"No student named '{name}' found in {group}.")
                return
            await update.message.reply_text(format_student_detail(results[0]))
        else:
            try:
                results = db_progress_by_group(group)
            except Exception:
                await update.message.reply_text(DB_ERROR_MSG)
                return
            await update.message.reply_text(format_student_overview(results))
        return

    # ── Student / Unknown ──
    await update.message.reply_text("⛔ This command is not available.")


# ── /students command (role-aware) ───────────────────────────────────────────

async def students_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id

    try:
        role, role_row = get_caller_role(telegram_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if role in ("super_admin", "support"):
        try:
            students = db_all_students()
        except Exception:
            await update.message.reply_text(DB_ERROR_MSG)
            return
        await update.message.reply_text(
            format_students_list(students, "📋 All Students")
        )
        return

    if role == "teacher":
        teacher = role_row
        group = teacher.get("group_name")
        if not group:
            await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
            return
        try:
            students = db_students_by_group(group)
        except Exception:
            await update.message.reply_text(DB_ERROR_MSG)
            return
        await update.message.reply_text(
            format_students_list(students, f"📋 {group} — Your Students")
        )
        return

    await update.message.reply_text("⛔ This command is not available.")


# ── /allusers command (Super Admin / Support only) ────────────────────────────

async def allusers_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    try:
        users = db_all_users_with_status()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not users:
        await update.message.reply_text("No users found.")
        return

    lines = ["📋 All Users\n" + "─" * 30]
    for u in users:
        group = u.get("group_name") or "—"
        status = u.get("registration_status", "unregistered")
        lines.append(f"👤 {u['full_name']} ({group}) — {status}")

    await update.message.reply_text("\n".join(lines))


# ── /pending command (Super Admin / Support / relevant Teacher) ──────────────

def format_pending_list(requests: list, header: str) -> str:
    if not requests:
        return "No pending requests."
    lines = [header + "\n" + "─" * 30]
    for r in requests:
        lines.append(
            f"👤 {r['full_name']} — wants {r['pending_group']}\n"
            f"  Code entered: {r.get('join_code_attempt') or '(none)'}  |  ID: {r['telegram_id']}"
        )
    return "\n".join(lines)


async def pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if role in ("super_admin", "support"):
        try:
            requests = db_pending_requests()
        except Exception:
            await update.message.reply_text(DB_ERROR_MSG)
            return
        await update.message.reply_text(format_pending_list(requests, "🕓 Pending Join Requests"))
        return

    if role == "teacher":
        group = role_row.get("group_name")
        if not group:
            await update.message.reply_text("⚠️ Your group has been removed. Contact the admin.")
            return
        try:
            requests = db_pending_requests_by_group(group)
        except Exception:
            await update.message.reply_text(DB_ERROR_MSG)
            return
        await update.message.reply_text(format_pending_list(requests, f"🕓 Pending Requests — {group}"))
        return

    await update.message.reply_text("⛔ This command is not available.")


# ── /myrole command ───────────────────────────────────────────────────────────

async def myrole_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id

    try:
        role, role_row = get_caller_role(telegram_id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if role == "super_admin":
        await update.message.reply_text("👑 Super Admin")
        return

    if role == "support":
        await update.message.reply_text("🛡️ You are Support.")
        return

    if role == "teacher":
        group = role_row.get("group_name") or "No group assigned"
        await update.message.reply_text(f"👨‍🏫 Teacher — {group}")
        return

    await update.message.reply_text("⛔ This command is not available.")


# ── Super Admin / Support — teacher management ────────────────────────────────

async def cmd_addteacher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /addteacher [Telegram ID]")
        return

    try:
        new_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("⚠️ Invalid ID. Please provide a numeric Telegram ID.")
        return

    if new_id == SUPER_ADMIN_ID:
        await update.message.reply_text("⚠️ That ID is already the Super Admin.")
        return

    try:
        if db_get_teacher(new_id):
            await update.message.reply_text(f"⚠️ {new_id} is already a teacher.")
            return
        db_add_teacher(new_id, SUPER_ADMIN_ID)
        await update.message.reply_text(
            f"✅ Done. Ask them to message the bot to complete setup."
        )
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_removeteacher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /removeteacher [Telegram ID]")
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("⚠️ Invalid ID. Please provide a numeric Telegram ID.")
        return

    if target_id == SUPER_ADMIN_ID:
        await update.message.reply_text("❌ Cannot remove the Super Admin.")
        return

    try:
        if not db_get_teacher(target_id):
            await update.message.reply_text(f"⚠️ No teacher found with ID {target_id}.")
            return
        db_remove_teacher(target_id)
        await update.message.reply_text("✅ Teacher removed.")
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_teachers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    try:
        teachers = db_all_teachers()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not teachers:
        await update.message.reply_text("No teachers added yet.")
        return

    lines = ["👨‍🏫 All Teachers\n" + "─" * 30]
    for t in teachers:
        name  = t.get("full_name") or "(pending setup)"
        group = t.get("group_name") or "—"
        tid   = t["telegram_id"]
        lines.append(f"• {name} — {group}\n  ID: {tid}")

    await update.message.reply_text("\n".join(lines))


# ── Super Admin group management ──────────────────────────────────────────────

async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    try:
        groups = db_get_groups()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not groups:
        await update.message.reply_text("📋 No groups found.")
        return

    lines = ["📋 Current Groups\n"]
    for i, g in enumerate(groups, 1):
        lines.append(f"  {i}. {g}")
    await update.message.reply_text("\n".join(lines))


async def cmd_addgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /addgroup [Group Name]")
        return

    group_name = " ".join(context.args).strip()

    try:
        if db_group_exists(group_name):
            await update.message.reply_text(f"⚠️ Group '{group_name}' already exists.")
            return
        db_add_group(group_name)
        await update.message.reply_text(
            f"✅ Group '{group_name}' added. It will now appear in all registration dropdowns automatically."
        )
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_removegroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /removegroup [Group Name]")
        return

    group_name = " ".join(context.args).strip()

    try:
        if not db_group_exists(group_name):
            await update.message.reply_text(f"⚠️ Group '{group_name}' not found.")
            return
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    await update.message.reply_text(
        f"⚠️ Are you sure?\n\n"
        f"Removing '{group_name}' will remove it from all registration dropdowns.\n"
        f"Students already in this group keep their data.\n\n"
        f"To confirm, send:\n/confirmremovegroup {group_name}"
    )


async def cmd_confirmremovegroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /confirmremovegroup [Group Name]")
        return

    group_name = " ".join(context.args).strip()

    try:
        db_remove_group(group_name)
        await update.message.reply_text(f"✅ Group '{group_name}' has been removed.")
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_setcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("❌ You don't have permission to use this command.")
        return

    if len(context.args) < 2:
        await update.message.reply_text("Usage: /setcode [group] [code]")
        return

    group_name = " ".join(context.args[:-1]).strip()
    code = context.args[-1]

    try:
        if not db_group_exists(group_name):
            await update.message.reply_text(f"⚠️ Group '{group_name}' not found.")
            return
        db_set_join_code(group_name, code)
        await update.message.reply_text(f"✅ Join code updated for {group_name}.")
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_showcodes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    try:
        groups = db_get_groups_with_codes()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not groups:
        await update.message.reply_text("📋 No groups found.")
        return

    lines = ["🔑 Group Join Codes\n" + "─" * 30]
    for g in groups:
        code = g.get("join_code") or "(not set)"
        lines.append(f"• {g['group_name']}: {code}")

    await update.message.reply_text("\n".join(lines))


# ── Super Admin — Support management ──────────────────────────────────────────

async def cmd_addsupport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role == "support":
        await update.message.reply_text(SUPPORT_ONLY_MSG)
        return
    if role != "super_admin":
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /addsupport [Telegram ID]")
        return

    try:
        new_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("⚠️ Invalid ID. Please provide a numeric Telegram ID.")
        return

    if new_id == SUPER_ADMIN_ID:
        await update.message.reply_text("⚠️ That ID is already the Super Admin.")
        return

    try:
        if db_get_support(new_id):
            await update.message.reply_text(f"⚠️ {new_id} is already Support.")
            return
        db_add_support(new_id, SUPER_ADMIN_ID)
        await update.message.reply_text("✅ Support slot created. Ask them to message the bot to complete setup.")
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_removesupport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role == "support":
        await update.message.reply_text(SUPPORT_ONLY_MSG)
        return
    if role != "super_admin":
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /removesupport [Telegram ID]")
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("⚠️ Invalid ID. Please provide a numeric Telegram ID.")
        return

    if target_id == SUPER_ADMIN_ID:
        await update.message.reply_text(CANNOT_MODIFY_SUPER_ADMIN_MSG)
        return

    try:
        if not db_get_support(target_id):
            await update.message.reply_text(f"⚠️ No Support member found with ID {target_id}.")
            return
        db_remove_support(target_id)
        await update.message.reply_text("✅ Support removed.")
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)


async def cmd_supportlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        role, _ = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    try:
        support_members = db_all_support()
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not support_members:
        await update.message.reply_text("No Support members added yet.")
        return

    lines = ["🛡️ All Support Members\n" + "─" * 30]
    for s in support_members:
        name = s.get("full_name") or "(pending setup)"
        sid  = s["telegram_id"]
        added_by = s.get("added_by")
        added_at = s.get("added_at", "")
        lines.append(f"• {name}\n  ID: {sid}  |  Added by: {added_by}  |  {added_at}")

    await update.message.reply_text("\n".join(lines))


# ── Student moderation (Support / Teacher / Super Admin) ─────────────────────
# Shared safe-targeting pattern for /block, /unblock, /unenroll: search by name
# (scoped to the teacher's own group when applicable), then always confirm via
# a tappable button — even for a single match — before the action applies.

async def start_student_action(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return
    if role not in ("super_admin", "support", "teacher"):
        await update.message.reply_text("⛔ This command is not available.")
        return

    if not context.args:
        await update.message.reply_text(f"Usage: /{action} [student name]")
        return

    name = " ".join(context.args)
    group_filter = role_row.get("group_name") if role == "teacher" else None

    try:
        matches = db_find_students_by_name(name, group_filter)
    except Exception:
        await update.message.reply_text(DB_ERROR_MSG)
        return

    if not matches:
        await update.message.reply_text(f"⚠️ No student found matching '{name}'.")
        return

    buttons = [
        [InlineKeyboardButton(
            f"{s['full_name']} — {s.get('group_name') or 'no group'}",
            callback_data=f"studentaction:{action}:{s['telegram_id']}",
        )]
        for s in matches
    ]
    buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="studentaction:cancel:0")])

    await update.message.reply_text(
        f"Select the student to {action}:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_block(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_student_action(update, context, "block")


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_student_action(update, context, "unblock")


async def cmd_unenroll(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_student_action(update, context, "unenroll")


async def handle_student_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    try:
        _, action, target_id_str = query.data.split(":")
        target_id = int(target_id_str)
    except Exception:
        return

    if action == "cancel":
        await query.edit_message_text("Cancelled.", reply_markup=None)
        return

    try:
        role, role_row = get_caller_role(update.effective_user.id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return
    if role not in ("super_admin", "support", "teacher"):
        await query.edit_message_text("⛔ This action is not available.", reply_markup=None)
        return

    try:
        student = db_get_student(target_id)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)
        return

    if not student:
        await query.edit_message_text("⚠️ This student no longer exists.", reply_markup=None)
        return

    if role == "teacher" and student.get("group_name") != role_row.get("group_name"):
        await query.edit_message_text("❌ You can only manage students in your own group.", reply_markup=None)
        return

    full_name = student["full_name"]
    group_name = student.get("group_name") or "no group"

    try:
        if action == "block":
            db_block_student(target_id)
            await query.edit_message_text(f"🚫 {full_name} has been blocked.", reply_markup=None)

        elif action == "unblock":
            db_unblock_student(target_id)
            await query.edit_message_text(f"✅ {full_name} has been unblocked.", reply_markup=None)

        elif action == "unenroll":
            db_unenroll_student(target_id)
            await query.edit_message_text(
                f"✅ {full_name} has been unenrolled from {group_name}. They can /join again anytime.",
                reply_markup=None,
            )
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=(
                        f"You've been unenrolled from {group_name} by your teacher. "
                        "You can still use the bot for tutoring, and can /join a class again anytime."
                    ),
                )
            except Exception as e:
                logger.error(f"Error notifying student of unenrollment: {e}")
        else:
            await query.edit_message_text("⚠️ Unknown action.", reply_markup=None)
    except Exception:
        await query.edit_message_text(DB_ERROR_MSG, reply_markup=None)


# ── Weekly report — automatic job, sends the Super Admin one summary per group ─

WEEKLY_REPORT_DAY      = 1   # JobQueue.run_daily convention: 0=Sunday ... 6=Saturday
WEEKLY_REPORT_HOUR     = 9
WEEKLY_REPORT_MINUTE   = 0
TELEGRAM_MESSAGE_LIMIT = 4096

# Reuses the same 4 labels the participation-rating buttons already write to
# lesson_attendance, so the scale/order is defined in exactly one place.
_PARTICIPATION_SCALE          = {label: i + 1 for i, (_, label) in enumerate(PARTICIPATION_OPTIONS)}
_PARTICIPATION_LABEL_BY_SCORE = {i + 1: label for i, (_, label) in enumerate(PARTICIPATION_OPTIONS)}


def db_get_recent_lessons(group_name: str, since_iso: str) -> list[dict]:
    return (
        supabase.table("lessons")
        .select("id, lesson_date")
        .eq("group_name", group_name)
        .gte("created_at", since_iso)
        .order("created_at")
        .execute()
        .data
    )


def db_get_attendance_for_lessons(lesson_ids: list[int]) -> list[dict]:
    if not lesson_ids:
        return []
    return (
        supabase.table("lesson_attendance")
        .select("lesson_id, student_id, status, participation_rating, additional_notes")
        .in_("lesson_id", lesson_ids)
        .execute()
        .data
    )


def db_get_homework_item_ids_for_lessons(lesson_ids: list[int]) -> list[int]:
    if not lesson_ids:
        return []
    result = supabase.table("homework_items").select("id").in_("lesson_id", lesson_ids).execute()
    return [row["id"] for row in result.data]


def db_get_homework_submission_counts(item_ids: list[int]) -> dict[int, int]:
    """Maps student_id -> how many of this week's homework items they submitted."""
    if not item_ids:
        return {}
    result = (
        supabase.table("homework_submissions")
        .select("student_id")
        .in_("homework_item_id", item_ids)
        .eq("status", "submitted")
        .execute()
    )
    counts: dict[int, int] = {}
    for row in result.data:
        counts[row["student_id"]] = counts.get(row["student_id"], 0) + 1
    return counts


def db_get_recent_attempts(telegram_id: int, since_iso: str) -> list[dict]:
    return (
        supabase.table("question_attempts")
        .select("topic, is_correct")
        .eq("telegram_id", telegram_id)
        .gte("created_at", since_iso)
        .execute()
        .data
    )


def average_participation_rating(ratings: list[str]) -> str | None:
    """Maps this week's participation_rating values to a 1-4 scale, averages them, and
    maps the rounded result back to the nearest label. None if nothing was recorded."""
    scored = [_PARTICIPATION_SCALE[r] for r in ratings if r in _PARTICIPATION_SCALE]
    if not scored:
        return None
    nearest = max(1, min(4, round(sum(scored) / len(scored))))
    return _PARTICIPATION_LABEL_BY_SCORE[nearest]


def build_fixed_student_summary(data: dict) -> str:
    """Plain data-only summary for a student with no notes this week — no AI call needed."""
    topics_str = " and ".join(data["top_topics"]) if data["top_topics"] else "no particular topic"
    accuracy_str = f"{data['accuracy']}%" if data["accuracy"] is not None else "N/A"
    rating_str = data["rating_label"] or "no rating recorded"

    return (
        f"{data['full_name']} attended {data['attended']}/{data['total_lessons']} classes and submitted "
        f"{data['homework_submitted']}/{data['homework_total']} homework assignments this week. "
        f"They asked {data['total_questions']} practice questions through the bot with {accuracy_str} "
        f"accuracy, focusing on {topics_str}. Class participation this week averaged {rating_str}."
    )


async def generate_ai_student_summary(data: dict) -> str:
    """One AI call for a student who has notes this week — blends the data with the
    teacher's raw notes into a single warm-but-honest paragraph."""
    topics_str = ", ".join(data["top_topics"]) if data["top_topics"] else "no particular topic"
    accuracy_str = f"{data['accuracy']}%" if data["accuracy"] is not None else "N/A"
    rating_str = data["rating_label"] or "no rating recorded"
    notes_block = "\n".join(f"- ({n['lesson_date']}): {n['text']}" for n in data["notes"])

    messages = [
        {"role": "system", "content": (
            "You are an experienced, caring SAT math tutor writing a weekly progress note about a "
            "student. A teacher will review it and may forward it to the student's parents. Write ONE "
            "natural paragraph (3-5 sentences) that blends the data below with the teacher's own notes "
            "into a single cohesive summary. Be warm but honest — acknowledge any struggles plainly and "
            "constructively, never sugarcoat, but keep an encouraging teacher voice, not a cold data dump. "
            "Weave the numbers into prose rather than listing them, and don't start with the student's "
            "name (it's already shown as a header above this paragraph)."
        )},
        {"role": "user", "content": (
            f"Student: {data['full_name']}\n"
            f"Attendance: {data['attended']}/{data['total_lessons']} classes this week\n"
            f"Homework: {data['homework_submitted']}/{data['homework_total']} items submitted this week\n"
            f"Bot practice: {data['total_questions']} questions asked, {accuracy_str} accuracy, "
            f"mostly on {topics_str}\n"
            f"Participation this week: {rating_str}\n\n"
            f"Teacher's notes from this week's lessons:\n{notes_block}\n\n"
            "Write the summary paragraph now."
        )},
    ]
    return chat(messages).strip()


async def send_chunked_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, header: str, sections: list[str]) -> None:
    """Sends header + sections as one or more messages, never splitting a single section
    across messages, staying under Telegram's per-message character limit."""
    chunk = header
    for section in sections:
        candidate = f"{chunk}\n\n{section}"
        if len(candidate) > TELEGRAM_MESSAGE_LIMIT and chunk:
            await context.bot.send_message(chat_id=chat_id, text=chunk)
            chunk = section
        else:
            chunk = candidate
    if chunk:
        await context.bot.send_message(chat_id=chat_id, text=chunk)


async def send_weekly_group_report(
    context: ContextTypes.DEFAULT_TYPE, group_name: str, since_iso: str, since_dt: datetime, now_dt: datetime,
) -> None:
    try:
        students = db_get_approved_students(group_name)
    except Exception as e:
        logger.error(f"Weekly report: DB error fetching students for {group_name}: {e}")
        return
    if not students:
        return

    try:
        lessons = db_get_recent_lessons(group_name, since_iso)
    except Exception as e:
        logger.error(f"Weekly report: DB error fetching lessons for {group_name}: {e}")
        return
    if not lessons:
        return  # no lessons held this week — skip this group entirely, not an empty report

    lesson_ids = [l["id"] for l in lessons]
    lesson_date_by_id = {l["id"]: l["lesson_date"] for l in lessons}

    try:
        attendance_rows = db_get_attendance_for_lessons(lesson_ids)
        item_ids = db_get_homework_item_ids_for_lessons(lesson_ids)
        submitted_counts = db_get_homework_submission_counts(item_ids)
    except Exception as e:
        logger.error(f"Weekly report: DB error fetching attendance/homework for {group_name}: {e}")
        return

    homework_total = len(item_ids)
    attendance_by_student: dict[int, list[dict]] = {}
    for row in attendance_rows:
        attendance_by_student.setdefault(row["student_id"], []).append(row)

    sections = []
    for student in students:
        student_id = student["telegram_id"]
        full_name = student["full_name"]
        student_attendance = attendance_by_student.get(student_id, [])

        attended = sum(1 for r in student_attendance if r["status"] == "present")
        total_lessons = len(student_attendance)
        homework_submitted = submitted_counts.get(student_id, 0)

        try:
            attempts = db_get_recent_attempts(student_id, since_iso)
        except Exception as e:
            logger.error(f"Weekly report: DB error fetching attempts for {student_id}: {e}")
            attempts = []

        total_questions = len(attempts)
        correct = sum(1 for a in attempts if a["is_correct"])
        accuracy = round(correct / total_questions * 100) if total_questions else None
        top_topics = [t for t, _ in Counter(a["topic"] for a in attempts if a.get("topic")).most_common(2)]

        ratings = [r["participation_rating"] for r in student_attendance if r.get("participation_rating")]
        rating_label = average_participation_rating(ratings)

        notes = [
            {"lesson_date": lesson_date_by_id.get(r["lesson_id"], "an earlier lesson"), "text": r["additional_notes"]}
            for r in student_attendance if r.get("additional_notes")
        ]

        data = {
            "full_name": full_name,
            "attended": attended,
            "total_lessons": total_lessons,
            "homework_submitted": homework_submitted,
            "homework_total": homework_total,
            "total_questions": total_questions,
            "accuracy": accuracy,
            "top_topics": top_topics,
            "rating_label": rating_label,
            "notes": notes,
        }

        try:
            body = await generate_ai_student_summary(data) if notes else build_fixed_student_summary(data)
        except Exception as e:
            logger.error(f"Weekly report: AI error building summary for {full_name}: {e}")
            body = build_fixed_student_summary(data)

        sections.append(f"👤 {full_name}\n{'─' * 20}\n{body}")

    if not sections:
        return

    date_range = f"{since_dt.strftime('%b %d')}–{now_dt.strftime('%b %d')}"
    header = f"📊 Weekly Report — {group_name} ({date_range})"

    try:
        await send_chunked_message(context, SUPER_ADMIN_ID, header, sections)
    except Exception as e:
        logger.error(f"Weekly report: failed to send report for {group_name}: {e}")


async def run_weekly_reports(context: ContextTypes.DEFAULT_TYPE) -> None:
    """JobQueue callback — fires every Sunday at WEEKLY_REPORT_HOUR:WEEKLY_REPORT_MINUTE
    Tashkent time. One combined message per group with at least one lesson this week."""
    now_dt = datetime.now(TASHKENT_TZ)
    since_dt = now_dt - timedelta(days=7)
    since_iso = since_dt.astimezone(timezone.utc).isoformat()

    try:
        groups = db_get_groups()
    except Exception as e:
        logger.error(f"Weekly report: DB error fetching groups: {e}")
        return

    for group_name in groups:
        await send_weekly_group_report(context, group_name, since_iso, since_dt, now_dt)


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    # Global block gate — group=-1 runs before every other handler, for every update type
    app.add_handler(TypeHandler(Update, global_block_check), group=-1)

    # All command handlers registered BEFORE the conversation handler
    app.add_handler(CommandHandler("progress",            progress_command))
    app.add_handler(CommandHandler("students",            students_command))
    app.add_handler(CommandHandler("myrole",              myrole_command))
    app.add_handler(CommandHandler("addteacher",          cmd_addteacher))
    app.add_handler(CommandHandler("removeteacher",       cmd_removeteacher))
    app.add_handler(CommandHandler("teachers",            cmd_teachers))
    app.add_handler(CommandHandler("groups",              cmd_groups))
    app.add_handler(CommandHandler("addgroup",            cmd_addgroup))
    app.add_handler(CommandHandler("removegroup",         cmd_removegroup))
    app.add_handler(CommandHandler("confirmremovegroup",  cmd_confirmremovegroup))
    app.add_handler(CommandHandler("addsupport",          cmd_addsupport))
    app.add_handler(CommandHandler("removesupport",       cmd_removesupport))
    app.add_handler(CommandHandler("supportlist",         cmd_supportlist))
    app.add_handler(CommandHandler("block",               cmd_block))
    app.add_handler(CommandHandler("unblock",             cmd_unblock))
    app.add_handler(CommandHandler("unenroll",            cmd_unenroll))
    app.add_handler(CommandHandler("setcode",             cmd_setcode))
    app.add_handler(CommandHandler("showcodes",           cmd_showcodes))
    app.add_handler(CommandHandler("allusers",            allusers_command))
    app.add_handler(CommandHandler("pending",             pending_command))
    app.add_handler(CommandHandler("homeworkreport",      cmd_homeworkreport))
    app.add_handler(CommandHandler("attendance",          cmd_attendance))
    app.add_handler(CallbackQueryHandler(handle_join_review_callback, pattern=r"^joinreview:"))
    app.add_handler(CallbackQueryHandler(handle_student_action_callback, pattern=r"^studentaction:"))
    app.add_handler(CallbackQueryHandler(handle_homework_remind_callback, pattern=r"^hwremind:"))
    app.add_handler(CallbackQueryHandler(handle_attendance_report_callback, pattern=r"^attendreport:"))

    conv_handler = ConversationHandler(
        entry_points=[
            CommandHandler("start", handle_entry),
            CommandHandler("join", cmd_join),
            CommandHandler("addlesson", cmd_addlesson),
            CommandHandler("homework", cmd_homework),
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_entry),
            MessageHandler(filters.PHOTO, handle_entry),
        ],
        states={
            REGISTERING_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_name),
            ],
            JOIN_SELECT_GROUP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_join_group),
            ],
            JOIN_ENTER_CODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_join_code),
            ],
            ADDLESSON_DATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_lesson_date),
            ],
            ADDLESSON_ITEMS: [
                CommandHandler("done", cmd_done_addlesson),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_lesson_item),
            ],
            HOMEWORK_SELECT_LESSON: [
                CallbackQueryHandler(receive_homework_lesson_choice, pattern=r"^hwlesson:"),
            ],
            HOMEWORK_AWAITING_SUBMISSION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_homework_submission),
                MessageHandler(filters.PHOTO, receive_homework_submission),
            ],
            ATTENDANCE_SELECT_PRESENT: [
                CallbackQueryHandler(handle_attendance_toggle, pattern=r"^attendtoggle:"),
                CallbackQueryHandler(handle_attendance_done, pattern=r"^attenddone:"),
            ],
            PARTICIPATION_RATING_SELECT: [
                CallbackQueryHandler(handle_participation_rating, pattern=r"^partrate:"),
            ],
            PARTICIPATION_NOTE_REPLY: [
                CallbackQueryHandler(handle_participation_skip, pattern=r"^partskip:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_participation_note),
            ],
            ABSENCE_REASON_REPLY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_absence_reason),
                MessageHandler(filters.PHOTO, receive_absence_reason),
            ],
            TEACHER_REGISTERING_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_receive_name),
            ],
            TEACHER_REGISTERING_GROUP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_receive_group),
            ],
            SUPPORT_REGISTERING_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, support_receive_name),
            ],
            WAITING_FOR_MENU: [
                MessageHandler(filters.Regex("^Solve a Problem$"), handle_menu),
                MessageHandler(filters.Regex("^📚 Homework$"), cmd_homework),
            ],
            WAITING_FOR_QUESTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_question),
                MessageHandler(filters.PHOTO, receive_question),
            ],
            WAITING_FOR_ANSWER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_answer),
            ],
            WAITING_FOR_SIMILAR_OFFER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_similar_offer),
            ],
            WAITING_FOR_SIMILAR_ANSWER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_similar_answer),
            ],
            WAITING_FOR_EXPLANATION_OFFER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_explanation_offer),
            ],
            WAITING_FOR_MORE_OFFER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_more_offer),
            ],
            WAITING_FOR_QUALITY_REVIEW: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_quality_review),
            ],
            WAITING_FOR_FLAG_REASON: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_flag_reason),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("join", cmd_join),
            CommandHandler("addlesson", cmd_addlesson),
            CommandHandler("homework", cmd_homework),
        ],
    )

    global CONV_HANDLER
    CONV_HANDLER = conv_handler
    app.add_handler(conv_handler)

    if app.job_queue is not None:
        app.job_queue.run_daily(
            run_weekly_reports,
            time=time(hour=WEEKLY_REPORT_HOUR, minute=WEEKLY_REPORT_MINUTE, tzinfo=TASHKENT_TZ),
            days=(WEEKLY_REPORT_DAY,),
            name="weekly_report",
        )
    else:
        logger.warning(
            "JobQueue unavailable — install with pip install \"python-telegram-bot[job-queue]\" "
            "to enable the automatic weekly report."
        )

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
