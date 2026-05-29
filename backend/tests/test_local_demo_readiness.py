from __future__ import annotations

import pytest

from app.config import Settings
from app.services import chat_service

pytestmark = pytest.mark.asyncio


async def test_health_full_returns_component_status(client):
    resp = await client.get("/health/full")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "db" in data
    assert "ok" in data["db"]
    assert "model_loaded" in data


def test_chat_fallback_is_contextual_for_common_demo_inputs():
    work = chat_service._lightweight_supportive_fallback("work stress is high", "stress")
    low = chat_service._lightweight_supportive_fallback("feeling low", "sadness")
    tired = chat_service._lightweight_supportive_fallback("tired of responsibilities", "anxiety")

    assert "work" in work.lower()
    assert "low" in low.lower()
    assert "responsibilit" in tired.lower()
    assert len({work, low, tired}) == 3


def test_demo_mode_forces_local_sqlite():
    settings = Settings(
        SECRET_KEY="test-secret-key",
        DEMO_MODE=True,
        DATABASE_URL="postgresql://db.local:5432/wellness",
    )
    assert settings.DATABASE_URL == "sqlite+aiosqlite:///./wellness.db"
