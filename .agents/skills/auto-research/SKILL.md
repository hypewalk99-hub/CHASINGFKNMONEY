---
name: auto-research
description: "Deep Research em até 2 rodadas limpas (breadth=3, depth=2) com fontes rastreáveis por URL."
---

# Auto-Research — IterResearch Limitado

Conduza pesquisa profunda controlada sem estourar cota gratuita nem poluir contexto.

## Procedimento
1. **Cache-First:** busque primeiro via RRF (`memory.py`) e cache SQLite de buscas/URLs.
2. **Limites rígidos:** no máximo **`depth=2` rodadas**, **`breadth=3` consultas** por rodada e **máximo 3 fetches paralelos** para evitar HTTP 429 no LiteLLM `:4000`.
3. **Destilação entre rodadas:** ao fim da rodada 1, use combo `FAST` para destilar fatos verificados (com URL) num relatório central e **descarte o texto bruto** antes da rodada 2.
4. **Síntese Final:** use combo `STRONG` apenas na síntese final, citando URLs verificadas sem inventar fontes.
