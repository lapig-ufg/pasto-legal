"""
Testes da tool `start_registration_by_geojson` e do fluxo de nomeação de
piquetes em `complete_registration`.

`domain/tools/property_tools.py` importa `gee.py`, que inicializa o Earth Engine
na importação do módulo — então este teste precisa de um `.env` real na raiz do
projeto (GEE_PROJECT, GEE_SERVICE_ACCOUNT, GEE_KEY_FILE), mesmo com o GEE
mockado. Mesma ressalva de tests/pdf/test_generate_property_boletim_tool.py.

    .venv/bin/python -m pytest tests/tools/test_start_registration_by_geojson.py -v
"""
import json

import PIL
import pytest

from semente.backends.toolkit import StateContext
from semente.tools import GeoInput, Input

from domain.tools import property_tools


def _multi_polygon_geojson() -> str:
    return json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]],
                            [[[2, 2], [2, 3], [3, 3], [3, 2], [2, 2]]],
                        ],
                    },
                }
            ],
        }
    )


@pytest.fixture
def fake_overview_image(monkeypatch):
    """Replaces the GEE image generation with a tiny in-memory PNG."""
    def _fake(*args, **kwargs):
        return PIL.Image.new("RGB", (32, 32), "green")

    monkeypatch.setattr(
        property_tools, "retrieve_property_overview_image", _fake, raising=True
    )


def _context(geo: GeoInput | None = None) -> StateContext:
    return StateContext(session_state={}, run_input=Input(geo=geo))


def _geo_input(geojson: str | dict) -> GeoInput:
    payload = json.loads(geojson) if isinstance(geojson, str) else geojson
    return GeoInput(
        id="property",
        geojson=payload,
        source="file",
        filename="property.json",
    )


def test_start_registration_by_geojson_single_polygon(fake_overview_image):
    geojson = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]],
                    },
                }
            ],
        }
    )
    run_context = _context(_geo_input(geojson))

    result = property_tools.start_registration_by_geojson(run_context=run_context)

    assert run_context.session_state["registration_state"] == "pending"
    assert len(run_context.session_state["candidate_properties"]) == 1
    assert run_context.session_state["pending_paddocks"] == []
    assert result.images
    assert result.images[0].content[:8] == b"\x89PNG\r\n\x1a\n"


def test_start_registration_by_geojson_multi_polygon_creates_paddocks(fake_overview_image):
    run_context = _context(_geo_input(_multi_polygon_geojson()))

    result = property_tools.start_registration_by_geojson(run_context=run_context)

    paddocks = run_context.session_state["pending_paddocks"]
    assert [p["feature_id"] for p in paddocks] == ["Paddock_1", "Paddock_2"]
    assert all(p["feature_type"] == "paddock" for p in paddocks)
    # Only the rural property is offered as the candidate to be named.
    assert len(run_context.session_state["candidate_properties"]) == 1
    assert run_context.session_state["candidate_properties"][0]["feature_type"] == "rural_property"
    assert result.images


def test_start_registration_by_geojson_invalid_content_returns_instruction(fake_overview_image):
    # A GeoInput is structurally valid GeoJSON, but it may contain no polygon.
    run_context = _context(
        _geo_input({"type": "FeatureCollection", "features": []})
    )

    result = property_tools.start_registration_by_geojson(run_context=run_context)

    assert run_context.session_state.get("registration_state") is None
    assert "candidate_properties" not in run_context.session_state
    assert not result.images
    assert result.content


def test_start_registration_by_geojson_without_geo_returns_instruction(fake_overview_image):
    run_context = _context()

    result = property_tools.start_registration_by_geojson(run_context=run_context)

    assert run_context.session_state.get("registration_state") is None
    assert not result.images
    assert result.content


def test_start_registration_by_geojson_accepts_injected_run_input(fake_overview_image):
    """Backends inject the complete Input as the reserved `run_input` param."""
    run_context = _context()

    result = property_tools.start_registration_by_geojson(
        run_context=run_context,
        run_input=Input(geo=_geo_input(_multi_polygon_geojson())),
    )

    assert run_context.session_state["registration_state"] == "pending"
    assert len(run_context.session_state["pending_paddocks"]) == 2
    assert result.images


def test_start_registration_by_geojson_accepts_pasted_geojson(fake_overview_image):
    geo = _geo_input(_multi_polygon_geojson())
    geo.source = "text"
    geo.filename = None
    run_context = _context(geo)

    result = property_tools.start_registration_by_geojson(run_context=run_context)

    assert run_context.session_state["registration_state"] == "pending"
    assert len(run_context.session_state["pending_paddocks"]) == 2
    assert result.images


