"""Exercise error diagnostics through MCP, including caught partial failures."""
import asyncio
import json

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from onshape_native import server
from onshape_native.client import OnshapeError
from onshape_native.diagnostics import DiagnosticFastMCP, ERROR_GUIDANCE


async def invoke(mcp, name, arguments=None):
    handler = mcp._mcp_server.request_handlers[CallToolRequest]
    result = await handler(CallToolRequest(
        method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments or {})))
    return result.root


@pytest.mark.parametrize("error_type", [OnshapeError, RuntimeError])
async def test_mcp_failure_has_inline_trace_and_guidance_without_replay(error_type):
    mcp = DiagnosticFastMCP("diagnostic-test")
    calls = []

    @mcp.tool(structured_output=False)
    async def failing_write(payload: str) -> str:
        calls.append(payload)
        raise error_type("Synthetic failure; inspect state before retrying.")

    result = await invoke(mcp, "failing_write", {"payload": "private-input-must-not-appear"})
    text = result.content[0].text
    assert result.isError
    assert "Synthetic failure" in text
    assert "failing_write" in text and "test_error_diagnostics.py:" in text
    assert f"({error_type.__name__})" in text
    assert text.count("Trace ") == 1
    assert ERROR_GUIDANCE in text
    assert "private-input-must-not-appear" not in text
    assert str(__file__) not in text  # no absolute filesystem path
    assert calls == ["private-input-must-not-appear"]


async def test_caught_partial_failure_keeps_completed_work_and_trace():
    mcp = DiagnosticFastMCP("diagnostic-test")
    caught = []

    @mcp.tool(structured_output=False)
    async def partial_write() -> str:
        try:
            raise OnshapeError("Verification failed", status=503, response_excerpt="upstream")
        except OnshapeError as error:
            caught.append(error)
            return json.dumps({"completed": ["saved-feature"], "verified": False, "error": str(error)})

    result = await invoke(mcp, "partial_write")
    data = json.loads(result.content[0].text)
    assert data["completed"] == ["saved-feature"] and data["verified"] is False
    assert caught[0].trace_id in data["error"]
    assert "partial_write" in data["error"] and ERROR_GUIDANCE in data["error"]
    assert caught[0].status == 503 and caught[0].response_excerpt == "upstream"
    assert str(caught[0]).count(caught[0].trace_id) == 1


def test_trace_is_bounded_and_does_not_copy_locals_or_source():
    def recurse(depth):
        private_local = "private-local-must-not-appear"
        if depth:
            return recurse(depth - 1)
        raise OnshapeError("Synthetic failure")

    with pytest.raises(OnshapeError) as caught:
        recurse(40)
    text = str(caught.value)
    assert text.count(" in recurse") <= 12
    assert "private-local-must-not-appear" not in text
    assert "raise OnshapeError" not in text


async def test_success_and_cancellation_are_not_reported_as_bugs():
    mcp = DiagnosticFastMCP("diagnostic-test")

    @mcp.tool(structured_output=False)
    def success() -> str:
        return '{"verified":true}'

    @mcp.tool(structured_output=False)
    async def cancelled() -> str:
        raise asyncio.CancelledError()

    result = await invoke(mcp, "success")
    assert not result.isError and result.content[0].text == '{"verified":true}'
    with pytest.raises(asyncio.CancelledError):
        await invoke(mcp, "cancelled")


async def test_production_server_uses_diagnostics_for_a_local_failure():
    result = await invoke(server.mcp, "resolve_target", {"url": "https://example.invalid/model"})
    assert result.isError
    assert "Trace " in result.content[0].text
    assert ERROR_GUIDANCE in result.content[0].text
