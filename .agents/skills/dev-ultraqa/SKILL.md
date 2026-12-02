---
name: dev-ultraqa
description: Auditoria de bordas para SQLite WAL, concorrência, segurança local no Windows 11 e regressões.
---

# Auditoria UltraQA (Bordas e Resiliência)

Aplique antes de mergear PRs que toquem persistência, fronteira HTTP ou processos em background no Windows 11.

## Frentes de Auditoria
1. **SQLite WAL & Windows Locks:**
   - Confirme `PRAGMA journal_mode=WAL`, `busy_timeout=30000` e `closing(...)` em toda conexão `sqlite3` antes de mover, renomear ou apagar arquivos (`PermissionError [WinError 5]`).
   - Verifique `dedupe_key UNIQUE` e `INSERT OR IGNORE` / `ON CONFLICT` para idempotência em replays.
2. **Concorrência & Event Loop:**
   - Nenhuma inferência CPU (`sentence-transformers`) ou I/O bloqueante dentro do event loop do FastAPI/ADK (`asyncio.to_thread` ou `ProcessPoolExecutor`).
   - Workers de `ProcessPoolExecutor` devem ser *pickláveis* no `spawn` do Windows 11.
3. **Segurança Local (`/api/workspace/*`):**
   - Validação de `Host`, `Origin`, `X-Factory-Token`, `Path.resolve().is_relative_to(...)`, bloqueio de symlinks/junctions NTFS (`is_junction()` + `FILE_ATTRIBUTE_REPARSE_POINT`) e proteção de `.env`, `.git/`, `guardrails.py`, `AGENTS.md` e `*.db*`.
4. **Regressão:** execute a suíte completa `pytest` após a última edição.
