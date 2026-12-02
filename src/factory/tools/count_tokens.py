"""Contagem de tokens opcional e determinística, sem dependências obrigatórias."""

from __future__ import annotations

import math
import re
import threading
from functools import lru_cache
from pathlib import Path

_TOKEN_PARTS = re.compile(r"[\w]+|[^\w\s]", flags=re.UNICODE)
_CJK = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\u31f0-\u31ff\uac00-\ud7af]"
)
_TIKTOKEN_LOAD_LOCK = threading.Lock()


def _refuse_tokenizer_download(blobpath: str) -> bytes:
    """Keep optional tiktoken strictly offline when a BPE file is not cached."""
    raise OSError(f"Tokenizer BPE ausente no cache local: {Path(blobpath).name}")


def _is_cjk(char: str) -> bool:
    return bool(_CJK.fullmatch(char))


def _fallback_count(text: str) -> int:
    """Estima tokens BPE por palavras, pontuação e caracteres CJK.

    Palavras latinas curtas contam como uma unidade; palavras longas são
    divididas em blocos médios de quatro caracteres. Ideogramas contam
    individualmente, aproximando o comportamento de codificações comuns.
    """
    count = 0
    for part in _TOKEN_PARTS.findall(text):
        if len(part) == 1 and not part.isalnum() and not part.isalpha():
            count += 1
            continue
        if all(_is_cjk(char) for char in part):
            count += len(part)
            continue
        # Separadores internos (por exemplo, snake_case) tendem a iniciar
        # tokens próprios em BPE e não devem colapsar toda a expressão.
        pieces = [piece for piece in re.split(r"[_]+", part) if piece]
        for piece in pieces:
            if all(_is_cjk(char) for char in piece):
                count += len(piece)
                continue
            if piece.isdecimal():
                count += max(1, math.ceil(len(piece) / 3))
                continue
            if len(piece) <= 6:
                count += 1
            else:
                count += math.ceil(len(piece) / 4)
    return count


@lru_cache(maxsize=32)
def _load_encoding(model: str):
    """Carrega ou lembra a ausência do encoding para evitar tentativas de rede."""
    try:
        import tiktoken
        import tiktoken.load as tiktoken_load
    except ImportError:
        return None
    try:
        # tiktoken downloads missing BPE files by default. Disable only that
        # reader so cached encodings work without attempting network access.
        with _TIKTOKEN_LOAD_LOCK:
            original_read_file = tiktoken_load.read_file
            tiktoken_load.read_file = _refuse_tokenizer_download
            try:
                try:
                    return tiktoken.encoding_for_model(model)
                except KeyError:
                    return tiktoken.get_encoding(model)
            finally:
                tiktoken_load.read_file = original_read_file
    except (AssertionError, ImportError, KeyError, OSError, RuntimeError, ValueError):
        # Sem cache local e sem rede, tiktoken pode falhar ao buscar o BPE.
        return None


def count_tokens(text: str, model: str = "cl100k_base") -> int:
    """Conta tokens com tiktoken quando disponível, senão usa fallback puro.

    `model` pode ser um nome de modelo conhecido pelo tiktoken ou um nome de
    encoding, como `cl100k_base`. A escolha da implementação não altera o
    resultado entre execuções no mesmo ambiente.
    """
    if not isinstance(text, str):
        raise TypeError("text deve ser str.")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model deve ser um nome não vazio.")
    encoding = _load_encoding(model)
    if encoding is None:
        return _fallback_count(text)
    return len(encoding.encode(text))


def count_file_tokens(path: Path) -> int:
    """Conta o texto UTF-8 de um arquivo, aceitando BOM UTF-8 opcional."""
    return count_tokens(Path(path).read_text(encoding="utf-8-sig"))
