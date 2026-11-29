import uuid
from datetime import datetime, time, timedelta, timezone

from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import RedirectResponse

from core.auth import has_operator_session
from core.db import SessionLocal, utcnow
from modules.agent_activity.models import AGENT_LABELS, RUN_STATUSES
from modules.agent_activity.reporting import recent_runs, summarize_activity

PERIODS = (7, 30, 90)
PAGE_SIZE = 50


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
            report = await summarize_activity(session, start, end, organization_id=organization)
            runs = [] if error else await recent_runs(
                session, start, end, organization_id=organization, status=status,
                offset=offset, limit=PAGE_SIZE + 1, workflow_id=workflow_id,
            )
        response = await self.templates.TemplateResponse(request, "sqladmin/agent_activity.html", {
            "title": "AI Activity",
            "subtitle": "Agent runs and reminder outcomes across schools",
            "periods": PERIODS,
            "days": days,
            "organization_id": organization or "",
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
