"""Testes dos 4 itens de ouro do #7 (mcp-memory-service + scrydb)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from factory.agent_memory import recall_agent_facts, remember_fact
from factory.memory import SQLiteMemoryService, SQLiteVecBackend
from factory.memory_hybrid import (
    CrossEncoderReranker,
    ONNXCPUEmbedder,
    compute_exponential_decay,
    fuse_rrf_with_consensus,
    normalize_bm25_score,
)


def test_rrf_consensus_boost_bm25_norm_and_post_fusion_as_of() -> None:
    """Funde RRF com consensus boost, normaliza bm25 e filtra superseded pós-fusão."""
    assert normalize_bm25_score(-1.0) == pytest.approx(0.5, abs=1e-6)
    assert normalize_bm25_score(0.0) == 0.0

    # doc-both empata rank 2+2 vs doc-lex rank 1+sem 99 (consensus dá bônus decisivo)
    fused = fuse_rrf_with_consensus(
        lexical_ranks={"doc-lex": 1, "doc-both": 2, "doc-old": 1},
        semantic_ranks={"doc-both": 2, "doc-sem": 1},
        rrf_k=60,
        consensus_boost=0.015,
        temporal_meta={
            "doc-lex": {"validFrom": "2026-01-01T00:00:00Z", "validTo": None},
            "doc-both": {"validFrom": "2026-01-01T00:00:00Z", "validTo": None},
            "doc-old": {"validFrom": "2026-01-01T00:00:00Z", "validTo": "2026-02-01T00:00:00Z"},
            "doc-sem": {"validFrom": "2026-01-01T00:00:00Z", "validTo": None},
        },
        as_of="2026-03-01T00:00:00Z",
    )
    keys = [item["key"] for item in fused]
    assert "doc-old" not in keys
    assert keys[0] == "doc-both"
    assert fused[0]["consensus"] is True

    # Consulta histórica em 2026-01-15 mantém doc-old válido
    hist = fuse_rrf_with_consensus(
        lexical_ranks={"doc-old": 1},
        semantic_ranks={"doc-old": 1},
        temporal_meta={
            "doc-old": {"validFrom": "2026-01-01T00:00:00Z", "validTo": "2026-02-01T00:00:00Z"},
        },
        as_of="2026-01-15T00:00:00Z",
    )
    assert len(hist) == 1 and hist[0]["key"] == "doc-old"


def test_exponential_decay_prefers_fresh_trusted_and_accessed_memories() -> None:
    """Decaimento exponencial reduz relevância de itens antigos e valoriza confiança/acesso."""
    fresh = compute_exponential_decay(1.0, trust_level="internal_tool")
    stale = compute_exponential_decay(180.0, trust_level="internal_tool")
    ceo_stale = compute_exponential_decay(180.0, trust_level="ceo_verified")
    boosted = compute_exponential_decay(30.0, trust_level="internal_tool", access_count=4, last_access_days=0.5, connections=3)
    unboosted = compute_exponential_decay(30.0, trust_level="internal_tool")

    assert fresh["score"] > stale["score"]
    assert ceo_stale["score"] > stale["score"]
    assert boosted["score"] > unboosted["score"]


def test_recall_agent_facts_hybrid_fts5_rrf_and_filters(tmp_path: Path) -> None:
    """Conecta FTS5 + RRF + decay em recall_agent_facts mantendo tags e janela temporal."""
    db = tmp_path / "factory.db"
    now = 1_750_000_000.0
    iso_old = datetime.fromtimestamp(now - 90 * 86400, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    iso_new = datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    f1 = remember_fact(
        db,
        "Usar sqlite-vec int8 para economia de RAM no Windows",
        scope="coder",
        trust_level="internal_tool",
        fact_key="vec-old",
        tags=["sqlite", "mem"],
        valid_from=iso_old,
        now=now - 90 * 86400,
    )
    f2 = remember_fact(
        db,
        "Pipeline sqlite-vec FTS5 com RRF e decaimento exponencial aprovado",
        scope="coder",
        trust_level="ceo_verified",
        fact_key="vec-new",
        tags=["sqlite", "rrf"],
        valid_from=iso_new,
        now=now - 60,
    )
    remember_fact(
        db,
        "Fato obsoleto encerrado",
        scope="coder",
        trust_level="internal_tool",
        fact_key="vec-expired",
        tags=["sqlite"],
        valid_from=iso_old,
        valid_to=iso_new,
        now=now - 80 * 86400,
    )

    hits = recall_agent_facts(
        db,
        "coder",
        query="sqlite-vec RRF",
        tags=["sqlite"],
        vector_scores={f2["id"]: 0.95, f1["id"]: 0.40},
        limit=10,
    )
    assert len(hits) == 2
    assert hits[0]["id"] == f2["id"]
    assert hits[0]["consensus"] is True
    assert hits[0]["hybridScore"] > hits[1]["hybridScore"]
    assert "decay" in hits[0]

    # Filtro estrito por tag `rrf` + janela temporal preserva compatibilidade
    rrf_only = recall_agent_facts(db, "coder", query="sqlite", tags=["rrf"], tag_match_mode="all")
    assert [item["id"] for item in rrf_only] == [f2["id"]]


@pytest.mark.asyncio
async def test_two_stage_quantization_onnx_embedder_and_fail_open_reranker(tmp_path: Path) -> None:
    """Valida 2 estágios int8/binary + fallback float32, ONNXCPUEmbedder e reranker fail-open."""
    def _toy_embed(text: str) -> list[float]:
        low = text.casefold()
        if "alpha" in low:
            return [1.0, 0.8, 0.2, 0.1, 0.0, 0.0, 0.0, 0.0]
        if "beta" in low:
            return [0.0, 0.0, 0.0, 0.0, 1.0, 0.9, 0.2, 0.1]
        return [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]

    # Test ONNXCPUEmbedder fallback sem fastembed e com encoder injetado
    no_onnx = ONNXCPUEmbedder("modelo-inexistente")
    no_onnx._unavailable = True
    assert no_onnx.encode("teste") is None
    inj_onnx = ONNXCPUEmbedder("toy", encoder_fn=_toy_embed)
    assert await inj_onnx.encode_async("alpha") == _toy_embed("alpha")

    # 2 estágios int8 e binary em sqlite-vec (v0.1.9)
    for prec in ("int8", "binary"):
        db_q = tmp_path / f"vec_{prec}.db"
        backend = SQLiteVecBackend(db_q, embedder=inj_onnx, dimensions=8, precision=prec, rerank=True)
        await backend.upsert(app_name="app", user_id="u1", session_id="s1", event_id="e_alpha", text="alpha note")
        await backend.upsert(app_name="app", user_id="u1", session_id="s1", event_id="e_beta", text="beta note")
        assert backend.active_stage1_precision == prec
        res = await backend.search(app_name="app", user_id="u1", query="alpha")
        assert res and res[0] == ("s1", "e_alpha")

    # Fallback para float32 quando dimensão não é múltiplo de 8 para binary
    db_fb = tmp_path / "vec_fb.db"
    fb_backend = SQLiteVecBackend(
        db_fb,
        embedder=lambda t: [1.0, 0.0, 0.0] if "alpha" in t else [0.0, 1.0, 0.0],
        dimensions=3,
        precision="binary",
    )
    await fb_fb_upsert(fb_backend)
    assert fb_backend.active_stage1_precision == "float"

    # CrossEncoderReranker: ordenação ativa vs fail-open preservando ordem RRF
    mem_db = tmp_path / "mem_rerank.db"
    mem_backend = SQLiteVecBackend(mem_db, embedder=inj_onnx, dimensions=8, precision="int8")

    def _boom(_q, _texts):
        raise RuntimeError("ONNX model missing")

    fail_open_reranker = CrossEncoderReranker(scorer=_boom)
    svc = SQLiteMemoryService(mem_db, vector_backend=mem_backend, reranker=fail_open_reranker)
    await svc.upsert_compiled_note(
        app_name="app",
        user_id="u1",
        session_id="s1",
        event_id="note1",
        compiled_truth="alpha protocolo sqlite",
        deduplicate_source=False,
    )
    await svc.upsert_compiled_note(
        app_name="app",
        user_id="u1",
        session_id="s1",
        event_id="note2",
        compiled_truth="beta outro assunto",
        deduplicate_source=False,
    )
    res_fail_open = await svc.search_memory(app_name="app", user_id="u1", query="alpha")
    assert res_fail_open.memories and res_fail_open.memories[0].id == "note1"

    # Reranker que promove note2 explicitamente no topo
    promote_reranker = CrossEncoderReranker(
        scorer=lambda _q, texts: [0.1 if "alpha" in t else 0.99 for t in texts]
    )
    svc_reranked = SQLiteMemoryService(mem_db, vector_backend=mem_backend, reranker=promote_reranker)
    res_reranked = await svc_reranked.search_memory(app_name="app", user_id="u1", query="sqlite alpha note2")
    assert res_reranked.memories[0].id == "note2"


async def fb_fb_upsert(backend: SQLiteVecBackend) -> None:
    await backend.upsert(app_name="app", user_id="u1", session_id="s1", event_id="e1", text="alpha")
