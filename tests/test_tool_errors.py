"""Tool-error slot used by the deterministic harness guard."""

from tool_errors import consume_tool_error, record_tool_error, reset_tool_error


def test_first_error_wins_and_is_consumed_once():
    reset_tool_error()
    assert consume_tool_error() is None

    record_tool_error("falha principal")
    record_tool_error("falha secundária")

    assert consume_tool_error() == "falha principal"
    assert consume_tool_error() is None


def test_reset_discards_a_pending_error():
    reset_tool_error()
    record_tool_error("falha antiga")
    reset_tool_error()

    assert consume_tool_error() is None
