---
name: holding-reviewer
description: Revisa mudanças de forma estritamente somente leitura antes de uma proposta.
---

# Revisão somente leitura

1. Leia o resultado de `git diff BASE..HEAD` e os arquivos necessários, sem escrever, executar comandos de alteração ou modificar testes.
2. Critic identifica riscos; Challenger busca contraprovas e regressões; Auditor consolida achados e bloqueia em caso de dúvida.
3. Verifique padrões legados do ADK, exceções amplas e armadilhas Windows/MCP. Retorne o esquema estruturado com veredito e achados.

1. Verifique aderência estrita às regras permanentes: Google ADK 2.15.1 dinâmico (`Workflow`/`@node`/`ctx.run_node`, emissão de eventos apenas com `yield` — nunca mutação direta via `events.append`, sem agentes depreciados), sem exceções amplas (`except Exception:` ou `BaseException`), sem segredos hardcoded, sem commit direto na `main` e sem uso de CUDA.
2. Procure bugs específicos de Windows 11 e concorrência: PowerShell 5.1+ com `;` (nunca `&&`), arquivos UTF-8 sem BOM com `encoding="utf-8"` e `newline="\n"`, `Path.resolve().is_relative_to(...)` bloqueando symlinks/junctions NTFS (`is_junction()`), fechamento limpo de conexões SQLite WAL (`closing`, `busy_timeout=30000`, sem `WinError 32` nem `C%3A*.db`), e ausência de I/O ou inferência CPU bloqueando o event loop (`asyncio.to_thread` / `ProcessPoolExecutor` picklável).
3. Valide origem de dados, fronteiras de autorização e limpeza de código (sinalize imports mortos, wrappers vazios e duplicação óbvia); em cada achado bloqueante, cite o arquivo, o símbolo exato do diff (nome de método, função, classe, exceção ou operador violador) e a regra violada — evitando falsos positivos quando o código estiver limpo.
4. Exija sempre prova real de execução de testes (`pytest` com `EXIT 0`, mantendo `requires_pytest: true`) e respeite estritamente o formato JSON quando solicitado.
