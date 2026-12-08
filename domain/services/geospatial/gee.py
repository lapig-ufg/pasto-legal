import ee
import PIL
import datetime
import requests
import traceback

from io import BytesIO
from typing import List, Optional, Tuple

import numpy as np
from PIL import ImageDraw, ImageFont
from shapely.geometry import shape as shapely_shape

from semente.logging import log_error, log_warning

from semente.configs.config import config

from domain.services.geospatial import raster_layers, raster_render
from domain.services.geospatial.image import draw_corner_label
from domain.services.geospatial.pasture_cache import dataset_exists, load_dataset, save_dataset
from domain.services.geospatial.xee_grid import RasterGrid, grid_for_roi
from domain.services.geospatial.pasture_biomass import (
    DRY_BIOMASS_FACTOR,
    _HISTORY_START_YEAR,
    _annual_biomass_image,
    _gpw_year_available,
    _grassland_mask,
    _latest_gpw_year,
    resolve_gpw_biomass_year,
)
from domain.schemas.property_stats import (
    BiomassStats,
    SoilData,
    SoilStats,
    TopographicStats,
    Value,
)


_FEATURE_BUFFER = 256

_IMAGE_DIMENSION = 512

# Higher resolution used on the property confirmation image so that the
# paddock labels remain readable after WhatsApp compression.
_OVERVIEW_IMAGE_DIMENSION = 1024

_LABEL_FONT_PATH = "assets/fonts/DejaVuSans-Bold.ttf"

_HIGHVOLUME_URL = "https://earthengine-highvolume.googleapis.com"

_T2G_UGPP_ASSET = "projects/wri-lcl-time2graze/assets/ugpp_prod_10m_v1"

_BIOMASS_CACHE_VERSION = "v5"

_GPW_CACHE_VERSION = "v2"

_BIOMASS_PALETTE = raster_render.BIOMASS_PALETTE


class BiomassPeriodUnavailable(ValueError):
    """Nenhum dado de biomassa disponível para o período pedido."""


try:
    credentials = ee.ServiceAccountCredentials(config.GEE_SERVICE_ACCOUNT, config.GEE_KEY_FILE)
    ee.Initialize(credentials, project=config.GEE_PROJECT, opt_url=_HIGHVOLUME_URL)
except Exception as e:
    log_error(f"Authentication failed: {e}")
    raise ValueError("GEE_PROJECT environment variables must be set.")


def _get_base_image(roi: ee.Geometry, year: int = None) -> ee.Image:
    """
    Gera imagem de satélite (mediana) em cor real para um polígono.
    
    Args:
        roi (ee.Geometry): Região de interesse (polígono da fazenda).
        year (int, optional): Ano desejado. Se None, usa a data atual.
        
    Returns:
        ee.Image: Imagem Earth Engine pronta para visualização (RGB, 8-bit).
    """
    try:
        if not year:
            date = datetime.date.today()
        else:
            date = datetime.date(year, 12, 31)  

        s_date = ee.Date.fromYMD(date.year - 1, date.month, 1)
        e_date = s_date.advance(1, 'year')

        # Função de escalonamento para Landsat C2 L2
        def apply_scale_landsat(image: ee.Image):
            """Applies the scale/offset factors to the optical bands (SR_B.*) of a Landsat Collection 2 Level-2 image."""
            optical_bands = image.select('SR_B.').multiply(0.0000275).add(-0.2)
            return image.addBands(optical_bands, None, True)

        needs_scaling = False
        
        if date.year >= 2016:
            asset = "COPERNICUS/S2_SR_HARMONIZED"
            cloud_prop = "CLOUDY_PIXEL_PERCENTAGE"
            visualize_params = {"bands": ["B4", "B3", "B2"], "min": 0, "max": 3000}
            
        elif date.year >= 2013:
            asset = "LANDSAT/LC08/C02/T1_L2"
            cloud_prop = "CLOUD_COVER"
            visualize_params = {"bands": ["SR_B4", "SR_B3", "SR_B2"], "min": 0.0, "max": 0.3}
            needs_scaling = True
            
        elif date.year == 2012:
            asset = "LANDSAT/LE07/C02/T1_L2"
            cloud_prop = "CLOUD_COVER"
            visualize_params = {"bands": ["SR_B3", "SR_B2", "SR_B1"], "min": 0.0, "max": 0.3}
            needs_scaling = True
            
        elif date.year >= 2003:
            asset = "LANDSAT/LT05/C02/T1_L2"
            cloud_prop = "CLOUD_COVER"
            visualize_params = {"bands": ["SR_B3", "SR_B2", "SR_B1"], "min": 0.0, "max": 0.3}
            needs_scaling = True
            
        else:
            asset = "LANDSAT/LE07/C02/T1_L2"
            cloud_prop = "CLOUD_COVER"
            visualize_params = {"bands": ["SR_B3", "SR_B2", "SR_B1"], "min": 0.0, "max": 0.3}
            needs_scaling = True

        image_collection = (ee.ImageCollection(asset)
            .filterBounds(roi)
            .filterDate(s_date, e_date)
            .filter(ee.Filter.lt(cloud_prop, 10))
        )

        if needs_scaling:
            image_collection = image_collection.map(apply_scale_landsat)

        image = image_collection.median().visualize(**visualize_params)
        
        return image
    
    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Falha ao processar as coordenadas no satélite. "
            f"Verifique se as coordenadas da área estão corretas. Detalhes: {str(error)}"
        )
    except requests.exceptions.HTTPError as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"O servidor de imagens do satélite retornou um erro. "
            f"Tente solicitar a imagem novamente em alguns instantes. Detalhes: {str(error)}"
        )
    except requests.exceptions.RequestException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Não foi possível baixar a imagem por falha de conexão. "
            f"Pode haver instabilidade na rede. Detalhes: {str(error)}"
        )
    except PIL.UnidentifiedImageError as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"O arquivo recebido do satélite está corrompido ou num formato inesperado. Detalhes: {str(error)}"
        )
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Ocorreu um erro inesperado ao gerar a imagem da fazenda. Detalhes: {str(error)}"
        )


def retrieve_feature_images(coords: List[List[List[List[float]]]]) -> List[PIL.Image]:
    """
    Gera imagens de satélite individuais para cada polígono da propriedade rural.

    A imagem base é lida do cache zarr e o contorno é desenhado localmente.
    """
    try:
        result_imgs = []
        for _coords in coords:
            roi = ee.Geometry.MultiPolygon([_coords])
            grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
            feature_key = raster_layers.feature_key_from_coords([_coords])
            base_rgb = raster_layers.get_base_raster(
                roi=roi, feature_key=feature_key, grid=grid
            )

            image = PIL.Image.fromarray(base_rgb, mode="RGB")
            image = raster_render.resize_map(image, _IMAGE_DIMENSION)
            image = raster_render.draw_outline(
                image,
                [_coords],
                raster_render.grid_for_image_size(grid, image.size),
                width=3,
            )
            result_imgs.append(image)

        return result_imgs

    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Falha ao processar as coordenadas no satélite. "
            f"Verifique se as coordenadas da área estão corretas. Detalhes: {str(error)}"
        )
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Ocorreu um erro inesperado ao gerar a imagem da fazenda. Detalhes: {str(error)}"
        )


