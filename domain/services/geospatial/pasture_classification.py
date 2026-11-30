import time
import traceback

from dataclasses import dataclass
from typing import Literal, Optional, Tuple

import ee
import numpy as np
import PIL
import xarray as xr

from semente.logging import log_error, log_info, log_warning

from domain.services.geospatial import raster_layers, raster_render
from domain.services.geospatial.gee import _FEATURE_BUFFER, _IMAGE_DIMENSION
from domain.services.geospatial.mapbiomas import (
    CLASSIFICATION_ASSET,
    NOT_PASTURE_PROBABILITY_MAX,
    PASTURE_CLASS,
    PASTURE_PROBABILITY_MIN,
    latest_classification_year,
    latest_sample_probability_year,
    sample_probability_asset,
)
from domain.services.geospatial.pasture_cache import (
    dataset_exists,
    load_dataset,
    save_cache,
)
from domain.services.geospatial.xee_grid import (
    _native_crs,
    _utm_grid,
    grid_for_roi,
    resample_nearest,
    source_grid_from_dataset,
)


_EMBEDDING_ASSET = "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL"

# AlphaEarth annual embeddings are only published for 2017-2025.
_EMBEDDING_FIRST_YEAR = 2017
_EMBEDDING_LAST_YEAR = 2025

_SAMPLE_BUFFER_DISTANCE = 3000

_NUM_POINTS_PASTURE = 600
_NUM_POINTS_NOT_PASTURE = 4400

_RF_TREES = 100

_SCALE = 10

_MASK_VALUE = -32768

# Bump sempre que a lógica de amostragem/treino/classificação mudar — invalida
# cache antigo em vez de servir resultado stale de uma versão anterior do algoritmo.
_CACHE_VERSION = "v3"


class PastureYearUnavailableError(ValueError):
    """Requested pasture-map year is outside the on-the-fly data availability."""


def latest_on_the_fly_pred_year() -> int:
    """Newest prediction year with both embedding and probability samples."""
    return min(latest_sample_probability_year(), _EMBEDDING_LAST_YEAR)


def resolve_pasture_years(
    pred_year: Optional[int] = None, train_year: Optional[int] = None
) -> Tuple[int, int]:
    """Resolve the (train_year, pred_year) pair used by the on-the-fly layers.

    ``pred_year`` defaults to the newest year available (2025) and
    ``train_year`` is always ``pred_year - 1`` unless explicitly provided.
    Requests above the available AlphaEarth series raise a dedicated error so
    callers can tell the user the year is unavailable instead of silently
    falling back to a different year.
    """
    latest_pred_year = latest_on_the_fly_pred_year()
    resolved_pred_year = int(pred_year) if pred_year is not None else latest_pred_year

    if resolved_pred_year > latest_pred_year:
        raise PastureYearUnavailableError(
            f"Mapa de pastagem para {resolved_pred_year} indisponível: a série "
            f"AlphaEarth vai até {latest_pred_year}. O ano mais recente "
            f"disponível é {latest_pred_year}."
        )

    resolved_train_year = (
        int(train_year) if train_year is not None else resolved_pred_year - 1
    )

    if not (_EMBEDDING_FIRST_YEAR <= resolved_train_year <= _EMBEDDING_LAST_YEAR):
        raise PastureYearUnavailableError(
            f"Ano de treino {resolved_train_year} indisponível: a série AlphaEarth "
            f"cobre {_EMBEDDING_FIRST_YEAR}-{_EMBEDDING_LAST_YEAR}."
        )

    return resolved_train_year, resolved_pred_year


def _embedding(roi: ee.Geometry, year: int) -> ee.Image:
    """
    Annual V1 embedding for the given year, in the asset's native CRS.

    Args:
        roi (ee.Geometry): Property geometry (used to filter the collection).
        year (int): Target year.

    Returns:
        ee.Image: First annual image from the GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL
        asset intersecting the roi, without resampling or scaling.
    """
    if year < _EMBEDDING_FIRST_YEAR or year > _EMBEDDING_LAST_YEAR:
        raise PastureYearUnavailableError(
            f"Satellite Embedding {year} indisponível: a série AlphaEarth cobre "
            f"{_EMBEDDING_FIRST_YEAR}-{_EMBEDDING_LAST_YEAR}."
        )

    collection = (
        ee.ImageCollection(_EMBEDDING_ASSET)
        .filterBounds(roi)
        .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
    )
    if collection.size().getInfo() == 0:
        raise ValueError(
            f"Satellite Embedding {year} not yet available for this property."
        )
    return collection.first()


