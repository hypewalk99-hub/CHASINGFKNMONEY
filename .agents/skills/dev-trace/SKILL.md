---
name: dev-trace
description: Investigação raiz de falhas usando logs, traces OTLP/Phoenix e reprodução mínima em pytest.
---

# Investigação Raiz (`dev-trace`)

Use ao diagnosticar falhas de testes, erros de runtime ou travamentos no Windows 11.

## Fluxo de Diagnóstico
1. **Reprodução mínima:** isole o caso com `pytest <arquivo> -k <teste> --basetemp="$env:TEMP\pytest_trace" --tb=short -v`.
2. **Logs e Traces:**
   - Consulte logs de serviços WinSW em `deploy/winsw/*.log` (sem expor segredos).
   - Se `PHOENIX_COLLECTOR_ENDPOINT` estiver ativo, inspecione spans OTLP para identificar qual `@node` ou chamada LiteLLM falhou (429, 503, timeout).
3. **Causas comuns no Windows 11:**
   - `WinError 5` em `pytest-current`: falta de `--basetemp` isolado em subprocessos.
   - `WinError 32`: conexão `sqlite3` não fechada antes de remover arquivo em `tmp_path`.
   - `\r\n` vs `\n` em `write_text` sem `newline="\n"`.
   - URI SQLite relativa gerando `.db` na raiz.
4. **Fechamento:** após corrigir a causa raiz, registre uma lição durável via `record_durable_lesson(...)` quando aplicável e valide com `pytest` (`EXIT 0`).
