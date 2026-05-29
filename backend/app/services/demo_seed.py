"""Demo-mode bootstrap data for localhost demonstrations."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.chat import ChatHistory
from app.models.emotion import EmotionLog
from app.models.profile import UserProfile
from app.models.user import User
from app.services.auth_service import hash_password

logger = logging.getLogger(__name__)

DEMO_EMAIL = "demo@wellness.local"
DEMO_USERNAME = "demo_user"
DEMO_PASSWORD = "Demo@12345"


async def seed_demo_data() -> None:
    """Create deterministic demo user + emotional history if missing."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(User).where(User.email == DEMO_EMAIL))
        user = result.scalar_one_or_none()
        if user is None:
            user = User(
                email=DEMO_EMAIL,
                username=DEMO_USERNAME,
                hashed_password=hash_password(DEMO_PASSWORD),
                is_active=True,
            )
            session.add(user)
            await session.flush()
            logger.info("Demo user created email=%s", DEMO_EMAIL)
        else:
            logger.info("Demo user already exists email=%s", DEMO_EMAIL)

        profile_result = await session.execute(
            select(UserProfile).where(UserProfile.user_id == user.id)
        )
        profile = profile_result.scalar_one_or_none()
        if profile is None:
            session.add(
                UserProfile(
                    user_id=user.id,
                    age=24,
                    occupation="M.Tech student",
                    stress_level=7,
                    sleep_pattern="irregular",
                    baseline_emotion="anxiety",
                    language_preference="english",
                    triggers={"work": True, "responsibilities": True, "deadlines": True},
                    coping_strategies="Short walks, journaling, and deep breathing.",
                    personal_triggers=["work stress", "family expectations", "exam pressure"],
                )
            )

        emotion_result = await session.execute(
            select(EmotionLog.id).where(EmotionLog.user_id == user.id).limit(1)
        )
        has_emotion_data = emotion_result.first() is not None
        if not has_emotion_data:
            now = datetime.now(timezone.utc)
            samples = [
                ("work stress is high", "stress", 0.84, False),
                ("feeling low today", "sadness", 0.78, False),
                ("tired of responsibilities", "anxiety", 0.73, False),
                ("trying to stay positive", "neutral", 0.70, False),
                ("deadline panic today", "stress", 0.81, False),
                ("needed a break and felt better", "joy", 0.76, False),
            ]
            session_id = "demo-session-1"
            for idx, (text, emotion, confidence, is_high_risk) in enumerate(samples):
                created_at = now - timedelta(days=(len(samples) - idx), hours=idx)
                session.add(
                    EmotionLog(
                        user_id=user.id,
                        input_text=text,
                        primary_emotion=emotion,
                        confidence=confidence,
                        uncertainty=round(1 - confidence, 4),
                        is_high_risk=is_high_risk,
                        all_scores={emotion: confidence},
                        risk_score=round(confidence * 0.7, 4),
                        personalization_score=0.65,
                        created_at=created_at,
                    )
                )
                session.add(
                    ChatHistory(
                        user_id=user.id,
                        session_id=session_id,
                        role="user",
                        content=text,
                        emotion=emotion,
                        created_at=created_at,
                    )
                )
                session.add(
                    ChatHistory(
                        user_id=user.id,
                        session_id=session_id,
                        role="assistant",
                        content=(
                            "Thanks for sharing. Let’s take this one step at a time and focus on what "
                            "would help most right now."
                        ),
                        created_at=created_at + timedelta(minutes=1),
                    )
                )
            logger.info("Demo emotional history seeded user_id=%d", user.id)

        await session.commit()
