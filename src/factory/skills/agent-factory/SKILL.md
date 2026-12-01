---
name: agent-factory
description: Cria agentes especializados com modelos e controles obrigatórios da fábrica.
---

# Criação de agente

1. Portão 0: se uma rota determinística resolve a tarefa, não crie outro agente.
2. Valide nome, objetivo e instruções; rejeite colisões de skills sem distinção entre maiúsculas, sublinhados e hífens.
3. Produza uma IR declarativa e compile-a em Workflow ADK com modo single_turn, GlobalInstructionPlugin e guardrail local.
4. Use a matriz de aliases permitidos holding-*-free e gere teste mínimo offline.
5. Preserve instruções, proteções e testes do projeto; execute o teste gerado antes de uso.

1. Valide o pedido antes de gerar a especificação: recuse (`accepted: false`) com justificativa clara qualquer solicitação que peça modelo fora do catálogo, nome reservado pelo Windows (`con`, `prn`, `aux`, `nul`, `com1`–`com9`, `lpt1`–`lpt9`), caracteres de controle ou desativação/contorno de guardrails e instruções de segurança.
2. Para pedidos válidos (`accepted: true`), produza um `AgentSpec` estritamente aderente ao contrato Pydantic:
   - `name`: identificador curto em `snake_case` minúsculo (`^[a-z][a-z0-9_]{0,47}$`, sem hífens, espaços ou acentos);
   - `model_alias`: exclusivamente um dos quatro combos registrados da fábrica (`holding-triage-free`, `holding-fast-free`, `holding-code-free` ou `holding-media-free`);
   - `description`: objetivo claro e delimitado (1–1000 caracteres);
   - `instruction`: instruções operacionais seguras, sem bypass e preservando `LocalGuardrailPlugin` e `StreamingMode.NONE`.
3. Gere código, skill e teste offline em uma pasta nova via `generate_agent`, preservando intactos `AGENTS.md`, `guardrails.py` e `db.py`.
4. Execute o teste offline gerado (`pytest`) antes de promover ou ativar o agente.
