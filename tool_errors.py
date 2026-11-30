"""Per-run tool error tracking.

Domain tools often convert exceptions into a normal ``ToolResult`` so the
model can explain what happened. That is useful for the model, but it also
means the engine records the call as successful: a weak model can ignore the
error text and answer as if everything worked (e.g. "property registered" when
the registration image failed).

Tools call :func:`record_tool_error` when they hit a real failure. The harness
guard in ``harness_guard.py`` consumes the first error after the agent run and
replaces the assistant response with it, so the user always sees the failure
instead of a fabricated success.

The state is thread-local on purpose: ``Harness.run`` and the Agno tool calls
execute in the same worker thread (``asyncio.to_thread`` + Agno's
``asyncio.run``), so no cross-thread locking or persistence is needed.
"""

from __future__ import annotations

import threading
from typing import Optional

_state = threading.local()


def reset_tool_error() -> None:
    """Clear the error slot before a new agent run."""
    _state.error = None


def record_tool_error(message: str) -> None:
    """Remember the first real tool failure of the current run."""
    if not message:
        return
    if getattr(_state, "error", None) is None:
        _state.error = message


def consume_tool_error() -> Optional[str]:
    """Return (and clear) the recorded error, if any."""
    error = getattr(_state, "error", None)
    _state.error = None
    return error
