# AGENTS.md — Contrato Permanente do Projeto

Este documento define as regras obrigatórias e permanentes exclusivamente para os **engenheiros externos sob demanda** (Codex Cloud e Antigravity Desktop) quando acionados pelo operador neste repositório.

> **Separação de Almas e Skills:** `AGENTS.md` e `.agents/skills/` pertencem apenas ao Codex/Antigravity (não fazem parte da esteira 24/7). A alma, o modo operacional (`self_build`) e as skills próprias dos agentes autônomos 24/7 vivem isolados em `config/office_soul.yaml` e `src/factory/skills/`.

## 1. Fluxo de Agentes
- **Codex Cloud (Construtor Principal):** cria branch `feat/*`, usa subagentes para implementação + testes e abre Pull Request (PR).
- **Antigravity Desktop (Revisor e Validador no Windows 11):** atua como revisor econômico e validador local no Windows 11 — revisa o PR, executa `pytest` localmente e faz correções cirúrgicas apenas se necessário.
- **Proteção da `main`:** nunca commitar direto na branch `main`.
- **Artefatos de frontend:** `web/dist/` não deve ser versionado em PRs do Codex (build estático gerado localmente no Windows 11).

## 2. Política de Subagentes
- Usar subagentes efêmeros apenas para frentes independentes (por exemplo: implementação vs. testes ou revisão isolada).
- Nunca acionar subagentes para tarefas triviais.

## 3. Ambiente
- **Sistema Operacional:** Windows 11.
- **Shell:** PowerShell 5.1+ — encadear comandos usando `;` (nunca `&&`).
- **Python:** Python 3.13 com arquivos em **UTF-8 sem BOM**.
- **GPU:** AMD RX 6750 XT — **nunca** assumir ou usar CUDA.

## 4. Google ADK 2.15.1 (ADK 2.0)
- **Dynamic Workflows obrigatórios:** usar `Workflow`, `@node` e `ctx.run_node` em vez dos componentes depreciados `SequentialAgent`, `ParallelAgent` e `LoopAgent`.
- **Retomada (Resume):** usar `@node(rerun_on_resume=True)` em nós pai e `@node(rerun_on_resume=False)` em nós folha `RequestInput`.
- **Tratamento de exceções:** nunca usar `except Exception:` amplo nem capturar `BaseException` dentro de tools ou nós ADK (`@node`); capturas controladas de IO/rede são permitidas apenas na fronteira HTTP (`panel_api.py`), no `scheduler.py` e no exportador OTLP (modo fail-open).
- **Emissão de eventos:** sempre emitir eventos usando `yield` (nunca usar `session.events.append`).

## 5. Persistência e Segurança
- **Banco de dados:** usar SQLite em modo **WAL** (`PRAGMA journal_mode=WAL`) com coluna `dedupe_key UNIQUE` para garantir idempotência.
- **Segredos:** nunca versionar `.env` nem credenciais/segredos no repositório.
- **Isolamento de alvos:** projetos-alvo só entram em `sandbox/` (mantido no `.gitignore`).

## 6. Prova de Entrega
- Todo PR e toda entrega precisam apresentar prova real de execução com `pytest` passando (`EXIT 0`).
