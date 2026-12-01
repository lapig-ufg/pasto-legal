"""Hermetic tests for the PostGIS-backed rain-season climatology.

The database is never touched here: the DOY lookup is monkeypatched, and the
tests exercise the date rules and the friendly-message paths. Run with:

    .venv/bin/pytest tests/services/test_season_forecast.py -v
"""

import datetime

import pytest

# The domain package eagerly imports the GEE-bound agent. Mock Earth Engine so
# this test stays hermetic (same approach as tests/pdf/test_boletim_scripts.py).
import ee

ee.ServiceAccountCredentials = lambda *a, **k: object()
ee.Initialize = lambda *a, **k: None

from domain.services.geospatial import season_forecast as sf  # noqa: E402


TODAY = datetime.date(2026, 11, 30)  # DOY 334; start=270, end=92 in Goiás.


def _patch_lookup(monkeypatch, start_doy, end_doy, status=sf.STATUS_OK):
    monkeypatch.setattr(
        sf,
        "_fetch_season_doys",
        lambda latitude, longitude: (start_doy, end_doy, status),
    )


def test_next_occurrence_rolls_into_next_year_when_in_past():
    assert sf._next_occurrence(270, TODAY) == datetime.date(2027, 9, 27)


def test_next_occurrence_keeps_today():
    assert sf._next_occurrence(334, TODAY) == TODAY


def test_previous_occurrence_rolls_back_when_in_future():
    assert sf._previous_occurrence(270, TODAY) == datetime.date(2026, 9, 27)


def test_align_season_when_season_is_underway():
    start, end, phase = sf._align_season(270, 92, TODAY)

    assert start == datetime.date(2026, 9, 27)
    assert end == datetime.date(2027, 4, 2)
    assert phase == sf.PHASE_RAINY


def test_align_season_returns_next_season_during_dry_gap():
    start, end, phase = sf._align_season(270, 92, datetime.date(2027, 6, 1))

    assert start == datetime.date(2027, 9, 27)
    assert end == datetime.date(2028, 4, 1)  # 2028 is a leap year.
    assert phase == sf.PHASE_DRY


def test_align_season_end_is_moved_after_start():
    # Start 200 (Jul 19) with end 4 (Jan 4) must end in the following year.
    start, end, phase = sf._align_season(200, 4, datetime.date(2027, 7, 19))

    assert start == datetime.date(2027, 7, 19)
    assert end == datetime.date(2028, 1, 4)
    assert phase == sf.PHASE_RAINY


def test_align_season_with_only_start_is_unknown():
    start, end, phase = sf._align_season(270, None, TODAY)

    assert start == datetime.date(2026, 9, 27)
    assert end is None
    assert phase == sf.PHASE_UNKNOWN


def test_align_season_with_only_end_returns_next_end():
    start, end, phase = sf._align_season(None, 92, TODAY)

    assert start is None
    assert end == datetime.date(2027, 4, 2)
    assert phase == sf.PHASE_UNKNOWN


def test_align_season_without_data():
    assert sf._align_season(None, None, TODAY) == (None, None, sf.PHASE_UNKNOWN)


def test_get_rain_season_underway(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    lookup = sf.get_rain_season(-15.83, -49.43, TODAY)

    assert lookup.status == sf.STATUS_OK
    assert lookup.phase == sf.PHASE_RAINY
    assert lookup.start_date == datetime.date(2026, 9, 27)
    assert lookup.end_date == datetime.date(2027, 4, 2)


def test_get_rain_season_dry_gap(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    lookup = sf.get_rain_season(-15.83, -49.43, datetime.date(2027, 6, 1))

    assert lookup.status == sf.STATUS_OK
    assert lookup.phase == sf.PHASE_DRY
    assert lookup.start_date == datetime.date(2027, 9, 27)
    assert lookup.end_date == datetime.date(2028, 4, 1)


def test_get_rain_season_no_season(monkeypatch):
    _patch_lookup(monkeypatch, None, None, sf.STATUS_NO_SEASON)

    lookup = sf.get_rain_season(0.0, -50.0, TODAY)

    assert lookup.status == sf.STATUS_NO_SEASON
    assert lookup.start_date is None
    assert lookup.end_date is None


def test_get_rain_onset_underway_reports_started(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    assert sf.get_rain_onset(-15.83, -49.43, TODAY) == sf.RAINY_STARTED_MESSAGE


def test_get_rain_onset_dry_gap_returns_next_iso_date(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    assert sf.get_rain_onset(
        -15.83, -49.43, datetime.date(2027, 6, 1)
    ) == "2027-09-27"


def test_get_rain_onset_no_season_message(monkeypatch):
    _patch_lookup(monkeypatch, None, None, sf.STATUS_NO_SEASON)

    assert sf.get_rain_onset(0.0, -50.0, TODAY) == sf.NO_SEASON_MESSAGE


@pytest.mark.parametrize(
    "status, expected",
    [
        (sf.STATUS_NOT_CONFIGURED, sf.NOT_CONFIGURED_MESSAGE),
        (sf.STATUS_DATABASE_ERROR, sf.DATABASE_ERROR_MESSAGE),
    ],
)
def test_get_rain_onset_reports_configuration_and_database_errors(
    monkeypatch, status, expected
):
    _patch_lookup(monkeypatch, None, None, status)

    assert sf.get_rain_onset(-15.83, -49.43, TODAY) == expected


def test_get_dry_season_onset_underway_returns_iso_end(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    assert sf.get_dry_season_onset(-15.83, -49.43, TODAY) == "2027-04-02"


def test_get_dry_season_onset_dry_gap_reports_underway(monkeypatch):
    _patch_lookup(monkeypatch, 270, 92)

    assert sf.get_dry_season_onset(
        -15.83, -49.43, datetime.date(2027, 6, 1)
    ) == sf.DRY_UNDERWAY_MESSAGE


def test_get_dry_season_onset_without_end_message(monkeypatch):
    _patch_lookup(monkeypatch, 270, None)

    assert sf.get_dry_season_onset(
        -15.83, -49.43, TODAY
    ) == sf.NO_SEASON_END_MESSAGE


def test_fetch_season_doys_without_configuration(monkeypatch):
    """Missing POSTGRES_* returns a status instead of raising."""
    monkeypatch.setattr(sf, "_database_settings", lambda: None)

    assert sf._fetch_season_doys(-15.83, -49.43) == (
        None,
        None,
        sf.STATUS_NOT_CONFIGURED,
    )
