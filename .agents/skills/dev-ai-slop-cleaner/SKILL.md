---
name: dev-ai-slop-cleaner
description: Remove código redundante, abstrações vazias, comentários óbvios e imports mortos antes de abrir PR.
---

# Limpeza de Slop Antes de PR

Use esta skill após implementar uma mudança e antes de rodar a validação final para manter o diff enxuto e revisável.

## Checklist de Remoção
1. **Imports e variáveis mortas:** remova imports não usados, constantes órfãs e variáveis temporárias atribuídas apenas para retorno imediato.
2. **Abstrações vazias:** elimine funções wrapper de uma linha sem ganho de clareza, classes com método único que podem ser funções simples e parâmetros não utilizados.
3. **Comentários redundantes:** remova comentários que apenas repetem o óbvio do código (`# incrementa contador`); preserve docstrings públicas e comentários que explicam *porquê* (invariantes, locks Windows, WAL).
4. **Duplicação:** extraia um único helper parametrizado quando dois blocos repetirem a mesma lógica.
5. **Escopo do diff:** confirme via `git diff` que nenhum arquivo fora da tarefa ou reservado foi modificado acidentalmente.

## Regras
- Nunca remova guardrails, validações de caminho Windows ou `closing(...)` em conexões `sqlite3`.
- Após a limpeza, execute `pytest` no escopo alterado para garantir zero regressões.
