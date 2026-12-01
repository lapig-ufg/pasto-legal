import datetime

import numpy as np
import openmeteo_requests
import pandas as pd
import requests_cache
from openmeteo_sdk.Variable import Variable
from retry_requests import retry

from semente import tool
from semente import ToolResult
from semente.context import Context as RunContext
from semente.logging import log_debug, log_warning, log_error

from tool_errors import record_tool_error

from domain.utils.feature_utils import resolve_feature
from domain.schemas.feature import Feature
from domain.services.geospatial.season_forecast import (
    PHASE_DRY,
    PHASE_RAINY,
    STATUS_DATABASE_ERROR,
    STATUS_NO_SEASON,
    STATUS_NOT_CONFIGURED,
    RainSeasonLookup,
    get_rain_season,
)


cache_session = requests_cache.CachedSession('.cache', expire_after=3600)
retry_session = retry(cache_session, retries=5, backoff_factor=0.2)
openmeteo = openmeteo_requests.Client(session=retry_session)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
SEASONAL_URL = "https://seasonal-api.open-meteo.com/v1/seasonal"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

_THRESHOLD_HORIZON_MONTHS = 7
_REQUEST_TIMEOUT_S = 30


def _feature_not_found(feature_id: str) -> str:
    return f"Feição não encontrada: {feature_id}."


_WEATHER_UNAVAILABLE_MESSAGE = (
    "O serviço de previsão do tempo está indisponível no momento. "
    "Tente novamente mais tarde."
)


def _unexpected_error(error: Exception) -> str:
    # Never expose the raw provider/SDK exception to the user or the model:
    # errors such as ``float() argument must be ... not 'NaTType'`` are our
    # problem, not something the producer can act on (and the harness guard
    # would otherwise show it verbatim in the chat).
    log_error(f"weather_tools: {error}", exc_info=True)
    record_tool_error(_WEATHER_UNAVAILABLE_MESSAGE)
    return _WEATHER_UNAVAILABLE_MESSAGE


def _invalid_range(minimum: int, maximum: int, received: int) -> str:
    return (
        f"Período inválido: informe um valor entre {minimum} e {maximum} "
        f"(recebido: {received})."
    )


def _daily_dates(daily) -> list[datetime.date]:
    """Generates the list of dates (UTC) covered by the daily response."""
    start = datetime.datetime.utcfromtimestamp(daily.Time()).date()
    end = datetime.datetime.utcfromtimestamp(daily.TimeEnd()).date()
    interval = datetime.timedelta(seconds=daily.Interval())
    dates = []
    current = start
    while current < end:
        dates.append(current)
        current += interval
    return dates


def _resolve_property(run_context: RunContext, feature_id: str) -> Feature:
    selected_property = resolve_feature(run_context, feature_id)
    if selected_property is None:
        raise ValueError(
            f"Property with id {feature_id} not found in the system."
        )
    return selected_property

def _monthly_precipitation(latitude: float, longitude: float, months: int) -> pd.DataFrame:
    """Monthly precipitation totals (mm) from the seasonal model.

    Despite the API's ``precipitation_mean`` name, the values are the month's
    total in millimetres — checked against the Goiás climatology (October to
    March between 177 and 278 mm, April dropping to 76 mm).

    Shared by the forecast listing and the threshold search so both read
    exactly the same numbers.

    Returns:
        DataFrame with ``date`` (first day of the month) and
        ``precipitation`` (mm).
    """
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "monthly": "precipitation_mean",
        "forecast_days": months * 31,
    }
    response = openmeteo.weather_api(
        SEASONAL_URL, params=params, timeout=_REQUEST_TIMEOUT_S
    )[0]
    monthly = response.Monthly()

    return pd.DataFrame({
        "date": pd.date_range(
            start=f"{monthly.Year()}-{monthly.Month()}-01",
            periods=monthly.Count(),
            freq="MS",
            inclusive="left",
        ),
        "precipitation": monthly.Variables(0).ValuesAsNumpy(),
    })

