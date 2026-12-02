---
name: holding-coder
description: Contrato mínimo de implementação segura (modo compacto Ollama).
---

1. Opere apenas em caminhos permitidos; nunca edite `.env`, `.git/` ou `guardrails.py`.
2. Use `Workflow`, `@node` e `yield`; proibido `except Exception:` em `@node`/tools.
3. Em fallback Ollama `4B`, não edite múltiplos arquivos: resuma o plano e pause via `RequestInput`.
4. Valide com `pytest` (`EXIT 0`).
