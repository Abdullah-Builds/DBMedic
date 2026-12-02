"""Reason over observations and record bounded MCP tool calls."""

import asyncio
import json
import logging
from time import monotonic
from typing import TypedDict

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from ..schemas import Contract
from ..tools.common import ToolObservation

logger = logging.getLogger(__name__)


class TraceEntry(Contract):
    tool: str
    arguments: dict[str, str | int | None]
    outcome: str
    latency_ms: int
    evidence_id: str | None = None


class RunState(TypedDict):
    messages: list[BaseMessage]
    remaining: int
    stop: str | None


class Ledger:
    def __init__(self, on_event=None):
        self.on_event = on_event
        self.evidence: dict[str, ToolObservation] = {}
        self.trace: list[TraceEntry] = []
        self.seen: set[str] = set()
        # Set when the run broke, as opposed to a model choosing to report partial findings.
        self.failure: str | None = None

    def emit(self, event: str, **fields):
        if self.on_event is not None:
            self.on_event({"type": event, **fields})

    def add_evidence(self, observation: ToolObservation) -> str:
        evidence_id = f"ev-{len(self.evidence) + 1}"
        self.evidence[evidence_id] = observation
        return evidence_id

    def start(self, tool: str, arguments: dict):
        # A call's position in the trace identifies it, since calls run one at a time.
        self.emit("tool_started", index=len(self.trace), tool=tool, arguments=arguments)

    def record(self, entry: TraceEntry):
        self.trace.append(entry)
        self.emit("tool_finished", index=len(self.trace) - 1, entry=entry.model_dump(mode="json"))


def reasoning_node(model, ledger):
    def record_rejected(calls, outcome):
        for call in calls:
            ledger.record(TraceEntry(
                tool=(call.get("name") or "unknown")[:100], arguments={}, outcome=outcome, latency_ms=0,
            ))

    async def reason(state: RunState):
        response = await model.ainvoke(state["messages"])
        if not isinstance(response, AIMessage) or response.invalid_tool_calls:
            if isinstance(response, AIMessage):
                record_rejected(response.invalid_tool_calls, "invalid")
                record_rejected(response.tool_calls, "policy_rejected")
            return {"stop": "The model returned an invalid diagnostic action."}
        if len(response.tool_calls) > 1:
            record_rejected(response.tool_calls, "policy_rejected")
            return {"stop": "The model requested more than one diagnostic action in a turn."}
        if not response.tool_calls:
            return {"stop": "The model finished collecting evidence."}
        return {"messages": [*state["messages"], response]}

    return reason


def tools_node(tools, ledger, timeout):
    async def collect(state: RunState):
        call = state["messages"][-1].tool_calls[0]
        name, args = call["name"], call["args"]
        # Keep only known scalar filters in the trace, and omit lookup values.
        allowed = {"limit", "level", "dataset", "relation"}
        sanitized = {
            key: value[:80] if isinstance(value, str) else value
            for key, value in args.items()
            if key in allowed and (value is None or type(value) in (str, int))
        }
        signature = json.dumps([name, args], sort_keys=True)
        started = monotonic()
        ledger.start(name[:100], sanitized)
        evidence_id = None
        stop = None
        outcome = "unavailable"
        payload = {"error": "The diagnostic observation is unavailable."}
        if signature in ledger.seen:
            outcome = "repeated"
            stop = "A diagnostic call was repeated without changing its arguments."
        elif name in tools.sessions:
            ledger.seen.add(signature)
            try:
                async with asyncio.timeout(timeout):
                    observation = await tools.call(name, args)
                if len(observation.model_dump_json()) > 32_000:
                    raise ValueError("Observation exceeds the size limit")
            except asyncio.CancelledError:
                # The investigation ran out of time. Keep the unfinished call in the trace.
                ledger.record(TraceEntry(
                    tool=name[:100], arguments=sanitized, outcome="interrupted",
                    latency_ms=int((monotonic() - started) * 1000),
                ))
                raise
            except Exception as exc:  # noqa: BLE001 - MCP failures are returned as unavailable observations.
                logger.warning("MCP tool %s failed with %s", name, type(exc).__name__)
            else:
                outcome = "empty" if observation.data.get("rows") == [] else "ok"
                evidence_id = ledger.add_evidence(observation)
                payload = {"evidence_id": evidence_id, **observation.model_dump(mode="json")}
        else:
            outcome = "rejected"
        ledger.record(TraceEntry(
            tool=name[:100], arguments=sanitized, outcome=outcome,
            latency_ms=int((monotonic() - started) * 1000), evidence_id=evidence_id,
        ))
        remaining = state["remaining"] - 1
        if not remaining and stop is None:
            stop = "The diagnostic call budget was reached."
        return {
            "messages": [*state["messages"], ToolMessage(
                content=json.dumps(payload), tool_call_id=call["id"] or "", name=name,
            )],
            "remaining": remaining,
            "stop": stop,
        }

    return collect
