"""Motor híbrido SQLite (RRF + Consensus Boost, Decay Exponencial, 2-estágios int8/binary e ONNX CPU)."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import math
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_RRF_K = 60
DEFAULT_CONSENSUS_BOOST = 0.015
DEFAULT_RERANK_CANDIDATES = 40
_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)

RETENTION_DAYS_BY_TRUST: dict[str, float] = {
    "ceo_verified": 365.0,
    "internal_tool": 90.0,
    "untrusted_external": 30.0,
}

RETENTION_DAYS_BY_KIND: dict[str, float] = {
    "rule": 180.0,
    "fact": 120.0,
    "lesson": 180.0,
    "observation": 30.0,
    "default": 90.0,
}


def normalize_bm25_score(bm25_rank: float) -> float:
    """Converte ranking BM25 do SQLite FTS5 em pontuação normalizada (0..1)."""
    strength = max(0.0, -float(bm25_rank))
    return strength / (1.0 + strength)


def safe_fts5_or_query(text: str, *, min_term_len: int = 1) -> str:
    """Escapa termos para FTS5 `OR` com fallback seguro para termos curtos."""
    tokens = _WORD_RE.findall((text or "").strip())
    if not tokens:
        return ""
    filtered = [t for t in tokens if len(t) >= min_term_len]
    chosen = filtered or tokens
    if min_term_len > 1 and not filtered:
        phrase = " ".join(tokens).replace('"', '""')
        return f'"{phrase}"'
    return " OR ".join('"{}"'.format(tok.replace('"', '""')) for tok in chosen)


def parse_iso_timestamp(raw: str | None) -> float | None:
    """Converte timestamp ISO-8601 para epoch UTC sem lançar exceção em formato parcial."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def compute_exponential_decay(
    age_days: float,
    *,
    importance: float = 1.0,
    kind: str = "default",
    trust_level: str = "internal_tool",
    access_count: int = 0,
    last_access_days: float | None = None,
    connections: int = 0,
) -> dict[str, float]:
    """Calcula relevância temporal com decaimento exponencial e reforço por acesso/conexões."""
    base_retention = max(
        RETENTION_DAYS_BY_KIND.get(kind, RETENTION_DAYS_BY_KIND["default"]),
        RETENTION_DAYS_BY_TRUST.get(trust_level, 90.0),
    )
    imp = max(0.1, min(2.0, float(importance)))
    eff_retention = max(1.0, base_retention * (0.7 + 0.3 * imp))
    decay_factor = math.exp(-max(0.0, float(age_days)) / eff_retention)

    acc = max(0, int(access_count))
    recency_boost = (
        0.15 * math.exp(-max(0.0, float(last_access_days)) / 7.0)
        if last_access_days is not None
        else 0.0
    )
    access_boost = 1.0 + min(0.35, 0.08 * acc) + recency_boost
    conn_boost = 1.0 + min(0.25, 0.05 * max(0, int(connections)))
    total = min(2.0, decay_factor * imp * access_boost * conn_boost)
    return {
        "score": round(total, 6),
        "decayFactor": round(decay_factor, 6),
        "accessBoost": round(access_boost, 6),
        "connectionBoost": round(conn_boost, 6),
    }


def is_record_valid_at(
    valid_from: str | None,
    valid_to: str | None,
    *,
    as_of: str,
    superseded_by: str | None = None,
    superseded_at: str | None = None,
) -> bool:
    """Filtro temporal aplicado pós-fusão RRF para preservar consultas históricas `as_of`."""
    if valid_from and str(valid_from) > as_of:
        return False
    if valid_to and str(valid_to) <= as_of:
        return False
    if superseded_at and str(superseded_at) <= as_of:
        return False
    if superseded_by and not superseded_at and not valid_to:
        return False
    return True


