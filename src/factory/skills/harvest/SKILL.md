---
name: harvest
description: "Captura lições duráveis em staging e promove para memória definitiva só via RequestInput."
---

# Harvest — Captura e Promoção Controlada

Transforme bugs corrigidos e falhas de teste em regras preventivas sem auto-mutação silenciosa.

## Procedimento
1. **Staging (`durable_lessons`):** extraia `root_cause`, `fix_applied` e `preventive_rule` usando `record_durable_lesson` com `dedupe_key UNIQUE`.
2. **Validação:** garanta ausência de segredos (`scan_text`) e prompt injection (`_has_injection`) antes de persistir.
3. **Promoção explícita:** alterações em skills definitivas ou regras permanentes devem pausar em nó folha `@node(rerun_on_resume=False)` com `RequestInput` aguardando aprovação humana.
