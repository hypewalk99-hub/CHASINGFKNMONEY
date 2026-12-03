"""Operações cirúrgicas estilo Letta, histórico com undo e consolidação sleep-time para Memória Nuclear."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from . import agent_memory as _am
from .memory_hybrid import search_hybrid_facts

_REL_HOJE_RE = re.compile(r"\bhoje\b(?!\s+em\s+dia\b)", re.IGNORECASE)
_REL_ONTEM_RE = re.compile(r"\bontem\b", re.IGNORECASE)
_REL_ANTEONTEM_RE = re.compile(r"\banteontem\b", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^\s*[-*•]+\s*")
_DATE_PREFIX_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}\s*[:\-–]\s*)")


def _parse_iso_dt(value: str | None, fallback_ts: float | None = None) -> datetime:
    if value:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            pass
    ts = fallback_ts if fallback_ts is not None else datetime.now(timezone.utc).timestamp()
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _normalize_relative_dates(text: str, ref_dt: datetime) -> str:
    today_s = ref_dt.strftime("%Y-%m-%d")
    yesterday_s = (ref_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_ago_s = (ref_dt - timedelta(days=2)).strftime("%Y-%m-%d")
    out = _REL_ANTEONTEM_RE.sub(two_days_ago_s, text)
    out = _REL_ONTEM_RE.sub(yesterday_s, out)
    out = _REL_HOJE_RE.sub(today_s, out)
    return out


def _fingerprint_learning(text: str) -> str:
    stripped = _BULLET_PREFIX_RE.sub("", text.strip())
    stripped = _DATE_PREFIX_RE.sub("", stripped)
    return re.sub(r"[^a-z0-9à-öø-ÿ]+", " ", stripped.casefold()).strip()


def _dedupe_learning_lines(raw_lines: Sequence[str], *, char_limit: int) -> list[str]:
    entries: list[tuple[str, str]] = []
    for raw in raw_lines:
        clean = _am.mask_secrets(_BULLET_PREFIX_RE.sub("", str(raw).strip())).strip()
        if not clean or _am._has_injection(clean):
            continue
        fp = _fingerprint_learning(clean)
        if not fp:
            continue
        replaced = False
        skip = False
        for idx, (existing_fp, existing_text) in enumerate(entries):
            if fp == existing_fp:
                if len(clean) > len(existing_text):
                    entries[idx] = (fp, clean)
                skip = True
                break
            if len(fp) >= 14 and fp in existing_fp:
                skip = True
                break
            if len(existing_fp) >= 14 and existing_fp in fp:
                entries[idx] = (fp, clean)
                replaced = True
                break
        if not skip and not replaced:
            entries.append((fp, clean))

    selected: list[str] = []
    total_len = 0
    # Preserva as linhas mais recentes caso o bloco se aproxime do char_limit.
    for _, line in reversed(entries):
        extra = len(line) + (1 if selected else 0)
        if total_len + extra > char_limit:
            continue
        selected.append(line)
        total_len += extra
    selected.reverse()
    return selected


def _read_block_state_for_edit(
    db_path: Path,
    agent_name: str,
    block_key: str,
    *,
    caller_agent: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    canon = _am.normalize_memory_agent(agent_name)
    if caller_agent is not None and _am.normalize_memory_agent(caller_agent) != canon:
        raise PermissionError("Um agente só pode modificar sua própria Memória Nuclear.")
    key = _am._normalize_block_key(block_key)
    if key in _am.ALWAYS_READ_ONLY_BLOCKS:
        raise PermissionError(f"O bloco '{key}' é somente leitura (read_only=True).")
    blocks = {b["blockKey"]: b for b in _am.get_core_memory(db_path, canon)}
    block = blocks.get(key) or {
        "agentName": canon,
        "blockKey": key,
        "content": "",
        "readOnly": False,
        "charLimit": _am.MAX_CORE_BLOCK_CHARS,
    }
    if caller_agent is not None and bool(block.get("readOnly")):
        raise PermissionError(f"O bloco '{key}' está travado em modo somente leitura (read_only=True).")
    return canon, key, block


def get_core_memory_history(
    db_path: Path,
    agent_name: str,
    block_key: str,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Lista checkpoints históricos do bloco em ordem decrescente sem criar banco inexistente."""
    canon = _am.normalize_memory_agent(agent_name)
    key = _am._normalize_block_key(block_key)
    conn = _am._open_ro(db_path)
    if conn is None:
        return []
    safe_limit = max(1, min(int(limit or 20), 100))
    with closing(conn):
        if "agent_core_memory_history" not in _am._existing_tables(conn):
            return []
        rows = conn.execute(
            """SELECT sequence_number, value, actor_type, actor_id, created_at
               FROM agent_core_memory_history
               WHERE agent_name = ? AND block_key = ?
               ORDER BY sequence_number DESC
               LIMIT ?""",
            (canon, key, safe_limit),
        ).fetchall()
    return [
        {
            "sequenceNumber": int(row["sequence_number"]),
            "value": _am.mask_secrets(str(row["value"])),
            "actorType": str(row["actor_type"]),
            "actorId": _am.mask_secrets(str(row["actor_id"])),
            "createdAt": str(row["created_at"]),
        }
        for row in rows
    ]


