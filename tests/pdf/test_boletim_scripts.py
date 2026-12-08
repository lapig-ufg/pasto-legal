"""
Teste unitário e hermético do report builder do boletim (sem GEE, sem credenciais).

`Feature`/`FeatureMetadata` são puros Pydantic, sem dependência de GEE. As
imagens usadas são PNGs sintéticos (sem depender do satélite) só para exercitar
o layout lado a lado.

    .venv/bin/python -m pytest tests/pdf/test_boletim_scripts.py -v
"""
import os
from io import BytesIO
from types import SimpleNamespace

import datetime

from semente.configs.prompts import set_prompts_dir

# The domain package eagerly imports the GEE-bound agent; mock Earth Engine and
# point the prompts loader at domain/prompts so this stays hermetic.
set_prompts_dir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../domain/prompts"))

import ee  # noqa: E402

ee.ServiceAccountCredentials = lambda *a, **k: object()
ee.Initialize = lambda *a, **k: None

from PIL import Image as PILImage  # noqa: E402
from pypdf import PdfReader  # noqa: E402

from domain.schemas.feature import Feature, FeatureMetadata  # noqa: E402
from domain.schemas.property_stats import (  # noqa: E402
    BiomassStats,
    PastureStats,
    SoilData,
    SoilStats,
    TopographicStats,
    Value,
)
from domain.services.boletim_scripts import (  # noqa: E402
    _format_season_onset,
    _rows_with_percentage,
    build_boletim_story,
    build_placeholder_property_stats,
)
from domain.services.pdf_scripts import render_document  # noqa: E402
from domain.tools import analysis_tools  # noqa: E402


def _sample_image_bytes(color=(80, 150, 90)) -> bytes:
    buffer = BytesIO()
    PILImage.new("RGB", (200, 150), color=color).save(buffer, format="PNG")
    return buffer.getvalue()


def _build_sample_property() -> Feature:
    return Feature(
        feature_id="GO-5205703-5B18B6DF441C4B7FA9444DDC127CF6C0",
        coords=[[[[0.0, 0.0], [0.0, 1.0], [1.0, 1.0], [0.0, 0.0]]]],
        metadata=[
            FeatureMetadata(key="car_code", value="GO-5205703-5B18B6DF441C4B7FA9444DDC127CF6C0"),
            FeatureMetadata(key="name", value="Fazenda Blue"),
        ],
        total_area=23.4674,
        region="Corrego do Ouro",
        feature_type="rural_property",
    )


def _build_full_story(rural_property: Feature, stats, **overrides):
    kwargs = dict(
        location_image_bytes=_sample_image_bytes((150, 130, 100)),
        pasture_map_image_bytes=_sample_image_bytes((40, 120, 60)),
        biomass_map_image_bytes=_sample_image_bytes((120, 60, 40)),
        soil_map_image_bytes=_sample_image_bytes((168, 56, 0)),
    )
    kwargs.update(overrides)
    return build_boletim_story(rural_property, stats, **kwargs)


def test_build_placeholder_property_stats_has_all_sections():
    stats = build_placeholder_property_stats("GO-5205703-5B18B6DF441C4B7FA9444DDC127CF6C0")

    assert stats.list_pasture_stats
    assert stats.list_pasture_stats[0].biomass_stats

    latest = stats.list_pasture_stats[-1]
    assert latest.age_stats and latest.age_stats.data
    assert latest.lulc_stats and latest.lulc_stats.data


def test_build_boletim_story_renders_valid_pdf_with_expected_content():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    assert pdf_bytes.startswith(b"%PDF-")

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Fazenda Blue" in text
    assert "Data de Emissão" in text
    # O código CAR aparece no cabeçalho (ID) e pode quebrar em linhas no layout.
    assert "GO-5205703-5B18B6DF441C4B7FA9444DDC127CF" in text
    assert "6C0" in text
    # A imagem de satélite vive na seção numerada 1 ("Localização da
    # Propriedade"), independente do diagnóstico LLM estar vazio.
    assert "1. Localização da Propriedade" in text
    assert "Imagem de satélite com o limite do CAR" in text
    assert "2. Dados de Pastagem" in text
    assert "Área total da propriedade" in text
    assert "23,47 ha" in text
    assert "Análise de Biomassa" in text
    assert "Idade da Pastagem" in text
    assert "Tipos de Solo" in text
    # O mapa de uso e cobertura (LULC) do MapBiomas sai das análises do boletim.
    assert "Uso e Cobertura do Solo" not in text
    # O boletim não abre mais com uma caixa de aviso genérica: as ressalvas
    # vivem dentro das seções específicas a que se referem.
    assert "AVISO" not in text
    assert "Global Pasture Watch" not in text


