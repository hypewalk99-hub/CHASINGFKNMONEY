---
name: holding-coder
description: Contrato mínimo de implementação segura (modo compacto Ollama).
---

1. Opere apenas em caminhos permitidos (`Path.resolve().is_relative_to(...)`); nunca edite `.env`, `.git/` ou `guardrails.py`.
2. Use `Workflow`, `@node` e `yield`; proibido `except Exception:` em `@node`/tools e I/O bloqueante no event loop.
3. Escreva UTF-8 sem BOM com `newline="\n"`, feche `sqlite3` (`closing`) para evitar `WinError 32` e remova imports/código morto.
4. Em fallback Ollama `4B`, não edite múltiplos arquivos: resuma o plano e pause via `RequestInput`.
5. Valide com `pytest` (`EXIT 0`).
