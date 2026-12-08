import datetime
import math

from io import BytesIO

import PIL

from semente import tool
from semente import ToolResult
from semente.context import Context as RunContext
from semente import File, Image, Video
from semente.logging import log_debug, log_warning, log_error

from tool_errors import record_tool_error

from semente.hooks.tool_hooks import validate_state_hook

from domain.services.video import gif_bytes_to_mp4_bytes
from domain.services.geospatial.image import append_continuous_colorbar, draw_corner_label
from domain.services.geospatial.gee import (
    BIOMASS_VIDEO_PALETTE,
    BiomassPeriodUnavailable,
    get_biomass,
    get_gpw_biomass_image_annual,
    retrieve_feature_images,
    retrieve_gpw_biomass_image,
    retrieve_t2g_biomass_image,
    retrieve_t2g_biomass_video,
    retrieve_feature_soil_texture_image,
    get_soil_texture_stats,
    query_topographic_stats,
    _annual_year_candidates,
    _latest_complete_reference_month,
    _resolve_requested_month,
    )
from domain.services.geospatial.land_use import get_land_use_land_cover
from domain.services.geospatial.pasture_classification import (
    PastureYearUnavailableError,
    analyze_pasture_classification,
)
from domain.services.geospatial.pasture_biomass import estimate_pasture_biomass_history
from domain.services.geospatial.pasture_age import analyze_pasture_age
from domain.services.geospatial.season_forecast import get_rain_onset, get_dry_season_onset
from domain.services.geospatial.climate_outlook import estimate_monthly_precipitation_outlook, estimate_temperature_outlook
from domain.services.boletim_scripts import (
    _build_diagnostic_summary,
    build_boletim_chat_summary,
    build_boletim_story,
    generate_boletim_diagnostic,
    generate_soil_diagnostic,
)
from domain.services.pdf_scripts import render_document
from domain.schemas.property_stats import (
    PASTURE_AGE_GUIDANCE,
    PastureStats,
    PropertyStats,
    TopographicStats,
)
from domain.schemas.feature import Feature
from domain.utils.feature_utils import resolve_feature
import ee


# Property-scoped tools are only available once at least one feature is
# registered in the session (``all_properties``).
_require_registered_property = validate_state_hook("all_properties")


def _feature_not_found(feature_id: str) -> str:
    return f"Feição não encontrada: {feature_id}."


