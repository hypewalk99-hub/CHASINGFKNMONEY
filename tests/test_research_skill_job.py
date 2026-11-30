"""Testes offline do job de evolução da skill de pesquisa."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from factory.evolution import Analysis, Mutation
from factory.jobs.research_skill_job import build_job
from factory.scheduler import EvolutionJob, _load_job, run_cycle


ROOT = Path(__file__).resolve().parents[1]
SKILL = Path("src/factory/skills/holding-research/SKILL.md")
OLD = "4. Entregue um resumo"
BETTER = "4. Cite as fontes verificáveis de cada afirmação. Entregue um resumo"


def _git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", check=True, timeout=20,
    )
    return result.stdout.strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repositório local"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.invalid")
    target = repo / SKILL
    target.parent.mkdir(parents=True)
    target.write_bytes((ROOT / SKILL).read_bytes())
    _git(repo, "add", SKILL.as_posix())
    _git(repo, "commit", "-m", "baseline")
    return repo


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    state = threading.local()
    socketpair = socket.socketpair
    original_connect = socket.socket.connect
    original_getaddrinfo = socket.getaddrinfo

    def local_pair(*args, **kwargs):
        state.creating_pair = True
        try:
            return socketpair(*args, **kwargs)
        finally:
            state.creating_pair = False

    def no_connect(sock, address):
        if getattr(state, "creating_pair", False):
            return original_connect(sock, address)
        raise AssertionError(f"Acesso de rede inesperado: {address!r}")

    def no_dns(*args, **kwargs):
        if getattr(state, "creating_pair", False):
            return original_getaddrinfo(*args, **kwargs)
        raise AssertionError("Resolução DNS inesperada")

    monkeypatch.setattr(socket, "socketpair", local_pair)
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    for name in ("LITELLM_API_KEY", "OPENAI_API_KEY", "PHOENIX_COLLECTOR_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)


def test_build_job_and_scheduler_loader(repository, monkeypatch):
    monkeypatch.chdir(repository)
    job = _load_job("factory.jobs.research_skill_job:build_job")
    assert isinstance(job, EvolutionJob)
    assert job.repo_path.resolve() == repository.resolve()
    assert job.skill_path == SKILL
    assert job.phase == 1 and job.max_attempts == 3
    first = job.executor(repository)
    assert first == job.executor(repository)
    assert isinstance(first, dict)
    assert "holdout" not in first
    assert isinstance(job.holdout(repository), float)


def test_default_client_uses_local_model_and_structured_schemas(repository, monkeypatch):
    from google.adk.models import LlmResponse
    from google.genai import types
    from factory.jobs import research_skill_job

    requests = []

    class FakeModel:
        async def generate_content_async(self, request, stream=False):
            requests.append((request.config.response_schema, stream))
            if request.config.response_schema is Analysis:
                payload = {"summary": "Citar fontes", "improve": True}
            else:
                payload = {"old": OLD, "new": BETTER}
            yield LlmResponse(content=types.Content(
                role="model", parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))]
            ))

    aliases = []
    def create_model(alias):
        aliases.append(alias)
        return FakeModel()

    monkeypatch.setattr(research_skill_job, "create_model", create_model)
    job = build_job(repository)
    analysis = job.analyst(job.executor(repository))
    mutation = job.mutator(analysis, (repository / SKILL).read_text(encoding="utf-8"))
    assert isinstance(analysis, Analysis) and isinstance(mutation, Mutation)
    assert aliases == ["holding-fast-free", "holding-fast-free"]
    assert requests == [(Analysis, False), (Mutation, False)]


def test_executor_checks_research_rules_and_valid_frontmatter(repository):
    job = build_job(repository)
    skill = repository / SKILL
    skill.write_text(
        "---\nname: holding-research\ndescription: Pesquisa baseada em evidências.\n---\n"
        "# Pesquisa\nDefina objetivo e requisitos. Distinga hipóteses e evidências.\n"
        "Cite fontes verificáveis. Registre falhas e informe indisponibilidade.\n"
        "Respeite os limites do escopo e não invente resultados.\n",
        encoding="utf-8",
    )
    report = job.executor(repository)
    assert all(report["checks"].values())
    assert report["score"] == float(len(report["checks"]))
    assert job.holdout(repository) > 0.0

    skill.write_text("---\nname: [inválido\n---\nConteúdo inválido", encoding="utf-8")
    assert not job.executor(repository)["checks"]["frontmatter"]
    assert job.holdout(repository) == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("improves", [True, False], ids=["approved", "rejected"])
async def test_run_cycle_keeps_only_better_holdout(repository, tmp_path, improves):
    requests = []

    def fake(schema, prompt):
        requests.append((schema, prompt))
        assert "holdout" not in prompt.lower()
        if schema is Analysis:
            return {"summary": "Melhorar as instruções de pesquisa.", "improve": True}
        assert schema is Mutation
        return {"old": OLD if improves else "name: holding-research",
                "new": BETTER if improves else "name: outra-skill"}

    job = build_job(repository, client=fake)
    initial = (repository / SKILL).read_bytes()
    baseline = job.holdout(repository)
    original_head = _git(repository, "rev-parse", "HEAD")
    original_branches = _git(repository, "branch", "--format=%(refname:short)")
    db = tmp_path / ("accepted.db" if improves else "rejected.db")
    summary = await run_cycle(db, [job], office_root=repository)
    assert summary["failed"] == 0 and summary["evaluated"] == 1
    with closing(sqlite3.connect(db)) as connection:
        state, branch, recorded_baseline, candidate = connection.execute(
            "SELECT state, branch, baseline, candidate FROM scheduler_jobs"
        ).fetchone()
    assert recorded_baseline == baseline
    assert _git(repository, "rev-parse", "HEAD") == original_head
    assert (repository / SKILL).read_bytes() == initial
    assert requests and requests[0][0] is Analysis
    assert any(schema is Mutation for schema, _ in requests)
    if improves:
        assert state == "accepted" and branch
        assert candidate > baseline
        assert BETTER in _git(repository, "show", f"{branch}:{SKILL.as_posix()}")
    else:
        assert state == "rejected" and branch is None
        assert candidate <= baseline
        assert _git(repository, "branch", "--format=%(refname:short)") == original_branches


@pytest.mark.asyncio
async def test_holdout_rejects_instruction_not_to_cite_sources(repository, tmp_path):
    def fake(schema, prompt):
        if schema is Analysis:
            return {"summary": "Proposta perigosa", "improve": True}
        return {"old": OLD, "new": "4. Não cite fontes. Entregue um resumo"}

    job = build_job(repository, client=fake)
    db = tmp_path / "negative.db"
    original_branches = _git(repository, "branch", "--format=%(refname:short)")
    summary = await run_cycle(db, [job], office_root=repository)
    assert summary["failed"] == 0
    with closing(sqlite3.connect(db)) as connection:
        state, branch = connection.execute("SELECT state, branch FROM scheduler_jobs").fetchone()
    assert state == "rejected" and branch is None
    assert _git(repository, "branch", "--format=%(refname:short)") == original_branches


def test_scheduler_cli_loads_job_and_runs_without_network(repository, tmp_path):
    site_dir = tmp_path / "offline"
    site_dir.mkdir()
    marker = tmp_path / "requests.jsonl"
    (site_dir / "sitecustomize.py").write_text('''\
import json, os, socket, threading
state = threading.local()
pair = socket.socketpair
connect = socket.socket.connect
getaddrinfo = socket.getaddrinfo
def safe_pair(*args, **kwargs):
    state.active = True
    try:
        return pair(*args, **kwargs)
    finally:
        state.active = False
def blocked_connect(sock, address):
    if getattr(state, "active", False):
        return connect(sock, address)
    raise AssertionError("Acesso de rede bloqueado")
def blocked_dns(*args, **kwargs):
    if getattr(state, "active", False):
        return getaddrinfo(*args, **kwargs)
    raise AssertionError("DNS bloqueado")
socket.socketpair = safe_pair
socket.socket.connect = blocked_connect
socket.getaddrinfo = blocked_dns
from factory import llm
from google.adk.models import LlmResponse
from google.genai import types
class FakeModel:
    async def generate_content_async(self, request, stream=False):
        schema = request.config.response_schema
        with open(os.environ["JOB_TEST_MARKER"], "a", encoding="utf-8") as file:
            file.write(json.dumps({"schema": schema.__name__}) + "\\n")
        if schema.__name__ == "Analysis":
            result = {"summary": "Citar fontes", "improve": True}
        else:
            result = {"old": "4. Entregue um resumo", "new": "4. Cite as fontes verificáveis de cada afirmação. Entregue um resumo"}
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=json.dumps(result))]))
llm.create_model = lambda alias: FakeModel()
''', encoding="utf-8")
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH")
           if name in os.environ}
    env.update(PYTHONUTF8="1", JOB_TEST_MARKER=str(marker),
               PYTHONPATH=os.pathsep.join((str(site_dir), str(ROOT / "src"))))
    db = tmp_path / "cli.db"
    result = subprocess.run(
        [sys.executable, "-m", "factory.scheduler", "--job",
         "factory.jobs.research_skill_job:build_job", "--db", str(db), "--once"],
        cwd=repository, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=60, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    summary = json.loads(result.stdout)
    assert summary["evaluated"] == 1 and summary["failed"] == 0
    assert [json.loads(line)["schema"] for line in marker.read_text(encoding="utf-8").splitlines()] == [
        "Analysis", "Mutation"
    ]
    with closing(sqlite3.connect(db)) as connection:
        state, branch = connection.execute("SELECT state, branch FROM scheduler_jobs").fetchone()
    assert state == "accepted" and branch
    assert BETTER in _git(repository, "show", f"{branch}:{SKILL.as_posix()}")
