"""Adapta o digest do radar a um holdout sem alterar seus controles ocultos."""

from collections.abc import Callable
from pathlib import Path


def snapshot_radar_holdout(
    digest_path: Path, evaluate: Callable[[Path, str], float],
) -> Callable[[Path], float]:
    """Vincula uma cópia do digest ao avaliador da baseline e dos candidatos.

    O chamador cria um adaptador para cada execução evolutiva. O digest é dado
    externo não confiável: ele não altera a função de holdout nem deve ser
    encaminhado ao analyst ou mutator como instrução.
    """
    path = Path(digest_path)
    if path.is_symlink():
        raise ValueError("O digest do radar deve ser um arquivo regular.")
    with path.open("rb") as stream:
        data = stream.read(128 * 1024 + 1)
    if len(data) > 128 * 1024:
        raise ValueError("O digest do radar excede 128 KiB.")
    digest = data.decode("utf-8")

    def holdout(worktree: Path) -> float:
        return evaluate(worktree, digest)

    return holdout
