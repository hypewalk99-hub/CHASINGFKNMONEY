"""Detecção e mascaramento local de credenciais, sem validar tokens na rede."""

import base64
import binascii
import json
import os
import re
import stat
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

MASK = "[REDACTED]"
DEFAULT_EXCLUDED_DIRS = frozenset({".git", ".venv", "node_modules", "dist"})
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_GENERIC_KINDS = frozenset({"bearer_token", "api_key"})
_PLACEHOLDER = re.compile(
    r"(?i)(?:your|replace|insert|example|placeholder|redacted)[_-]"
    r"|(?:change[-_]?me|null|none|os\.environ/[a-z_]\w*)$"
)
_URI_TEMPLATE = re.compile(r"\$[a-zA-Z_]\w*|\$?\{[a-zA-Z_]\w*\}|%[a-zA-Z_]\w*%")


@dataclass(frozen=True, slots=True)
class SecretFinding:
    kind: str
    masked_excerpt: str
    start: int
    end: int
    line: int
    path: Path | None = None


def _token(expression: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9])(?P<value>{expression})(?![A-Za-z0-9])")


def _setting(name: str, value: str) -> re.Pattern[str]:
    return re.compile(
        rf"""(?i)(?<![\w.-])(?:{name})["']?[ \t]*[:=][ \t]*["']?"""
        rf"""(?P<value>{value})(?=$|[\s"'\x60,}}\]#;&])"""
    )


def _uri(scheme: str) -> re.Pattern[str]:
    return re.compile(
        rf"""(?i)(?<![\w+.-])(?:{scheme})://[^:/@\s'"<>]*:"""
        rf"""(?P<value>[^/@\s'"<>]+)@(?=[a-z0-9\[])"""
    )


_NEWLINE = r"(?:\r\n|[\n\r]|\\r\\n|\\n)"
_PRIVATE_KEY_BREAK = re.compile(r"\\r\\n|\\n|" + _LINE_BREAK.pattern)
_PRIVATE_KEY = re.compile(
    rf"-----BEGIN (?P<label>(?:(?:OPENSSH|RSA|DSA|EC|ENCRYPTED) )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)"
    rf"-----[ \t]*{_NEWLINE}"
    rf"(?P<value>(?:(?:Proc-Type|DEK-Info|Version|Comment):[^\r\n\\]*{_NEWLINE})*"
    rf"(?:[ \t]*{_NEWLINE})?"
    rf"(?:[ \t]*[A-Za-z0-9+/=]{{16,}}[ \t]*{_NEWLINE})+"
    rf"(?:[ \t]*[A-Za-z0-9+/=]{{1,15}}[ \t]*{_NEWLINE})?"
    rf"(?:[ \t]*=[A-Za-z0-9+/]{{4}}[ \t]*{_NEWLINE})?)"
    r"[ \t]*-----END (?P=label)-----"
)