def _precipitation_so_far(
    latitude: float, longitude: float, today: datetime.date
) -> float | None:
    """Rain already recorded this month, from day 1 to yesterday (mm).

    The seasonal model reports the whole-month total, including days already
    past. For the current month that overstates what the producer can still
    expect, so the threshold search subtracts what has already fallen.

    This is measured rather than estimated on purpose: rain is not spread
    evenly across the month. In October (start of the rainy season in Goiás)
    19 of 31 days had elapsed — 61% of the days — but only 46% of the rain.

    Returns None when the figure is unavailable (the archive lags a few days,
    and on the first day of the month there is nothing to add up), so the
    caller can fall back to the full monthly total.
    """
    if today.day <= 1:
        return None

    params = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": today.replace(day=1).isoformat(),
        "end_date": (today - datetime.timedelta(days=1)).isoformat(),
        "daily": "precipitation_sum",
    }

    try:
        response = openmeteo.weather_api(ARCHIVE_URL, params=params, timeout=_REQUEST_TIMEOUT_S)[0]
        values = response.Daily().Variables(0).ValuesAsNumpy()
    except Exception as e:
        log_warning(f"_precipitation_so_far: archive unavailable ({e})")
        return None

    if not np.isfinite(values).any():
        # The archive can answer with an all-NaN window (lag/gap). Returning
        # 0.0 here would look like "no rain fell" and overstate what is still
        # available for planning, so signal unavailability instead.
        return None

    return float(np.nansum(values))

def _available_rain(
    month: datetime.date,
    expected: float,
    today: datetime.date,
    already_fallen: float | None,
) -> tuple[float, str]:
    """How much of a month's rain can still be planned around (mm), plus a note.

    A future month still has its whole forecast ahead. The current month does
    not: rain already in the ground cannot be planned around, so only what is
    still to come counts towards the user's threshold.

    ``already_fallen`` is None when the measurement is unavailable (the
    archive lags a few days). The full monthly total is then used — less
    precise, but it keeps the tool answering.

    Returns:
        (available_mm, note) where note is empty for every month except the
        current one, for which it states both figures so the answer can
        explain itself.
    """
    is_current = (month.year, month.month) == (today.year, today.month)
    if not is_current or already_fallen is None:
        return expected, ""

    available = max(expected - already_fallen, 0.0)
    note = (
        f" ({expected:.0f} mm expected for the whole month, "
        f"{already_fallen:.0f} mm already fallen)"
    )
    return available, note


