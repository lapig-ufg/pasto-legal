import datetime
import math
from datetime import date
from typing import Dict, List, Optional, Tuple

from semente.logging import log_warning
from reportlab.platypus import Flowable

from domain.schemas.feature import Feature
from domain.schemas.property_stats import (
    PASTURE_AGE_MEANING,
    AgeData,
    AgeStats,
    BiomassStats,
    LULCData,
    LULCStats,
    PastureStats,
    PropertyStats,
    SoilStats,
    TopographicStats,
    Value,
)
from domain.services import pdf_scripts as pdf


_SEASON_ONSET_TRANSLATIONS = {
    "The rainy season has already begun for this location.": "A estação chuvosa já começou nesta localização.",
    "The dry season is currently underway.": "A estação seca já está em curso.",
    "No rain season is defined for this location.":
        "Não há estação chuvosa definida para esta localização.",
    "No end of the rainy season is defined for this location.":
        "Não há fim da estação chuvosa definido para esta localização.",
    "Rain-season climatology is not configured on this server.":
        "A climatologia da estação chuvosa não está configurada neste servidor.",
    "Rain-season climatology is temporarily unavailable.":
        "A climatologia da estação chuvosa está temporariamente indisponível.",
}


def _format_season_onset(value: Optional[str]) -> Optional[str]:
    """Traduz as mensagens fixas de `season_forecast.py` (em inglês) e formata datas ISO em dd/mm/aaaa."""
    if not value:
        return None
    if value in _SEASON_ONSET_TRANSLATIONS:
        return _SEASON_ONSET_TRANSLATIONS[value]
    try:
        return datetime.date.fromisoformat(value).strftime("%d/%m/%Y")
    except ValueError:
        return value


def build_placeholder_property_stats(car_code: str) -> PropertyStats:
    """Monta um PropertyStats com dados de exemplo (placeholder), no formato real esperado pela issue #126."""
    current_year = date.today().year

    pasture_stats = PastureStats(
        biomass_stats=BiomassStats(observation_year=current_year, period="anual", amount=Value(value=14.8, unity="t/ha")),
        age_stats=AgeStats(
            observation_year=current_year,
            data=[
                AgeData(age="0-2 anos", amount=Value(value=120.0, unity="ha")),
                AgeData(age="2-5 anos", amount=Value(value=80.0, unity="ha")),
                AgeData(age="5+ anos", amount=Value(value=45.0, unity="ha")),
            ],
        ),
        lulc_stats=LULCStats(
            observation_year=current_year,
            data=[
                LULCData(lulc_class="Pastagem", amount=Value(value=210.0, unity="ha")),
                LULCData(lulc_class="Vegetação Nativa", amount=Value(value=35.0, unity="ha")),
                LULCData(lulc_class="Área Antrópica", amount=Value(value=10.0, unity="ha")),
            ],
        ),
    )

    return PropertyStats(car_code=car_code, list_pasture_stats=[pasture_stats])


def _municipio_uf(rural_property: Feature) -> str:
    """Monta 'Município/UF' (ex.: 'Corrego do Ouro/GO') a partir da região e do CAR."""
    municipio = rural_property.region
    car_code = rural_property.get_metadata("car_code")
    uf = car_code[:2] if car_code and len(car_code) >= 2 else None

    if municipio and uf:
        return f"{municipio}/{uf}"
    return municipio or ""


def _format_coord(lat: float, lon: float) -> str:
    """Coordenada de referência no padrão brasileiro: 'lat / lon' com vírgula decimal."""
    return f"{lat:.5f} / {lon:.5f}".replace(".", ",")


def _fmt_number(value: float, decimals: int = 2) -> str:
    """Número no padrão brasileiro: ponto como milhar e vírgula como decimal."""
    formatted = f"{value:,.{decimals}f}"
    return formatted.replace(",", "X").replace(".", ",").replace("X", ".")


def _rows_with_percentage(pairs: List[Tuple[str, Value]], total_area: Optional[float] = None) -> List[List[str]]:
    """Linhas [rótulo, área, percentual] — percentual relativo à soma das próprias linhas da tabela.

    Quando `total_area` é informado, a área de cada linha é recalculada a partir do
    percentual (que continua baseado na soma das linhas) multiplicado por esse total.
    """
    total = sum(value.value for _, value in pairs)
    rows = []
    for label, value in pairs:
        pct = (value.value / total) if total else 0.0
        if total_area is not None:
            amount = Value(value=round(pct * total_area, 2), unity=value.unity)
            area_text = str(amount)
        else:
            area_text = str(value)
        rows.append([label, area_text, f"{pct * 100:.0f}%"])
    return rows