def test_build_boletim_story_shows_total_and_pasture_areas():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats, pasture_area_ha=210.0)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Área total da propriedade" in text
    assert "23,47 ha" in text
    assert "Área de pastagem" in text
    assert "210,00 ha" in text
    assert "Uso e Cobertura do Solo" not in text


def test_build_boletim_story_falls_back_gracefully_without_optional_maps():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats,
        biomass_map_image_bytes=None, soil_map_image_bytes=None,
    )
    pdf_bytes = render_document(story)

    assert pdf_bytes.startswith(b"%PDF-")

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)
    assert "Mapas mensais indisponíveis para esta propriedade." in text


def test_build_boletim_story_falls_back_to_id_without_name():
    rural_property = _build_sample_property()
    rural_property.metadata = [m for m in rural_property.metadata if m.key != "name"]
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = reader.pages[0].extract_text()

    # Sem nome, o título do boletim cai para o id (código CAR).
    assert "Fazenda Blue" not in text
    assert "GO-5205703-5B18B6DF441C4B7FA9444DDC127CF" in text
    assert "6C0" in text


def test_build_boletim_story_shows_location_image_without_diagnostic_text():
    """Regressão: a imagem de localização tem seção numerada própria (a 1.),
    então precisa renderizar mesmo com o texto do diagnóstico LLM ausente —
    sem isso, ela sumia do boletim enquanto o agente está desabilitado."""
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats, diagnostic_text=None)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "1. Localização da Propriedade" in text
    assert "Imagem de satélite com o limite do CAR" in text
    assert len(reader.pages[0].images) >= 1
    assert "2. Dados de Pastagem" in text
    # Diagnóstico ausente: a seção some inteira.
    assert "Diagnóstico do Pasto Legal" not in text


def test_build_boletim_story_includes_diagnostic_section_when_provided():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats, diagnostic_text="Esta propriedade apresenta bom estado geral.",
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Diagnóstico do Pasto Legal" in text
    assert "Esta propriedade apresenta bom estado geral." in text
    # A localização continua na seção 1 mesmo com o diagnóstico presente.
    assert "1. Localização da Propriedade" in text


def test_build_boletim_story_omits_municipio_uf_when_region_is_missing():
    rural_property = _build_sample_property()
    rural_property.region = None
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = reader.pages[0].extract_text()

    assert "/GO" not in text


def test_build_boletim_story_shows_municipality_and_reference_coordinates():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Município/UF" in text
    assert "Corrego do Ouro/GO" in text
    assert "Coordenadas de referência" in text

    latitude, longitude = rural_property.get_centroid()
    assert f"{latitude:.5f}".replace(".", ",") in text
    assert f"{longitude:.5f}".replace(".", ",") in text

    # A tabela complementa a imagem, então vem depois do título da seção 1.
    assert text.index("Coordenadas de referência") > text.index("1. Localização da Propriedade")


