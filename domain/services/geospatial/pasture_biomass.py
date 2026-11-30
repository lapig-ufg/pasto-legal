import time
import traceback

from io import BytesIO
from typing import Dict, Optional

import ee
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import PIL.Image
import xarray as xr

from semente.logging import log_error, log_info

from domain.services.geospatial.pasture_cache import cache_exists, load_cache, save_cache
from domain.services.geospatial.xee_grid import _utm_grid


_GPW_UGPP_ASSET = "projects/global-pasture-watch/assets/ggpp-30m/v1-1/ugpp_m"

_GPW_GRASSLAND_ASSET = "projects/global-pasture-watch/assets/ggc-30m/v1-1/grassland_c"

# Apropriado para pastagens cultivadas de Urochloa brizantha, dominantes no Brasil (MapBiomas Brazil)
_GRASS_LUEMAX_FACTOR = 0.50  # gC/m²/day/MJ

# PENDENTE DE DECISÃO: este é o fator da Coleção 9 do MapBiomas (37% de carbono, base
# IPCC). O ATBD da Coleção 10 (ago/2025) documenta a atualização desse fator pra 2.3
# (43% de carbono, mais realista pra Brachiaria brizantha), resultando em
# DRY_BIOMASS_FACTOR = 0.0115 em vez de 0.0135 — 17,4% menor. Fonte:
# https://brasil.mapbiomas.org/wp-content/uploads/sites/4/2025/08/Pasture-Appendix-ATBD-Collection-10-v1.pdf
# Não mudei sozinho porque afeta todo número de biomassa já exibido — decisão do time.
_IPCC_FACTOR = 2.7  # conversão de carbono para biomassa seca

_UNIT_CONVERSION_FACTOR = 0.01  # gC/m² -> ton/ha

DRY_BIOMASS_FACTOR = _GRASS_LUEMAX_FACTOR * _IPCC_FACTOR * _UNIT_CONVERSION_FACTOR

_HISTORY_START_YEAR = 2000

_SCALE = 10

# Bump sempre que a lógica de cálculo mudar (ex.: se/quando o fator acima for
# atualizado) ou a renderização do histórico mudar (a imagem também é cacheada)
# — invalida cache antigo em vez de servir resultado stale.
_CACHE_VERSION = "v2"


