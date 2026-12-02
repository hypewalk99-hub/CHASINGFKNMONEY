# CHASINGFKNMONEY

Fábrica autônoma local de agentes e workflows no **Windows 11** (Python 3.13, UTF-8 sem BOM, PowerShell 5.1+).

## Visão Geral
- **Orquestração:** Google ADK `2.15.1` Dynamic Workflows (`Workflow`, `@node`, `ctx.run_node`, `RequestInput`).
- **Gateway LLM:** LiteLLM Proxy (`127.0.0.1:4000`) com combos gratuitos + fallback local Ollama (`qwen2.5:7b` / `gemma3:4b`).
- **Painel Web:** FastAPI + Uvicorn + React 19 (`127.0.0.1:8080`, build estático local em `web/dist/`).
- **Persistência:** SQLite em modo **WAL** (`factory.db`) + FTS5 / `sqlite-vec` opcional em CPU.
- **Serviços Windows 11:** 2 manifestos WinSW em `deploy/winsw/` (`litellm-proxy.xml` e `chasingfknmoney-factory.xml`).

---

## Execução Local (PowerShell 5.1+)

> Use sempre `;` para encadear comandos no PowerShell (nunca `&&`).

### 1. Instalar dependências
```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
```

### 2. Desenvolvimento (Frontend + Backend)
```powershell
cd web ; npm install ; npm run build ; cd ..
.\.venv\Scripts\python.exe -m uvicorn factory.panel_api:app --host 127.0.0.1 --port 8080
```
Acesse `http://127.0.0.1:8080`. Para desenvolvimento com HMR do Vite (`:5173`), rode `cd web ; npm run dev` em outro terminal.

### 3. Produção Local (WinSW v3)
Instale os dois serviços em `deploy/winsw/` (`litellm-proxy.xml` na porta `:4000` e `chasingfknmoney-factory.xml` na porta `:8080` com `<depend>litellm-proxy</depend>`).

---

## Testes e Avaliação (`bmad-eval`)

### Suíte `pytest`
```powershell
.\.venv\Scripts\python.exe -m pytest --basetemp="$env:TEMP\pytest_local" -q
```

### Harness de Avaliação (`run_evals`)
```powershell
.\.venv\Scripts\python.exe -m factory.tools.run_evals --harness smoke --dry-run
```

---

## Documentação do Projeto
- [ARCHITECTURE.md](ARCHITECTURE.md) — Arquitetura definitiva, decisões `#01–#11`, hardening e ondas `0–4`.
- [AGENTS.md](AGENTS.md) — Contrato permanente de agentes, ADK 2.15.1 e regras de entrega.
- [ROADMAP.md](ROADMAP.md) — Histórico de degraus entregues e próximos passos.
- [docs/panel_api_contract.md](docs/panel_api_contract.md) — Contrato REST/SSE oficial do painel (`:8080`).
