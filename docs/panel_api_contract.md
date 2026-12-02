# Contrato REST da `panel_api.py` (Onda 1)

Este documento define o contrato REST enxuto e definitivo do servidor FastAPI (`src/factory/panel_api.py`, porta `127.0.0.1:8080`) para destravar o desenvolvimento paralelo do backend e do frontend (`web/`) no Bloco 2.

---

## 1. Convenções Gerais e Segurança

- **Base URL:** `http://127.0.0.1:8080`
- **Formato:** `application/json; charset=utf-8` (UTF-8 sem BOM).
- **Modo Local Single-User:** sem login multi-tenant ou RBAC.
- **Cabeçalhos de Segurança (Workspace & Mutações):**
  - **`Host` permitido:** `127.0.0.1:8080` ou `localhost:8080` (ou porta configurada em testes/ASGI). Requisições com `Host` inválido recebem `403 Forbidden`.
  - **`Origin` / `Referer`:** em métodos mutáveis (`PUT`, `POST`, `DELETE`), quando `Origin` estiver presente, deve corresponder a `http://127.0.0.1:8080` ou `http://localhost:8080` (ou porta local de dev Vite `http://127.0.0.1:5173` / `http://localhost:5173` quando habilitado). Origem divergente retorna `403 Forbidden`.
  - **Token local de sessão (`X-Factory-Token`):** rotas mutáveis de `/api/workspace/*` exigem o header `X-Factory-Token` igual ao token local de sessão emitido por `GET /api/auth/me` (ou configurado via `FACTORY_PANEL_TOKEN`). Ausência ou mismatch retorna `401 Unauthorized`.
- **Formato padrão de erro:**
  ```json
  {
    "detail": "Mensagem descritiva do erro",
    "code": "ERROR_CODE"
  }
  ```

---

## 2. Autenticação Local e Configurações

### `GET /api/auth/needs-setup`
Indica se o painel local exige wizard inicial (no modo single-user local, retorna sempre `false`).
- **200 OK**
  ```json
  {
    "needsSetup": false,
    "mode": "local-single-user"
  }
  ```

### `GET /api/auth/me`
Retorna o perfil local ativo e o token local de sessão para uso nas rotas mutáveis do workspace.
- **200 OK**
  ```json
  {
    "user": {
      "id": "local",
      "name": "Operador Local",
      "role": "owner"
    },
    "sessionToken": "<local-session-token>"
  }
  ```

### `GET /api/settings/workspace`
Retorna a raiz do workspace e as regras de proteção ativas.
- **200 OK**
  ```json
  {
    "workspaceRoot": "C:/Users/Pc/Documents/CHASINGFKNMONEY-GITHUB-DESKTOP/CHASINGFKNMONEY",
    "sandboxDir": "sandbox",
    "protectedPaths": [
      ".env",
      ".env.*",
      ".git/",
      "src/factory/guardrails.py",
      "AGENTS.md",
      "*.db*"
    ],
    "blockSymlinksAndJunctions": true
  }
  ```

---

## 3. Overview e Saúde da Fábrica

### `GET /api/overview`
Resumo operacional da fábrica, sessões recentes, aprovações pendentes e saúde explícita dos serviços dependentes (**LiteLLM**, **Ollama** e **Phoenix**).
- **200 OK**
  ```json
  {
    "status": "ok",
    "uptimeSeconds": 1240,
    "services": {
      "litellm": {
        "status": "ok",
        "url": "http://127.0.0.1:4000",
        "latencyMs": 12
      },
      "ollama": {
        "status": "ok",
        "url": "http://127.0.0.1:11434",
        "latencyMs": 8,
        "models": ["qwen2.5:7b", "gemma3:4b"]
      },
      "phoenix": {
        "status": "disabled",
        "url": null,
        "latencyMs": null
      }
    },
    "metrics": {
      "activeAgents": 1,
      "pendingApprovals": 2,
      "totalSkills": 14,
      "memoryEntries": 48,
      "todayCostUsd": 0.0
    },
    "recentSessions": [
      {
        "sessionId": "pesquisa-01",
        "userId": "local",
        "status": "paused",
        "updatedAt": "2026-12-01T22:40:00Z"
      }
    ]
  }
  ```
