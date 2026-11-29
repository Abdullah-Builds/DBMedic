"""Discover approved MCP tools and adapt their schemas for the chat model."""

import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .common import ToolObservation

ROOT = Path(__file__).resolve().parents[4]
TOOLS = {
    "monitoring": {"search_logs", "search_events"},
    "postgres": {"database_overview", "active_queries", "lock_waits", "list_indexes", "explain_lookup"},
}


class DiagnosticTools:
    def __init__(self, database):
        self.database = database
        self.definitions = []
        self.sessions = {}

    async def call(self, name, arguments):
        result = await self.sessions[name].call_tool(name, arguments)
        if result.isError or result.structuredContent is None:
            raise RuntimeError("MCP observation unavailable")
        observation = ToolObservation.model_validate(result.structuredContent)
        source = "elasticsearch" if name in TOOLS["monitoring"] else "postgresql"
        if observation.target != self.database or observation.source != source:
            raise ValueError("MCP observation scope mismatch")
        return observation


@asynccontextmanager
async def open_tools(database, environments):
    tools = DiagnosticTools(database)
    async with AsyncExitStack() as stack:
        for server, allowed in TOOLS.items():
            streams = await stack.enter_async_context(stdio_client(StdioServerParameters(
                command=sys.executable, args=["-m", f"src.dbmedic.agents.tools.{server}"],
                cwd=ROOT, env=environments[server],
            )))
            session = await stack.enter_async_context(ClientSession(*streams))
            await session.initialize()
            discovered = await session.list_tools()
            if not allowed <= {tool.name for tool in discovered.tools}:
                raise RuntimeError("Required diagnostic MCP tools are unavailable")
            for tool in discovered.tools:
                if tool.name in allowed:
                    tools.sessions[tool.name] = session
                    tools.definitions.append({"type": "function", "function": {
                        "name": tool.name, "description": tool.description or "",
                        "parameters": tool.inputSchema,
                    }})
        yield tools
