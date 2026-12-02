"""Valida formatos sintéticos sem carregar credenciais do ambiente."""

import base64
import json
import string
from pathlib import Path
import pytest

from factory.secrets_scanner import MASK, mask_secrets, scan_paths, scan_text


def _synthetic(length: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(alphabet[(17 * index + 9) % len(alphabet)] for index in range(length))


def _webhook(domain: str, route: str, value: str) -> str:
    return "https://" + domain + "/" + route + "/" + value


def _jwt() -> str:
    parts = (b'{"alg":"HS256"}', b'{"sub":"scanner-fixture"}', b"fixture-signature-with-no-secret")
    return ".".join(base64.urlsafe_b64encode(part).decode("ascii").rstrip("=") for part in parts)


_SERVICE_CASES = [
    ("github_classic", "token=", "ghp_" + _synthetic(36), ""),
    ("github_oauth", "token=", "gho_" + _synthetic(36), ""),
    ("github_app_user", "token=", "ghu_" + _synthetic(36), ""),
    ("github_app_installation", "token=", "ghs_" + _synthetic(36), ""),
    ("github_refresh", "token=", "ghr_" + _synthetic(36), ""),
    ("github_fine_grained", "token=", "github_pat_" + _synthetic(82), ""),
    ("openai_project", "model=", "sk-proj-" + _synthetic(75), ""),
    ("openai_service_account", "model=", "sk-svcacct-" + _synthetic(75), ""),
    ("openai_admin", "model=", "sk-admin-" + _synthetic(56), ""),
    ("openai_legacy", "model=", "sk-" + _synthetic(48), ""),
    ("anthropic_api_key", "", "sk-ant-api" + "03-" + _synthetic(92), ""),
    ("google_api_key", "token=", "AI" + "za" + _synthetic(35), ""),
    ("aws_access_key_id", "name=", "AK" + "IA" + _synthetic(16, string.ascii_uppercase + string.digits), ""),
    ("aws_secret_access_key", '"awsSecretAccessKey": "', _synthetic(37) + "/+=", '"'),
    ("aws_session_token", "AWS_SESSION_TOKEN=", _synthetic(80), ""),
    ("jwt", "Authorization: Bearer ", _jwt(), ""),
    ("postgres_uri", "postgresql+psycopg://" + "user:", "testing%40password", "@db:5432/storage"),
    ("mysql_uri", "mysql://" + "user:", "testing-pass", "@db:3306/storage"),
    ("mongodb_uri", "mongodb://" + "user:", "testing-pass", "@db:27017/storage"),
    ("mongodb_uri", "mongodb+srv://" + "user:", "testing-pass", "@db.local/storage"),
    ("redis_uri", "rediss://" + ":", "testing-pass", "@cache:6379/0"),
    ("slack_webhook", _webhook("hooks.slack.com", "services", ""),
     "T" + _synthetic(8, string.ascii_uppercase) + "/B" + _synthetic(8, string.ascii_uppercase)
     + "/" + _synthetic(24), ""),
    ("slack_token", "", "xoxb-" + "12345678-" + "87654321-" + _synthetic(24), ""),
    ("discord_webhook", _webhook("discord.com", "api/webhooks", ""),
     "123456789012345678/" + _synthetic(68), ""),
    ("stripe_secret_key", "", "sk_live_" + _synthetic(24), ""),
    ("gitlab_access_token", "", "glpat-" + _synthetic(20), ""),
    ("npm_access_token", "", "npm_" + _synthetic(36), ""),
    ("sendgrid_api_key", "", "SG." + _synthetic(22) + "." + _synthetic(43), ""),
    ("huggingface_access_token", "", "hf_" + _synthetic(34), ""),
    ("shopify_access_token", "", "shpat_" + _synthetic(32, "abcdef0123456789"), ""),
    ("pypi_api_token", "", "pypi-" + "AgEIcHlwaS5vcmc" + _synthetic(30), ""),
    ("docker_access_token", "", "dckr_pat_" + _synthetic(28), ""),
    ("bearer_token", '"Authorization": "Bearer ', _synthetic(32), '"'),
    ("api_key", '"api_key": "', _synthetic(29), '"'),
    ("api_key", '"access_token": "', _synthetic(31), '"'),
    ("api_key", "FOO_API_KEY=", _synthetic(28), ""),
]


@pytest.mark.parametrize(("kind", "before", "value", "after"), _SERVICE_CASES,
                         ids=[case[0] for case in _SERVICE_CASES])
def test_service_patterns_return_only_masked_findings(kind, before, value, after):
    prefix = "chave de teste\r\n" + before
    text = prefix + value + after + "\r\nkeep=true"

    (finding,) = scan_text(text)

    assert (finding.kind, finding.start, finding.end, finding.line) == (
        kind, len(prefix), len(prefix) + len(value), 2,
    )
    assert finding.masked_excerpt == before + MASK + after
    assert finding.path is None
    assert value not in repr(finding)
    assert mask_secrets(text) == prefix + MASK + after + "\r\nkeep=true"


@pytest.mark.parametrize("label", ["PRIVATE KEY", "OPENSSH PRIVATE KEY", "RSA PRIVATE KEY"])
def test_private_key_mask_preserves_pem_boundaries_and_newlines(label):
    header = f"-----BEGIN {label}-----"
    footer = f"-----END {label}-----"
    first, second = _synthetic(64), _synthetic(24) + "="
    text = "\n".join((header, first, second, footer))

    (finding,) = scan_text(text)

    assert finding.kind == "private_key"
    assert finding.line == 2
    assert finding.masked_excerpt == MASK
    assert text[finding.start:finding.end] == f"{first}\n{second}\n"
    assert mask_secrets(text) == f"{header}\n{MASK}\n\n{footer}"
    encoded = json.dumps({"private_key": text})
    assert json.loads(mask_secrets(encoded))["private_key"] == f"{header}\n{MASK}\n\n{footer}"


def test_multiple_tokens_and_overlapping_header_keep_effective_masks():
    first = "ghp_" + _synthetic(36)
    second = "AI" + "za" + _synthetic(35)
    text = f'{{"Authorization": "Bearer {first}", "api_key": "{second}"}}'

    findings = scan_text(text)

    assert [finding.kind for finding in findings] == ["github_classic", "google_api_key"]
    assert all(first not in finding.masked_excerpt and second not in finding.masked_excerpt
               for finding in findings)
    assert json.loads(mask_secrets(text)) == {"Authorization": f"Bearer {MASK}", "api_key": MASK}


def test_public_material_and_config_references_are_not_flagged():
    text = "\n".join((
        'API_KEY="$EXTERNAL_SERVICE_API_KEY"',
        'api_key = "replace_with_your_actual_key"',
        'api_key = os.getenv("EXTERNAL_SERVICE_API_KEY")',
        "api_key: os.environ/EXTERNAL_SERVICE_API_KEY",
        f'fake = "{("ghp_" + _synthetic(35))}"',
        f'"example": "eyJ{_synthetic(9)}.{_synthetic(10)}.{_synthetic(20)}"',
        'public = "postgresql://localhost:5432/db"',
        'template = "postgresql://user:${DB_PASSWORD}@localhost/db"',
        "Bearer authentication",
        "-----BEGIN PUBLIC KEY-----",
        _synthetic(64),
        "-----END PUBLIC KEY-----",
    ))
    assert scan_text(text) == []
    assert mask_secrets(text) == text


def test_scan_paths_ignores_excluded_dirs_binary_and_duplicate_inputs(tmp_path):
    value = "ghp_" + _synthetic(36)
    text = "token=" + value
    config = tmp_path / "settings.env"
    config.write_text(text, encoding="utf-8")
    another = tmp_path / "settings-legacy.txt"
    another.write_text(text, encoding="utf-16")
    (tmp_path / "cached.bin").write_bytes(b"\x00" + text.encode("utf-8"))
    for name in (".git", ".venv", "node_modules", "DIST", "cache"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "ignored.env").write_text(text, encoding="utf-8")

    findings = scan_paths([config, tmp_path, tmp_path / ".git" / "ignored.env"], exclude_dirs={"cache"})

    assert [finding.path for finding in findings] == [config, another]
    assert all(finding.masked_excerpt == f"token={MASK}" for finding in findings)


def test_scan_paths_reports_unreadable_explicit_paths(tmp_path):
    with pytest.raises(FileNotFoundError):
        scan_paths([tmp_path / "missing"])


def test_scan_paths_masks_secrets_in_reported_file_name(tmp_path):
    token = "ghp_" + _synthetic(36)
    file = tmp_path / f"prefix-{token}-suffix.txt"
    file.write_text("token=" + token, encoding="utf-8")
    (finding,) = scan_paths([file])
    assert finding.path == tmp_path / f"prefix-{MASK}-suffix.txt"
    assert token not in repr(finding)


@pytest.mark.asyncio
async def test_guardrail_masks_tool_and_model_output_and_rejects_sensitive_input(tmp_path, caplog):
    import json
    from types import SimpleNamespace

    from google.adk.events.event import Event
    from google.adk.models import LlmRequest, LlmResponse
    from google.genai import types

    from factory.guardrails import LocalGuardrailPlugin

    guard = LocalGuardrailPlugin(tmp_path)
    secret = "ghp_" + "Aa0123456789" * 3
    raw = f"contexto {secret} preservado"
    response = LlmResponse(content=types.Content(role="model", parts=[types.Part(text=raw)]))
    safe = await guard.after_model_callback(callback_context=None, llm_response=response)
    assert safe.content.parts[0].text.startswith("contexto ")
    assert safe.content.parts[0].text.endswith(" preservado")
    assert secret not in safe.content.parts[0].text
    assert response.content.parts[0].text == raw
    fragment = await guard.after_model_callback(
        callback_context=None, llm_response=response.model_copy(update={"partial": True}),
    )
    assert fragment.partial is True and fragment.content is None
    split = LlmResponse(content=types.Content(role="model", parts=[
        types.Part(text=secret[:10]), types.Part(text=secret[10:]),
    ]))
    assert (await guard.after_model_callback(callback_context=None, llm_response=split)).error_code

    tool = SimpleNamespace(name="load_skill", description="Carrega uma skill")
    args = {"content": raw}
    result = {"content": [raw]}
    masked = await guard.after_tool_callback(tool=tool, tool_args={}, tool_context=None, result=result)
    assert masked["content"][0] == safe.content.parts[0].text
    assert (await guard.before_tool_callback(tool=tool, tool_args=args, tool_context=None))["error"]
    request = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text=raw)])])
    blocked = await guard.before_model_callback(callback_context=None, llm_request=request)
    assert blocked.error_code == "LOCAL_GUARDRAIL_BLOCKED"
    event = await guard.on_event_callback(invocation_context=None, event=Event(output={"report": raw}))
    assert secret not in json.dumps(event.output) and event.output["report"].endswith(" preservado")
    with caplog.at_level("WARNING"):
        result = await guard.on_tool_error_callback(tool=tool, tool_args={}, tool_context=None,
                                                   error=RuntimeError(raw))
    assert result["error"] and "conteúdo sensível" in caplog.text
    assert secret not in caplog.text + result["error"] + blocked.error_message


