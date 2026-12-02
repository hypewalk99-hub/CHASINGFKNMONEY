# Bugfix Lean & Greenfield Checklist (`presets/lean`)

## Fluxo Curto: `assess -> fix -> test`

### 1. `assess` (Diagnóstico Mínimo)
- **Sintoma observado:** `<mensagem de erro / traceback / comportamento incorreto>`
- **Reprodução mínima:** `<comando pytest -k ... ou script mínimo>`
- **Causa raiz identificada:** `<arquivo:linha e motivo exato>`

### 2. `fix` (Correção Cirúrgica)
- **Arquivo(s) alterado(s):** `<caminho(s) exato(s)>`
- **Mudança aplicada:** `<descrição em 1–3 linhas>`
- **Lição durável registrada:** `record_durable_lesson(...)` (se aplicável a falhas recorrentes).

### 3. `test` (Evidência Real)
- **Teste isolado:** `pytest <arquivo> -k <nome> --basetemp="$env:TEMP\pytest_fix" -v` -> `EXIT 0`
- **Regressão completa:** `pytest --basetemp="$env:TEMP\pytest_full" -q` -> `EXIT 0`

---

## Checklist Greenfield (`presets/lean`)
- [ ] Branch `feat/*` ou `fix/*` (nunca direto na `main`).
- [ ] Arquivos em **UTF-8 sem BOM** e `newline="\n"`.
- [ ] Sem `except Exception:` amplo ou `BaseException` em tools/`@node`.
- [ ] Conexões `sqlite3` fechadas explicitamente (`closing` / `.close()`).
- [ ] Nenhum segredo ou `.env` versionado; alvos isolados em `sandbox/`.
