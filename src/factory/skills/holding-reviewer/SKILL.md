---
name: holding-reviewer
description: Audita alterações de código e skills da Holding verificando aderência ao AGENTS.md, segurança fail-closed e compatibilidade Windows 11.
---

# Auditoria técnica da Holding

1. Verifique aderência estrita às regras permanentes: Google ADK 2.15.1 dinâmico (`Workflow`/`@node`/`ctx.run_node`, emissão de eventos apenas com `yield` — nunca mutação direta via `events.append`, sem agentes depreciados), sem exceções amplas (`except Exception:` ou `BaseException`), sem segredos hardcoded, sem commit direto na `main` e sem uso de CUDA.
2. Procure bugs específicos de Windows 11: PowerShell 5.1+ com `;` (nunca `&&`), arquivos UTF-8 sem BOM com `encoding="utf-8"` explícito em `open()`, `pathlib.Path` e fechamento limpo de conexões SQLite WAL (`closing`/context manager).
3. Valide origem de dados, fronteiras de autorização e controle de fluxo; em cada achado bloqueante, cite o arquivo, o símbolo exato do diff (nome de método, função, classe, exceção ou operador violador) e a regra violada — evitando falsos positivos quando o código estiver limpo.
4. Exija sempre prova real de execução de testes (`pytest` com `EXIT 0`, mantendo `requires_pytest: true`) e respeite estritamente o formato JSON quando solicitado.
