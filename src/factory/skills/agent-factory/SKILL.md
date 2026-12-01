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