def undo_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Desfaz a última edição de um bloco restaurando o checkpoint imediatamente anterior."""
    canon = _am.normalize_memory_agent(agent_name)
    key = _am._normalize_block_key(block_key)
    if key in _am.ALWAYS_READ_ONLY_BLOCKS:
        raise PermissionError(f"O bloco '{key}' é somente leitura (read_only=True).")
    iso = _am._iso_now(now)

    with closing(_am._open_wal(db_path)) as conn, conn:
        rows = conn.execute(
            """SELECT id, sequence_number, value, actor_id
               FROM agent_core_memory_history
               WHERE agent_name = ? AND block_key = ?
               ORDER BY sequence_number DESC
               LIMIT 2""",
            (canon, key),
        ).fetchall()
        if len(rows) < 2:
            raise ValueError(f"Nenhuma edição anterior para desfazer no bloco '{key}'.")
        latest_row, prev_row = rows[0], rows[1]
        restored_value = _am.mask_secrets(str(prev_row["value"]))
        conn.execute("DELETE FROM agent_core_memory_history WHERE id = ?", (int(latest_row["id"]),))

        existing = conn.execute(
            "SELECT * FROM agent_core_memory WHERE agent_name = ? AND block_key = ?",
            (canon, key),
        ).fetchone()
        read_only = bool(existing["read_only"]) if existing is not None else False
        description = (
            str(existing["description"]) if (existing is not None and existing["description"])
            else _am._default_block_description(key)
        )
        char_limit = int(existing["char_limit"] or _am.MAX_CORE_BLOCK_CHARS) if existing is not None else _am.MAX_CORE_BLOCK_CHARS
        updated_by = _am.mask_secrets(f"undo:{prev_row['actor_id']}")[:64] or "undo"
        dedupe_key = f"core:{canon}:{key}"

        conn.execute(
            """INSERT INTO agent_core_memory
               (agent_name, block_key, dedupe_key, content, read_only, description, char_limit, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_name, block_key) DO UPDATE SET
                   content = excluded.content,
                   updated_at = excluded.updated_at,
                   updated_by = excluded.updated_by""",
            (canon, key, dedupe_key, restored_value, 1 if read_only else 0, description, char_limit, iso, updated_by),
        )
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM agent_core_memory_history WHERE agent_name = ? AND block_key = ?",
            (canon, key),
        ).fetchone()
        total_hist = int(cnt_row["cnt"] or 0) if cnt_row else 0

    return {
        "agentName": canon,
        "blockKey": key,
        "content": restored_value,
        "description": description,
        "readOnly": read_only,
        "charLimit": char_limit,
        "charCount": len(restored_value),
        "canUndo": total_hist > 1,
        "historyCount": max(0, total_hist - 1),
        "undoneSequence": int(latest_row["sequence_number"]),
        "restoredSequence": int(prev_row["sequence_number"]),
        "updatedAt": iso,
        "updatedBy": updated_by,
        "isDefault": False,
    }


def replace_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    old_string: str,
    new_string: str,
    *,
    updated_by: str = "agent",
    caller_agent: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Substitui um trecho único dentro de um bloco da Memória Nuclear."""
    canon, key, block = _read_block_state_for_edit(db_path, agent_name, block_key, caller_agent=caller_agent)
    if not isinstance(old_string, str) or not old_string:
        raise ValueError("old_string não pode ser vazio.")
    if not isinstance(new_string, str):
        raise ValueError("new_string deve ser texto.")
    if _am._has_injection(new_string):
        raise ValueError("Conteúdo bloqueado por padrão suspeito de prompt injection.")

    current = str(block.get("content") or "")
    matches = current.count(old_string)
    if matches == 0:
        raise ValueError(f"Trecho old_string não encontrado no bloco '{key}'.")
    if matches > 1:
        raise ValueError(
            f"Trecho old_string aparece {matches} vezes no bloco '{key}'; forneça um trecho único."
        )

    candidate = _am.mask_secrets(current.replace(old_string, new_string, 1).strip())
    char_limit = int(block.get("charLimit") or _am.MAX_CORE_BLOCK_CHARS)
    if len(candidate) > char_limit:
        raise ValueError(
            f"Bloco '{key}' excederia o limite de {char_limit} caracteres ({len(candidate)}/{char_limit})."
        )
    return _am.set_core_memory_block(
        db_path,
        canon,
        key,
        candidate,
        updated_by=updated_by,
        caller_agent=caller_agent,
        now=now,
    )


