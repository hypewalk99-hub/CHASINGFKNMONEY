# Design Técnico: <Título da mudança>

## 1. Decisões Técnicas
- **Decisão 1:** `<escolha e justificativa objetiva>`
- **Alternativa descartada:** `<por que não foi adotada>`

## 2. Módulos Afetados
| Módulo / Arquivo | Tipo de Mudança | Responsabilidade |
|---|---|---|
| `src/factory/<arquivo>.py` | `<create \| modify>` | `<resumo>` |
| `tests/test_<arquivo>.py` | `<create \| modify>` | `<cobertura>` |

## 3. Contratos de Dados e SQLite WAL
- **Modo SQLite:** `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=30000`.
- **Idempotência:** coluna `dedupe_key TEXT NOT NULL UNIQUE` com `INSERT OR IGNORE` / `ON CONFLICT DO NOTHING`.
- **Ciclo de vida:** toda conexão `sqlite3` encerrada explicitamente (`contextlib.closing` / `.close()`).
- **Schema / Migração:** `<DDL idempotente `CREATE TABLE IF NOT EXISTS`>`

## 4. Riscos no Windows 11 & Mitigações
- **Locks de arquivo / `PermissionError [WinError 5]`:** fechar conexões antes de mover/excluir; usar `--basetemp` isolado em subprocessos `pytest`.
- **Encoding & Quebra de linha:** gravar exclusivamente em **UTF-8 sem BOM** com `newline="\n"`.
- **Symlinks / Junctions NTFS:** validar `is_symlink()`, `os.path.isjunction()` e `FILE_ATTRIBUTE_REPARSE_POINT`.
- **Hardware:** nunca assumir CUDA (GPU local AMD RX 6750 XT; inferência local em CPU).