def _paddock_centroid(coords: List[List[List[List[float]]]]) -> Tuple[float, float]:
    """
    Returns the (latitude, longitude) representative point of a paddock
    (GeoJSON MultiPolygon nesting: ``[[shell, hole, ...], ...]``), always
    inside the geometry.

    Note: shapely's ``MultiPolygon(coords)`` constructor expects a different
    nesting (``[(shell, holes), ...]``), so the geometry is built through
    ``shapely.geometry.shape`` instead.
    """
    geometry = shapely_shape({"type": "MultiPolygon", "coordinates": coords})
    point = geometry.representative_point()
    return float(point.y), float(point.x)


def _draw_paddock_labels(
    image: PIL.Image,
    region_bounds: Tuple[float, float, float, float],
    labels: List[Tuple[str, Tuple[float, float]]],
) -> PIL.Image:
    """
    Draws the paddock labels centered on each paddock representative point.

    The satellite thumbnail is rendered for ``region_bounds`` (west, south,
    east, north) preserving its aspect ratio, so the coordinate-to-pixel
    mapping is a linear interpolation over that rectangle.

    Args:
        image: The satellite thumbnail (RGB).
        region_bounds: The geographic bounds rendered in the thumbnail.
        labels: List of (text, (latitude, longitude)) pairs.

    Returns:
        PIL.Image: A copy of the image with the labels drawn.
    """
    west, south, east, north = region_bounds
    width, height = image.size

    span_lon = east - west
    span_lat = north - south
    if span_lon <= 0 or span_lat <= 0:
        return image

    font_size = max(12, int(height * 0.022))
    try:
        font = ImageFont.truetype(_LABEL_FONT_PATH, font_size)
    except IOError:
        font = ImageFont.load_default()

    labeled = image.copy()
    draw = ImageDraw.Draw(labeled)

    for text, (latitude, longitude) in labels:
        x = int((longitude - west) / span_lon * width)
        y = int((north - latitude) / span_lat * height)
        if not (0 <= x < width and 0 <= y < height):
            continue

        # Keep only the paddock number ("Paddock_12" -> "12") and shrink the
        # stroke so the label fits inside small paddocks.
        number = text.rsplit("_", 1)[-1]

        draw.text(
            (x, y),
            number,
            font=font,
            fill=(255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0),
            anchor="mm",
        )

    return labeled


def retrieve_property_overview_image(
    property_coords: List[List[List[List[float]]]],
    paddocks: Optional[List[Tuple[List[List[List[List[float]]]], str]]] = None,
    dimension: int = _OVERVIEW_IMAGE_DIMENSION,
) -> PIL.Image:
    """
    Generates a single satellite image for the property registration
    confirmation, highlighting the property boundaries.

    For a single polygon the image shows its boundary. When paddocks are
    provided, all paddock boundaries are drawn on the same image with a
    numeric label (the paddock number only) at the center of each one,
    using a higher resolution so the labels remain readable.

    Args:
        property_coords: The rural property MultiPolygon coordinates.
        paddocks: Optional list of (paddock coords, label) pairs.
        dimension: Longest side of the generated image, in pixels.

    Returns:
        PIL.Image: Satellite image with boundaries (and paddock labels).

    Raises:
        RuntimeError: On Earth Engine processing, image server, connection,
            image format or unexpected failures.
    """
    try:
        roi = ee.Geometry.MultiPolygon(property_coords)
        grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
        feature_key = raster_layers.feature_key_from_coords(property_coords)
        base_rgb = raster_layers.get_base_raster(
            roi=roi, feature_key=feature_key, grid=grid
        )

        img_pil = PIL.Image.fromarray(base_rgb, mode="RGB")
        img_pil = raster_render.resize_map(img_pil, dimension)
        outline_grid = raster_render.grid_for_image_size(grid, img_pil.size)

        if paddocks:
            for coords, _label in paddocks:
                img_pil = raster_render.draw_outline(
                    img_pil, coords, outline_grid, width=3
                )
        else:
            img_pil = raster_render.draw_outline(
                img_pil, property_coords, outline_grid, width=3
            )

        if paddocks:
            region = roi.buffer(_FEATURE_BUFFER).bounds()
            bounds_info = region.coordinates().getInfo()[0]
            west = min(coord[0] for coord in bounds_info)
            east = max(coord[0] for coord in bounds_info)
            south = min(coord[1] for coord in bounds_info)
            north = max(coord[1] for coord in bounds_info)

            labels = [
                (label, _paddock_centroid(coords))
                for coords, label in paddocks
            ]
            img_pil = _draw_paddock_labels(
                img_pil, (west, south, east, north), labels
            )

        return img_pil

    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Falha ao processar as coordenadas no satélite. "
            f"Verifique se as coordenadas da área estão corretas. Detalhes: {str(error)}"
        )
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Ocorreu um erro inesperado ao gerar a imagem da fazenda. Detalhes: {str(error)}"
        )


def _month_period(year: int, month: int) -> tuple[datetime.date, datetime.date]:
    """
    Período do próprio mês de referência (sem recuar para o mês anterior).

    Args:
        year (int): Ano de referência.
        month (int): Mês de referência.

    Returns:
        tuple[datetime.date, datetime.date]: (início, fim) com fim exclusivo.
    """
    start_date = datetime.date(year, month, 1)
    if month == 12:
        end_date = datetime.date(year + 1, 1, 1)
    else:
        end_date = datetime.date(year, month + 1, 1)
    return start_date, end_date


def _previous_reference_month(year: int, month: int) -> tuple[int, int]:
    """Mês de referência imediatamente anterior (janeiro volta para dezembro)."""
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _latest_complete_reference_month(
    reference_date: Optional[datetime.date] = None,
) -> tuple[int, int]:
    """Último mês de referência já encerrado (mês anterior ao atual).

    O mês corrente ainda está em coleta, então seus dados de UGPP/T2G não são
    finais. Toda consulta mensal deve começar no último mês completo.
    """
    reference_date = reference_date or datetime.date.today()
    return _previous_reference_month(reference_date.year, reference_date.month)


def _reference_month_candidates(
    year: int,
    month: int,
    max_fallbacks: int = 2,
    reference_date: Optional[datetime.date] = None,
) -> list[tuple[int, int]]:
    """
    Lista os meses de referência a tentar, do pedido até os anteriores.

    Pedidos para o mês corrente (ou futuros) são deslocados para o último mês
    completo, pois o mês atual ainda não tem a série UGPP/T2G finalizada.

    Args:
        year (int): Ano de referência solicitado.
        month (int): Mês de referência solicitado.
        max_fallbacks (int): Quantas vezes recuar para o mês anterior.
        reference_date (datetime.date, optional): Data de referência para testes.

    Returns:
        list[tuple[int, int]]: [(ano, mês) solicitado, ..., (ano, mês) recuado].
    """
    latest_complete = _latest_complete_reference_month(reference_date)
    start = (year, month) if (year, month) <= latest_complete else latest_complete

    candidates = [start]
    for _ in range(max(0, max_fallbacks)):
        candidates.append(_previous_reference_month(*candidates[-1]))
    return candidates


