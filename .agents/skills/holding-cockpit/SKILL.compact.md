---
name: holding-cockpit
description: Visão total da Holding em 1 chamada 0-LLM (modo compacto Ollama).
---

1. Rode `.venv\Scripts\python.exe -m factory.cockpit status` primeiro.
2. Nunca commite na `main`; encadeie PowerShell com `;`.
3. No fallback Ollama (`7B`/`4B`), faça apenas triagem, resumo curto ou pausa segura (`RequestInput`).
4. Valide entregas com `pytest -q` (`EXIT 0`).
