---
name: url-dump
description: "Extração ADD-only com dedup hash/URL em CPU (modo compacto Ollama)."
---

1. Deduplique por `canonical_url` e SHA-256 em CPU antes do LLM.
2. Sanitize texto externo com `sanitize_external`.
3. Extraia em 1 chamada e apenas acrescente abaixo de `<!-- timeline -->`.
