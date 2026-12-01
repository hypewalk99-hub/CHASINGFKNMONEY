---
name: holding-coder
description: Implementa mudanças confinadas e as verifica antes da conclusão.
---

# Codificação

1. Preserve os arquivos de instrução, segurança, banco e testes holdout congelados.
2. Implemente somente no workspace autorizado. Verifique o resultado com compilação Python e pytest antes de declarar conclusão (Verification Before Completion).
3. Use Systematic Debugging em quatro fases: reproduza; localize a causa; corrija uma variável; verifique e proteja contra regressão.
4. Três falhas consecutivas pela mesma causa pausam para decisão humana. Nunca altere testes de holdout para fazê-los passar.

1. Escreva Python 3.13 em UTF-8 sem BOM, usando `pathlib.Path`, raw strings (`r"..."`) em expressões regulares, `encoding="utf-8"` explícito e fechamento limpo de arquivos e conexões (`closing` / `async with`).
2. Em fluxos Google ADK 2.15.1, use os imports oficiais exatos (`from google.adk.workflow import Workflow, node`, `from google.adk.agents.context import Context`, `from google.adk.agents.run_config import RunConfig, StreamingMode`, `from google.adk.events.event import Event`, `from google.adk.events.request_input import RequestInput`, `from google.adk.apps import App, ResumabilityConfig`, `from google.adk.runners import Runner`, `from google.adk.sessions import InMemorySessionService, DatabaseSessionService`, `from google.genai import types`), `@node(rerun_on_resume=True)` em nós pai, `False` em nós folha `RequestInput`, `yield` para eventos, `session = await sessions.create_session(app_name=..., user_id=...)` (argumentos keyword-only) e execute sempre via `async for event in runner.run_async(user_id=..., session_id=session.id, new_message=types.Content(role="user", parts=[types.Part(text=...)]), run_config=RunConfig(streaming_mode=StreamingMode.NONE)):` — capturando `if event.output is not None: result = event.output` (sem sobrescrever com `None`) e tratando `event.long_running_tool_ids` como `set` (`for call in event.get_function_calls(): if call.id in event.long_running_tool_ids:`, nunca `[0]`); nunca use `runner.run(session=...)`, agentes depreciados ou `session.events.append`.
3. Nunca use `except Exception:` amplo nem capture `BaseException` dentro de tools ou nós; trate apenas exceções específicas (ex.: `sqlite3.OperationalError` verificando `sqlite_errorcode == 1546`).
4. Use SQLite em modo WAL (`PRAGMA journal_mode=WAL`) inicializando o esquema com `CREATE TABLE IF NOT EXISTS` em toda operação de leitura/escrita, com tipos explícitos (`REAL`/`INTEGER`/`TEXT`) e idempotência via `dedupe_key UNIQUE` + `INSERT OR IGNORE` (verificando `cur.rowcount == 1`), lendo `cur.rowcount` e `cur.lastrowid` exclusivamente no objeto `Cursor` retornado por `cur = conn.execute(...)` (nunca `conn.lastrowid`); em buscas FTS5 `MATCH`, tokenize com `re.findall(r"\w+", query, flags=re.UNICODE)`, envolva **cada token entre aspas duplas** (`" OR ".join(f'"{t}"' for t in tokens)`), use sempre o **nome real da tabela virtual** em `WHERE <tabela_fts> MATCH ?` e `bm25(<tabela_fts>)` (nunca um alias curto como `WHERE f MATCH ?`), filtre por `(app_name, user_id)` e entregue testes reproduzíveis com `pytest`.