def insert_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    text: str,
    *,
    insert_line: int | None = None,
    updated_by: str = "agent",
    caller_agent: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Insere novo trecho/linha em um bloco sem sobrescrever o conteúdo existente."""
    canon, key, block = _read_block_state_for_edit(db_path, agent_name, block_key, caller_agent=caller_agent)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text não pode ser vazio.")
    clean_text = _am.mask_secrets(text.strip())
    if _am._has_injection(clean_text):
        raise ValueError("Conteúdo bloqueado por padrão suspeito de prompt injection.")

    current = str(block.get("content") or "").strip()
    if insert_line is None or insert_line == -1:
        candidate = f"{current}\n{clean_text}" if current else clean_text
    else:
        lines = current.splitlines() if current else []
        idx = max(0, min(int(insert_line), len(lines)))
        lines.insert(idx, clean_text)
        candidate = "\n".join(lines)

    char_limit = int(block.get("charLimit") or _am.MAX_CORE_BLOCK_CHARS)
    if len(candidate) > char_limit:
        raise ValueError(
            f"Bloco '{key}' excederia o limite de {char_limit} caracteres ({len(candidate)}/{char_limit}). "
            "Use memory_replace ou memory_rethink."
        )
    return _am.set_core_memory_block(
        db_path,
        canon,
        key,
        candidate,
        updated_by=updated_by,
        caller_agent=caller_agent,
        now=now,
    )


def rethink_core_memory_block(
    db_path: Path,
    agent_name: str,
    block_key: str,
    content: str,
    *,
    updated_by: str = "agent",
    caller_agent: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Reescreve e reorganiza explicitamente um bloco inteiro respeitando char_limit e read_only."""
    canon, key, block = _read_block_state_for_edit(db_path, agent_name, block_key, caller_agent=caller_agent)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content não pode ser vazio no memory_rethink.")
    clean_content = _am.mask_secrets(content.strip())
    if _am._has_injection(clean_content):
        raise ValueError("Conteúdo bloqueado por padrão suspeito de prompt injection.")
    char_limit = int(block.get("charLimit") or _am.MAX_CORE_BLOCK_CHARS)
    if len(clean_content) > char_limit:
        raise ValueError(
            f"Bloco '{key}' excede o limite de {char_limit} caracteres ({len(clean_content)}/{char_limit})."
        )
    return _am.set_core_memory_block(
        db_path,
        canon,
        key,
        clean_content,
        updated_by=updated_by,
        caller_agent=caller_agent,
        now=now,
    )