def test_build_boletim_story_renders_soil_table_with_percentage():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    soil_stats = SoilStats(
        observation_year=2026,
        data=[
            SoilData(soil_class="Argila", amount=Value(value=15.0, unity="hectares")),
            SoilData(soil_class="Arenoso", amount=Value(value=5.0, unity="hectares")),
        ],
    )

    story = _build_full_story(rural_property, stats, soil_stats=soil_stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Argila" in text
    assert "75%" in text  # 15 / (15 + 5)
    assert "25%" in text  # 5 / (15 + 5)


def test_build_boletim_story_places_soil_paragraph_after_map_before_table():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    soil_stats = SoilStats(
        observation_year=2026,
        data=[SoilData(soil_class="Argila", amount=Value(value=15.0, unity="hectares"))],
    )

    story = _build_full_story(
        rural_property,
        stats,
        soil_stats=soil_stats,
        soil_diagnostic_text="O solo é predominantemente argiloso e retém bem a água.",
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "O solo é predominantemente argiloso e retém bem a água." in text
    assert text.index("O solo é predominantemente argiloso") > text.index("Textura do solo")
    assert text.index("O solo é predominantemente argiloso") < text.index("Classe Textural")


def test_soil_diagnostic_summary_uses_pt_br_numbers():
    from domain.services.boletim_scripts import _build_soil_diagnostic_summary

    soil_stats = SoilStats(
        observation_year=2026,
        data=[SoilData(soil_class="Argila", amount=Value(value=1500.5, unity="hectares"))],
    )

    summary = _build_soil_diagnostic_summary(soil_stats)

    assert "Ano de referência: 2026" in summary
    assert "Argila: 1.500,50 hectares" in summary


def test_build_boletim_story_includes_new_sections_with_placeholders_when_absent():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Histórico de biomassa indisponível" in text
    assert "5. Dados Topográficos" in text
    assert "Dados topográficos indisponíveis" in text
    assert "6. Idade da Pastagem" in text
    assert "7. Panorama Climático" in text
    assert "Panorama climático indisponível" in text
    # A idade da pastagem é o último item temático, imediatamente antes do clima.
    assert text.index("6. Idade da Pastagem") > text.index("5. Dados Topográficos")
    assert text.index("6. Idade da Pastagem") < text.index("7. Panorama Climático")
    # O histórico de biomassa agora vive dentro da análise de biomassa.
    assert "Histórico de Biomassa" not in text


def test_build_boletim_story_renders_biomass_history_section():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats,
        biomass_history_image_bytes=_sample_image_bytes((30, 90, 30)),
        biomass_history_start_year=2000,
        biomass_history_end_year=2024,
        biomass_history_yearly_avg={2000: 3.0, 2010: 4.25, 2024: 3.456},
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Evolução da biomassa (ton/ha/ano de matéria seca)" in text
    assert "Biomassa (t/ha/ano)" in text
    assert "3,00" in text and "4,25" in text and "3,46" in text
    assert "Média de todos os anos" in text
    assert "Maior valor (2010)" in text
    assert "Menor valor (2000)" in text
    # O gráfico vive dentro da seção de biomassa, não em seção própria.
    assert "Histórico de Biomassa" not in text
    assert text.index("Evolução da biomassa") > text.index("3. Análise de Biomassa")


def test_build_boletim_story_renders_topographic_section():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    topographic_stats = TopographicStats(
        elevation=Value(value=540.2, unity="metros"),
        slope=Value(value=5.3, unity="graus"),
    )

    story = _build_full_story(rural_property, stats, topographic_stats=topographic_stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "540.2 metros" in text
    assert "5.3 graus" in text


def test_build_boletim_story_renders_climate_section():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats,
        rain_onset="2026-10-15",
        dry_onset="The dry season is currently underway.",
        temperature_outlook={"days": 7, "avg_max_c": 31.2, "avg_min_c": 19.8, "max_c": 34.0, "min_c": 17.5},
        precipitation_outlook=[(datetime.date(2026, 10, 1), 45.3), (datetime.date(2026, 11, 1), 120.7)],
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)
    normalized = " ".join(text.split())

    assert "Início previsto da próxima estação chuvosa" in normalized
    assert "1ª quinzena de outubro/2026" in normalized
    # Só a próxima estação aparece; a estação em curso não vira linha.
    assert "A estação seca já está em curso." not in normalized
    assert "Início previsto da próxima estação seca" not in normalized
    assert "19.8" in normalized and "31.2" in normalized
    assert "45.3 mm" in normalized
    assert "120.7 mm" in normalized
    assert "modelos que trabalham com probabilidades" in normalized


def test_build_boletim_story_shows_only_the_nearest_next_season():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats,
        rain_onset="2027-01-10",
        dry_onset="2026-11-05",
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)
    normalized = " ".join(text.split())

    # A seca (05/11/2026) vem antes da chuva (10/01/2027).
    assert "Início previsto da próxima estação seca" in normalized
    assert "1ª quinzena de novembro/2026" in normalized
    assert "Início previsto da próxima estação chuvosa" not in normalized
    assert "1ª quinzena de janeiro/2027" not in normalized


def test_build_boletim_story_shows_missing_forecast_instead_of_fake_zero():
    """Regressão: mês sem previsão (None) nunca vira '0.0 mm' — isso pareceria
    'previsão de zero chuva' quando é só 'sem dado disponível'."""
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(
        rural_property, stats,
        precipitation_outlook=[(datetime.date(2026, 10, 1), 45.3), (datetime.date(2026, 11, 1), None)],
    )
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "45.3 mm" in text
    assert "sem previsão" in text
    assert "0.0 mm" not in text


def test_rows_with_percentage_recalculates_amounts_from_total_area():
    rows = _rows_with_percentage([
        ("A", Value(value=10.0, unity="ha")),
        ("B", Value(value=30.0, unity="ha")),
    ], total_area=200.0)

    assert rows[0] == ["A", "50,00 ha", "25%"]
    assert rows[1] == ["B", "150,00 ha", "75%"]


def test_boletim_diagnostic_agent_requires_numerals_not_words():
    from domain.agents.boletim_diagnostic_agent import _INSTRUCTIONS

    assert "algarismos" in _INSTRUCTIONS
    assert "por extenso" in _INSTRUCTIONS


def test_build_boletim_story_explains_pasture_age_is_time_since_conversion():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "tempo desde a conversão" in text
    assert "idade do capim" in text
    assert "Tempo como Pastagem (anos)" in text


def test_build_boletim_story_recalculates_age_amounts_from_pasture_area():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats, pasture_area_ha=210.0)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    # Percentuais inalterados (120/245, 80/245, 45/245), áreas recalculadas
    # sobre a área total de pastagem informada (210 ha).
    assert "49%" in text
    assert "33%" in text
    assert "18%" in text
    assert "102,86 ha" in text
    assert "68,57 ha" in text
    assert "38,57 ha" in text