def fuse_rrf_with_consensus(
    lexical_ranks: Mapping[Any, int],
    semantic_ranks: Mapping[Any, int],
    *,
    rrf_k: int = DEFAULT_RRF_K,
    consensus_boost: float = DEFAULT_CONSENSUS_BOOST,
    extra_scores: Mapping[Any, float] | None = None,
    temporal_meta: Mapping[Any, Mapping[str, str | None]] | None = None,
    as_of: str | None = None,
) -> list[dict[str, Any]]:
    """Funde rankings FTS5 + vetorial usando RRF com consensus boost e filtro pós-fusão."""
    k = max(1, int(rrf_k))
    boost = max(0.0, float(consensus_boost))
    extra = extra_scores or {}
    meta = temporal_meta or {}

    all_keys = list(dict.fromkeys([*lexical_ranks.keys(), *semantic_ranks.keys(), *extra.keys()]))
    fused: list[dict[str, Any]] = []

    for idx, key in enumerate(all_keys):
        lex_rank = lexical_ranks.get(key)
        sem_rank = semantic_ranks.get(key)
        in_lex = lex_rank is not None and lex_rank >= 1
        in_sem = sem_rank is not None and sem_rank >= 1
        consensus = in_lex and in_sem

        score = 0.0
        if in_lex:
            score += 1.0 / (k + int(lex_rank))
        if in_sem:
            score += 1.0 / (k + int(sem_rank))
        if consensus:
            score += boost
        score += float(extra.get(key, 0.0))

        if as_of is not None and key in meta:
            m = meta[key]
            if not is_record_valid_at(
                m.get("validFrom"),
                m.get("validTo"),
                as_of=as_of,
                superseded_by=m.get("supersededBy"),
                superseded_at=m.get("supersededAt"),
            ):
                continue

        fused.append(
            {
                "key": key,
                "score": round(score, 8),
                "lexicalRank": lex_rank,
                "semanticRank": sem_rank,
                "consensus": consensus,
                "_tieBreak": -idx,
            }
        )

    fused.sort(key=lambda item: (item["score"], item["_tieBreak"]), reverse=True)
    for item in fused:
        item.pop("_tieBreak", None)
    return fused


def supports_vec_quantization(conn: sqlite3.Connection, precision: str, dimensions: int) -> bool:
    """Detecta se `sqlite-vec` local suporta quantização `int8` / `binary` para a dimensão."""
    mode = (precision or "float").strip().lower()
    if mode not in {"int8", "binary"} or dimensions < 1:
        return False
    if mode == "binary" and dimensions % 8 != 0:
        return False
    try:
        if mode == "int8":
            conn.execute("SELECT typeof(vec_quantize_int8(vec_normalize(vec_f32('[1,0,0,0]')), 'unit'))").fetchone()
        else:
            conn.execute("SELECT typeof(vec_quantize_binary(vec_f32('[1,-1,1,-1,1,-1,1,-1]')))").fetchone()
        return True
    except (sqlite3.Error, ValueError):
        return False


def quantize_vector_for_stage1(conn: sqlite3.Connection, vector: Sequence[float], precision: str) -> Any:
    """Quantiza vetor float32 para `int8` ou `binary` via `sqlite-vec` (com fallback float32)."""
    import sqlite_vec

    raw_blob = sqlite_vec.serialize_float32(list(vector))
    mode = (precision or "float").strip().lower()
    if mode == "int8":
        row = conn.execute("SELECT vec_quantize_int8(vec_normalize(vec_f32(?)), 'unit')", (raw_blob,)).fetchone()
        return row[0] if row is not None else raw_blob
    if mode == "binary":
        row = conn.execute("SELECT vec_quantize_binary(vec_f32(?))", (raw_blob,)).fetchone()
        return row[0] if row is not None else raw_blob
    return raw_blob


def ensure_stage1_vec_table(conn: sqlite3.Connection, precision: str, dimensions: int) -> str:
    """Cria tabela vec0 quantizada se suportada pelo runtime e retorna precisão efetiva."""
    if not supports_vec_quantization(conn, precision, dimensions):
        return "float"
    col_def = (
        f"embedding int8[{dimensions}] distance_metric=cosine"
        if precision == "int8"
        else f"embedding bit[{dimensions}]"
    )
    conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS factory_vectors_{precision} USING vec0({col_def})")
    return precision