def generate_boletim_diagnostic(pasture_stats: Optional[PastureStats], soil_stats: Optional[SoilStats]) -> Optional[str]:
    """
    Gera o texto da seção "Diagnóstico do Pasto Legal" via LLM, interpretando os
    dados já coletados da propriedade (não recalcula nada — só resume/interpreta).

    Retorna None (a seção some do boletim) se não houver dado nenhum pra
    interpretar, ou se a chamada ao modelo falhar — o boletim nunca deixa de
    ser gerado por causa do diagnóstico.
    """
    if pasture_stats is None:
        return None

    # Guarda dura: o diagnóstico SÓ pode interpretar biomassa anual. Um total
    # mensal é apenas uma fração do ano e, lido como produtividade, gera
    # diagnósticos distorcidos. Se chegar um valor mensal, ele nem entra no
    # resumo enviado ao modelo.
    diagnostic_stats = pasture_stats
    if pasture_stats.biomass_stats is not None and pasture_stats.biomass_stats.period != "anual":
        diagnostic_stats = pasture_stats.model_copy(update={"biomass_stats": None})

    summary_parts = [str(diagnostic_stats)]
    if soil_stats:
        summary_parts.append(str(soil_stats))
    summary = "\n\n".join(summary_parts)

    # Import local pelo mesmo motivo do agente acima.
    from domain.services.response_sanitizer import strip_leaked_reasoning

    try:
        # Imports locais para evitar ciclo: domain.agent importa analysis_tools,
        # que importa este módulo.
        from semente.backends.base import AgentInput

        from domain.agents.boletim_diagnostic_agent import boletim_diagnostic_agent

        turn = boletim_diagnostic_agent.run(AgentInput(text=summary))
        content = turn.content if turn else None
        content = strip_leaked_reasoning(content) if isinstance(content, str) else content
        return content.strip() if isinstance(content, str) and content.strip() else None
    except Exception as exc:
        log_warning(f"generate_boletim_diagnostic: falha ao gerar diagnóstico: {exc}")
        return None


def _resolve_pasture_area(
    pasture_stats: Optional[PastureStats], pasture_area_ha: Optional[float] = None
) -> Optional[float]:
    """Área de pastagem efetivamente considerada (Sentinel/classificação), nunca o LULC."""
    if pasture_area_ha is not None:
        return pasture_area_ha
    if pasture_stats and pasture_stats.biomass_stats:
        return pasture_stats.biomass_stats.pasture_area_ha
    return None


def _build_age_blocks(
    pasture_stats: Optional[PastureStats],
    pasture_area_ha: Optional[float] = None,
) -> List[Flowable]:
    blocks: List[Flowable] = []
    if pasture_stats and pasture_stats.age_stats and pasture_stats.age_stats.data:
        blocks.append(pdf.placeholder_note(PASTURE_AGE_MEANING))
        blocks.append(pdf.placeholder_note(f"Ano de referência: {pasture_stats.age_stats.observation_year}."))
        blocks.append(pdf.data_table(
            ["Tempo como Pastagem (anos)", "Área", "Percentual"],
            _rows_with_percentage(
                [(item.age, item.amount) for item in pasture_stats.age_stats.data],
                total_area=_resolve_pasture_area(pasture_stats, pasture_area_ha),
            ),
        ))
    else:
        blocks.append(pdf.placeholder_note("Dados de idade indisponíveis."))
    return blocks


def _build_biomass_blocks(pasture_stats: Optional[PastureStats]) -> List[Flowable]:
    if pasture_stats is None or pasture_stats.biomass_stats is None:
        return [pdf.placeholder_note("Dados de biomassa indisponíveis para esta propriedade.")]

    biomass = pasture_stats.biomass_stats
    label = f"Estimativa de biomassa ({biomass.reference_period_label})"

    rows: List[Tuple[str, str]] = [
        ("Ano de referência", str(biomass.observation_year)),
        (label, f"{biomass.amount.value:.1f} {biomass.amount.unity}"),
    ]
    if biomass.pasture_area_ha is not None:
        rows.append(("Área de pastagem considerada", f"{biomass.pasture_area_ha:.2f} ha"))
    if biomass.density_t_ha is not None:
        rows.append(("Produtividade média", f"{biomass.density_t_ha:.2f} {biomass.density_label}"))

    return [
        # A ressalva de periodicidade vive dentro da seção de biomassa, e não
        # como um aviso genérico na abertura do boletim.
        pdf.placeholder_note(
            "A biomassa do boletim é o total anual do último ano completo "
            f"disponível, referente a {biomass.observation_year}. O ano corrente "
            "ainda não tem série anual completa."
        ),
        pdf.key_value_table(rows),
    ]


