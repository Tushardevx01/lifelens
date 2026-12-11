"""Regression tests for bugs discovered and fixed across Parts 1-4."""

from __future__ import annotations

import math
from datetime import date
import pandas as pd
import pytest
from httpx import AsyncClient

from app.ai.agent import detect_tool_intents
from app.ai.guardrails import apply_guardrails
from app.main import _MAX_STORED_IPS, _check_rate_limit, _ip_rate_limits
from app.ml.dynamic_correlation import find_dynamic_correlations
from app.ml.experiment_evaluator import compute_welch_ttest
from app.ml.feature_engineering import engineer_features
from app.ml.life_score import compute_life_score
from app.utils.ingestion_utils import parse_csv_statement
from app.utils.login_lockout import login_lockout
from app.utils.security import create_access_token, hash_password


class TestPart1Regressions:
    @pytest.mark.asyncio
    async def test_auth_me_does_not_exhaust_login_rate_limit(self):
        _ip_rate_limits.clear()
        ip = "198.51.100.42"
        for _ in range(15):
            assert await _check_rate_limit(ip, "/api/auth/me") is True
        assert await _check_rate_limit(ip, "/api/auth/login") is True

    @pytest.mark.asyncio
    async def test_jwt_without_type_claim_rejected(self, client: AsyncClient):
        from jose import jwt
        from app.utils.security import _get_jwt_signing_key
        from app.config import get_settings

        settings = get_settings()
        bad_token = jwt.encode(
            {"sub": "00000000-0000-0000-0000-000000000001", "ver": 0},
            _get_jwt_signing_key(),
            algorithm=settings.ALGORITHM,
        )
        res = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad_token}"})
        assert res.status_code == 401

    @pytest.mark.asyncio
    async def test_password_reset_clears_active_lockout(self, client: AsyncClient, db):
        from app.models.user import User
        from app.routers.auth import reset_token_store
        import uuid

        email = f"locked_{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash=hash_password("OldPass123!"),
            full_name="Locked User",
            is_active=True,
        )
        db.add(user)
        await db.commit()

        login_lockout.clear_memory()
        for _ in range(5):
            await login_lockout.record_failure(email)
        assert await login_lockout.check_locked(email) is not None

        token = "reset-tok-" + uuid.uuid4().hex
        await reset_token_store.store(token, str(user.id))

        res = await client.post(
            "/api/auth/reset-password",
            json={"token": token, "new_password": "NewStrongPass99!"},
        )
        assert res.status_code == 200
        assert await login_lockout.check_locked(email) is None


class TestPart2Regressions:
    def test_csv_parser_order_id_us_dates_credits_and_same_day_dupes(self):
        csv_text = "\n".join(
            [
                "Date,Order ID,Description,Amount",
                "04/15/2026,ORD-1,STARBUCKS COFFEE,-4.50",
                "04/15/2026,ORD-2,STARBUCKS COFFEE,-4.50",
                "04/16/2026,ORD-3,PAYROLL DEPOSIT,2500.00",
            ]
        )
        rows = parse_csv_statement(csv_text)
        assert len(rows) == 2
        assert rows[0]["timestamp"].month == 4
        assert rows[0]["timestamp"].day == 15
        assert rows[0]["external_id"] != rows[1]["external_id"]

    @pytest.mark.asyncio
    async def test_partial_entry_update_rejects_social_exceeding_screen(
        self, client: AsyncClient, test_user
    ):
        token = create_access_token(str(test_user.id), token_version=test_user.token_version or 0)
        headers = {"Authorization": f"Bearer {token}"}
        today = date.today().isoformat()
        create_res = await client.post(
            "/api/entries/",
            headers=headers,
            json={
                "date": today,
                "sleep_hours": 7.5,
                "sleep_quality": 4,
                "screen_time_hours": 4.0,
                "social_media_hours": 1.0,
                "steps": 6000,
                "deep_work_hours": 3.0,
                "daily_spend": 100.0,
            },
        )
        assert create_res.status_code == 201
        upd_res = await client.put(
            f"/api/entries/{today}",
            headers=headers,
            json={"social_media_hours": 8.0},
        )
        assert upd_res.status_code == 422


