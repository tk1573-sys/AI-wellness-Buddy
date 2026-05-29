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
        return {
            "response": (
                "I hear you, and that sounds heavy. Let’s take one small step now: "
                "try 4 slow breaths, then share what feels hardest in this moment."
            ),
            "emotion": {"primary_emotion": "sadness", "confidence_score": 0.7},
            "patterns": {},
        }
    if "tired" in text or "responsibilit" in text:
        response = (
            "Carrying so many responsibilities can leave you emotionally exhausted. "
            "Which responsibility feels most draining right now?"
        )
    elif "stress" in text or "work" in text:
        response = (
            "Work pressure can build up fast. "
            "Is the main strain from deadlines, workload, or expectations from others?"
        )
    elif "low" in text or "down" in text:
        response = (
            "Thanks for sharing that you’re feeling low. "
            "Did something specific trigger this today, or has it been building over time?"
        )
    else:
        response = "I’m here with you. Tell me a little more about how your day has been feeling."
    return {
        "response": response,
        "emotion": {"primary_emotion": "neutral", "confidence_score": 0.5},
        "patterns": {},
    }


def _lightweight_supportive_fallback(message: str, dominant_emotion: str) -> str:
    """Return a short, non-repetitive supportive fallback response."""
    message_text = (message or "").strip()
    seed = sum(ord(ch) for ch in message_text) % 4 if message_text else 0
    if dominant_emotion in {"crisis"}:
        return (
            "Thank you for telling me this. Your safety matters right now. "
            "If you might hurt yourself, please call or text 988 immediately."
        )
    lower = message_text.lower()
    if "work stress" in lower or ("work" in lower and "stress" in lower):
        return (
            "It sounds like work stress is really peaking right now. "
            "Would it help to break today into one must-do task and one task you can safely postpone?"
        )
    if "feeling low" in lower or "feel low" in lower or "down" in lower:
        return (
            "I hear that you’re feeling low, and that can be draining. "
            "What’s one small thing that usually gives you even a little emotional relief?"
        )
    if "tired" in lower and "responsibilit" in lower:
        return (
            "Being tired of constant responsibilities can feel overwhelming. "
            "Which responsibility feels non-negotiable, and which one could be delegated or delayed?"
        )
    variants = (
        "That sounds like a lot to carry. Do you feel most drained by workload, pressure from others, or emotional exhaustion?",
        "I can hear how heavy this feels. What part is hitting you hardest right now—the pace, expectations, or lack of recovery time?",
        "It makes sense this feels overwhelming. Would it help to unpack one stress point first so it feels more manageable?",
        "You’re not overreacting—this sounds genuinely difficult. What has changed most recently that made it spike today?",
    )
    return variants[seed]


def _get_gemini_model() -> object | None:
    """Lazily initialize and cache the Gemini model client."""
    global _gemini_model, _gemini_init_attempted

    if _gemini_model is not None:
        return _gemini_model
    if _gemini_init_attempted:
        return None
    _gemini_init_attempted = True

    if settings.LLM_PROVIDER.lower() != "gemini":
        logger.info("Gemini disabled because LLM_PROVIDER=%s", settings.LLM_PROVIDER)
        return None

    if not settings.GEMINI_API_KEY:
        logger.warning("Gemini unavailable: GEMINI_API_KEY not set.")
        return None

    try:
        import google.generativeai as genai  # noqa: PLC0415

        genai.configure(api_key=settings.GEMINI_API_KEY)
        _gemini_model = genai.GenerativeModel(settings.GEMINI_MODEL)
        logger.info("Gemini configured model=%s", settings.GEMINI_MODEL)
        return _gemini_model
    except Exception as exc:
        logger.exception("Gemini init failure: %s", exc)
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


async def _load_recent_chat_history(
    db: AsyncSession,
    user_id: int,
    session_id: str | None,
    limit: int = _RECENT_CHAT_HISTORY_LIMIT,
) -> list[dict[str, str]]:
    """Load recent chat turns for prompt context."""
    stmt = (
        select(ChatHistory.role, ChatHistory.content)
        .where(ChatHistory.user_id == user_id)
        .order_by(ChatHistory.created_at.desc())
        .limit(max(1, min(limit, 20)))
    )
    if session_id:
        stmt = stmt.where(ChatHistory.session_id == session_id)

    result = await db.execute(stmt)
    rows = list(reversed(result.fetchall()))
    return [{"role": role, "content": content} for role, content in rows]


def _dominant_emotion(recent_emotions: list[str], fallback_emotion: str) -> str:
    if not recent_emotions:
        return fallback_emotion
    counts = Counter(recent_emotions)
    return counts.most_common(1)[0][0]


def _derive_risk_level(message: str, primary_emotion: str, recent_emotions: list[str]) -> str:
    text = (message or "").lower()
    if any(w in text for w in ("suicid", "harm myself", "end my life", "kill myself", "crisis")):
        return "critical"
    if primary_emotion == "crisis":
        return "critical"
    negative = {"sadness", "anger", "fear", "anxiety", "stress", "crisis"}
    recent_negative = sum(1 for e in recent_emotions[-3:] if e in negative)
    if primary_emotion in {"sadness", "anxiety", "stress"} and recent_negative >= 2:
        return "high"
    if primary_emotion in {"sadness", "anxiety", "stress", "anger", "fear"}:
        return "medium"
    return "low"


def _format_recent_history_for_prompt(history: list[dict[str, str]]) -> str:
    if not history:
        return "No prior history available."
    lines: list[str] = []
    for turn in history:
        role = "User" if turn["role"] == "user" else "Assistant"
        text = " ".join((turn.get("content") or "").split())
        if len(text) > 240:
            text = f"{text[:237]}..."
        lines.append(f"- {role}: {text}")
    return "\n".join(lines)