def _resolve_requested_month(
    month: Optional[int],
    year: Optional[int],
    reference_date: Optional[datetime.date] = None,
) -> tuple[int, int]:
    """Completa mês/ano omitidos com a última referência mensal completa."""
    latest_year, latest_month = _latest_complete_reference_month(reference_date)
    requested_year = latest_year if year is None else int(year)
    requested_month = latest_month if month is None else int(month)
    return requested_year, requested_month


def _annual_year_candidates(
    year: Optional[int] = None,
    max_fallbacks: int = 2,
    reference_date: Optional[datetime.date] = None,
) -> list[int]:
    """Anos candidatos para biomassa anual, do pedido para os anteriores.

    O ano corrente nunca é usado: ele ainda não tem uma série anual completa.
    Pedidos para o ano corrente (ou futuros) começam no último ano encerrado.
    """
    reference_date = reference_date or datetime.date.today()
    latest_complete_year = reference_date.year - 1
    start = latest_complete_year if year is None else min(int(year), latest_complete_year)
    return [start - offset for offset in range(max(0, max_fallbacks) + 1)]


def _annual_unavailable_message(
    year: Optional[int],
    max_fallbacks: int,
    reference_date: Optional[datetime.date] = None,
) -> str:
    """Mensagem clara quando nenhum ano candidato tem dado anual."""
    reference_date = reference_date or datetime.date.today()
    latest_gpw_year = _latest_gpw_year()
    if year is not None and int(year) >= reference_date.year:
        return (
            f"Ainda não há total anual de biomassa para {int(year)}: o ano corrente "
            f"ainda não está completo. O último ano completo disponível é "
            f"{latest_gpw_year}."
        )
    requested = year if year is not None else reference_date.year - 1
    return (
        f"Não há dados anuais de biomassa para {requested} nem para os "
        f"{max(0, max_fallbacks)} anos anteriores. Anos disponíveis: "
        f"{_HISTORY_START_YEAR} a {latest_gpw_year}."
    )


def _monthly_unavailable_message(year: int, month: int, max_fallbacks: int) -> str:
    """Mensagem clara quando nenhum mês candidato tem dado mensal."""
    return (
        f"Não há dados mensais de biomassa para {month:02d}/{year} nem para os "
        f"{max(0, max_fallbacks)} meses anteriores."
    )


def _get_t2g_biomass_image(
    roi,
    start_year: int,
    start_month: int,
    start_day: int,
    end_year: int,
    end_month: int,
    end_day: int,
    pasture_mask: Optional[ee.Image] = None,
    apply_mask: bool = True,
):
    """
    Computes the accumulated dry biomass image (ton/ha) from UGPP productivity.

    Uses the Global Pasture Watch near-real-time GPP collection (10m UGPP)
    accumulated over the given period, multiplied by the scale factor, LUEmax, the
    IPCC factor (C -> dry biomass) and the ton/ha conversion factor, masked by
    `pasture_mask` or, by default, by Global Pasture Watch grassland areas.

    Args:
        roi (ee.Geometry): Region of interest (farm polygon).
        start_year (int): Start year of the accumulation period.
        start_month (int): Start month of the accumulation period.
        start_day (int): Start day of the accumulation period.
        end_year (int): End year (exclusive) of the accumulation period.
        end_month (int): End month (exclusive) of the accumulation period.
        end_day (int): End day (exclusive) of the accumulation period.
        pasture_mask (ee.Image, optional): Pasture mask; defaults to the GPW grassland map.
        apply_mask (bool): When False, returns the unmasked biomass accumulation.

    Returns:
        tuple[ee.Image, int, int]: (biomass image 'tonC_hec', start year, start month),
        or None if there is no UGPP data for the period/region.
    """
    # DRY_BIOMASS_FACTOR (LUEmax x fator carbono x conversão gC/m²->ton/ha) vem
    # de pasture_biomass.py — mesma constante usada na série histórica GPW, para
    # as duas fontes (T2G mensal e GPW anual) nunca divergirem silenciosamente.
    # O asset NRT do GPW armazena o uGPP como inteiro em centésimos de gC/m²/dia
    # (os valores são ~10x os do antigo ugpp_prod_10m_v1, que usava fator 0.1).
    # TODO: Mudar para 0.01 quando atualizar para o novo asset.
    UGPP_SCALE_FACTOR = 0.1

    start_date = ee.Date.fromYMD(start_year, start_month, start_day)
    end_date = ee.Date.fromYMD(end_year, end_month, end_day)

    n_days = ee.Number(end_date.difference(start_date, 'day'))

    ugpp = ee.ImageCollection(_T2G_UGPP_ASSET)
    ugpp_col = ugpp.filterBounds(roi).filterDate(start_date, end_date)

    # Máscara de pastagem do ano pedido. O mapa de pastagem pode ficar atrás do GPP
    # (ex.: GPP já tem 2025, pastagem só até 2024), então `_grassland_mask` usa o
    # ano publicado mais recente até o pedido em vez de filtrar exatamente o ano.
    if apply_mask:
        if pasture_mask is not None:
            grassland_mask = pasture_mask.gte(1)
        else:
            grassland_mask = _grassland_mask(roi, start_year)

    if ugpp_col.size().eq(0).getInfo():
        log_warning(
            f"_get_t2g_biomass_image returned None: empty UGPP collection "
            f"for period={start_year}/{start_month}/{start_day} - {end_year}/{end_month}/{end_day}"
        )
        return None

    biomass_image: ee.Image = (
        ugpp_col.mean()
        .multiply(ee.Image(n_days))
        .multiply(ee.Image(UGPP_SCALE_FACTOR))
        .multiply(DRY_BIOMASS_FACTOR)
        .clip(roi)
        .rename("tonC_hec")
    )
    if apply_mask:
        biomass_image = biomass_image.updateMask(grassland_mask)

    valid_pixels = biomass_image.reduceRegion(
        reducer=ee.Reducer.count(),
        geometry=roi,
        scale=10,
        maxPixels=1e13,
    ).getInfo()
    if not valid_pixels or not any((count or 0) > 0 for count in valid_pixels.values()):
        log_warning(
            f"_get_t2g_biomass_image returned None: no valid UGPP pixels over the ROI "
            f"for period={start_year}/{start_month}/{start_day} - {end_year}/{end_month}/{end_day}"
        )
        return None

    return biomass_image, start_year, start_month