def upsert_stage1_vector(
    conn: sqlite3.Connection,
    row_id: int,
    vector: Sequence[float],
    precision: str,
) -> None:
    """Atualiza vetor quantizado no estágio 1 quando ativo preservando tipo `int8`/`bit`."""
    import sqlite_vec

    if precision not in {"int8", "binary"}:
        return
    tbl = f"factory_vectors_{precision}"
    raw_blob = sqlite_vec.serialize_float32(list(vector))
    expr = (
        "vec_quantize_int8(vec_normalize(vec_f32(?)), 'unit')"
        if precision == "int8"
        else "vec_quantize_binary(vec_f32(?))"
    )
    conn.execute(f"DELETE FROM {tbl} WHERE rowid=?", (row_id,))
    conn.execute(f"INSERT INTO {tbl}(rowid,embedding) VALUES (?, {expr})", (row_id, raw_blob))


def two_stage_vec_search(
    conn: sqlite3.Connection,
    *,
    app_name: str,
    user_id: str,
    vector: Sequence[float],
    precision: str,
    count: int,
    rerank: bool,
    rerank_depth: int,
) -> list[tuple[str, str]]:
    """Executa busca em 2 estágios (`int8`/`binary` -> rerank `float`) com fallback float32."""
    import sqlite_vec

    raw_blob = sqlite_vec.serialize_float32(list(vector))
    if precision in {"int8", "binary"}:
        tbl = f"factory_vectors_{precision}"
        match_expr = (
            "vec_quantize_int8(vec_normalize(vec_f32(?)), 'unit')"
            if precision == "int8"
            else "vec_quantize_binary(vec_f32(?))"
        )
        shortlist_k = min(count, max(10, int(rerank_depth)))
        stage1_rows = conn.execute(
            f"""SELECT k.id, k.session_id, k.event_id FROM {tbl} v
                JOIN factory_vector_keys k ON k.id=v.rowid
                WHERE v.embedding MATCH {match_expr} AND k=? AND k.app_name=? AND k.user_id=?
                ORDER BY v.distance LIMIT ?""",
            (raw_blob, shortlist_k, app_name, user_id, shortlist_k),
        ).fetchall()
        if stage1_rows and not rerank:
            return [(r[1], r[2]) for r in stage1_rows[:10]]
        if stage1_rows and rerank:
            cand_ids = [int(r[0]) for r in stage1_rows]
            ph = ",".join("?" for _ in cand_ids)
            return conn.execute(
                f"""SELECT k.session_id, k.event_id FROM factory_vectors v
                    JOIN factory_vector_keys k ON k.id=v.rowid
                    WHERE v.embedding MATCH ? AND k=? AND v.rowid IN ({ph})
                    ORDER BY v.distance LIMIT 10""",
                (raw_blob, len(cand_ids), *cand_ids),
            ).fetchall()
    return conn.execute(
        """SELECT k.session_id,k.event_id FROM factory_vectors v
           JOIN factory_vector_keys k ON k.id=v.rowid
           WHERE v.embedding MATCH ? AND k=? AND k.app_name=? AND k.user_id=?
           ORDER BY v.distance LIMIT 10""",
        (raw_blob, count, app_name, user_id),
    ).fetchall()


def onnx_packages_available() -> bool:
    """Indica se `fastembed` ou `onnxruntime` estão disponíveis sem requerer PyTorch/CUDA."""
    return (
        importlib.util.find_spec("fastembed") is not None
        or importlib.util.find_spec("onnxruntime") is not None
    )


class ONNXCPUEmbedder:
    """Embedder CPU opcional (FastEmbed/ONNX Runtime, sem PyTorch/CUDA) com fallback limpo."""

    def __init__(
        self,
        model: str = "BAAI/bge-small-en-v1.5",
        *,
        encoder_fn: Callable[[str], Sequence[float]] | None = None,
    ) -> None:
        self.model_name = model
        self._encoder_fn = encoder_fn
        self._fastembed_model: Any = None
        self._unavailable = False

    def encode(self, text: str) -> list[float] | None:
        clean = (text or "").strip()
        if not clean:
            return None
        if self._encoder_fn is not None:
            vec = self._encoder_fn(clean)
            return [float(x) for x in vec] if vec is not None else None
        if self._unavailable:
            return None
        if self._fastembed_model is None:
            if importlib.util.find_spec("fastembed") is None:
                self._unavailable = True
                return None
            try:
                from fastembed import TextEmbedding

                self._fastembed_model = TextEmbedding(
                    model_name=self.model_name,
                    providers=["CPUExecutionProvider"],
                )
            except (ImportError, OSError, RuntimeError, ValueError):
                self._unavailable = True
                return None
        try:
            vectors = list(self._fastembed_model.embed([clean]))
            return [float(x) for x in vectors[0]] if vectors else None
        except (OSError, RuntimeError, ValueError):
            self._unavailable = True
            return None

    async def encode_async(self, text: str) -> list[float] | None:
        return await asyncio.to_thread(self.encode, text)


