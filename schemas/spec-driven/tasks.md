# Plano de Execução (`tasks.md`)

> Convenção: `[ID] [P?] [Story] Descrição objetiva — caminho/exato/do/arquivo.ext`
> - `[P]` indica tarefa paralelizável (sem dependência de escrita no mesmo arquivo).
> - `[Story]` vincula a tarefa à história/requisito em `spec.md` (ex.: `[US1]`, `[CORE]`, `[TEST]`).

## Fase 1 — Contrato e Persistência
- [ ] `T001` `[CORE]` Definir schema SQLite WAL e helpers idempotentes — `src/factory/db.py`
- [ ] `T002` `[P]` `[US1]` Implementar lógica de domínio sem `except Exception:` amplo — `src/factory/<modulo>.py`

## Fase 2 — Integração e Fronteira
- [ ] `T003` `[US1]` Conectar gancho assíncrono / rota HTTP respeitando fronteira de exceções — `src/factory/<fronteira>.py`
- [ ] `T004` `[P]` `[US2]` Atualizar interface ou configuração declarativa — `config/<arquivo>.yaml`

## Fase 3 — Testes e Prova de Entrega
- [ ] `T005` `[P]` `[TEST]` Criar testes unitários isolados com `tmp_path` — `tests/test_<modulo>.py`
- [ ] `T006` `[TEST]` Executar `pytest --basetemp="$env:TEMP\pytest_run" -q` e confirmar `EXIT 0` — `tests/`