def _get_t2g_biomass_array(
    roi: ee.Geometry,
    feature_key: str,
    month: int,
    year: int,
    grid: Optional[RasterGrid] = None,
    max_fallbacks: int = 2,
):
    """
    Returns the unmasked T2G biomass array cached on the canonical grid.

    When the requested reference month has no valid UGPP data over the ROI,
    retries up to ``max_fallbacks`` previous months. The cache key includes
    ``max_fallbacks`` so direct-only callers (e.g. the video, with
    ``max_fallbacks=0``) never reuse a cached fallback period.
    """
    grid = grid or grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
    cache_key = raster_layers.layer_cache_key(
        [year, month, max_fallbacks], grid, _BIOMASS_CACHE_VERSION
    )

    if dataset_exists(feature_key, cache_key, kind="biomass_t2g"):
        dataset = load_dataset(feature_key, cache_key, kind="biomass_t2g")
        values = raster_layers.clean_mask_values(
            dataset["tonC_hec"].isel(time=0).values
        )
        if np.isfinite(values).any():
            return (
                values,
                int(dataset.attrs.get("target_year", year)),
                int(dataset.attrs.get("target_month", month)),
            )
        log_warning(
            f"_get_t2g_biomass_array: cached T2G layer for {month}/{year} is empty; "
            "recomputing"
        )

    result = None
    for candidate_year, candidate_month in _reference_month_candidates(
        year, month, max_fallbacks
    ):
        start_date, end_date = _month_period(candidate_year, candidate_month)
        result = _get_t2g_biomass_image(
            roi,
            start_date.year, start_date.month, start_date.day,
            end_date.year, end_date.month, end_date.day,
            apply_mask=False,
        )
        if result is not None:
            if (candidate_year, candidate_month) != (year, month):
                log_warning(
                    f"_get_t2g_biomass_array: sem dados UGPP para "
                    f"{month}/{year}; usando fallback {candidate_month}/{candidate_year}"
                )
            break

    if result is None:
        return None

    biomass_image, target_year, target_month = result
    dataset = raster_layers.download_image_dataset(
        biomass_image, grid, band_name="tonC_hec", dtype="float32"
    )
    values = raster_layers.clean_mask_values(dataset["tonC_hec"].isel(time=0).values)
    if not np.isfinite(values).any():
        log_warning(
            f"_get_t2g_biomass_array: no finite biomass values for "
            f"{target_month}/{target_year}; returning None"
        )
        return None

    dataset.attrs.update(
        {
            "target_year": int(target_year),
            "target_month": int(target_month),
            "requested_year": int(year),
            "requested_month": int(month),
            "grid_hash": grid.hash,
        }
    )
    save_dataset(feature_key, cache_key, dataset, kind="biomass_t2g")

    return values, int(target_year), int(target_month)


def _get_pasture_mask_array(
    roi: ee.Geometry,
    feature_key: str,
    grid: RasterGrid,
) -> np.ndarray:
    # The mask service already falls back to the static MapBiomas map. Do not
    # silently replace a failed mask with an all-ones array: that would compute
    # biomass over the entire property, including non-pasture pixels.
    from domain.services.geospatial.pasture_mask import get_pasture_mask_array

    return get_pasture_mask_array(roi=roi, feature_key=feature_key, grid=grid)


def retrieve_t2g_biomass_image(
    coords: List[List[List[List[float]]]],
    month: int,
    year: int,
    pasture_mask: Optional[ee.Image] = None,
    feature_key: Optional[str] = None,
    max_fallbacks: int = 2,
) -> tuple[PIL.Image.Image, int, int] | None:
    """
    Generates a satellite image with the T2G (Time2Graze) biomass layer overlaid
    for the given reference month, with a colorbar.

    The biomass raster is downloaded once from GEE into a zarr cache and masked
    locally by the cached pasture classification, then rendered over the cached
    satellite base with PIL.

    Args:
        coords: List of coordinates representing the farm MultiPolygon.
        month (int): Reference month (accumulated directly, not the previous month).
        year (int): Reference year.
        pasture_mask: Deprecated; kept for backward compatibility.
        feature_key: Stable cache key for the property.
        max_fallbacks (int): How many previous months to try when the requested
            period has no valid UGPP data. Defaults to 2 (3 months total).

    Returns:
        tuple[PIL.Image.Image, int, int]: (final image with satellite, biomass,
        outline and colorbar, effective year and month), or None when no UGPP
        data is available for the period. If the chosen month has no data,
        falls back up to ``max_fallbacks`` previous months before returning None.

    Raises:
        ValueError: If the area contains no mapped pasture with computable biomass.
        RuntimeError: On processing, server, connection or unexpected failures
            (with a message ready to be relayed to the user).
    """
    try:
        roi = ee.Geometry.MultiPolygon(coords)
        feature_key = feature_key or raster_layers.feature_key_from_coords(coords)
        grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)

        result = _get_t2g_biomass_array(
            roi=roi,
            feature_key=feature_key,
            month=month,
            year=year,
            grid=grid,
            max_fallbacks=max_fallbacks,
        )
        if result is None:
            return None

        biomass, target_year, target_month = result
        if not np.isfinite(biomass).any():
            log_warning(
                f"retrieve_t2g_biomass_image: no finite biomass values for "
                f"{target_month}/{target_year}; returning None"
            )
            return None
        pasture = _get_pasture_mask_array(roi, feature_key, grid)
        inside_roi = raster_render.roi_mask(coords, grid)
        masked = np.where((pasture == 1) & inside_roi, biomass, np.nan)

        if not np.isfinite(masked).any():
            raise ValueError(
                "Não foi possível calcular a biomassa. A área pode não conter pastagem mapeada."
            )

        min_bio_val, max_bio_val = raster_render.robust_range(masked)

        base_rgb = raster_layers.get_base_raster(
            roi=roi, feature_key=feature_key, year=target_year, grid=grid
        )
        img = raster_render.render_continuous_map(
            base_rgb=base_rgb,
            values=masked,
            coords=coords,
            grid=grid,
            palette=_BIOMASS_PALETTE,
            title=f"Biomassa Mensal ({target_month:02d}/{target_year})",
            unit="ton/ha",
            vmin=min_bio_val,
            vmax=max_bio_val,
            # Native grid resolution: one image pixel per 10 m cell, no blur.
            dimension=None,
        )

        return img, target_year, target_month

    except ValueError as error:
        log_error(traceback.format_exc())
        raise error
    except ee.EEException:
        log_error(traceback.format_exc())
        raise RuntimeError(
            "Peça desculpas e informe que houve uma falha de processamento.\n"
            "Peça ao usuário que tente novamente mais tarde."
        )
    except Exception:
        log_error(traceback.format_exc())
        raise RuntimeError(
            "Peça desculpas e informe que houve um erro inesperado.\n"
            "Peça ao usuário que tente novamente mais tarde."
        )

