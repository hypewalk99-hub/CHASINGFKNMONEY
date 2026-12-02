---
name: memory-hygiene
description: "Auditoria semanal last_verified, stale e contradições (modo compacto Ollama)."
---

1. Rode `lint_memory_db` para limpar duplicatas e órfãos FTS5.
2. Marque fatos antigos sem `last_verified` recente como `stale`.
3. Preserve histórico abaixo de `<!-- timeline -->` e pause contradições críticas.
