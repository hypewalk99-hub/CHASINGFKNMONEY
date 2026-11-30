# Roadmap da CHASINGFKNMONEY

## Degrau 1 — Núcleo offline

O workflow dinâmico do Google ADK 2.15.1 roda localmente com zero chamadas a LLM e zero chaves de API. O SQLite em modo WAL guarda a sessão do ADK e identifica a execução que aguarda aprovação. `RequestInput` pausa o workflow e um novo processo retoma a mesma execução após a aprovação humana. A chave única de cada notificação mantém uma só linha no JSONL durante o replay.

Em um ambiente virtual com Python 3.13 ou superior, instale o pacote e as dependências de teste com `python -m pip install --no-cache-dir -e ".[test]"`. Após a instalação, execute os dois comandos abaixo em processos separados.

```powershell
python -m factory.runner start --db factory.db --user-id local --session-id primeira-tarefa
python -m factory.runner resume --db factory.db --user-id local --session-id primeira-tarefa --approve
```

O primeiro comando emite `paused` e grava a notificação em `notifications.jsonl`, ao lado do banco. O segundo emite `completed` com os mesmos identificadores. Cada par de usuário e sessão identifica uma execução. Rode `pytest -v` para validar a retomada e a deduplicação.

## Degrau 2 — Supervisor e PRs automáticos

Conectar os modelos via LiteLLM na porta `:4000`. Manter um supervisor 24/7 que recupere tarefas pendentes e use o histórico de execução para coordenar o trabalho e abrir PRs automaticamente.

## Degrau 3 — Aprendizado e avaliação

Adicionar o agente Estudioso para pesquisar e registrar o que a fábrica aprende. Usar o loop Executor/Analyst/Mutator para executar, analisar e propor melhorias. Avaliar cada mudança em um conjunto holdout reservado para medir a generalização.

## Degrau 4 — Projetos reais

Aplicar a fábrica a projetos reais isolados em `sandbox/`. Usar o fluxo de aprovação e os resultados dos testes de cada projeto para decidir quais mudanças seguem para revisão.
