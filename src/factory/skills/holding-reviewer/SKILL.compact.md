---
name: holding-reviewer
description: Revisão somente leitura objetiva (modo compacto Ollama).
---

1. Modo estritamente somente leitura: nunca altere arquivos.
2. Cheque: UTF-8 sem BOM (`newline="\n"`), zero `except Exception:` em `@node`/tools, `closing()` em `sqlite3`, `is_relative_to` em caminhos, sem bloqueio no event loop, sem código/imports mortos e `pytest EXIT 0`.
3. Em fallback Ollama (`7B`/`4B`), liste apenas riscos objetivos ou aprove/pause via `RequestInput`.