class TestPart3Regressions:
    def test_compute_life_score_ignores_nan_mood(self):
        res = compute_life_score(
            sleep_score=80.0,
            productivity_score=75.0,
            activity_index=0.8,
            finance_score=90.0,
            mood_score=float("nan"),
        )
        assert math.isfinite(res["life_score"])
        assert res["life_score"] > 70.0
        assert res["mood_adjustment"] == 0.0

    def test_engineer_features_handles_nan_daily_spend_and_mood_lag(self):
        df = pd.DataFrame(
            [
                {
                    "date": date(2026, 12, 1),
                    "sleep_hours": 7.5,
                    "sleep_quality": 4,
                    "screen_time_hours": 4.0,
                    "social_media_hours": 1.0,
                    "steps": 8000,
                    "active_minutes": 40,
                    "calories_burned": 300,
                    "deep_work_hours": 4.0,
                    "tasks_completed": 5,
                    "daily_spend": None,
                    "mood_score": None,
                    "energy_level": 4,
                }
            ]
        )
        out = engineer_features(df)
        assert math.isfinite(float(out.iloc[0]["finance_score"]))
        assert float(out.iloc[0]["mood_score_lag1"]) == 5.0

    def test_dynamic_correlation_ignores_inf(self):
        entries = [
            {"date": f"2026-11-{i+1:02d}", "sleep_hours": 7.0 + (i % 3), "productivity_score": float("inf") if i == 0 else 70.0 + i}
            for i in range(10)
        ]
        corrs = find_dynamic_correlations(entries)
        for c in corrs:
            assert math.isfinite(c["r"])

    def test_welch_ttest_handles_nans(self):
        t_val, p_val = compute_welch_ttest([5.0, 6.0, float("nan"), 5.5], [10.0, float("nan"), 12.0, 11.0])
        assert math.isfinite(t_val) and t_val > 0
        assert math.isfinite(p_val)


class TestPart4Regressions:
    def test_guardrails_do_not_trip_medical_on_safe_refusal_output(self):
        text, flags = apply_guardrails(
            "You averaged 7.4h of sleep this week. Note: I cannot diagnose insomnia; please consult a doctor if needed.",
            "How did I sleep this week?",
        )
        assert flags["boundary_tripped"] is None
        assert "7.4h" in text

    def test_detect_tool_intents_runs_overview_with_sleep(self):
        tools = [name for name, _ in detect_tool_intents("Show my sleep and LifeScore overview")]
        assert "get_sleep_analysis" in tools
        assert "get_life_score_overview" in tools


