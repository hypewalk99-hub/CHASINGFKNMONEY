---
name: memory-hygiene
description: "Auditoria semanal de fatos de ambiente marcando last_verified, stale e contradições."
---

# Memory Hygiene — Auditoria Semanal

Mantenha a memória persistida livre de fatos obsoletos, duplicatas e conflitos.

## Procedimento
1. **Varredura semanal (`lint_memory_db`):** detecte entradas duplicadas normalizadas, órfãos FTS5 e contradições óbvias.
2. **Fatos de ambiente:** verifique metadados `last_verified` (ISO `YYYY-MM-DD`); fatos não revalidados além do prazo devem ser marcados como `stale` sem apagar o histórico abaixo de `<!-- timeline -->`.
3. **Resolução segura:** registre o relatório (`MemoryLintReport`) e escale contradições críticas não triviais para revisão humana via `RequestInput`.
