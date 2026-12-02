# ARCHITECTURE.md — Arquitetura Definitiva do CHASINGFKNMONEY

Este documento consolida a arquitetura alvo, as decisões técnicas (#01–#11), os 7 requisitos obrigatórios de hardening, o escopo negativo e o plano de entrega em ondas (0–4) da fábrica local **CHASINGFKNMONEY** no Windows 11.

---

## 1. Visão Geral da Pilha

| Camada | Tecnologia / Papel | Porta / Modo |
|---|---|---|
| **Orquestração & Agentes** | 100% Python 3.13 + **Google ADK 2.15.1** Dynamic Workflows (`Workflow`, `@node`, `ctx.run_node`, `RequestInput`) | In-process no serviço da fábrica |
| **Gateway de Modelos** | **LiteLLM Proxy** (`litellm>=1.84`) com `config/litellm_combos.example.yaml` + **Ollama** local fallback | `127.0.0.1:4000` (proxy) / `127.0.0.1:11434` (Ollama) |
| **Painel & API** | **FastAPI** + **Uvicorn** + **React 19** (build estático local em `web/dist/`, não versionado) | `127.0.0.1:8080` |
| **Persistência & Vetores** | **SQLite** em modo **WAL** (`synchronous=NORMAL`, `busy_timeout=30000`) + `FTS5` + `sqlite-vec` | `factory.db` (separado do banco do Phoenix) |
| **Observabilidade** | **OpenTelemetry (OTLP/HTTP)** assíncrono e *fail-open* -> **Arize Phoenix** | Opt-in via `PHOENIX_COLLECTOR_ENDPOINT` |
| **Serviços Windows 11** | **2 serviços WinSW v3** (`litellm-proxy.xml` e `chasingfknmoney-factory.xml`) | Loopback `127.0.0.1` apenas |

---

## 2. Topologia de Serviços (WinSW v3)

A operação contínua no Windows 11 é consolidada em **apenas 2 serviços WinSW** em `deploy/winsw/`:

1. **`deploy/winsw/litellm-proxy.xml`** (`id: LiteLlmProxy`)
   - Executa o LiteLLM Proxy em `127.0.0.1:4000` usando `config/litellm_combos.example.yaml` (ou caminho definido via variável de ambiente `LITELLM_CONFIG_PATH`).
   - Encaminha chamadas dos aliases `holding-triage-free`, `holding-fast-free`, `holding-code-free` e `holding-media-free` para provedores gratuitos e fallbacks locais no Ollama.
2. **`deploy/winsw/chasingfknmoney-factory.xml`** (`id: ChasingFknMoneyFactory`)
   - Depende de `<depend>LiteLlmProxy</depend>`.
   - Sobe `panel_api.py` via `uvicorn` em `127.0.0.1:8080`, servindo a API REST (`/api/*`), o frontend estático (`web/dist/`) e coordenando em background a supervisão/agendamento da fábrica com `PYTHONUTF8=1`.

---

## 3. Decisões Arquiteturais (#01–#11)

- **#01 — Backend 100% Python:** toda a lógica de agentes, memória, custos, workspace e API reside em `src/factory/` (Python 3.13, UTF-8 sem BOM). Nenhuma dependência de runtimes Go ou SDKs de nuvem GCP para operação local.
- **#02 — ADK 2.15.1 Dynamic Workflows:** proibidos `SequentialAgent`, `ParallelAgent` e `LoopAgent`; usar `Workflow`, `@node` (`rerun_on_resume=True` em nós pai, `rerun_on_resume=False` em nós folha `RequestInput`) e emissão de eventos via `yield`.
- **#03 — Loopback Single-User Local:** o painel `:8080` e o proxy `:4000` escutam exclusivamente em `127.0.0.1`. Autenticação simplificada para modo local single-user, sem RBAC multi-tenant nem cadastro em nuvem.
- **#04 — LiteLLM Proxy como Único Ponto de Saída LLM:** todos os agentes consomem aliases padronizados via `LITELLM_BASE_URL` (`http://127.0.0.1:4000/v1`), centralizando cotas, custos e fallbacks.
- **#05 — SQLite WAL como Verdade Única:** sessões ADK, aprovações, memória, custos e telemetria de rotina usam SQLite WAL com `dedupe_key UNIQUE` para idempotência em replays.
- **#06 — Memória Híbrida Local:** `FTS5` + `sqlite-vec` com embeddings CPU (`all-MiniLM-L6-v2` opcional). Sem GPU CUDA (ambiente usa AMD RX 6750 XT).
- **#07 — Isolamento de Alvos em `sandbox/`:** repositórios-alvo só são manipulados em `sandbox/` (ignorado pelo Git), com remoção de `.env` na cópia.
- **#08 — Frontend React 19 Desacoplado em `web/`:** UI construída localmente (`web/dist/` fora do controle de versão) consumindo estritamente o contrato REST em `docs/panel_api_contract.md`.
- **#09 — Consolidação em 2 Serviços WinSW:** eliminação dos serviços separados de estudioso/scheduler em favor do gateway (`litellm-proxy`) e do processo unificado da fábrica (`chasingfknmoney-factory`).
- **#10 — Observabilidade Desacoplada:** traces OTLP enviados ao Phoenix de forma assíncrona e *fail-open*; indisponibilidade do Phoenix nunca bloqueia workflows ou HTTP.
- **#11 — Fronteira Estrita de Exceções:** `except Exception:` / `BaseException` proibidos dentro de `@node` e tools ADK; capturas controladas de IO/rede restritas à fronteira HTTP (`panel_api.py`), `scheduler.py` e exportador OTLP.

---

## 4. Os 7 Hardening Obrigatórios

### 4.1 Segurança Local do Workspace (`/api/workspace/*`)
- **Validação de `Origin` e `Host`:** todas as requisições de escrita (`PUT`, `POST`, `DELETE`) e leitura sensível exigem `Host` em `127.0.0.1:8080` / `localhost:8080` e `Origin`/`Referer` compatível (prevenção contra DNS rebinding e CSRF local).
- **Token Local de Sessão:** header `X-Factory-Token` (gerado no boot ou via `.env`/sessão local) obrigatório nas rotas mutáveis do workspace.
- **Normalização e Confinamento de Caminho:** todo path relativo é resolvido com `Path.resolve()` e verificado via `resolved.is_relative_to(workspace_root)`.
- **Bloqueio de Symlinks e Junctions no Windows:** rejeitar qualquer segmento do caminho (ou o alvo final) que seja symlink (`is_symlink()`) ou junction/reparse point NTFS (`os.path.isjunction()` / `FILE_ATTRIBUTE_REPARSE_POINT`).
- **Caminhos Protegidos (Escrita/Exclusão Proibida):** bloqueio explícito (HTTP `403`) para `.env`, `.env.*`, `.git/`, `src/factory/guardrails.py`, `AGENTS.md` e `*.db*`.

### 4.2 Backup Atômico do SQLite e Separação do Phoenix
- **Backup Atômico:** qualquer backup de `factory.db` deve usar `sqlite3.Connection.backup()` (API online do SQLite), **nunca** cópia direta de arquivo (`shutil.copy`/`cp`) enquanto o modo WAL estiver ativo.
- **Isolamento de Banco do Phoenix:** o Arize Phoenix deve utilizar seu próprio arquivo/diretório de banco de dados (ex.: `phoenix.db` ou `PHOENIX_WORKING_DIR`), completamente separado de `factory.db`, evitando contenção de locks WAL.

### 4.3 Isolamento de Inferência CPU (`sentence-transformers`)
- A carga e inferência de `all-MiniLM-L6-v2` (`sentence-transformers`) são CPU-bound e bloqueantes.
- Devem executar exclusivamente em `ProcessPoolExecutor` ou worker dedicado fora do event loop principal do FastAPI/Uvicorn e do runtime assíncrono do ADK, com timeout e fallback gracioso para busca lexical (`FTS5`) caso os pesos locais não estejam presentes.

### 4.4 Supervisão Explícita de Saúde (LiteLLM, Ollama, Phoenix) e OTLP Assíncrono
- `GET /api/overview` deve reportar explicitamente o estado de saúde (`ok`, `degraded`, `offline`) e latência de:
  1. **LiteLLM Proxy** (`127.0.0.1:4000`)
  2. **Ollama** (`127.0.0.1:11434`)
  3. **Phoenix** (endpoint configurado em `PHOENIX_COLLECTOR_ENDPOINT`, ou `disabled` se não configurado)
- O exportador OTLP opera estritamente em fila assíncrona / background thread com *drop/fail-open* em caso de erro de rede ou timeout, sem jamais lançar exceção para tools ou nós `@node`.

### 4.5 Circuit Breaker Granular e Contrato de Degradação no Ollama
- **Circuit Breaker por Combo/Alias:** falhas HTTP `429` (rate limit) ou `503` em um provedor/alias (ex.: `holding-code-free`) colocam apenas aquele deployment/alias em *cooldown* no LiteLLM Router, preservando provedores saudáveis nos demais aliases.
- **Contrato de Degradação (`gemma3:4b`):** quando todos os provedores externos estiverem indisponíveis e o fallback recair em `ollama_chat/gemma3:4b` (`holding-ollama-media-fallback`), o modelo local é restrito a **triagem, resumo curto e pausa segura** (emissão de `RequestInput` para aguardar recuperação), não sendo usado para geração pesada de código multi-arquivo.

### 4.6 Persistência SQLite de Sessão para `RequestInput`
- Todo nó folha `RequestInput` (`@node(rerun_on_resume=False)`) persiste seu estado de pausa, `session_id`, `invocation_id` e payload de aprovação no SQLite WAL (`factory.db`).
- Reinícios do serviço `ChasingFknMoneyFactory` (`:8080`) não perdem aprovações pendentes: ao religar, a sessão é recarregada do banco e retomada de forma idempotente pelo mesmo `dedupe_key`.

### 4.7 Unificação de Skills e Limpeza de Referências Legadas
- As skills da fábrica vivem em duas raízes mapeadas e unificadas pela API (`/api/skills`):
  - `src/factory/skills/` (skills nativas do runtime da fábrica)
  - `.agents/skills/` (skills de agentes e holding)
- Catálogo carregado sob demanda via índice leve (`index.json` / metadados YAML frontmatter), evitando carregar todos os `SKILL.md` em memória no boot.
- Remoção/limpeza progressiva de referências legadas a Go (`cmd/`, binaries Go) e infraestrutura GCP (Cloud Run, GKE, Agent Engine) da documentação operacional da fábrica local.

---

## 5. Fora de Escopo (Escopo Negativo)

- Multi-tenancy, login OAuth externo, gestão de usuários ou RBAC em nuvem.
- Execução em GPU NVIDIA/CUDA (hardware alvo é CPU + AMD RX 6750 XT).
- Versionamento de `web/dist/` em PRs do Codex.
- Edição direta de repositórios fora de `sandbox/` pelas ferramentas autônomas de alteração de código.
- Deploy em Kubernetes, Cloud Run ou servidores públicos expostos na Internet.

---

## 6. Plano em Ondas (0–4)

| Onda | Objetivo | Entregáveis Principais |
|---|---|---|
| **Onda 0 (Fundação)** | Higiene, contrato, segurança e serviços | `LICENSE` (Apache-2.0), `pyproject.toml` (`litellm>=1.84`, `fastapi`, `uvicorn`), `AGENTS.md`, `ARCHITECTURE.md`, 2 XMLs em `deploy/winsw/`, `docs/panel_api_contract.md` |
| **Onda 1 (Painel & API Core)** | Backend FastAPI + Frontend React 19 | `src/factory/panel_api.py` implementando o contrato REST, `web/` (Overview, Agents, Costs, Skills, Memory, Workspace) + testes `pytest` |
| **Onda 2 (Hardening Runtime)** | Resiliência e memória vetorial | `ProcessPoolExecutor` para `all-MiniLM-L6-v2`, backup online `sqlite3.Connection.backup()`, circuit breaker granular e healthchecks Ollama/Phoenix |
| **Onda 3 (Autonomia & Evolução)** | Loop contínuo e aprovação no painel | Integração `RequestInput` <-> UI de aprovação, scheduler/estudioso supervisionados no serviço único da fábrica |
| **Onda 4 (Sandbox & Projetos)** | Integração de alvos reais | Fluxo completo de `clips-studio` e `dark-studio` em `sandbox/` com holdout, testes locais e abertura assistida de PR |