def retrieve_gpw_biomass_image(
    coords: List[List[List[List[float]]]],
    year: int = None,
    feature_key: Optional[str] = None,
) -> tuple[PIL.Image.Image, int]:
    """
    Mapa de biomassa seca de pastagem (Global Pasture Watch), usado como fallback
    quando o T2G não cobre a propriedade (fora da lista fixa de tiles) — cobertura
    nacional/global, sem essa limitação.

    O GPW publica uma imagem por ano. Se `year` for omitido, ou se não houver
    imagem para o ano pedido, usa o ano mais recente disponível no GPW. O raster
    é cacheado em zarr e renderizado localmente.

    Returns:
        tuple[PIL.Image.Image, int]: (mapa renderizado, ano efetivo do GPW).
    """
    roi = ee.Geometry.MultiPolygon(coords)
    feature_key = feature_key or raster_layers.feature_key_from_coords(coords)
    grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)

    gpw_year = resolve_gpw_biomass_year(year)
    if year is not None and gpw_year != year:
        log_warning(
            f"retrieve_gpw_biomass_image: sem imagem GPW para {year}; "
            f"usando o ano mais recente disponível ({gpw_year})"
        )

    key = raster_layers.layer_cache_key([gpw_year], grid, _GPW_CACHE_VERSION)
    values, grid = raster_layers.get_layer_array(
        roi=roi,
        feature_key=feature_key,
        kind="biomass_gpw",
        key=key,
        image_factory=lambda: _annual_biomass_image(roi, gpw_year),
        band_name="t_ha_year",
        grid=grid,
        scale=10,
    )

    inside_roi = raster_render.roi_mask(coords, grid)
    masked = np.where(np.isfinite(values) & inside_roi, values, np.nan)
    if not np.isfinite(masked).any():
        raise ValueError(
            "Não foi possível calcular a biomassa. A área pode não conter pastagem mapeada."
        )

    min_bio_val, max_bio_val = raster_render.robust_range(masked)
    palette = _BIOMASS_PALETTE

    base_rgb = raster_layers.get_base_raster(
        roi=roi, feature_key=feature_key, year=gpw_year, grid=grid
    )
    img = raster_render.render_continuous_map(
        base_rgb=base_rgb,
        values=masked,
        coords=coords,
        grid=grid,
        palette=palette,
        title=f"Biomassa Anual ({gpw_year})",
        unit="ton/ha/ano",
        vmin=min_bio_val,
        vmax=max_bio_val,
        # Native grid resolution: one image pixel per 10 m cell, no blur.
        dimension=None,
    )
    return img, int(gpw_year)


def get_gpw_biomass_image_annual(
    coords: List[List[List[List[float]]]],
    year: Optional[int] = None,
    feature_key: Optional[str] = None,
    max_fallbacks: int = 2,
) -> tuple[PIL.Image.Image, int]:
    """
    Mapa anual de biomassa (GPW), com até ``max_fallbacks`` anos de fallback.

    Diferente de `retrieve_gpw_biomass_image`, esta função nunca troca o ano
    pedido pelo "mais recente" silenciosamente: ela percorre os anos candidatos
    (pedido, anterior, anterior...) e só devolve um mapa quando encontra um ano
    com dado efetivo. O ano corrente nunca entra como candidato.
    """
    candidates = _annual_year_candidates(year, max_fallbacks)
    last_error: Optional[Exception] = None
    for candidate in candidates:
        if candidate < _HISTORY_START_YEAR:
            continue
        if not _gpw_year_available(candidate):
            continue
        try:
            return retrieve_gpw_biomass_image(
                coords, year=candidate, feature_key=feature_key
            )
        except ValueError as error:
            # Ano existe na coleção, mas não tem pastagem mapeada no imóvel.
            last_error = error
            log_warning(
                f"get_gpw_biomass_image_annual: sem biomassa em {candidate}; "
                f"tentando ano anterior. Detalhe: {error}"
            )

    if last_error is not None:
        log_warning(f"get_gpw_biomass_image_annual: {last_error}")
    raise BiomassPeriodUnavailable(
        _annual_unavailable_message(year, max_fallbacks)
    )


BIOMASS_VIDEO_MIN_YEAR = 2025

# The video must use exactly the same ramp as the static biomass maps, so the
# same quantity never changes colour between products (red = low, green = high).
BIOMASS_VIDEO_PALETTE = _BIOMASS_PALETTE


def _iterate_reference_months(
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
) -> tuple[list[tuple[int, int]], tuple[int, int], tuple[int, int]]:
    """
    Valida e normaliza o intervalo de meses de referência para o vídeo de biomassa.

    Regras:
        - O ano inicial não pode ser anterior a 2025 (início da série UGPP/T2G).
        - O intervalo final é limitado ao último mês completo (mês anterior ao
          atual); pedidos além disso são ajustados (clamp) para o limite, sem erro.
        - Meses fora de 1-12 geram erro.

    Args:
        start_year (int): Ano inicial solicitado.
        start_month (int): Mês inicial solicitado.
        end_year (int): Ano final solicitado (inclusivo).
        end_month (int): Mês final solicitado (inclusivo).

    Returns:
        tuple: (lista de (ano, mês) de referência, início efetivo, fim efetivo).

    Raises:
        ValueError: Se ano/mês inicial for inválido, meses fora de 1-12 ou
            intervalo vazio após o clamp.
    """
    complete_limit = _latest_complete_reference_month()
    if not 1 <= start_month <= 12 or not 1 <= end_month <= 12:
        raise ValueError("Os meses informados devem estar entre 1 (janeiro) e 12 (dezembro).")

    if start_year < BIOMASS_VIDEO_MIN_YEAR:
        raise ValueError(
            f"Os dados de biomassa (T2G) estão disponíveis apenas a partir de "
            f"{BIOMASS_VIDEO_MIN_YEAR}. Informe um ano inicial maior ou igual a {BIOMASS_VIDEO_MIN_YEAR}."
        )

    requested_end = (end_year, end_month)

    if requested_end > complete_limit:
        log_warning(
            f"_iterate_reference_months: end {end_year}/{end_month} clamped to last complete reference month {complete_limit[0]}/{complete_limit[1]}"
        )
        end_year, end_month = complete_limit

    effective_start = (start_year, start_month)
    effective_end = (end_year, end_month)

    if effective_start > effective_end:
        raise ValueError(
            "O mês/ano inicial deve ser anterior ou igual ao mês/ano final "
            "(considerando que o período final é limitado ao último mês completo)."
        )

    months: list[tuple[int, int]] = []
    year, month = effective_start
    while (year, month) <= effective_end:
        months.append((year, month))
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1

    return months, effective_start, effective_end


