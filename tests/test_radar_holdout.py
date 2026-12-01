"""O radar não altera as regras ocultas nem muda os dados entre avaliações."""

import subprocess
from pathlib import Path

import pytest

from factory.evolution import Analysis, Mutation, run_evolution
from factory.radar_holdout import snapshot_radar_holdout


def test_holdout_uses_same_radar_snapshot_in_evolution(tmp_path: Path):
    repo = tmp_path / "office"
    skill = Path("skills") / "research" / "SKILL.md"
    (repo / skill).parent.mkdir(parents=True)
    (repo / skill).write_text("baseline", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
         "user.email=test@localhost", "commit", "-qm", "baseline"],
        check=True,
    )
    digest = tmp_path / "sandbox" / "radar_evolucao.md"
    digest.parent.mkdir()
    digest.write_text("evidence v1", encoding="utf-8")
    seen: list[str] = []

    def evaluate(worktree: Path, snapshot: str) -> float:
        seen.append(snapshot)
        digest.write_text("evidence v2", encoding="utf-8")
        return float((worktree / skill).read_text(encoding="utf-8") == "improved")

    result = run_evolution(
        repo, skill, lambda _: {},
        lambda _: Analysis(summary="Aprimorar", improve=True),
        lambda *_: Mutation(old="baseline", new="improved"),
        snapshot_radar_holdout(digest, evaluate),
        max_attempts=1,
    )
    assert result.accepted
    assert seen == ["evidence v1", "evidence v1"]
    assert digest.read_text(encoding="utf-8") == "evidence v2"


def test_holdout_rejects_oversized_digest(tmp_path: Path):
    digest = tmp_path / "radar_evolucao.md"
    digest.write_bytes(b"x" * (128 * 1024 + 1))
    with pytest.raises(ValueError, match="128 KiB"):
        snapshot_radar_holdout(digest, lambda *_: 0.0)