def test_evolution_and_nightly_never_commit_credential_candidates(tmp_path):
    import subprocess

    from factory.evolution import Analysis, Mutation, promote_skill_events, run_evolution
    from factory.nightly_challenger import BRANCH, SkillProposal

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    skill = Path("skills/segura/SKILL.md")
    path = tmp_path / skill
    path.parent.mkdir(parents=True)
    original = "---\nname: segura\ndescription: Teste offline\n---\nRegra inicial.\n"
    path.write_text(original, encoding="utf-8")
    git("add", "--", skill.as_posix())
    git("commit", "-m", "base")
    head = git("rev-parse", "HEAD")
    secret = "gho_" + "Aa0123456789" * 3
    holdout_seen = []

    def holdout(worktree):
        text = (worktree / skill).read_text(encoding="utf-8")
        holdout_seen.append(text)
        return 0.5 if text == original else 1.0

    evolution = run_evolution(tmp_path, skill, lambda _: {}, lambda _: Analysis(summary="Teste", improve=True),
                              lambda *_: Mutation(old="Regra inicial.", new=secret), holdout, max_attempts=1)
    assert not evolution.accepted and git("branch", "--list", "evolution/*") == ""
    nightly = promote_skill_events(tmp_path, [SkillProposal(skill, original + secret)], holdout,
                                   pytest_runner=lambda _: pytest.fail("Não deve executar pytest"))
    assert nightly.promotions == 0 and nightly.failures == 1
    assert "segredo" in nightly.events[0].reason and secret not in repr(nightly)
    assert holdout_seen == [original]
    assert git("rev-parse", "HEAD") == git("rev-parse", BRANCH) == head