def _samples(roi: ee.Geometry, train_year: int) -> Tuple[ee.FeatureCollection, ee.List]:
    """
    Sample pasture/not-pasture points using the filtered probability asset + the
    training-year embedding.

    The probability image is labelled as pasture where ``>= 50`` and as
    not-pasture where ``< 20``; the ambiguous 20-49 range is masked out so it
    contributes no samples. Sampling is stratified and balanced per class:
    `_NUM_POINTS_PASTURE` points for pasture (class 1) and
    `_NUM_POINTS_NOT_PASTURE` for not-pasture (class 0), within a
    `_SAMPLE_BUFFER_DISTANCE` m buffer around the property. `numPoints=0`
    prevents classes outside `classValues` from producing any samples.

    Args:
        roi (ee.Geometry): Property geometry.
        train_year (int): Training year (probability samples + embedding).

    Returns:
        Tuple[ee.FeatureCollection, ee.List]: FeatureCollection with the samples
        ("pasto" band + embedding bands) and the list of embedding band names.
    """
    probability = ee.Image(sample_probability_asset(train_year)).select("b1")
    is_pasture = probability.gte(PASTURE_PROBABILITY_MIN)
    is_not_pasture = probability.lt(NOT_PASTURE_PROBABILITY_MAX)
    label = (
        is_pasture.rename("pasto")
        .updateMask(is_pasture.Or(is_not_pasture))
    )
    embedding = _embedding(roi=roi, year=train_year)
    feature_collection = label.addBands(embedding).stratifiedSample(
        numPoints=0,
        classValues=[1, 0],
        classPoints=[_NUM_POINTS_PASTURE, _NUM_POINTS_NOT_PASTURE],
        classBand="pasto",
        region=roi.buffer(_SAMPLE_BUFFER_DISTANCE),
        scale=_SCALE,
        seed=42,
        geometries=False,
    )
    return feature_collection, embedding.bandNames()


def _area_ha_from_pasto(pasto: xr.DataArray) -> float:
    """
    Area in hectares derived from the binary pasture band (1 = pasture).

    Counts pixels equal to 1 and converts to ha using the per-pixel area
    (`_SCALE`² m² → /1e4 ha).

    Args:
        pasto (xr.DataArray): Binary "pasto" band (1 = pasture, 0 = not-pasture).

    Returns:
        float: Pasture area in hectares.
    """
    return float((pasto.values == 1).sum()) * (_SCALE ** 2) / 1e4


def _render_classification_image(
    roi: ee.Geometry,
    pasto,
    source_grid,
    car_code: str,
    base_year: int,
    coords,
) -> "PIL.Image.Image":
    """Renders the cached classification over the cached satellite base."""
    _PASTURE_COLOR = "#00c800"
    render_grid = grid_for_roi(roi, scale=_SCALE, buffer_m=_FEATURE_BUFFER)
    values = resample_nearest(pasto.values, source_grid, render_grid)
    values = np.nan_to_num(values, nan=0).astype(int)

    base_rgb = raster_layers.get_base_raster(
        roi=roi, feature_key=car_code, year=base_year, grid=render_grid
    )
    return raster_render.render_discrete_map(
        base_rgb=base_rgb,
        values=values,
        coords=coords,
        grid=render_grid,
        class_colors={1: _PASTURE_COLOR},
        class_labels={1: "Pastagem"},
        title=f"Classificação de Pastagem ({base_year})",
        dimension=_IMAGE_DIMENSION,
    )


def _classify(roi: ee.Geometry, train_year: int, pred_year: int) -> Tuple[ee.Image, ee.Image]:
    """
    Train the RandomForest on `train_year` samples and classify `pred_year`'s embedding.

    Args:
        roi (ee.Geometry): Property geometry.
        train_year (int): Training year (probability samples + embedding).
        pred_year (int): Target year for classification.

    Returns:
        Tuple[ee.Image, ee.Image]: (classified binary "pasto" image, the pred_year
        embedding image used for it — reused elsewhere as the CRS/grid reference).
    """
    embedding_check = _embedding(roi=roi, year=pred_year)

    fc, bandnames = _samples(roi=roi, train_year=train_year)
    classifier = ee.Classifier.smileRandomForest(_RF_TREES).train(fc, "pasto", bandnames)
    classified = embedding_check.classify(classifier).rename("pasto").clip(roi)

    return classified, embedding_check


