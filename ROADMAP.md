# Roadmap da CHASINGFKNMONEY

## [x] Degrau 1 — Núcleo offline

Entregue no PR #2, com 5 de 5 testes aprovados no Windows 11.

O workflow dinâmico do Google ADK 2.15.1 roda localmente com zero chamadas a LLM e zero chaves de API. O SQLite em modo WAL guarda a sessão do ADK e identifica a execução que aguarda aprovação. `RequestInput` pausa o workflow e um novo processo retoma a mesma execução após a aprovação humana. A chave única de cada notificação mantém uma só linha no JSONL durante o replay.

Em um ambiente virtual com Python 3.13 ou superior, instale o pacote e as dependências de teste com `python -m pip install --no-cache-dir -e ".[test]"`. Após a instalação, execute os dois comandos abaixo em processos separados.

```powershell
python -m factory.runner start --db factory.db --user-id local --session-id primeira-tarefa
python -m factory.runner resume --db factory.db --user-id local --session-id primeira-tarefa --approve
```

O primeiro comando emite `paused` e grava a notificação em `notifications.jsonl`, ao lado do banco. O segundo emite `completed` com os mesmos identificadores. Cada par de usuário e sessão identifica uma execução. Rode `pytest -v` para validar a retomada e a deduplicação.

## [x] Degrau 2 — Agentes LiteLLM e supervisão 24/7

Concluído no PR #3, com 9 de 9 testes aprovados no Windows 11.

- [x] Endurecer as conexões SQLite do ADK com WAL, `synchronous=NORMAL` e `busy_timeout=30000`.
- [x] Configurar os quatro apelidos do LiteLLM na porta `:4000`, com combos de exemplo, fallbacks e cooldown em 429 e 503.
- [x] Executar triagem, pesquisa com `SkillToolset` nativo e planejamento de código em modo de background. O workflow dinâmico exige aprovação humana antes de chamar o proxy.
- [x] Recuperar invocações aprovadas no boot e supervisioná-las com um worker no Windows usando WinSW v3.
- [x] Verificar regressões do Degrau 1, chamadas a um proxy simulado em loopback, replay, skill e manifesto com `pytest -v`.
- [ ] Automatizar a abertura de PRs a partir do trabalho aprovado e validado.

As sessões com `--with-agents` reutilizam essa opção na retomada. Configure `LITELLM_API_KEY` no ambiente do cliente e do serviço. O endereço padrão do proxy é `http://127.0.0.1:4000/v1` e pode ser alterado por `LITELLM_BASE_URL`. Os modelos e as variáveis de acesso dos provedores estão em `config/litellm_combos.example.yaml`.

```powershell
python -m factory.runner start --db factory.db --user-id local --session-id pesquisa --with-agents --task "Planejar a próxima integração"
python -m factory.runner resume --db factory.db --user-id local --session-id pesquisa --approve
python -m factory.supervisor --db factory.db --workers 1 --once
```

O supervisor retoma tarefas cuja aprovação já foi gravada e reaproveita as etapas concluídas com checkpoint persistido. Uma chamada interrompida antes desse checkpoint pode ser refeita.

Para supervisão contínua, execute o supervisor sem `--once`. O manifesto em `deploy/winsw/chasingfknmoney-factory.xml` usa a `.venv` da raiz e depende do serviço `LiteLlmProxy`. Use o wrapper WinSW v3 ao lado do XML, com o mesmo nome-base.

## [/] Degrau 3 — Aprendizado e avaliação

- [x] Adicionar o agente Estudioso, acionado com `--with-agents --with-estudioso`, para consultar memória entre sessões.
- [x] Aplicar verificações locais fail-closed às chamadas de modelo e ferramentas em todos os agentes.
  As verificações usam padrões conhecidos e uma lista de ferramentas permitidas. O plugin não fornece isolamento de sistema operacional e não detecta todas as formas de injeção.
- [x] Oferecer telemetria OpenTelemetry para Phoenix com `PHOENIX_COLLECTOR_ENDPOINT`, opt-in.
- [x] Persistir memória entre sessões em SQLite WAL e FTS5, com sqlite-vec e embeddings CPU opcionais.
- [x] Avaliar mudanças de uma skill no loop Executor/Analyst/Mutator em worktree isolado, com holdout e limite de tentativas.
- [ ] Integrar `AtrGuardrailPlugin`, `adk eval`, `EvoSkill` / `self-improving-agent-skills` e `DSPy GEPA`.

Para incluir o Estudioso, inicie com `--with-agents --with-estudioso` e aprove com o comando `resume`. O Estudioso consulta a memória com a ferramenta nativa do ADK. Os pesos de `all-MiniLM-L6-v2` são opcionais e devem existir localmente; o embedder usa CPU.

Para abrir o ADK Web com o banco da fábrica, execute em PowerShell:

```powershell
adk web --no-reload --session_service_uri=sqlite:///factory.db agents
```

`FACTORY_DB_PATH` define o arquivo usado pelo workflow. Se alterá-lo, use o mesmo caminho na URI do serviço de sessão. Para traces locais, instale `.[telemetry]` e defina `PHOENIX_COLLECTOR_ENDPOINT`. A avaliação holdout é uma função independente que recebe o worktree; só uma pontuação maior que a baseline produz uma branch de proposta.

O operador pode chamar `run_evolution(repo_path, skill_path, executor, analyst, mutator, holdout, max_attempts=3)`. O executor recebe o diretório isolado e devolve seus resultados, o analyst devolve `Analysis(summary=..., improve=...)`, o mutator recebe essa análise e o texto original e devolve `Mutation(old=..., new=...)`. O holdout recebe o diretório isolado e devolve uma pontuação numérica. Os callbacks de avaliação e os testes ocultos pertencem ao operador.

```python
from pathlib import Path
from factory.evolution import run_evolution

proposta = run_evolution(
    repo_path=Path.cwd(),
    skill_path=Path("skills/exemplo/SKILL.md"),
    executor=executar,
    analyst=analisar,
    mutator=mutar,
    holdout=avaliar_holdout,
    max_attempts=3,
)
print(proposta.branch)
```


## Degrau 4 — Projetos reais

- [ ] Ativar MCPs sob demanda por `cmd /c npx` ou `StreamableHTTP`.
- [ ] Integrar `github-mcp-server` e `bytebase/dbhub` em modo somente leitura para o banco.
- [ ] Integrar `playwright-mcp`, `mcp-searxng` e `crawl4ai-mcp-server`.
- [ ] Avaliar `pydantic/monty` / `sbx` para execução isolada.
- [ ] Conectar `clips-studio` e `dark-studio` em `sandbox/` e usar a aprovação e os testes de cada projeto para encaminhar mudanças à revisão.