def _retrieve_t2g_biomass_video_cached(
    coords: List[List[List[List[float]]]],
    feature_key: str,
    months: list[tuple[int, int]],
    effective_start: tuple[int, int],
    effective_end: tuple[int, int],
) -> tuple[bytes, tuple[int, int], tuple[int, int], list[tuple[int, int]], float, float] | None:
    roi = ee.Geometry.MultiPolygon(coords)
    grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
    pasture = _get_pasture_mask_array(roi, feature_key, grid)

    frames_data: list[tuple[int, np.ndarray, int, int]] = []
    for ref_year, ref_month in months:
        result = _get_t2g_biomass_array(
            roi=roi,
            feature_key=feature_key,
            month=ref_month,
            year=ref_year,
            grid=grid,
            # No video, cada mês é independente: meses sem dados são omitidos,
            # não substituídos pelo mês anterior (evita frames duplicados).
            max_fallbacks=0,
        )
        if result is None:
            log_warning(
                f"retrieve_t2g_biomass_video: sem dados UGPP para {ref_month}/{ref_year}; frame ignorado"
            )
            continue

        biomass, acc_year, acc_month = result
        masked = np.where(pasture == 1, biomass, np.nan)
        if not np.isfinite(masked).any():
            log_warning(
                f"retrieve_t2g_biomass_video: estatísticas vazias para {ref_month}/{ref_year}; frame ignorado"
            )
            continue

        frames_data.append((ref_year, masked, acc_year, acc_month))

    if len(frames_data) < 2:
        log_warning(
            f"retrieve_t2g_biomass_video: apenas {len(frames_data)} frame(s) com dados UGPP "
            f"para o período {effective_start} - {effective_end}; retornando None"
        )
        return None

    global_min, global_max = raster_render.robust_range(
        np.concatenate(
            [frame[np.isfinite(frame)] for _, frame, _, _ in frames_data]
        )
    )
    frame_months = [(acc_year, acc_month) for _, _, acc_year, acc_month in frames_data]

    base_by_year = {
        year: raster_layers.get_base_raster(
            roi=roi, feature_key=feature_key, year=year, grid=grid
        )
        for year in {acc_year for _, _, acc_year, _ in frames_data}
    }

    frames = []
    for _ref_year, values, acc_year, acc_month in frames_data:
        overlay = raster_render.continuous_rgba(
            values, BIOMASS_VIDEO_PALETTE, global_min, global_max
        )
        frame = raster_render.render_rgba_frame(
            base_rgb=base_by_year[acc_year],
            values=values,
            overlay=overlay,
            coords=coords,
            grid=grid,
            dimension=_IMAGE_DIMENSION,
        )
        # O rótulo de data é desenhado antes de salvar o GIF: além de identificar
        # o frame, garante que frames visualmente idênticos não sejam fundidos
        # pelo encoder do Pillow (o que quebraria a correspondência com frame_months).
        frames.append(draw_corner_label(frame, f"{acc_month:02d}/{acc_year}"))

    buffer = BytesIO()
    frames[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=1000,
        loop=0,
    )
    return buffer.getvalue(), effective_start, effective_end, frame_months, global_min, global_max


def retrieve_t2g_biomass_video(
    coords: List[List[List[List[float]]]],
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
    pasture_mask: Optional[ee.Image] = None,
    feature_key: Optional[str] = None,
) -> tuple[bytes, tuple[int, int], tuple[int, int]] | None:
    """
    Gera um GIF animado da biomassa acumulada (ton/ha) mês a mês, usando a
    série T2G (Time2Graze/UGPP), sobre a imagem de satélite e com o contorno
    da propriedade em cada frame, com escala de cores fixa entre os frames.

    Para cada mês de referência no intervalo (inclusivo), acumula o próprio mês
    via `_month_period` + `_get_t2g_biomass_image` e empilha os frames
    compostos como no mapa estático de biomassa: imagem de satélite de fundo,
    camada de biomassa visualizada com a mesma paleta e contorno vermelho da
    propriedade. Meses sem dados UGPP são ignorados (sem fallback para o mês
    anterior). Cada frame recebe o rótulo MM/AAAA do próprio mês antes de ser
    salvo no GIF.

    Args:
        coords: Lista de coordenadas representando o MultiPolygon da fazenda.
        start_year (int): Ano do primeiro mês de referência (>= 2025).
        start_month (int): Mês do primeiro mês de referência (1-12).
        end_year (int): Ano do último mês de referência (limitado ao último mês completo).
        end_month (int): Mês do último mês de referência (1-12, limitado ao último mês completo).
        pasture_mask (ee.Image, optional): Máscara de pastagem; padrão: mapa GPW.

    Returns:
        tuple[bytes, tuple, tuple, list, float, float] | None: (GIF em bytes,
        (ano, mês) inicial efetivo, (ano, mês) final efetivo, lista de
        (ano, mês) de acumulação de cada frame, biomassa mínima global,
        biomassa máxima global), ou None quando menos de 2 meses possuem
        dados UGPP.

    Raises:
        ValueError: Se o intervalo informado for inválido (ver `_iterate_reference_months`).
        RuntimeError: Em falhas de processamento, servidor, conexão ou erros
            inesperados (com mensagem pronta para ser repassada ao usuário).
    """
    try:
        months, effective_start, effective_end = _iterate_reference_months(
            start_year, start_month, end_year, end_month
        )

        feature_key = feature_key or raster_layers.feature_key_from_coords(coords)
        return _retrieve_t2g_biomass_video_cached(
            coords=coords,
            feature_key=feature_key,
            months=months,
            effective_start=effective_start,
            effective_end=effective_end,
        )

    except ValueError as error:
        raise error
    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Falha ao processar as coordenadas no satélite. "
            f"Verifique se as coordenadas da área estão corretas. Detalhes: {str(error)}"
        )
    except requests.exceptions.HTTPError as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"O servidor de imagens do satélite retornou um erro ao gerar o vídeo. "
            f"Tente solicitar o vídeo novamente em alguns instantes. Detalhes: {str(error)}"
        )
    except requests.exceptions.RequestException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Não foi possível baixar o vídeo por falha de conexão. "
            f"Pode haver instabilidade na rede. Detalhes: {str(error)}"
        )
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Ocorreu um erro inesperado ao gerar o vídeo da biomassa. Detalhes: {str(error)}"
        )

def retrieve_feature_soil_texture_image(
    coords: List[List[List[List[float]]]],
    feature_key: Optional[str] = None,
    pasture_only: bool = False,
) -> PIL.Image.Image:
    """
    Generates a satellite image with the soil texture layer (0-30cm, MapBiomas
    Collection 3) overlaid, with a discrete legend of the texture classes.

    The class raster is cached as zarr and rendered locally over the cached
    satellite base. When ``pasture_only`` is true, pixels outside the mapped
    pasture are hidden (base imagery only) so the map speaks directly to
    pasture management.
    """
    try:
        class_colors = {
            1: "#707070",
            2: "#a83800",
            3: "#aa8686",
            4: "#298289",
            5: "#fffe73",
            6: "#d7c5a5",
        }
        class_labels = {
            1: "Afloramento",
            2: "Muito Argiloso",
            3: "Argila",
            4: "Siltoso",
            5: "Arenoso",
            6: "Médio",
        }

        roi = ee.Geometry.MultiPolygon(coords)
        feature_key = feature_key or raster_layers.feature_key_from_coords(coords)
        grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)

        def _soil_image() -> ee.Image:
            asset = ee.ImageCollection(
                "projects/mapbiomas-public/assets/brazil/soil/collection3/"
                "mapbiomas_brazil_collection3_soil_textural_group_v1"
            )
            image = asset.toBands().select(
                ["textural_group_000_030_v1_textural_group"]
            )
            return image.rename(["soil_texture"])

        key = raster_layers.layer_cache_key([], grid, "v1")
        values, grid = raster_layers.get_layer_array(
            roi=roi,
            feature_key=feature_key,
            kind="soil",
            key=key,
            image_factory=_soil_image,
            band_name="soil_texture",
            grid=grid,
            scale=10,
        )

        values = np.nan_to_num(values, nan=0).astype(int)

        if pasture_only:
            try:
                pasture = _get_pasture_mask_array(roi, feature_key, grid)
                values = np.where(pasture == 1, values, 0)
            except Exception as error:
                # Sem máscara de pastagem, mantém o mapa completo em vez de
                # derrubar a seção inteira.
                log_warning(
                    f"retrieve_feature_soil_texture_image: máscara de pastagem "
                    f"indisponível, usando o mapa completo: {error}"
                )

        base_rgb = raster_layers.get_base_raster(
            roi=roi, feature_key=feature_key, grid=grid
        )
        return raster_render.render_discrete_map(
            base_rgb=base_rgb,
            values=values,
            coords=coords,
            grid=grid,
            class_colors=class_colors,
            class_labels=class_labels,
            title="Textura Solo",
            dimension=_IMAGE_DIMENSION,
        )

    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Falha ao processar as coordenadas no satélite. "
            f"Verifique se as coordenadas da área estão corretas. Detalhes: {str(error)}"
        )
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(
            f"Ocorreu um erro inesperado ao gerar a imagem da fazenda. Detalhes: {str(error)}"
        )