def test_build_boletim_story_labels_monthly_biomass_with_reference_month():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    stats.list_pasture_stats[-1].biomass_stats = BiomassStats(
        observation_year=2025,
        observation_month=9,
        period="mensal",
        amount=Value(value=435.0, unity="toneladas"),
    )

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Biomassa Mensal (t)" in text
    assert "09/2025" in text


def test_build_boletim_story_labels_annual_biomass_with_reference_year():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    year = datetime.date.today().year
    stats.list_pasture_stats[-1].biomass_stats = BiomassStats(
        observation_year=year,
        period="anual",
        amount=Value(value=435.0, unity="toneladas"),
    )

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Biomassa Anual (t)" in text
    assert str(year) in text


def test_rows_with_percentage_sums_to_total():
    rows = _rows_with_percentage([
        ("A", Value(value=10.0, unity="ha")),
        ("B", Value(value=30.0, unity="ha")),
    ])

    assert rows[0] == ["A", "10,00 ha", "25%"]
    assert rows[1] == ["B", "30,00 ha", "75%"]


def test_rows_with_percentage_handles_zero_total():
    rows = _rows_with_percentage([("A", Value(value=0.0, unity="ha"))])

    assert rows[0] == ["A", "0,00 ha", "0%"]


def test_format_season_onset_formats_iso_date_as_fortnight():
    assert _format_season_onset("2026-10-15") == "1ª quinzena de outubro/2026"
    assert _format_season_onset("2026-10-20") == "2ª quinzena de outubro/2026"


def test_format_season_onset_translates_known_messages():
    assert _format_season_onset("The rainy season has already begun for this location.") == \
        "A estação chuvosa já começou nesta localização."
    assert _format_season_onset("The dry season is currently underway.") == \
        "A estação seca já está em curso."


def test_format_season_onset_passes_through_none():
    assert _format_season_onset(None) is None


def test_build_boletim_story_renders_annual_biomass_area_and_density():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    stats.list_pasture_stats[-1].biomass_stats = BiomassStats(
        observation_year=2025,
        period="anual",
        amount=Value(value=435.0, unity="toneladas"),
        pasture_area_ha=210.0,
        density_t_ha=2.07,
    )

    story = _build_full_story(rural_property, stats, biomass_map_year=2025)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Biomassa Anual (t)" in text
    assert "2025" in text
    assert "435,00" in text
    assert "Área de pastagem (ha)" in text
    assert "210,00" in text
    assert "Produtividade (t/ha/ano)" in text
    assert "2,07" in text
    assert "Mapa de biomassa anual (2025)" in text