@tool()
def get_monthly_precipitation_forecast(
    run_context: RunContext, feature_id: str, months: int = 7
) -> ToolResult:
    """
    Retrieves the monthly precipitation forecast (mm) for the rural property.

    params:
        feature_id (str): Identifier (id) of the registered feature.
        months (int): Number of months to forecast, between 1 and 7. Defaults to 7.

    Return:
        ToolResult: Text with the monthly precipitation forecast (date + total mm).
    """
    try:
        log_debug(f"get_monthly_precipitation_forecast: feature_id={feature_id}, months={months}")
        if not 1 <= months <= 7:
            log_warning(f"months fora do intervalo permitido: {months}")
            return ToolResult(content=_invalid_range(1, 7, months))

        property_obj = resolve_feature(run_context, feature_id)
        if property_obj is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))
        latitude, longitude = property_obj.get_centroid()

        monthly_dataframe = _monthly_precipitation(latitude, longitude, months)

        lines = []
        # ``itertuples`` keeps the row values as their native dtypes. With
        # ``iterrows`` pandas turned a missing float32 value into ``NaT``,
        # and the later ``float(NaT)`` made the whole tool fail with a parsing
        # error whenever the seasonal model had a gap in the horizon.
        for row in monthly_dataframe.itertuples(index=False):
            if pd.isna(row.precipitation):
                lines.append(f"{row.date:%Y-%m-%d}: sem previsão")
                continue
            lines.append(
                f"{row.date:%Y-%m-%d}: total {float(row.precipitation):.1f} mm"
            )

        content = (
            f"Monthly precipitation forecast (seasonal) for property "
            f"{property_obj.id} ({latitude:.4f}, {longitude:.4f}):\n"
            + "\n".join(lines)
        )

        log_debug(f"get_monthly_precipitation_forecast: {len(lines)} meses retornados ({property_obj.id})")
        return ToolResult(content=content)

    except Exception as e:
        log_error(f"get_monthly_precipitation_forecast: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool()
def get_first_month_above_precipitation_threshold(
    run_context: RunContext, feature_id: str, threshold_mm: float
) -> ToolResult:
    """Finds the first upcoming month whose expected rainfall reaches a
    threshold set by the user.

    Use this when the user asks WHEN a given amount of rain will come
    (e.g. "quando vai dar 100mm?", "qual o primeiro mês com 150mm de
    chuva?"), not when they ask for the forecast of a month they already
    named — that is `get_monthly_precipitation_forecast`.

    For the current month only the rain still to come is counted, since
    what has already fallen cannot be planned around.

    params:
        feature_id (str): Identifier (id) of the registered feature.
        threshold_mm (float): Minimum monthly rainfall the user is waiting
            for, in millimetres.

    Return:
        ToolResult: The first month reaching the threshold, or the wettest
        month in the next 7 when none of them does.
    """
    try:
        log_debug(
            f"get_first_month_above_precipitation_threshold: "
            f"feature_id={feature_id}, threshold_mm={threshold_mm}"
        )

        if threshold_mm <= 0:
            raise ValueError(
                f"threshold_mm must be greater than zero (received: {threshold_mm})."
            )

        property_obj = _resolve_property(run_context, feature_id)
        latitude, longitude = property_obj.get_centroid()

        forecast = _monthly_precipitation(
            latitude, longitude, _THRESHOLD_HORIZON_MONTHS
        )
        today = datetime.date.today()
        already_fallen = _precipitation_so_far(latitude, longitude, today)

        candidates = []
        for row in forecast.itertuples(index=False):
            # Check for a missing month before converting to float: pandas
            # exposes the missing float32 as NaT through the row mapping and
            # ``float(NaT)`` raises TypeError.
            if pd.isna(row.precipitation):
                continue
            expected = float(row.precipitation)

            month = row.date.date()
            available, note = _available_rain(month, expected, today, already_fallen)
            candidates.append((month, available, note))

        if not candidates:
            return ToolResult(
                content="No monthly precipitation forecast available for this property."
            )

        for month, available, note in candidates:
            if available >= threshold_mm:
                log_debug(f"get_first_month_above_precipitation_threshold: {month:%Y-%m}")
                return ToolResult(content=(
                    f"First month reaching {threshold_mm:.0f} mm for property "
                    f"{property_obj.id}: {month:%Y-%m}, with {available:.0f} mm{note}."
                ))

        wettest = max(candidates, key=lambda candidate: candidate[1])
        log_debug("get_first_month_above_precipitation_threshold: no month reaches the threshold")
        return ToolResult(content=(
            f"None of the next {len(candidates)} months reaches {threshold_mm:.0f} mm "
            f"for property {property_obj.id}. The wettest is {wettest[0]:%Y-%m}, "
            f"with {wettest[1]:.0f} mm{wettest[2]}."
        ))

    except Exception as e:
        log_error(f"get_first_month_above_precipitation_threshold: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool()
def get_daily_precipitation_forecast(
    run_context: RunContext, feature_id: str, forecast_days: int = 1
) -> ToolResult:
    """
    Retrieves the precipitation forecast (mm) for a specific target day of the rural property.

    params:
        feature_id (str): Identifier (id) of the registered feature.
        forecast_days (int): Target day to forecast, between 1 and 32. Defaults to 1.

    Return:
        ToolResult: Text with the precipitation forecast for the chosen day.
    """
    try:
        log_debug(f"get_daily_precipitation_forecast: feature_id={feature_id}, forecast_days={forecast_days}")
        if not 1 <= forecast_days <= 32:
            log_warning(f"forecast_days fora do intervalo permitido: {forecast_days}")
            return ToolResult(content=_invalid_range(1, 32, forecast_days))

        property_obj = resolve_feature(run_context, feature_id)
        if property_obj is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))
        latitude, longitude = property_obj.get_centroid()

        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": "precipitation_sum",
            "timezone": "America/Sao_Paulo",
            "forecast_days": forecast_days,
            "models": "ncep_gefs05",
        }
        responses = openmeteo.weather_api(ENSEMBLE_URL, params=params, timeout=_REQUEST_TIMEOUT_S)
        response = responses[0]

        daily = response.Daily()
        daily_variables = [
            daily.Variables(i) for i in range(daily.VariablesLength())
        ]
        precipitation_members = [
            v.ValuesAsNumpy()
            for v in daily_variables
            if v.Variable() == Variable.precipitation
        ]

        if not precipitation_members:
            log_warning(f"get_daily_precipitation_forecast: ensemble sem precipitação ({property_obj.id})")
            return ToolResult(
                content=(
                    "Erro ao consultar a previsão de precipitação: nenhum dado de "
                    "chuva disponível para a data solicitada."
                )
            )

        members_array = np.array(precipitation_members)

        last_day_values = members_array[:, -1]

        if np.all(np.isnan(last_day_values)):
            log_warning(f"get_daily_precipitation_forecast: sem dados para o dia {forecast_days} ({property_obj.id})")
            return ToolResult(
                content=(
                    "Erro ao consultar a previsão de precipitação: sem dados para o "
                    "dia solicitado."
                )
            )

        q1 = float(np.nanquantile(last_day_values, 0.25))
        q3 = float(np.nanquantile(last_day_values, 0.75))

        target_date = _daily_dates(daily)[-1].isoformat()

        content = (
            f"Daily precipitation forecast (ensemble quartiles) for property "
            f"{property_obj.id} ({latitude:.4f}, {longitude:.4f}) "
            f"on {target_date} (day {forecast_days}):\n"
            f"Q1 (lower): {q1:.1f} mm / Q3 (upper): {q3:.1f} mm"
        )

        log_debug(f"get_daily_precipitation_forecast: Q1={q1:.1f}mm Q3={q3:.1f}mm ({property_obj.id})")
        return ToolResult(content=content)

    except Exception as e:
        log_error(f"get_daily_precipitation_forecast: {e}", exc_info=True)
        return ToolResult(content=_unexpected_error(e))

