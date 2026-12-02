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
from langchain_core.language_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI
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
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DBMEDIC_")

    target_database: str
    schema_name: str = "public"
    investigation_mode: Literal["groq", "auto", "offline"] = "groq"
    diagnostic_dsn: str = ""
    evidence_url: str = ""
    model: str = ""
    gemini_model: str = "gemini-3.8-flash"
    openrouter_model: str = "nvidia/nemotron-3.5-super-vl:free"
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


def model_chain(
    config: Annotated[Settings, Depends(settings)],
    groq: Annotated[ChatOpenAI | None, Depends(chat_model)],
) -> list[tuple[str, BaseChatModel]]:
    """List the providers to try, in order. Only auto mode goes past Groq."""
    chain = [("Groq", groq)] if groq is not None else []
    gemini_key = os.getenv("GEMINI_API_KEY")
    if config.investigation_mode == "auto" and gemini_key:
        chain.append(("Gemini", ChatGoogleGenerativeAI(
            model=config.gemini_model,
            google_api_key=gemini_key,
            timeout=config.deadline_seconds,
            max_retries=1,
            max_output_tokens=8192,
        )))
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    if config.investigation_mode == "auto" and openrouter_key:
        chain.append(("OpenRouter", ChatOpenAI(
            model=config.openrouter_model,
            api_key=openrouter_key,
            base_url=OPENROUTER_BASE_URL,
            timeout=config.deadline_seconds,
            max_retries=1,
            max_tokens=8192,
        )))
    return chain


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


async def execute(context, environments, config, models, ledger) -> InvestigationResult:
    """Run live. In auto mode, try each provider in turn, then replay recorded measurements."""
    if config.investigation_mode == "groq":
        return await execute_live(context, environments, config, *models[0], ledger, config.deadline_seconds)

    failures = []
    if config.investigation_mode == "auto":
        if not models:
            failures.append("No model API key is configured.")
        clock = asyncio.get_running_loop().time
        deadline = clock() + config.deadline_seconds
        for position, (provider, model) in enumerate(models):
            # Share the time left, so a slow provider cannot use up the next one's turn.
            seconds = (deadline - clock()) / (len(models) - position)
            # A new model has not seen earlier calls, so it may repeat them.
            ledger.seen.clear()
            ledger.failure = None
            try:
                result = await execute_live(context, environments, config, provider, model, ledger, seconds)
                if ledger.failure is None:
                    if failures:
                        reason = " ".join([*failures, f"Switched to {provider}.", result.completion_reason])
                        result = result.model_copy(update={"completion_reason": reason})
                    return result
                failures.append(ledger.failure)
            except HTTPException as exc:
                detail = exc.detail
                failures.append(detail["message"] if isinstance(detail, dict) else f"{detail}.")
                if exc.status_code == 503:
                    break  # The diagnostic tools are down, so another model would fail too.
            except Exception:
                logger.exception("Live investigation with %s failed unexpectedly", provider)
                failures.append(f"The live investigation with {provider} failed.")
        logger.warning(
            "Investigation for %s fell back to offline replay: %s", context.incident.incident_id, " ".join(failures),
        )
    return await investigate_offline(context.incident, str(uuid4()), ledger, failure=" ".join(failures) or None)


async def execute_live(context, environments, config, provider, model, ledger, seconds) -> InvestigationResult:
    incident = context.incident
    investigation_id = str(uuid4())
    # Hold back part of the deadline so collected evidence still gets a report.
    deadline = asyncio.get_running_loop().time() + seconds
    collect_until = deadline - min(20, seconds / 4)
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
                        provider=provider,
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
        "%s rejected investigation %s during %s (status=%s code=%s param=%s request_id=%s)",
        provider, rejection.investigation_id, rejection.stage, rejection.upstream_status,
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
    models: Annotated[list, Depends(model_chain)],
) -> InvestigationResult:
    return await execute(*prepared, config, models, Ledger())


@router.post(
    "/api/v1/investigations/stream",
    response_class=StreamingResponse,
    responses={200: {"content": {"application/x-ndjson": {}}, "description": "Progress events, then a result or error"}},
)
async def stream_investigation(
    prepared: Prepared,
    config: Annotated[Settings, Depends(settings)],
    models: Annotated[list, Depends(model_chain)],
) -> StreamingResponse:
    """Report each tool call as it happens. The last line is a result or an error."""
    return StreamingResponse(
        progress_lines(prepared, config, models),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def progress_lines(prepared, config, models):
    queue = asyncio.Queue()

    async def work():
        # MCP sessions must open and close in one task, so the whole run stays here.
        try:
            result = await execute(*prepared, config, models, Ledger(queue.put_nowait))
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