- **Valores possíveis para `services.<nome>.status`:** `"ok" | "degraded" | "offline" | "disabled"`.
- **Valores possíveis para `status` global:** `"ok" | "degraded"`.

---

## 4. Agentes

### `GET /api/agents/active`
Lista execuções/sessões de agentes atualmente ativas ou pausadas aguardando `RequestInput`.
- **200 OK**
  ```json
  {
    "active": [
      {
        "sessionId": "pesquisa-01",
        "agentName": "research",
        "status": "paused",
        "waitingForInput": true,
        "startedAt": "2026-12-01T22:35:00Z",
        "updatedAt": "2026-12-01T22:40:00Z"
      }
    ]
  }
  ```

### `GET /api/agents`
Lista o catálogo de agentes registrados na fábrica.
- **200 OK**
  ```json
  {
    "agents": [
      {
        "name": "triage",
        "role": "Triagem e roteamento inicial",
        "modelAlias": "holding-triage-free",
        "status": "idle",
        "skillsCount": 2
      }
    ]
  }
  ```

### `GET /api/agents/{name}`
Retorna detalhes de um agente específico, suas skills associadas e últimas execuções.
- **200 OK**
  ```json
  {
    "name": "triage",
    "role": "Triagem e roteamento inicial",
    "modelAlias": "holding-triage-free",
    "fallbackAliases": ["holding-fast-free", "holding-ollama-fallback"],
    "status": "idle",
    "skills": ["holding-triage"],
    "recentRuns": []
  }
  ```
- **404 Not Found:** `{ "detail": "Agent not found", "code": "AGENT_NOT_FOUND" }`

---

## 5. Custos e Cotas

### `GET /api/costs`
Resumo acumulado de tokens, chamadas e custo estimado por provedor/alias LiteLLM.
- **Query opcional:** `days` (inteiro, padrão `30`).
- **200 OK**
  ```json
  {
    "periodDays": 30,
    "totalCostUsd": 0.0,
    "totalTokens": 124500,
    "totalRequests": 42,
    "byAlias": [
      {
        "alias": "holding-triage-free",
        "requests": 20,
        "inputTokens": 30000,
        "outputTokens": 12000,
        "costUsd": 0.0,
        "cooldownActive": false
      }
    ]
  }
  ```

### `GET /api/costs/daily`
Série temporal diária de consumo e custo.
- **Query opcional:** `days` (inteiro, padrão `14`).
- **200 OK**
  ```json
  {
    "days": [
      {
        "date": "2026-12-01",
        "requests": 14,
        "inputTokens": 18000,
        "outputTokens": 7500,
        "costUsd": 0.0
      }
    ]
  }
  ```

### `GET /api/routines/image-costs`
Custos/cotas específicos das rotinas de geração ou análise de mídia/imagem (`holding-media-free` e fallback `gemma3:4b`).
- **200 OK**
  ```json
  {
    "totalCostUsd": 0.0,
    "totalCalls": 3,
    "items": [
      {
        "routineId": "media-01",
        "alias": "holding-media-free",
        "calls": 3,
        "costUsd": 0.0,
        "lastRunAt": "2026-12-01T21:10:00Z"
      }
    ]
  }
  ```

---

## 6. Skills (Unificação `src/factory/skills/` e `.agents/skills/`)

### `GET /api/skills`
Lista todas as skills disponíveis unificando `src/factory/skills/` (origem `"factory"`) e `.agents/skills/` (origem `"agents"`), carregadas sob demanda via índice leve.
- **Query opcional:** `source` (`"factory" | "agents"`).
- **200 OK**
  ```json
  {
    "skills": [
      {
        "name": "holding-coder",
        "source": "agents",
        "path": ".agents/skills/holding-coder/SKILL.md",
        "description": "Implementação controlada e testes",
        "hasReferences": false
      }
    ]
  }
  ```

