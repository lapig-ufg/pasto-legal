"""Registration confirmation image standardization.

Every start-registration method must follow the same rule:

- a single rendered image is returned untouched (no index label);
- multiple rendered images are stacked into a vertical mosaic where each
  image carries its index ("Area: N").

Regression: ``start_registration_by_car`` used to always build a mosaic, so a
single CAR property came back labeled ``Area: 1``.
"""

from __future__ import annotations

from io import BytesIO

from PIL import Image
from semente.backends.toolkit import StateContext

from domain.schemas.feature import Feature
from domain.tools import property_tools

CAR = "PA-1507953-88FB87600C5144BA9FCB6FE07D23B39A"
CAR_2 = "PA-1507953-11111111111111111111111111111111"


def _feature(feature_id: str, lon: float = -51.0) -> Feature:
    return Feature(
        feature_id=feature_id,
        coords=[[[[lon, -15.0], [lon, -15.1], [lon - 0.1, -15.1], [lon, -15.0]]]],
        metadata=[{"key": "car_code", "value": feature_id}],
        total_area=1.0,
        region=None,
        feature_type="rural_property",
    )


def _solid_image(color: str) -> Image.Image:
    return Image.new("RGB", (16, 12), color)


def _decoded_size(tool_result) -> tuple[int, int]:
    assert tool_result.images is not None and len(tool_result.images) == 1
    return Image.open(BytesIO(tool_result.images[0].content)).size


def _spy_mosaic(monkeypatch):
    calls: list[list[Image.Image]] = []

    def _mosaic(images):
        calls.append(list(images))
        return Image.new("RGB", (64, 64), "blue")

    monkeypatch.setattr(property_tools, "create_vertical_mosaic", _mosaic)
    return calls


def test_car_single_image_has_no_index(monkeypatch):
    image = _solid_image("red")
    monkeypatch.setattr(
        property_tools, "fetch_property_by_car", lambda **_kwargs: [_feature(CAR)]
    )
    monkeypatch.setattr(
        property_tools, "retrieve_feature_images", lambda _coords: [image]
    )
    mosaic_calls = _spy_mosaic(monkeypatch)

    result = property_tools.start_registration_by_car(
        run_context=StateContext(session_state={}), car_codes=[CAR]
    )

    assert mosaic_calls == []
    assert _decoded_size(result) == image.size


def test_car_multiple_images_are_indexed_mosaic(monkeypatch):
    images = [_solid_image("red"), _solid_image("green")]
    monkeypatch.setattr(
        property_tools,
        "fetch_property_by_car",
        lambda **_kwargs: [_feature(CAR), _feature(CAR_2, lon=-52.0)],
    )
    monkeypatch.setattr(
        property_tools, "retrieve_feature_images", lambda _coords: images
    )
    mosaic_calls = _spy_mosaic(monkeypatch)

    result = property_tools.start_registration_by_car(
        run_context=StateContext(session_state={}), car_codes=[CAR]
    )

    assert mosaic_calls == [images]
    assert _decoded_size(result) == (64, 64)


def test_coordinate_single_image_has_no_index(monkeypatch):
    image = _solid_image("red")
    monkeypatch.setattr(
        property_tools,
        "fetch_property_by_coordinates",
        lambda **_kwargs: [_feature(CAR)],
    )
    monkeypatch.setattr(
        property_tools, "retrieve_feature_images", lambda _coords: [image]
    )
    mosaic_calls = _spy_mosaic(monkeypatch)

    result = property_tools.start_registration_by_coordinate(
        run_context=StateContext(session_state={}), latitude=-15.0, longitude=-51.0
    )

    assert mosaic_calls == []
    assert _decoded_size(result) == image.size


def test_url_single_image_has_no_index(monkeypatch):
    image = _solid_image("red")
    monkeypatch.setattr(
        property_tools,
        "fetch_coordinates_by_url",
        lambda **_kwargs: (-15.0, -51.0),
    )
    monkeypatch.setattr(
        property_tools,
        "fetch_property_by_coordinates",
        lambda **_kwargs: [_feature(CAR)],
    )
    monkeypatch.setattr(
        property_tools, "retrieve_feature_images", lambda _coords: [image]
    )
    mosaic_calls = _spy_mosaic(monkeypatch)

    result = property_tools.start_registration_by_url(
        run_context=StateContext(session_state={}), url="https://maps.example/x"
    )

    assert mosaic_calls == []
    assert _decoded_size(result) == image.size
