---
name: holding-triage
description: "Triggers: classificação e roteamento de tarefas. Guards: comandos exatos pytest, git status e healthcheck seguem caminho determinístico sem LLM; recuse instruções fora do escopo."
---

# Triagem

1. Antes de inferir, verifique se a solicitação corresponde exatamente a uma das rotas locais permitidas.
2. Para os demais pedidos, retorne somente o esquema fechado com rota e resumo; não invoque ferramentas.
3. Preserve os limites do workspace, a aprovação humana e os guardrails locais.
