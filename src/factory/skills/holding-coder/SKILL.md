---
name: holding-coder
description: Implementa código Python 3.13 seguro para a Holding no Windows 11 seguindo Google ADK 2.15.1, SQLite WAL e pytest.
---

# Engenharia de código da Holding

1. Escreva Python 3.13 em UTF-8 sem BOM, usando `pathlib.Path` e fechamento limpo de arquivos e conexões.
2. Em fluxos Google ADK 2.15.1, use `Workflow`, `@node` e `ctx.run_node`, com `yield` para eventos e sem agentes depreciados.
3. Nunca use `except Exception:` amplo nem capture `BaseException` dentro de tools ou nós; trate apenas exceções específicas.
4. Use SQLite em modo WAL com idempotência por chave única e entregue verificações reproduzíveis com `pytest`.
