"""Install the deterministic tool-error guard on the Semente harness.

The Semente WhatsApp path calls ``Harness.run`` synchronously inside
``asyncio.to_thread``. Domain tools run in that same thread, so a
thread-local error slot is enough to carry a failure from a tool to the
harness response.

Without this guard, tools that return ``ToolResult(content="Erro ...")`` are
seen by Agno as successful calls; a weak model can ignore the error and answer
with a fabricated success (the production "Fazenda Tailândia cadastrada com
sucesso!" case). The guard replaces the final content with the recorded error,
so the user receives the failure and no misleading media.
"""

from __future__ import annotations

import dataclasses

from tool_errors import consume_tool_error, reset_tool_error

_INSTALLED_ATTR = "_pasto_legal_error_guard"


def _replace_persisted_response(self, user_id, session_id, error: str) -> None:
    """Keep the stored history consistent with the error shown to the user.

    ``Harness.run`` persists the turn before this wrapper can replace the
    model's (possibly fabricated) success text. Rewrite the last assistant
    entry so the next turn does not see the false success in its history.
    """
    store = getattr(self, "store", None)
    if store is None or not user_id or not session_id:
        return

    try:
        loaded = store.get(user_id, session_id)
        if not loaded:
            return

        runs = loaded.get("runs") or []
        if runs:
            runs[-1]["assistant"] = error

        state = loaded.get("session_state") or {}
        recent_runs = state.get("recent_agent_runs") or []
        if recent_runs:
            recent_runs[-1]["assistant"] = error

        store.save(
            user_id,
            session_id,
            state,
            runs,
            loaded.get("interaction_assessment"),
        )
    except Exception:
        # Never mask the original tool failure because history repair failed.
        pass


def install_harness_error_guard() -> None:
    """Patch ``Harness.run`` once, idempotently."""
    from semente.core.harness import Harness

    if getattr(Harness, _INSTALLED_ATTR, False):
        return

    original_run = Harness.run

    def run(self, *args, **kwargs):
        reset_tool_error()
        response = original_run(self, *args, **kwargs)
        error = consume_tool_error()
        if error:
            _replace_persisted_response(
                self, kwargs.get("user_id"), kwargs.get("session_id"), error
            )
            try:
                return dataclasses.replace(
                    response,
                    content=error,
                    images=None,
                    videos=None,
                    audio=None,
                    files=None,
                    success=False,
                )
            except TypeError:  # pragma: no cover - defensive for non-dataclass outputs
                response.content = error
                return response
        return response

    run.__name__ = "run"
    run.__doc__ = original_run.__doc__
    Harness.run = run
    setattr(Harness, _INSTALLED_ATTR, True)
