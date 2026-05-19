"""Chat service: maintains conversation context and persists history."""

from __future__ import annotations

import asyncio
from collections import Counter
import logging
import secrets
import sys
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.chat import ChatHistory
from app.models.emotion import EmotionLog
from app.schemas.chat import ChatRequest, ChatResponse
from app.utils import find_project_root

# Add the AI core (project root) to sys.path once.
_root = find_project_root()
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

logger = logging.getLogger(__name__)
settings = get_settings()

# Per-process pipeline registry (same isolation strategy as the original
# api_service.py, but now keyed by database user_id instead of arbitrary str).
_pipelines: dict[int, object] = {}
_low_memory_pipeline_log_emitted = False
_gemini_model: object | None = None
_gemini_init_attempted = False

_RECENT_EMOTION_LIMIT = 20
_RECENT_CHAT_HISTORY_LIMIT = 8
_GEMINI_TIMEOUT_SECONDS = 10.0
_GEMINI_MODEL_NAME = "gemini-1.5-flash"

# Minimum personalization score for a response to be classified as "personalized".
# A score of 0.4 requires at least a loaded profile (+0.30) plus some emotional
# history (+0.30) or a partial trigger match, ensuring generic fallbacks are
# clearly separated from profile-driven responses.
_PERSONALIZATION_THRESHOLD = 0.4


def _get_pipeline(user_id: int):
    """Lazily initialise a WellnessAgentPipeline for the given user.

    Returns ``None`` (and logs a warning) if the pipeline cannot be
    constructed due to insufficient memory or a missing dependency so
    that callers can use the inline fallback response instead.
    """
    global _low_memory_pipeline_log_emitted
    if settings.LOW_MEMORY_MODE:
        if not _low_memory_pipeline_log_emitted:
            logger.info("LOW_MEMORY_MODE enabled — transformer models disabled")
            _low_memory_pipeline_log_emitted = True
        return None

    if user_id not in _pipelines:
        try:
            from agent_pipeline import WellnessAgentPipeline  # noqa: PLC0415
            _pipelines[user_id] = WellnessAgentPipeline()
        except (ImportError, MemoryError, OSError, RuntimeError):
            logger.warning(
                "WellnessAgentPipeline init failed for user_id=%d "
                "(possible OOM or missing dependency); using inline fallback.",
                user_id,
                exc_info=True,
            )
            return None
    return _pipelines[user_id]


def _lightweight_chat_fallback(message: str) -> dict:
    text = (message or "").lower()
    if any(w in text for w in ("crisis", "suicid", "harm", "end my life")):
        return {
            "response": (
                "I’m really glad you shared this. You deserve immediate support — "
                "please contact 988 right now (call/text) or your local emergency services."
            ),
            "emotion": {"primary_emotion": "crisis", "confidence_score": 0.9},
            "patterns": {},
        }
    if any(w in text for w in ("sad", "depress", "hopeless", "anxious", "overwhelmed", "stress")):
        supportive_prompts = [
            "It sounds like a lot is pressing on you right now. Would it help to name the biggest stressor first?",
            "That sounds really heavy. Is this feeling mostly from workload, pressure from others, or mental exhaustion?",
            "I hear how intense this feels. Would you like to unpack what happened today step by step?",
        ]
        idx = len(text) % len(supportive_prompts)
        return {
            "response": supportive_prompts[idx],
            "emotion": {"primary_emotion": "sadness", "confidence_score": 0.7},
            "patterns": {},
        }
    return {
        "response": (
            "Thank you for sharing that. I’m here with you — what part of this feels most important to talk through right now?"
        ),
        "emotion": {"primary_emotion": "neutral", "confidence_score": 0.5},
        "patterns": {},
    }


def _get_gemini_model() -> object | None:
    """Lazily initialize Gemini model; return None when unavailable."""
    global _gemini_model, _gemini_init_attempted

    if _gemini_model is not None:
        return _gemini_model
    if _gemini_init_attempted:
        return None

    _gemini_init_attempted = True
    if not settings.GEMINI_API_KEY:
        logger.warning("GEMINI_API_KEY not set; Gemini chat disabled.")
        return None

    try:
        import google.generativeai as genai  # noqa: PLC0415

        genai.configure(api_key=settings.GEMINI_API_KEY)
        _gemini_model = genai.GenerativeModel(_GEMINI_MODEL_NAME)
        return _gemini_model
    except Exception:
        logger.exception("Gemini init failed; using fallback chat responses.")
        return None