def test_complete_registration_names_paddocks(fake_overview_image):
    run_context = _context(_geo_input(_multi_polygon_geojson()))
    property_tools.start_registration_by_geojson(run_context=run_context)
    # The user confirmed the image and is now naming the property.
    run_context.session_state["registration_state"] = "final"

    property_tools.complete_registration(
        run_context=run_context, name="Fazenda Primavera"
    )

    registered = run_context.session_state["all_properties"]["features"]
    assert len(registered) == 3

    # feature_id stays stable; the display name lives in metadata.
    property_feature, *paddock_features = registered
    assert property_feature["feature_id"] != "Fazenda Primavera"
    paddock_ids = [feature["feature_id"] for feature in paddock_features]
    assert paddock_ids == ["Paddock_1", "Paddock_2"]

    property_names = [
        next(e["value"] for e in feature["metadata"] if e["key"] == "name")
        for feature in registered
    ]
    assert property_names == [
        "Fazenda Primavera",
        "Fazenda Primavera_1",
        "Fazenda Primavera_2",
    ]
    assert run_context.session_state["registration_state"] is None
    assert run_context.session_state["candidate_properties"] is None
    assert run_context.session_state["pending_paddocks"] is None


def test_cancel_registration_clears_pending_paddocks(fake_overview_image):
    run_context = _context(_geo_input(_multi_polygon_geojson()))
    property_tools.start_registration_by_geojson(run_context=run_context)

    property_tools.cancel_registration(run_context=run_context)

    assert run_context.session_state["registration_state"] is None
    assert run_context.session_state["candidate_properties"] is None
    assert run_context.session_state["pending_paddocks"] is None


def test_paddock_centroid_supports_polygons_with_holes():
    """Regression: shapely's MultiPolygon(coords) ctor rejects GeoJSON nesting."""
    from domain.services.geospatial.gee import _paddock_centroid

    coords = [
        [
            [[0, 0], [0, 10], [10, 10], [10, 0], [0, 0]],
            [[2, 2], [2, 4], [4, 4], [4, 2], [2, 2]],
        ]
    ]

    lat, lon = _paddock_centroid(coords)

    assert 0 <= lat <= 10
    assert 0 <= lon <= 10


def test_property_overview_image_passes_paddock_coords_unwrapped(monkeypatch):
    """Regression: paddock coords already use MultiPolygon nesting.

    ``retrieve_property_overview_image`` used to wrap them in one extra list
    (``[coords]``), which ``draw_outline`` then misread as a list of rings and
    forwarded to pyproj as lists of lists ("must be real number, not list").
    """
    from types import SimpleNamespace

    import numpy as np

    from domain.services.geospatial import gee, raster_layers, raster_render
    from domain.services.geospatial.xee_grid import RasterGrid

    property_coords = [
        [[[0.0, 0.0], [0.0, 10.0], [10.0, 10.0], [10.0, 0.0], [0.0, 0.0]]]
    ]
    paddock_coords = [
        [[[[0.0, 0.0], [0.0, 5.0], [5.0, 5.0], [5.0, 0.0], [0.0, 0.0]]]],
        [[[[5.0, 5.0], [5.0, 10.0], [10.0, 10.0], [10.0, 5.0], [5.0, 5.0]]]],
    ]

    grid = RasterGrid(
        crs="EPSG:4326",
        transform=(1.0, 0.0, 0.0, 0.0, -1.0, 10.0),
        width=16,
        height=16,
        scale=10,
    )

    class FakeRegion:
        def buffer(self, _meters):
            return self

        def bounds(self):
            return self

        def coordinates(self):
            return SimpleNamespace(
                getInfo=lambda: [
                    [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]
                ]
            )

    captured = []

    def fake_draw_outline(image, coords, _grid, **kwargs):
        captured.append(coords)
        return image

    monkeypatch.setattr(
        gee,
        "ee",
        SimpleNamespace(
            EEException=Exception,
            Geometry=SimpleNamespace(MultiPolygon=lambda _coords: FakeRegion()),
        ),
    )
    monkeypatch.setattr(gee, "grid_for_roi", lambda *_a, **_k: grid)
    monkeypatch.setattr(raster_layers, "feature_key_from_coords", lambda *_a, **_k: "key")
    monkeypatch.setattr(
        raster_layers,
        "get_base_raster",
        lambda **_k: np.zeros((16, 16, 3), dtype=np.uint8),
    )
    monkeypatch.setattr(raster_render, "resize_map", lambda image, _dim, **_k: image)
    monkeypatch.setattr(raster_render, "grid_for_image_size", lambda _grid, _size: grid)
    monkeypatch.setattr(raster_render, "draw_outline", fake_draw_outline)
    monkeypatch.setattr(gee, "_draw_paddock_labels", lambda image, _bounds, _labels: image)

    paddocks = [
        (coords, f"Paddock_{index}")
        for index, coords in enumerate(paddock_coords, start=1)
    ]

    image = gee.retrieve_property_overview_image(property_coords, paddocks=paddocks)

    assert image.size == (16, 16)
    # The exact MultiPolygon nesting must reach draw_outline, not [coords].
    assert captured == paddock_coords