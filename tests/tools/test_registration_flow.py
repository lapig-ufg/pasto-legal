"""Registration state-machine regressions.

These cover the production failure where a geofile start failed (image
rendering error) but the model answered "property registered successfully":
- out-of-order confirm/complete calls must fail;
- a new GeoInput must clear stale state and expose the start tool;
- after a start tool succeeds, the same Agno run must not expose
  confirm/complete (one step per user turn).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from semente.backends.toolkit import StateContext
from semente.tools import GeoInput, Input

from domain import agent as domain_agent
from domain.schemas.feature import Feature
from domain.tools import property_tools
from tool_errors import consume_tool_error, reset_tool_error


def _feature() -> Feature:
    return Feature(
        feature_id="old",
        coords=[[[[-51.0, -15.0], [-51.0, -15.1], [-51.1, -15.1], [-51.0, -15.0]]]],
        metadata=[],
        total_area=1.0,
        region=None,
        feature_type="rural_property",
    )


def _geo_input() -> GeoInput:
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[-51.0, -15.0], [-51.0, -15.1], [-51.1, -15.1], [-51.0, -15.0]]
                    ],
                },
            }
        ],
    }
    return GeoInput(
        id="property",
        geojson=json.loads(json.dumps(payload)),
        source="file",
        filename="property.geojson",
    )


class _Ctx(SimpleNamespace):
    def __init__(self, state: dict, geo: GeoInput | None = None, run_id: str | None = "run-1"):
        super().__init__(
            session_state=state,
            input=Input(geo=geo),
            run_id=run_id,
        )


def _tool_names(tools) -> set[str]:
    """Names for native Tools plus agno toolkits (e.g. Calculator)."""
    names = set()
    for tool in tools:
        functions = getattr(tool, "functions", None)
        if isinstance(functions, dict):
            names.update(functions)
        else:
            name = getattr(tool, "name", None)
            if name:
                names.add(name)
    return names


def test_complete_registration_without_final_state_fails():
    ctx = StateContext(session_state={})

    result = property_tools.complete_registration(run_context=ctx, name="Fazenda X")

    assert "Nenhum cadastro" in result.content
    assert ctx.session_state.get("all_properties") is None


def test_confirm_without_pending_state_fails():
    ctx = StateContext(session_state={})

    result = property_tools.confirm_car_selection(run_context=ctx)

    assert "Não há propriedade pendente" in result.content
    assert ctx.session_state.get("all_properties") is None


def test_start_geojson_image_failure_clears_state_and_records_error(monkeypatch):
    reset_tool_error()
    state = {
        "registration_state": "final",
        "candidate_properties": [_feature().model_dump()],
        "pending_paddocks": [],
    }
    ctx = StateContext(session_state=state)

    def _fail(*args, **kwargs):
        raise RuntimeError("must be real number, not list")

    monkeypatch.setattr(
        property_tools, "retrieve_property_overview_image", _fail
    )

    result = property_tools.start_registration_by_geojson(
        run_context=ctx, run_input=Input(geo=_geo_input())
    )

    assert "Não foi possível concluir a operação" in result.content
    assert ctx.session_state.get("registration_state") is None
    assert ctx.session_state.get("candidate_properties") is None
    assert ctx.session_state.get("pending_paddocks") is None
    assert consume_tool_error() == result.content


def test_new_geo_input_clears_stale_state_and_exposes_start_tool():
    state = {
        "registration_state": "final",
        "candidate_properties": [_feature().model_dump()],
        "pending_paddocks": [],
    }
    ctx = _Ctx(state, geo=_geo_input(), run_id="run-1")

    names = _tool_names(domain_agent.get_tools(ctx))

    assert "start_registration_by_geojson" in names
    assert "complete_registration" not in names
    assert state.get("registration_state") is None
    assert state.get("candidate_properties") is None


def test_start_tool_locks_the_run_until_the_next_user_turn():
    state = {
        "registration_state": "pending",
        "candidate_properties": [_feature().model_dump()],
        "pending_paddocks": [],
        "_registration_started_this_turn": True,
        "_registration_run_id": "run-1",
    }
    ctx = _Ctx(state, run_id="run-1")

    same_run_tools = _tool_names(domain_agent.get_tools(ctx))
    assert same_run_tools == {"generate_speech"}

    # Next turn: Agno creates a new run id.
    ctx.run_id = "run-2"
    next_turn_tools = _tool_names(domain_agent.get_tools(ctx))
    assert "confirm_car_selection" in next_turn_tools
    assert "complete_registration" not in next_turn_tools
    assert "_registration_started_this_turn" not in state


def test_new_geo_input_uses_default_instructions_not_final_stage():
    state = {
        "registration_state": "final",
        "candidate_properties": [_feature().model_dump()],
        "pending_paddocks": [],
    }
    ctx = _Ctx(state, geo=_geo_input(), run_id="run-1")

    instructions = domain_agent.get_instructions(ctx)

    assert "Regras de Cadastro" in instructions
    assert "etapa final de cadastro" not in instructions