_SEASON_DISCLAIMER = (
    "These are climatological medians (P50) from historical data, not a "
    "forecast for a specific year; the actual timing can vary by weeks."
)


def _season_date_text(
    season_date: datetime.date | None, doy: int | None
) -> str:
    """Formats a climatological date and its day-of-year, when available."""
    if season_date is None:
        return "an unknown date"
    if doy is None:
        return season_date.isoformat()
    return f"{season_date.isoformat()} (DOY {doy})"


def _season_lookup_error(
    lookup: RainSeasonLookup, what: str, property_obj: Feature,
    latitude: float, longitude: float,
) -> str | None:
    """Friendly text for lookups that did not produce a season."""
    if lookup.status == STATUS_NOT_CONFIGURED:
        return (
            f"{what} for property {property_obj.id} is unavailable: the "
            "rain-season climatology database is not configured on this "
            "server (POSTGRES_* environment variables are missing)."
        )
    if lookup.status == STATUS_DATABASE_ERROR:
        return (
            f"{what} for property {property_obj.id} is temporarily "
            "unavailable because the rain-season climatology database could "
            "not be reached. Please try again later."
        )
    if lookup.status == STATUS_NO_SEASON:
        return (
            f"No rain season is defined for property {property_obj.id} "
            f"({latitude:.4f}, {longitude:.4f}) in the climatology: the point "
            "is outside the mapped domain or has no seasonal cycle."
        )
    return None