### `GET /api/skills/{name}`
Retorna o conteúdo completo (`SKILL.md`) e metadados da skill solicitada.
- **200 OK**
  ```json
  {
    "name": "holding-coder",
    "source": "agents",
    "path": ".agents/skills/holding-coder/SKILL.md",
    "description": "Implementação controlada e testes",
    "content": "# holding-coder\n...",
    "files": ["SKILL.md"]
  }
  ```
- **404 Not Found:** `{ "detail": "Skill not found", "code": "SKILL_NOT_FOUND" }`

---

## 7. Memória

### `GET /api/memory`
Lista ou pesquisa entradas de memória persistidas (SQLite WAL + FTS5 / `sqlite-vec`).
- **Query opcional:** `q` (texto de busca), `limit` (padrão `50`, máximo `200`).
- **200 OK**
  ```json
  {
    "entries": [
      {
        "id": "mem-001",
        "filepath": "notes/adk-resume.md",
        "agentName": "estudioso",
        "summary": "Padrão RequestInput com rerun_on_resume=False",
        "updatedAt": "2026-12-01T20:00:00Z"
      }
    ],
    "total": 1
  }
  ```

### `GET /api/memory/{filepath:path}`
Lê o conteúdo completo de um artefato/entrada de memória pelo seu caminho lógico.
- **200 OK**
  ```json
  {
    "filepath": "notes/adk-resume.md",
    "agentName": "estudioso",
    "content": "# ADK Resume\n...",
    "updatedAt": "2026-12-01T20:00:00Z"
  }
  ```
- **400 Bad Request:** `{ "detail": "Invalid memory path", "code": "INVALID_PATH" }`
- **404 Not Found:** `{ "detail": "Memory entry not found", "code": "MEMORY_NOT_FOUND" }`

### `GET /api/memory/agents/{name}`
Lista todas as memórias associadas a um agente específico.
- **200 OK**
  ```json
  {
    "agentName": "estudioso",
    "entries": [
      {
        "id": "mem-001",
        "filepath": "notes/adk-resume.md",
        "summary": "Padrão RequestInput com rerun_on_resume=False",
        "updatedAt": "2026-12-01T20:00:00Z"
      }
    ]
  }
  ```

---

## 8. Workspace (`/api/workspace/*`) e Travas de Segurança Windows

