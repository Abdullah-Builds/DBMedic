"""Accept a normalized incident and return one bounded investigation."""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from langchain_openai import ChatOpenAI
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.concurrency import run_in_threadpool

from ...agents.context import Baseline, DatabaseTarget, WorkloadContext, build_context
from ...agents.graph import (
    InvestigationResult,
    ProviderRejection,
    ProviderRejectionDetail,
    investigate,
    partial_result,
)
from ...agents.nodes.investigate import Ledger
from ...agents.offline import investigate_offline
from ...agents.recorded import recorded_observation
from ...agents.schemas import Contract, Incident
from ...agents.tools.client import open_tools

router = APIRouter()
logger = logging.getLogger(__name__)
load_dotenv(Path(__file__).resolve().parents[4] / ".env")

HEARTBEAT_SECONDS = 5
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

    except ValueError as exc:
        # Name the settings only. Their values can contain credentials.
        fields = (
            sorted({".".join(map(str, error["loc"])) for error in exc.errors(include_input=False)})
            if isinstance(exc, ValidationError) else ["required values or evidence_url"]
        )
        logger.warning("Investigation settings are invalid: %s", ", ".join(fields))
        raise HTTPException(
            status_code=503,
            detail="Investigation is not configured",
        ) from None


def chat_model(config: Annotated[Settings, Depends(settings)]):
    if config.investigation_mode == "offline":
        return None

    groq_api_key = os.getenv("GROQ_API_KEY")

    if not groq_api_key:
        if config.investigation_mode == "auto":
            return None
        raise HTTPException(
            status_code=503,
            detail="Investigation Groq API is not configured",
        )

    return ChatOpenAI(
        model=config.model,
        api_key=groq_api_key,
        base_url=GROQ_BASE_URL,
        timeout=config.deadline_seconds,
        # In auto mode, long provider backoff would only delay the offline replay.
        max_retries=1 if config.investigation_mode == "auto" else 4,
        max_tokens=1200,
    )


def prepare(body: InvestigationRequest, config: Annotated[Settings, Depends(settings)]):
    """Validate the request and scope its tools before any work or streaming starts."""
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

    return context, environments


Prepared = Annotated[tuple, Depends(prepare)]


async def execute(context, environments, config, model, ledger) -> InvestigationResult:
    """Run live, and in auto mode finish offline if the live run breaks for any reason."""
    if config.investigation_mode == "groq":
        return await execute_live(context, environments, config, model, ledger)

    failure = None
    if config.investigation_mode == "auto":
        if model is None:
            failure = "The Groq API key is not configured."
        else:
            try:
                result = await execute_live(context, environments, config, model, ledger)
                if ledger.failure is None:
                    return result
                failure = ledger.failure
            except HTTPException as exc:
                detail = exc.detail
                failure = detail["message"] if isinstance(detail, dict) else f"{detail}."
            except Exception:
                logger.exception("Live investigation failed unexpectedly")
                failure = "The live investigation failed."
        logger.warning("Investigation for %s fell back to offline replay: %s", context.incident.incident_id, failure)
    return await investigate_offline(context.incident, str(uuid4()), ledger, failure=failure)


async def execute_live(context, environments, config, model, ledger) -> InvestigationResult:
    incident = context.incident
    investigation_id = str(uuid4())
    # Hold back part of the deadline so collected evidence still gets a report.
    deadline = asyncio.get_running_loop().time() + config.deadline_seconds
    collect_until = deadline - min(20, config.deadline_seconds / 4)
    recorded = await run_in_threadpool(recorded_observation, incident)
    started = False
    rejection = None

    try:
        async with asyncio.timeout_at(deadline):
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
                        recorded=recorded,
                        collect_until=collect_until,
                    )
                except ProviderRejection as exc:
                    # Capture before MCP's async task groups can wrap the exception.
                    rejection = exc.detail

    except Exception as exc:  # noqa: BLE001
        if rejection is not None:
            logger.warning("MCP cleanup failed after provider rejection for investigation %s", investigation_id)
        else:
            return interrupted_investigation(exc, started, incident.incident_id, investigation_id, ledger)

    logger.warning(
        "Groq rejected investigation %s during %s (status=%s code=%s param=%s request_id=%s)",
        rejection.investigation_id, rejection.stage, rejection.upstream_status,
        rejection.provider_code, rejection.rejected_parameter, rejection.request_id,
    )
    raise HTTPException(status_code=502, detail=rejection.model_dump(exclude_none=True))


@router.post(
    "/api/v1/investigations",
    response_model=InvestigationResult,
    responses={502: {"model": ProviderErrorResponse, "description": "Groq rejected the model request"}},
)
async def run_investigation(
    prepared: Prepared,
    config: Annotated[Settings, Depends(settings)],
    model: Annotated[ChatOpenAI | None, Depends(chat_model)],
) -> InvestigationResult:
    return await execute(*prepared, config, model, Ledger())


@router.post(
    "/api/v1/investigations/stream",
    response_class=StreamingResponse,
    responses={200: {"content": {"application/x-ndjson": {}}, "description": "Progress events, then a result or error"}},
)
async def stream_investigation(
    prepared: Prepared,
    config: Annotated[Settings, Depends(settings)],
    model: Annotated[ChatOpenAI | None, Depends(chat_model)],
) -> StreamingResponse:
    """Report each tool call as it happens. The last line is a result or an error."""
    return StreamingResponse(
        progress_lines(prepared, config, model),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def progress_lines(prepared, config, model):
    queue = asyncio.Queue()

    async def work():
        # MCP sessions must open and close in one task, so the whole run stays here.
        try:
            result = await execute(*prepared, config, model, Ledger(queue.put_nowait))
            queue.put_nowait({"type": "result", "result": result.model_dump(mode="json")})
        except HTTPException as exc:
            queue.put_nowait({"type": "error", "status": exc.status_code, "detail": exc.detail})
        except Exception:
            logger.exception("Streamed investigation failed")
            queue.put_nowait({"type": "error", "status": 500, "detail": "The investigation failed"})

    task = asyncio.create_task(work())
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                yield "\n"  # Keeps idle connections open while the model is thinking.
                continue
            yield json.dumps(event) + "\n"
            if event["type"] in {"result", "error"}:
                return
    finally:
        # A browser that leaves must not keep spending model quota.
        task.cancel()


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
