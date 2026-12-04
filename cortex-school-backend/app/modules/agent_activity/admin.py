import asyncio
import logging
import uuid
from collections import Counter
from datetime import datetime, time, timedelta, timezone

import httpx
from sqladmin import BaseView, expose
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import RedirectResponse
from workos import AsyncWorkOSClient, WorkOSError

from core.auth import has_operator_session
from core.config import settings
from core.db import SessionLocal, utcnow
from modules.agent_activity.models import AGENT_LABELS, RUN_STATUSES
from modules.agent_activity.reporting import recent_runs, summarize_activity
from modules.onboarding.models import SchoolRequest, SchoolRequestStatus
from modules.schools.models import School

PERIODS = (7, 30, 90)
PAGE_SIZE = 50
logger = logging.getLogger(__name__)


async def _load_legacy_school_names(names: dict[str, str | None]) -> None:
    missing = {organization_id for organization_id, name in names.items() if not name}
    if not missing or not settings.WORKOS_API_KEY:
        return

    try:
        async with asyncio.timeout(3), AsyncWorkOSClient(
            api_key=settings.WORKOS_API_KEY,
            base_url=settings.WORKOS_API_BASE_URL,
            request_timeout=3,
            max_retries=0,
        ) as client:
            organizations = await client.organizations.list_organizations(limit=100)
            async for organization in organizations:
                if organization.id in missing and organization.name:
                    names[organization.id] = organization.name
                    missing.remove(organization.id)
                    if not missing:
                        break
    except (TimeoutError, WorkOSError, httpx.HTTPError):
        logger.warning("Some school names could not be loaded from WorkOS")


class AgentActivityAdmin(BaseView):
    name = "AI Activity"
    icon = "fa-solid fa-chart-line"

    @expose("/ai-activity", methods=["GET"], identity="agent_activity")
    async def agent_activity(self, request: Request):
        if not has_operator_session(request):
            return RedirectResponse(request.url_for("admin:login"), status_code=302)

        query = request.query_params
        selected_days = query.get("days", "30")
        days = int(selected_days) if selected_days in ("7", "30", "90") else 30
        organization = query.get("organization_id", "").strip()[:255] or None
        status = query.get("status", "")
        if status not in RUN_STATUSES:
            status = ""
        workflow = query.get("workflow_id", "").strip()[:64]
        workflow_id = None
        error = ""
        if workflow:
            try:
                workflow_id = uuid.UUID(workflow)
            except ValueError:
                error = "Enter a valid workflow ID."
        try:
            offset = max(0, int(query.get("offset", "0")))
        except ValueError:
            offset = 0

        end = utcnow()
        start = datetime.combine(end.date() - timedelta(days=days - 1), time.min, tzinfo=timezone.utc)
        async with SessionLocal() as session:
            school_rows = await session.execute(
                select(School.organization_id, SchoolRequest.school_name).outerjoin(
                    SchoolRequest,
                    (SchoolRequest.organization_id == School.organization_id)
                    & (SchoolRequest.status == SchoolRequestStatus.APPROVED),
                )
            )
            school_names = dict(school_rows.tuples().all())
            report = await summarize_activity(session, start, end, organization_id=organization)
            runs = [] if error else await recent_runs(
                session, start, end, organization_id=organization, status=status,
                offset=offset, limit=PAGE_SIZE + 1, workflow_id=workflow_id,
            )
        await _load_legacy_school_names(school_names)
        ordered_schools = sorted(
            ((organization_id, name or organization_id) for organization_id, name in school_names.items()),
            key=lambda school: (school[1].casefold(), school[0]),
        )
        name_counts = Counter(name.casefold() for _, name in ordered_schools)
        schools = {
            organization_id: f"{name} ({organization_id})" if name_counts[name.casefold()] > 1 else name
            for organization_id, name in ordered_schools
        }
        response = await self.templates.TemplateResponse(request, "sqladmin/agent_activity.html", {
            "title": "AI Activity",
            "subtitle": "Agent runs and reminder outcomes across schools",
            "periods": PERIODS,
            "days": days,
            "organization_id": organization or "",
            "schools": schools,
            "workflow_id": workflow,
            "error": error,
            "status": status,
            "status_labels": {"succeeded": "Succeeded", "failed": "Failed", "timed_out": "Timed out"},
            "agent_labels": AGENT_LABELS,
            "report": report,
            "runs": runs[:PAGE_SIZE],
            "previous": max(0, offset - PAGE_SIZE) if offset else None,
            "next": offset + PAGE_SIZE if len(runs) > PAGE_SIZE else None,
            "utc": timezone.utc,
        }, status_code=400 if error else 200)
        response.headers["Cache-Control"] = "no-store"
        return response