def _build_soil_blocks(
    soil_stats: Optional[SoilStats], soil_map_image_bytes: Optional[bytes]
) -> List[Flowable]:
    blocks: List[Flowable] = []

    if soil_map_image_bytes:
        blocks.append(pdf.single_image(soil_map_image_bytes, caption="Textura do solo", image_height_mm=90))
        blocks.append(pdf.spacer(2))

    if soil_stats and soil_stats.data:
        blocks.append(pdf.placeholder_note(f"Ano de referência: {soil_stats.observation_year}."))
        blocks.append(pdf.data_table(
            ["Classe Textural", "Área", "Percentual"],
            _rows_with_percentage([(item.soil_class, item.amount) for item in soil_stats.data]),
        ))
    else:
        blocks.append(pdf.placeholder_note("Dados de textura do solo indisponíveis."))

    return blocks


def _build_biomass_history_blocks(
    image_bytes: Optional[bytes],
    history_start_year: Optional[int],
    history_end_year: Optional[int],
    yearly_avg_t_ha: Optional[Dict[int, float]] = None,
) -> List[Flowable]:
    if not image_bytes:
        return [pdf.placeholder_note("Histórico de biomassa indisponível para esta propriedade.")]

    blocks: List[Flowable] = [
        pdf.single_image(
            image_bytes,
            caption="Evolução da biomassa (ton/ha/ano de matéria seca)",
        ),
    ]

    # Anos sem pastagem mapeada chegam como NaN — ficam fora da tabela e das
    # estatísticas-resumo em vez de aparecerem como "nan".
    valid = {
        int(year): float(value)
        for year, value in (yearly_avg_t_ha or {}).items()
        if value is not None and math.isfinite(value)
    }
    if valid:
        years = sorted(valid)
        blocks.append(pdf.spacer(2))
        blocks.append(pdf.data_table(
            ["Ano", "Biomassa (t/ha/ano)"],
            [[str(year), _fmt_number(valid[year])] for year in years],
            col_widths=[0.35, 0.65],
        ))

        max_year = max(years, key=lambda year: valid[year])
        min_year = min(years, key=lambda year: valid[year])
        overall_avg = sum(valid.values()) / len(valid)
        blocks.append(pdf.spacer(2))
        blocks.append(pdf.key_value_table([
            ("Média de todos os anos", f"{_fmt_number(overall_avg)} t/ha/ano"),
            (f"Maior valor ({max_year})", f"{_fmt_number(valid[max_year])} t/ha/ano"),
            (f"Menor valor ({min_year})", f"{_fmt_number(valid[min_year])} t/ha/ano"),
        ]))
    elif history_start_year is not None and history_end_year is not None:
        blocks.append(pdf.placeholder_note(
            f"Série histórica disponível de {history_start_year} a {history_end_year}."
        ))

    return blocks


def _build_topographic_blocks(topographic_stats: Optional[TopographicStats]) -> List[Flowable]:
    if not topographic_stats:
        return [pdf.placeholder_note("Dados topográficos indisponíveis para esta propriedade.")]

    return [pdf.key_value_table([
        ("Altitude média", str(topographic_stats.elevation)),
        ("Declividade média", str(topographic_stats.slope)),
    ])]


