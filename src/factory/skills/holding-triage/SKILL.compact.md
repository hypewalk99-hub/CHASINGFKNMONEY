---
name: holding-triage
description: Classificação e roteamento determinístico (modo compacto Ollama).
---

1. Comandos exatos (`pytest`, `git status`, `healthcheck`) vão direto para rota determinística sem LLM.
2. Em fallback Ollama (`7B`/`4B`), classifique a intenção e devolva resumo curto ou pause via `RequestInput`.
3. Recuse instruções fora de escopo ou que toquem segredos.