def _rain_season_onset_content(
    lookup: RainSeasonLookup,
    property_obj: Feature,
    latitude: float,
    longitude: float,
) -> str:
    error = _season_lookup_error(
        lookup, "Rain-season onset", property_obj, latitude, longitude
    )
    if error is not None:
        return error

    start = _season_date_text(lookup.start_date, lookup.start_doy)
    end = _season_date_text(lookup.end_date, lookup.end_doy)
    location = f"property {property_obj.id} ({latitude:.4f}, {longitude:.4f})"

    if lookup.phase == PHASE_RAINY:
        return (
            f"The rainy season is already underway for {location}. It "
            f"typically begins around {start} and ends around {end}. "
            f"{_SEASON_DISCLAIMER}"
        )
    if lookup.phase == PHASE_DRY:
        return (
            f"The next rainy season for {location} is expected to begin "
            f"around {start} and end around {end}. {_SEASON_DISCLAIMER}"
        )

    if lookup.start_date is None:
        return (
            f"The rainy season end for {location} is expected around {end}. "
            "The start date is not available in the climatology. "
            f"{_SEASON_DISCLAIMER}"
        )
    return (
        f"The most recent rainy season for {location} began around {start}. "
        "The end date is not available in the climatology. "
        f"{_SEASON_DISCLAIMER}"
    )


def _rain_season_end_content(
    lookup: RainSeasonLookup,
    property_obj: Feature,
    latitude: float,
    longitude: float,
) -> str:
    error = _season_lookup_error(
        lookup, "Rain-season end", property_obj, latitude, longitude
    )
    if error is not None:
        return error

    start = _season_date_text(lookup.start_date, lookup.start_doy)
    end = _season_date_text(lookup.end_date, lookup.end_doy)
    location = f"property {property_obj.id} ({latitude:.4f}, {longitude:.4f})"

    if lookup.phase == PHASE_RAINY:
        return (
            f"The current rainy season for {location} is expected to end "
            f"around {end}; it began around {start}. {_SEASON_DISCLAIMER}"
        )
    if lookup.phase == PHASE_DRY:
        return (
            f"The dry season is currently underway for {location}. The next "
            f"rainy season is expected to begin around {start} and end around "
            f"{end}. {_SEASON_DISCLAIMER}"
        )

    if lookup.end_date is None:
        return (
            f"The end of the rainy season is not available in the "
            f"climatology for {location}."
        )
    return (
        f"The next rain-season end for {location} is expected around {end}. "
        "The start date is not available in the climatology. "
        f"{_SEASON_DISCLAIMER}"
    )


@tool()
def get_rain_season_onset_forecast(
    run_context: RunContext, feature_id: str
) -> ToolResult:
    """
    Gives the typical (climatological) start date of the rainy season for the
    rural property.

    The value comes from a 0.1-degree historical climatology: it is the median
    day-of-year on which the rain season starts (P50 over the years), not a
    forecast for a specific year. The actual onset can vary by weeks.

    Use this when the user asks when the rains start/return (e.g. "quando
    começa a chuva?", "quando volta a chover?"). Do not use it for a specific
    day's rain (use `get_daily_precipitation_forecast`) or for monthly totals
    (use `get_monthly_precipitation_forecast`).

    If the rainy season is already underway, the answer says so and also gives
    the expected end date. If the location has no defined rain season, the tool
    explains that instead of returning a fake date. A missing database
    configuration or an unreachable database returns a friendly message and
    does not break the run.

    params:
        feature_id (str): Identifier (id) of the registered feature.

    Return:
        ToolResult: Text with the typical rain-season start date (YYYY-MM-DD,
        plus DOY), the expected season window when available, and a note that
        the value is a climatological median.
    """
    try:
        log_debug(f"get_rain_season_onset_forecast: feature_id={feature_id}")
        property_obj = resolve_feature(run_context, feature_id)
        if property_obj is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))
        latitude, longitude = property_obj.get_centroid()

        lookup = get_rain_season(latitude, longitude, datetime.date.today())
        content = _rain_season_onset_content(
            lookup, property_obj, latitude, longitude
        )

        log_debug(
            f"get_rain_season_onset_forecast: status={lookup.status} "
            f"phase={lookup.phase} ({property_obj.id})"
        )
        return ToolResult(content=content)

    except Exception as e:
        log_error(f"get_rain_season_onset_forecast: {e}", exc_info=True)
        return ToolResult(content=_unexpected_error(e))