# Small in-process cache so age, biomass mask and classification share a
# single RandomForest training for the same property/year inside one request.
# Keyed by the stable property key + years (never by the user-facing name).
_CLASSIFY_CACHE: dict[tuple[str, int, int], Tuple[ee.Image, ee.Image]] = {}
_CLASSIFY_CACHE_MAX = 8


def _classify_cached(
    roi: ee.Geometry, car_code: str, train_year: int, pred_year: int
) -> Tuple[ee.Image, ee.Image]:
    key = (car_code, int(train_year), int(pred_year))
    if key in _CLASSIFY_CACHE:
        # Refresh the insertion order (simple LRU).
        _CLASSIFY_CACHE[key] = _CLASSIFY_CACHE.pop(key)
        return _CLASSIFY_CACHE[key]

    result = _classify(roi=roi, train_year=train_year, pred_year=pred_year)
    _CLASSIFY_CACHE[key] = result
    if len(_CLASSIFY_CACHE) > _CLASSIFY_CACHE_MAX:
        _CLASSIFY_CACHE.pop(next(iter(_CLASSIFY_CACHE)))
    return result


def clear_classify_cache() -> None:
    """Clear the in-process classification cache (mainly for tests)."""
    _CLASSIFY_CACHE.clear()


@dataclass
class ClassificationAnalysis:
    """Pasture classification result, from either source."""

    area_pasto_ha: float
    image: "PIL.Image.Image"
    pred_year: int
    train_year: Optional[int]
    source: Literal["on_the_fly", "mapbiomas"]
    cached: bool = False


def classify_pasture(roi: ee.Geometry, car_code: str, pred_year: int = None, train_year: int = None) -> ClassificationAnalysis:
    """
    Classify pasture/not-pasture for the most recent available year and map the property.

    The classification runs entirely on GEE (server-side, `smileRandomForest`,
    trained with the filtered pasture-probability asset + Satellite Embedding for
    the training year) and predicts over the embedding of the following year.
    Xee only downloads the resulting raster (a single binary band) into a zarr +
    png cache (`pasture_cache_storage`: local `tmp/` in `development`, S3 bucket
    in `production`/`stagging`) — subsequent calls for the same property/year
    read the cache and do not touch GEE.

    Args:
        roi (ee.Geometry): Property geometry (MultiPolygon).
        car_code (str): CAR code(s) of the property — used as the cache key.
        pred_year (int, optional): Target year for classification. Defaults to the
            newest year available in AlphaEarth (2025).
        train_year (int, optional): Training year (probability samples + embedding).
            Defaults to ``pred_year - 1``.

    Returns:
        ClassificationAnalysis: area, map image, reference years and cache status.
    """
    train_year, pred_year = resolve_pasture_years(
        pred_year=pred_year, train_year=train_year
    )

    try:
        cache_key = f"{pred_year}_{_CACHE_VERSION}"

        if dataset_exists(car_code, cache_key, kind="pasture"):
            dataset = load_dataset(car_code, cache_key, kind="pasture")
            pasto = dataset["pasto"].isel(time=0)
            area_ha = _area_ha_from_pasto(pasto)
            source_grid = source_grid_from_dataset(dataset, "pasto")
            image = _render_classification_image(
                roi=roi,
                pasto=pasto,
                source_grid=source_grid,
                car_code=car_code,
                base_year=pred_year,
                coords=roi.coordinates().getInfo(),
            )
            log_info(f"[{car_code}] pasture cache hit ({pred_year}): {area_ha} ha")
            return ClassificationAnalysis(
                area_pasto_ha=round(area_ha, 4),
                image=image,
                pred_year=pred_year,
                train_year=train_year,
                source="on_the_fly",
                cached=True,
            )

        start = time.perf_counter()

        classified, embedding_check = _classify_cached(
            roi=roi, car_code=car_code, train_year=train_year, pred_year=pred_year
        )

        ts = ee.Date(f"{pred_year}-01-01").millis()
        collection = ee.ImageCollection([classified.set("system:time_start", ts)])
        crs = _native_crs(embedding_check)
        transform, width, height = _utm_grid(roi=roi, crs=crs, scale=_SCALE)

        dataset = xr.open_dataset(
            collection, engine="ee", crs=crs, crs_transform=transform,
            shape_2d=(width, height), mask_and_scale=False, ee_mask_value=_MASK_VALUE,
        ).load()
        dataset = raster_layers._cast_loaded_dataset(dataset, "int16")

        pasto = dataset["pasto"].isel(time=0)
        area_ha = _area_ha_from_pasto(pasto)
        source_grid = source_grid_from_dataset(dataset, "pasto")

        image = _render_classification_image(
            roi=roi,
            pasto=pasto,
            source_grid=source_grid,
            car_code=car_code,
            base_year=pred_year,
            coords=roi.coordinates().getInfo(),
        )
        save_cache(car_code, cache_key, dataset, image)

        log_info(f"[{car_code}] classify_pasture {pred_year}: {area_ha} ha em {time.perf_counter() - start:.2f}s")

        return ClassificationAnalysis(
            area_pasto_ha=round(area_ha, 4),
            image=image,
            pred_year=pred_year,
            train_year=train_year,
            source="on_the_fly",
            cached=False,
        )

    except ValueError as error:
        log_error(traceback.format_exc())
        raise RuntimeError(f"[{car_code}] {error}")
    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(f"[{car_code}] Earth Engine failed while classifying pasture: {error}")
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(f"[{car_code}] Unexpected error while classifying pasture: {error}")


