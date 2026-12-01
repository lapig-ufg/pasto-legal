"""Regression tests for the Open-Meteo parsing failures.

The seasonal API can return a horizon with a month that has no value. Pandas
used to expose that missing ``float32`` as ``NaT`` through ``iterrows``, and
the tools called ``float(row["precipitation"])`` before checking it, raising::

    float() argument must be a string or a real number, not 'NaTType'

The monthly forecast used 7 months by default, so the failure happened even
without user input. These tests keep the missing month in the DataFrame and
assert that both tools answer instead of exposing the raw error.
"""

import numpy as np
import pandas as pd

from domain.tools import weather_tools


class _Property:
    id = "CAR-1"

    def get_centroid(self):
        return (-16.0, -49.0)


def _patch_property(monkeypatch):
    monkeypatch.setattr(
        weather_tools, "resolve_feature", lambda *args, **kwargs: _Property()
    )


def _forecast_with_missing_month() -> pd.DataFrame:
    return pd.DataFrame({
        "date": pd.date_range("2026-12-01", periods=3, freq="MS"),
        "precipitation": np.array([10.0, np.nan, 5.0], dtype=np.float32),
    })


def test_monthly_forecast_handles_missing_month_without_parsing_error(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(
        weather_tools,
        "_monthly_precipitation",
        lambda *args, **kwargs: _forecast_with_missing_month(),
    )

    result = weather_tools.get_monthly_precipitation_forecast(
        run_context=None, feature_id="CAR-1", months=3
    )

    assert "sem previsão" in result.content
    assert "10.0 mm" in result.content
    assert "5.0 mm" in result.content
    # A missing month is "no forecast", never a fake zero-rain forecast.
    assert "2027-01-01: sem previsão" in result.content
    assert "2027-01-01: total 0.0 mm" not in result.content
    assert "NaTType" not in result.content
    assert "float() argument" not in result.content


def test_threshold_search_skips_missing_months(monkeypatch):
    _patch_property(monkeypatch)
    monkeypatch.setattr(
        weather_tools,
        "_monthly_precipitation",
        lambda *args, **kwargs: _forecast_with_missing_month(),
    )
    monkeypatch.setattr(
        weather_tools, "_precipitation_so_far", lambda *args, **kwargs: None
    )

    result = weather_tools.get_first_month_above_precipitation_threshold(
        run_context=None, feature_id="CAR-1", threshold_mm=7
    )

    assert "2026-12" in result.content
    assert "NaTType" not in result.content
    assert "float() argument" not in result.content


def test_unexpected_error_does_not_leak_the_raw_exception(monkeypatch):
    recorded = []
    monkeypatch.setattr(weather_tools, "record_tool_error", recorded.append)

    message = weather_tools._unexpected_error(
        RuntimeError("float() argument must be a string or a real number")
    )

    assert "previsão do tempo" in message
    assert "float()" not in message
    assert "NaTType" not in message
    assert recorded == [message]
