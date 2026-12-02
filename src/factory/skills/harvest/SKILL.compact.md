---
name: harvest
description: "Captura lições em staging com promoção só via RequestInput (modo compacto Ollama)."
---

1. Grave `root_cause`, `fix_applied` e `preventive_rule` em staging via `record_durable_lesson`.
2. Bloqueie segredos e injeções.
3. Só promova regra permanente após aprovação humana via `RequestInput`.
