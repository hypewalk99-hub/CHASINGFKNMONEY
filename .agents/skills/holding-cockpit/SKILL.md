---
name: holding-cockpit
description: Use no início de qualquer conversa sobre status, operação, evolução ou próximos passos da Holding CHASINGFKNMONEY para obter visão total em 1 única chamada 0-LLM.
---

# Cockpit da Holding (1 Tool Call)

1. Execute `.venv\Scripts\python.exe -m factory.cockpit status` como primeira ação para ler Git, `factory.db`, serviços WinSW, PRs/Issues no GitHub e `ROADMAP.md` sem gastar tokens lendo vários arquivos.
2. Para enviar contexto ao Gemini Web (auditoria estática), gere `sandbox/handoff_gemini.md` com `.venv\Scripts\python.exe -m factory.cockpit handoff --target gemini`.
3. Para delegar implementação ao Codex Cloud via GitHub, use `.venv\Scripts\python.exe -m factory.cockpit handoff --target codex --task "..." --create-issue`.
4. Respeite `AGENTS.md`: nunca commite direto na `main` e valide entregas com `pytest -q --tb=short` (`EXIT 0`).