class CrossEncoderReranker:
    """Reranker ONNX cross-encoder opcional em `asyncio.to_thread` estritamente fail-open."""

    def __init__(
        self,
        model_name: str = "Xenova/bge-reranker-base",
        *,
        top_candidates: int = DEFAULT_RERANK_CANDIDATES,
        scorer: Callable[[str, Sequence[str]], Sequence[float]] | None = None,
    ) -> None:
        self.model_name = model_name
        self.top_candidates = max(1, int(top_candidates))
        self._scorer = scorer
        self._unavailable = False

    def _score_sync(self, query: str, texts: Sequence[str]) -> list[float] | None:
        if not texts:
            return []
        if self._scorer is not None:
            raw = self._scorer(query, texts)
            return [float(x) for x in raw] if len(raw) == len(texts) else None
        if self._unavailable or importlib.util.find_spec("fastembed") is None:
            self._unavailable = True
            return None
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            encoder = TextCrossEncoder(model_name=self.model_name, providers=["CPUExecutionProvider"])
            scores = list(encoder.rerank(query, list(texts)))
            return [float(x) for x in scores] if len(scores) == len(texts) else None
        except (ImportError, OSError, RuntimeError, ValueError):
            self._unavailable = True
            return None

    async def rerank(
        self,
        query: str,
        candidates: Sequence[Any],
        *,
        text_fn: Callable[[Any], str],
        limit: int = 10,
    ) -> list[Any]:
        """Reordena top-K candidatos via `asyncio.to_thread`; retorna ordem original se indisponível."""
        items = list(candidates)
        if not items or not query.strip():
            return items[:limit]
        pool = items[: self.top_candidates]
        texts = [text_fn(item) for item in pool]
        try:
            scores = await asyncio.to_thread(self._score_sync, query, texts)
        except (OSError, RuntimeError, ValueError, TypeError):
            logger.debug("CrossEncoderReranker fail-open; mantendo ordem RRF.")
            return items[:limit]
        if not scores or len(scores) != len(pool):
            return items[:limit]
        ranked_pool = [
            item
            for _, _, item in sorted(
                ((scores[i], -i, pool[i]) for i in range(len(pool))),
                key=lambda x: (x[0], x[1]),
                reverse=True,
            )
        ]
        remainder = items[self.top_candidates :]
        return [*ranked_pool, *remainder][:limit]


def _lexical_token_similarity(query_terms: set[str], text: str) -> float:
    if not query_terms or not text:
        return 0.0
    doc_terms = {w.casefold() for w in _WORD_RE.findall(text)}
    if not doc_terms:
        return 0.0
    overlap = len(query_terms & doc_terms)
    return overlap / max(1, len(query_terms))