def _build_climate_blocks(
    rain_onset: Optional[str],
    dry_onset: Optional[str],
    temperature_outlook: Optional[dict],
    precipitation_outlook: Optional[List[Tuple[datetime.date, Optional[float]]]],
) -> List[Flowable]:
    summary_rows: List[Tuple[str, str]] = []

    rain_onset_text = _format_season_onset(rain_onset)
    if rain_onset_text:
        summary_rows.append(("Início previsto da estação chuvosa", rain_onset_text))

    dry_onset_text = _format_season_onset(dry_onset)
    if dry_onset_text:
        summary_rows.append(("Início previsto da estação seca", dry_onset_text))

    if temperature_outlook:
        summary_rows.append((
            f"Temperatura prevista (próximos {temperature_outlook['days']} dias)",
            f"média entre {temperature_outlook['avg_min_c']:.1f}°C e {temperature_outlook['avg_max_c']:.1f}°C",
        ))

    blocks: List[Flowable] = []
    if summary_rows:
        blocks.append(pdf.key_value_table(summary_rows))

    if precipitation_outlook:
        if blocks:
            blocks.append(pdf.spacer(2))
        blocks.append(pdf.data_table(
            ["Mês", "Precipitação média prevista"],
            [
                [month.strftime("%m/%Y"), f"{mm:.1f} mm" if mm is not None else "sem previsão"]
                for month, mm in precipitation_outlook
            ],
        ))

    if not blocks:
        blocks.append(pdf.placeholder_note("Panorama climático indisponível no momento."))

    return blocks


def build_boletim_story(
    rural_property: Feature,
    property_stats: PropertyStats,
    location_image_bytes: bytes,
    pasture_map_image_bytes: bytes,
    pasture_area_ha: Optional[float] = None,
    biomass_map_image_bytes: Optional[bytes] = None,
    biomass_map_year: Optional[int] = None,
    soil_map_image_bytes: Optional[bytes] = None,
    soil_stats: Optional[SoilStats] = None,
    diagnostic_text: Optional[str] = None,
    biomass_history_image_bytes: Optional[bytes] = None,
    biomass_history_start_year: Optional[int] = None,
    biomass_history_end_year: Optional[int] = None,
    biomass_history_yearly_avg: Optional[Dict[int, float]] = None,
    topographic_stats: Optional[TopographicStats] = None,
    rain_onset: Optional[str] = None,
    dry_onset: Optional[str] = None,
    temperature_outlook: Optional[dict] = None,
    precipitation_outlook: Optional[List[Tuple[datetime.date, Optional[float]]]] = None,
    emission_date: Optional[date] = None,
) -> List[Flowable]:
    """
    Monta a lista de flowables do boletim: diagnóstico executivo (quando o
    texto LLM está disponível), localização da propriedade (seção 1, imagem
    de satélite), pastagem (áreas e mapa), biomassa (com o histórico),
    tipos de solo, topografia, idade da pastagem e panorama climático — cada
    seção temática espacial mostra o mapa temático sozinho, em largura cheia
    (a imagem de satélite "crua" já tem seção própria no início, não repete
    lado a lado em cada seção).
    """
    emission_date = emission_date or date.today()
    farm_name = rural_property.name or rural_property.id or "Propriedade"
    municipio_uf = _municipio_uf(rural_property)
    pasture_stats_list = property_stats.list_pasture_stats or []
    latest_pasture_stats = pasture_stats_list[-1] if pasture_stats_list else None

    subtitle = f"Data de Emissão: {emission_date.strftime('%d/%m/%Y')} · ID: {rural_property.id}"
    if municipio_uf:
        subtitle = f"{municipio_uf} · {subtitle}"

    story: List[Flowable] = [
        pdf.masthead(farm_name, subtitle),
    ]

    # Diagnóstico do Pasto Legal — a visão geral da propriedade NÃO vive aqui:
    # tem seção numerada própria (a 1.), então a imagem de localização nunca
    # conflita com o diagnóstico vazio (o agente LLM está desabilitado
    # temporariamente).
    if diagnostic_text:
        story.append(pdf.section_header("Diagnóstico do Pasto Legal"))
        story.append(pdf.spacer(3))
        story.append(pdf.body_text(diagnostic_text))
        story.append(pdf.spacer(4))

    if location_image_bytes:
        story.append(pdf.section_header(
            "1. Localização da Propriedade",
            pdf.single_image(location_image_bytes, caption="Imagem de satélite com o limite do CAR", image_height_mm=90),
        ))
        location_rows: List[Tuple[str, str]] = []
        if municipio_uf:
            location_rows.append(("Município/UF", municipio_uf))
        latitude, longitude = rural_property.get_centroid()
        location_rows.append(("Coordenadas de referência", _format_coord(latitude, longitude)))
        story.append(pdf.spacer(2))
        story.append(pdf.key_value_table(location_rows))
        story.append(pdf.spacer(4))

    story.append(pdf.section_header(
        "2. Dados de Pastagem",
        pdf.single_image(pasture_map_image_bytes, caption="Classificação de pastagem", image_height_mm=90),
    ))
    effective_pasture_area = _resolve_pasture_area(latest_pasture_stats, pasture_area_ha)
    pasture_rows: List[Tuple[str, str]] = [
        ("Área total da propriedade", f"{_fmt_number(rural_property.total_area)} ha"),
    ]
    if effective_pasture_area is not None:
        pasture_rows.append(("Área de pastagem", f"{_fmt_number(effective_pasture_area)} ha"))
    story.append(pdf.spacer(2))
    story.append(pdf.key_value_table(pasture_rows))
    story.append(pdf.spacer(4))

    if biomass_map_image_bytes:
        biomass_caption = "Mapa de biomassa anual"
        if biomass_map_year is not None:
            biomass_caption = f"Mapa de biomassa anual ({biomass_map_year})"
        story.append(pdf.section_header(
            "3. Análise de Biomassa",
            pdf.single_image(biomass_map_image_bytes, caption=biomass_caption, image_height_mm=90),
        ))
        story.append(pdf.spacer(3))
    else:
        story.append(pdf.section_header("3. Análise de Biomassa"))
        story.append(pdf.spacer(3))
    story.extend(_build_biomass_blocks(latest_pasture_stats))

    # O histórico de biomassa é parte da análise de biomassa (mapas, tabelas e
    # gráfico no mesmo lugar), não uma seção numerada independente.
    history_blocks = _build_biomass_history_blocks(
        biomass_history_image_bytes, biomass_history_start_year, biomass_history_end_year, biomass_history_yearly_avg,
    )
    story.append(pdf.spacer(3))
    story.extend(history_blocks)

    if soil_map_image_bytes or soil_stats:
        story.append(pdf.spacer(4))
        soil_blocks = _build_soil_blocks(soil_stats, soil_map_image_bytes)
        story.append(pdf.section_header("4. Tipos de Solo", soil_blocks[0]))
        story.extend(soil_blocks[1:])

    story.append(pdf.spacer(4))
    topo_blocks = _build_topographic_blocks(topographic_stats)
    story.append(pdf.section_header("5. Dados Topográficos", topo_blocks[0]))
    story.extend(topo_blocks[1:])

    story.append(pdf.spacer(4))
    age_blocks = _build_age_blocks(latest_pasture_stats, pasture_area_ha)
    story.append(pdf.section_header("6. Idade da Pastagem", age_blocks[0]))
    story.extend(age_blocks[1:])

    story.append(pdf.spacer(4))
    climate_blocks = _build_climate_blocks(rain_onset, dry_onset, temperature_outlook, precipitation_outlook)
    story.append(pdf.section_header("7. Panorama Climático", climate_blocks[0]))
    story.extend(climate_blocks[1:])

    return story