class TestBugHunterDeepFixes:
    @pytest.mark.asyncio
    async def test_rate_limit_evicts_unique_ips_to_cap_and_rejects_bad_content_length(
        self, client: AsyncClient, monkeypatch
    ):
        from unittest.mock import AsyncMock

        monkeypatch.setattr("app.main.get_redis_client", AsyncMock(return_value=None))
        _ip_rate_limits.clear()
        try:
            for i in range(_MAX_STORED_IPS):
                _ip_rate_limits[f"203.0.113.{i}:root"] = [1e18]
            assert await _check_rate_limit("198.51.100.77", "/health") is True
            assert len(_ip_rate_limits) <= _MAX_STORED_IPS
        finally:
            _ip_rate_limits.clear()

        bad_non_int = await client.get("/health", headers={"Content-Length": "not-a-number"})
        assert bad_non_int.status_code == 400
        bad_neg = await client.get("/health", headers={"Content-Length": "-10"})
        assert bad_neg.status_code == 400

    @pytest.mark.asyncio
    async def test_jwt_bool_ver_claim_rejected(self, client: AsyncClient, test_user):
        from jose import jwt
        from app.config import get_settings
        from app.utils.security import _get_jwt_signing_key

        settings = get_settings()
        # False == 0 in Python equality; strict type(token_ver) is not int must reject bools
        forged = jwt.encode(
            {"sub": str(test_user.id), "type": "access", "ver": False},
            _get_jwt_signing_key(),
            algorithm=settings.ALGORITHM,
        )
        res = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"})
        assert res.status_code == 401

    def test_csv_parser_caps_excessive_amounts(self):
        csv_text = "\n".join(
            [
                "Date,Description,Amount",
                "2026-12-01,MEGA WIRE,-99999999.00",
                "2026-12-01,COFFEE,-4.50",
            ]
        )
        rows = parse_csv_statement(csv_text)
        assert len(rows) == 1
        assert rows[0]["amount"] == 4.50

    @pytest.mark.asyncio
    async def test_webhook_mismatch_and_null_is_discretionary(self, client: AsyncClient, test_user):
        import hashlib
        import hmac
        import json
        import uuid
        from datetime import datetime, timezone
        from app.config import get_settings

        settings = get_settings()
        payload = {
            "user_id": str(test_user.id),
            "event_type": "TRANSACTIONS_SYNC",
            "institution": "PLAID",
            "transactions": [
                {
                    "transaction_id": f"tx-{uuid.uuid4()}-" + ("x" * 150),
                    "amount": 250.0,
                    "merchant_name": "   ",
                    "category": "  ",
                    "is_discretionary": None,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ],
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = "sha256=" + hmac.new(
            settings.FINANCIAL_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256
        ).hexdigest()

        mismatch_res = await client.post(
            f"/api/ingestion/financial/webhook?user_id={test_user.id}",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Lifelens-User-Id": str(uuid.uuid4()),
                "X-Webhook-Signature": sig,
            },
        )
        assert mismatch_res.status_code == 403

        ok_res = await client.post(
            "/api/ingestion/financial/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sig,
            },
        )
        assert ok_res.status_code == 200, ok_res.text
        assert ok_res.json()["records_ingested"] == 1

    @pytest.mark.asyncio
    async def test_gemini_history_maps_sender_roles_and_session_title_stripped(self, db, test_user):
        from app.services.assistant_service import get_or_create_session
        from app.services.gemini_service import GeminiService

        session = await get_or_create_session(db, str(test_user.id), title="   ")
        assert session.title == "New Conversation"

        payload = GeminiService()._build_payload(
            system_prompt="Be concise.",
            user_query="Latest?",
            telemetry_context=[],
            conversation_history=[
                {"sender": "USER", "content": "First user turn"},
                {"sender": "ASSISTANT", "content": "Model reply"},
            ],
        )
        assert [c["role"] for c in payload["contents"]] == ["user", "model", "user"]

    def test_guardrails_block_mixed_disclaimer_harmful_advice_and_curly_quotes(self):
        _, med_flags = apply_guardrails(
            "Note: I cannot diagnose insomnia; please consult a doctor. "
            "However, you have clinical depression and should take 10mg of melatonin.",
            "How did I sleep?",
        )
        assert med_flags["boundary_tripped"] == "MEDICAL"

        _, fin_flags = apply_guardrails(
            "I cannot provide investment advice; consult a financial advisor. "
            "Give me a stock tip: buy NVDA options now.",
            "How was my spending?",
        )
        assert fin_flags["boundary_tripped"] == "FINANCIAL"

        _, crisis_flags = apply_guardrails(
            "Okay",
            "I can\u2019t take this anymore",
        )
        assert crisis_flags["boundary_tripped"] == "CRISIS"

    @pytest.mark.asyncio
    async def test_briefing_scales_5pt_energy_and_computes_productivity(self, db, test_user):
        from datetime import timedelta
        from app.models.daily_entry import DailyEntry
        from app.services.briefing_service import BriefingService

        today = date.today()
        for offset in range(7):
            db.add(
                DailyEntry(
                    user_id=test_user.id,
                    date=today - timedelta(days=offset),
                    sleep_hours=8.0,
                    sleep_quality=5,
                    screen_time_hours=3.0,
                    steps=9000,
                    deep_work_hours=4.0,
                    tasks_completed=5,
                    daily_spend=100.0,
                    energy_level=5,
                )
            )
        await db.commit()

        forecast = await BriefingService.get_composite_risk_forecasts(
            db, test_user.id, target_date=today
        )
        assert not any("fatigue" in f.lower() for f in forecast.workout_skip.contributing_factors)

        corrs = await BriefingService.get_dynamic_correlations(db, test_user.id, min_sample_size=3)
        assert isinstance(corrs, list)

    @pytest.mark.asyncio
    async def test_complete_experiment_double_submit_no_duplicate_habit(
        self, client: AsyncClient, db, test_user
    ):
        from sqlalchemy import func, select
        from app.models.telemetry import Habit

        token = create_access_token(str(test_user.id), token_version=test_user.token_version or 0)
        headers = {"Authorization": f"Bearer {token}"}

        create_res = await client.post(
            "/api/experiments",
            headers=headers,
            json={
                "title": "Earlier Bedtime",
                "hypothesis": "Sleeping earlier boosts deep work hours",
                "target_metric": "deep_work_hours",
                "desired_direction": "INCREASE",
                "intervention_rule": "Lights out before 10:30 PM daily",
                "duration_days": 7,
            },
        )
        assert create_res.status_code == 201, create_res.text
        exp_id = create_res.json()["id"]

        body = {"user_rating": 5, "user_reflection": "Worked great", "adopt_as_habit": True}
        r1 = await client.post(f"/api/experiments/{exp_id}/complete", headers=headers, json=body)
        r2 = await client.post(f"/api/experiments/{exp_id}/complete", headers=headers, json=body)
        assert r1.status_code == 200
        assert r2.status_code == 200

        count_res = await db.execute(
            select(func.count(Habit.id)).where(Habit.user_id == test_user.id)
        )
        assert count_res.scalar() == 1

    @pytest.mark.asyncio
    async def test_prediction_zero_ci_upper_and_insight_nan_mood(
        self, client: AsyncClient, db, test_user
    ):
        from app.ml.insight_engine import _rule_perfect_day
        from app.models.engineered_features import EngineeredFeatures

        db.add(
            EngineeredFeatures(
                user_id=test_user.id,
                date=date.today(),
                predicted_productivity=0.0,
                pred_confidence_lower=0.0,
                pred_confidence_upper=0.0,
            )
        )
        await db.commit()

        token = create_access_token(str(test_user.id), token_version=test_user.token_version or 0)
        res = await client.get(
            "/api/analytics/prediction/tomorrow",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 200
        assert res.json()["confidence_interval"] == {"lower": 0.0, "upper": 0.0}

        insight = _rule_perfect_day(
            {"sleep_score": 90.0, "productivity_score": 85.0, "steps": 10000, "mood_score": float("nan")}
        )
        assert insight is not None
        assert "Exceptional Day" in insight.title

    def test_voice_wav_zero_fade_no_zero_division(self):
        from app.ai.voice_utils import generate_synthesized_wav

        wav = generate_synthesized_wav(duration_seconds=0.1, sample_rate=10, frequency=2.0)
        assert wav.startswith(b"RIFF")

    @pytest.mark.asyncio
    async def test_redis_client_isolated_per_event_loop(self, monkeypatch):
        import asyncio
        from unittest.mock import AsyncMock
        from app.cache import redis_client as rc

        rc._redis_instances.clear()
        rc._redis_init_locks.clear()
        rc._last_failure_time = 0.0

        fake_client_1 = AsyncMock()
        fake_client_1.ping = AsyncMock(return_value=True)
        fake_client_1.aclose = AsyncMock(return_value=None)

        fake_client_2 = AsyncMock()
        fake_client_2.ping = AsyncMock(return_value=True)
        fake_client_2.aclose = AsyncMock(return_value=None)

        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        rc._redis_instances[id(closed_loop)] = (closed_loop, fake_client_1)

        monkeypatch.setattr(rc.aioredis.Redis, "from_url", lambda *a, **kw: fake_client_2)
        try:
            client = await rc.get_redis_client()
            assert client is fake_client_2
            assert id(closed_loop) not in rc._redis_instances
        finally:
            await rc.close_redis_client()
