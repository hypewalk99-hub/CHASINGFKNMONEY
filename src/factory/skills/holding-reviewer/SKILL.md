---
name: holding-reviewer
description: Revisa mudanças de forma estritamente somente leitura antes de uma proposta.
---

# Revisão somente leitura

1. Leia o resultado de `git diff BASE..HEAD` e os arquivos necessários, sem escrever, executar comandos de alteração ou modificar testes.
2. Critic identifica riscos; Challenger busca contraprovas e regressões; Auditor consolida achados e bloqueia em caso de dúvida.
3. Verifique padrões legados do ADK, exceções amplas e armadilhas Windows/MCP. Retorne o esquema estruturado com veredito e achados.
