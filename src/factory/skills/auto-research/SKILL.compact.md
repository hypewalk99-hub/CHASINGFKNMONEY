---
name: auto-research
description: "Deep Research 2 rodadas, breadth=3, depth=2 (modo compacto Ollama)."
---

1. Busque em `memory.py` e cache SQLite antes de ir à rede.
2. Limite: `depth=2`, `breadth=3`, máx. 3 fetches paralelos.
3. Destile fatos da rodada 1 com URL e descarte texto bruto antes da rodada 2.
