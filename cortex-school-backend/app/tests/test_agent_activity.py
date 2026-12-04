import base64
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import select

from ai.chat import run as chat
from ai.llm import LLMProviderError
from core.config import settings
from core.db import SessionLocal, utcnow
from main import create_app
from modules.agent_activity.models import AgentRun
from modules.onboarding.models import SchoolRequest, SchoolRequestStatus
from modules.schools.models import Country, School
from test_school_chat import Model, call, user


SCHOOL = "org_activity_school_one"
OTHER = "org_activity_school_two"
OPERATOR = "user_activity_operator"


async def seed_schools(session):
    session.add(Country(code="TN", name="Tunisia", calling_code="+216"))
    await session.flush()
    session.add_all([School(organization_id=org, country_code="TN") for org in (SCHOOL, OTHER)])
    await session.commit()


@pytest.mark.asyncio
async def test_chat_records_reported_usage_and_safe_timeout_status(db_session, monkeypatch):
    await seed_schools(db_session)
    monkeypatch.setattr(settings.llm, "OPENROUTER_API_KEY", "test-only")

    class UsageModel(Model):
        async def ainvoke(self, messages):
            reply = await super().ainvoke(messages)
            reply.usage_metadata = {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
            reply.response_metadata = {"token_usage": {"cost": "0.0012"}}
            return reply

    class TimeoutModel(Model):
        async def ainvoke(self, _messages):
            raise TimeoutError("Private prompt or provider detail")

    async with SessionLocal() as session:
        result = await chat.school_reply(
            session, user("guardian", organization=SCHOOL), "Private input",
            model=UsageModel([call("ChatAnswer", {"reply": "Private output"})]),
        )
        assert result["reply"] == "Private output"
    async with SessionLocal() as session:
        with pytest.raises(LLMProviderError) as error:
            await chat.school_reply(session, user("guardian", organization=SCHOOL), "Try again", model=TimeoutModel([]))
    assert error.value.status_code == 504

    rows = (await db_session.scalars(select(AgentRun).order_by(AgentRun.started_at))).all()
    first, second = rows
    assert (first.agent, first.status, first.provider) == ("school_chat", "succeeded", "openrouter")
    assert (first.input_tokens, first.output_tokens, first.cost_usd) == (10, 3, Decimal("0.0012"))
    assert (second.status, second.error_code, second.cost_usd) == ("timed_out", "timeout", None)
    assert first.organization_id == second.organization_id == SCHOOL
    assert "Private" not in repr(vars(first)) + repr(vars(second))


@pytest.mark.asyncio
async def test_school_analytics_and_operator_view_use_the_correct_school_scope(db_session, monkeypatch):
    await seed_schools(db_session)
    db_session.add(SchoolRequest(
        organization_id=SCHOOL, school_name="Zaytouna School", country_code="TN",
        timezone="Africa/Tunis", requester_user_id="user_requester",
        requester_email="requester@example.org", requester_name="School Requester",
        status=SchoolRequestStatus.APPROVED,
    ))
    now = utcnow()
    workflow_id = uuid.uuid4()
    db_session.add_all([
        AgentRun(organization_id=SCHOOL, agent="school_chat", provider="openrouter", model="chat-test",
                 status="succeeded", started_at=now - timedelta(minutes=1), duration_ms=100,
                 input_tokens=20, output_tokens=5, cost_usd=Decimal("0.02")),
        AgentRun(organization_id=SCHOOL, agent="school_chat", provider="openrouter", model="chat-test",
                 status="timed_out", error_code="timeout", started_at=now - timedelta(minutes=2), duration_ms=300),
        AgentRun(organization_id=SCHOOL, agent="school_chat", provider="openai", status="failed",
                 started_at=now - timedelta(days=8), duration_ms=900),
        AgentRun(organization_id=OTHER, agent="reminder_draft", provider="openai", model="other-school-model",
                 status="failed", error_code="no_matching_policy", started_at=now, duration_ms=800,
                 workflow_id=workflow_id),
        AgentRun(organization_id=OTHER, agent="policy_research", provider="openai", model="research-model",
                 status="succeeded", started_at=now - timedelta(seconds=1), duration_ms=100, workflow_id=workflow_id),
    ])
    await db_session.commit()

    def verify(token):
        return {"sub": "user_school", "org_id": SCHOOL,
                "permissions": ["school:manage"] if token == "admin" else []}

    async def organizations(*, limit):
        assert limit == 100
        yield SimpleNamespace(id="org_without_school", name="External Organization")
        yield SimpleNamespace(id=OTHER, name="Atlas School")

    list_organizations = AsyncMock(side_effect=organizations)

    class FakeWorkOS:
        async def __aenter__(self):
            return SimpleNamespace(organizations=SimpleNamespace(list_organizations=list_organizations))

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr("core.auth.verify_workos_access_token", verify)
    monkeypatch.setattr("modules.agent_activity.admin.AsyncWorkOSClient", lambda **kwargs: FakeWorkOS())
    monkeypatch.setattr(settings, "WORKOS_API_KEY", "test-only-key")
    monkeypatch.setattr(settings, "WORKOS_OPERATOR_USER_IDS", [OPERATOR])
    monkeypatch.setattr(settings, "ADMIN_SESSION_SECRET", "test-only-agent-activity-cookie-key-827e91")
    app = create_app()
    admin = {"Authorization": "Bearer admin"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as client:
        response = await client.get("/api/analytics/", params={"days": 7, "organization_id": OTHER}, headers=admin)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        summary, = response.json()["agent_activity"]["agents"]
        assert summary["agent"] == "school_chat"
        assert (summary["runs"], summary["succeeded"], summary["failed"], summary["timed_out"]) == (2, 1, 0, 1)
        assert (summary["median_ms"], summary["p95_ms"]) == (200, 290)
        assert (summary["input_tokens"], summary["output_tokens"], summary["token_reporting_runs"]) == (20, 5, 1)
        assert Decimal(summary["cost_usd"]) == Decimal("0.02")
        assert (await client.get("/api/analytics/", headers={"Authorization": "Bearer teacher"})).status_code == 403

        path = "/admin/ai-activity"
        assert (await client.get(path, headers=admin)).status_code == 302
        session_data = {"workos_operator": {"user_id": OPERATOR, "expires_at": int(time()) + 60}}
        encoded = base64.b64encode(json.dumps(session_data).encode())
        cookie = TimestampSigner(settings.ADMIN_SESSION_SECRET).sign(encoded).decode()
        client.cookies.set("cortex_operator", cookie)
        overview = await client.get(path, params={"days": 7})
        assert overview.status_code == 200, overview.text
        assert overview.headers["Cache-Control"] == "no-store"
        assert '<option value="" selected>All schools</option>' in overview.text
        atlas = f'<option value="{OTHER}">Atlas School</option>'
        zaytouna = f'<option value="{SCHOOL}">Zaytouna School</option>'
        assert overview.text.index(atlas) < overview.text.index(zaytouna)
        assert "External Organization" not in overview.text
        assert "other-school-model" in overview.text and "chat-test" in overview.text
        assert "No matching policy" in overview.text
        filtered = await client.get(path, params={"days": 7, "organization_id": SCHOOL, "status": "timed_out"})
        assert filtered.status_code == 200, filtered.text
        assert f'<option value="{SCHOOL}" selected>Zaytouna School</option>' in filtered.text
        assert atlas in filtered.text
        assert "other-school-model" not in filtered.text and "Timed out" in filtered.text
        assert "Reminder Draft Agent" not in filtered.text
        assert "chat-test" in filtered.text
        workflow = await client.get(path, params={"workflow_id": str(workflow_id)})
        assert workflow.status_code == 200, workflow.text
        assert "other-school-model" in workflow.text and "research-model" in workflow.text
        assert "chat-test" not in workflow.text
        assert (await client.get(path, params={"workflow_id": "invalid"})).status_code == 400
        assert (await client.post(path)).status_code == 405

        list_organizations.side_effect = httpx.ReadTimeout("WorkOS is unavailable")
        fallback = await client.get(path, params={"organization_id": OTHER})
        assert fallback.status_code == 200, fallback.text
        assert f'<option value="{OTHER}" selected>{OTHER}</option>' in fallback.text
        assert "other-school-model" in fallback.text and "chat-test" not in fallback.text
