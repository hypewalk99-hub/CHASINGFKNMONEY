"""Harness CLI de avaliação (`bmad-eval`) sobre `benchmark_eval.py` e combos LiteLLM."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml

from factory.benchmark_eval import SKILL_TARGETS, evaluate_skill, validate_skill_integrity
from factory.tools.count_tokens import count_tokens

HarnessName = Literal["default", "smoke", "skills", "combos"]
MAX_SKILL_TOKENS = 1200


def _load_combos(config_path: Path) -> list[dict[str, Any]]:
    raw = config_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"Arquivo com BOM UTF-8 não permitido: {config_path}")
    data = yaml.safe_load(raw.decode("utf-8")) or {}
    model_list = data.get("model_list") or []
    router = data.get("router_settings") or {}
    fallbacks: dict[str, list[str]] = {}
    for item in router.get("fallbacks") or []:
        if isinstance(item, dict):
            for alias, targets in item.items():
                if isinstance(targets, list):
                    fallbacks[str(alias)] = [str(t) for t in targets]

    combos: list[dict[str, Any]] = []
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        alias = str(entry.get("model_name") or "").strip()
        params = entry.get("litellm_params") or {}
        model_id = str(params.get("model") or "").strip()
        if not alias or not model_id:
            continue
        combos.append({
            "alias": alias,
            "model": model_id,
            "fallbacks": fallbacks.get(alias, []),
            "is_local_ollama": model_id.startswith("ollama"),
        })
    return combos


def _evaluate_skills_dry_run(root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for skill_name, (rel_path, _) in sorted(SKILL_TARGETS.items()):
        skill_file = root / rel_path
        ok, body, reason = validate_skill_integrity(skill_name, skill_file)
        tokens = count_tokens(body) if body else 0
        budget_ok = tokens <= MAX_SKILL_TOKENS
        passed = bool(ok and budget_ok)
        results.append({
            "skill": skill_name,
            "integrity_ok": ok,
            "integrity_reason": reason,
            "tokens": tokens,
            "budget_ok": budget_ok,
            "passed": passed,
            "score": 1.0 if passed else 0.0,
        })
    return results


def _evaluate_skills_live(root: Path, split: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for skill_name in sorted(SKILL_TARGETS):
        try:
            report = evaluate_skill(root, skill_name, split=split)
            passed = bool(report["integrity_ok"] and report["score"] >= 0.7)
            results.append({
                "skill": skill_name,
                "integrity_ok": report["integrity_ok"],
                "score": report["score"],
                "passed": passed,
                "cases": report["cases"],
            })
        except (OSError, RuntimeError, ValueError) as error:
            results.append({
                "skill": skill_name,
                "integrity_ok": False,
                "score": 0.0,
                "passed": False,
                "error": type(error).__name__,
            })
    return results


def run_eval_harness(
    *,
    root: Path,
    harness: HarnessName = "default",
    dry_run: bool = False,
    split: str = "train",
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Executa o harness de avaliação e retorna relatório estruturado."""
    root = Path(root).resolve()
    combos_file = config_path or (root / "config" / "litellm_combos.example.yaml")
    combos = _load_combos(combos_file) if combos_file.is_file() else []

    combo_checks: list[dict[str, Any]] = []
    for combo in combos:
        has_fallback = len(combo["fallbacks"]) > 0 or "fallback" in combo["alias"]
        combo_checks.append({**combo, "passed": bool(combo["alias"] and combo["model"] and has_fallback)})

    skill_results: list[dict[str, Any]] = []
    if harness in {"default", "smoke", "skills"}:
        skill_results = (
            _evaluate_skills_dry_run(root)
            if dry_run
            else _evaluate_skills_live(root, split)
        )

    all_items = (combo_checks if harness in {"default", "smoke", "combos"} else []) + skill_results
    passed = sum(1 for item in all_items if item.get("passed"))
    failed = len(all_items) - passed

    return {
        "status": "ok" if failed == 0 else "failed",
        "harness": harness,
        "dry_run": dry_run,
        "combos": combo_checks,
        "skills": skill_results,
        "passed": passed,
        "failed": failed,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harness bmad-eval para skills e combos LiteLLM.")
    parser.add_argument("--harness", choices=["default", "smoke", "skills", "combos"], default="default")
    parser.add_argument("--dry-run", action="store_true", help="Executa em modo offline determinístico.")
    parser.add_argument("--split", choices=["train", "holdout"], default="train")
    parser.add_argument("--config", type=Path, default=None, help="Caminho para YAML de combos LiteLLM.")
    parser.add_argument("--output", type=Path, default=None, help="Grava relatório JSON em UTF-8 sem BOM.")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Raiz do repositório.")
    args = parser.parse_args(argv)

    report = run_eval_harness(
        root=args.root,
        harness=args.harness,
        dry_run=args.dry_run,
        split=args.split,
        config_path=args.config,
    )
    serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8", newline="\n")
    print(serialized, end="")
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
