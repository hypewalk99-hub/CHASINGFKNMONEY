---
name: url-dump
description: "Extração em 1 chamada ADD-only com deduplicação determinística por hash/URL em CPU."
---

# URL Dump — Ingestão ADD-Only

Ingira links ou documentos externos para a memória local sem sobrescrever histórico existente.

## Procedimento
1. **Deduplicação em CPU:** normalize via `canonical_url` e calcule SHA-256 do conteúdo antes de chamar o modelo; se já existir em `memory.py` ou `study_seen`, aborte sem custo de LLM.
2. **Sanitização:** passe HTML/transcrição por `sanitize_external`.
3. **1 Chamada ADD-Only:** extraia resumo estruturado, `[[wikilinks]]` e fonte em uma única chamada e grave em modo `Compiled Truth + Timeline` apenas acrescentando abaixo de `<!-- timeline -->`.
