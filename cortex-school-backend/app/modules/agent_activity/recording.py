import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from time import monotonic

from fastapi import HTTPException
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from ai.llm import LLMNotConfiguredError, LLMProviderError
from core.config import settings
from core.db import SessionLocal, utcnow
from modules.agent_activity.models import AgentName, AgentRun, RunStatus

logger = logging.getLogger(__name__)


def _token_count(value):
    return value if type(value) is int and 0 <= value < 10**12 else None


def _cost(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and 0 <= amount < 10**8 else None


@dataclass
class AgentMeasurement:
    provider: str
    model: str | None
    error_code: str | None = None
    responses: int = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    cost_usd: Decimal | None = Decimal(0)

    def observe(self, response):
        self.responses += 1
        usage = getattr(response, "usage_metadata", None)
        usage = usage if isinstance(usage, dict) else {}
        metadata = getattr(response, "response_metadata", None)
        raw_usage = metadata.get("token_usage") if isinstance(metadata, dict) else None
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        tokens_in = _token_count(usage.get("input_tokens", raw_usage.get("prompt_tokens")))
        tokens_out = _token_count(usage.get("output_tokens", raw_usage.get("completion_tokens")))
        cost = _cost(raw_usage.get("cost")) if self.provider == "openrouter" else None
        # Report a run's usage only when each of its model responses supplies it.
        self.input_tokens = self.input_tokens + tokens_in if self.input_tokens is not None and tokens_in is not None else None
        self.output_tokens = self.output_tokens + tokens_out if self.output_tokens is not None and tokens_out is not None else None
        self.cost_usd = self.cost_usd + cost if self.cost_usd is not None and cost is not None else None


def _failure(exc: Exception) -> tuple[RunStatus, str]:
    if isinstance(exc, (TimeoutError, APITimeoutError)):
        return "timed_out", "timeout"
    if isinstance(exc, LLMNotConfiguredError):
        return "failed", "not_configured"
    if isinstance(exc, (LLMProviderError, APIStatusError)):
        if exc.status_code == 504:
            return "timed_out", "timeout"
        if exc.status_code == 429:
            return "failed", "rate_limited"
    if isinstance(exc, (APIConnectionError, APIStatusError)):
        return "failed", "provider_error"
    if isinstance(exc, HTTPException):
        return "failed", "school_data_unavailable"
    if isinstance(exc, ValidationError):
        return "failed", "invalid_response"
    if isinstance(exc, LLMProviderError):
        return "failed", "assistant_error"
    return "failed", "internal_error"


@asynccontextmanager
async def measure_agent_run(
    organization_id: str, agent: AgentName, *, enabled=True, workflow_id: uuid.UUID | None = None,
):
    llm = settings.llm
    use_router = bool(llm.OPENROUTER_API_KEY)
    measurement = AgentMeasurement(
        provider="openrouter" if use_router else "openai",
        model=(llm.OPENROUTER_MODEL if use_router else llm.OPENAI_MODEL)[:255] or None,
    )
    started_at, clock = utcnow(), monotonic()
    status: RunStatus = "succeeded"
    try:
        yield measurement
    except asyncio.CancelledError:
        status = "failed"
        measurement.error_code = "cancelled"
        raise
    except Exception as exc:
        status, code = _failure(exc)
        measurement.error_code = measurement.error_code or code
        raise
    finally:
        if enabled:
            duration_ms = round((monotonic() - clock) * 1000)
            try:
                # The tool session may be read-only or rolled back by the caller.
                async with asyncio.timeout(2), SessionLocal.begin() as session:
                    session.add(AgentRun(
                        organization_id=organization_id,
                        agent=agent,
                        workflow_id=workflow_id,
                        provider=measurement.provider,
                        model=measurement.model,
                        status=status,
                        error_code=measurement.error_code,
                        started_at=started_at,
                        duration_ms=duration_ms,
                        input_tokens=measurement.input_tokens if measurement.responses else None,
                        output_tokens=measurement.output_tokens if measurement.responses else None,
                        cost_usd=measurement.cost_usd if measurement.responses else None,
                    ))
            except (SQLAlchemyError, TimeoutError):
                logger.warning("agent_run_measurement_unavailable", extra={"agent": agent})
