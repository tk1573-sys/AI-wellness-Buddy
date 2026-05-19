"""Emotion inference service.

Wraps the existing hybrid-model stack (EmotionAnalyzer) and adds:
- Confidence calibration check
- Safety / crisis escalation gate
- Structured logging of every prediction
"""

from __future__ import annotations

import logging
import sys
from contextlib import nullcontext

from app.config import get_settings
from app.schemas.emotion import EmotionScore, PredictResponse
from app.utils import find_project_root

# ------------------------------------------------------------------ #
# Add the AI core (project root) to sys.path once at import time.
# The actual heavy imports (TextBlob, torch) are deferred until first
# use so that loading this module in tests does not require the full
# ML stack to be installed.
# ------------------------------------------------------------------ #
_root = find_project_root()
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

settings = get_settings()
logger = logging.getLogger(__name__)

# Module-level singleton — loaded once per worker process.
_analyzer = None  # type: ignore[var-annotated]
_torch = None  # type: ignore[var-annotated]
_torch_checked = False
_low_memory_banner_logged = False


def _get_torch():
    """Lazily import torch only when needed."""
    global _torch, _torch_checked
    if settings.LOW_MEMORY_MODE:
        return None
    if not _torch_checked:
        _torch_checked = True
        try:
            import torch  # noqa: PLC0415
            _torch = torch
        except Exception:  # noqa: BLE001
            _torch = None
    return _torch


def _get_analyzer():
    """Lazily import and initialise EmotionAnalyzer on first use.

    Returns ``None`` (and logs a warning) if the model cannot be loaded due to
    insufficient memory or a missing dependency so that callers can fall back to
    the lightweight keyword-based response instead of raising an exception.
    """
    global _analyzer, _low_memory_banner_logged
    if settings.LOW_MEMORY_MODE:
        if not _low_memory_banner_logged:
            logger.info("LOW_MEMORY_MODE enabled — transformer models disabled")
            _low_memory_banner_logged = True
        return None
    if _analyzer is None:
        logger.info("Loading EmotionAnalyzer (first request in this worker)…")
        try:
            torch = _get_torch()
            if torch is not None:
                torch.set_grad_enabled(False)
            from emotion_analyzer import EmotionAnalyzer  # noqa: PLC0415
            _analyzer = EmotionAnalyzer()
        except Exception:  # noqa: BLE001
            logger.warning(
                "EmotionAnalyzer failed to load; "
                "falling back to keyword-based emotion detection.",
                exc_info=True,
            )
            return None
    return _analyzer


def preload_models() -> None:
    """Eagerly initialise all ML models at startup.

    Calling this during the application lifespan event ensures the first
    API request does not pay the model-load cost (cold-start delay).
    The singleton is reused for every subsequent call to :func:`predict`.
    """
    _get_analyzer()


def is_model_loaded() -> bool:
    """Return True if the ML model singleton has been successfully loaded."""
    return _analyzer is not None


# --------------------------------------------------------------------------- #
# Public interface
# --------------------------------------------------------------------------- #

def predict(text: str) -> PredictResponse:
    """Run the hybrid emotion pipeline and return a structured response."""
    global _analyzer
    if _analyzer is None:
        _get_analyzer()
    analyzer = _analyzer

    if analyzer is None:
        result = _fallback_result(text)
    else:
        try:
            torch = _get_torch()
            inference_ctx = (
                torch.inference_mode if torch is not None and hasattr(torch, "inference_mode") else nullcontext
            )
            with inference_ctx():
                result = analyzer.classify_emotion(text)
        except Exception:
            logger.exception("EmotionAnalyzer.classify_emotion failed; falling back")
            result = _fallback_result(text)

    primary = result.get("emotion", "neutral")
    confidence = float(result.get("confidence_score", 0.5))
    uncertainty = float(result.get("uncertainty_score", 0.5))
    is_uncertain = bool(result.get("is_uncertain", False))

    # Build ranked score list from final_probabilities or confidence_distribution
    raw_scores: dict[str, float] = (
        result.get("final_probabilities")
        or result.get("confidence_distribution")
        or {}
    )
    scores = [
        EmotionScore(emotion=e, score=round(s, 4))
        for e, s in sorted(raw_scores.items(), key=lambda x: x[1], reverse=True)
    ]

    # Safety gate: flag if crisis emotion is above threshold
    crisis_score = raw_scores.get("crisis", 0.0)
    is_high_risk = crisis_score >= settings.CRISIS_CONFIDENCE_THRESHOLD or primary == "crisis"

    escalation_message = settings.HIGH_RISK_ESCALATION_MESSAGE if is_high_risk else None

    explanation = result.get("explanation") or result.get("explanation_text")

    logger.info(
        "predict text_len=%d emotion=%s confidence=%.3f is_high_risk=%s",
        len(text),
        primary,
        confidence,
        is_high_risk,
    )

    return PredictResponse(
        primary_emotion=primary,
        confidence=round(confidence, 4),
        uncertainty=round(uncertainty, 4),
        is_uncertain=is_uncertain,
        is_high_risk=is_high_risk,
        escalation_message=escalation_message,
        scores=scores,
        explanation=explanation,
    )


def _fallback_result(text: str) -> dict:
    """Minimal keyword-only fallback when the transformer stack is unavailable."""
    text_lower = text.lower()
    if any(w in text_lower for w in ("crisis", "suicid", "harm", "end my life")):
        return {
            "emotion": "crisis",
            "confidence_score": 0.9,
            "uncertainty_score": 0.1,
            "is_uncertain": False,
            "final_probabilities": {"crisis": 0.9, "neutral": 0.1},
        }
    if any(w in text_lower for w in ("sad", "depress", "cry", "hopeless")):
        return {
            "emotion": "sadness",
            "confidence_score": 0.7,
            "uncertainty_score": 0.3,
            "is_uncertain": False,
            "final_probabilities": {"sadness": 0.7, "neutral": 0.3},
        }
    return {
        "emotion": "neutral",
        "confidence_score": 0.5,
        "uncertainty_score": 0.5,
        "is_uncertain": True,
        "final_probabilities": {"neutral": 1.0},
    }
