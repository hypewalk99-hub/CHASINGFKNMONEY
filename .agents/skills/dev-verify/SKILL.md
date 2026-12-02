---
name: dev-verify
description: "Verificação determinística obrigatória no Windows 11: pytest, UTF-8 sem BOM, caminhos e evidência real antes de declarar pronto."
---

# Verificação Determinística (Windows 11)

Nunca declare uma entrega pronta sem evidência real observada nesta sessão.

## Sequência Obrigatória
1. **Encoding:** confirme que todos os arquivos alterados/criados estão em **UTF-8 sem BOM** (`not data.startswith(b"\xef\xbb\xbf")`) e `newline="\n"`.
2. **Regras de ambiente:**
   - PowerShell encadeado com `;` (nunca `&&`).
   - Nenhuma alteração direta na `main`; nenhum arquivo reservado tocado.
   - `web/dist/` e `web/node_modules/` fora do Git.
3. **Contrato ADK & SQLite:**
   - Zero `except Exception:` amplo ou `BaseException` em tools/`@node`.
   - Conexões `sqlite3` fechadas explicitamente (`closing(...)` / `.close()`).
4. **Execução real de testes:**
   - Rode os testes novos isolados primeiro e depois a suíte completa com `--basetemp="$env:TEMP\pytest_<nome>"`.
   - Exija `EXIT 0` real e 0 arquivos `C%3A*.db` na raiz do repositório.
5. **Relato honesto:** cite apenas caminhos, símbolos, contagens e resultados diretamente observados nas saídas das ferramentas.
