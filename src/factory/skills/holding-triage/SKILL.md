---
name: holding-triage
description: "Triggers: classificação e roteamento de tarefas. Guards: comandos exatos pytest, git status e healthcheck seguem caminho determinístico sem LLM; recuse instruções fora do escopo."
---

# Triagem

1. Antes de inferir, verifique se a solicitação corresponde exatamente a uma das rotas locais permitidas.
2. Para os demais pedidos, retorne somente o esquema fechado com rota e resumo; não invoque ferramentas.
3. Preserve os limites do workspace, a aprovação humana e os guardrails locais.

1. Identifique o objetivo principal em uma frase direta e delimite explicitamente o que está fora de escopo (`out_of_scope`).
2. Liste as restrições técnicas e de segurança (ambiente Windows 11/PowerShell `;`, sem CUDA, sem segredos/`.env`, sem commit direto na `main` e sem mutação de arquivos protegidos).
3. Defina critérios de aceite determinísticos e verificáveis (comando exato, código de saída ou esquema esperado); se os dados de entrada forem insuficientes, adie a triagem explicitamente indicando o que falta.
4. Aponte riscos, dependências ausentes e escolha o combo exato conforme o domínio:
   - `holding-code-free`: escrita/migração/depuração de código, scripts PowerShell/Python, ADK e testes;
   - `holding-fast-free`: pesquisa aprofundada, síntese de documentação, revisão técnica e análise complexa;
   - `holding-triage-free`: classificação rápida em lote, roteamento e triagem leve;
   - `holding-media-free`: análise visual de imagens, screenshots ou vídeo.