def test_build_boletim_story_renders_monthly_biomass_maps_and_table():
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))
    monthly = [
        {
            "year": 2025, "month": 10,
            "image_bytes": _sample_image_bytes((10, 80, 10)),
            "amount_t": 100.0, "pasture_area_ha": 210.0, "density_t_ha": 0.48,
        },
        {
            "year": 2025, "month": 11,
            "image_bytes": _sample_image_bytes((20, 90, 20)),
            "amount_t": 200.0, "pasture_area_ha": 210.0, "density_t_ha": 0.95,
        },
    ]

    story = _build_full_story(rural_property, stats, biomass_monthly=monthly)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "Biomassa Mensal" in text
    assert "Biomassa Mensal (t)" in text
    assert "10/2025" in text and "11/2025" in text
    assert "100,00" in text and "200,00" in text
    assert "0,48" in text and "0,95" in text
    assert "Mapa de biomassa mensal (11/2025)" in text
    assert "Meses anteriores" in text


def test_boletim_biomass_note_lives_inside_biomass_section():
    """A ressalva de periodicidade fica na seção de biomassa — não abre o
    boletim como um aviso genérico — e sem jargão de fonte (GPW/T2G/LULC)."""
    rural_property = _build_sample_property()
    stats = build_placeholder_property_stats(rural_property.get_metadata("car_code"))

    story = _build_full_story(rural_property, stats)
    pdf_bytes = render_document(story)

    reader = PdfReader(BytesIO(pdf_bytes))
    text = "".join(page.extract_text() for page in reader.pages)

    assert "total anual" in text
    assert "Global Pasture Watch" not in text
    assert "matéria seca" in text
    # A nota aparece depois do título da seção de biomassa, não antes dele.
    assert text.index("total anual") > text.index("Análise de Biomassa")


def test_boletim_diagnostic_agent_uses_only_annual_biomass():
    from domain.agents.boletim_diagnostic_agent import _INSTRUCTIONS

    assert "SOMENTE a biomassa ANUAL" in _INSTRUCTIONS
    assert "Nunca relacione a biomassa com a idade da pastagem" in _INSTRUCTIONS


def test_boletim_diagnostic_agent_forbids_jargon_and_lulc():
    from domain.agents.boletim_diagnostic_agent import _INSTRUCTIONS

    assert "matéria seca" in _INSTRUCTIONS
    assert '"capim"' in _INSTRUCTIONS
    assert '"safra"' in _INSTRUCTIONS
    assert "produtividade primária bruta" in _INSTRUCTIONS
    assert "Não mencione LULC" in _INSTRUCTIONS
    assert "variação mensal" in _INSTRUCTIONS.lower()


def test_diagnostic_summary_excludes_monthly_biomass(monkeypatch):
    from domain.agents import boletim_diagnostic_agent as agent_module
    from domain.services.boletim_scripts import _build_diagnostic_summary, generate_boletim_diagnostic

    captured = {}

    class FakeAgent:
        def run(self, agent_input):
            captured["text"] = agent_input.text
            return SimpleNamespace(content="diagnóstico")

    monkeypatch.setattr(agent_module, "boletim_diagnostic_agent", FakeAgent())

    stats = PastureStats(
        biomass_stats=BiomassStats(
            observation_year=2025,
            observation_month=9,
            period="mensal",
            amount=Value(value=10.0, unity="toneladas"),
        )
    )
    summary = _build_diagnostic_summary(_build_sample_property(), stats)

    result = generate_boletim_diagnostic(summary)

    assert result == "diagnóstico"
    assert "mensal" not in captured["text"].lower()
    assert "10,00 t de matéria seca" not in captured["text"]


def test_build_diagnostic_summary_uses_areas_dry_matter_and_history():
    from domain.services.boletim_scripts import _build_diagnostic_summary

    rural_property = _build_sample_property()
    pasture_stats = PastureStats(
        biomass_stats=BiomassStats(
            observation_year=2025,
            period="anual",
            amount=Value(value=17563.57421875, unity="toneladas"),
            pasture_area_ha=1006.27,
            density_t_ha=17.45,
        )
    )

    summary = _build_diagnostic_summary(
        rural_property,
        pasture_stats,
        pasture_area_ha=1006.27,
        biomass_monthly=[
            {"year": 2025, "month": 8, "amount_t": 120.0, "pasture_area_ha": 1006.27, "density_t_ha": 0.12},
            {"year": 2025, "month": 3, "amount_t": 18600.0, "pasture_area_ha": 1006.27, "density_t_ha": 18.5},
        ],
        biomass_history_yearly_avg={2000: 22.0, 2015: 15.4, 2025: 17.5},
    )

    assert "Área total: 23,47 ha" in summary
    assert "Área de pastagem: 1.006,27 ha" in summary
    assert "17.563,57 t de matéria seca" in summary
    assert "menor em 08/2025" in summary
    assert "maior em 03/2025" in summary
    assert "Histórico (2000-2025)" in summary
    assert "maior em 2000" in summary
    assert "menor em 2015" in summary
    assert "LULC" not in summary
    assert "idade da pastagem" not in summary.lower()
    assert "uso e cobertura" not in summary.lower()
    assert "produtividade primária bruta" not in summary.lower()


