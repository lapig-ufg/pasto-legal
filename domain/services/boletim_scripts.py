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


_RAINY_STARTED_MESSAGE = "The rainy season has already begun for this location."
_DRY_UNDERWAY_MESSAGE = "The dry season is currently underway."

_MONTH_NAMES_PT = {
    1: "janeiro",
    2: "fevereiro",
    3: "março",
    4: "abril",
    5: "maio",
    6: "junho",
    7: "julho",
    8: "agosto",
    9: "setembro",
    10: "outubro",
    11: "novembro",
    12: "dezembro",
}

CLIMATE_EXPLANATION = (
    "As informações meteorológicas são previsões baseadas em dados históricos para "
    "a região e em modelos que trabalham com probabilidades. No caso da informação "
    "sobre chegada da estação chuvosa ou seca, quanto mais distante a virada da "
    "estação, mais incerta é a previsão. Ela deve ser acompanhada regularmente para "
    "ser atualizada. Os dados de chuva também podem variar. Dados para as próximas "
    "semanas são mais precisos que dados para semanas ou meses mais distantes."
)


def _format_season_onset(value: Optional[str]) -> Optional[str]:
    """Traduz mensagens fixas de `season_forecast.py` e formata datas ISO em quinzena."""
    if not value:
        return None
    if value in _SEASON_ONSET_TRANSLATIONS:
        return _SEASON_ONSET_TRANSLATIONS[value]
    try:
        onset = date.fromisoformat(value)
    except ValueError:
        return value

    fortnight = "1ª" if onset.day <= 15 else "2ª"
    return f"{fortnight} quinzena de {_MONTH_NAMES_PT[onset.month]}/{onset.year}"


def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _next_season_row(
    rain_onset: Optional[str], dry_onset: Optional[str]
) -> Optional[Tuple[str, str]]:
    """Escolhe a única estação que é a *próxima* a começar (chuva ou seca).

    `get_rain_onset`/`get_dry_season_onset` devolvem a próxima data de cada
    estação, ou uma mensagem fixa quando aquela estação já está em curso. Se uma
    está em curso, a outra é necessariamente a próxima; se ambas têm data,
    escolhe a mais próxima.
    """
    rain_date = _parse_iso_date(rain_onset)
    dry_date = _parse_iso_date(dry_onset)

    if rain_onset == _RAINY_STARTED_MESSAGE and dry_date:
        return ("Início previsto da próxima estação seca", _format_season_onset(dry_onset))
    if dry_onset == _DRY_UNDERWAY_MESSAGE and rain_date:
        return ("Início previsto da próxima estação chuvosa", _format_season_onset(rain_onset))

    if rain_date and dry_date:
        if rain_date <= dry_date:
            return ("Início previsto da próxima estação chuvosa", _format_season_onset(rain_onset))
        return ("Início previsto da próxima estação seca", _format_season_onset(dry_onset))
    if rain_date:
        return ("Início previsto da próxima estação chuvosa", _format_season_onset(rain_onset))
    if dry_date:
        return ("Início previsto da próxima estação seca", _format_season_onset(dry_onset))

    # Nenhuma data futura: só faz sentido mostrar uma mensagem de indisponibilidade.
    if rain_onset == _RAINY_STARTED_MESSAGE or dry_onset == _DRY_UNDERWAY_MESSAGE:
        return None
    rain_text = _format_season_onset(rain_onset)
    if rain_text:
        return ("Início previsto da próxima estação chuvosa", rain_text)
    dry_text = _format_season_onset(dry_onset)
    if dry_text:
        return ("Início previsto da próxima estação seca", dry_text)
    return None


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
            area_value = round(pct * total_area, 2)
        else:
            area_value = value.value
        area_text = f"{_fmt_number(area_value)} {value.unity}"
        rows.append([label, area_text, f"{pct * 100:.0f}%"])
    return rows