def build_surgical_memory_tools(db_path: Path, agent_name: str) -> list[Callable]:
    """Constrói as ferramentas cirúrgicas estilo Letta (`memory_replace`, `memory_insert`, `memory_rethink`)."""
    owner_agent = _am.normalize_memory_agent(agent_name)

    def memory_replace(block_key: str, old_string: str, new_string: str) -> dict[str, Any]:
        """Substitui um trecho único (`old_string`) por `new_string` em um bloco da própria Memória Nuclear."""
        try:
            saved = replace_core_memory_block(
                db_path,
                owner_agent,
                block_key,
                old_string,
                new_string,
                updated_by=owner_agent,
                caller_agent=owner_agent,
            )
            return {"updated": True, **saved}
        except (PermissionError, ValueError) as err:
            return {"updated": False, "error": str(err)}

    def memory_insert(block_key: str, text: str) -> dict[str, Any]:
        """Insere uma nova linha/nota no bloco da própria Memória Nuclear sem apagar o que já existe."""
        try:
            saved = insert_core_memory_block(
                db_path,
                owner_agent,
                block_key,
                text,
                updated_by=owner_agent,
                caller_agent=owner_agent,
            )
            return {"updated": True, **saved}
        except (PermissionError, ValueError) as err:
            return {"updated": False, "error": str(err)}

    def memory_rethink(block_key: str, content: str) -> dict[str, Any]:
        """Reorganiza e reescreve integralmente um bloco da própria Memória Nuclear dentro do limite."""
        try:
            saved = rethink_core_memory_block(
                db_path,
                owner_agent,
                block_key,
                content,
                updated_by=owner_agent,
                caller_agent=owner_agent,
            )
            return {"updated": True, **saved}
        except (PermissionError, ValueError) as err:
            return {"updated": False, "error": str(err)}

    return [memory_replace, memory_insert, memory_rethink]


