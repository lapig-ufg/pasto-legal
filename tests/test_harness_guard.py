"""The harness guard must repair the persisted turn after a tool failure."""

from harness_guard import _replace_persisted_response


class _FakeStore:
    def __init__(self):
        self.saved = None

    def get(self, user_id, session_id):
        return {
            "runs": [{"user": "oi", "assistant": "cadastrada com sucesso!"}],
            "session_state": {
                "recent_agent_runs": [
                    {"user": "oi", "assistant": "cadastrada com sucesso!"}
                ]
            },
            "interaction_assessment": None,
        }

    def save(self, user_id, session_id, session_state, runs, interaction_assessment=None):
        self.saved = (
            user_id,
            session_id,
            session_state,
            runs,
            interaction_assessment,
        )


class _FakeHarness:
    def __init__(self):
        self.store = _FakeStore()


def test_error_replaces_the_last_assistant_message_in_history():
    harness = _FakeHarness()

    _replace_persisted_response(harness, "user-1", "session-1", "falha real")

    user_id, session_id, state, runs, _assessment = harness.store.saved
    assert (user_id, session_id) == ("user-1", "session-1")
    assert runs[-1]["assistant"] == "falha real"
    assert state["recent_agent_runs"][-1]["assistant"] == "falha real"
