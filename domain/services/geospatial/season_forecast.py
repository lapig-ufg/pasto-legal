"""Rain-season climatology backed by PostGIS.

The ``geo.start_rain_season`` and ``geo.end_rain_season`` tables hold a
0.1-degree grid of the climatological median day-of-year (DOY, P50 over the
historical record) on which the Brazilian rain season starts and ends.

A missing row means "no rain season is defined at that point" (ocean, outside
the mapped domain, or no seasonal cycle). That is a valid answer, never an
error or a zero.

Dates are computed in Python from the ``doy`` column instead of reading the
stored ``season_date`` column: ``season_date`` is frozen at load time and goes
stale as the calendar moves. The rule matches ``geo.doy_to_season_date`` -- a
DOY before today's DOY belongs to the next calendar year, a DOY on or after it
belongs to the current calendar year.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

import psycopg

from semente.configs.config import config
from semente.logging import log_error

# Both tables use the same CRS as the rest of the geo schema (SIRGAS 2000).
_SRID = 4674
_CONNECT_TIMEOUT_S = 5

# One point lookup, both grids. Each scalar subquery is capped with LIMIT 1
# because a point exactly on a shared cell edge can intersect two cells.
_SEASON_DOYS_SQL = f"""
WITH p AS (
    SELECT ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), {_SRID}) AS g
)
SELECT
    (SELECT s.doy
       FROM geo.start_rain_season s, p
      WHERE ST_Intersects(s.geometry, p.g)
      LIMIT 1) AS start_doy,
    (SELECT e.doy
       FROM geo.end_rain_season e, p
      WHERE ST_Intersects(e.geometry, p.g)
      LIMIT 1) AS end_doy
