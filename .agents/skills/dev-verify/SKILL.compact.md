---
name: dev-verify
description: Checagem determinística rápida no Windows 11 (modo compacto Ollama).
---

1. Arquivos em UTF-8 sem BOM e `newline="\n"`.
2. Zero `except Exception:`/`BaseException` em tools ou `@node`.
3. Feche toda conexão `sqlite3` (`closing(...)`).
4. Rode `pytest --basetemp="$env:TEMP\pytest_chk" -q` e exija `EXIT 0` real.
5. Confirme 0 arquivos `C%3A*.db` na raiz.