_PATTERNS = (
    ("github_classic", _token(r"ghp_[A-Za-z0-9]{36}")),
    ("github_oauth", _token(r"gho_[A-Za-z0-9]{36}")),
    ("github_app_user", _token(r"ghu_[A-Za-z0-9]{36}")),
    ("github_app_installation", _token(r"ghs_[A-Za-z0-9]{36}")),
    ("github_refresh", _token(r"ghr_[A-Za-z0-9]{36,76}")),
    ("github_fine_grained", _token(r"github_pat_[A-Za-z0-9_]{82}")),
    ("openai_project", _token(r"sk-proj-[A-Za-z0-9_-]{48,}")),
    ("openai_service_account", _token(r"sk-svcacct-[A-Za-z0-9_-]{48,}")),
    ("openai_admin", _token(r"sk-admin-[A-Za-z0-9_-]{48,}")),
    ("openai_legacy", _token(r"sk-[A-Za-z0-9]{48}")),
    ("anthropic_api_key", _token(r"sk-ant-api[0-9]{2}-[A-Za-z0-9_-]{80,}")),
    ("google_api_key", _token(r"AIza[A-Za-z0-9_-]{35}")),
    ("aws_access_key_id", _token(r"(?:AKIA|ASIA)[A-Z0-9]{16}")),
    ("aws_secret_access_key", _setting(r"aws[_-]?secret[_-]?access[_-]?key", r"[A-Za-z0-9/+=]{40}")),
    ("aws_session_token", _setting(r"aws[_-]?session[_-]?token", r"[A-Za-z0-9/+=]{80,}")),
    ("private_key", _PRIVATE_KEY),
    ("jwt", _token(r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{16,}")),
    ("postgres_uri", _uri(r"postgres(?:ql)?(?:\+[a-z0-9_]+)?")),
    ("mysql_uri", _uri(r"mysql(?:\+[a-z0-9_]+)?")),
    ("mongodb_uri", _uri(r"mongodb(?:\+srv)?")),
    ("redis_uri", _uri(r"rediss?")),
    ("slack_webhook", re.compile(
        r"https://hooks\.slack(?:-gov)?\.com/services/"
        r"(?P<value>T[A-Z0-9]{8,12}/B[A-Z0-9]{8,12}/[A-Za-z0-9]{24})(?![A-Za-z0-9])"
    )),
    ("slack_token", _token(r"xox[baprs]-(?:[0-9]{8,13}-){1,3}[A-Za-z0-9]{20,}")),
    ("discord_webhook", re.compile(
        r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v[0-9]+/)?webhooks/"
        r"(?P<value>[0-9]{17,20}/[A-Za-z0-9_-]{60,})(?![A-Za-z0-9_-])"
    )),
    ("stripe_secret_key", _token(r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("gitlab_access_token", _token(r"glpat-[A-Za-z0-9_-]{20,}")),
    ("npm_access_token", _token(r"npm_[A-Za-z0-9]{36}")),
    ("sendgrid_api_key", _token(r"SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}")),
    ("huggingface_access_token", _token(r"hf_[A-Za-z0-9]{34}")),
    ("shopify_access_token", _token(r"shp(?:at|ca|pa|ss)_[a-f0-9]{32}")),
    ("pypi_api_token", _token(r"pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{30,}")),
    ("docker_access_token", _token(r"dckr_pat_[A-Za-z0-9_-]{27,}")),
    ("bearer_token", re.compile(
        r"(?i)\bBearer[ \t]+(?P<value>[A-Za-z0-9_~+/.-]{20,}={0,2})(?![A-Za-z0-9_~+/.-])"
    )),
    ("api_key", _setting(
        r"(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"client[_-]?secret|secret[_-]?key)",
        r"[A-Za-z0-9][A-Za-z0-9_/.+~=-]{19,}",
    )),
)


def _jwt_header_valid(value: str) -> bool:
    header = value.partition(".")[0]
    try:
        decoded = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    return isinstance(decoded, dict) and isinstance(decoded.get("alg"), str)


def _spans(text: str) -> list[tuple[int, int, str]]:
    found = []
    for kind, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            value = match["value"]
            if kind in _GENERIC_KINDS and (_PLACEHOLDER.match(value) or len(set(value)) < 6):
                continue
            if kind.endswith("_uri") and _URI_TEMPLATE.fullmatch(value):
                continue
            if kind == "jwt" and not _jwt_header_valid(value):
                continue
            start, end = match.span("value")
            found.append((start, end, kind))

    found.sort(key=lambda span: (span[0], -span[1]))
    spans: list[tuple[int, int, str]] = []
    for start, end, kind in found:
        if spans and start < spans[-1][1]:
            prior_start, prior_end, prior_kind = spans[-1]
            spans[-1] = (prior_start, max(prior_end, end), prior_kind)
        else:
            spans.append((start, end, kind))
    return spans


def _mask(text: str, spans: list[tuple[int, int, str]]) -> str:
    parts = []
    prior_end = 0
    for start, end, kind in spans:
        breaks = _PRIVATE_KEY_BREAK if kind == "private_key" else _LINE_BREAK
        parts.extend((text[prior_end:start], MASK, "".join(breaks.findall(text[start:end]))))
        prior_end = end
    parts.append(text[prior_end:])
    return "".join(parts)


def scan_text(text: str) -> list[SecretFinding]:
    """Reporta tipo, trecho mascarado, offsets em caracteres e linha a partir de 1."""
    spans = _spans(text)
    if not spans:
        return []
    line_ends = [match.end() for match in _LINE_BREAK.finditer(text)]
    masked_lines = _mask(text, spans).splitlines()
    findings = []
    for start, end, kind in spans:
        line_index = bisect_right(line_ends, start)
        excerpt = masked_lines[line_index].strip()
        findings.append(SecretFinding(kind, excerpt if len(excerpt) <= 160 else MASK,
                                      start, end, line_index + 1))
    return findings


def mask_secrets(text: str) -> str:
    """Substitui somente os trechos sensíveis, mantendo o contexto e as quebras de linha."""
    spans = _spans(text)
    return _mask(text, spans) if spans else text


def _raise_walk_error(error: OSError) -> None:
    raise error


def _files(paths: Iterable[str | os.PathLike[str]], excluded: frozenset[str]) -> Iterator[Path]:
    for raw in paths:
        path = Path(raw)
        if any(part.casefold() in excluded for part in path.parent.parts):
            continue
        if path.is_symlink() or path.is_junction():
            continue
        mode = path.stat().st_mode
        if stat.S_ISREG(mode):
            yield path
        elif stat.S_ISDIR(mode) and path.name.casefold() not in excluded:
            for root, dirs, files in os.walk(path, onerror=_raise_walk_error):
                folder = Path(root)
                dirs[:] = sorted(
                    name for name in dirs
                    if name.casefold() not in excluded
                    and not (folder / name).is_symlink() and not (folder / name).is_junction()
                )
                for name in sorted(files):
                    file = folder / name
                    if not file.is_symlink() and stat.S_ISREG(file.stat().st_mode):
                        yield file


def _decode_text(payload: bytes) -> str | None:
    encoding = "utf-8-sig"
    if payload.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    try:
        text = payload.decode(encoding)
    except UnicodeDecodeError:
        return None
    if "\x00" in text or re.search(r"[\x01-\x08\x0e-\x1a\x1c-\x1f]", text):
        return None
    return text


def scan_paths(
    paths: Iterable[str | os.PathLike[str]],
    exclude_dirs: Iterable[str] = DEFAULT_EXCLUDED_DIRS,
) -> list[SecretFinding]:
    """Varre arquivos e diretórios locais sem seguir links ou ler arquivos excluídos."""
    excluded = DEFAULT_EXCLUDED_DIRS | frozenset(name.casefold() for name in exclude_dirs)
    seen: set[Path] = set()
    findings = []
    for path in _files(paths, excluded):
        identity = Path(os.path.abspath(path))
        if identity in seen:
            continue
        seen.add(identity)
        text = _decode_text(path.read_bytes())
        if text is not None:
            items = scan_text(text)
            if items:
                display_path = Path(mask_secrets(os.fspath(path)))
                findings.extend(replace(item, path=display_path) for item in items)
    return findings