### Regras Obrigatórias de Validação de Caminho
Todas as rotas abaixo validam o parâmetro `path` (relativo à raiz do workspace) antes de qualquer acesso ao disco:
1. **Sem caracteres nulos, prefixos de drive (`C:\`), UNC (`\\server\share`) ou `..` escapando da raiz.**
2. **Confinamento estrito:** `resolved = (workspace_root / rel_path).resolve()` deve satisfazer `resolved.is_relative_to(workspace_root.resolve())`. Violações retornam `403 Forbidden` (`PATH_TRAVERSAL`).
3. **Bloqueio de Symlinks e Junctions NTFS (Windows 11):** cada componente do caminho até `resolved` é inspecionado com `is_symlink()` e `os.path.isjunction()` (e atributo `FILE_ATTRIBUTE_REPARSE_POINT`). Qualquer symlink/junction retorna `403 Forbidden` (`REPARSE_POINT_BLOCKED`).
4. **Caminhos Protegidos:** leitura sensível de `.env` / `.git/` e **qualquer** operação de escrita/exclusão/renomeação em `.env`, `.env.*`, `.git/**`, `src/factory/guardrails.py`, `AGENTS.md` e `*.db*` retornam `403 Forbidden` (`PROTECTED_PATH`).
5. **Validação de `Origin`/`Host` e `X-Factory-Token`:** obrigatória em todas as operações mutáveis (`PUT`, `POST`, `DELETE`).

### `GET /api/workspace/tree`
Retorna a árvore de diretórios e arquivos do workspace (ignorando `.git/`, `.venv/`, `__pycache__/`, `.pytest_cache/` e `node_modules/`).
- **Query opcional:** `path` (subdiretório relativo, padrão `""`).
- **200 OK**
  ```json
  {
    "root": "",
    "items": [
      {
        "name": "src",
        "path": "src",
        "type": "directory",
        "protected": false,
        "children": []
      },
      {
        "name": "README.md",
        "path": "README.md",
        "type": "file",
        "size": 1024,
        "protected": false
      }
    ]
  }
  ```

### `GET /api/workspace/file`
Lê o conteúdo UTF-8 de um arquivo do workspace.
- **Query obrigatória:** `path` (caminho relativo).
- **200 OK**
  ```json
  {
    "path": "README.md",
    "content": "# CHASINGFKNMONEY\n...",
    "encoding": "utf-8",
    "size": 1024
  }
  ```
- **Erros:** `400 INVALID_PATH`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `404 FILE_NOT_FOUND`, `415 UNSUPPORTED_MEDIA_TYPE` (arquivo binário).

### `PUT /api/workspace/file`
Sobrescreve o conteúdo de um arquivo existente (UTF-8 sem BOM).
- **Headers:** `X-Factory-Token` obrigatório.
- **Body:**
  ```json
  {
    "path": "docs/notas.md",
    "content": "# Notas\nConteúdo atualizado\n"
  }
  ```
- **200 OK**
  ```json
  {
    "path": "docs/notas.md",
    "size": 31,
    "updated": true
  }
  ```
- **Erros:** `401 UNAUTHORIZED`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `404 FILE_NOT_FOUND`.

### `POST /api/workspace/file`
Cria um novo arquivo (falha com `409 Conflict` se já existir).
- **Headers:** `X-Factory-Token` obrigatório.
- **Body:**
  ```json
  {
    "path": "docs/novo.md",
    "content": "# Novo\n"
  }
  ```
- **201 Created**
  ```json
  {
    "path": "docs/novo.md",
    "size": 7,
    "created": true
  }
  ```
- **Erros:** `401 UNAUTHORIZED`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `409 FILE_ALREADY_EXISTS`.

### `DELETE /api/workspace/file`
Remove um arquivo ou pasta vazia do workspace (não protegido).
- **Headers:** `X-Factory-Token` obrigatório.
- **Query obrigatória:** `path`.
- **200 OK**
  ```json
  {
    "path": "docs/novo.md",
    "deleted": true
  }
  ```
- **Erros:** `401 UNAUTHORIZED`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `404 FILE_NOT_FOUND`, `409 DIRECTORY_NOT_EMPTY`.

### `POST /api/workspace/folder`
Cria uma nova pasta no workspace.
- **Headers:** `X-Factory-Token` obrigatório.
- **Body:**
  ```json
  {
    "path": "docs/rascunhos"
  }
  ```
- **201 Created**
  ```json
  {
    "path": "docs/rascunhos",
    "created": true
  }
  ```
- **Erros:** `401 UNAUTHORIZED`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `409 FOLDER_ALREADY_EXISTS`.

### `POST /api/workspace/rename`
Renomeia ou move um arquivo/pasta dentro do workspace, validando tanto `fromPath` quanto `toPath` contra todas as travas de segurança.
- **Headers:** `X-Factory-Token` obrigatório.
- **Body:**
  ```json
  {
    "fromPath": "docs/rascunhos/a.md",
    "toPath": "docs/rascunhos/b.md"
  }
  ```
- **200 OK**
  ```json
  {
    "fromPath": "docs/rascunhos/a.md",
    "toPath": "docs/rascunhos/b.md",
    "renamed": true
  }
  ```
- **Erros:** `401 UNAUTHORIZED`, `403 PROTECTED_PATH` / `PATH_TRAVERSAL` / `REPARSE_POINT_BLOCKED`, `404 FILE_NOT_FOUND`, `409 TARGET_ALREADY_EXISTS`.