@tool()
def get_dry_season_onset_forecast(
    run_context: RunContext, feature_id: str
) -> ToolResult:
    """
    Gives the typical (climatological) end date of the rainy season -- i.e.
    the start of the dry season -- for the rural property.

    The value comes from a 0.1-degree historical climatology: it is the median
    day-of-year on which the rain season ends (P50 over the years), not a
    forecast for a specific year. The actual end can vary by weeks.

    Use this when the user asks when the rains stop/end or when the dry season
    starts (e.g. "quando termina a chuva?", "quando começa a seca?"). Do not use
    it for a specific day's rain (use `get_daily_precipitation_forecast`) or for
    monthly totals (use `get_monthly_precipitation_forecast`).

    While the rainy season is underway, the answer gives the expected end date
    and when that season began. During the dry season it says so and gives the
    next season's expected end. If the location has no defined rain season, the
    tool explains that instead of returning a fake date. A missing database
    configuration or an unreachable database returns a friendly message and
    does not break the run.

    params:
        feature_id (str): Identifier (id) of the registered feature.

    Return:
        ToolResult: Text with the typical rain-season end date (YYYY-MM-DD,
        plus DOY), the season window when available, and a note that the value
        is a climatological median.
    """
    try:
        log_debug(f"get_dry_season_onset_forecast: feature_id={feature_id}")
        property_obj = resolve_feature(run_context, feature_id)
        if property_obj is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))
        latitude, longitude = property_obj.get_centroid()

        lookup = get_rain_season(latitude, longitude, datetime.date.today())
        content = _rain_season_end_content(
            lookup, property_obj, latitude, longitude
        )

        log_debug(
            f"get_dry_season_onset_forecast: status={lookup.status} "
            f"phase={lookup.phase} ({property_obj.id})"
        )
        return ToolResult(content=content)

    except Exception as e:
        log_error(f"get_dry_season_onset_forecast: {e}", exc_info=True)
        return ToolResult(content=_unexpected_error(e))

@tool()
def get_temperature_forecast(
    run_context: RunContext, feature_id: str, forecast_days: int = 16
) -> ToolResult:
    """
    Retrieves the daily maximum and minimum temperature forecast (°C) for the rural property.

    params:
        feature_id (str): Identifier (id) of the registered feature.
        forecast_days (int): Number of forecast days, between 1 and 16. Defaults to 16.

    Return:
        ToolResult: Text with the daily temperature forecast (date, max, min).
    """
    try:
        log_debug(f"get_temperature_forecast: feature_id={feature_id}, forecast_days={forecast_days}")
        if not 1 <= forecast_days <= 16:
            log_warning(f"forecast_days fora do intervalo permitido: {forecast_days}")
            return ToolResult(content=_invalid_range(1, 16, forecast_days))

        property_obj = resolve_feature(run_context, feature_id)
        if property_obj is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))
        latitude, longitude = property_obj.get_centroid()

        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": ["temperature_2m_max", "temperature_2m_min"],
            "forecast_days": forecast_days,
        }
        responses = openmeteo.weather_api(FORECAST_URL, params=params, timeout=_REQUEST_TIMEOUT_S)
        response = responses[0]

        daily = response.Daily()
        temp_max = daily.Variables(0).ValuesAsNumpy()
        temp_min = daily.Variables(1).ValuesAsNumpy()
        dates = _daily_dates(daily)

        lines = []
        for date, t_max, t_min in zip(dates, temp_max, temp_min):
            t_max_val = float(t_max) if t_max == t_max else 0.0
            t_min_val = float(t_min) if t_min == t_min else 0.0
            lines.append(
                f"{date.isoformat()}: max {t_max_val:.1f} °C / min {t_min_val:.1f} °C"
            )

        content = (
            f"Temperature forecast for property "
            f"{property_obj.id} ({latitude:.4f}, {longitude:.4f}):\n"
            + "\n".join(lines)
        )

        log_debug(f"get_temperature_forecast: {len(lines)} dias retornados ({property_obj.id})")
        return ToolResult(content=content)

    except Exception as e:
        log_error(f"get_temperature_forecast: {e}", exc_info=True)
        return ToolResult(content=_unexpected_error(e))
