"""Shared stateless MCP HTTP checks for both authentication boundaries."""

from aiohttp import web

from .protocol import Protocol, error_response, http_metadata_error

MAX_REQUEST = 64 * 1024
CATALOG_HEADER = "X-Switchboard-Catalog"


async def parse(request):
    from .server import load_json

    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="Expected application/json")
    try:
        return load_json(await request.read())
    except (ValueError, UnicodeError, RecursionError):
        raise web.HTTPBadRequest(text="Invalid JSON") from None


async def mcp_response(core, request, client):
    protocol = Protocol(core)
    accept = {v.strip().split(";")[0] for v in request.headers.get("Accept", "").split(",")}
    if not {"application/json", "text/event-stream"} <= accept:
        return web.json_response({"error": "Accept JSON and text/event-stream"}, status=406)
    try:
        message = await parse(request)
    except web.HTTPBadRequest:
        return web.json_response(
            error_response(
                -32700,
                "Parse error",
                protocol_version=request.headers.get("MCP-Protocol-Version", "2025-03-26"),
            ),
            status=400,
        )
    metadata_error = http_metadata_error(message, request.headers)
    if metadata_error:
        return web.json_response(metadata_error, status=400)
    result = await protocol.handle(message, client, request.headers.get("MCP-Protocol-Version"))
    if result is None:
        return web.Response(status=202)
    code = result.get("error", {}).get("code")
    status = 404 if code == -32601 else 400 if code in (-32022, -32020, -32600) else 200
    response = web.json_response(result, status=status)
    response.headers[CATALOG_HEADER] = core.catalog_version
    return response