def _static_pasture_image(roi: ee.Geometry, year: int) -> ee.Image:
    """Binary MapBiomas pasture mask (class 15) for the given year."""
    return (
        ee.Image(CLASSIFICATION_ASSET)
        .select(f"classification_{year}")
        .eq(PASTURE_CLASS)
        .rename("pasto")
        .clip(roi)
    )


def get_pasture_classification_static(roi: ee.Geometry, car_code: str, year: int = None) -> ClassificationAnalysis:
    """MapBiomas static fallback for the pasture classification."""
    latest_year = latest_classification_year()
    target_year = min(year or latest_year, latest_year)

    image_ee = _static_pasture_image(roi, target_year)
    grid = grid_for_roi(roi, scale=_SCALE, buffer_m=_FEATURE_BUFFER)
    dataset = raster_layers.download_image_dataset(
        image_ee, grid, band_name="pasto", dtype="int16"
    )

    pasto = dataset["pasto"].isel(time=0)
    area_ha = _area_ha_from_pasto(pasto)
    source_grid = source_grid_from_dataset(dataset, "pasto")
    image = _render_classification_image(
        roi=roi,
        pasto=pasto,
        source_grid=source_grid,
        car_code=car_code,
        base_year=target_year,
        coords=roi.coordinates().getInfo(),
    )

    log_info(f"[{car_code}] pasture classification static fallback ({target_year}): {area_ha} ha")
    return ClassificationAnalysis(
        area_pasto_ha=round(area_ha, 4),
        image=image,
        pred_year=target_year,
        train_year=None,
        source="mapbiomas",
        cached=False,
    )


def analyze_pasture_classification(roi: ee.Geometry, car_code: str, year: int = None) -> ClassificationAnalysis:
    """Resolve the best available pasture classification (on-the-fly → MapBiomas)."""
    try:
        return classify_pasture(roi=roi, car_code=car_code, pred_year=year)
    except PastureYearUnavailableError:
        raise
    except Exception as error:
        log_warning(
            f"[{car_code}] classificação estimada indisponível ({error}); "
            "usando o mapeamento estático do MapBiomas"
        )
        return get_pasture_classification_static(roi=roi, car_code=car_code, year=year)


def get_pasture_mask_image(roi: ee.Geometry, pred_year: int = None, train_year: int = None) -> Optional[ee.Image]:
    """
    Binary pasture mask (1 = pasture) as a lazy EE image, for applying to other
    layers (e.g. Time2Graze biomass). Falls back to the MapBiomas map when the
    on-the-fly classification is unavailable.
    """
    try:
        train_year, pred_year = resolve_pasture_years(
            pred_year=pred_year, train_year=train_year
        )
        classified, _ = _classify(roi=roi, train_year=train_year, pred_year=pred_year)
        return classified.gte(1)
    except Exception as error:
        log_warning(f"pasture mask image: classificação indisponível ({error}); usando MapBiomas")
        try:
            latest_year = latest_classification_year()
            return _static_pasture_image(roi, min(pred_year or latest_year, latest_year))
        except Exception as fallback_error:
            log_error(f"pasture mask image: fallback estático também falhou ({fallback_error})")
            return None
