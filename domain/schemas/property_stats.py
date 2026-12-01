from typing import List, Literal, Optional
from pydantic import BaseModel, Field


_MONTH_NAMES_PT = {
    1: "Janeiro",
    2: "Fevereiro",
    3: "Março",
    4: "Abril",
    5: "Maio",
    6: "Junho",
    7: "Julho",
    8: "Agosto",
    9: "Setembro",
    10: "Outubro",
    11: "Novembro",
    12: "Dezembro",
}

# Meaning of the MapBiomas pasture-age layer. It is the time an area has been
# pasture (time since conversion), NOT the age of the grass/current pasture.
# The explanation is intentionally returned at runtime (tool results, PDF note
# and diagnostic prompt) instead of being part of a tool description.
PASTURE_AGE_MEANING = (
    "A idade da pastagem representa há quanto tempo a área é pastagem "
    "(tempo desde a conversão para pastagem), e não a idade do capim ou da "
    "pastagem atual."
)

PASTURE_AGE_GUIDANCE = (
    f"{PASTURE_AGE_MEANING} Faixas mais altas indicam uso prolongado como "
    "pastagem (histórico de uso da terra), não necessariamente degradação; "
    "faixas mais baixas indicam conversão recente, não um pasto jovem. A faixa "
    "'≥40 (idade real indeterminada)' significa pelo menos cerca de 40 anos de "
    "pastagem, sem precisão além disso. Ao interpretar, prefira 'a área é "
    "pastagem há X anos' em vez de 'a pastagem tem X anos'."
)


class Value(BaseModel):
    value: float = Field(..., description="Valor numérico absoluto da medida.")
    unity: str = Field(..., description="Unidade de medida padronizada.")

    def __str__(self) -> str:
        return f"{self.value} {self.unity}"


class BiomassStats(BaseModel):
    observation_year: int = Field(..., description="Ano de referência.")
    observation_month: Optional[int] = Field(
        None,
        ge=1,
        le=12,
        description=(
            "Mês de referência da biomassa mensal (fonte T2G). `None` quando o "
            "valor é anual (produto anual, ex.: GPW)."
        ),
    )
    period: Literal["mensal", "anual"] = Field(
        ...,
        description=(
            "Se `amount` é a biomassa acumulada em 1 mês (fonte T2G) ou no ano "
            "inteiro (produto anual). Campo estrutural — não deduzir isso só "
            "pelo texto de `amount.unity`. Cálculos de capacidade de suporte "
            "animal exigem o total ANUAL; nunca use um valor mensal, e nunca "
            "anualize um mês por multiplicação."
        ),
    )
    amount: Value = Field(
        ...,
        description=(
            "TOTAL de biomassa em toneladas para a área de pastagem analisada. "
            "NUNCA é uma densidade (t/ha). Para obter densidade, divida pelo "
            "`pasture_area_ha`."
        ),
    )
    pasture_area_ha: Optional[float] = Field(
        None,
        description=(
            "Área de pastagem efetivamente considerada no cálculo, em hectares. "
            "Use este valor (não a área total da propriedade) para converter o "
            "total em densidade."
        ),
    )
    density_t_ha: Optional[float] = Field(
        None,
        description=(
            "Densidade média de biomassa (t/ha) calculada como `amount / pasture_area_ha`. "
            "Para período mensal a unidade é t/ha/mês; para anual, t/ha/ano."
        ),
    )

    @property
    def reference_period_label(self) -> str:
        """Rótulo legível do período: 'mês de Setembro/2025' ou 'ano de 2025'."""
        if self.period == "mensal":
            if self.observation_month:
                return f"mês de {_MONTH_NAMES_PT[self.observation_month]}/{self.observation_year}"
            return "mês"
        return f"ano de {self.observation_year}"

    @property
    def density_label(self) -> str:
        """Unidade da densidade, que depende do período de acumulação."""
        return "t/ha/ano" if self.period == "anual" else "t/ha/mês"

    def __str__(self) -> str:
        if self.period == "mensal":
            aviso = " (valor total do mês — não use como total anual)"
        else:
            aviso = " (total do ano)"
        lines = [
            f"- Ano de Referência: {self.observation_year}",
            f"- Período de acumulação: {self.period}{aviso}",
            (
                f"- Total de biomassa ({self.reference_period_label}): {self.amount} "
                "(total da área analisada — NÃO é t/ha)"
            ),
        ]
        if self.pasture_area_ha is not None:
            lines.append(
                f"- Área de pastagem considerada: {self.pasture_area_ha:.2f} ha"
            )
        if self.density_t_ha is not None:
            lines.append(
                f"- Densidade média: {self.density_t_ha:.2f} {self.density_label}"
            )
        return "\n".join(lines)