def search_hybrid_facts(
    conn: sqlite3.Connection,
    rows: Sequence[sqlite3.Row],
    *,
    query: str | None = None,
    as_of: str,
    now_ts: float,
    limit: int = 20,
    apply_decay: bool = True,
    vector_scores: Mapping[int, float] | None = None,
) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    """Aplica FTS5 + RRF (com consensus boost) + decaimento exponencial em fatos temporais."""
    if not rows:
        return []
    row_by_id = {int(r["id"]): r for r in rows}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    lexical_ranks: dict[int, int] = {}
    semantic_ranks: dict[int, int] = {}
    bm25_extra: dict[int, float] = {}
    temporal_meta: dict[int, dict[str, str | None]] = {}

    for rid, row in row_by_id.items():
        temporal_meta[rid] = {
            "validFrom": str(row["valid_from"] or ""),
            "validTo": str(row["valid_to"]) if row["valid_to"] else None,
        }

    q_clean = (query or "").strip()
    if q_clean:
        fts_expr = safe_fts5_or_query(q_clean)
        if fts_expr and "agent_memory_facts_fts" in tables:
            fts_rows = conn.execute(
                "SELECT rowid, bm25(agent_memory_facts_fts) AS rank FROM agent_memory_facts_fts WHERE agent_memory_facts_fts MATCH ? ORDER BY rank LIMIT 100",
                (fts_expr,),
            ).fetchall()
            rank_pos = 0
            for frow in fts_rows:
                rid = int(frow["rowid"])
                if rid not in row_by_id:
                    continue
                rank_pos += 1
                lexical_ranks[rid] = rank_pos
                bm25_extra[rid] = normalize_bm25_score(float(frow["rank"] or 0.0)) * 0.01

        q_terms = {w.casefold() for w in _WORD_RE.findall(q_clean)}
        if not lexical_ranks and q_terms:
            lex_scored = sorted(
                ((rid, _lexical_token_similarity(q_terms, str(r["fact"]))) for rid, r in row_by_id.items()),
                key=lambda x: x[1],
                reverse=True,
            )
            for idx, (rid, sim) in enumerate((item for item in lex_scored if item[1] > 0.0), 1):
                lexical_ranks[rid] = idx
                bm25_extra[rid] = sim * 0.01

        if vector_scores is not None:
            sem_sorted = sorted(
                ((int(rid), float(sc)) for rid, sc in vector_scores.items() if int(rid) in row_by_id and float(sc) > 0.0),
                key=lambda x: x[1],
                reverse=True,
            )
            semantic_ranks = {rid: idx for idx, (rid, _) in enumerate(sem_sorted, 1)}
        elif q_terms:
            # Similaridade semântica leve sobre fact + tags + fact_key quando vetor denso externo não foi passado
            tag_sim = sorted(
                (
                    (rid, _lexical_token_similarity(q_terms, f"{r['fact_key']} {r['tags_json']} {r['fact']}"))
                    for rid, r in row_by_id.items()
                ),
                key=lambda x: x[1],
                reverse=True,
            )
            semantic_ranks = {rid: idx for idx, (rid, sc) in enumerate((x for x in tag_sim if x[1] > 0.0), 1)}

    extra_scores: dict[int, float] = {}
    decay_map: dict[int, dict[str, float]] = {}
    trust_weight = {"ceo_verified": 0.03, "internal_tool": 0.015, "untrusted_external": 0.0}

    for rid, row in row_by_id.items():
        trust = str(row["trust_level"] or "internal_tool")
        created_ep = parse_iso_timestamp(str(row["created_at"] or "")) or now_ts
        updated_ep = parse_iso_timestamp(str(row["updated_at"] or ""))
        age_days = max(0.0, (now_ts - created_ep) / 86400.0)
        last_acc_days = max(0.0, (now_ts - updated_ep) / 86400.0) if updated_ep else None
        decay_info = compute_exponential_decay(
            age_days,
            importance=1.2 if trust == "ceo_verified" else 1.0,
            trust_level=trust,
            last_access_days=last_acc_days,
        )
        decay_map[rid] = decay_info
        decay_bonus = decay_info["score"] * 0.01 if apply_decay else 0.0
        extra_scores[rid] = bm25_extra.get(rid, 0.0) + trust_weight.get(trust, 0.0) + decay_bonus

    if q_clean:
        filtered_keys = {rid for rid in row_by_id if rid in lexical_ranks or rid in semantic_ranks}
        if filtered_keys:
            lex_use = {k: v for k, v in lexical_ranks.items() if k in filtered_keys}
            sem_use = {k: v for k, v in semantic_ranks.items() if k in filtered_keys}
            extra_use = {k: extra_scores[k] for k in filtered_keys}
        else:
            return []
    else:
        lex_use = {}
        sem_use = {}
        extra_use = extra_scores

    fused = fuse_rrf_with_consensus(
        lex_use,
        sem_use,
        extra_scores=extra_use,
        temporal_meta=temporal_meta,
        as_of=as_of,
    )
    out: list[tuple[sqlite3.Row, dict[str, Any]]] = []
    for item in fused[:limit]:
        rid = int(item["key"])
        out.append(
            (
                row_by_id[rid],
                {
                    "hybridScore": item["score"],
                    "consensus": item["consensus"],
                    "decay": decay_map[rid],
                },
            )
        )
    return out