def _build_diagnostic_summary(
    rural_property: Feature,
    pasture_stats: Optional[PastureStats],
    pasture_area_ha: Optional[float] = None,
    biomass_monthly: Optional[List[dict]] = None,
    biomass_history_yearly_avg: Optional[Dict[int, float]] = None,
) -> str:
    """Resumo enxuto para o diagnóstico: área, biomassa anual (matéria seca),
    variação mensal e evolução interanual. Sem LULC, sem idade, sem solo."""
    farm_name = rural_property.name or rural_property.id or "Propriedade"
    lines = [
        f"Propriedade: {farm_name}",
        f"Área total: {_fmt_number(rural_property.total_area)} ha",
    ]

    pasture_area = _resolve_pasture_area(pasture_stats, pasture_area_ha)
    if pasture_area is not None:
        lines.append(f"Área de pastagem: {_fmt_number(pasture_area)} ha")

    biomass = pasture_stats.biomass_stats if pasture_stats else None
    # Guarda dura: o diagnóstico só interpreta biomassa ANUAL. Um total mensal
    # é só uma fração do ano e, lido como produtividade anual, distorce o texto.
    if biomass is not None and biomass.period == "anual":
        lines.append(
            f"Biomassa anual ({biomass.observation_year}): "
            f"{_fmt_number(biomass.amount.value)} t de matéria seca"
        )
        if biomass.density_t_ha is not None:
            lines.append(
                f"Produtividade anual: {_fmt_number(biomass.density_t_ha)} "
                "t/ha/ano de matéria seca"
            )

    monthly = sorted(
        (
            entry for entry in (biomass_monthly or [])
            if entry.get("density_t_ha") is not None
        ),
        key=lambda entry: (int(entry["year"]), int(entry["month"])),
    )
    if monthly:
        low = min(monthly, key=lambda entry: float(entry["density_t_ha"]))
        high = max(monthly, key=lambda entry: float(entry["density_t_ha"]))
        average = sum(float(entry["density_t_ha"]) for entry in monthly) / len(monthly)
        lines.append(
            "Variação mensal da produtividade: "
            f"menor em {int(low['month']):02d}/{int(low['year'])} "
            f"({_fmt_number(low['density_t_ha'])} t/ha/mês); "
            f"maior em {int(high['month']):02d}/{int(high['year'])} "
            f"({_fmt_number(high['density_t_ha'])} t/ha/mês); "
            f"média dos meses disponíveis de {_fmt_number(average)} t/ha/mês."
        )

    history = {
        int(year): float(value)
        for year, value in (biomass_history_yearly_avg or {}).items()
        if value is not None and math.isfinite(value)
    }
    if history:
        years = sorted(history)
        low_year = min(years, key=lambda year: history[year])
        high_year = max(years, key=lambda year: history[year])
        average = sum(history.values()) / len(history)
        lines.append(
            f"Histórico ({years[0]}-{years[-1]}): média de {_fmt_number(average)} "
            f"t/ha/ano; maior em {high_year} ({_fmt_number(history[high_year])}); "
            f"menor em {low_year} ({_fmt_number(history[low_year])})."
        )

    return "\n".join(lines)


def generate_boletim_diagnostic(summary: str) -> Optional[str]:
    """
    Gera o texto da seção "Diagnóstico do Pasto Legal" via LLM a partir do
    resumo montado por `_build_diagnostic_summary` (não recalcula nada — só
    interpreta).

    Retorna None (a seção some do boletim) se não houver dado nenhum pra
    interpretar, ou se a chamada ao modelo falhar — o boletim nunca deixa de
    ser gerado por causa do diagnóstico.
    """
    if not summary or not summary.strip():
        return None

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


def _build_soil_diagnostic_summary(soil_stats: SoilStats) -> str:
    lines = [
        f"Ano de referência: {soil_stats.observation_year}",
        "Distribuição das classes texturais do solo (0-30 cm):",
    ]
    for item in soil_stats.data:
        lines.append(f"- {item.soil_class}: {_fmt_number(item.amount.value)} {item.amount.unity}")
    return "\n".join(lines)