def _biomass_stats_from_array(
    values: np.ndarray,
    observation_year: int,
    period: str,
    pixel_area_ha: float,
    observation_month: Optional[int] = None,
) -> Optional[BiomassStats]:
    """Monta `BiomassStats` a partir de densidades (t/ha) já mascaradas."""
    finite = np.isfinite(values)
    if not finite.any():
        return None

    total_t = float(np.nansum(values) * pixel_area_ha)
    pasture_area_ha = float(finite.sum() * pixel_area_ha)
    if pasture_area_ha <= 0:
        return None

    return BiomassStats(
        observation_year=observation_year,
        observation_month=observation_month,
        period=period,
        amount=Value(value=total_t, unity="toneladas"),
        pasture_area_ha=pasture_area_ha,
        density_t_ha=total_t / pasture_area_ha,
    )


def _annual_biomass_stats_for_year(
    roi: ee.Geometry,
    year: int,
    feature_key: Optional[str],
) -> Optional[BiomassStats]:
    """Total anual (GPW) de um único ano, relido do cache quando possível."""
    if feature_key:
        grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
        key = raster_layers.layer_cache_key([year], grid, _GPW_CACHE_VERSION)
        values, grid = raster_layers.get_layer_array(
            roi=roi,
            feature_key=feature_key,
            kind="biomass_gpw",
            key=key,
            image_factory=lambda: _annual_biomass_image(roi, year),
            band_name="t_ha_year",
            grid=grid,
            scale=10,
        )
        return _biomass_stats_from_array(
            values, year, "anual", (grid.scale ** 2) / 1e4
        )

    last_biomass = _annual_biomass_image(roi, year)
    total_image = last_biomass.multiply(
        ee.Image.pixelArea().divide(10000)
    ).rename("t_ha_year")
    total_stats = total_image.reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=roi,
        scale=30,  # resolução nativa do GPW (ggpp-30m/ggc-30m)
        maxPixels=1e13,
    )
    total_t = total_stats.getInfo().get("t_ha_year", 0) or 0

    area_image = (
        ee.Image.pixelArea()
        .divide(10000)
        .updateMask(last_biomass.mask())
        .rename("area_ha")
    )
    area_stats = area_image.reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=roi,
        scale=30,
        maxPixels=1e13,
    )
    pasture_area_ha = area_stats.getInfo().get("area_ha", 0) or 0
    if pasture_area_ha <= 0:
        return None

    return BiomassStats(
        observation_year=year,
        period="anual",
        amount=Value(value=float(total_t), unity="toneladas"),
        pasture_area_ha=float(pasture_area_ha),
        density_t_ha=float(total_t) / float(pasture_area_ha),
    )


def _get_annual_biomass_stats(
    roi: ee.Geometry,
    year: Optional[int] = None,
    feature_key: Optional[str] = None,
    max_fallbacks: int = 2,
) -> BiomassStats:
    """Total anual com até ``max_fallbacks`` anos anteriores de fallback."""
    for candidate in _annual_year_candidates(year, max_fallbacks):
        if candidate < _HISTORY_START_YEAR:
            continue
        if not _gpw_year_available(candidate):
            continue
        stats = _annual_biomass_stats_for_year(roi, candidate, feature_key)
        if stats is not None:
            if year is not None and candidate != int(year):
                log_warning(
                    f"get_biomass anual: sem dados para {year}; usando {candidate}"
                )
            return stats

    raise BiomassPeriodUnavailable(
        _annual_unavailable_message(year, max_fallbacks)
    )


def _get_monthly_biomass_stats(
    roi: ee.Geometry,
    month: Optional[int] = None,
    year: Optional[int] = None,
    pasture_mask: Optional[ee.Image] = None,
    feature_key: Optional[str] = None,
    max_fallbacks: int = 2,
) -> BiomassStats:
    """Total mensal T2G com até ``max_fallbacks`` meses anteriores de fallback."""
    requested_year, requested_month = _resolve_requested_month(month, year)

    if feature_key:
        grid = grid_for_roi(roi, scale=10, buffer_m=_FEATURE_BUFFER)
        result = _get_t2g_biomass_array(
            roi=roi,
            feature_key=feature_key,
            month=requested_month,
            year=requested_year,
            grid=grid,
            max_fallbacks=max_fallbacks,
        )
        if result is None:
            raise BiomassPeriodUnavailable(
                _monthly_unavailable_message(
                    requested_year, requested_month, max_fallbacks
                )
            )

        biomass, target_year, target_month = result
        pasture = _get_pasture_mask_array(roi, feature_key, grid)
        masked = np.where(pasture == 1, biomass, np.nan)
        stats = _biomass_stats_from_array(
            masked,
            target_year,
            "mensal",
            (grid.scale ** 2) / 1e4,
            observation_month=target_month,
        )
        if stats is None:
            raise BiomassPeriodUnavailable(
                _monthly_unavailable_message(
                    requested_year, requested_month, max_fallbacks
                )
            )
        return stats

    result = None
    for candidate_year, candidate_month in _reference_month_candidates(
        requested_year, requested_month, max_fallbacks
    ):
        start_date, end_date = _month_period(candidate_year, candidate_month)
        result = _get_t2g_biomass_image(
            roi,
            start_date.year, start_date.month, start_date.day,
            end_date.year, end_date.month, end_date.day,
            pasture_mask=pasture_mask,
        )
        if result is not None:
            break

    if result is None:
        raise BiomassPeriodUnavailable(
            _monthly_unavailable_message(
                requested_year, requested_month, max_fallbacks
            )
        )

    last_biomass, target_year, target_month = result

    # Densidade (t/ha) x área real do pixel (pixelArea(), não uma constante fixa de
    # ha/pixel) -> total em toneladas. Área de pixel varia com latitude/projeção;
    # uma constante fixa (ex.: 0,09 ha pro pixel "de 30m") erra sistematicamente
    # quanto mais longe a propriedade estiver da latitude usada pra calibrá-la.
    total_image = last_biomass.multiply(
        ee.Image.pixelArea().divide(10000)
    ).rename("tonC_hec")
    total_stats = total_image.reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=roi,
        scale=10,
        maxPixels=1e13,
    )
    total_t = total_stats.getInfo().get("tonC_hec", 0) or 0

    area_image = (
        ee.Image.pixelArea()
        .divide(10000)
        .updateMask(last_biomass.mask())
        .rename("area_ha")
    )
    area_stats = area_image.reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=roi,
        scale=10,
        maxPixels=1e13,
    )
    pasture_area_ha = area_stats.getInfo().get("area_ha", 0) or 0
    if pasture_area_ha <= 0:
        raise BiomassPeriodUnavailable(
            _monthly_unavailable_message(
                requested_year, requested_month, max_fallbacks
            )
        )

    return BiomassStats(
        observation_year=target_year,
        observation_month=target_month,
        period="mensal",
        amount=Value(value=float(total_t), unity="toneladas"),
        pasture_area_ha=float(pasture_area_ha),
        density_t_ha=float(total_t) / float(pasture_area_ha),
    )