def _utm_epsg_for_roi(roi: ee.Geometry) -> str:
    """
    Deriva o EPSG UTM métrico apropriado a partir do centroide do imóvel.

    Os assets do GPW são nativos em EPSG:4326 (graus) — diferente do Satellite
    Embedding (já distribuído em UTM local por tile), então não há um CRS métrico
    nativo pra reaproveitar aqui. `_utm_grid` precisa de metros, não graus.
    """
    lon, lat = roi.centroid(1).coordinates().getInfo()
    zone = int((lon + 180) // 6) + 1
    hemisphere_base = 32700 if lat < 0 else 32600  # EPSG 327xx (sul) / 326xx (norte)
    return f"EPSG:{hemisphere_base + zone}"


def _latest_gpw_year() -> int:
    """Ano mais recente disponível na coleção ugpp_m do Global Pasture Watch."""
    latest = ee.ImageCollection(_GPW_UGPP_ASSET).sort("system:time_start", False).first()
    return ee.Date(latest.get("system:time_start")).get("year").getInfo()


def _gpw_year_available(year: int) -> bool:
    """Indica se a coleção anual do GPW possui imagem para o ano informado."""
    return bool(
        ee.ImageCollection(_GPW_UGPP_ASSET)
        .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
        .size()
        .getInfo()
    )


def resolve_gpw_biomass_year(year: Optional[int] = None) -> int:
    """
    Resolve o ano do mapa anual de biomassa do Global Pasture Watch (GPW).

    O GPW publica uma imagem por ano. Se o ano pedido estiver fora da série
    (antes de 2000 ou depois do último ano publicado) ou não tiver imagem
    disponível, usa o ano mais recente disponível — o mapa anual nunca deixa de
    ser gerado por causa de um ano sem publicação.

    Args:
        year (int, optional): Ano solicitado; ``None`` usa o mais recente.

    Returns:
        int: Ano efetivo do mapa anual do GPW.
    """
    latest_year = _latest_gpw_year()

    if year is None or year < _HISTORY_START_YEAR or year > latest_year:
        return latest_year

    if not _gpw_year_available(year):
        return latest_year

    return year


def _grassland_mask(roi: ee.Geometry, year: int) -> ee.Image:
    """
    Máscara binária de pastagem (1 = pastagem) do ano pedido, ou do ano mais
    recente disponível até ele.

    O `grassland_c` pode ficar um ano atrás do `ugpp_m` (ex.: `ugpp_m` já tem
    2025, `grassland_c` só até 2024). Filtrar exatamente o ano pedido faz o
    `filterDate` voltar vazio, `first()` virar null e o GEE falhar com
    "Image.clip: Parameter 'input' is required and may not be null.".
    """
    if year < _HISTORY_START_YEAR:
        raise ValueError(
            f"Não há dados de pastagem do Global Pasture Watch para {year}: "
            f"a série começa em {_HISTORY_START_YEAR}."
        )

    return (ee.ImageCollection(_GPW_GRASSLAND_ASSET)
        .filterDate(f"{_HISTORY_START_YEAR}-01-01", f"{year + 1}-01-01")
        .sort("system:time_start", False)
        .first()
        .clip(roi)
        .gte(1))


def _annual_biomass_image(roi: ee.Geometry, year: int) -> ee.Image:
    """
    Biomassa seca de pastagem (t/ha) de um ano, mascarada para pixels de pastagem.

    Fonte: Global Pasture Watch (`ugpp_m`, banda `gc_m2` em gC/m²/ano, + `grassland_c`
    como máscara), convertido com o mesmo fator (LUE=0.5 x IPCC=2.7 x 0.01) usado no
    restante do app.
    """
    grassland_mask = _grassland_mask(roi, year)

    return (ee.ImageCollection(_GPW_UGPP_ASSET)
        .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
        .first()
        .select("gc_m2")
        .multiply(DRY_BIOMASS_FACTOR)
        .updateMask(grassland_mask)
        .clip(roi)
        .rename("t_ha_year"))


def _yearly_averages(dataset: xr.Dataset) -> Dict[int, float]:
    """Média espacial (t/ha) por ano, ignorando pixels fora da máscara de pastagem (NaN)."""
    years = dataset["time"].dt.year.values
    return {
        int(year): round(float(dataset["t_ha_year"].isel(time=i).mean(skipna=True)), 3)
        for i, year in enumerate(years)
    }


def _render_history_chart(car_code: str, yearly_avg: Dict[int, float]) -> "PIL.Image.Image":
    """Gráfico de barras da série histórica de biomassa média da propriedade."""
    years = sorted(yearly_avg)
    values = [yearly_avg[year] for year in years]

    # Posições categóricas começando em zero: o eixo horizontal do gráfico de
    # barras parte da origem, mas os rótulos continuam sendo os anos.
    positions = list(range(len(years)))

    fig, ax = plt.subplots(figsize=(8, 4), dpi=160)
    ax.bar(positions, values, width=0.85, align="edge", color="#2e7d32")
    ax.set_title(f"Biomassa seca de pastagem — {car_code}")
    ax.set_xlabel("Ano")
    # "t/ha" sozinho não diz que é produtividade ANUAL (fluxo) — pode ser lido como
    # biomassa em pé (estoque), que é outra grandeza.
    ax.set_ylabel("t/ha/ano (média da propriedade)")
    # Em gráfico de barras o eixo de valor precisa começar em zero: barra cortada
    # distorce a proporção entre os anos.
    ax.set_ylim(bottom=0)
    ax.grid(axis="y", alpha=0.3)
    ax.set_axisbelow(True)

    if years:
        ax.set_xlim(0, len(years))
        tick_indices = [i for i, year in enumerate(years) if year % 5 == 0]
        if not tick_indices or tick_indices[-1] != len(years) - 1:
            tick_indices.append(len(years) - 1)
        ax.set_xticks(
            [i + 0.425 for i in tick_indices],
            [str(years[i]) for i in tick_indices],
        )

    fig.tight_layout()

    buffer = BytesIO()
    fig.savefig(buffer, format="png")
    plt.close(fig)
    buffer.seek(0)

    return PIL.Image.open(buffer)


def estimate_pasture_biomass_history(roi: ee.Geometry, car_code: str) -> Dict:
    """
    Estima a série histórica (2000 até o ano mais recente disponível) de biomassa seca
    de pastagem, pixel a pixel a 10m, dentro da propriedade rural.

    Estratégia: computa tudo no GEE (server-side), exporta via Xee como um único dataset
    zarr — uma banda (`t_ha_year`) com dimensão de tempo (um passo por ano), não bandas
    separadas por ano (custo do Xee é dominado por número de variáveis, não por número
    de datas — ver RESPOSTA_ISSUE.md do #112). Cacheia local (`tmp/`) ou S3, conforme
    `config.APP_ENV` — chamadas seguintes para o mesmo imóvel leem o cache.

    Args:
        roi (ee.Geometry): Geometria do imóvel (MultiPolygon).
        car_code (str): Código(s) CAR do imóvel — usado como chave de cache.

    Returns:
        Dict: {"yearly_avg_t_ha", "history_start_year", "history_end_year", "cached", "imagem"}
            — "yearly_avg_t_ha" mapeia ano -> biomassa média (t/ha) da propriedade (pode ser
            NaN em anos sem nenhum pixel de pastagem mapeado); "imagem" é um PIL.Image.Image
            (gráfico de barras) pronto para envio.
    """
    try:
        latest_year = _latest_gpw_year()
        cache_key = f"history_{latest_year}_{_CACHE_VERSION}"

        if cache_exists(car_code, cache_key, kind="biomass"):
            dataset, image = load_cache(car_code, cache_key, kind="biomass")
            yearly_avg = _yearly_averages(dataset)
            log_info(f"[{car_code}] biomass history cache hit (até {latest_year})")
            return {
                "yearly_avg_t_ha": yearly_avg,
                "history_start_year": _HISTORY_START_YEAR, "history_end_year": latest_year,
                "cached": True, "imagem": image,
            }

        start = time.perf_counter()

        images = []
        for year in range(_HISTORY_START_YEAR, latest_year + 1):
            ts = ee.Date(f"{year}-01-01").millis()
            images.append(_annual_biomass_image(roi, year).toFloat().set("system:time_start", ts))

        collection = ee.ImageCollection(images)
        crs = _utm_epsg_for_roi(roi)
        transform, width, height = _utm_grid(roi=roi, crs=crs, scale=_SCALE)

        dataset = xr.open_dataset(
            collection, engine="ee", crs=crs, crs_transform=transform,
            shape_2d=(width, height),
        ).load()

        yearly_avg = _yearly_averages(dataset)
        image = _render_history_chart(car_code, yearly_avg)
        save_cache(car_code, cache_key, dataset, image, kind="biomass")

        log_info(
            f"[{car_code}] estimate_pasture_biomass_history {_HISTORY_START_YEAR}-{latest_year}: "
            f"{time.perf_counter() - start:.2f}s"
        )

        return {
            "yearly_avg_t_ha": yearly_avg,
            "history_start_year": _HISTORY_START_YEAR, "history_end_year": latest_year,
            "cached": False, "imagem": image,
        }

    except ee.EEException as error:
        log_error(traceback.format_exc())
        raise RuntimeError(f"[{car_code}] Falha no Earth Engine ao estimar biomassa histórica: {error}")
    except Exception as error:
        log_error(traceback.format_exc())
        raise RuntimeError(f"[{car_code}] Erro inesperado ao estimar biomassa histórica: {error}")