def generate_soil_diagnostic(soil_stats: Optional[SoilStats]) -> Optional[str]:
    """Parágrafo curto de solo para a seção "Tipos de Solo" (independente do
    diagnóstico principal). Retorna None se não houver dado ou se a LLM falhar."""
    if not soil_stats or not soil_stats.data:
        return None

    summary = _build_soil_diagnostic_summary(soil_stats)

    from domain.services.response_sanitizer import strip_leaked_reasoning

    try:
        from semente.backends.base import AgentInput

        from domain.agents.soil_diagnostic_agent import soil_diagnostic_agent

        turn = soil_diagnostic_agent.run(AgentInput(text=summary))
        content = turn.content if turn else None
        content = strip_leaked_reasoning(content) if isinstance(content, str) else content
        return content.strip() if isinstance(content, str) and content.strip() else None
    except Exception as exc:
        log_warning(f"generate_soil_diagnostic: falha ao gerar parágrafo de solo: {exc}")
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


BIOMASS_EXPLANATION_PARAGRAPHS = [
    (
        "O dado de biomassa anual traz quanta biomassa (em termos de matéria seca) "
        "foi produzida na fazenda em um ano. O satélite não sabe quanto capim o gado "
        "comeu, nem onde. Portanto, a diferença entre o dado e a realidade observada, "
        "ainda que você não tenha um dado preciso do estoque atual, aponta para o "
        "consumo do rebanho ao longo do ano."
    ),
    (
        "A informação de biomassa, seja ela mensal ou anual, não representa um estoque "
        "atual, mas traz indicações muito úteis sobre as pastagens. Tanto o dado do mês "
        "mais recente quanto a comparação mês a mês indicam adequação ou inadequação do "
        "manejo. Se o pasto produziu dentro do esperado para o clima do mês, isso "
        "significa que o manejo provavelmente está adequado, não importando se se trata "
        "de um pasto vedado ou onde havia gado. Se a área estava vedada, é preciso cuidar "
        "para que o capim não passe do ponto. Se o pasto recebeu animais e manteve a "
        "produtividade esperada, o gado foi retirado no momento certo."
    ),
    (
        "Por outro lado, se o capim produziu abaixo do esperado na presença de gado, há "
        "diferentes possibilidades: o pasto pode ter sofrido sobrecarga, o que "
        "prejudicou sua rebrota, ou estar sofrendo com alguma praga. Se o pasto estava "
        "vedado e produziu abaixo do esperado, é provável que tenha passado do ponto."
    ),
    (
        "As perguntas a que os dados de biomassa do Pasto Legal ajudam a responder, "
        "portanto, são: meu capim produziu dentro do esperado para as condições "
        "climáticas ao longo dos meses? Que áreas produziram dentro ou acima do esperado "
        "e que áreas não produziram? Juntando isso com a carga animal a que cada área "
        "esteve sujeita e durante quanto tempo, os dados ajudam a melhorar continuamente "
        "o manejo e a perceber sinais de degradação antes que se tornem irreversíveis."
    ),
]


def _build_biomass_blocks(pasture_stats: Optional[PastureStats]) -> List[Flowable]:
    if pasture_stats is None or pasture_stats.biomass_stats is None:
        return [pdf.placeholder_note("Dados de biomassa indisponíveis para esta propriedade.")]

    biomass = pasture_stats.biomass_stats
    is_annual = biomass.period == "anual"
    period_label = "Biomassa Anual" if is_annual else "Biomassa Mensal"
    reference_label = "Ano" if is_annual else "Mês"
    if is_annual:
        reference_value = str(biomass.observation_year)
    else:
        reference_value = f"{biomass.observation_month:02d}/{biomass.observation_year}"

    rows = [[
        reference_value,
        _fmt_number(biomass.amount.value),
        _fmt_number(biomass.pasture_area_ha) if biomass.pasture_area_ha is not None else "—",
        _fmt_number(biomass.density_t_ha) if biomass.density_t_ha is not None else "—",
    ]]

    if is_annual:
        note = (
            "A biomassa do boletim é o total anual do último ano completo "
            f"disponível, referente a {biomass.observation_year}. O ano corrente "
            "ainda não tem série anual completa."
        )
    else:
        note = "A biomassa mensal usa o último mês completo disponível."

    return [
        pdf.placeholder_note(note),
        pdf.data_table(
            [reference_label, f"{period_label} (t)", "Área de pastagem (ha)", f"Produtividade ({biomass.density_label})"],
            rows,
            col_widths=[0.18, 0.27, 0.27, 0.28],
        ),
        pdf.placeholder_note(
            "Os valores são de matéria seca: representam o crescimento efetivo do "
            "capim no período, não o estoque disponível hoje, e não descontam o "
            "consumo animal."
        ),
    ]


