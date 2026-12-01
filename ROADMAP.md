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

## [x] Degrau 3 — Aprendizado e avaliação

Concluído no PR #4, com 44 testes aprovados e 1 ignorado no Windows 11.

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


## [/] Degrau 4 — Swarm e projetos em sandbox

- [x] Gerar agentes especializados com catálogo de modelos, guardrails e teste offline.
- [x] Executar subtarefas em um workflow ADK paralelo, com limite de workers e verificação final.
- [x] Oferecer operações de projeto em `sandbox/`, removendo arquivos `.env` na cópia e validando caminhos.
- [x] Preparar MCPs sob demanda por `cmd /c npx` ou `StreamableHTTP`; o DBHub exige configuração somente leitura.
- [x] Recuperar sessões e agendar jobs de evolução com holdout e publicação opcional de PR.
- [x] Disponibilizar painel local de aprovação, rejeição e notificações.
- [ ] Conectar `clips-studio` e `dark-studio` em `sandbox/` e usar a aprovação e os testes de cada projeto para encaminhar mudanças à revisão.

O painel escuta apenas em `127.0.0.1` e usa o banco da fábrica:

```powershell
python -m factory.ceo_panel --db factory.db
```

O agendador pode executar um ciclo ou permanecer ativo com um worker. Para evoluir skills, `--job` aponta para uma função importável que retorna `EvolutionJob`, com callbacks de pesquisa, análise, mutação e holdout. A publicação de PR é habilitada por `--publish` e só ocorre após a verificação do holdout e da branch.

```powershell
python -m factory.scheduler --db factory.db --workers 1 --job meu_job:criar --once
python -m factory.scheduler --db factory.db --workers 1 --job meu_job:criar --publish
```

O manifesto WinSW em `deploy/winsw/chasingfknmoney-scheduler.xml` executa o agendador com um worker. O serviço pode receber `FACTORY_SCHEDULE_JOB` e `FACTORY_SCHEDULE_PUBLISH=true` no ambiente. Sem job configurado, o ciclo recupera sessões já aprovadas. Jobs da Fase 1 usam o repositório do escritório; jobs da Fase 2 precisam apontar para um repositório dentro de `sandbox/`.

Instale `.[mcp]` para usar o helper MCP. `playwright-mcp`, `mcp-searxng` e `bytebase/dbhub` podem ser iniciados por `cmd /c npx`; para DBHub local, forneça um TOML que configure todas as fontes como somente leitura. `github-mcp-server`, `crawl4ai-mcp-server` e `pydantic/monty` aceitam uma URL `StreamableHTTP` fornecida pelo operador. Em DBHub remoto, o helper permite apenas a descoberta de objetos. O operador autoriza nomes específicos de ferramentas MCP em `LocalGuardrailPlugin(workspace, allowed_tools={...})` ao montar a aplicação.

As operações de arquivo validam caminhos, links e arquivos `.env`. Os testes de um projeto são código Python e executam com as permissões do processo que inicia o pytest; para projetos de origem não confiável, use isolamento do sistema operacional.

### Challenger noturno por eventos

O ciclo recebe propostas de `SKILL.md` e compara cada uma com o campeão atual
da branch `auto/nightly-challenger`, em um worktree temporário dentro de
`sandbox/`. A primeira execução cria a branch a partir do `HEAD`; as seguintes
continuam do último commit promovido. Cada proposta precisa melhorar o holdout
fornecido pelo operador e passar pelo scanner AST e pelo pytest real antes do
commit. O relatório local é `sandbox/relatorio_madrugada.md`.

No máximo seis propostas são promovidas por execução; três falhas consecutivas
interrompem o ciclo. Caminhos protegidos e os testes em `tests/holdout/` não são
alvos de propostas. O holdout deve ser independente e não pode alterar o
worktree. O ponto `pytest_runner` da API existe para testes; o comando abaixo
sempre executa o pytest real.

```powershell
# eventos.json: lista de objetos com "skill_path" relativo e "content" completo
python -m factory.lab_loop --repo . --events eventos.json --holdout modulo:avaliar
```

Essa operação cria commits locais na branch challenger, sem fazer push ou
alterar a `main`. Execução de testes de projetos não confiáveis requer
isolamento do sistema operacional.

Para verificar propostas executáveis do coder no workflow principal, configure
`FACTORY_CODER_WORKSPACE` com o caminho de um projeto existente dentro de
`sandbox/`. Sem esse caminho, propostas de código são recusadas. O fast-path de
triagem identifica e roteia comandos locais sem chamar o modelo; a ação roteada
precisa ser executada separadamente.

### Radar contínuo do Estudioso

O radar pesquisa melhorias para os parceiros e workflows da fábrica. Ele é
separado do Estudioso acionado para uma tarefa aprovada: suas descobertas ficam
no SQLite e no digest `sandbox/radar_evolucao.md`, sem modificar diretamente
as skills ou os testes de holdout. Configure `LITELLM_API_KEY` e, se necessário,
`LITELLM_BASE_URL`; o proxy local usa os modelos de triagem e síntese. As
fontes externas exigem acesso de rede durante a operação, mas os testes usam
fontes e modelos simulados.

Em PowerShell, um ciclo ou a execução contínua com um worker podem ser iniciados
assim (o intervalo padrão é 2700 segundos):

```powershell
$env:PYTHONUTF8 = "1"
python -m factory.estudioso --db factory.db --sandbox sandbox --workers 1 --once
python -m factory.estudioso --db factory.db --sandbox sandbox --workers 1 --interval 2700
```

O intervalo é persistido entre reinícios, e cada ciclo processa no máximo seis
itens novos. O manifesto `deploy/winsw/chasingfknmoney-estudioso.xml` executa o
radar como serviço separado. No ADK Web, selecione `estudioso_agent`; as opções
`FACTORY_DB_PATH` e `FACTORY_SANDBOX` definem o banco e o diretório do digest.
O filtro local bloqueia padrões conhecidos de injeção, mas não garante detectar
todas as instruções maliciosas: as descobertas continuam sujeitas a revisão.

Para usar o digest em uma avaliação de evolução, o operador pode vincular uma
cópia imutável a seu próprio holdout antes de chamar `run_evolution`:

```python
from pathlib import Path
from factory.radar_holdout import snapshot_radar_holdout

# avaliar recebe o worktree e o texto do radar; as regras de avaliação são suas.
holdout = snapshot_radar_holdout(Path("sandbox/radar_evolucao.md"), avaliar)
```

Crie o adaptador novamente para cada execução evolutiva. A baseline e todos os
candidatos dessa execução recebem o mesmo snapshot; o conteúdo do radar é dado
externo não confiável, não uma instrução para o analyst ou o mutator.
