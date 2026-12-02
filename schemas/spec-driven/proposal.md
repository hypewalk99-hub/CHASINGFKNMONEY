# Proposta: <Título curto da mudança>

- **ID / Branch:** `feat/<slug>`
- **Autor / Slot:** `<Codex Cloud | Antigravity Desktop>`
- **Data:** `<YYYY-MM-DD>`

## 1. Objetivo
Descreva em 2–3 frases o problema a resolver e o resultado esperado.

## 2. Motivação
Por que esta mudança é necessária agora (dor operacional, débito de resiliência ou requisito de onda).

## 3. Escopo e Não-Escopo
### Dentro do Escopo
- Item 1
- Item 2

### Fora do Escopo (Não-Escopo)
- Item explicitamente excluído para evitar *scope creep*.

## 4. Impacto em Cotas Gratuitas (LiteLLM / Ollama)
- **Aliases afetados:** `<holding-triage-free | holding-fast-free | holding-code-free | holding-media-free | none>`
- **Chamadas extras por ciclo:** `<0 | N>`
- **Fallback local (`gemma3:4b` / `qwen2.5:7b`):** `<descrição do comportamento degradado>`

## 5. Critérios de Sucesso
- [ ] Critério verificável 1 (ex.: endpoint retorna 200 com payload conforme contrato)
- [ ] Critério verificável 2 (`pytest` passa com `EXIT 0` no Windows 11, UTF-8 sem BOM)