async def _load_recent_chat_history(
    db: AsyncSession,
    user_id: int,
    session_id: str,
    limit: int = _RECENT_CHAT_HISTORY_LIMIT,
) -> list[dict[str, str]]:
    """Load recent user/assistant turns for context (oldest -> newest)."""
    stmt = (
        select(ChatHistory.role, ChatHistory.content)
        .where(ChatHistory.user_id == user_id)
        .where(ChatHistory.session_id == session_id)
        .order_by(ChatHistory.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    rows = list(reversed(result.all()))
    return [{"role": row[0], "content": row[1]} for row in rows if row[1]]


def _dominant_emotion(recent_emotions: list[str], fallback: str = "neutral") -> str:
    if not recent_emotions:
        return fallback
    return Counter(recent_emotions).most_common(1)[0][0]


def _risk_level_from_context(
    dominant_emotion: str,
    recent_emotions: list[str],
) -> str:
    if dominant_emotion == "crisis":
        return "critical"

    negatives = {"sadness", "anger", "fear", "anxiety", "stress", "crisis"}
    consecutive_negative = 0
    for emotion in reversed(recent_emotions):
        if emotion in negatives:
            consecutive_negative += 1
        else:
            break

    if consecutive_negative >= 4:
        return "high"
    if consecutive_negative >= 2:
        return "moderate"
    return "low"


def _build_gemini_prompt(
    message: str,
    recent_history: list[dict[str, str]],
    dominant_emotion: str,
    risk_level: str,
    personalization_insights: dict[str, Any],
    language_preference: str | None,
) -> str:
    """Create a compact, contextual prompt for Gemini."""
    history_lines = [
        f"{turn['role'].capitalize()}: {turn['content'][:400]}"
        for turn in recent_history
    ]
    history_text = "\n".join(history_lines) if history_lines else "No prior turns."

    triggers = personalization_insights.get("used_triggers") or []
    trigger_text = ", ".join(triggers) if triggers else "none"

    return (
        "You are AI Wellness Buddy, a mental wellness support assistant.\n"
        "Style requirements:\n"
        "- empathetic, calm, supportive, conversational\n"
        "- avoid robotic phrasing and avoid repeating templates\n"
        "- reflect the user's context and ask one focused follow-up question when helpful\n"
        "- keep response concise (2-5 sentences)\n"
        "- do not diagnose or make clinical claims\n"
        "- if risk seems high/critical, encourage immediate trusted/hotline support gently\n\n"
        f"Language preference: {language_preference or 'english'}\n"
        f"Dominant emotion: {dominant_emotion}\n"
        f"Risk level: {risk_level}\n"
        f"Personalization score: {personalization_insights.get('personalization_score', 0.0)}\n"
        f"Matched triggers: {trigger_text}\n"
        f"Recent emotion history: {personalization_insights.get('recent_emotions', [])}\n\n"
        f"Recent chat history:\n{history_text}\n\n"
        f"Current user message:\n{message}\n\n"
        "Respond only with the assistant reply text."
    )


def _extract_gemini_text(response_obj: object) -> str:
    text = getattr(response_obj, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()

    candidates = getattr(response_obj, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            part_text = getattr(part, "text", None)
            if isinstance(part_text, str) and part_text.strip():
                return part_text.strip()
    return ""


async def _generate_gemini_response(
    *,
    user_id: int,
    message: str,
    recent_history: list[dict[str, str]],
    dominant_emotion: str,
    risk_level: str,
    personalization_insights: dict[str, Any],
    language_preference: str | None,
) -> str | None:
    """Generate a chat response with Gemini (timeout/failure safe)."""
    model = _get_gemini_model()
    if model is None:
        return None

    prompt = _build_gemini_prompt(
        message=message,
        recent_history=recent_history,
        dominant_emotion=dominant_emotion,
        risk_level=risk_level,
        personalization_insights=personalization_insights,
        language_preference=language_preference,
    )

    logger.info("Gemini request started user_id=%d model=%s", user_id, _GEMINI_MODEL_NAME)
    try:
        response_obj = await asyncio.wait_for(
            asyncio.to_thread(model.generate_content, prompt),
            timeout=_GEMINI_TIMEOUT_SECONDS,
        )
        response_text = _extract_gemini_text(response_obj)
        if not response_text:
            logger.warning("Gemini response empty user_id=%d", user_id)
            return None
        logger.info("Gemini response success user_id=%d", user_id)
        return response_text
    except asyncio.TimeoutError:
        logger.warning("Gemini timeout user_id=%d timeout=%.1fs", user_id, _GEMINI_TIMEOUT_SECONDS)
        return None
    except Exception:
        logger.exception("Gemini failure user_id=%d", user_id)
        return None


async def _load_profile_context(db: AsyncSession, user_id: int) -> dict:
    """Load the user profile and return a context dict for the pipeline."""
    from app.models.profile import UserProfile  # noqa: PLC0415

    result = await db.execute(
        select(UserProfile).where(UserProfile.user_id == user_id)
    )
    profile = result.scalar_one_or_none()
    if profile is None:
        return {}

    ctx: dict = {}
    if profile.age:
        ctx["age"] = profile.age
    if profile.gender:
        ctx["gender"] = profile.gender
    if profile.occupation:
        ctx["occupation"] = profile.occupation
    if profile.stress_level:
        ctx["stress_level"] = profile.stress_level
    if profile.sleep_pattern:
        ctx["sleep_pattern"] = profile.sleep_pattern
    if profile.triggers:
        ctx["triggers"] = profile.triggers
    if profile.personality_type:
        ctx["personality_type"] = profile.personality_type
    if profile.baseline_emotion:
        ctx["baseline_emotion"] = profile.baseline_emotion
    if profile.language_preference:
        ctx["language_preference"] = profile.language_preference
    return ctx


async def _load_recent_emotions(db: AsyncSession, user_id: int) -> list[str]:
    """Return the last N primary emotions for the user."""
    result = await db.execute(
        select(EmotionLog.primary_emotion)
        .where(EmotionLog.user_id == user_id)
        .order_by(EmotionLog.created_at.desc())
        .limit(_RECENT_EMOTION_LIMIT)
    )
    emotions = [row[0] for row in result.fetchall()]
    return list(reversed(emotions))


def _build_personalized_context(
    user_id: int,
    profile_ctx: dict,
    recent_emotions: list[str],
    matched_triggers: list[str] | None = None,
) -> dict:
    """Merge profile and emotion history into a pipeline context dict."""
    ctx: dict = {"user_name": str(user_id)}
    ctx.update(profile_ctx)

    if recent_emotions:
        ctx["recent_emotions"] = recent_emotions
        # Detect escalation: 3+ consecutive negatives
        NEGATIVE = {"sadness", "anger", "fear", "anxiety", "crisis", "stress"}
        consec = 0
        for e in reversed(recent_emotions):
            if e in NEGATIVE:
                consec += 1
            else:
                break
        ctx["consecutive_negatives"] = consec
        ctx["escalation_risk"] = consec >= 3

    # Inject empathetic trigger context so the pipeline can adjust tone
    if matched_triggers:
        ctx["active_triggers"] = matched_triggers
        ctx["trigger_empathy_hint"] = (
            "The user mentioned personal stressors they have previously identified "
            f"({', '.join(matched_triggers)}). Respond with extra empathy and "
            "acknowledge their specific challenges."
        )

    return ctx


def _match_triggers(message: str, triggers: dict | None) -> list[str]:
    """Return the subset of active trigger keys that appear in *message*.

    Only triggers whose value is truthy are considered active.  The check is
    case-insensitive and matches whole or partial words (e.g. "work" matches
    "overwork").
    """
    if not triggers:
        return []

    msg_lower = message.lower()
    matched: list[str] = []
    for key, active in triggers.items():
        if active and key.lower() in msg_lower:
            matched.append(key)
    return matched


def _compute_personalization_score(
    profile_ctx: dict,
    matched_triggers: list[str],
    recent_emotions: list[str],
) -> float:
    """Compute a [0, 1] personalization score.

    Breakdown:
    - +0.30 if a non-empty profile is loaded
    - +0.40 weighted by trigger match rate (matched / total active triggers)
    - +0.30 if emotional history is available
    """
    score = 0.0

    if profile_ctx:
        score += 0.30

    if profile_ctx.get("triggers"):
        active = [k for k, v in profile_ctx["triggers"].items() if v]
        if active:
            hit_rate = len(matched_triggers) / len(active)
            score += 0.40 * hit_rate

    if recent_emotions:
        score += 0.30

    return round(min(score, 1.0), 4)


async def _maybe_dispatch_crisis_alert(
    db: AsyncSession,
    user_id: int,
    primary_emotion: str,
    message_text: str,
) -> None:
    """Automatically dispatch a guardian alert when a high-risk message is detected.

    The guardian_alert_service handles consent checks, cooldown, and
    channel deduplication internally — so we simply call dispatch and let
    it decide whether to actually send.
    """
    from app.models.user import User  # noqa: PLC0415
    from app.services import guardian_alert_service  # noqa: PLC0415

    risk_level = "critical" if primary_emotion == "crisis" else "high"
    reason = f"Automatic crisis detection — emotion: {primary_emotion}"

    # Resolve a human-readable alias for the alert notification
    user_result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user_row = user_result.scalar_one_or_none()
    user_alias = user_row.username if user_row else str(user_id)

    try:
        alerts = await guardian_alert_service.dispatch_guardian_alert(
            db,
            user_id=user_id,
            user_alias=user_alias,
            risk_level=risk_level,
            risk_reason=reason,
            channels=["email", "whatsapp"],
        )
        if alerts:
            logger.warning(
                "auto_crisis_alert user_id=%d emotion=%s alerts_sent=%d",
                user_id, primary_emotion, len(alerts),
            )
        else:
            logger.info(
                "auto_crisis_alert user_id=%d emotion=%s — skipped (consent/cooldown)",
                user_id, primary_emotion,
            )
    except Exception:
        # Never let an alert failure break the chat response.
        logger.exception(
            "auto_crisis_alert failed for user_id=%d — continuing", user_id
        )


async def handle_chat(
    db: AsyncSession,
    user_id: int,
    req: ChatRequest,
) -> ChatResponse:
    """Process one chat turn, persist to DB, and return structured reply."""

    t_start = time.perf_counter()

    session_id = req.session_id or secrets.token_hex(16)
    pipeline = _get_pipeline(user_id)

    # Load user context (profile + emotion history)
    profile_ctx = await _load_profile_context(db, user_id)
    recent_emotions = await _load_recent_emotions(db, user_id)

    # ── Personalization layer ─────────────────────────────────────────────
    matched_triggers = _match_triggers(req.message, profile_ctx.get("triggers"))
    personalization_score = _compute_personalization_score(
        profile_ctx, matched_triggers, recent_emotions
    )
    response_type = "personalized" if personalization_score >= _PERSONALIZATION_THRESHOLD else "generic"

    logger.info(
        "personalization user_id=%d triggers_matched=%s score=%.4f type=%s",
        user_id, matched_triggers, personalization_score, response_type,
    )

    context = _build_personalized_context(
        user_id, profile_ctx, recent_emotions, matched_triggers
    )
    # Allow the per-request language preference to override the profile setting
    if req.language_preference:
        context["language_preference"] = req.language_preference

    # Run full agent pipeline (emotion → pattern → response)
    t_nlp_start = time.perf_counter()
    _pipeline_fallback = _lightweight_chat_fallback(req.message)
    dominant_emotion = _dominant_emotion(
        recent_emotions,
        fallback=str(profile_ctx.get("baseline_emotion") or "neutral"),
    )
    contextual_risk_level = _risk_level_from_context(dominant_emotion, recent_emotions)
    insights_payload: dict[str, Any] = {
        "dominant_emotion": dominant_emotion,
        "risk_level": contextual_risk_level,
        "personalization_score": personalization_score,
        "used_triggers": matched_triggers,
        "recent_emotions": recent_emotions[-6:],
    }

    if pipeline is None:
        if settings.LOW_MEMORY_MODE:
            recent_history = await _load_recent_chat_history(db, user_id, session_id)
            gemini_text = await _generate_gemini_response(
                user_id=user_id,
                message=req.message,
                recent_history=recent_history,
                dominant_emotion=dominant_emotion,
                risk_level=contextual_risk_level,
                personalization_insights=insights_payload,
                language_preference=req.language_preference or context.get("language_preference"),
            )
            if gemini_text:
                result = {
                    "response": gemini_text,
                    "emotion": {
                        "primary_emotion": dominant_emotion,
                        "confidence_score": 0.7,
                    },
                    "patterns": {},
                }
            else:
                result = _pipeline_fallback
        else:
            logger.warning("Pipeline unavailable for user_id=%d; using fallback response.", user_id)
            result = _pipeline_fallback
    else:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(pipeline.process_turn, req.message, context=context),
                timeout=15.0,
            )
        except asyncio.TimeoutError:
            logger.warning("Pipeline timed out for user_id=%d; using fallback response.", user_id)
            result = _pipeline_fallback
        except Exception:
            logger.exception("Pipeline error for user_id=%d", user_id)
            result = _pipeline_fallback
    t_nlp_end = time.perf_counter()
    logger.info("timing nlp=%.3fs user_id=%d", t_nlp_end - t_nlp_start, user_id)

    emotion_data: dict = result.get("emotion") or {}
    primary = emotion_data.get("primary_emotion", "neutral")
    confidence = float(emotion_data.get("confidence_score", 0.5))
    reply_text: str = result.get("response", "")
    patterns: dict = result.get("patterns") or {}

    # Safety gate
    crisis_score = (emotion_data.get("final_probabilities") or {}).get("crisis", 0.0)
    is_high_risk = (
        primary == "crisis"
        or float(crisis_score) >= settings.CRISIS_CONFIDENCE_THRESHOLD
    )
    escalation_message = settings.HIGH_RISK_ESCALATION_MESSAGE if is_high_risk else None
    if primary == "crisis":
        risk_level = "critical"
    elif is_high_risk:
        risk_level = "high"
    elif contextual_risk_level == "moderate":
        risk_level = "moderate"
    else:
        risk_level = "low"

    # Build score list for the response
    raw_scores: dict = (
        emotion_data.get("final_probabilities")
        or emotion_data.get("confidence_distribution")
        or {}
    )
    scores = [
        {"emotion": e, "score": round(s, 4)}
        for e, s in sorted(raw_scores.items(), key=lambda x: x[1], reverse=True)
    ]

    # ── Persist user message, assistant reply, and emotion log in one flush ──
    t_db_start = time.perf_counter()
    db.add(ChatHistory(
        user_id=user_id,
        session_id=session_id,
        role="user",
        content=req.message,
        emotion=primary,
    ))
    db.add(ChatHistory(
        user_id=user_id,
        session_id=session_id,
        role="assistant",
        content=reply_text,
    ))
    db.add(EmotionLog(
        user_id=user_id,
        input_text=req.message,
        primary_emotion=primary,
        confidence=round(confidence, 4),
        uncertainty=round(float(emotion_data.get("uncertainty_score", 0.5)), 4),
        is_high_risk=is_high_risk,
        all_scores=raw_scores,
    ))
    # Flush all three inserts in a single round-trip instead of separate flushes.
    await db.flush()
    t_db_end = time.perf_counter()
    logger.info("timing db=%.3fs user_id=%d", t_db_end - t_db_start, user_id)

    t_total = time.perf_counter() - t_start
    logger.info(
        "chat user_id=%d session=%s emotion=%s is_high_risk=%s response_type=%s total=%.3fs",
        user_id, session_id, primary, is_high_risk, response_type, t_total,
    )

    # ── Auto crisis alert dispatch ────────────────────────────────────────
    if is_high_risk:
        await _maybe_dispatch_crisis_alert(db, user_id, primary, req.message)

    return ChatResponse(
        session_id=session_id,
        reply=reply_text,
        response=reply_text,
        emotion=primary,
        risk_level=risk_level,
        insights={
            "dominant_emotion": dominant_emotion,
            "risk_level": risk_level,
            "personalization_score": personalization_score,
            "used_triggers": matched_triggers,
            "response_type": response_type,
        },
        primary_emotion=primary,
        confidence=round(confidence, 4),
        is_high_risk=is_high_risk,
        escalation_message=escalation_message,
        scores=scores,
        personalization_score=personalization_score,
        used_triggers=matched_triggers,
        response_type=response_type,
    )
