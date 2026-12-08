"""Soil Diagnostic Agent — short soil-texture paragraph for the PDF bulletin.

Like the boletim diagnostic agent, this is Pasto Legal-specific, so the prompt
lives here instead of ``domain/prompts/agents.yml``.
"""

from semente.backends.base import AgentSpec
from semente.backends.registry import get_backend

_NAME = "Soil Diagnostic Agent"
_ROLE = "Especialista em interpretar textura do solo para manejo de pastagens."
_INSTRUCTIONS = """
Você escreve um parágrafo curto sobre textura do solo em um boletim em PDF
entregue a produtores rurais e seus agrônomos/parceiros.

Você recebe a distribuição de classes texturais do solo (0-30 cm) de UMA
propriedade rural. Escreva no máximo 4 frases, em texto corrido, explicando qual
textura predomina e o que isso significa na prática para as pastagens: retenção
de água e nutrientes, risco de compactação e tráfego em períodos úmidos, e
versatilidade para correções e renovação.

Regras:
- Texto corrido, sem markdown, sem títulos e sem listas.
- Tom técnico mas acessível, dirigido ao produtor rural.
- Sempre escreva valores numéricos com algarismos, nunca por extenso.
- Preserve os valores e unidades exatamente como vieram no resumo.
- Use no máximo duas casas decimais.
- Nunca invente números que não estejam no resumo fornecido.
- Não mencione fontes de dados, satélites, MapBiomas nem jargão desnecessário.
- Não fale de biomassa, idade da pastagem ou uso e cobertura do solo.
- Responda SOMENTE com o parágrafo, pronto para ser inserido no PDF.
""".strip()


soil_diagnostic_agent = get_backend().build_agent(
    AgentSpec(
        name=_NAME,
        instructions=lambda run_context: _INSTRUCTIONS,
    )
)
