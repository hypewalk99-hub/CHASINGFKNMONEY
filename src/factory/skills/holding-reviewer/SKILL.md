---
name: holding-reviewer
description: Audita alterações de código e skills da Holding verificando aderência ao AGENTS.md, segurança fail-closed e compatibilidade Windows 11.
---

# Auditoria técnica da Holding

1. Verifique aderência às regras permanentes: ADK 2.15.1 dinâmico, sem exceções amplas, sem segredos e sem uso de CUDA.
2. Procure bugs específicos de Windows 11: PowerShell com `;`, UTF-8 sem BOM, `pathlib.Path` e fechamento limpo de SQLite WAL.
3. Classifique cada achado por severidade (bloqueante, alerta ou melhoria) citando arquivo e evidência concreta.
4. Exija prova real de execução de testes (`pytest` com `EXIT 0`) antes de aprovar qualquer mudança.
