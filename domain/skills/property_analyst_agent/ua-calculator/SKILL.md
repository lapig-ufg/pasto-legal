---
name: ua-calculator
description: Cálculo de Unidade Animal (UA) segundo a metodologia do Lapig.
license: Apache-2.0
metadata:
  version: "2.0.0"
  author: lapig-team
  tags: ["metodologia", "unidade animal"]
---

# Cálculo de UA

Use esta skill quando precisar calcular a lotação ou capacidade de suporte animal, e explicar a metodologia adotada pelo laboratório.

## When to Use

- O usuário solicitar o cálculo da lotação real de uma propriedade.
- O usuário perguntar sobre a capacidade de suporte ideal de uma pastagem.
- O usuário pedir a conversão de um rebanho para Unidades Animais (UA).
- For necessário interpretar estatísticas de biomassa ou forragem retornadas pelo GEE.

## Process

1. **Coletar Dados Anuais**: use a tool `get_biomass_value_annual` para recuperar a biomassa de pastagem (matéria seca) da propriedade.
   - Se o usuário não informar o ano, chame a tool sem `year`: ela usa automaticamente o último ano completo disponível.
   - Se o usuário informar um ano, passe esse `year`. Se não houver dado para ele, a tool tenta até 2 anos anteriores e informa o ano efetivamente usado.
   - **Nunca calcule capacidade de suporte com `get_biomass_value_monthly`.** A capacidade é uma métrica anual.
2. **CRÍTICO — Usar o total, não t/ha**: o campo `amount` é o **total de biomassa em toneladas da área analisada**. Ele **não é t/ha**. Nunca acrescente `/ha` a esse número.
   - Para obter a densidade, use o campo `density_t_ha` (a tool já calcula).
   - Para a capacidade por hectare, divida a capacidade total pela área de pastagem (`pasture_area_ha`) que veio na mesma resposta.
3. **Ano corrente não tem total anual**: a série anual completa só existe para anos passados. Se o usuário pedir UA para o ano corrente, para um mês ou para um período sem dado anual:
   - explique que a capacidade de suporte é anual e que o ano corrente ainda não está completo;
   - **não** multiplique o valor mensal por 12 nem estime o ano a partir de um mês;
   - ofereça o resultado do último ano completo disponível e informe claramente o ano de referência.
   - Se a tool usou um ano de fallback, diga isso explicitamente (ex.: "Não havia total anual para 2024; usei 2022").
4. **Formular a Equação**: Identifique a variável desejada e monte a expressão matemática usando estritamente os pilares da Metodologia Lapig (450 kg para UA e 8,2 para demanda), já com o total anual de biomassa.
5. **Calcular com Ferramenta**: Envie a expressão matemática formulada diretamente para a sua ferramenta de calculadora.
6. **Explicar e Diagnosticar**: Apresente o resultado calculado e detalhe de forma didática os fatores utilizados no cálculo, incluindo o ano de referência e, se houver, o fallback de ano. Forneça um breve diagnóstico se a área suporta ou não o rebanho atual.

## Best Practices

- **Aplique as Fórmulas Corretas do Lapig**:
  - *UA Total do Rebanho* = Peso Total do Rebanho (kg) / 450
  - *Lotação Real (UA/ha)* = UA Total do Rebanho / Área da Pastagem (ha)
  - *Capacidade Ideal (UA Ideal Total)* = Forragem Total Disponível (t MS/ano) / 8.2
  - *Capacidade Ideal por Hectare* = Capacidade Ideal Total / Área da Pastagem (ha)
- **Justifique a Referência de UA**: Sempre deixe claro que o cálculo assume 1 UA como 450 kg de peso vivo (padrão Nelore).
- **Explique o Fator de Proteção (Demanda)**: Ao mencionar o divisor de 8,2 t MS/UA/ano, esclareça que ele representa o dobro do consumo animal (que é 2,5% do peso vivo). Explique que o Lapig adota essa folga pois 50% da biomassa é perdida pelo pisoteio, garantindo o desempenho animal e a preservação do pasto.
- **Transparência**: Mostre os números substituídos na fórmula durante a explicação (ex: "Dividimos as 10.000 toneladas de forragem por 8,2...").
- **Nunca pule a checagem de período**: sempre declare no cálculo qual foi o ano de referência usado e se houve fallback. A biomassa anual é um total em toneladas; a densidade (t/ha/ano) é um campo separado.
