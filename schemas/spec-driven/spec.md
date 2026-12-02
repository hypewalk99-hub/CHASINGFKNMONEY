# Especificação Comportamental (Delta Spec)

- **Recurso / Módulo:** `<nome-do-recurso>`
- **Referência:** `schemas/spec-driven/proposal.md`

## ADDED
- **Requisito:** `<novo comportamento adicionado>`
  - **Cenário (Dado / Quando / Então):**
    - **Dado** `<pré-condição>`
    - **Quando** `<ação ou chamada>`
    - **Então** `<resultado verificável e código de status/retorno>`

## MODIFIED
- **Requisito:** `<comportamento existente alterado>`
  - **Antes:** `<comportamento anterior>`
  - **Depois:** `<novo comportamento>`
  - **Cenário (Dado / Quando / Então):**
    - **Dado** `<pré-condição>`
    - **Quando** `<ação>`
    - **Então** `<resultado verificável>`

## REMOVED
- **Requisito:** `<comportamento ou artefato removido>`
  - **Motivo:** `<por que está sendo removido>`
  - **Cenário de Regressão:**
    - **Dado** `<sistema atualizado>`
    - **Quando** `<verificação>`
    - **Então** `<confirmação de remoção sem quebrar dependentes>`
