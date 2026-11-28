"""
Máscara de pastagem da biomassa Time2Graze (sem Earth Engine real).

    .venv/bin/python -m pytest tests/tools/test_biomass_pasture_mask.py -v
"""
import pytest

from domain.services.geospatial import mapbiomas, pasture_classification


class _FakeClassified:
    def gte(self, value):
        return ("mask", value)


def test_mask_is_the_binarized_classification_with_the_map_default_years(monkeypatch):
    calls = []
    monkeypatch.setattr(pasture_classification, "latest_on_the_fly_pred_year", lambda: 2024)
    monkeypatch.setattr(
        pasture_classification, "_classify",
        lambda roi, train_year, pred_year: calls.append((train_year, pred_year)) or (_FakeClassified(), None),
    )

    assert pasture_classification.get_pasture_mask_image(roi="roi") == ("mask", 1)
    assert calls == [(2023, 2024)]


def test_default_years_are_pred_year_then_pred_year_minus_one():
    assert pasture_classification.resolve_pasture_years() == (2024, 2025)


def test_explicit_2026_request_raises_unavailable():
    with pytest.raises(pasture_classification.PastureYearUnavailableError, match="2026"):
        pasture_classification.analyze_pasture_classification(
            roi="roi", car_code="CAR-1", year=2026
        )


def test_sample_probability_asset_uses_col10_through_2021():
    assert mapbiomas.sample_probability_asset(2021).endswith(
        "/COL10_PROB_FILTERED/Y2021"
    )
    assert mapbiomas.sample_probability_asset(2022).endswith(
        "/COL11_PROB_FILTERED/Y2022"
    )


def test_classification_cache_reuses_the_same_property_year(monkeypatch):
    calls = []
    pasture_classification.clear_classify_cache()
    monkeypatch.setattr(
        pasture_classification, "_classify",
        lambda **kwargs: calls.append(kwargs) or ("classified", "embedding"),
    )

    first = pasture_classification._classify_cached(
        roi="roi", car_code="CAR-1", train_year=2023, pred_year=2024
    )
    second = pasture_classification._classify_cached(
        roi="roi", car_code="CAR-1", train_year=2023, pred_year=2024
    )

    assert first == second
    assert len(calls) == 1


def test_mask_falls_back_to_the_static_map_when_classification_is_unavailable(monkeypatch):
    def unavailable(roi, train_year, pred_year):
        raise ValueError("Satellite Embedding not yet available")

    monkeypatch.setattr(pasture_classification, "latest_classification_year", lambda: 2023)
    monkeypatch.setattr(pasture_classification, "_classify", unavailable)
    monkeypatch.setattr(
        pasture_classification, "_static_pasture_image",
        lambda roi, year: ("static", year),
    )

    assert pasture_classification.get_pasture_mask_image(roi="roi") == ("static", 2023)


def test_mask_is_none_when_both_sources_are_unavailable(monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("unavailable")

    monkeypatch.setattr(pasture_classification, "latest_classification_year", lambda: 2023)
    monkeypatch.setattr(pasture_classification, "_classify", unavailable)
    monkeypatch.setattr(pasture_classification, "_static_pasture_image", unavailable)

    assert pasture_classification.get_pasture_mask_image(roi="roi") is None