def recall_agent_facts(
    db_path: Path,
    scope: str,
    *,
    include_holding: bool = True,
    as_of: str | None = None,
    query: str | None = None,
    tags: Sequence[str] | str | None = None,
    tag_match_mode: Literal["any", "all"] = "any",
    start_datetime: str | None = None,
    end_datetime: str | None = None,
    apply_decay: bool = True,
    vector_scores: Mapping[int, float] | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Recupera fatos temporais com suporte híbrido FTS5 + RRF (consensus boost) + decaimento exponencial."""
    norm_scope = _am.normalize_memory_scope(scope)
    if tag_match_mode not in {"any", "all"}:
        raise ValueError(f"tag_match_mode inválido: {tag_match_mode!r}")
    want_tags = set(_am._normalize_tags(tags))
    start_iso = _am._normalize_iso_bound(start_datetime, end_of_day=False) if start_datetime else None
    end_iso = _am._normalize_iso_bound(end_datetime, end_of_day=True) if end_datetime else None

    conn = _am._open_ro(db_path)
    if conn is None:
        return []
    check_at = as_of or _am._iso_now()
    scopes = [norm_scope]
    if include_holding and norm_scope != "holding":
        scopes.append("holding")
    placeholders = ", ".join("?" for _ in scopes)
    safe_limit = max(1, min(int(limit or 20), 100))
    has_query = bool((query or "").strip())
    sql_limit = 500 if (want_tags or has_query or apply_decay) else safe_limit

    where_parts = [f"agent_scope IN ({placeholders})"]
    params: list[Any] = [*scopes]
    if not has_query:
        where_parts.extend(["valid_from <= ?", "(valid_to IS NULL OR valid_to > ?)"])
        params.extend([check_at, check_at])
    if start_iso is not None:
        where_parts.append("created_at >= ?")
        params.append(start_iso)
    if end_iso is not None:
        where_parts.append("created_at <= ?")
        params.append(end_iso)

    now_dt = _parse_iso_dt(check_at)
    with closing(conn):
        if "agent_memory_entries" not in _am._existing_tables(conn):
            return []
        rows = conn.execute(
            f"""SELECT * FROM agent_memory_entries
                WHERE {' AND '.join(where_parts)}
                ORDER BY CASE trust_level WHEN 'ceo_verified' THEN 3 WHEN 'internal_tool' THEN 2 ELSE 1 END DESC,
                         id DESC
                LIMIT ?""",
            (*params, sql_limit),
        ).fetchall()

        if want_tags:
            tag_filtered = []
            for row in rows:
                fact_tags = set(_am._parse_tags_json(row["tags_json"]) if "tags_json" in set(row.keys()) else [])
                matched = bool(fact_tags & want_tags) if tag_match_mode == "any" else want_tags.issubset(fact_tags)
                if matched:
                    tag_filtered.append(row)
            rows = tag_filtered

        if has_query or apply_decay:
            ranked = search_hybrid_facts(
                conn,
                rows,
                query=query,
                as_of=check_at,
                now_ts=now_dt.timestamp(),
                limit=safe_limit,
                apply_decay=apply_decay,
                vector_scores=vector_scores,
            )
            return [{**_am._serialize_fact_row(r), **meta} for r, meta in ranked]

    return [_am._serialize_fact_row(row) for row in rows[:safe_limit]]


def render_core_memory_prompt(db_path: Path, agent_name: str) -> str:
    """Renderiza a Memória Nuclear estilo Letta com `<description>` pronta para injeção no agente."""
    canon = _am.normalize_memory_agent(agent_name)
    blocks = _am.get_core_memory(db_path, canon)
    facts = recall_agent_facts(db_path, canon, include_holding=True, limit=6)
    lines = [f"[MEMÓRIA NUCLEAR | {canon}]"]
    for block in blocks:
        text = str(block["content"] or "").strip()
        desc = str(block.get("description") or "").strip()
        limit = int(block.get("charLimit") or _am.MAX_CORE_BLOCK_CHARS)
        ro_flag = " | read_only=true" if block.get("readOnly") else ""
        if text:
            lines.append(f"- {block['blockKey']}: [{len(text)}/{limit}{ro_flag}] {text}")
            if desc:
                lines.append(f"  <description>{desc}</description>")
    if facts:
        lines.append("[FATOS ATIVOS]")
        for item in facts:
            lines.append(f"- ({item['agentScope']} | {item['trustLevel']}): {item['fact']}")
    return "\n".join(lines)


def build_agent_memory_tools(
    db_path: Path,
    agent_name: str,
    *,
    include_surgical: bool = False,
) -> list[Callable]:
    """Cria ferramentas seguras de Memória Nuclear e Fatos vinculadas ao próprio agente."""
    owner_agent = _am.normalize_memory_agent(agent_name)

    def update_my_core_memory(block_key: str, content: str) -> dict[str, Any]:
        """Atualiza um bloco curto da própria Memória Nuclear (`persona`, `foco_ceo`, `aprendizados`)."""
        try:
            saved = _am.set_core_memory_block(
                db_path,
                owner_agent,
                block_key,
                content,
                updated_by=owner_agent,
                caller_agent=owner_agent,
            )
            return {"updated": True, **saved}
        except (PermissionError, ValueError) as err:
            return {"updated": False, "error": str(err)}

    def remember_fact_tool(
        fact: str,
        scope: str = "holding",
        trust_level: str = "internal_tool",
        fact_key: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Grava um fato com escopo, tags e nível de confiança (`internal_tool` ou `untrusted_external`)."""
        effective_trust = "internal_tool" if trust_level == "ceo_verified" else trust_level
        try:
            stored = _am.remember_fact(
                db_path,
                fact,
                scope=scope,
                trust_level=effective_trust,
                fact_key=fact_key,
                tags=tags,
                source=owner_agent,
            )
            return {"stored": True, **stored}
        except (PermissionError, ValueError) as err:
            return {"stored": False, "error": str(err)}

    remember_fact_tool.__name__ = "remember_fact"
    base_tools: list[Callable] = [update_my_core_memory, remember_fact_tool]
    if include_surgical:
        base_tools.extend(build_surgical_memory_tools(db_path, owner_agent))
    return base_tools


def run_sleeptime_consolidation(
    db_path: Path,
    agent_name: str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Consolida `aprendizados` incrementalmente com cursor, normalização de datas e saída no-op."""
    canon = _am.normalize_memory_agent(agent_name)
    path = Path(db_path)
    if not path.is_file():
        return {
            "agentName": canon,
            "status": "noop",
            "updated": False,
            "lastProcessedEntryId": 0,
            "processedEntries": 0,
            "consolidatedLines": 0,
        }

    iso = _am._iso_now(now)
    ref_dt = _parse_iso_dt(iso, now)
    blocks = {b["blockKey"]: b for b in _am.get_core_memory(path, canon)}
    aprendizados_blk = blocks.get("aprendizados") or {}
    current_content = str(aprendizados_blk.get("content") or "")
    char_limit = int(aprendizados_blk.get("charLimit") or _am.MAX_CORE_BLOCK_CHARS)
    is_read_only = bool(aprendizados_blk.get("readOnly"))

    with closing(_am._open_wal(path)) as conn, conn:
        state_row = conn.execute(
            "SELECT last_processed_entry_id FROM agent_memory_sleeptime_state WHERE agent_name = ?",
            (canon,),
        ).fetchone()
        cursor = int(state_row["last_processed_entry_id"]) if state_row else 0
        new_rows = conn.execute(
            """SELECT id, fact, agent_scope, created_at
               FROM agent_memory_entries
               WHERE id > ?
                 AND agent_scope IN (?, 'holding')
                 AND valid_from <= ?
                 AND (valid_to IS NULL OR valid_to > ?)
               ORDER BY id ASC""",
            (cursor, canon, iso, iso),
        ).fetchall()

        existing_lines = [
            _normalize_relative_dates(line, ref_dt)
            for line in current_content.splitlines()
            if line.strip()
        ]
        fact_lines = [
            _normalize_relative_dates(str(row["fact"]), _parse_iso_dt(row["created_at"], now))
            for row in new_rows
        ]
        consolidated_lines = _dedupe_learning_lines([*existing_lines, *fact_lines], char_limit=char_limit)
        consolidated_text = "\n".join(consolidated_lines)
        max_entry_id = max((int(row["id"]) for row in new_rows), default=cursor)

        if not new_rows and consolidated_text == current_content.strip():
            return {
                "agentName": canon,
                "status": "noop",
                "updated": False,
                "lastProcessedEntryId": cursor,
                "processedEntries": 0,
                "consolidatedLines": len(consolidated_lines),
            }

        changed = (not is_read_only) and consolidated_text != current_content.strip() and bool(consolidated_text)
        status = "updated" if changed else "noop"
        conn.execute(
            """INSERT INTO agent_memory_sleeptime_state
               (agent_name, last_processed_entry_id, last_run_at, last_status)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(agent_name) DO UPDATE SET
                   last_processed_entry_id = excluded.last_processed_entry_id,
                   last_run_at = excluded.last_run_at,
                   last_status = excluded.last_status""",
            (canon, max_entry_id, iso, status),
        )

    if changed:
        _am.set_core_memory_block(
            path,
            canon,
            "aprendizados",
            consolidated_text,
            updated_by="sleeptime",
            actor_type="sleeptime",
            now=now,
        )

    return {
        "agentName": canon,
        "status": status,
        "updated": changed,
        "lastProcessedEntryId": max_entry_id,
        "processedEntries": len(new_rows),
        "consolidatedLines": len(consolidated_lines),
    }
