---
name: dev-trace
description: Diagnóstico mínimo de falhas no Windows 11 (modo compacto Ollama).
---

1. Reproduza com `pytest <arq> -k <teste> --basetemp="$env:TEMP\pytest_trace" --tb=short`.
2. Cheque `WinError 5` (falta `--basetemp`), `WinError 32` (`sqlite3` aberto), `\r\n` vs `\n` e URI relativa.
3. No fallback `4B`, resuma a causa raiz e pause para decisão humana.