def _unexpected_error(error: Exception) -> str:
    message = f"Não foi possível concluir a operação: {error}."
    record_tool_error(message)
    return message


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
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def generate_biomass_image(
    run_context: RunContext,
    feature_id: str,
    month: int | None = None,
    year: int | None = None,
) -> ToolResult:
    """
    Gera um mapa temático da biomassa (matéria seca) sobre os limites da propriedade rural.

    Por padrão usa o último mês completo. Se um mês/ano for informado e não houver
    imagem de biomassa mensal (T2G) para esse período, tenta até dois meses anteriores
    (3 meses no total). Se ainda assim não houver dados mensais, usa o mapa
    anual do Global Pasture Watch (GPW) do ano solicitado ou, quando esse ano não
    estiver disponível no GPW, o ano mais recente publicado.

    A data solicitada não pode estar no futuro. O mês corrente ainda está em
    coleta, então não é usado para biomassa: a geração começa no último mês
    completo e pode recuar até dois meses adicionais.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        month (int, optional): Mês de referência (1 a 12). Padrão: mês anterior completo.
        year (int, optional): Ano de referência. Padrão: ano do último mês completo.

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
        if month is None and year is None:
            requested_year, requested_month = _latest_complete_reference_month(today)
        else:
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
                "Legenda: Acumulado de biomassa no mês de referência, em t/ha "
                "(densidade — não é o total da propriedade). "
                "Vermelho (Baixa concentração) a Verde escuro (Alta concentração). "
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
                "Legenda: Acumulado de biomassa no ano de referência, em t/ha/ano "
                "(densidade — não é o total da propriedade). "
                "Vermelho (Baixa concentração) a Verde escuro (Alta concentração). "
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
    último mês completo. Meses sem dados do satélite (UGPP) são omitidos; se houver
    menos de dois meses com dados, o vídeo não é gerado.

    A geração consulta o satélite para cada mês do intervalo e pode levar dezenas
    de segundos. Use apenas quando o usuário pedir explicitamente um vídeo,
    animação ou evolução temporal da biomassa.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        start_year (int): Ano inicial do vídeo (mínimo 2025).
        start_month (int): Mês inicial (1 a 12).
        end_year (int): Ano final (limitado ao último mês completo).
        end_month (int): Mês final (1 a 12, limitado ao último mês completo).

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
                    "ou um mapa de biomassa do último mês completo."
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
                "escala fixa entre os frames: Vermelho (Baixa concentração) a Verde "
                f"escuro (Alta concentração), variando de {round(global_min, 1)} a "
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
    Recupera estatísticas compostas de biomassa, idade da pastagem e
    classificação de uso do solo para a referência mais recente disponível.
    Cada indicador usa a estimativa mais atual e, quando ela não pode ser
    calculada, o mapeamento oficial do MapBiomas.

    A biomassa aqui é a mais recente (mensal quando existe). Para capacidade de
    suporte, Unidade Animal (UA) ou qualquer conta que exija o TOTAL ANUAL, use
    `get_biomass_value_annual` em vez desta ferramenta.

    Use esta ferramenta quando o usuário perguntar sobre:
    - Classificação de uso do solo (LULC) incluindo: Silvicultura, Cana, Soja, Arroz, Café, Citrus, etc.
    - Idade da pastagem.
    - Um panorama geral da propriedade.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        Dicionário contendo a área de biomassa, idade e uso e cobertura do solo.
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
        lulc_stats = get_land_use_land_cover(roi, today.year, today.month)

        new_pasture_stats = PastureStats(
            biomass_stats=biomass_stats,
            age_stats=age_analysis.stats,
            lulc_stats=lulc_stats,
        )

        log_debug(f"get_pasture_stats: stats recuperadas ({selected_property.id})")
        return ToolResult(content=str(new_pasture_stats))
    except Exception as e:
        log_error(f"get_pasture_stats: {e}")
        return ToolResult(content=_unexpected_error(e))


def _biomass_fallback_note(
    effective_year: int,
    effective_month: int | None,
    requested_year: int,
    requested_month: int | None,
    period: str,
) -> str:
    """Aviso explícito quando o período efetivo difere do pedido."""
    if period == "anual":
        if effective_year == requested_year:
            return ""
        if requested_year >= datetime.date.today().year:
            return (
                f"O ano de {requested_year} ainda não tem total anual completo; "
                f"usando o ano de {effective_year}."
            )
        return (
            f"Não havia total anual disponível para {requested_year}; "
            f"usando o ano de {effective_year} (fallback)."
        )

    if effective_year == requested_year and effective_month == requested_month:
        return ""
    if (requested_year, requested_month) >= (
        datetime.date.today().year,
        datetime.date.today().month,
    ):
        return (
            f"O mês de {requested_month:02d}/{requested_year} ainda está em coleta; "
            f"usando {effective_month:02d}/{effective_year}."
        )
    return (
        f"Não havia dados mensais para {requested_month:02d}/{requested_year}; "
        f"usando {effective_month:02d}/{effective_year} (fallback)."
    )


def _validate_month(month: int | None) -> str | None:
    if month is not None and not 1 <= month <= 12:
        return "Período inválido: o mês deve estar entre 1 (janeiro) e 12 (dezembro)."
    return None


@tool(tool_hooks=[_require_registered_property])
def get_biomass_value_monthly(
    run_context: RunContext,
    feature_id: str,
    month: int | None = None,
    year: int | None = None,
) -> ToolResult:
    """
    Recupera o valor TOTAL de biomassa (toneladas) acumulada em um mês, usando
    exclusivamente a série mensal T2G.

    Use esta ferramenta quando o usuário pedir a biomassa de um mês específico
    ou a biomassa mensal mais recente.

    O resultado traz:
    - total de biomassa em TONELADAS da área analisada (NÃO é t/ha);
    - área de pastagem considerada (ha);
    - densidade média (t/ha/mês).

    Se não houver dado no mês pedido, tenta até 2 meses anteriores (3 meses no
    total) e informa qual mês foi efetivamente usado. Nunca usa o produto anual.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        month (int, optional): Mês de referência (1 a 12). Padrão: último mês completo.
        year (int, optional): Ano de referência. Padrão: ano do último mês completo.

    Return:
        ToolResult: Total em toneladas, área de pastagem e densidade média.
    """
    log_debug(
        f"get_biomass_value_monthly: feature_id={feature_id}, month={month}, year={year}"
    )
    validation_error = _validate_month(month)
    if validation_error:
        return ToolResult(content=validation_error)

    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        intended_year, intended_month = _resolve_requested_month(month, year)
        if (intended_year, intended_month) > (today.year, today.month):
            return ToolResult(
                content=(
                    f"Período inválido: {intended_month:02d}/{intended_year} está no futuro. "
                    "Informe um mês/ano igual ou anterior ao atual."
                )
            )

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        stats = get_biomass(
            roi,
            month=month,
            year=year,
            feature_key=_cache_key_for(selected_property),
            period="mensal",
            max_fallbacks=2,
        )
        note = _biomass_fallback_note(
            stats.observation_year,
            stats.observation_month,
            intended_year,
            intended_month,
            "mensal",
        )
        content = f"{note}\n\n{stats}" if note else str(stats)

        log_debug(
            f"get_biomass_value_monthly: stats recuperadas "
            f"({selected_property.id}, {stats.observation_month}/{stats.observation_year})"
        )
        return ToolResult(content=content)
    except BiomassPeriodUnavailable as e:
        log_warning(f"get_biomass_value_monthly: {e}")
        return ToolResult(content=str(e))
    except Exception as e:
        log_error(f"get_biomass_value_monthly: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_biomass_value_annual(
    run_context: RunContext,
    feature_id: str,
    year: int | None = None,
) -> ToolResult:
    """
    Recupera o valor TOTAL de biomassa (toneladas) de um ano completo, usando
    exclusivamente o produto anual (Global Pasture Watch).

    Use esta ferramenta para capacidade de suporte, Unidade Animal (UA) e
    qualquer conta que exija forragem total anual.

    Regras:
    - O ano corrente NUNCA é usado: ele ainda não tem série anual completa.
    - Se o ano pedido não existir, tenta até 2 anos anteriores.
    - O resultado informa o ano efetivamente usado.

    O resultado traz:
    - total de biomassa em TONELADAS da área analisada (NÃO é t/ha);
    - área de pastagem considerada (ha);
    - densidade média (t/ha/ano).

    params:
        feature_id (str): Identificador (id) da feição registrada.
        year (int, optional): Ano de referência. Padrão: último ano completo disponível.

    Return:
        ToolResult: Total anual em toneladas, área de pastagem e densidade média.
    """
    log_debug(f"get_biomass_value_annual: feature_id={feature_id}, year={year}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        if year is not None and year > today.year:
            return ToolResult(
                content=(
                    f"Período inválido: {year} está no futuro. "
                    "Informe um ano igual ou anterior ao atual."
                )
            )

        roi = ee.Geometry.MultiPolygon(selected_property.get_coords())
        stats = get_biomass(
            roi,
            year=year,
            feature_key=_cache_key_for(selected_property),
            period="anual",
            max_fallbacks=2,
        )
        intended_year = (
            int(year) if year is not None else _annual_year_candidates(None, 2)[0]
        )
        note = _biomass_fallback_note(
            stats.observation_year,
            None,
            intended_year,
            None,
            "anual",
        )
        content = f"{note}\n\n{stats}" if note else str(stats)

        log_debug(
            f"get_biomass_value_annual: stats recuperadas "
            f"({selected_property.id}, {stats.observation_year})"
        )
        return ToolResult(content=content)
    except BiomassPeriodUnavailable as e:
        log_warning(f"get_biomass_value_annual: {e}")
        return ToolResult(content=str(e))
    except Exception as e:
        log_error(f"get_biomass_value_annual: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_biomass_image_monthly(
    run_context: RunContext,
    feature_id: str,
    month: int | None = None,
    year: int | None = None,
) -> ToolResult:
    """
    Gera o mapa de biomassa mensal (T2G) da propriedade ou piquete.

    Use quando o usuário pedir um mapa de biomassa de um mês ou o mapa mensal
    mais recente. Se não houver dado no mês pedido, tenta até 2 meses anteriores.
    Nunca usa o mapa anual como substituto.

    A escala do mapa é DENSIDADE (t/ha), não o total da propriedade.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        month (int, optional): Mês de referência (1 a 12). Padrão: último mês completo.
        year (int, optional): Ano de referência. Padrão: ano do último mês completo.

    Return:
        ToolResult: Mapa PNG em t/ha e a data efetivamente usada.
    """
    log_debug(
        f"get_biomass_image_monthly: feature_id={feature_id}, month={month}, year={year}"
    )
    validation_error = _validate_month(month)
    if validation_error:
        return ToolResult(content=validation_error)

    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        intended_year, intended_month = _resolve_requested_month(month, year)
        if (intended_year, intended_month) > (today.year, today.month):
            return ToolResult(
                content=(
                    f"Período inválido: {intended_month:02d}/{intended_year} está no futuro. "
                    "Informe um mês/ano igual ou anterior ao atual."
                )
            )

        result = retrieve_t2g_biomass_image(
            selected_property.get_coords(),
            intended_month,
            intended_year,
            feature_key=_cache_key_for(selected_property),
            max_fallbacks=2,
        )
        if result is None:
            return ToolResult(
                content=(
                    f"Não há dados mensais de biomassa para "
                    f"{intended_month:02d}/{intended_year} nem para os 2 meses anteriores."
                )
            )

        biomass_img, target_year, target_month = result
        note = _biomass_fallback_note(
            target_year, target_month, intended_year, intended_month, "mensal"
        )
        text = (
            "Mapa de biomassa mensal (T2G). A escala é em t/ha (densidade), "
            f"não é o total da propriedade. Data referência: mês {target_month}, "
            f"ano {target_year}."
        )
        if note:
            text = f"{note} {text}"

        buffer = BytesIO()
        biomass_img.save(buffer, format="PNG")
        log_debug(
            f"get_biomass_image_monthly: mapa gerado "
            f"({selected_property.id}, {target_month}/{target_year})"
        )
        return ToolResult(content=text, images=[Image(content=buffer.getvalue())])
    except Exception as e:
        log_error(f"get_biomass_image_monthly: {e}")
        return ToolResult(content=_unexpected_error(e))


@tool(tool_hooks=[_require_registered_property])
def get_biomass_image_annual(
    run_context: RunContext,
    feature_id: str,
    year: int | None = None,
) -> ToolResult:
    """
    Gera o mapa de biomassa anual (Global Pasture Watch) da propriedade ou piquete.

    Use quando o usuário pedir um mapa de biomassa de um ano inteiro. O ano
    corrente nunca é usado; se o ano pedido não existir, tenta até 2 anos
    anteriores e informa o ano efetivamente usado. Nunca usa o mapa mensal como
    substituto.

    A escala do mapa é DENSIDADE (t/ha/ano), não o total da propriedade.

    params:
        feature_id (str): Identificador (id) da feição registrada.
        year (int, optional): Ano de referência. Padrão: último ano completo disponível.

    Return:
        ToolResult: Mapa PNG em t/ha/ano e o ano efetivamente usado.
    """
    log_debug(f"get_biomass_image_annual: feature_id={feature_id}, year={year}")
    try:
        selected_property = resolve_feature(run_context, feature_id)
        if selected_property is None:
            log_warning(f"Feição não encontrada: {feature_id}")
            return ToolResult(content=_feature_not_found(feature_id))

        today = datetime.date.today()
        if year is not None and year > today.year:
            return ToolResult(
                content=(
                    f"Período inválido: {year} está no futuro. "
                    "Informe um ano igual ou anterior ao atual."
                )
            )

        biomass_img, target_year = get_gpw_biomass_image_annual(
            selected_property.get_coords(),
            year=year,
            feature_key=_cache_key_for(selected_property),
            max_fallbacks=2,
        )
        intended_year = (
            int(year) if year is not None else _annual_year_candidates(None, 2)[0]
        )
        note = _biomass_fallback_note(
            target_year, None, intended_year, None, "anual"
        )
        text = (
            "Mapa de biomassa anual (GPW). A escala é em t/ha/ano (densidade), "
            f"não é o total da propriedade. Data referência: ano {target_year}."
        )
        if note:
            text = f"{note} {text}"

        buffer = BytesIO()
        biomass_img.save(buffer, format="PNG")
        log_debug(
            f"get_biomass_image_annual: mapa gerado "
            f"({selected_property.id}, {target_year})"
        )
        return ToolResult(content=text, images=[Image(content=buffer.getvalue())])
    except BiomassPeriodUnavailable as e:
        log_warning(f"get_biomass_image_annual: {e}")
        return ToolResult(content=str(e))
    except Exception as e:
        log_error(f"get_biomass_image_annual: {e}")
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


def _fetch_monthly_biomass_series(
    coords,
    roi,
    feature_key: str,
    reference_year: int | None,
    today: datetime.date,
) -> list[dict]:
    """Mapas e estatísticas mensais (T2G) do ano de referência, pulando meses sem dado.

    Cada item devolvido tem ``year``, ``month``, ``image_bytes``, ``amount_t``,
    ``pasture_area_ha`` e ``density_t_ha`` — o formato consumido pelo boletim.
    """
    if reference_year is None:
        reference_year = today.year - 1

    # O T2G cobre só parte do território. Um teste rápido evita 12 tentativas
    # falhas (e lentas) numa propriedade sem dado mensal.
    try:
        probe = retrieve_t2g_biomass_image(
            coords, today.month, today.year, feature_key=feature_key, max_fallbacks=2
        )
    except Exception as error:
        log_warning(f"_fetch_monthly_biomass_series: T2G indisponível: {error}")
        return []
    if probe is None:
        return []

    entries: list[dict] = []
    for month in range(1, 13):
        try:
            result = retrieve_t2g_biomass_image(
                coords, month, reference_year, feature_key=feature_key, max_fallbacks=0
            )
            if result is None:
                continue
            image, target_year, target_month = result
            stats = get_biomass(
                roi,
                month=target_month,
                year=target_year,
                feature_key=feature_key,
                period="mensal",
                max_fallbacks=0,
            )
        except Exception as error:
            log_warning(
                f"_fetch_monthly_biomass_series: sem biomassa mensal para "
                f"{month:02d}/{reference_year}: {error}"
            )
            continue

        if stats.pasture_area_ha is None or stats.density_t_ha is None:
            continue
        entries.append({
            "year": target_year,
            "month": target_month,
            "image_bytes": _pil_to_png_bytes(image),
            "amount_t": stats.amount.value,
            "pasture_area_ha": stats.pasture_area_ha,
            "density_t_ha": stats.density_t_ha,
        })
    return entries


@tool(tool_hooks=[_require_registered_property])
def generate_property_boletim(run_context: RunContext, feature_id: str) -> ToolResult:
    """
    Gera um boletim em PDF consolidando as análises da propriedade rural.

    Use apenas quando o usuário pedir explicitamente um boletim, relatório ou PDF
    para compartilhar ou baixar.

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

        # O boletim usa SOMENTE biomassa anual (Global Pasture Watch): um total
        # mensal é só uma fração do ano e, lido como produtividade, distorce o
        # diagnóstico. `period="anual"` resolve o último ano completo (nunca o
        # ano corrente) e nunca cai para o valor mensal.
        biomass_stats = _safe_fetch_image(
            "estatísticas de biomassa anual",
            lambda: get_biomass(
                roi, year=today.year, feature_key=feature_key, period="anual"
            ),
        )
        age_analysis = _safe_fetch_image(
            "idade da pastagem",
            lambda: analyze_pasture_age(roi=roi, car_code=feature_key),
        )

        pasture_stats = PastureStats(
            biomass_stats=biomass_stats,
            age_stats=age_analysis.stats if age_analysis else None,
        )
        car_code = selected_property.get_metadata("car_code") or selected_property.id or ""
        stats = PropertyStats(car_code=car_code, list_pasture_stats=[pasture_stats])

        location_image = retrieve_feature_images(coords)[0]

        pasture_result = analyze_pasture_classification(
            roi=roi, car_code=feature_key
        )
        pasture_map_image = pasture_result.image

        def _fetch_biomass_image():
            # Mesmo ano da estatística anual, para mapa e números nunca
            # divergirem. Sem estatística, tenta o último ano completo.
            year = biomass_stats.observation_year if biomass_stats else today.year
            return get_gpw_biomass_image_annual(
                coords, year=year, feature_key=feature_key
            )

        biomass_map_result = _safe_fetch_image("mapa de biomassa anual", _fetch_biomass_image)
        biomass_map_image = biomass_map_result[0] if biomass_map_result else None
        biomass_map_year = biomass_map_result[1] if biomass_map_result else None

        # Mapas mensais (T2G) do mesmo ano de referência da biomassa anual.
        monthly_reference_year = biomass_stats.observation_year if biomass_stats else (today.year - 1)
        biomass_monthly = _safe_fetch_image(
            "mapas mensais de biomassa",
            lambda: _fetch_monthly_biomass_series(
                coords, roi, feature_key, monthly_reference_year, today
            ),
        ) or []

        soil_map_image = _safe_fetch_image(
            "mapa de textura do solo",
            lambda: retrieve_feature_soil_texture_image(
                coords, feature_key=feature_key, pasture_only=True
            ),
        )

        soil_stats = _safe_fetch_image("estatísticas de solo", lambda: get_soil_texture_stats(roi=roi))
        soil_diagnostic_text = generate_soil_diagnostic(soil_stats)
        topographic_stats = _safe_fetch_image("dados topográficos", lambda: query_topographic_stats(coords=coords))

        biomass_history = _safe_fetch_image("histórico de biomassa", lambda: estimate_pasture_biomass_history(roi=roi, car_code=_cache_key_for(selected_property)))
        biomass_history_image_bytes = _pil_to_png_bytes(biomass_history["imagem"]) if biomass_history else None
        biomass_history_start_year = biomass_history["history_start_year"] if biomass_history else None
        biomass_history_end_year = biomass_history["history_end_year"] if biomass_history else None
        biomass_history_yearly_avg = biomass_history["yearly_avg_t_ha"] if biomass_history else None

        latitude, longitude = selected_property.get_centroid()
        rain_onset = _safe_fetch_image("início da estação chuvosa", lambda: get_rain_onset(latitude, longitude, today))
        dry_onset = _safe_fetch_image("início da estação seca", lambda: get_dry_season_onset(latitude, longitude, today))
        temperature_outlook = _safe_fetch_image("previsão de temperatura", lambda: estimate_temperature_outlook(latitude, longitude))
        precipitation_outlook = _safe_fetch_image("previsão de precipitação", lambda: estimate_monthly_precipitation_outlook(latitude, longitude))

        diagnostic_summary = _build_diagnostic_summary(
            selected_property,
            pasture_stats,
            pasture_area_ha=pasture_result.area_pasto_ha,
            biomass_monthly=biomass_monthly,
            biomass_history_yearly_avg=biomass_history_yearly_avg,
        )
        diagnostic_text = generate_boletim_diagnostic(diagnostic_summary)

        story = build_boletim_story(
            selected_property,
            stats,
            location_image_bytes=_pil_to_png_bytes(location_image),
            pasture_map_image_bytes=_pil_to_png_bytes(pasture_map_image),
            pasture_area_ha=pasture_result.area_pasto_ha,
            biomass_map_image_bytes=_pil_to_png_bytes(biomass_map_image) if biomass_map_image else None,
            biomass_map_year=biomass_map_year,
            biomass_monthly=biomass_monthly,
            soil_map_image_bytes=_pil_to_png_bytes(soil_map_image) if soil_map_image else None,
            soil_stats=soil_stats,
            soil_diagnostic_text=soil_diagnostic_text,
            diagnostic_text=diagnostic_text,
            biomass_history_image_bytes=biomass_history_image_bytes,
            biomass_history_start_year=biomass_history_start_year,
            biomass_history_end_year=biomass_history_end_year,
            biomass_history_yearly_avg=biomass_history_yearly_avg,
            topographic_stats=topographic_stats,
            rain_onset=rain_onset,
            dry_onset=dry_onset,
            temperature_outlook=temperature_outlook,
            precipitation_outlook=precipitation_outlook,
        )
        pdf_bytes = render_document(story)

        log_debug(f"generate_property_boletim: boletim gerado ({selected_property.id})")
        return ToolResult(
            content=build_boletim_chat_summary(
                selected_property, pasture_stats, pasture_area_ha=pasture_result.area_pasto_ha
            ),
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
    longo dos anos, não apenas o valor mais recente.

    params:
        feature_id (str): Identificador (id) da feição registrada.

    Return:
        ToolResult: Tabela ano -> densidade média (t/ha/ano) e um gráfico de tendência em PNG.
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
            f"- {year}: {value} t/ha/ano"
            if not math.isnan(value)
            else f"- {year}: sem pastagem mapeada"
            for year, value in sorted(result["yearly_avg_t_ha"].items())
        ]

        content = (
            "Biomassa seca média de pastagem por ano "
            f"({result['history_start_year']}-{result['history_end_year']}), "
            "em densidade (t/ha/ano — não é o total da propriedade):\n"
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
            + f"\n\n{PASTURE_AGE_GUIDANCE}"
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
