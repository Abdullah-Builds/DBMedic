"""Accept a normalized incident and return one bounded investigation."""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException
from langchain_openai import ChatOpenAI
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.concurrency import run_in_threadpool

from ...agents.context import Baseline, DatabaseTarget, WorkloadContext, build_context
from ...agents.graph import (
    InvestigationResult,
    ProviderRateLimit,
    ProviderRejection,
    ProviderRejectionDetail,
    investigate,
    partial_result,
)
from ...agents.nodes.investigate import Ledger
from ...agents.offline import investigate_offline
from ...agents.schemas import Contract, Incident
from ...agents.tools.client import open_tools

router = APIRouter()
logger = logging.getLogger(__name__)
load_dotenv(Path(__file__).resolve().parents[4] / ".env")

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DBMEDIC_")

    target_database: str
    schema_name: str = "public"
    investigation_mode: Literal["groq", "auto", "offline"] = "groq"
    diagnostic_dsn: str = ""
    evidence_url: str = ""
    model: str = ""
    tool_budget: int = Field(default=1, ge=1, le=12)
    deadline_seconds: float = Field(default=60, ge=1, le=120)
    tool_timeout_seconds: float = Field(default=6, gt=0, le=15)


class InvestigationRequest(Contract):
    incident: Incident
    workload: WorkloadContext | None = None
    baseline: Baseline | None = None


class ProviderErrorResponse(Contract):
    detail: ProviderRejectionDetail


def settings() -> Settings:
    try:
        config = Settings()
        if not config.target_database.strip() or not config.schema_name.strip():
            raise ValueError("Incomplete investigation target")
        if config.investigation_mode == "offline":
            return config

        url = urlsplit(config.evidence_url)

        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError("Expected an HTTP evidence API origin")

        if not all(
            value.strip()
            for value in (
                config.diagnostic_dsn,
                config.model,
            )
        ):
            raise ValueError("Incomplete investigation configuration")

        return config

    except (ValueError, ValidationError):
        raise HTTPException(
            status_code=503,
            detail="Investigation is not configured",
        ) from None


def chat_model(config: Annotated[Settings, Depends(settings)]):
    if config.investigation_mode == "offline":
        return None

    groq_api_key = os.getenv("GROQ_API_KEY")

    if not groq_api_key:
        raise HTTPException(
            status_code=503,
            detail="Investigation Groq API is not configured",
        )

    return ChatOpenAI(
        model=config.model,
        api_key=groq_api_key,
        base_url=GROQ_BASE_URL,
        timeout=config.deadline_seconds,
        # Let a 429 reach the fallback before SDK backoff exhausts the deadline.
        max_retries=0 if config.investigation_mode == "auto" else 2,
        max_tokens=1200,
    )


@router.post(
    "/api/v1/investigations",
    response_model=InvestigationResult,
    responses={502: {"model": ProviderErrorResponse, "description": "Groq rejected the model request"}},
)
async def run_investigation(
    body: InvestigationRequest,
    config: Annotated[Settings, Depends(settings)],
    model: Annotated[ChatOpenAI | None, Depends(chat_model)],
) -> InvestigationResult:
    incident = body.incident

    try:
        context = build_context(
            incident,
            targets={
                config.target_database: DatabaseTarget(schema_name=config.schema_name)
            },
            workload=body.workload,
            baseline=body.baseline,
        )

    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    # Restrict historical searches to the incident and nearby context,
    # including a margin for Elasticsearch timestamp precision
    # and delayed symptom onset.
    now = datetime.now(UTC)

    if incident.window.start > now:
        raise HTTPException(
            status_code=422,
            detail="Incident starts in the future",
        )

    ledger = Ledger()
    investigation_id = str(uuid4())
    if config.investigation_mode == "offline":
        return await run_in_threadpool(
            investigate_offline, incident, investigation_id, ledger,
        )

    end = min(
        now,
        (incident.window.end or now) + timedelta(seconds=30),
    )

    start = max(
        incident.window.start - timedelta(seconds=30),
        end - timedelta(hours=24),
    )

    environments = {
        "monitoring": {
            "DBMEDIC_EVIDENCE_URL": config.evidence_url,
            "DBMEDIC_TARGET_DATABASE": config.target_database,
            "DBMEDIC_WINDOW_START": start.isoformat(),
            "DBMEDIC_WINDOW_END": end.isoformat(),
        },
        "postgres": {
            "DBMEDIC_DIAGNOSTIC_DSN": config.diagnostic_dsn,
            "DBMEDIC_TARGET_DATABASE": config.target_database,
            "DBMEDIC_SCHEMA": config.schema_name,
        },
    }

    started = False
    rejection = None
    rate_limit = None

    try:
        async with asyncio.timeout(config.deadline_seconds):
            async with open_tools(
                config.target_database,
                environments,
            ) as tools:
                started = True

                try:
                    return await investigate(
                        context,
                        model,
                        tools,
                        ledger,
                        investigation_id=investigation_id,
                        budget=config.tool_budget,
                        tool_timeout=config.tool_timeout_seconds,
                    )
                except ProviderRejection as exc:
                    # Capture before MCP's async task groups can wrap the exception.
                    rejection = exc.detail
                except ProviderRateLimit as exc:
                    rate_limit = str(exc)

    except Exception as exc:  # noqa: BLE001
        if rejection is not None or rate_limit is not None:
            logger.warning("MCP cleanup failed after a provider error for investigation %s", investigation_id)
        else:
            return interrupted_investigation(exc, started, incident.incident_id, investigation_id, ledger)

    if rate_limit is not None:
        if config.investigation_mode == "auto":
            return await run_in_threadpool(
                investigate_offline, incident, investigation_id, ledger, rate_limited=True,
            )
        return partial_result(incident.incident_id, investigation_id, ledger, rate_limit)

    logger.warning(
        "Groq rejected investigation %s during %s (status=%s code=%s param=%s request_id=%s)",
        rejection.investigation_id, rejection.stage, rejection.upstream_status,
        rejection.provider_code, rejection.rejected_parameter, rejection.request_id,
    )
    raise HTTPException(status_code=502, detail=rejection.model_dump(exclude_none=True))


def interrupted_investigation(exc, started, incident_id, investigation_id, ledger):
    logger.warning(
        "Investigation %s interrupted by %s",
        investigation_id,
        type(exc).__name__,
    )

    if not started:
        raise HTTPException(
            status_code=503,
            detail="Diagnostic MCP tools could not start",
        ) from None

    reason = (
        "The investigation deadline was reached."
        if isinstance(exc, TimeoutError)
        else "Diagnostic evidence collection was interrupted."
    )

    return partial_result(
        incident_id,
        investigation_id,
        ledger,
        reason,
    )
