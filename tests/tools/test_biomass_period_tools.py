"""Testes das tools explícitas de biomassa mensal/anual (valor e mapa).

Cobrem a separação de períodos, o fallback de 2 unidades de tempo e a
explicitação de que `amount` é o total em toneladas, não t/ha.
"""

import datetime

import PIL

from domain.schemas.feature import Feature, FeatureMetadata
from domain.schemas.property_stats import BiomassStats, Value
from domain.services.geospatial.gee import BiomassPeriodUnavailable
from domain.tools import analysis_tools


class _FixedDate(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 16)


def _property() -> Feature:
    return Feature(
        feature_id="CAR-1",
        coords=[[[[0.0, 0.0], [0.0, 1.0], [1.0, 1.0], [0.0, 0.0]]]],
        metadata=[FeatureMetadata(key="car_code", value="CAR-1")],
        total_area=10.0,
        feature_type="rural_property",
    )


def _image() -> PIL.Image.Image:
    return PIL.Image.new("RGB", (4, 4))


def _patch_property(monkeypatch):
    monkeypatch.setattr(analysis_tools, "resolve_feature", lambda *args, **kwargs: _property())


def _annual_stats(year: int = 2025) -> BiomassStats:
    return BiomassStats(
        observation_year=year,
        period="anual",
        amount=Value(value=13.5, unity="toneladas"),
        pasture_area_ha=2.0,
        density_t_ha=6.75,
    )


def test_value_annual_uses_total_area_and_density(monkeypatch):
    _patch_property(monkeypatch)
    calls = []

    def fake_biomass(*args, **kwargs):
        calls.append(kwargs)
        return _annual_stats()

    monkeypatch.setattr(analysis_tools, "get_biomass", fake_biomass)

    result = analysis_tools.get_biomass_value_annual(
        run_context=None, feature_id="feature"
    )

    assert calls[0]["period"] == "anual"
    assert calls[0]["year"] is None
    assert "Total de biomassa" in result.content
    assert "NÃO é t/ha" in result.content
    assert "2.00 ha" in result.content
    assert "6.75 t/ha/ano" in result.content


def test_value_annual_reports_year_fallback(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(analysis_tools.datetime, "date", _FixedDate)
    monkeypatch.setattr(
        analysis_tools,
        "get_biomass",
        lambda *args, **kwargs: _annual_stats(year=2024),
    )

    result = analysis_tools.get_biomass_value_annual(
        run_context=None, feature_id="feature", year=2026
    )

    assert "O ano de 2026 ainda não tem total anual completo" in result.content
    assert "2024" in result.content


def test_value_monthly_never_falls_back_to_annual(monkeypatch):
    _patch_property(monkeypatch)
    calls = []

    def fake_biomass(*args, **kwargs):
        calls.append(kwargs)
        raise BiomassPeriodUnavailable("Não há dados mensais de biomassa para 08/2025.")

    monkeypatch.setattr(analysis_tools, "get_biomass", fake_biomass)

    result = analysis_tools.get_biomass_value_monthly(
        run_context=None, feature_id="feature", month=8, year=2025
    )

    assert calls[0]["period"] == "mensal"
    assert calls[0]["max_fallbacks"] == 2
    assert "Não há dados mensais" in result.content


def test_image_monthly_uses_only_t2g_and_reports_fallback(monkeypatch):
    _patch_property(monkeypatch)
    calls = []

    def fake_t2g(coords, month, year, **kwargs):
        calls.append((month, year, kwargs))
        return _image(), 2025, 6

    monkeypatch.setattr(analysis_tools, "retrieve_t2g_biomass_image", fake_t2g)
    monkeypatch.setattr(
        analysis_tools,
        "get_gpw_biomass_image_annual",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not use annual")
        ),
    )

    result = analysis_tools.get_biomass_image_monthly(
        run_context=None, feature_id="feature", month=8, year=2025
    )

    assert calls[0][0:2] == (8, 2025)
    assert calls[0][2]["max_fallbacks"] == 2
    assert "Não havia dados mensais para 08/2025" in result.content
    assert "06/2025" in result.content
    assert "não é o total da propriedade" in result.content


def test_image_monthly_returns_clear_message_when_no_t2g(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(
        analysis_tools, "retrieve_t2g_biomass_image", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        analysis_tools,
        "get_gpw_biomass_image_annual",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not use annual")
        ),
    )

    result = analysis_tools.get_biomass_image_monthly(
        run_context=None, feature_id="feature", month=8, year=2025
    )

    assert "Não há dados mensais" in result.content
    assert "8/2025" in result.content


def test_image_annual_uses_only_annual_and_reports_fallback(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(analysis_tools.datetime, "date", _FixedDate)
    calls = []

    def fake_gpw(coords, year=None, feature_key=None, max_fallbacks=2):
        calls.append((year, max_fallbacks))
        return _image(), 2024

    monkeypatch.setattr(analysis_tools, "get_gpw_biomass_image_annual", fake_gpw)
    monkeypatch.setattr(
        analysis_tools,
        "retrieve_t2g_biomass_image",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not use monthly")
        ),
    )

    result = analysis_tools.get_biomass_image_annual(
        run_context=None, feature_id="feature", year=2026
    )

    assert calls == [(2026, 2)]
    assert "O ano de 2026 ainda não tem total anual completo" in result.content
    assert "2024" in result.content
    assert "não é o total da propriedade" in result.content


def test_image_annual_returns_clear_message_when_no_annual_data(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(
        analysis_tools,
        "get_gpw_biomass_image_annual",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            BiomassPeriodUnavailable("Não há dados anuais de biomassa.")
        ),
    )

    result = analysis_tools.get_biomass_image_annual(
        run_context=None, feature_id="feature", year=2025
    )

    assert "Não há dados anuais" in result.content