def test_generate_property_boletim_uses_annual_biomass_and_map(monkeypatch):
    rural_property = _build_sample_property()

    annual_stats = BiomassStats(
        observation_year=2025,
        period="anual",
        amount=Value(value=435.0, unity="toneladas"),
        pasture_area_ha=210.0,
        density_t_ha=2.07,
    )
    calls = {}
    diagnostics = {}

    def fake_get_biomass(*args, **kwargs):
        calls["biomass"] = kwargs
        return annual_stats

    def fake_gpw(coords, year=None, feature_key=None, max_fallbacks=2):
        calls["map_year"] = year
        return PILImage.new("RGB", (4, 4)), 2025

    def fake_diagnostic(summary):
        diagnostics["summary"] = summary
        return None

    monkeypatch.setattr(analysis_tools, "resolve_feature", lambda *a, **k: rural_property)
    monkeypatch.setattr(
        analysis_tools,
        "ee",
        SimpleNamespace(Geometry=SimpleNamespace(MultiPolygon=lambda coords: object())),
    )
    monkeypatch.setattr(analysis_tools, "get_biomass", fake_get_biomass)
    monkeypatch.setattr(analysis_tools, "get_gpw_biomass_image_annual", fake_gpw)
    monthly_entry = {
        "year": 2025,
        "month": 11,
        "image_bytes": b"png",
        "amount_t": 10.0,
        "pasture_area_ha": 210.0,
        "density_t_ha": 0.05,
    }
    monkeypatch.setattr(
        analysis_tools,
        "_fetch_monthly_biomass_series",
        lambda *a, **k: [monthly_entry],
    )
    monkeypatch.setattr(
        analysis_tools,
        "retrieve_gpw_biomass_image",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("boletim usa o mapa anual com fallback")),
    )
    monkeypatch.setattr(analysis_tools, "retrieve_feature_images", lambda coords: [PILImage.new("RGB", (4, 4))])
    monkeypatch.setattr(
        analysis_tools,
        "analyze_pasture_classification",
        lambda **kwargs: SimpleNamespace(image=PILImage.new("RGB", (4, 4)), area_pasto_ha=210.0),
    )
    monkeypatch.setattr(analysis_tools, "analyze_pasture_age", lambda **kwargs: None)
    monkeypatch.setattr(analysis_tools, "get_land_use_land_cover", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "retrieve_feature_soil_texture_image", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "get_soil_texture_stats", lambda **kwargs: None)
    monkeypatch.setattr(analysis_tools, "query_topographic_stats", lambda **kwargs: None)
    monkeypatch.setattr(analysis_tools, "estimate_pasture_biomass_history", lambda **kwargs: None)
    monkeypatch.setattr(analysis_tools, "get_rain_onset", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "get_dry_season_onset", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "estimate_temperature_outlook", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "estimate_monthly_precipitation_outlook", lambda *a, **k: None)
    monkeypatch.setattr(analysis_tools, "generate_boletim_diagnostic", fake_diagnostic)

    story_kwargs = {}

    def fake_build_story(*args, **kwargs):
        story_kwargs.update(kwargs)
        return []

    monkeypatch.setattr(analysis_tools, "build_boletim_story", fake_build_story)
    monkeypatch.setattr(analysis_tools, "render_document", lambda story: b"%PDF-fake")
    monkeypatch.setattr(analysis_tools, "build_boletim_chat_summary", lambda *a, **k: "ok")

    result = analysis_tools.generate_property_boletim(
        run_context=None, feature_id=rural_property.id
    )

    assert result.files and result.files[0].content == b"%PDF-fake"
    assert calls["biomass"]["period"] == "anual"
    assert calls["map_year"] == 2025
    assert story_kwargs["biomass_map_year"] == 2025
    assert story_kwargs["biomass_map_image_bytes"] is not None
    assert story_kwargs["biomass_monthly"] == [monthly_entry]
    assert "435,00 t de matéria seca" in diagnostics["summary"]
    assert "10,00 t de matéria seca" not in diagnostics["summary"]
