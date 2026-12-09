"""``/api/mcp``: the Device Builder MCP endpoint, tools over the WS command table."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiohttp import web

from ...constants import __version__
from ...helpers.auth import reject_untrusted_browser_request
from ...mcp import McpServer
from . import device_logs  # noqa: F401  # registers get_logs
from .tools import TOOLS

if TYPE_CHECKING:
    from ...device_builder import DeviceBuilder

MCP_PATH = "/api/mcp"
SERVER_NAME = "ESPHome Device Builder"

_SERVER: McpServer[DeviceBuilder] = McpServer(SERVER_NAME, __version__, TOOLS)


def create_mcp_routes() -> web.RouteTableDef:
    """Create the ``/api/mcp`` route table: POST only, with an explicit GET 405."""
    routes = web.RouteTableDef()
    routes.post(MCP_PATH)(handle_post)

    # The SPA catch-all would otherwise serve index.html for GET.
    @routes.get(MCP_PATH)
    async def mcp_get(_request: web.Request) -> web.Response:
        return web.Response(status=405, headers={"Allow": "POST"})

    return routes


async def handle_post(request: web.Request) -> web.Response:
    """Apply the ``/ws`` Origin/Host gate, then answer the JSON-RPC request."""
    # cors_middleware runs after the handler, so it cannot stop a cross-origin write.
    if (rejected := reject_untrusted_browser_request(request)) is not None:
        return rejected
    return await _SERVER.handle(request.app["device_builder"], request)