def _build_monthly_biomass_blocks(monthly: Optional[List[dict]]) -> List[Flowable]:
    entries = [entry for entry in (monthly or []) if entry.get("image_bytes")]
    if not entries:
        return [pdf.placeholder_note("Mapas mensais indisponíveis para esta propriedade.")]

    entries.sort(key=lambda entry: (int(entry["year"]), int(entry["month"])))
    latest = entries[-1]
    rows = [
        [
            f"{int(entry['month']):02d}/{int(entry['year'])}",
            _fmt_number(entry["amount_t"]),
            _fmt_number(entry["pasture_area_ha"]),
            _fmt_number(entry["density_t_ha"]),
        ]
        for entry in entries
    ]

    blocks: List[Flowable] = [
        pdf.subsection_title("Biomassa Mensal"),
        pdf.single_image(
            latest["image_bytes"],
            caption=f"Mapa de biomassa mensal ({int(latest['month']):02d}/{int(latest['year'])})",
            image_height_mm=90,
        ),
        pdf.spacer(2),
        pdf.data_table(
            ["Mês", "Biomassa Mensal (t)", "Área de pastagem (ha)", "Produtividade (t/ha/mês)"],
            rows,
            col_widths=[0.16, 0.28, 0.28, 0.28],
        ),
    ]

    previous = entries[:-1]
    if previous:
        blocks.append(pdf.spacer(2))
        blocks.append(pdf.subsection_title("Meses anteriores"))
        blocks.append(pdf.image_grid(
            [entry["image_bytes"] for entry in previous],
            captions=[f"{int(entry['month']):02d}/{int(entry['year'])}" for entry in previous],
            columns=3,
            image_height_mm=45,
        ))

    return blocks


def _build_biomass_explanation_blocks() -> List[Flowable]:
    blocks: List[Flowable] = []
    for paragraph in BIOMASS_EXPLANATION_PARAGRAPHS:
        blocks.append(pdf.body_text(paragraph))
        blocks.append(pdf.spacer(2))
    if blocks:
        blocks.pop()
    return blocks


def _build_soil_blocks(
    soil_stats: Optional[SoilStats],
    soil_map_image_bytes: Optional[bytes],
    soil_diagnostic_text: Optional[str] = None,
) -> List[Flowable]:
    blocks: List[Flowable] = []

    if soil_map_image_bytes:
        blocks.append(pdf.single_image(soil_map_image_bytes, caption="Textura do solo", image_height_mm=90))
        blocks.append(pdf.spacer(2))

    # O breve diagnóstico de solo vem logo após o mapa, antes da tabela.
    if soil_diagnostic_text:
        blocks.append(pdf.body_text(soil_diagnostic_text))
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

    next_season = _next_season_row(rain_onset, dry_onset)
    if next_season:
        summary_rows.append(next_season)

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

    if blocks:
        blocks.append(pdf.spacer(2))
        blocks.append(pdf.body_text(CLIMATE_EXPLANATION))
    else:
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
    biomass_monthly: Optional[List[dict]] = None,
    soil_map_image_bytes: Optional[bytes] = None,
    soil_stats: Optional[SoilStats] = None,
    soil_diagnostic_text: Optional[str] = None,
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

    story.append(pdf.spacer(3))
    story.extend(_build_monthly_biomass_blocks(biomass_monthly))

    # O histórico de biomassa é parte da análise de biomassa (mapas, tabelas e
    # gráfico no mesmo lugar), não uma seção numerada independente.
    history_blocks = _build_biomass_history_blocks(
        biomass_history_image_bytes, biomass_history_start_year, biomass_history_end_year, biomass_history_yearly_avg,
    )
    story.append(pdf.spacer(3))
    story.extend(history_blocks)

    story.append(pdf.spacer(3))
    story.extend(_build_biomass_explanation_blocks())

    if soil_map_image_bytes or soil_stats:
        story.append(pdf.spacer(4))
        soil_blocks = _build_soil_blocks(soil_stats, soil_map_image_bytes, soil_diagnostic_text)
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