"""

STATUS_OK = "ok"
STATUS_NO_SEASON = "no_season"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_DATABASE_ERROR = "database_error"

PHASE_RAINY = "rainy"
PHASE_DRY = "dry"
PHASE_UNKNOWN = "unknown"

NO_SEASON_MESSAGE = "No rain season is defined for this location."
NO_SEASON_END_MESSAGE = "No end of the rainy season is defined for this location."
NOT_CONFIGURED_MESSAGE = (
    "Rain-season climatology is not configured on this server."
)
DATABASE_ERROR_MESSAGE = (
    "Rain-season climatology is temporarily unavailable."
)
RAINY_STARTED_MESSAGE = "The rainy season has already begun for this location."
DRY_UNDERWAY_MESSAGE = "The dry season is currently underway."


@dataclass(frozen=True)
class RainSeasonLookup:
    """Result of a rain-season climatology lookup for one coordinate.

    ``status`` tells whether the lookup itself succeeded and whether a season
    exists. When ``status`` is ``ok``, ``start_doy``/``end_doy`` describe what
    the grids contain and ``start_date``/``end_date`` are the dates of the
    current or next season (both may be ``None`` when that grid has no value).
    """

    start_doy: int | None = None
    end_doy: int | None = None
    start_date: datetime.date | None = None
    end_date: datetime.date | None = None
    phase: str = PHASE_UNKNOWN
    status: str = STATUS_OK


def _database_settings() -> dict | None:
    """Connection kwargs from ``POSTGRES_*``, or None when not configured.

    The app may run on SQLite (``DATABASE_TYPE=sqlite``) while the climatology
    still lives in PostGIS, so these variables are independent from the app
    database. They are already required in production.
    """
    host = config.POSTGRES_HOST
    dbname = config.POSTGRES_DBNAME
    user = config.POSTGRES_USER
    password = config.POSTGRES_PASSWORD

    if not (host and dbname and user and password):
        log_error(
            "season_forecast: POSTGRES_HOST/POSTGRES_DBNAME/POSTGRES_USER/"
            "POSTGRES_PASSWORD are not configured"
        )
        return None

    return {
        "host": host,
        "port": config.POSTGRES_PORT or 5432,
        "dbname": dbname,
        "user": user,
        "password": password,
        "connect_timeout": _CONNECT_TIMEOUT_S,
    }


def _fetch_season_doys(
    latitude: float, longitude: float
) -> tuple[int | None, int | None, str]:
    """Reads the start/end DOY at a coordinate.

    Returns ``(start_doy, end_doy, status)``. Missing values are legitimate:
    ``status`` is then ``no_season``. Connection/query failures never raise;
    they come back as ``database_error`` (or ``not_configured``) so the tools
    can answer with a friendly message instead of breaking the run.
    """
    settings = _database_settings()
    if settings is None:
        return None, None, STATUS_NOT_CONFIGURED

    try:
        with psycopg.connect(**settings) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    _SEASON_DOYS_SQL,
                    {"lon": longitude, "lat": latitude},
                )
                row = cursor.fetchone()
    except psycopg.Error as error:
        log_error(f"season_forecast: database lookup failed: {error}")
        return None, None, STATUS_DATABASE_ERROR

    start_doy, end_doy = row if row is not None else (None, None)
    if start_doy is None and end_doy is None:
        return None, None, STATUS_NO_SEASON

    return start_doy, end_doy, STATUS_OK


def _doy_to_date(doy: int, year: int) -> datetime.date:
    """DOY in a given calendar year, leap-year safe."""
    return datetime.date(year, 1, 1) + datetime.timedelta(days=doy - 1)


def _next_occurrence(doy: int, reference: datetime.date) -> datetime.date:
    """First date with this DOY on or after ``reference``."""
    candidate = _doy_to_date(doy, reference.year)
    if candidate < reference:
        candidate = _doy_to_date(doy, reference.year + 1)
    return candidate


def _previous_occurrence(doy: int, reference: datetime.date) -> datetime.date:
    """Last date with this DOY on or before ``reference``."""
    candidate = _doy_to_date(doy, reference.year)
    if candidate > reference:
        candidate = _doy_to_date(doy, reference.year - 1)
    return candidate


def _align_season(
    start_doy: int | None,
    end_doy: int | None,
    today: datetime.date,
) -> tuple[datetime.date | None, datetime.date | None, str]:
    """Places the start/end DOYs into one coherent current-or-next season.

    The start is the anchor: the season that matters now is the one whose
    start is the most recent one on/before today. Its end is the first end
    occurrence on/after that start, which also fixes the common case where the
    end DOY is numerically smaller than the start DOY (the end then belongs to
    the following calendar year).

    If today is already past that end, the rainy season is over and the next
    season is returned instead.
    """
    if start_doy is not None and end_doy is not None:
        current_start = _previous_occurrence(start_doy, today)
        current_end = _next_occurrence(end_doy, current_start)
        if today <= current_end:
            return current_start, current_end, PHASE_RAINY

        next_start = _next_occurrence(
            start_doy, today + datetime.timedelta(days=1)
        )
        next_end = _next_occurrence(end_doy, next_start)
        return next_start, next_end, PHASE_DRY

    if start_doy is not None:
        start_date = _previous_occurrence(start_doy, today)
        phase = PHASE_RAINY if today == start_date else PHASE_UNKNOWN
        return start_date, None, phase

    if end_doy is not None:
        return None, _next_occurrence(end_doy, today), PHASE_UNKNOWN

    return None, None, PHASE_UNKNOWN


def get_rain_season(
    latitude: float,
    longitude: float,
    current_date: datetime.date | None = None,
) -> RainSeasonLookup:
    """Looks up the current-or-next rain season at a coordinate.

    The returned dates are climatological medians (P50) -- a typical timing,
    not a forecast for a specific year.
    """
    today = current_date or datetime.date.today()
    start_doy, end_doy, status = _fetch_season_doys(latitude, longitude)
    if status != STATUS_OK:
        return RainSeasonLookup(status=status)

    start_date, end_date, phase = _align_season(start_doy, end_doy, today)
    return RainSeasonLookup(
        start_doy=start_doy,
        end_doy=end_doy,
        start_date=start_date,
        end_date=end_date,
        phase=phase,
        status=STATUS_OK,
    )


def _status_message(status: str) -> str | None:
    if status == STATUS_NOT_CONFIGURED:
        return NOT_CONFIGURED_MESSAGE
    if status == STATUS_DATABASE_ERROR:
        return DATABASE_ERROR_MESSAGE
    if status == STATUS_NO_SEASON:
        return NO_SEASON_MESSAGE
    return None


def get_rain_onset(
    latitude: float, longitude: float, current_date: datetime.date
) -> str:
    """Rain-season start as an ISO date or a fixed explanatory message.

    Kept for the bulletin (``analysis_tools.py``), which formats ISO dates and
    translates the fixed messages. Use :func:`get_rain_season` for structured
    data.
    """
    lookup = get_rain_season(latitude, longitude, current_date)

    message = _status_message(lookup.status)
    if message is not None:
        return message

    if lookup.start_date is None:
        return NO_SEASON_MESSAGE
    if lookup.phase == PHASE_RAINY:
        return RAINY_STARTED_MESSAGE
    return lookup.start_date.isoformat()


def get_dry_season_onset(
    latitude: float, longitude: float, current_date: datetime.date
) -> str:
    """Rain-season end as an ISO date or a fixed explanatory message.

    Kept for the bulletin (``analysis_tools.py``). Use
    :func:`get_rain_season` for structured data.
    """
    lookup = get_rain_season(latitude, longitude, current_date)

    message = _status_message(lookup.status)
    if message is not None:
        return message

    if lookup.end_date is None:
        return NO_SEASON_END_MESSAGE
    if lookup.phase == PHASE_DRY:
        return DRY_UNDERWAY_MESSAGE
    return lookup.end_date.isoformat()