def _build_gemini_prompt(
    message: str,
    recent_history: list[dict[str, str]],
    dominant_emotion: str,
    risk_level: str,
    insights: dict[str, Any],
) -> str:
    return (
        "You are AI Wellness Buddy, a supportive mental wellness companion.\n"
        "Tone requirements:\n"
        "- empathetic, calm, warm, human\n"
        "- not robotic, not repetitive, avoid repeating template openings\n"
        "- do not diagnose or give medical claims\n"
        "- when safe, ask one focused follow-up question to keep conversation natural\n"
        "- if risk is high/critical, prioritize immediate safety and gentle grounding\n\n"
        f"Current user message:\n{message}\n\n"
        f"Recent chat history:\n{_format_recent_history_for_prompt(recent_history)}\n\n"
        f"Dominant emotion: {dominant_emotion}\n"
        f"Risk level: {risk_level}\n"
        "Personalization insights:\n"
        f"- Personalization score: {insights.get('personalization_score', 0.0)}\n"
        f"- Response type: {insights.get('response_type', 'generic')}\n"
        f"- Matched triggers: {', '.join(insights.get('matched_triggers', [])) or 'none'}\n"
        f"- Consecutive negatives: {insights.get('consecutive_negatives', 0)}\n"
        f"- Language preference: {insights.get('language_preference', 'english')}\n\n"
        "Respond with plain text only (no JSON). Keep it concise (2-4 sentences)."
    )


def _extract_gemini_text(response_obj: object) -> str:
    text = (getattr(response_obj, "text", "") or "").strip()
    if text:
        return text
    candidates = getattr(response_obj, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            part_text = (getattr(part, "text", "") or "").strip()
            if part_text:
                return part_text
    return ""


async def _generate_gemini_reply(
    user_id: int,
    session_id: str,
    prompt: str,
) -> str | None:
    model = _get_gemini_model()
    if model is None:
        logger.warning(
            "Gemini reply skipped user_id=%d session=%s provider=%s",
            user_id,
            session_id,
            settings.LLM_PROVIDER,
        )
        return None

    logger.info("Gemini request started user_id=%d session=%s", user_id, session_id)
    try:
        response_obj = await asyncio.wait_for(
            asyncio.to_thread(
                model.generate_content,  # type: ignore[attr-defined]
                prompt,
                generation_config={
                    "temperature": 0.75,
                    "top_p": 0.9,
                    "max_output_tokens": 220,
                },
            ),
            timeout=_GEMINI_TIMEOUT_SECONDS,
        )
        reply = _extract_gemini_text(response_obj)
        if not reply:
            logger.warning(
                "Gemini response empty user_id=%d session=%s; fallback will be used",
                user_id,
                session_id,
            )
            return None
        logger.info("Gemini response success user_id=%d session=%s", user_id, session_id)
        return reply
    except asyncio.TimeoutError as exc:
        logger.warning("Gemini timeout user_id=%d session=%s error=%s", user_id, session_id, exc)
        return None
    except Exception as exc:
        logger.exception("Gemini failure user_id=%d session=%s error=%s", user_id, session_id, exc)
        return None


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
    recent_chat_history = await _load_recent_chat_history(db, user_id, req.session_id)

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
    if pipeline is None:
        if settings.LOW_MEMORY_MODE:
            fallback_emotion = (
                _pipeline_fallback.get("emotion") or {}
            ).get("primary_emotion", "neutral")
            dominant_emotion = _dominant_emotion(recent_emotions, fallback_emotion)
            risk_level = _derive_risk_level(req.message, dominant_emotion, recent_emotions)
            insights_payload: dict[str, Any] = {
                "personalization_score": personalization_score,
                "response_type": response_type,
                "matched_triggers": matched_triggers,
                "dominant_emotion": dominant_emotion,
                "risk_level": risk_level,
                "consecutive_negatives": context.get("consecutive_negatives", 0),
                "language_preference": context.get("language_preference", "english"),
            }
            prompt = _build_gemini_prompt(
                message=req.message,
                recent_history=recent_chat_history,
                dominant_emotion=dominant_emotion,
                risk_level=risk_level,
                insights=insights_payload,
            )
            gemini_reply = await _generate_gemini_reply(user_id, session_id, prompt)
            if gemini_reply:
                result = {
                    "response": gemini_reply,
                    "emotion": {
                        "primary_emotion": dominant_emotion,
                        "confidence_score": float(
                            (_pipeline_fallback.get("emotion") or {}).get("confidence_score", 0.7)
                        ),
                    },
                    "patterns": {"insights": insights_payload, "risk_level": risk_level},
                }
            else:
                result = {
                    "response": _lightweight_supportive_fallback(req.message, dominant_emotion),
                    "emotion": _pipeline_fallback.get("emotion") or {},
                    "patterns": {"insights": insights_payload, "risk_level": risk_level},
                }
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
    insights_payload = patterns.get("insights") or {}

    # Safety gate
    crisis_score = (emotion_data.get("final_probabilities") or {}).get("crisis", 0.0)
    from app.config import get_settings
    settings = get_settings()
    is_high_risk = (
        primary == "crisis"
        or float(crisis_score) >= settings.CRISIS_CONFIDENCE_THRESHOLD
    )
    risk_level = (
        "critical"
        if primary == "crisis"
        else ("high" if is_high_risk else _derive_risk_level(req.message, primary, recent_emotions))
    )
    escalation_message = settings.HIGH_RISK_ESCALATION_MESSAGE if is_high_risk else None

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
            "dominant_emotion": insights_payload.get("dominant_emotion", primary),
            "personalization_score": personalization_score,
            "matched_triggers": matched_triggers,
            "response_type": response_type,
            "risk_level": risk_level,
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
