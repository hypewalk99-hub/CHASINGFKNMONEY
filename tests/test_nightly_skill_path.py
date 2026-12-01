"""Caminhos Windows e POSIX para propostas do challenger, sem tocar no holdout."""

from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from factory.nightly_challenger import _skill_path


@pytest.mark.parametrize(
    "value",
    [
        Path("src/factory/skills/holding-test/SKILL.md"),
        PurePosixPath("src/factory/skills/holding-test/SKILL.md"),
        PureWindowsPath(r"src\factory\skills\holding-test\SKILL.md"),
        r"src\factory\skills\holding-test\SKILL.md",
        Path(r"src\factory\skills\holding-test\SKILL.md"),
        r"src/factory\skills/holding-test\SKILL.md",
    ],
    ids=["native", "posix", "windows-pure", "windows-string", "windows-path", "mixed"],
)
def test_relative_skill_paths_are_normalized_across_platforms(value):
    result = _skill_path(value)
    assert isinstance(result, Path)
    assert result.as_posix() == "src/factory/skills/holding-test/SKILL.md"
    assert not result.is_absolute()


@pytest.mark.parametrize(
    "value",
    [
        PurePosixPath("../outside/SKILL.md"),
        PurePosixPath("src/../../outside/SKILL.md"),
        PureWindowsPath(r"src\..\outside\SKILL.md"),
        r"src\..\outside\SKILL.md",
        r"src/..\outside/SKILL.md",
        PurePosixPath("/tmp/outside/SKILL.md"),
        PurePosixPath("//server/share/SKILL.md"),
        PureWindowsPath(r"\outside\SKILL.md"),
        r"\outside\SKILL.md",
        PureWindowsPath(r"C:\outside\SKILL.md"),
        PureWindowsPath(r"C:outside\SKILL.md"),
        r"C:\outside\SKILL.md",
        r"C:outside\SKILL.md",
        r"src\factory\C:outside\SKILL.md",
        "src/factory/C:/outside/SKILL.md",
        PurePosixPath("src/factory/D:outside/SKILL.md"),
        r"tests.\holdout\hidden\SKILL.md",
        r"tests \holdout\hidden\SKILL.md",
        r"src\folder:stream\SKILL.md",
        PureWindowsPath(r"\\server\share\outside\SKILL.md"),
        r"\\server\share\outside\SKILL.md",
        r"//server/share/outside/SKILL.md",
        "src//factory/SKILL.md",
        PureWindowsPath(r"\\?\C:\outside\SKILL.md"),
        PurePosixPath("tests/holdout/hidden/SKILL.md"),
        PureWindowsPath(r"TeStS\HoLdOuT\hidden\SKILL.md"),
        r"TESTS\HOLDOUT\hidden\SKILL.md",
        PurePosixPath("sandbox/SKILL.md"),
        PureWindowsPath(r"src\SaNdBoX\SKILL.md"),
        Path("AGENTS.md"),
        PureWindowsPath(r"src\factory\guardrails.py"),
        PureWindowsPath(r"src\factory\db.py"),
        "src/factory/\x00/SKILL.md",
        "",
    ],
)
def test_absolute_escaping_and_protected_paths_are_rejected(value):
    with pytest.raises(ValueError):
        _skill_path(value)
