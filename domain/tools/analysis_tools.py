import datetime
import math

from io import BytesIO

import PIL

from semente import tool
from semente import ToolResult
from semente.context import Context as RunContext
from semente import File, Image, Video
from semente.logging import log_debug, log_warning, log_error

from semente.hooks.tool_hooks import validate_state_hook

from domain.services.video import gif_bytes_to_mp4_bytes
from domain.services.geospatial.image import append_continuous_colorbar, draw_corner_label
from domain.services.geospatial.gee import (
    BIOMASS_VIDEO_PALETTE,
    get_biomass,
    retrieve_feature_images,
    retrieve_gpw_biomass_image,
    retrieve_t2g_biomass_image,
    retrieve_t2g_biomass_video,
    retrieve_feature_soil_texture_image,
    get_soil_texture_stats,
    query_topographic_stats,
    )
from domain.services.geospatial.land_use import get_land_use_land_cover
from domain.services.geospatial.pasture_classification import (
    PastureYearUnavailableError,
    analyze_pasture_classification,
)
from domain.services.geospatial.pasture_biomass import estimate_pasture_biomass_history
from domain.services.geospatial.pasture_age import analyze_pasture_age
from domain.services.geospatial.pasture_vigor import analyze_pasture_vigor
from domain.services.geospatial.season_forecast import get_rain_onset, get_dry_season_onset
from domain.services.geospatial.climate_outlook import estimate_monthly_precipitation_outlook, estimate_temperature_outlook
from domain.services.boletim_scripts import build_boletim_chat_summary, build_boletim_story, generate_boletim_diagnostic
from domain.services.pdf_scripts import render_document
from domain.schemas.property_stats import PastureStats, PropertyStats, TopographicStats
from domain.schemas.feature import Feature
from domain.utils.feature_utils import resolve_feature
import ee


# Property-scoped tools are only available once at least one feature is
# registered in the session (``all_properties``).
_require_registered_property = validate_state_hook("all_properties")


def _feature_not_found(feature_id: str) -> str:
    return f"Feição não encontrada: {feature_id}."


def _unexpected_error(error: Exception) -> str:
    return f"Erro inesperado: {error}."