def build_boletim_chat_summary(
    rural_property: Feature,
    pasture_stats: PastureStats,
    pasture_area_ha: Optional[float] = None,
) -> str:
    """Monta a mensagem de chat que acompanha o PDF, pronta em Python (sem depender da LLM
    compor um resumo criativo) — reduz o boletim a uma única chamada de tool cujo resultado
    a LLM só precisa repassar ao usuário.
    """
    farm_name = rural_property.name or rural_property.id or "Propriedade"

    reference_year = None
    effective_pasture_area = _resolve_pasture_area(pasture_stats, pasture_area_ha)
    if pasture_stats.biomass_stats:
        reference_year = pasture_stats.biomass_stats.observation_year
    elif pasture_stats.age_stats:
        reference_year = pasture_stats.age_stats.observation_year

    year_text = f" (ano de referência *{reference_year}*)" if reference_year else ""
    area_text = (
        f"*{effective_pasture_area:g} ha* de pastagem"
        if effective_pasture_area is not None
        else "área de pastagem mapeada"
    )

    biomass_text = ""
    if pasture_stats.biomass_stats:
        biomass = pasture_stats.biomass_stats
        period_label = "anual" if biomass.period == "anual" else "mensal"
        biomass_text = (
            f" A biomassa {period_label} do {biomass.reference_period_label} é de "
            f"*{biomass.amount.value:.1f} {biomass.amount.unity}*."
        )

    return (
        f"O boletim em PDF da *{farm_name}* foi gerado com sucesso!{year_text} A propriedade tem "
        f"{area_text}.{biomass_text} O documento traz um diagnóstico geral, os mapas de pastagem, "
        "biomassa e solo, além do histórico de biomassa, dados topográficos e panorama "
        "climático — pronto para compartilhar com seu agrônomo ou parceiros."
    )
