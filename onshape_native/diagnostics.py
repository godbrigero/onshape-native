"""Bounded error traces and recovery guidance for agents using Onshape Native."""
from pathlib import Path
import traceback
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.exceptions import UrlElicitationRequiredError


ERROR_GUIDANCE = (
    "If this failure is unexpected, notify the user now with this trace, the failed "
    "operation, and expected versus observed behavior. Treat it as a suspected bug, "
    "not a confirmed cause. Keep going where safe to find as many distinct bugs as "
    "possible within the requested task: inspect state, use supported alternatives, "
    "and check independent steps. Preserve each distinct trace for the final report, "
    "even if a workaround succeeds. Do not blindly replay uncertain writes, repeat "
    "the same failure without new evidence, bypass backoff, or expand mutation scope. "
    "Stop affected steps when state is uncertain or further work risks damage; "
    "continue independent safe checks. Never include credentials or private payloads "
    "in the user-facing trace."
)


def error_diagnostic(error: Exception, trace_id: str) -> str:
    """Trace locations/types only: no locals, source lines, arguments or payloads."""
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    locations = [f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
                 for frame in frames[-12:]]
    trace = " -> ".join(locations) or "No raised traceback available."
    return (f"\nTrace {trace_id} ({type(error).__name__}): {trace}"
            f"\nAgent action: {ERROR_GUIDANCE}")


class DiagnosticError(Exception):
    """Also retains diagnostics when a workflow catches and returns an error."""

    def __init__(self, message):
        super().__init__(message)
        self.trace_id = uuid4().hex

    def __str__(self):
        return super().__str__() + error_diagnostic(self, self.trace_id)


class DiagnosticFastMCP(FastMCP):
    """Keep MCP failures as errors, with reporting guidance inside the error."""

    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except UrlElicitationRequiredError:
            raise
        except Exception as error:
            # FastMCP wraps tool exceptions with ToolError and retains the cause.
            # OnshapeError already includes a trace, including in partial results.
            cause = error
            seen = set()
            for _ in range(8):
                if isinstance(cause, DiagnosticError):
                    raise error
                seen.add(id(cause))
                if cause.__cause__ is None or id(cause.__cause__) in seen:
                    break
                cause = cause.__cause__
            raise ToolError(str(error) + error_diagnostic(cause, uuid4().hex)) from error