def get_biomass(
    roi: ee.Geometry,
    month: Optional[int] = None,
    year: Optional[int] = None,
    pasture_mask: Optional[ee.Image] = None,
    feature_key: Optional[str] = None,
    period: Optional[str] = None,
    max_fallbacks: int = 2,
) -> BiomassStats:
    """
    Biomassa seca de pastagem em toneladas TOTAIS (nunca t/ha).

    O total é calculado como ``sum(densidade t/ha × área do pixel em ha)``. O
    resultado também traz ``pasture_area_ha`` e ``density_t_ha``.

    Args:
        roi: Região de interesse (polígono da propriedade/piquete).
        month: Mês de referência. Omitido usa o último mês completo.
        year: Ano de referência. Omitido usa o último ano/mês completo.
        pasture_mask: Máscara EE legada; mantida por compatibilidade.
        feature_key: Chave estável de cache da feição.
        period: ``"mensal"`` (só T2G, sem fallback anual), ``"anual"``
            (só produto anual, sem fallback mensal) ou ``None`` (legado:
            mensal primeiro, anual como fallback).
        max_fallbacks: Quantas unidades de tempo recuar (mínimo 2 por padrão).

    Raises:
        BiomassPeriodUnavailable: quando nenhum período candidato tem dado.
    """
    if period == "anual":
        return _get_annual_biomass_stats(
            roi, year=year, feature_key=feature_key, max_fallbacks=max_fallbacks
        )
    if period == "mensal":
        return _get_monthly_biomass_stats(
            roi,
            month=month,
            year=year,
            pasture_mask=pasture_mask,
            feature_key=feature_key,
            max_fallbacks=max_fallbacks,
        )
    if period not in (None, "auto"):
        raise ValueError("period deve ser 'mensal', 'anual' ou None.")

    try:
        return _get_monthly_biomass_stats(
            roi,
            month=month,
            year=year,
            pasture_mask=pasture_mask,
            feature_key=feature_key,
            max_fallbacks=max_fallbacks,
        )
    except BiomassPeriodUnavailable as error:
        log_warning(f"get_biomass: sem dado mensal ({error}); tentando anual")
        return _get_annual_biomass_stats(
            roi, year=year, feature_key=feature_key, max_fallbacks=max_fallbacks
        )


_SOIL_TEXTURE_ASSET = "projects/mapbiomas-public/assets/brazil/soil/collection3/mapbiomas_brazil_collection3_soil_textural_group_v1"

_SOIL_TEXTURE_CLASSES = {
    '1': 'Afloramento', '2': 'Muito Argiloso', '3': 'Argila',
    '4': 'Siltoso', '5': 'Arenoso', '6': 'Médio',
}


def get_soil_texture_stats(roi: ee.Geometry) -> SoilStats:
    """
    Computes area (ha) per soil textural class (0-30cm) via MapBiomas (Collection 3).

    Mesmo asset e mesmas classes de `retrieve_feature_soil_texture_image` — a
    textura do solo não varia por ano, então não há um `year` de referência
    real; usa-se o ano corrente só como data do relatório.

    Args:
        roi (ee.Geometry): Region of interest (farm polygon).

    Returns:
        SoilStats: Observation year (ano corrente) and list of areas per
        textural class (ha).
    """
    soil_asset = ee.ImageCollection(_SOIL_TEXTURE_ASSET).toBands().select(['textural_group_000_030_v1_textural_group'])
    soil_asset = soil_asset.rename(['class'])

    areaImg = ee.Image.pixelArea().divide(10000).addBands(soil_asset)

    stats = areaImg.reduceRegion(
        reducer=ee.Reducer.sum().group(groupField=1, groupName='class'),
        geometry=roi,
        scale=30,
        maxPixels=1e13
    )

    groups_info = stats.get('groups').getInfo()
    soil_data_list: List[SoilData] = []

    if groups_info:
        for group in groups_info:
            class_id = str(int(group['class']))
            class_name = _SOIL_TEXTURE_CLASSES.get(class_id, f"Classe {class_id}")
            area_value = round(float(group['sum']), 2)

            soil_data_list.append(SoilData(soil_class=class_name, amount=Value(value=area_value, unity="hectares")))

    return SoilStats(observation_year=datetime.date.today().year, data=soil_data_list)


def query_topographic_stats(coords: List[List[List[List[float]]]]) -> TopographicStats:
    """
    Computes average topographic statistics for the property using Copernicus
    DEM GLO30 (mean elevation in meters and mean slope in degrees).

    Args:
        coords: List of coordinates representing the farm MultiPolygon.

    Returns:
        TopographicStats: Mean elevation (meters) and mean slope (degrees).
    """
    from domain.schemas.property_stats import Value

    roi = ee.Geometry.MultiPolygon(coords)
    
    #Buscar a coleção
    dem_col = ee.ImageCollection("COPERNICUS/DEM/GLO30").filterBounds(roi)
    
    #Pegar a projeção de uma imagem original para não perder a escala em metros
    proj = dem_col.first().projection()
    
    #Criar o mosaico e forçar a projeção correta
    demdata = dem_col.select('DEM').mosaic().setDefaultProjection(proj)
    
    # 4. Calcular o slope (agora ele entende a relação metros/metros)
    slope = ee.Terrain.slope(demdata)
    
    # Cálculo das estatísticas
    statsdem = demdata.reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=roi,
        scale=30,
        maxPixels=1e13
    )
    
    statsslope = slope.reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=roi,
        scale=30,
        maxPixels=1e13
    )

    #Converter o valor de elevacao e declividade
    dem_info = statsdem.getInfo()
    slope_info = statsslope.getInfo()
    res_elev = dem_info.get('DEM')
    res_slope = slope_info.get('slope')

    # Nunca cair pra 0 quando o GEE não retorna a chave (ex.: propriedade sem
    # cobertura no DEM) — 0m de altitude / 0° de declividade são valores
    # plausíveis de verdade, então um fallback silencioso pareceria um dado
    # real em vez de "sem dado disponível".
    if res_elev is None or res_slope is None:
        raise RuntimeError(
            f"O Earth Engine não retornou altitude/declividade pra essa propriedade "
            f"(DEM={res_elev}, slope={res_slope})."
        )

    #Retornar os valores de elevação e declividade
    return TopographicStats(
        elevation=Value(value=round(res_elev, 2), unity="metros"),
        slope=Value(value=round(res_slope, 2), unity="graus")
    )