class AgeData(BaseModel):
    age: str = Field(..., description="A classificação do tempo de existência da pastagem.")
    amount: Value = Field(..., description="Área territorial coberta por este intervalo de idade específico.")

    def __str__(self) -> str:
        return (
            f"  * Faixa de tempo como pastagem '{self.age}' "
            f"(anos desde a conversão): {self.amount} de área coberta."
        )


class AgeStats(BaseModel):
    observation_year: int = Field(..., description="Ano de referência.")
    data: List[AgeData] = Field(..., description="Grupos de idades de pastagens.")

    def __str__(self) -> str:
        linhas_dados = "\n".join(str(item) for item in self.data)
        return (
            f"- Ano de Referência: {self.observation_year}\n"
            f"- Distribuição da área territorial por tempo de existência da pastagem:\n{linhas_dados}\n"
            f"- Nota de interpretação: {PASTURE_AGE_GUIDANCE}"
        )


class LULCData(BaseModel):
    lulc_class: str = Field(..., description="Categoria de Uso e Cobertura da Terra (Land Use and Land Cover).")
    amount: Value = Field(..., description="Área territorial ocupada pela classe de cobertura/uso.")

    def __str__(self) -> str:
        return f"  * Classe de uso/cobertura '{self.lulc_class}': {self.amount} ocupados."


class LULCStats(BaseModel):
    observation_year: int = Field(..., description="Ano de referência.")
    data: List[LULCData] = Field(..., description="Classes de uso e cobertura presentes na propriedade.")

    def __str__(self) -> str:
        linhas_dados = "\n".join(str(item) for item in self.data)
        return (
            f"- Ano de Referência: {self.observation_year}\n"
            f"- Mapeamento detalhado de Uso e Cobertura da Terra (LULC):\n{linhas_dados}"
        )


class SoilData(BaseModel):
    soil_class: str = Field(..., description="Classe textural do solo (0-30cm).")
    amount: Value = Field(..., description="Área territorial ocupada pela classe textural.")

    def __str__(self) -> str:
        return f"  * Classe textural '{self.soil_class}': {self.amount} ocupados."


class SoilStats(BaseModel):
    observation_year: int = Field(..., description="Ano de referência do mapeamento.")
    data: List[SoilData] = Field(..., description="Classes de textura de solo presentes na propriedade.")

    def __str__(self) -> str:
        linhas_dados = "\n".join(str(item) for item in self.data)
        return (
            f"- Ano de Referência: {self.observation_year}\n"
            f"- Mapeamento de textura do solo (0-30cm):\n{linhas_dados}"
        )


class PastureStats(BaseModel):
    biomass_stats: Optional[BiomassStats] = Field(None, description="Dados de produtividade primária (biomassa).")
    age_stats: Optional[AgeStats] = Field(None, description="Distribuição histórica da pastagem.")
    lulc_stats: Optional[LULCStats] = Field(None, description="Mapeamento de uso do solo.")

    def __str__(self) -> str:
        sections = ["# RELATÓRIO AGROAMBIENTAL: ESTATÍSTICAS E ANÁLISE DE PASTAGENS"]
        sections.append("Este relatório descreve o estado atual, histórico e uso do solo das áreas monitoradas.\n")
        
        if self.biomass_stats:
            sections.append("## 1. Produtividade Primária e Estoque de Carbono (Biomassa)")
            sections.append(str(self.biomass_stats))
            sections.append("---")
            
        if self.age_stats:
            sections.append("## 2. Histórico, Dinâmica Temporal e Idade da Pastagem")
            sections.append(str(self.age_stats))
            sections.append("---")
            
        if self.lulc_stats:
            sections.append("## 3. Cobertura do Solo e Integração de Paisagem (LULC)")
            sections.append(str(self.lulc_stats))
            sections.append("---")
            
        if sections[-1] == "---":
            sections.pop()
            
        return "\n".join(sections)


class TopographicStats(BaseModel):
    elevation: Value = Field(
        ...,
        description="Altitude média do terreno em metros."
    )
    slope: Value = Field(
        ...,
        description="Declividade média do terreno em graus."
    )


class PropertyStats(BaseModel):
    car_code: str = Field(
        ...,
        description="Identificador único da propriedade rural.",
    )
    list_pasture_stats: Optional[List[PastureStats]] = Field(
        description="Indicadores biofísicos e geográficos da área de pastagem.",
        default_factory=list
    )
    list_soil_texture_stats: Optional[List[SoilStats]] = Field(
        description="Mapeamento de textura de solo.",
        default_factory=list
    )