@tool(tool_hooks=[_require_registered_property])
def generate_property_image(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Gera uma imagem de satélite em alta resolução (RGB) da propriedade rural,
    incluindo a delimitação geográfica, com base nos últimos dois meses.

    Use apenas quando o usuário pedir para visualizar a propriedade.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Imagem PNG da visão aérea com delimitação geográfica.
    """
    log_debug(f"generate_property_image: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        img = retrieve_feature_images(coords=selected_property.get_coords())[0]

        buffer = BytesIO()
        img.save(buffer, format="PNG")

        log_debug(f"generate_property_image: imagem gerada ({selected_property.id})")
        return ToolResult(
            content="O contorno vermelho indica a delimitação geográfica da propriedade rural.",
            images=[Image(content=buffer.getvalue())]
        )

    except Exception as e:
        log_error(f"generate_property_image: {e}")
        return ToolResult(content=f"Erro ao gerar imagem: {e}.")


@tool(tool_hooks=[_require_registered_property])
def generate_biomass_image(
    run_context: RunContext,
    feature_id: str,
    month: int | None = None,
    year: int | None = None,
) -> ToolResult:
    """
    Gera um mapa temático da biomassa (matéria seca) sobre os limites da propriedade rural.

    Por padrão usa o mês/ano atual. Se um mês/ano for informado e não houver imagem
    de biomassa mensal (T2G) para esse período, tenta até três meses anteriores
    (4 meses no total). Se ainda assim não houver dados mensais, usa o mapa
    anual do Global Pasture Watch (GPW) do ano solicitado ou, quando esse ano não
    estiver disponível no GPW, o ano mais recente publicado.

    A data solicitada não pode estar no futuro.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        month (int, optional): Mês de referência (1 a 12). Padrão: mês atual.
        year (int, optional): Ano de referência. Padrão: ano atual.

    Return:
        ToolResult: Mapa renderizado em formato PNG.
    """
    log_debug(f"generate_biomass_image: feature_id={feature_id}, month={month}, year={year}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        requested_month = month if month is not None else today.month
        requested_year = year if year is not None else today.year

        if not 1 <= requested_month <= 12:
            log_warning(f"generate_biomass_image: mês inválido ({requested_month})")
            return ToolResult(
                content="Período inválido: o mês deve estar entre 1 (janeiro) e 12 (dezembro)."
            )

        if (requested_year, requested_month) > (today.year, today.month):
            log_warning(
                f"generate_biomass_image: período no futuro "
                f"({requested_month}/{requested_year})"
            )
            return ToolResult(
                content=(
                    f"Período inválido: {requested_month}/{requested_year} está no futuro. "
                    "Informe um mês/ano igual ou anterior ao atual."
                )
            )

        result = retrieve_t2g_biomass_image(
            selected_property.get_coords(), requested_month, requested_year,
            feature_key=_cache_key_for(selected_property),
        )

        if result is not None:
            biomass_img, _target_year, _target_month = result

            buffer = BytesIO()
            biomass_img.save(buffer, format="PNG")

            # `_target_*` is the effective reference month itself.
            used_fallback = (_target_year, _target_month) != (requested_year, requested_month)
            result_text = (
                "Legenda: Acumulado de biomassa no mês de referência. "
                "Azul claro (Alta concentração) a Roxo escuro (Baixa concentração). "
                f"Data referência: mês {_target_month}, ano {_target_year}."
            )
            if used_fallback:
                result_text += (
                    " Não havia dados de biomassa para o período solicitado "
                    f"({requested_month}/{requested_year}); foi usado o período mais "
                    "recente disponível."
                )

            log_debug(
                f"generate_biomass_image: mapa t2g gerado "
                f"({selected_property.id}, {_target_month}/{_target_year}"
                f"{', fallback' if used_fallback else ''})"
            )
            return ToolResult(
                content=result_text,
                images=[Image(content=buffer.getvalue())]
            )

        img, gpw_year = retrieve_gpw_biomass_image(
            selected_property.get_coords(),
            year=requested_year,
            feature_key=_cache_key_for(selected_property),
        )

        buffer = BytesIO()
        img.save(buffer, format="PNG")

        log_debug(f"generate_biomass_image: mapa mapbiomas gerado ({selected_property.id}, {gpw_year})")
        return ToolResult(
            content=(
                "Legenda: Acumulado de biomassa no ano de referência. "
                "Azul claro (Alta concentração) a Roxo escuro (Baixa concentração). "
                f"Data referência: ano {gpw_year}."
            ),
            images=[Image(content=buffer.getvalue())]
        )

    except Exception as e:
        log_error(f"generate_biomass_image: {e}")
        return ToolResult(content=_unexpected_error(e))


def _overlay_fixed_colorbar(
    gif_bytes: bytes,
    vmin: float,
    vmax: float,
    title: str,
    frame_dates: list[str] | None = None,
) -> bytes:
    """
    Sobrepõe uma barra de cores fixa (escala global) em todos os frames de um GIF,
    e opcionalmente um rótulo de data (canto superior esquerdo) por frame.

    Args:
        gif_bytes (bytes): Conteúdo do GIF animado de entrada.
        vmin (float): Valor mínimo global da escala (ton/ha).
        vmax (float): Valor máximo global da escala (ton/ha).
        title (str): Título exibido acima da imagem; a barra de cores abaixo
            indica os valores mínimo, intermediário e máximo, com a unidade
            (ton/ha) no rótulo máximo.
        frame_dates (list[str] | None): Rótulo de data para cada frame
            (ex.: "08/2025"), na ordem dos frames. None omite os rótulos.

    Returns:
        bytes: GIF reencodado com a barra de cores (e datas) em todos os frames.

    Raises:
        RuntimeError: Quando o GIF não pode ser decodificado, reencodado, ou
            quando a quantidade de datas não corresponde à de frames.
    """
    try:
        gif = PIL.Image.open(BytesIO(gif_bytes))

        n_frames = getattr(gif, "n_frames", 1)
        if frame_dates is not None and len(frame_dates) != n_frames:
            raise RuntimeError(
                f"Quantidade de datas ({len(frame_dates)}) não corresponde ao número "
                f"de frames ({n_frames}) do vídeo."
            )

        frames_with_colorbar: list[PIL.Image.Image] = []
        duration_ms = []
        frame_index = 0
        while True:
            try:
                duration_ms.append(gif.info.get("duration", 500))
            except (AttributeError, KeyError):
                duration_ms.append(500)

            frame = gif.convert("RGB")
            if frame_dates is not None:
                frame = draw_corner_label(frame, frame_dates[frame_index])

            frames_with_colorbar.append(
                append_continuous_colorbar(
                    frame,
                    title=title,
                    vmin=vmin,
                    vmax=vmax,
                    unit="ton/ha",
                    palette=BIOMASS_VIDEO_PALETTE,
                    ndigits=2,
                )
            )
            frame_index += 1
            try:
                gif.seek(gif.tell() + 1)
            except EOFError:
                break

        buffer = BytesIO()
        frames_with_colorbar[0].save(
            buffer,
            format="GIF",
            save_all=True,
            append_images=frames_with_colorbar[1:],
            duration=duration_ms or None,
            loop=0,
        )
        return buffer.getvalue()

    except RuntimeError:
        raise
    except Exception as e:
        log_error(f"_overlay_fixed_colorbar: {e}")
        raise RuntimeError(f"Falha ao adicionar a barra de cores ao vídeo. Detalhes: {str(e)}")


@tool(tool_hooks=[_require_registered_property])
def generate_biomass_video(
    run_context: RunContext,
    feature_id: str,
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
) -> ToolResult:
    """
    Gera um vídeo (MP4) animado mostrando a evolução mensal da biomassa (matéria seca,
    ton/ha) acumulada na propriedade rural, mês a mês, sobre a imagem de satélite.

    Cada frame corresponde ao acumulado do mês de referência
    (mesma regra do mapa de biomassa), com escala de cores fixa entre os frames
    para permitir comparação direta entre os meses, e indica no canto superior
    esquerdo o mês de acumulação do frame.

    Limitações: dados disponíveis a partir de 2025; o período final é limitado ao
    mês atual. Meses sem dados do satélite (UGPP) são omitidos; se houver menos de
    dois meses com dados, o vídeo não é gerado.

    A geração consulta o satélite para cada mês do intervalo e pode levar dezenas
    de segundos. Use apenas quando o usuário pedir explicitamente um vídeo,
    animação ou evolução temporal da biomassa.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        start_year (int): Ano inicial do vídeo (mínimo 2025).
        start_month (int): Mês inicial (1 a 12).
        end_year (int): Ano final (limitado ao mês atual).
        end_month (int): Mês final (1 a 12, limitado ao mês atual).

    Return:
        ToolResult: Vídeo MP4 da evolução mensal da biomassa.
    """
    log_debug(
        f"generate_biomass_video: feature_id={feature_id}, "
        f"period={start_month}/{start_year} - {end_month}/{end_year}"
    )
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        result = retrieve_t2g_biomass_video(
            coords=selected_property.get_coords(),
            start_year=start_year,
            start_month=start_month,
            end_year=end_year,
            end_month=end_month,
            feature_key=_cache_key_for(selected_property),
        )

        if result is None:
            log_warning(f"generate_biomass_video: sem dados UGPP suficientes ({selected_property.id})")
            return ToolResult(
                content=(
                    "Não há dados de biomassa suficientes (pelo menos dois meses) "
                    f"para gerar o vídeo no período de {start_month}/{start_year} a "
                    f"{end_month}/{end_year}. Informe que a série T2G pode não cobrir "
                    "a região ou o período solicitado e sugira um período mais recente "
                    "ou um mapa de biomassa do mês atual."
                )
            )

        gif_bytes, effective_start, effective_end, _frame_months, global_min, global_max = result

        # Cada frame já vem com o rótulo MM/AAAA desenhado pelo serviço.
        gif_bytes = _overlay_fixed_colorbar(
            gif_bytes,
            vmin=global_min,
            vmax=global_max,
            title="Biomassa (T2G)",
        )
        mp4_bytes = gif_bytes_to_mp4_bytes(gif_bytes)

        log_debug(
            f"generate_biomass_video: vídeo gerado ({selected_property.id}, "
            f"{effective_start[1]}/{effective_start[0]} - {effective_end[1]}/{effective_end[0]})"
        )
        start_label = f"{effective_start[1]}/{effective_start[0]}"
        end_label = f"{effective_end[1]}/{effective_end[0]}"
        return ToolResult(
            content=(
                "Vídeo da evolução mensal da biomassa (ton/ha) de "
                f"{start_label} a {end_label}, sobre a imagem de satélite e com o "
                "contorno da propriedade. Cada frame é o acumulado do mês indicado "
                "no canto superior esquerdo (formato MM/AAAA), com barra de cores de "
                "escala fixa entre os frames: Roxo escuro (Baixa concentração) a Azul "
                f"claro (Alta concentração), variando de {round(global_min, 1)} a "
                f"{round(global_max, 1)} ton/ha. Meses sem dados disponíveis foram "
                "omitidos."
            ),
            videos=[Video(content=mp4_bytes, mime_type="video/mp4", format="mp4")],
        )

    except Exception as e:
        log_error(f"generate_biomass_video: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def generate_pasture_classification_image(
    run_context: RunContext, feature_id: str, year: int | None = None
) -> ToolResult:
    """
    Gera o mapa de classificação de pastagem (pasto x não-pasto) da propriedade
    rural para o ano pedido ou, por padrão, para o ano mais recente disponível.
    Usa a classificação mais atual e, quando ela não pode ser calculada, o
    mapeamento oficial do MapBiomas.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        year (int, optional): Ano desejado (até 2025). Se omitido, usa o ano mais recente disponível.

    Return:
        ToolResult: Mapa em PNG (verde = pastagem) e a área de pastagem em hectares.
    """
    log_debug(f"generate_pasture_classification_image: feature_id={feature_id}, year={year}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        result = analyze_pasture_classification(
            roi=roi, car_code=_cache_key_for(selected_property), year=year
        )

        buffer = BytesIO()
        result.image.save(buffer, format="PNG")

        source_note = (
            "estimativa mais recente"
            if result.source == "on_the_fly"
            else "mapeamento oficial do MapBiomas"
        )
        log_debug(
            f"generate_pasture_classification_image: classificação gerada "
            f"({selected_property.id}, {result.area_pasto_ha} ha, {result.source})"
        )
        return ToolResult(
            content=(
                f"Área de pastagem classificada (ano {result.pred_year}, {source_note}): "
                f"{result.area_pasto_ha} hectares. Legenda: Verde (Pastagem)."
            ),
            images=[Image(content=buffer.getvalue())]
        )

    except PastureYearUnavailableError as e:
        log_warning(f"generate_pasture_classification_image: {e}")
        return ToolResult(content=str(e))
    except Exception as e:
        log_error(f"generate_pasture_classification_image: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def generate_soil_texture_image(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Gera um mapa temático da textura do solo sobre os limites da propriedade rural na profundidade de 0 a 30cm.
    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Mapa renderizado em formato PNG.
    """
    log_debug(f"generate_soil_texture_image: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        img = retrieve_feature_soil_texture_image(
            coords=selected_property.get_coords(),
            feature_key=_cache_key_for(selected_property),
        )

        buffer = BytesIO()
        img.save(buffer, format="PNG")

        log_debug(f"generate_soil_texture_image: mapa de solo gerado ({selected_property.id})")
        return ToolResult(
            content=(
                "Legenda: Afloramento (#707070), Muito Argiloso (#9B0F06), "
                "Argila (#BFA28C), Siltoso (#D8F467), Arenoso (#FFD400) e "
                "Médio (#F0CFA1)."
            ),
            images=[Image(content=buffer.getvalue())]
        )

    except Exception as e:
        log_error(f"generate_soil_texture_image: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_pasture_stats(run_context: RunContext, feature_id: str):
    """
    Recupera estatísticas de biomassa, vigor vegetativo, idade da pastagem e
    classificação de uso do solo para a referência mais recente disponível. Cada
    indicador usa a estimativa mais atual e, quando ela não pode ser calculada,
    o mapeamento oficial do MapBiomas.

    Use esta ferramenta quando o usuário perguntar sobre:
    - Saúde ou qualidade da pastagem (degradação, vigor).
    - Quantidade de biomassa disponível.
    - Classificação de uso do solo (LULC) incluindo: Silvicultura, Cana, Soja, Arroz, Café, Citrus, etc.
    - Idade da pastagem.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        Dicionário contendo a área de biomassa, vigor da pastagem, idade e uso e cobertura do solo.
    """
    log_debug(f"get_pasture_stats: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        coords = selected_property.get_coords()
        roi = ee.Geometry.MultiPolygon(coords)
        feature_key = _cache_key_for(selected_property)

        biomass_stats = get_biomass(
            roi, today.month, today.year, feature_key=feature_key
        )
        age_analysis = analyze_pasture_age(roi=roi, car_code=feature_key)
        vigor_analysis = analyze_pasture_vigor(roi=roi, car_code=feature_key)
        lulc_stats = get_land_use_land_cover(roi, today.year, today.month)

        new_pasture_stats = PastureStats(
            biomass_stats=biomass_stats,
            age_stats=age_analysis.stats,
            vigor_stats=vigor_analysis.stats,
            lulc_stats=lulc_stats,
        )

        log_debug(f"get_pasture_stats: stats recuperadas ({selected_property.id})")
        return ToolResult(content=str(new_pasture_stats))
    except Exception as e:
        log_error(f"get_pasture_stats: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_topographic_stats(run_context: RunContext, feature_id: str):
    """
    Recupera estatísticas de topografia da propriedade (altimetria e declividade).
    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        Dicionário contendo as informações de altimetria e declividade.
    """
    log_debug(f"get_topographic_stats: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        new_topographic_stats: TopographicStats = query_topographic_stats(coords=selected_property.get_coords())

        log_debug(f"get_topographic_stats: stats recuperadas ({selected_property.id})")
        return ToolResult(content=str(new_topographic_stats))
    except Exception as e:
        log_error(f"get_topographic_stats: {e}")
        return ToolResult(content=_unexpected_error(e))


def _pil_to_png_bytes(img) -> bytes:
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def _cache_key_for(selected_property: Feature) -> str:
    """
    Chave estável pros caches de `classify_pasture`/`estimate_pasture_*`
    (`app/services/geospatial/pasture_cache.py`) — usa o código CAR real
    (imutável, único por propriedade) em vez de `selected_property.id`
    (o NOME escolhido pelo usuário, mutável e nada único: duas propriedades
    diferentes chamadas "Fazenda Jaraguá" colidem no mesmo arquivo de cache e
    uma mostra silenciosamente o mapa/histórico da outra). Cai pro id só pra
    feições sem CAR (ex.: buffer_area registrada por coordenada/URL).
    """
    return selected_property.get_metadata("car_code") or selected_property.id


def _safe_fetch_image(label: str, fetch_fn):
    """Busca um mapa 'extra' do boletim sem derrubar o PDF inteiro se essa camada específica falhar."""
    try:
        return fetch_fn()
    except Exception as error:
        log_error(f"{label} indisponível para o boletim: {error}")
        return None


@tool(tool_hooks=[_require_registered_property])
def generate_property_boletim(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Gera um boletim em PDF consolidando as análises da propriedade rural — localização,
    classificação de pastagem, biomassa, vigor, tipos de solo, histórico de biomassa
    (série 2000-atual), topografia e panorama climático (chuva/temperatura previstos) —
    com os mapas e gráficos correspondentes, pronto para compartilhar com agrônomos ou
    parceiros.

    IMPORTANTE: a biomassa é calculada para o mês/ano atual; idade, vigor e uso do
    solo (LULC) refletem o ano mais recente disponível no MapBiomas (2024). Avise o
    usuário sobre essa defasagem ao entregar o boletim.

    Use apenas quando o usuário pedir explicitamente um boletim, relatório ou PDF
    para compartilhar ou baixar. A geração consulta o satélite, o histórico de biomassa
    (exportação pixel a pixel) e serviços de previsão do tempo, podendo levar alguns
    minutos na primeira vez (chamadas seguintes para a mesma propriedade são mais
    rápidas graças ao cache do histórico de biomassa).

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Arquivo PDF do boletim com dados e mapas reais da propriedade.
    """
    log_debug(f"generate_property_boletim: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        coords = selected_property.get_coords()
        today = datetime.date.today()

        feature_key = _cache_key_for(selected_property)
        roi = ee.Geometry.MultiPolygon(coords)

        biomass_stats = get_biomass(
            roi, today.month, today.year, feature_key=feature_key
        )
        age_analysis = _safe_fetch_image(
            "idade da pastagem",
            lambda: analyze_pasture_age(roi=roi, car_code=feature_key),
        )
        vigor_analysis = _safe_fetch_image(
            "vigor da pastagem",
            lambda: analyze_pasture_vigor(roi=roi, car_code=feature_key),
        )
        lulc_stats = _safe_fetch_image(
            "uso e cobertura do solo",
            lambda: get_land_use_land_cover(roi, today.year, today.month),
        )

        pasture_stats = PastureStats(
            biomass_stats=biomass_stats,
            age_stats=age_analysis.stats if age_analysis else None,
            vigor_stats=vigor_analysis.stats if vigor_analysis else None,
            lulc_stats=lulc_stats,
        )
        car_code = selected_property.get_metadata("car_code") or selected_property.id or ""
        stats = PropertyStats(car_code=car_code, list_pasture_stats=[pasture_stats])

        location_image = retrieve_feature_images(coords)[0]

        pasture_result = analyze_pasture_classification(
            roi=roi, car_code=feature_key
        )
        pasture_map_image = pasture_result.image

        def _fetch_biomass_image():
            result = retrieve_t2g_biomass_image(
                coords, today.month, today.year, feature_key=feature_key
            )
            if result is not None:
                biomass_img, _target_year, _target_month = result
                return biomass_img
            return retrieve_gpw_biomass_image(coords, feature_key=feature_key)[0]

        biomass_map_image = _safe_fetch_image("mapa de biomassa", _fetch_biomass_image)
        vigor_map_image = vigor_analysis.image if vigor_analysis else None
        soil_map_image = _safe_fetch_image(
            "mapa de textura do solo",
            lambda: retrieve_feature_soil_texture_image(coords, feature_key=feature_key),
        )

        soil_stats = _safe_fetch_image("estatísticas de solo", lambda: get_soil_texture_stats(roi=roi))
        topographic_stats = _safe_fetch_image("dados topográficos", lambda: query_topographic_stats(coords=coords))

        biomass_history = _safe_fetch_image("histórico de biomassa", lambda: estimate_pasture_biomass_history(roi=roi, car_code=_cache_key_for(selected_property)))
        biomass_history_image_bytes = _pil_to_png_bytes(biomass_history["imagem"]) if biomass_history else None
        biomass_history_start_year = biomass_history["history_start_year"] if biomass_history else None
        biomass_history_end_year = biomass_history["history_end_year"] if biomass_history else None
        biomass_history_latest_avg_t_ha = (
            biomass_history["yearly_avg_t_ha"].get(biomass_history_end_year) if biomass_history else None
        )

        latitude, longitude = selected_property.get_centroid()
        rain_onset = _safe_fetch_image("início da estação chuvosa", lambda: get_rain_onset(latitude, longitude, today))
        dry_onset = _safe_fetch_image("início da estação seca", lambda: get_dry_season_onset(latitude, longitude, today))
        temperature_outlook = _safe_fetch_image("previsão de temperatura", lambda: estimate_temperature_outlook(latitude, longitude))
        precipitation_outlook = _safe_fetch_image("previsão de precipitação", lambda: estimate_monthly_precipitation_outlook(latitude, longitude))

        diagnostic_text = generate_boletim_diagnostic(pasture_stats, soil_stats)

        story = build_boletim_story(
            selected_property,
            stats,
            location_image_bytes=_pil_to_png_bytes(location_image),
            pasture_map_image_bytes=_pil_to_png_bytes(pasture_map_image),
            vigor_map_image_bytes=_pil_to_png_bytes(vigor_map_image) if vigor_map_image else None,
            biomass_map_image_bytes=_pil_to_png_bytes(biomass_map_image) if biomass_map_image else None,
            soil_map_image_bytes=_pil_to_png_bytes(soil_map_image) if soil_map_image else None,
            soil_stats=soil_stats,
            diagnostic_text=diagnostic_text,
            biomass_history_image_bytes=biomass_history_image_bytes,
            biomass_history_start_year=biomass_history_start_year,
            biomass_history_end_year=biomass_history_end_year,
            biomass_history_latest_avg_t_ha=biomass_history_latest_avg_t_ha,
            topographic_stats=topographic_stats,
            rain_onset=rain_onset,
            dry_onset=dry_onset,
            temperature_outlook=temperature_outlook,
            precipitation_outlook=precipitation_outlook,
        )
        pdf_bytes = render_document(story)

        log_debug(f"generate_property_boletim: boletim gerado ({selected_property.id})")
        return ToolResult(
            content=build_boletim_chat_summary(selected_property, pasture_stats),
            files=[File(
                content=pdf_bytes,
                format="pdf",
                mime_type="application/pdf",
                name=f"boletim_{selected_property.id}.pdf",
            )],
        )

    except Exception as e:
        log_error(f"generate_property_boletim: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_pasture_biomass_history(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Recupera a série histórica (2000 até o ano mais recente disponível) de biomassa seca
    de pastagem da propriedade, estimada a partir do Global Pasture Watch (GPW), com um
    gráfico de tendência.

    Use quando o usuário perguntar sobre a evolução/tendência da biomassa da pastagem ao
    longo dos anos, não apenas o valor mais recente. Resolução nativa da fonte (GPW) é
    30m, reamostrada pra grade de 10m — não inventa precisão espacial por talhão maior
    que a da fonte.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Tabela ano -> biomassa média (t/ha) e um gráfico de tendência em PNG.
    """
    log_debug(f"get_pasture_biomass_history: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        result = estimate_pasture_biomass_history(
            roi=roi, car_code=_cache_key_for(selected_property)
        )

        lines = [
            f"- {year}: {value} t/ha" if not math.isnan(value) else f"- {year}: sem pastagem mapeada"
            for year, value in sorted(result["yearly_avg_t_ha"].items())
        ]

        content = (
            f"Biomassa seca média de pastagem por ano ({result['history_start_year']}-{result['history_end_year']}):\n"
            + "\n".join(lines)
        )

        buffer = BytesIO()
        result["imagem"].save(buffer, format="PNG")

        log_debug(f"get_pasture_biomass_history: histórico gerado ({selected_property.id})")
        return ToolResult(content=content, images=[Image(content=buffer.getvalue())])

    except Exception as e:
        log_error(f"get_pasture_biomass_history: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_pasture_age(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Retorna a idade da pastagem (em anos) para a referência mais recente
    disponível. Usa a estimativa mais atual e, quando ela não pode ser
    calculada, o mapeamento oficial do MapBiomas.

    A idade é dividida em faixas (1-10, 10-20, 20-30, 30-40 e ≥40 anos) e
    inclui uma classe "≥40 (idade real indeterminada)" para pixels cujo dado
    de origem é censurado (pastagem já madura antes do início da série).

    Use quando o usuário perguntar pela idade da pastagem. Resolução nativa do
    asset de idade é 30m, reamostrada pra grade de 10m — não inventa precisão
    espacial por talhão maior que a da fonte.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Área (ha) por faixa de idade e um mapa PNG da propriedade.
    """
    log_debug(f"get_pasture_age: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        result = analyze_pasture_age(
            roi=roi, car_code=_cache_key_for(selected_property)
        )

        lines = [
            f"- {item.age} anos: {item.amount.value} ha"
            for item in result.stats.data
        ]
        source_note = (
            "estimativa mais recente"
            if result.source == "on_the_fly"
            else "mapeamento oficial do MapBiomas"
        )
        content = (
            f"Idade da pastagem para {result.pred_year} ({source_note}):\n"
            + ("\n".join(lines) if lines else "Nenhuma área de pastagem mapeada.")
        )

        images = []
        if result.image is not None:
            buffer = BytesIO()
            result.image.save(buffer, format="PNG")
            images.append(Image(content=buffer.getvalue()))

        log_debug(f"get_pasture_age: idade gerada ({selected_property.id}, {result.source})")
        return ToolResult(content=content, images=images or None)

    except Exception as e:
        log_error(f"get_pasture_age: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_pasture_vigor(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Retorna o vigor da pastagem (Baixo/Médio/Alto) para a referência mais
    recente disponível. Usa a estimativa mais atual e, quando ela não pode ser
    calculada, o mapeamento oficial do MapBiomas.

    A estimativa própria usa regressão harmônica sobre NDVI (Sentinel-2 +
    Cloud Score+) calibrada contra o asset estático de vigor do MapBiomas. Não é
    a metodologia oficial do MapBiomas — avise o usuário disso ao entregar o
    resultado, especialmente se a calibração cair no modo de limiar fixo.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Área (ha) por classe de vigor e um mapa PNG da propriedade.
    """
    log_debug(f"get_pasture_vigor: feature_id={feature_id}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        result = analyze_pasture_vigor(
            roi=roi, car_code=_cache_key_for(selected_property)
        )

        lines = [
            f"- {item.vigor}: {item.amount.value} ha"
            for item in result.stats.data
        ]

        if result.source == "mapbiomas":
            source_note = "mapeamento oficial do MapBiomas"
            disclaimer = ""
        else:
            source_note = "estimativa mais recente"
            disclaimer = (
                "\n\nAVISO: estimativa heurística própria (não é a metodologia oficial do MapBiomas)."
                if result.calibration_status == "fallback"
                else "\n\nEstimativa heurística própria, calibrada com o dado oficial do MapBiomas para esta propriedade."
            )

        content = (
            f"Vigor da pastagem para {result.pred_year} ({source_note}):\n"
            + ("\n".join(lines) if lines else "Nenhuma área de pastagem mapeada.")
            + disclaimer
        )

        images = []
        if result.image is not None:
            buffer = BytesIO()
            result.image.save(buffer, format="PNG")
            images.append(Image(content=buffer.getvalue()))

        log_debug(f"get_pasture_vigor: vigor gerado ({selected_property.id}, {result.source})")
        return ToolResult(content=content, images=images or None)

    except Exception as e:
        log_error(f"get_pasture_vigor: {e}")
        return ToolResult(content=_unexpected_error(e))
